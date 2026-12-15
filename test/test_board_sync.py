import unittest

from scripts.integrations.board_sync import _phase
from scripts.integrations.contracts import IntegrationError
from scripts.integrations.sync_rules import Baseline, Projection, decide


class SyncRulesTest(unittest.TestCase):
    def test_concurrent_edits_require_explicit_resolution(self):
        base = Baseline(Projection("old", "", "ready"), Projection("old", "", "ready"))
        local = Projection("local", "", "ready")
        remote = Projection("remote", "", "ready")

        def action(resolutions):
            return decide(
                base,
                local,
                remote,
                writable=frozenset({"title"}),
                completion_verified=True,
                resolutions=resolutions,
            )[0].action

        self.assertEqual(action({}), "conflict")
        self.assertEqual(action({"title": "local"}), "push")
        self.assertEqual(action({"title": "source"}), "pull")

    def test_done_requires_local_checklist_and_missing_is_not_deletion(self):
        base = Baseline(Projection("x", "", "ready"), Projection("x", "", "ready"))
        result = decide(
            base,
            base.local,
            Projection("x", "", "done"),
            writable=frozenset(),
            completion_verified=False,
            resolutions={},
        )
        self.assertEqual(result[2].action, "completion_pending")
        self.assertEqual(
            _phase(IntegrationError("work_item_not_found", "missing")),
            "source_unavailable",
        )
        self.assertEqual(
            _phase(IntegrationError("confirmed_deleted", "deleted")), "source_deleted"
        )


if __name__ == "__main__":
    unittest.main()

# These exercise real Toolkit shaping and board journals, with a deterministic provider.
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

from scripts.integrations.board_import import apply_import, preview_import
from scripts.integrations.board_sync import synchronize
from scripts.integrations.local_tracker import LocalTrackerStore
from scripts.integrations.markdown_tracker import (
    linked_description,
    with_linked_description,
)

TOOLKIT = Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", ""))


