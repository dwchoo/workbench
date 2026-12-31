"""Independent regressions for visible Host screen sharing, editor_state and OMP version normalization."""

from __future__ import annotations

import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_command_stop_authority import BackendStopFixture
from workbench.backend import summary_compat_identity
from workbench.backend.host_control import HostControl
from workbench.contracts.v1 import ActorRole, PaneId
from workbench.ipc.bridge_g3.mailbox import G3BridgeServer
from workbench.ui.product.input import PREFIX
from workbench.ui.product.model import ProductModel
from independent_support_cw06 import RecordingSender
from support import snapshot


class VisibleHostControlTests(unittest.TestCase):
    def test_four_row_scroll_drops_offscreen_line_and_keeps_visible_results_only(self):
        c = HostControl()
        c.resize(4, 80)
        c.display(b"DO_NOT_SHOW_AFTER_SCROLL\r\n$ ", True)
        for j in range(2):
            cmd = f"echo ok{j}".encode()
            c.protect_input(cmd, True)
            c.display(cmd, False)
            c.protect_input(b"\r", False)
            c.display(f"\r\nok{j}\r\n$ ".encode(), True)
        c.select("manager", c.epoch)
        obs = c.observe("manager", {}, True, ())
        self.assertTrue(obs["manual_shared"])
        self.assertNotIn("DO_NOT_SHOW_AFTER_SCROLL", obs["screen"])
        self.assertEqual("ok0\n$\nok1\n$", obs["screen"])
        self.assertEqual("", obs["changes"])

    def test_split_ascii_and_hangul_echo_shares_visible_output_without_input_or_past_changes(self):
        c = HostControl()
        c.resize(6, 80)
        c.display(b"OLD_SCROLLBACK\r\n$ ", True)
        # Split ASCII command typing + Enter
        c.protect_input(b'echo "hel', True)
        c.display(b'echo "hel', False)
        c.protect_input(b'lo world"', False)
        c.display(b'lo world"', False)
        c.protect_input(b"\r", False)
        c.display(b"\r\nhello world\r\n$ ", True)
        # Hangul command typing + Enter
        cmd_ko = "echo 안녕하세요".encode("utf-8")
        c.protect_input(cmd_ko, True)
        c.display(cmd_ko, False)
        c.protect_input(b"\r", False)
        c.display("\r\n안녕하세요\r\n$ ".encode("utf-8"), True)

        # While Worker is selected, Manager must not see manual screen.
        blocked = c.observe("manager", {}, True, ())
        self.assertFalse(blocked["manual_shared"])
        self.assertEqual("", blocked["screen"])
        self.assertEqual("", blocked["changes"])

        # Switch to Manager: visible results appear in screen, input echo and past changes do not.
        c.select("manager", c.epoch)
        obs = c.observe("manager", {}, True, ())
        self.assertTrue(obs["manual_shared"])
        self.assertIn("hello world", obs["screen"])
        self.assertIn("안녕하세요", obs["screen"])
        self.assertNotIn('echo "hello world"', obs["screen"])
        self.assertNotIn("echo 안녕하세요", obs["screen"])
        self.assertEqual("", obs["changes"])

        # Post-switch output goes into changes; switching back and returning clears old changes.
        c.display(b"AFTER_SWITCH\r\n$ ", True)
        after = c.observe("manager", {}, True, ())
        self.assertIn("AFTER_SWITCH", after["changes"])
        c.select("worker", c.epoch)
        self.assertFalse(c.observe("manager", {}, True, ())["manual_shared"])
        c.select("manager", c.epoch)
        again = c.observe("manager", {}, True, ())
        self.assertEqual("", again["changes"])
        self.assertIn("AFTER_SWITCH", again["screen"])

    def test_clear_resize_secret_and_unsubmitted_input_stay_protected(self):
        c = HostControl()
        c.resize(5, 80)
        c.select("manager", c.epoch)
        c.display(b"BEFORE_CLEAR\r\n$ ", True)
        c.display(b"\x1b[2J\x1b[HAFTER_CLEAR\r\n$ ", True)
        cleared = c.observe("manager", {}, True, ())
        self.assertNotIn("BEFORE_CLEAR", cleared["screen"])
        self.assertIn("AFTER_CLEAR", cleared["screen"])

        # Secret redaction in screen and changes
        c.display(b"password=TOPSECRET\r\n$ ", True)
        red = c.observe("manager", {}, True, ())
        self.assertNotIn("TOPSECRET", red["screen"])
        self.assertNotIn("TOPSECRET", red["changes"])

        # Unsubmitted partial input stays suppressed
        c.protect_input(b"DRAFT_CMD_NOT_ENTERED", True)
        c.display(b"DRAFT_CMD_NOT_ENTERED", False)
        draft = c.observe("manager", {}, True, ())
        self.assertNotIn("DRAFT_CMD_NOT_ENTERED", draft["screen"])
        self.assertNotIn("DRAFT_CMD_NOT_ENTERED", draft["changes"])

        # Resize shrinks grid and drops rows above the new height
        c.display(b"\r\n$ ", True)
        c.resize(2, 80)
        c.display(b"R1\r\nR2\r\nR3", True)
        shrunk = c.observe("manager", {}, True, ())
        self.assertNotIn("R1", shrunk["screen"])
        self.assertIn("R3", shrunk["screen"])


