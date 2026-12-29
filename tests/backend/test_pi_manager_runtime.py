"""Pi Manager at the real Backend/PTy boundary with a local runtime double."""
from pathlib import Path
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

from test_restart_pane import FAKE_OMP
from workbench.backend.paths import DataLayout, ensure_private_dir
from workbench.backend.service import Backend
from workbench.contracts.v1 import PaneId
from workbench.terminal.shell_g2.prototype import ShellChoice


class PiManagerRuntimeTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        root = Path(storage.name)
        self.home = root / "home"
        self.home.mkdir()
        self.project = root / "project"
        self.project.mkdir()
        self.record = root / "panes.jsonl"
        self.fake = root / "pi"
        source = FAKE_OMP.format(python=sys.executable)
        source = source.replace("argv = sys.argv[1:]", """argv = sys.argv[1:]
if "auth" in argv:
    sys.exit(0)
if "--mode" in argv and argv[argv.index("--mode")+1] == "rpc":
    role = os.environ["WORKBENCH_G3_ROLE"]
    tools = argv[argv.index("--tools")+1].split(",")
    skills = [os.path.basename(argv[i+1]) for i, arg in enumerate(argv[:-1]) if arg == "--skill"]
    print(json.dumps({"type":"workbench_pi_isolation","tools":tools,"contextFiles":[]}), flush=True)
    for line in sys.stdin:
        frame = json.loads(line)
        data = {"commands":[{"name":"skill:"+name,"source":"skill"} for name in skills]} if frame["type"] == "get_commands" else {"model":{"provider":"test","id":role},"systemPrompt":""}
        print(json.dumps({"type":"response","id":frame["id"],"command":frame["type"],"success":True,"data":data}),flush=True)
    sys.exit(0)""")
        self.fake.write_text(source)
        self.fake.chmod(0o700)
        self.plan = SimpleNamespace(
            shell=ShellChoice("bash", "/usr/bin/bash"), omp="/not-installed/omp", omp_version="",
            bridge_extension="/fixture/bridge.ts", omp_args=(), pi=str(self.fake), pi_version="pi-fixture",
            worker_model="test/worker", manager_engine="pi", manager_model="test/manager",
            manager_profile=None, worker_profile=None)
        self.layout = DataLayout(root / "data")
        ensure_private_dir(self.layout.root)
        self.backend = Backend(self.layout, self.plan, project_dir=str(self.project),
                               environment={"HOME": str(self.home), "PATH": os.environ["PATH"],
                                            "FAKE_PANE_RECORD": str(self.record)})
        self.addCleanup(self.backend._close)

    def wait(self, predicate):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            self.backend._tick(0.01)
            if predicate():
                return
        self.fail("backend did not reach expected state")

    def test_isolation_leak_refuses_pi_before_a_role_receives_a_live_pty(self):
        self.fake.write_text(self.fake.read_text().replace(
            '"tools":tools', '"tools":tools+["extra_mcp_tool"]'))
        with self.assertRaisesRegex(RuntimeError, 'isolation'):
            self.backend._open()
        self.assertFalse(self.record.exists())

    def test_pi_only_backend_starts_both_roles_without_creating_an_omp_home(self):
        self.backend._open()
        self.assertFalse((self.layout.root / "omp-root").exists())
        self.wait(lambda: self.backend.phase == "ready" and self.backend.omp_isolation["state"] == "ok")
        snapshot = self.backend.snapshot()
        self.assertEqual(snapshot["backend"]["engines"], {"manager": "pi", "worker": "pi"})
        self.assertEqual(snapshot["backend"]["engine_versions"], {"manager": "pi-fixture", "worker": "pi-fixture"})
        rows = [json.loads(line) for line in self.record.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["argv"][row["argv"].index("--model") + 1] for row in rows},
                         {"test/manager", "test/worker"})

    def test_pi_manager_restart_keeps_engine_and_role_model_and_increments_generation(self):
        self.backend._open()
        self.wait(lambda: self.backend.phase == "ready")
        previous = self.backend.panes[PaneId.MANAGER_OMP]
        self.backend.admit(PaneId.MANAGER_OMP, b"exit\n", "input")
        self.wait(lambda: previous.info()["alive"] is False)
        result = self.backend.restart_pane(PaneId.MANAGER_OMP)
        self.wait(lambda: self.backend.phase == "ready")
        restarted = self.backend.panes[PaneId.MANAGER_OMP]
        self.assertTrue(result["restarted"])
        self.assertNotEqual(restarted.pid, previous.pid)
        self.assertEqual(restarted.generation, previous.generation + 1)
        invocation = json.loads(self.record.read_text().splitlines()[-1])
        self.assertEqual(invocation["argv"][invocation["argv"].index("--model") + 1], "test/manager")
        self.assertFalse((self.layout.root / "omp-root").exists())

    def test_selected_profile_applies_persona_and_narrows_manager_skills(self):
        config = self.home / ".config" / "omp-workbench"
        config.mkdir(parents=True, mode=0o700)
        (config / "profiles.toml").write_text("""[profiles.plan]
role = "manager"
engine = "pi"
persona = "PROFILE KOREAN PLANNING"
skills = ["to-worker"]
""")
        (config / "profiles.toml").chmod(0o600)
        self.plan.manager_profile = "plan"
        self.backend._open()
        self.wait(lambda: self.backend.phase == "ready")
        rows = [json.loads(line) for line in self.record.read_text().splitlines()]
        manager = next(row for row in rows if row["bridge"]["WORKBENCH_G3_ROLE"] == "manager")
        args = manager["argv"]
        prompt = args[args.index("--append-system-prompt") + 1]
        self.assertIn("PROFILE KOREAN PLANNING", prompt)
        self.assertEqual([Path(args[i + 1]).name for i, value in enumerate(args[:-1]) if value == "--skill"],
                         ["to-worker"])
        self.wait(lambda: self.backend.omp_isolation["state"] != "pending")
        self.assertEqual(self.backend.omp_isolation["state"], "ok", self.backend.omp_isolation)

    def test_pi_summary_is_disabled_and_keeps_the_existing_raw_limits_visible(self):
        self.backend._open()
        self.backend.startup = {"classification": "fresh"}
        status = self.backend.snapshot()["important_logs"]["summary"]
        self.assertEqual((status["state"], status["reason"]), ("disabled", "pi_summary_unverified"))
        self.assertEqual(status["rawLimits"], {"project_limit_bytes": 512 * 1024**2,
                                             "run_limit_bytes": 64 * 1024**2,
                                             "terminal_limit_bytes": 64 * 1024**2})
        self.assertIsNone(status["lastHealthyAt"])
        self.assertIsNone(self.backend.summary_scheduler)
        self.assertEqual(self.backend.snapshot()["startup"]["summary"], status)
        self.backend.summary_runtime = lambda: {"should": "never be used for Pi"}
        self.assertIsNone(self.backend._summary_runtime())

    def test_pi_start_settles_an_omp_request_interrupted_during_send(self):
        from test_summary_adapter import request_fixture
        from workbench.tasks.repository import TaskRepository

        request, _ = request_fixture(self.layout.root / "fixture", ["previous raw"])
        with TaskRepository(self.layout.tasks) as journal:
            journal.reserve_summary_request(request)
            journal.record_summary_state(request["requestId"], "sending")
        self.layout.tasks.chmod(0o600)
        self.backend._open()
        with TaskRepository(self.layout.tasks) as journal:
            self.assertEqual(journal.get_summary_request(request["requestId"])["state"], "unknown")
        self.assertIsNone(self.backend.summary_scheduler)

    def test_pi_start_keeps_prior_summary_receipt_time_and_content_readable(self):
        from test_summary_adapter import request_fixture
        from workbench.backend.summary_writer import store_summary
        from workbench.storage.important_log import ImportantLogCatalog, ImportantLogReader
        from workbench.tasks.repository import TaskRepository

        request, _ = request_fixture(self.layout.root / "fixture", ["previous raw"])
        ImportantLogCatalog(self.layout.important_logs, create=True)
        with TaskRepository(self.layout.tasks) as journal:
            journal.reserve_summary_request(request)
            journal.record_summary_state(request["requestId"], "sending")
        self.layout.tasks.chmod(0o600)
        result = {"schemaVersion": 1, "requestId": request["requestId"], "inputKey": request["inputKey"],
                  "skillDigest": request["skillDigest"], "sources": request["sources"],
                  "facts": ["preserved OMP summary"], "interpretations": [], "unknowns": [],
                  "usage": {"schemaVersion": 1, "inputTokens": None, "outputTokens": None, "costUsd": None}}
        stored = store_summary(self.layout.root, request["requestId"], result)
        self.assertTrue(stored["saved"], stored)
        with TaskRepository(self.layout.tasks) as journal:
            before = journal.get_summary_request(request["requestId"])["receipt"]
        self.backend._open()
        status = self.backend.snapshot()["important_logs"]["summary"]
        self.assertEqual(status["lastHealthy"], stored["entryId"])
        self.assertEqual(status["lastHealthyAt"], before["created_at"])
        page = ImportantLogReader(self.layout.important_logs).show(request["subject"])
        self.assertTrue(page["complete"], page)
        self.assertIn("preserved OMP summary", str(page["entries"]))
