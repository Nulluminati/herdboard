"""The Hooks tab: navigation, the list of hooks, its keys and its form."""

from unittest.mock import patch

from textual.widgets import Checkbox, DataTable, Input, RadioSet, Select, TextArea

from herdboard import automations, hooks
from herdboard.board import (
    AutomationsScreen,
    ConfirmScreen,
    HookDetailScreen,
    HookFormScreen,
    HooksScreen,
    HookTestScreen,
    KeyBar,
    TabBar,
)
from support.herdboard_board import TabTestCase


class HooksBoardTestCase(TabTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # No test starts a real runner.
        self.started = []
        self.enterContext(patch.object(hooks, "start_runner", lambda argv, cwd: self.started.append(argv)))

    def tab(self, app) -> str:
        return app.screen.query_one(TabBar).active

    def add(self, **fields):
        fields.setdefault("name", "Push main after merge")
        fields.setdefault("event", "card.merged")
        fields.setdefault("action", "run")
        if fields["action"] == "run":
            fields.setdefault("command", "git push origin main")
        return hooks.add(self.store, **fields)

    async def open_tab(self, app, pilot):
        app.show_tab("hooks")
        await self.settle(app, pilot)
        self.assertIsInstance(app.screen, HooksScreen)
        return app.screen

    async def open_form(self, app, pilot, key: str = "a"):
        await self.open_tab(app, pilot)
        await pilot.press(key)
        await self.settle(app, pilot)
        self.assertIsInstance(app.screen, HookFormScreen)
        return app.screen


class TabTests(HooksBoardTestCase):
    async def test_G_goes_from_automations_to_hooks_and_back_to_the_board(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.settle(app, pilot)
            seen = []
            for _ in range(5):
                seen.append(self.tab(app))
                await pilot.press("G")
                await self.settle(app, pilot)
                self.assertLessEqual(len(app.screen_stack), 2)
            self.assertEqual(seen, ["board", "prs", "automations", "hooks", "board"])

    async def test_the_tab_is_the_last_one(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.open_tab(app, pilot)
            self.assertEqual(
                app.screen.query_one(TabBar).tab_labels(),
                ["▦ Board", "⑂ Pull requests", "↻ Automations", "⚑ Hooks"],
            )

    async def test_a_click_on_the_tab_opens_it_and_escape_goes_back(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.settle(app, pilot)
            await pilot.click("#tab-hooks")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, HooksScreen)
            await pilot.click("#tab-automations")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, AutomationsScreen)
            await pilot.click("#tab-hooks")
            await self.settle(app, pilot)
            await pilot.press("escape")
            await self.settle(app, pilot)
            self.assertEqual(self.tab(app), "board")

    async def test_the_board_keys_do_not_work_on_the_tab(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.open_tab(app, pilot)
            await pilot.press("d")
            await self.settle(app, pilot)
            self.assertFalse(self.store.list_cards([self.path])[0].checked)
            keys = " ".join(app.screen.query_one(KeyBar).keys_text().plain.split())
            for label in ("Details", "Add", "Edit", "On/off", "Test", "Remove", "Reload", "All", "Help", "Back"):
                self.assertIn(label, keys)
            self.assertNotIn("Start", keys)


class ListTests(HooksBoardTestCase):
    async def test_rows_show_the_mockup_columns(self):
        automation = automations.add(self.store, title="Harness review", schedule="every day")
        pushed = self.add()
        spawner = self.add(name="Harness review", event="card.finished", action="automation", automation=automation.id)
        notifier = self.add(name="Notify on Review", event="card.moved", to="Review", action="notify")
        off = self.add(name="Factory verdict", event="factory.done", command="~/bin/verdict.sh", board="inbox")
        hooks.set_enabled(self.store, off.id, False)
        hooks._record(pushed.id, card="t5hs", result="exit 0", ok=True)
        hooks._record(off.id, card="tn67", result="exit 1", ok=False)
        app = self.app()
        async with app.run_test(size=(180, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            table = screen.query_one("#hook-list", DataTable)
            self.assertEqual(
                [str(column.label) for column in table.columns.values()],
                ["●", "ID", "Name", "Event", "Board", "Action", "Last run"],
            )
            rows = screen.rows()
            self.assertEqual(
                rows[0][:6],
                ("●", pushed.id, "Push main after merge", "card.merged", "all boards", "run: git push origin main"),
            )
            self.assertRegex(rows[0][6], r"^\d\d-\d\d \d\d:\d\d t5hs exit 0$")
            self.assertEqual(rows[1][5], f"automation: {automation.id} Harness review")
            self.assertEqual(rows[1][1], spawner.id)
            self.assertEqual((rows[2][1], rows[2][3], rows[2][5]), (notifier.id, "card.moved → Review", "notify"))
            self.assertEqual((rows[3][0], rows[3][4]), ("○", "inbox"))
            self.assertEqual(rows[2][6], "-")
            cells = screen._row(screen.entries[3])
            self.assertIn("red", str(cells[6].spans[-1].style))
            cells = screen._row(screen.entries[0])
            self.assertIn("green", str(cells[6].spans[-1].style))

    async def test_a_long_command_leaves_room_for_the_last_run(self):
        command = "echo " + "x" * 200 + " >> /tmp/hook.txt"
        item = self.add(command=command)
        hooks._record(item.id, card="t5hs", result="exit 0", ok=True)
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            table = screen.query_one("#hook-list", DataTable)
            action = screen.rows()[0][5]
            self.assertTrue(action.startswith("run: echo xxx"))
            self.assertTrue(action.endswith("…"))
            self.assertLessEqual(sum(column.get_render_width(table) for column in table.columns.values()), 160)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn(command, screen.app.screen.text())

    async def test_duplicate_and_unsafe_ids_show_and_open(self):
        path = hooks.definitions_path(self.store.config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                f'[[hook]]\nid = "{hook_id}"\nname = "Hook"\nevent = "card.merged"\naction = "run"\ncommand = "true"\n'
                for hook_id in ("h111", "h111", "../x")
            ),
            encoding="utf-8",
        )
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            self.assertEqual([row[1] for row in screen.rows()], ["h111", "h111", "../x"])
            await pilot.press("down", "down")
            await pilot.press("enter")
            await self.settle(app, pilot)
            self.assertIn("is not `h` and 3 letters or digits", app.screen.text())

    async def test_an_empty_list_says_how_to_add_one(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            self.assertIn("a adds", screen.status_text())

    async def test_space_switches_the_hook_off_and_on(self):
        added = self.add()
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            await pilot.press("space")
            await self.settle(app, pilot)
            self.assertFalse(hooks.get(self.store.config, added.id).enabled)
            self.assertEqual(screen.rows()[0][0], "○")
            await pilot.press("space")
            await self.settle(app, pilot)
            self.assertTrue(hooks.get(self.store.config, added.id).enabled)

    async def test_x_removes_after_confirm(self):
        self.add()
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            await pilot.press("x")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, ConfirmScreen)
            await pilot.press("y")
            await self.settle(app, pilot)
            self.assertEqual(hooks.load(self.store.config), [])
            self.assertEqual(screen.rows(), [])

    async def test_x_does_nothing_without_confirm(self):
        self.add()
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.open_tab(app, pilot)
            await pilot.press("x", "n")
            await self.settle(app, pilot)
            self.assertEqual(len(hooks.load(self.store.config)), 1)

    async def test_r_reads_the_hooks_again(self):
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            self.assertEqual(screen.rows(), [])
            self.add()
            await pilot.press("r")
            await self.settle(app, pilot)
            self.assertEqual(len(screen.rows()), 1)

    async def test_the_last_run_shows_after_a_reload(self):
        added = self.add()
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            hooks._record(added.id, card="t5hs", result="exit 0", ok=True)
            await pilot.press("r")
            await self.settle(app, pilot)
            self.assertTrue(screen.rows()[0][6].endswith("t5hs exit 0"))

    async def test_t_tests_the_hook_on_the_selected_card(self):
        added = self.add()
        card = self.store.list_cards([self.path])[0]
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.settle(app, pilot)
            await self.open_tab(app, pilot)
            await pilot.press("t")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, HookTestScreen)
            self.assertEqual(app.screen.query_one(Input).value, card.ref)
            await pilot.press("enter")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, HooksScreen)
            self.assertEqual(len(self.started), 1)
            argv = self.started[0]
            self.assertEqual(argv[argv.index("exec") + 1], added.id)
            self.assertTrue(any(f"for {card.ref}" in n.message for n in app._notifications))

    async def test_t_with_an_unknown_card_shows_the_error(self):
        self.add()
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            await self.open_tab(app, pilot)
            await pilot.press("t")
            await self.settle(app, pilot)
            app.screen.query_one(Input).value = "t999"
            await pilot.press("enter")
            await self.settle(app, pilot)
            self.assertEqual(self.started, [])
            self.assertTrue(any("t999" in n.message for n in app._notifications))

    async def test_enter_shows_the_details_and_e_edits(self):
        self.add()
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            await self.open_tab(app, pilot)
            await pilot.press("enter")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, HookDetailScreen)
            text = app.screen.text()
            self.assertIn("git push origin main", text)
            self.assertIn(str(hooks.output_path(app.screen.entry["id"])), text)
            await pilot.press("e")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, HookFormScreen)


