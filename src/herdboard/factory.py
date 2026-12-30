"""Run a started card as a software factory: lens reviews, builder fixes, and an approver's verdict.

`start --factory` starts the builder (the card's agent) and a background worker. While the run goes on,
the builder's `move <id> Review` does not change the column: it records a local ready signal. Each time
the builder signals and goes idle, the worker runs one review round: one sandboxed reviewer per
lens (security, ux, ui, code), side by side. It gives the findings to the builder, which fixes them or
logs why it disagrees, and moves the card to Review again. The loop ends when a round has no confirmed
problems, when the builder made no new commits, or at the round limit. An approver then checks the
work against the plan and writes a verdict. Only then does the card move to Review, so Review means
"ready for the user" for a todo and for a Linear issue alike. The user merges it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import replace
from pathlib import Path

from . import activity, attachments, costs, findings, hooks, verification
from . import start as start_module
from .agent_review import (
    REVIEW_COMMAND_RULES,
    REVIEWERS,
    OutputWatch,
    _reviewer_status,
    capture_change,
    launch_reviewer,
    read_change,
    request_text,
    write_change,
)
from .config import LENSES, FactoryRun, Role
from .files import read_text_regular
from .linear_cards import LINEAR_REF
from .linear_states import refuse
from .model import HerdboardError, NotFoundError
from .prompts import Prompts, for_card, log_use
from .review import ReviewError
from .start import REVIEW_COLUMN, _lock, _read, _write, find_record, herdr, safe_key, state_dir
from .start import notify as _notify

POLL_SECONDS = 5
# The version of a round's `findings.json`: {"version": 1, "lenses": {"<lens>": {"reviewer": "<kind>",
# "findings": {...}} or {"reviewer": "<kind>", "failed": "<reason>"}}}.
ROUND_VERSION = 1
# A lens reviewer that takes longer than this fails; the round goes on without it.
REVIEW_TIMEOUT_SECONDS = 30 * 60
# The worker stops when the builder does not move the card to Review in this time.
BUILDER_TIMEOUT_SECONDS = 8 * 60 * 60
VERDICT_NAME = "factory-verdict.md"
# The statuses of a factory run that still runs.
ACTIVE = ("building", "reviewing", "fixing", "approving")


class FactoryError(HerdboardError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def default_run(config, builder=None, model=None, thinking=None) -> FactoryRun:
    """Snapshot today's factory settings, including the chosen builder."""
    builder = builder or config.start_agent
    model = model or (config.start_model if builder == config.start_agent else None)
    if builder == "pi":
        model = start_module.agent_model(config, model)
        thinking = start_module.thinking_level(config, model, thinking)
    elif thinking is None and config.start_thinking in start_module.thinking_levels(builder):
        thinking = config.start_thinking
    return FactoryRun(
        "default",
        Role(builder, model, thinking),
        Role(approver_kind(config, builder)),
        {lens: Role.from_dict(entry) for lens, entry in config.factory_lenses.items()},
        config.factory_max_rounds,
    )


def resolve_run(config, preset=None, builder=None, model=None, thinking=None) -> FactoryRun:
    if preset is None:
        return default_run(config, builder, model, thinking)
    if preset not in config.factory_presets:
        names = ", ".join(sorted(config.factory_presets)) or "none"
        raise FactoryError(f"Unknown factory preset {preset!r}; known presets: {names}", "unknown_preset")
    return config.factory_presets[preset]


def record_run(config, record) -> FactoryRun:
    """Read the snapshot, or use the settings of a record written before snapshots existed."""
    state = record["factory"]
    if "run" in state:
        return FactoryRun.from_dict(state["run"])
    return replace(
        default_run(config, record.get("agent"), record.get("model"), record.get("thinking")),
        rounds=state["rounds"],
    )


def lens_kind(config, lens: str, run: FactoryRun | None = None) -> tuple[str, str | None, str | None]:
    """The agent kind, model and thinking level of a lens's reviewer, from `[factory.lenses]`.

    A pi reviewer without a model or level resolves them as a card review does."""
    role = run.lenses[lens] if run is not None else Role.from_dict(config.factory_lenses[lens])
    kind, model, thinking = role.agent, role.model, role.thinking
    if kind == "pi":
        model = start_module.agent_model(config, model)
        thinking = start_module.thinking_level(config, model, thinking)
    return kind, model, thinking


def approver_kind(config, builder: str) -> str:
    return config.factory_approver or REVIEWERS[builder]


# The factory state, in the card's start record under "factory".


def factory_state(ref) -> dict | None:
    """The card's factory run state, or None when the card has no run or its stored value is not an object."""
    found = find_record(ref)
    if found is None:
        return None
    return start_module.nested_state(found[1], "factory") or None


def factory_running(ref) -> bool:
    """True when a factory run of the card still runs: its status is active and its worker lives."""
    state = factory_state(ref)
    if not state or state.get("status") not in ACTIVE:
        return False
    return _worker_alive(state)


def _worker_alive(state: dict) -> bool:
    pid = state.get("pid")
    if pid is None:
        return True  # The worker has not written its process ID yet.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def refuse_while_running(ref, action: str) -> None:
    if factory_running(ref):
        raise FactoryError(
            f"A factory run of {ref} still runs, so {action} must wait. Stop it with `herdboard factory {ref} --stop`.",
            "factory_running",
        )


def update(ref, folder: Path, **changes) -> dict | None:
    """Change this factory run's state and return it. None when the card or this run is gone.

    A late worker must not change a newer run's state."""
    path = state_dir() / "starts.json"
    with _lock(wait=2):
        found = find_record(ref)
        if found is None:
            return None
        key, record = found
        state = start_module.nested_state(record, "factory")
        if not state or Path(state["folder"]) != Path(folder):
            return None
        if state.get("status") == "stopped":
            # A stop is final: a worker that started a reviewer at the same time must not undo it.
            changes.pop("status", None)
        state.update(changes)
        records = _read(path)
        records[key] = record
        _write(path, records)
        return dict(state)


def card_dir(key: str) -> Path:
    """The folder of a card's factory runs. A Claude or Codex builder may write it, so a restarted run is in reach."""
    return state_dir() / "factory" / safe_key(key)


