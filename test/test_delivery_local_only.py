import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.gateway import handle_call


class DeliveryLocalOnlyTest(unittest.TestCase):
    def test_rejects_remote_before_commit_and_passes_local_input_unchanged(self):
        config = SimpleNamespace(tracking_enabled=True, tracker={})
        raw = {"id": "STORY-1", "verification": "sha256:verified"}
        args = {"input": raw, "approvalDigest": "sha256:approved"}
        with (
            patch("scripts.integrations.gateway.load_config", return_value=config),
            patch(
                "scripts.integrations.gateway.tracker_adapter", return_value=object()
            ) as adapter,
            patch(
                "scripts.integrations.story_ready._scope",
                return_value={"adapter": "azure_devops"},
            ) as scope,
            patch(
                "scripts.integrations.story_delivery.commit_delivery_input",
                return_value={"ok": True},
            ) as commit,
        ):
            with self.assertRaises(IntegrationError):
                handle_call("tracker_commit_local_delivery_input", args)
            commit.assert_not_called()
            scope.return_value = {"adapter": "local"}
            self.assertEqual(
                handle_call("tracker_commit_local_delivery_input", args), {"ok": True}
            )
            commit.assert_called_once_with(
                adapter.return_value, config, raw, "sha256:approved"
            )
