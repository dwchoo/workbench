"""TUI Hub list ``X`` = stop every running project (2026-10-27 사용자 요청: 전체 끄기), seam S7 with fakes.

The model is pure (rows in, action out). The app side runs ``projects.power_off_all`` for real with
``power_off_request``/``power_off_confirm`` replaced by a fake backend table, ``input`` and the terminal
by fakes; the question is the TUI popup (2026-11-01: no more plain-terminal [y/N]).
"""
from __future__ import annotations

import curses
import threading
import time
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from workbench.hub import projects  # noqa: E402
from workbench.ui.hub_list import app  # noqa: E402
from workbench.ui.hub_list.model import HubListModel, PowerOffAll, Quit  # noqa: E402
from workbench.ui.hub_list.view import FOOTER  # noqa: E402

from test_hub_list_model import loaded, row
from test_hub_list_app import FakePoller  # noqa: E402


class XKeyInTheModel(unittest.TestCase):
    def test_X_collects_every_on_row_and_only_them(self):
        model = loaded(row("a", "on"), row("b", "off"), row("c", "on"))
        action = model.press("X")
        self.assertIsInstance(action, PowerOffAll)
        self.assertEqual([entry.name for entry in action.entries], ["a", "c"])
        self.assertEqual(action.held, ())

    def test_lowercase_x_still_stops_only_the_selected_project(self):
        model = loaded(row("a", "on"), row("c", "on"))
        self.assertNotIsInstance(model.press("x"), PowerOffAll)

    def test_X_with_nothing_on_says_so_and_does_nothing(self):
        model = loaded(row("a", "off"), row("b", "mismatch", "root_missing"))
        self.assertIsNone(model.press("X"))
        self.assertEqual(model.notice, "켜진 WB 프로젝트가 없습니다.")

    def test_unknown_rows_are_carried_as_unconfirmed_never_as_off(self):
        model = loaded(row("a", "on"), row("u", "unknown", "timeout"))
        action = model.press("X")
        self.assertEqual([entry.name for entry in action.entries], ["a"])
        self.assertEqual([(item.entry.name, item.status) for item in action.held], [("u", projects.UNCONFIRMED)])

    def test_only_unknown_rows_is_not_the_none_running_notice(self):
        model = loaded(row("u", "unknown", "timeout"))
        self.assertIsNone(model.press("X"))
        self.assertIn("상태 불명", model.notice)
        self.assertNotEqual(model.notice, "켜진 WB 프로젝트가 없습니다.")

    def test_X_while_the_hub_is_lost_is_not_a_stop(self):
        model = loaded(row("a", "on"))
        model.set_disconnected()
        self.assertIsNone(model.press("X"))

    def test_the_footer_names_the_key(self):
        self.assertIn("X 전체 끄기", FOOTER)


class FakeBackends:
    """``power_off_request``/``power_off_confirm`` over a table of name -> (active, verified)."""

    def __init__(self, table):
        self.table, self.confirmed = table, []

    def request(self, entry):
        active, _ = self.table[entry.name]
        return projects.Outcome(True, data={"token": f"t-{entry.name}", "active": active, "expires_in": 120,
                                            "backend": {"pid": 1, "start_ticks": 1}})

    def confirm(self, entry, token, out=None, backend=None):
        self.confirmed.append((entry.name, token))
        verified = self.table[entry.name][1]
        return projects.Outcome(True, data={"result": {"verified": True}}) if verified else projects.Outcome(
            False, projects.UNVERIFIED, "host_shell survived")


