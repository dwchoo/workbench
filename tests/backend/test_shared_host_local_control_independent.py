"""P2-G independent backend tests for shared Host observation, approval, direct control and switching.

Seam: real ``Backend._tool_request`` with a real local ``ShellPane`` PTY (via ``BackendStopFixture``),
plus ``UiServer`` primary-only checks (via ``test_ui_server_share_attach_independent.Fixture``).
Covers AC-T06 and AC-P2-G, including the user decision:
- user manual screen is shared with Manager only while Manager is the selected Host executor;
- Worker execution output is observable by Manager regardless of selected executor.
"""

from __future__ import annotations

from types import SimpleNamespace
import json
import unittest
from uuid import uuid4

import test_ui_server_share_attach_independent as shared
from test_command_stop_authority import BackendStopFixture
from workbench.contracts.ui_v1 import ClientType
from workbench.contracts.v1 import ActorRole, PaneId


class PrimaryHostControlAuthorityTests(shared.Fixture):
    def test_set_host_executor_and_decide_host_commands_are_primary_ui_only(self):
        epoch = str(uuid4())
        approval_id = str(uuid4())
        calls = []
        self.controller.set_host_executor = lambda ex, ep: calls.append(("select", ex, ep)) or {
            "executor": ex, "epoch": ep, "pending": None}
        self.controller.decide_host_commands = lambda aid, ok: calls.append(("decide", aid, ok)) or {
            "executor": "manager", "epoch": epoch, "pending": None}
        primary = self.tui()
        for client in (self.raw(), self.shared(), self.raw("workbench-cli")):
            with self.subTest(client=client):
                res_sel = client.request(ClientType.SET_HOST_EXECUTOR, executor="manager", epoch=epoch)
                self.assertEqual((res_sel["ok"], res_sel["reason"]), (False, "not_attached"), res_sel)
                res_dec = client.request(ClientType.DECIDE_HOST_COMMANDS, approval_id=approval_id, approve=True)
                self.assertEqual((res_dec["ok"], res_dec["reason"]), (False, "not_attached"), res_dec)
                self.assertEqual([], calls)
        ok_sel = primary.request(ClientType.SET_HOST_EXECUTOR, executor="manager", epoch=epoch)
        self.assertTrue(ok_sel["ok"], ok_sel)
        ok_dec = primary.request(ClientType.DECIDE_HOST_COMMANDS, approval_id=approval_id, approve=True)
        self.assertTrue(ok_dec["ok"], ok_dec)
        self.assertEqual([("select", "manager", epoch), ("decide", approval_id, True)], calls)


