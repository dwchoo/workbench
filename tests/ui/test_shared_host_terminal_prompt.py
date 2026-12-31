"""AC-T05: a click received before the prompt is shown is not consent.

ProductModel.handle_input -> sender is the agreed seam. The model fixture
cannot prove physical rendering or actual curses/SSH behavior.
"""
import copy
import unittest

from workbench.contracts import ui_v1
from workbench.ui.product.input import PREFIX

from support import FakeSender, snapshot
from workbench.contracts.v1 import PaneId
from workbench.ui.product.model import ProductModel


TARGET = {"generation": 1, "request_id": "qa-managed-run", "owner_epoch": 2}


def running_host():
    state = snapshot(owner="manager", mode="control_wait", focus="host_shell")
    state["panes"]["host_shell"]["shell"].update(
        phase="experiment_started", takeover_target=dict(TARGET),
        takeover_requested=False, takeover_confirmed=False)
    sender = FakeSender()
    model = ProductModel(sender, 30, 120, clock=lambda: 1000.0)
    model.apply_snapshot(state)
    return model, sender


def button_click(model, yes=True):
    row, start, _end = model.takeover_buttons()[0 if yes else 1]
    return (f"\x1b[<0;{start + 1};{row + 1}M"
            f"\x1b[<0;{start + 1};{row + 1}m").encode()


class PromptConsentBatchTests(unittest.TestCase):
    def test_trigger_and_yes_mouse_in_one_batch_do_not_approve_unseen_prompt(self):
        model, sender = running_host()
        self.assertIsNone(model.takeover_prompt)
        model.handle_input(b"a" + button_click(model))
        self.assertEqual([], sender.sent,
                         "a click in the triggering batch is not consent and no input may leak")
        self.assertEqual({"target": TARGET}, model.takeover_prompt)
        self.assertIs(PaneId.HOST_SHELL, model.focus)
        self.assertEqual("manager", model.input_owner())

    def test_separate_yes_click_on_already_open_prompt_requests_only_shown_target(self):
        model, sender = running_host()
        model.handle_input(b"a")
        self.assertEqual({"target": TARGET}, model.takeover_prompt)
        self.assertEqual([], sender.sent)
        model.handle_input(button_click(model))
        self.assertEqual([("takeover_current", {"target": TARGET}, b"")], sender.sent)
        self.assertIsNone(model.takeover_prompt)
        self.assertEqual("manager", model.input_owner(), "request alone is not input ownership")

    def test_separate_no_click_cancels_without_request_or_mouse_input(self):
        model, sender = running_host()
        model.handle_input(b"a")
        self.assertIsNotNone(model.takeover_prompt)
        model.handle_input(button_click(model, yes=False))
        self.assertIsNone(model.takeover_prompt)
        self.assertEqual([], sender.sent)


