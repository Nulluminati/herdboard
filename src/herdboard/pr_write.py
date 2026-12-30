"""Have an agent write a card's pull request title and description, then open the pull request as a draft.

The card's agent writes when it still runs, since it knows the work. Otherwise a read-only writer agent
starts in a split. A background worker waits for the text, pushes the branch and runs `gh`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

from . import activity, costs, merge, pi_extensions
from . import start as start_module
from .agent_review import _notify, _reviewer_status, reviewer_arguments, start_worker
from .config import thinking_levels
from .files import NotRegularFile, is_regular, open_regular, read_text_regular
from .model import HerdboardError, commit_type
from .prompts import Prompts, for_card, log_use
from .start import Starter, _lock, _read, _write, agent_live, find_record, herdr, safe_key, state_dir, text_state

# Writing a description takes minutes; the worker gives up after this.
WRITE_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 5
# The folders where GitHub looks for pull request templates; "" is the repository root.
TEMPLATE_FOLDERS = ("", ".github", "docs")


def find_templates(worktree: Path) -> list[Path]:
    """The pull request templates in the places GitHub reads, with names in any case."""
    found = []
    for folder in TEMPLATE_FOLDERS:
        base = worktree / folder if folder else worktree
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            name = entry.name.lower()
            if entry.is_file() and name == "pull_request_template.md":
                found.append(entry)
            elif entry.is_dir() and name == "pull_request_template":
                found += sorted(p for p in entry.iterdir() if p.is_file() and p.suffix.lower() == ".md")
    return found


def card_text(card) -> tuple[str, str]:
    """The card's title and description, without board markup."""
    return card.title, "\n".join(card.body).strip()


def request_text(
    card,
    ref: str,
    data: dict,
    folder: Path,
    templates: list[Path],
    entries: list[dict],
    command: str,
    prompts: Prompts | None = None,
) -> str:
    """The writer's request. `prompts` (None: the defaults) gives the title guide, the format for a repository
    without a template, and the user's extra directions at the end."""
    prompts = prompts or Prompts.defaults()
    title, description = card_text(card)
    log = "\n".join(f"- {e['time']} · {e['author']} · {e['message']}" for e in entries) or "- (none)"
    if len(templates) == 1:
        template = f"Follow the template `{templates[0]}`: the same headings in the same order."
    elif templates:
        listed = "\n".join(f"- `{path}`" for path in templates)
        template = f"Pick the template that fits, and follow it: the same headings in the same order.\n{listed}"
    else:
        default_format = prompts.section("pr-description/format")
        template = f"The repository has no template. Use this format:\n\n{default_format}\n"
    kind = f"- The card is a {card.type}: the title type is `{commit_type(card.type)}`.\n" if card.type else ""
    extra = prompts.extra("pr-description")
    extra_block = f"\n{extra}\n" if extra else ""
    return f"""# Pull request description

Write the title and description of a pull request for this work.

Task: {title}

{description or "(no description)"}

- Repository: `{data["worktree"]}`
- Branch `{data["branch"]}`, into `{data["base"]}`
- The change: `{folder / "branch.patch"}`

Notes recorded during the work:
{log}

Write `{folder / "pr.md"}`. Its first line is the title. The rest is the description.

- The title follows this guide, whatever the style of the repository:

{prompts.section("pr-description/title")}
{kind}
- {template}
- Keep it short. Write plain prose. Use the `humanizer` skill if you have it.
- Explain why the change exists, not only what changed. Do not list the changed files.
- Describe only the testing that the notes or the change show. Do not claim checks you did not run or see.
  When nothing shows testing, say that the change has no tests.
- Do not name the tools, the agent or the task card. Do not add a Linear link.
- Do not run `gh`, push, or change any file other than `{folder / "pr.md"}`.
- Do not run the project's code, tests or builds. Do not start a server. Do not use `terminal-browser`.
- To change the description after the pull request opens, edit `{folder / "pr.md"}` and run
  `{command} pr-sync {ref}`.
{extra_block}"""


