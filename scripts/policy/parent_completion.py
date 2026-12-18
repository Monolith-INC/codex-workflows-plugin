"""Evaluate the selected parent's task and acceptance-review policy."""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from integrations.contracts import ArtifactRef, LogicalState, WorkItem, WorkItemKind
from integrations.tracker_bindings import read_tracker_children, read_tracker_item
from policy.events import PolicyDecision


def _read_review(review: ArtifactRef) -> tuple[str, dict[str, Any]] | None:
    nested = review.provider_data.get("provider_data")
    content = review.provider_data.get("content") or (
        nested.get("content") if isinstance(nested, dict) else None
    )
    if (
        not isinstance(content, str)
        or len(content.encode()) > 1024 * 1024
        or review.revision != "sha256:" + sha256(content.encode()).hexdigest()
    ):
        return None
    try:
        proof = json.loads(content)
    except (ValueError, TypeError):
        return None
    return (review.revision, proof) if isinstance(proof, dict) else None


def current_evidence_record(
    parsed: tuple[tuple[str, dict[str, Any]] | None, ...],
) -> tuple[str, dict[str, Any]] | None:
    """Find the head of one complete supersession chain, regardless of listing order."""
    if not parsed or len(parsed) > 100 or any(item is None for item in parsed):
        return None
    pairs = tuple(item for item in parsed if item is not None)
    records = dict(pairs)
    if len(records) != len(pairs):
        return None
    previous = tuple(proof.get("supersedes") for _, proof in pairs)
    if any(
        value is not None and (not isinstance(value, str) or value not in records)
        for value in previous
    ):
        return None
    heads = tuple(revision for revision, _ in pairs if revision not in previous)
    if len(heads) != 1:
        return None

    def complete(revision: str, seen: frozenset[str]) -> bool:
        if revision in seen:
            return False
        prior = records[revision].get("supersedes")
        visited = seen | {revision}
        return (
            len(visited) == len(records) if prior is None else complete(prior, visited)
        )

    return (heads[0], records[heads[0]]) if complete(heads[0], frozenset()) else None


def _active_review(
    parent: WorkItem, reviews: tuple[ArtifactRef, ...]
) -> tuple[str, dict[str, Any]] | None:
    candidates = tuple(
        _read_review(review)
        for review in reviews
        if review.kind.replace("_", "-") == "parent-acceptance-review"
    )
    if any(
        row is not None and row[1].get("id") not in (parent.id, parent.key)
        for row in candidates
    ):
        return None
    return current_evidence_record(candidates)


def parent_completion_decision(
    parent: WorkItem,
    children: tuple[WorkItem, ...],
    reviews: tuple[ArtifactRef, ...],
    expected_revision: str | None = None,
) -> PolicyDecision:
    tasks = tuple(child for child in children if child.kind == WorkItemKind.TASK)
    if not tasks:
        return PolicyDecision.allow()
    if len({task.id for task in tasks}) != len(tasks) or any(
        not task.id
        or task.parent_id != parent.id
        or task.state not in (LogicalState.DONE, LogicalState.CANCELED)
        for task in tasks
    ):
        return PolicyDecision.deny(
            "Complete or cancel each linked task before completing the parent."
        )
    active = _active_review(parent, reviews)
    if (
        active is None
        or expected_revision is not None
        and active[0] != expected_revision
    ):
        return PolicyDecision.deny(
            "The parent acceptance review is missing, ambiguous or superseded."
        )
    expected = "sha256:" + sha256(parent.description.encode()).hexdigest()
    match active[1]:
        case {
            "decision": "accepted",
            "acceptanceCriteria": {
                "descriptionRevision": str(revision),
                "decision": "accepted",
            },
        } if revision == expected:
            return PolicyDecision.allow()
        case _:
            return PolicyDecision.deny(
                "Review the parent's current acceptance criteria before completion."
            )


def check_parent_completion(
    adapter, parent: WorkItem, expected_revision: str | None = None
) -> PolicyDecision:
    parent = read_tracker_item(adapter, parent.id)
    children = read_tracker_children(adapter, parent)
    reviews = (
        tuple(adapter.list_artifacts(parent.id))
        if any(child.kind == WorkItemKind.TASK for child in children)
        else ()
    )
    return parent_completion_decision(parent, children, reviews, expected_revision)