def new_state(key: str, run: FactoryRun, contract: verification.Contract, plan_text: str) -> dict:
    """The state of a new factory run, with its folder created in the card's factory folder.

    Every new run follows the evidence policy: it keeps the plan's contract, the plan's digest and a copy of
    the plan beside the run settings. A record without `verification` comes from before the policy."""
    name = f"{safe_key(key)}-{time.strftime('%Y%m%d-%H%M%S')}"
    folder, number = card_dir(key) / name, 2
    # A restart in the same second as the run before it gets its own folder.
    while folder.exists():
        folder, number = card_dir(key) / f"{name}-{number}", number + 1
    try:
        folder.mkdir(parents=True)
        (folder / verification.EVIDENCE_DIR).mkdir(exist_ok=True)
    except OSError as error:
        raise FactoryError(f"{folder}: cannot create the factory folder: {error}", "io") from error
    return {
        **verification.freeze(folder, contract, plan_text),
        "run": run.to_dict(),
        "rounds": run.rounds,
        "round": 0,
        "folder": str(folder),
        "lenses": [],
        "status": "building",
        "heads": [],
        "panes": [],
        "ready": False,
    }


def signal_ready(ref, store=None) -> dict | None:
    """The builder's move to Review while a factory runs: record that the work is ready for a round.

    Returns the run's summary, or None when no factory runs, so the move goes ahead. A run whose worker
    died is stopped here: its reviewer panes close, and with `store` the card's log says so."""
    panes = None
    path = state_dir() / "starts.json"
    with _lock(wait=2):
        found = find_record(ref)
        if found is None:
            return None
        key, record = found
        state = start_module.nested_state(record, "factory")
        if not state or state.get("status") not in ACTIVE:
            return None
        if _worker_alive(state):
            if state["status"] in ("building", "fixing"):
                state["ready"] = True
                records = _read(path)
                records[key] = record
                _write(path, records)
            return summary(state)
        # The worker died: free the card, so the move goes ahead.
        panes = state.get("panes") or []
        state.update(status="stopped", ready=False, panes=[])
        records = _read(path)
        records[key] = record
        _write(path, records)
    _close(panes, store, ref)
    if store is not None:
        try:
            activity.append(store, ref, "Factory stopped: its worker is gone.", "herdboard")
        except HerdboardError as error:
            print(f"herdboard: cannot log: {error}", file=sys.stderr)
        # The run ended here, not in its worker, so its end fires here.
        _fire_done(store, ref, status="stopped")
    return None


def stop(store, ref) -> dict:
    """`factory --stop`: mark the run stopped and close its reviewer panes. The worker then ends."""
    state = factory_state(ref)
    if not state or state.get("status") not in ACTIVE:
        raise FactoryError(f"No factory run of {ref} runs", "not_running")
    update(ref, Path(state["folder"]), status="stopped")
    _close(state.get("panes") or [], store, ref)
    activity.append(store, ref, "Factory stopped by the user.", "herdboard")
    # The worker then ends without `_end`, so the run's end fires here.
    _fire_done(store, ref, status="stopped")
    return {
        "ref": ref,
        "status": "stopped",
        "round": state.get("round"),
        "rounds": state.get("rounds"),
        "preset": state.get("run", {}).get("name", "default"),
    }


def end_for_restart(ref, store=None) -> dict | None:
    """End the card's run before a restart: an active run is marked stopped and its reviewer panes close.

    Its worker then ends at its next check. Unlike `stop`, it logs nothing, but its end fires `factory.done`.
    Returns the old state."""
    state = factory_state(ref)
    if state and state.get("status") in ACTIVE:
        update(ref, Path(state["folder"]), status="stopped")
        _close(state.get("panes") or [], store, ref)
        if store is not None:
            # The restart ends the old run here, so its end fires here.
            _fire_done(store, ref, status="stopped")
    return state


def restart_command(ref) -> str:
    return f"herdboard factory {ref} --restart"


def pre_policy_message(ref) -> str:
    """Why a run from before the evidence policy cannot end: it has no contract, so nothing can approve it."""
    return (
        "this run started before the evidence policy, so it has no verification contract. "
        f"Restart it with `{restart_command(ref)}`."
    )


def _close(panes, store=None, ref=None) -> None:
    """Close reviewer panes. With `store`, record the card's cost first: Herdr loses it with the panes."""
    panes = list(filter(None, panes))
    if panes and store is not None and ref is not None:
        costs.capture(store, ref)
    for pane in panes:
        try:
            herdr("pane", "close", pane, tolerated=("pane_not_found",))
        except HerdboardError as error:
            print(f"herdboard: cannot close the reviewer pane {pane}: {error}", file=sys.stderr)


# One review round.


def _cancelled(store, ref, folder: Path) -> dict | None:
    """{"stopped": True, ...} when the run must stop now, else None.

    Without `store`, only the user's stop and a newer run count; with it, the card's end counts too."""
    state = factory_state(ref)
    if not state or Path(state["folder"]) != folder or state.get("status") == "stopped":
        return {"stopped": True}
    if store is not None:
        reason = _stop_reason(store, ref, folder)[0]
        if reason == "stopped":
            return {"stopped": True}
        if reason is not None:
            return {"stopped": True, "reason": reason}
    return None


def history_text(folder: Path, done: int) -> str:
    """The earlier rounds' findings and the builder's answers, for the next round's reviewers."""
    if done < 1:
        return ""
    lines = [
        "## Earlier rounds",
        "",
        "Earlier review rounds of this factory run sent findings to the card's agent, and it answered each one:",
    ]
    for number in range(1, done + 1):
        round_folder = folder / f"round-{number}"
        lines.append(
            f"- Round {number}: findings `{round_folder / findings.NAME}`, answers `{round_folder / 'responses.md'}`"
        )
    lines += [
        "",
        "Read them first. Do not raise a finding again that the agent fixed, unless the fix is wrong. "
        "Do not raise a finding again that the agent disagreed with, unless you have new evidence: "
        "then give the evidence. Check the evidence that an answer cites before you accept it.",
    ]
    return "\n".join(lines)