def prompt_text(folder: Path, ref: str, command: str) -> str:
    """The writer's prompt. `command` runs this herdboard, as `start.herdboard_command` gives it."""
    return (
        f"Write the pull request title and description for this work. Read {folder / 'request.md'} "
        f"and follow it. Write the result to {folder / 'pr.md'} and nowhere else. "
        f"To change the description after the pull request opens, edit {folder / 'pr.md'} "
        f"and run `{command} pr-sync {ref}`. "
        "Do not run gh, push, or change code. Do not run the project's code, tests or builds. "
        "Do not use terminal-browser."
    )


def check_running(ref: str, record: dict) -> None:
    """Stop when an agent still writes this card's description. A gone or timed-out writer does not count."""
    running = start_module.nested_state(record, "pr_write")
    if not running:
        return
    if time.time() - running.get("started", 0) > WRITE_TIMEOUT_SECONDS + 60:
        return
    if _reviewer_status(running["pane_id"]) is not None:
        raise merge.MergeError(
            f"An agent still writes the pull request description of {ref} in pane {running['pane_id']}", "pr_writing"
        )


def request(merger, card, ref, key, record, worktree: Path, base: str, rewrite_url: str | None, persist) -> dict:
    """Ask an agent for the description, store the request, and start the worker. The caller holds the lock."""
    config = merger.config
    data = {"worktree": str(worktree), "branch": record["branch"], "base": base}
    entries = activity.read(config, ref)
    requests = state_dir() / "prs"
    command = start_module.herdboard_command(merger.config_file)
    try:
        patch = merge._git(worktree, "--no-optional-locks", "diff", f"{base}...HEAD").stdout
        requests.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f"{safe_key(key)}-{time.strftime('%Y%m%d-%H%M%S')}-", dir=requests))
        (folder / "branch.patch").write_text(patch, encoding="utf-8", errors="surrogateescape")
        prompts = for_card(merger.store, merger.config_file, card, record.get("checkout"))
        (folder / "request.md").write_text(
            request_text(card, ref, data, folder, find_templates(worktree), entries, command, prompts),
            encoding="utf-8",
        )
    except OSError as error:
        raise merge.MergeError(f"{requests}: cannot write the pull request request: {error}", "io") from error
    starter = Starter(merger.store, merger.directory, writer=merger.writer, config_file=merger.config_file)
    record.update(starter._workspace(Path(record["checkout"]), record["branch"], record))
    persist()
    kind = record.get("agent") or config.start_agent
    if agent_live(record):
        pane, own, writer = record["pane_id"], False, "the card's agent"
    else:
        pane = None
        try:
            pane = herdr(
                "pane", "split", record["pane_id"], "--direction", "right", "--cwd", str(worktree), "--no-focus"
            )["pane"]["pane_id"]
            model = config.start_model if kind == config.start_agent else None
            thinking = config.start_thinking if config.start_thinking in thinking_levels(kind) else None
            flags = (
                pi_extensions.check(pi_extensions.REVIEWER_FLAGS, "reviewer", merger.store, ref)
                if kind == "pi"
                else None
            )
            # A startup prompt waits for the user, and a busy writer never looks ready: the worker watches it.
            herdr(
                "agent",
                "start",
                f"hb-{ref.lower()}-pr",
                "--kind",
                kind,
                "--pane",
                pane,
                "--",
                *reviewer_arguments(
                    kind, prompt_text(folder, ref, command), folder, worktree, model, thinking, pi_flags=flags
                ),
                tolerated=("timeout", "agent_not_ready"),
            )
            activity.record_pane_agent(pane, kind)
        except HerdboardError:
            # A writer that did not start leaves no empty pane and no request folder behind.
            try:
                if pane is not None:
                    herdr("pane", "close", pane, tolerated=("pane_not_found",))
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            raise
        own, writer = True, f"a {kind} writer agent"
    data.update(
        folder=str(folder),
        pane_id=pane,
        kind=kind,
        own_pane=own,
        rewrite_url=rewrite_url,
        linear_url=card.url if card.source == "linear" else None,
        started=time.time(),
    )
    record["pr_write"] = data
    persist()
    # The worker reads the request from here: the start record is gone once the card is finished.
    (folder / "pr_write.json").write_text(json.dumps(data), encoding="utf-8")
    log_use(merger.store, ref, prompts)
    activity.append(merger.store, ref, f"PR description requested from {writer}.", "herdboard")
    config_file = ["--config", str(merger.config_file)] if merger.config_file else []
    try:
        start_worker([*config_file, "pr-wait", ref, "--folder", str(folder)], folder / "worker.log")
    except OSError as error:
        # Without the worker nobody closes the writer, and its record would block the next request.
        if own:
            costs.capture(merger.store, ref)
            herdr("pane", "close", pane, tolerated=("pane_not_found",))
        _settle(ref)
        activity.append(merger.store, ref, f"PR not opened: the worker did not start: {error}", "herdboard")
        raise merge.MergeError(f"The pull request worker did not start: {error}", "worker_failed") from error
    return {"writer": writer, "pane_id": pane, "folder": str(folder)}


