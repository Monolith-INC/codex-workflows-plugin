import unittest
from pathlib import Path


class DoneActionInstructionsTests(unittest.TestCase):
    def test_start_describes_guarded_correction_and_recurrence(self):
        text = (
            Path(__file__).resolve().parents[1] / "skills/start-ticket/SKILL.md"
        ).read_text()
        for required in (
            "tracker_preview_done_action",
            "tracker_commit_done_action",
            "originalId",
            "operationId",
            "reason",
            "title",
            "description",
            "snapshot",
            "approvalDigest",
            "in_progress",
            "completion evidence",
            "linked Backlog",
            "retry the exact same snapshot and digest",
            "JSON local tracker",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text.replace("\n", " "))


if __name__ == "__main__":
    unittest.main()
