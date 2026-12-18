import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LocalTrackerStore


def bind(root, project, scope, artifacts=None):
    raw = json.dumps({"version": 1, "artifacts": artifacts or {}}).encode()
    (root / ".layout-artifact-identities.json").write_bytes(raw)
    return {
        "version": 1,
        "project": str(project),
        "root": str(root),
        "legacyScope": scope,
        "artifactIndexSha256": hashlib.sha256(raw).hexdigest(),
    }


LANES = {
    "backlog": "Backlog",
    "ready": "Ready",
    "in_progress": "Active",
    "done": "Done",
    "canceled": "Canceled",
}


class LayoutContinuityTests(unittest.TestCase):
    def test_explicit_binding_preserves_scope_only_for_exact_root_and_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            old = LocalTrackerStore({"projectRoot": temp, "root": "Tickets"})
            expected = old.checkpoint_scope()
            new = LocalTrackerStore(
                {
                    "projectRoot": temp,
                    "root": "Tickets",
                    "lanes": LANES,
                    "artifactsLane": "Artifacts",
                }
            )
            self.assertNotEqual(new.checkpoint_scope()["scope"], expected["scope"])
            binding = bind(old.root, Path(temp).resolve(), expected["scope"])
            (old.root / ".layout-continuity.json").write_text(json.dumps(binding))
            self.assertEqual(new.checkpoint_scope(), expected)
            binding["root"] = str(Path(temp) / "other")
            (old.root / ".layout-continuity.json").write_text(json.dumps(binding))
            with self.assertRaises(IntegrationError):
                new.checkpoint_scope()

    def test_marker_cannot_alias_other_layout_or_project(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = LocalTrackerStore({"projectRoot": temp, "root": "Tickets"})
            scope = original.checkpoint_scope()["scope"]
            marker = original.root / ".layout-continuity.json"
            marker.write_text(json.dumps(bind(original.root, root, scope)))
            other = LocalTrackerStore(
                {
                    "projectRoot": temp,
                    "root": "Tickets",
                    "lanes": {**LANES, "done": "Complete"},
                    "artifactsLane": "Artifacts",
                }
            )
            self.assertNotEqual(other.checkpoint_scope()["scope"], scope)
            marker.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "project": str(root),
                        "root": str(original.root),
                        "legacyScope": "0" * 64,
                    }
                )
            )
            target = LocalTrackerStore(
                {
                    "projectRoot": temp,
                    "root": "Tickets",
                    "lanes": LANES,
                    "artifactsLane": "Artifacts",
                }
            )
            with self.assertRaises(IntegrationError):
                target.checkpoint_scope()

    def test_missing_bound_index_blocks_artifact_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            old = LocalTrackerStore({"projectRoot": temp})
            story = old.create_work_item("user_story", "Story", "")
            scope = old.checkpoint_scope()["scope"]
            target = LocalTrackerStore(
                {"projectRoot": temp, "lanes": LANES, "artifactsLane": "Artifacts"}
            )
            shutil.copytree(
                old.root / "backlog", old.root / "Backlog", dirs_exist_ok=True
            )
            binding = bind(old.root, temp, scope)
            (old.root / ".layout-continuity.json").write_text(json.dumps(binding))
            (old.root / ".layout-artifact-identities.json").rename(
                old.root / "saved-index"
            )
            with self.assertRaises(IntegrationError):
                target.list_artifacts(story.id)

    def test_malformed_binding_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            target = LocalTrackerStore(
                {"projectRoot": temp, "lanes": LANES, "artifactsLane": "Artifacts"}
            )
            (target.root / ".layout-continuity.json").write_text("{")
            with self.assertRaises(IntegrationError):
                target.checkpoint_scope()


import shutil
from unittest.mock import patch

from scripts.integrations import story_delivery as delivery
from scripts.integrations.local_tracker import LocalTrackerAdapter
from test.test_delivery_recovery import DeliveryRecovery


class ReceiptContinuityTests(unittest.TestCase):
    setUp = DeliveryRecovery.setUp
    publish = DeliveryRecovery.publish
    preview = DeliveryRecovery.preview

    def test_receipt_remains_verifiable_after_layout_migration(self):
        with patch.object(
            delivery,
            "_scoped_github_landing",
            return_value={**self.data, "ticketBranch": "story/proof"},
        ):
            approved = self.preview()["approvalDigest"]
            delivery.commit_delivery_input(
                self.adapter, self.config, self.data, approved
            )
        before = delivery.verify_delivery_receipt(self.adapter, self.config, self.ref)
        root = self.store.root
        for source, target in {**LANES, "artifacts": "Artifacts"}.items():
            if (root / source).is_dir():
                shutil.copytree(root / source, root / target, dirs_exist_ok=True)
        inventory = {
            path.relative_to(root).as_posix(): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in (root / "artifacts").rglob("*.md")
        }
        self.assertGreater(len(inventory), 0)
        binding = bind(
            root,
            self.config.project_root,
            self.store.checkpoint_scope()["scope"],
            inventory,
        )
        (root / ".layout-continuity.json").write_text(json.dumps(binding))
        tracker = {
            **self.config.tracker,
            "connection": {
                **self.config.tracker["connection"],
                "args": [
                    *self.config.tracker["connection"]["args"],
                    "--lanes",
                    json.dumps(LANES),
                    "--artifacts-lane",
                    "Artifacts",
                ],
            },
        }
        self.config.tracker = tracker
        adapter = LocalTrackerAdapter(tracker)
        after = delivery.verify_delivery_receipt(adapter, self.config, self.ref)
        self.assertEqual(after, before)


