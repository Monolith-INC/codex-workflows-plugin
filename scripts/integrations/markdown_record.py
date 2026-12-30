"""Strict, versioned YAML frontmatter for the native board.

The gateway's internal key is derived from kind and the permanent numeric ID.
Legacy tracker_record documents remain readable for explicit reconciliation.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from scripts.vendor import yaml

from .contracts import IntegrationError

KINDS = {
    "epic": "Epic",
    "feature": "Feature",
    "user_story": "User Story",
    "task": "Task",
    "bug": "Bug",
}
PREFIXES = {
    "epic": "EPIC",
    "feature": "FEATURE",
    "user_story": "STORY",
    "task": "TASK",
    "bug": "BUG",
}
STATES = frozenset(("backlog", "ready", "in_progress", "done", "canceled"))
_FIELDS = {
    "title": "title",
    "state": "status",
    "description": "description",
    "parentId": "parent_id",
    "createdAt": "created_at",
    "updatedAt": "updated_at",
    "links": "links",
    "boardPath": "board_path",
    "creation": "creation",
    "checkpointArtifactOrder": "checkpoint_artifact_order",
    "readyCycle": "ready_cycle",
    "doneCorrections": "done_corrections",
    "completion_pending": "completion_pending",
    "source": "source",
    "source_snapshot": "source_snapshot",
    "source_provider": "source_provider",
    "source_id": "source_id",
    "source_scope": "source_scope",
    "source_copy_pending": "source_copy_pending",
    "sync": "sync",
    "import_identity": "import_identity",
    "migration_source": "migration_source",
    "import_fingerprint": "import_fingerprint",
    "import_createdAt": "import_created_at",
    "import_updatedAt": "import_updated_at",
    "import_status": "import_status",
    "import_context": "import_context",
    "import_attachments": "import_attachments",
}
_REQUIRED = frozenset(
    (
        "title",
        "state",
        "description",
        "parentId",
        "createdAt",
        "updatedAt",
        "links",
        "boardPath",
    )
)
_SCHEMA = frozenset(
    ("tracker_schema", "id", "type", "provider", "work_item_type", "language")
)


class StrictLoader(yaml.SafeLoader):
    """No duplicate keys, aliases, or arbitrary Python object constructors."""

    def compose_node(self, parent, index):
        if (
            self.check_event(yaml.AliasEvent)
            or getattr(self.peek_event(), "anchor", None) is not None
        ):
            raise yaml.YAMLError(
                "Aliases and anchors are not allowed in tracker metadata"
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise yaml.YAMLError("Expected unique string metadata keys")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _invalid(message: str):
    return IntegrationError("local_storage_error", message)


def _json_shape(value):
    if value is None or type(value) in (str, bool, int):
        return True
    if isinstance(value, list):
        return all(map(_json_shape, value))
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _json_shape(item) for key, item in value.items()
        )
    return False


def _validated(record: dict[str, Any]):
    kind, key = record.get("kind"), record.get("key")
    number = re.fullmatch(r"([A-Z]+)-(\d{4,})", key) if isinstance(key, str) else None
    if (
        not isinstance(kind, str)
        or kind not in KINDS
        or number is None
        or number.group(1) != PREFIXES[kind]
        or int(number.group(2)) < 1
        or record.get("id") != key
        or set(record) - set(_FIELDS) - {"id", "key", "kind"}
        or not set(record) >= _REQUIRED
        or not _json_shape(record)
        or not isinstance(record["state"], str)
        or record["state"] not in STATES
        or any(
            not isinstance(record[field], str)
            for field in ("title", "description", "createdAt", "updatedAt", "boardPath")
        )
        or not record["title"].strip()
        or "\n" in record["title"]
        or "\r" in record["title"]
        or not isinstance(record["links"], list)
        or (record["parentId"] is not None and not isinstance(record["parentId"], str))
    ):
        raise _invalid(
            "Invalid or unmapped tracker metadata; reconcile it before writing."
        )
    migration = record.get("migration_source")
    if migration is not None and (
        not isinstance(migration, dict)
        or set(migration) != {"id", "scope", "revision"}
        or not all(isinstance(migration[k], str) and migration[k] for k in migration)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", migration["revision"])
    ):
        raise _invalid("Invalid migration source identity.")
    return number.group(2)


def metadata(record: dict[str, Any]) -> dict[str, Any]:
    number = _validated(record)
    return {
        "tracker_schema": 1,
        "id": number,
        "type": "ticket",
        "provider": "local",
        "work_item_type": KINDS[record["kind"]],
        "language": "en",
        **{alias: record[key] for key, alias in _FIELDS.items() if key in record},
    }


def encode_header(record: dict[str, Any]) -> str:
    return yaml.safe_dump(metadata(record), sort_keys=False, allow_unicode=True)


def parse_header(header: str) -> dict[str, Any]:
    try:
        data = yaml.load(header, Loader=StrictLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        raise _invalid(
            "Invalid YAML tracker metadata; reconcile the document."
        ) from exc
    if not isinstance(data, dict):
        raise _invalid("Missing tracker metadata.")
    return data


def decode_header(header: str) -> dict[str, Any]:
    data = parse_header(header)
    if "tracker_record" in data:
        legacy = data["tracker_record"]
        if "tracker_schema" in data or not isinstance(legacy, dict):
            raise _invalid("Ambiguous legacy tracker metadata.")
        return legacy
    if (
        data.get("tracker_schema") != 1
        or data.get("type") != "ticket"
        or data.get("provider") != "local"
        or data.get("language") != "en"
        or set(data) - _SCHEMA - set(_FIELDS.values())
    ):
        raise _invalid("Unsupported or unmapped tracker YAML fields.")
    kind = next(
        (key for key, value in KINDS.items() if data.get("work_item_type") == value),
        None,
    )
    number = data.get("id")
    if (
        kind is None
        or not isinstance(number, str)
        or not re.fullmatch(r"\d{4,}", number)
    ):
        raise _invalid("Invalid numeric tracker identity.")
    key = f"{PREFIXES[kind]}-{number}"
    result = {
        "id": key,
        "key": key,
        "kind": kind,
        **{field: data[alias] for field, alias in _FIELDS.items() if alias in data},
    }
    _validated(result)
    return result


def toolkit_header(record: dict[str, Any], *, transport_kind: str) -> str:
    """Agile's scalar transport header, not the board's authoritative schema."""
    number = _validated(record)
    values = {
        "type": "ticket",
        "provider": "local",
        "provider_id": number,
        "work_item_type": transport_kind,
        "status": record["state"],
        "title": record["title"],
        "language": "en",
    }
    return (
        "\n".join(
            f"{name}: {json.dumps(value, ensure_ascii=False)}"
            for name, value in values.items()
        )
        + "\n"
    )


def filename(record: dict[str, Any]) -> str:
    number = str(record["key"]).rsplit("-", 1)[1]
    kind = str(record["kind"]).replace("_", "-")
    if not re.fullmatch(r"[0-9]{4,}", number) or kind not in (
        "epic",
        "feature",
        "user-story",
        "task",
        "bug",
    ):
        raise IntegrationError(
            "invalid_work_item", "Invalid Markdown identity or kind."
        )
    title = (
        unicodedata.normalize("NFKD", record["title"])
        .encode("ascii", "ignore")
        .decode()
        .lower()
    )
    slug = re.sub(r"[^a-z0-9]+", "-", title).strip("-")[:120].rstrip("-") or "work-item"
    return f"{kind}-{number}-{slug}.md"
