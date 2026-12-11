"""The Herdr agent event hook records a card's cost only for a pane in a started card's workspace."""

import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from support.paths import ROOT
from support.scripts import load_script

record_cost = load_script("record_cost")


class RecordCostHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name) / "herdboard"
        state.mkdir()
        (state / "starts.json").write_text(
            json.dumps({"t3m9": {"ref": "t3m9", "workspace_id": "wMQ"}, "broken": "x"}), encoding="utf-8"
        )
        self.popen = self.enterContext(patch.object(record_cost.subprocess, "Popen"))
        self.env = {"XDG_STATE_HOME": self.tmp.name, "HERDR_PLUGIN_ROOT": "/plugins/herdboard"}

    def run_hook(self, event, pane=None):
        # The invocation context names the focused pane, never the event's pane.
        context = {"workspace_id": "wMQ", "focused_pane_id": "wMQ:p1"}
        env = {
            **self.env,
            "HERDR_PLUGIN_EVENT_JSON": json.dumps(event),
            "HERDR_PLUGIN_CONTEXT_JSON": json.dumps(context),
        }
        with patch.dict(os.environ, env):
            os.environ.pop("HERDR_PANE_ID", None)
            if pane is not None:
                os.environ["HERDR_PANE_ID"] = pane
            return record_cost.main()

    def started(self):
        return self.popen.call_args.args[0][-1] if self.popen.called else None

    def test_record_cost_starts_for_a_pane_in_a_started_cards_workspace(self):
        event = {"event": "pane.agent_status_changed", "data": {"pane_id": "wMQ:p2", "workspace_id": "wMQ"}}
        self.assertEqual(self.run_hook(event), 0)
        argv = self.popen.call_args.args[0]
        self.assertEqual(
            argv,
            [
                "uv",
                "run",
                "--quiet",
                "--project",
                "/plugins/herdboard",
                "herdboard",
                "record-cost",
                "--workspace",
                "wMQ",
            ],
        )
        self.assertTrue(self.popen.call_args.kwargs["start_new_session"])
        self.popen.return_value.wait.assert_not_called()

    def test_record_cost_starts_nothing_for_a_pane_of_another_workspace(self):
        event = {"event": "pane.agent_status_changed", "data": {"pane_id": "wA8:p4", "workspace_id": "wA8"}}
        self.assertEqual(self.run_hook(event), 0)
        self.popen.assert_not_called()

    def test_record_cost_reads_the_event_not_the_invocation_context(self):
        # The context names a pane of the started card; the event's pane is elsewhere.
        self.run_hook({"event": "pane.agent_status_changed", "data": {"pane_id": "wA8:p4", "workspace_id": "wA8"}})
        self.popen.assert_not_called()

    def test_record_cost_prefers_the_events_workspace_over_the_pane_prefix(self):
        self.run_hook({"data": {"pane_id": "x:p2", "workspace_id": "wMQ"}})
        self.assertEqual(self.started(), "wMQ")

    def test_record_cost_takes_the_pane_prefix_without_an_event_workspace(self):
        self.run_hook({"data": {"pane_id": "wMQ:p2"}})
        self.assertEqual(self.started(), "wMQ")

    def test_record_cost_falls_back_to_the_hook_pane_without_an_event_pane(self):
        self.run_hook({"event": "pane.agent_status_changed"}, pane="wMQ:p3")
        self.assertEqual(self.started(), "wMQ")

    def test_record_cost_ignores_an_unreadable_event(self):
        with patch.dict(os.environ, {**self.env, "HERDR_PLUGIN_EVENT_JSON": "{not json"}):
            os.environ.pop("HERDR_PANE_ID", None)
            self.assertEqual(record_cost.main(), 0)
        self.popen.assert_not_called()

    def test_record_cost_starts_nothing_without_a_pane(self):
        self.assertEqual(self.run_hook({"event": "pane.agent_status_changed"}), 0)
        self.popen.assert_not_called()

    def test_record_cost_starts_nothing_without_start_records(self):
        (Path(self.tmp.name) / "herdboard" / "starts.json").unlink()
        self.assertEqual(self.run_hook({"data": {"pane_id": "wMQ:p2"}}), 0)
        self.popen.assert_not_called()

    def test_record_cost_reports_a_start_error(self):
        self.popen.side_effect = FileNotFoundError("uv")
        with patch("sys.stderr") as stderr:
            self.assertEqual(self.run_hook({"data": {"pane_id": "wMQ:p2"}}), 1)
        self.assertIn("uv", "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_the_manifest_runs_the_hook_on_agent_state_changes(self):
        manifest = tomllib.loads((ROOT / "herdr-plugin.toml").read_text())
        self.assertIn(
            {"on": "pane.agent_status_changed", "command": ["python3", "bin/record_cost.py"]}, manifest["events"]
        )


if __name__ == "__main__":
    unittest.main()
