"""Pi-only setup and read-only diagnostics through public CLI commands."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workbench.backend import cli


class PiSetupTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory(prefix="wb-pi-cli-")
        self.addCleanup(storage.cleanup)
        self.root = Path(storage.name)
        self.pi = self.root / "fixture-pi"
        self.pi.write_text("#!/bin/sh\necho 1.12.0\n")
        self.pi.chmod(0o700)
        self.env = {"HOME": str(self.root), "PATH": "/usr/bin:/bin",
                    "WORKBENCH_HUB_AUTOSTART": "0", "WORKBENCH_OMP": "/missing/omp"}

    def call(self, *args):
        output = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output):
            status = cli.main(list(args), autostart=False)
        return status, json.loads(output.getvalue())

    def test_omp_manager_still_checks_pi_worker_and_rejects_writable_login(self):
        auth = self.root / ".pi/agent/auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text("{}")
        auth.chmod(0o666)
        _, report = self.call("doctor", "--manager-engine", "omp", "--pi", str(self.pi),
                              "--data-dir", str(self.root / "project-state"), "--json")
        statuses = {item["id"]: item["status"] for item in report["checks"]}
        self.assertIn("omp", statuses)
        self.assertEqual(statuses.get("pi"), "ok")
        self.assertEqual(statuses.get("auth.pi"), "error")

    def test_setup_pi_uses_existing_pi_with_omp_absent(self):
        status, report = self.call("setup", "--manager-engine", "pi", "--pi", str(self.pi), "--json")
        self.assertEqual(status, 0)
        self.assertEqual((report["engine"], report["version"], report["path"]), ("pi", "1.12.0", str(self.pi)))
        self.assertFalse((self.root / ".local/bin").exists())


    def test_doctor_pi_reports_pi_login_metadata_without_resolving_omp(self):
        auth = self.root / ".pi/agent/auth.json"
        auth.parent.mkdir(mode=0o700, parents=True)
        auth.write_text("{}")
        auth.chmod(0o600)
        with patch("workbench.backend.doctor.resolve_runtime_selection",
                   side_effect=AssertionError("OMP selection consulted")):
            _, report = self.call("doctor", "--manager-engine", "pi", "--pi", str(self.pi),
                                  "--data-dir", str(self.root / "project-state"), "--json")
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual(checks["pi"]["status"], "ok")
        self.assertEqual(checks["auth.pi"]["status"], "ok")
        self.assertNotIn("omp", checks)
        self.assertEqual(auth.read_text(), "{}")


    def test_start_pi_missing_binary_fails_before_any_backend_or_choice_is_created(self):
        from contextlib import redirect_stderr
        output, errors = io.StringIO(), io.StringIO()
        data = self.root / "state"
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output), redirect_stderr(errors):
            status = cli.main(["start", "--manager-engine", "pi", "--pi", str(self.root / "missing-pi"),
                               "--no-attach", "--data-dir", str(data)], autostart=False)
        self.assertEqual(status, 2)
        self.assertIn("Pi", errors.getvalue())
        self.assertFalse(data.exists())


    def test_start_summary_displays_pi_hold_previous_time_and_raw_limits(self):
        output = io.StringIO()
        cli._print_important_warning({"important_logs": {
            "countState": "known", "databaseCount": 1,
            "summary": {"state": "disabled", "reason": "pi_summary_unverified",
                        "lastHealthyAt": "2026-12-29T09:00:00Z",
                        "rawLimits": {"project_limit_bytes": 300, "run_limit_bytes": 200,
                                      "terminal_limit_bytes": 100}}}}, output)
        text = output.getvalue()
        for expected in ("pi_summary_unverified", "2026-12-29T09:00:00Z", "300", "200", "100"):
            self.assertIn(expected, text)


    def test_doctor_live_pi_summary_discloses_hold_and_existing_data(self):
        from types import SimpleNamespace
        from workbench.backend import doctor
        from workbench.backend.paths import DataLayout
        layout = DataLayout(self.root)
        identity = SimpleNamespace(state="running", layout=layout, record={"processes": {"backend": {"pid": 123}}})
        snapshot = {"backend": {"pid": 123, "data_dir": str(self.root)},
                    "important_logs": {"summary": {
                        "state": "disabled", "reason": "pi_summary_unverified",
                        "lastHealthyAt": "2026-12-29T09:00:00Z",
                        "rawLimits": {"project_limit_bytes": 300, "run_limit_bytes": 200,
                                      "terminal_limit_bytes": 100}}}}
        checks = {}
        with patch.object(doctor, "inspect_backend", return_value=identity), patch.object(doctor, "UiClient") as client:
            client.return_value.__enter__.return_value.snapshot.return_value = snapshot
            doctor.backend(layout, lambda key, *value: checks.update({key: value}))
        result = checks["summary.pi"]
        self.assertEqual(result[0], "warning")
        for expected in ("pi_summary_unverified", "2026-12-29T09:00:00Z", "300", "200", "100"):
            self.assertIn(expected, " ".join(result[1:]))
