"""Independent tests for ``workbench.ui.product.shell_tabs.ShellTabs``.

Exercises tab isolation, DISPLAY session routing, input gating, unshown
confirmation blocking and narrow-width buttons via a lightweight fake model.
Uses ``ClientType.SHELL_TAB`` once integrated.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
import unittest
from uuid import uuid4

from workbench.contracts.ui_v1 import ClientType, Frame
from workbench.contracts.v1 import PaneId
from workbench.ui.product.input import Passthrough
from workbench.ui.product.model import HOST_SCROLLBACK, PaneScreen, PaneView
from workbench.ui.product.shell_tabs import ShellTabs
from workbench.terminal.vt_g1.screen import make_stream


def _fake_model(cols=100, rows=24):
    sent = []
    main_screen = PaneScreen(cols, rows, history=HOST_SCROLLBACK, reply=lambda _d: None)
    main_view = PaneView(main_screen, None)
    main_view.stream = make_stream(main_screen)

    def _send(kind, **fields):
        rid = f"r-{len(sent) + 1}"
        sent.append((rid, kind, fields))
        return rid

    model = SimpleNamespace(
        cols=cols,
        rows=rows,
        sizes={PaneId.HOST_SHELL: (rows, cols)},
        panes={PaneId.HOST_SHELL: main_view},
        scroll_pane=None,
        takeover_prompt=None,
        stop_confirm=None,
        kill_confirm_open=False,
        host_panel=None,
        notice="",
        sent=sent,
        _views={},
        _prompt_release=False,
        _send=_send,
        _select_host=lambda role: sent.append(("main-exec", role, {})),
        _clear_selection=lambda: None,
        _cancel_ctrl_d=lambda: None,
        exit_scroll=lambda: None,
        _last_now=1000.0,
        set_focus=lambda pane: sent.append(("focus", pane, {})),
        on_display=lambda frame: sent.append(("main-display", frame.header["session_id"], frame.payload)),
        _new_stream=lambda view: make_stream(view.screen),
        _receive=lambda _view, _id, payload: [(0, len(payload), payload)],
        _apply=lambda view, _id, _replay, _raw, body: view.stream.feed(body),
    )
    return model


def _snap(tabs, main_sid="main-pty-session"):
    return {
        "panes": {PaneId.HOST_SHELL.value: {"session_id": main_sid}},
        "shell_tabs": tabs,
    }


def _row(sid, *, gen=1, kind="local", title="local", state="ready",
         executor="worker", epoch=None, command_id=None, task_id=None, task_status=None, task_summary=None):
    return {
        "shell_id": sid, "generation": gen, "kind": kind, "title": title, "state": state,
        "executor": executor, "epoch": epoch or str(uuid4()), "command_id": command_id,
        "owner": None, "exit_code": None, "task_id": task_id,
        "task_status": task_status, "task_summary": task_summary,
    }


class ShellTabsUiTests(unittest.TestCase):
    def test_display_routes_extra_tab_separately_and_tracks_unread_and_generation(self):
        model = _fake_model()
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        # Frame arriving before snapshot is buffered in early queue, then replayed once registered.
        early = Frame({"pane": "host_shell", "session_id": tab2, "generation": 1}, b"EARLY_TAB2")
        self.assertTrue(ui.display(early))
        self.assertEqual([], model.sent)

        # Main session frame is NOT claimed by ShellTabs.
        main_frame = Frame({"pane": "host_shell", "session_id": "main-pty-session", "generation": 1}, b"MAIN")
        ui.sync(_snap([_row("main"), _row(tab2, title="dgx", kind="ssh", state="manual")]))
        self.assertFalse(ui.display(main_frame))
        self.assertIn(tab2, ui.unread)
        self.assertIn("EARLY_TAB2", "\n".join(ui.views[tab2].screen.display))

        # Stale generation frame is dropped without polluting tab2's screen.
        stale = Frame({"pane": "host_shell", "session_id": tab2, "generation": 99}, b"STALE_GEN")
        self.assertTrue(ui.display(stale))
        self.assertNotIn("STALE_GEN", "\n".join(ui.views[tab2].screen.display))

        # Selecting tab2 clears unread and switches active view without changing main.
        ui.select(tab2)
        self.assertNotIn(tab2, ui.unread)
        self.assertIs(ui.view, ui.views[tab2])
        self.assertIsNot(ui.view, model.panes[PaneId.HOST_SHELL])

    def test_vanished_selection_never_redirects_typing_to_main(self):
        model = _fake_model()
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        ui.sync(_snap([_row("main"), _row(tab2, kind="ssh", state="manual")]))
        ui.select(tab2)
        # Tab2 disappears from snapshot: selection stays inert and input is consumed, not sent to main.
        ui.sync(_snap([_row("main")]))
        self.assertTrue(ui.extra)
        self.assertEqual({}, ui.current)
        self.assertIn("다시 선택", model.notice)
        self.assertTrue(ui.input(b"secret-keystrokes"))
        self.assertEqual([], model.sent)
        self.assertIn("입력 보류", model.notice)

    def test_input_gating_and_block_command_on_extra_tab(self):
        model = _fake_model()
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        ui.sync(_snap([_row("main"), _row(tab2, kind="ssh", state="running", command_id="c1")]))
        ui.select(tab2)
        # Running command blocks manual input (still returns True so it never leaks to main).
        self.assertTrue(ui.input(b"abc"))
        self.assertEqual([], model.sent)
        self.assertIn("입력 보류", model.notice)
        # Default Host takeover/kill/stop keys are blocked on extra tabs.
        for key in ("t", "c", "H"):
            self.assertTrue(ui.block_command(key))

        # Once manual SSH without command_id, input encodes as standard base64 when SHELL_TAB exists.
        ui.sync(_snap([_row("main"), _row(tab2, kind="ssh", state="manual")]))
        if hasattr(ClientType, "SHELL_TAB"):
            self.assertTrue(ui.input(b"ls\n"))
            _, kind, fields = model.sent[-1]
            self.assertIs(ClientType.SHELL_TAB, kind)
            self.assertEqual("input", fields["op"])
            self.assertEqual(tab2, fields["shell_id"])
            self.assertEqual(base64.b64encode(b"ls\n").decode("ascii"), fields["data_b64"])

    def test_unshown_enable_or_close_confirmation_never_sends_request(self):
        model = _fake_model()
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        ui.sync(_snap([_row("main"), _row(tab2, kind="ssh", state="manual")]))
        ui.select(tab2)
        # Enter enable modal without calling painted(): pressing 'y' must NOT confirm.
        self.assertTrue(ui.event(Passthrough(b"e")))
        self.assertEqual("enable", ui.mode)
        self.assertFalse(ui.shown)
        self.assertTrue(ui.event(Passthrough(b"y")))
        self.assertEqual([], model.sent)
        self.assertEqual("enable", ui.mode)
        self.assertFalse(ui.shown)

        # Dismiss the unshown enable modal, then verify target change invalidates an open close modal.
        self.assertTrue(ui.event(Passthrough(b"\x1b")))
        self.assertEqual("", ui.mode)
        self.assertTrue(ui.event(Passthrough(b"x")))
        ui.painted()
        self.assertTrue(ui.shown)
        ui.sync(_snap([_row("main"), _row(tab2, kind="ssh", state="ready")]))
        self.assertFalse(ui.shown)
        self.assertIsNone(ui.target)

    def test_narrow_width_collapses_buttons_and_keeps_plus_and_details(self):
        model = _fake_model(cols=36, rows=12)
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        ui.sync(_snap([_row("main", title="local"), _row(tab2, kind="ssh", title="dgx-spark", state="running",
                                                         task_id="t-2", task_status="running", task_summary="train")]))
        ui.select(tab2)
        buttons = ui.buttons(36)
        self.assertEqual("list", buttons[0][0])
        self.assertEqual("[1/2]" if ui.selected == "main" else "[2/2]", buttons[0][3])
        self.assertEqual("+", buttons[-1][0])
        details = "\n".join(ui.details())
        self.assertIn("t-2", details)
        self.assertIn("train", details)
        self.assertIn(tab2, details)

    def test_old_ssh_address_input_mode_is_removed(self):
        model = _fake_model()
        ui = ShellTabs(model)
        ui.sync(_snap([_row("main")]))
        self.assertTrue(ui.event(Passthrough(b"s")))
        self.assertEqual("", ui.mode)
        self.assertTrue(ui.event(Passthrough(b"-oProxyCommand=bad")))
        self.assertTrue(ui.event(Passthrough(b"\r")))
        self.assertEqual([], model.sent)

    def test_plus_click_creates_local_tab_and_focuses_host_on_completion(self):
        model = _fake_model()
        ui = ShellTabs(model)
        ui.sync(_snap([_row("main")]))
        plus = next(btn for btn in ui.buttons(100) if btn[0] == "+")
        self.assertTrue(ui.click(plus[1], 100))
        self.assertTrue(ui.focus_new)
        self.assertEqual("creating", ui.mode)
        rid, kind, fields = model.sent[-1]
        self.assertIs(ClientType.SHELL_TAB, kind)
        self.assertEqual({"op": "new_local"}, fields)

        tab2 = str(uuid4())
        self.assertTrue(ui.result({"id": rid, "ok": True, "shell_id": tab2, "generation": 1}))
        ui.sync(_snap([_row("main"), _row(tab2, title="Local", state="ready")]))
        self.assertEqual(tab2, ui.selected)
        self.assertIsNone(model.host_panel)
        self.assertIn(("focus", PaneId.HOST_SHELL, {}), model.sent)

    def test_double_click_details_then_rename_korean_enter_and_esc_for_main_and_extra_tab(self):
        model = _fake_model()
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        ui.sync(_snap([_row("main", title="Host"), _row(tab2, title="Local", state="ready")]))

        # Main tab: double-click opens details, R opens rename, Korean UTF-8 + Enter sends trimmed rename.
        main_btn = next(btn for btn in ui.buttons(100) if btn[0] == "main")
        self.assertTrue(ui.click(main_btn[1], 100))
        self.assertEqual("", ui.mode)
        model._last_now = 1000.2
        self.assertTrue(ui.click(main_btn[1], 100, previous=ui.last_press))
        self.assertEqual("", ui.mode)
        self.assertIsNotNone(model.host_panel)
        self.assertTrue(ui.event(Passthrough(b"R")))
        self.assertEqual("rename", ui.mode)
        self.assertIsNotNone(model.host_panel)
        for chunk in ("  학습서버  ".encode("utf-8")[:5], "  학습서버  ".encode("utf-8")[5:], b"\r"):
            self.assertTrue(ui.event(Passthrough(chunk)))
        rid, kind, fields = model.sent[-1]
        self.assertIs(ClientType.SHELL_TAB, kind)
        self.assertEqual({"op": "rename", "shell_id": "main", "generation": 1, "title": "학습서버"}, fields)
        self.assertEqual("", ui.mode)
        self.assertIsNone(model.host_panel)
        self.assertTrue(ui.result({"id": rid, "ok": True, "shell_id": "main", "generation": 1}))
        self.assertEqual("학습서버", ui.tabs["main"]["title"])

        # Extra tab: double-click opens details, R opens rename, Esc cancels without sending.
        sent_before = len(model.sent)
        tab2_btn = next(btn for btn in ui.buttons(100) if btn[0] == tab2)
        model._last_now = 1001.0
        self.assertTrue(ui.click(tab2_btn[1], 100))
        self.assertIsNone(model.host_panel)
        self.assertEqual(tab2, ui.selected)
        model._last_now = 1001.1
        self.assertTrue(ui.click(tab2_btn[1], 100, previous=ui.last_press))
        self.assertEqual("", ui.mode)
        self.assertIsNotNone(model.host_panel)
        self.assertTrue(ui.event(Passthrough(b"R")))
        self.assertEqual("rename", ui.mode)
        self.assertTrue(ui.event(Passthrough("취소".encode("utf-8"))))
        self.assertTrue(ui.event(Passthrough(b"\x1b")))
        self.assertEqual("", ui.mode)
        self.assertIsNone(model.host_panel)
        self.assertEqual(sent_before, len(model.sent))

    def test_extra_local_tab_inline_ssh_ready_forwards_executor_switch(self):
        model = _fake_model()
        ui = ShellTabs(model)
        tab2 = str(uuid4())
        ep = str(uuid4())
        inline_row = _row(tab2, kind="local", title="Local", state="remote_ready", executor="worker", epoch=ep)
        inline_row.update(inline_ssh=True, is_remote=True, ssh_destination="dgx-spark")
        main = _row("main")
        ui.sync(_snap([main, inline_row, _row(str(uuid4()), state="closed")]))
        ui.select(tab2)
        ui.executor("manager")
        _, kind, fields = model.sent[-1]
        self.assertIs(ClientType.SHELL_TAB, kind)
        self.assertEqual(
            {"op": "executor_all", "executor": "manager", "targets": [
                {"shell_id": "main", "generation": 1, "epoch": main["epoch"]},
                {"shell_id": tab2, "generation": 1, "epoch": ep}]},
            fields,
        )


class ShellTabsProductModelIntegrationTests(unittest.TestCase):
    def test_manager_focus_preserved_on_tab_select_and_ready_ssh_allows_disable_with_old_command_id(self):
        from independent_support_cw06 import RecordingSender, snap
        from workbench.ui.product.model import ProductModel

        sender = RecordingSender()
        model = ProductModel(sender, 30, 120, clock=lambda: 1000.0)
        tab2 = str(uuid4())
        state = snap(focus="manager_omp")
        state["panes"]["host_shell"]["session_id"] = "main-pty-session"
        state["shell_tabs"] = [
            _row("main", title="local", state="ready"),
            _row(tab2, kind="ssh", title="dgx", state="ready", command_id="old-cmd-1"),
        ]
        model.apply_snapshot(state)
        self.assertIs(PaneId.MANAGER_OMP, model.focus)

        # Selecting extra tab keeps keyboard focus on MANAGER_OMP.
        model.shell_tabs.select(tab2)
        self.assertIs(PaneId.MANAGER_OMP, model.focus)
        self.assertEqual(tab2, model.shell_tabs.selected)

        # Ready SSH tab with a lingering past command_id still allows 'd' (disable).
        self.assertTrue(model.shell_tabs.event(Passthrough(b"d")))
        disable_reqs = [item for item in sender.sent if item[0] == "shell_tab" and item[1].get("op") == "disable"]
        self.assertEqual(1, len(disable_reqs), sender.sent)
        self.assertEqual(tab2, disable_reqs[0][1]["shell_id"])

        # Bundled snapshot updates tab state cleanly without reverting selection.
        state2 = snap(focus="manager_omp")
        state2["panes"]["host_shell"]["session_id"] = "main-pty-session"
        state2["shell_tabs"] = [
            _row("main", title="local", state="ready"),
            _row(tab2, kind="ssh", title="dgx", state="manual", command_id=None),
        ]
        model.on_state(state2)
        self.assertEqual(tab2, model.shell_tabs.selected)
        self.assertEqual("manual", model.shell_tabs.current["state"])
        self.assertIs(PaneId.MANAGER_OMP, model.focus)


if __name__ == "__main__":
    unittest.main()