def run_lenses(run: FactoryRun, state: dict) -> tuple[str, ...]:
    """The lenses of a round: the preset's, else the frozen contract's `lenses`, else every lens."""
    if run.lenses_on is not None:
        return tuple(run.lenses_on)
    chosen = (state.get("contract") or {}).get("lenses")
    return tuple(chosen) if chosen else LENSES


def lens_request(
    card,
    record,
    base: str,
    folder: Path,
    untracked: list[str],
    files: list[dict],
    lens: str,
    history: str,
    prompts: Prompts | None = None,
) -> str:
    """A lens reviewer's request: a card review with the lens's focus (the `lens/<lens>` section) in place of
    the review focus. It takes the `review` extra directions. `prompts` None means the defaults."""
    prompts = prompts or Prompts.defaults()
    return request_text(
        card,
        record,
        base,
        folder,
        untracked,
        files,
        browser=True,
        focus=prompts.section(f"lens/{lens}"),
        history=history,
        prompts=prompts,
    )


def _prompts(store, config_file: Path | None, card, record) -> Prompts:
    return for_card(store, config_file, card, record.get("checkout"))


def run_round(store, ref, record, card, number: int, config_file: Path | None = None) -> dict:
    """Capture the change once and start one reviewer per lens. Returns the round: its folder and lenses."""
    state = record["factory"]
    folder = Path(state["folder"])
    round_folder = folder / f"round-{number}"
    worktree = Path(record["worktree_path"])
    base = record.get("base") or "@{upstream}"
    untracked, head = capture_change(worktree, base, round_folder)
    run = record_run(store.config, record)
    lenses = run_lenses(run, state)
    files = attachments.listing(store.config, ref)
    history = history_text(folder, number - 1)
    prompts = _prompts(store, config_file, card, record)
    # Build every request first: a prompt file that cannot be read stops the round before a reviewer starts.
    requests = {
        lens: lens_request(card, record, base, round_folder / lens, untracked, files, lens, history, prompts)
        for lens in lenses
    }
    reviewers, split_from, direction = [], record["pane_id"], "right"
    for lens in lenses:
        if (factory_state(ref) or {}).get("status") == "stopped":
            break
        kind, model, thinking = lens_kind(store.config, lens, run)
        lens_folder = round_folder / lens
        lens_folder.mkdir(parents=True, exist_ok=True)
        for name in ("branch.patch", "uncommitted.patch"):
            shutil.copyfile(round_folder / name, lens_folder / name)
        try:
            pane = launch_reviewer(
                worktree,
                kind,
                model,
                thinking,
                requests[lens],
                lens_folder,
                split_from,
                direction,
                f"hb-{ref.lower()}-{lens}",
                store=store,
                ref=ref,
            )
        except HerdboardError as error:
            # One lens that does not start fails alone; the round goes on with the others.
            print(f"herdboard: the {lens} reviewer did not start: {error}", file=sys.stderr)
            reviewers.append(
                {
                    "lens": lens,
                    "kind": kind,
                    "model": model,
                    "pane_id": None,
                    "error": f"The {kind} reviewer did not start: {error}",
                }
            )
            continue
        reviewers.append({"lens": lens, "kind": kind, "model": model, "pane_id": pane})
        update(ref, folder, panes=[entry["pane_id"] for entry in reviewers if entry["pane_id"]])
        split_from, direction = pane, "down"
    log_use(store, ref, prompts)
    if reviewers and not any(entry["pane_id"] for entry in reviewers):
        raise FactoryError(
            "No reviewer of round {} started: {}".format(number, " ".join(entry["error"] for entry in reviewers)),
            "launch_failed",
        )
    update(ref, folder, round=number, lenses=list(lenses), heads=[*state.get("heads", []), head], status="reviewing")
    return {"folder": round_folder, "reviewers": reviewers, "head": head}


