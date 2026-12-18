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
from ticket_flow import (
    belongs_to_branch,
    read_or_restore_binding,
    scoped_branch_item,
    selected_binding,
)

LOG_FILE = "/tmp/codex_hook_debug.log"
_WRITE_TOOLS = frozenset(
    {
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "Write",
        "StrReplace",
        "Edit",
        "MultiEdit",
        "NotebookEdit",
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
    if (
        not decision.is_denied()
        and not decision.reason
        and client.strip().lower() != "cursor"
    ):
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
    arguments = payload or {}
    small = _small_edit_target(event, arguments)
    flow = _evaluate_ticket_flow(event, arguments, small_edit=small)
    if flow.is_denied():
        return flow
    other = _evaluate_other_policies(event, arguments, small_edit=small)
    match other.is_denied():
        case True:
            return other
        case _:
            guidance = (
                f"Project policy permits the bounded edit to {small}. "
                "Use an existing ticket, create a ticket, or continue without one "
                "after the requester chooses."
                if small is not None
                else None
            )
            return PolicyDecision(
                True,
                "\n".join(filter(None, (flow.reason, other.reason, guidance))) or None,
            )


def _small_patch_target(patch: str, maximum: int) -> str | None:
    lines = patch.split("\n")
    headers = tuple(line for line in lines if line.startswith("*** "))
    updates = tuple(
        line.removeprefix("*** Update File: ")
        for line in headers
        if line.startswith("*** Update File: ")
    )
    return (
        updates[0]
        if (
            len(patch.encode("utf-8")) <= maximum
            and patch.startswith("*** Begin Patch\n")
            and patch.rstrip().endswith("*** End Patch")
            and len(updates) == 1
            and headers
            == ("*** Begin Patch", f"*** Update File: {updates[0]}", "*** End Patch")
            and any(line.startswith(("+", "-")) for line in lines[2:-1])
        )
        else None
    )


def _proposed_edit(
    event: CanonicalToolEvent, payload: dict[str, Any], limit: int
) -> str | None:
    arguments = _arguments(payload)
    match (event.client, event.tool_name):
        case ("codex", "apply_patch"):
            patch = arguments.get("command")
            return _small_patch_target(patch, limit) if isinstance(patch, str) else None
        case ("claude", "Edit"):
            old, new = arguments.get("old_string"), arguments.get("new_string")
            return (
                event.file_path or arguments.get("file_path")
                if isinstance(old, str)
                and old
                and isinstance(new, str)
                and old != new
                and arguments.get("replace_all", False) is False
                and len(old.encode()) + len(new.encode()) <= limit
                else None
            )
        case _:
            return None


def _small_edit_target(
    event: CanonicalToolEvent, payload: dict[str, Any]
) -> str | None:
    if event.tool_name not in {"apply_patch", "Edit"} or not event.branch:
        return None
    try:
        root = Path(event.workspace_root).resolve()
        config = load_config(root)
        flow = config.tracker.get("ticketFlow", {})
        policy = flow.get("smallEdit", {})
        if (
            flow.get("enabled") is not True
            or policy.get("mode") != "allow"
            or event.branch != flow.get("baseBranch", "main")
        ):
            return None
        if (
            read_or_restore_binding(root) not in (None, "null")
            or (root / ".harness" / "settings.json").exists()
        ):
            return None
        proposed = _proposed_edit(event, payload, policy["maxBytes"])
        if (
            not isinstance(proposed, str)
            or not proposed
            or ".." in Path(proposed).parts
        ):
            return None
        cwd = Path(payload.get("tool_cwd") or payload.get("cwd") or root)
        unresolved = Path(os.path.abspath(root / cwd / proposed))
        target = unresolved.resolve()
        allowed = tuple((root / path).resolve() for path in policy["paths"])
        if (
            target != unresolved
            or not target.is_relative_to(root)
            or not target.is_file()
            or not any(
                path.is_relative_to(root) and target.is_relative_to(path)
                for path in allowed
            )
        ):
            return None
        tracked = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "ls-files",
                "-v",
                "--error-unmatch",
                "--",
                str(target.relative_to(root)),
            ],
            cwd=root,
            capture_output=True,
            timeout=5,
            check=False,
        )
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=root,
            capture_output=True,
            timeout=5,
            check=False,
        )
        return (
            str(target)
            if tracked.returncode == 0
            and tracked.stdout.startswith(b"H ")
            and status.returncode == 0
            and not status.stdout
            else None
        )
    except (
        IntegrationError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ):
        return None


def _evaluate_other_policies(
    event: CanonicalToolEvent,
    payload: dict[str, Any] | None = None,
    *,
    small_edit: str | None = None,
) -> PolicyDecision:
    command = event.command or ""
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
        return checkout_decision

    normalized = _normalized_tool_name(event.tool_name)
    if normalized == "tracker_transition_work_item":
        arguments = _arguments(payload or {})
        if arguments.get("state") == "done":
            return _evaluate_completion(event, arguments.get("ref"))
        return PolicyDecision.allow()

    if event.tool_name in _WRITE_TOOLS and small_edit is None:
        return _evaluate_work_context(event)
    return PolicyDecision.allow()


