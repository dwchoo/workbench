"""ui_v1 framing, size limits, negotiation and message validation (fixture)."""
import json
import struct
import unittest

from workbench.contracts import ui_v1
from workbench.contracts.ui_v1 import ClientType, Reason
from workbench.contracts.v1 import ContractError, DisplayChunk, PaneId, new_identifier


def raw_frame(header: bytes, payload_length: int, magic=ui_v1.MAGIC) -> bytes:
    return struct.pack(">4sII", magic, len(header), payload_length) + header


class FramingTests(unittest.TestCase):
    def test_roundtrip_is_byte_exact_and_incremental(self):
        payload = bytes(range(256)) * 10 + b"\x1b[31m\x00\xff"
        data = ui_v1.encode_frame({"v": 1, "type": "paste", "id": "a", "pane": "host_shell"}, payload)
        data += ui_v1.encode_frame({"v": 1, "type": "snapshot", "id": "b"})
        decoder = ui_v1.FrameDecoder()
        frames = []
        for index in range(len(data)):  # one byte at a time
            frames.extend(decoder.feed(data[index:index + 1]))
        self.assertEqual([f.header["id"] for f in frames], ["a", "b"])
        self.assertEqual(frames[0].payload, payload)
        self.assertEqual(frames[1].payload, b"")

    def test_bad_magic_header_bounds_and_json_are_protocol_errors(self):
        cases = [
            raw_frame(b"{}", 0, magic=b"NOPE"),
            struct.pack(">4sII", ui_v1.MAGIC, ui_v1.MAX_HEADER_BYTES + 1, 0),
            struct.pack(">4sII", ui_v1.MAGIC, 1, 0),
            raw_frame(b"not json", 0),
            raw_frame(b'["list"]', 0),
            raw_frame(b'{"no":"type"}', 0),
            struct.pack(">4sII", ui_v1.MAGIC, 20, ui_v1.MAX_DISCARD_PAYLOAD_BYTES + 1),
        ]
        for data in cases:
            decoder = ui_v1.FrameDecoder()
            with self.assertRaises(ui_v1.ProtocolError):
                decoder.feed(data)
            self.assertTrue(decoder.failed)
            with self.assertRaises(ui_v1.ProtocolError):
                decoder.feed(b"")

    def test_oversized_payload_is_consumed_not_retained_and_stream_resyncs(self):
        size = ui_v1.MAX_BUFFERED_PAYLOAD_BYTES + 5
        header = json.dumps({"v": 1, "type": "paste", "id": "big", "pane": "manager_omp"}).encode()
        decoder = ui_v1.FrameDecoder()
        frames = decoder.feed(raw_frame(header, size))
        self.assertEqual(frames, [])
        block = b"z" * 65536
        remaining = size
        while remaining:
            take = min(len(block), remaining)
            frames.extend(decoder.feed(block[:take]))
            remaining -= take
        frames.extend(decoder.feed(ui_v1.encode_frame({"v": 1, "type": "snapshot", "id": "next"})))
        self.assertEqual(len(frames), 2)
        self.assertEqual((frames[0].payload, frames[0].discarded_bytes), (b"", size))
        self.assertEqual(frames[1].header["id"], "next")
        self.assertLessEqual(len(decoder._buffer), 65536)

    def test_paste_limit_boundary_is_buffered_up_to_the_buffer_bound(self):
        exact = ui_v1.encode_frame({"v": 1, "type": "paste", "id": "x", "pane": "host_shell"},
                                   b"a" * ui_v1.MAX_PASTE_BYTES)
        frame, = ui_v1.FrameDecoder().feed(exact)
        self.assertEqual(len(frame.payload), ui_v1.MAX_PASTE_BYTES)
        self.assertEqual(frame.discarded_bytes, 0)
        self.assertGreater(ui_v1.MAX_BUFFERED_PAYLOAD_BYTES, ui_v1.MAX_PASTE_BYTES)

    def test_encoder_rejects_unbounded_or_non_json_headers(self):
        with self.assertRaises(ContractError):
            ui_v1.encode_frame({"type": "x", "pad": "a" * ui_v1.MAX_HEADER_BYTES})
        with self.assertRaises(ContractError):
            ui_v1.encode_frame({"type": "x", "bad": float("nan")})
        with self.assertRaises(ContractError):
            ui_v1.encode_frame({"no": "type"})
        with self.assertRaises(ContractError):
            ui_v1.encode_frame({"type": "x"}, "text")


