"""The agent cost of a card: Herdr's cost tokens of the agent panes in the card's workspace, kept in `cost.json`."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdboard import costs, start
from herdboard.config import load_config
from herdboard.store import CardView, Store
from support.herdboard_store import write_board


def agent(pane, cost, session="s1", kind="claude", workspace=None, token=None):
    return {
        "agent": kind,
        "pane_id": pane,
        "workspace_id": workspace or pane.split(":")[0],
        "agent_session": {"value": session} if session else None,
        "tokens": {token or f"{kind}_cost": cost} if cost is not None else {},
    }


class FakeHerdr:
    """Answers `workspace list` and `agent list`, and records every call."""

    def __init__(self):
        self.calls = []
        self.workspaces = []
        self.agents = []
        self.down = False

    def __call__(self, argv, timeout=120):
        args = argv[1:]
        self.calls.append(args)
        if self.down:
            raise OSError("no herdr")
        operation = " ".join(args[:2])
        result = {}
        if operation == "workspace list":
            result = {"workspaces": self.workspaces}
        elif operation == "agent list":
            result = {"agents": self.agents}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": result}), "")


class CostTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}))
        config = self.root / "config.toml"
        config.write_text(f'todos_dir = "{self.root / "todos"}"\n')
        self.store = Store(load_config(config))
        board = write_board(self.root / "todos", "inbox", [("Todo", [{"id": "t3m9", "title": "One"}])])
        self.folder = board / "cards" / "t3m9"

    def write_ledger(self, sessions):
        (self.folder / "cost.json").write_text(json.dumps({"sessions": sessions}), encoding="utf-8")


class AmountTests(unittest.TestCase):
    def test_parse_amount_reads_a_dollar_token(self):
        self.assertEqual(costs.parse_amount("$0.611"), 0.611)
        self.assertEqual(costs.parse_amount(" $127.208 "), 127.208)
        self.assertEqual(costs.parse_amount("$0"), 0.0)

    def test_parse_amount_refuses_other_text(self):
        for text in (None, "", "0.61", "$", "$abc", "€1.00", "$-1", 3, "$nan"):
            self.assertIsNone(costs.parse_amount(text), text)

    def test_label_has_two_decimals(self):
        self.assertEqual(costs.label(4.2149), "$4.21")
        self.assertEqual(costs.label(0), "$0.00")

    def test_total_sums_the_sessions_and_counts_them(self):
        ledger = {"sessions": [{"cost": 1.5}, {"cost": 2.25}]}
        self.assertEqual(costs.total(ledger), (3.75, 2))
        self.assertEqual(costs.total({"sessions": []}), (0.0, 0))


class LedgerTests(CostTestCase):
    def test_a_card_without_a_ledger_reads_empty(self):
        self.assertEqual(costs.read(self.store.config, "t3m9"), {"sessions": []})

    def test_an_unreadable_ledger_reads_empty(self):
        (self.folder / "cost.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(costs.read(self.store.config, "t3m9"), {"sessions": []})
        (self.folder / "cost.json").write_text('{"sessions": [{"cost": "x"}, 4]}', encoding="utf-8")
        self.assertEqual(costs.read(self.store.config, "t3m9"), {"sessions": []})

    def test_a_ledger_entry_without_the_writers_keys_or_a_finite_cost_reads_empty(self):
        for entry in (
            {"pane": "w1:p1", "cost": 1.0},
            {"session": "s1", "cost": 1.0},
            {"pane": "w1:p1", "session": "s1", "cost": float("inf")},
            {"pane": "w1:p1", "session": "s1", "cost": float("nan")},
            {"pane": "w1:p1", "session": "s1", "cost": True},
        ):
            with self.subTest(entry=entry):
                self.write_ledger([entry])
                self.assertEqual(costs.read(self.store.config, "t3m9"), {"sessions": []})

    def test_record_replaces_a_malformed_ledger_without_an_error(self):
        self.write_ledger([{"pane": "w1:p1", "cost": 1.0}])
        costs.record(self.store, "t3m9", [agent("w1:p1", "$0.50")])
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (0.5, 1))

    def test_a_card_without_a_folder_reads_empty(self):
        self.assertEqual(costs.read(self.store.config, "tzzz"), {"sessions": []})

    def test_record_writes_each_pane_and_session(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", "$0.611"), agent("w1:p2", "$1.00", "s2", "pi")])
        ledger = costs.read(self.store.config, "t3m9")
        found = [(s["pane"], s["session"], s["agent"], s["cost"]) for s in ledger["sessions"]]
        self.assertEqual(found, [("w1:p1", "s1", "claude", 0.611), ("w1:p2", "s2", "pi", 1.0)])
        self.assertTrue(all(s["seen"] for s in ledger["sessions"]))
        self.assertEqual(costs.total(ledger), (1.611, 2))

    def test_a_lower_later_value_does_not_lower_the_cost(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", "$2.50")])
        costs.record(self.store, "t3m9", [agent("w1:p1", "$0.10")])
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (2.5, 1))

    def test_a_higher_value_replaces_the_cost(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", "$2.50")])
        costs.record(self.store, "t3m9", [agent("w1:p1", "$3.00")])
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (3.0, 1))

    def test_a_new_session_in_the_same_pane_adds_up(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", "$2.50", "s1")])
        costs.record(self.store, "t3m9", [agent("w1:p1", "$0.50", "s2")])
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (3.0, 2))

    def test_codex_and_entries_without_a_session_count(self):
        costs.record(self.store, "t3m9", [agent("w1:p3", "$0.25", None, "codex")])
        ledger = costs.read(self.store.config, "t3m9")
        self.assertEqual([(s["session"], s["agent"]) for s in ledger["sessions"]], [(None, "codex")])

    def test_entries_without_a_cost_token_are_skipped(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", None), agent("w1:p2", "n/a")])
        self.assertFalse((self.folder / "cost.json").exists())

    def test_record_keeps_the_ledger_when_the_card_is_archived_under_the_lock(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", "$1.00")])
        self.store.archive("t3m9")
        costs.record(self.store, "t3m9", [agent("w1:p2", "$2.00", "s2")])
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (3.0, 2))
        self.assertFalse((self.folder / "cost.json").exists())


class MarkTests(CostTestCase):
    def test_mark_sets_the_cost_of_cards_with_a_ledger_also_archived_and_linear(self):
        costs.record(self.store, "t3m9", [agent("w1:p1", "$1.00")])
        self.store.archive("t3m9")
        linear = self.root / "todos" / ".herdboard" / "linear" / "ENG-12"
        linear.mkdir(parents=True)
        (linear / "cost.json").write_text(json.dumps({"sessions": [{"pane": "p", "session": None, "cost": 2.5}]}))
        cards = [
            CardView(ref=ref, board="b", path=None, column="Todo", title="x", checked=False, due=None, tags=[], body=[])
            for ref in ("t3m9", "ENG-12", "tzzz")
        ]
        costs.mark(self.store.config, cards)
        self.assertEqual([c.cost for c in cards], [1.0, 2.5, None])


class CaptureTests(CostTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeHerdr()
        self.enterContext(mock.patch.object(start, "command", self.fake))
        self.worktree = self.root / "work"
        self.worktree.mkdir()
        self.fake.workspaces = [
            {"workspace_id": "wA", "worktree": {"checkout_path": str(self.worktree)}},
            {"workspace_id": "wB", "worktree": {"checkout_path": str(self.root)}},
        ]
        self.fake.agents = [
            agent("wA:p1", "$1.25"),
            agent("wA:p2", "$0.50", "s2", "pi"),
            agent("wA:p3", None),
            agent("wB:p1", "$9.00", "s3"),
        ]
        self.record = {"ref": "t3m9", "mode": "repo", "workspace_id": "wA", "worktree_path": str(self.worktree)}
        path = start.state_dir() / "starts.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"t3m9": self.record}), encoding="utf-8")

    def test_capture_keeps_only_the_panes_of_the_cards_workspace(self):
        costs.capture(self.store, "t3m9")
        ledger = costs.read(self.store.config, "t3m9")
        self.assertEqual([s["pane"] for s in ledger["sessions"]], ["wA:p1", "wA:p2"])
        self.assertEqual(costs.total(ledger), (1.75, 2))

    def test_capture_finds_the_workspace_by_the_worktree_when_herdr_gave_the_id_to_another(self):
        self.record["workspace_id"] = "wB"
        (start.state_dir() / "starts.json").write_text(json.dumps({"t3m9": self.record}), encoding="utf-8")
        costs.capture(self.store, "t3m9")
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (1.75, 2))

    def test_capture_with_a_workspace_uses_it(self):
        costs.capture(self.store, "t3m9", workspace="wB")
        self.assertEqual(costs.total(costs.read(self.store.config, "t3m9")), (9.0, 1))

    def test_capture_of_a_card_without_a_start_record_records_nothing(self):
        (start.state_dir() / "starts.json").write_text("{}", encoding="utf-8")
        costs.capture(self.store, "t3m9")
        self.assertFalse((self.folder / "cost.json").exists())
        self.assertEqual(self.fake.calls, [])

    def test_a_herdr_error_is_reported_and_does_not_stop_the_caller(self):
        self.fake.down = True
        with mock.patch("sys.stderr") as stderr:
            costs.capture(self.store, "t3m9")
        self.assertIn("cost", "".join(call.args[0] for call in stderr.write.call_args_list))
        self.assertFalse((self.folder / "cost.json").exists())


if __name__ == "__main__":
    unittest.main()