def _evaluate_ticket_flow(
    event: CanonicalToolEvent,
    payload: dict[str, Any],
    *,
    small_edit: str | None = None,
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
        "cwd": payload.get("cwd") or event.workspace_root,
        "tool_input": arguments,
    }
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).parent / "ticket-flow" / "codex-workflow.py"),
                "pre",
                *(("--small-edit", small_edit) if small_edit is not None else ()),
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
                "WORKFLOW_SCOPE_MODE": str(options.get("scopeMode", "block")),
            },
        )
        return (
            PolicyDecision(True, result.stderr.strip() or None)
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
        scoped = scoped_branch_item(
            Path(event.workspace_root), config.tracker, event.branch, tracker
        )
        item = (
            scoped
            if scoped is not None
            else _legacy_work_item(event, config.tracker, tracker)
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
    except KeyError as exc:
        return PolicyDecision.deny(
            f"Workflow integration setup is incomplete. Restore the configured tracker settings ({exc})."
        )
    except (OSError, ValueError) as exc:
        return PolicyDecision.deny(
            f"Workflow policy could not validate the current work item: {exc}"
        )


def _legacy_work_item(
    event: CanonicalToolEvent, tracker_config: dict[str, Any], tracker
):
    key = tracker.resolve_branch_key(event.branch)
    if not key:
        raise IntegrationError(
            "branch_unmapped",
            "Branch does not match the configured work-item convention. Use an existing ticket or create one.",
        )
    branch_item = tracker.get_work_item(_provider_ref(tracker_config, key))
    selected = _selected_ticket(event)
    match selected:
        case "":
            raise IntegrationError(
                "binding_invalid",
                "The branch ticket binding is invalid. Restore a verified ticket record.",
            )
        case None:
            return branch_item
        case _:
            item = tracker.get_work_item(_provider_ref(tracker_config, selected))
            if not belongs_to_branch(item, branch_item):
                raise IntegrationError(
                    "ticket_unrelated",
                    "The selected ticket is not associated with this branch.",
                )
            return item


def _validate_checkout_convention(command: str, project_root: str) -> PolicyDecision:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if not any(token in {"checkout", "switch"} for token in tokens):
        return PolicyDecision.allow()
    target = ""
    for flag in ("-b", "-B", "-c", "-C", "--create", "--force-create"):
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
        result = subprocess.run(
            (
                sys.executable,
                str(Path(__file__).parent / "ticket-flow" / "ticket-flow.py"),
                "check-branch",
                target,
            ),
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return PolicyDecision(
            result.returncode == 0,
            result.stderr.strip()
            or (
                "The branch naming policy could not verify the requested name."
                if result.returncode
                else None
            ),
        )
    except IntegrationError as exc:
        return PolicyDecision.deny(
            f"Workflow integration unavailable ({exc.code}): {exc}"
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return PolicyDecision.deny(
            f"Workflow policy could not validate the branch convention: {exc}"
        )


def _evaluate_completion(event: CanonicalToolEvent, ref: object) -> PolicyDecision:
    try:
        config = load_config(Path(event.workspace_root))
        if not config.tracking_enabled:
            return PolicyDecision.allow()
        tracker = tracker_adapter(config.tracker)
        match ref:
            case str(target) if target.strip():
                item = tracker.get_work_item(_provider_ref(config.tracker, target))
            case _:
                return PolicyDecision.deny(
                    "Cannot complete a work item without its tracker reference."
                )
        scoped = scoped_branch_item(
            Path(event.workspace_root), config.tracker, event.branch, tracker
        )
        if scoped is not None:
            if item.id != scoped.id:
                return PolicyDecision.deny(
                    f"Work item {item.key} is not the ticket selected for this branch."
                )
        else:
            legacy = _check_legacy_completion(event, config.tracker, tracker, item)
            if legacy.is_denied():
                return legacy
        kinds = {
            _artifact_kind(artifact.kind)
            for artifact in tracker.list_artifacts(item.id)
        }
        missing = {"resolution_report", "verification", "pull_request"} - kinds
        if missing:
            return PolicyDecision.deny(
                f"Cannot mark {item.key} done; missing artifacts: {', '.join(sorted(missing))}."
            )
        from policy.parent_completion import check_parent_completion

        return check_parent_completion(tracker, item)
    except IntegrationError as exc:
        return PolicyDecision.deny(
            f"Workflow integration unavailable ({exc.code}): {exc}"
        )
    except KeyError as exc:
        return PolicyDecision.deny(
            f"Workflow integration setup is incomplete. Restore the configured tracker settings ({exc})."
        )
    except (OSError, subprocess.SubprocessError) as error:
        return PolicyDecision.deny(f"Could not recover the ticket binding: {error}")


def _check_legacy_completion(
    event: CanonicalToolEvent, tracker_config: dict[str, Any], tracker, item
) -> PolicyDecision:
    key = tracker.resolve_branch_key(event.branch)
    if not key:
        return PolicyDecision.deny(
            "Cannot complete a work item without a mapped ticket branch."
        )
    branch_item = tracker.get_work_item(_provider_ref(tracker_config, key))
    match (
        belongs_to_branch(item, branch_item),
        item.id == branch_item.id,
        _selected_ticket(event),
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
        case _:
            return PolicyDecision.allow()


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
    call = payload.get("toolCall") or payload.get("tool_call") or {}
    arguments = (
        payload.get("tool_input")
        or payload.get("toolInput")
        or payload.get("arguments")
        or payload.get("args")
        or (call.get("args") or call.get("input") if isinstance(call, dict) else None)
    )
    return arguments if isinstance(arguments, dict) else {}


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
