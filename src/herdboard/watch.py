"""Watch: a wait that ends when one of the named cards changes.

The caller blocks until a card moves, gets a new activity log entry, a new attachment, a new commit
on its branch, or leaves the board. An orchestrating agent that runs several cards reads one JSON
object per change instead of polling `show` in a shell loop.

The wait is a series of reads: no lock, no Herdr call. A tick stats the card's files and reads
the branch HEAD; it reads the card and its board again only after one of them changes.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from . import activity, attachments, git_changes, start
from .config import Config
from .model import ConflictError, HerdboardError, NotFoundError
from .store import CardView

# How long a tick waits before it reads the cards again.
POLL_SECONDS = 1.0
# The card fields whose change makes a `text` change. `checked` follows the done column.
TEXT_FIELDS = ("title", "body", "tags", "due", "type", "parent")
# A branch HEAD that no caller read yet, so the snapshot reads it.
UNREAD = object()


class WatchError(HerdboardError):
    """A card that a local watch cannot see change."""

    code = "watch_linear"


@dataclass
class Snapshot:
    """One read of a card: its view, its log, its attachments and the files that hold them."""

    card: CardView | None
    entries: list[dict]
    names: set[str]
    head: str | None
    paths: list[Path]
    signature: list[tuple[int, int] | None]
    gone: bool


def card_paths(folder: Path | None) -> list[Path]:
    """The files whose change ends the wait: the board, and the card's own files.

    `folder` comes from `store.card_dir`, which names `cards/<ref>` on the board and
    `archive/<ref>` for an archived card, so the board is two folders up. The card itself is
    not read, because the signature must be taken before the content reads.
    """
    if folder is None:
        return []
    board = folder.parent.parent
    return [board / "board.toml", folder / "card.md", folder / "log.md", folder / "attachments"]


def signature(paths: list[Path]) -> list[tuple[int, int] | None]:
    """The time and size of each path; a missing path counts as None."""
    found = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            found.append(None)
        else:
            found.append((stat.st_mtime_ns, stat.st_size))
    return found


def snapshot(store, config: Config, ref: str, previous_paths: list[Path], head=UNREAD) -> Snapshot:
    """One read of a card. A card that left the board keeps the paths that it had.

    The signature is taken before the content reads, so a write that lands during a read shows
    in the next tick's signature and is not lost between the two.
    """
    paths = card_paths(store.card_dir(ref))
    read = signature(paths)
    try:
        card = store.show(ref, archived=True)
    except NotFoundError:
        paths = list(previous_paths)
        return Snapshot(
            card=None,
            entries=[],
            names=set(),
            head=None,
            paths=paths,
            signature=signature(paths),
            gone=True,
        )
    entries = activity.read(config, ref)
    names = {item["name"] for item in attachments.listing(config, ref)}
    return Snapshot(
        card=card,
        entries=entries,
        names=names,
        head=branch_head(ref) if head is UNREAD else head,
        paths=paths,
        signature=read,
        gone=False,
    )


def diff(before: Snapshot, after: Snapshot) -> list[dict]:
    """The change records between two reads of a card."""
    if after.gone:
        return [{"kind": "gone"}]
    card, other = before.card, after.card
    changes = []
    if card.archived != other.archived:
        changes.append({"kind": "archived", "from": card.archived, "to": other.archived})
    if card.column != other.column:
        changes.append({"kind": "column", "from": card.column, "to": other.column})
    if card.board != other.board:
        changes.append({"kind": "board", "from": card.board, "to": other.board})
    fields = [field for field in TEXT_FIELDS if getattr(card, field) != getattr(other, field)]
    if fields:
        changes.append({"kind": "text", "fields": fields})
    added = sorted(after.names - before.names)
    removed = sorted(before.names - after.names)
    if added or removed:
        changes.append({"kind": "attachments", "added": added, "removed": removed})
    entries = after.entries[len(before.entries) :]
    if entries:
        changes.append({"kind": "log", "entries": entries})
    # A head that goes to or from None follows the start record or worktree, not a new commit.
    if before.head and after.head and before.head != after.head:
        changes.append({"kind": "commit", "from": before.head, "to": after.head})
    return changes


def baseline(snap: Snapshot) -> dict:
    """The state of a card when the wait started, so a caller can close the gap before its own read."""
    last = snap.entries[-1] if snap.entries else None
    return {
        "column": snap.card.column,
        "board": snap.card.board,
        "archived": snap.card.archived,
        "log_count": len(snap.entries),
        "log_last": f"{last['time']} · {last['author']} · {last['message'].splitlines()[0]}" if last else None,
        "head": snap.head,
    }


def branch_head(ref: str) -> str | None:
    """The commit at the branch HEAD of a card's worktree, or None for a card without one."""
    found = start.find_record(ref)
    if found is None:
        return None
    worktree = start.text_state(found[1], "worktree_path")
    if not worktree:
        return None
    return git_changes.head(Path(worktree))


def wait(
    store,
    config: Config,
    refs: list[str],
    timeout: float | None = None,
    interval: float | None = None,
    clock=time.monotonic,
    sleep=time.sleep,
    head=branch_head,
) -> dict:
    """Block until one of `refs` changes, or until `timeout` seconds pass.

    Returns one result object: the changed cards with the log entries that they got, and the
    baseline of every watched card. A card that does not exist yet fails at once.
    """
    interval = POLL_SECONDS if interval is None else interval
    before = {}
    for ref in refs:
        try:
            snap = snapshot(store, config, ref, [], head=head(ref))
        except ConflictError:
            # A delete or an unarchive writes board.toml and moves the folder in two steps.
            snap = snapshot(store, config, ref, [], head=head(ref))
        if snap.gone:
            raise NotFoundError(f"No card {ref}")
        before[ref] = snap
    started = {ref: baseline(snap) for ref, snap in before.items()}
    deadline = None if timeout is None else clock() + timeout

    def timed_out() -> dict:
        return {"reason": "timeout", "refs": list(refs), "changed": {}, "baseline": started}

    while True:
        if deadline is not None and clock() >= deadline:
            return timed_out()
        sleep(interval if deadline is None else min(interval, deadline - clock()))
        # A sleep that reaches the deadline reads nothing: the caller asked to stop here.
        if deadline is not None and clock() >= deadline:
            return timed_out()
        changed = {}
        for ref in refs:
            previous = before[ref]
            current_head = head(ref)
            # A commit writes no card file, so the branch HEAD of every watched card costs one read a tick.
            if signature(previous.paths) == previous.signature and current_head == previous.head:
                continue
            try:
                after = snapshot(store, config, ref, previous.paths, head=current_head)
            except ConflictError:
                # The card is between the two steps of another writer. Keep the old read and retry.
                continue
            before[ref] = after
            changes = diff(previous, after)
            if changes:
                changed[ref] = {"changes": changes, "card": after.card, "log": after.entries[len(previous.entries) :]}
        if changed:
            return {"reason": "change", "refs": list(refs), "changed": changed, "baseline": started}
