from herdboard.board import StateScreen
from support import linear_data
from support.herdboard_board import wait_until
from support.herdboard_linear_board import LinearBoardCase


class LinearWriteBoardCase(LinearBoardCase):
    def setUp(self):
        super().setUp()
        linear_data.with_workflow(self.fixtures)

    def issue(self, identifier):
        return next(i for i in self.fixtures["issues"] if i["identifier"] == identifier)

    def column_of(self, app, ref):
        return next(d.name for d in app.columns for c in d.cards if c.ref == ref)

    async def wait_for_dialog(self, pilot):
        await wait_until(pilot, lambda: isinstance(pilot.app.screen, StateScreen), "the state dialog")
        return pilot.app.screen
