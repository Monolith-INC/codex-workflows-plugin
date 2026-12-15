from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from host_adapters import (
    format_antigravity_decision,
    format_claude_decision,
    format_codex_decision,
    format_cursor_decision,
    format_gemini_decision,
    parse_antigravity_payload,
    parse_claude_payload,
    parse_codex_payload,
    parse_cursor_payload,
    parse_gemini_payload,
)
from integrations.adapters import tracker_adapter
from integrations.config import load_config
from integrations.contracts import IntegrationError
from policy import CanonicalToolEvent, PolicyDecision
from policy.git_branch_guard import evaluate_git_branch_guard
from policy.git_stack_merge_guard import evaluate_git_stack_merge_guard
from ticket_flow import belongs_to_branch, read_or_restore_binding, selected_binding

LOG_FILE = "/tmp/codex_hook_debug.log"
_WRITE_TOOLS = frozenset(
    {
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "Write",
        "StrReplace",
        "Edit",
        "Delete",
        "delete_file",
        "delete",
        "apply_patch",
    }
)
_MUTATING_GIT = frozenset(
    {
        "commit",
        "push",
        "merge",
        "rebase",
        "pull",
        "cherry-pick",
        "revert",
        "reset",
        "stash",
        "tag",
    }
)

AdapterFormatter = Callable[[PolicyDecision], dict[str, Any]]


def log_debug(message: str) -> None:
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as file:
            file.write(f"{datetime.now(timezone.utc).isoformat()} - {message}\n")
    except OSError:
        pass


def get_project_root() -> str:
    for key in ("CURSOR_PROJECT_DIR", "CODEX_PROJECT_ROOT", "CLAUDE_PROJECT_DIR"):
        value = os.environ.get(key, "").strip()
        if value and os.path.isdir(value):
            return value
    cwd = os.getcwd()
    while cwd != os.path.dirname(cwd):
        if os.path.exists(os.path.join(cwd, ".git")):
            return cwd
        cwd = os.path.dirname(cwd)
    return os.getcwd()