def _wait_for_text(path: Path, pane: str, who: str) -> None:
    deadline = time.monotonic() + WRITE_TIMEOUT_SECONDS
    seen = False
    while True:
        status = _reviewer_status(pane)
        # Herdr can take a moment to detect a new agent, so only a writer that was seen can stop.
        seen = seen or status is not None
        if is_regular(path) and status in (None, "idle", "done"):
            return
        if seen and status is None:
            raise merge.MergeError(f"The {who} stopped before it wrote {path}", "pr_failed")
        if time.monotonic() >= deadline:
            raise merge.MergeError(f"The {who} did not finish in {WRITE_TIMEOUT_SECONDS // 60} minutes", "pr_failed")
        time.sleep(POLL_SECONDS)


def parse(text: str, linear_url: str | None) -> tuple[str, str]:
    """The title (the first line, without a heading mark) and the body, with the Linear link at its end."""
    lines = text.strip().splitlines()
    title = lines[0].lstrip("#").strip() if lines else ""
    if not title:
        raise merge.MergeError("pr.md has no title on its first line", "pr_failed")
    body = "\n".join(lines[1:]).strip()
    if linear_url:
        body = f"{body}\n\nLinear: {linear_url}".strip()
    return title, body + "\n" if body else ""


# The Linear link that `parse` appends, as the last line of the body. `\Z` matches only at the very
# end of the text, so a mid-body `Linear: <url>` line is the agent's text and stays. `\s*` reaches back
# over the newline that the body ends with; `[ \t]*` with `\Z` would not match a body that ends in
# `\n`, which every fetched body does.
LINEAR_LINE = re.compile(r"\n*^Linear: https?://\S+\s*\Z", re.MULTILINE)


def strip_linear_link(text: str) -> str:
    """The body without a trailing `Linear: <url>` line, so a sync adds the link once, at the end."""
    return LINEAR_LINE.sub("", text).strip()


def _settle(ref: str, **updates) -> dict | None:
    """Remove the request from the card's start record and apply `updates`. None when the record is gone."""
    path = state_dir() / "starts.json"
    with _lock(wait=2):
        found = find_record(ref)
        if found is None:
            return None
        key, record = found
        records = _read(path)
        record.pop("pr_write", None)
        record.update(updates)
        records[key] = record
        _write(path, records)
        return record


