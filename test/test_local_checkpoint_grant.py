import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.integrations import run_local_tracker, story_ready
from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LocalTrackerAdapter


class LocalCheckpointGrantTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.checkpoint_scope.return_value = {
            "adapter": "local",
            "destination": "file:///board",
            "scope": "scope",
        }
        self.request = {"to": "done", "ref": "STORY-1"}
        self.grant = json.dumps(
            {"destination": "file:///board", "request": self.request}
        )

    def test_scope_and_granted_write(self):
        self.assertEqual(
            run_local_tracker.handle_call("checkpoint_scope", {}, self.store)["scope"],
            "scope",
        )
        with patch.dict(os.environ, {"CWP_LOCAL_DELIVERY_GRANT": self.grant}):
            run_local_tracker.handle_call(
                "commit_checkpoint", {"request": self.request}, self.store
            )
            self.store.commit_delivery.assert_called_once_with(self.request)
            names = [
                x["name"]
                for x in json.loads(
                    run_local_tracker.process_message(
                        json.dumps({"id": 1, "method": "tools/list"}), self.store
                    )
                )["result"]["tools"]
            ]
            self.assertIn("checkpoint_scope", names)
            self.assertIn("commit_checkpoint", names)

    def test_missing_malformed_and_altered_grants_are_denied(self):
        for grant in (
            None,
            "bad",
            "{}",
            json.dumps({"destination": "file:///other", "request": self.request}),
            json.dumps(
                {
                    "destination": "file:///board",
                    "request": {**self.request, "ref": "STORY-2"},
                }
            ),
        ):
            with self.subTest(grant=grant), patch.dict(os.environ, {}, clear=True):
                if grant is not None:
                    os.environ["CWP_LOCAL_DELIVERY_GRANT"] = grant
                with self.assertRaises(IntegrationError):
                    run_local_tracker.handle_call(
                        "commit_checkpoint", {"request": self.request}, self.store
                    )
                names = [
                    x["name"]
                    for x in json.loads(
                        run_local_tracker.process_message(
                            json.dumps({"id": 1, "method": "tools/list"}), self.store
                        )
                    )["result"]["tools"]
                ]
                if grant in (None, "bad", "{}"):
                    self.assertNotIn("commit_checkpoint", names)
        self.store.commit_delivery.assert_not_called()

    def test_local_fallback_is_restricted_to_done_and_legacy_scope(self):
        adapter = object.__new__(LocalTrackerAdapter)
        adapter.bindings = {}
        adapter.client = Mock()
        adapter.client.call.return_value = self.store.checkpoint_scope.return_value
        self.assertEqual(story_ready._scope(adapter)["scope"], "scope")
        adapter.client.call.assert_called_once_with("checkpoint_scope", {})
        config = SimpleNamespace(
            tracker={"adapter": "local_tracker", "connection": {"command": "local"}}
        )
        with patch.object(story_ready, "client_from_connection") as factory:
            story_ready._write(
                config, self.store.checkpoint_scope.return_value, self.request
            )
            args, kwargs = factory.call_args
            self.assertEqual(args[0]["tool"], "commit_checkpoint")
            self.assertEqual(
                json.loads(kwargs["environment"]["CWP_LOCAL_DELIVERY_GRANT"]),
                json.loads(self.grant),
            )
            with self.assertRaises(IntegrationError):
                story_ready._write(
                    config,
                    self.store.checkpoint_scope.return_value,
                    {**self.request, "to": "ready"},
                )

    def test_configured_digest_grant_keeps_large_request_out_of_environment(self):
        request = {"ref": "STORY-1", "to": "in_progress", "content": "é" * 100_000}
        connection = {
            "command": "local",
            "grantEnv": "TEST_GRANT",
            "tool": "commit_checkpoint",
            "grantMode": "requestDigest",
        }
        config = SimpleNamespace(tracker={"checkpointConnection": connection})
        with patch.object(story_ready, "client_from_connection") as factory:
            story_ready._write(
                config, self.store.checkpoint_scope.return_value, request
            )
            grant = factory.call_args.kwargs["environment"]["TEST_GRANT"]
            self.assertLess(len(grant.encode()), 256)
            self.assertEqual(
                json.loads(grant),
                {
                    "destination": "file:///board",
                    "requestDigest": story_ready.digest(request),
                },
            )
            factory.return_value.call.assert_called_once_with(
                "commit_checkpoint", {"request": request}
            )
