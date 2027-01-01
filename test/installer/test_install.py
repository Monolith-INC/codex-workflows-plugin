import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.installer.bootstrap import (
    _codex_mcp_server_config,
    _default_tracker_config,
    configure_integrations,
    default_install_dir,
    install_from_source,
    install_from_zip,
)
from scripts.installer.cli import sync_host_discovery_assets, sync_shared_assets

PLUGIN_ROOT = Path(__file__).parent.parent.parent


class TestInstallFromSource(unittest.TestCase):
    def setUp(self):
        self.dest = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dest)

    def test_copies_runtime_dirs(self):
        install_from_source(PLUGIN_ROOT, self.dest)

        self.assertTrue((self.dest / "scripts").is_dir())
        self.assertTrue((self.dest / "skills").is_dir())
        self.assertFalse((self.dest / ".codex-plugin").exists())

    def test_copies_hook_entrypoints(self):
        install_from_source(PLUGIN_ROOT, self.dest)

        hook = (
            self.dest
            / "skills"
            / "codex_workflows"
            / "scripts"
            / "antigravity_enforce_hook.py"
        )
        self.assertTrue(hook.exists())

    def test_copies_policy_engine(self):
        install_from_source(PLUGIN_ROOT, self.dest)

        self.assertTrue((self.dest / "scripts" / "policy" / "engine.py").exists())

    def test_excludes_pycache(self):
        install_from_source(PLUGIN_ROOT, self.dest)

        pycache_dirs = list(self.dest.rglob("__pycache__"))
        self.assertEqual(pycache_dirs, [], "no __pycache__ dirs should be copied")

    def test_replaces_existing_install(self):
        (self.dest / "stale.txt").write_text("stale")
        install_from_source(PLUGIN_ROOT, self.dest)

        self.assertFalse((self.dest / "stale.txt").exists())

    def test_installed_cli_hook_command_points_to_dest(self):
        install_from_source(PLUGIN_ROOT, self.dest)

        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "scripts.installer.cli", "--target", "antigravity"],
            capture_output=True,
            text=True,
            cwd=self.dest,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        cmd = output["mergedConfig"]["codex-enforcer"]["PreToolUse"][0]["hooks"][0][
            "command"
        ]
        self.assertIn(
            str(self.dest),
            cmd,
            "hook command should reference the installed dest, not the source repo",
        )

    def test_copies_commands_dir(self):
        install_from_source(PLUGIN_ROOT, self.dest)

        self.assertTrue((self.dest / "commands" / "review-pr.md").exists())
        self.assertTrue((self.dest / "commands" / "skip-tracker.md").exists())
        self.assertTrue(
            (
                self.dest
                / "skills"
                / "codex_workflows"
                / "resources"
                / "templates"
                / "epic-template.md"
            ).exists()
        )

    def test_local_tracker_bootstrap_creates_committed_or_ignored_layout(self):
        committed = Path(tempfile.mkdtemp())
        ignored = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, committed)
        self.addCleanup(shutil.rmtree, ignored)
        configure_integrations(
            committed,
            tracker="local_tracker",
            scm="github",
            branch_template="{category}/{key}-{slug}",
            discover=False,
        )
        config = json.loads(
            (committed / ".codex-workflows" / "integrations.json").read_text()
        )
        self.assertEqual(config["tracker"]["storagePolicy"], "committed")
        self.assertEqual(
            config["tracker"]["bindings"]["get_work_item"], "get_work_item"
        )
        self.assertEqual(
            config["tracker"]["bindings"]["publish_artifact"], "publish_artifact"
        )
        self.assertIn(
            "run_local_tracker.py", config["tracker"]["connection"]["args"][0]
        )
        for state in (
            "backlog",
            "ready",
            "in_progress",
            "done",
            "canceled",
            "artifacts",
        ):
            self.assertTrue((committed / ".local-tracker" / state).is_dir())
        self.assertFalse((committed / ".gitignore").exists())

        config_path = configure_integrations(
            ignored,
            tracker="local_tracker",
            scm="github",
            branch_template="{category}/{key}-{slug}",
            discover=False,
        )
        payload = json.loads(config_path.read_text())
        payload["tracker"]["storagePolicy"] = "ignored"
        config_path.write_text(json.dumps(payload), encoding="utf-8")
        from scripts.installer.bootstrap import _initialize_local_tracker

        _initialize_local_tracker(ignored, payload["tracker"])
        self.assertIn(".local-tracker/", (ignored / ".gitignore").read_text())

    def test_setup_records_selected_ticket_and_pr_title_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = configure_integrations(
                Path(tmp),
                tracker="local_tracker",
                scm="github",
                branch_template="{key}-{slug}",
                ticket_flow_enabled=True,
                pr_title_template="[{key}] {title}",
                scope_mode="warn",
                discover=False,
            )
            settings = json.loads(path.read_text())
            self.assertEqual(settings["branchTemplate"], "{key}-{slug}")
            self.assertEqual(
                settings["tracker"]["ticketFlow"],
                {
                    "enabled": True,
                    "prTitleTemplate": "[{key}] {title}",
                    "scopeMode": "warn",
                },
            )
            self.assertIn(
                '"scopeMode": "warn"',
                path.with_name("selected-safeguards.generated.md").read_text(),
            )

    def test_reconfiguration_preserves_selected_conventions_and_other_safeguards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template="{key}-{slug}",
                ticket_flow_enabled=True,
                pr_title_template="[{key}] {title}",
                discover=False,
            )
            payload = json.loads(original.read_text())
            payload["tracker"]["ticketFlow"]["baseBranch"] = "develop"
            payload["tracker"]["storagePolicy"] = "ignored"
            payload["tracker"]["scope"] = "chosen-scope"
            from scripts.integrations.config import write_config

            write_config(root, payload)
            path = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template=None,
                discover=False,
            )
            settings = json.loads(path.read_text())
            self.assertEqual(settings["branchTemplate"], "{key}-{slug}")
            self.assertEqual(
                settings["tracker"]["ticketFlow"],
                {
                    "enabled": True,
                    "prTitleTemplate": "[{key}] {title}",
                    "baseBranch": "develop",
                },
            )
            self.assertEqual(settings["tracker"]["storagePolicy"], "ignored")
            self.assertEqual(settings["tracker"]["scope"], "chosen-scope")
            path = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template=None,
                pr_title_template="",
                discover=False,
            )
            self.assertNotIn(
                "prTitleTemplate", json.loads(path.read_text())["tracker"]["ticketFlow"]
            )

    def test_upgrade_can_remove_and_keep_naming_conventions_independently(self):
        from scripts.integrations.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = {
                "tracker": "local_tracker",
                "scm": "github",
                "discover": False,
            }
            configure_integrations(
                root,
                **common,
                branch_template="{key}-{slug}",
                pr_title_template="[{key}] {title}",
                scope_mode="block",
                one_ticket_mode="warn",
                ticket_flow_enabled=True,
            )
            path = configure_integrations(
                root,
                **common,
                branch_template="",
                branch_mode="warn",
            )
            config = load_config(root)
            self.assertEqual(config.branch_template, "")
            self.assertEqual(config.tracker["branchPattern"], "")
            self.assertEqual(
                config.tracker["ticketFlow"]["prTitleTemplate"], "[{key}] {title}"
            )
            configure_integrations(
                root,
                **common,
                branch_template=None,
                no_pr_title_convention=True,
                pr_title_mode="block",
            )
            configure_integrations(root, **common, branch_template=None)
            config = load_config(root)
            self.assertEqual(config.branch_template, "")
            self.assertEqual(
                config.tracker["ticketFlow"],
                {
                    "branchMode": "warn",
                    "enabled": True,
                    "oneTicketMode": "warn",
                    "prTitleMode": "block",
                    "prTitleTemplate": "",
                    "scopeMode": "block",
                },
            )
            policy_doc = path.with_name("selected-safeguards.generated.md").read_text()
            self.assertIn('"branchTemplate": "disabled"', policy_doc)
            self.assertIn('"prTitleTemplate": "disabled"', policy_doc)

    def test_interactive_removal_and_modes_reach_bootstrap(self):
        from io import StringIO
        from unittest.mock import patch

        from scripts.installer.interactive import (
            WizardIO,
            collect_answers,
            run_bootstrap,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            screen = StringIO()

            def ask(prompt, default=None):
                current = screen.getvalue().splitlines()[-1]
                selected = {
                    "disabled — Use branches": "disabled",
                    "disabled — Use titles": "disabled",
                }
                if prompt == "Choose a number or id":
                    return next(
                        (
                            value
                            for option, value in selected.items()
                            if option in current
                        ),
                        default,
                    )
                return default

            answers = collect_answers(
                WizardIO(stdin=StringIO(), stdout=screen, ask=ask), cwd=root
            )
            self.assertEqual(answers.branch_template, "")
            self.assertTrue(answers.no_pr_title_convention)

            def capture():
                self.assertIn("--no-branch-convention", sys.argv)
                self.assertIn("--no-pr-title-convention", sys.argv)
                self.assertIn("--branch-mode", sys.argv)
                self.assertIn("--pr-title-mode", sys.argv)
                return 0

            with patch("scripts.installer.bootstrap.main", side_effect=capture):
                self.assertEqual(run_bootstrap(answers, zip_path=None), 0)

    def test_interactive_upgrade_defaults_to_existing_conventions(self):
        from io import StringIO

        from scripts.installer.interactive import WizardIO, collect_answers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template="{key}-{slug}",
                ticket_flow_enabled=True,
                pr_title_template="[{key}] {title}",
                discover=False,
            )
            io = WizardIO(
                stdin=StringIO(),
                stdout=StringIO(),
                ask=lambda _prompt, default=None: default,
            )
            answers = collect_answers(io, cwd=root)
            self.assertEqual(answers.branch_template, "{key}-{slug}")
            self.assertTrue(answers.ticket_flow_enabled)
            self.assertIsNone(answers.pr_title_template)
            self.assertIn("[{key}] {title}", io.stdout.getvalue())


