"""Independent QA tests for the 4 user-approved shell note fixes (backend seam).

Seam: real ``BackendStopFixture`` (real local ``ShellPane`` PTY, fake OMP peers),
exercising ``backend.shell_tab(...)``, ``backend.shell_tabs.views()``,
``backend._tool_request(...)``, ``backend.kill_pane(...)`` and ``backend.restart_pane(...)``.

Covers gaps not already verified by ``test_shell_executor_all.py`` and
``test_shell_tabs_independent.py``:
1. Batch ``executor_all`` with hidden extra tabs: new local/SSH inheritance, running Worker
   command owner preservation on an extra tab across W->M->W, sensitive output redaction
   on a hidden tab and SSH manual/login isolation.
2. Backend ``rename`` on main and extra tabs (trim, no epoch rotation, validation, untrusted
   ``title_policy`` in ``observe:true``).
3. Extra-tab ``close`` refusal while local command / inline SSH job / SSH tab is active.
4. Observation of default Host (``main``) force-kill and restart handling of ``executor``,
   ``epoch``, ``tab_title`` and ``default_executor`` inheritance.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from test_command_stop_authority import BackendStopFixture
from workbench.backend.shell_tabs import RemotePane
from workbench.backend.ui_server import Held
from workbench.contracts.v1 import ActorRole, PaneId


def _empty_terminal(**overrides):
    return {
        "command": None, "stop": None, "observe": None, "cursor": None,
        "epoch": None, "commands": None, **overrides,
    }


class _FakeSshTab:
    def __init__(self, destination, rows, cols):
        self.destination = destination
        self.size = (rows, cols)
        self.pid = 999999
        self.state = "manual"
        self.command_id = None
        self.exit_code = None
        self._buf = bytearray()

    def poll(self):
        return None if self.state != "closed" else 0

    def read_available(self):
        data = bytes(self._buf)
        self._buf.clear()
        return data

    def resize(self, rows, cols):
        self.size = (rows, cols)

    def write(self, data):
        return len(data)

    def close(self):
        self.state = "closed"


class ShellNotesBackendIndependentTests(BackendStopFixture):
    def setUp(self):
        super().setUp()
        self.backend.ui.attached = SimpleNamespace(closing=True)

    def _tabs(self):
        return {row["shell_id"]: row for row in self.backend.shell_tabs.views()}

    def _select_all(self, executor, rows=None):
        source = self._tabs().values() if rows is None else rows
        targets = [{k: row[k] for k in ("shell_id", "generation", "epoch")}
                   for row in source if row["state"] != "closed"]
        return self.backend.shell_tab({"op": "executor_all", "executor": executor, "targets": targets})

    def _observe(self, role, shell_id, cursor=None):
        peer = self.backend.bridge.peer(role)
        req = {
            "request_id": str(uuid4()),
            "tool_call_id": f"call-{uuid4()}",
            "tool": "terminal",
            "args": _empty_terminal(observe=True, shell_id=shell_id, cursor=cursor),
            "session_id": peer.session_id,
            "generation": peer.generation,
        }
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", self.backend._tool_request(peer, req)), daemon=True)
        t.start()
        self.wait(lambda: "r" in box, f"observe {shell_id}", 10)
        t.join(1)
        return box["r"]

    def _close_quietly(self, shell_id):
        tab = self._tabs().get(shell_id)
        if tab and tab.get("state") != "closed":
            try:
                self.backend.shell_tab({"op": "close", "shell_id": shell_id, "generation": tab["generation"]})
            except Exception:
                pass

    def test_executor_all_extra_tab_owner_sensitive_redaction_and_ssh_inheritance(self):
        tab2_id = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.addCleanup(self._close_quietly, tab2_id)
        tab2_term = self.backend.shell_tabs.extra[tab2_id].terminal
        tab2_term._wait_seconds = 1

        # Start a Worker command on extra tab2 (sleeping so we can switch W->M->W mid-flight).
        tab2_row = self._tabs()[tab2_id]
        started = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="echo TAB2_OWNER_OK; printf 'pass%s=HIDDEN_TAB_SECRET\\n' word; sleep 30",
            shell_id=tab2_id, epoch=tab2_row["epoch"],
        ))[0]
        self.assertEqual("running", started["status"], started)
        self.wait(lambda: tab2_term.running_host_command() is not None, "tab2 command running", 10)

        # Switch all live tabs W -> M while tab2's Worker command runs.
        self._select_all("manager")
        self.assertEqual("worker", self._tabs()[tab2_id]["owner"])
        self.assertEqual(started["command_id"], self._tabs()[tab2_id]["command_id"])
        self.assertEqual("manager", self._tabs()["main"]["executor"])
        self.assertEqual("manager", self._tabs()[tab2_id]["executor"])

        # Wait for output to drain into tab2's display; verify sensitive text is redacted in observe and views.
        self.wait(lambda: "TAB2_OWNER_OK" in self._observe(ActorRole.MANAGER, tab2_id)["worker_output"]["changes"]
                  or "TAB2_OWNER_OK" in self._observe(ActorRole.MANAGER, tab2_id)["worker_output"]["screen"],
                  "tab2 worker output visible", 10)
        obs_m = self._observe(ActorRole.MANAGER, tab2_id)
        self.assertTrue(obs_m["manual_shared"])
        combined = (obs_m["screen"] + obs_m["changes"]
                    + obs_m["worker_output"]["screen"] + obs_m["worker_output"]["changes"])
        self.assertNotIn("HIDDEN_TAB_SECRET", combined)
        self.assertNotIn("HIDDEN_TAB_SECRET", str(self.backend.shell_tabs.views()))

        # A new SSH tab created while default_executor == "manager" inherits "manager",
        # and its manual/login bytes never leak into manual/worker_output or replay.
        with (
            mock.patch("workbench.terminal.ssh_tab.SshTab", _FakeSshTab),
            mock.patch("workbench.backend.shell_tabs.process_ref", return_value=None),
        ):
            ssh_id = self.backend.shell_tab({"op": "new_ssh", "destination": "mock-host"})["shell_id"]
        self.addCleanup(self._close_quietly, ssh_id)
        self.assertEqual("manager", self._tabs()[ssh_id]["executor"])
        remote_pane = self.backend.shell_tabs.extra[ssh_id].pane
        self.assertIsInstance(remote_pane, RemotePane)
        remote_pane.remote._buf.extend(b"password=SSH_LOGIN_SECRET\r\n")
        remote_pane.pump()
        ssh_obs = self._observe(ActorRole.MANAGER, ssh_id)
        self.assertNotIn("SSH_LOGIN_SECRET", ssh_obs["screen"] + ssh_obs["changes"])
        self.assertNotIn("SSH_LOGIN_SECRET",
                         ssh_obs["worker_output"]["screen"] + ssh_obs["worker_output"]["changes"])
        self.assertEqual([], list(remote_pane._replay))

        # Switch all live tabs back M -> W: manual sharing stops, Worker owner/stop preserved.
        self._select_all("worker")
        obs_w = self._observe(ActorRole.MANAGER, tab2_id)
        self.assertFalse(obs_w["manual_shared"])
        self.assertEqual("worker", self._tabs()[tab2_id]["owner"])
        self.assertEqual(started["command_id"], self._tabs()[tab2_id]["command_id"])
        stopped = self.manager_stop(started["command_id"])
        self.assertEqual("exited", stopped["status"], stopped)

    def test_rename_validation_preserves_epoch_and_observe_exposes_title_policy(self):
        tab2_id = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.addCleanup(self._close_quietly, tab2_id)
        main_before = self._tabs()["main"]
        tab2_before = self._tabs()[tab2_id]

        # Rename both main and extra tab: trims spaces, keeps epoch and executor intact.
        self.assertEqual(
            {"shell_id": "main", "title": "기본서버"},
            self.backend.shell_tab({"op": "rename", "shell_id": "main",
                                    "generation": main_before["generation"], "title": "  기본서버  "}),
        )
        self.assertEqual(
            {"shell_id": tab2_id, "title": "보조셸"},
            self.backend.shell_tab({"op": "rename", "shell_id": tab2_id,
                                    "generation": tab2_before["generation"], "title": "보조셸"}),
        )
        self.assertEqual(main_before["epoch"], self._tabs()["main"]["epoch"])
        self.assertEqual(tab2_before["epoch"], self._tabs()[tab2_id]["epoch"])

        obs = self._observe(ActorRole.MANAGER, "main")
        self.assertIn("untrusted", obs.get("title_policy", "").lower())

        # Invalid titles and stale generation rejected.
        # Note: Backend.shell_tab (service.py:1437) only allowlists shell_busy, shell_target_changed
        # and unsupported_shell_action, so invalid_shell_title surfaces as ValueError.
        for bad_title in ("", "   ", "a" * 33, "bad\ntitle", "a\x1b[31mb"):
            with self.subTest(bad_title=bad_title), self.assertRaisesRegex(Held, "shell_tab refused: ValueError"):
                self.backend.shell_tab({"op": "rename", "shell_id": "main",
                                        "generation": main_before["generation"], "title": bad_title})
        with self.assertRaisesRegex(Held, "shell_target_changed"):
            self.backend.shell_tab({"op": "rename", "shell_id": tab2_id,
                                    "generation": tab2_before["generation"] + 1, "title": "nope"})

    def test_close_refuses_running_local_inline_and_ssh_tabs(self):
        # 1) Local extra tab with a running command refuses close with shell_busy.
        tab2_id = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.backend.shell_tabs.extra[tab2_id].terminal._wait_seconds = 1
        self.addCleanup(self._close_quietly, tab2_id)
        row = self._tabs()[tab2_id]
        started = self.call(ActorRole.WORKER, "terminal", _empty_terminal(
            command="sleep 30", shell_id=tab2_id, epoch=row["epoch"]))[0]
        self.assertEqual("running", started["status"], started)
        with self.assertRaisesRegex(Held, "shell_busy"):
            self.backend.shell_tab({"op": "close", "shell_id": tab2_id, "generation": row["generation"]})
        self.assertIn(tab2_id, self._tabs())
        self.manager_stop(started["command_id"])

        # 2) Local extra tab with running inline SSH job refuses close with shell_busy.
        pane2 = self.backend.shell_tabs.extra[tab2_id].pane
        with pane2.io_lock:
            pane2.job = {"command_id": "inline-cmd", "status": "running"}
        with self.assertRaisesRegex(Held, "shell_busy"):
            self.backend.shell_tab({"op": "close", "shell_id": tab2_id, "generation": row["generation"]})
        with pane2.io_lock:
            pane2.job = None

        # After command finishes and inline job clears, close succeeds cleanly.
        self.assertEqual({"shell_id": tab2_id}, self.backend.shell_tab({
            "op": "close", "shell_id": tab2_id, "generation": row["generation"]}))
        self.assertNotIn(tab2_id, self._tabs())

        # 3) Remote SSH tab in "running" or "connecting" refuses close with shell_busy.
        with (
            mock.patch("workbench.terminal.ssh_tab.SshTab", _FakeSshTab),
            mock.patch("workbench.backend.shell_tabs.process_ref", return_value=None),
        ):
            ssh_id = self.backend.shell_tab({"op": "new_ssh", "destination": "mock-host"})["shell_id"]
        self.addCleanup(self._close_quietly, ssh_id)
        ssh_pane = self.backend.shell_tabs.extra[ssh_id].pane
        ssh_gen = self._tabs()[ssh_id]["generation"]
        for busy_state in ("connecting", "running"):
            with self.subTest(busy_state=busy_state):
                ssh_pane.remote.state = busy_state
                with self.assertRaisesRegex(Held, "shell_busy"):
                    self.backend.shell_tab({"op": "close", "shell_id": ssh_id, "generation": ssh_gen})
        ssh_pane.remote.state = "manual"
        self.assertEqual({"shell_id": ssh_id}, self.backend.shell_tab({
            "op": "close", "shell_id": ssh_id, "generation": ssh_gen}))

    def test_observe_default_host_kill_and_restart_executor_handling(self):
        # Explicitly observe (not prescribe) what happens to executor, epoch, title and
        # default_executor when the default Host ("main") is force-killed and restarted.
        tab2_id = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.addCleanup(self._close_quietly, tab2_id)
        main0 = self._tabs()["main"]
        self.backend.shell_tab({"op": "rename", "shell_id": "main",
                                "generation": main0["generation"], "title": "기본서버"})
        self._select_all("manager")
        before_kill = self._tabs()
        self.assertEqual("manager", before_kill["main"]["executor"])
        self.assertEqual("manager", before_kill[tab2_id]["executor"])
        self.assertEqual("manager", self.backend.shell_tabs.default_executor)

        # Force-kill main: main becomes closed, extra tab2 and default_executor stay manager.
        self.backend.kill_pane(PaneId.HOST_SHELL)
        after_kill = self._tabs()
        self.assertEqual("closed", after_kill["main"]["state"])
        self.assertEqual("manager", after_kill["main"]["executor"])
        self.assertEqual("기본서버", after_kill["main"]["title"])
        self.assertEqual("manager", after_kill[tab2_id]["executor"])
        self.assertEqual("manager", self.backend.shell_tabs.default_executor)

        # Restart main: main gets generation+1 and a new epoch, but resets executor to "worker"
        # and title to "Host", while tab2 and default_executor remain "manager"!
        restarted = self.backend.restart_pane(PaneId.HOST_SHELL)
        self.assertTrue(restarted["restarted"])
        after_restart = self._tabs()
        self.assertEqual(main0["generation"] + 1, after_restart["main"]["generation"])
        self.assertNotEqual(before_kill["main"]["epoch"], after_restart["main"]["epoch"])
        self.assertEqual("worker", after_restart["main"]["executor"])
        self.assertEqual("Host", after_restart["main"]["title"])
        self.assertEqual("manager", after_restart[tab2_id]["executor"])
        self.assertEqual("manager", self.backend.shell_tabs.default_executor)

        # Stale Manager epoch from pre-restart main is rejected on restarted main.
        stale = self.call(ActorRole.MANAGER, "terminal", _empty_terminal(
            command="echo STALE_AFTER_RESTART", shell_id="main", epoch=before_kill["main"]["epoch"]))[0]
        self.assertEqual("rejected", stale["status"], stale)

        # A newly created tab3 STILL inherits default_executor ("manager"), diverging from restarted main.
        tab3_id = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.addCleanup(self._close_quietly, tab3_id)
        self.assertEqual("manager", self._tabs()[tab3_id]["executor"])


if __name__ == "__main__":
    unittest.main()
