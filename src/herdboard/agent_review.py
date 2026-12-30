"""Have a second agent review a started card's work, then give its findings to the card's agent.

The reviewer runs in a split next to the card's agent. It can read the repository and write
only its findings. A background worker waits for the findings, closes the reviewer pane,
logs the result and prompts the card's agent, which answers and waits for the user.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from . import activity, attachments, costs, findings, pi_extensions, sandbox
from . import start as start_module
from .config import AGENTS, THINKING_LEVELS, paired_model, thinking_levels
from .files import read_text_regular
from .model import HerdboardError
from .prompts import Prompts, for_card, log_use
from .review import Reviewer, ReviewError
from .start import NEW_REPO, REPOLESS, _lock, _read, _write, find_record, herdr, safe_key, state_dir
from .start import notify as _notify

REVIEWERS = {"claude": "pi", "pi": "codex", "codex": "claude"}
# A review of a large change can take long; the worker gives up after this.
REVIEW_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 5
# The most characters of problems that a repair prompt quotes. The rest is cut, so the prompt stays one
# short command argument.
REPAIR_LIMIT = 2000
REVIEW_COMMAND_RULES = """You may run any read-only command, such as `git log`, `git show`, `grep` or `gh`.
Do not run the project's code, tests or builds from the shell.
Do not start a server.
Do not change Git state: no checkout, commit, reset or push.
"""
BROWSER_INSTRUCTIONS = """When the change has a page, an HTML file or a server that already runs, check it with
`terminal-browser open --no-merge --split right <url-or-file>` and `terminal-browser action -- <command>`.
Before your turn ends, close it with `terminal-browser action --browser <key> -- close`; the key comes from
the open output or `terminal-browser ls`. Check `terminal-browser ls` after the close: close can report
success and leave the browser running, so say so in the findings when it stays listed.
Do not run `terminal-browser shutdown`: it closes every browser on the machine.
"""


def start_worker(arguments: list[str], log: Path) -> int:
    """Run herdboard detached, so the caller (the CLI or the board) returns at once. Returns its process ID."""
    # A linked checkout can differ from the installed package. Workers must use the caller's code.
    environment = os.environ.copy()
    source = str(Path(__file__).resolve().parent.parent)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (source, environment.get("PYTHONPATH"))))
    with log.open("a") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "herdboard", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=environment,
        )
    return process.pid


def _git(worktree: Path, *args: str) -> str:
    # A diff can hold bytes that are not UTF-8. surrogateescape keeps them, so the patch is written back unchanged.
    # --no-optional-locks keeps a read from taking index.lock, so the agent's own `git add` does not fail on it.
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(worktree), *args],
        capture_output=True,
        text=True,
        errors="surrogateescape",
    )
    if result.returncode:
        raise ReviewError(f"git {' '.join(args)} failed in {worktree}: {result.stderr.strip()}", "git_failed")
    return result.stdout


def read_change(worktree: Path, base: str) -> tuple[str, str, list[str], str]:
    """The branch diff since `base`, the uncommitted diff, the untracked files and HEAD.
    Raises `nothing_to_review` when the branch has no change."""
    branch_diff = _git(worktree, "diff", f"{base}...HEAD")
    # diff-index, not diff: `git diff` refreshes and writes the index even with --no-optional-locks,
    # and the agent's own `git add` fails while that write holds index.lock. -M finds renames, as diff
    # does, and --textconv applies the same file filters. diff.context carries over; diff.noprefix does
    # not, so a repository with that setting sees a/ b/ prefixes here and bare names in branch.patch.
    uncommitted = _git(worktree, "diff-index", "-M", "-p", "--textconv", "HEAD")
    untracked = _git(worktree, "ls-files", "--others", "--exclude-standard").splitlines()
    if not (branch_diff or uncommitted or untracked):
        raise ReviewError(
            f"{worktree.name} has no commits since {base} and no uncommitted changes", "nothing_to_review"
        )
    return branch_diff, uncommitted, untracked, _git(worktree, "rev-parse", "HEAD").strip()


def write_change(folder: Path, branch_diff: str, uncommitted: str) -> None:
    (folder / "branch.patch").write_text(branch_diff, encoding="utf-8", errors="surrogateescape")
    (folder / "uncommitted.patch").write_text(uncommitted, encoding="utf-8", errors="surrogateescape")


def capture_change(worktree: Path, base: str, folder: Path) -> tuple[list[str], str]:
    """Write the branch and uncommitted diffs into `folder`. Returns the untracked files and HEAD."""
    branch_diff, uncommitted, untracked, head = read_change(worktree, base)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        write_change(folder, branch_diff, uncommitted)
    except OSError as error:
        raise ReviewError(f"{folder}: cannot write the change: {error}", "io") from error
    return untracked, head


def launch_reviewer(
    worktree: Path,
    kind: str,
    model: str | None,
    thinking: str | None,
    request: str,
    folder: Path,
    split_from: str,
    direction: str,
    name: str,
    output: str = findings.NAME,
    also: tuple[str, ...] = (),
    store=None,
    ref: str | None = None,
) -> str:
    """Write `request` to `folder/request.md`, split a pane from `split_from` and start a sandboxed reviewer
    in it. The reviewer writes only `folder/<output>` and the files named in `also`. Returns the new pane's ID.
    Writes nothing to the start record. A pi reviewer without the pi-extensions gets a warning, in the log
    of card `ref` too."""
    try:
        (folder / "request.md").write_text(request, encoding="utf-8")
    except OSError as error:
        raise ReviewError(f"{folder}: cannot write the review request: {error}", "io") from error
    pane = herdr("pane", "split", split_from, "--direction", direction, "--cwd", str(worktree), "--no-focus")["pane"][
        "pane_id"
    ]
    prompt = (
        f"Read {folder / 'request.md'} and do the review it asks for. "
        f"Write your {'findings' if output == findings.NAME else 'result'} to {folder / output}"
        + "".join(f" and {folder / name}" for name in also)
        + " and nowhere else."
    )
    flags = pi_extensions.check(pi_extensions.REVIEWER_FLAGS, "reviewer", store, ref) if kind == "pi" else None
    # A startup prompt (such as Claude's folder trust check) waits for the user,
    # and a reviewer busy with its first message never looks ready: the worker watches it.
    try:
        herdr(
            "agent",
            "start",
            name,
            "--kind",
            kind,
            "--pane",
            pane,
            "--",
            *reviewer_arguments(kind, prompt, folder, worktree, model, thinking, browser=True, pi_flags=flags),
            tolerated=("timeout", "agent_not_ready"),
        )
    except HerdboardError:
        # A reviewer that did not start leaves no empty pane behind.
        herdr("pane", "close", pane, tolerated=("pane_not_found",))
        raise
    activity.record_pane_agent(pane, kind)
    return pane


def reviewer_arguments(
    kind: str,
    prompt: str,
    folder: Path,
    repository: Path,
    model: str | None,
    thinking: str | None,
    browser: bool = False,
    pi_flags: frozenset[str] | None = None,
) -> list[str]:
    """The reviewer's arguments after Herdr's `--`: any shell command in a sandbox that writes only `folder`,
    never `repository`, and reaches only GitHub. `pi_flags` are pi's pi-extensions flags: see
    `sandbox.pi_reviewer_options`.

    `browser` lets terminal-browser run outside the sandbox: the reviewer may check pages, HTML files
    and servers that already run. The PR writer starts without it. Codex runs terminal-browser outside
    its sandbox by a rule in the user's Codex config, so for Codex the prompt decides: the review
    request has the browser instructions, and the PR writer request forbids the browser."""
    if kind == "pi":
        options = (["--model", model] if model else []) + (["--thinking", thinking] if thinking else [])
        return [
            *sandbox.pi_reviewer_options(folder, repository, browser, hunk=False, flags=pi_flags),
            *options,
            "--",
            prompt,
        ]
    if kind == "codex":
        return [
            *sandbox.codex_reviewer_options("hb-review", folder, hunk=False),
            *start_module.agent_arguments(kind, prompt, model, thinking),
        ]
    # The prompt goes first, and --allowedTools last, because --allowedTools takes every value after it.
    return [
        prompt,
        *sandbox.claude_reviewer_options(folder, repository, browser, hunk=False),
        *(["--model", model] if model else []),
        *(["--effort", thinking] if thinking else []),
        *sandbox.claude_reviewer_tools(folder),
    ]


def findings_format(folder: Path) -> str:
    """The end of a review request: where and how to write `findings.json`."""
    return f"""Write your findings to `{folder / findings.NAME}` as one JSON object:

