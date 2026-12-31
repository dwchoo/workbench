import curses
import os
import select
import time
import subprocess
import sys
import termios
import unittest
from unittest import mock
from uuid import uuid4

from wcwidth import wcswidth

from workbench.ui.product import view
from test_shared_host_local_control_ui_independent import click, host_state, make_host
from test_product_view_width import FakeWindow, _ACS, render
from test_shell_tabs_independent import _row


def setup_tabs(count=2, rows=24, cols=100):
    state = host_state(focus="host_shell")
    state["shell_tabs"] = [_row("main", title="Host", epoch="first")] + [
        _row(str(uuid4()), title=f"서버{i}", gen=i, epoch=f"e{i}") for i in range(1, count)]
    model, sender = make_host(state, rows, cols)
    sender.sent.clear()
    return model, sender, state


class ShellPanelTests(unittest.TestCase):
    def test_reselect_clears_only_the_missing_target_hint(self):
        for warning in ("", "입력 보류 · 다른 경고"):
            model, sender, state = setup_tabs(7, 63, 108)
            model.handle_input(b"\x1di")
            model.handle_input(b"\x1b[D")
            state["shell_tabs"].pop()
            model.on_state(state)
            self.assertIn("다시 선택", model.notice)
            if warning:
                model.notice = warning
            render(model, 63, 108)
            model.handle_input(click(10, 27))
            self.assertEqual(state["shell_tabs"][1]["shell_id"], model.shell_tabs.selected)
            self.assertNotIn("다시 선택", "\n".join(model.panel_lines()))
            model.handle_input(b"\x1b", now=1)
            model.flush_input(now=2)
            self.assertIsNone(model.host_panel)
            self.assertNotIn("다시 선택", model.footer())
            self.assertEqual(warning, model.notice)
            self.assertFalse(sender.sent)

    def test_close_success_explains_reselection_once_until_a_valid_choice(self):
        for inline in (False, True):
            model, sender, state = setup_tabs(7, 63, 108)
            model.handle_input(b"\x1di")
            model.handle_input(b"\x1b[D")
            model.handle_input(b"X")
            render(model, 63, 108)
            model.handle_input(b"Y")
            state["shell_tabs"].pop()
            model.on_result(dict(id=sender.sent[-1][3], ok=True, snapshot=state if inline else None))
            model.on_state(state)
            model.on_state(state)
            lines = "\n".join(model.panel_lines())
            self.assertEqual(1, lines.count("다시 선택"))
            self.assertIn("닫기 완료", lines)
            self.assertNotIn("대상 변경", lines)
            self.assertFalse(model.shell_tabs.current)
            render(model, 63, 108)
            model.handle_input(click(10, 27))
            self.assertNotIn("다시 선택", model.notice)
            self.assertEqual(1, len(sender.sent))

    def test_remote_ready_state_fits_beside_a_long_name_at_30_columns(self):
        model, _, state = setup_tabs(2, 11, 30)
        state["shell_tabs"][1].update(title="한글이름이긴원격서버", state="remote_ready")
        model.on_state(state)
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        win = render(model, 11, 30)
        selected = next(text for y, x, text in win.drawn if y == 2 and text.startswith("▶"))
        self.assertTrue(selected.endswith("원격 준비"), selected)
        self.assertLessEqual(wcswidth(selected), 29)

    def test_success_without_snapshot_blocks_input_and_switch_until_state(self):
        model, sender, state = setup_tabs()
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        model.handle_input(b"M")
        model.on_result(dict(id=sender.sent[-1][3], ok=True, executor="manager"))
        model.handle_input(b"q")
        model.handle_input(b"z")
        model.handle_input(b"\x1di")
        model.handle_input(b"W")
        self.assertEqual(1, len(sender.sent))
        for row in state["shell_tabs"]:
            row.update(executor="manager", epoch="next")
        model.on_state(state)
        model.handle_input(b"W")
        self.assertEqual(["next", "next"], [t["epoch"] for t in sender.sent[-1][1]["targets"]])

    def test_x_without_selection_keeps_single_reselection_message(self):
        model, sender, state = setup_tabs()
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        state["shell_tabs"].pop()
        model.on_state(state)
        model.handle_input(b"X")
        text = "\n".join(model.panel_lines())
        self.assertNotIn("추가 탭에서만 가능", text)
        self.assertEqual(1, text.count("다시 선택"))
        self.assertFalse(sender.sent)

    def test_exited_host_does_not_claim_manager_sharing(self):
        for cols in (70, 108):
            model, _, state = setup_tabs(1, 24, cols)
            state["shell_tabs"][0].update(state="closed", executor="manager")
            state["panes"]["host_shell"]["alive"] = False
            model.on_state(state)
            self.assertNotIn("공유 중", model.status_lines()[1])
            self.assertIn("종료", model.status_lines()[1])

    def test_centered_shell_dashboard_keeps_task_and_warning_but_moves_ids_off_overview(self):
        for rows, cols, y, x in ((63, 108, 22, 6), (20, 80, 1, 2)):
            model, _, state = setup_tabs(7, rows, cols)
            state["boot"] = {"confirmation_required": True}
            state["shell_tabs"][1].update(ssh_destination="dgx", task_id="job", task_summary="학습",
                                           state="remote_ready")
            model.on_state(state)
            model.handle_input(b"\x1di")
            model.handle_input(b"\x1b[C")
            win = render(model, rows, cols)
            self.assertTrue(any((r, c) == (y, x) and t.startswith("╭") for r, c, t in win.drawn))
            lines = model.panel_lines()
            self.assertEqual(min(19, rows - 2), len(lines))
            self.assertTrue(all(wcswidth(line) == min(96, cols - 4) for line in lines))
            text = "\n".join(lines)
            for label in ("셸 상세", "7개", "▶", "● 원격 준비", "SSH", "dgx", "학습", "경고", "재부팅"):
                self.assertIn(label, text)
            self.assertNotIn(state["shell_tabs"][1]["shell_id"], text)
            self.assertIn("│", lines[4][1:-1])

    def test_wide_keycaps_follow_rendered_coordinates_and_ignore_stale_clicks(self):
        for label, op in (("[R 이름]", "rename"), ("[X 닫기]", "close"), ("[N 새 셸]", "new_local"),
                          ("[M Manager]", "manager"), ("[W Worker]", "worker")):
            model, sender, state = setup_tabs(3, 63, 108)
            model.handle_input(b"\x1di")
            model.handle_input(b"\x1b[C")
            win = render(model, 63, 108)
            self.assertTrue(any(t == label for _, _, t in win.drawn), label)
            y, x, _ = next(c for c in win.drawn if c[2] == label)
            state["shell_tabs"][1]["epoch"] = "changed"
            model.on_state(state)
            model.handle_input(click(x, y))
            self.assertFalse(model.shell_tabs.mode)
            self.assertFalse(sender.sent)
            render(model, 63, 108)
            model.handle_input(click(x + wcswidth(label) - 1, y))
            if op in ("rename", "close"):
                self.assertEqual(op, model.shell_tabs.mode)
                self.assertFalse(sender.sent)
            else:
                fields = sender.sent[-1][1]
                self.assertEqual(op, fields.get("executor", fields["op"]))
            self.assertFalse(any(s[0] == "input" for s in sender.sent))

    def test_list_has_per_shell_roles_and_distinguishes_unread_and_active_assignment(self):
        model, _, state = setup_tabs(3, 63, 108)
        state["shell_tabs"][1].update(executor="manager", signal="error")
        model.on_state(state)
        model.shell_tabs.unread.add(state["shell_tabs"][2]["shell_id"])
        model.handle_input(b"\x1di")
        lines = model.panel_lines()
        for n, role in enumerate(("W", "M", "W"), 4):
            self.assertIn(" " + role + " ", lines[n].split("│")[1])
        self.assertIn("!", lines[5])
        self.assertIn("•", lines[6])
        self.assertIn("혼합", "\n".join(lines))
        self.assertIn("다른 탭", "\n".join(lines))

    def test_modal_grows_with_content_and_dims_the_underlying_workspace(self):
        for count, height in ((4, 18), (7, 19), (13, 24)):
            model, _, _ = setup_tabs(count, 63, 108)
            model.handle_input(b"\x1di")
            win = FakeWindow(63, 108)
            win.addch = mock.Mock()
            with mock.patch.multiple(curses, create=True, **_ACS), mock.patch.object(curses, "curs_set"), \
                    mock.patch.object(view, "_attributes", return_value=0):
                view.draw(win, model, object())
            self.assertEqual(height, len(model.panel_lines()))
            self.assertTrue(win.addch.called)
            self.assertTrue(all(c.args[-1] & curses.A_DIM for c in win.addch.call_args_list))

    def test_wide_dialogs_match_panel_and_keep_confirmation_hidden_after_draw_failure(self):
        model, sender, state = setup_tabs(2, 63, 108)
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        model.handle_input(b"R")
        model.handle_input("한글".encode())
        win = render(model, 63, 108)
        self.assertTrue(any(t.startswith("╭") for _, _, t in win.drawn))
        self.assertTrue(any("한글▏" in t for _, _, t in win.drawn))
        model.handle_input(b"\x1b", now=1)
        model.flush_input(now=2)
        model.handle_input(b"\x1di")
        model.handle_input(b"x")
        win = render(model, 63, 108)
        self.assertTrue(any(t.startswith("╭") for _, _, t in win.drawn))
        self.assertIn("셸 닫기", " ".join(t for _, _, t in win.drawn))
        self.assertTrue(model.shell_tabs.shown)
        with mock.patch.object(FakeWindow, "refresh", side_effect=curses.error):
            render(model, 63, 108)
        model.handle_input(b"Y")
        self.assertFalse(sender.sent)

    def test_warning_and_reselect_survive_together_after_deletion(self):
        model, sender, state = setup_tabs(2, 20, 80)
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        state["boot"] = {"confirmation_required": True}
        state["shell_tabs"].pop()
        model.on_state(state)
        model.handle_input(b"X")
        text = "\n".join(model.panel_lines())
        self.assertIn("경고", text)
        self.assertEqual(1, text.count("다시 선택"))
        self.assertFalse(sender.sent)

    def test_rename_ime_anchor_follows_wide_input(self):
        model, _, _ = setup_tabs(2, 63, 108)
        model.handle_input(b"\x1di")
        model.handle_input(b"R")
        model.handle_input("한글".encode())
        win = FakeWindow(63, 108)
        with mock.patch.multiple(curses, create=True, **_ACS), mock.patch.object(curses, "curs_set"), \
                mock.patch.object(view, "_attributes", return_value=0), mock.patch.object(win, "move") as move:
            view.draw(win, model, object())
        y, x, _ = next(c for c in win.drawn if "한글▏" in c[2])
        move.assert_called_with(y, x + 4)

    def test_action_notice_visible_after_paging_without_leaving_wide_info(self):
        for rows, cols, expected_page in ((11, 30, 0), (24, 79, 0), (24, 100, 1)):
            for key, label in ((b"X", "Ctrl-] Ctrl-k"), (b"E", "추가 탭"), (b"D", "추가 탭"),
                               (b"M", "응답 대기"), (b"W", "응답 대기")):
                with self.subTest(cols=cols, key=key):
                    model, _, _ = setup_tabs(3, rows, cols)
                    model.handle_input(b"\x1di")
                    render(model, rows, cols)
                    model.handle_input(b"\x1b[6~")
                    self.assertEqual(1, model.host_panel.page)
                    model.handle_input(key)
                    self.assertEqual(expected_page, model.host_panel.page)
                    self.assertIn(label, "\n".join(model.panel_lines()))

    def test_async_notice_returns_to_first_page_only_in_compact_layout(self):
        for rows, cols, expected in ((11, 30, 0), (24, 79, 0), (24, 100, 1)):
            for key, ok, label in ((b"M", True, "Manager"), (b"W", False, "거절"), (b"D", False, "거절")):
                model, sender, state = setup_tabs(2, rows, cols)
                state["shell_tabs"][1]["kind"] = "ssh"
                model.on_state(state)
                model.handle_input(b"\x1di")
                model.handle_input(b"\x1b[C")
                model.handle_input(key)
                render(model, rows, cols)
                model.handle_input(b"\x1b[6~")
                self.assertEqual(1, model.host_panel.page)
                model.on_result(dict(id=sender.sent[-1][3], ok=ok, executor="manager", detail="shell_busy"))
                self.assertEqual(expected, model.host_panel.page)
                self.assertIn(label, "\n".join(model.panel_lines()))

    def test_compact_closed_shell_has_no_assigned_role(self):
        model, _, state = setup_tabs(2, 11, 30)
        state["shell_tabs"][1].update(state="closed", executor="manager")
        model.on_state(state)
        model.handle_input(b"\x1di")
        self.assertIn(" -  종료", model.panel_lines()[2])

    def test_single_host_click_and_panel_apply_to_all_after_snapshot(self):
        model, sender, state = setup_tabs(1)
        _, y, x, _ = model.host_buttons()[0]
        model.handle_input(click(x, y))
        self.assertEqual([("shell_tab", dict(op="executor_all", executor="manager",
                          targets=[dict(shell_id="main", generation=1, epoch="first")]), b"")],
                         [s[:3] for s in sender.sent])
        self.assertEqual("worker", model.host_control()["executor"])
        state["shell_tabs"][0].update(executor="manager", epoch="second")
        model.on_result(dict(id=sender.sent[-1][3], ok=True, executor="manager", snapshot=state))
        self.assertEqual("manager", model.host_control()["executor"])
        self.assertIn("모든 셸", model.notice)
        model.handle_input(b"\x1di")
        self.assertIn("모든 셸", "\n".join(model.panel_lines()))
        model.handle_input(b"W")
        self.assertEqual(dict(op="executor_all", executor="worker",
                              targets=[dict(shell_id="main", generation=1, epoch="second")]), sender.sent[-1][1])

    def test_minimum_panel_tracks_selection_and_pages_through_task_and_recovery(self):
        model, sender, state = setup_tabs(13, 11, 30)
        state["shell_tabs"][-1].update(ssh_destination="dgx", task_id="job", task_summary="학습")
        state["boot"] = {"confirmation_required": True}
        model.on_state(state)
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[D")
        render(model, 11, 30)
        lines = model.panel_lines()
        self.assertIn("▶13 서버12", "\n".join(lines))
        self.assertIn("모든 셸", "\n".join(lines[-3:]))
        self.assertIn("R 이름", "\n".join(lines[-3:]))
        self.assertIn("X 닫기", "\n".join(lines[-3:]))
        all_lines = []
        for page in range(model.host_panel.last + 1):
            lines = model.panel_lines()
            self.assertEqual(11, len(lines))
            self.assertTrue(all(wcswidth(line) <= 29 for line in lines), lines)
            self.assertEqual(page, model.host_panel.page)
            all_lines.extend(lines)
            model.handle_input(b"\x1b[6~")
        for text in ("SSH dgx", "작업 job", "학습", "경고", "이전 스크롤 제외"):
            self.assertIn(text, "\n".join(all_lines))
        self.assertFalse(sender.sent)

    def test_drawn_row_and_rename_button_are_clickable(self):
        model, sender, state = setup_tabs(3, 11, 30)
        model.handle_input(b"\x1di")
        render(model, 11, 30)
        model.handle_input(click(4, 2))
        self.assertEqual(state["shell_tabs"][1]["shell_id"], model.shell_tabs.selected)
        render(model, 11, 30)
        model.handle_input(click(2, 9))
        self.assertEqual("rename", model.shell_tabs.mode)
        model.handle_input("한글".encode())
        model.handle_input(b"\r")
        self.assertEqual([dict(op="rename", shell_id=state["shell_tabs"][1]["shell_id"],
                               generation=1, title="한글")], [item[1] for item in sender.sent])

    def test_close_click_requires_painted_confirmation_and_leaves_input_in_details(self):
        model, sender, state = setup_tabs(2, 11, 30)
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        render(model, 11, 30)
        model.handle_input(click(12, 9))
        self.assertEqual("close", model.shell_tabs.mode)
        model.handle_input(b"Y")
        self.assertFalse(sender.sent)
        render(model, 11, 30)
        model.handle_input(b"Y")
        self.assertEqual([dict(op="close", shell_id=state["shell_tabs"][1]["shell_id"], generation=1)],
                         [item[1] for item in sender.sent])
        state["shell_tabs"].pop()
        model.on_result(dict(id=sender.sent[-1][3], ok=True, snapshot=state))
        self.assertIsNotNone(model.host_panel)
        model.handle_input(b"a")
        model.handle_input(b"\x1b[C")
        self.assertEqual("main", model.shell_tabs.selected)
        self.assertEqual(1, len(sender.sent))

    def test_normal_view_advertises_close_and_main_explains_restart(self):
        model, sender, _ = setup_tabs(2, 11, 30)
        self.assertIn("Ctrl-] i", model.footer())
        self.assertIn("X 닫기", model.footer())
        model.handle_input(b"\x1di")
        model.handle_input(b"x")
        self.assertIn("Ctrl-] Ctrl-k", model.notice)
        self.assertIn("Enter", model.notice)
        self.assertFalse(model.shell_tabs.mode)
        self.assertFalse(sender.sent)

    def test_close_rejections_leave_a_recovery_hint_and_esc_cancels(self):
        model, sender, _ = setup_tabs()
        model.handle_input(b"\x1di")
        model.handle_input(b"\x1b[C")
        model.handle_input(b"x")
        render(model, 24, 100)
        model.handle_input(b"\x1b", now=1)
        model.flush_input(now=2)
        self.assertFalse(model.shell_tabs.mode)
        self.assertFalse(sender.sent)
        for detail, hint in (("shell_busy", "작업"), ("shell_target_changed", "다시 선택"),
                             ("unsupported_shell_action", "지원")):
            model.handle_input(b"x")
            render(model, 24, 100)
            model.handle_input(b"Y")
            model.on_result(dict(id=sender.sent[-1][3], ok=False, detail="shell_tab refused: " + detail))
            self.assertIn(hint, model.notice)
            self.assertIn(model.notice, "\n".join(model.panel_lines()))
        self.assertEqual(["close"] * 3, [s[1]["op"] for s in sender.sent])

    def test_panel_emphasizes_selection_with_color_and_monochrome_contrast(self):
        model, _, _ = setup_tabs(3)
        model.handle_input(b"\x1di")
        win = FakeWindow(24, 100)
        colors = mock.Mock()
        colors.pair.return_value = 0
        with mock.patch.multiple(curses, create=True, **_ACS), mock.patch.object(curses, "curs_set"), \
                mock.patch.object(view, "_attributes", return_value=0), mock.patch.object(win, "addnstr") as draw:
            view.draw(win, model, colors)
        calls = [call.args for call in draw.call_args_list]
        selected = next(c for c in calls if c[2].startswith("▶ 01"))
        self.assertTrue(selected[4] & curses.A_REVERSE)
        self.assertFalse(next(c for c in calls if "서버1" in c[2])[4] & curses.A_REVERSE)
        self.assertTrue(next(c for c in calls if "[X 닫기]" in c[2])[4] & curses.A_BOLD)
        self.assertTrue(colors.pair.called)

    def test_all_shell_scope_visible_before_click_even_with_a_notice(self):
        for cols in (30, 80, 120):
            model, sender, state = setup_tabs(2, 11, cols)
            model.notice = "이전 요청 거절"
            for row in state["shell_tabs"]:
                model.shell_tabs.select(row["shell_id"])
                status = "\n".join(model.status_lines())
                self.assertIn("모든 셸", status)
                self.assertIn("공유", status)
                self.assertIn("Ctrl-] i", status)
            _, y, x, _ = model.host_buttons()[0]
            model.handle_input(click(x, y))
            self.assertEqual(["main", state["shell_tabs"][1]["shell_id"]],
                             [item["shell_id"] for item in sender.sent[-1][1]["targets"]])

    def test_status_separates_current_sharing_from_executor_actions(self):
        model, _, state = setup_tabs(2, 63, 108)
        for row in state["shell_tabs"]:
            model.shell_tabs.select(row["shell_id"])
            line = model.status_lines()[1]
            self.assertIn("현재: 사용자 화면 비공유", line)
            self.assertIn("모든 셸 전환: M 공유 / W 해제", line)

    def test_30_columns_preserve_warning_and_other_manager_sharing(self):
        model, sender, state = setup_tabs(2, 11, 30)
        state["boot"] = {"confirmation_required": True}
        state["shell_tabs"][1]["executor"] = "manager"
        model.on_state(state)
        first, second = model.status_lines()
        for label in ("초점", "입력", "실행", "다음", "경고", "타M공유", "Ctrl-] i"):
            self.assertIn(label, first + second)
        self.assertLessEqual(max(map(wcswidth, (first, second))), 29)

    def test_tall_panel_sections_separate_sharing_and_system_without_duplicate_status(self):
        model, _, state = setup_tabs(7, 63, 108)
        model.notice = "닫기 보류"
        model.handle_input(b"\x1di")
        lines = model.panel_lines()
        self.assertEqual(1, "\n".join(lines).count(model.notice))
        self.assertNotIn(model.status_lines()[1], "\n".join(lines))
        self.assertNotIn("시스템 상태", "\n".join(lines))
        win = render(model, 63, 108)
        self.assertTrue(any(t == "[I 정보]" for _, _, t in win.drawn))
        y, x, _ = next(c for c in win.drawn if c[2] == "[I 정보]")
        model.handle_input(click(x, y))
        pages = []
        for page in range(1, model.host_panel.last + 1):
            self.assertEqual(page, model.host_panel.page)
            pages.extend(model.panel_lines())
            model.handle_input(b"\x1b[6~")
        text = "\n".join(pages)
        for label in ("선택한 셸", "공유 안내", "시스템 상태", "Manager 입력 미확인", "대상 main"):
            self.assertIn(label, text)
        model.handle_input(b"I")
        self.assertEqual(lines, model.panel_lines())

    def test_real_curses_refreshes_tall_panel_on_an_owned_pty(self):
        master, slave = os.openpty()
        try:
            termios.tcsetwinsize(slave, (63, 108))
            child = subprocess.Popen(
                [sys.executable, "-B", "-c",
                 "import curses, test_shell_panel as t; curses.wrapper(t.draw_tall_panel)"],
                stdin=slave, stdout=slave, stderr=subprocess.PIPE,
                env=dict(os.environ, TERM="xterm-256color", LC_ALL="C.UTF-8",
                         PYTHONPATH=os.pathsep.join(sys.path), LINES="63", COLUMNS="108"))
            raw = bytearray()
            deadline = time.monotonic() + 8
            try:
                while time.monotonic() < deadline:
                    if select.select([master], [], [], 0.05)[0]:
                        raw.extend(os.read(master, 65536))
                    elif child.poll() is not None:
                        break
                self.assertEqual(0, child.wait(timeout=1), child.stderr.read().decode())
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
                child.stderr.close()
            output = raw.decode(errors="replace")
            self.assertIn("\x1b[46m", output)
            self.assertIn("\x1b[36m", output)
            self.assertIn("\x1b[32m", output)
            self.assertEqual(2, output.count("셸 상세"), output)
            self.assertEqual(2, output.count("[X 닫기]"), output)
        finally:
            os.close(slave)
            os.close(master)


def draw_tall_panel(win):
    model, _, _ = setup_tabs(2, 63, 108)
    colors = view._ColorPairs()
    view.draw(win, model, colors)
    border = model.host_buttons()[0][1]
    original = win.inch(border, 0)
    assert original & curses.A_ALTCHARSET
    model.handle_input(b"\x1di")
    view.draw(win, model, colors)
    dimmed = win.inch(border, 0)
    assert dimmed & curses.A_ALTCHARSET and dimmed & curses.A_DIM, (original, dimmed)
    model.handle_input(b"q")
    view.draw(win, model, colors)
    y = model.host_buttons()[0][1]
    model.handle_input(click(2, y), now=1)
    model.handle_input(click(2, y), now=1.1)
    view.draw(win, model, colors)
