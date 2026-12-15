"""Revision guarded synchronization of linked Markdown records.

All remote calls occur outside the board transaction. An intent is persisted before
writing and is reconciled against a fresh remote read after interruption.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from .contracts import IntegrationError
from .markdown_tracker import (
    completion_verified,
    isolated_source,
    linked_description,
    read_record,
    with_linked_description,
)
from .sync_rules import Baseline, Projection, accept_fields, decide, queued_fields


@dataclass(frozen=True)
class SyncOutcome:
    local_id: str
    phase: str
    pending: tuple[str, ...] = ()


def _snapshot(store, ref):
    def read(board):
        path, record = board._find_record(ref)
        if path.suffix != ".md":
            raise IntegrationError(
                "unsupported_capability", "Sync requires a Markdown record."
            )
        content = path.read_text(encoding="utf-8")
        raw = read_record(content)
        if raw.get("id") != record.get("id"):
            raise IntegrationError(
                "board_write_conflict", "Identity changed during snapshot."
            )
        return path, record, content

    return store.markdown_transaction(read)


def _projection(record, content):
    description = linked_description(content)
    return Projection(
        str(record["title"]),
        description
        if description is not None
        else str(record.get("description") or ""),
        str(record["state"]),
    )


def _baseline(sync):
    try:
        base = sync["base"]
        return Baseline(Projection(**base["local"]), Projection(**base["remote"]))
    except (KeyError, TypeError):
        return None


def _save(store, snapshot, sync, pulls=None, *, initialize_description=False):
    path, record, before = snapshot
    changes = pulls or {}

    def commit(board):
        current_path, current = board._find_record(str(record["id"]))
        if current_path != path or current_path.read_text(encoding="utf-8") != before:
            raise IntegrationError(
                "board_write_conflict",
                "Local item changed during synchronization; retry.",
            )
        if current.get("completion_pending"):
            raise IntegrationError(
                "completion_pending", "Verify the local Definition of Done."
            )
        updated = {
            **read_record(before),
            "state": current["state"],
            **changes,
            "sync": json.loads(json.dumps(sync)),
        }
        target = board.markdown_path(updated)
        updated = {**updated, "boardPath": target.relative_to(board.root).as_posix()}
        document = (
            with_linked_description(
                before,
                changes.get("description", str(updated.get("description") or "")),
            )
            if "description" in changes or initialize_description
            else before
        )
        content = board.prepare_markdown(updated, document)
        if updated["state"] == "done" and not (
            completion_verified(before, read_record(before))
            and completion_verified(content, updated)
        ):
            raise IntegrationError(
                "completion_pending", "Verify the local Definition of Done."
            )
        board.commit_markdown(
            board.plan_markdown_move(
                path, target, before, content, record.get("boardPath")
            )
        )
        return SyncOutcome(
            str(record["id"]), sync["phase"], tuple(sync.get("pending", ()))
        )

    return store.markdown_transaction(commit)


def _phase(error):
    if error.code in ("confirmed_deleted", "work_item_deleted"):
        return "source_deleted"
    if error.code in (
        "forbidden",
        "permission_denied",
        "unauthorized",
        "auth_required",
    ):
        return "access_lost"
    if error.code in ("not_found", "work_item_not_found", "missing_item"):
        return "source_unavailable"
    if (
        error.code
        in ("connection_unavailable", "provider_timeout", "provider_unavailable")
        or error.retryable
    ):
        return "offline"
    return "source_read_failed"


def _matches(remote, wanted):
    return all(
        getattr(remote.projection, key) == value for key, value in wanted.items()
    )


def _ack(store, ref, state, base, intent):
    snapshot = _snapshot(store, ref)
    if snapshot[1].get("import_identity") != intent.get("identity"):
        raise IntegrationError(
            "sync_identity_changed",
            "Source identity changed during remote write; review the pending intent.",
        )
    if snapshot[1].get("sync") != state:
        raise IntegrationError(
            "board_write_conflict", "Sync intent changed during remote write; retry."
        )
    local = _projection(snapshot[1], snapshot[2])
    new_local = {**asdict(base.local), **intent["local"]}
    new_remote = {**asdict(base.remote), **intent["changes"]}
    queued = tuple(k for k, v in new_local.items() if getattr(local, k) != v)
    pending = tuple(dict.fromkeys((*state.get("pending", ()), *queued)))
    pending = tuple(k for k in pending if k not in intent["changes"] or k in queued)
    next_state = {
        **{k: v for k, v in state.items() if k != "write_intent"},
        "base": {"local": new_local, "remote": new_remote},
        "pending": pending,
        "phase": "conflict"
        if state.get("conflicts")
        else ("pending" if pending or state.get("blocked") else "linked"),
    }
    return _save(store, snapshot, next_state)


def synchronize(store, ref, connector, resolutions=None, *, confirm_baseline=False):
    """Synchronize one explicitly linked record, preserving unresolved changes."""
    resolutions = resolutions or {}
    if any(
        k not in ("title", "description", "state") or v not in ("local", "source")
        for k, v in resolutions.items()
    ):
        raise IntegrationError(
            "invalid_resolution", "Use local or source for each conflicting field."
        )
    snapshot = _snapshot(store, ref)
    path, record, content = snapshot
    identity = record.get("import_identity")
    if (
        not isinstance(identity, list)
        or len(identity) != 3
        or identity[:2] != [connector.provider, connector.scope]
    ):
        return SyncOutcome(str(record["id"]), "unlinked")
    local = _projection(record, content)
    state = record.get("sync") if isinstance(record.get("sync"), dict) else {}
    base = _baseline(state)
    intent = state.get("write_intent")
    if intent and intent.get("identity") != identity:
        return SyncOutcome(
            str(record["id"]),
            "conflict",
            tuple(
                dict.fromkeys(
                    (
                        *state.get("pending", ()),
                        *intent.get("changes", ()),
                        "verify_source_identity",
                    )
                )
            ),
        )
    try:
        remote = connector.read(str(identity[2]))
    except IntegrationError as error:
        return _save(
            store,
            snapshot,
            {
                **state,
                "phase": _phase(error),
                "pending": tuple(
                    dict.fromkeys(
                        (
                            *state.get("pending", ()),
                            *(
                                queued_fields(base, local)
                                if base
                                else ("verify_initial_baseline",)
                            ),
                        )
                    )
                ),
            },
        )
    except (OSError, TimeoutError):
        return _save(
            store,
            snapshot,
            {
                **state,
                "phase": "offline",
                "pending": tuple(
                    dict.fromkeys(
                        (
                            *state.get("pending", ()),
                            *(
                                queued_fields(base, local)
                                if base
                                else ("verify_initial_baseline",)
                            ),
                        )
                    )
                ),
            },
        )
    if base is None:
        if not confirm_baseline or not isolated_source(content):
            return _save(
                store,
                snapshot,
                {
                    **state,
                    "phase": "baseline_required",
                    "pending": ("verify_initial_baseline",),
                },
            )
        # Explicit confirmation establishes two independent baselines; it does not overwrite either side.
        state = {
            "phase": "linked",
            "base": asdict(Baseline(local, remote.projection)),
            "pending": (),
        }
        return _save(store, snapshot, state, initialize_description=True)
    if linked_description(content) is None:
        return _save(
            store,
            snapshot,
            {
                **state,
                "phase": "baseline_required",
                "pending": ("restore_linked_description",),
            },
        )
    if intent:
        wanted = intent["changes"]
        if _matches(remote, wanted):
            return _ack(store, ref, state, base, intent)
        if remote.revision != intent["revision"]:
            revised = {
                **{k: v for k, v in state.items() if k != "write_intent"},
                "phase": "conflict",
                "pending": tuple(dict.fromkeys((*state.get("pending", ()), *wanted))),
            }
            return _save(store, snapshot, revised)
        if asdict(local) != intent["observed_local"] or (
            wanted.get("state") == "done" and not completion_verified(content, record)
        ):
            revised = {
                **{k: v for k, v in state.items() if k != "write_intent"},
                "phase": "pending",
                "pending": tuple(dict.fromkeys((*state.get("pending", ()), *wanted))),
            }
            return _save(store, snapshot, revised)
        latest = _snapshot(store, ref)
        if (
            latest[0] != path
            or latest[2] != content
            or latest[1].get("sync") != state
            or latest[1].get("import_identity") != identity
        ):
            raise IntegrationError(
                "board_write_conflict", "Local item changed before remote write; retry."
            )
        if latest[1].get("completion_pending") or (
            wanted.get("state") == "done"
            and not completion_verified(latest[2], latest[1])
        ):
            return _save(
                store,
                latest,
                {
                    **{k: v for k, v in state.items() if k != "write_intent"},
                    "phase": "pending",
                    "pending": tuple(
                        dict.fromkeys((*state.get("pending", ()), *wanted))
                    ),
                },
            )
        try:
            confirmed = connector.write(str(identity[2]), remote, wanted)
            if _matches(confirmed, wanted):
                return _ack(store, ref, state, base, intent)
        except (IntegrationError, OSError, TimeoutError):
            pass
        latest = _snapshot(store, ref)
        if (
            latest[1].get("sync") != state
            or latest[1].get("import_identity") != identity
        ):
            raise IntegrationError(
                "board_write_conflict",
                "Sync intent or identity changed during remote write; retry.",
            )
        return _save(
            store,
            latest,
            {
                **state,
                "phase": "write_unconfirmed",
                "pending": tuple(dict.fromkeys((*state.get("pending", ()), *wanted))),
            },
        )
    writable = connector.writable(remote)
    if not connector.supports_state(local.state):
        writable = writable - {"state"}
    fresh = decide(
        base,
        local,
        remote.projection,
        writable=writable,
        completion_verified=completion_verified(content, record),
        resolutions={},
    )
    reviewed = {
        entry.get("field"): entry
        for entry in state.get("conflicts", ())
        if isinstance(entry, dict)
    }
    current = {entry.field: entry for entry in fresh}
    for field in resolutions:
        entry = current[field]
        previous = reviewed.get(field)
        if (
            entry.action != "conflict"
            or previous is None
            or previous.get("local") != entry.local
            or previous.get("remote") != entry.remote
        ):
            raise IntegrationError(
                "stale_sync_resolution",
                "The reviewed conflict changed; synchronize again before resolving it.",
            )
    decisions = decide(
        base,
        local,
        remote.projection,
        writable=writable,
        completion_verified=completion_verified(content, record),
        resolutions=resolutions,
    )
    accepted = accept_fields(base, decisions)
    pulls = {
        d.field: d.remote
        for d in decisions
        if d.action == "pull" and d.remote is not None
    }
    pushes = {
        d.field: d.local
        for d in decisions
        if d.action == "push" and d.local is not None
    }
    conflicts = tuple(asdict(d) for d in decisions if d.action == "conflict")
    blocked = tuple(
        asdict(d)
        for d in decisions
        if d.action.startswith("unsupported") or d.action == "completion_pending"
    )
    pending = tuple(d["field"] for d in (*conflicts, *blocked))
    revised = {
        **state,
        "base": asdict(accepted),
        "phase": "conflict" if conflicts else ("pending" if pending else "linked"),
        "pending": pending,
        "conflicts": conflicts,
        "blocked": blocked,
    }
    if pushes:
        revised = {
            **revised,
            "phase": "write_pending",
            "write_intent": {
                "identity": identity,
                "revision": remote.revision,
                "changes": pushes,
                "local": pushes,
                "observed_local": {**asdict(local), **pulls},
            },
        }
    result = _save(store, snapshot, revised, pulls)
    return synchronize(store, ref, connector) if pushes else result