{findings.EXAMPLE}

{findings.RULES}

Finish writing the complete findings file before you end your turn.
Herdboard automatically delivers the findings path to the card's requesting agent after your turn ends.
You do not need to run a command or send a notification to deliver the findings. Do not wait for another prompt.
"""


def request_text(
    card,
    record,
    base: str,
    folder: Path,
    untracked: list[str],
    files: list[dict] = (),
    browser: bool = True,
    focus: str | None = None,
    history: str = "",
    prompts: Prompts | None = None,
) -> str:
    """The review request. `focus` replaces the review instruction (the `review/focus` section), as a
    factory lens does, and `history` (the earlier rounds' findings and answers of a factory run) goes before
    the findings format. The user's `review` extra directions from `prompts` (None: the defaults) go last
    before the findings format."""
    prompts = prompts or Prompts.defaults()
    extra = prompts.extra("review")
    extra_block = f"\n{extra}\n" if extra else ""
    untracked_list = "\n".join(f"- {path}" for path in untracked) or "- (none)"
    plan = next((entry for entry in files if entry["name"] == attachments.PLAN_NAME), None)
    others = [entry for entry in files if entry is not plan]
    card_files = ""
    if plan:
        card_files += f"Check that the change follows the plan that the user agreed on: `{plan['path']}`\n"
    if others:
        card_files += "The card's other attachments:\n" + "".join(f"- `{entry['path']}`\n" for entry in others)
    if card_files:
        card_files += "\n"
    body = "\n".join(card.body).strip() if card is not None else ""
    history_block = f"\n{history.strip()}\n" if history.strip() else ""
    return f"""# Review request

Card {record["ref"]}: {card.title if card is not None else record["ref"]}

{body or "(no description)"}

- Repository: `{record["worktree_path"]}`
- Branch `{record["branch"]}`, based on `{base}`
- Commits since the base: `{folder / "branch.patch"}`
- Uncommitted changes: `{folder / "uncommitted.patch"}`
- New untracked files (read them from the repository):
{untracked_list}

{card_files}{focus if focus is not None else prompts.section("review/focus")}
Check that it does what the card asks.
Read the surrounding code in the repository when you need context.
A confirmed problem names its path and line and the observable failure or the concrete code path that shows it.
You do not need to run the code to confirm a defect that the code itself shows.
Put a concern that you cannot prove under questions.
When you cannot run a test or inspect a screen, say exactly what you could not check under limits.
A limit is not a finding, and it is not a successful check.
Do not change any file in the repository.
{REVIEW_COMMAND_RULES}{BROWSER_INSTRUCTIONS if browser else ""}{history_block}{extra_block}
{findings_format(folder)}"""


def repoless_request_text(
    card, record, folder: Path, files: list[dict], browser: bool = True, prompts: Prompts | None = None
) -> str:
    """The review request of a card without a repository: its attachments. `prompts` (None: the defaults)
    gives the `review-repoless` focus and extra directions."""
    prompts = prompts or Prompts.defaults()
    extra = prompts.extra("review-repoless")
    extra_block = f"\n{extra}\n" if extra else ""
    plan = next((entry for entry in files if entry["name"] == attachments.PLAN_NAME), None)
    others = [entry for entry in files if entry is not plan]
    plan_line = (
        f"Check the attachments against the plan that the user agreed on: `{plan['path']}`\n"
        if plan
        else "The card has no plan. Check that the attachments answer the card.\n"
    )
    body = "\n".join(card.body).strip() if card is not None else ""
    listing = "".join(f"- `{entry['path']}` ({entry['size']} B)\n" for entry in others)
    return f"""# Review request

Card {record["ref"]}: {card.title if card is not None else record["ref"]}

{body or "(no description)"}

- Working folder: `{record["worktree_path"]}`
- This card has no repository: there is no branch and no diff.
- Attachments to review:
{listing}{plan_line}{prompts.section("review-repoless/focus")}
Read the files in the working folder when you need context.
Do not change any file.
Put a concern that you cannot prove under questions.
If you cannot inspect something, say so under limits.
{REVIEW_COMMAND_RULES}{BROWSER_INSTRUCTIONS if browser else ""}{extra_block}
{findings_format(folder)}"""


class AgentReviewer(Reviewer):
    def __init__(self, store, directory, writer=None, config_file: Path | None = None):
        super().__init__(store, directory, writer=writer, config_file=config_file)

    def request(self, ref, reviewer=None, model=None, thinking=None, then_hunk=False):
        if reviewer is not None and reviewer not in AGENTS:
            raise ReviewError("The reviewer must be claude, pi or codex", "usage")
        if model is not None and (not model or any(ch.isspace() for ch in model)):
            raise ReviewError("The model must be one name, such as sonnet or zai/glm-5.3", "usage")
        if thinking is not None and thinking not in THINKING_LEVELS:
            raise ReviewError(f"Thinking must be one of {', '.join(THINKING_LEVELS)}", "usage")
        card, ref, key, record = self._started(ref)
        if record.get("mode") == NEW_REPO:
            raise ReviewError(
                f"{ref} has no repository yet: `herdboard start {ref}` creates it. Start the card, then review it.",
                "not_started",
            )
        # The factory module imports this one.
        from .factory import refuse_while_running

        refuse_while_running(ref, "an agent review")
        if then_hunk and record.get("mode") == REPOLESS:
            raise ReviewError(
                f"{ref} has no repository, so Hunk cannot open. Use `herdboard review {ref} --agent`.", "no_repository"
            )
        builder = record.get("agent") or self.config.start_agent
        kind = reviewer or REVIEWERS[builder]
        if model is None and kind == builder:
            # A reviewer of the builder's kind takes the other model of the build model's pair.
            built = record.get("model")
            if built is None and builder == "pi":
                # A pi start without a model runs the model that `agent_model` resolves, and records None.
                built = start_module.agent_model(self.config, None)
            model = paired_model(self.config, built)
        levels = thinking_levels(kind)
        if thinking is not None and thinking not in levels:
            raise ReviewError(f"Thinking must be one of {', '.join(levels)}", "usage")
        if kind == "pi":
            # One model for the launch and for its level, as start and plan do.
            model = start_module.agent_model(self.config, model)
            thinking = start_module.thinking_level(self.config, model, thinking)
        elif thinking is None and self.config.start_thinking in levels:
            thinking = self.config.start_thinking
        persist = self._persister(key, record)
        with _lock(".start-" + safe_key(key) + ".lock"):
            running = start_module.nested_state(record, "agent_review")
            # A review whose reviewer is gone, after a worker that died, does not block a new one.
            if running and _reviewer_status(running["pane_id"]) is not None:
                raise ReviewError(f"An agent review of {ref} still runs in pane {running['pane_id']}", "review_running")
            worktree = Path(record["worktree_path"])
            # Read before the review folder exists, so a failure leaves no folder behind.
            files = attachments.listing(self.config, ref)
            if record.get("mode") == REPOLESS:
                reviewed = [entry for entry in files if entry["name"] != attachments.PLAN_NAME]
                if not reviewed:
                    raise ReviewError(
                        f"{ref} has no attachments to review; ask its agent to write its "
                        "result to the attachments first",
                        "nothing_to_review",
                    )
                branch_diff = uncommitted = ""
                untracked = []
                head = None
            else:
                # A record from before bases were recorded compares with the branch upstream, as merge does.
                base = record.get("base") or "@{upstream}"
                try:
                    branch_diff, uncommitted, untracked, head = read_change(worktree, base)
                except ReviewError as error:
                    if error.code != "nothing_to_review":
                        raise
                    raise ReviewError(
                        f"{ref} has no commits since {base} and no uncommitted changes", "nothing_to_review"
                    ) from None
            # The review runs in the background: the user stays where they are.
            self._ready_agent(card, ref, key, record, persist, focus=False)
            if card is None:
                # A Linear issue is read here, so the request names the issue and its description.
                card = start_module.fetch_linear_card(self.writer, self.config, ref)
            reviews = state_dir() / "reviews"
            try:
                reviews.mkdir(parents=True, exist_ok=True)
                folder = Path(
                    tempfile.mkdtemp(prefix=f"{safe_key(key)}-{time.strftime('%Y%m%d-%H%M%S')}-", dir=reviews)
                )
                prompts = for_card(self.store, self.config_file, card, record.get("checkout"))
                if record.get("mode") == REPOLESS:
                    request = repoless_request_text(card, record, folder, files, browser=True, prompts=prompts)
                else:
                    write_change(folder, branch_diff, uncommitted)
                    request = request_text(card, record, base, folder, untracked, files, browser=True, prompts=prompts)
            except OSError as error:
                raise ReviewError(f"{reviews}: cannot write the review request: {error}", "io") from error
            pane = launch_reviewer(
                worktree,
                kind,
                model,
                thinking,
                request,
                folder,
                record["pane_id"],
                "right",
                f"hb-{ref.lower()}-review",
                store=self.store,
                ref=ref,
            )
            record["agent_review"] = {
                "folder": str(folder),
                "pane_id": pane,
                "kind": kind,
                "model": model,
                "then_hunk": then_hunk,
                "head": head,
            }
            # A new review replaces the last one, also when it fails.
            record.pop("agent_reviewed", None)
            persist()
            # The worker reads the review from here: the start record is gone once the card is finished.
            (folder / "review.json").write_text(json.dumps(record["agent_review"]), encoding="utf-8")
        log_use(self.store, ref, prompts)
        activity.append(self.store, ref, f"Agent review started: {kind}{f' ({model})' if model else ''}.", "herdboard")
        config = ["--config", str(self.config_file)] if self.config_file else []
        try:
            start_worker([*config, "review-wait", ref, "--folder", str(folder)], folder / "worker.log")
        except OSError as error:
            # Without the worker nobody closes the reviewer, and its record would block the next review.
            costs.capture(self.store, ref)
            herdr("pane", "close", pane, tolerated=("pane_not_found",))
            _forget(ref, folder)
            activity.append(self.store, ref, f"Agent review failed: the worker did not start: {error}", "herdboard")
            raise ReviewError(f"The agent review worker did not start: {error}", "worker_failed") from error
        return {
            "ref": ref,
            "reviewer": kind,
            "model": model,
            "pane_id": pane,
            "folder": str(folder),
            "then_hunk": then_hunk,
        }


def _reviewer_status(pane: str) -> str | None:
    found = herdr("agent", "get", pane, tolerated=("agent_not_found", "pane_not_found"))
    return found["agent"].get("agent_status") if found else None


class OutputWatch:
    """Watch a reviewer's pane until the reviewer leaves a valid output file.

    `validate(path)` returns the problems of the file, and none for a valid one. A reviewer that ends its
    turn with an invalid file, or with no file after Herdr saw it working, gets one repair prompt with the
    problems. A second failure fails it. Herdr can report idle before a reviewer starts its first message,
    so a missing file needs the working status first."""

    def __init__(self, pane: str, path: Path, validate: Callable[[Path], list[str]], role: str):
        self.pane, self.path, self.validate, self.role = pane, path, validate, role
        self.seen = self.worked = self.repaired = False
        # The file's size and time when the repair prompt went out: a change means a new answer.
        self.before_repair = None

    def _stamp(self):
        try:
            found = self.path.stat()
        except OSError:
            return None
        return (found.st_size, found.st_mtime_ns)

    def poll(self) -> bool | str:
        """True for a valid file, False while the reviewer works, else the reason that it failed."""
        status = _reviewer_status(self.pane)
        # Herdr can take a moment to detect a new agent, so only a reviewer that was seen can stop.
        self.seen = self.seen or status is not None
        self.worked = self.worked or status == "working"
        if status not in (None, "idle", "done"):
            return False
        if self.repaired and status is not None and not self.worked and self._stamp() == self.before_repair:
            return False  # The reviewer has not taken up the repair prompt yet.
        if self.path.exists():
            problems = self.validate(self.path)
            if not problems:
                return True
            if status is None and not self.seen:
                return False  # A reviewer that Herdr has not detected yet may still write the file.
            return self._repair(problems, status)
        if self.seen and status is None:
            return f"The {self.role} stopped before it wrote {self.path}"
        if self.worked:
            return self._repair([f"{self.path} does not exist."], status)
        return False

    def _repair(self, problems: list[str], status: str | None) -> bool | str:
        """Send the one repair prompt and return False, or return the failure when the repair was sent."""
        # The problems quote the agent's own file: a control character, such as NUL, cannot go into a
        # command argument, and Herdr rejects line breaks.
        listed = "".join(ch if ch.isprintable() else " " for ch in " ".join(problems))
        if len(listed) > REPAIR_LIMIT:
            listed = listed[:REPAIR_LIMIT] + " (more problems cut)"
        if self.repaired or status is None:
            if not self.path.exists():
                return f"The {self.role} wrote no {self.path.name}, also after a repair prompt"
            again = ", also after a repair prompt" if self.repaired else ""
            return f"The {self.role} wrote an invalid {self.path.name}{again}: {listed}"
        message = (
            f"Your {self.path.name} at {self.path} is not valid: {listed} "
            f"Write it again with every problem fixed, in the format that {self.path.parent / 'request.md'} "
            "gives. Write it before you end your turn. Do not wait for another prompt."
        )
        # The stamp comes first: a reviewer can rewrite the file before the prompt call returns.
        before = self._stamp()
        try:
            herdr("agent", "prompt", self.pane, message)
        except HerdboardError as error:
            return f"The repair prompt did not reach the {self.role}: {error}"
        self.repaired, self.worked, self.before_repair = True, False, before
        return False


def _wait_for_findings(path: Path, pane: str, kind: str) -> findings.Findings:
    deadline = time.monotonic() + REVIEW_TIMEOUT_SECONDS
    watch = OutputWatch(pane, path, findings.problems_of, f"{kind} reviewer")
    while True:
        result = watch.poll()
        if result is True:
            try:
                return findings.load(path)
            except findings.FindingsError as error:
                raise ReviewError(f"The {kind} reviewer's {path.name} changed: {error}", "review_failed") from None
        if result:
            raise ReviewError(result, "review_failed")
        if time.monotonic() >= deadline:
            raise ReviewError(
                f"The {kind} review did not finish in {REVIEW_TIMEOUT_SECONDS // 60} minutes", "review_failed"
            )
        time.sleep(POLL_SECONDS)


def _forget(ref: str, folder: Path, reviewed: dict | None = None) -> dict | None:
    """Remove only this review, returning the start record when it is still the current review.
    Return None when the card is gone or another review replaced this one.
    With `reviewed`, save it as the card's last agent review: its HEAD commit and findings.

    A late worker must not clear a retry's review from the card's start record.
    """
    path = state_dir() / "starts.json"
    with _lock(wait=2):
        found = find_record(ref)
        if found is None:
            return None
        key, record = found
        running = start_module.nested_state(record, "agent_review")
        if not running or Path(running["folder"]) != folder:
            return None
        records = _read(path)
        record.pop("agent_review", None)
        if reviewed is not None:
            record["agent_reviewed"] = reviewed
        records[key] = record
        _write(path, records)
        return record


def wait(store, ref, folder: Path, writer=None, config_file: Path | None = None) -> int:
    """The background worker: wait for the findings and deliver them. Returns the exit code."""
    try:
        review = json.loads(read_text_regular(Path(folder) / "review.json", encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"herdboard: cannot read the agent review in {folder}: {error}", file=sys.stderr)
        return 1
    folder, pane, kind = Path(folder), review["pane_id"], review["kind"]
    path = folder / findings.NAME
    try:
        found = _wait_for_findings(path, pane, kind)
        error = None
    except HerdboardError as failure:
        found, error = None, failure
    # Herdr loses the reviewer's cost token with its pane.
    costs.capture(store, ref)
    try:
        herdr("pane", "close", pane, tolerated=("pane_not_found",))
    except HerdboardError as failure:
        print(f"herdboard: cannot close the reviewer pane {pane}: {failure}", file=sys.stderr)
    # Only ready findings make the card reviewed; a review from before heads were saved has none.
    reviewed = {"head": review["head"], "findings": str(path)} if error is None and review.get("head") else None
    record = _forget(ref, folder, reviewed)
    if record is None:
        return 0  # The card was finished or another review replaced this one during the review.
    delivery_error = None
    counts = f"{found.confirmed} problems, {len(found.questions)} questions" if found else ""
    if error is None:
        activity.append(store, ref, f"Agent review by {kind} done: {counts}. {path}", "herdboard")
        message = (
            f"An agent review of this card by {kind} is ready: {path}. Read it. "
            "It is JSON: problems are confirmed problems, questions are concerns that the reviewer cannot prove, "
            f"and limits are what the reviewer could not check. {findings.NUMBERING} "
            "Answer with one table: | # | Description | Severity | Agree/Disagree | Reasoning |. "
            "Give one row for each finding, with its number in #. "
            "In Description, describe the finding briefly in your own words: say what the problem is. "
            "Do not give only the finding's name or number. "
            "In Severity, give the reviewer's severity, or question for a question. "
            "In Reasoning, say why you agree or disagree. "
            f"Record your answer with {start_module.herdboard_command(config_file)} log {ref}. "
            "Do not change any code. Wait for the user to decide what to fix."
        )
        timeout_ms = REVIEW_TIMEOUT_SECONDS * 1000
        try:
            result = start_module.command(
                [
                    os.environ.get("HERDR_BIN_PATH") or "herdr",
                    "agent",
                    "wait",
                    record["pane_id"],
                    "--until",
                    "idle",
                    "--until",
                    "done",
                    "--timeout",
                    str(timeout_ms),
                ],
                timeout=REVIEW_TIMEOUT_SECONDS + 60,
            )
            if result.returncode:
                raise ReviewError(
                    f"Waiting for the card's agent failed: {result.stderr or result.stdout}", "delivery_failed"
                )
            herdr("agent", "prompt", record["pane_id"], message)
        except (HerdboardError, OSError, subprocess.TimeoutExpired) as failure:
            print(f"herdboard: cannot prompt the card's agent: {failure}", file=sys.stderr)
            delivery_error = failure
            activity.append(store, ref, f"Agent review delivery failed: {path}. {failure}", "herdboard")
    else:
        print(f"herdboard: {error}", file=sys.stderr)
        activity.append(store, ref, f"Agent review failed: {error}", "herdboard")
    if review.get("then_hunk"):
        try:
            Reviewer(store, record["checkout"], writer=writer, config_file=config_file).review(ref)
        except HerdboardError as failure:
            print(f"herdboard: cannot open Hunk: {failure}", file=sys.stderr)
            activity.append(store, ref, f"Hunk did not open after the agent review: {failure}", "herdboard")
    if delivery_error is not None:
        _notify(f"Agent review of {ref} delivery failed", f"{path}. {delivery_error}")
        return 1
    if error is None:
        _notify(f"Agent review of {ref} done", f"{counts}. {path}")
        return 0
    _notify(f"Agent review of {ref} failed", str(error))
    return 1
