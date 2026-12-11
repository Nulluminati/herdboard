"""Helpers for tests of the card cost capture (`herdboard.costs`)."""

from unittest import mock

from herdboard import costs


def cost_agent(pane, cost, session="s1", kind="claude"):
    """A `herdr agent list` entry of an agent pane with a cost token."""
    return {
        "agent": kind,
        "pane_id": pane,
        "workspace_id": pane.split(":")[0],
        "agent_session": {"value": session},
        "tokens": {f"{kind}_cost": cost},
    }


def mark_captures(calls, real=False):
    """Patch `costs.capture` to add `["cost", "capture", ref]` to `calls`, the fake Herdr's call list,
    so a test sees where the capture runs among the Herdr calls. With `real`, the capture also runs, first."""
    original = costs.capture

    def capture(store, ref, *args, **kwargs):
        if real:
            original(store, ref, *args, **kwargs)
        calls.append(["cost", "capture", ref])

    return mock.patch.object(costs, "capture", capture)


def before(calls, first, then):
    """True when the first call that starts with `first` comes before every call that starts with `then`."""
    indexes = [i for i, call in enumerate(calls) if call[: len(first)] == list(first)]
    later = [i for i, call in enumerate(calls) if call[: len(then)] == list(then)]
    return bool(indexes) and bool(later) and indexes[0] < min(later)


def captured_before_each_close(calls, close=("pane", "close")):
    """True when the calls have a close, and each run of close calls comes right after a cost capture."""
    found = False
    for index, call in enumerate(calls):
        if call[: len(close)] != list(close):
            continue
        found = True
        start = index
        while start > 0 and calls[start - 1][: len(close)] == list(close):
            start -= 1
        if start == 0 or calls[start - 1][:2] != ["cost", "capture"]:
            return False
    return found
