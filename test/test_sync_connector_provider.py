import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.mcp_client import (
    _decode_content,
    _integration_error_from_content,
)
from scripts.integrations.sync_connector import SyncConnector
from scripts.integrations.tracker_bindings import (
    read_tracker_attachment,
    read_tracker_item,
)


def record(item_id, title="Title", rev=2, relations=None, project="Example"):
    return {
        "id": item_id,
        "rev": rev,
        "fields": {
            "System.TeamProject": project,
            "System.Title": title,
            "System.WorkItemType": "Task",
            "System.State": "Active",
            "System.Description": "body",
        },
        "relations": relations or [],
    }


class Client:
    def __init__(self):
        self.calls = []
        self.item = record(
            12,
            relations=[
                {
                    "rel": "System.LinkTypes.Hierarchy-Forward",
                    "url": "https://example/workItems/13",
                }
            ],
        )
        self.revision = 2

    def call(self, tool, args):
        self.calls.append((tool, args))
        if tool == "wit_work_item":
            value = [record(13)] if args["action"] == "get_batch" else self.item
            return _decode_content([{"type": "text", "text": json.dumps(value)}], {})
        if tool == "wit_work_item_write":
            if args["updates"][0]["value"] != self.revision:
                raise IntegrationError("conflict", "revision changed")
            self.item = record(12, title=args["updates"][1]["value"], rev=3)
            self.revision = 3
            return {}
        return _decode_content(
            [
                {
                    "type": "resource",
                    "resource": {"blob": base64.b64encode(b"file").decode()},
                }
            ],
            {
                "content": [
                    {
                        "type": "resource",
                        "resource": {"blob": base64.b64encode(b"file").decode()},
                    }
                ]
            },
        )


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        config = {
            "schemaVersion": 1,
            "tracker": {
                "adapter": "local_tracker",
                "importSources": {
                    "team": {
                        "scope": "team",
                        "adapter": "azure_devops",
                        "project": "Example",
                        "connection": {"command": "unused"},
                        "bindings": {
                            "get_work_item": "wit_work_item",
                            "update_work_item": "wit_work_item_write",
                            "get_attachment": "wit_work_item_attachment",
                        },
                        "sync": {
                            "write_mode": "azure-json-patch",
                            "fields": ["title", "unsupported"],
                        },
                    }
                },
            },
            "scm": {"adapter": "none"},
            "branchTemplate": "{key}",
        }
        folder = self.project / ".codex-workflows"
        folder.mkdir()
        (folder / "integrations.json").write_text(json.dumps(config))
        self.client = Client()
        self.patcher = patch(
            "scripts.integrations.adapters.client_from_connection",
            return_value=self.client,
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.connector = SyncConnector.load(self.project, "team")

    def test_scoped_read_children_attachment_and_guarded_write(self):
        remote = self.connector.read("12")
        self.assertEqual("Title", remote.projection.title)
        self.assertEqual("in_progress", remote.projection.state)
        self.assertEqual(["13"], [x.id for x in self.connector.children(remote.item)])
        self.assertEqual(
            b"file",
            read_tracker_attachment(
                self.connector.adapter,
                "https://example/attachments/12345678-1234-1234-1234-123456789abc",
            ),
        )
        self.assertEqual(frozenset({"title"}), self.connector.writable(remote))
        after = self.connector.write("12", remote, {"title": "Updated"})
        self.assertEqual("Updated", after.projection.title)
        with self.assertRaises(IntegrationError) as conflict:
            self.connector.write("12", remote, {"title": "Stale"})
        self.assertEqual("conflict", conflict.exception.code)
        self.assertEqual(
            {"op": "test", "path": "/rev", "value": 2},
            self.client.calls[-1][1]["updates"][0],
        )

    def test_scope_id_and_capability_fail_closed(self):
        for ref in ("012", "0", "other"):
            with self.assertRaises(IntegrationError):
                self.connector.read(ref)
        self.assertEqual([], self.client.calls)
        self.client.item = record(12, project="Other")
        with self.assertRaises(IntegrationError):
            self.connector.read("12")
        with self.assertRaises(IntegrationError):
            SyncConnector.load(self.project, "other")
        self.client.item = record(12, rev="2")
        self.assertEqual(
            frozenset(), self.connector.writable(self.connector.read("12"))
        )

    def test_linear_is_read_only_even_when_configured_to_write(self):
        config = {
            "adapter": "linear",
            "scope": "linear",
            "connection": {"command": "unused"},
            "bindings": {
                "get_work_item": "linear_read",
                "update_work_item": "wit_work_item_write",
            },
            "sync": {"write_mode": "azure-json-patch", "fields": ["title"]},
        }
        connector = SyncConnector(config, "linear")
        with patch.object(
            self.client,
            "call",
            return_value={
                "id": "L-1",
                "title": "Linear",
                "kind": "task",
                "state": "active",
                "revision": 4,
            },
        ):
            remote = connector.read("L-1")
        self.assertEqual("Linear", remote.projection.title)
        self.assertEqual(frozenset(), connector.writable(remote))
        with self.assertRaises(IntegrationError):
            connector.write("L-1", remote, {"title": "No"})

    def test_azure_requires_native_scoped_binding(self):
        self.connector.adapter.bindings["get_work_item"] = "other_tool"
        with self.assertRaises(IntegrationError) as result:
            self.connector.read("12")
        self.assertEqual("unsupported_capability", result.exception.code)
        self.assertEqual([], self.client.calls)

    def test_native_timeout_and_http_failures_have_retryable_codes(self):
        cases = {
            "Request timeout: waited too long": ("provider_unavailable", True),
            "Failed request: (503) unavailable": ("provider_unavailable", True),
            "HTTP 408": ("provider_unavailable", True),
            "HTTP 429": ("provider_unavailable", True),
            "HTTP 401": ("unauthorized", False),
            "HTTP 403": ("forbidden", False),
            "HTTP 404": ("not_found", False),
            "possibly HTTP 503": ("provider_error", False),
        }
        for reason, expected in cases.items():
            with self.subTest(reason=reason):
                err = IntegrationError(
                    "provider_error", "Error retrieving work item: " + reason
                )
                with (
                    patch.object(self.client, "call", side_effect=err),
                    self.assertRaises(IntegrationError) as result,
                ):
                    self.connector.read("12")
                self.assertEqual(
                    expected, (result.exception.code, result.exception.retryable)
                )

    def test_linear_selection_and_parent_identity_use_canonical_or_identifier(self):
        config = {
            "adapter": "linear",
            "scope": "linear",
            "connection": {"command": "unused"},
            "bindings": {"get_work_item": "linear_read"},
        }
        connector = SyncConnector(config, "linear")
        item = {"id": "uuid-1", "identifier": "L-1", "title": "First", "kind": "task"}
        with patch.object(self.client, "call", return_value=item):
            self.assertEqual("uuid-1", read_tracker_item(connector.adapter, "L-1").id)
            self.assertEqual("uuid-1", connector.read("uuid-1").item.id)
            with self.assertRaises(IntegrationError) as unavailable:
                connector.children(read_tracker_item(connector.adapter, "L-1"))
            self.assertEqual("unsupported_capability", unavailable.exception.code)
            with self.assertRaises(IntegrationError):
                read_tracker_item(connector.adapter, "L-2")
            with self.assertRaises(IntegrationError):
                connector.read("L-1")

    def test_missing_and_unknown_status_do_not_become_backlog(self):
        for status in (None, "mystery"):
            with self.subTest(status=status):
                self.client.item = record(12)
                if status is None:
                    del self.client.item["fields"]["System.State"]
                else:
                    self.client.item["fields"]["System.State"] = status
                self.assertIsNone(self.connector.read("12").projection.state)
        connector = SyncConnector(
            {
                "adapter": "linear",
                "connection": {"command": "unused"},
                "bindings": {"get_work_item": "linear_read"},
            },
            "linear",
        )
        with patch.object(
            self.client,
            "call",
            return_value={"id": "L-1", "title": "Linear", "kind": "task"},
        ):
            self.assertIsNone(connector.read("L-1").projection.state)

    def test_optional_recycle_bin_confirmation_requires_matching_evidence(self):
        self.connector.adapter.bindings["get_deleted_work_item"] = "recycle_read"
        not_found = IntegrationError(
            "provider_error", "Error retrieving work item: HTTP 404"
        )
        valid = {
            "id": "12",
            "DeletedDate": "2015-01-07T18:13:01.807Z",
            "resource": {"id": 12, "fields": {"System.TeamProject": "Example"}},
        }
        cases = (
            (valid, "confirmed_deleted"),
            ({**valid, "id": "13"}, "not_found"),
            ({**valid, "DeletedDate": ""}, "not_found"),
            (
                {
                    **valid,
                    "resource": {"id": 12, "fields": {"System.TeamProject": "Other"}},
                },
                "not_found",
            ),
            (IntegrationError("forbidden", "No access"), "not_found"),
            (None, "not_found"),
        )
        for evidence, expected in cases:
            with self.subTest(evidence=evidence):
                with (
                    patch.object(
                        self.client, "call", side_effect=[not_found, evidence]
                    ) as call,
                    self.assertRaises(IntegrationError) as result,
                ):
                    self.connector.read("12")
                self.assertEqual(expected, result.exception.code)
                self.assertEqual(
                    ("recycle_read", {"id": 12, "project": "Example"}),
                    call.call_args_list[1].args,
                )
        with (
            patch.object(
                self.client,
                "call",
                side_effect=IntegrationError("forbidden", "No access"),
            ) as call,
            self.assertRaises(IntegrationError),
        ):
            self.connector.read("12")
        self.assertEqual(1, call.call_count)

    def test_error_envelope_preserves_ambiguous_not_found(self):
        err = _integration_error_from_content(
            [{"type": "text", "text": "Error retrieving work item: HTTP 404"}]
        )
        with (
            patch.object(self.connector.adapter.client, "call", side_effect=err),
            self.assertRaises(IntegrationError) as result,
        ):
            self.connector.read("12")
        self.assertEqual("not_found", result.exception.code)
        self.assertIn("access", str(result.exception))


if __name__ == "__main__":
    unittest.main()
