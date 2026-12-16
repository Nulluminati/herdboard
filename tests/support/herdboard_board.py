import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from herdboard import automations
from herdboard.board import HerdboardApp
from herdboard.config import Config
from herdboard.identity import RepoIdentity
from herdboard.pr_reviews import Page
from herdboard.store import Store
from support.herdboard_store import render_markdown, write_markdown_board

SIZE = (80, 24)


async def settle(pilot):
    """Wait for key handling, store writes and the reload that follows."""
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


async def wait_until(pilot, check, what, timeout=10.0):
    """Let the app run until `check()` is true; fail the test with `what` after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {what}")
        await pilot.pause(0.01)


async def fill(pilot, text, submit=True):
    """Set the Add dialog text directly; typing is covered by one test."""
    pilot.app.screen.query_one("#card-title").value = text
    if submit:
        await pilot.press("enter")
        await settle(pilot)


class PilotTestCase(unittest.IsolatedAsyncioTestCase):
    """A board test in its own temporary folder `self.root`, with a private state folder, no real herdr and an active
    automations timer."""

    async def asyncSetUp(self):
        # unittest runs the loop in debug mode, which slows every Textual message several times
        # over and reports slow callbacks on a loaded machine.
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Keys such as `s` reach the real start code: keep its state and Herdr calls inside the test.
        env = {"XDG_STATE_HOME": str(self.root / "state"), "HERDR_BIN_PATH": str(self.root / "no-herdr")}
        self.enterContext(mock.patch.dict(os.environ, env))
        # The Automations tab reads the timer when it mounts: no test runs the host's real `systemctl`.
        # A test of the timer notice patches `automations.timer` over this active timer.
        active = {"backend": "systemd", "active": True, "state": "active", "installed": True, "files": []}
        self.enterContext(mock.patch.object(automations, "timer", return_value=active))

    async def settle(self, app, pilot):
        await settle(pilot)


class TabTestCase(PilotTestCase):
    """The inbox board with one card, and a pull request tab with no pull requests."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store = Store(Config(todos_dir=self.root / "todos"))
        self.path = self.store.ensure_inbox()
        self.store.add(self.path, "Board card")
        self.service = mock.Mock()
        self.service.page.return_value = ("acme/api", Page([], 0, None))
        self._repo_board: Path | None = None

    def repo_board(self) -> Path:
        """This repository's board, created in the store on first use."""
        if self._repo_board is None:
            identity = RepoIdentity("github.com/acme/api", "github.com", ("acme", "api"))
            self._repo_board = self.store.init_board(identity)
        return self._repo_board

    def app(self, repo_board: bool = False):
        """The board app, in the inbox; with `repo_board`, in this repository's board."""
        board = self.repo_board() if repo_board else None
        app = HerdboardApp(
            self.store,
            "repo" if board else "inbox",
            lambda _: [board or self.path],
            repo_board=board,
            reload_interval=60,
            pr_service=self.service,
        )
        app.animation_level = "none"
        return app


class BoardTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # unittest runs the loop in debug mode, which slows every Textual message several times
        # over and reports slow callbacks on a loaded machine.
        asyncio.get_running_loop().set_debug(False)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # Keys such as `s` reach the real start code: keep its state and Herdr calls inside the test.
        env = {"HERDR_BIN_PATH": str(self.root / "no-herdr")}
        if not os.environ.get("XDG_STATE_HOME", "").startswith(tempfile.gettempdir()):
            env["XDG_STATE_HOME"] = str(self.root / "state")
        self.enterContext(mock.patch.dict(os.environ, env))
        self.config = Config(todos_dir=self.root / "todos")
        self.store = Store(self.config)
        self.identity = RepoIdentity("github.com/acme/api", "github.com", ("acme", "api"))
        self.repo_path = self.store.init_board(self.identity)
        self.inbox_path = self.store.ensure_inbox()

    def make_app(self, view="repo", interval=60.0, repo=True):
        paths = {
            "repo": [self.repo_path],
            "inbox": [self.inbox_path],
            "all": self.store.board_paths(),
        }
        app = HerdboardApp(
            self.store,
            view,
            paths_for=lambda name: paths[name] if name != "all" else self.store.board_paths(),
            repo_board=self.repo_path if repo else None,
            reload_interval=interval,
        )
        app.animation_level = "none"
        return app

    def headers(self, app):
        return [w.plain for w in app.query(".column-header")]

    def cards(self, app):
        return [w.plain for w in app.query(".card")]

    def selected(self, app):
        return [w.plain for w in app.query(".card.selected")]

    def put_markdown(self, path, text):
        """Write a board folder from the old Markdown notation, as an outside edit would."""
        write_markdown_board(self.config.todos_dir, path.name, text)

    def markdown(self, path):
        """A board folder in the old Markdown notation."""
        return render_markdown(path)

    def refs(self, path):
        return {c.title: (c.ref, c.column) for c in self.store.list_cards([path])}
