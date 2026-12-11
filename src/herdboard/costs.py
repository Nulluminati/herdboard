"""The agent cost of a card: `cost.json` in the card's folder (see `paths`), next to the activity log.

Herdr shows a session total in US dollars for each agent pane: the `claude_cost`, `pi_cost` and
`codex_cost` tokens. herdboard prices nothing itself. It reads those tokens for the agent panes in
the card's workspace and keeps the highest value seen for each (pane, session) pair, because Herdr
keeps tokens in memory only and loses them when a pane closes. The card's cost is the sum of the pairs.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .config import Config
from .model import HerdboardError, IoError
from .paths import card_dir, data_dir

FILE_NAME = "cost.json"
# The Herdr tokens that hold an agent pane's session cost, such as "$0.611".
COST_TOKENS = ("claude_cost", "pi_cost", "codex_cost")
AMOUNT = re.compile(r"\$(\d+(?:\.\d+)?)")


def parse_amount(text) -> float | None:
    """The dollars of a cost token such as "$0.611", or None for anything else."""
    if not isinstance(text, str):
        return None
    match = AMOUNT.fullmatch(text.strip())
    if not match:
        return None
    amount = float(match.group(1))
    return amount if math.isfinite(amount) else None


def label(amount: float) -> str:
    return f"${amount:.2f}"


def total(ledger: dict) -> tuple[float, int]:
    """The dollar sum of a ledger's sessions and the count of sessions."""
    sessions = ledger.get("sessions") or []
    return sum(entry["cost"] for entry in sessions), len(sessions)


def path(config: Config, ref: str) -> Path:
    """The card's cost file. Raises NotFoundError for a todo that has no folder."""
    return card_dir(config, ref) / FILE_NAME


def _valid(entry) -> bool:
    """True for a session entry with the shape that `record` writes."""
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("pane"), str)
        and "session" in entry
        and isinstance(entry["session"], (str, type(None)))
        and isinstance(entry.get("cost"), (int, float))
        and not isinstance(entry["cost"], bool)
        and math.isfinite(entry["cost"])
    )


def _load(file: Path) -> dict:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"sessions": []}
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(sessions, list) or not all(map(_valid, sessions)):
        return {"sessions": []}
    return {"sessions": sessions}


def read(config: Config, ref: str) -> dict:
    """The card's ledger: `{"sessions": [{"pane", "session", "agent", "cost", "seen"}]}`.
    A card without a folder or a readable file has no sessions."""
    try:
        file = path(config, ref)
    except HerdboardError:
        return {"sessions": []}
    return _load(file)


def _cost(agent: dict) -> float | None:
    tokens = agent.get("tokens")
    if not isinstance(tokens, dict):
        return None
    for name in COST_TOKENS:
        amount = parse_amount(tokens.get(name))
        if amount is not None:
            return amount
    return None


def _session(agent: dict) -> str | None:
    session = agent.get("agent_session")
    value = session.get("value") if isinstance(session, dict) else None
    return value if isinstance(value, str) else None


def record(store, ref: str, agents: list[dict]) -> dict:
    """Merge `herdr agent list` entries into the card's ledger and return it.

    Each (pane, session) pair keeps the highest cost seen. An entry without a cost token is skipped."""
    seen = datetime.now().astimezone().isoformat(timespec="seconds")
    found = []
    for agent in agents:
        cost = _cost(agent)
        if cost is not None and isinstance(agent.get("pane_id"), str):
            found.append((agent["pane_id"], _session(agent), str(agent.get("agent") or ""), cost))
    with store._lock():
        # Under the lock: an archive or a move to another board moves a todo's folder.
        file = path(store.config, ref)
        ledger = _load(file)
        if not found:
            return ledger
        sessions = ledger["sessions"]
        changed = False
        for pane, session, kind, cost in found:
            entry = next((e for e in sessions if e["pane"] == pane and e.get("session") == session), None)
            if entry is None:
                sessions.append({"pane": pane, "session": session, "agent": kind, "cost": cost, "seen": seen})
                changed = True
            elif cost > entry["cost"]:
                entry.update(cost=cost, seen=seen)
                changed = True
        if changed:
            _write(file, ledger)
    return ledger


def _write(file: Path, ledger: dict) -> None:
    temp = None
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(ledger, handle, indent=1)
            handle.write("\n")
        os.replace(temp, file)
    except OSError as error:
        if temp is not None:
            Path(temp).unlink(missing_ok=True)
        raise IoError(f"{file}: cannot write the cost: {error}") from error


def capture(store, ref: str, workspace: str | None = None, start_record: dict | None = None) -> None:
    """Record the cost tokens of the agent panes in the card's workspace. Best effort: an error is
    printed and the caller goes on.

    The workspace is `workspace`, else the open workspace of the card's start record (`start_record`, or
    the one in `starts.json`). A card without either records nothing."""
    # Imported here: start imports this module.
    from . import start

    try:
        if workspace is None:
            if start_record is None:
                found = start.find_record(ref)
                start_record = found[1] if found else None
            if not start_record or not (start_record.get("workspace_id") or start_record.get("worktree_path")):
                return
            workspaces = start.herdr("workspace", "list").get("workspaces") or []
            open_workspace = start._record_workspace(start_record, ref, workspaces)
            if open_workspace is None:
                return
            workspace = open_workspace["workspace_id"]
        agents = start.herdr("agent", "list").get("agents") or []
        record(store, ref, [a for a in agents if isinstance(a, dict) and a.get("workspace_id") == workspace])
    except HerdboardError as error:
        print(f"herdboard: cannot record the cost of {ref}: {error}", file=sys.stderr)


def card_totals(config: Config) -> dict[str, float]:
    """The recorded cost of each card that has one, for the board."""
    boards = config.todos_dir / "boards"
    files = [
        *boards.glob(f"*/cards/*/{FILE_NAME}"),
        *boards.glob(f"*/archive/*/{FILE_NAME}"),
        *data_dir(config).glob(f"automations/*/{FILE_NAME}"),
        *data_dir(config).glob(f"linear/*/{FILE_NAME}"),
    ]
    totals = {}
    for file in files:
        amount, count = total(_load(file))
        if count:
            totals[file.parent.name] = amount
    return totals


def mark(config: Config, cards) -> None:
    """Set the board-only cost of each card. A folder that cannot be read hides only the cost."""
    try:
        totals = card_totals(config)
    except OSError:
        totals = {}
    for card in cards:
        card.cost = totals.get(card.ref)
