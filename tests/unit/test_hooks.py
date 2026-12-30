"""Hooks: storage, matching, dispatch and the runner, with the runner starter replaced."""

import json
import os
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from herdboard import activity, automations, hooks, start
from herdboard.config import Config
from herdboard.identity import RepoIdentity
from herdboard.model import HerdboardError, NotFoundError
from herdboard.store import Store


def write_definitions(config, ids):
    """A hooks file written by hand: one run hook on card.merged for each ID, duplicates and bad IDs too."""
    path = hooks.definitions_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    tables = [
        f'[[hook]]\nid = "{hook_id}"\nname = "Hook {number}"\nevent = "card.merged"\naction = "run"\ncommand = "true"\n'
        for number, hook_id in enumerate(ids)
    ]
    path.write_text("\n".join(tables), encoding="utf-8")


class HookTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(hooks.HOOK_VARIABLE, None)
        self.config = Config(todos_dir=self.root / "todos")
        self.store = Store(self.config)
        self.store.ensure_inbox()
        # Each started runner: (argv, event).
        self.started = []

        def starter(argv, cwd):
            event_file = Path(argv[argv.index("--event-file") + 1])
            self.started.append((argv, json.loads(event_file.read_text(encoding="utf-8"))))

        self.enterContext(patch.object(hooks, "start_runner", starter))

    def add(self, **fields):
        fields.setdefault("name", "Push main")
        fields.setdefault("event", "card.merged")
        fields.setdefault("action", "run")
        if fields["action"] == "run":
            fields.setdefault("command", "true")
        return hooks.add(self.store, **fields)

    def card(self, title="Fix the login", column=None):
        return self.store.add(self.store.ensure_inbox(), title, column=column)

    def log(self, ref):
        return [entry["message"] for entry in activity.read(self.config, ref)]

    def fired(self):
        return [argv[argv.index("exec") + 1] for argv, _ in self.started]


