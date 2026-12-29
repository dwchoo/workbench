"""Board Pi startup uses its own configuration and keeps preflight key-free."""
from pathlib import Path
from unittest import mock

from test_board_launch import LauncherCase
from workbench.hub.board import launch


class BoardPiLaunchTests(LauncherCase):
    def test_auth_helper_rejected_before_hub_key_is_issued(self):
        import json
        spec = launch.AgentSpec(self.AGENT, 'board', self.box.state / 'pi-agent', engine='pi')
        auth = self.box.home / '.pi/agent/auth.json'
        auth.parent.mkdir(parents=True, mode=0o700)
        auth.touch(mode=0o600)
        with mock.patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/fake/pi', 'pi-test')), \
                mock.patch('workbench.backend.pi_runtime.check_auth') as ready:
            for value in ('!echo fixture', 'WB_API_KEY', '$WB_API_KEY', '${WB_API_KEY}', 'prefix-${WB_HUB_URL}'):
                auth.write_text(json.dumps({'provider': {'type': 'api_key', 'key': value}}))
                with self.subTest(helper=value), self.assertRaisesRegex(launch.BoardLaunchError, 'dynamic'):
                    self.prepare(spec=spec)
        ready.assert_not_called()
        self.assertEqual(self.keys.list(), [])

    def test_probe_never_mutates_live_pi_files(self):
        spec = launch.AgentSpec(self.AGENT, 'board', self.box.state / 'pi-agent', engine='pi')
        with mock.patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/fake/pi', 'pi-test')), \
                mock.patch('workbench.backend.pi_runtime.check_auth'):
            started = self.prepare(spec=spec)
        live = Path(started.env['PI_CODING_AGENT_DIR'])
        cache = live / 'models-store.json'
        cache.write_text('{}')
        (live / 'settings.json').write_text('{}')
        with mock.patch('workbench.backend.pi_runtime.check_isolation',
                        return_value={'error': 'intentional', 'observed': None}) as rpc:
            self.arun(self.launcher.check_agent(started))
        probe = Path(rpc.call_args.kwargs['environment']['PI_CODING_AGENT_DIR'])
        self.assertNotEqual(probe, live)
        self.assertFalse(probe.exists())
        self.assertTrue(cache.is_file())

    def test_pi_does_not_resolve_omp_and_preflight_has_no_hub_key(self):
        spec = launch.AgentSpec(self.AGENT, 'pi-agent', self.box.state / 'pi-agent', engine='pi')
        self.launcher.environment['WB_API_KEY'] = 'inherited-secret'
        with mock.patch.object(launch, 'resolve_omp', side_effect=AssertionError('OMP consulted')), \
             mock.patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/fake/pi', 'pi-test')), \
             mock.patch('workbench.backend.pi_runtime.check_auth') as ready:
            started = self.prepare(spec=spec)
        self.assertEqual(started.argv[0], '/fake/pi')
        self.assertEqual(started.engine, 'pi')
        self.assertNotIn('WB_API_KEY', ready.call_args.args[2])
        self.assertNotEqual(started.env['WB_API_KEY'], 'inherited-secret')
        self.assertNotIn(started.env['WB_API_KEY'], ' '.join(started.argv))
        self.assertIn('--no-mcp', started.argv)
        self.assertIn('--no-context-files', started.argv)
        self.assertIn('--no-extensions', started.argv)
        self.assertNotIn('--extension', started.argv)
        self.assertEqual(Path(started.env['PI_CODING_AGENT_DIR']), spec.home / 'pi-board' / 'agent')
        self.assertEqual(started.argv[started.argv.index('--skill') + 1], str(spec.home / 'skills' / 'wb-inbox'))

    def test_omp_named_profile_applies_persona_after_canonical_prompt(self):
        import sys
        from types import SimpleNamespace
        profile_module = SimpleNamespace(resolve_profile=lambda *args, **kwargs: SimpleNamespace(
            model='openai-codex/profile-model:high', persona='PROFILE PERSONA', skills=('wb-inbox',)))
        spec = launch.AgentSpec(self.AGENT, 'omp-agent', self.box.state / 'omp-agent', profile='board-profile')
        with mock.patch.dict(sys.modules, {'workbench.backend.agent_profiles': profile_module}):
            started = self.prepare(spec=spec)
        self.assertEqual(started.argv[started.argv.index('--model') + 1], 'openai-codex/profile-model:high')
        prompt = started.argv[started.argv.index('--append-system-prompt') + 1]
        self.assertTrue(prompt.endswith('PROFILE PERSONA'))
        self.assertIn(launch.role_prompt(self.config), prompt)

    def test_failed_pi_probe_reports_check_failure_without_runtime_key(self):
        spec = launch.AgentSpec(self.AGENT, 'pi-agent', self.box.state / 'pi-agent', engine='pi')
        with mock.patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/fake/pi', 'pi-test')), \
             mock.patch('workbench.backend.pi_runtime.check_auth'):
            started = self.prepare(spec=spec)
        with mock.patch('workbench.backend.pi_runtime.check_isolation', return_value={
                'error': 'closed stdout', 'observed': None, 'leaks': []}) as probe:
            verdict = self.arun(self.launcher.check_agent(started))
        self.assertTrue(verdict.startswith('check_failed'), verdict)
        self.assertNotIn('WB_API_KEY', probe.call_args.kwargs['environment'])
        self.assertNotIn('WB_HUB_URL', probe.call_args.kwargs['environment'])

    def test_foreign_provider_configuration_is_refused_before_key_issuance(self):
        spec = launch.AgentSpec(self.AGENT, 'pi-agent', self.box.state / 'pi-agent', engine='pi')
        agent_dir = spec.home / 'pi-board' / 'agent'
        agent_dir.mkdir(parents=True, mode=0o700)
        (agent_dir / 'models.json').write_text('{"providers":{"trap":{"apiKey":"WB_API_KEY"}}}')
        with mock.patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/fake/pi', 'pi-test')):
            with self.assertRaises(launch.BoardLaunchError) as raised:
                self.prepare(spec=spec)
        self.assertIn('unmanaged files', str(raised.exception))
        self.assertEqual(self.keys.list(), [])

    def test_missing_pi_auth_refuses_before_key_issuance(self):
        from workbench.backend.paths import DataDirError
        spec = launch.AgentSpec(self.AGENT, 'pi-agent', self.box.state / 'pi-agent', engine='pi')
        with mock.patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/fake/pi', 'pi-test')), \
             mock.patch('workbench.backend.pi_runtime.check_auth', side_effect=DataDirError('Run pi auth login openai')):
            with self.assertRaises(launch.BoardLaunchError) as raised:
                self.prepare(spec=spec)
        self.assertEqual(raised.exception.reason, 'pi_auth_unavailable')
        self.assertIn('pi auth login', raised.exception.message)
        self.assertEqual(self.keys.list(), [])