def wait_round(ref, state_folder: Path, review: dict, store=None) -> dict:
    """Wait for every lens's findings, close the reviewer panes, and write the round's `findings.json`.

    A lens that fails, also after its repair prompt, is marked failed in the round file; it does not stop the
    round. Returns the counts, or True in "stopped" when the run must stop, with the reason in "reason" when it
    is not the user's stop. With `store`, the card's end (finished, gone, worktree removed) stops the run too."""
    round_folder, reviewers = review["folder"], review["reviewers"]
    deadline = time.monotonic() + REVIEW_TIMEOUT_SECONDS
    failures = {entry["lens"]: entry["error"] for entry in reviewers if "error" in entry}
    pending = {
        entry["lens"]: OutputWatch(
            entry["pane_id"],
            round_folder / entry["lens"] / findings.NAME,
            findings.problems_of,
            f"{entry['kind']} reviewer",
        )
        for entry in reviewers
        if "error" not in entry
    }
    kinds = {entry["lens"]: entry["kind"] for entry in reviewers}
    while True:
        stopped = _cancelled(store, ref, state_folder)
        if stopped is not None:
            _close([entry["pane_id"] for entry in reviewers], store, ref)
            return stopped
        if not pending:
            break
        for lens, watch in list(pending.items()):
            result = watch.poll()
            if result is True:
                del pending[lens]
            elif result:
                failures[lens] = result
                del pending[lens]
        if pending and time.monotonic() >= deadline:
            for lens, watch in pending.items():
                # A lens that wrote valid findings is used, as it is when its pane vanished before the deadline.
                if findings.problems_of(watch.path):
                    failures[lens] = (
                        f"The {kinds[lens]} reviewer did not finish in {REVIEW_TIMEOUT_SECONDS // 60} minutes"
                    )
            pending = {}
        if pending:
            time.sleep(POLL_SECONDS)
    _close([entry["pane_id"] for entry in reviewers], store, ref)
    update(ref, state_folder, panes=[])
    lenses, counts = {}, {}
    for entry in reviewers:
        lens = entry["lens"]
        if lens not in failures:
            try:
                found = findings.load(round_folder / lens / findings.NAME)
            except findings.FindingsError as error:
                failures[lens] = f"The {entry['kind']} reviewer's {findings.NAME} changed after it was checked: {error}"
            else:
                counts[lens] = (found.confirmed, len(found.questions))
                lenses[lens] = {"reviewer": entry["kind"], "findings": found.to_dict()}
                continue
        lenses[lens] = {"reviewer": entry["kind"], "failed": failures[lens]}
    (round_folder / findings.NAME).write_text(
        json.dumps({"version": ROUND_VERSION, "lenses": lenses}, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "stopped": False,
        "counts": counts,
        "failures": failures,
        "confirmed": sum(confirmed for confirmed, _ in counts.values()),
        "questions": sum(questions for _, questions in counts.values()),
    }


def round_confirmed(path: Path) -> int:
    """The confirmed problems in a round's `findings.json`, over its lenses. 0 for a missing or broken file."""
    try:
        value = json.loads(read_text_regular(path, encoding="utf-8"))
        return sum(len(entry.get("findings", {}).get("problems", [])) for entry in value["lenses"].values())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0


def round_summary(number: int, rounds: int, result: dict) -> str:
    detail = ", ".join(f"{lens} {confirmed}" for lens, (confirmed, _) in result["counts"].items() if confirmed)
    text = (
        f"Factory round {number} of {rounds}: {result['confirmed']} confirmed problems"
        f"{f' ({detail})' if detail else ''}, {result['questions']} questions."
    )
    if result["failures"]:
        text += f" Failed lenses: {', '.join(result['failures'])}."
    return text


def builder_message(
    ref, round_folder: Path, command: str, evidence_dir: Path | None = None, prompts: Prompts | None = None
) -> str:
    """The builder's prompt for one round. One line: Herdr rejects line breaks in agent arguments.

    With `evidence_dir` (a run under the evidence policy), the builder checks the final commit again. The
    user's `factory-round` extra directions from `prompts` (None: the defaults) follow the answer rules."""
    extra = (prompts or Prompts.defaults()).extra("factory-round")
    evidence = (
        "Then run every check of the plan's verification contract again on your final commit, and write "
        f"fresh evidence and {evidence_dir / verification.REPORT_NAME} as your brief says. "
        if evidence_dir is not None
        else ""
    )
    return (
        f"Factory review round findings for {ref} are ready: {round_folder / findings.NAME}. Read them. "
        "The file is JSON with one entry per lens: its findings (problems, questions and limits), or why the lens "
        f"failed. Within a lens, {findings.NUMBERING[0].lower()}{findings.NUMBERING[1:]} "
        "For each problem, fix it, or record why you disagree with "
        f'{command} log {ref} "..." and do not change the code for it. '
        "A disagreement needs a reason that you can support: cite the code path, test or evidence file. "
        "Answer the questions too. "
        f"{extra + ' ' if extra else ''}"
        f"Then write {round_folder / 'responses.md'} as one Markdown table: "
        "| Lens | # | Finding | Agree/Disagree | What you did |, one row for each finding. "
        "Name the evidence for each answer in What you did. "
        f"Commit your fixes. {evidence}Then run {command} --json move {ref} Review."
    )


def under_policy(state: dict) -> bool:
    """True for a run under the evidence policy. A run started before the policy keeps the old approval."""
    return state.get("verification") == verification.VERSION


def evidence_dir(state: dict) -> Path:
    return Path(state["folder"]) / verification.EVIDENCE_DIR


def restart_message(ref, brief: Path, evidence: Path, command: str) -> str:
    """The kept builder's prompt after a restart. One line: Herdr rejects line breaks in agent arguments."""
    return (
        f"The plan of {ref} changed and its factory run restarted as {evidence.parent.name}. "
        f"Read your new brief: {brief}. Continue the work against the new plan. "
        "Run every check of its verification contract on your final commit, and write fresh evidence and "
        f"{evidence / verification.REPORT_NAME} as the brief says. "
        f"Commit, then run {command} --json move {ref} Review."
    )


def _wait_for_builder(record) -> None:
    """Wait until the builder is idle or done. It can be busy with other work, so it gets the builder's wait."""
    timeout_ms = BUILDER_TIMEOUT_SECONDS * 1000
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
        timeout=BUILDER_TIMEOUT_SECONDS + 60,
    )
    if result.returncode:
        raise FactoryError(f"Waiting for the card's agent failed: {result.stderr or result.stdout}", "delivery_failed")


def send_to_builder(store, ref, record, round_folder: Path, config_file: Path | None, card=None) -> None:
    """Wait for the builder to be idle, then prompt it with the round. The card stays in its column.

    A run that stopped or that a restart replaced during the wait sends nothing."""
    _wait_for_builder(record)
    if _cancelled(None, ref, Path(record["factory"]["folder"])) is not None:
        return
    prompts = _prompts(store, config_file, card, record)
    herdr(
        "agent",
        "prompt",
        record["pane_id"],
        builder_message(
            ref,
            round_folder,
            start_module.herdboard_command(config_file),
            evidence_dir(record["factory"]) if under_policy(record["factory"]) else None,
            prompts=prompts,
        ),
    )
    log_use(store, ref, prompts)


def prompt_restarted_builder(ref, folder: Path, record, config_file: Path | None) -> None:
    """Give the builder that a restart kept the new brief, once it is idle.

    A ready signal from before the prompt belongs to the old plan, so it is cleared."""
    _wait_for_builder(record)
    if _cancelled(None, ref, folder) is not None:
        return
    state = record["factory"]
    herdr(
        "agent",
        "prompt",
        record["pane_id"],
        restart_message(
            ref, Path(state["restart_brief"]), evidence_dir(state), start_module.herdboard_command(config_file)
        ),
    )
    update(ref, folder, restart_brief=None, ready=False)


def _note_plan_change(store, ref, folder: Path, state: dict) -> None:
    """Log once that the plan changed during the run, with the command that restarts it."""
    if not under_policy(state) or state.get("plan_change_logged"):
        return
    try:
        text = attachments.plan_text(store.config, ref)
    except HerdboardError:
        return
    if text is not None and verification.digest(text) == state["plan_digest"]:
        return
    update(ref, folder, plan_change_logged=True)
    try:
        activity.append(
            store,
            ref,
            f"Factory: the plan changed during the run. Restart it with `{restart_command(ref)}`.",
            "herdboard",
        )
    except HerdboardError as error:
        print(f"herdboard: cannot log: {error}", file=sys.stderr)