class NegotiationAndValidationTests(unittest.TestCase):
    def parse(self, header, payload=b"", version=1, discarded=0):
        return ui_v1.parse_client_frame(ui_v1.Frame(header, payload, discarded), version)

    def test_version_negotiation(self):
        self.assertEqual(ui_v1.negotiate([1]), 1)
        self.assertEqual(ui_v1.negotiate([0, 1, 7]), 1)
        for bad in ([2], [], "1", [1.0], None, [True], list(range(20))):
            self.assertIsNone(ui_v1.negotiate(bad), bad)

    def test_hello_first_and_once(self):
        message = self.parse(ui_v1.hello("t"), version=None)
        self.assertIs(message.type, ClientType.HELLO)
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "snapshot", "id": "a"}, version=None)
        with self.assertRaises(ContractError):
            self.parse(ui_v1.hello("t"), version=1)

    def test_negotiated_version_is_required_on_every_frame(self):
        for value in (None, 2, "1", True):
            with self.assertRaises(ContractError):
                self.parse({"v": value, "type": "snapshot", "id": "a"})

    def test_field_validation(self):
        good = self.parse({"v": 1, "type": "resize", "id": "r", "rows": 24, "cols": 80})
        self.assertEqual((good.fields["pane"], good.fields["rows"], good.fields["cols"]), (None, 24, 80))
        bad_headers = [
            {"v": 1, "type": "resize", "id": "r", "rows": 0, "cols": 80},
            {"v": 1, "type": "resize", "id": "r", "rows": 24, "cols": 1001},
            {"v": 1, "type": "resize", "id": "r", "rows": True, "cols": 80},
            {"v": 1, "type": "focus", "id": "f", "pane": "tmux"},
            {"v": 1, "type": "paste", "id": "p"},
            {"v": 1, "type": "snapshot"},
            {"v": 1, "type": "snapshot", "id": "x" * 65},
            {"v": 1, "type": "snapshot", "id": "\n"},
            {"v": 1, "type": "attach", "id": "a", "size": {"rows": 1}},
            {"v": 1, "type": "shutdown_confirm", "id": "s"},
            {"v": 1, "type": "confirm_boot", "id": "b", "boot_id": ""},
            {"v": 1, "type": "nope", "id": "n"},
        ]
        for header in bad_headers:
            with self.assertRaises(ContractError, msg=header):
                self.parse(header)
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "snapshot", "id": "a"}, payload=b"x")
        paste = self.parse({"v": 1, "type": "paste", "id": "p", "pane": "worker_omp"}, payload=b"hi")
        self.assertEqual((paste.fields["pane"], paste.payload), (PaneId.WORKER_OMP, b"hi"))

    def test_every_client_type_has_a_documented_request_shape(self):
        uid = "12345678-1234-4234-8234-123456789abc"
        extras = {"input": {"pane": "host_shell"}, "paste": {"pane": "host_shell"},
                  "resize": {"rows": 1, "cols": 1}, "focus": {"pane": "manager_omp"},
                  "restart_pane": {"pane": "worker_omp"}, "kill_pane": {"pane": "host_shell"},
                  "stop_command": {"command_id": uid},
                  "shutdown_confirm": {"token": "t"}, "confirm_boot": {"boot_id": "b"},
                  "resume": {"reconciled": True},
                  "important_archive_close": {"subject_kind": "task", "subject_id": uid, "confirmed": True},
                  "important_delete_db": {"db_uuid": uid, "confirmed": True},
                  "raw_query": {"source_kind": "run", "source_id": uid, "offset": 0, "limit": 10},
                  "inbox_notice": {"request_id": REQUEST_ID, "delivery_id": DELIVERY_ID, "event": "new",
                                   "fields": notice_fields()},
                  "task_status": {"task_ids": [uid]},
                  "cancel_task": {"task_id": uid, "request_id": REQUEST_ID,
                                  "expect": {"status": "running", "command_id": None}, "reason": None}}
        extras["takeover_current"] = {"target": {"generation": 1, "request_id": "run1", "owner_epoch": 2}}
        extras["decide_host_commands"] = {"approval_id": uid, "approve": True}
        extras["set_host_executor"] = {"executor": "manager", "epoch": uid}
        extras["shell_tab"] = {"op": "new_local"}
        # Also verify every shell_tab op parses strictly.
        import base64
        for op_fields in (
            {"op": "new_ssh", "destination": "dgx-spark"},
            {"op": "close", "shell_id": uid, "generation": 1},
            {"op": "enable", "shell_id": uid, "generation": 1},
            {"op": "disable", "shell_id": uid, "generation": 1},
            {"op": "executor", "shell_id": uid, "generation": 1, "executor": "manager", "epoch": uid},
            {"op": "input", "shell_id": uid, "generation": 1, "data_b64": base64.b64encode(b"ls\n").decode("ascii")},
            {"op": "resize", "shell_id": uid, "generation": 1, "rows": 24, "cols": 80},
        ):
            with self.subTest(shell_tab=op_fields["op"]):
                parsed = self.parse(ui_v1.request(ClientType.SHELL_TAB, "st1", **op_fields))
                self.assertIs(parsed.type, ClientType.SHELL_TAB)
        for bad_fields in (
            {"op": "bogus"},
            {"op": "close"},
            {"op": "input", "shell_id": uid, "generation": 1, "data_b64": "!!!not-base64!!!"},
        ):
            with self.subTest(bad_shell_tab=bad_fields), self.assertRaises(ContractError):
                self.parse(ui_v1.request(ClientType.SHELL_TAB, "st-bad", **bad_fields))
        for kind in ClientType:
            if kind is ClientType.HELLO:
                continue
            message = self.parse(ui_v1.request(kind, "id1", **extras.get(kind.value, {})))
            self.assertIs(message.type, kind)

    def test_shell_tab_rename_validation(self):
        uid = "12345678-1234-4234-8234-123456789abc"
        for raw, expected in (
            ("a", "a"),
            ("  학습탭  ", "학습탭"),
            ("가" * 32, "가" * 32),
            ("  " + "x" * 32 + "  ", "x" * 32),
        ):
            with self.subTest(title=raw):
                parsed = self.parse(ui_v1.request(
                    ClientType.SHELL_TAB, "rn1", op="rename", shell_id=uid, generation=1, title=raw,
                ))
                self.assertIs(parsed.type, ClientType.SHELL_TAB)
                self.assertEqual(expected, parsed.fields["title"])
        for bad_fields in (
            {"op": "rename", "shell_id": uid, "generation": 1},
            {"op": "rename", "shell_id": uid, "generation": 1, "title": ""},
            {"op": "rename", "shell_id": uid, "generation": 1, "title": "   "},
            {"op": "rename", "shell_id": uid, "generation": 1, "title": "가" * 33},
            {"op": "rename", "shell_id": uid, "generation": 1, "title": "bad\nname"},
            {"op": "rename", "shell_id": uid, "generation": 1, "title": "bad\x1b[31m"},
            {"op": "rename", "shell_id": uid, "generation": 1, "title": 123},
            {"op": "rename", "generation": 1, "title": "ok"},
            {"op": "rename", "shell_id": uid, "title": "ok"},
        ):
            with self.subTest(bad_rename=bad_fields), self.assertRaises(ContractError):
                self.parse(ui_v1.request(ClientType.SHELL_TAB, "rn-bad", **bad_fields))

    def test_restart_pane_names_one_pane_and_carries_no_payload(self):
        for pane in PaneId:
            message = self.parse({"v": 1, "type": "restart_pane", "id": "r", "pane": pane.value})
            self.assertIs(message.type, ClientType.RESTART_PANE)
            self.assertIs(message.fields["pane"], pane)
        for header in ({"v": 1, "type": "restart_pane", "id": "r"},
                       {"v": 1, "type": "restart_pane", "id": "r", "pane": None},
                       {"v": 1, "type": "restart_pane", "id": "r", "pane": "tmux"},
                       {"v": 1, "type": "restart_pane", "id": "r", "pane": 1},
                       {"v": 1, "type": "restart_pane", "pane": "manager_omp"}):
            with self.assertRaises(ContractError, msg=header):
                self.parse(header)
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "restart_pane", "id": "r", "pane": "manager_omp"}, payload=b"x")
        self.assertEqual(ui_v1.request(ClientType.RESTART_PANE, "r", pane="manager_omp")["type"], "restart_pane")

    def test_kill_pane_names_one_pane_and_carries_no_payload(self):
        # C-D63: the backend accepts only host_shell, but the contract parses every PaneId so an
        # OMP pane is refused with a reason (pane_not_killable) rather than as an invalid message.
        for pane in PaneId:
            message = self.parse({"v": 1, "type": "kill_pane", "id": "k", "pane": pane.value})
            self.assertIs(message.type, ClientType.KILL_PANE)
            self.assertIs(message.fields["pane"], pane)
            self.assertEqual(set(message.fields), {"pane"})
        for header in ({"v": 1, "type": "kill_pane", "id": "k"},
                       {"v": 1, "type": "kill_pane", "id": "k", "pane": None},
                       {"v": 1, "type": "kill_pane", "id": "k", "pane": "tmux"},
                       {"v": 1, "type": "kill_pane", "id": "k", "pane": 1},
                       {"v": 1, "type": "kill_pane", "pane": "host_shell"},
                       {"v": 2, "type": "kill_pane", "id": "k", "pane": "host_shell"}):
            with self.assertRaises(ContractError, msg=header):
                self.parse(header)
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "kill_pane", "id": "k", "pane": "host_shell"}, payload=b"x")
        self.assertEqual(ui_v1.request(ClientType.KILL_PANE, "k", pane="host_shell"),
                         {"v": 1, "type": "kill_pane", "id": "k", "pane": "host_shell"})

    def test_stop_command_names_one_canonical_command_id_and_carries_no_payload(self):
        # CS-O10: the UI sends the command_id it showed in its confirm; the backend never picks the target.
        uid = "12345678-1234-4234-8234-123456789abc"
        message = self.parse({"v": 1, "type": "stop_command", "id": "s", "command_id": uid})
        self.assertEqual((message.type, message.id, message.fields), (ClientType.STOP_COMMAND, "s", {"command_id": uid}))
        for header in ({"v": 1, "type": "stop_command", "id": "s"},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": None},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": ""},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": 7},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": uid.upper()},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": "not-a-uuid"},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": uid + "0"},
                       {"v": 1, "type": "stop_command", "id": "s", "command_id": "x" * 5000},
                       {"v": 1, "type": "stop_command", "command_id": uid},
                       {"v": 2, "type": "stop_command", "id": "s", "command_id": uid}):
            with self.assertRaises(ContractError, msg=header):
                self.parse(header)
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "stop_command", "id": "s", "command_id": uid}, payload=b"x")
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "stop_command", "id": "s", "command_id": uid}, discarded=3)
        self.assertEqual(ui_v1.request(ClientType.STOP_COMMAND, "s", command_id=uid),
                         {"v": 1, "type": "stop_command", "id": "s", "command_id": uid})

    def test_restart_pane_host_shell_parses(self):
        message = self.parse({"v": 1, "type": "restart_pane", "id": "r", "pane": "host_shell"})
        self.assertEqual((message.type, message.fields), (ClientType.RESTART_PANE, {"pane": PaneId.HOST_SHELL}))

    def test_kill_refusal_reasons_are_contract_values(self):
        for name, value in (("PANE_NOT_KILLABLE", "pane_not_killable"), ("PANE_EXITED", "pane_exited"),
                            ("KILL_IN_PROGRESS", "kill_in_progress"), ("KILL_FAILED", "kill_failed")):
            self.assertEqual(Reason[name].value, value)

    def test_restart_refusal_reasons_are_contract_values(self):
        for name, value in (("PANE_ALIVE", "pane_alive"), ("PANE_NOT_RESTARTABLE", "pane_not_restartable"),
                            ("RESTART_IN_PROGRESS", "restart_in_progress"), ("RESTART_FAILED", "restart_failed")):
            self.assertEqual(Reason[name].value, value)

    def test_approval_decide_is_removed_and_pause_resume_shapes_stay(self):
        # C-D66: the manager's to_worker is the user's standing delegation; there is no UI approval.
        self.assertNotIn("approval_decide", {kind.value for kind in ClientType})
        approval_id = "6f1c1f4e-7d55-4b49-9d1c-0f5d8a3c1b2a"
        for header in ({"v": 1, "type": "approval_decide", "id": "a", "approval_id": approval_id,
                        "decision": "approve"},
                       {"v": 1, "type": "resume", "id": "r"},
                       {"v": 1, "type": "resume", "id": "r", "reconciled": "true"},
                       {"v": 1, "type": "resume", "id": "r", "reconciled": 1}):
            with self.assertRaises(ContractError, msg=header):
                self.parse(header)
        self.assertEqual(self.parse({"v": 1, "type": "pause", "id": "p"}).fields, {})
        self.assertEqual(self.parse({"v": 1, "type": "resume", "id": "r", "reconciled": False}).fields,
                         {"reconciled": False})
        with self.assertRaises(ContractError):
            self.parse({"v": 1, "type": "pause", "id": "p"}, payload=b"x")
        self.assertFalse(hasattr(ui_v1, "APPROVAL_DECISIONS"))

    def test_pause_resume_without_attach_is_a_documented_hub_only_addition(self):
        # HB-06 (Hub SPEC "ui_v1 변경"): an added permission, so the contract version stays 1.
        self.assertEqual(ui_v1.NON_ATTACHED_CONTROL_CLIENTS, frozenset({"workbench-hub"}))
        self.assertIsInstance(ui_v1.NON_ATTACHED_CONTROL_CLIENTS, frozenset)
        self.assertEqual((ui_v1.VERSION, ui_v1.SUPPORTED_VERSIONS), (1, (1,)))
        doc = " ".join(ui_v1.__doc__.split())
        start = doc.index("``pause`` (")
        section = doc[start:doc.index("Automation state (CW-18 U3", start)]
        for phrase in ("attached client, or a connection that did not attach",
                       ":data:`NON_ATTACHED_CONTROL_CLIENTS`", "``workbench-hub``",
                       "peer uid", "backend's effective uid", "``not_attached``",
                       "does not take the attach slot", "``state`` push",
                       "``resume_not_reconciled``"):
            self.assertIn(phrase, section)

    def test_automation_refusal_reasons_are_contract_values_and_approval_reasons_are_gone(self):
        for name, value in (("HOST_SHELL_AUTOMATION", "host_shell_automation"),
                            ("RESUME_NOT_RECONCILED", "resume_not_reconciled")):
            self.assertEqual(Reason[name].value, value)
        values = {reason.value for reason in Reason}
        for gone in ("approval_unknown", "approval_not_pending", "approval_failed", "automation_paused",
                     "automation_unavailable"):
            self.assertNotIn(gone, values)

    def test_task_and_worker_state_values_are_contract_values(self):
        # C-D66: the snapshot's task and worker (U5 renders these instead of approval cards).
        self.assertEqual(ui_v1.WORKER_STATES, ("idle", "busy"))
        self.assertEqual(ui_v1.TASK_STATUSES, ("dispatched", "starting", "running", "waiting_report", "held",
                                               "cancelling", "finished", "blocked", "closed"))
        self.assertEqual(ui_v1.TASK_KINDS, ("experiment", "work"))

    def test_automation_state_values_are_contract_values(self):
        # CW-18 U3: the published automation state and the manager turn interruption (U5 renders these).
        self.assertEqual(ui_v1.AUTOMATION_STATES, ("idle", "active", "held", "pausing", "paused", "resuming"))
        self.assertEqual(ui_v1.INTERRUPTION_STATES, ("none", "not_needed", "requesting", "requested", "confirmed",
                                                     "request_failed", "unknown"))
        self.assertNotIn("not_configured", ui_v1.AUTOMATION_STATES)

    def test_results_and_rejects_carry_reasons(self):
        result = ui_v1.result("x", False, reason=Reason.PASTE_TOO_LARGE, detail="d")
        self.assertEqual((result["ok"], result["reason"], result["detail"]), (False, "paste_too_large", "d"))
        reject = ui_v1.reject(Reason.VERSION_MISMATCH, "no")
        self.assertEqual((reject["type"], reject["supported"]), ("reject", [1]))


