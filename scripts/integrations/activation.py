"""Plan and execute tracker activity along a single, verified parent chain."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .adapters import TrackerAdapter
from .contracts import WORK_ITEM_ROLES, IntegrationError, LogicalState, WorkItem

ACTIVE = LogicalState.IN_PROGRESS
ELIGIBLE = frozenset({LogicalState.BACKLOG, LogicalState.READY, ACTIVE})


class IncompleteActivation(IntegrationError):
    def __init__(self, report: dict[str, Any]):
        super().__init__(
            "activation_incomplete",
            "Activation was incomplete. Read current states and preview the remaining work.",
            retryable=True,
        )
        self.report = report

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "activation": self.report}


@dataclass(frozen=True)
class ActivationItem:
    id: str
    key: str
    kind: str
    state: LogicalState
    parent_id: str | None
    revision: str

    @classmethod
    def from_item(cls, item: WorkItem) -> ActivationItem:
        return cls(
            item.id,
            item.key,
            item.kind,
            item.state,
            item.parent_id,
            _digest(item.provider_data),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "key": self.key,
            "kind": self.kind,
            "state": self.state,
            "parentId": self.parent_id,
            "revision": self.revision,
        }


@dataclass(frozen=True)
class ActivationPlan:
    items: tuple[ActivationItem, ...]
    plan_id: str

    def report(
        self, status: str, verified: tuple[str, ...] = (), changed: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        return {
            "status": status,
            "planId": self.plan_id,
            "originId": self.items[0].id,
            "items": [item.to_dict() for item in self.items],
            "confirmedIds": list(verified),
            "changedIds": list(changed),
            "pendingIds": [
                item.id
                for item in self.items
                if item.id not in verified and item.state != ACTIVE
            ],
        }


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_link(child: WorkItem, parent: WorkItem) -> None:
    if (
        child.parent_id != parent.id
        or child.kind not in WORK_ITEM_ROLES[parent.kind].child_kinds
    ):
        raise IntegrationError(
            "activation_hierarchy",
            "The ticket has an invalid or ambiguous parent link.",
        )


def _chain(
    tracker: TrackerAdapter, item: WorkItem, visited: frozenset[str] = frozenset()
) -> tuple[ActivationItem, ...]:
    if item.id in visited:
        raise IntegrationError(
            "activation_hierarchy", "The ticket hierarchy contains a cycle."
        )
    if item.state not in ELIGIBLE:
        raise IntegrationError(
            "activation_terminal", f"Reopen {item.key} explicitly before activation."
        )
    step = ActivationItem.from_item(item)
    if item.parent_id is None:
        return (step,)
    parent = tracker.get_activation_item(item.parent_id)
    _validate_link(item, parent)
    return (step, *_chain(tracker, parent, visited | {item.id}))


def plan_activation(
    tracker: TrackerAdapter, ref: str, *, reconcile: bool
) -> ActivationPlan:
    selected = tracker.get_activation_item(ref)
    if ref not in (selected.id, selected.key):
        raise IntegrationError(
            "activation_hierarchy", "The tracker returned a different target."
        )
    chain = _chain(tracker, selected)
    if reconcile and selected.state != ACTIVE:
        raise IntegrationError(
            "activation_reconcile_inactive", "Reconciliation requires an Active target."
        )
    if (
        any(item.state != ACTIVE for item in chain)
        and not tracker.can_activate_work_items()
    ):
        raise IntegrationError(
            "unsupported_capability", "The tracker cannot activate work items."
        )
    return ActivationPlan(
        chain,
        _digest(
            {
                "tracker": tracker.config,
                "reconcile": reconcile,
                "items": [item.to_dict() for item in chain],
            }
        ),
    )


def _same_identity(expected: ActivationItem, observed: WorkItem) -> bool:
    return (expected.id, expected.kind, expected.parent_id) == (
        observed.id,
        observed.kind,
        observed.parent_id,
    )


def apply_activation(
    tracker: TrackerAdapter, plan: ActivationPlan, config: Any = None
) -> dict[str, Any]:
    verified: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    for step in plan.items:
        try:
            current = tracker.get_activation_item(step.id)
            if ActivationItem.from_item(current) != step:
                raise IntegrationError(
                    "activation_plan_changed", f"{step.key} changed before activation."
                )
            from .story_ready import bundled_local_connection

            guarded = config is not None and (
                isinstance(tracker.config.get("checkpointConnection"), dict)
                or (
                    tracker.config.get("adapter") == "local_tracker"
                    and bundled_local_connection(config)
                )
            )
            if step.state != ACTIVE or guarded and step.id == plan.items[0].id:
                if guarded:
                    from .activation_checkpoint import activate_guarded

                    activate_guarded(tracker, config, current, plan)
                else:
                    tracker.activate_work_item(current)
                confirmed = tracker.get_activation_item(step.id)
                if not _same_identity(step, confirmed) or confirmed.state != ACTIVE:
                    raise IntegrationError(
                        "activation_unconfirmed",
                        f"Could not verify activation of {step.key}.",
                    )
                changed = (*changed, step.id) if step.state != ACTIVE else changed
            verified = (*verified, step.id)
        except IntegrationError as error:
            return {
                **plan.report("incomplete", verified, changed),
                "failedId": step.id,
                "error": error.to_dict(),
            }
    return plan.report("activated", verified, changed)
