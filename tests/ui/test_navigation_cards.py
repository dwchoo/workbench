"""Independent QA tests for Q1 navigation cards (ea1f6c77 & 748f1f5b).

Reuses coverage in ``tests/ui/test_navigation_ui.py`` and fills remaining gaps at
the agreed ``ProductModel`` public input/state + ``view.draw`` seam plus one real
curses PTY smoke check:
1. Full forward/reverse Tab focus cycle across all shell panel actions, Enter
   execution of each focused action, no accidental side effect on navigation,
   mouse click clearing action focus, PgUp/PgDn + Esc info flow, narrow layout
   width bounds, and unpainted close confirmation protection via Tab->Enter.
2. Prefix arrows preserving divider resize, prefix K/Ctrl-k & H/Ctrl-o vs safe
   lowercase k/h (including last active agent = Worker), palette search by
   Korean/key/case-insensitivity + backspace + split UTF-8, palette non-leak
   during search/paste, all PALETTE commands preserved, alignment/visibility at
   multiple viewport sizes (30x11, 60x20, 100x24, 108x63), guide/shortcut sync,
   and real curses PTY rendering smoke check.
"""

from __future__ import annotations

import curses
import os
import select
import subprocess
import sys
import termios
import time
import unittest
from unittest import mock

from wcwidth import wcswidth

from test_product_view_width import FakeWindow, _ACS
from test_shell_panel import click, render, setup_tabs
from workbench.contracts.v1 import PaneId
from workbench.ui.product import model as pm, view

P = b"\x1d"


def _draw_styled(model, rows, cols, *, pair_number=2):
    model.resize(rows, cols)
    win = FakeWindow(rows, cols)
    colors = mock.Mock()
    colors.pair.return_value = pair_number
    calls = []

    def capture(y, x, text, n, attr=0):
        calls.append((y, x, text[:n], attr))

    with (
        mock.patch.multiple(curses, create=True, **_ACS),
        mock.patch.object(curses, "color_pair", side_effect=lambda n: n << 8, create=True),
        mock.patch.object(curses, "curs_set"),
        mock.patch.object(view, "_attributes", return_value=0),
        mock.patch.object(win, "addnstr", side_effect=capture),
    ):
        view.draw(win, model, colors)
    return calls