class FormTests(HooksBoardTestCase):
    async def test_the_form_opens_over_the_dimmed_table(self):
        self.add()
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            await self.open_form(app, pilot)
            self.assertIsInstance(app.screen_stack[-2], HooksScreen)

    async def test_add_saves_a_run_hook(self):
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            form = await self.open_form(app, pilot)
            form.query_one("#hook-name", Input).value = "Push main"
            form.query_one("#hook-command", TextArea).text = 'git -C "$HERDBOARD_CHECKOUT" push'
            form.query_one("#hook-timeout", Input).value = "120"
            await pilot.press("ctrl+s")
            await self.settle(app, pilot)
            self.assertIsInstance(app.screen, HooksScreen)
            [saved] = hooks.load(self.store.config)
            self.assertEqual(
                (saved.name, saved.event, saved.action, saved.command, saved.timeout, saved.board, saved.enabled),
                ("Push main", "card.moved", "run", 'git -C "$HERDBOARD_CHECKOUT" push', 120, None, True),
            )
            self.assertEqual(len(app.screen.rows()), 1)

    async def test_a_bad_hook_shows_the_error_and_stays_open(self):
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            form = await self.open_form(app, pilot)
            form.query_one("#hook-name", Input).value = "Push main"
            await pilot.press("ctrl+s")
            await self.settle(app, pilot)
            self.assertIs(app.screen, form)
            self.assertIn("command", form.error_text())
            form.query_one("#hook-command", TextArea).text = "true"
            form.query_one("#hook-timeout", Input).value = "soon"
            await pilot.press("ctrl+s")
            await self.settle(app, pilot)
            self.assertIn("timeout", form.error_text())
            self.assertEqual(hooks.load(self.store.config), [])

    async def test_the_fields_follow_the_event_and_the_action(self):
        automation = automations.add(self.store, title="Harness review", schedule="every day")
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            form = await self.open_form(app, pilot)
            to = form.query_one("#hook-to", Select)
            self.assertFalse(to.disabled)
            form.query_one("#hook-event", Select).value = "card.finished"
            await self.settle(app, pilot)
            self.assertTrue(to.disabled)
            self.assertFalse(form.query_one("#hook-command", TextArea).disabled)
            self.assertTrue(form.query_one("#hook-automation", Select).disabled)
            radio = form.query_one("#hook-action", RadioSet)
            radio.query("RadioButton")[2].value = True
            await self.settle(app, pilot)
            self.assertTrue(form.query_one("#hook-command", TextArea).disabled)
            self.assertTrue(form.query_one("#hook-timeout", Input).disabled)
            choice = form.query_one("#hook-automation", Select)
            self.assertFalse(choice.disabled)
            choice.value = automation.id
            form.query_one("#hook-name", Input).value = "Harness review"
            await pilot.press("ctrl+s")
            await self.settle(app, pilot)
            [saved] = hooks.load(self.store.config)
            self.assertEqual(
                (saved.event, saved.action, saved.automation, saved.command, saved.to),
                ("card.finished", "automation", automation.id, None, None),
            )

    async def test_edit_keeps_the_fields_and_saves_changes(self):
        added = self.add(event="card.moved", to="Review", board="inbox", timeout=60)
        hooks.set_enabled(self.store, added.id, False)
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            form = await self.open_form(app, pilot, "e")
            self.assertEqual(form.query_one("#hook-name", Input).value, "Push main after merge")
            self.assertEqual(form.query_one("#hook-event", Select).value, "card.moved")
            self.assertEqual(form.query_one("#hook-to", Select).value, "Review")
            self.assertEqual(form.query_one("#hook-board", Select).value, "inbox")
            self.assertEqual(form.query_one("#hook-command", TextArea).text, "git push origin main")
            self.assertEqual(form.query_one("#hook-timeout", Input).value, "60")
            self.assertFalse(form.query_one("#hook-enabled", Checkbox).value)
            form.query_one("#hook-board", Select).clear()
            form.query_one("#hook-enabled", Checkbox).value = True
            await pilot.press("ctrl+s")
            await self.settle(app, pilot)
            saved = hooks.get(self.store.config, added.id)
            self.assertEqual((saved.board, saved.enabled, saved.to, saved.timeout), (None, True, "Review", 60))

    async def test_the_form_names_the_variables(self):
        app = self.app()
        async with app.run_test(size=(160, 40)) as pilot:
            form = await self.open_form(app, pilot)
            help_text = str(form.query_one("#hook-variables").render())
            for name in ("HERDBOARD_CARD", "HERDBOARD_BOARD", "HERDBOARD_CHECKOUT", "HERDBOARD_EVENT_JSON"):
                self.assertIn(name, help_text)


