"""Project runtime choices are private and explicit."""
import json
import tempfile
import unittest
from pathlib import Path

class ProjectSelectionTests(unittest.TestCase):
    def test_saved_selection_is_reused_and_explicit_engine_starts_a_new_role_choice(self):
        from workbench.backend.project_agents import load_selection, save_selection
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(load_selection(root)["manager_engine"], "omp")
            self.assertFalse((root / "agent-runtime.json").exists())
            save_selection(root, {"manager_engine": "pi", "manager_profile": "planning",
                                  "manager_model": "provider/model", "worker_profile": "execution"})
            saved = (root / "agent-runtime.json").read_bytes()
            self.assertEqual(load_selection(root)["manager_profile"], "planning")
            chosen = load_selection(root, {"manager_engine": "omp"})
            self.assertEqual(chosen["manager_engine"], "omp")
            self.assertIsNone(chosen["manager_model"])
            self.assertIsNone(chosen["manager_profile"])
            self.assertEqual(chosen["worker_profile"], "execution")
            self.assertEqual((root / "agent-runtime.json").read_bytes(), saved)


    def test_start_reuses_saved_pi_choice_and_attach_keeps_it(self):
        from test_project_cli import ProjectCliTests
        from workbench.backend.project_agents import load_selection, save_selection
        import time
        harness = ProjectCliTests(methodName="runTest")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        context, env, _ = harness.fixture_context()
        env["WORKBENCH_PI"] = env["WORKBENCH_OMP"]
        save_selection(context.data_root, {"manager_engine": "pi"})
        original = (context.data_root / "agent-runtime.json").read_bytes()
        child, out, err = harness.delayed_frontend("pi", env)
        ready = Path(env["WI_FIXTURE_READY"])
        for _ in range(300):
            if ready.exists() or child.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(ready.exists(), err.read_text())
        Path(env["WI_FIXTURE_GATE"]).touch()
        self.assertEqual(child.wait(timeout=10), 0, err.read_text())
        self.assertEqual(load_selection(context.data_root)["manager_engine"], "pi")
        self.assertEqual((context.data_root / "agent-runtime.json").read_bytes(), original)
        context.runtime_root.parent.chmod(0o700)
        attached = harness.cli("start", "--no-attach", "--manager-engine", "omp",
                               "--manager-profile", "unused", env=env)
        self.assertEqual(attached.returncode, 0, attached.stderr)
        self.assertIn("already running", attached.stdout)
        self.assertEqual((context.data_root / "agent-runtime.json").read_bytes(), original)


    def test_unsafe_or_invalid_saved_choice_blocks_before_runtime_selection(self):
        import os
        from workbench.backend.paths import DataDirError
        from workbench.backend.project_agents import load_selection
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "agent-runtime.json"
            external = root / "other"
            external.write_text('{"schema_version":1,"manager_engine":"pi"}')
            external.chmod(0o600)
            path.symlink_to(external)
            with self.assertRaises(DataDirError):
                load_selection(root)
            path.unlink()
            os.mkfifo(path, 0o600)
            with self.assertRaises(DataDirError):
                load_selection(root)
            path.unlink()
            for content in ('null', '{"schema_version":1,"manager_engine":"other"}',
                            '{"schema_version":1,"manager_engine":false}'):
                path.write_text(content)
                path.chmod(0o600)
                with self.subTest(content=content), self.assertRaises(DataDirError):
                    load_selection(root)


    def test_explicit_new_choice_is_published_only_after_backend_ready(self):
        self.check_switch("omp", "pi", "ok")

    def test_omp_advisory_failure_keeps_successful_mixed_selection(self):
        self.check_switch("pi", "omp", "failed")

    def check_switch(self, previous, engine, isolation):
        import subprocess
        import time
        from unittest.mock import patch
        from test_project_cli import ProjectCliTests
        from workbench.backend.project_agents import load_selection, save_selection
        harness = ProjectCliTests(methodName="runTest")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        context, env, _ = harness.fixture_context()
        env["WORKBENCH_PI"] = env["WORKBENCH_OMP"]
        save_selection(context.data_root, {"manager_engine": previous})
        env["WI_FIXTURE_ISOLATION"] = isolation
        original = (context.data_root / "agent-runtime.json").read_bytes()
        popen = subprocess.Popen

        def selected_start(argv, *args, **kwargs):
            return popen([*argv, "--manager-engine", engine], *args, **kwargs)

        with patch("subprocess.Popen", selected_start):
            child, out, err = harness.delayed_frontend("pi-change", env)
        ready = Path(env["WI_FIXTURE_READY"])
        for _ in range(300):
            if ready.exists() or child.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(ready.exists(), err.read_text())
        self.assertEqual((context.data_root / "agent-runtime.json").read_bytes(), original)
        Path(env["WI_FIXTURE_GATE"]).touch()
        self.assertEqual(child.wait(timeout=10), 0, err.read_text())
        self.assertEqual(load_selection(context.data_root)["manager_engine"], engine)