# The approver.


APPROVAL_EXAMPLE = """    {
      "version": 1,
      "verdict": "approve",
      "criteria": [
        {"id": "AC1", "outcome": "satisfied", "checks": ["unit"], "evidence": "unit.txt shows test_x passing"}
      ],
      "exceptions": [
        {"check": "live", "reason": "No display in the sandbox.", "risk": "The screen is not checked live."}
      ]
    }"""


def policy_request(
    card, record, folder: Path, approver_folder: Path, rounds: int, prompts: Prompts | None = None
) -> str:
    """The approver's request for a run under the evidence policy: requirements and evidence, not code style.

    The user's `approver` extra directions from `prompts` (None: the defaults) go before the result files."""
    extra = (prompts or Prompts.defaults()).extra("approver")
    extra_block = f"{extra}\n\n" if extra else ""
    round_lines = (
        "".join(
            f"- Round {number}: findings `{folder / f'round-{number}' / findings.NAME}`, "
            f"answers `{folder / f'round-{number}' / 'responses.md'}`\n"
            for number in range(1, rounds + 1)
        )
        or "- (none: the run had no review round)\n"
    )
    body = "\n".join(card.body).strip() if card is not None else ""
    return f"""# Factory approval

Card {record["ref"]}: {card.title if card is not None else record["ref"]}

{body or "(no description)"}

- Repository: `{record["worktree_path"]}`
- Branch `{record["branch"]}`, based on `{record.get("base") or "@{upstream}"}`
- The full branch diff: `{approver_folder / "branch.patch"}`
- Uncommitted changes: `{approver_folder / "uncommitted.patch"}`
- The plan that the user agreed on, as it was when the run started: `{folder / "plan.md"}`
- Its verification contract: `{approver_folder / "contract.json"}`
- The builder's evidence, as herdboard captured it: `{approver_folder / "evidence"}` (the report is
  `{verification.REPORT_NAME}`)
- herdboard's checks of that evidence: `{approver_folder / "validation.md"}`
- The card's activity log: `{approver_folder / "log.md"}`
- The review rounds:
{round_lines}
You are the approver. The lens reviewers checked the code. You check the requirements and the evidence:
does the change meet each acceptance criterion of the contract, and does current evidence show it?
You do not replace a code review: when no code lens ran, say so under Testing.
Read the evidence files. Do not trust a summary that the files do not support.
A problem in `validation.md` makes the verdict changes needed. You cannot overrule it.
Check that the card's agent dealt with each finding of the review rounds.
Do not change any file in the repository.
{REVIEW_COMMAND_RULES}
{extra_block}Write your result in two files.

First write `{approver_folder / verification.APPROVAL_NAME}`. It holds your verdict, and herdboard reads only it:

{APPROVAL_EXAMPLE}

- `verdict` is approve or changes needed.
- Give one outcome for each criterion of the contract: satisfied or unsatisfied.
- Add an exception only for a check whose status is blocked or not_applicable, and only when you accept its
  reason. Name the check, the reason and the risk that remains. A failed check cannot have an exception.
  An exception does not make an unsatisfied criterion satisfied. Write `[]` when there is none.

Then write `{approver_folder / "verdict.md"}`: your reasons, for people. herdboard does not read a verdict
from it. Use these sections:

    ## Acceptance
    | Criterion | Check | Evidence | Outcome |
    | AC1 | unit | unit.txt | satisfied |

    ## Requirements not met
    - Criterion or plan step: what is missing.

    ## Code findings left
    - Lens, finding: left at the round limit, or the reviewer's point and the agent's reason for a disagreement.

    ## Lenses that failed
    - Round, lens: a round file says that this lens failed, so it did not review the change.

    ## Testing
    What the evidence shows was tested, and what it does not show.

Write "None." in an empty section.
Finish writing both files before you end your turn. Do not wait for another prompt.
"""


def _plan_changed(config, ref, state: dict) -> list[str]:
    try:
        text = attachments.plan_text(config, ref)
    except HerdboardError as error:
        return [f"herdboard cannot read the plan, so it cannot check that the plan is the agreed one: {error}"]
    if text is None or verification.digest(text) != state["plan_digest"]:
        return [
            "The plan changed after the factory started, so its contract no longer matches the run. "
            f"Restart the factory of {ref} with the updated plan: `{restart_command(ref)}`."
        ]
    return []


def validation_text(report: verification.Report, head: str) -> str:
    lines = ["# herdboard's checks of the evidence", "", f"Commit checked: `{head}`", ""]
    if report.problems:
        lines += ["These problems make the verdict changes needed:", ""]
        lines += [f"- {problem}" for problem in report.problems]
    else:
        lines.append("The report is complete and current. Check that its evidence shows each expected result.")
    lines += ["", "## Results", ""]
    lines += [f"- {check}: {status}" for check, status in report.statuses.items()] or ["- (none)"]
    return "\n".join(lines) + "\n"


def _capture_evidence(store, ref, state: dict, worktree: Path, approver_folder: Path):
    """Check the builder's report and copy it for the approver. Returns the contract, the report and HEAD."""
    contract = verification.Contract.from_dict(state["contract"])
    head, dirty = verification.tree_state(worktree)
    report = verification.validate_report(
        evidence_dir(state), run_id=Path(state["folder"]).name, contract=contract, head=head, dirty=dirty
    )
    report.problems += _plan_changed(store.config, ref, state)
    target = approver_folder / "evidence"
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    verification.snapshot(report, evidence_dir(state), target)
    (approver_folder / "contract.json").write_text(json.dumps(contract.to_dict(), indent=2), encoding="utf-8")
    (approver_folder / "validation.md").write_text(validation_text(report, head), encoding="utf-8")
    (approver_folder / verification.APPROVAL_NAME).unlink(missing_ok=True)
    (approver_folder / "verdict.md").unlink(missing_ok=True)
    return contract, report, head