class StorageTests(HookTestCase):
    def test_add_writes_toml_and_reads_it_back(self):
        added = self.add(command='git push origin "$HERDBOARD_BASE"', timeout=120)
        self.assertRegex(added.id, r"^h[0-9a-z]{3}$")
        data = tomllib.loads(hooks.definitions_path(self.config).read_text(encoding="utf-8"))
        self.assertEqual(data["hook"][0]["command"], 'git push origin "$HERDBOARD_BASE"')
        self.assertEqual(hooks.load(self.config), [added])
        self.assertEqual(hooks.get(self.config, added.id).timeout, 120)

    def test_defaults(self):
        added = self.add()
        self.assertEqual((added.timeout, added.enabled, added.board, added.to), (600, True, None, None))

    def test_an_id_is_unique(self):
        ids = {self.add().id for _ in range(20)}
        self.assertEqual(len(ids), 20)

    def test_a_missing_file_has_no_hooks(self):
        self.assertEqual(hooks.load(self.config), [])

    def test_invalid_toml_raises_a_hook_error(self):
        path = hooks.definitions_path(self.config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[[hook]\n", encoding="utf-8")
        with self.assertRaises(hooks.HookError):
            hooks.load(self.config)

    def test_a_field_of_the_wrong_type_raises(self):
        path = hooks.definitions_path(self.config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '[[hook]]\nid = "h123"\nname = "x"\nevent = "card.merged"\naction = "run"\ntimeout = "10"\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(hooks.HookError, "timeout"):
            hooks.load(self.config)

    def test_validation(self):
        cases = [
            (dict(name=" "), "name"),
            (dict(event="card.created"), "event"),
            (dict(action="mail"), "action"),
            (dict(command=" "), "command"),
            (dict(to="Review"), "card.moved"),
            (dict(board="nope"), "board"),
            (dict(timeout=0), "1 to 3600"),
            (dict(timeout=3601), "1 to 3600"),
            (dict(action="automation", automation="a000"), "automation"),
            (dict(action="notify", command="echo"), "command"),
        ]
        for fields, text in cases:
            with self.subTest(fields=fields), self.assertRaisesRegex(hooks.HookError, text):
                self.add(**fields)

    def test_a_moved_hook_takes_a_column(self):
        added = self.add(event="card.moved", to="Review", board="inbox")
        self.assertEqual((added.to, added.board), ("Review", "inbox"))

    def test_an_automation_hook_names_an_automation(self):
        automation = automations.add(self.store, title="Harness review", schedule="every day")
        added = self.add(action="automation", automation=automation.id, event="card.finished")
        self.assertEqual(added.automation, automation.id)

    def test_edit_changes_fields_and_clears_what_the_new_event_and_action_do_not_use(self):
        added = self.add(event="card.moved", to="Review")
        edited = hooks.edit(self.store, added.id, event="card.finished", action="notify")
        self.assertEqual(
            (edited.event, edited.to, edited.action, edited.command), ("card.finished", None, "notify", None)
        )
        self.assertEqual(hooks.get(self.config, added.id), edited)

    def test_edit_refuses_the_id(self):
        added = self.add()
        with self.assertRaises(hooks.HookError):
            hooks.edit(self.store, added.id, id="h000")

    def test_on_off_and_remove(self):
        added = self.add()
        self.assertFalse(hooks.set_enabled(self.store, added.id, False).enabled)
        self.assertTrue(hooks.set_enabled(self.store, added.id, True).enabled)
        self.assertEqual(hooks.remove(self.store, added.id), added)
        self.assertEqual(hooks.load(self.config), [])
        with self.assertRaises(NotFoundError):
            hooks.remove(self.store, added.id)

    def test_a_board_that_went_missing_does_not_block_a_switch_off(self):
        added = self.add(board="inbox")
        text = hooks.definitions_path(self.config).read_text(encoding="utf-8")
        hooks.definitions_path(self.config).write_text(text.replace('"inbox"', '"gone"'), encoding="utf-8")
        self.assertFalse(hooks.set_enabled(self.store, added.id, False).enabled)


class MatchingTests(HookTestCase):
    def event(self, name="card.moved", **data):
        return {"event": name, "card": "t000", "board": "inbox", "title": "x", **data}

    def test_the_event_the_board_and_the_column_must_match(self):
        any_board = self.add(event="card.moved")
        review = self.add(event="card.moved", to="review", board="inbox")
        other_board = hooks.Hook(id="h999", name="API only", event="card.moved", action="notify", board="api")
        hooks.save(self.config, [*hooks.load(self.config), other_board])
        merged = self.add(event="card.merged")
        off = self.add(event="card.moved")
        hooks.set_enabled(self.store, off.id, False)
        found = [hook.id for hook in hooks.matching(self.config, self.event(column="Review"))]
        self.assertEqual(found, [any_board.id, review.id])
        found = [hook.id for hook in hooks.matching(self.config, self.event(column="Doing"))]
        self.assertEqual(found, [any_board.id])
        found = [hook.id for hook in hooks.matching(self.config, self.event("card.merged"))]
        self.assertEqual(found, [merged.id])

    def test_a_hand_edited_filter_with_surrounding_whitespace_matches_its_trimmed_value(self):
        review = self.add(event="card.moved", to="Review", board="inbox")
        path = hooks.definitions_path(self.config)
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace('to = "Review"', 'to = " Review "').replace('board = "inbox"', 'board = " inbox "'),
            encoding="utf-8",
        )
        found = [hook.id for hook in hooks.matching(self.config, self.event(column="Review"))]
        self.assertEqual(found, [review.id])

    def test_an_automation_hook_skips_a_card_that_an_automation_spawned(self):
        automation = automations.add(self.store, title="Harness review", schedule="every day")
        spawner = self.add(event="card.finished", action="automation", automation=automation.id)
        notifier = self.add(event="card.finished", action="notify")
        spawned = automations.spawn(self.store, automation, automations.datetime.now().astimezone())
        event = self.event("card.finished", card=spawned.ref, title=spawned.title)
        self.assertEqual([hook.id for hook in hooks.matching(self.config, event)], [notifier.id])
        plain = self.card()
        event = self.event("card.finished", card=plain.ref, title=plain.title)
        self.assertEqual([hook.id for hook in hooks.matching(self.config, event)], [spawner.id, notifier.id])


class FireTests(HookTestCase):
    def test_fire_starts_one_runner_per_matching_hook_with_the_event(self):
        card = self.card()
        first = self.add(event="card.merged")
        second = self.add(event="card.merged", board="inbox")
        self.add(event="card.finished")
        started = hooks.fire(self.store, "card.merged", card.ref, branch="todo/t1", base="main", checkout=None)
        self.assertEqual(started, [first.id, second.id])
        self.assertEqual(self.fired(), [first.id, second.id])
        argv, event = self.started[0]
        self.assertEqual(argv[-5:-2], ["hook", "exec", first.id])
        self.assertEqual(
            {key: event[key] for key in ("event", "card", "board", "title", "branch", "base")},
            {
                "event": "card.merged",
                "card": card.ref,
                "board": "inbox",
                "title": "Fix the login",
                "branch": "todo/t1",
                "base": "main",
            },
        )
        self.assertNotIn("checkout", event)
        self.assertIn("time", event)

    def test_no_hooks_starts_nothing(self):
        self.assertEqual(hooks.fire(self.store, "card.merged", self.card().ref), [])
        self.assertEqual(self.started, [])

    def test_a_hook_command_fires_no_hooks(self):
        card = self.card()
        self.add()
        with patch.dict(os.environ, {hooks.HOOK_VARIABLE: "h123"}):
            self.assertEqual(hooks.fire(self.store, "card.merged", card.ref), [])
        self.assertEqual(self.started, [])

    def test_a_broken_hooks_file_logs_and_does_not_raise(self):
        card = self.card()
        path = hooks.definitions_path(self.config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[[hook]\n", encoding="utf-8")
        self.assertEqual(hooks.fire(self.store, "card.merged", card.ref), [])
        self.assertTrue(self.log(card.ref)[-1].startswith("Hook dispatch failed: "))

    def test_a_runner_that_cannot_start_logs_and_does_not_raise(self):
        card = self.card()
        added = self.add()

        def broken(argv, cwd):
            raise OSError("no such program")

        with patch.object(hooks, "start_runner", broken):
            self.assertEqual(hooks.fire(self.store, "card.merged", card.ref), [])
        self.assertEqual(
            self.log(card.ref)[-1],
            f"Hook dispatch failed: hook {added.id}: cannot start the hook runner: no such program",
        )

    def test_an_unknown_card_does_not_raise(self):
        self.add()
        self.assertEqual(hooks.fire(self.store, "card.merged", "t999"), [])

    def write_record(self, key, **record):
        path = start.state_dir() / "starts.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({key: record}), encoding="utf-8")

    def test_an_event_gets_the_fields_of_the_start_record(self):
        card = self.card()
        self.write_record(
            card.ref,
            ref=card.ref,
            checkout="/repo",
            worktree_path="/repo-wt",
            branch="feat/x",
            base="main",
            pr_url="https://example.com/pr/1",
        )
        self.add(event="card.moved")
        hooks.fire(self.store, "card.moved", card.ref, column="Doing")
        _, event = self.started[0]
        self.assertEqual(
            {key: event.get(key) for key in ("checkout", "worktree", "branch", "base", "pr_url", "column")},
            {
                "checkout": "/repo",
                "worktree": "/repo-wt",
                "branch": "feat/x",
                "base": "main",
                "pr_url": "https://example.com/pr/1",
                "column": "Doing",
            },
        )

    def test_a_field_that_the_event_names_wins_over_the_record(self):
        card = self.card()
        self.write_record(card.ref, ref=card.ref, checkout="/repo", worktree_path="/repo-wt", branch="feat/x")
        self.add()
        hooks.fire(self.store, "card.merged", card.ref, worktree=None, branch="feat/y")
        _, event = self.started[0]
        self.assertNotIn("worktree", event)
        self.assertEqual((event["checkout"], event["branch"]), ("/repo", "feat/y"))

    def test_a_linear_event_gets_the_title_of_its_record(self):
        self.write_record("ENG-7", ref="ENG-7", title="Fix the login", repository="acme/none")
        self.add()
        hooks.fire(self.store, "card.merged", "ENG-7")
        _, event = self.started[0]
        self.assertEqual((event["card"], event["title"]), ("ENG-7", "Fix the login"))
        self.assertNotIn("board", event)

    def test_a_linear_event_matches_a_mixed_case_github_board(self):
        board = self.store.init_board(RepoIdentity("github.com/acme/api", "github.com", ("acme", "api")))
        path = board / "board.toml"
        path.write_text(
            path.read_text(encoding="utf-8").replace('repo = "github.com/acme/api"', 'repo = "github.com/Acme/API"', 1),
            encoding="utf-8",
        )
        self.write_record("ENG-7", ref="ENG-7", title="Fix the login", repository="github.com/acme/api")
        added = self.add(board=board.name)
        self.assertEqual(hooks.fire(self.store, "card.merged", "ENG-7"), [added.id])
        _, event = self.started[0]
        self.assertEqual((event["board"], event["title"]), (board.name, "Fix the login"))

    def test_place_reads_the_board_and_title_and_never_raises(self):
        card = self.card()
        self.assertEqual(hooks.place(self.store, card.ref), {"board": "inbox", "title": "Fix the login"})
        self.assertEqual(hooks.place(self.store, "t999"), {})

    def test_hooks_with_a_duplicate_or_unsafe_id_never_fire(self):
        card = self.card()
        good = self.add()
        write_definitions(
            self.config,
            [good.id, "h111", "h111", "../../escape"],
        )
        self.assertEqual(hooks.fire(self.store, "card.merged", card.ref), [good.id])


class TestCommandTests(HookTestCase):
    def test_test_fires_a_hook_that_is_off_and_does_not_match(self):
        card = self.card()
        added = self.add(event="card.moved", to="Review", board="inbox")
        hooks.set_enabled(self.store, added.id, False)
        result = hooks.test(self.store, added.id, card.ref)
        self.assertEqual(result["hook"], added.id)
        _, event = self.started[0]
        self.assertIs(event["test"], True)
        self.assertEqual((event["event"], event["card"], event["column"]), ("card.moved", card.ref, card.column))

    def test_test_of_a_duplicate_id_raises(self):
        card = self.card()
        write_definitions(self.config, ["h111", "h111"])
        with self.assertRaises(hooks.HookError) as raised:
            hooks.test(self.store, "h111", card.ref)
        self.assertEqual(raised.exception.code, "hook_id_invalid")
        self.assertEqual(self.started, [])

    def test_a_runner_that_cannot_start_is_a_hook_error(self):
        card = self.card()
        added = self.add()

        def broken(argv, cwd):
            raise OSError("no such program")

        with patch.object(hooks, "start_runner", broken):
            with self.assertRaises(hooks.HookError) as raised:
                hooks.test(self.store, added.id, card.ref)
        self.assertIn("no such program", str(raised.exception))
        self.assertEqual(list((self.root / "state" / "herdboard" / "hooks" / "events").iterdir()), [])

    def test_test_of_an_unknown_card_raises(self):
        added = self.add()
        with self.assertRaises(HerdboardError):
            hooks.test(self.store, added.id, "t999")


class RunnerTests(HookTestCase):
    def setUp(self):
        super().setUp()
        self.work = self.root / "work"
        self.work.mkdir()
        self.card_ref = self.card().ref

    def execute(self, hook, **data):
        event = {"event": hook.event, "card": self.card_ref, "board": "inbox", "title": "Fix the login", **data}
        path = hooks.write_event(event)
        result = hooks.execute(self.store, hook.id, path)
        self.assertFalse(path.exists())
        return result

    def test_a_command_runs_in_the_worktree_with_the_variables(self):
        hook = self.add(command="env > out.txt; echo hello")
        self.execute(hook, worktree=str(self.work), branch="todo/x", base="main", column="Review")
        variables = dict(line.split("=", 1) for line in (self.work / "out.txt").read_text().splitlines() if "=" in line)
        self.assertEqual(variables["HERDBOARD_HOOK"], hook.id)
        self.assertEqual(variables["HERDBOARD_EVENT"], "card.merged")
        self.assertEqual(variables["HERDBOARD_CARD"], self.card_ref)
        self.assertEqual(variables["HERDBOARD_BOARD"], "inbox")
        self.assertEqual(variables["HERDBOARD_WORKTREE"], str(self.work))
        self.assertEqual(variables["HERDBOARD_BRANCH"], "todo/x")
        self.assertEqual(variables["HERDBOARD_BASE"], "main")
        self.assertEqual(variables["HERDBOARD_COLUMN"], "Review")
        self.assertNotIn("HERDBOARD_PR_URL", variables)
        self.assertEqual(json.loads(variables["HERDBOARD_EVENT_JSON"])["card"], self.card_ref)
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} ran: exit 0")
        output = hooks.output_path(hook.id).read_text()
        self.assertIn("hello", output)
        self.assertIn(f"card.merged {self.card_ref}", output.splitlines()[0])
        state = hooks.read_state()[hook.id]
        self.assertEqual((state["last_card"], state["last_result"], state["last_ok"]), (self.card_ref, "exit 0", True))

    def test_a_failing_command_records_its_exit_code(self):
        hook = self.add(command="echo oops >&2; exit 3")
        self.execute(hook, worktree=str(self.work))
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} ran: exit 3")
        self.assertIn("oops", hooks.output_path(hook.id).read_text())
        state = hooks.read_state()[hook.id]
        self.assertEqual((state["last_result"], state["last_ok"]), ("exit 3", False))

    def test_a_command_past_its_timeout_is_killed(self):
        hook = self.add(command="sleep 5; touch late.txt", timeout=1)
        began = time.monotonic()
        self.execute(hook, worktree=str(self.work))
        self.assertLess(time.monotonic() - began, 4)
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} timed out after 1s")
        self.assertEqual(hooks.read_state()[hook.id]["last_result"], "timed out after 1s")
        time.sleep(0.1)
        self.assertFalse((self.work / "late.txt").exists())

    def test_a_missing_folder_runs_in_the_home_folder(self):
        hook = self.add(command='pwd > "$HERDBOARD_CARD.txt"')
        home = self.root / "home"
        home.mkdir()
        with patch.dict(os.environ, {"HOME": str(home)}):
            self.execute(hook, worktree=str(self.root / "gone"))
        self.assertTrue((home / f"{self.card_ref}.txt").exists())

    def test_notify_shows_a_herdr_notification(self):
        hook = self.add(action="notify", event="card.moved")
        with patch.object(hooks, "notify") as notify:
            self.execute(hook, column="Review")
        notify.assert_called_once_with("herdboard: card.moved", f"{self.card_ref} Fix the login → Review")
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} sent a notification")
        self.assertEqual(hooks.read_state()[hook.id]["last_result"], "sent")

    def test_an_automation_hook_spawns_a_card_with_the_trigger(self):
        automation = automations.add(self.store, title="Harness review", schedule="every day")
        hook = self.add(action="automation", automation=automation.id, event="card.finished")
        calls = []

        def run(store, item, due, **options):
            calls.append((item.id, options))
            return {"id": item.id, "card": "t8qq", "result": "started", "skipped": 0}

        with patch.object(automations, "run", run):
            self.execute(hook)
        self.assertEqual(calls[0][0], automation.id)
        self.assertEqual(
            calls[0][1]["extra_body"],
            f"Triggered by hook {hook.id}: card.finished on card {self.card_ref} (board inbox)",
        )
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} spawned t8qq")
        self.assertEqual(hooks.read_state()[hook.id]["last_result"], "spawned t8qq")

    def test_an_automation_run_that_fails_is_a_failure(self):
        automation = automations.add(self.store, title="Harness review", schedule="every day")
        hook = self.add(action="automation", automation=automation.id, event="card.finished")
        result = {"id": automation.id, "card": None, "result": "spawn_failed: disk full", "skipped": 0}
        with patch.object(automations, "run", return_value=result):
            self.execute(hook)
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} failed: spawn_failed: disk full")
        self.assertIs(hooks.read_state()[hook.id]["last_ok"], False)

    def test_an_unsafe_id_never_runs_or_writes_outside_the_hooks_folder(self):
        write_definitions(self.config, ["../../escape"])
        unsafe = hooks.Hook("../../escape", "Escape", "card.merged", "run", command="echo ran")
        result = self.execute(unsafe)
        self.assertFalse(result["ok"])
        self.assertIn("is not", result["result"])
        self.assertFalse((self.root / "state" / "escape.log").exists())
        with self.assertRaises(hooks.HookError):
            hooks.output_path("../../escape")

    def test_a_duplicate_id_runs_neither_definition(self):
        write_definitions(self.config, ["h111", "h111"])
        result = self.execute(hooks.Hook("h111", "Push main", "card.merged", "run", command="true"))
        self.assertFalse(result["ok"])
        self.assertIn("used twice", result["result"])

    def test_a_removed_hook_is_a_failure(self):
        hook = self.add()
        hooks.remove(self.store, hook.id)
        self.execute(hook)
        self.assertEqual(self.log(self.card_ref)[-1], f"Hook {hook.id} failed: No hook {hook.id}")


class ListingTests(HookTestCase):
    def test_listing_has_the_last_run(self):
        hook = self.add()
        hooks._record(hook.id, card="t123", result="exit 0", ok=True)
        entry = hooks.listing(self.store)[0]
        self.assertEqual(
            (entry["id"], entry["last_card"], entry["last_result"], entry["last_ok"]), (hook.id, "t123", "exit 0", True)
        )
        self.assertIsNotNone(entry["last_run"])

    def test_remove_drops_the_state(self):
        hook = self.add()
        hooks._record(hook.id, card="t123", result="exit 0", ok=True)
        hooks.remove(self.store, hook.id)
        self.assertNotIn(hook.id, hooks.read_state())


class StateDirTests(HookTestCase):
    def test_events_and_output_go_to_the_state_folder(self):
        path = hooks.write_event({"event": "card.merged"})
        self.assertTrue(path.is_relative_to(start.state_dir() / "hooks" / "events"))
        self.assertEqual(hooks.output_path("h123"), start.state_dir() / "hooks" / "h123.log")