class TestSyncHostDiscoveryAssets(unittest.TestCase):
    def test_syncs_claude_and_agents_skills_and_commands(self):
        with (
            tempfile.TemporaryDirectory() as plugin,
            tempfile.TemporaryDirectory() as project,
        ):
            root = Path(plugin)
            (root / "skills" / "demo-skill").mkdir(parents=True)
            (root / "skills" / "demo-skill" / "SKILL.md").write_text(
                "# demo\n", encoding="utf-8"
            )
            (root / "commands").mkdir()
            (root / "commands" / "demo.md").write_text("# demo cmd\n", encoding="utf-8")

            dest = Path(project)
            sync_host_discovery_assets(dest, root)

            self.assertTrue(
                (dest / ".claude" / "skills" / "demo-skill" / "SKILL.md").exists()
            )
            self.assertTrue(
                (dest / ".agents" / "skills" / "demo-skill" / "SKILL.md").exists()
            )
            self.assertTrue((dest / ".claude" / "commands" / "demo.md").exists())


class TestSyncSharedAssets(unittest.TestCase):
    def test_syncs_markdown_and_typescript_rules(self):
        with (
            tempfile.TemporaryDirectory() as plugin,
            tempfile.TemporaryDirectory() as project,
        ):
            root = Path(plugin)
            rules = root / ".agent" / "rules"
            workflows = root / ".agent" / "workflows"
            rules.mkdir(parents=True)
            workflows.mkdir(parents=True)
            (rules / "rules-demo.md").write_text("# md\n", encoding="utf-8")
            (rules / "rules-demo.ts").write_text(
                "export const rules = [] as const;\n", encoding="utf-8"
            )
            (workflows / "workflows-demo.md").write_text("# wf\n", encoding="utf-8")

            dest = Path(project)
            sync_shared_assets(dest, root)

            self.assertTrue((dest / ".agent" / "rules" / "rules-demo.md").exists())
            self.assertTrue((dest / ".agent" / "rules" / "rules-demo.ts").exists())
            self.assertTrue(
                (dest / ".agent" / "workflows" / "workflows-demo.md").exists()
            )


