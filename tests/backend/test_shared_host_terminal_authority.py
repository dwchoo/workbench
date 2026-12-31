"""AC-T05: takeover_current is exclusive to the primary attached UI."""
import test_ui_server_share_attach_independent as shared
from workbench.contracts.ui_v1 import ClientType


class PromptAuthorityTests(shared.Fixture):
    def test_primary_only_even_when_hub_is_verified_and_shared_attached(self):
        target = {"generation": 1, "request_id": "run1", "owner_epoch": 2}
        calls = []
        self.controller.takeover_current = lambda shown: calls.append(shown) or {"input_owner": "user"}
        primary = self.tui()
        for client in (self.raw(), self.shared(), self.raw("workbench-cli")):
            with self.subTest(name=client):
                result = client.request(ClientType.TAKEOVER_CURRENT, target=target)
                self.assertFalse(result["ok"], result)
                self.assertEqual("not_attached", result["reason"])
                self.assertEqual([], calls)
        result = primary.request(ClientType.TAKEOVER_CURRENT, target=target)
        self.assertTrue(result["ok"], result)
        self.assertEqual([target], calls)