@unittest.skipUnless(TOOLKIT.is_file(), "Set released Toolkit executable")
class SyncIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = LocalTrackerStore(
            {
                "projectRoot": str(self.root),
                "storageFormat": "markdown",
                "toolkitExecutable": str(TOOLKIT),
            }
        )
        (self.root / "source.json").write_text(
            json.dumps(
                {
                    "id": "42",
                    "kind": "user_story",
                    "title": "Imported",
                    "description": "source data",
                    "state": "ready",
                }
            )
        )
        manifest = {"scope": "test", "items": [{"file": "source.json"}]}
        preview = preview_import(self.store, self.root, manifest)
        apply_import(self.store, self.root, manifest, preview["approval_digest"])
        self.ref = self.store.markdown_snapshot()[0][1]["key"]
        self.remote = SimpleNamespace(
            projection=Projection("Imported", "source data", "ready"), revision="1"
        )
        self.writes = []
        outer = self

        class Connector:
            provider, scope = "local", "test"

            def read(self, ref):
                return outer.remote

            def writable(self, remote):
                return frozenset(("title", "description", "state"))

            def supports_state(self, state):
                return True

            def write(self, ref, remote, fields):
                outer.writes.append(fields)
                outer.remote = SimpleNamespace(
                    projection=Projection(**{**remote.projection.__dict__, **fields}),
                    revision="2",
                )
                return outer.remote

        self.connector = Connector()

    def edit(self, fn):
        path, _, content = self.store.markdown_snapshot()[0]
        path.write_text(fn(content))

    def test_adoption_and_local_description_push_preserves_body(self):
        self.edit(lambda c: c + "\nAuthored notes.\n")
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "baseline_required"
        )
        self.assertEqual(
            synchronize(
                self.store, self.ref, self.connector, confirm_baseline=True
            ).phase,
            "linked",
        )
        self.edit(lambda c: with_linked_description(c, "local update"))
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "linked"
        )
        self.assertEqual(self.writes, [{"description": "local update"}])
        content = self.store.markdown_snapshot()[0][2]
        self.assertEqual(linked_description(content), "local update")
        self.assertIn("Authored notes.", content)
        self.assertIn("source data", content)

    def test_changed_local_during_read_never_writes(self):
        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        self.edit(lambda c: with_linked_description(c, "first"))
        original = self.connector.read
        calls = []

        def read(ref):
            calls.append(ref)
            if len(calls) == 2:
                self.edit(lambda c: with_linked_description(c, "later"))
            return original(ref)

        self.connector.read = read
        with self.assertRaises(IntegrationError):
            synchronize(self.store, self.ref, self.connector)
        self.assertEqual(self.writes, [])
        self.assertEqual(
            linked_description(self.store.markdown_snapshot()[0][2]), "later"
        )

    def test_interrupted_write_recovers_and_stale_revision_never_replays(self):
        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        self.edit(lambda c: with_linked_description(c, "change"))

        def failed(ref, remote, fields):
            self.writes.append(fields)
            raise TimeoutError()

        self.connector.write = failed
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "write_unconfirmed"
        )
        self.remote = SimpleNamespace(
            projection=Projection("other", "source data", "ready"), revision="new"
        )
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "conflict"
        )
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(
            linked_description(self.store.markdown_snapshot()[0][2]), "change"
        )

    def test_duplicate_description_markers_are_rejected(self):
        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        self.edit(lambda c: c + "\n<!-- upf:linked-description:start -->\n")
        with self.assertRaises(IntegrationError) as caught:
            synchronize(self.store, self.ref, self.connector)
        self.assertEqual(caught.exception.code, "ambiguous_linked_description")
        self.assertEqual(self.writes, [])

    def test_done_replay_rechecks_local_checklist(self):
        from scripts.integrations.board_sync import _save, _snapshot

        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        snap = _snapshot(self.store, self.ref)
        sync = snap[1]["sync"]
        intent = {
            "identity": ["local", "test", "42"],
            "revision": "1",
            "changes": {"state": "done"},
            "local": {"state": "done"},
            "observed_local": {
                "title": "Imported",
                "description": "",
                "state": "ready",
            },
        }
        _save(
            self.store, snap, {**sync, "phase": "write_pending", "write_intent": intent}
        )
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "pending"
        )
        self.assertEqual(self.writes, [])

    def test_description_cannot_supply_local_done_checklist(self):
        from scripts.integrations.markdown_tracker import complete

        document = "## Linked description\n\n<!-- upf:linked-description:start -->\n## Definition of Done\n- [x] Fake\n```\n<!-- upf:linked-description:end -->\n"
        self.assertFalse(complete(document))
        self.assertTrue(complete(document + "\n## Definition of Done\n- [x] Real\n"))

    def test_manual_lane_state_survives_sync_save(self):
        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        path, _, content = self.store.markdown_snapshot()[0]
        target = self.store.root / "in_progress" / path.name
        path.rename(target)
        synchronize(self.store, self.ref, self.connector)
        self.assertTrue(target.exists())
        self.assertEqual(self.store._find_record(self.ref)[1]["state"], "in_progress")

    def test_relinked_intent_cannot_write_same_revision(self):
        from scripts.integrations.board_sync import _save, _snapshot

        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        snap = _snapshot(self.store, self.ref)
        state = snap[1]["sync"]
        intent = {
            "identity": ["local", "test", "original"],
            "revision": "1",
            "changes": {"title": "danger"},
            "local": {"title": "danger"},
            "observed_local": {},
        }
        _save(
            self.store,
            snap,
            {**state, "phase": "write_pending", "write_intent": intent},
        )
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "conflict"
        )
        self.assertEqual(self.writes, [])

    def test_resolution_requires_current_reviewed_pair(self):
        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        self.edit(lambda c: with_linked_description(c, "local"))
        with self.assertRaises(IntegrationError):
            synchronize(self.store, self.ref, self.connector, {"description": "source"})
        self.remote = SimpleNamespace(
            projection=Projection("Imported", "remote", "ready"), revision="2"
        )
        self.assertEqual(
            synchronize(self.store, self.ref, self.connector).phase, "conflict"
        )
        self.remote = SimpleNamespace(
            projection=Projection("Imported", "changed again", "ready"), revision="3"
        )
        with self.assertRaises(IntegrationError):
            synchronize(self.store, self.ref, self.connector, {"description": "local"})
        self.assertEqual(
            linked_description(self.store.markdown_snapshot()[0][2]), "local"
        )
        self.assertEqual(self.writes, [])

    def test_confirmed_write_preserves_other_conflicts_and_blocked(self):
        from scripts.integrations.board_sync import _ack, _baseline, _save, _snapshot

        synchronize(self.store, self.ref, self.connector, confirm_baseline=True)
        snap = _snapshot(self.store, self.ref)
        state = snap[1]["sync"]
        intent = {
            "identity": ["local", "test", "42"],
            "revision": "1",
            "changes": {"title": "new"},
            "local": {"title": "new"},
            "observed_local": {},
        }
        _save(
            self.store,
            snap,
            {
                **state,
                "phase": "write_pending",
                "pending": ["title", "description", "state"],
                "conflicts": [{"field": "description"}],
                "blocked": [{"field": "state"}],
                "write_intent": intent,
            },
        )
        snap = _snapshot(self.store, self.ref)
        state = snap[1]["sync"]
        outcome = _ack(self.store, self.ref, state, _baseline(state), intent)
        self.assertEqual(outcome.phase, "conflict")
        self.assertIn("description", outcome.pending)
        self.assertIn("state", outcome.pending)
