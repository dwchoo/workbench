"""Real entrypoint smoke: `python -m workbench attach` (product UI) against a real backend
that runs a stub OMP (no provider, no credentials). Detach and reattach keep the backend."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import pyte  # noqa: E402
from independent_support_cw06 import AGENT_STUB_HEADER  # noqa: E402
from test_product_pty import P, SRC, UiProcess  # noqa: E402

STUB = AGENT_STUB_HEADER + '''role = os.environ.get("WORKBENCH_G3_ROLE", "?")
tty.setraw(0)
sys.stdout.write(f"STUB {role} ready\\r\\n> "); sys.stdout.flush()
while True:
    data = os.read(0, 4096)
    if not data:
        break
    sys.stdout.write(f"[{role} got {data!r}]\\r\\n> "); sys.stdout.flush()
'''
ENV = {"PATH": "/usr/bin:/bin", "PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8",
       "TERM": "xterm-256color", "WORKBENCH_HUB_AUTOSTART": "0"}
MAIN = "import sys; from workbench.backend.cli import main; raise SystemExit(main(sys.argv[1:]))"


class EntrypointSmoke(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="cw06-entry-", dir=tempfile.gettempdir()))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.omp = self.root / "omp"
        self.omp.write_text(STUB)
        self.omp.chmod(0o755)
        self.env = dict(ENV, HOME=str(self.root), WORKBENCH_PI=str(self.omp), OPENAI_API_KEY="fixture-only")
        self.data = self.root / "d"
        (self.root / "state").mkdir(mode=0o700)
        self.env.update(XDG_STATE_HOME=str(self.root / "state"))
        self.addCleanup(self.stop_backend)

    def cli(self, *args, timeout=60):
        return subprocess.run([sys.executable, "-c", MAIN, *args], env=self.env, cwd=self.root, capture_output=True,
                              text=True, timeout=timeout, stdin=subprocess.DEVNULL)

    def wait_backend_reachable(self, deadline=30.0):
        """`start` against the stub OMP returns while the backend may not yet answer on its ui socket (slow
        fsync hosts); poll `status --json` until it does, so the attach that follows finds a running backend."""
        end = time.monotonic() + deadline
        while True:
            result = self.cli("status", "--data-dir", str(self.data), "--json")
            if result.returncode == 0:
                return
            if time.monotonic() >= end:
                self.fail(f"backend not reachable within {deadline}s: {result.stdout}{result.stderr}")
            time.sleep(0.2)

    def stop_backend(self):
        result = self.cli("shutdown", "--data-dir", str(self.data), "--yes")
        for entry in Path("/proc").iterdir():  # exact-identity fallback: only processes naming our temp root
            if entry.name.isdigit():
                try:
                    cmdline = (entry / "cmdline").read_bytes()
                except OSError:
                    continue
                if str(self.root).encode() in cmdline and int(entry.name) != os.getpid():
                    try:
                        os.kill(int(entry.name), signal.SIGKILL)
                    except OSError:
                        pass

    def attach(self):
        master, slave = os.openpty()
        UiProcess.set_size(master, (30, 120))
        ui = UiProcess.__new__(UiProcess)
        ui.proc = subprocess.Popen([sys.executable, "-c", MAIN, "attach", "--data-dir", str(self.data)],
                                   stdin=slave, stdout=slave, stderr=slave, env=self.env, start_new_session=True)
        os.close(slave)
        ui.fd, ui.raw = master, bytearray()
        ui.screen = pyte.Screen(120, 30)
        ui.stream = pyte.ByteStream(ui.screen)
        self.addCleanup(ui.close)
        return ui

    def test_product_ui_attach_detach_reattach(self):
        # backend stays in `starting` (stub OMP never loads the bridge); the UI attaches regardless.
        started = self.cli("start", "--data-dir", str(self.data), "--omp", str(self.omp), "--no-attach",
                           "--timeout", "20")
        self.assertIn("starting backend", started.stdout)
        self.wait_backend_reachable()
        first = self.attach()
        self.assertTrue(first.until(lambda: "STUB manager ready" in first.text()
                                    and "HOST SHELL" in first.text()), first.text())
        self.assertIn("focus: MANAGER OMP", first.text())
        first.send(b"/help\r")
        self.assertTrue(first.until(lambda: "manager got b'/help\\r'" in first.text()), first.text())
        first.send(P + b"2")
        self.assertTrue(first.until(lambda: "STUB worker ready" in first.text()), first.text())
        first.send("한글".encode())
        self.assertTrue(first.until(lambda: "worker got" in first.text()), first.text())
        first.send(P + b"q")
        self.assertEqual(0, first.wait_exit())
        self.assertIn(b"detached; backend keeps running", bytes(first.raw))
        status = self.cli("status", "--data-dir", str(self.data), "--json")
        self.assertEqual(0, status.returncode, "backend must survive UI detach")
        second = self.attach()
        self.assertTrue(second.until(lambda: "worker got" in second.text()), second.text())
        second.send(P + b"1")
        self.assertTrue(second.until(lambda: "manager got b'/help" in second.text()), second.text())
        self.assertEqual(1, second.text().count("manager got b'/help"))  # replay, no duplicate delivery
        second.send(P + b"q")
        self.assertEqual(0, second.wait_exit())
        self.assertEqual(0, self.cli("status", "--data-dir", str(self.data), "--json").returncode)


if __name__ == "__main__":
    unittest.main()
