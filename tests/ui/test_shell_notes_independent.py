"""Independent QA tests for the 4 user-approved shell note fixes (UI seam).

Seam: ``ProductModel`` input/state/render + ``view.draw`` (``FakeWindow``).
Covers gaps not already verified by ``test_shell_panel.py``,
``test_shell_tabs_independent.py`` and ``test_shared_host_local_control_ui_independent.py``:
1. Manager/Worker order, live-only batch switch, pending lock, missing epoch refusal,
   rejection preservation and main-restart UI view.
2. Double-click vs ``[n/m]`` opening the identical detail panel, ``R`` rename validation,
   multiline paste refusal, backspace/UTF-8 error recovery, target-change invalidation,
   pending rename guard and minimum-screen rename render.
3. Detail section separation/highlight attributes with real non-zero accent color,
   narrow/boundary widths (30, 69, 70), remote_ready width check and 13-tab scrolled navigation.
4. Extra-tab close button/key protection: gap/release/right-click/stale painted_tabs ignores,
   non-Y cancel, mouse swallowing during modal, obscured/overflow render leaving ``shown=False``,
   and target mutation invalidating an open close confirmation.
"""

from __future__ import annotations

import curses
import unittest
from unittest import mock
from uuid import uuid4

from wcwidth import wcswidth

from independent_support_cw06 import RecordingSender
from test_product_view_width import FakeWindow, _ACS, render
from test_shared_host_local_control_ui_independent import click, host_state
from test_shell_tabs_independent import _row
from workbench.contracts.v1 import PaneId
from workbench.ui.product import view
from workbench.ui.product.input import PASTE_END, PASTE_START, Paste
from workbench.ui.product.model import ProductModel


def _make(count=2, rows=24, cols=100, *, focus="host_shell"):
    state = host_state(focus=focus)
    state["panes"]["host_shell"]["session_id"] = "main-pty-session"
    state["shell_tabs"] = [_row("main", title="Host", epoch="ep-main")] + [
        _row(str(uuid4()), title=f"서버{i}", gen=i, epoch=f"ep-{i}") for i in range(1, count)
    ]
    sender = RecordingSender()
    model = ProductModel(sender, rows, cols, clock=lambda: 1000.0)
    model.apply_snapshot(state)
    sender.sent.clear()
    return model, sender, state


def _sgr(button, x, y, release=False):
    end = "m" if release else "M"
    return f"\x1b[<{button};{x + 1};{y + 1}{end}".encode()


def _draw_with_attrs(model, rows, cols, *, pair_number=1):
    model.resize(rows, cols)
    win = FakeWindow(rows, cols)
    colors = mock.Mock()
    colors.pair.return_value = pair_number
    calls = []
    addch_calls = []

    def capture(y, x, text, n, attr=0):
        calls.append((y, x, text[:n], attr))

    def capture_ch(*args):
        addch_calls.append(args)

    with (
        mock.patch.multiple(curses, create=True, **_ACS),
        mock.patch.object(curses, "color_pair", side_effect=lambda n: n << 8, create=True),
        mock.patch.object(curses, "curs_set"),
        mock.patch.object(view, "_attributes", return_value=0),
        mock.patch.object(win, "addnstr", side_effect=capture),
        mock.patch.object(win, "addch", side_effect=capture_ch),
    ):
        view.draw(win, model, colors)
    return calls, addch_calls, colors


