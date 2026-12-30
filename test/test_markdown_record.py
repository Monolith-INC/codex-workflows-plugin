"""Native YAML codec must not reinterpret or invent tracker identity."""

import unittest

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.markdown_record import decode_header, encode_header, filename


class MarkdownRecordTest(unittest.TestCase):
    def record(self):
        return {
            "id": "TASK-10000",
            "key": "TASK-10000",
            "kind": "task",
            "title": "Prépare data models",
            "state": "backlog",
            "description": "Exact text\n---\nnext\n",
            "parentId": "STORY-0001",
            "createdAt": "2026-12-26T00:00:00Z",
            "updatedAt": "2026-12-26T00:00:00Z",
            "links": [],
            "boardPath": "Backlog/task-10000-prepare-data-models.md",
            "creation": {"key": "a" * 64, "digest": "b" * 64},
        }

    def test_ordinary_yaml_fields_preserve_exact_payload_and_native_identity(self):
        source = self.record()
        header = encode_header(source)
        self.assertNotIn("tracker_record:", header)
        self.assertIn("work_item_type: Task", header)
        self.assertEqual(decode_header(header), source)
        self.assertEqual(filename(source), "task-10000-prepare-data-models.md")

    def test_invalid_and_ambiguous_metadata_is_rejected(self):
        header = encode_header(self.record())
        for invalid in (
            header + "id: '0001'\n",
            header + "unknown: surprise\n",
            header + "tracker_record: {}\n",
            header.replace(
                "title: Prépare data models",
                "title: !!python/object/apply:os.system ['no']",
            ),
            header.replace("links: []", "links: &items []\nsource: *items"),
            header.replace("status: backlog", "status: []"),
        ):
            with (
                self.subTest(invalid=invalid[-60:]),
                self.assertRaises(IntegrationError),
            ):
                decode_header(invalid)

    def test_retains_legacy_metadata_for_explicit_reconciliation(self):
        self.assertEqual(
            decode_header('tracker_record: {"id": "STORY-0012"}\n'),
            {"id": "STORY-0012"},
        )
