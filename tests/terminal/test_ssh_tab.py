"""Independent pure-local tests for ``workbench.terminal.ssh_tab.SshTab``.

Uses a fake ``PtySession`` and a local AF_UNIX control socket inside a private
``TemporaryDirectory``: zero real SSH processes, ports, credentials or network.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from workbench.terminal import ssh_tab
from workbench.terminal.ssh_tab import SshTab


class FakePty:
    """In-memory stand-in for ``PtySession`` recording every command and write."""

    def __init__(self, argv):
        self.argv = list(argv)
        self.pid = 4242
        self.master_fd = -1
        self.size = None
        self.written = bytearray()
        self.frames = []
        self.output = bytearray()
        self.pending_write_bytes = 0
        self.returncode = None
        self.closed = False

    def resize(self, rows, cols):
        self.size = (rows, cols)

    def write(self, data):
        self.written.extend(data)
        return len(data)

    def write_frame(self, data):
        self.frames.append(bytes(data))
        return True

    def flush_writes(self):
        return None

    def read_available(self):
        data = bytes(self.output)
        self.output.clear()
        return data

    def poll(self):
        return self.returncode

    def close(self):
        self.closed = True
        if self.returncode is None:
            self.returncode = -15


class FakeRelayServer:
    """Local AF_UNIX peer simulating the remote relay protocol over ``tab._local``."""

    def __init__(self, sock_path: str):
        self.path = sock_path
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(sock_path)
        self.server.listen(1)
        self.conn: socket.socket | None = None
        self.received: list[dict] = []
        self.ready = threading.Event()

    def accept(self, timeout=2.0):
        self.server.settimeout(timeout)
        self.conn, _ = self.server.accept()
        self.conn.settimeout(timeout)
        self.ready.set()

    def recv_frame(self) -> dict:
        buf = bytearray()
        while not buf.endswith(b"\n"):
            chunk = self.conn.recv(1)
            if not chunk:
                raise EOFError("relay closed")
            buf.extend(chunk)
        frame = json.loads(buf)
        self.received.append(frame)
        return frame

    def send_frame(self, **value):
        self.conn.sendall(json.dumps(value, separators=(",", ":")).encode() + b"\n")

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
        try:
            self.server.close()
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


class SshTabTests(unittest.TestCase):
    def _make(self, destination="dgx-spark"):
        with mock.patch.object(ssh_tab, "PtySession", FakePty):
            tab = SshTab(destination, 24, 80)
        self.addCleanup(tab.close)
        return tab

    def _drive_until(self, tab: SshTab, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            tab.poll()
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting; state={tab.state!r}")

    def test_rejects_option_injection_and_invalid_destinations(self):
        for bad in ("", "-oProxyCommand=id", "--host", "user@host", "host name", "a" * 254, None, 123):
            with self.subTest(destination=bad), mock.patch.object(ssh_tab, "PtySession", FakePty):
                with self.assertRaises(ValueError):
                    SshTab(bad, 24, 80)

    def test_argv_uses_dedicated_ssh_without_controlmaster_and_keeps_manual_state(self):
        tab = self._make("dgx-spark")
        self.assertEqual("manual", tab.state)
        self.assertIsNone(tab.exit_code)
        self.assertIsNone(tab.command_id)
        argv = tab._pty.argv
        self.assertEqual("ssh", argv[0])
        self.assertIn("ControlMaster=no", argv)
        self.assertIn("ControlPath=none", argv)
        self.assertIn("PermitLocalCommand=no", argv)
        self.assertIn("RemoteCommand=none", argv)
        self.assertEqual(["--", "dgx-spark"], argv[-2:])
        self.assertEqual((24, 80), tab._pty.size)
        self.assertEqual(3, tab.write(b"ls\n"))
        self.assertEqual(b"ls\n", bytes(tab._pty.written))

    def test_enable_hides_bootstrap_marker_and_runs_single_command_lifecycle_to_done(self):
        tab = self._make("dgx-spark")
        relay = FakeRelayServer(tab._local)
        self.addCleanup(relay.close)

        tab.enable()
        self.assertEqual("connecting", tab.state)
        self.assertEqual(0, tab.write(b"blocked-during-connecting"), "manual write blocked outside manual")
        self.assertEqual(1, len(tab._pty.frames))

        # Hidden initialization bytes before marker are suppressed; bytes after marker pass through.
        tab._pty.output.extend(b"hidden-init-noise" + tab._marker + b"PROMPT_AFTER")
        self.assertEqual(b"PROMPT_AFTER", tab.read_available())

        t = threading.Thread(target=relay.accept, daemon=True)
        t.start()
        self._drive_until(tab, lambda: tab._sock is not None)
        t.join(1)
        hello = relay.recv_frame()
        self.assertEqual({"op": "hello", "token": tab._token}, hello)
        relay.send_frame(op="ready", token=tab._token)
        self._drive_until(tab, lambda: tab.state == "ready")

        # Invalid or reused command IDs and blank/NUL commands are refused.
        for bad_id in ("", "-bad", "has space", "a" * 129):
            with self.subTest(bad_id=bad_id), self.assertRaises(ValueError):
                tab.submit(bad_id, "echo ok")
        for bad_cmd in ("", "   ", "echo\x00bad"):
            with self.subTest(bad_cmd=bad_cmd), self.assertRaises(ValueError):
                tab.submit("cmd-bad", bad_cmd)

        # Submit valid command -> running, exit_code=None, manual write blocked.
        tab.submit("cmd-1", "echo hello")
        self.assertEqual("running", tab.state)
        self.assertEqual("cmd-1", tab.command_id)
        self.assertIsNone(tab.exit_code)
        self.assertEqual(0, tab.write(b"blocked-while-running"))
        self._drive_until(tab, lambda: not tab._out)
        run_frame = relay.recv_frame()
        self.assertEqual({"op": "run", "id": "cmd-1", "command": "echo hello"}, run_frame)

        # started -> done(7) transitions back to ready with exit_code=7; command_id reuse rejected.
        relay.send_frame(op="started", id="cmd-1")
        self._drive_until(tab, lambda: tab._started)
        relay.send_frame(op="done", id="cmd-1", status=7)
        self._drive_until(tab, lambda: tab.state == "ready" and tab.exit_code == 7)
        with self.assertRaises(ValueError):
            tab.submit("cmd-1", "echo replay")

        # Disable returns cleanly from ready -> manual.
        tab.disable()
        self.assertEqual("connecting", tab.state)
        self._drive_until(tab, lambda: not tab._out)
        self.assertEqual({"op": "disable"}, relay.recv_frame())
        relay.send_frame(op="disabled")
        self._drive_until(tab, lambda: tab.state == "manual")

    def test_disconnect_during_running_marks_unknown_and_keeps_command_id(self):
        tab = self._make("dgx-spark")
        relay = FakeRelayServer(tab._local)
        self.addCleanup(relay.close)
        tab.enable()
        t = threading.Thread(target=relay.accept, daemon=True)
        t.start()
        self._drive_until(tab, lambda: tab._sock is not None)
        t.join(1)
        relay.recv_frame()
        relay.send_frame(op="ready", token=tab._token)
        self._drive_until(tab, lambda: tab.state == "ready")

        tab.submit("cmd-cut", "sleep 30")
        self._drive_until(tab, lambda: not tab._out)
        relay.recv_frame()
        relay.close()
        self._drive_until(tab, lambda: tab.state == "unknown")
        self.assertEqual("cmd-cut", tab.command_id)
        self.assertIsNone(tab.exit_code)
        with self.assertRaises(RuntimeError):
            tab.submit("cmd-next", "echo never")

    def test_pty_exit_transitions_to_closed_and_returns_exit_code(self):
        tab = self._make("dgx-spark")
        tab._pty.returncode = 255
        self.assertEqual(255, tab.poll())
        self.assertEqual("closed", tab.state)
        self.assertEqual(b"", tab.read_available())
        self.assertEqual(0, tab.write(b"after-close"))


if __name__ == "__main__":
    unittest.main()