class TestInstallFromZip(unittest.TestCase):
    def setUp(self):
        self.dest = Path(tempfile.mkdtemp())
        self.zip_dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dest)
        shutil.rmtree(self.zip_dir)

    def _make_zip(self, files: dict[str, str]) -> Path:
        zip_path = self.zip_dir / "plugin.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            for name, content in files.items():
                zf.writestr(name, content)
        return zip_path

    def test_extracts_zip_contents(self):
        zip_path = self._make_zip(
            {
                "scripts/hook_runtime.py": "# runtime",
                "skills/codex_workflows/scripts/antigravity_enforce_hook.py": "# hook",
                "codex-workflows-plugin.json": json.dumps({"name": "test"}),
            }
        )
        install_from_zip(zip_path, self.dest)

        self.assertTrue((self.dest / "scripts" / "hook_runtime.py").exists())
        self.assertTrue(
            (
                self.dest
                / "skills"
                / "codex_workflows"
                / "scripts"
                / "antigravity_enforce_hook.py"
            ).exists()
        )

    def test_replaces_existing_install(self):
        (self.dest / "stale.txt").write_text("stale")
        zip_path = self._make_zip({"scripts/foo.py": "# new"})
        install_from_zip(zip_path, self.dest)

        self.assertFalse((self.dest / "stale.txt").exists())
        self.assertTrue((self.dest / "scripts" / "foo.py").exists())


