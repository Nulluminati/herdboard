"""Record a started card's agent cost when an agent pane in its workspace changes state.

Herdr runs this on `pane.agent_status_changed` for every pane on the machine. Most panes
belong to no card, so the script first reads herdboard's start records itself: only a
pane in the workspace of a started card starts `herdboard record-cost`, in its own
session, and the script returns at once.
"""

import json
import os
import subprocess
import sys
from pathlib import Path


def find_field(value, name):
    """The first non-empty string field `name` anywhere in the event payload, or None."""
    if isinstance(value, dict):
        found = value.get(name)
        if isinstance(found, str) and found:
            return found
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = find_field(item, name)
            if found:
                return found
    return None


def event_workspace() -> str | None:
    """The workspace of the event's pane. Herdr gives an event hook its payload in
    HERDR_PLUGIN_EVENT_JSON; HERDR_PLUGIN_CONTEXT_JSON names only the focused pane.
    A payload without a workspace ID gives the prefix of its pane ID (`wMQ` of `wMQ:p2`)."""
    try:
        event = json.loads(os.environ.get("HERDR_PLUGIN_EVENT_JSON") or "{}")
    except ValueError:
        return None
    workspace = find_field(event, "workspace_id")
    if workspace:
        return workspace
    pane = find_field(event, "pane_id") or os.environ.get("HERDR_PANE_ID")
    return pane.split(":", 1)[0] if pane and ":" in pane else None


def started_workspaces() -> set:
    """The workspace IDs of herdboard's start records. Unreadable records give none."""
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    try:
        records = json.loads((base / "herdboard" / "starts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(records, dict):
        return set()
    return {r.get("workspace_id") for r in records.values() if isinstance(r, dict) and r.get("workspace_id")}


def main() -> int:
    workspace = event_workspace()
    if workspace is None or workspace not in started_workspaces():
        return 0
    root = os.environ.get("HERDR_PLUGIN_ROOT") or str(Path(__file__).resolve().parents[1])
    argv = ["uv", "run", "--quiet", "--project", root, "herdboard", "record-cost", "--workspace", workspace]
    try:
        subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
    except OSError as error:
        print(f"herdboard: cannot start the cost record: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
