"""Display icons stay optional, keep labels, and fit narrow card layouts."""

import unittest

from rich.cells import cell_len

from herdboard import attachments, board
from support.herdboard_board import BoardTestCase, settle
from support.herdboard_icons import ATTACHMENT, CALENDAR, TYPE_ICONS


def labels(style):
    """The type, due date and attachment labels that a card and its details show in `style`."""
    if style == "nerd":
        return f"{TYPE_ICONS['feature']} feature", f"{CALENDAR} Due Nov 1", ATTACHMENT
    return "feature", "Due Nov 1", "files"


class IconBoardTests(BoardTestCase):
    def add_card(self):
        """A feature card with a tag, a due date and an attached file."""
        item = self.store.add(self.repo_path, "Ship it", "Backlog", type="feature", tags=["api"], due="2026-11-01")
        source = self.root / "spec.md"
        source.write_text("# Spec\n")
        attachments.add(self.store, item.ref, source)
        return item

    def make_styled_app(self, style):
        self.config.icon_style = style
        self.config.tag_style = "block"
        return self.make_app()

    async def test_modes_fit_the_card_face_and_its_replacement_at_narrow_widths(self):
        item = self.add_card()
        stored = (self.repo_path / "board.toml").read_bytes()
        for width in (24, 80):
            for style in ("plain", "nerd"):
                with self.subTest(width=width, style=style):
                    kind, due, files = labels(style)
                    app = self.make_styled_app(style)
                    async with app.run_test(size=(width, 30)) as pilot:
                        await pilot.pause()
                        widget = app.query_one(".card")
                        self.assertIn(kind, widget.plain)
                        self.assertIn(due, widget.plain)
                        self.assertIn(files, widget.plain)
                        first = widget.render_line(0).text.rstrip()
                        self.assertTrue(first.endswith(f"{files} {item.ref}"), first)
                        self.assertEqual(cell_len(first), widget.size.width)
                        self.store.edit(item.ref, body=["Updated details"])
                        await app.reload(item.ref)
                        await pilot.pause()
                        self.assertIn("Updated details", app.query_one(".card").plain)
                        self.assertIn(kind, app.query_one(".card").plain)
                        self.store.edit(item.ref, body=[])
        self.assertEqual((self.repo_path / "board.toml").read_bytes(), stored)

    async def test_modes_reach_the_detail_screen(self):
        self.add_card()
        # The detail text does not depend on the width; the narrow width is the harder layout.
        for style in ("plain", "nerd"):
            with self.subTest(style=style):
                kind, due, _ = labels(style)
                app = self.make_styled_app(style)
                async with app.run_test(size=(24, 30)) as pilot:
                    await pilot.pause()
                    await pilot.press("enter")
                    await settle(pilot)
                    screen = app.screen
                    self.assertIsInstance(screen, board.DetailScreen)
                    self.assertIn(kind, screen.query_one("#detail-meta").plain)
                    self.assertIn(due, screen.query_one("#detail-chips").plain)
                    self.assertEqual(
                        str(screen.query_one("#detail-files").border_title),
                        f"{ATTACHMENT} Attachments" if style == "nerd" else "Attachments",
                    )

    async def test_round_tags_stay_independent_in_plain_mode(self):
        self.config.icon_style = "plain"
        self.config.tag_style = "round"
        self.store.add(self.repo_path, "Ship it", "Backlog", tags=["api"])
        app = self.make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertIn(f"{board.ROUND_LEFT}api{board.ROUND_RIGHT}", app.query_one(".card").plain)


if __name__ == "__main__":
    unittest.main()