class TestInstallCLI(unittest.TestCase):
    def _run(self, *args) -> tuple[int, str]:
        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "scripts.installer.bootstrap", *args],
            capture_output=True,
            text=True,
        )
        return result.returncode, result.stdout + result.stderr

    def test_requires_dest(self):
        code, output = self._run("--target", "claude")
        self.assertNotEqual(code, 0)
        self.assertIn("--dest", output)

    def test_local_tracker_cli_applies_ignored_storage_policy(self):
        with tempfile.TemporaryDirectory() as dest:
            project = Path(dest)
            code, output = self._run(
                "--dest",
                str(project),
                "--target",
                "claude",
                "--tracker",
                "local_tracker",
                "--local-tracker-format",
                "json",
                "--local-tracker-storage",
                "ignored",
                "--scm",
                "github",
            )
            self.assertEqual(code, 0, output)
            payload = json.loads(
                (project / ".codex-workflows" / "integrations.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["tracker"]["storagePolicy"], "ignored")
            self.assertEqual(
                payload["tracker"]["bindings"]["create_work_item"],
                "create_work_item",
            )
            self.assertIn(
                "run_local_tracker.py", payload["tracker"]["connection"]["args"][0]
            )
            self.assertIn(
                ".local-tracker/",
                (project / ".gitignore").read_text(encoding="utf-8"),
            )
            self.assertTrue((project / ".local-tracker" / "backlog").is_dir())

    def test_missing_zip_returns_error(self):
        with tempfile.TemporaryDirectory() as dest:
            code, output = self._run("/nonexistent/plugin.zip", "--dest", dest)
            self.assertNotEqual(code, 0)
            self.assertIn("not found", output)

    def test_install_from_source_via_cli_uses_project_runtime(self):
        with tempfile.TemporaryDirectory() as dest:
            project = Path(dest)
            code, output = self._run("--dest", str(project), "--target", "claude")
            self.assertEqual(code, 0, output)
            runtime = default_install_dir(project)
            self.assertTrue((runtime / "scripts").is_dir())
            self.assertTrue((project / ".claude" / "settings.json").exists())
            self.assertTrue((project / ".claude" / "skills").is_dir())
            self.assertTrue((project / ".agents" / "skills").is_dir())
            self.assertTrue((project / ".claude" / "commands").is_dir())

    def test_project_install_does_not_write_home_hooks(self):
        import os
        import subprocess

        with (
            tempfile.TemporaryDirectory() as temp_home,
            tempfile.TemporaryDirectory() as dest,
        ):
            home = Path(temp_home)
            project = Path(dest)
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.installer.bootstrap",
                    "--dest",
                    str(project),
                    "--target",
                    "all-agents",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "HOME": str(home)},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((home / ".claude" / "settings.json").exists())
            self.assertFalse((home / ".cursor" / "hooks.json").exists())
            self.assertFalse((home / ".codex-workflows").exists())
            self.assertFalse(
                (home / ".claude" / "plugins" / "installed_plugins.json").exists()
            )
            self.assertTrue((project / ".claude" / "settings.json").exists())
            self.assertTrue((project / ".cursor" / "hooks.json").exists())

    def test_project_install_writes_codex_mcp_config_from_project_mcp_json(self):
        import os
        import subprocess

        with (
            tempfile.TemporaryDirectory() as temp_home,
            tempfile.TemporaryDirectory() as dest,
        ):
            home = Path(temp_home)
            project = Path(dest)
            mcp_path = project / ".mcp.json"
            (project / ".codex").mkdir()
            (project / ".codex" / "config.toml").write_text(
                "\n".join(
                    [
                        "[mcp_servers.azure-devops]",
                        'command = "old-npx"',
                        "",
                        "[mcp_servers.azure-devops.tools.core_list_projects]",
                        'approval_mode = "approve"',
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            mcp_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "azure-devops": {
                                "command": "npx",
                                "args": [
                                    "-y",
                                    "@azure-devops/mcp",
                                    "bhave-tecnologia-comportamental",
                                ],
                            },
                            "agile-workflow-orchestrator": {
                                "command": "/usr/bin/python3",
                                "args": ["-m", "orchestrator_core", "mcp"],
                                "env": {
                                    "PYTHONPATH": "/opt/agile-workflow",
                                    "CODEX_PROJECT_ROOT": str(project),
                                },
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.installer.bootstrap",
                    "--dest",
                    str(project),
                    "--target",
                    "claude",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "HOME": str(home)},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            config = (project / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.azure-devops]", config)
            self.assertIn(
                'args = ["-y", "@azure-devops/mcp", "bhave-tecnologia-comportamental"]',
                config,
            )
            self.assertIn(
                'env_vars = ["DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "BROWSER"]',
                config,
            )
            self.assertIn("[mcp_servers.azure-devops.tools.core_list_projects]", config)
            self.assertIn('approval_mode = "approve"', config)
            self.assertNotIn('command = "old-npx"', config)
            self.assertIn("[mcp_servers.agile-workflow-orchestrator.env]", config)
            self.assertIn(f'CODEX_PROJECT_ROOT = "{project}"', config)
            self.assertIn("[mcp_servers.agentic-orchestrator.env]", config)
            self.assertIn(
                f'ORCHESTRATOR_SKILLS_DIR = "{project / ".codex-workflows" / "skills"}"',
                config,
            )

    def test_codex_azure_browser_env_is_added_only_for_interactive_auth(self):
        interactive = _codex_mcp_server_config(
            {
                "command": "npx",
                "args": ["-y", "@azure-devops/mcp", "contoso"],
                "env_vars": ["HOME", "DISPLAY"],
            }
        )
        non_interactive = {
            "command": "npx",
            "args": [
                "-y",
                "@azure-devops/mcp",
                "contoso",
                "--authentication",
                "envvar",
            ],
        }

        self.assertEqual(
            interactive["env_vars"],
            [
                "HOME",
                "DISPLAY",
                "WAYLAND_DISPLAY",
                "XAUTHORITY",
                "DBUS_SESSION_BUS_ADDRESS",
                "XDG_RUNTIME_DIR",
                "BROWSER",
            ],
        )
        self.assertIs(_codex_mcp_server_config(non_interactive), non_interactive)

    def test_linear_default_bindings_use_current_mcp_tool_names(self):
        config = _default_tracker_config("linear", "auto")

        self.assertEqual(config["bindings"]["create_work_item"], "save_issue")
        self.assertEqual(config["bindings"]["transition_work_item"], "save_issue")
        self.assertEqual(config["bindings"]["publish_artifact"], "save_comment")
        self.assertEqual(
            config["bindings"]["link_development_artifact"], "save_comment"
        )


class TestStandaloneBootstrapZipInstall(unittest.TestCase):
    """Mirror install.sh: extract bootstrap.py and run it outside the package tree."""

    def test_standalone_bootstrap_wires_from_zip(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            staging = root / "staging"
            project = root / "project"
            project.mkdir()
            install_from_source(PLUGIN_ROOT, staging)

            zip_path = root / "codex-workflows-plugin-test.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                for path in staging.rglob("*"):
                    if path.is_file():
                        archive.write(path, path.relative_to(staging).as_posix())

            bootstrap_path = root / "bootstrap.py"
            with zipfile.ZipFile(zip_path) as archive:
                bootstrap_path.write_bytes(
                    archive.read("scripts/installer/bootstrap.py")
                )

            result = subprocess.run(
                [
                    sys.executable,
                    str(bootstrap_path),
                    str(zip_path),
                    "--target",
                    "claude",
                    "--dest",
                    str(project),
                ],
                capture_output=True,
                text=True,
                cwd=root,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            runtime = default_install_dir(project)
            self.assertTrue(
                (runtime / "scripts" / "installer" / "bootstrap.py").exists()
            )
            self.assertTrue((project / ".claude" / "settings.json").exists())
            self.assertNotIn("ModuleNotFoundError", result.stderr)
            self.assertNotIn("No module named 'scripts'", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()


class TestMarkdownSetup(unittest.TestCase):
    def test_preview_and_confirmation_before_any_write(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toolkit = root / "toolkit"
            toolkit.write_text(
                "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'ok': True, 'filename': 'feature.md', 'document': '---\\nbody'}))\n"
            )
            toolkit.chmod(0o755)
            dest = root / "project"
            dest.mkdir()
            (dest / ".gitignore").write_text("unrelated\n")
            command = [
                sys.executable,
                "-m",
                "scripts.installer.bootstrap",
                "--dest",
                str(dest),
                "--tracker",
                "local_tracker",
                "--scm",
                "github",
                "--skip-discovery",
                "--local-tracker-format",
                "markdown",
                "--toolkit-executable",
                str(toolkit),
                "--local-tracker-root",
                "board",
                "--local-tracker-storage",
                "ignored",
                "--local-tracker-lanes",
                json.dumps(
                    {
                        "backlog": "ideas",
                        "ready": "ready",
                        "in_progress": "doing",
                        "done": "done",
                        "canceled": "canceled",
                    }
                ),
            ]
            preview = subprocess.run(
                command, cwd=PLUGIN_ROOT, capture_output=True, text=True
            )
            self.assertNotEqual(preview.returncode, 0)
            self.assertIn("ideas", preview.stdout)
            self.assertEqual(list(dest.iterdir()), [dest / ".gitignore"])
            result = subprocess.run(
                command + ["--confirm-markdown-tracker"],
                cwd=PLUGIN_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            config = json.loads(
                (dest / ".codex-workflows/integrations.json").read_text()
            )
            self.assertEqual(config["tracker"]["lanes"]["in_progress"], "doing")
            self.assertIn("--lanes", config["tracker"]["connection"]["args"])
            self.assertTrue((dest / "board/ideas").is_dir())
            self.assertEqual(
                (dest / ".gitignore").read_text(),
                "unrelated\n# codex-workflows-plugin local tracker (managed)\n/board/\n",
            )

    def test_rejects_unsafe_lane_and_root(self):
        from scripts.installer.bootstrap import DEFAULT_MARKDOWN_LANES, markdown_preview

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                markdown_preview(
                    Path(tmp),
                    "../outside",
                    "committed",
                    "/bin/true",
                    DEFAULT_MARKDOWN_LANES,
                )
            with self.assertRaises(ValueError):
                markdown_preview(
                    Path(tmp),
                    "board",
                    "committed",
                    "/bin/true",
                    {**DEFAULT_MARKDOWN_LANES, "done": "../other"},
                )

    def test_upgrade_preserves_custom_branch_and_ticket_safeguards(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / ".codex-workflows"
            dest.mkdir()
            config = {
                "schemaVersion": 1,
                "branchTemplate": "{user}/{category}/{key}-{slug}",
                "tracker": {
                    "adapter": "local_tracker",
                    "ticketFlow": {
                        "enabled": True,
                        "baseBranch": "develop",
                        "planPaths": ["plans"],
                        "shareAssociations": True,
                        "associationRepository": "example/project",
                    },
                },
                "scm": {"adapter": "github"},
            }
            original = json.dumps(config, indent=2) + "\n"
            (dest / "integrations.json").write_text(original)
            install_from_source(PLUGIN_ROOT, dest)
            self.assertEqual((dest / "integrations.json").read_text(), original)

    def test_json_upgrade_preserves_existing_integration_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / ".codex-workflows"
            dest.mkdir()
            original = '{"tracker":{"adapter":"local_tracker","custom":"unchanged"}}\n'
            (dest / "integrations.json").write_text(original)
            install_from_source(PLUGIN_ROOT, dest)
            self.assertEqual((dest / "integrations.json").read_text(), original)

    def test_overlapping_runtime_is_rejected_without_writes(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            board = dest / ".codex-workflows" / "board"
            board.mkdir(parents=True)
            original = board / "notes.md"
            original.write_text("preserve this\n")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.installer.bootstrap",
                    "--dest",
                    str(dest),
                    "--tracker",
                    "local_tracker",
                    "--scm",
                    "github",
                    "--local-tracker-format",
                    "markdown",
                    "--local-tracker-root",
                    ".codex-workflows/board",
                    "--toolkit-executable",
                    "/bin/true",
                    "--confirm-markdown-tracker",
                ],
                cwd=PLUGIN_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("overlap", result.stderr)
            self.assertEqual(original.read_text(), "preserve this\n")
            self.assertEqual(list(board.iterdir()), [original])

    def test_markdown_runtime_upgrade_keeps_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / ".codex-workflows"
            dest.mkdir()
            original = (
                json.dumps(
                    {
                        "tracker": {
                            "adapter": "local_tracker",
                            "storageFormat": "markdown",
                            "lanes": {"done": "finished"},
                            "connection": {"args": ["--storage-format", "markdown"]},
                        }
                    }
                )
                + "\n"
            )
            (dest / "integrations.json").write_text(original)
            install_from_source(PLUGIN_ROOT, dest)
            self.assertEqual((dest / "integrations.json").read_text(), original)

    def test_preflight_rejects_invalid_paths_and_unready_toolkit(self):
        from scripts.installer.bootstrap import DEFAULT_MARKDOWN_LANES, markdown_preview

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "readiness"):
                markdown_preview(
                    root, "board", "committed", "/bin/true", DEFAULT_MARKDOWN_LANES
                )
            for bad in ("./board", "board/"):
                with self.assertRaises(ValueError):
                    markdown_preview(
                        root, bad, "committed", "/bin/true", DEFAULT_MARKDOWN_LANES
                    )
            (root / "board").mkdir()
            (root / "board" / DEFAULT_MARKDOWN_LANES["ready"]).write_text("notes")
            with self.assertRaisesRegex(ValueError, "directories"):
                markdown_preview(
                    root, "board", "committed", "/bin/true", DEFAULT_MARKDOWN_LANES
                )
            (root / "board" / DEFAULT_MARKDOWN_LANES["done"]).symlink_to(
                root / "board", target_is_directory=True
            )
            with self.assertRaisesRegex(ValueError, "symlinks"):
                markdown_preview(
                    root, "board", "committed", "/bin/true", DEFAULT_MARKDOWN_LANES
                )

    def test_ignored_board_rejects_tracked_files_without_modifying_index(self):
        import subprocess

        from scripts.installer.bootstrap import DEFAULT_MARKDOWN_LANES, markdown_preview

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "board").mkdir()
            (root / "board" / "notes.md").write_text("keep")
            subprocess.run(
                ["git", "-C", str(root), "add", "board/notes.md"], check=True
            )
            before = (root / ".git" / "index").read_bytes()
            with self.assertRaisesRegex(ValueError, "already tracks"):
                markdown_preview(
                    root, "board", "ignored", "/bin/true", DEFAULT_MARKDOWN_LANES
                )
            self.assertEqual((root / ".git" / "index").read_bytes(), before)

    def test_symlinked_gitignore_is_rejected(self):
        from scripts.installer.bootstrap import DEFAULT_MARKDOWN_LANES, markdown_preview

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".gitignore").symlink_to(root / "outside")
            with self.assertRaisesRegex(ValueError, "gitignore"):
                markdown_preview(
                    root, "board", "ignored", "/bin/true", DEFAULT_MARKDOWN_LANES
                )

    def test_interactive_decline_does_not_create_destination(self):
        import io
        from unittest.mock import patch

        from scripts.installer.interactive import WizardIO, collect_answers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "new-project"
            console = WizardIO(stdin=io.StringIO(), stdout=io.StringIO())
            with (
                patch(
                    "scripts.installer.interactive._ask_choice",
                    side_effect=[
                        "install",
                        "all-agents",
                        "local_tracker",
                        "committed",
                        "markdown",
                    ],
                ),
                patch(
                    "scripts.installer.interactive._ask",
                    side_effect=[
                        str(dest),
                        ".local-tracker",
                        "/bin/true",
                        json.dumps(
                            {
                                "backlog": "backlog",
                                "ready": "ready",
                                "in_progress": "in_progress",
                                "done": "done",
                                "canceled": "canceled",
                            }
                        ),
                    ],
                ),
                patch(
                    "scripts.installer.interactive._ask_yes_no",
                    side_effect=[True, True, False],
                ),
                patch(
                    "scripts.installer.bootstrap.markdown_preview",
                    return_value="preview",
                ),
                self.assertRaises(SystemExit),
            ):
                collect_answers(console, cwd=root)
            self.assertFalse(dest.exists())

    def test_config_markdown_flag_forms_require_explicit_setup(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            dest = root / "project"
            payload = {
                "schemaVersion": 1,
                "branchTemplate": "{key}",
                "tracker": {
                    "adapter": "local_tracker",
                    "connection": {"command": "python3", "args": []},
                },
                "scm": {"adapter": "github"},
            }
            command = [
                sys.executable,
                "-m",
                "scripts.installer.bootstrap",
                "--dest",
                str(dest),
                "--integration-config",
                str(config),
                "--skip-discovery",
            ]
            for args in (
                ["--storage-format=markdown"],
                ["--storage-format", "markdown"],
            ):
                payload["tracker"]["connection"]["args"] = args
                config.write_text(json.dumps(payload))
                result = subprocess.run(
                    command, cwd=PLUGIN_ROOT, capture_output=True, text=True
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(dest.exists())
            payload["tracker"]["connection"]["args"] = ["markdown"]
            config.write_text(json.dumps(payload))
            result = subprocess.run(
                command, cwd=PLUGIN_ROOT, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_casefolded_lanes_rejected_before_writes(self):
        from scripts.installer.bootstrap import DEFAULT_MARKDOWN_LANES, markdown_preview

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "unique"):
                markdown_preview(
                    root,
                    "board",
                    "committed",
                    "/bin/true",
                    {**DEFAULT_MARKDOWN_LANES, "backlog": "Ready"},
                )
            self.assertEqual(list(root.iterdir()), [])

    def test_home_toolkit_path_is_persisted_as_absolute(self):
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toolkit = root / "toolkit"
            toolkit.write_text(
                "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'ok': True, 'filename': 'feature.md', 'document': '---\\nbody'}))\n"
            )
            toolkit.chmod(0o755)
            dest = root / "project"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.installer.bootstrap",
                    "--dest",
                    str(dest),
                    "--tracker",
                    "local_tracker",
                    "--scm",
                    "github",
                    "--skip-discovery",
                    "--local-tracker-format",
                    "markdown",
                    "--toolkit-executable",
                    "~/toolkit",
                    "--confirm-markdown-tracker",
                ],
                cwd=PLUGIN_ROOT,
                capture_output=True,
                text=True,
                env={**os.environ, "HOME": str(root)},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            tracker = json.loads(
                (dest / ".codex-workflows/integrations.json").read_text()
            )["tracker"]
            self.assertEqual(tracker["toolkitExecutable"], str(toolkit.resolve()))
            self.assertIn(str(toolkit.resolve()), tracker["connection"]["args"])


class TestNativeMarkdownDefault(unittest.TestCase):
    def test_packaged_installer_defaults_to_visible_markdown_and_native_gateway(self):
        import os
        import subprocess

        from scripts.release_packager import build_release_package

        toolkit = Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", ""))
        if not toolkit.is_file():
            self.skipTest(
                "Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE to the released toolkit"
            )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "project"
            (target / "AI_Codex" / "Tickets").mkdir(parents=True)
            archive = build_release_package(
                repo_root=PLUGIN_ROOT, output_dir=root / "dist"
            )
            command = [
                sys.executable,
                "-m",
                "scripts.installer.bootstrap",
                str(archive),
                "--dest",
                str(target),
                "--target",
                "codex",
                "--tracker",
                "local_tracker",
                "--scm",
                "github",
                "--skip-discovery",
                "--toolkit-executable",
                str(toolkit.resolve()),
            ]
            preview = subprocess.run(
                command, capture_output=True, text=True, cwd=PLUGIN_ROOT
            )
            self.assertNotEqual(preview.returncode, 0)
            self.assertIn("AI_Codex/Tickets", preview.stdout)
            self.assertFalse((target / ".codex-workflows").exists())
            installed = subprocess.run(
                [*command, "--confirm-markdown-tracker"],
                capture_output=True,
                text=True,
                cwd=PLUGIN_ROOT,
            )
            self.assertEqual(
                installed.returncode, 0, installed.stdout + installed.stderr
            )
            runtime = default_install_dir(target)
            config = json.loads((runtime / "integrations.json").read_text())["tracker"]
            self.assertEqual(config["storageFormat"], "markdown")
            self.assertEqual(config["root"], "AI_Codex/Tickets")
            board = target / config["root"]
            self.assertTrue(
                all(
                    (board / lane).is_dir()
                    for lane in ("Backlog", "Ready", "Active", "Done", "Canceled")
                )
            )
            self.assertFalse((target / ".local-tracker").exists())

            def call(name, arguments):
                response = subprocess.run(
                    [
                        sys.executable,
                        str(runtime / "scripts/integrations/run_gateway.py"),
                    ],
                    cwd=target,
                    input=json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments},
                        }
                    )
                    + "\n",
                    capture_output=True,
                    text=True,
                    env={**os.environ, "CODEX_PROJECT_ROOT": str(target)},
                )
                self.assertEqual(response.returncode, 0, response.stderr)
                result = json.loads(response.stdout)["result"]
                self.assertFalse(result.get("isError"), result)
                return json.loads(result["content"][0]["text"])

            story = call(
                "tracker_create_work_item",
                {
                    "kind": "user_story",
                    "title": "Visible board",
                    "description": "A real installed gateway operation",
                    "requestKey": "a" * 64,
                },
            )
            task = call(
                "tracker_create_work_item",
                {
                    "kind": "task",
                    "title": "Child task",
                    "description": "Linked child",
                    "parentRef": story["id"],
                },
            )
            self.assertEqual(
                call("tracker_get_work_item", {"ref": story["id"]})["id"], story["id"]
            )
            self.assertTrue(
                (board / "Backlog" / "user-story-0001-visible-board.md").is_file()
            )
            self.assertTrue((board / "Backlog" / "task-0002-child-task.md").is_file())
            self.assertEqual(story["id"], "STORY-0001")
            self.assertEqual(task["id"], "TASK-0002")
            header = (
                board / "Backlog" / "user-story-0001-visible-board.md"
            ).read_text()
            self.assertIn("tracker_schema: 1", header)
            self.assertNotIn("tracker_record:", header)
            # Native Ready/Start through the packaged gateway, not a source-level
            # shortcut. Only disposable test-record approvals are exercised.
            import hashlib

            revisions = {}
            for kind, content in (
                ("requirements", "REQ-1: implement the requirement"),
                ("tech-spec", "Specification"),
                ("implementation-plan", "Plan"),
            ):
                revision = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
                call(
                    "tracker_publish_artifact",
                    {
                        "ref": story["id"],
                        "kind": kind,
                        "title": kind,
                        "content": content,
                        "revision": revision,
                    },
                )
                revisions[kind] = revision
            (target / "lib").mkdir(exist_ok=True)
            (target / "lib/example.py").write_text("# Existing target.\n")
            ready = call(
                "tracker_preview_story_ready",
                {
                    "ref": story["id"],
                    "revisions": revisions,
                    "files": [{"path": "lib/example.py", "action": "modify"}],
                    "coverage": [{"requirement": "REQ-1", "task": task["id"]}],
                },
            )
            approved = {
                "snapshot": ready["snapshot"],
                "approvalDigest": ready["approvalDigest"],
            }
            self.assertEqual(
                call("tracker_commit_story_ready", approved),
                call("tracker_commit_story_ready", approved),
            )
            self.assertTrue(
                (board / "Ready" / "user-story-0001-visible-board.md").is_file()
            )
            subprocess.run(["git", "init", "-q", str(target)], check=True)
            branch = "user-story/STORY-0001-visible-board"
            subprocess.run(
                ["git", "-C", str(target), "checkout", "-qb", branch], check=True
            )
            start = call(
                "tracker_preview_story_start",
                {"ref": story["id"], "readyRevision": ready["approvalDigest"]},
            )
            start_args = {
                "plan": start["plan"],
                "approvalDigest": start["approvalDigest"],
            }
            self.assertEqual(
                call("tracker_commit_story_start", start_args),
                call("tracker_commit_story_start", start_args),
            )
            self.assertTrue(
                (board / "Active" / "user-story-0001-visible-board.md").is_file()
            )
            self.assertEqual(
                call("tracker_get_work_item", {"ref": story["id"]})["state"],
                "in_progress",
            )
            self.assertFalse((target / ".local-tracker").exists())
