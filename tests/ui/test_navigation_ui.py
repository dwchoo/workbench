import unittest

from test_shell_panel import setup_tabs, render
from workbench.contracts.v1 import PaneId

P = b"\x1d"


class NavigationTests(unittest.TestCase):
    def test_shell_list_to_info_and_back(self):
        for rows, cols in ((11, 30), (24, 100)):
            m, sender, state = setup_tabs(3, rows, cols)
            m.handle_input(P + b"i")
            for key, idx in ((b"j", 1), (b"\x1b[B", 2), (b"k", 1), (b"\x1b[A", 0), (b"j", 1)):
                m.handle_input(key)
                self.assertEqual(state["shell_tabs"][idx]["shell_id"], m.shell_tabs.selected)
            render(m, rows, cols)
            m.handle_input(b"\r")
            self.assertEqual(1, m.host_panel.page)
            m.handle_input(b"\x1b", now=1)
            m.flush_input(now=2)
            self.assertEqual(0, m.host_panel.page)
            self.assertFalse(sender.sent)

    def test_tab_cycles_actions_without_activating(self):
        for rows, cols in ((11, 30), (24, 100)):
            m, sender, _ = setup_tabs(2, rows, cols)
            m.handle_input(P + b"i")
            m.handle_input(b"j")
            for _ in range(5):
                m.handle_input(b"\t")
            m.handle_input(b"\x1b[Z")
            text = "\n".join(m.panel_lines())
            self.assertIn("▶[X 닫기]", text)
            self.assertIn("Enter 실행", text)
            self.assertNotIn("Enter 정보", text)
            self.assertFalse(sender.sent)
            self.assertFalse(m.shell_tabs.mode)
            m.handle_input(b"\r")
            self.assertEqual("close", m.shell_tabs.mode)
            m.handle_input(b"y")
            self.assertFalse(sender.sent)

    def test_prefix_navigation_and_safe_reserved_letters(self):
        m, sender, state = setup_tabs(3)
        for key, focus in ((b"k","manager_omp"), (b"h","worker_omp"), (b"j","host_shell")):
            m.handle_input(P + key)
            self.assertEqual(focus, m.focus.value)
            self.assertFalse(m.kill_confirm_open)
        m.handle_input(P + b"\t")
        self.assertEqual(state["shell_tabs"][1]["shell_id"], m.shell_tabs.selected)
        m.handle_input(P + b"h")
        self.assertEqual("main", m.shell_tabs.selected)
        m.handle_input(P + b"k")
        self.assertIs(PaneId.WORKER_OMP, m.focus)
        self.assertTrue(all(r[0] == "focus" for r in sender.sent))
        m.handle_input(P + b"\x0b")
        self.assertTrue(m.kill_confirm_open)
        m.handle_input(P + b"k")
        self.assertFalse(m.kill_confirm_open)
        self.assertFalse(sender.of("kill_pane"))
        m.handle_input(P + b"\x0f")
        self.assertTrue(sender.of("handoff"))

    def test_palette_search_by_korean_and_key_without_forwarding(self):
        for opener in (b"?", b" "):
            m, sender, _ = setup_tabs()
            m.handle_input(P + opener)
            self.assertTrue(m.menu_open)
            m.handle_input(b"/")
            search = "마우스".encode()
            m.handle_input(search[:2])
            m.handle_input(search[2:])
            self.assertIn("마우스", "".join(m.menu_lines()))
            self.assertNotIn("강제 종료", "".join(m.menu_lines()))
            m.handle_input(b"\r")
            self.assertFalse(m.mouse_capture)
            self.assertFalse(sender.sent)
            m.handle_input(P + opener)
            m.handle_input(b"/Ctrl-k")
            self.assertIn("강제 종료", "".join(m.menu_lines()))
            m.handle_input(b"\r")
            self.assertTrue(m.kill_confirm_open)
            self.assertFalse(sender.sent)

    def test_search_and_paste_never_spill_or_execute_in_same_chunk(self):
        m, sender, _ = setup_tabs()
        m.handle_input(P+b"?")
        m.handle_input(b"/")
        m.handle_input(b"\x1b[200~\x0b0\r\x1b[201~\r")
        self.assertTrue(m.menu_open)
        m.handle_input(b"0\x0b\x10\x18\r")
        self.assertFalse(m.quit or m.kill_confirm_open)
        m.handle_input(P+b"k"+b"typing")
        self.assertFalse(sender.sent)

    def test_palette_grid_search_and_window(self):
        for rows, cols in ((11,30), (63,108)):
            m, _, _ = setup_tabs(2, rows, cols)
            m.handle_input(P+b"?")
            m.handle_input(b"/Ctrl-k")
            win = render(m, rows, cols)
            text = "\n".join(t for _, _, t in win.drawn)
            for label in ("명령", "검색", "Ctrl-k", "종료", "▶", "Esc", "Enter", "╭"):
                self.assertIn(label, text)
            self.assertTrue(any("제어" in t for _, _, t in win.drawn))

    def test_info_separates_shell_identity_from_sharing_and_system(self):
        m, _, state = setup_tabs(3,20,80)
        state["shell_tabs"][1].update(ssh_destination="dgx",task_summary="훈련",task_id="T1")
        m.on_state(state)
        m.handle_input(P+b"i")
        m.handle_input(b"j")
        m.handle_input(b"\r")
        lines = m.panel_lines()
        text = "\n".join(lines)
        for part in ("서버1", "dgx", "훈련", "공유 안내", "시스템 상태"):
            self.assertIn(part, text)
        self.assertTrue(any("선택한 셸" in l and "공유 안내" in l for l in lines))
        m.handle_input(b"\x1b[6~")
        self.assertEqual(2, m.host_panel.page)
        self.assertNotIn(state["shell_tabs"][1]["shell_id"], text)
        self.assertIn(state["shell_tabs"][1]["shell_id"], "\n".join(m.panel_lines()))
        m.handle_input(b"\x1b[5~")
        self.assertEqual(1, m.host_panel.page)

    def test_nine_is_paginated_help_inside_palette_and_escape_returns(self):
        m, sender, _ = setup_tabs()
        m.handle_input(P+b"?")
        def text():
            return "\n".join(t for _, _, t in render(m,24,100).drawn)
        for label in ("바로", "prefix", "작업", "분류"):
            self.assertIn(label, text())
        m.handle_input(b"9")
        self.assertTrue(m.menu_open)
        self.assertIn("도움말", text())
        before = text()
        m.handle_input(b"\x1b[6~")
        self.assertNotEqual(before, text())
        m.handle_input(b"\x1b",now=2)
        m.flush_input(now=3)
        self.assertTrue(m.menu_open)
        self.assertIn("분류", text())
        self.assertFalse(sender.sent)

    def test_search_uses_visible_command_names_and_empty_results_have_their_own_row(self):
        for label in ("출력 기록", "셸 반환", "연결 해제", "없는작업"):
            m, _, _ = setup_tabs()
            m.handle_input(P + b"?")
            m.handle_input(("/" + label).encode())
            win = render(m, 24, 100)
            header = next(y for y, _, text in win.drawn if "분류" in text)
            target = "검색 결과 없음" if label == "없는작업" else label
            self.assertTrue(any(y > header and target in text for y, _, text in win.drawn), label)

    def test_unselected_info_does_not_invent_local_shell_or_sharing(self):
        m, _, state = setup_tabs()
        m.handle_input(P+b"i")
        m.handle_input(b"j")
        state["shell_tabs"].pop()
        state.pop("phase", None)
        state["backend"] = {"pid": 4312}
        m.on_state(state)
        m.handle_input(b"\r")
        text = "\n".join(m.panel_lines())
        self.assertIn("4312", text)
        self.assertNotIn("Local", text)
        self.assertNotIn("다음 담당", text)


    def test_mixed_text_cannot_activate_palette_commands(self):
        for chunk in (b"echo 0\r", b"foo\x0b", b"a1", b"i\r", b"abc\r", b"x\x10", b"x\x18"):
            with self.subTest(chunk=chunk):
                m, sender, _ = setup_tabs()
                m.handle_input(P + b"?")
                m.handle_input(chunk)
                self.assertTrue(m.menu_open)
                self.assertFalse(sender.sent or m.quit or m.kill_confirm_open)

    def test_arrows_and_enter_work_together_even_in_search(self):
        for query in (b"", b"/"):
            m, _, _ = setup_tabs()
            m.handle_input(P + b"?")
            if query:
                m.handle_input(query)
            m.handle_input(b"\x1b[B\x1bOA\r")
            self.assertFalse(m.menu_open)

    def test_escape_from_info_resets_enter_to_info(self):
        m, sender, _ = setup_tabs()
        for key in (P + b"i", b"\r", b"\t", b"\x1b"):
            m.handle_input(key, now=1)
        m.flush_input(now=2)
        m.handle_input(b"\r")
        self.assertFalse(sender.sent)
        self.assertEqual(1, m.host_panel.page)

    def test_narrow_rename_focus_is_on_button_row(self):
        from wcwidth import wcswidth
        for rows, cols in ((11, 30), (24, 79)):
            m, _, _ = setup_tabs(2, rows, cols)
            for key in (P + b"i", b"\t", b"\t", b"\t"):
                m.handle_input(key)
            actions = render(m, rows, cols).line(rows - 2)
            self.assertIn("▶[R 이름]", actions)
            self.assertEqual(19, wcswidth(actions.split("[N")[0]))
            self.assertTrue(actions.endswith("[N 새 셸]"))

    def test_narrow_new_button_click_uses_visible_range(self):
        from test_shell_panel import click
        for rows, cols in ((11, 30), (24, 79)):
            for x in (19, 27):
                m, sender, _ = setup_tabs(2, rows, cols)
                m.handle_input(P + b"i")
                render(m, rows, cols)
                m.handle_input(click(x, rows - 2))
                self.assertEqual(["new_local"], [req[1]["op"] for req in sender.sent])

    def test_menu_paste_warning_is_local_and_preserves_other_notices(self):
        for rows, cols in ((11, 30), (24, 100)):
            m, sender, _ = setup_tabs(2, rows, cols)
            m.notice = "기존 알림"
            m.handle_input(P + b"?")
            m.handle_input(b"\x1b[200~0\r\x1b[201~")
            self.assertTrue(any("붙여넣기 차단" in t for _, _, t in render(m, rows, cols).drawn))
            m.handle_input(b"\x1b", now=1)
            m.flush_input(now=2)
            self.assertEqual("기존 알림", m.notice)
            self.assertNotIn("메뉴 열림", m.footer())
            self.assertFalse(sender.sent)

    def test_cancel_menu_from_help_clears_nested_state(self):
        for cancel in (P, P + b"k"):
            m, _, _ = setup_tabs()
            for key in (P + b"?", b"9", cancel):
                m.handle_input(key)
            self.assertFalse(m.menu_open)
            self.assertIsNone(m.menu_help)

    def test_f1_search_shows_key_in_aligned_help_row(self):
        from wcwidth import wcswidth
        m, _, _ = setup_tabs()
        m.handle_input(P + b"?")
        m.handle_input(b"/F1")
        win = render(m, 24, 100)
        x, header = next((x, t) for _, x, t in win.drawn if "분류" in t)
        left, row = next((x, t) for _, x, t in win.drawn if "도움말" in t)
        self.assertIn("F1", row)
        for title, value in (("분류", "화면"), ("prefix", "F1"), ("작업", "도움말")):
            self.assertEqual(x + wcswidth(header.split(title)[0]), left + wcswidth(row.split(value)[0]))

    def test_unpainted_palette_recovers_before_accepting_commands(self):
        import curses
        from unittest import mock
        from test_product_view_width import FakeWindow, _ACS
        from workbench.ui.product import view

        for cols in (79, 100):
            m, sender, _ = setup_tabs()
            m.handle_input(P + b"?")
            win = FakeWindow(24, cols)
            win.refresh = mock.Mock()
            put = win.addnstr

            def fail_frame(y, x, text, n, attr=0):
                if "╭" in text:
                    raise curses.error
                put(y, x, text, n, attr)

            if cols == 100:
                win.addnstr = fail_frame
            with mock.patch.multiple(curses, create=True, **_ACS), mock.patch.object(view, "_attributes", return_value=0):
                view.draw(win, m, object())
            win.refresh.assert_called_once()
            m.handle_input(b"0")
            self.assertTrue(m.menu_open)
            self.assertFalse(sender.sent or m.quit)
            render(m, 24, 100)
            m.handle_input(b"0")
            self.assertTrue(m.quit)

    def test_palette_jk_wrap_without_running_or_leaking_mixed_input(self):
        m, sender, _ = setup_tabs()
        m.handle_input(P + b" ")
        for keys, expected in ((b"k", 26), (b"j", 0), (b"jjjk", 2), (b"j0", 2),
                               (b"jk\r", 2), (b"hello\x0b", 2), (b"\x1b[200~jj0\r\x1b[201~", 2)):
            m.handle_input(keys)
            self.assertEqual(expected, m.menu_index, keys)
            self.assertTrue(m.menu_open)
            self.assertFalse(m.quit or sender.sent)
        m.handle_input(b"/hjkl")
        self.assertEqual("hjkl", m.menu_query)

    def test_palette_hl_clamp_using_actual_visible_rows(self):
        for rows, cols in ((11, 30), (20, 64), (24, 100), (63, 108)):
            m, sender, _ = setup_tabs(2, rows, cols)
            m.handle_input(P + b"?")
            win = render(m, rows, cols)
            size = sum(t.lstrip("▶ 0123456789").startswith(("화면 ", "제어 ", "탐색 "))
                       for _, _, t in win.drawn)
            self.assertEqual(min(23, rows - 2) - (7 if cols < 64 else 8), size)
            for keys, index in ((b"h", 0), (b"l", size), (b"l" * 20, 26), (b"h", 26 - size),
                                (b"h" * 20 + b"jlk", size), (b"l0\r", size)):
                m.handle_input(keys)
                self.assertEqual(index, m.menu_index, keys)
                self.assertTrue(m.menu_open)
                self.assertFalse(sender.sent)

    def test_palette_help_uses_jl_forward_kh_back(self):
        m, sender, _ = setup_tabs(2, 11, 30)
        m.handle_input(P + b"?")
        m.handle_input(b"9")
        render(m, 11, 30)
        for keys, page in ((b"j", 1), (b"l", 2), (b"k", 1), (b"h", 0), (b"hhjllk", 2)):
            m.handle_input(keys)
            self.assertEqual(page, m.menu_help.page)
        self.assertFalse(sender.sent)

    def test_palette_guide_matches_input_mode_at_each_width(self):
        for rows, cols in ((11, 30), (20, 64), (24, 100)):
            m, _, _ = setup_tabs(2, rows, cols)
            def guide():
                return next(t for _, _, t in render(m, rows, cols).drawn if "Esc" in t and "↑↓" in t)
            m.handle_input(P + b"?")
            for label in ("j/k", "h/l", "Enter", "Esc"):
                self.assertIn(label, guide())
            m.handle_input(b"9")
            for label in ("j/l", "k/h", "Esc"):
                self.assertIn(label, guide())
            m.handle_input(b"q")
            m.handle_input(b"/")
            self.assertNotIn("j/k", guide())
            self.assertNotIn("h/l", guide())
            self.assertIn("Enter", guide())