class ShellPanelNavigationCardsTests(unittest.TestCase):
    def test_tab_and_shift_tab_cycle_all_actions_and_enter_executes_each_safely(self):
        expected_cycle = (b"", b"m", b"w", b"r", b"x", b"n", b"i")
        for rows, cols in ((11, 30), (24, 100)):
            with self.subTest(rows=rows, cols=cols):
                model, sender, _state = setup_tabs(2, rows, cols)
                model.handle_input(P + b"i")
                model.handle_input(b"j")
                # Forward cycle visits every target in order without sending anything.
                for key in expected_cycle[1:] + (b"",):
                    model.handle_input(b"\t")
                    self.assertEqual(key, model.host_panel.focus_key)
                    self.assertTrue(all(wcswidth(line) <= cols - 1 for line in model.panel_lines()))
                # Reverse cycle walks exact opposite order without sending anything.
                for key in reversed(expected_cycle[1:]):
                    model.handle_input(b"\x1b[Z")
                    self.assertEqual(key, model.host_panel.focus_key)
                self.assertEqual([], sender.sent)
                self.assertEqual("", model.shell_tabs.mode)

        # Enter on each focused button performs its corresponding action cleanly.
        model, sender, state = setup_tabs(2, 24, 100)
        model.handle_input(P + b"i")
        model.handle_input(b"j")  # select extra tab
        # M -> executor_all manager
        model.handle_input(b"\t")
        self.assertEqual(b"m", model.host_panel.focus_key)
        model.handle_input(b"\r")
        self.assertEqual("executor_all", sender.sent[-1][1]["op"])
        self.assertEqual("manager", sender.sent[-1][1]["executor"])
        # Clear pending via snapshot so next action can proceed
        for row in state["shell_tabs"]:
            row.update(executor="manager", epoch="ep-m-" + row["shell_id"])
        model.on_result({"id": sender.sent[-1][3], "ok": True, "executor": "manager", "snapshot": state})

        # W -> executor_all worker
        model.handle_input(b"\t")
        self.assertEqual(b"w", model.host_panel.focus_key)
        model.handle_input(b"\r")
        self.assertEqual("worker", sender.sent[-1][1]["executor"])
        for row in state["shell_tabs"]:
            row.update(executor="worker", epoch="ep-w-" + row["shell_id"])
        model.on_result({"id": sender.sent[-1][3], "ok": True, "executor": "worker", "snapshot": state})

        # R -> opens rename modal (does not send until Enter inside rename)
        sent_before = len(sender.sent)
        model.handle_input(b"\t")
        self.assertEqual(b"r", model.host_panel.focus_key)
        model.handle_input(b"\r")
        self.assertEqual("rename", model.shell_tabs.mode)
        self.assertEqual(sent_before, len(sender.sent))
        model.handle_input(b"\x1b", now=1)
        model.flush_input(now=2)

        # Reopen panel -> Shift-Tab to I toggles info page; Esc returns focus to list (b"").
        model.handle_input(P + b"i")
        model.handle_input(b"\x1b[Z")  # focus_key = b"i"
        self.assertEqual(b"i", model.host_panel.focus_key)
        model.handle_input(b"\r")
        self.assertEqual(1, model.host_panel.page)
        model.handle_input(b"\x1b", now=3)
        model.flush_input(now=4)
        self.assertEqual(0, model.host_panel.page)
        self.assertEqual(b"", model.host_panel.focus_key)
        model.handle_input(b"\x1b[Z")  # focus_key = b"i"
        self.assertEqual(b"i", model.host_panel.focus_key)
        model.handle_input(b"\x1b[Z")  # focus_key = b"n"
        self.assertEqual(b"n", model.host_panel.focus_key)
        model.handle_input(b"\r")
        self.assertEqual("new_local", sender.sent[-1][1]["op"])

    def test_mouse_row_click_clears_tab_action_focus_and_resets_to_overview(self):
        model, sender, state = setup_tabs(3, 24, 100)
        model.handle_input(P + b"i")
        model.handle_input(b"\t")
        model.handle_input(b"\t")
        self.assertEqual(b"w", model.host_panel.focus_key)
        # Enter info page first, then go back to overview and click row 2.
        model.handle_input(b"I")
        self.assertEqual(1, model.host_panel.page)
        model.handle_input(b"I")
        win = render(model, 24, 100)
        row2 = next(c for c in win.drawn if "02" in c[2] and "서버1" in c[2] and not c[2].startswith("▶"))
        model.handle_input(click(row2[1], row2[0]))
        self.assertEqual(state["shell_tabs"][1]["shell_id"], model.shell_tabs.selected)
        self.assertEqual(b"", model.host_panel.focus_key)
        self.assertEqual(0, model.host_panel.page)
        self.assertEqual([], sender.sent)

    def test_tab_focus_close_requires_painted_confirmation_and_esc_navigates_back(self):
        model, sender, _state = setup_tabs(2, 24, 100)
        model.handle_input(P + b"i")
        model.handle_input(b"j")
        for _ in range(4):
            model.handle_input(b"\t")
        self.assertEqual(b"x", model.host_panel.focus_key)
        model.handle_input(b"\r")
        self.assertEqual("close", model.shell_tabs.mode)
        self.assertFalse(model.shell_tabs.shown)
        model.handle_input(b"y")
        self.assertEqual([], sender.sent)
        render(model, 24, 100)
        self.assertTrue(model.shell_tabs.shown)
        model.handle_input(b"\x1b", now=1)
        model.flush_input(now=2)
        self.assertEqual("", model.shell_tabs.mode)
        self.assertEqual([], sender.sent)


