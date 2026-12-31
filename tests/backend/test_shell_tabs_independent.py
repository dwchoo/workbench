"""Independent q0 tests for multi-tab local ShellTabs and per-tab formal work Tasks.

Seam: real ``BackendStopFixture`` (real local ShellPane PTY, fake OMP peers),
exercising ``backend.shell_tab(...)``, ``backend.shell_tabs.views()`` and
``Backend._tool_request`` (``terminal``, ``to_worker``, ``to_manager``).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID, uuid4

import test_cd70_restart_worker as rw
from test_command_stop_authority import BackendStopFixture
from workbench.contracts.v1 import ActorRole

_DELIVER_SNIPPET = """        elif kind == "deliver":
            envelope = frame["envelope"]
            envelope = json.loads(envelope) if isinstance(envelope, str) else envelope
            send({{"kind": "api_ack", "requestId": frame["requestId"], "status": "api_accepted"}})
            send({{"kind": "omp_event", "name": "delivery_omp_processed", "sessionId": session,
                  "generation": generation, "messageId": envelope.get("messageId"),
                  "deliveryAttemptId": envelope.get("deliveryAttemptId"), "taskId": envelope.get("taskId"),
                  "revisionId": envelope.get("revisionId"), "runId": envelope.get("runId"),
                  "providerRequestMatched": True, "providerResponseObserved": True, "agentEndObserved": True}})