def _late_problems(store, ref, state: dict, worktree: Path, report: verification.Report, head: str) -> list[str]:
    """Changes during the approval: a new commit, a changed tree, changed evidence or a changed plan."""
    now, dirty = verification.tree_state(worktree)
    problems = []
    if now != head:
        problems.append(f"A commit landed during the approval: HEAD is now {now}. Check the final commit again.")
    if dirty and not any(problem.startswith("The worktree has uncommitted") for problem in report.problems):
        problems.append("The worktree changed during the approval: " + ", ".join(line[3:] for line in dirty) + ".")
    problems += verification.changed_since(report, evidence_dir(state))
    copy = Path(state["folder"]) / "approver" / "evidence"
    problems += verification.changed_since(report, copy, "The approver's copy of the evidence")
    return [problem for problem in problems + _plan_changed(store.config, ref, state) if problem not in report.problems]


def effective_verdict_text(
    approver_text: str | None, approver: str, effective: str, reasons: list[str], exceptions: list[dict]
) -> str:
    """The verdict that the card gets: the evidence gate's result, then the approver's verdict from
    `approval.json` and its `verdict.md` prose, unchanged."""
    lines = [f"Verdict: {effective}", "", "## Evidence gate", ""]
    if reasons:
        if approver == "approve":
            lines.append(f"herdboard changed the approver's verdict from approve to {effective}:")
        else:
            lines.append("herdboard found these problems with the evidence:")
        lines += [f"- {reason}" for reason in reasons]
    else:
        lines.append("Each required check has current evidence, or an exception that the approver gave.")
    if exceptions:
        lines += ["", "Exceptions that the approver gave:"]
        lines += [f"- {entry['check']}: {entry['reason']} Remaining risk: {entry['risk']}" for entry in exceptions]
    # The prose stays as the approver wrote it: a leading indent can be Markdown.
    prose = approver_text.rstrip() if approver_text and approver_text.strip() else "(no verdict.md)"
    lines += [
        "",
        "## The approver's verdict",
        "",
        f"The approver's {verification.APPROVAL_NAME} says {approver}.",
        "",
        prose,
    ]
    return "\n".join(lines).rstrip() + "\n"


def _capture_change(worktree: Path, base: str, folder: Path) -> None:
    """The change for the approver. A run under the evidence policy reaches the approver without one too."""
    try:
        capture_change(worktree, base, folder)
    except ReviewError as error:
        if error.code != "nothing_to_review":
            raise
        folder.mkdir(parents=True, exist_ok=True)
        write_change(folder, "", "")


def run_approver(store, ref, record, card, writer=None, config_file: Path | None = None) -> dict:
    """Start the approver, wait for its `approval.json`, and attach the verdict to the card. Returns the verdict.

    herdboard checks the evidence before and after the approver, and the verdict that the card gets is the
    gate's: missing, stale or failed evidence makes it changes needed. A run from before the evidence policy
    has no contract, so it cannot be approved: it must restart."""
    state = record["factory"]
    if not under_policy(state):
        return {
            "stopped": False,
            "error": pre_policy_message(ref),
        }
    folder = Path(state["folder"])
    approver_folder = folder / "approver"
    worktree = Path(record["worktree_path"])
    base = record.get("base") or "@{upstream}"
    _capture_change(worktree, base, approver_folder)
    contract, report, head = _capture_evidence(store, ref, state, worktree, approver_folder)
    log = activity.read(store.config, ref)
    (approver_folder / "log.md").write_text(
        "".join(f"- {entry['time']} · {entry['author']} · {entry['message']}\n" for entry in log), encoding="utf-8"
    )
    role = record_run(store.config, record).approver
    kind, model, thinking = role.agent, role.model, role.thinking
    if kind == "pi":
        model = start_module.agent_model(store.config, model)
        thinking = start_module.thinking_level(store.config, model, thinking)
    prompts = _prompts(store, config_file, card, record)
    request = policy_request(card, record, folder, approver_folder, state.get("round", 0), prompts=prompts)
    stopped = _cancelled(store, ref, folder)
    if stopped is not None:
        return stopped
    pane = launch_reviewer(
        worktree,
        kind,
        model,
        thinking,
        request,
        approver_folder,
        record["pane_id"],
        "right",
        f"hb-{ref.lower()}-approver",
        output=verification.APPROVAL_NAME,
        also=("verdict.md",),
        store=store,
        ref=ref,
    )
    update(ref, folder, status="approving", panes=[pane])
    log_use(store, ref, prompts)
    approval = approver_folder / verification.APPROVAL_NAME
    # Only format problems get a repair prompt: the approver cannot fix stale evidence or a changed plan.
    watch = OutputWatch(
        pane, approval, lambda path: verification.approval_file_problems(contract, path), f"{kind} approver"
    )
    deadline = time.monotonic() + REVIEW_TIMEOUT_SECONDS
    error = None
    while True:
        stopped = _cancelled(store, ref, folder)
        if stopped is not None:
            _close([pane], store, ref)
            return stopped
        result = watch.poll()
        if result is True:
            break
        if result:
            error = result
            break
        if time.monotonic() >= deadline:
            error = f"The {kind} approver did not finish in {REVIEW_TIMEOUT_SECONDS // 60} minutes."
            break
        time.sleep(POLL_SECONDS)
    _close([pane], store, ref)
    update(ref, folder, panes=[])
    if error is not None:
        return {"stopped": False, "error": error}
    report.problems += _late_problems(store, ref, state, worktree, report, head)
    effective, reasons, exceptions = verification.gate(contract, report, approval)
    try:
        text = read_text_regular(approver_folder / "verdict.md", encoding="utf-8-sig", errors="replace")
    except OSError:
        # The prose is optional: a missing or unreadable file must not hold back the verdict.
        text = None
    published = approver_folder / VERDICT_NAME
    published.write_text(
        effective_verdict_text(text, verification.approval_verdict(approval), effective, reasons, exceptions),
        encoding="utf-8",
    )
    attachments.add(store, ref, published, name=VERDICT_NAME)
    return {"stopped": False, "verdict": effective, "reasons": reasons}


# The worker.


