"""Profile names belong to the user. A project or Board may only select one."""
import tempfile
import unittest
from pathlib import Path

from workbench.backend.agent_profiles import profile_names, resolve_profile
from workbench.hub.config import config_dir


class AgentProfileTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.env = {"XDG_CONFIG_HOME": storage.name}
        self.path = config_dir(self.env) / "profiles.toml"
        self.path.parent.mkdir(mode=0o700)
        self.path.write_text("""
[profiles.triage]
role = "board"
engine = "pi"
model = "sample/inbox:high"
persona = "Summarize requests clearly."
[profiles.fast]
role = "worker"
engine = "pi"
model = "sample/fast:low"
[profiles.check]
role = "board"
engine = "omp"
""")
        self.path.chmod(0o600)

    def test_board_gets_only_its_engine_and_inbox_capability(self):
        self.assertEqual(profile_names(role="board", engine="pi", environment=self.env), ["triage"])
        role = resolve_profile("triage", role="board", engine="pi", environment=self.env)
        self.assertEqual((role.model, role.persona, role.skills),
                         ("sample/inbox:high", "Summarize requests clearly.", ("wb-inbox",)))
        for wrong_role, wrong_engine in (("worker", "pi"), ("board", "omp")):
            with self.assertRaises(ValueError):
                resolve_profile("triage", role=wrong_role, engine=wrong_engine, environment=self.env)

    def test_user_preset_may_only_narrow_the_roles_allowed_skills(self):
        def selected():
            return resolve_profile("personal", role="worker", engine="pi", environment=self.env)

        header = '[profiles.personal]\nengine = "pi"\nrole = "worker"\n'
        self.path.write_text(header + 'skills = ["to-manager", "outside"]')
        with self.assertRaisesRegex(ValueError, "skill"):
            selected()
        self.path.write_text(header + 'skills = []')
        with self.assertRaisesRegex(ValueError, "to-manager"):
            selected()
        self.path.write_text(header + 'skills = ["to-manager"]')
        self.assertEqual(selected().skills, ("to-manager",))

    def test_unknown_fields_executable_selectors_and_links_never_become_launch_options(self):
        def selected():
            return resolve_profile("fast", role="worker", engine="pi", environment=self.env)

        header = '[profiles.fast]\nengine = "pi"\nrole = "worker"\n'
        for extra in ('secret = "placeholder"', 'extensions = ["/untrusted"]', 'model = "--extension"',
                      'model = "p/m,plugin"', 'persona = "/skill:unknown"', 'tools = ["bash"]'):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.path.write_text(header + extra)
                selected()
        real = self.path.with_suffix(".saved")
        self.path.rename(real)
        self.path.symlink_to(real)
        with self.assertRaises(ValueError):
            selected()
        self.assertEqual(resolve_profile(None, role="board", engine="omp").model, None)