"""
_FAKE_OMP_WITH_DELIVER = rw.FAKE_OMP.replace(
    '        if frame.get("kind") == "probe":',
    '        kind = frame.get("kind")\n        if kind == "probe":',
).replace(
    'threading.Thread(target=serve, daemon=True).start()',
    _DELIVER_SNIPPET + 'threading.Thread(target=serve, daemon=True).start()',
)


def _empty_terminal(**overrides):
    return {
        "command": None, "stop": None, "observe": None, "cursor": None,
        "epoch": None, "commands": None, **overrides,
    }


class ShellTabsBackendTests(BackendStopFixture):
    def setUp(self):
        patcher = mock.patch.object(rw, "FAKE_OMP", _FAKE_OMP_WITH_DELIVER)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.backend.ui.attached = SimpleNamespace(closing=True)

    def _tabs(self) -> dict[str, dict]:
        return {entry["shell_id"]: entry for entry in self.backend.shell_tabs.views()}

    def _observe(self, role: ActorRole, shell_id: str | None = None) -> dict:
        args = _empty_terminal(observe=True)
        if shell_id is not None:
            args["shell_id"] = shell_id
        return self.call(role, "terminal", args)[0]

    def _new_local_tab(self) -> dict:
        created = self.backend.shell_tab({"op": "new_local"})
        shell_id = created["shell_id"]
        self.assertNotEqual("main", shell_id)
        UUID(shell_id)  # must be a canonical UUID
        self.addCleanup(self._close_quietly, shell_id)
        return self._tabs()[shell_id]

    def _close_quietly(self, shell_id: str) -> None:
        tabs = self._tabs()
        if shell_id in tabs and tabs[shell_id].get("state") != "closed":
            try:
                self.backend.shell_tab({
                    "op": "close", "shell_id": shell_id, "generation": tabs[shell_id]["generation"],
                })
            except Exception:
                pass

    def _set_executor(self, shell_id: str, executor: str) -> dict:
        tab = self._tabs()[shell_id]
        self.backend.shell_tab({
            "op": "executor", "shell_id": shell_id, "generation": tab["generation"],
            "executor": executor, "epoch": tab["epoch"],
        })
        return self._tabs()[shell_id]

    def _run_to_exit(self, role: ActorRole, shell_id: str, command: str, *, epoch: str | None = None,
                     task_id: str | None = None) -> dict:
        args = _empty_terminal(command=command, shell_id=shell_id, epoch=epoch)
        if task_id is not None:
            args["task_id"] = task_id
        res = self.call(role, "terminal", args)[0]
        self.assertIn(res["status"], ("running", "exited"), res)
        return res

    def test_new_local_tab_preserves_main_and_rejects_omitted_or_invalid_target(self):
        main_before = self._tabs()["main"]
        tab2 = self._new_local_tab()
        tabs = self._tabs()
        self.assertEqual({"main", tab2["shell_id"]}, set(tabs))
        self.assertEqual("local", tabs["main"]["kind"])
        self.assertEqual("local", tab2["kind"])
        self.assertEqual(main_before["generation"], tabs["main"]["generation"])
        self.assertEqual("worker", tabs["main"]["executor"])
        self.assertEqual("worker", tab2["executor"])

        # observe:true exposes top-level shell_tabs containing main and tab2.
        obs = self._observe(ActorRole.MANAGER)
        self.assertEqual("ok", obs["status"], obs)
        self.assertIn("shell_tabs", obs)
        self.assertEqual({"main", tab2["shell_id"]}, {t["shell_id"] for t in obs["shell_tabs"]})

        # With multiple tabs, executing without shell_id must be rejected.
        omitted = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo SHOULD_NOT_RUN", epoch=tabs["main"]["epoch"]))[0]
        self.assertEqual("rejected", omitted["status"], omitted)

        # Unknown shell_id and stale epoch must be rejected.
        unknown = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo SHOULD_NOT_RUN", shell_id=str(uuid4()), epoch=tabs["main"]["epoch"]))[0]
        self.assertEqual("rejected", unknown["status"], unknown)

        stale_epoch = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo SHOULD_NOT_RUN", shell_id=tab2["shell_id"], epoch=str(uuid4())))[0]
        self.assertEqual("rejected", stale_epoch["status"], stale_epoch)

        # Closing tab2 preserves main.
        self.backend.shell_tab({
            "op": "close", "shell_id": tab2["shell_id"], "generation": tab2["generation"],
        })
        self.assertEqual("main", self._tabs()["main"]["shell_id"])
        self.assertNotEqual("closed", self._tabs()["main"]["state"])

    def test_parallel_local_tabs_isolate_execution_observation_and_executor_switch(self):
        tab2 = self._new_local_tab()
        tab2_id = tab2["shell_id"]

        # Switch only tab2 to Manager; main stays Worker.
        tab2_mgr = self._set_executor(tab2_id, "manager")
        old_mgr_epoch = tab2_mgr["epoch"]
        self.assertEqual("worker", self._tabs()["main"]["executor"])
        self.assertEqual("manager", tab2_mgr["executor"])

        main_marker = Path(self.backend.layout.root) / "main_tab_marker"
        tab2_marker = Path(self.backend.layout.root) / "tab2_marker"
        r_main = self._run_to_exit(ActorRole.WORKER, "main", f"printf MAIN > {main_marker}; echo MAIN_ONLY_OUT",
                                   epoch=self._tabs()["main"]["epoch"])
        r_tab2 = self._run_to_exit(ActorRole.MANAGER, tab2_id, f"printf TAB2 > {tab2_marker}; echo TAB2_ONLY_OUT",
                                   epoch=tab2_mgr["epoch"])
        self.wait(lambda: main_marker.exists() and tab2_marker.exists(), "both tab markers created", 15)
        self.assertEqual("MAIN", main_marker.read_text())
        self.assertEqual("TAB2", tab2_marker.read_text())
        self.assertNotEqual(r_main["command_id"], r_tab2["command_id"])

        # Switch tab2 back to Worker: stale Manager epoch is rejected; main stays operational.
        tab2_wrk = self._set_executor(tab2_id, "worker")
        self.assertNotEqual(old_mgr_epoch, tab2_wrk["epoch"])
        stale = self.call(ActorRole.MANAGER, "terminal", _empty_terminal(
            command="echo STALE", shell_id=tab2_id, epoch=old_mgr_epoch))[0]
        self.assertEqual("rejected", stale["status"], stale)

    def test_two_work_tasks_on_distinct_tabs_run_concurrently_report_out_of_order_and_reject_cross_tab(self):
        tab2 = self._new_local_tab()
        tab2_id = tab2["shell_id"]

        res_a = self.call(ActorRole.MANAGER, "to_worker", {
            "kind": "work", "shell_id": "main", "message": "task A on main",
            "spec": {"goal": "goal A", "paths": []},
        })[0]
        self.assertEqual("dispatched", res_a["status"], res_a)
        task_a = res_a["task_id"]

        res_b = self.call(ActorRole.MANAGER, "to_worker", {
            "kind": "work", "shell_id": tab2_id, "message": "task B on tab2",
            "spec": {"goal": "goal B", "paths": []},
        })[0]
        self.assertEqual("dispatched", res_b["status"], res_b)
        task_b = res_b["task_id"]
        self.assertNotEqual(task_a, task_b)

        # Wait for both formal Tasks to be registered and visible per tab.
        self.wait(lambda: task_a in self.backend.flow.tasks and task_b in self.backend.flow.tasks,
                  "both tasks created", 10)
        tabs = self._tabs()
        self.assertEqual(task_a, tabs["main"].get("task_id"))
        self.assertEqual(task_b, tabs[tab2_id].get("task_id"))

        # Missing task_id or cross-tab task_id must be rejected.
        missing_tid = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo NO", shell_id="main", epoch=tabs["main"]["epoch"]))[0]
        self.assertEqual("rejected", missing_tid["status"], missing_tid)

        cross_ab = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo NO", shell_id="main", task_id=task_b, epoch=tabs["main"]["epoch"]))[0]
        self.assertEqual("rejected", cross_ab["status"], cross_ab)

        cross_ba = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo NO", shell_id=tab2_id, task_id=task_a, epoch=tabs[tab2_id]["epoch"]))[0]
        self.assertEqual("rejected", cross_ba["status"], cross_ba)

        # Run distinct commands concurrently on their respective assigned tabs.
        marker_a = Path(self.backend.layout.root) / "task_a_marker"
        marker_b = Path(self.backend.layout.root) / "task_b_marker"
        self._run_to_exit(ActorRole.WORKER, "main", f"printf A > {marker_a}",
                          epoch=tabs["main"]["epoch"], task_id=task_a)
        self._run_to_exit(ActorRole.WORKER, tab2_id, f"printf B > {marker_b}",
                          epoch=tabs[tab2_id]["epoch"], task_id=task_b)
        self.wait(lambda: marker_a.exists() and marker_b.exists(), "both task markers created", 15)

        # Report task B done FIRST (out of order); task A must remain active on main.
        rep_b = self.call(ActorRole.WORKER, "to_manager", {
            "kind": "done", "task_id": task_b, "message": "task B complete",
        })[0]
        self.assertEqual("queued", rep_b["status"], rep_b)
        self.wait(lambda: self.backend.flow.tasks[task_b].status == "closed", "task B closed", 10)
        self.assertNotEqual("closed", self.backend.flow.tasks[task_a].status)

        # Stale/duplicate report for closed task B must be rejected without closing task A.
        stale_b = self.call(ActorRole.WORKER, "to_manager", {
            "kind": "done", "task_id": task_b, "message": "stale repeat",
        })[0]
        self.assertEqual("rejected", stale_b["status"], stale_b)
        self.assertNotEqual("closed", self.backend.flow.tasks[task_a].status)

        # Report task A done second.
        rep_a = self.call(ActorRole.WORKER, "to_manager", {
            "kind": "done", "task_id": task_a, "message": "task A complete",
        })[0]
        self.assertEqual("queued", rep_a["status"], rep_a)
        self.wait(lambda: self.backend.flow.tasks[task_a].status == "closed", "task A closed", 10)

        # Closing tab2 prevents new task dispatch to the closed tab.
        self.backend.shell_tab({
            "op": "close", "shell_id": tab2_id, "generation": tabs[tab2_id]["generation"],
        })
        closed_dispatch = self.call(ActorRole.MANAGER, "to_worker", {
            "kind": "work", "shell_id": tab2_id, "message": "late task",
            "spec": {"goal": "late", "paths": []},
        })[0]
        self.assertEqual("rejected", closed_dispatch["status"], closed_dispatch)

    def test_main_tab_inline_ssh_reports_remote_executes_and_rejects_old_epoch_after_exit(self):
        from workbench.terminal.shell_persistent.adapter import PersistentShell

        class _FakeInlineSsh:
            def __init__(self):
                self.session_id = "inline-sess-1"
                self.destination = "dgx-spark"
                self.state = "ready"
                self.command_id = None
                self.exit_code = None
                self.submitted = []

            def poll(self):
                return None

            def submit(self, command_id, command):
                self.command_id = command_id
                self.exit_code = None
                self.state = "running"
                self.submitted.append((command_id, command))

        fake = _FakeInlineSsh()
        shell = self.backend.shell.shell
        with (
            mock.patch.object(PersistentShell, "_poll_inline_ssh", lambda _self: None),
            mock.patch.object(PersistentShell, "inline_ssh", new_callable=mock.PropertyMock, return_value=fake),
        ):
            with self.backend.shell.io_lock:
                self.assertTrue(self.backend.shell.refresh_inline())
            obs = self._observe(ActorRole.WORKER, "main")
            self.assertEqual("ok", obs["status"], obs)
            self.assertTrue(obs["is_remote"])
            self.assertTrue(obs["inline_ssh"])
            self.assertEqual("dgx-spark", obs["ssh_destination"])
            ssh_epoch = obs["epoch"]

            main_view = self._tabs()["main"]
            self.assertTrue(main_view["is_remote"])
            self.assertEqual("dgx-spark", main_view["ssh_destination"])

            run = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
                command="echo INLINE_OK", shell_id="main", epoch=ssh_epoch))[0]
            self.assertEqual("running", run["status"], run)
            self.assertEqual(1, len(fake.submitted))
            self.assertEqual((run["command_id"], "echo INLINE_OK"), fake.submitted[0])

            # Finish remote command and exit inline SSH; old inline epoch must be rejected.
            fake.state = "ready"
            fake.exit_code = 0
            with self.backend.shell.io_lock:
                self.backend.shell._take_display()
            fake.state = "closed"
            with self.backend.shell.io_lock:
                self.backend.shell.refresh_inline()
            self.assertNotEqual(ssh_epoch, self._tabs()["main"]["epoch"])
            stale = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
                command="echo AFTER_EXIT", shell_id="main", epoch=ssh_epoch))[0]
            self.assertEqual("rejected", stale["status"], stale)
            self.assertEqual(1, len(fake.submitted))
        shell_after = shell  # keep lint clean; mock exits restoring real property
        del shell_after


class CommandWatchRegressionTests(unittest.TestCase):
    def test_short_error_normal_increment_masking_and_dedup_hold(self):
        from workbench.backend.shell_tabs import CommandWatch

        w = CommandWatch()
        w.feed(b"step 1 ok\n")
        first = w.snapshot(())
        self.assertIn("step 1 ok", first["text"])
        self.assertIsNone(first["signal"])
        self.assertEqual(0, first["count"])

        # Short error triggers immediate event_due; repeated error within 60s coalesces into count.
        w.feed(b"ERROR: boom\n")
        self.assertTrue(w.event_due)
        self.assertEqual("error", w.signal)
        w.feed(b"ERROR: boom again\n")
        self.assertGreaterEqual(w.repeated, 1)
        err = w.snapshot(())
        self.assertEqual("error", err["signal"])
        self.assertIn("ERROR: boom", err["text"])
        self.assertGreaterEqual(err["count"], 1)
        self.assertFalse(w.event_due)

        # Sensitive line is redacted in snapshot output.
        w.feed(b"password=VERYSECRET\n")
        masked = w.snapshot(())
        self.assertNotIn("VERYSECRET", masked["text"])


if __name__ == "__main__":
    unittest.main()