REQUEST_ID = "6f1b6a3e-2f40-4a3f-9d4e-0c1b2a3d4e5f"
DELIVERY_ID = "0b9c4f62-0d2a-4b8e-9b55-3f2c1d0e9a87"
TASK_ID = "2c5e8a1f-7b3d-4c9e-8f60-1a2b3c4d5e6f"
COMMAND_ID = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"


def notice_fields(**changes):
    fields = {"request_id": REQUEST_ID, "seq": 3, "title": "Collect the logs", "origin": {"kind": "owner"},
              "state": "NEW", "excerpt": "first 1000 characters", "hint": "workbench_inbox show"}
    fields.update(changes)
    return fields


class InboxRequestShapeTests(unittest.TestCase):
    """TI-09 (Task Inbox SPEC "Hub → backend"): ``inbox_notice``, ``task_status``, ``cancel_task`` field rules."""

    def parse(self, header):
        return ui_v1.parse_client_frame(ui_v1.Frame(header, b"", 0), 1)

    def assert_invalid(self, *headers):
        for header in headers:
            with self.subTest(header=header), self.assertRaises(ContractError):
                self.parse(header)

    def test_inbox_notice_carries_a_request_delivery_event_and_bounded_fields(self):
        header = {"v": 1, "type": "inbox_notice", "id": "n", "request_id": REQUEST_ID, "delivery_id": DELIVERY_ID,
                  "event": "new", "fields": notice_fields()}
        message = self.parse(header)
        self.assertIs(message.type, ClientType.INBOX_NOTICE)
        self.assertEqual(message.fields, {"request_id": REQUEST_ID, "delivery_id": DELIVERY_ID, "event": "new",
                                          "fields": notice_fields()})
        for event in ("new", "answered", "updated", "revised", "cancelled", "linked_task_closed"):
            self.assertEqual(self.parse({**header, "event": event}).fields["event"], event)
        self.assertEqual(self.parse({**header, "fields": notice_fields(excerpt="x" * 1000, hint=None)})
                         .fields["fields"]["excerpt"], "x" * 1000)
        missing = notice_fields()
        del missing["hint"]
        self.assert_invalid(
            {**header, "request_id": REQUEST_ID.upper()}, {**header, "delivery_id": "d1"},
            {**header, "event": "started"}, {**header, "event": None}, {**header, "fields": None},
            {**header, "fields": missing}, {**header, "fields": notice_fields(extra=1)},
            {**header, "fields": notice_fields(request_id=DELIVERY_ID)},
            {**header, "fields": notice_fields(seq=0)}, {**header, "fields": notice_fields(seq=True)},
            {**header, "fields": notice_fields(title="")}, {**header, "fields": notice_fields(title="t" * 201)},
            {**header, "fields": notice_fields(origin="owner")}, {**header, "fields": notice_fields(state="DONE")},
            {**header, "fields": notice_fields(excerpt="x" * 1001)}, {**header, "fields": notice_fields(hint=3)})

    def test_task_status_names_one_to_64_distinct_task_ids_and_a_detail_flag(self):
        many = [str(__import__("uuid").uuid4()) for _ in range(64)]
        header = {"v": 1, "type": "task_status", "id": "t", "task_ids": [TASK_ID], "detail": True}
        message = self.parse(header)
        self.assertIs(message.type, ClientType.TASK_STATUS)
        self.assertEqual(message.fields, {"task_ids": [TASK_ID], "detail": True})
        self.assertEqual(self.parse({"v": 1, "type": "task_status", "id": "t", "task_ids": many}).fields,
                         {"task_ids": many, "detail": False})
        self.assert_invalid({**header, "task_ids": []}, {**header, "task_ids": many + [TASK_ID]},
                            {**header, "task_ids": [TASK_ID, TASK_ID]}, {**header, "task_ids": TASK_ID},
                            {**header, "task_ids": ["t1"]}, {**header, "task_ids": None},
                            {**header, "detail": "yes"}, {**header, "detail": 1})

    def test_cancel_task_names_the_task_the_request_and_the_expected_state(self):
        header = {"v": 1, "type": "cancel_task", "id": "c", "task_id": TASK_ID, "request_id": REQUEST_ID,
                  "expect": {"status": "running", "command_id": COMMAND_ID}, "reason": "owner cancelled"}
        message = self.parse(header)
        self.assertIs(message.type, ClientType.CANCEL_TASK)
        self.assertEqual(message.fields, {"task_id": TASK_ID, "request_id": REQUEST_ID,
                                          "expect": {"status": "running", "command_id": COMMAND_ID},
                                          "reason": "owner cancelled"})
        for status in ui_v1.TASK_STATUSES:
            self.assertEqual(self.parse({**header, "expect": {"status": status, "command_id": None}})
                             .fields["expect"], {"status": status, "command_id": None})
        self.assertIsNone(self.parse({**header, "reason": None}).fields["reason"])
        self.assert_invalid({**header, "task_id": "t"}, {**header, "request_id": None},
                            {**header, "expect": None}, {**header, "expect": {"status": "running"}},
                            {**header, "expect": {"status": "gone", "command_id": None}},
                            {**header, "expect": {"status": "running", "command_id": "c1"}},
                            {**header, "expect": {"status": "running", "command_id": None, "x": 1}},
                            {**header, "reason": "r" * 1001}, {**header, "reason": 5})

    def test_the_three_requests_are_documented_as_hub_only_non_attached_additions(self):
        self.assertEqual((ui_v1.VERSION, ui_v1.SUPPORTED_VERSIONS), (1, (1,)))
        doc = " ".join(ui_v1.__doc__.split())
        start = doc.index("Hub requests (Task Inbox")
        section = doc[start:doc.index("Automation state (CW-18 U3", start)]
        for phrase in ("``inbox_notice``", "``task_status``", "``cancel_task``",
                       ":data:`NON_ATTACHED_CONTROL_CLIENTS`", "``not_attached``", "``unsupported_type``",
                       "attach slot", "64"):
            self.assertIn(phrase, section)


class DisplayTests(unittest.TestCase):
    def test_display_chunk_roundtrip_uses_raw_payload(self):
        chunk = DisplayChunk(new_identifier(), 1, PaneId.HOST_SHELL, 7, b"\x1b[2J\xff\x00")
        frame, = ui_v1.FrameDecoder().feed(ui_v1.encode_display(chunk, replay=True))
        self.assertTrue(frame.header["replay"])
        self.assertNotIn("data", frame.header)
        self.assertEqual(ui_v1.decode_display(frame), chunk)
        with self.assertRaises(ContractError):
            ui_v1.decode_display(ui_v1.Frame({"type": "display", "pane": "host_shell", "session_id": "x",
                                              "generation": 1, "sequence": 1}, b""))
        with self.assertRaises(ContractError):
            ui_v1.encode_display(b"raw")


if __name__ == "__main__":
    unittest.main()
