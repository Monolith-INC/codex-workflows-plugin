import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from integrations.contracts import IntegrationError

from scripts.hook_runtime import _evaluate_ticket_flow
from scripts.policy.events import CanonicalToolEvent


class TicketFlowHostTests(TestCase):
    def test_configured_scope_mode_warns_or_blocks_without_losing_message(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    directory,
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=t@t",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "base",
                ],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    directory,
                    "switch",
                    "-q",
                    "-c",
                    "feature/WORK-1-example",
                ],
                check=True,
            )
            config_dir = root / ".codex-workflows"
            config_dir.mkdir()
            path = config_dir / "integrations.json"
            config = {
                "schemaVersion": 1,
                "branchTemplate": "{category}/{key}-{slug}",
                "tracker": {
                    "adapter": "local_tracker",
                    "ticketFlow": {"enabled": True, "scopeMode": "warn"},
                },
                "scm": {"adapter": "github"},
            }
            path.write_text(json.dumps(config))
            guard = (
                Path(__file__).resolve().parents[1]
                / "scripts/ticket-flow/inventory-guard.py"
            )
            subprocess.run(
                [
                    sys.executable,
                    str(guard),
                    "set",
                    "--branch",
                    "feature/WORK-1-example",
                    "--files",
                    "allowed.txt",
                ],
                cwd=root,
                check=True,
                capture_output=True,
            )
            event = CanonicalToolEvent(
                client="codex",
                tool_name="Write",
                workspace_root=directory,
                branch="feature/WORK-1-example",
            )
            payload = {"tool_input": {"file_path": str(root / "outside.txt")}}
            warning = _evaluate_ticket_flow(event, payload)
            self.assertTrue(warning.allowed)
            self.assertIn("Warning", warning.reason)
            config["tracker"]["ticketFlow"]["scopeMode"] = "block"
            path.write_text(json.dumps(config))
            blocked = _evaluate_ticket_flow(event, payload)
            self.assertFalse(blocked.allowed)
            self.assertIn("Blocked", blocked.reason)

    def test_enabled_policy_blocks_edit_on_source_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
            event = CanonicalToolEvent(
                client="codex",
                tool_name="Write",
                workspace_root=directory,
                branch="main",
            )
            payload = {"tool_input": {"file_path": str(Path(directory) / "new.txt")}}
            config = SimpleNamespace(tracker={"ticketFlow": {"enabled": True}})
            with patch("scripts.hook_runtime.load_config", return_value=config):
                result = _evaluate_ticket_flow(event, payload)
            self.assertFalse(result.allowed)

    def test_invalid_configuration_fails_closed(self):
        event = CanonicalToolEvent(
            client="codex", tool_name="Bash", workspace_root="/project", branch="main"
        )
        with patch(
            "scripts.hook_runtime.load_config",
            side_effect=IntegrationError("invalid_config", "broken"),
        ):
            self.assertFalse(_evaluate_ticket_flow(event, {}).allowed)

    def test_configured_plan_directory_is_honored(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    directory,
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "base",
                ],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    directory,
                    "switch",
                    "-q",
                    "-c",
                    "feature/WORK-1-example",
                ],
                check=True,
            )
            event = CanonicalToolEvent(
                client="codex",
                tool_name="Write",
                workspace_root=directory,
                branch="feature/WORK-1-example",
            )
            payload = {
                "tool_input": {
                    "file_path": str(Path(directory) / "custom" / "new-plan.md")
                }
            }
            config = SimpleNamespace(
                tracker={"ticketFlow": {"enabled": True, "planPaths": ["custom"]}}
            )
            with patch("scripts.hook_runtime.load_config", return_value=config):
                self.assertTrue(_evaluate_ticket_flow(event, payload).allowed)
            config.tracker["ticketFlow"]["planPaths"] = ["../outside"]
            with patch("scripts.hook_runtime.load_config", return_value=config):
                self.assertFalse(_evaluate_ticket_flow(event, payload).allowed)

    def test_disabled_policy_does_not_invoke_safeguard(self):
        event = CanonicalToolEvent(
            client="codex", tool_name="Write", workspace_root="/project", branch="main"
        )
        with (
            patch(
                "scripts.hook_runtime.load_config",
                return_value=SimpleNamespace(tracker={}),
            ),
            patch("scripts.hook_runtime.subprocess.run") as run,
        ):
            self.assertTrue(_evaluate_ticket_flow(event, {}).allowed)
            run.assert_not_called()


class TicketFlowPostHookTests(TestCase):
    def test_enabled_merge_reports_closeout_and_queued_merge_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".codex-workflows" / "integrations.json"
            config.parent.mkdir()
            config.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": {
                            "adapter": "local_tracker",
                            "ticketFlow": {"enabled": True},
                        },
                        "scm": {"adapter": "github"},
                    }
                )
            )
            script = (
                Path(__file__).resolve().parents[1] / "scripts/ticket-flow/post-hook.py"
            )

            def run(command):
                payload = {
                    "tool_name": "Bash",
                    "cwd": directory,
                    "tool_input": {"command": command},
                }
                return subprocess.run(
                    [sys.executable, str(script)],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    check=False,
                )

            merged = run("gh pr merge 10 --squash")
            self.assertEqual(merged.returncode, 2)
            self.assertIn("closeout", merged.stderr)
            self.assertEqual(run("gh pr merge 10 --auto").returncode, 0)