def _builder_status(record) -> str | None:
    return _reviewer_status(record["pane_id"])


def _pane_exists(pane: str) -> bool:
    return herdr("pane", "get", pane, tolerated=("pane_not_found",)) is not None


def _move_to_review(store, ref, writer) -> None:
    """Move the card to Review: the work is ready for the user. A failure is logged; the run still ends."""
    try:
        if LINEAR_REF.match(ref):
            if writer is None:
                raise FactoryError("Linear writes are unavailable", "linear_disabled")
            # The worker cannot answer a question about the state, so a stored answer or one state must do.
            writer.move(ref, REVIEW_COLUMN, ask=refuse)
        else:
            start_module.card_changed(store.move(ref, REVIEW_COLUMN))
    except HerdboardError as error:
        print(f"herdboard: {error}", file=sys.stderr)
        activity.append(store, ref, f"Factory: the card did not move to Review: {error}", "herdboard")


def _fire_done(store, ref, *, verdict: str | None = None, status: str | None = None) -> None:
    """Fire the `factory.done` hooks of the run's end: its verdict, or its status (stopped, failed)."""
    found = find_record(ref)
    record = found[1] if found else {}
    hooks.fire(
        store,
        "factory.done",
        ref,
        verdict=verdict,
        status=status,
        checkout=record.get("checkout"),
        worktree=record.get("worktree_path"),
        branch=record.get("branch"),
        base=record.get("base"),
    )


def _end(
    store,
    ref,
    folder: Path,
    status: str,
    message: str,
    title: str,
    writer=None,
    *,
    verdict: str | None = None,
    failed: bool = False,
) -> int:
    """End the run with `status` (done or stopped), log and notify it, and fire `factory.done` once.
    `verdict` is the approver's verdict of a done run; `failed` marks a stop by an error."""
    state = factory_state(ref)
    if state and Path(state["folder"]) == folder:
        _close(state.get("panes") or [], store, ref)
    if status == "done":
        # The card can end while the run works; then it must not move back to Review.
        reason = _stop_reason(store, ref, folder)[0]
        if reason == "stopped":
            return 1  # A stop or restart already ended the run.
        if reason is not None:
            status, message, title = "stopped", reason, f"Factory of {ref} stopped"
    state = update(ref, folder, status=status, panes=[], ready=False)
    status = state["status"] if state else "stopped"
    if status == "done":
        _move_to_review(store, ref, writer)
    try:
        activity.append(store, ref, message, "herdboard")
    except HerdboardError as error:
        print(f"herdboard: cannot log: {error}", file=sys.stderr)
    _notify(title, message)
    if status == "done":
        _fire_done(store, ref, verdict=verdict)
    else:
        _fire_done(store, ref, status="failed" if failed else "stopped")
    return 0 if status == "done" else 1


def _stop_reason(store, ref, folder: Path, linear_card=None) -> tuple[str | None, dict | None, object]:
    """Why the run must stop now, else None, with the start record and the card.

    A Linear issue is not read again: its card is `linear_card`, read once when the worker started."""
    found = find_record(ref)
    if found is None:
        return "Factory stopped: the card was finished.", None, None
    record = found[1]
    state = start_module.nested_state(record, "factory")
    if not state or Path(state["folder"]) != folder:
        # The restart already fired factory.done. Never close the replacement run's panes.
        return "stopped", None, None
    if state.get("status") == "stopped":
        return "stopped", record, None
    if LINEAR_REF.match(ref):
        card = linear_card
    else:
        try:
            card = store.show(ref)
        except NotFoundError:
            return "Factory stopped: the card left the board.", record, None
        if card.checked or card.archived:
            return "Factory stopped: the card was finished.", record, card
    worktree = start_module.text_state(record, "worktree_path")
    if not worktree or not Path(worktree).exists():
        return "Factory stopped: the worktree was removed.", record, card
    return None, record, card


def wait(store, ref, folder: Path, writer=None, config_file: Path | None = None) -> int:
    """The background worker: drive the factory run of `ref` until a verdict, a stop or a limit."""
    folder = Path(folder)
    update(ref, folder, pid=os.getpid())
    linear_card = None
    if LINEAR_REF.match(ref):
        try:
            linear_card = start_module.fetch_linear_card(writer, store.config, ref)
        except HerdboardError as error:
            # The requests then name the issue by its ID only.
            print(f"herdboard: cannot read {ref} from Linear: {error}", file=sys.stderr)
    waited_since = time.monotonic()
    builder_seen = False
    while True:
        reason, record, card = _stop_reason(store, ref, folder, linear_card)
        if reason == "stopped":
            if record is not None:
                _close(record["factory"].get("panes") or [], store, ref)
            return 1
        if reason is not None:
            if record is None:
                _notify(f"Factory of {ref} stopped", reason)
                try:
                    activity.append(store, ref, reason, "herdboard")
                except HerdboardError:
                    pass
                _fire_done(store, ref, status="stopped")
                return 1
            return _end(store, ref, folder, "stopped", reason, f"Factory of {ref} stopped")
        _note_plan_change(store, ref, folder, record["factory"])
        builder = _builder_status(record)
        builder_seen = builder_seen or builder is not None
        # Herdr can take a moment to detect a new agent, or the agent waits at a folder trust prompt.
        # So a builder not seen yet is gone only when its pane is gone.
        if builder is None and (builder_seen or not _pane_exists(record["pane_id"])):
            return _end(
                store, ref, folder, "stopped", "Factory stopped: the card's agent is gone.", f"Factory of {ref} stopped"
            )
        if record["factory"].get("restart_brief"):
            try:
                prompt_restarted_builder(ref, folder, record, config_file)
            except (HerdboardError, OSError, subprocess.TimeoutExpired) as error:
                print(f"herdboard: {error}", file=sys.stderr)
                return _end(
                    store, ref, folder, "stopped", f"Factory stopped: {error}", f"Factory of {ref} failed", failed=True
                )
            waited_since = time.monotonic()
            continue
        if not record["factory"].get("ready") or builder not in ("idle", "done"):
            if time.monotonic() - waited_since >= BUILDER_TIMEOUT_SECONDS:
                return _end(
                    store,
                    ref,
                    folder,
                    "stopped",
                    f"Factory stopped: the card's agent did not signal that the work is ready in "
                    f"{BUILDER_TIMEOUT_SECONDS // 3600} hours.",
                    f"Factory of {ref} stopped",
                )
            time.sleep(POLL_SECONDS)
            continue
        update(ref, folder, ready=False)
        try:
            code = _step(store, ref, folder, record, card, config_file, writer)
        except (HerdboardError, OSError, subprocess.TimeoutExpired) as error:
            print(f"herdboard: {error}", file=sys.stderr)
            return _end(
                store, ref, folder, "stopped", f"Factory stopped: {error}", f"Factory of {ref} failed", failed=True
            )
        except Exception as error:
            # A bug must not leave the run active with its reviewers open: the traceback goes to worker.log.
            traceback.print_exc()
            return _end(
                store,
                ref,
                folder,
                "stopped",
                f"Factory stopped: an unexpected error: {type(error).__name__}: {error}",
                f"Factory of {ref} failed",
                failed=True,
            )
        if code is not None:
            return code
        waited_since = time.monotonic()