class PromptInputProtectionTests(unittest.TestCase):
    def test_host_focus_click_does_not_open_prompt_or_acquire_input(self):
        model, sender = running_host()
        model.handle_input(bytes([PREFIX]) + b"1")
        sender.sent.clear()
        top, left, _, _ = model.visible_boxes()[PaneId.HOST_SHELL]
        model.handle_input((f"\x1b[<0;{left + 3};{top + 3}M"
                            f"\x1b[<0;{left + 3};{top + 3}m").encode())
        self.assertEqual([("focus", {"pane": "host_shell"}, b"")], sender.sent)
        self.assertIsNone(model.takeover_prompt)
        self.assertEqual("manager", model.input_owner())

    def test_first_character_or_paste_is_dropped_not_replayed_after_success(self):
        for trigger in (b"secret", b"\x1b[200~secret\x1b[201~"):
            with self.subTest(trigger=trigger):
                model, sender = running_host()
                model.handle_input(trigger)
                self.assertEqual([], sender.sent)
                self.assertIsNotNone(model.takeover_prompt)
                model.handle_input(b"y")
                self.assertEqual([("takeover_current", {"target": TARGET}, b"")], sender.sent)
                model.handle_input(b"pending input")
                self.assertEqual(1, len(sender.sent))
                model.on_result(ui_v1.result("r1", True, shell={"input_owner": "user",
                    "parent_mode": "manual_foreground", "phase": "experiment_started",
                    "takeover_confirmed": True}))
                self.assertEqual(1, len(sender.sent), "held text must never be replayed")
                model.handle_input(b"new")
                self.assertEqual(("input", {"pane": "host_shell"}, b"new"), sender.sent[-1])

    def test_keyboard_cancellation_and_unrelated_prompt_input_never_leak(self):
        for cancel in (b"n", b"N", b"\x1b"):
            with self.subTest(cancel=cancel):
                model, sender = running_host()
                model.handle_input(b"a")
                model.handle_input(b"\x03")  # prompt open: not an approval or a signal
                model.handle_input(b"\x1b[200~y\x1b[201~")
                model.handle_input(b"yn")
                model.handle_input(b"\x1b[<64;4;4M")
                self.assertIsNotNone(model.takeover_prompt)
                self.assertEqual([], sender.sent)
                model.handle_input(cancel, now=1)
                model.flush_input(now=2)
                self.assertIsNone(model.takeover_prompt)
                self.assertEqual([], sender.sent)

    def test_same_batch_character_and_yes_key_do_not_approve(self):
        model, sender = running_host()
        model.handle_input(b"ay")
        self.assertIsNotNone(model.takeover_prompt)
        self.assertEqual([], sender.sent)

    def test_target_change_closes_prompt_and_no_late_yes_acquires_new_run(self):
        for field, value in (("generation", 2), ("owner_epoch", 3), ("request_id", "different-run")):
            with self.subTest(field=field):
                model, sender = running_host()
                model.handle_input(b"a")
                changed = copy.deepcopy(model.state)
                changed["panes"]["host_shell"]["shell"]["takeover_target"][field] = value
                model.on_state(changed)
                self.assertIsNone(model.takeover_prompt)
                model.handle_input(b"y")
                self.assertEqual([], sender.sent)
                self.assertIsNotNone(model.takeover_prompt, "late yes is a new trigger, not consent")

    def test_owner_change_or_host_exit_closes_prompt_without_request_or_input_replay(self):
        for change in ("owner", "exit", "closing"):
            with self.subTest(change=change):
                model, sender = running_host()
                model.handle_input(b"a")
                if change == "closing":
                    model.on_closing({"reason": "backend_shutdown"})
                else:
                    state = copy.deepcopy(model.state)
                    if change == "owner":
                        state["panes"]["host_shell"]["input_owner"] = "user"
                        state["panes"]["host_shell"]["shell"]["input_owner"] = "user"
                    else:
                        state["panes"]["host_shell"]["alive"] = False
                    model.on_state(state)
                self.assertIsNone(model.takeover_prompt)
                self.assertEqual([], sender.sent)

    def test_focus_change_cancels_and_refused_response_never_replays_input(self):
        model, sender = running_host()
        model.handle_input(b"a")
        model.handle_input(bytes([PREFIX]) + b"1")
        self.assertIsNone(model.takeover_prompt)
        self.assertEqual([("focus", {"pane": "manager_omp"}, b"")], sender.sent)
        model, sender = running_host()
        model.handle_input(b"a")
        model.handle_input(b"Y")
        model.on_result(ui_v1.result("r1", False, reason=ui_v1.Reason.TAKEOVER_HELD, detail="changed"))
        self.assertEqual("manager", model.input_owner())
        self.assertIn("changed", model.notice)
        self.assertEqual([("takeover_current", {"target": TARGET}, b""),
                          ("snapshot", {}, b"")], sender.sent,
                         "a refusal refreshes state once, never replays input or retries takeover")

    def test_lone_ctrl_c_without_prompt_keeps_existing_signal_path(self):
        model, sender = running_host()
        model.handle_input(b"\x03")
        self.assertIsNone(model.takeover_prompt)
        self.assertEqual([("input", {"pane": "host_shell"}, b"\x03")], sender.sent)


if __name__ == "__main__":
    unittest.main()
