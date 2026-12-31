"""Shared Host UI regressions at handle_input, draw and real UiClient.pump seams."""
import copy
import curses
import time
import unittest
from unittest import mock

from support import FakeSender, FixtureServer, snapshot
from test_product_model import display, make, sgr
from test_product_view_width import FakeWindow, _ACS
from workbench.backend.client import UiClient
from workbench.contracts import ui_v1
from workbench.contracts.v1 import PaneId
from workbench.ui.product.app import dispatch_frames
from workbench.ui.product.input import PREFIX
from workbench.ui.product.model import ProductModel
from workbench.ui.product import view


class TrackingGestureTests(unittest.TestCase):
    def test_tracking_press_then_motion_release_over_other_pane_stay_with_original(self):
        for origin, other in ((PaneId.WORKER_OMP, PaneId.HOST_SHELL),
                              (PaneId.HOST_SHELL, PaneId.MANAGER_OMP)):
            with self.subTest(origin=origin):
                model, sender = make()
                if origin is PaneId.WORKER_OMP:
                    model.handle_input(bytes([PREFIX]) + b"2")
                    model.handle_input(bytes([PREFIX]) + b"3")
                model.on_display(display(origin.value, b"\x1b[?1002h\x1b[?1006h"))
                top, left, height, width = model.visible_boxes()[origin]
                otop, oleft, _, _ = model.visible_boxes()[other]
                sender.sent.clear()
                model.handle_input(sgr(0, left + 3, top + 3))
                model.handle_input(sgr(32, oleft + 3, otop + 3))
                model.handle_input(sgr(0, oleft + 3, otop + 3, True))
                self.assertEqual(("focus", {"pane": origin.value}, b""), sender.sent[0])
                self.assertEqual(1, len(sender.of("focus")))
                frames = sender.of("input")
                self.assertEqual(3, len(frames))
                self.assertEqual({origin.value}, {fields["pane"] for _, fields, _ in frames})
                self.assertEqual(b"\x1b[<0;2;2M", frames[0][2])
                # Cross-pane coordinates are clamped to the original pane, not rerouted.
                row = height - 2 if otop > top else 1
                self.assertEqual(f"\x1b[<32;2;{row}M".encode(), frames[1][2])
                self.assertEqual(f"\x1b[<0;2;{row}m".encode(), frames[2][2])
                self.assertIs(origin, model.focus)


class HiddenCursorDrawTests(unittest.TestCase):
    def test_hidden_agent_cursor_moves_external_anchor_after_output_resize_and_focus(self):
        model, _ = make()
        for pane, key in ((PaneId.MANAGER_OMP, b"1"), (PaneId.WORKER_OMP, b"2")):
            with self.subTest(pane=pane):
                model.handle_input(bytes([PREFIX]) + key)
                for rows, cols, cursor in ((30, 120, b"\x1b[4;6H"), (36, 100, b"\x1b[6;9H")):
                    model.resize(rows, cols)
                    model.on_display(display(pane.value, b"\x1b[?25l" + cursor))
                    win = FakeWindow(rows, cols)
                    with mock.patch.multiple(curses, create=True, **_ACS), \
                            mock.patch.object(view, "_attributes", return_value=0), \
                            mock.patch.object(curses, "curs_set") as visible, \
                            mock.patch.object(win, "move") as move:
                        view.draw(win, model, object())
                    visible.assert_called_with(0)
                    top, left, _, _ = model.visible_boxes()[pane]
                    want = (top + (4 if rows == 30 else 6), left + (6 if cols == 120 else 9))
                    move.assert_called_with(*want)


class OrderedWireStateTests(unittest.TestCase):
    def test_pump_dispatch_preserves_wire_order_in_both_focus_directions(self):
        for old_focus, new_focus, key, result_first in (
                ("manager_omp", "worker_omp", b"2", True),
                ("worker_omp", "manager_omp", b"1", True),
                ("manager_omp", "worker_omp", b"2", False),
                ("worker_omp", "manager_omp", b"1", False)):
            with self.subTest(old_focus=old_focus, result_first=result_first):
                old = snapshot(owner="manager", focus=old_focus)
                new = snapshot(owner="user", focus=new_focus)
                server = FixtureServer(snap=old)
                try:
                    with UiClient(server.path) as client:
                        sender = FakeSender()
                        model = ProductModel(sender, 30, 120)
                        model.attach_done(client.attach()["snapshot"])
                        client.ordered_events = True
                        model.handle_input(bytes([PREFIX]) + key)
                        result = ui_v1.result("r1", True, snapshot=copy.deepcopy(old))
                        if result_first:
                            server._send(result)
                            server.state(new)
                        else:
                            server.state(new)
                            server._send(result)
                        deadline = time.monotonic() + 2
                        while len(client.pending) < 2 and time.monotonic() < deadline:
                            self.assertTrue(client.pump(.1))
                        self.assertEqual(["result", "state"] if result_first else ["state", "result"],
                                         [f.header["type"] for f in client.pending])
                        dispatch_frames(client, model)
                        # Snapshots have no sequence: preserve the last wire event,
                        # do not regroup all STATE frames before all RESULT frames.
                        self.assertEqual(new_focus if result_first else old_focus, model.focus.value)
                        self.assertEqual("user" if result_first else "manager", model.input_owner())
                        self.assertEqual([], client.pending)
                finally:
                    server.close()
