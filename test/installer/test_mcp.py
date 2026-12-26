import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from scripts.installer import mcp
from scripts.installer.bootstrap import (
    install_from_source,
    owned_mcp_servers,
    wire_orchestrator_mcp,
)
from scripts.release_packager import build_release_package

ROOT = Path(__file__).resolve().parents[2]
ORCHESTRATOR = "agentic-orchestrator"
GATEWAY = "workflow-integrations"
HOSTS = ("claude", "codex", "cursor")
HOOKS = {
    ".claude/settings.local.json": '{"permissions":{"deny":["Bash"]}}',
    ".codex/hooks.json": '{"Hooks":{}}',
    ".cursor/hooks.json": '{"version":1}',
    ".gitignore": "# preserved\n",
    ".codex-workflows/integrations.json": '{"tracker":{"adapter":"linear"},"scm":{"adapter":"azure_repos"}}',
    ".local-tracker/ready/STORY-0001.json": '{"id":"1"}',
}


def _tree(project: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(project): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }


def _put(project: Path, relative: Path | str, content: str) -> None:
    path = project / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _servers(project: Path, host: str) -> dict:
    content = (project / mcp.CONFIG_PATHS[host]).read_text(encoding="utf-8")
    if host == "codex":
        return mcp._read_toml(content).get("mcp_servers", {})
    return json.loads(content)["mcpServers"]


def _unrelated_config(host: str) -> str:
    if host == "codex":
        return '# keep this comment\nmodel = "original"\n\n[mcp_servers.third-party]\ncommand = "other"\n'
    return '{"external":true,"mcpServers":{"third-party":{"command":"other"}}}\n'