def _push_text(worktree: Path, branch: str, base: str, folder: Path, linear_url: str | None) -> tuple[str, Path]:
    """Parse `pr.md`, push the branch, and write the GitHub body next to it. Returns the title and body file."""
    path = folder / "pr.md"
    try:
        with open_regular(path) as handle:
            # An agent wrote the file, and the text goes to GitHub: a replacement character is better than
            # no pull request.
            text = handle.read().decode("utf-8", errors="replace")
    except NotRegularFile as error:
        raise merge.MergeError(f"{path}: {error}", "pr_failed") from None
    title, body = parse(text, linear_url)
    merge.push_branch(worktree, branch, base)
    body_file = folder / "body.md"
    body_file.write_text(body, encoding="utf-8")
    return title, body_file


def _sync_text(worktree: Path, branch: str, base: str, url: str, folder: Path, linear_url: str | None) -> None:
    """Push the branch, then replace the open pull request's title and description with `pr.md`."""
    title, body_file = _push_text(worktree, branch, base, folder, linear_url)
    merge._gh_output(worktree, "pr", "edit", url, "--title", title, "--body-file", str(body_file))


def _open(data: dict, folder: Path) -> tuple[str, str]:
    """Push the branch and open or edit the pull request. Returns its URL and the log text."""
    worktree, branch, base = Path(data["worktree"]), data["branch"], data["base"]
    if data.get("rewrite_url"):
        _sync_text(worktree, branch, base, data["rewrite_url"], folder, data.get("linear_url"))
        return data["rewrite_url"], "PR description rewritten"
    title, body_file = _push_text(worktree, branch, base, folder, data.get("linear_url"))
    created = merge._gh_output(
        worktree,
        "pr",
        "create",
        "--draft",
        "--base",
        base,
        "--head",
        branch,
        "--title",
        title,
        "--body-file",
        str(body_file),
    )
    return created.strip().splitlines()[-1], "PR opened"


def wait(store, ref, folder: Path, writer=None, config_file: Path | None = None) -> int:
    """The background worker: wait for the description and open the pull request. Returns the exit code.

    `config_file` is the board's config, which the prompt to the card's agent names.
    """
    folder = Path(folder)
    try:
        data = json.loads(read_text_regular(folder / "pr_write.json", encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"herdboard: cannot read the pull request request in {folder}: {error}", file=sys.stderr)
        return 1
    pane = data["pane_id"]
    who = f"{data['kind']} writer agent" if data["own_pane"] else "card's agent"
    try:
        if not data["own_pane"]:
            start_module.command(
                [
                    os.environ.get("HERDR_BIN_PATH") or "herdr",
                    "agent",
                    "wait",
                    pane,
                    "--until",
                    "idle",
                    "--timeout",
                    str(WRITE_TIMEOUT_SECONDS * 1000),
                ],
                timeout=WRITE_TIMEOUT_SECONDS + 60,
            )
            herdr("agent", "prompt", pane, prompt_text(folder, ref, start_module.herdboard_command(config_file)))
        _wait_for_text(folder / "pr.md", pane, who)
        error = None
    except (HerdboardError, OSError, subprocess.TimeoutExpired) as failure:
        error = failure
    if data["own_pane"]:
        # Herdr loses the writer's cost token with its pane.
        costs.capture(store, ref)
        try:
            herdr("pane", "close", pane, tolerated=("pane_not_found",))
        except HerdboardError as failure:
            print(f"herdboard: cannot close the writer pane {pane}: {failure}", file=sys.stderr)
    if find_record(ref) is None:
        return 0  # The card was finished while the agent wrote.
    if error is None:
        try:
            url, done = _open(data, folder)
        except (HerdboardError, OSError) as failure:
            error = failure
        except Exception as failure:
            # A failure that nothing expects must still settle the request: a left one blocks the next request.
            traceback.print_exc()
            error = failure
    if error is not None:
        print(f"herdboard: {error}", file=sys.stderr)
        _settle(ref)
        activity.append(store, ref, f"PR not opened: {error}", "herdboard")
        _notify(f"PR for {ref} not opened", str(error))
        return 1
    _settle(ref, pr_url=url, pr_state="open", pr_checked=time.time(), pr_folder=str(folder))
    activity.append(store, ref, f"{done}: {url}", "herdboard")
    _notify(f"PR for {ref} {'opened' if done == 'PR opened' else 'rewritten'}", url)
    return 0


def open_url(worktree: Path, branch: str, record: dict) -> str | None:
    """The open pull request of the branch: from the record, else from GitHub."""
    if record.get("pr_state") == "open" and record.get("pr_url"):
        return record["pr_url"]
    listed = json.loads(
        merge._gh_output(worktree, "pr", "list", "--head", branch, "--state", "open", "--json", "url") or "[]"
    )
    return listed[0]["url"] if listed else None


def _fetch_description(merger, ref: str, key: str, record: dict, worktree: Path, url: str) -> dict:
    """Write the pull request's GitHub title and body to a new `pr.md`, for the agent to edit."""
    viewed = json.loads(merge._gh_output(worktree, "pr", "view", url, "--json", "title,body"))
    title = str(viewed.get("title") or "").strip()
    body = strip_linear_link(str(viewed.get("body") or ""))
    text = f"{title}\n\n{body}\n" if body else f"{title}\n"
    requests = state_dir() / "prs"
    try:
        requests.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f"{safe_key(key)}-{time.strftime('%Y%m%d-%H%M%S')}-", dir=requests))
        (folder / "pr.md").write_text(text, encoding="utf-8")
    except OSError as error:
        raise merge.MergeError(f"{requests}: cannot write the pull request description: {error}", "io") from error
    record.update(pr_url=url, pr_state="open", pr_checked=time.time(), pr_folder=str(folder))
    merger._persist(key, record)
    return {"ref": ref, "pr_url": url, "path": str(folder / "pr.md"), "action": "fetched"}


