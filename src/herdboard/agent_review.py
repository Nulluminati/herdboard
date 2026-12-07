"""Have a second agent review a started card's work, then give its findings to the card's agent.

The reviewer runs in a split next to the card's agent. It can read the repository and write
only its findings. A background worker waits for the findings, closes the reviewer pane,
logs the result and prompts the card's agent, which answers and waits for the user.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from . import activity, attachments, pi_extensions, sandbox
from . import start as start_module
from .config import AGENTS, LENSES, THINKING_LEVELS, paired_model, thinking_levels
from .model import HerdboardError
from .review import Reviewer, ReviewError
from .start import NEW_REPO, REPOLESS, _lock, _read, _write, find_record, herdr, safe_key, state_dir
from .start import notify as _notify

REVIEWERS = {"claude": "pi", "pi": "codex", "codex": "claude"}
# A review of a large change can take long; the worker gives up after this.
REVIEW_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 5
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
    output: str = "findings.md",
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
        f"Write your {'findings' if output == 'findings.md' else 'result'} to {folder / output}"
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


# The review instruction of a card review. A factory lens replaces it with its own focus.
DEFAULT_FOCUS = "Review this change for bugs, security problems and missing tests."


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
) -> str:
    """The review request. `focus` replaces the default review instruction, and `history` (the earlier
    rounds' findings and answers of a factory run) goes before the findings format."""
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

{card_files}{focus or DEFAULT_FOCUS}
Check that it does what the card asks.
Read the surrounding code in the repository when you need context.
A confirmed problem cites path:line and the observable failure or the concrete code path that shows it.
You do not need to run the code to confirm a defect that the code itself shows.
Put a concern that you cannot prove under Risks and questions.
When you cannot run a test or inspect a screen, say exactly what you could not check under Verification limits.
A limit is not a finding, and it is not a successful check.
Do not change any file in the repository.
{REVIEW_COMMAND_RULES}{BROWSER_INSTRUCTIONS if browser else ""}{history_block}
Write your findings to `{folder / "findings.md"}` in this format:

    ## Confirmed problems
    - [high|medium|low] path:line: problem. Suggested fix.

    ## Risks and questions
    - path:line: concern.

    ## Verification limits
    - What you could not check, and why.

If you find nothing, write "No findings."
Finish writing the complete findings file before you end your turn.
Herdboard automatically delivers the findings path to the card's requesting agent after your turn ends.
You do not need to run a command or send a notification to deliver the findings. Do not wait for another prompt.
"""


def repoless_request_text(card, record, folder: Path, files: list[dict], browser: bool = True) -> str:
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
{listing}{plan_line}Look for correctness, gaps, unsupported claims and missing steps.
Read the files in the working folder when you need context.
Do not change any file.
{REVIEW_COMMAND_RULES}{BROWSER_INSTRUCTIONS if browser else ""}
Write your findings to `{folder / "findings.md"}` in this format:

    ## Confirmed problems
    - [high|medium|low] path:line: problem. Suggested fix.

    ## Risks and questions
    - path:line: concern.

If you find nothing, write "No findings."
Finish writing the complete findings file before you end your turn.
Herdboard automatically delivers the findings path to the card's requesting agent after your turn ends.
You do not need to run a command or send a notification to deliver the findings. Do not wait for another prompt.
If you cannot inspect something, state that limit in the findings.
"""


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
            running = record.get("agent_review")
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
                if record.get("mode") == REPOLESS:
                    request = repoless_request_text(card, record, folder, files, browser=True)
                else:
                    write_change(folder, branch_diff, uncommitted)
                    request = request_text(card, record, base, folder, untracked, files, browser=True)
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
        activity.append(self.store, ref, f"Agent review started: {kind}{f' ({model})' if model else ''}.", "herdboard")
        config = ["--config", str(self.config_file)] if self.config_file else []
        try:
            start_worker([*config, "review-wait", ref, "--folder", str(folder)], folder / "worker.log")
        except OSError as error:
            # Without the worker nobody closes the reviewer, and its record would block the next review.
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


# The headings of a findings file, as `heading_text` gives them.
FINDINGS_HEADINGS = {"confirmed problems", "risks and questions", "verification limits"}


def _reviewer_status(pane: str) -> str | None:
    found = herdr("agent", "get", pane, tolerated=("agent_not_found", "pane_not_found"))
    return found["agent"].get("agent_status") if found else None


def _wait_for_findings(findings: Path, pane: str, kind: str) -> None:
    deadline = time.monotonic() + REVIEW_TIMEOUT_SECONDS
    seen = False
    while True:
        status = _reviewer_status(pane)
        # Herdr can take a moment to detect a new agent, so only a reviewer that was seen can stop.
        seen = seen or status is not None
        if findings.exists() and status in (None, "idle", "done"):
            return
        if seen and status is None:
            raise ReviewError(f"The {kind} reviewer stopped before it wrote {findings}", "review_failed")
        if time.monotonic() >= deadline:
            raise ReviewError(
                f"The {kind} review did not finish in {REVIEW_TIMEOUT_SECONDS // 60} minutes", "review_failed"
            )
        time.sleep(POLL_SECONDS)


# A byte order mark: an editor that writes "UTF-8 with BOM" puts this mark first. It is valid UTF-8,
# so a read keeps it as the first character of the first line. herdboard ignores it, as it ignores `#`.
BOM = "\ufeff"


def heading_text(line: str) -> str:
    """A heading's text without its `#`s, a byte order mark, `*` or `_` emphasis, spaces, trailing colon or case.

    `## Confirmed problems:`, `# Confirmed problems` and `**Confirmed problems**` all give `confirmed problems`."""
    return line.strip().lstrip("#" + BOM).strip(" \t*_").rstrip(":").strip(" \t*_").casefold()


# The marks that may follow a findings section's name in a heading: `## Confirmed problems.`.
_HEADING_SUFFIXES = " (:-,.,!?;\u2013\u2014"
# The marks that may end a plain line after the name. More words after the name make it prose.
_PLAIN_SUFFIXES = (".", ",", "!", "?", ";")


def opens_heading(line: str, heading: str) -> bool:
    """True when a heading line names the `heading` section, alone or with more words after it.

    `## Confirmed problems (2)`, `## Confirmed problems found` and `## Confirmed problems, must fix`
    all open "Confirmed problems". A trailing `.,!?;` after the name does not get in the way."""
    text, name = heading_text(line), heading.casefold()
    return text == name or text.startswith(tuple(name + mark for mark in _HEADING_SUFFIXES))


def opens_alone(line: str, heading: str) -> bool:
    """True when a plain line is the `heading` name alone, or the name with one trailing mark.

    `Verification limits` and `Verification limits.` are headings. A wrapped line with more words,
    such as `Confirmed problems from round 1 may return.`, is prose: it stays inside its section."""
    text, name = heading_text(line), heading.casefold()
    return text == name or (text.startswith(name) and text[len(name) :] in _PLAIN_SUFFIXES)


def _names_findings(line: str) -> bool:
    return any(opens_heading(line, heading) for heading in FINDINGS_HEADINGS)


def _marked(line: str) -> bool:
    """True for a line that carries a heading's mark: a `#`, or bold or italic emphasis.

    A `* ` list mark is a bullet, not emphasis: a finding that starts with a section name is no heading."""
    text = line.lstrip()
    return text.startswith(("#", "**", "__", "*", "_")) and not text.startswith("* ")


def is_section_heading(line: str) -> bool:
    """A section boundary: a `## ` heading, a findings section's heading at any level or in bold,
    or a lens's `# <lens>` heading in a merged round file.

    A plain line is a heading only as a findings name alone or with one trailing mark, so a wrapped
    detail line `Confirmed problems from round 1 may return.` stays inside its section.
    A `#` note, a `### Detail` line and a bold note stay inside their section too."""
    line = line.lstrip(BOM)
    if line.startswith("## "):
        return True
    if line.startswith("# "):
        words = line[2:].split()
        return (bool(words) and words[0] in LENSES) or _names_findings(line)
    if _marked(line):
        return _names_findings(line)
    return any(opens_alone(line, heading) for heading in FINDINGS_HEADINGS)


# A list item: optional indentation, a `-`, `*` or `+` mark or a number with `.` or `)`, then a space.
_LIST_ITEM = re.compile(r"([ \t]*)(?:[-*+]|\d+[.)])[ \t]+(.*)")


def list_item(line: str) -> tuple[int, str] | None:
    """The indentation and text of a list item line. None for another line.

    The indentation counts columns, as Markdown does: a tab advances to the next multiple of 4, so a tab
    and four spaces are one level. The text comes from the original line, so its tabs stay as they are.
    `**Note**` and `*Note:*` are emphasis, not list items: a list mark needs a space after it."""
    match = _LIST_ITEM.fullmatch(line)
    if match is None:
        return None
    expanded = line.expandtabs(4)
    return (len(expanded) - len(expanded.lstrip(" ")), match.group(2))


class FindingBullets:
    """Picks the findings out of the list items of one section.

    The first item sets the list's level. A deeper item is a detail of the finding above it, not a finding.
    A reviewer may indent the whole list, or number it, so the level is not always 0."""

    def __init__(self) -> None:
        self.level: int | None = None

    def is_finding(self, line: str) -> bool:
        item = list_item(line)
        if item is None:
            return False
        if self.level is None:
            self.level = item[0]
        return item[0] <= self.level and not is_none_bullet(line)


def is_none_bullet(line: str) -> bool:
    """A reviewer may write "- None." in an empty section. It is not a finding.

    The word can be in `*` or `_` emphasis: `- **None.**`, `- **None**.` and `- _none_` are the same bullet.
    Any list mark is the same: `* None.` and `1. None.` are none bullets too."""
    item = list_item(line)
    text = item[1] if item else line[2:]
    return text.strip(" \t*_").rstrip(".").strip(" \t*_").casefold() == "none"


def _fence(line: str) -> str | None:
    """The fence that opens a code block on this line: three or more backticks or tildes. None for another line."""
    text = line.strip().lstrip(BOM)
    for mark in ("`", "~"):
        fence = text[: len(text) - len(text.lstrip(mark))]
        # Backticks after a backtick fence make the line inline code, not a fence.
        if len(fence) >= 3 and not (mark == "`" and "`" in text[len(fence) :]):
            return fence
    return None


def _closes(line: str, fence: str) -> bool:
    """True for a line of only the fence's character, at least as long as the fence."""
    text = line.strip()
    return len(text) >= len(fence) and not text.strip(fence[0])


def open_fence(text: str) -> str | None:
    """The fence that the text leaves open at its end, else None.

    In one text, a fence that never closes hides no finding. But lens texts merge into one findings file,
    where a lens's open fence would run to the next lens's closing fence and hide everything between,
    the next lens's findings included."""
    open_fence = None
    for line in text.splitlines():
        if open_fence is None:
            open_fence = _fence(line)
        elif _closes(line, open_fence):
            open_fence = None
    return open_fence


def close_open_fence(text: str) -> str:
    """The text with a closing line for the fence that it leaves open at its end."""
    fence = open_fence(text)
    return f"{text}\n{fence}" if fence else text


def unfenced_lines(text: str) -> Iterator[str]:
    """The lines of a findings text that are outside its fenced code blocks.

    A diff or a shell result in a code block has `- ` and `#` lines that are not findings or headings.
    A fence that never closes opens no code block, so it hides no finding."""
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        fence = _fence(lines[index])
        close = fence and next((i for i in range(index + 1, len(lines)) if _closes(lines[i], fence)), None)
        if close:
            index = close + 1
            continue
        yield lines[index]
        index += 1


def _count_findings(findings: Path) -> int:
    """The list items of the findings, at each section's list level.

    The lines under Verification limits, a "- None." line and a nested detail line are not findings."""
    count, limits, bullets = 0, False, FindingBullets()
    for line in unfenced_lines(findings.read_text(encoding="utf-8", errors="replace")):
        if is_section_heading(line):
            limits, bullets = opens_heading(line, "Verification limits"), FindingBullets()
            continue
        if not limits and bullets.is_finding(line):
            count += 1
    return count


def _forget(ref: str, folder: Path, reviewed: dict | None = None) -> dict | None:
    """Remove only this review, returning the start record (None when it is gone).
    With `reviewed`, save it as the card's last agent review: its HEAD commit and findings.

    A late worker must not clear a retry's review from the card's start record.
    """
    path = state_dir() / "starts.json"
    with _lock(wait=2):
        found = find_record(ref)
        if found is None:
            return None
        key, record = found
        running = record.get("agent_review")
        if not running or Path(running["folder"]) != folder:
            return record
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
        review = json.loads((Path(folder) / "review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"herdboard: cannot read the agent review in {folder}: {error}", file=sys.stderr)
        return 1
    folder, pane, kind = Path(folder), review["pane_id"], review["kind"]
    findings = folder / "findings.md"
    try:
        _wait_for_findings(findings, pane, kind)
        error = None
    except HerdboardError as failure:
        error = failure
    try:
        herdr("pane", "close", pane, tolerated=("pane_not_found",))
    except HerdboardError as failure:
        print(f"herdboard: cannot close the reviewer pane {pane}: {failure}", file=sys.stderr)
    # Only ready findings make the card reviewed; a review from before heads were saved has none.
    reviewed = {"head": review["head"], "findings": str(findings)} if error is None and review.get("head") else None
    record = _forget(ref, folder, reviewed)
    if record is None:
        return 0  # The card was finished during the review.
    delivery_error = None
    if error is None:
        activity.append(
            store, ref, f"Agent review by {kind} done: {_count_findings(findings)} findings. {findings}", "herdboard"
        )
        message = (
            f"An agent review of this card by {kind} is ready: {findings}. Read it. "
            "Answer with one table: | # | Description | Severity | Agree/Disagree | Reasoning |. "
            "Give one row for each finding. "
            "In Description, describe the finding briefly in your own words: say what the problem is. "
            "Do not give only the finding's name or number. "
            "In Severity, give the reviewer's severity, or question for a risk or question. "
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
            activity.append(store, ref, f"Agent review delivery failed: {findings}. {failure}", "herdboard")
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
        _notify(f"Agent review of {ref} delivery failed", f"{findings}. {delivery_error}")
        return 1
    if error is None:
        _notify(f"Agent review of {ref} done", f"{_count_findings(findings)} findings. {findings}")
        return 0
    _notify(f"Agent review of {ref} failed", str(error))
    return 1