class ScopeTests(HooksBoardTestCase):
    """The tab lists the hooks of this repository's board and of every board; `v` lists every hook."""

    def two_boards(self):
        self.repo = self.repo_board()
        self.repo_name = self.store.board_name(self.repo)
        self.on_repo = self.add(name="Repo push", board=self.repo_name)
        self.on_all = self.add(name="Everywhere", action="notify")
        self.on_inbox = self.add(name="Inbox only", board="inbox", action="notify")

    def names(self, screen):
        return [row[2] for row in screen.rows()]

    async def test_this_repo_shows_its_hooks_and_the_hooks_of_every_board(self):
        self.two_boards()
        app = self.app(repo_board=True)
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            self.assertEqual(self.names(screen), ["Repo push", "Everywhere"])
            self.assertEqual(screen.status_text(), "2 of 3 hooks · this repo · v: all")
            await pilot.press("v")
            await self.settle(app, pilot)
            self.assertEqual(self.names(screen), ["Repo push", "Everywhere", "Inbox only"])
            self.assertEqual(screen.status_text(), "3 hooks · all · v: this repo")

    async def test_the_status_line_counts_the_hooks_that_are_off(self):
        self.two_boards()
        hooks.set_enabled(self.store, self.on_all.id, False)
        app = self.app(repo_board=True)
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            self.assertEqual(screen.status_text(), "2 of 3 hooks, 1 off · this repo · v: all")

    async def test_without_a_repo_board_the_tab_shows_all(self):
        self.two_boards()
        app = self.app()
        async with app.run_test(size=(160, 30)) as pilot:
            screen = await self.open_tab(app, pilot)
            self.assertEqual(len(screen.rows()), 3)
            self.assertFalse(screen.key_applies("toggle_scope"))
            self.assertEqual(screen.status_text(), "3 hooks")

    async def test_add_preselects_the_repo_board_in_this_repo_mode(self):
        self.two_boards()
        app = self.app(repo_board=True)
        async with app.run_test(size=(160, 40)) as pilot:
            form = await self.open_form(app, pilot)
            self.assertEqual(form.query_one("#hook-board", Select).value, self.repo_name)
