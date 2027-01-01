"""Pure validation of requirement coverage by a Story's exact child tasks."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Sequence
from hashlib import sha256

from integrations.contracts import (
    ArtifactRef,
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from integrations.markdown_record import parse_header
from policy.events import PolicyDecision

_REQUIREMENT = re.compile(r"^\s*(?:[-*]\s+)?([A-Z][A-Z0-9-]+-[0-9]+)\s*:")
_REVISION = re.compile(r"^sha256:[a-f0-9]{64}$")
DEFAULT_CHECKPOINT_KINDS = {
    "activation": "workflow-activation-checkpoint",
    "ready": "workflow-ready-checkpoint",
    "start": "workflow-start-checkpoint",
    "delivery": "workflow-delivery-checkpoint",
    "readyTitle": "Story Ready evidence",
    "startTitle": "Implementation start evidence",
}


REQUIRED_SPEC_KINDS = ("requirements", "implementation-plan", "tech-spec")


def plan_section(content: str, heading: str) -> str:
    match = re.search(
        rf"(?ms)^## {re.escape(heading)}[ \t]*\r?\n(.*?)(?=^## |\Z)", content
    )
    return match[1] if match else ""


def plan_file_inventory(content: str) -> tuple[tuple[str, str], ...]:
    return tuple(
        (path.strip(), action)
        for action, path in re.findall(
            r"(?m)^- (create|modify|delete): ([^\r\n]+)$",
            plan_section(content, "File Inventory"),
        )
    )


def plan_requirement_coverage(content: str) -> tuple[tuple[str, str], ...]:
    """Read exact native requirement/Task references, never infer from prose."""
    return tuple(
        (requirement, task)
        for requirement, task in re.findall(
            r"(?m)^- ([A-Z][A-Z0-9-]+-[0-9]+): ([^\s]+)[ \t]*$",
            plan_section(content, "Requirement Coverage"),
        )
    )


def plan_input_revisions(content: str) -> dict[str, str]:
    entries = re.findall(
        r"(?m)^- (requirements|tech-spec): (sha256:[a-f0-9]{64})[ \t]*$",
        plan_section(content, "Planning Inputs"),
    )
    return dict(entries) if len(entries) == len({kind for kind, _ in entries}) else {}


def requirement_ids(content: str) -> tuple[str, ...]:
    return tuple(
        match.group(1)
        for line in content.splitlines()
        if (match := _REQUIREMENT.match(line))
    )


def inventory_decision(files: Sequence[tuple[str, str]]) -> PolicyDecision:
    """Require a nonempty, unique, confined file inventory."""
    paths = tuple(path for path, _ in files)
    if any(re.search(r"\s[—–]\s", path) for path in paths):
        return PolicyDecision.deny(
            "File Inventory must contain exact paths only. Move inline descriptions "
            "outside the inventory and refine the same implementation plan."
        )
    valid = all(
        path.strip()
        and not path.startswith(("/", "\\"))
        and not re.match(r"^[A-Za-z]:", path)
        and not any(part in (".", "..", ".git") for part in re.split(r"[/\\]", path))
        and not any(char in path for char in "\r\n\0")
        and action in ("create", "modify", "delete")
        for path, action in files
    )
    normalized = tuple(posixpath.normpath(path) for path in paths)
    match (bool(files), valid, len(normalized) == len(set(normalized))):
        case (True, True, True):
            return PolicyDecision.allow()
        case _:
            return PolicyDecision.deny(
                "Supply a nonempty, unique, project-relative file inventory."
            )


def artifact_content(artifact: ArtifactRef) -> str | None:
    data = artifact.provider_data
    nested = data.get("provider_data")
    direct = data.get("content")
    content = (
        direct
        if isinstance(direct, str)
        else (nested.get("content") if isinstance(nested, dict) else None)
    )
    return content if isinstance(content, str) else None


def required_artifacts_decision(
    artifacts: Sequence[ArtifactRef], revisions: dict[str, str]
) -> PolicyDecision:
    """Validate the exact three named specifications and their content digests."""
    kinds = REQUIRED_SPEC_KINDS
    matches = tuple(
        tuple(
            a for a in artifacts if a.kind == kind and a.revision == revisions.get(kind)
        )
        for kind in kinds
    )
    match all(len(group) == 1 for group in matches):
        case False:
            return PolicyDecision.deny(
                "A required specification is missing or ambiguous."
            )
        case True:
            contents = tuple(artifact_content(group[0]) for group in matches)
            return (
                PolicyDecision.allow()
                if all(
                    bool(content and content.strip())
                    and bool(group[0].title.strip())
                    and "sha256:" + sha256(content.encode()).hexdigest()
                    == revisions.get(kind)
                    for kind, content, group in zip(
                        kinds, contents, matches, strict=True
                    )
                )
                else PolicyDecision.deny(
                    "A specification's content does not match its revision."
                )
            )


def task_role(child: WorkItem) -> str | None:
    """Read the native Task role from its leading metadata, not its title."""
    header = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", child.description, re.S)
    if header is None:
        return (
            None if child.description.startswith(("---\n", "---\r\n")) else "delivery"
        )
    try:
        metadata = parse_header(header.group(1))
    except IntegrationError:
        return None
    role = metadata.get("task_role", "delivery")
    match role:
        case "delivery" | "staging" | "review" | "breakdown":
            return role
        case _:
            return None


def coverage_decision(
    story_id: str,
    requirements: str,
    children: Sequence[WorkItem],
    coverage: Sequence[tuple[str, str]],
) -> PolicyDecision:
    """Require all requirements and delivery Tasks; keep operational Tasks visible."""
    ids = requirement_ids(requirements)
    tasks = tuple(child.id for child in children)
    roles = tuple((child, task_role(child)) for child in children)
    delivery_tasks = tuple(child.id for child, role in roles if role == "delivery")
    operational_valid = all(
        role is not None and (role != "breakdown" or child.state == LogicalState.DONE)
        for child, role in roles
    )
    mapped_requirements = tuple(requirement for requirement, _ in coverage)
    mapped_tasks = tuple(task for _, task in coverage)
    match (
        bool(ids),
        len(ids) == len(set(ids)),
        bool(children),
        len(tasks) == len(set(tasks)),
        all(
            child.kind == WorkItemKind.TASK and child.parent_id == story_id and child.id
            for child in children
        ),
        set(ids) == set(mapped_requirements),
        bool(delivery_tasks),
        operational_valid,
        set(delivery_tasks) == set(mapped_tasks),
    ):
        case (True, True, True, True, True, True, True, True, True):
            return PolicyDecision.allow()
        case _:
            return PolicyDecision.deny(
                "Map every named requirement to the exact Story's delivery Tasks. "
                "Operational Tasks require explicit roles; Breakdown must be Done."
            )


def valid_activity(
    story: WorkItem, artifact: ArtifactRef, kinds: dict[str, str]
) -> bool:
    content = artifact_content(artifact)
    try:
        record = json.loads(content) if content is not None else None
    except ValueError:
        return False
    return (
        artifact.kind == kinds["activation"]
        and bool(_REVISION.fullmatch(artifact.revision))
        and isinstance(record, dict)
        and record.get("id") == story.id
        and isinstance(record.get("originId"), str)
        and bool(record["originId"].strip())
    )


def activation_precedes_start(
    story: WorkItem, artifacts: Sequence[ArtifactRef], kinds: dict[str, str]
) -> bool:
    """Recognize a valid activation marker with no Start for the active Ready receipt."""

    ready = tuple(a for a in artifacts if a.kind == kinds["ready"])
    revision = ready[-1].revision if ready else None
    return any(
        valid_activity(story, artifact, kinds) for artifact in artifacts
    ) and not any(
        artifact.kind == kinds["start"] and artifact.revision == revision
        for artifact in artifacts
    )


def ready_prerequisites_decision(
    story: WorkItem,
    artifacts: Sequence[ArtifactRef],
    children: Sequence[WorkItem],
    revisions: dict[str, str],
    files: Sequence[tuple[str, str]],
    coverage: Sequence[tuple[str, str]],
    kinds: dict[str, str] = DEFAULT_CHECKPOINT_KINDS,
) -> PolicyDecision:
    """Assess a snapshot; guarded persistence must recheck its exact evidence."""
    match (story.kind, story.state, activation_precedes_start(story, artifacts, kinds)):
        case (WorkItemKind.USER_STORY, LogicalState.BACKLOG | LogicalState.READY, _):
            pass
        case (WorkItemKind.USER_STORY, LogicalState.IN_PROGRESS, True):
            pass
        case _:
            return PolicyDecision.deny("Select a Story in Backlog or Ready.")
    specs = required_artifacts_decision(artifacts, revisions)
    if specs.is_denied():
        return specs
    inventory = inventory_decision(files)
    if inventory.is_denied():
        return inventory
    requirements = next(
        a
        for a in artifacts
        if a.kind == "requirements" and a.revision == revisions["requirements"]
    )
    return coverage_decision(
        story.id, artifact_content(requirements) or "", children, coverage
    )


def assess_tracker_coverage(
    adapter, ref: str, revision: str, coverage: Sequence[tuple[str, str]]
) -> PolicyDecision:
    """Read the selected Story and exact requirements before evaluating coverage."""
    from integrations.tracker_bindings import read_tracker_children, read_tracker_item

    story = read_tracker_item(adapter, ref)
    if story.kind != WorkItemKind.USER_STORY:
        return PolicyDecision.deny("Select an existing Story.")
    artifacts = tuple(adapter.list_artifacts(story.id, "requirements"))
    matches = tuple(
        artifact
        for artifact in artifacts
        if artifact.kind == "requirements" and artifact.revision == revision
    )
    if len(matches) != 1:
        return PolicyDecision.deny(
            "The exact requirements artifact is missing or ambiguous."
        )
    content = artifact_content(matches[0])
    if (
        not isinstance(content, str)
        or "sha256:" + sha256(content.encode()).hexdigest() != revision
    ):
        return PolicyDecision.deny(
            "The requirements artifact content does not match its revision."
        )
    return coverage_decision(
        story.id, content, read_tracker_children(adapter, story), coverage
    )