class HostMcpTest(unittest.TestCase):
    def _cli(
        self, project, host, operation, *servers, from_root=ROOT, extra=(), success=True
    ):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.installer.mcp",
                operation,
                "--dest",
                str(project),
                "--host",
                host,
                *(part for name in servers for part in ("--server", name)),
                *extra,
            ],
            cwd=from_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"{operation}: {host}:", result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def test_each_host_manages_only_selected_servers_and_preserves_other_files(self):
        for host in HOSTS:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                for target in HOSTS:
                    _put(project, mcp.CONFIG_PATHS[target], _unrelated_config(target))
                for path, contents in HOOKS.items():
                    _put(project, path, contents)
                before = _tree(project)
                self._cli(project, host, "install", GATEWAY)
                self.assertEqual(set(_servers(project, host)), {GATEWAY, "third-party"})
                self.assertEqual(
                    _servers(project, host)[GATEWAY],
                    owned_mcp_servers(ROOT, project)[GATEWAY],
                )
                receipt = Path(f".codex-workflows/mcp-{host}.json")
                changed = {mcp.CONFIG_PATHS[host], receipt}
                self.assertEqual(
                    {
                        key: value
                        for key, value in _tree(project).items()
                        if key not in changed
                    },
                    {key: value for key, value in before.items() if key not in changed},
                )
                installed = _tree(project)
                config = project / mcp.CONFIG_PATHS[host]
                stamp = config.stat().st_mtime_ns
                self._cli(project, host, "install", GATEWAY)
                self._cli(project, host, "verify", GATEWAY)
                self.assertEqual(_tree(project), installed)
                self.assertEqual(config.stat().st_mtime_ns, stamp)
                self._cli(project, host, "install", ORCHESTRATOR)
                self._cli(project, host, "uninstall", GATEWAY)
                self.assertEqual(
                    set(_servers(project, host)), {ORCHESTRATOR, "third-party"}
                )

    def test_owned_codex_tool_approvals_preserved_on_verify_and_repeat_install(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = mcp.CONFIG_PATHS["codex"]
            self._cli(project, "codex", "install", GATEWAY, ORCHESTRATOR)
            original = (project / path).read_text()
            approvals = (
                "\n[mcp_servers.workflow-integrations.tools.tracker_get_work_item]\n"
                'approval_mode = "approve"\n'
                "\n[mcp_servers.workflow-integrations.tools.tracker_search_work_items]\n"
                'approval_mode = "approve"\n'
            )
            _put(project, path, original + approvals)
            before = _tree(project)
            stamps = {key: (project / key).stat().st_mtime_ns for key in before}
            for operation in ("verify", "install"):
                self._cli(project, "codex", operation, GATEWAY, ORCHESTRATOR)
                self.assertEqual(_tree(project), before)
                self.assertEqual(
                    {key: (project / key).stat().st_mtime_ns for key in before}, stamps
                )
            self.assertEqual(
                _servers(project, "codex")[GATEWAY]["tools"],
                {
                    "tracker_get_work_item": {"approval_mode": "approve"},
                    "tracker_search_work_items": {"approval_mode": "approve"},
                },
            )
            for operation in ("adopt", "repair", "uninstall"):
                self._cli(project, "codex", operation, GATEWAY, success=False)
                self.assertEqual(_tree(project), before)

    def test_native_registration_upgrade_preserves_approval_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = mcp.CONFIG_PATHS["codex"]
            self._cli(project, "codex", "install", GATEWAY, ORCHESTRATOR)
            original = (project / path).read_text()
            _put(
                project,
                path,
                original
                + "\n[mcp_servers.workflow-integrations.tools.tracker_get_work_item]\n"
                'approval_mode = "approve"\n',
            )
            runtime = project / ".upf-tools" / "native-codex-workflows" / "new"
            install_from_source(ROOT, runtime)
            self._cli(
                project,
                "codex",
                "upgrade",
                GATEWAY,
                ORCHESTRATOR,
                extra=("--runtime-dir", str(runtime)),
            )
            servers = _servers(project, "codex")
            self.assertEqual(
                servers[GATEWAY]["tools"],
                {"tracker_get_work_item": {"approval_mode": "approve"}},
            )
            self.assertEqual(
                servers[ORCHESTRATOR], owned_mcp_servers(runtime, project)[ORCHESTRATOR]
            )
            before = _tree(project)
            self._cli(
                project,
                "codex",
                "upgrade",
                GATEWAY,
                ORCHESTRATOR,
                extra=("--runtime-dir", str(runtime)),
            )
            self.assertEqual(_tree(project), before)

    def test_codex_approval_metadata_does_not_hide_registration_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = mcp.CONFIG_PATHS["codex"]
            self._cli(project, "codex", "install", GATEWAY)
            original = (project / path).read_text()
            approved = original + (
                "\n[mcp_servers.workflow-integrations.tools.tracker_get_work_item]\n"
                'approval_mode = "approve"\n'
            )
            edits = (
                approved.replace('command = "python3"', 'command = "changed"'),
                approved.replace("CODEX_PROJECT_ROOT", "CHANGED_PROJECT_ROOT"),
                approved.replace(
                    'approval_mode = "approve"', 'approval_mode = "unknown"'
                ),
                approved + "unsupported = true\n",
            )
            for edited in edits:
                with self.subTest(edited=edited):
                    self.assertNotEqual(edited, approved)
                    _put(project, path, edited)
                    before = _tree(project)
                    for operation in ("verify", "install"):
                        self._cli(project, "codex", operation, GATEWAY, success=False)
                        self.assertEqual(_tree(project), before)
            _put(project, path, approved)
            receipt = Path(".codex-workflows/mcp-codex.json")
            original_receipt = (project / receipt).read_text()
            for servers in ({}, {GATEWAY: str(project)}):
                _put(project, receipt, json.dumps({"version": 1, "servers": servers}))
                before = _tree(project)
                self._cli(project, "codex", "verify", GATEWAY, success=False)
                self._cli(project, "codex", "install", GATEWAY, success=False)
                self.assertEqual(_tree(project), before)
            _put(project, receipt, original_receipt)

    def test_codex_approval_exception_does_not_apply_to_other_hosts(self):
        for host in ("claude", "cursor"):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self._cli(project, host, "install", GATEWAY)
                path = mcp.CONFIG_PATHS[host]
                content = json.loads((project / path).read_text())
                content["mcpServers"][GATEWAY]["tools"] = {
                    "tracker_get_work_item": {"approval_mode": "approve"}
                }
                _put(project, path, json.dumps(content))
                before = _tree(project)
                for operation in ("verify", "install"):
                    self._cli(project, host, operation, GATEWAY, success=False)
                    self.assertEqual(_tree(project), before)

    def test_each_host_adopts_legacy_entries_without_rewriting_config(self):
        for host in HOSTS:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                runtime = project / ".codex-workflows"
                install_from_source(ROOT, runtime)
                self.assertTrue(wire_orchestrator_mcp(runtime, project))
                before = _tree(project)
                arguments = ("--runtime-dir", str(runtime))
                self._cli(
                    project, host, "install", GATEWAY, extra=arguments, success=False
                )
                self.assertEqual(_tree(project), before)
                self._cli(project, host, "adopt", GATEWAY, extra=arguments)
                adopted = _tree(project)
                self.assertEqual({key: adopted[key] for key in before}, before)
                self.assertEqual(
                    set(adopted.keys() - before.keys()),
                    {Path(f".codex-workflows/mcp-{host}.json")},
                )
                self._cli(project, host, "adopt", GATEWAY, extra=arguments)
                self._cli(project, host, "verify", GATEWAY)
                self.assertEqual(_tree(project), adopted)
                install_from_source(ROOT, runtime)
                self._cli(project, host, "verify", GATEWAY)
                self._cli(project, host, "uninstall", GATEWAY)
                self.assertIn(ORCHESTRATOR, _servers(project, host))
                self.assertNotIn(GATEWAY, _servers(project, host))

    def test_each_host_repairs_missing_values_and_preserves_unrelated_edits_on_uninstall(
        self,
    ):
        for host in HOSTS:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                path = mcp.CONFIG_PATHS[host]
                _put(project, path, _unrelated_config(host))
                self._cli(project, host, "install", GATEWAY, ORCHESTRATOR)
                config = project / path
                if host == "codex":
                    content = config.read_text()
                    edit = content.replace('command = "other"', 'command = "updated"')
                    edit = "\n".join(
                        line
                        for line in edit.split("\n")
                        if not line.startswith("CODEX_PROJECT_ROOT")
                    )
                else:
                    data = json.loads(config.read_text())
                    data["mcpServers"]["third-party"]["command"] = "updated"
                    del data["mcpServers"][GATEWAY]["env"]["CODEX_PROJECT_ROOT"]
                    edit = json.dumps(data)
                _put(project, path, edit)
                drifted = _tree(project)
                self._cli(project, host, "verify", GATEWAY, success=False)
                self.assertEqual(_tree(project), drifted)
                self._cli(project, host, "repair", GATEWAY)
                self._cli(project, host, "verify", GATEWAY, ORCHESTRATOR)
                self._cli(project, host, "uninstall", GATEWAY, ORCHESTRATOR)
                self.assertEqual(
                    _servers(project, host), {"third-party": {"command": "updated"}}
                )
                if host == "codex":
                    self.assertIn("# keep this comment\n", config.read_text())
                else:
                    self.assertTrue(json.loads(config.read_text())["external"])
                uninstalled = _tree(project)
                self._cli(project, host, "uninstall", GATEWAY, ORCHESTRATOR)
                self.assertEqual(_tree(project), uninstalled)

    def test_conflicts_reject_the_entire_request(self):
        for host in HOSTS:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                path = mcp.CONFIG_PATHS[host]
                edit = (
                    f'[mcp_servers.{GATEWAY}]\ncommand = "user-owned"\n'
                    if host == "codex"
                    else json.dumps(
                        {"mcpServers": {GATEWAY: {"command": "user-owned"}}}
                    )
                )
                _put(project, path, edit)
                before = _tree(project)
                for operation in ("install", "adopt", "repair", "uninstall"):
                    self._cli(
                        project, host, operation, GATEWAY, ORCHESTRATOR, success=False
                    )
                    self.assertEqual(_tree(project), before)

    def test_changed_owned_value_is_preserved(self):
        for host in HOSTS:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self._cli(project, host, "install", GATEWAY)
                path = mcp.CONFIG_PATHS[host]
                self.assertEqual(
                    set(_tree(project)),
                    {path, Path(f".codex-workflows/mcp-{host}.json")},
                )
                edit = (
                    (project / path).read_text().replace('"python3"', '"user-command"')
                )
                _put(project, path, edit)
                before = _tree(project)
                for operation in ("repair", "uninstall"):
                    self._cli(project, host, operation, GATEWAY, success=False)
                    self.assertEqual(_tree(project), before)

    def _run_cursor_gateway(self, project, operation):
        argv = [
            "mcp",
            operation,
            "--dest",
            str(project),
            "--host",
            "cursor",
            "--server",
            GATEWAY,
        ]
        with patch.object(sys, "argv", argv):
            return mcp.main()

    def test_concurrent_config_edit_during_install_does_not_grant_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            config = mcp.CONFIG_PATHS["cursor"]
            editor_content = json.dumps(
                {"mcpServers": {GATEWAY: {"command": "python3"}}}
            )
            store = mcp._store

            def edit_before_config_write(project, snapshot, content, **kwargs):
                if snapshot.path == project / config:
                    _put(project, config, editor_content)
                return store(project, snapshot, content, **kwargs)

            with patch.object(mcp, "_store", side_effect=edit_before_config_write):
                self.assertEqual(self._run_cursor_gateway(project, "install"), 1)

            expected = {config: editor_content.encode()}
            self.assertEqual(_tree(project), expected)
            self._cli(project, "cursor", "uninstall", GATEWAY, success=False)
            self.assertEqual(_tree(project), expected)

    def test_editor_creation_at_config_publication_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            config = mcp.CONFIG_PATHS["cursor"]
            editor_content = json.dumps(
                {"mcpServers": {GATEWAY: {"command": "python3"}}}
            )

            def publish_with_editor(publish):
                def publish_file(staged, target):
                    if target == project / config:
                        _put(project, config, editor_content)
                    return publish(staged, target)

                return publish_file

            with (
                patch("os.link", side_effect=publish_with_editor(os.link)),
                patch.object(
                    Path,
                    "replace",
                    autospec=True,
                    side_effect=publish_with_editor(Path.replace),
                ),
            ):
                self.assertEqual(self._run_cursor_gateway(project, "install"), 1)

            expected = {config: editor_content.encode()}
            self.assertEqual(_tree(project), expected)
            self._cli(project, "cursor", "uninstall", GATEWAY, success=False)
            self.assertEqual(_tree(project), expected)

    def test_edit_at_receipt_publication_revokes_only_new_ownership(self):
        config = mcp.CONFIG_PATHS["cursor"]
        receipt = Path(".codex-workflows/mcp-cursor.json")
        for operation, prior_ownership in (
            ("install", False),
            ("install", True),
            ("adopt", False),
            ("adopt", True),
        ):
            with (
                self.subTest(operation=operation, prior_ownership=prior_ownership),
                tempfile.TemporaryDirectory() as directory,
            ):
                project = Path(directory)
                if prior_ownership:
                    self._cli(project, "cursor", "install", ORCHESTRATOR)
                before = _tree(project)
                other = _servers(project, "cursor") if prior_ownership else {}
                if operation == "adopt":
                    entry = owned_mcp_servers(ROOT, project)[GATEWAY]
                    _put(
                        project,
                        config,
                        json.dumps({"mcpServers": {**other, GATEWAY: entry}}),
                    )

                # A subset of the managed entry would be removable if ownership leaked.
                editor_content = json.dumps(
                    {"mcpServers": {**other, GATEWAY: {"command": "python3"}}}
                )

                def publish_with_editor(
                    publish, project=project, editor_content=editor_content
                ):
                    def publish_file(staged, target):
                        if (
                            target == project / receipt
                            and GATEWAY in json.loads(staged.read_text())["servers"]
                        ):
                            _put(project, config, editor_content)
                        return publish(staged, target)

                    return publish_file

                with (
                    patch("os.link", side_effect=publish_with_editor(os.link)),
                    patch.object(
                        Path,
                        "replace",
                        autospec=True,
                        side_effect=publish_with_editor(Path.replace),
                    ),
                ):
                    self.assertEqual(self._run_cursor_gateway(project, operation), 1)

                after = _tree(project)
                self.assertEqual(after[config], editor_content.encode())
                if prior_ownership:
                    self.assertEqual(after[receipt], before[receipt])
                    self._cli(project, "cursor", "verify", ORCHESTRATOR)
                else:
                    self.assertEqual(
                        json.loads(after[receipt]), {"version": 1, "servers": {}}
                    )
                self.assertEqual(set(after), {config, receipt})
                self._cli(project, "cursor", "uninstall", GATEWAY, success=False)
                self.assertEqual(_tree(project), after)

    def test_config_edit_before_ownership_write_blocks_install_and_adopt(self):
        config = mcp.CONFIG_PATHS["cursor"]
        editor_content = json.dumps({"mcpServers": {GATEWAY: {"command": "python3"}}})
        store = mcp._store

        def edit_before_receipt_write(project, snapshot, content, **kwargs):
            if snapshot.path.name == "mcp-cursor.json":
                _put(project, config, editor_content)
            return store(project, snapshot, content, **kwargs)

        for operation in ("install", "adopt"):
            with (
                self.subTest(operation=operation),
                tempfile.TemporaryDirectory() as directory,
            ):
                project = Path(directory)
                if operation == "adopt":
                    entry = owned_mcp_servers(ROOT, project)[GATEWAY]
                    _put(project, config, json.dumps({"mcpServers": {GATEWAY: entry}}))

                with patch.object(mcp, "_store", side_effect=edit_before_receipt_write):
                    self.assertEqual(self._run_cursor_gateway(project, operation), 1)

                expected = {config: editor_content.encode()}
                self.assertEqual(_tree(project), expected)
                self._cli(project, "cursor", "uninstall", GATEWAY, success=False)
                self.assertEqual(_tree(project), expected)

    def test_interrupted_install_requires_adoption_before_verify_or_uninstall(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            config = mcp.CONFIG_PATHS["cursor"]
            store = mcp._store

            def fail_receipt_write(project, snapshot, content, **kwargs):
                if snapshot.path.name == "mcp-cursor.json":
                    raise OSError("interrupted ownership write")
                return store(project, snapshot, content, **kwargs)

            with patch.object(mcp, "_store", side_effect=fail_receipt_write):
                self.assertEqual(self._run_cursor_gateway(project, "install"), 1)

            unmanaged = _tree(project)
            self.assertEqual(set(unmanaged), {config})
            self.assertEqual(
                _servers(project, "cursor")[GATEWAY],
                owned_mcp_servers(ROOT, project)[GATEWAY],
            )
            for operation in ("install", "verify", "repair", "uninstall"):
                self._cli(project, "cursor", operation, GATEWAY, success=False)
                self.assertEqual(_tree(project), unmanaged)
            self._cli(project, "cursor", "adopt", GATEWAY)
            self.assertEqual((project / config).read_bytes(), unmanaged[config])
            self._cli(project, "cursor", "verify", GATEWAY)
            self._cli(project, "cursor", "uninstall", GATEWAY)
            self.assertEqual(_servers(project, "cursor"), {})

    def test_codex_repairs_or_uninstalls_an_empty_generated_env_table(self):
        for operation in ("repair", "uninstall"):
            with (
                self.subTest(operation=operation),
                tempfile.TemporaryDirectory() as directory,
            ):
                project = Path(directory)
                config = mcp.CONFIG_PATHS["codex"]
                unrelated = _unrelated_config("codex")
                _put(project, config, unrelated)
                self._cli(project, "codex", "install", GATEWAY)
                original = (project / config).read_text()
                drifted = "".join(
                    line
                    for line in original.splitlines(keepends=True)
                    if not line.startswith(("CODEX_PROJECT_ROOT", "PYTHONPATH"))
                )
                _put(project, config, drifted)
                self.assertEqual(_servers(project, "codex")[GATEWAY]["env"], {})
                self._cli(project, "codex", operation, GATEWAY)
                self.assertTrue((project / config).read_text().startswith(unrelated))
                if operation == "repair":
                    self._cli(project, "codex", "verify", GATEWAY)
                else:
                    self.assertEqual(
                        _servers(project, "codex"),
                        {"third-party": {"command": "other"}},
                    )

    def test_lossy_json_numbers_are_rejected_without_writes(self):
        for host in ("claude", "cursor"):
            for number in ("1e400", "1e-400", "0.100000000000000000001"):
                with (
                    self.subTest(host=host, number=number),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    project = Path(directory)
                    config = '{"mcpServers":{"third-party":{"timeout":' + number + "}}}"
                    _put(project, mcp.CONFIG_PATHS[host], config)
                    before = _tree(project)
                    result = self._cli(project, host, "install", GATEWAY, success=False)
                    self.assertIn("Cannot preserve JSON number", result.stderr)
                    self.assertEqual(_tree(project), before)

    def test_safe_json_numbers_survive_updates(self):
        for host in ("claude", "cursor"):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                config = '{"mcpServers":{"third-party":{"timeout":0.15,"options":[9007199254740993,-0]}}}'
                _put(project, mcp.CONFIG_PATHS[host], config)
                self._cli(project, host, "install", GATEWAY)
                other = _servers(project, host)["third-party"]
                self.assertEqual(other["timeout"], 0.15)
                self.assertEqual(other["options"][0], 9007199254740993)
                self.assertEqual(str(other["options"][1]), "-0.0")

    def test_simultaneous_installs_preserve_both_registrations(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            ThreadPoolExecutor() as executor,
        ):
            project = Path(directory)
            futures = (
                executor.submit(self._cli, project, "cursor", "install", ORCHESTRATOR),
                executor.submit(self._cli, project, "cursor", "install", GATEWAY),
            )
            for future in futures:
                future.result(timeout=15)
            self._cli(project, "cursor", "verify", GATEWAY, ORCHESTRATOR)

    def test_noncanonical_toml_conflict_keeps_file_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = mcp.CONFIG_PATHS["codex"]
            expected = owned_mcp_servers(ROOT, project)[GATEWAY]
            args = json.dumps(expected["args"])
            env = ", ".join(
                f"{key} = {json.dumps(value)}" for key, value in expected["env"].items()
            )
            entry = (
                f'{GATEWAY} = {{command = "python3", args = {args}, env = {{{env}}}}}'
            )
            _put(project, path, f"[mcp_servers]\n{entry}\n")
            before = _tree(project)
            result = self._cli(project, "codex", "adopt", GATEWAY, success=False)
            self.assertIn("Cannot safely edit", result.stderr)
            self.assertEqual(_tree(project), before)

    def test_malformed_config_and_repeated_host_fail_without_writes(self):
        bad = {
            "claude": '{"mcpServers":null}',
            "codex": "[mcp_servers\n",
            "cursor": '{"mcpServers":{},"mcpServers":{}}',
        }
        for host, invalid in bad.items():
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                _put(project, mcp.CONFIG_PATHS[host], invalid)
                before = _tree(project)
                self._cli(project, host, "install", GATEWAY, success=False)
                self._cli(
                    project,
                    host,
                    "install",
                    GATEWAY,
                    extra=("--host", host),
                    success=False,
                )
                self.assertEqual(_tree(project), before)

    def test_release_launchers_work_from_project_with_existing_gateway_bindings(self):
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            archive = build_release_package(repo_root=ROOT, output_dir=sandbox)
            manifest = json.loads((ROOT / "codex-workflows-plugin.json").read_text())
            self.assertEqual(
                archive.name, f"{manifest['name']}-{manifest['version']}.zip"
            )
            fake_pr = {
                "number": 17,
                "title": "Configured repository",
                "url": "https://github.com/example/demo/pull/17",
                "headRefName": "feature/17",
                "baseRefName": "main",
                "state": "OPEN",
            }
            _put(
                sandbox,
                "bin/gh",
                (
                    "#!/usr/bin/env python3\n"
                    "import sys\n"
                    "assert sys.argv[1:6] == ['pr', 'view', '17', '-R', 'example/demo']\n"
                    f"print({json.dumps(fake_pr)!r})\n"
                ),
            )
            (sandbox / "bin/gh").chmod(0o700)
            release = sandbox / "release 🚀"
            with zipfile.ZipFile(archive) as package:
                package.extractall(release)
            project = sandbox / "project"
            integration_path = ".codex-workflows/integrations.json"
            payload = {
                "schemaVersion": 1,
                "tracker": {"adapter": "local_tracker"},
                "scm": {"adapter": "github", "owner": "example", "repo": "demo"},
                "branchTemplate": "feature/{key}-{slug}",
                "tracking": {"mode": "skipped"},
            }
            _put(project, integration_path, json.dumps(payload, indent=2))
            _put(
                project, integration_path + ".last-good", json.dumps(payload, indent=2)
            )
            before = _tree(project)
            self._cli(
                project, "codex", "install", ORCHESTRATOR, GATEWAY, from_root=release
            )
            self._cli(
                project, "codex", "verify", ORCHESTRATOR, GATEWAY, from_root=release
            )
            servers = _servers(project, "codex")
            self.assertEqual(servers, owned_mcp_servers(release, project))
            self.assertEqual(
                Path(servers[GATEWAY]["env"]["CODEX_PROJECT_ROOT"]), project
            )
            for name, config in servers.items():
                with self.subTest(server=name):
                    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"}]
                    if name == GATEWAY:
                        messages.append(
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "workflow_tracking_status"},
                            }
                        )
                        messages.append(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "scm_get_pull_request",
                                    "arguments": {"ref": "17"},
                                },
                            }
                        )
                    run = subprocess.run(
                        [config["command"], *config["args"]],
                        cwd=project,
                        env={
                            **{
                                key: val
                                for key, val in os.environ.items()
                                if key != "CODEX_WORKFLOWS_CONFIG"
                            },
                            **config["env"],
                            "PATH": f"{sandbox / 'bin'}{os.pathsep}{os.environ['PATH']}",
                        },
                        input="".join(json.dumps(msg) + "\n" for msg in messages),
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    replies = [json.loads(line) for line in run.stdout.splitlines()]
                    self.assertEqual(replies[0]["result"]["serverInfo"]["name"], name)
                    if name == GATEWAY:
                        status = json.loads(replies[1]["result"]["content"][0]["text"])
                        self.assertEqual(
                            status,
                            {
                                "mode": "skipped",
                                "enabled": False,
                                "adapter": "local_tracker",
                            },
                        )
                        pr = json.loads(replies[2]["result"]["content"][0]["text"])
                        self.assertEqual(pr["url"], fake_pr["url"])
            after = _tree(project)
            self.assertEqual({key: after[key] for key in before}, before)


if __name__ == "__main__":
    unittest.main()
