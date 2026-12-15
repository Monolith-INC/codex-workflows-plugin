"""Pure reconciliation of the last observed local and remote field values."""

from __future__ import annotations

from dataclasses import asdict, dataclass

FIELDS = ("title", "description", "state")


@dataclass(frozen=True)
class Projection:
    title: str
    description: str
    state: str | None


@dataclass(frozen=True)
class Baseline:
    local: Projection
    remote: Projection


@dataclass(frozen=True)
class FieldDecision:
    field: str
    action: str
    local: str | None
    remote: str | None


def initial_sync(
    title: str, description: str, local_state: str, remote_state: str | None
) -> dict:
    return {
        "phase": "linked",
        "base": asdict(
            Baseline(
                Projection(title, description, local_state),
                Projection(title, description, remote_state),
            )
        ),
    }


def decide_field(
    field: str,
    base: Baseline,
    local: Projection,
    remote: Projection,
    *,
    can_write: bool,
    completion_verified: bool,
    resolution: str | None,
) -> FieldDecision:
    here, there = getattr(local, field), getattr(remote, field)
    changes = (here != getattr(base.local, field), there != getattr(base.remote, field))
    if field == "state" and there is None:
        return FieldDecision(field, "unsupported_source", here, there)
    if (
        field == "state"
        and (here == "done" or there == "done")
        and not completion_verified
    ):
        return FieldDecision(field, "completion_pending", here, there)
    match changes:
        case (False, False) if field == "state" and there == "done" and here != there:
            action = "pull"
        case (False, False):
            action = "keep"
        case _ if here == there:
            action = "agree"
        case _ if resolution == "source":
            action = "pull"
        case _ if resolution == "local":
            action = "push" if can_write else "unsupported_local"
        case (False, True):
            action = "pull"
        case (True, False):
            action = "push" if can_write else "unsupported_local"
        case _:
            action = "conflict"
    return FieldDecision(field, action, here, there)


def decide(
    base: Baseline,
    local: Projection,
    remote: Projection,
    *,
    writable: frozenset[str],
    completion_verified: bool,
    resolutions: dict[str, str],
) -> tuple[FieldDecision, ...]:
    return tuple(
        decide_field(
            field,
            base,
            local,
            remote,
            can_write=field in writable,
            completion_verified=completion_verified,
            resolution=resolutions.get(field),
        )
        for field in FIELDS
    )


def accept_fields(base: Baseline, decisions: tuple[FieldDecision, ...]) -> Baseline:
    shared = {
        entry.field: entry.remote
        for entry in decisions
        if entry.action in ("pull", "agree")
    }
    return Baseline(
        Projection(**{**asdict(base.local), **shared}),
        Projection(**{**asdict(base.remote), **shared}),
    )


def queued_fields(base: Baseline, local: Projection) -> tuple[str, ...]:
    return tuple(
        field for field in FIELDS if getattr(base.local, field) != getattr(local, field)
    )
