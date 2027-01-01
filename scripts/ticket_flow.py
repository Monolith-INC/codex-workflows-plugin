"""Provider-neutral decisions for associating work items with a branch."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

if __package__:
    from .integrations.config import load_config
    from .integrations.contracts import IntegrationError, WorkItem
    from .integrations.tracker_bindings import read_tracker_item
    from .ticket_flow_associations import (
        REGISTRY,
        Association,
        Identity,
        label,
        registry,
    )
else:
    from integrations.config import load_config
    from integrations.contracts import IntegrationError, WorkItem
    from integrations.tracker_bindings import read_tracker_item
    from ticket_flow_associations import (
        REGISTRY,
        Association,
        Identity,
        label,
        registry,
    )


STATE = "workflow.ticketFlow"
LAST_GOOD_STATE = "workflow.ticketFlowLastGood"
INVALID_STATE = "workflow.ticketFlowInvalid"
COMBINED_STATE = "workflow.combinedDeliveries"
PAUSE_STATE = "workflow.ticketFlowPause"
TICKET_RECORDS = "workflow.ticketFlowRecords"
PAUSE_RECORDS = "workflow.ticketFlowPauseRecords"


def source_branch(repo: Path) -> str:
    """Return the configured source branch, with a default for unconfigured projects."""
    try:
        config = load_config(repo)
    except IntegrationError as error:
        if error.code == "not_configured":
            return "main"
        raise OSError(
            f"Could not recover the source-branch configuration: {error}"
        ) from error
    options = config.tracker.get("ticketFlow", {})
    return (
        str(options.get("baseBranch", "main")) if isinstance(options, dict) else "main"
    )


def belongs_to_branch(item: WorkItem, branch_item: WorkItem) -> bool:
    """Accept the branch item or a directly related child by provider identity."""
    return bool(item.id and branch_item.id) and (
        item.id == branch_item.id or item.parent_id == branch_item.id
    )


def selected_binding(value: Any, branch: str) -> str | None:
    """Return the selected key, None for an unselected record, or empty for invalid state."""
    match value:
        case None:
            return None
        case {"branch": str(name), "merge": str(merge), "tip": str(tip)} as record if (
            name == branch
        ):
            match (merge, tip):
                case ("", ""):
                    valid_delivery = True
                case (str(left), str(right)):
                    valid_delivery = bool(
                        re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", left)
                        and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", right)
                    )
            item = record.get("work_item", "")
            if (
                not valid_delivery
                or not isinstance(item, str)
                or (item and not re.fullmatch(r"(?:[A-Z][A-Z0-9]*-)?[0-9]+", item))
            ):
                return ""
            return item or None
        case _:
            return ""


def _valid_active_binding(raw: str) -> bool:
    try:
        value = json.loads(raw)
        match value:
            case {"branch": str(branch)} if branch:
                return selected_binding(value, branch) != ""
            case _:
                return False
    except ValueError:
        return False


def _git_config(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "config", "--local", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def local_associations(repo: Path) -> tuple[Association, ...]:
    """Read the existing repository association registry."""
    result = _git_config(repo, "--get", REGISTRY)
    match result.returncode:
        case 0:
            return registry(result.stdout)
        case 1:
            return ()
        case _:
            raise OSError(
                result.stderr.strip() or "Cannot read scoped branch associations."
            )


def tracker_scope(repo: Path, tracker: dict) -> tuple[str, str]:
    """Resolve the configured adapter and scope before contacting the tracker."""
    adapter = label(tracker["adapter"])
    scope = tracker.get("scope")
    if scope in (None, "", "auto") and adapter == "local_tracker":
        root = Path(tracker.get("root", ".local-tracker"))
        scope = str((repo / root).resolve().relative_to(repo))
    if scope in (None, "", "auto"):
        raise IntegrationError(
            "invalid_config",
            "Configure an explicit tracker scope for branch associations.",
        )
    return adapter, label(scope)


def scoped_branch_item(
    repo: Path, tracker: dict, branch: str, adapter: Any, *, recover: bool = True
) -> WorkItem | None:
    """Read the exact selected item for registered work, with a legacy unscoped fallback."""
    rows = tuple(
        row for row in local_associations(repo) if row.branch == f"refs/heads/{branch}"
    )
    options = tracker.get("ticketFlow", {})
    match rows:
        case () if not options.get("enabled"):
            return None
        case (row,):
            return _verified_branch_item(repo, tracker, branch, adapter, row, recover)
        case _:
            raise IntegrationError(
                "branch_not_verified",
                "Resume or reconcile the scoped branch association.",
            )


def _verified_branch_item(
    repo: Path,
    tracker: dict,
    branch: str,
    adapter: Any,
    row: Association,
    recover: bool,
) -> WorkItem:
    scope = tracker_scope(repo, tracker)
    repository = tracker.get("ticketFlow", {}).get("associationRepository")
    if scope != (row.primary.tracker, row.primary.scope) or (
        repository is not None and repository != row.repository
    ):
        raise IntegrationError(
            "branch_not_verified",
            "The configured tracker differs from the scoped branch association.",
        )
    raw = read_or_restore_binding(repo, recover=recover)
    binding = json.loads(raw) if raw is not None else None
    selected = selected_binding(binding, branch)
    if binding is None or selected == "":
        raise IntegrationError(
            "branch_not_verified",
            "Resume the current branch to restore its selected ticket.",
        )
    item = read_tracker_item(adapter, selected or row.primary.item)
    actual = Identity(*scope, item.id)
    if actual != row.primary and (
        selected is None
        or actual not in row.related
        or item.parent_id != row.primary.item
    ):
        raise IntegrationError(
            "branch_not_verified",
            "The selected tracker item differs from the scoped branch association.",
        )
    return item


def _preserve_or_restore(
    repo: Path, raw: str, *args: str
) -> subprocess.CompletedProcess[str]:
    current = _git_config(repo, "--get", "workflow.ticketFlow")
    if current.returncode != 0 or current.stdout.removesuffix("\n") != raw:
        raise OSError(
            "The ticket binding changed during recovery; retry with the current record."
        )
    result = _git_config(repo, *args)
    if result.returncode:
        raise OSError(result.stderr.strip() or "Cannot restore the ticket binding.")
    return result


def read_or_restore_binding(repo: Path, *, recover: bool = True) -> str | None:
    """Restore a valid active binding when its current Git record is corrupt."""
    primary = _git_config(repo, "--get", "workflow.ticketFlow")
    if primary.returncode == 1:
        return None
    if primary.returncode != 0:
        raise OSError(primary.stderr.strip() or "Cannot read the ticket binding.")
    raw = primary.stdout.removesuffix("\n")
    if not recover or raw == "null" or _valid_active_binding(raw):
        return raw
    backup = _git_config(repo, "--get", "workflow.ticketFlowLastGood")
    if backup.returncode != 0 or not _valid_active_binding(backup.stdout):
        return raw
    saved = json.loads(backup.stdout)
    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if branch.returncode or branch.stdout.strip() not in {
        source_branch(repo),
        saved["branch"],
    }:
        return raw
    _preserve_or_restore(repo, raw, "--add", "workflow.ticketFlowInvalid", raw)
    _preserve_or_restore(repo, raw, "workflow.ticketFlow", backup.stdout.strip())
    return backup.stdout.strip()