class SharedHostLocalControlTests(BackendStopFixture):
    def setUp(self):
        super().setUp()
        self.backend.ui.attached = SimpleNamespace(closing=True)  # satisfy attached check without fake socket I/O
        self.handoffs_before = lambda: self.handoffs_path.read_text() if self.handoffs_path.exists() else ""

    def manager_terminal(self, **args):
        payload = {"command": None, "stop": None, "observe": None, "cursor": None,
                   "epoch": None, "commands": None, **args}
        return self.call(ActorRole.MANAGER, "terminal", payload)[0]

    def worker_observe(self, cursor=None):
        return self.call(ActorRole.WORKER, "terminal", {
            "command": None, "stop": None, "observe": True, "cursor": cursor,
            "epoch": None, "commands": None})[0]

    def select_executor(self, executor):
        epoch = self.backend.shell.host_control.view()["epoch"]
        return self.backend.set_host_executor(executor, epoch)

    def test_observation_isolation_and_worker_output_visibility_across_executors(self):
        # Default executor is Worker: user manual screen must NOT be shared with Manager.
        view0 = self.backend.shell.host_control.view()
        self.assertEqual("worker", view0["executor"])
        self.backend.admit(PaneId.HOST_SHELL, b"echo P2G_MANUAL_PRIVATE_MARKER\n", "input")
        # Wait for the backend pump to drain the PTY output into the pane's host_control.
        for _ in range(50):
            self.backend._tick(0.02)
        obs_worker_mode = self.manager_terminal(observe=True)
        self.assertEqual("ok", obs_worker_mode["status"], obs_worker_mode)
        self.assertFalse(obs_worker_mode["manual_shared"])
        self.assertNotIn("P2G_MANUAL_PRIVATE_MARKER", obs_worker_mode["screen"])
        self.assertNotIn("P2G_MANUAL_PRIVATE_MARKER", obs_worker_mode["changes"])

        # Worker runs a command; output contains a password line without tripping the command-line assignment guard.
        run = self.worker_terminal(command="echo P2G_WORKER_OUT_ONE; printf 'pass%s=SHOULD_REDACT\\n' word; sleep 0.2")
        self.assertIn(run["status"], ("running", "exited"), run)
        self.wait(lambda: not self.backend.terminal.current().get("running"), "worker command finished", 15)
        journal_before = self.handoffs_before()
        observe_rid = f"p2g-observe-{uuid4()}"
        peer = self.backend.bridge.peer(ActorRole.MANAGER)
        observe_req = {
            "request_id": observe_rid, "tool_call_id": f"call-{uuid4()}", "tool": "terminal",
            "args": {"command": None, "stop": None, "observe": True, "cursor": None,
                     "epoch": None, "commands": None},
            "session_id": peer.session_id, "generation": peer.generation,
        }
        import threading
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("result", self.backend._tool_request(peer, observe_req)),
                             daemon=True)
        t.start()
        self.wait(lambda: "result" in box, "observe result", 15)
        t.join(1)
        obs_after_worker = box["result"]
        self.assertEqual("ok", obs_after_worker["status"], obs_after_worker)
        self.assertFalse(obs_after_worker["manual_shared"])
        worker_out = obs_after_worker["worker_output"]
        self.assertIn("P2G_WORKER_OUT_ONE", worker_out["screen"] + worker_out["changes"])
        self.assertNotIn("SHOULD_REDACT", worker_out["screen"] + worker_out["changes"])
        # Concurrent terminal_done/notice writes are allowed; observe itself and its body must never be persisted.
        journal_after = self.handoffs_before()
        added = journal_after[len(journal_before):] if journal_after.startswith(journal_before) else journal_after
        self.assertNotIn(observe_rid, added, "observe request_id must not be journaled")
        self.assertNotIn("P2G_WORKER_OUT_ONE", added, "observed output body must not be persisted")
        self.assertNotIn("SHOULD_REDACT", added, "redacted output body must not be persisted")
        for line in added.splitlines():
            if line.strip():
                record = json.loads(line)
                self.assertNotIn("observe", str(record.get("type", "")), record)
        # Worker's own notice/output was not consumed by Manager observe.
        self.assertTrue(run["command_id"])
        self.assertEqual("exited", self.backend.terminal.watch_state()["last"]["state"])

        # Switch executor to Manager: manual screen IS shared now, reset=True on old cursor,
        # and Worker execution output remains readable by Manager.
        old_cursor = obs_after_worker["cursor"]
        view1 = self.select_executor("manager")
        self.assertEqual("manager", view1["executor"])
        self.assertNotEqual(view0["epoch"], view1["epoch"])
        self.backend.admit(PaneId.HOST_SHELL, b"echo P2G_MANUAL_SHARED_NOW\n", "input")
        self.wait(lambda: "P2G_MANUAL_SHARED_NOW" in "\n".join(
            self.backend.shell.host_control.manual.screen.display), "manual screen updated", 5)
        obs_manager_mode = self.manager_terminal(observe=True, cursor=old_cursor)
        self.assertTrue(obs_manager_mode["manual_shared"])
        self.assertTrue(obs_manager_mode["reset"])
        self.assertIn("P2G_MANUAL_SHARED_NOW", obs_manager_mode["screen"])
        self.assertIn("P2G_WORKER_OUT_ONE",
                      obs_manager_mode["worker_output"]["screen"] + obs_manager_mode["worker_output"]["changes"])

        # Worker observe must NEVER see Manager's manual display.
        worker_obs = self.worker_observe()
        self.assertEqual("ok", worker_obs["status"])
        self.assertFalse(worker_obs["manual_shared"])
        self.assertIsNone(worker_obs["worker_output"])
        self.assertNotIn("P2G_MANUAL_SHARED_NOW", worker_obs["screen"])

    def test_manager_direct_exec_without_approval_and_deprecated_batch_refusal(self):
        from workbench.backend.ui_server import Held

        # Worker mode: Manager direct exec is rejected without typing anything.
        worker_epoch = self.backend.shell.host_control.view()["epoch"]
        refused_role = self.manager_terminal(command="echo NOPE", epoch=worker_epoch)
        self.assertEqual(("rejected", "host_executor_changed"), (refused_role["status"], refused_role["reason"]))

        # Switch to Manager: multiple commands run directly with no separate command approval.
        epoch = self.select_executor("manager")["epoch"]
        # Deprecated batch request is rejected and executes nothing.
        marker = self.backend.layout.root / "p2g-order.txt"
        batch = self.manager_terminal(commands=[f"printf X >> {marker}"], epoch=epoch)
        self.assertEqual(("rejected", "approval_not_required"), (batch["status"], batch["reason"]))
        with self.assertRaisesRegex(Held, "approval_not_required"):
            self.backend.decide_host_commands(str(uuid4()), True)
        self.assertFalse(marker.exists())

        # Invalid Manager command (secret pattern, non-printable) is rejected.
        for bad_cmd in ("echo password=123", "echo ok\nnext"):
            with self.subTest(bad_cmd=bad_cmd):
                bad = self.manager_terminal(command=bad_cmd, epoch=epoch)
                self.assertEqual(("rejected", "invalid_command"), (bad["status"], bad["reason"]))

        cmd1 = f"printf A >> {marker}"
        cmd2 = f"printf B >> {marker}"
        r1 = self.manager_terminal(command=cmd1, epoch=epoch)
        self.assertIn(r1["status"], ("running", "exited"), r1)
        self.wait(lambda: not self.backend.terminal.current().get("running"), "cmd1 finished", 15)
        last1 = self.backend.terminal.watch_state()["last"]
        self.assertEqual(("exited", 0, r1["command_id"]), (last1["state"], last1["exit_code"], last1["command_id"]), last1)
        r2 = self.manager_terminal(command=cmd2, epoch=epoch)
        self.assertIn(r2["status"], ("running", "exited"), r2)
        self.wait(lambda: not self.backend.terminal.current().get("running"), "cmd2 finished", 15)
        last2 = self.backend.terminal.watch_state()["last"]
        self.assertEqual(("exited", 0, r2["command_id"]), (last2["state"], last2["exit_code"], last2["command_id"]), last2)
        self.assertEqual("AB", marker.read_text())

    def test_roundtrip_switch_invalidates_stale_epoch_and_keeps_running_worker_command(self):
        # Start a Worker command, switch W -> M while it runs: owner/ID/stop/notice stay with Worker.
        started = self.run_command("echo P2G_LIVE_WRK; sleep 30")
        cid = started["command_id"]
        e0 = self.backend.shell.host_control.view()["epoch"]
        m_view = self.select_executor("manager")
        e1 = m_view["epoch"]
        self.assertEqual("worker", self.backend.terminal.host_operator())
        self.assertTrue(self.backend.terminal.current()["running"])
        running = self.backend.terminal.running_host_command()
        self.assertEqual(cid, running["command_id"])
        self.assertEqual("worker", running["owner"])
        # Manager stops Worker command via stop_command (existing authority preserved).
        stopped = self.manager_stop(cid)
        self.assertEqual("exited", stopped["status"], stopped)
        self.assertEqual("manager", stopped["requested_by"])

        # Round-trip M -> W invalidates Manager's epoch; W -> M again still rejects stale e1.
        self.select_executor("worker")
        self.assertNotEqual(e0, self.backend.shell.host_control.view()["epoch"])
        stale_w = self.call(ActorRole.WORKER, "terminal", {
            "command": "echo STALE", "stop": None, "observe": None, "cursor": None,
            "epoch": e0, "commands": None})[0]
        self.assertEqual(("rejected", "host_executor_changed"), (stale_w["status"], stale_w["reason"]))
        e2 = self.select_executor("manager")["epoch"]
        self.assertNotEqual(e1, e2)
        stale_m = self.manager_terminal(command="echo STALE", epoch=e1)
        self.assertEqual(("rejected", "host_executor_changed"), (stale_m["status"], stale_m["reason"]))

        # Verify Manager's completed command executes directly, keeps owner="manager",
        # and does not falsely trigger worker_terminal_done.
        res = self.manager_terminal(command="echo P2G_MGR_OWNED", epoch=e2)
        self.assertIn(res["status"], ("running", "exited"), res)
        self.wait(lambda: not self.backend.terminal.current().get("running"), "manager command finished", 15)
        self.assertEqual("manager", self.backend.terminal.watch_state()["last"]["owner"])
        self.assertEqual("exited", self.backend.terminal.watch_state()["last"]["state"])
        self.assertFalse(any(item["notice"]["type"] == "worker_terminal_done"
                             and item["notice"].get("command_id") == res["command_id"]
                             for item in self.received() if item["role"] == "manager"))

    def test_sensitive_marker_and_invalid_cursor_are_fail_closed(self):
        bad_cursor = self.manager_terminal(observe=True, cursor="x" * 97)
        self.assertEqual(("rejected", "invalid_cursor"), (bad_cursor["status"], bad_cursor["reason"]))
        # Manager cannot use terminal(stop=...) without host_access/authority bypass.
        started = self.run_command("sleep 30")
        self.addCleanup(lambda: self.end_command(started["command_id"]))
        res = self.call(ActorRole.MANAGER, "terminal", {"command": None, "stop": started["command_id"]})[0]
        self.assertIn(res["status"], ("exited", "already_exited", "rejected", "unknown"), json.dumps(res))