def _step(store, ref, folder: Path, record, card, config_file, writer) -> int | None:
    """One decision after the builder's ready signal, with the builder idle. Returns an exit code when the run
    ends."""
    state = record["factory"]
    number, rounds = state.get("round", 0), state["rounds"]
    worktree = Path(record["worktree_path"])
    base = record.get("base") or "@{upstream}"
    try:
        _, uncommitted, untracked, head = read_change(worktree, base)
    except ReviewError as error:
        if error.code != "nothing_to_review":
            raise
        if under_policy(state):
            # No code to review, but the plan's checks still need evidence and a verdict.
            activity.append(store, ref, "Factory: no change to review, approver next.", "herdboard")
            return _approve(store, ref, folder, record, card, writer, config_file)
        return _end(
            store, ref, folder, "stopped", f"Factory stopped: {pre_policy_message(ref)}", f"Factory of {ref} stopped"
        )
    if number:
        # The round's count is wait_round's per-lens count, stored with its round.
        counts = state.get("counts") or {}
        if counts.get("round") == number:
            confirmed = counts["confirmed"]
        else:
            # A run without this round's counts: the round's findings are counted again.
            confirmed = round_confirmed(folder / f"round-{number}" / findings.NAME)
        # A lens that failed did not review the change: its round does not count as clean.
        failed = state.get("failed") or []
        reason = None
        if head == state["heads"][-1] and not failed:
            reason = f"Factory: no new commits since round {number}, approver next."
            if uncommitted.strip() or untracked:
                reason += " The approver also reviews the uncommitted changes."
        elif number >= rounds:
            reason = f"Factory: round {number} of {rounds} was the last, approver next."
        elif not confirmed and not failed:
            reason = f"Factory: round {number} had no confirmed problems, approver next."
        if reason:
            activity.append(store, ref, reason, "herdboard")
            return _approve(store, ref, folder, record, card, writer, config_file)
    number += 1
    review = run_round(store, ref, record, card, number, config_file)
    activity.append(
        store,
        ref,
        f"Factory round {number} of {rounds} started: "
        + ", ".join(f"{entry['lens']} ({entry['kind']})" for entry in review["reviewers"])
        + ".",
        "herdboard",
    )
    result = wait_round(ref, folder, review, store)
    if result["stopped"]:
        return _stopped(store, ref, folder, result)
    update(ref, folder, failed=list(result["failures"]), counts={"round": number, "confirmed": result["confirmed"]})
    activity.append(store, ref, round_summary(number, rounds, result), "herdboard")
    if not result["confirmed"] and not result["questions"]:
        failed = ", ".join(result["failures"])
        if failed and number < rounds:
            # Nothing for the builder to answer: the next round runs at once, so the failed lenses review.
            activity.append(
                store,
                ref,
                f"Factory: round {number} had no findings, but lenses failed ({failed}): round {number + 1} next.",
                "herdboard",
            )
            update(ref, folder, ready=True)
            return None
        activity.append(
            store,
            ref,
            f"Factory: round {number} had no findings"
            + (f", but lenses failed ({failed})" if failed else "")
            + ", approver next.",
            "herdboard",
        )
        found = find_record(ref)
        return _approve(store, ref, folder, found[1] if found else record, card, writer, config_file)
    stopped = _cancelled(store, ref, folder)
    if stopped is not None:
        return _stopped(store, ref, folder, stopped)
    found = find_record(ref)
    record = found[1] if found else record
    update(ref, folder, status="fixing")
    send_to_builder(store, ref, record, review["folder"], config_file, card)
    return None


def _stopped(store, ref, folder: Path, result: dict) -> int:
    """End a run that a wait stopped: the user's stop ended it already; the card's end is logged here."""
    if "reason" in result:
        return _end(store, ref, folder, "stopped", result["reason"], f"Factory of {ref} stopped")
    return 1


def _approve(store, ref, folder: Path, record, card, writer, config_file: Path | None = None) -> int:
    found = find_record(ref)
    record = found[1] if found else record
    result = run_approver(store, ref, record, card, writer, config_file)
    if result["stopped"]:
        return _stopped(store, ref, folder, result)
    if "error" in result:
        return _end(
            store,
            ref,
            folder,
            "stopped",
            f"Factory approver failed: {result['error']}",
            f"Factory of {ref} failed",
            failed=True,
        )
    message = f"Factory done: {result['verdict']}."
    if result.get("reasons"):
        count = len(result["reasons"])
        message = (
            f"Factory done: {result['verdict']}. The evidence gate found {count} problem{'' if count == 1 else 's'}: "
            f"see {VERDICT_NAME}."
        )
    return _end(store, ref, folder, "done", message, f"Factory of {ref} done", writer, verdict=result["verdict"])


def summary(state: dict | None) -> dict | None:
    """The factory state for `show --json`."""
    if not state:
        return None
    return {
        **{key: state.get(key) for key in ("round", "rounds", "status", "lenses", "folder")},
        "preset": state.get("run", {}).get("name", "default"),
    }
