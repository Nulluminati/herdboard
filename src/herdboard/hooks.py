"""Hooks: one board event and one action, such as a push of main after each merge.

The definitions live in `<todos_dir>/.herdboard/hooks.toml`, the last runs in the state folder.
`fire` starts one detached `herdboard hook exec` per matching hook and returns at once, so a hook
never blocks or slows the event that fires it, and a hook that fails never fails the event.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from . import activity, automations
from .config import Config, config_path
from .linear_cards import LINEAR_REF
from .model import HerdboardError, IoError, NotFoundError, is_automation_title
from .start import _lock, _read, _write, find_record, herdboard_command, notify, state_dir
from .store import ID_ALPHABET

EVENTS = ("card.moved", "card.merged", "card.finished", "factory.done")
ACTIONS = ("run", "notify", "automation")
HOOK_ID = re.compile(r"^h[0-9a-z]{3}$")
DEFAULT_TIMEOUT = 600
MAX_TIMEOUT = 3600
DEFINITIONS_LOCK = ".hooks.lock"
STATE_LOCK = ".hooks-state.lock"
# Set for a hook's command: a board change that the command makes fires no more hooks.
HOOK_VARIABLE = "HERDBOARD_HOOK"
# The event fields that a command gets as variables, each only when the event has it.
VARIABLES = {
    "event": "HERDBOARD_EVENT",
    "card": "HERDBOARD_CARD",
    "board": "HERDBOARD_BOARD",
    "column": "HERDBOARD_COLUMN",
    "checkout": "HERDBOARD_CHECKOUT",
    "worktree": "HERDBOARD_WORKTREE",
    "branch": "HERDBOARD_BRANCH",
    "base": "HERDBOARD_BASE",
    "pr_url": "HERDBOARD_PR_URL",
    "verdict": "HERDBOARD_VERDICT",
}
# The log line of a card that an automation spawned (see `automations.spawn`).
SPAWNED_PREFIX = "Spawned by automation "


class HookError(HerdboardError):
    def __init__(self, message, code="usage"):
        super().__init__(message)
        self.code = code


@dataclass
class Hook:
    id: str
    name: str
    event: str
    action: str
    # The column that a `card.moved` hook waits for, in any case. None is any column.
    to: str | None = None
    # A board name, or None for every board.
    board: str | None = None
    command: str | None = None
    automation: str | None = None
    timeout: int = DEFAULT_TIMEOUT
    enabled: bool = True


STRING_FIELDS = ("id", "name", "event", "to", "board", "action", "command", "automation")


def definitions_path(config: Config) -> Path:
    return config.todos_dir / ".herdboard" / "hooks.toml"


def load(config: Config) -> list[Hook]:
    """The hooks in the definitions file, in file order. Only the format is checked here: `doctor` and
    each write check the values, and a hook with a bad value never matches an event."""
    path = definitions_path(config)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as error:
        raise IoError(f"{path}: cannot read the hooks: {error}") from error
    except tomllib.TOMLDecodeError as error:
        raise HookError(f"{path}: invalid TOML: {error}", "format") from error
    entries = data.get("hook", [])
    if not isinstance(entries, list):
        raise HookError(f"{path}: `hook` must be a list of tables", "format")
    found = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise HookError(f"{path}: hook {number} is not a table", "format")
        values = {}
        for key in STRING_FIELDS:
            if key in entry:
                if not isinstance(entry[key], str):
                    raise HookError(f"{path}: hook {number}: {key} must be a string", "format")
                values[key] = entry[key]
        if "timeout" in entry:
            if not isinstance(entry["timeout"], int) or isinstance(entry["timeout"], bool):
                raise HookError(f"{path}: hook {number}: timeout must be a number of seconds", "format")
            values["timeout"] = entry["timeout"]
        if "enabled" in entry:
            if not isinstance(entry["enabled"], bool):
                raise HookError(f"{path}: hook {number}: enabled must be true or false", "format")
            values["enabled"] = entry["enabled"]
        for key in ("id", "name", "event", "action"):
            if not values.get(key):
                raise HookError(f"{path}: hook {number} has no {key}", "format")
        found.append(Hook(**values))
    return found


def _toml(items: list[Hook]) -> str:
    """The definitions file: one `[[hook]]` table per hook."""
    parts = ["# herdboard hooks. Change them with `herdboard hook` or the board's Hooks tab.\n"]
    for item in items:
        lines = ["", "[[hook]]"]
        for key in STRING_FIELDS:
            value = getattr(item, key)
            if value is not None:
                lines.append(f"{key} = {automations._toml_string(value)}")
        lines.append(f"timeout = {item.timeout}")
        lines.append(f"enabled = {'true' if item.enabled else 'false'}")
        parts.append("\n".join(lines) + "\n")
    return "".join(parts)


def save(config: Config, items: list[Hook]) -> None:
    path = definitions_path(config)
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_toml(items))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        temp = None
    except OSError as error:
        raise IoError(f"{path}: cannot write the hooks: {error}") from error
    finally:
        if temp is not None:
            Path(temp).unlink(missing_ok=True)


def get(config: Config, hook_id: str) -> Hook:
    for item in load(config):
        if item.id == hook_id:
            return item
    raise NotFoundError(f"No hook {hook_id}")


def _id_problem(items: list[Hook], hook_id: str) -> str | None:
    """Why a hook with this ID must not run: an ID that is not `h` and 3 letters or digits can name a file
    outside the hooks folder, and an ID used twice does not say which definition runs."""
    if not HOOK_ID.match(hook_id):
        return f"hook ID {hook_id!r} is not `h` and 3 letters or digits. Run `herdboard doctor`."
    if sum(item.id == hook_id for item in items) > 1:
        return f"hook ID {hook_id} is used twice. Run `herdboard doctor`."
    return None


def usable(items: list[Hook]) -> list[Hook]:
    """The hooks that can run: a hook with a bad or duplicate ID never fires."""
    return [item for item in items if _id_problem(items, item.id) is None]


def runnable(config: Config, hook_id: str) -> Hook:
    """The hook to run or test. Raises for an unknown hook, and for a bad or duplicate ID."""
    items = load(config)
    problem = _id_problem(items, hook_id)
    if problem is not None and any(item.id == hook_id for item in items):
        raise HookError(problem, "hook_id_invalid")
    return get(config, hook_id)


def _new_id(taken: set[str]) -> str:
    while True:
        candidate = "h" + "".join(secrets.choice(ID_ALPHABET) for _ in range(3))
        if candidate not in taken:
            return candidate


def _check(store, item: Hook, *, check_board: bool = True, check_automation: bool = True) -> Hook:
    """Check every field before a write. Returns the hook with its text fields trimmed. A change that keeps
    the saved board or automation passes False for it, so one that went missing after the save does not
    block a switch-off or an unrelated edit."""
    name = " ".join(item.name.split())
    if not name:
        raise HookError("A hook needs a name")
    if item.event not in EVENTS:
        raise HookError(f"Unknown event {item.event!r}. Use one of: {', '.join(EVENTS)}", "hook_event_invalid")
    if item.action not in ACTIONS:
        raise HookError(f"Unknown action {item.action!r}. Use one of: {', '.join(ACTIONS)}")
    to = item.to.strip() if item.to is not None else None
    if to is not None and item.event != "card.moved":
        raise HookError("Only a card.moved hook takes a column (--to)")
    board = item.board.strip() if item.board is not None else None
    if check_board and board and board != "inbox":
        try:
            store.resolve_board(board)
        except NotFoundError as error:
            raise HookError(f"No board named {board!r}", "unknown_board") from error
    command = item.command.strip() if item.command is not None else None
    if item.action == "run" and not command:
        raise HookError("A run hook needs a command")
    if item.action != "run" and command:
        raise HookError("Only a run hook takes a command")
    if item.action == "automation":
        if not item.automation:
            raise HookError("An automation hook needs an automation ID")
        if check_automation:
            try:
                automations.get(store.config, item.automation)
            except NotFoundError as error:
                raise HookError(f"No automation {item.automation}", "unknown_automation") from error
    elif item.automation:
        raise HookError("Only an automation hook takes an automation")
    if not 1 <= item.timeout <= MAX_TIMEOUT:
        raise HookError(f"The timeout must be 1 to {MAX_TIMEOUT} seconds")
    return replace(item, name=name, to=to or None, board=board or None, command=command or None)


def add(
    store,
    *,
    name: str,
    event: str,
    action: str,
    to: str | None = None,
    board: str | None = None,
    command: str | None = None,
    automation: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    enabled: bool = True,
) -> Hook:
    with _lock(DEFINITIONS_LOCK, wait=2):
        current = load(store.config)
        item = _check(
            store,
            Hook(
                id=_new_id({hook.id for hook in current}),
                name=name,
                event=event,
                action=action,
                to=to,
                board=board,
                command=command,
                automation=automation,
                timeout=timeout,
                enabled=enabled,
            ),
        )
        save(store.config, [*current, item])
    return item


def _change(store, hook_id: str, change) -> Hook:
    """Apply `change(item) -> item` to one hook and save it."""
    with _lock(DEFINITIONS_LOCK, wait=2):
        current = load(store.config)
        for index, item in enumerate(current):
            if item.id == hook_id:
                changed = change(item)
                changed = _check(
                    store,
                    changed,
                    check_board=changed.board != item.board,
                    check_automation=changed.automation != item.automation,
                )
                current[index] = changed
                save(store.config, current)
                return changed
    raise NotFoundError(f"No hook {hook_id}")


def edit(store, hook_id: str, **changes) -> Hook:
    """Change fields of a hook. A change of the event or the action clears the fields that the new one
    does not use: the column of a `card.moved` hook, the command of a run hook, the automation."""
    unknown = set(changes) - set(Hook.__dataclass_fields__) | ({"id"} & set(changes))
    if unknown:
        raise HookError(f"Cannot change {', '.join(sorted(unknown))}")

    def change(item: Hook) -> Hook:
        values = dict(changes)
        event = values.get("event", item.event)
        action = values.get("action", item.action)
        if event != "card.moved":
            values.setdefault("to", None)
        if action != "run":
            values.setdefault("command", None)
        if action != "automation":
            values.setdefault("automation", None)
        return replace(item, **values)

    return _change(store, hook_id, change)


def set_enabled(store, hook_id: str, enabled: bool) -> Hook:
    return _change(store, hook_id, lambda item: replace(item, enabled=enabled))


def remove(store, hook_id: str) -> Hook:
    with _lock(DEFINITIONS_LOCK, wait=2):
        current = load(store.config)
        found = next((item for item in current if item.id == hook_id), None)
        if found is None:
            raise NotFoundError(f"No hook {hook_id}")
        save(store.config, [item for item in current if item.id != hook_id])
    with _lock(STATE_LOCK, wait=2):
        state = read_state()
        if state.pop(hook_id, None) is not None:
            _write(_state_path(), state)
    return found


def fields(item: Hook) -> dict:
    return {key: getattr(item, key) for key in Hook.__dataclass_fields__}


def event_text(item: dict) -> str:
    """The event of a hook, with its column: `card.moved → Review`."""
    return f"{item['event']} → {item['to']}" if item.get("to") else item["event"]


def action_text(item: dict, titles: dict[str, str] | None = None) -> str:
    """The action of a hook: `run: <command>`, `notify`, or `automation: <id>` with the title from `titles`."""
    if item["action"] == "run":
        return f"run: {item.get('command') or ''}"
    if item["action"] == "automation":
        automation = item.get("automation") or ""
        title = (titles or {}).get(automation)
        return f"automation: {automation} {title}" if title else f"automation: {automation}"
    return item["action"]


# Last runs


def _state_path() -> Path:
    return state_dir() / "hooks.json"


def read_state() -> dict:
    return _read(_state_path())


def _record(hook_id: str, *, card: str | None, result: str, ok: bool) -> None:
    with _lock(STATE_LOCK, wait=2):
        state = read_state()
        state[hook_id] = {
            "last_run": datetime.now().astimezone().isoformat(timespec="seconds"),
            "last_card": card,
            "last_result": result,
            "last_ok": ok,
        }
        _write(_state_path(), state)


def listing(store) -> list[dict]:
    """Each hook with its last run, for the CLI and the board."""
    state = read_state()
    found = []
    for item in load(store.config):
        entry = state.get(item.id) if isinstance(state.get(item.id), dict) else {}
        found.append(
            {
                **fields(item),
                "last_run": entry.get("last_run"),
                "last_card": entry.get("last_card"),
                "last_result": entry.get("last_result"),
                "last_ok": entry.get("last_ok"),
            }
        )
    return found


def output_path(hook_id: str) -> Path:
    """The file that a run hook's command writes its output to, run after run."""
    if not HOOK_ID.match(hook_id):
        raise HookError(f"hook ID {hook_id!r} is not `h` and 3 letters or digits", "hook_id_invalid")
    return state_dir() / "hooks" / f"{hook_id}.log"


