"""AC-T05 takeover_current requires the exact displayed run, never a guessed target."""
import unittest

from workbench.contracts import ui_v1


TARGET = {"generation": 1, "request_id": "managed-run", "owner_epoch": 2}


class TakeoverCurrentContractTests(unittest.TestCase):
    def parse(self, target=TARGET, payload=b"", discarded=0):
        return ui_v1.parse_client_frame(ui_v1.Frame(
            {"v": 1, "type": "takeover_current", "id": "ask1", "target": target}, payload, discarded), 1)

    def test_exact_target_and_no_payload(self):
        message = self.parse()
        self.assertIs(ui_v1.ClientType.TAKEOVER_CURRENT, message.type)
        self.assertEqual({"target": TARGET}, message.fields)
        self.assertEqual(b"", message.payload)
        for payload, discarded in ((b"x", 0), (b"", 1)):
            with self.subTest(payload=payload, discarded=discarded), self.assertRaises(ui_v1.ContractError):
                self.parse(payload=payload, discarded=discarded)

    def test_missing_extra_and_ill_typed_target_fields_are_rejected(self):
        bad = [None, {}, {**TARGET, "pid": 7}]
        for field in TARGET:
            bad.append({k: v for k, v in TARGET.items() if k != field})
        for field in ("generation", "owner_epoch"):
            for value in (True, False, 0, -1, 1.0, "1", None):
                bad.append({**TARGET, field: value})
        for value in (None, "", 1, True, "x" * 65):
            bad.append({**TARGET, "request_id": value})
        for target in bad:
            with self.subTest(target=target), self.assertRaises(ui_v1.ContractError):
                self.parse(target)
