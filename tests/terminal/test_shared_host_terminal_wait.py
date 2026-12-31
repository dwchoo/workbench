"""AC-T02: a revoked WAIT is not authority to claim a returned prompt."""
import tempfile
import unittest
from pathlib import Path

import test_manual_input_target as manual
from workbench.terminal.shell_g2.prototype import UnsafeShellState


class RevokedWaitTests(unittest.TestCase):
    def test_takeover_before_manager_claim_revokes_wait_until_a_fresh_handoff(self):
        for choice in manual.SHELLS:
            with self.subTest(shell=choice.kind), tempfile.TemporaryDirectory(prefix="shared-wait-") as root:
                shell = manual.PersistentShell(choice=choice, user_environment={
                    "PATH": "/usr/bin:/bin", "HOME": root, "TERM": "xterm"})
                try:
                    manual.wait_reader(shell)
                    shell.send_user(b"wb-handoff\n")
                    manual.until(shell, lambda s: s["parent_mode"] == "control_wait")
                    shell.request_takeover()  # no manager claim has happened
                    with self.assertRaises(UnsafeShellState, msg="revoked WAIT must fail immediately"):
                        shell.claim_manager()
                    manual.until(shell, lambda s: s["parent_mode"] == "manual_prompt"
                                 and s["input_owner"] == "user")
                    with self.assertRaises(UnsafeShellState, msg="old WAIT must not survive prompt return"):
                        shell.claim_manager()
                    manual.wait_reader(shell)
                    shell.send_user(b"wb-handoff\n")
                    manual.until(shell, lambda s: s["parent_mode"] == "control_wait")
                    self.assertEqual("manager", shell.claim_manager()["input_owner"])
                    control, automation = manual.ports(shell)
                    marker = Path(root) / "executions"
                    shell.submit(control, f"printf X >> {marker}", automation)
                    manual.until(shell, lambda s: s["lifecycle"]["input_barrier"])
                    shell.release_input()
                    manual.until(shell, lambda s: s["lifecycle"]["control_returned"])
                    shell.request_takeover()
                    manual.until(shell, lambda s: s["parent_mode"] == "manual_prompt"
                                 and s["input_owner"] == "user")
                    self.assertEqual("X", marker.read_text(), "exactly one execution after fresh handoff")
                finally:
                    shell.close()
