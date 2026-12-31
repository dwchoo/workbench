"""P2-G independent UI tests for status bar widths, executor buttons and approval panel.

Seam: ``ProductModel.handle_input`` + ``view.draw`` (with ``FakeWindow``).
Covers AC-T10 and AC-P2-G:
- 30, 80, 120, 200 columns: clipped cell widths, priority fields, Host button bounds;
- clicking [Manager]/[Worker] never sends PTY input, never drags divider, never steals focus;
- keyboard panel (Ctrl-] i) accesses details, warnings, sharing rule and M/W selection;
- explicit batch approval requires full untruncated view at the last page, Ctrl-A then Ctrl-Y;
  state change invalidates approval, and refusal/delay follows server-confirmed state.
"""

from __future__ import annotations

import copy
import unittest
from uuid import uuid4

from wcwidth import wcswidth

from independent_support_cw06 import RecordingSender
from support import snapshot
from test_product_model import sgr
from test_product_view_width import render
from workbench.contracts import ui_v1
from workbench.contracts.v1 import PaneId
from workbench.ui.product.input import PREFIX
from workbench.ui.product.model import ProductModel


def host_state(*, executor="worker", epoch=None, pending=None, owner="user",
               mode="manual_prompt", focus="manager_omp"):
    state = snapshot(owner=owner, mode=mode, focus=focus)
    state["panes"]["host_shell"]["host_control"] = {
        "executor": executor,
        "epoch": epoch or str(uuid4()),
        "pending": pending,
    }
    return state


def make_host(state=None, rows=30, cols=120):
    sender = RecordingSender()
    model = ProductModel(sender, rows, cols, clock=lambda: 1000.0)
    model.apply_snapshot(state or host_state())
    return model, sender


def click(x, y):
    return f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m".encode()


class StatusBarWidthAndAccessTests(unittest.TestCase):
    def test_status_lines_and_host_buttons_fit_30_80_120_200_columns(self):
        approval = str(uuid4())
        state = host_state(executor="manager", pending={"approval_id": approval, "commands": ["echo hi"]})
        state["startup"] = {"boot_wait": {"held": True, "reason": "needs check"}}
        for cols in (30, 80, 120, 200):
            with self.subTest(cols=cols):
                model, _ = make_host(state, rows=30, cols=cols)
                win = render(model, 30, cols)
                l1, l2 = win.line(0), win.line(1)
                self.assertLessEqual(wcswidth(l1), cols - 1, f"cols={cols}: {l1!r}")
                self.assertLessEqual(wcswidth(l2), cols - 1, f"cols={cols}: {l2!r}")
                if cols == 30:
                    self.assertIn("초점", l1)
                    self.assertIn("입력", l1)
                    self.assertIn("실행", l1)
                    self.assertIn("다음", l1)
                    self.assertIn("M공유중", l2)
                    self.assertNotIn("승인!", l2)
                else:
                    self.assertIn("focus:", l1)
                    self.assertIn("Host 입력", l1)
                    self.assertIn("실행", l1)
                    self.assertIn("다음 Manager", l1)
                    self.assertIn("사용자 화면 Manager 공유 중", l2)
                    self.assertNotIn("승인 요청!", l2)
                buttons = model.host_buttons()
                self.assertEqual(["manager", "worker"], [b[0] for b in buttons])
                for _role, y, x, label in buttons:
                    self.assertEqual(y, model.visible_boxes()[PaneId.HOST_SHELL][0])
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(x + len(label), cols)

    def test_host_detail_panel_exposes_sharing_rule_and_keyboard_switch(self):
        epoch = str(uuid4())
        model, sender = make_host(host_state(executor="worker", epoch=epoch), rows=24, cols=80)
        model.handle_input(bytes([PREFIX]) + b"i")
        self.assertIsNotNone(model.host_panel)
        lines = "\n".join(model.panel_lines())
        self.assertIn("Manager 선택 시 직접 실행", lines)
        self.assertIn("및 사용자 화면 공유", lines)
        self.assertIn("Worker 출력은 Manager가 항상 조회 가능", lines)
        # Pressing M in detail panel requests executor switch without leaking into Host PTY.
        model.handle_input(b"M")
        self.assertEqual([("set_host_executor", {"executor": "manager", "epoch": epoch}, b"")],
                         [item[:3] for item in sender.sent])
        self.assertEqual("worker", model.host_control()["executor"], "unconfirmed request follows server state")


class HostButtonClickTests(unittest.TestCase):
    def test_clicking_worker_or_manager_button_never_inputs_drags_or_steals_focus(self):
        epoch = str(uuid4())
        model, sender = make_host(host_state(executor="worker", epoch=epoch, focus="manager_omp"))
        buttons = {role: (y, x, label) for role, y, x, label in model.host_buttons()}
        y, x, _ = buttons["manager"]
        model.handle_input(click(x + 1, y))
        self.assertEqual([("set_host_executor", {"executor": "manager", "epoch": epoch}, b"")],
                         [item[:3] for item in sender.sent])
        self.assertIs(PaneId.MANAGER_OMP, model.focus)
        self.assertFalse(model.drag_active)
        self.assertEqual("worker", model.host_control()["executor"])
        # Rejection keeps server-confirmed Worker state.
        rid = sender.of("set_host_executor")[-1][3]
        model.on_result(ui_v1.result(rid, False, reason=ui_v1.Reason.TAKEOVER_HELD, detail="changed"))
        self.assertEqual("worker", model.host_control()["executor"])
        # Confirming via snapshot updates button state; clicking active button does nothing.
        model.on_state(host_state(executor="manager", epoch=str(uuid4()), focus="manager_omp"))
        sender.sent.clear()
        y2, x2, _ = {role: (y, x, label) for role, y, x, label in model.host_buttons()}["manager"]
        model.handle_input(sgr(0, x2 + 1, y2) + sgr(0, x2 + 1, y2, True))
        self.assertEqual([], sender.sent)


class StalePendingAndNoApprovalUiTests(unittest.TestCase):
    def test_stale_pending_never_renders_approval_prompt_or_sends_decision(self):
        epoch = str(uuid4())
        approval = str(uuid4())
        commands = [f"echo step-{i}" for i in range(1, 3)]
        state = host_state(executor="manager", epoch=epoch,
                           pending={"approval_id": approval, "commands": commands})
        for rows, cols in ((12, 30), (24, 100)):
            with self.subTest(rows=rows, cols=cols):
                model, sender = make_host(state, rows=rows, cols=cols)
                model.handle_input(bytes([PREFIX]) + b"i")
                render(model, rows, cols)
                panel = "\n".join(model.panel_lines())
                self.assertIn("Host 상세", panel)
                self.assertIn("Manager 직접 실행 가능", panel)
                self.assertIn("Worker 전환까지 유지", panel)
                self.assertNotIn("Ctrl-Y 전체 승인", panel)
                # Old approval keys do not send decide_host_commands.
                model.handle_input(b"\x01")
                model.handle_input(b"\x19")
                model.handle_input(b"\x0e")
                self.assertEqual([], sender.sent)


if __name__ == "__main__":
    unittest.main()
