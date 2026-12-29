"""Real Pi startup/RPC check, two isolated Board agents, no model prompts or network.

Run: TMPDIR=/var/tmp PYTHONPATH=src:tests/hub .venv/bin/python tests/integration/live_board_pi_startup.py
The temporary fixture auth key is a literal noncredential; auth check uses --no-refresh.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import unittest

from test_board_launch import LauncherCase
from workbench.hub.board import launch
from workbench.hub.config import BoardAgentConfig


@unittest.skipUnless(shutil.which('pi'), 'Pi executable not installed')
class LiveBoardPiStartup(LauncherCase):
    def test_two_agents_have_isolated_homes_sessions_keys_and_key_free_rpc(self):
        source = self.box.root / 'fixture-account'
        source.mkdir(mode=0o700)
        auth = source / 'auth.json'
        auth.write_text(json.dumps({'openai': {'type': 'api_key', 'key': 'local-test-not-a-credential'}}))
        auth.chmod(0o600)
        self.launcher.environment.update(WORKBENCH_PI=shutil.which('pi'), PATH=os.environ['PATH'],
                                         WORKBENCH_PI_AGENT_DIR=str(source))
        self.launcher.config = BoardAgentConfig(model='openai/gpt-4o')
        first_spec = launch.AgentSpec('a-000000000001', 'first', self.box.state / 'first', engine='pi')
        second_spec = launch.AgentSpec('a-000000000002', 'second', self.box.state / 'second', engine='pi')
        first = self.prepare(spec=first_spec)
        second = self.prepare(spec=second_spec)
        self.assertNotEqual(first.env['PI_CODING_AGENT_DIR'], second.env['PI_CODING_AGENT_DIR'])
        self.assertNotEqual(first.env['PI_CODING_AGENT_SESSION_DIR'], second.env['PI_CODING_AGENT_SESSION_DIR'])
        self.assertNotEqual(first.env['WB_API_KEY'], second.env['WB_API_KEY'])
        self.assertIsNone(self.arun(self.launcher.check_agent(first)))
        self.assertIsNone(self.arun(self.launcher.check_agent(second)))
        # OMP history is deliberately outside Pi's selected session directory.
        old = first_spec.home / 'omp-root' / 'agent' / 'sessions' / 'old.jsonl'
        old.parent.mkdir(parents=True)
        old.write_text('{}\n')
        restarted = self.prepare(spec=first_spec)
        self.assertNotIn('--continue', restarted.argv)
        self.assertEqual(Path(restarted.env['PI_CODING_AGENT_DIR']), Path(first.env['PI_CODING_AGENT_DIR']))
        self.assertNotEqual(restarted.env['WB_API_KEY'], first.env['WB_API_KEY'])
        self.assertEqual(auth.read_text(), json.dumps({'openai': {'type': 'api_key', 'key': 'local-test-not-a-credential'}}))


if __name__ == '__main__':
    unittest.main(verbosity=2)
