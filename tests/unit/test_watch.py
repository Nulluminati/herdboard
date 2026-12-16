"""Watch: a wait that ends when one of the named cards changes."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from herdboard import activity, attachments, watch
from herdboard.config import load_config
from herdboard.model import ConflictError, NotFoundError
from herdboard.store import Store
from support.git_env import isolated
from support.herdboard_cli import CliTestCase


class Loop:
    """A fake clock: a sleep adds its length to the time and runs the next step of the script.

    A test that would wait forever stops with an AssertionError instead.
    """

    def __init__(self, steps=(), start=0.0, limit=10.0):
        self.now = start
        self.steps = list(steps)
        self.limit = limit

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > self.limit:
            raise AssertionError(f"the wait did not end within {self.limit} seconds")
        if self.steps:
            self.steps.pop(0)()


class WatchTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.config_object = load_config(self.config)
        self.store = Store(self.config_object)
        self.heads = {}

    def head(self, ref):
        return self.heads.get(ref)

    def wait(self, refs, steps=(), timeout=None):
        """One watch of `refs` with the fake clock, run at `steps`."""
        loop = Loop(steps)
        result = watch.wait(
            self.store,
            self.config_object,
            list(refs),
            timeout=timeout,
            clock=loop.clock,
            sleep=loop.sleep,
            head=self.head,
        )
        return result, loop

    def add(self, *args):
        return self.run_json("add", *args)["card"]["ref"]

    def test_a_column_move_ends_the_wait(self):
        ref = self.add("ship")
        result, _ = self.wait([ref], [lambda: self.store.move(ref, "In progress")])
        self.assertEqual(result["reason"], "change")
        self.assertEqual(result["refs"], [ref])
        entry = result["changed"][ref]
        self.assertEqual(entry["changes"], [{"kind": "column", "from": "Backlog", "to": "In progress"}])
        self.assertEqual(entry["card"].column, "In progress")
        self.assertEqual(entry["log"], [])
        self.assertEqual(result["baseline"][ref]["column"], "Backlog")

    def test_a_log_entry_ends_the_wait(self):
        ref = self.add("ship")
        result, _ = self.wait([ref], [lambda: activity.append(self.store, ref, "Fix finding 2", "claude")])
        entry = result["changed"][ref]
        self.assertEqual([change["kind"] for change in entry["changes"]], ["log"])
        [added] = entry["changes"][0]["entries"]
        self.assertEqual((added["author"], added["message"]), ("claude", "Fix finding 2"))
        self.assertEqual(entry["log"], [added])
        self.assertEqual(result["baseline"][ref]["log_count"], 0)
        self.assertIsNone(result["baseline"][ref]["log_last"])

    def test_a_commit_ends_the_wait(self):
        ref = self.add("ship")
        self.heads[ref] = "aaa1111"

        def commit():
            self.heads[ref] = "bbb2222"

        result, _ = self.wait([ref], [commit])
        entry = result["changed"][ref]
        self.assertEqual(entry["changes"], [{"kind": "commit", "from": "aaa1111", "to": "bbb2222"}])
        self.assertEqual(result["baseline"][ref]["head"], "aaa1111")

    def test_a_head_that_appears_is_not_a_commit(self):
        ref = self.add("ship")

        def start():
            self.heads[ref] = "abc1234"

        result, _ = self.wait([ref], [start, lambda: self.store.move(ref, "In progress")])
        entry = result["changed"][ref]
        self.assertEqual(entry["changes"], [{"kind": "column", "from": "Backlog", "to": "In progress"}])
        self.assertIsNone(result["baseline"][ref]["head"])

    def test_a_head_that_goes_is_not_a_commit(self):
        ref = self.add("ship")
        self.heads[ref] = "abc1234"

        def finish():
            self.heads[ref] = None

        result, _ = self.wait([ref], [finish, lambda: self.store.move(ref, "In progress")])
        entry = result["changed"][ref]
        self.assertEqual(entry["changes"], [{"kind": "column", "from": "Backlog", "to": "In progress"}])
        self.assertEqual(result["baseline"][ref]["head"], "abc1234")

    def test_branch_head_reads_the_start_record(self):
        self.enterContext(mock.patch.dict(os.environ, isolated()))
        worktree = Path(self.tmp.name) / "work"
        worktree.mkdir()
        subprocess.run(["git", "-C", str(worktree), "init", "-q", "-b", "main"], check=True, capture_output=True)
        (worktree / "app.py").write_text("one\n")
        subprocess.run(["git", "-C", str(worktree), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-q", "-m", "init"], check=True, capture_output=True)
        found = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        )
        ref = self.add("ship")
        state = Path(os.environ["XDG_STATE_HOME"]) / "herdboard"
        state.mkdir(parents=True, exist_ok=True)
        (state / "starts.json").write_text(json.dumps({ref: {"ref": ref, "worktree_path": str(worktree)}}))
        self.assertEqual(watch.branch_head(ref), found.stdout.strip())
        self.assertIsNone(watch.branch_head("tzzz"))

    def test_a_text_edit_and_an_attachment_end_the_wait(self):
        ref = self.add("ship")
        result, _ = self.wait([ref], [lambda: self.store.edit(ref, title="Ship it now")])
        entry = result["changed"][ref]
        self.assertEqual([change["kind"] for change in entry["changes"]], ["text"])
        self.assertEqual(entry["changes"][0]["fields"], ["title"])
        self.assertEqual(entry["card"].title, "Ship it now")

        source = Path(self.tmp.name) / "spec.md"
        source.write_text("the spec\n")
        result, _ = self.wait([ref], [lambda: attachments.add(self.store, ref, source)])
        entry = result["changed"][ref]
        self.assertEqual([change["kind"] for change in entry["changes"]], ["attachments"])
        self.assertEqual(entry["changes"][0]["added"], ["spec.md"])
        self.assertEqual(entry["changes"][0]["removed"], [])

    def test_a_deleted_card_ends_the_wait(self):
        ref = self.add("ship")
        result, _ = self.wait([ref], [lambda: self.store.delete(ref)])
        entry = result["changed"][ref]
        self.assertEqual(entry["changes"], [{"kind": "gone"}])
        self.assertIsNone(entry["card"])

    def test_an_archived_card_that_comes_back_ends_the_wait(self):
        ref = self.add("ship", "--column", "Done")
        self.store.archive(ref)
        result, _ = self.wait([ref], [lambda: self.store.unarchive(ref)])
        entry = result["changed"][ref]
        self.assertEqual(
            entry["changes"],
            [{"kind": "archived", "from": True, "to": False}, {"kind": "column", "from": "Archive", "to": "Done"}],
        )
        self.assertEqual(entry["card"].column, "Done")
        self.assertTrue(result["baseline"][ref]["archived"])

    def test_a_timeout_returns_the_baseline(self):
        ref = self.add("ship")
        result, loop = self.wait([ref], timeout=5)
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(result["changed"], {})
        self.assertEqual(loop.now, 5.0)
        baseline = result["baseline"][ref]
        self.assertEqual(baseline["column"], "Backlog")
        self.assertEqual(baseline["log_count"], 0)
        self.assertIsNone(baseline["log_last"])
        self.assertIsNone(baseline["head"])

    def test_a_timeout_of_zero_returns_at_once(self):
        ref = self.add("ship")
        result, loop = self.wait([ref], timeout=0)
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(loop.now, 0.0)

    def test_a_timeout_that_ends_inside_the_poll_does_not_read_past_it(self):
        ref = self.add("ship")
        read = Store.show
        reads = []

        def counted(store, card, archived=False):
            reads.append(card)
            return read(store, card, archived=archived)

        with mock.patch.object(Store, "show", counted):
            result, loop = self.wait([ref], timeout=0.5)
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(loop.now, 0.5)
        # The baseline read only: the tick never runs after the deadline.
        self.assertEqual(len(reads), 1)

    def test_a_write_during_a_read_is_reported_on_the_next_tick(self):
        ref = self.add("ship")
        listed = attachments.listing
        appended = []

        def list_then_append(config, card):
            names = listed(config, card)
            if not appended:
                appended.append(True)
                activity.append(self.store, ref, "Late entry", "claude")
            return names

        with mock.patch.object(watch.attachments, "listing", list_then_append):
            result, _ = self.wait([ref])
        entry = result["changed"][ref]
        self.assertEqual([change["kind"] for change in entry["changes"]], ["log"])
        self.assertEqual([added["message"] for added in entry["changes"][0]["entries"]], ["Late entry"])

    def test_a_conflict_during_a_read_does_not_end_the_wait(self):
        ref = self.add("ship")
        read = Store.show
        reads = []

        def conflict_once(store, card, archived=False):
            reads.append(card)
            if len(reads) == 2:
                raise ConflictError(f"{card} changed on disk; retry")
            return read(store, card, archived=archived)

        with mock.patch.object(Store, "show", conflict_once):
            result, _ = self.wait([ref], [lambda: self.store.move(ref, "In progress")])
        self.assertEqual(result["reason"], "change")
        self.assertEqual(result["changed"][ref]["changes"][0]["kind"], "column")
        self.assertEqual(len(reads), 3)

    def test_a_conflict_at_the_start_is_retried_once(self):
        ref = self.add("ship")
        read = Store.show
        reads = []

        def conflict_once(store, card, archived=False):
            reads.append(card)
            if len(reads) == 1:
                raise ConflictError(f"{card} changed on disk; retry")
            return read(store, card, archived=archived)

        with mock.patch.object(Store, "show", conflict_once):
            result, _ = self.wait([ref], [lambda: self.store.move(ref, "In progress")])
        self.assertEqual(result["changed"][ref]["changes"][0]["kind"], "column")
        self.assertEqual(len(reads), 3)

    def test_two_changed_cards_are_both_reported(self):
        first, second = self.add("one"), self.add("two")

        def move_both():
            self.store.move(first, "In progress")
            self.store.move(second, "In progress")

        result, _ = self.wait([first, second], [move_both])
        self.assertEqual(sorted(result["changed"]), sorted([first, second]))
        self.assertEqual(sorted(result["baseline"]), sorted([first, second]))
        for ref in (first, second):
            self.assertEqual(result["changed"][ref]["changes"][0]["to"], "In progress")
            self.assertEqual(result["baseline"][ref]["column"], "Backlog")

    def test_a_ref_that_is_gone_at_the_start_raises_not_found(self):
        loop = Loop()
        with self.assertRaises(NotFoundError):
            watch.wait(self.store, self.config_object, ["tzzz"], clock=loop.clock, sleep=loop.sleep, head=self.head)


if __name__ == "__main__":
    unittest.main()