# Matching and dispatch


def spawned_by_automation(config: Config, ref: str, title: str | None = None) -> bool:
    """Whether an automation spawned the card: its log says so. A card whose log cannot be read counts
    by its title, which an automation starts with `Automation: `."""
    try:
        return any(entry["message"].startswith(SPAWNED_PREFIX) for entry in activity.read(config, ref))
    except HerdboardError:
        return bool(title) and is_automation_title(title)


def matching(config: Config, event: dict, items: list[Hook] | None = None) -> list[Hook]:
    """The enabled hooks of the event, its board and its column. An automation hook skips a card that an
    automation spawned, so an automation's own cards never spawn more."""
    items = load(config) if items is None else items
    found = []
    spawned = None
    for item in items:
        if not item.enabled or item.event != event.get("event"):
            continue
        board = item.board.strip() if item.board is not None else None
        if board and board != event.get("board"):
            continue
        to = item.to.strip() if item.to is not None else None
        if to and to.casefold() != str(event.get("column") or "").casefold():
            continue
        if item.action == "automation":
            if spawned is None:
                spawned = spawned_by_automation(config, event["card"], event.get("title"))
            if spawned:
                continue
        found.append(item)
    return found


def _card_place(store, ref: str) -> tuple[str | None, str | None]:
    """The board name and the title of a card, as far as they are known without Linear."""
    if LINEAR_REF.match(ref):
        # A Linear issue's board is the board of its started work's repository.
        found = find_record(ref.upper())
        if found is None:
            return None, None
        path = store.board_for_repository(found[1].get("repository"))
        if path is not None:
            return store.board_name(path), found[1].get("title")
        return None, found[1].get("title")
    card = store.show(ref, archived=True)
    return card.board, card.title


