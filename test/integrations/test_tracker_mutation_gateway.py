import unittest

from scripts.integrations import gateway


class GatewayMutationContractTests(unittest.TestCase):
    def test_gateway_exposes_update_and_keyed_create(self):
        tools = {item["name"]: item["inputSchema"] for item in gateway.TOOLS}
        self.assertIn("requestKey", tools["tracker_create_work_item"]["properties"])
        self.assertIn("tracker_update_work_item", tools)
        self.assertIn("tracker_find_create_request", tools)


from unittest.mock import patch

from scripts.integrations.adapters import (
    AzureDevOpsTrackerAdapter,
    LinearTrackerAdapter,
)
from scripts.integrations.contracts import IntegrationError


class Client:
    def __init__(self):
        self.calls = []
        self.rows = {
            "S-1": {
                "id": "S-1",
                "title": "Story",
                "teamId": "team-1",
                "projectId": "project-1",
                "labels": ["Story"],
            },
            "P-1": {
                "id": "P-1",
                "title": "Parent",
                "teamId": "team-1",
                "projectId": "project-1",
                "labels": ["Story"],
            },
            "X-1": {
                "id": "X-1",
                "title": "Outside",
                "teamId": "other",
                "projectId": "project-1",
                "labels": ["Story"],
            },
        }

    def call(self, tool, args):
        self.calls.append((tool, args))
        if tool == "get_issue":
            return self.rows[args["id"]]
        if tool == "save_issue":
            return self.rows["S-1"]
        if tool == "list_issues":
            return {"items": [self.rows["S-1"]]}
        raise AssertionError(tool)


class NativeLinearTests(unittest.TestCase):
    def setUp(self):
        self.adapter = LinearTrackerAdapter(
            {
                "adapter": "linear",
                "team": "team-1",
                "project": "project-1",
                "connection": {"command": "true"},
                "bindings": {
                    "get_work_item": "get_issue",
                    "create_work_item": "save_issue",
                    "update_work_item": "save_issue",
                    "search_work_items": "list_issues",
                },
            }
        )
        self.adapter.client = Client()

    def test_scoped_create_and_update_use_native_payload(self):
        self.adapter.create_work_item("user_story", "New", "Body", "P-1")
        self.assertEqual(
            self.adapter.client.calls[-1],
            (
                "save_issue",
                {
                    "team": "team-1",
                    "project": "project-1",
                    "title": "New",
                    "description": "Body",
                    "labels": ["Story"],
                    "parentId": "P-1",
                },
            ),
        )
        self.adapter.update_work_item("S-1", {"title": "Changed", "parent": ""})
        self.assertEqual(
            self.adapter.client.calls[-1],
            ("save_issue", {"id": "S-1", "title": "Changed", "parentId": None}),
        )

    def test_scope_mismatch_rejects_before_write(self):
        with self.assertRaises(IntegrationError):
            self.adapter.update_work_item("X-1", {"title": "Changed"})
        self.assertFalse(
            any(tool == "save_issue" for tool, _ in self.adapter.client.calls)
        )

    def test_azure_generic_update_cannot_bypass_guard(self):
        adapter = AzureDevOpsTrackerAdapter(
            {
                "adapter": "azure_devops",
                "connection": {"command": "true"},
                "bindings": {"update_work_item": "wit_work_item_write"},
            }
        )
        adapter.client = Client()
        with self.assertRaises(IntegrationError):
            adapter.update_work_item("1", {"title": "Changed"})
        self.assertEqual(adapter.client.calls, [])


class GatewayBehaviorTests(unittest.TestCase):
    def test_keyed_create_and_update_forward_exactly(self):
        from types import SimpleNamespace

        class Tracker:
            config = {"adapter": "local_tracker"}

            def create_work_item(self, *args, **kwargs):
                return {"args": args, "kwargs": kwargs}

            def update_work_item(self, ref, changes):
                return {"ref": ref, "changes": changes}

            def find_create_request(self, key):
                return {"requestKey": key}

        config = SimpleNamespace(tracking_enabled=True, tracker={})
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "tracker_adapter", return_value=Tracker()),
        ):
            key = "a" * 64
            created = gateway.handle_call(
                "tracker_create_work_item",
                {"kind": "user_story", "title": "A", "requestKey": key},
            )
            self.assertEqual(created["kwargs"], {"request_key": key})
            self.assertEqual(
                gateway.handle_call(
                    "tracker_update_work_item",
                    {"ref": "S-1", "changes": {"parent": ""}},
                ),
                {"ref": "S-1", "changes": {"parent": ""}},
            )
            self.assertEqual(
                gateway.handle_call("tracker_find_create_request", {"requestKey": key}),
                {"requestKey": key},
            )
            with self.assertRaises(IntegrationError):
                gateway.handle_call(
                    "tracker_update_work_item",
                    {"ref": "S-1", "changes": {"state": "done"}},
                )
            with self.assertRaises(IntegrationError):
                gateway.handle_call(
                    "tracker_find_create_request", {"requestKey": "bad"}
                )


class DiscoveryOptionalTests(unittest.TestCase):
    def test_optional_capabilities_are_discovered_without_becoming_required(self):
        from scripts.integrations.discovery import discover_provider_capabilities

        base = [
            "get_work_item",
            "search_work_items",
            "create_work_item",
            "list_children",
            "transition_work_item",
            "publish_artifact",
            "list_artifacts",
            "link_development_artifact",
        ]
        result = discover_provider_capabilities(
            kind="tracker",
            adapter="local_tracker",
            connection={"command": "true"},
            discovered_tools=base
            + ["update_work_item", "find_create_request", "checkpoint_scope"],
        )
        self.assertEqual(result.missing_capabilities, ())
        for name in ("update_work_item", "find_create_request", "checkpoint_scope"):
            self.assertEqual(result.resolved_bindings[name], name)


class LinearEnvelopeTests(NativeLinearTests):
    def test_real_shaped_issue_page_and_kind(self):
        row = {
            "id": "S-1",
            "identifier": "ENG-1",
            "title": "Story",
            "teamId": "team-1",
            "projectId": "project-1",
            "labels": [{"name": "Story"}],
            "status": "Todo",
        }
        self.adapter.client.call = lambda tool, args: {
            "issues": [row],
            "hasNextPage": True,
            "cursor": "next",
        }
        page = self.adapter.search_work_items("Story")
        self.assertEqual(page["items"][0]["kind"].value, "user_story")
        self.assertEqual(page["nextCursor"], "next")

    def test_unscoped_native_writes_fail(self):
        self.adapter.config.pop("team")
        with self.assertRaises(IntegrationError):
            self.adapter.update_work_item("S-1", {"title": "X"})
        with self.assertRaises(IntegrationError):
            self.adapter.create_work_item("task", "X", "")
        self.assertFalse(
            any(tool == "save_issue" for tool, _ in self.adapter.client.calls)
        )