class XKeyInTheTui(unittest.TestCase):
    """x/X run ``projects.power_off_all`` on a worker; its one question is the model's popup (no terminal
    prompt, no curses exit) and the result comes back as notice/popup. Driven through ``app._screen``."""
    TABLE = {"alpha": ([{"kind": "task_run", "task_id": "T-alpha"}], True), "beta": ([], True),
             "bad": ([], False)}

    def run_keys(self, key, answers, names=("alpha", "beta"), table=None):
        """Press ``key`` then each of ``answers`` once the popup is up; returns the model, the rendered
        screens seen, the backends and the actions ``_screen`` returned."""
        backends = FakeBackends(table or self.TABLE)
        model = HubListModel()
        model.set_rows([row(name, "on") for name in names])
        seen, queue_ = [], list(answers)

        class Screen:
            keys = [key]

            def getmaxyx(self): return 24, 100
            def erase(self): pass
            def addnstr(self, y, x, text, n, attr=0): seen.append(text)
            def refresh(self): pass
            def keypad(self, flag): pass
            def timeout(self, ms): pass

            def get_wch(self):
                if self.keys:
                    return self.keys.pop(0)
                if model.stop_dialog is not None and queue_:
                    return queue_.pop(0)
                if not queue_ and model.busy == "" and model.stop_dialog is None and not self.pending():
                    return "q"
                time.sleep(0.01)
                raise curses.error("no input")

            def pending(self):
                return threading.active_count() > 1 + 0 and any(t.name == "hub-list-stop" for t in threading.enumerate())

        with mock.patch.object(projects, "power_off_request", side_effect=backends.request), \
                mock.patch.object(projects, "power_off_confirm", side_effect=backends.confirm), \
                mock.patch("builtins.input", side_effect=AssertionError("terminal prompt")) as asked:
            action = app._screen(Screen(), model, FakePoller())
        return model, seen, backends, action, asked

    def test_X_shows_every_project_in_a_popup_and_y_stops_them_all_without_leaving_the_tui(self):
        model, seen, backends, action, asked = self.run_keys("X", ["y"])
        text = "\n".join(seen)
        for expected in ('"alpha"  /work/alpha', '"beta"  /work/beta', "T-alpha", "켜진 WB 프로젝트 2개를 모두 끕니다",
                         "y/Enter 끄기  n/Esc 취소"):
            self.assertIn(expected, text)
        self.assertEqual([name for name, _ in backends.confirmed], ["alpha", "beta"])
        self.assertIn("중지 중…", text)
        self.assertIsInstance(action, Quit)  # only the final q left the loop; the stop did not
        self.assertEqual(model.notice, "")  # cleared by that q press
        self.assertEqual(asked.call_count, 0)

    def test_Enter_also_confirms_and_n_or_Esc_cancel(self):
        *_, backends, _, _ = self.run_keys("X", ["\n"])
        self.assertEqual(len(backends.confirmed), 2)
        for cancel in ("n", "\x1b"):
            with self.subTest(cancel=cancel):
                *_, backends, _, _ = self.run_keys("X", [cancel])
                self.assertEqual(backends.confirmed, [])

    def test_x_asks_about_the_selected_project_only(self):
        model, seen, backends, *_ = self.run_keys("x", ["y"])
        self.assertIn("이 프로젝트를 끕니다:", "\n".join(seen))
        self.assertEqual([name for name, _ in backends.confirmed], ["alpha"])

    def test_other_keys_leave_the_question_open(self):
        model, seen, backends, *_ = self.run_keys("X", ["j", "r", "q", "y"])
        self.assertEqual(len(backends.confirmed), 2)

    def test_a_failure_is_listed_in_a_result_popup(self):
        model, seen, backends, *_ = self.run_keys("X", ["y"], names=("alpha", "bad", "beta"))
        text = "\n".join(seen)
        self.assertEqual([name for name, _ in backends.confirmed], ["alpha", "bad", "beta"])
        self.assertIn('"bad": 끄지 못했습니다 (unverified: host_shell survived)', text)
        self.assertIn("아무 키나 누르면 닫습니다", text)


class StopStateInTheModel(unittest.TestCase):
    def test_finish_with_a_single_stopped_project_is_a_notice_only(self):
        model = loaded(row("a"))
        item = projects.StopItem(model.press("x").entry, projects.STOPPED)
        model.finish_stop([item], everything=False)
        self.assertEqual(model.notice, '"a"을(를) 껐습니다')
        self.assertEqual(model.result, ())

    def test_finish_with_everything_declined_is_a_cancel_notice(self):
        model = loaded(row("a"), row("b"))
        items = [projects.StopItem(e, projects.DECLINED) for e in model.press("X").entries]
        model.finish_stop(items, everything=True)
        self.assertIn("취소", model.notice)
        self.assertEqual(model.result, ())

    def test_a_failure_counts_in_the_notice_and_opens_the_result(self):
        model = loaded(row("a"), row("b"))
        a, b = model.press("X").entries
        model.finish_stop([projects.StopItem(a, projects.STOPPED), projects.StopItem(b, projects.FAILED, "x", "y")],
                          everything=True)
        self.assertIn("1개를 껐고 1개를 끄지 못했습니다", model.notice)
        self.assertEqual(len(model.result), 2)
        self.assertIsNone(model.press("j"))  # any key closes the result
        self.assertEqual(model.result, ())

    def test_keys_are_ignored_while_the_stop_runs(self):
        model = loaded(row("a"), row("b"))
        model.press("X")
        model.begin_stop()
        self.assertIsNone(model.press("q"))
        self.assertIn("진행 중", model.notice)

    def test_the_popup_fits_a_tiny_terminal_and_keeps_the_keys_visible(self):
        from workbench.ui.hub_list.view import screen_lines
        model = loaded(row("a"), row("b"))
        model.open_stop_dialog([(e, [{"k": i} for i in range(30)]) for e in model.press("X").entries], (), True)
        for rows, cols in ((24, 100), (6, 30), (3, 20)):
            lines = screen_lines(model, rows, cols, 0.0)
            self.assertLessEqual(len(lines), rows)
            if rows >= 4:
                self.assertIn("y/Enter 끄기", lines[-2].text[:cols])


if __name__ == "__main__":
    unittest.main()
