"""AR-03 owner HTTP creation seam."""
from unittest.mock import AsyncMock, patch
from test_web_pages_board_api import BoardApiCase


class RuntimeApiTests(BoardApiCase):
    async def test_creation_passes_selected_runtime_to_board(self):
        with patch.object(self.board, '_start', new=AsyncMock()):
            response = await self.call('POST', '/api/board/agents', {'engine': 'pi', 'profile': 'research'})
        self.assertEqual(response.status, 201, response.body_text)
        self.assertEqual((response.json_body['terminal']['engine'], response.json_body['terminal']['profile']), ('pi', 'research'))

    async def test_invalid_selection_is_rejected_without_creating_an_agent(self):
        before = self.board.views()
        for body, reason in [({'profile': 'research'}, 'engine_invalid'), ({'engine': 'other'}, 'engine_invalid'),
                             ({'engine': 'pi', 'profile': '../auth'}, 'profile_invalid')]:
            response = await self.call('POST', '/api/board/agents', body)
            self.assertEqual((response.status, response.json_body['reason']), (400, reason))
        self.assertEqual(self.board.views(), before)

    async def test_empty_body_preserves_legacy_fake_signature(self):
        async def legacy(*, actor, address):
            return {'id': 'legacy'}
        with patch.object(self.board, 'create_agent', new=legacy):
            response = await self.call('POST', '/api/board/agents', {})
        self.assertEqual((response.status, response.json_body['terminal']), (201, {'id': 'legacy'}))

    async def test_profile_names_are_owner_visible_and_path_like_names_are_omitted(self):
        self.board.profile_names = lambda engine: ['research', '../auth'] if engine == 'pi' else ['review']
        response = await self.call('GET', '/api/board')
        self.assertEqual(response.json_body['profiles'], {'pi': ['research'], 'omp': ['review']})
        self.assertEqual((await self.call('GET', '/api/board', cookies={})).status, 401)