class Area1ExecutorOrderAndBatchTests(unittest.TestCase):
    def test_button_order_excludes_closed_tabs_and_preserves_manager_focus(self):
        model, sender, state = _make(3, rows=24, cols=100, focus="manager_omp")
        closed_id = str(uuid4())
        state["shell_tabs"].append(_row(closed_id, title="종료탭", state="closed", epoch="ep-closed"))
        model.on_state(state)

        buttons = model.host_buttons()
        self.assertEqual(["manager", "worker"], [b[0] for b in buttons])
        self.assertLess(buttons[0][2], buttons[1][2])
        self.assertIn("M Manager", model.footer())
        self.assertLess(model.footer().index("M Manager"), model.footer().index("W Worker"))

        # Click [Manager] while focus is on MANAGER_OMP: only live tabs are targeted; focus stays.
        _, my, mx, _ = buttons[0]
        model.handle_input(click(mx, my))
        self.assertEqual(PaneId.MANAGER_OMP, model.focus)
        self.assertEqual(1, len(sender.sent))
        kind, fields, payload, rid = sender.sent[0]
        self.assertEqual(("shell_tab", b""), (kind, payload))
        self.assertEqual("executor_all", fields["op"])
        self.assertEqual("manager", fields["executor"])
        self.assertEqual(
            [row["shell_id"] for row in state["shell_tabs"][:3]],
            [t["shell_id"] for t in fields["targets"]],
        )
        self.assertNotIn(closed_id, [t["shell_id"] for t in fields["targets"]])

        # While executor_all is pending, a second switch and typing on an extra tab are held.
        model.shell_tabs.select(state["shell_tabs"][1]["shell_id"])
        model.handle_input(b"\x1di")
        model.handle_input(b"W")
        self.assertEqual(1, len(sender.sent))
        self.assertIn("상태 확인", model.notice)
        self.assertTrue(model.shell_tabs.input(b"echo nope"))
        self.assertEqual(1, len(sender.sent))

        # Rejection keeps previous server-confirmed worker state and notifies user.
        model.on_result({"id": rid, "ok": False, "detail": "shell_target_changed"})
        self.assertEqual("worker", model.host_control()["executor"])
        self.assertIn("거절", model.notice)

    def test_missing_epoch_on_live_tab_refuses_batch_switch_without_sending(self):
        model, sender, state = _make(2)
        state["shell_tabs"][1]["epoch"] = ""
        model.on_state(state)
        model.shell_tabs.executor("manager")
        self.assertEqual([], sender.sent)
        self.assertIn("상태 확인", model.notice)

    def test_restarted_main_worker_with_manager_extra_tab_shows_other_shared(self):
        model, _sender, state = _make(2, rows=24, cols=100)
        state["shell_tabs"][0].update(generation=2, executor="worker", epoch="ep-main-2")
        state["shell_tabs"][1].update(executor="manager", epoch="ep-1-m")
        model.on_state(state)
        line1, line2 = model.status_lines()
        self.assertIn("다음 Worker", line1)
        self.assertIn("다른 탭 M공유", line2)
        self.assertIn("사용자 화면 비공유", line2)


