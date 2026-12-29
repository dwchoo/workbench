"""AR-04 role selection before any backend or provider can be started."""
import unittest
from unittest.mock import patch

from workbench.backend import launcher
from workbench.backend.agent_profiles import AgentProfile
from workbench.terminal.shell_g2.prototype import ShellChoice


class ManagerSelectionTests(unittest.TestCase):
    def setUp(self):
        shell = ShellChoice('bash', '/bin/bash')
        for path, result in (('workbench.backend.launcher.choose_shell', shell),
                             ('workbench.backend.pi_runtime.resolve_pi', ('/pi', '1.0'))):
            item = patch(path, return_value=result)
            item.start()
            self.addCleanup(item.stop)

    def test_pi_only_ignores_unusable_omp_and_preserves_role_selectors(self):
        with patch('workbench.backend.setup.resolve_runtime_selection', side_effect=AssertionError('OMP probed')):
            plan = launcher.build_plan({'WORKBENCH_OMP': '/absent'}, manager_engine='pi',
                                       manager_model='demo/lead:high', worker_model='demo/worker')
        self.assertFalse(plan.omp)
        args = plan.to_argv()
        for name, value in [('manager-engine', 'pi'), ('manager-model', 'demo/lead:high'),
                            ('worker-model', 'demo/worker')]:
            self.assertEqual(args[args.index('--' + name) + 1], value)

    def test_profile_resolution_is_role_specific_and_manager_selection_cannot_override_it(self):
        def select(name, *, role, engine, environment):
            self.assertEqual(engine, 'pi')
            return AgentProfile('demo/' + name if name else None, '', ())
        with patch('workbench.backend.agent_profiles.resolve_profile', side_effect=select):
            plan = launcher.build_plan({}, manager_engine='pi', manager_profile='lead', worker_profile='runner')
            self.assertEqual((plan.manager_model, plan.worker_model), ('demo/lead', 'demo/runner'))
            with self.assertRaisesRegex(launcher.StartRequirementError, 'profile'):
                launcher.build_plan({}, manager_engine='pi', manager_profile='lead', manager_model='demo/other')

    def test_pi_only_rejects_conflicting_omp_switches(self):
        for override in ({'omp': '/fake'}, {'omp_args': ('--unsafe',)}, {'manager_engine': 'other'}):
            with self.subTest(override=override), self.assertRaises(launcher.StartRequirementError):
                launcher.build_plan({}, **{'manager_engine': 'pi', **override})