def sync(merger, ref: str, fetch: bool = False) -> dict:
    """Send the card's `pr.md` to its open pull request: push the branch, then replace the title and body.

    `fetch` instead writes the current GitHub title and body to a new `pr.md` and changes nothing real.
    """
    card, ref, key, record = merger._started(ref)
    merger._require_repository(ref, record)
    path = text_state(record, "worktree_path")
    worktree = Path(path) if path else None
    if worktree is None or not worktree.exists():
        raise merge.MergeError(f"The worktree of {ref} was removed; run `herdboard start {ref}` again", "not_started")
    branch, base = record["branch"], record["base"]
    with _lock(".start-" + safe_key(key) + ".lock"):
        # Inside the lock, as in `merge`: a rewrite that starts between a check and the lock would race.
        current = find_record(ref)
        check_running(ref, current[1] if current is not None else record)
        url = open_url(worktree, branch, record)
        if url is None:
            raise merge.MergeError(
                f"{ref} has no open pull request. Press m or run `herdboard merge {ref} --pr` first", "no_pr"
            )
        if fetch:
            return _fetch_description(merger, ref, key, record, worktree, url)
        folder = Path(record.get("pr_folder") or "")
        file = folder / "pr.md"
        if not record.get("pr_folder") or not file.exists():
            raise merge.MergeError(
                f"{ref} has no written pull request description; run `herdboard pr-sync {ref} --fetch` first",
                "no_description",
            )
        if merge._dirty(worktree):
            raise merge.MergeError(
                f"{worktree} has uncommitted changes. The agent must commit them first.", "worktree_dirty"
            )
        # A Linear card's link is not in the record after the writer settled. Only a Linear ref has
        # no card here, so then the issue is worth a read. A failed read fails the sync, as `merge` does.
        linear_url = card.url if card is not None and card.source == "linear" else None
        if card is None:
            linear_url = merger._card(None, ref).url
        _sync_text(worktree, branch, base, url, folder, linear_url)
        record.update(pr_url=url, pr_state="open", pr_checked=time.time(), pr_folder=str(folder))
        merger._persist(key, record)
        activity.append(merger.store, ref, f"PR description updated: {url}", "herdboard")
        return {"ref": ref, "pr_url": url, "path": str(file), "action": "updated"}