class Area2DoubleClickListAndRenameTests(unittest.TestCase):
    def test_double_click_and_collapsed_list_open_identical_details_and_guard_timing(self):
        model, sender, state = _make(3, rows=24, cols=100, focus="manager_omp")
        btns = model.shell_tabs.buttons(100)
        y = model.visible_boxes()[PaneId.HOST_SHELL][0]
        btn_main = next(b for b in btns if b[0] == "main")
        btn_tab1 = next(b for b in btns if b[0] == state["shell_tabs"][1]["shell_id"])

        # Slow two clicks (>0.4s) do NOT open details.
        model.handle_input(click(btn_main[1] + 1, y), now=10.0)
        model.handle_input(click(btn_main[1] + 1, y), now=10.5)
        self.assertIsNone(model.host_panel)

        # Fast clicks across DIFFERENT tabs do NOT open details.
        model.handle_input(click(btn_main[1] + 1, y), now=20.0)
        model.handle_input(click(btn_tab1[1] + 1, y), now=20.1)
        self.assertIsNone(model.host_panel)
        self.assertEqual(state["shell_tabs"][1]["shell_id"], model.shell_tabs.selected)
        self.assertEqual(PaneId.MANAGER_OMP, model.focus)

        # Fast double-click on the same tab opens details.
        model.handle_input(click(btn_tab1[1] + 1, y), now=21.0)
        model.handle_input(click(btn_tab1[1] + 1, y), now=21.1)
        self.assertIsNotNone(model.host_panel)
        double_click_lines = model.panel_lines()

        # Close panel, shrink to force [n/m], click [2/3]: identical detail panel content.
        model.handle_input(b"q")
        self.assertIsNone(model.host_panel)
        model.resize(24, 36)
        narrow_btns = model.shell_tabs.buttons(36)
        self.assertEqual("list", narrow_btns[0][0])
        self.assertEqual("[2/3]", narrow_btns[0][3])
        narrow_y = model.visible_boxes()[PaneId.HOST_SHELL][0]
        model.handle_input(click(narrow_btns[0][1], narrow_y), now=22.0)
        self.assertIsNotNone(model.host_panel)
        # Restore same viewport size to compare panel_lines() 1:1.
        model.resize(24, 100)
        # Double-click on the same tab opens details; no shell_tab ops were sent (ignore viewport resize).
        self.assertEqual(double_click_lines, model.panel_lines())
        self.assertEqual(
            [],
            [s for s in sender.sent if s[0] != "resize" and s[1].get("op") != "resize"],
        )

    def test_focus_new_swallows_click_until_esc_and_list_click_cancels_non_focus_modal(self):
        model, _sender, _state = _make(3, rows=24, cols=36)
        model.shell_tabs.mode = "creating"
        model.shell_tabs.focus_new = True
        list_btn = model.shell_tabs.buttons(36)[0]
        y = model.visible_boxes()[PaneId.HOST_SHELL][0]
        # While focus_new creation is in flight, clicks are swallowed; Esc cancels it.
        model.handle_input(click(list_btn[1], y))
        self.assertEqual("creating", model.shell_tabs.mode)
        self.assertTrue(model.shell_tabs.focus_new)
        self.assertIsNone(model.host_panel)
        model.handle_input(b"\x1b", now=1)
        model.flush_input(now=2)
        self.assertEqual("", model.shell_tabs.mode)
        self.assertFalse(model.shell_tabs.focus_new)
        self.assertIn("취소", model.notice)
        # Clicking [n/m] directly clears a non-focus modal and opens the detail panel.
        model.shell_tabs.mode = "close"
        model.handle_input(click(list_btn[1], y))
        self.assertEqual("", model.shell_tabs.mode)
        self.assertIsNotNone(model.host_panel)

    def test_rename_validation_paste_backspace_utf8_and_target_change_guards(self):
        model, sender, state = _make(2, rows=11, cols=30)
        model.handle_input(b"\x1di")
        model.handle_input(b"R")
        self.assertEqual("rename", model.shell_tabs.mode)

        # Empty / whitespace-only
        model.handle_input(b"   \r")
        self.assertEqual([], sender.sent)
        self.assertIn("1~32", model.notice)

        # Too long (>32 chars)
        model.handle_input(b"\x7f" * 5)
        model.handle_input(b"a" * 33 + b"\r")
        self.assertEqual([], sender.sent)
        self.assertIn("1~32", model.notice)

        # Same as current title
        model.handle_input(b"\x7f" * 40)
        model.handle_input(b"Host\r")
        self.assertEqual([], sender.sent)
        self.assertIn("현재 이름", model.notice)

        # Multiline paste rejected
        model.shell_tabs._edit_name(Paste(PASTE_START + b"line1\nline2" + PASTE_END))
        self.assertEqual([], sender.sent)
        self.assertIn("한 줄", model.notice)

        # Invalid UTF-8 clears name and recovers cleanly
        model.handle_input(b"\xff\xfe")
        self.assertEqual("", model.shell_tabs.name)
        self.assertIn("잘못된 문자", model.notice)

        # Backspace editing + minimum-screen rename render fits 30x11
        model.handle_input("가나".encode("utf-8"))
        model.handle_input(b"\x7f")
        self.assertEqual("가", model.shell_tabs.name)
        calls, _addch, _colors = _draw_with_attrs(model, 11, 30)
        # Text rows (y>=4, x>0) fit strictly inside the box margins; backdrop fills width 30.
        self.assertTrue(
            all(y < 11 and wcswidth(text) <= (30 if x == 0 and not text.strip() else 29)
                for y, x, text, _a in calls),
            calls,
        )

        # Target change while rename is open blocks Enter without sending
        state["shell_tabs"][0]["title"] = "변경됨"
        model.on_state(state)
        self.assertEqual(["대상 변경 · Esc 취소"], model.shell_tabs.lines())
        model.handle_input(b"\r")
        self.assertEqual([], sender.sent)
        model.handle_input(b"\x1b", now=1)
        model.flush_input(now=2)
        self.assertEqual("", model.shell_tabs.mode)
        self.assertIsNone(model.host_panel)

    def test_rename_pending_blocks_second_rename_and_ignores_mismatched_result(self):
        model, sender, state = _make(2, rows=24, cols=100)
        model.handle_input(b"\x1di")
        model.handle_input(b"R")
        model.handle_input(b"NewName\r")
        self.assertEqual(1, len(sender.sent))
        rid = sender.sent[0][3]

        # Second rename refused while pending
        model.handle_input(b"\x1di")
        model.handle_input(b"R")
        self.assertEqual("", model.shell_tabs.mode)
        self.assertIn("이전 요청", model.notice)

        # Mismatched generation in result does NOT overwrite title
        model.on_result({"id": rid, "ok": True, "shell_id": "main", "generation": 99})
        self.assertEqual("Host", model.shell_tabs.tabs["main"]["title"])
        self.assertIsNone(model.shell_tabs.rename_pending)
        self.assertIn("바뀌었습니다", model.notice)


