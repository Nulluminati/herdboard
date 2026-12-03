"""Restore records: run herdboard's panes again after a Herdr restart.

Herdr restores a pane's workspace, label and working directory, but not the command that a
`herdr pane run` or a plugin pane started in it, so the pane comes back as a bare shell.
herdboard keeps one record for each pane it wants back, and the Herdr startup hook runs
`herdboard restore-panes`, which runs the recorded command again in each matching pane.

A record is one JSON file in `<state>/herdboard/restore/`, with the string fields
`workspace_id`, `label`, `cwd`, `command` and `session`. Pane IDs can change over a restore, so a
record matches every pane with the same workspace, label and working directory. Any tool can write
a record in this format.

Each Herdr session (`herdr --session NAME`) has its own panes and workspace IDs, but all sessions
share the state folder. `session` is the socket path that Herdr gives its panes and plugin
commands in `HERDR_SOCKET_PATH`, and herdboard reads and drops only the records of its own
session. A record without `session` belongs to no session, and herdboard leaves it alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from .linear_source import state_dir
from .model import HerdboardError
from .start import herdr

FIELDS = ("workspace_id", "label", "cwd", "command")

# The programs whose foreground process is a shell that `pane run` can give a command to. A
# process that only kept the shell's pid, such as one the shell `exec`ed, is not in this set.
# `_shell_name` strips a login marker and a version suffix before this check, so `-bash` and
# `zsh-5.9` match.
SHELL_NAMES = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "nu"})

# How long `restore_panes` waits for the shell of a restored pane to start.
SHELL_WAIT_SECONDS = 10
SHELL_POLL_SECONDS = 0.5


def restore_dir() -> Path:
    return state_dir() / "restore"


def _session() -> str:
    """The Herdr session that this process runs in, named by its socket path."""
    return os.environ.get("HERDR_SOCKET_PATH", "")


def _record_path(session: str, workspace_id: str, label: str, cwd: str) -> Path:
    key = hashlib.sha256("\0".join((session, workspace_id, label, cwd)).encode()).hexdigest()[:20]
    return restore_dir() / f"{key}.json"


def remember(workspace_id: str, label: str, cwd: str, command: str) -> None:
    """Keep a record that runs `command` again in the pane after a Herdr restart.

    Best effort: a pane without a record only comes back as a shell.
    """
    session = _session()
    path = _record_path(session, workspace_id, label, cwd)
    record = {"workspace_id": workspace_id, "label": label, "cwd": cwd, "command": command, "session": session}
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(temp, path)
        temp = None
    except OSError:
        pass
    finally:
        if temp is not None:
            Path(temp).unlink(missing_ok=True)


def remember_pane(pane_id: str, command: str) -> None:
    """Keep a record for a Herdr pane, read from Herdr. A pane without a label gets none:
    without one, the record would match every shell in the same folder."""
    try:
        pane = (herdr("pane", "get", pane_id, tolerated=("pane_not_found",)) or {}).get("pane") or {}
    except HerdboardError:
        return
    values = [pane.get("workspace_id"), pane.get("label"), pane.get("cwd")]
    if all(isinstance(value, str) and value for value in values):
        remember(*values, command)


def _records() -> list[tuple[Path, dict]]:
    """The valid records of this Herdr session."""
    session = _session()
    found = []
    try:
        paths = sorted(restore_dir().glob("*.json"))
    except OSError:
        return found
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(record, dict)
            and all(isinstance(record.get(field), str) and record[field] for field in FIELDS)
            and record.get("session") == session
        ):
            found.append((path, record))
    return found


def forget(workspace_id: str, label: str | None = None) -> None:
    """Drop this session's records of a workspace, or of the panes with one label in it."""
    for path, record in _records():
        if record["workspace_id"] == workspace_id and (label is None or record["label"] == label):
            path.unlink(missing_ok=True)


def _shell_name(argv0: str) -> str:
    """The shell name in an argv[0], without a login marker (`-bash`) or a version suffix (`bash5.2`)."""
    return re.sub(r"[-.]?\d[\d.]*$", "", Path(argv0).name.lstrip("-"))


def idle_shell(info: dict) -> bool:
    """True when the pane's only foreground process is its own shell, idle and ready for a command.

    The shell must run by a known shell name, alone and with no arguments: a `sh -c ...` launch
    command or a script runs its command again by itself, and a shell that `exec`ed a command has
    become that command. Sending text to either reaches the running program instead of a prompt.
    """
    processes = info.get("foreground_processes") or []
    if len(processes) != 1:
        return False
    process = processes[0]
    argv = process.get("argv") or []
    if not isinstance(argv, list) or len(argv) != 1 or not isinstance(argv[0], str):
        return False
    return process.get("pid") == info.get("shell_pid") and _shell_name(argv[0]) in SHELL_NAMES


def _process_info(pane_id: str) -> dict | None:
    try:
        found = herdr("pane", "process-info", "--pane", pane_id, tolerated=("pane_not_found",))
    except HerdboardError:
        return None
    return (found or {}).get("process_info")


def restore_panes() -> None:
    """Run each record of this session in its restored panes, and drop the records with no pane."""
    records = _records()
    if not records:
        return
    try:
        panes = herdr("pane", "list").get("panes") or []
    except HerdboardError:
        return
    waiting = []
    for path, record in records:
        matches = [
            p["pane_id"]
            for p in panes
            if p.get("workspace_id") == record["workspace_id"]
            and p.get("label") == record["label"]
            and p.get("cwd") == record["cwd"]
        ]
        if not matches:
            path.unlink(missing_ok=True)
        waiting += [(pane_id, record["command"]) for pane_id in matches]
    deadline = time.monotonic() + SHELL_WAIT_SECONDS
    while waiting:
        later = []
        for pane_id, command in waiting:
            info = _process_info(pane_id)
            if info is None:
                continue
            if idle_shell(info):
                try:
                    herdr("pane", "run", pane_id, command, tolerated=("pane_not_found",))
                except HerdboardError:
                    pass
            elif not info.get("foreground_processes"):
                later.append((pane_id, command))
        if not later or time.monotonic() >= deadline:
            return
        waiting = later
        time.sleep(SHELL_POLL_SECONDS)
