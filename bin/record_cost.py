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


def find_pane_id(value):
    """The first `pane_id` string anywhere in the event context, or None."""
    if isinstance(value, dict):
        found = value.get("pane_id")
        if isinstance(found, str) and found:
            return found
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = find_pane_id(item)
            if found:
                return found
    return None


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
    try:
        context = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except ValueError:
        context = {}
    pane = find_pane_id(context)
    workspace = pane.split(":", 1)[0] if pane and ":" in pane else None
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