class Area3SeparationAccentAndNavigationTests(unittest.TestCase):
    def test_panel_highlights_selected_row_sections_and_footer_with_nonzero_accent(self):
        # Wide centered 2-column modal (24x100): dimmed backdrop, color_pair accent,
        # selected vs unselected row contrast, rendered hit click, and info page sections.
        model, _sender, state = _make(3, rows=24, cols=100)
        state["shell_tabs"][1]["title"] = "한글서버"
        model.on_state(state)
        model.shell_tabs.select(state["shell_tabs"][1]["shell_id"])
        model.handle_input(b"\x1di")
        pair_num = 3
        accent = pair_num << 8
        calls, addch_calls, colors = _draw_with_attrs(model, 24, 100, pair_number=pair_num)
        self.assertTrue(colors.pair.called)
        self.assertTrue(addch_calls and all(c[-1] & curses.A_DIM for c in addch_calls))

        selected = next(c for c in calls if c[2].startswith("▶") and "한글서버" in c[2])
        unselected = next(c for c in calls if "01" in c[2] and "Host" in c[2] and not c[2].startswith("▶"))
        banner = next(c for c in calls if "셸 상세" in c[2])
        close_btn = next(c for c in calls if c[2] == "[X 닫기]")
        self.assertEqual(curses.A_BOLD | curses.A_REVERSE, selected[3])
        self.assertFalse(unselected[3] & curses.A_REVERSE)
        self.assertEqual(curses.A_BOLD | accent, banner[3])
        self.assertEqual(curses.A_BOLD | accent, close_btn[3])
        # Rendered Hangul name row aligns cleanly inside the centered modal border.
        self.assertTrue(all(wcswidth(line) == min(96, 100 - 4) for line in model.panel_lines()))

        # Clicking the rendered unselected row switches selection in the wide modal.
        model.handle_input(click(unselected[1], unselected[0]))
        self.assertEqual("main", model.shell_tabs.selected)

        # Info page exposes separated section headings with accent style.
        model.handle_input(b"I")
        info_calls, _addch, _colors = _draw_with_attrs(model, 24, 100, pair_number=pair_num)
        info_text = "\n".join(text for _y, _x, text, _a in info_calls)
        self.assertIn("─ 선택한 셸", info_text)
        section_call = next(c for c in info_calls if c[2].startswith("─ 선택한 셸"))
        self.assertEqual(curses.A_BOLD | accent, section_call[3])

        # Narrow fallback panel (11x30) keeps selected-row reverse, accent sections and footer.
        narrow, _s2, st2 = _make(3, rows=11, cols=30)
        narrow.shell_tabs.select(st2["shell_tabs"][1]["shell_id"])
        narrow.handle_input(b"\x1di")
        ncalls, _naddch, _ncolors = _draw_with_attrs(narrow, 11, 30, pair_number=pair_num)
        by_y = {y: (text, attr) for y, _x, text, attr in ncalls}
        self.assertTrue(by_y[0][1] & (curses.A_REVERSE | curses.A_BOLD))
        self.assertFalse(by_y[1][1] & curses.A_REVERSE)
        self.assertEqual(curses.A_REVERSE | curses.A_BOLD | accent, by_y[2][1])
        for y, (text, attr) in by_y.items():
            if text.startswith("─ ") or y >= 8:
                self.assertEqual(curses.A_BOLD | accent, attr, (y, text, attr))

    def test_width_boundary_69_vs_70_and_30_footer_visibility(self):
        for cols, expect_compact in ((30, True), (69, True), (70, False)):
            with self.subTest(cols=cols):
                model, _sender, state = _make(2, rows=15, cols=cols)
                model.shell_tabs.select(state["shell_tabs"][1]["shell_id"])
                l1, l2 = model.status_lines()
                self.assertLessEqual(wcswidth(l1), cols - 1, l1)
                self.assertLessEqual(wcswidth(l2), cols - 1, l2)
                if expect_compact:
                    self.assertIn("모든 셸→M/W", l2)
                else:
                    self.assertIn("모든 셸 전환", l2)
                    self.assertIn("X 닫기", l2)
        # At 30 cols without notice, footer keeps Ctrl-] i and X 닫기 within clip width.
        model30, _s, _st = _make(2, rows=11, cols=30)
        win = render(model30, 11, 30)
        footer_drawn = win.line(10)
        self.assertIn("Ctrl-] i", footer_drawn)
        self.assertIn("X 닫기", footer_drawn)

    def test_many_tabs_arrow_wrap_window_slide_and_stale_click_protection(self):
        model, sender, state = _make(13, rows=11, cols=30)
        model.handle_input(b"\x1di")
        render(model, 11, 30)

        # Left arrow from index 0 wraps to last tab (index 12) and slides visible window.
        model.handle_input(b"\x1b[D")
        last_id = state["shell_tabs"][-1]["shell_id"]
        self.assertEqual(last_id, model.shell_tabs.selected)
        self.assertNotEqual(model.host_panel.painted_tabs, model.shell_tabs.panel_identity())

        # Stale click before repaint is ignored.
        model.handle_input(click(4, 2))
        self.assertEqual(last_id, model.shell_tabs.selected)

        # After repaint, clicking first tab row (0-based y=1, 1-based event.y=2) selects
        # the first tab in the SLIDED window (not main).
        render(model, 11, 30)
        expected_id = model.shell_tabs.visible_tabs()[0][1]
        self.assertNotEqual("main", expected_id)
        model.handle_input(click(4, 1))
        self.assertEqual(expected_id, model.shell_tabs.selected)

        # Right arrow wraps back cleanly past end to main.
        model.handle_input(b"\x1b[C")
        model.handle_input(b"\x1b[C")
        self.assertEqual("main", model.shell_tabs.selected)
        self.assertEqual([], sender.sent)

    def test_panel_row_clip_observation_for_remote_ready_at_30_cols(self):
        # Verify view.draw() never exceeds cols-1 even when a row's raw state text is wide ("원격 준비").
        model, _sender, state = _make(2, rows=11, cols=30)
        state["shell_tabs"][1].update(kind="ssh", state="remote_ready", ssh_destination="dgx")
        model.on_state(state)
        model.handle_input(b"\x1di")
        calls, _addch, _colors = _draw_with_attrs(model, 11, 30)
        self.assertTrue(all(wcswidth(text) <= 29 for _y, _x, text, _a in calls), calls)