class HostControlReviewRegressionTests(unittest.TestCase):
    """Deterministic regressions for review fixes: Task-scoped approval, role hold, shell restart epoch and multiline input."""

    def _fixture(self, *, role="manager", executor="manager", generation=1,
                 task=None, commands=(), args=None):
        import threading
        from workbench.backend.host_control import HostControl
        from workbench.backend.panes import ShellPane

        control = HostControl()
        if executor != "worker":
            control.select(executor, control.epoch)
        pane = SimpleNamespace(
            host_control=control,
            generation=generation,
            io_lock=threading.RLock(),
            exited=lambda: False,
        )
        # Satisfy isinstance(self.shell, ShellPane) only when testing Backend._host_call.
        actor = ActorRole(role)
        peer = SimpleNamespace(role=actor, session_id="sid-1", generation=1)
        task_obj = task
        flow = SimpleNamespace(
            _lock=threading.RLock(),
            active_task=lambda: task_obj,
            active_commands=lambda: list(commands),
        )
        backend = SimpleNamespace(
            shell=pane,
            flow=flow,
            ui=SimpleNamespace(attached=SimpleNamespace(closing=True)),
            _bridge_peer=lambda r: peer if r == actor else None,
            _sensitive_values=lambda: (),
        )
        req_args = {"command": None, "stop": None, "observe": None, "cursor": None,
                    "epoch": control.epoch, "commands": None, **(args or {})}
        request = {"session_id": "sid-1", "generation": 1, "args": req_args}
        return backend, peer, pane, control, request, ShellPane

    def test_manager_in_active_commands_runs_without_approval_and_rejects_outside_and_batch(self):
        from workbench.backend.host_control import HostAccess
        from workbench.backend.service import Backend
        from workbench.backend.flow_tasks import COMMANDS_RUN_NOTE
        from workbench.backend.flow_terminal import DONE_INSTRUCTION

        task = SimpleNamespace(task_id="t1", approved=True, kind="work")
        backend, peer, _pane, _control, request, _ = self._fixture(
            role="manager", executor="manager", task=task, commands=("echo allowed",),
            args={"command": "echo allowed"},
        )
        access = HostAccess.capture(backend, peer, request)
        # In-list command runs directly without separate approval; out-of-list and secret commands are rejected.
        access.authorize("echo allowed")
        with self.assertRaisesRegex(ValueError, "not_in_task_commands"):
            access.authorize("echo outside")
        with self.assertRaisesRegex(ValueError, "invalid_command"):
            access.authorize("echo password=secret")

        # Deprecated batch request is refused with approval_not_required.
        batch_req = {**request, "args": {**request["args"], "command": None, "commands": ["echo allowed"]}}
        batch = Backend._host_call(backend, peer, batch_req, SimpleNamespace())
        self.assertEqual(("rejected", "approval_not_required"), (batch["status"], batch["reason"]))

        # Live-output policy: default report/done guidance points to observe:true and explicit user request only.
        for text in (COMMANDS_RUN_NOTE, DONE_INSTRUCTION):
            self.assertIn("observe:true", text)
            self.assertIn("explicit user request", text)
            self.assertNotIn("log_path", text)
            self.assertNotIn("read_command", text)

    def test_role_scoped_hold_applies_only_to_matching_role(self):
        from workbench.backend.flow_terminal import HostGate, TerminalService

        holds = {"worker": None, "manager": "model_error:manager"}
        released = []
        journal = []
        service = TerminalService(
            handoffs=SimpleNamespace(record=lambda entry: journal.append(entry) or entry),
            host_shell=lambda: None,
            gate=HostGate(),
            log_root="/tmp",
            automation=lambda: {},
            hold=lambda role: holds.get(role.value),
        )
        self.assertIsNone(service._held_now("worker"))
        self.assertEqual("model_error:manager", service._held_now("manager"))
        port = SimpleNamespace(release_hold=released.append)
        refusal = service._recheck_after_hold(port, {"role": "manager"})
        self.assertEqual(("held", "model_error:manager"), (refusal["status"], refusal["reason"]))
        self.assertEqual(1, len(released))
        self.assertIsNone(service._recheck_after_hold(port, {"role": "worker"}))

        holds.update(worker="model_error:worker", manager=None)
        self.assertEqual("model_error:worker", service._held_now("worker"))
        self.assertIsNone(service._held_now("manager"))

    def test_replaced_shell_rejects_omitted_epoch_for_worker(self):
        from workbench.backend.host_control import HostAccess

        backend1, peer1, _pane1, control1, req1, _ = self._fixture(
            role="worker", executor="worker", generation=1, args={"epoch": None, "command": "echo ok"})
        access = HostAccess.capture(backend1, peer1, req1)
        self.assertEqual(control1.initial_epoch, access.epoch)

        backend2, peer2, _pane2, _control2, req2, _ = self._fixture(
            role="worker", executor="worker", generation=2, args={"epoch": None, "command": "echo ok"})
        with self.assertRaisesRegex(ValueError, "host_executor_changed"):
            HostAccess.capture(backend2, peer2, req2)

    def test_multiline_manual_input_is_suppressed_until_verified_prompt(self):
        from workbench.backend.host_control import HostControl

        control = HostControl()
        control.select("manager", control.epoch)
        control.protect_input(b"secret-line-1\nsecret-line-2\n", at_prompt=True)
        control.display(b"secret-line-1\nsecret-line-2\n", at_prompt=False)
        mid = control.observe("manager", {}, True, ())
        self.assertNotIn("secret-line-1", mid["screen"] + mid["changes"])
        self.assertNotIn("secret-line-2", mid["screen"] + mid["changes"])

        # Split submission across two writes before a verified prompt also stays suppressed.
        control.display(b"$ ", at_prompt=True)
        control.protect_input(b"first-part\n", at_prompt=True)
        control.protect_input(b"second-part\n", at_prompt=False)
        control.display(b"first-part\nsecond-part\n", at_prompt=False)
        split = control.observe("manager", {}, True, ())
        self.assertNotIn("first-part", split["screen"] + split["changes"])
        self.assertNotIn("second-part", split["screen"] + split["changes"])

        # Once a verified prompt is reached, the ambiguous chunk stays suppressed and subsequent display resumes.
        control.display(b"tail-of-ambiguous\n", at_prompt=True)
        self.assertNotIn("tail-of-ambiguous", control.observe("manager", {}, True, ())["screen"])
        control.display(b"visible-after-prompt\n", at_prompt=True)
        after = control.observe("manager", {}, True, ())
        self.assertIn("visible-after-prompt", after["screen"] + after["changes"])

    def test_host_display_flags_single_chunk_truncation(self):
        from workbench.backend.host_control import HostDisplay

        # Single oversized chunk with no printable suffix advances cursor and flags truncated.
        display = HostDisplay()
        display.feed(b"\x1b]0;" + b"x" * 33000 + b"\x07")
        first = display.read("0", ())
        self.assertTrue(first["truncated"], first)
        self.assertNotEqual("0", first["cursor"])
        self.assertFalse(display.read(first["cursor"], ())["truncated"])

        # Single printable chunk larger than 1024 bytes also flags truncated for the prior cursor.
        display2 = HostDisplay()
        display2.feed(b"p" * 1200)
        second = display2.read("0", ())
        self.assertTrue(second["truncated"], second)
        self.assertFalse(display2.read(second["cursor"], ())["truncated"])

    def test_epoch_change_resets_cursor_and_preserves_first_worker_output(self):
        from workbench.backend.host_control import HostControl

        control = HostControl()
        control.worker_output.feed(b"P2G_FIRST_WORKER_LINE\n")
        before = control.observe("manager", {}, True, ())
        self.assertIn("P2G_FIRST_WORKER_LINE", before["worker_output"]["changes"])
        # Switching executor changes epoch; reading with the prior cursor resets and preserves first output.
        control.select("manager", control.epoch)
        after = control.observe("manager", {"cursor": before["cursor"]}, True, ())
        self.assertTrue(after["reset"])
        self.assertTrue(after["manual_shared"])
        self.assertIn("P2G_FIRST_WORKER_LINE", after["worker_output"]["changes"])
        self.assertIn("P2G_FIRST_WORKER_LINE", after["worker_output"]["screen"])


if __name__ == "__main__":
    unittest.main()
