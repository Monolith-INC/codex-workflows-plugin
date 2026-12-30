"""Provider-neutral delivery evidence and guarded completion."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from policy.parent_completion import current_evidence_record, parent_completion_decision
from policy.story_readiness import (
    activation_precedes_start,
    artifact_content,
    task_role,
)

from ..ticket_flow import scoped_branch_item
from .contracts import IntegrationError, LogicalState, WorkItemKind
from .story_ready import (
    _scope,
    _write,
    checkpoint_kinds,
    digest,
    recover_story_start,
    tracker_identity,
    verify_story_ready,
)
from .tracker_bindings import read_tracker_children, read_tracker_item

_SHA = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_REVISION = re.compile(r"^sha256:[a-f0-9]{64}$")
_FIXTURE_REF = re.compile(r"refs/upf-fixture-delivery/[A-Za-z0-9][A-Za-z0-9/_-]*")


def _input(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("id"), str)
        or not value["id"].strip()
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply the exact Story and delivery evidence."
        )
    if not all(
        isinstance(value.get(key), str) and _REVISION.fullmatch(value[key])
        for key in ("review", "verification")
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply exact review and verification revisions."
        )
    if not all(
        isinstance(value.get(key), str) and _SHA.fullmatch(value[key])
        for key in ("reviewedSha", "landedSha", "baseSha")
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply the exact reviewed, base and landed revisions."
        )
    if (
        not isinstance(value.get("destination"), str)
        or not value["destination"].strip()
    ):
        raise IntegrationError("invalid_arguments", "Supply the delivery destination.")
    pr = value.get("pullRequest")
    if pr is not None and (
        not isinstance(pr, dict)
        or not all(
            isinstance(pr.get(key), str) and pr[key].strip()
            for key in ("id", "sourceRef")
        )
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply the exact pull request and source ref."
        )
    return {
        key: value[key]
        for key in (
            "id",
            "review",
            "verification",
            "reviewedSha",
            "landedSha",
            "destination",
            "baseSha",
            "pullRequest",
        )
        if key in value
    }


def _artifact_record(artifact: Any) -> dict[str, str | None]:
    return {
        "kind": artifact.kind,
        "title": artifact.title,
        "revision": artifact.revision,
        "content": artifact_content(artifact),
    }


def _evidence(artifacts: tuple[Any, ...], data: dict[str, Any]) -> list[dict[str, Any]]:
    reviewed = _saved_progress_artifact(artifacts, "requirements-review", data["id"])
    if reviewed is None or reviewed[0].revision != data["review"]:
        raise IntegrationError(
            "delivery_evidence_changed",
            "The requirements review is missing or superseded.",
        )
    verified = _saved_progress_artifact(
        artifacts, "implementation-verification", data["id"]
    )
    if verified is None or verified[0].revision != data["verification"]:
        raise IntegrationError(
            "delivery_evidence_changed",
            "The implementation verification is missing or superseded.",
        )
    review_row, review = reviewed
    verification_row, tested = verified
    if (
        review.get("revision") != data["reviewedSha"]
        or tested.get("revision") != data["reviewedSha"]
        or review.get("verification") != data["verification"]
        or review.get("decision") != "accepted"
        or tested.get("result") != "passed"
    ):
        raise IntegrationError(
            "delivery_evidence_changed",
            "The exact reviewed revision lacks passing verification and accepted review.",
        )
    return [_artifact_record(review_row), _artifact_record(verification_row)]


def _parsed_artifact(artifact: Any, ref: str) -> dict[str, Any] | None:
    content = artifact_content(artifact)
    if (
        not isinstance(content, str)
        or artifact.revision != "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    ):
        return None
    try:
        value = json.loads(content)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("id") == ref else None


def _saved_progress_artifact(
    artifacts: tuple[Any, ...], kind: str, ref: str
) -> tuple[Any, dict[str, Any]] | None:
    matching = tuple(row for row in artifacts if row.kind == kind)
    if not matching:
        return None
    active = current_evidence_record(
        tuple(
            (row.revision, proof) if (proof := _parsed_artifact(row, ref)) else None
            for row in matching
        )
    )
    if active is None:
        raise IntegrationError(
            "delivery_evidence_changed",
            f"Reconcile the {kind} artifacts on this Story. Each replacement "
            "must name the prior artifact revision in its supersedes field.",
        )
    revision, proof = active
    return next(row for row in matching if row.revision == revision), proof


def assess_story_progress(adapter: Any, ref: str, head: str | None) -> dict[str, Any]:
    story = read_tracker_item(adapter, ref)
    if (
        story.id != ref
        or story.kind != WorkItemKind.USER_STORY
        or story.state != LogicalState.IN_PROGRESS
    ):
        raise IntegrationError(
            "story_changed", "The selected Story is no longer in progress."
        )
    artifacts = tuple(adapter.list_artifacts(story.id))
    verification = _saved_progress_artifact(
        artifacts, "implementation-verification", ref
    )
    if verification is None or verification[1].get("result") != "passed":
        return {
            "kind": "story-progress",
            "step": "in-progress",
            "next": "implement-work",
            "id": ref,
        }
    verified, result = verification
    # A passing receipt is not evidence that remaining delivery/staging work
    # finished. Review itself can still be pending at this boundary.
    children = read_tracker_children(adapter, story)
    pending = tuple(
        child.id
        for child in children
        if task_role(child) != "review"
        and child.state not in (LogicalState.DONE, LogicalState.CANCELED)
    )
    if pending:
        raise IntegrationError(
            "verification_incomplete",
            "Complete or reconcile the unfinished Story Tasks before review: "
            + ", ".join(sorted(pending)),
        )
    if not head or not _SHA.fullmatch(head) or result.get("revision") != head:
        raise IntegrationError(
            "verification_stale",
            "The verification belongs to a different revision. Reconcile the current branch before continuing the same Story.",
        )
    review = _saved_progress_artifact(artifacts, "requirements-review", ref)
    if (
        review is None
        or review[1].get("revision") != head
        or review[1].get("verification") != verified.revision
    ):
        # No PR identity or remote diff has been verified by this local
        # progress query. Postflight is an explicit native PR review.
        return {
            "kind": "story-progress",
            "step": "implementation-verified",
            "next": "review-story-preflight",
            "id": ref,
            "evidence": verified.revision,
        }
    reviewed, decision = review
    if decision.get("decision") != "accepted":
        raise IntegrationError(
            "review_not_accepted",
            "The current requirements review is not accepted. Address its findings on the same Story before delivery.",
        )
    _evidence(
        artifacts,
        {
            "id": ref,
            "review": reviewed.revision,
            "verification": verified.revision,
            "reviewedSha": head,
        },
    )
    return {
        "kind": "story-progress",
        "step": "reviewed",
        "next": "delivery",
        "id": ref,
        "evidence": reviewed.revision,
        "authorization": "delivery-required",
    }


def resume_story(
    adapter: Any, config: Any, ref: str, head: str | None
) -> dict[str, Any]:
    story = read_tracker_item(adapter, ref)
    if story.kind != WorkItemKind.USER_STORY:
        raise IntegrationError(
            "story_changed",
            "The published Story could not be verified by its existing ID.",
        )
    if story.id != ref:
        from .active_migration import recover

        migrated = recover(adapter, config, story.id)
        if migrated is None:
            raise IntegrationError(
                "story_changed", "The original Story alias has no verified migration."
            )
        return {
            **assess_story_progress(adapter, story.id, head),
            "previousId": ref,
            "migrationDigest": migrated["migrationDigest"],
        }
    kinds = checkpoint_kinds(config)
    published = {
        "kind": "story-progress",
        "step": "published",
        "next": "story-readiness",
        "id": ref,
    }
    if story.state == LogicalState.BACKLOG:
        return published
    artifacts = tuple(adapter.list_artifacts(story.id))
    ready = tuple(row for row in artifacts if row.kind == kinds["ready"])
    start = tuple(
        row
        for row in artifacts
        if row.kind == kinds["start"] and ready and row.revision == ready[-1].revision
    )
    if story.state == LogicalState.READY:
        if not ready:
            raise IntegrationError(
                "readiness_changed",
                "Verify the Ready prerequisites for the same Story before requesting Start.",
            )
        verify_story_ready(adapter, config, ref, ready[-1].revision)
        return {
            "kind": "story-progress",
            "step": "ready",
            "next": "start-ticket",
            "id": ref,
            "evidence": ready[-1].revision,
            "authorization": "implementation-start-required",
        }
    if story.state == LogicalState.IN_PROGRESS:
        from .active_migration import recover

        migrated = recover(adapter, config, ref) if not start else None
        if migrated is not None:
            return {
                **assess_story_progress(adapter, ref, head),
                "migrationDigest": migrated["migrationDigest"],
            }
        if not start and activation_precedes_start(story, artifacts, kinds):
            if not ready:
                return published
            try:
                verify_story_ready(adapter, config, ref, ready[-1].revision)
            except IntegrationError:
                return published
            return {
                "kind": "story-progress",
                "step": "ready",
                "next": "start-ticket",
                "id": ref,
                "evidence": ready[-1].revision,
                "authorization": "implementation-start-required",
            }
        if not start:
            raise IntegrationError(
                "start_unconfirmed",
                "The active branch and the same Story’s Start receipt could not be verified.",
            )
        try:
            receipt = json.loads(artifact_content(start[-1]) or "")
            branch = receipt["branch"]
            if not isinstance(branch, str) or not branch:
                raise ValueError("Invalid branch")
        except (ValueError, KeyError, TypeError) as error:
            raise IntegrationError(
                "start_unconfirmed", "The Start receipt is unreadable."
            ) from error
        recover_story_start(adapter, config, ref, start[-1].revision, branch)
        return assess_story_progress(adapter, ref, head)
    if story.state == LogicalState.DONE:
        receipts = tuple(row for row in artifacts if row.kind == kinds["delivery"])
        if not receipts:
            raise IntegrationError(
                "delivery_unconfirmed",
                "The tracker reports Done but delivery could not be verified.",
            )
        verified = verify_delivery_receipt(adapter, config, ref)
        return {
            "kind": "story-progress",
            "step": "done",
            "id": ref,
            "evidence": verified["receiptRevision"],
        }
    raise IntegrationError(
        "story_changed", "Review the recorded item’s tracker state before proceeding."
    )


def _github_landing(config: Any, data: dict[str, Any]) -> dict[str, Any]:
    pr = data["pullRequest"]
    if not re.fullmatch(r"[1-9][0-9]*", pr["id"]):
        raise IntegrationError(
            "invalid_arguments", "Supply the exact GitHub PR number."
        )
    script = Path(__file__).resolve().parents[1] / "ticket-flow" / "ticket-flow.py"
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(script), "read-github-landing", pr["id"]],
            cwd=config.project_root,
            capture_output=True,
            text=True,
            timeout=80,
            check=False,
        )
        proof = json.loads(result.stdout) if not result.returncode else None
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise IntegrationError(
            "delivery_denied", "Could not recheck the selected GitHub closeout."
        ) from error
    if not isinstance(proof, dict):
        raise IntegrationError(
            "delivery_denied",
            result.stderr.strip() or "Could not recheck the selected GitHub closeout.",
        )
    if not isinstance(proof.get("ticketBranch"), str) or any(
        proof.get(key) != data[key]
        for key in ("reviewedSha", "landedSha", "destination", "baseSha", "pullRequest")
    ):
        raise IntegrationError(
            "delivery_denied",
            "The delivery input does not match verified GitHub closeout.",
        )
    return proof


def _scoped_github_landing(
    adapter: Any, config: Any, data: dict[str, Any], scope: dict[str, Any]
) -> dict[str, Any]:
    proof = _github_landing(config, data)
    try:
        selected = scoped_branch_item(
            config.project_root,
            config.tracker,
            proof["ticketBranch"],
            adapter,
            recover=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise IntegrationError(
            "delivery_denied", "Could not read the scoped branch association."
        ) from error
    if selected is None or selected.id != data["id"]:
        raise IntegrationError(
            "delivery_denied",
            "The GitHub closeout belongs to a different scoped ticket.",
        )
    return {**proof, "scope": scope["scope"]}


def _landing(
    adapter: Any, config: Any, data: dict[str, Any], scope: dict[str, Any]
) -> dict[str, Any]:
    match config.scm.get("adapter"), data.get("pullRequest"):
        case "github", dict():
            return _scoped_github_landing(adapter, config, data, scope)
        case "github", _ if not (
            "pullRequest" not in data
            and config.scm.get("deliveryFixtureRef") == data["destination"]
            and _FIXTURE_REF.fullmatch(data["destination"])
        ):
            raise IntegrationError(
                "delivery_denied", "Supply the exact verified GitHub pull request."
            )
    landing = adapter._call("verify_delivery", {"input": data})
    if not isinstance(landing, dict) or (
        scope["scope"] is not None and landing.get("scope") != scope["scope"]
    ):
        raise IntegrationError(
            "delivery_denied", "The verified delivery does not match the tracker scope."
        )
    return landing


def _validate_story(
    data: dict[str, Any],
    story: Any,
    children: tuple[Any, ...],
    artifacts: tuple[Any, ...],
) -> list[dict[str, Any]]:
    if (
        story.id != data["id"]
        or story.kind != WorkItemKind.USER_STORY
        or story.state not in (LogicalState.IN_PROGRESS, LogicalState.DONE)
    ):
        raise IntegrationError(
            "delivery_denied", "Select the exact active or completed Story."
        )
    evidence = _evidence(artifacts, data)
    if any(
        child.kind != WorkItemKind.TASK or child.parent_id != story.id
        for child in children
    ):
        raise IntegrationError(
            "delivery_denied", "The Story's child tasks could not be verified."
        )
    parent = parent_completion_decision(story, children, artifacts)
    if parent.is_denied():
        raise IntegrationError(
            "delivery_denied", parent.reason or "Parent completion was not verified."
        )
    return evidence


def _snapshot(
    data: dict[str, Any],
    story: Any,
    children: tuple[Any, ...],
    artifacts: tuple[Any, ...],
    scope: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    evidence = _validate_story(data, story, children, artifacts)
    receipt = scope.get("receipt")
    if not isinstance(receipt, dict) or not all(
        isinstance(receipt.get(key), str) and receipt[key] for key in ("kind", "label")
    ):
        raise IntegrationError(
            "unsupported_capability", "The tracker cannot provide a delivery receipt."
        )
    kinds = context["checkpointKinds"]

    def ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            rows, key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False)
        )

    return {
        **context,
        "input": data,
        "state": story.state.value,
        "title": story.title,
        "parent": story.parent_id,
        "descriptionRevision": "sha256:"
        + hashlib.sha256(story.description.encode()).hexdigest(),
        "providerDestination": scope["destination"],
        "providerScope": scope["scope"],
        "provider": scope.get("adapter"),
        "receipt": {"kind": receipt["kind"], "label": receipt["label"]},
        "evidence": evidence,
        "children": sorted(
            ({"id": child.id, "state": child.state.value} for child in children),
            key=lambda row: row["id"],
        ),
        "parentReviews": ordered(
            [
                _artifact_record(row)
                for row in artifacts
                if row.kind.replace("_", "-") == "parent-acceptance-review"
            ]
        ),
        "evidenceHistory": ordered(
            [
                _artifact_record(row)
                for row in artifacts
                if row.kind in ("requirements-review", "implementation-verification")
            ]
        ),
        "history": ordered(
            [
                {
                    "kind": row.kind,
                    "title": row.title,
                    "revision": row.revision,
                    "contentRevision": digest(artifact_content(row)),
                }
                for row in artifacts
                if row.kind == kinds["delivery"]
            ]
        ),
    }


def _context(config: Any, landing: dict[str, Any]) -> dict[str, Any]:
    return {
        "projectRevision": digest(str(config.project_root)),
        "scopeRevision": digest(tracker_identity(config)),
        "checkpointKinds": checkpoint_kinds(config),
        "landing": landing,
    }


def _live_snapshot(
    adapter: Any,
    config: Any,
    data: dict[str, Any],
    landing: dict[str, Any],
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    story = read_tracker_item(adapter, data["id"])
    return _snapshot(
        data,
        story,
        tuple(read_tracker_children(adapter, story)),
        tuple(adapter.list_artifacts(story.id)),
        scope if scope is not None else _scope(adapter),
        _context(config, landing),
    )


def preview_delivery(adapter: Any, config: Any, raw: Any) -> dict[str, Any]:
    data = _input(raw)
    story = read_tracker_item(adapter, data["id"])
    children = tuple(read_tracker_children(adapter, story))
    artifacts = tuple(adapter.list_artifacts(story.id))
    _validate_story(data, story, children, artifacts)
    scope = _scope(adapter)
    landing = _landing(adapter, config, data, scope)
    snapshot = _snapshot(
        data, story, children, artifacts, scope, _context(config, landing)
    )
    return {
        "kind": snapshot["receipt"]["kind"] + "-delivery-preview",
        "id": data["id"],
        "approvalDigest": digest(snapshot),
        "snapshot": snapshot,
        "reviewedSha": data["reviewedSha"],
        "landedSha": data["landedSha"],
        "destination": data["destination"],
    }


def delivery_request(snapshot: dict[str, Any], approved: str) -> dict[str, Any]:
    if digest(snapshot) != approved or snapshot["state"] != "in_progress":
        raise IntegrationError(
            "delivery_changed", "The approved delivery proposal changed."
        )
    if snapshot.get("history") and snapshot.get("provider") != "local":
        raise IntegrationError(
            "delivery_changed", "Existing delivery receipts require reconciliation."
        )
    data = snapshot["input"]
    marker = {
        "kind": snapshot["checkpointKinds"]["delivery"],
        "title": snapshot["receipt"]["label"],
        "revision": approved,
        "content": json.dumps(
            {**data, "proposal": snapshot}, ensure_ascii=False, separators=(",", ":")
        ),
    }
    return {
        "operation": "commit_checkpoint",
        "ref": data["id"],
        "expectedKind": "user_story",
        "from": "in_progress",
        "to": "done",
        "checkpoint": marker,
        "evidence": snapshot["evidence"],
        "activeKind": snapshot["checkpointKinds"]["delivery"],
        "childIds": [child["id"] for child in snapshot["children"]],
        "childStates": snapshot["children"],
        "artifactSets": [
            {
                "kind": kind,
                "artifacts": [
                    row for row in snapshot["parentReviews"] if row["kind"] == kind
                ],
            }
            for kind in (
                "parent-acceptance-review",
                "parent_acceptance-review",
                "parent-acceptance_review",
                "parent_acceptance_review",
            )
        ]
        + [
            {
                "kind": kind,
                "artifacts": [
                    row
                    for row in snapshot.get("evidenceHistory", snapshot["evidence"])
                    if row["kind"] == kind
                ],
            }
            for kind in ("requirements-review", "implementation-verification")
        ]
        + [{"kind": snapshot["checkpointKinds"]["delivery"], "artifacts": []}],
        "title": snapshot["title"],
        "parent": snapshot["parent"] or "",
        "descriptionRevision": snapshot["descriptionRevision"],
        **(
            {"expectedDestination": snapshot["providerDestination"]}
            if snapshot.get("provider") == "local"
            else {}
        ),
        **(
            {"expectedScope": snapshot["providerScope"]}
            if snapshot["providerScope"] is not None
            else {}
        ),
    }


def validate_local_delivery(
    request: dict[str, Any],
    scope: dict[str, Any],
    story: Any,
    children: tuple[Any, ...],
    artifacts: tuple[Any, ...],
) -> None:
    """Recheck the approved proposal against the locked local tracker state."""
    try:
        marker = request["checkpoint"]
        snapshot = json.loads(marker["content"])["proposal"]
        expected = delivery_request(snapshot, marker["revision"])
        context = {
            key: snapshot[key]
            for key in (
                "projectRevision",
                "scopeRevision",
                "checkpointKinds",
                "landing",
            )
        }
        actual = _snapshot(
            _input(snapshot["input"]), story, children, artifacts, scope, context
        )
        if request != expected or actual != snapshot or scope.get("adapter") != "local":
            raise IntegrationError(
                "delivery_changed", "The approved local delivery snapshot changed."
            )
    except (KeyError, TypeError, ValueError) as error:
        raise IntegrationError(
            "delivery_changed", "The approved local delivery request is invalid."
        ) from error


def _confirmed(
    adapter: Any, config: Any, snapshot: dict[str, Any], request: dict[str, Any]
) -> bool:
    actual = _live_snapshot(adapter, config, snapshot["input"], snapshot["landing"])
    marker = request["checkpoint"]
    recorded = {
        "kind": marker["kind"],
        "title": marker["title"],
        "revision": marker["revision"],
        "contentRevision": digest(marker["content"]),
    }
    if actual["state"] != "done" or actual["history"].count(recorded) != 1:
        return False
    return {
        **actual,
        "state": snapshot["state"],
        "history": [row for row in actual["history"] if row != recorded],
    } == snapshot


def commit_delivery(
    adapter: Any, config: Any, snapshot: dict[str, Any], approved: str
) -> dict[str, Any]:
    request = delivery_request(snapshot, approved)
    result = {
        "kind": snapshot["receipt"]["kind"] + "-delivery-closed",
        "approvalDigest": approved,
        "id": snapshot["input"]["id"],
        "landedSha": snapshot["input"]["landedSha"],
    }
    if _confirmed(adapter, config, snapshot, request):
        return result
    if read_tracker_item(adapter, snapshot["input"]["id"]).state == LogicalState.DONE:
        raise IntegrationError(
            "delivery_changed", "The approved delivery receipt is no longer current."
        )
    current = preview_delivery(adapter, config, snapshot["input"])
    if current["approvalDigest"] != approved:
        raise IntegrationError(
            "delivery_changed", "Delivery evidence changed. Preview again."
        )
    scope = _scope(adapter)
    if (
        scope["destination"] != snapshot["providerDestination"]
        or scope["scope"] != snapshot["providerScope"]
    ):
        raise IntegrationError(
            "delivery_changed", "The tracker destination changed. Preview again."
        )
    try:
        _write(config, scope, request)
    except IntegrationError:
        if not _confirmed(adapter, config, snapshot, request):
            raise
    if not _confirmed(adapter, config, snapshot, request):
        raise IntegrationError(
            "delivery_unconfirmed",
            "The selected Story and delivery receipt could not be confirmed.",
        )
    return result


def _current_receipt(adapter: Any, config: Any, receipt: Any) -> dict[str, Any] | None:
    try:
        snapshot = json.loads(artifact_content(receipt) or "")["proposal"]
        request = delivery_request(snapshot, receipt.revision)
        return snapshot if _confirmed(adapter, config, snapshot, request) else None
    except (ValueError, TypeError, KeyError, IntegrationError):
        return None


def verify_delivery_receipt(
    adapter: Any, config: Any, ref: str, expected: dict[str, Any] | None = None
) -> dict[str, Any]:
    story = read_tracker_item(adapter, ref)
    kinds = checkpoint_kinds(config)
    receipts = tuple(
        row
        for row in adapter.list_artifacts(story.id)
        if row.kind == kinds["delivery"]
        and (expected is None or _artifact_record(row) == expected)
    )
    matches = tuple(
        (row, snapshot)
        for row in receipts
        if (snapshot := _current_receipt(adapter, config, row)) is not None
    )
    if len(matches) != 1:
        raise IntegrationError(
            "delivery_unconfirmed",
            "The current delivery receipt could not be uniquely verified.",
        )
    receipt, snapshot = matches[0]
    scope = _scope(adapter)
    return {
        "kind": "delivery-verified",
        "id": story.id,
        "receiptRevision": receipt.revision,
        "inputDigest": digest(snapshot["input"]),
        "provider": scope.get("adapter"),
        "scope": scope["scope"] or str(config.project_root),
        "reviewedSha": snapshot["input"]["reviewedSha"],
        "landedSha": snapshot["input"]["landedSha"],
    }


def commit_delivery_input(
    adapter: Any, config: Any, raw: Any, approved: str
) -> dict[str, Any]:
    """Recover the approved receipt first, then preview and commit if still pending."""
    data = _input(raw)
    story = read_tracker_item(adapter, data["id"])
    kinds = checkpoint_kinds(config)
    receipts = tuple(
        row for row in adapter.list_artifacts(story.id) if row.kind == kinds["delivery"]
    )
    matching = tuple(row for row in receipts if row.revision == approved)
    if len(matching) > 1:
        raise IntegrationError(
            "delivery_unconfirmed", "The approved receipt is ambiguous."
        )
    if matching:
        try:
            snapshot = json.loads(artifact_content(matching[0]) or "")["proposal"]
        except (ValueError, TypeError, KeyError) as error:
            raise IntegrationError(
                "delivery_unconfirmed", "The approved delivery receipt is unreadable."
            ) from error
        if not isinstance(snapshot, dict) or snapshot.get("input") != data:
            raise IntegrationError(
                "delivery_changed",
                "The approved receipt belongs to different delivery input.",
            )
        return commit_delivery(adapter, config, snapshot, approved)
    if story.state == LogicalState.DONE:
        raise IntegrationError(
            "delivery_changed",
            "The approval does not match the stored delivery receipt.",
        )
    preview = preview_delivery(adapter, config, data)
    return commit_delivery(adapter, config, preview["snapshot"], approved)