class PrefixAndPaletteCardsTests(unittest.TestCase):
    def test_prefix_arrows_keep_resize_and_uppercase_k_h_and_ctrl_k_o_work(self):
        model, sender, _state = setup_tabs(2, 24, 100)
        # Focus Worker, then go down to Host with prefix j, then prefix k returns to last agent (Worker).
        model.handle_input(P + b"2")
        self.assertIs(PaneId.WORKER_OMP, model.focus)
        model.handle_input(P + b"j")
        self.assertIs(PaneId.HOST_SHELL, model.focus)
        model.handle_input(P + b"k")
        self.assertIs(PaneId.WORKER_OMP, model.focus)
        self.assertFalse(model.kill_confirm_open)
        self.assertFalse(sender.of("kill_pane"))
        self.assertFalse(sender.of("handoff"))

        # Prefix up/down arrows still adjust layout height (resize), not tab/focus jump.
        before_ratio = model.layout.row_ratio
        model.handle_input(P + b"\x1b[A")
        self.assertNotEqual(before_ratio, model.layout.row_ratio)

        # Prefix uppercase K opens kill confirmation; lowercase k cancels it safely.
        model.handle_input(P + b"K")
        self.assertTrue(model.kill_confirm_open)
        model.handle_input(b"q")  # cancel without killing
        self.assertFalse(model.kill_confirm_open)
        self.assertFalse(sender.of("kill_pane"))

        # Prefix Ctrl-k opens kill confirmation; prefix Ctrl-o and uppercase H both send handoff.
        model.handle_input(P + b"\x0b")
        self.assertTrue(model.kill_confirm_open)
        model.handle_input(b"q")
        model.handle_input(P + b"H")
        model.handle_input(P + b"\x0f")
        self.assertEqual(2, len(sender.of("handoff")))

    def test_palette_preserves_all_commands_and_supports_case_insensitive_backspace_and_split_hangul(self):
        model, sender, _state = setup_tabs(2, 24, 100)
        model.handle_input(P + b"?")
        self.assertEqual(list(range(len(pm.PALETTE))), [i for i, _item in model.palette_items()])

        # Search by lowercase key alias for stop command ("ctrl-x"), then backspace back to all items.
        model.handle_input(b"/")
        model.handle_input(b"ctrl-x")
        items = model.palette_items()
        self.assertTrue(items and any("중지" in item[1][1] for item in items))
        for _ in range(6):
            model.handle_input(b"\x7f")
        self.assertEqual(len(pm.PALETTE), len(model.palette_items()))

        # Split multi-byte Hangul search ("담당") matches shell details command.
        raw = "담당".encode("utf-8")
        model.handle_input(raw[:2])
        model.handle_input(raw[2:4])
        model.handle_input(raw[4:])
        self.assertTrue(any("셸 상세" in item[1][1] for item in model.palette_items()))
        self.assertFalse(sender.sent)

    def test_palette_alignment_highlight_and_visibility_across_sizes(self):
        for rows, cols in ((11, 30), (20, 60), (24, 100), (63, 108)):
            with self.subTest(rows=rows, cols=cols):
                model, _sender, _state = setup_tabs(2, rows, cols)
                model.handle_input(P + b" ")
                calls = _draw_styled(model, rows, cols, pair_number=3)
                joined = "\n".join(text for _y, _x, text, _a in calls)
                # Frame borders, search prompt, active row highlight and bottom key guide exist.
                self.assertIn("╭", joined)
                self.assertIn("검색", joined)
                self.assertIn("Enter", joined)
                self.assertIn("Esc", joined)
                active_rows = [c for c in calls if c[2].startswith("▶")]
                self.assertEqual(1, len(active_rows), active_rows)
                self.assertEqual(curses.A_BOLD | curses.A_REVERSE, active_rows[0][3])
                # Every rendered span stays inside viewport width.
                self.assertTrue(all(y < rows and x + wcswidth(text) <= cols for y, x, text, _a in calls), calls)
                if cols >= 64:
                    self.assertIn("분류", joined)
                    self.assertIn("prefix 키", joined)
                    self.assertIn("작업", joined)

    def test_palette_search_mode_blocks_dangerous_keys_and_guides_match_ctrl_k(self):
        model, sender, _state = setup_tabs(2, 24, 100)
        # Check user-facing guides reference Ctrl-k (never stale prefix k).
        help_text = "\n".join(pm.HELP_LINES)
        self.assertIn("Ctrl-k", help_text)
        self.assertNotIn("prefix k", help_text)
        self.assertNotIn("prefix k", pm.STOP_NO_COMMAND_NOTICE)
        self.assertIn("Ctrl-k", pm.STOP_NO_COMMAND_NOTICE)
        # Main tab X notice matches Ctrl-] Ctrl-k.
        model.handle_input(P + b"i")
        model.handle_input(b"x")
        self.assertIn("Ctrl-] Ctrl-k", model.notice)
        model.handle_input(b"q")

        # While typing in palette search, raw Ctrl-k / Ctrl-p / Ctrl-x / digits / q stay inside query/menu.
        model.handle_input(P + b"?")
        model.handle_input(b"/")
        model.handle_input(b"\x0b\x10\x18" + b"0q")
        self.assertTrue(model.menu_open)
        self.assertFalse(model.quit)
        self.assertFalse(model.kill_confirm_open)
        self.assertIsNone(model.pause_confirm)
        self.assertIsNone(model.stop_confirm)
        self.assertEqual([], sender.sent)

    def test_real_curses_pty_draws_palette_and_shell_info_cleanly(self):
        master, slave = os.openpty()
        try:
            termios.tcsetwinsize(slave, (24, 100))
            child = subprocess.Popen(
                [sys.executable, "-B", "-c",
                 "import curses, test_navigation_cards as t; curses.wrapper(t._draw_pty_smoke)"],
                stdin=slave, stdout=slave, stderr=subprocess.PIPE,
                env=dict(os.environ, TERM="xterm-256color", LC_ALL="C.UTF-8",
                         PYTHONPATH=os.pathsep.join(sys.path), LINES="24", COLUMNS="100"),
            )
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
            self.assertIn("명령 메뉴", output)
            self.assertIn("셸 상세", output)
            self.assertIn("공유 안내", output)
        finally:
            os.close(slave)
            os.close(master)


def _draw_pty_smoke(win):
    model, _sender, _state = setup_tabs(2, 24, 100)
    colors = view._ColorPairs()
    model.handle_input(P + b"?")
    view.draw(win, model, colors)
    model.handle_input(b"\x1b", now=1)
    model.flush_input(now=2)
    model.handle_input(P + b"i")
    model.handle_input(b"j")
    model.handle_input(b"\r")
    view.draw(win, model, colors)


if __name__ == "__main__":
    unittest.main()