def current_branch(project_root: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", project_root, "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def select_adapter(client: str) -> tuple[Callable[..., Any], AdapterFormatter]:
    normalized = client.strip().lower()
    if normalized == "gemini":
        return parse_gemini_payload, format_gemini_decision
    if normalized in {"antigravity", "antigravity-cli"}:
        return parse_antigravity_payload, format_antigravity_decision
    if normalized == "claude":
        return parse_claude_payload, format_claude_decision
    if normalized == "cursor":
        return parse_cursor_payload, format_cursor_decision
    return parse_codex_payload, format_codex_decision


def emit_decision(client: str, decision: PolicyDecision) -> None:
    if not decision.is_denied() and client.strip().lower() != "cursor":
        return
    _, formatter = select_adapter(client)
    print(json.dumps(formatter(decision)))


def run(client: str, input_data: dict[str, Any]) -> int:
    project_root = get_project_root()
    parser, _ = select_adapter(client)
    event = parser(input_data, project_root=project_root)
    event = CanonicalToolEvent(
        **{**event.__dict__, "branch": current_branch(project_root)}
    )
    decision = evaluate_event(event, input_data)
    if decision.is_denied():
        log_debug(f"DENIED: {decision.reason}")
    emit_decision(client, decision)
    return 0


def evaluate_event(
    event: CanonicalToolEvent, payload: dict[str, Any] | None = None
) -> PolicyDecision:
    command = event.command or ""
    flow_decision = _evaluate_ticket_flow(event, payload or {})
    if flow_decision.is_denied():
        return flow_decision
    if event.tool_name in {"run_command", "run_shell_command", "Shell", "Bash"}:
        branch_decision = evaluate_git_branch_guard(command, event.workspace_root)
        if branch_decision.is_denied():
            return branch_decision
        stack_decision = evaluate_git_stack_merge_guard(command, event.workspace_root)
        if stack_decision.is_denied():
            return stack_decision
        checkout_decision = _validate_checkout_convention(command, event.workspace_root)
        if checkout_decision.is_denied():
            return checkout_decision
        if _is_mutating_git(command) or _is_shell_write(command):
            return _evaluate_work_context(event)
        return PolicyDecision.allow()

    normalized = _normalized_tool_name(event.tool_name)
    if normalized == "tracker_transition_work_item":
        arguments = _arguments(payload or {})
        if arguments.get("state") == "done":
            return _evaluate_completion(event, arguments.get("ref"))
        return PolicyDecision.allow()

    if event.tool_name in _WRITE_TOOLS:
        return _evaluate_work_context(event)
    return PolicyDecision.allow()


def _evaluate_ticket_flow(
    event: CanonicalToolEvent, payload: dict[str, Any]
) -> PolicyDecision:
    try:
        config = load_config(Path(event.workspace_root))
    except IntegrationError as error:
        return (
            PolicyDecision.allow()
            if error.code == "not_configured"
            else PolicyDecision.deny(
                f"Ticket-flow configuration is unavailable: {error}"
            )
        )
    options = config.tracker.get("ticketFlow")
    if not isinstance(options, dict) or options.get("enabled") is not True:
        return PolicyDecision.allow()
    plan_paths = options.get("planPaths", [])
    if not isinstance(plan_paths, list) or any(
        not isinstance(path, str)
        or not path
        or os.path.isabs(path)
        or ".." in Path(path).parts
        or os.pathsep in path
        for path in plan_paths
    ):
        return PolicyDecision.deny(
            "Ticket-flow plan paths must be relative directories."
        )
    if event.client not in {"codex", "claude"}:
        return PolicyDecision.deny(
            "Ticket-flow enforcement is not available for this host."
        )
    arguments = _arguments(payload)
    match event.tool_name:
        case "run_command" | "run_shell_command" | "Shell" | "Bash":
            name = "Bash"
            arguments = {
                **arguments,
                "command": event.command or arguments.get("command", ""),
            }
        case "apply_patch":
            name = "apply_patch"
        case name if name in _WRITE_TOOLS:
            name = "Write"
            path = (
                event.file_path
                or arguments.get("file_path")
                or arguments.get("notebook_path")
            )
            if not isinstance(path, str) or not path:
                return PolicyDecision.deny(
                    "Ticket-flow safeguard cannot identify the edited file."
                )
            arguments = {**arguments, "file_path": path}
        case _:
            return PolicyDecision.allow()
    event_payload = {
        **payload,
        "tool_name": name,
        "cwd": event.workspace_root,
        "tool_input": arguments,
    }
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).parent / "ticket-flow" / "codex-workflow.py"),
                "pre",
            ],
            input=json.dumps(event_payload),
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env={
                **os.environ,
                "CODEX_PROJECT_ROOT": event.workspace_root,
                "WORKFLOW_PLAN_PATHS": os.pathsep.join(plan_paths),
                "WORKFLOW_BASE_BRANCH": str(options.get("baseBranch", "main")),
            },
        )
        return (
            PolicyDecision.allow()
            if result.returncode == 0
            else PolicyDecision.deny(
                result.stderr.strip()
                or "Ticket-flow safeguard could not verify the action."
            )
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return PolicyDecision.deny(f"Ticket-flow safeguard is unavailable: {exc}")


def _evaluate_work_context(event: CanonicalToolEvent) -> PolicyDecision:
    if _is_bootstrap_or_repair(event.command):
        return PolicyDecision.allow()
    try:
        config = load_config(Path(event.workspace_root))
        if not config.tracking_enabled:
            return PolicyDecision.allow()
        if not event.branch:
            return PolicyDecision.deny(
                "A ticket branch is required before governed changes."
            )
        tracker = tracker_adapter(config.tracker)
        key = tracker.resolve_branch_key(event.branch)
        if not key:
            return PolicyDecision.deny(
                "Branch does not match the configured work-item convention and cannot be mapped to a tracker item."
            )
        branch_item = tracker.get_work_item(_provider_ref(config.tracker, key))
        selected = _selected_ticket(event)
        if selected == "":
            return PolicyDecision.deny(
                "The branch ticket binding is invalid. Run `git config --local --get workflow.ticketFlow` and restore a verified ticket record."
            )
        item = (
            tracker.get_work_item(_provider_ref(config.tracker, selected))
            if selected
            else branch_item
        )
        if not belongs_to_branch(item, branch_item):
            return PolicyDecision.deny(
                "The selected ticket is not associated with this branch."
            )
        if item.state.value != "in_progress":
            return PolicyDecision.deny(
                f"Work item {item.key} must be in progress before code changes are allowed."
            )
        kinds = {
            _artifact_kind(artifact.kind)
            for artifact in tracker.list_artifacts(item.id)
        }
        if not (
            {
                "spec",
                "tech_spec",
                "tech-spec",
                "design_doc",
                "design-doc",
                "implementation_plan",
                "implementation-plan",
                "bugfix_spec",
                "bugfix-spec",
            }
            & kinds
        ):
            return PolicyDecision.deny(
                f"Work item {item.key} has no accepted specification artifact."
            )
        return PolicyDecision.allow()
    except IntegrationError as exc:
        return PolicyDecision.deny(
            f"Workflow integration unavailable ({exc.code}): {exc}"
        )
    except (OSError, ValueError) as exc:
        return PolicyDecision.deny(
            f"Workflow policy could not validate the current work item: {exc}"
        )


def _validate_checkout_convention(command: str, project_root: str) -> PolicyDecision:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if not any(token in {"checkout", "switch"} for token in tokens):
        return PolicyDecision.allow()
    target = ""
    for flag in ("-b", "-B", "-c", "-C", "--create"):
        if flag in tokens:
            index = tokens.index(flag)
            if index + 1 < len(tokens):
                target = tokens[index + 1]
                break
    if not target:
        return PolicyDecision.allow()
    try:
        config = load_config(Path(project_root))
        if not config.tracking_enabled:
            return PolicyDecision.allow()
        tracker = tracker_adapter(config.tracker)
        if not tracker.resolve_branch_key(target):
            return PolicyDecision.deny(
                "Branch does not match the convention selected during workflow bootstrap."
            )
    except IntegrationError as exc:
        return PolicyDecision.deny(
            f"Workflow integration unavailable ({exc.code}): {exc}"
        )
    except (OSError, ValueError) as exc:
        return PolicyDecision.deny(
            f"Workflow policy could not validate the branch convention: {exc}"
        )
    return PolicyDecision.allow()


def _evaluate_completion(event: CanonicalToolEvent, ref: object) -> PolicyDecision:
    try:
        config = load_config(Path(event.workspace_root))
        if not config.tracking_enabled:
            return PolicyDecision.allow()
        tracker = tracker_adapter(config.tracker)
        key = tracker.resolve_branch_key(event.branch)
        if not key:
            return PolicyDecision.deny(
                "Cannot complete a work item without a mapped ticket branch."
            )
        match ref:
            case str(target) if target.strip():
                item = tracker.get_work_item(_provider_ref(config.tracker, target))
            case _:
                return PolicyDecision.deny(
                    "Cannot complete a work item without its tracker reference."
                )
        branch_item = tracker.get_work_item(_provider_ref(config.tracker, key))
        selected = _selected_ticket(event)
        match (
            belongs_to_branch(item, branch_item),
            item.id == branch_item.id,
            selected,
        ):
            case (_, _, ""):
                return PolicyDecision.deny(
                    "The branch ticket binding is invalid. Run `git config --local --get workflow.ticketFlow` and restore a verified ticket record."
                )
            case (False, _, _):
                return PolicyDecision.deny(
                    f"Work item {item.key} is not the branch item or its direct child."
                )
            case (True, _, str(bound)) if bound != item.key:
                return PolicyDecision.deny(
                    f"Work item {item.key} is not the ticket selected for this branch."
                )
            case (True, False, None):
                return PolicyDecision.deny(
                    f"Work item {item.key} is not the ticket selected for this branch."
                )
        kinds = {
            _artifact_kind(artifact.kind)
            for artifact in tracker.list_artifacts(item.id)
        }
        missing = {"resolution_report", "verification", "pull_request"} - kinds
        if missing:
            return PolicyDecision.deny(
                f"Cannot mark {item.key} done; missing artifacts: {', '.join(sorted(missing))}."
            )
        return PolicyDecision.allow()
    except IntegrationError as exc:
        return PolicyDecision.deny(
            f"Workflow integration unavailable ({exc.code}): {exc}"
        )
    except (OSError, subprocess.SubprocessError) as error:
        return PolicyDecision.deny(f"Could not recover the ticket binding: {error}")


def _selected_ticket(event: CanonicalToolEvent) -> str | None:
    try:
        raw = read_or_restore_binding(Path(event.workspace_root))
        return (
            selected_binding(json.loads(raw), event.branch) if raw is not None else None
        )
    except ValueError:
        return ""


def _provider_ref(tracker_config: dict[str, Any], key: str) -> str:
    if tracker_config.get("adapter") == "azure_devops" and key.lower().startswith(
        "ab-"
    ):
        return key[3:]
    return key


def _artifact_kind(kind: str) -> str:
    normalized = str(kind).strip().lower().replace("-", "_").replace(" ", "_")
    return {
        "pr": "pull_request",
        "pullrequest": "pull_request",
        "resolution": "resolution_report",
        "verification_report": "verification",
        "technical_specification": "tech-spec",
    }.get(normalized, normalized)


def _arguments(payload: dict[str, Any]) -> dict[str, Any]:
    return (
        payload.get("tool_input")
        or payload.get("toolInput")
        or payload.get("arguments")
        or payload.get("args")
        or {}
    )


def _normalized_tool_name(name: str) -> str:
    return name.rsplit("__", 1)[-1].rsplit("/", 1)[-1]


def _is_mutating_git(command: str) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for index, token in enumerate(tokens):
        if token == "git" and index + 1 < len(tokens):
            return tokens[index + 1] in _MUTATING_GIT
    return False


def _is_shell_write(command: str) -> bool:
    return any(
        token in command for token in (">", ">>", "tee ", "sed -i", "apply_patch")
    )


def _is_bootstrap_or_repair(command: str | None) -> bool:
    text = command or ""
    return (
        "scripts.installer.bootstrap" in text
        or "install.sh" in text
        or "workflow-integrations" in text
    )