class VisibleHostRealShellTests(BackendStopFixture):
    def test_real_shell_echo_before_manager_switch_is_visible_without_past_changes(self):
        self.backend.ui.attached = SimpleNamespace(closing=True)
        # Type split echo command in real local ShellPane before switching executor to Manager.
        self.backend.admit(PaneId.HOST_SHELL, b'echo "hello ', "input")
        self.backend._tick(0.05)
        self.backend.admit(PaneId.HOST_SHELL, b'world"\r', "input")
        self.wait(lambda: "hello world" in "\n".join(
            self.backend.shell.host_control.manual.screen.display), "hello world visible on manual grid", 8)

        # Before switch: Manager cannot observe manual screen.
        peer = self.backend.bridge.peer(ActorRole.MANAGER)
        req = {"request_id": str(uuid4()), "tool_call_id": f"call-{uuid4()}", "tool": "terminal",
               "args": {"command": None, "stop": None, "observe": True, "cursor": None,
                        "epoch": None, "commands": None},
               "session_id": peer.session_id, "generation": peer.generation}
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", self.backend._tool_request(peer, req)), daemon=True)
        t.start()
        self.wait(lambda: "r" in box, "observe before switch", 10)
        t.join(1)
        self.assertFalse(box["r"]["manual_shared"])
        self.assertNotIn("hello world", box["r"]["screen"])

        # After switch: Manager sees hello world in screen and empty changes.
        epoch = self.backend.shell.host_control.view()["epoch"]
        self.backend.set_host_executor("manager", epoch)
        req2 = {**req, "request_id": str(uuid4()), "tool_call_id": f"call-{uuid4()}"}
        box2 = {}
        t2 = threading.Thread(target=lambda: box2.setdefault("r", self.backend._tool_request(peer, req2)), daemon=True)
        t2.start()
        self.wait(lambda: "r" in box2, "observe after switch", 10)
        t2.join(1)
        obs = box2["r"]
        self.assertTrue(obs["manual_shared"])
        self.assertIn("hello world", obs["screen"])
        self.assertNotIn('echo "hello world"', obs["screen"])
        self.assertEqual("", obs["changes"])


class EditorStateAndIdentityTests(unittest.TestCase):
    def test_bridge_editor_state_checks_peer_session_and_generation(self):
        srv = G3BridgeServer.__new__(G3BridgeServer)
        srv._closed = False
        srv._condition = threading.Condition()
        peer = SimpleNamespace(session_id="sid-1", generation=2)
        srv._peers = {ActorRole.MANAGER: SimpleNamespace(
            public=peer, state={"sessionId": "sid-1", "generation": 2, "editorKnown": True, "editorEmpty": True})}
        self.assertEqual("empty", srv.editor_state(ActorRole.MANAGER, peer))
        srv._peers[ActorRole.MANAGER].state["editorEmpty"] = False
        self.assertEqual("draft", srv.editor_state(ActorRole.MANAGER, peer))
        srv._peers[ActorRole.MANAGER].state["editorKnown"] = False
        self.assertEqual("unknown", srv.editor_state(ActorRole.MANAGER, peer))
        srv._peers[ActorRole.MANAGER].state.update(editorKnown=True, editorEmpty=True, generation=3)
        self.assertEqual("unknown", srv.editor_state(ActorRole.MANAGER, peer))
        srv._peers[ActorRole.MANAGER].state.update(generation=2, sessionId="other")
        self.assertEqual("unknown", srv.editor_state(ActorRole.MANAGER, peer))
        other_peer = SimpleNamespace(session_id="sid-1", generation=2)
        srv._peers[ActorRole.MANAGER].state.update(sessionId="sid-1")
        self.assertEqual("unknown", srv.editor_state(ActorRole.MANAGER, other_peer))

    def test_ui_editor_labels_distinguish_empty_draft_and_unknown_in_panel(self):
        state = snapshot()
        state["panes"]["host_shell"]["host_control"] = {"executor": "worker", "epoch": str(uuid4()), "pending": None}
        state["bridge"] = {
            "manager": {"connected": True, "editor_state": "empty"},
            "worker": {"connected": True, "editor_state": "draft"},
        }
        model = ProductModel(RecordingSender(), 30, 100, clock=lambda: 1000.0)
        model.apply_snapshot(state)
        model.handle_input(bytes([PREFIX]) + b"i")
        text = "\n".join(model.panel_lines())
        self.assertIn("Manager 초안 없음", text)
        self.assertIn("Worker 작성 중", text)
        self.assertIn("OMP 흐린 추천 문구는 초안에 포함되지 않습니다", text)
        state["bridge"]["manager"]["connected"] = False
        model.apply_snapshot(state)
        self.assertIn("Manager 입력 미확인", "\n".join(model.panel_lines()))

    def test_current_omp_identity_matches_only_bare_or_omp_prefixed_semver(self):
        with patch.object(summary_compat_identity, "file_digest", side_effect=OSError("skip")):
            plain = summary_compat_identity.current_omp_identity(version="19.9.0", environment={})
            prefixed = summary_compat_identity.current_omp_identity(version="omp/19.9.0", environment={})
            suffix = summary_compat_identity.current_omp_identity(version="omp/19.9.0-rc.1", environment={})
            other = summary_compat_identity.current_omp_identity(version="omp/19.8.0", environment={})
            unknown = summary_compat_identity.current_omp_identity(version="unknown", environment={})
        self.assertEqual("19.9.0", plain["version"])
        self.assertEqual("19.9.0", prefixed["version"])
        self.assertEqual(plain["version"], prefixed["version"])
        self.assertEqual("omp/19.9.0-rc.1", suffix["version"])
        self.assertEqual("19.8.0", other["version"])
        self.assertNotEqual(plain["version"], other["version"])
        self.assertIsNone(unknown["version"])


if __name__ == "__main__":
    unittest.main()