class Area4CloseAndTargetProtectionTests(unittest.TestCase):
    def test_panel_close_click_on_main_shows_restart_guide_and_ignores_gap_release_right_click(self):
        model, sender, _state = _make(2, rows=11, cols=30)
        model.handle_input(b"\x1di")
        render(model, 11, 30)

        # Release, right-click, and gap between [R 이름] and [X 닫기] do nothing.
        model.handle_input(_sgr(0, 12, 9, release=True))
        self.assertEqual("", model.shell_tabs.mode)
        model.handle_input(_sgr(2, 12, 9))
        self.assertEqual("", model.shell_tabs.mode)
        model.handle_input(click(9, 9))
        self.assertEqual("", model.shell_tabs.mode)

        # Clicking [X 닫기] on main explains Ctrl-] Ctrl-k + Enter restart and never opens close modal.
        render(model, 11, 30)
        model.handle_input(click(12, 9))
        self.assertEqual("", model.shell_tabs.mode)
        self.assertIn("Ctrl-] Ctrl-k", model.notice)
        self.assertIn("Enter", model.notice)
        self.assertEqual([], sender.sent)

    def test_close_modal_swallows_mouse_cancels_on_other_key_and_blocks_if_obscured(self):
        model, sender, state = _make(2, rows=24, cols=100)
        tab2 = state["shell_tabs"][1]["shell_id"]
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        model.handle_input(b"x")
        self.assertEqual("close", model.shell_tabs.mode)

        # If terminal is too small, draw() must NOT mark shown=True.
        render(model, 5, 20)
        self.assertFalse(model.shell_tabs.shown)
        model.handle_input(b"Y")
        self.assertEqual([], sender.sent)

        # Repaint properly, then verify mouse clicks are swallowed while modal is open.
        render(model, 24, 100)
        self.assertTrue(model.shell_tabs.shown)
        model.handle_input(click(4, 1))  # would click main row behind modal
        self.assertEqual(tab2, model.shell_tabs.selected)
        self.assertEqual("close", model.shell_tabs.mode)
        self.assertEqual([], sender.sent)

        # Any key other than Y cancels close without sending.
        model.handle_input(b"n")
        self.assertEqual("", model.shell_tabs.mode)
        self.assertEqual([], sender.sent)

    def test_target_mutation_during_close_confirmation_refuses_y(self):
        mutations = (
            ("epoch", "ep-new"),
            ("state", "running"),
            ("command_id", "cmd-1"),
            ("task_id", "task-1"),
            ("title", "이름바뀜"),
            ("generation", 2),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                model, sender, state = _make(2, rows=24, cols=100)
                model.handle_input(b"\x1di")
                model.handle_input(b"\x1b[C")
                model.handle_input(b"x")
                render(model, 24, 100)
                self.assertTrue(model.shell_tabs.shown)

                state["shell_tabs"][1][field] = value
                model.on_state(state)
                self.assertFalse(model.shell_tabs.shown)
                self.assertEqual(["대상 변경 · Esc 취소"], model.shell_tabs.lines())
                model.handle_input(b"Y")
                self.assertEqual(
                    [],
                    [s for s in sender.sent if s[1].get("op") != "resize"],
                )

    def test_default_host_control_keys_are_blocked_on_extra_tab(self):
        model, sender, state = _make(2, rows=24, cols=100)
        model.shell_tabs.select(state["shell_tabs"][1]["shell_id"])
        for key in ("t", "c", "H", "K", "x"):
            with self.subTest(key=key):
                self.assertTrue(model.shell_tabs.block_command(key))
                self.assertIn("기본 Host 제어 불가", model.notice)
        self.assertEqual([], sender.sent)


if __name__ == "__main__":
    unittest.main()
