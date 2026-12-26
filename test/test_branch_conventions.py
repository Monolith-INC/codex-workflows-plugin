import unittest

from scripts.integrations.branch_convention import (
    branch_key,
    title_matches,
    valid_title_template,
)
from scripts.ticket_flow_associations import Association, Identity, encode, registry


class BranchConventionTests(unittest.TestCase):
    def test_supported_templates_extract_the_same_key(self):
        for template, name in (
            ("{category}/{key}-{slug}", "feature/WORK-1-example"),
            ("{key}-{slug}", "WORK-1-example"),
            ("{user}/{category}/{key}-{slug}", "alice/feature/WORK-1-example"),
        ):
            with self.subTest(template=template):
                self.assertEqual(branch_key(template, name), "WORK-1")

    def test_local_uuid_key_keeps_every_segment(self):
        for key in (
            "b36e4594-a951-4563-9cab-75d54c63e046",
            "0a3e8594-a951-4563-9cab-75d54c63e0ab",
        ):
            self.assertEqual(
                branch_key(
                    "{category}/{key}-{slug}", f"user-story/{key}-weekly-repeats"
                ),
                key,
            )

    def test_pr_title_template_enforces_selected_convention(self):
        template = "[{key}] {title}"
        self.assertTrue(valid_title_template(template))
        self.assertTrue(title_matches(template, "WORK-1", "[WORK-1] Complete task"))
        self.assertFalse(title_matches(template, "WORK-1", "WORK-1: Complete task"))
        self.assertFalse(title_matches(template, "WORK-1", "[WORK-12] Complete task"))
        self.assertFalse(title_matches(template, "WORK-1", "[WORK-1] "))
        self.assertTrue(title_matches(None, "WORK-1", "WORK-1: Complete task"))
        self.assertFalse(title_matches(None, "WORK-1", "WORK-12: Complete task"))
        self.assertFalse(valid_title_template("{key} {unknown}"))

    def test_disabled_naming_has_no_implicit_convention(self):
        self.assertIsNone(branch_key("", "feature/WORK-1-example"))
        self.assertTrue(title_matches("", "WORK-1", "Describe the change"))

    def test_registry_accepts_custom_branch_refs_and_rejects_invalid_refs(self):
        identity = Identity("local_tracker", "fixture", "item-1")
        for branch in (
            "refs/heads/WORK-1-example",
            "refs/heads/alice/feature/WORK-1-example",
        ):
            with self.subTest(branch=branch):
                item = Association("fixture", branch, "refs/heads/main", identity)
                self.assertEqual(registry(encode((item,))), (item,))
        for branch in (
            "refs/heads/../bad",
            "refs/heads/topic/.hidden",
            "refs/heads/topic/bad.lock",
        ):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                registry(
                    encode(
                        (Association("fixture", branch, "refs/heads/main", identity),)
                    )
                )


if __name__ == "__main__":
    unittest.main()