def place(store, ref: str) -> dict:
    """The card's board and title, for an event that fires after its start record is gone. Best effort:
    what cannot be read is left out, and the event then looks it up itself."""
    try:
        board, title = _card_place(store, ref)
    except Exception:
        return {}
    return {key: value for key, value in (("board", board), ("title", title)) if value is not None}


# Event fields and the start record fields they come from.
RECORD_FIELDS = {
    "checkout": "checkout",
    "worktree": "worktree_path",
    "branch": "branch",
    "base": "base",
    "pr_url": "pr_url",
}


def event_for(store, name: str, ref: str, data: dict) -> dict:
    """The event that a hook gets: its name, the card, its board and title, the time, the fields of the
    card's start record that `data` does not name, and `data`. Values that are not known are left out."""
    board, title = _card_place(store, ref)
    event = {
        "event": name,
        "card": ref,
        "board": board,
        "title": title,
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    found = find_record(ref)
    if found is not None:
        event.update({key: found[1].get(field) for key, field in RECORD_FIELDS.items() if key not in data})
    event.update({key: value for key, value in data.items() if value is not None})
    return {key: value for key, value in event.items() if value is not None}


def start_runner(argv: list[str], cwd: Path) -> None:
    """Start a hook's runner apart from this process: the event does not wait for it, and it outlives the
    board. Tests replace this function."""
    subprocess.Popen(
        argv,
        cwd=cwd,
        env=_runner_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _runner_environment() -> dict[str, str]:
    """This environment, with the herdr binary named, so a runner started outside a Herdr pane can notify."""
    env = dict(os.environ)
    if not env.get("HERDR_BIN_PATH"):
        found = shutil.which("herdr")
        if found:
            env["HERDR_BIN_PATH"] = str(Path(found).absolute())
    return env


def write_event(event: dict) -> Path:
    """Write the event for one runner. The runner deletes the file."""
    folder = state_dir() / "hooks" / "events"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=folder, prefix=f"{event.get('event', 'event')}-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(event, handle)
    except OSError as error:
        raise IoError(f"{folder}: cannot write the hook event: {error}") from error
    return Path(name)


def _config_file(store) -> Path:
    """The config file of the store: the runner reads the same boards."""
    return getattr(store, "config_file", None) or config_path()


def _dispatch(store, item: Hook, event: dict) -> None:
    """Start the runner of one hook for the event."""
    path = write_event(event)
    argv = shlex.split(herdboard_command(_config_file(store))) + ["hook", "exec", item.id, "--event-file", str(path)]
    try:
        start_runner(argv, Path.home())
    except OSError as error:
        path.unlink(missing_ok=True)
        raise HookError(f"cannot start the hook runner: {error}", "io") from error
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _log(store, ref: str, message: str) -> None:
    """Append a line to the card's log. Best effort: a hook never fails the event."""
    try:
        activity.append(store, ref, message, "herdboard")
    except Exception:
        pass


def fire(store, event_name: str, ref: str, **data) -> list[str]:
    """Start the runner of each enabled hook that matches the event, and return their IDs. Never raises:
    a dispatch failure goes to the card's log. A board change that a hook's command makes fires nothing."""
    if os.environ.get(HOOK_VARIABLE):
        return []
    started = []
    try:
        items = usable(load(store.config))
        if not any(item.enabled and item.event == event_name for item in items):
            return []
        event = event_for(store, event_name, ref, data)
        for item in matching(store.config, event, items):
            try:
                _dispatch(store, item, event)
            except Exception as error:
                _log(store, ref, f"Hook dispatch failed: hook {item.id}: {error}")
                continue
            started.append(item.id)
    except Exception as error:
        _log(store, ref, f"Hook dispatch failed: {error}")
    return started


def test(store, hook_id: str, ref: str) -> dict:
    """Fire one hook once for a card, with an event marked `"test": true`. It ignores whether the hook is on,
    and its board and column filters. Raises for an unknown hook or card, and for a failed dispatch."""
    item = runnable(store.config, hook_id)
    data = {"test": True}
    if not LINEAR_REF.match(ref):
        card = store.show(ref, archived=True)
        ref = card.ref
        if item.event == "card.moved":
            data["column"] = card.column
    else:
        ref = ref.upper()
    event = event_for(store, item.event, ref, data)
    _dispatch(store, item, event)
    return {"hook": item.id, "card": ref, "event": event}


# The runner


def _cwd(event: dict) -> Path:
    """Where a command runs: the card's worktree, else its checkout, else the home folder."""
    for key in ("worktree", "checkout"):
        if event.get(key) and Path(event[key]).is_dir():
            return Path(event[key])
    return Path.home()


def _command_environment(item: Hook, event: dict) -> dict[str, str]:
    env = dict(os.environ)
    for name in (*VARIABLES.values(), "HERDBOARD_EVENT_JSON"):
        env.pop(name, None)
    for key, name in VARIABLES.items():
        if event.get(key) is not None:
            env[name] = str(event[key])
    env["HERDBOARD_EVENT_JSON"] = json.dumps(event)
    env[HOOK_VARIABLE] = item.id
    return env


def _run_command(item: Hook, event: dict) -> tuple[str, bool]:
    """Run the hook's command with `sh -c`, its output appended to the hook's output file. The command's
    process group is killed at the timeout."""
    path = output_path(item.id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a", encoding="utf-8")
    except OSError as error:
        raise IoError(f"{path}: cannot write the hook output: {error}") from error
    with handle:
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        handle.write(f"=== {stamp} {event.get('event')} {event.get('card')}: {item.command}\n")
        handle.flush()
        try:
            process = subprocess.Popen(
                ["sh", "-c", item.command or ""],
                cwd=_cwd(event),
                env=_command_environment(item, event),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            raise HookError(f"cannot run sh: {error}") from error
        try:
            code = process.wait(timeout=item.timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            handle.write(f"=== timed out after {item.timeout}s\n")
            return f"timed out after {item.timeout}s", False
        handle.write(f"=== exit {code}\n")
    return f"exit {code}", code == 0


def _notify(event: dict) -> None:
    body = " ".join(filter(None, (event.get("card"), event.get("title"))))
    if event.get("column"):
        body += f" → {event['column']}"
    outcome = event.get("verdict") or event.get("status")
    if outcome:
        body += f": {outcome}"
    notify(f"herdboard: {event.get('event')}", body)


def _spawn(store, item: Hook, event: dict, config_file: Path | None) -> tuple[str, bool]:
    automation = automations.get(store.config, item.automation or "")
    trigger = (
        f"Triggered by hook {item.id}: {event.get('event')} on card {event.get('card')} "
        f"(board {event.get('board') or 'unknown'})"
    )
    result = automations.run(
        store, automation, datetime.now().astimezone(), config_file=config_file, extra_body=trigger
    )
    if result["card"] is None:
        return f"failed: {result['result']}", False
    if result["result"] != "started":
        return f"spawned {result['card']}: {result['result']}", False
    return f"spawned {result['card']}", True


def _log_line(hook_id: str, result: str) -> str:
    """The card's log line for a result: `exit 0`, `timed out after 600s`, `sent`, `spawned t8qq`, `failed: ...`."""
    if result.startswith("exit "):
        return f"Hook {hook_id} ran: {result}"
    if result == "sent":
        return f"Hook {hook_id} sent a notification"
    return f"Hook {hook_id} {result}"


def execute(store, hook_id: str, event_file: Path, config_file: Path | None = None) -> dict:
    """Run one hook for the event in `event_file`, then delete the file. The result goes to the card's log
    and to the last run state; a failure is a result too."""
    event_file = Path(event_file)
    try:
        event = json.loads(event_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise HookError(f"{event_file}: cannot read the hook event: {error}", "io") from error
    finally:
        event_file.unlink(missing_ok=True)
    if not isinstance(event, dict) or not isinstance(event.get("card"), str):
        raise HookError(f"{event_file}: the hook event names no card", "io")
    ref = event["card"]
    try:
        item = runnable(store.config, hook_id)
        if item.action == "run":
            result, ok = _run_command(item, event)
        elif item.action == "notify":
            _notify(event)
            result, ok = "sent", True
        elif item.action == "automation":
            result, ok = _spawn(store, item, event, config_file)
        else:
            result, ok = f"failed: unknown action {item.action!r}", False
    except HerdboardError as error:
        result, ok = f"failed: {error}", False
    _log(store, ref, _log_line(hook_id, result))
    try:
        _record(hook_id, card=ref, result=result, ok=ok)
    except HerdboardError:
        pass
    return {"hook": hook_id, "card": ref, "result": result, "ok": ok}
