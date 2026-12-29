"""Pi worker launch and shared-auth path contracts without provider requests."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from workbench.backend import launcher
from workbench.terminal.shell_g2.prototype import ShellChoice


class PiPlanTests(unittest.TestCase):
    def test_board_pi_version_probe_uses_only_supplied_environment(self):
        from workbench.backend.pi_runtime import resolve_pi
        with patch.dict(os.environ, {"WB_API_KEY": "probe-sentinel"}), \
                patch("subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "1.0"
            run.return_value.stderr = ""
            resolve_pi({"PATH": "/bin"}, sys.executable)
        self.assertEqual(run.call_args.kwargs.get("env"), {"PATH": "/bin"})


    def test_start_plan_requires_pi_before_starting_any_backend(self):
        with patch.object(launcher, 'choose_shell', return_value=ShellChoice('bash', '/bin/bash')), \
                patch.object(launcher, 'omp_version', return_value='omp/fixture'), \
                patch.object(launcher.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(launcher.StartRequirementError, 'Pi'):
                launcher.build_plan({'PATH': '/missing'}, omp=sys.executable)


    def test_start_plan_selects_pi_worker_model_from_current_role_table(self):
        with patch.object(launcher, 'choose_shell', return_value=ShellChoice('bash', '/bin/bash')), \
                patch.object(launcher, 'omp_version', return_value='fixture'), \
                patch('workbench.backend.pi_runtime.resolve_pi', return_value=('/pi', '1.12.0')):
            plan = launcher.build_plan({}, omp=sys.executable)
        self.assertEqual(plan.worker_model, launcher.load_model_table()['worker']['models']['default'])
        args = plan.to_argv()
        self.assertEqual(args[args.index('--pi') + 1], '/pi')
        self.assertEqual(args[args.index('--worker-model') + 1], plan.worker_model)


    def test_model_thinking_levels_and_explicit_bridge_are_validated(self):
        from workbench.backend import pi_runtime
        for level in ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
            pi_runtime.validate_model('example/model:' + level)
        with self.assertRaises(launcher.StartRequirementError):
            pi_runtime.validate_model('example/model:unknown')
        home = pi_runtime.PiHome(Path('/owned'), Path('/owned/agent'), Path('/owned/sessions'), Path('/user/auth.json'))
        plan = launcher.LaunchPlan(ShellChoice('bash', '/bin/bash'), '/omp', 'fixture', '/custom/bridge.ts', (), '/pi', '1', 'example/model:max')
        args = pi_runtime.command(plan, home)
        self.assertEqual(args[args.index('--extension') + 1], '/custom/bridge.ts')


class PiHomeTests(unittest.TestCase):
    def test_update_refuses_a_replaced_pi_role_home_and_excludes_provider_settings_and_login(self):
        from workbench.backend import update_backup
        from workbench.backend.paths import DataDirError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir(mode=0o700)
            agent = root / "data/pi-worker/agent"
            agent.mkdir(parents=True, mode=0o700)
            (agent / "models.json").write_text('{"providers":{}}')
            (agent / "auth.json").symlink_to(root / "unread-user-store")
            (agent.parent / "sessions").mkdir()
            (agent.parent / "sessions/transcript.jsonl").touch()
            fd = os.open(root / "data", os.O_RDONLY | os.O_DIRECTORY)
            try:
                files, omitted = update_backup.inventory(fd)
            finally:
                os.close(fd)
            self.assertNotIn("pi-worker/agent/models.json", files)
            self.assertNotIn("pi-worker/agent/auth.json", files)
            self.assertIn("pi-worker/sessions/transcript.jsonl", files)
            self.assertEqual(len(omitted), 2)
            (agent.parent / "sessions").rename(agent.parent / "saved")
            (agent.parent / "sessions").symlink_to(agent.parent / "saved")
            with self.assertRaises(DataDirError):
                update_backup.snapshot(root / "data", root / "backup")

    def test_owned_home_links_only_auth_and_separates_sessions(self):
        from workbench.backend import pi_runtime
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source = root / 'user/agent'
            source.mkdir(parents=True)
            (source / 'auth.json').write_text('{}')
            (source / 'auth.json').chmod(0o600)
            (source / 'settings.json').write_text('{"extensions":["unsafe"]}')
            env = {'HOME': str(root / 'user'), 'PI_CODING_AGENT_DIR': str(source)}
            home = pi_runtime.prepare_home(root / 'data', env)
            self.assertEqual((home.agent_dir / 'auth.json').readlink(), source / 'auth.json')
            self.assertFalse((home.agent_dir / 'settings.json').exists())
            self.assertNotEqual(home.session_dir, source / 'sessions')
            self.assertEqual((home.root.stat().st_mode & 0o777), 0o700)


    def test_deleted_shared_login_with_api_key_never_leaves_a_dangling_user_store_link(self):
        from workbench.backend import pi_runtime
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source = root / 'user/.pi/agent'
            source.mkdir(parents=True)
            login = source / 'auth.json'
            login.write_text('{}')
            login.chmod(0o600)
            env = {'HOME': str(root / 'user'), 'OPENAI_API_KEY': 'fixture'}
            home = pi_runtime.prepare_home(root / 'data', env)
            login.unlink()
            pi_runtime.prepare_home(root / 'data', env)
            self.assertFalse((home.agent_dir / 'auth.json').is_symlink())
            self.assertFalse(login.exists())


class PiPreflightTests(unittest.TestCase):
    def test_role_auth_and_probe_drop_ambient_runtime_loaders(self):
        from workbench.backend import pi_runtime
        home = pi_runtime.PiHome(Path('/private'), Path('/private/agent'), Path('/private/sessions'), Path('/user/auth.json'))
        base = {"NODE_OPTIONS": "--import=/fixture", "NODE_PATH": "/fixture", "BUN_OPTIONS": "--preload=/fixture"}
        for role in ("manager", "worker", "board"):
            env = pi_runtime.environment(base, home, role=role, token="fixture", bridge_socket=Path("/skip"), version="1")
            self.assertFalse(set(base).intersection(env))

    def test_auth_source_writable_by_others_blocks_prepare_and_recheck(self):
        from workbench.backend import pi_runtime
        from workbench.backend.paths import DataDirError
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            auth = root / ".pi/agent/auth.json"
            auth.parent.mkdir(parents=True)
            auth.write_text("{}")
            auth.chmod(0o600)
            env = {"HOME": name}
            home = pi_runtime.prepare_home(root / "state", env)
            auth.chmod(0o666)
            with self.assertRaises(DataDirError):
                pi_runtime.verify_home(home)
            with self.assertRaises(DataDirError):
                pi_runtime.prepare_home(root / "state", env, role="manager")

    def test_empty_login_is_rejected_by_provider_readiness(self):
        from workbench.backend import pi_runtime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'user/.pi/agent'
            source.mkdir(parents=True)
            (source / 'auth.json').write_text('{}')
            (source / 'auth.json').chmod(0o600)
            env = {'HOME': str(root / 'user'), 'PATH': os.environ['PATH']}
            home = pi_runtime.prepare_home(root / 'data', env)
            plan = launcher.LaunchPlan(ShellChoice('bash', '/bin/bash'), '/omp', 'fixture', 'entry.ts',
                                       (), '/pi', 'fixture', 'openai-codex/example:high')
            with patch('workbench.backend.pi_runtime.subprocess.run', return_value=__import__('subprocess').CompletedProcess([], 1)):
                with self.assertRaisesRegex(Exception, 'Pi authentication.*not ready'):
                    pi_runtime.check_auth(plan, home, env)

    def test_omp_agent_directory_does_not_replace_existing_pi_login(self):
        from workbench.backend import pi_runtime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            omp = root / 'omp'
            omp.mkdir()
            (omp / 'agent.db').touch()
            env = {'HOME': str(root), 'PI_CODING_AGENT_DIR': str(omp)}
            self.assertEqual(pi_runtime.auth_source(env), root / '.pi/agent/auth.json')
            env['WORKBENCH_PI_AGENT_DIR'] = str(root / 'explicit')
            self.assertEqual(pi_runtime.auth_source(env), root / 'explicit/auth.json')


class PiCommandTests(unittest.TestCase):
    def test_worker_command_has_explicit_role_tools_and_never_omp_extra_arguments(self):
        from workbench.backend import pi_runtime
        home = pi_runtime.PiHome(Path('/owned'), Path('/owned/agent'), Path('/owned/sessions'), Path('/user/auth.json'))
        plan = launcher.LaunchPlan(ShellChoice('bash', '/bin/bash'), '/omp', 'omp/1', 'entry.ts',
                                   ('--config', '/untrusted'), '/pi', '1.12.0', 'fixture/model')
        args = pi_runtime.command(plan, home, prompt='worker core', skill='/to-manager')
        self.assertEqual(args[0], '/pi')
        self.assertIn('--no-mcp', args)
        self.assertIn('--no-context-files', args)
        self.assertIn('--no-extensions', args)
        self.assertIn('terminal', args[args.index('--tools') + 1].split(','))
        self.assertNotIn('/untrusted', args)
        self.assertEqual(args[args.index('--session-dir') + 1], '/owned/sessions')
        env = pi_runtime.environment({'HOME': '/user', 'PATH': '/bin', 'PI_PROFILE': 'ambient',
                                      'PI_CODING_AGENT_SESSION_DIR': '/leak', 'WORKBENCH_G3_TOKEN': 'wrong'},
                                     home, role='worker', token='new', bridge_socket=Path('/bridge'), version='1.12.0')
        self.assertEqual(env['WORKBENCH_AGENT_ENGINE'], 'pi')
        self.assertNotIn('PI_PROFILE', env)
        self.assertEqual(env['WORKBENCH_G3_TOKEN'], 'new')
        self.assertEqual(env['PI_CODING_AGENT_SESSION_DIR'], '/owned/sessions')


class PiIsolationTests(unittest.TestCase):
    def test_missing_handoff_tools_cannot_be_reported_as_isolated(self):
        from workbench.backend import pi_runtime
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            binary = root / 'pi'
            binary.write_text(f"""#!{sys.executable}
import json,sys
print(json.dumps({{'type':'workbench_pi_isolation','tools':['read'],'sessionId':'fixture','generation':1}}),flush=True)
for line in sys.stdin:
    request=json.loads(line)
    print(json.dumps({{'type':'response','id':request['id'],'success':True,'data':{{}}}}),flush=True)
""")
            binary.chmod(0o700)
            result = pi_runtime.check_isolation([str(binary)], cwd=root, environment={'PATH': '/bin'},
                                                role='worker', allowed_skills=('to-manager',), timeout=3)
            self.assertFalse(result['ok'], result)
            self.assertIn('missing_tool:terminal', result['leaks'])


if __name__ == '__main__':
    unittest.main()