class ArtifactIdentityTests(unittest.TestCase):
    def test_filename_collision_does_not_modify_indexed_artifact(self):
        with tempfile.TemporaryDirectory() as temp:
            old = LocalTrackerStore({"projectRoot": temp})
            story = old.create_work_item("user_story", "Story", "")
            artifact = old.publish_artifact(
                story.id, "requirements", "Old Title", "original", "1"
            )
            original = (old.root / artifact.id).read_bytes()
            scope = old.checkpoint_scope()["scope"]
            for source, target in {**LANES, "artifacts": "Artifacts"}.items():
                if (old.root / source).is_dir():
                    shutil.copytree(
                        old.root / source, old.root / target, dirs_exist_ok=True
                    )
            marker = bind(
                old.root,
                temp,
                scope,
                {artifact.id: hashlib.sha256(original).hexdigest()},
            )
            (old.root / ".layout-continuity.json").write_text(json.dumps(marker))
            target = LocalTrackerStore(
                {"projectRoot": temp, "lanes": LANES, "artifactsLane": "Artifacts"}
            )
            before = target.list_artifacts(story.id)
            with self.assertRaises(IntegrationError):
                target.publish_artifact(
                    story.id, "requirements", "Old-Title", "replacement", "1"
                )
            self.assertEqual((old.root / before[0].url).read_bytes(), original)
            self.assertEqual(target.list_artifacts(story.id), before)

    def test_unrelated_layout_ignores_continuity_sidecars(self):
        with tempfile.TemporaryDirectory() as temp:
            old = LocalTrackerStore({"projectRoot": temp})
            story = old.create_work_item("user_story", "Story", "")
            (old.root / ".layout-continuity.json").write_text("invalid")
            (old.root / ".layout-artifact-identities.json").write_text("invalid")
            self.assertEqual(old.list_artifacts(story.id), [])

    def test_symlinked_artifacts_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            old = LocalTrackerStore({"projectRoot": temp})
            story = old.create_work_item("user_story", "Story", "")
            artifact = old.publish_artifact(
                story.id, "requirements", "Old", "content", "1"
            )
            scope = old.checkpoint_scope()["scope"]
            data = (old.root / artifact.id).read_bytes()
            shutil.copytree(old.root / "backlog", old.root / "Backlog")
            (old.root / "Artifacts").symlink_to(
                old.root / "artifacts", target_is_directory=True
            )
            marker = bind(
                old.root, temp, scope, {artifact.id: hashlib.sha256(data).hexdigest()}
            )
            (old.root / ".layout-continuity.json").write_text(json.dumps(marker))
            target = LocalTrackerStore(
                {"projectRoot": temp, "lanes": LANES, "artifactsLane": "Artifacts"}
            )
            with self.assertRaises(IntegrationError):
                target.list_artifacts(story.id)

    def test_only_inventoried_unchanged_artifact_retains_legacy_id(self):
        import hashlib

        with tempfile.TemporaryDirectory() as temp:
            old = LocalTrackerStore({"projectRoot": temp})
            story = old.create_work_item("user_story", "Story", "")
            artifact = old.publish_artifact(
                story.id, "requirements", "Original", "content", "1"
            )
            old_scope = old.checkpoint_scope()["scope"]
            for source, target in {**LANES, "artifacts": "Artifacts"}.items():
                if (old.root / source).is_dir():
                    shutil.copytree(
                        old.root / source, old.root / target, dirs_exist_ok=True
                    )
            source = old.root / artifact.id
            binding = bind(
                old.root,
                temp,
                old_scope,
                {artifact.id: hashlib.sha256(source.read_bytes()).hexdigest()},
            )
            (old.root / ".layout-continuity.json").write_text(json.dumps(binding))
            new = LocalTrackerStore(
                {"projectRoot": temp, "lanes": LANES, "artifactsLane": "Artifacts"}
            )
            found = new.list_artifacts(story.id)[0]
            self.assertEqual(found.id, artifact.id)
            self.assertTrue(found.url.startswith("Artifacts/"))
            fresh = new.publish_artifact(story.id, "requirements", "New", "new", "1")
            self.assertTrue(fresh.id.startswith("Artifacts/"))
            (old.root / found.url).write_text("changed")
            with self.assertRaises(IntegrationError):
                new.list_artifacts(story.id)
