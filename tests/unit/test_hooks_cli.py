"""`herdboard hook`: list, add, edit, remove, on, off, test and the internal exec."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from herdboard import activity, cli, hooks
from herdboard.config import load_config
from support.herdboard_cli import CliTestCase


class HookCliTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.started = []

        def starter(argv, cwd):
            event_file = argv[argv.index("--event-file") + 1]
            self.started.append((argv, event_file))

        self.enterContext(patch.object(hooks, "start_runner", starter))

    def add_hook(self, *extra):
        return self.run_json(
            "hook",
            "add",
            "--name",
            "Push main",
            "--event",
            "card.merged",
            "--action",
            "run",
            "--command",
            "true",
            *extra,
        )["hook"]

    def test_hook_add_list_edit_on_off_remove(self):
        added = self.add_hook("--timeout", "30")
        self.assertRegex(added["id"], r"^h[0-9a-z]{3}$")
        self.assertEqual((added["event"], added["timeout"], added["enabled"]), ("card.merged", 30, True))
        listed = self.run_json("hook", "list")["hooks"]
        self.assertEqual([entry["id"] for entry in listed], [added["id"]])
        self.assertIsNone(listed[0]["last_run"])
        edited = self.run_json(
            "hook", "edit", added["id"], "--event", "card.moved", "--to", "Review", "--board", "inbox"
        )["hook"]
        self.assertEqual((edited["event"], edited["to"], edited["board"]), ("card.moved", "Review", "inbox"))
        cleared = self.run_json("hook", "edit", added["id"], "--to", "", "--board", "")["hook"]
        self.assertEqual((cleared["to"], cleared["board"]), (None, None))
        self.assertIs(self.run_json("hook", "off", added["id"])["hook"]["enabled"], False)
        self.assertIs(self.run_json("hook", "on", added["id"])["hook"]["enabled"], True)
        self.run_json("hook", "remove", added["id"], expect=1)
        removed = self.run_json("hook", "remove", added["id"], "--yes")["removed"]
        self.assertEqual(removed["id"], added["id"])
        self.assertEqual(self.run_json("hook", "list")["hooks"], [])

    def test_hook_a_bad_value_is_an_error(self):
        error = self.run_json("hook", "add", "--name", "x", "--event", "card.merged", "--action", "run", expect=1)[
            "error"
        ]
        self.assertIn("command", error["message"])

    def test_hook_edit_needs_a_change(self):
        added = self.add_hook()
        self.assertEqual(self.run_json("hook", "edit", added["id"], expect=1)["error"]["code"], "usage")

    def test_hook_text_list(self):
        self.add_hook()
        out, _ = self.run_cli("hook", "list")
        self.assertIn("Push main", out)
        self.assertIn("card.merged", out)
        self.assertIn("all boards", out)
        self.assertIn("run: true", out)
        self.run_cli("hook", "remove", hooks.load(load_config(self.config))[0].id, "--yes")
        out, _ = self.run_cli("hook", "list")
        self.assertIn("No hooks", out)

    def test_hook_test_fires_the_hook_for_a_card(self):
        added = self.add_hook()
        self.run_json("hook", "off", added["id"])
        card = self.run_json("add", "Fix the login")["card"]
        result = self.run_json("hook", "test", added["id"], card["ref"])
        self.assertEqual((result["hook"], result["card"]), (added["id"], card["ref"]))
        self.assertIs(result["event"]["test"], True)
        argv, event_file = self.started[0]
        self.assertEqual(argv[argv.index("exec") + 1], added["id"])
        self.assertEqual(json.loads(Path(event_file).read_text(encoding="utf-8"))["card"], card["ref"])

    def test_hook_exec_runs_the_hook_and_logs_it(self):
        added = self.add_hook()
        card = self.run_json("add", "Fix the login")["card"]
        self.run_json("hook", "test", added["id"], card["ref"])
        _, event_file = self.started[0]
        # The card has no worktree, so the command runs in the home folder.
        with patch.dict(os.environ, {"HOME": self.tmp.name}):
            result = self.run_json("hook", "exec", added["id"], "--event-file", event_file)
        self.assertEqual(result["result"], "exit 0")
        log = activity.read(load_config(self.config), card["ref"])
        self.assertEqual(log[-1]["message"], f"Hook {added['id']} ran: exit 0")

    def test_hook_exec_is_hidden_from_help(self):
        commands = cli.build_parser()._subparsers._group_actions[0].choices
        text = commands["hook"].format_help()
        self.assertIn("test", text)
        self.assertNotIn("exec", text)
