"""Hand the user's decision on an agent review to the card's live work agent, and log it on the card."""

from collections.abc import Callable
from pathlib import Path

from . import activity, start
from .model import HerdboardError
from .store import CardView


class DecisionError(HerdboardError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def parse_numbers(text: str) -> list[int]:
    """The finding numbers of a comma list such as `1,3`: sorted, each once. Raises on anything but numbers from 1."""
    numbers = set()
    for item in text.split(","):
        item = item.strip()
        if not item.isdigit() or int(item) < 1:
            raise DecisionError(f"Give finding numbers as a comma list, such as 1,3: {text!r}", "usage")
        numbers.add(int(item))
    return sorted(numbers)


def decision_text(fix: list[int], skip: list[int], note: str | None) -> str:
    """The decision in words, such as `fix 1, 3. Skip 2. Note: keep the API`."""
    parts = []
    if fix:
        parts.append("fix " + ", ".join(map(str, fix)) + ".")
    if skip:
        parts.append("Skip " + ", ".join(map(str, skip)) + ".")
    if note:
        parts.append(f"Note: {note}")
    return " ".join(parts)


def _sentence(text: str) -> str:
    return text if text.endswith((".", "!", "?")) else text + "."


def decide(
    store,
    ref: str,
    fix: list[int],
    skip: list[int],
    note: str | None,
    move: Callable[[], CardView | None],
    config_file: Path | None = None,
) -> dict:
    """Log the decision, move the card back to work when there is work, and prompt the card's agent.

    `move` moves the card to the start column and returns it. A decision that only skips findings
    asks for no work, so the card stays in its column.

    Nothing changes when the card has no live agent. A failed prompt leaves the decision logged, logs
    the failure, and raises.
    """
    note = (note or "").strip() or None
    if not fix and not skip and not note:
        raise DecisionError("Give the decision: --fix, --skip or --note", "usage")
    both = sorted(set(fix) & set(skip))
    if both:
        raise DecisionError("Findings in both --fix and --skip: " + ", ".join(map(str, both)), "usage")
    found = start.find_record(ref)
    if found is None or not found[1].get("agent_name"):
        raise DecisionError(f"{ref} has no agent; start the card first", "not_started")
    record = found[1]
    if not start.agent_live(record):
        raise DecisionError(f"No agent runs for {ref}, so the decision has no target", "agent_unavailable")
    work = bool(fix or note)
    card = move() if work else None
    text = decision_text(fix, skip, note)
    activity.append(store, ref, f"Review decision: {text}", activity.author())
    command = start.herdboard_command(config_file)
    findings = (record.get("agent_reviewed") or {}).get("findings")
    prompt = [f"The user decided on the agent review of card {ref}: {_sentence(text)}"]
    if findings:
        prompt.append(f"The findings: {findings}.")
    if work:
        prompt.append(
            "Make only the changes that the decision asks for. "
            f"Commit them, then move the card to Review: `{command} --json move {ref} Review`."
        )
    else:
        prompt.append("Change no code for this review.")
    try:
        start.herdr("agent", "prompt", record["pane_id"], " ".join(prompt))
    except HerdboardError as error:
        activity.append(store, ref, f"The review decision did not reach the agent: {error}", "herdboard")
        raise
    return {
        "ref": ref,
        "decision": {"fix": fix, "skip": skip, "note": note},
        "agent": record["agent_name"],
        "pane_id": record["pane_id"],
        "card": card,
    }
