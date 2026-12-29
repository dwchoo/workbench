"""AR-03 BoardSet public persistence seam; process startup is replaced at the external boundary."""
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch
import unittest
from support.board_stub import RecorderLauncher
from workbench.hub.board.set import BoardSet, BoardError


class RuntimeSetTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_runtime_survives_rename_reload_and_restart(self):
        with tempfile.TemporaryDirectory() as root:
            launcher = RecorderLauncher(Path(root))
            board = BoardSet(launcher)
            self.addAsyncCleanup(board.stop)
            with patch.object(board, '_start', new=AsyncMock()):
                view = await board.create_agent(engine='pi', profile='research')
            await board.rename(view['id'], 'Research')
            loaded = BoardSet(launcher)
            self.addAsyncCleanup(loaded.stop)
            terminal = loaded.get(view['id'])
            self.assertEqual((terminal.engine, terminal.profile), ('pi', 'research'))
            self.assertEqual((loaded.view(view['id'])['engine'], loaded.view(view['id'])['profile']), ('pi', 'research'))
            with patch.object(loaded, '_start', new=AsyncMock()) as start:
                await loaded.start(view['id'], selection={'engine': 'omp'})
                self.assertEqual(BoardSet(launcher).get(view['id']).engine, 'omp')
                await loaded.start(view['id'], selection={'engine': 'pi', 'profile': 'research'})
                await loaded.restart(view['id'])
                self.assertEqual((start.call_args.args[0].engine, start.call_args.args[0].profile), ('pi', 'research'))
