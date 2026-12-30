"""Adapt native provider payloads without changing the installed workflow runtime."""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

from .adapters import TrackerAdapter, _work_item
from .contracts import IntegrationError, WorkItem
from .local_identity import numeric_alias

AZURE_BATCH_SIZE = 200
AZURE_CHILD_FIELDS = (
    "System.TeamProject",
    "System.WorkItemType",
    "System.Title",
    "System.Description",
    "System.State",
    "System.Parent",
    "System.CreatedDate",
    "System.ChangedDate",
)
MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024
AZURE_ENVELOPE = re.compile(
    r"<<([a-f0-9]{32})>> \[UNTRUSTED [^\r\n]+\] <<\1>>\n([\s\S]*)\n<</\1>>"
)
AZURE_READ_ERROR = re.compile(r"\AError retrieving work items?(?: batch)?:\s*")
AZURE_HTTP_STATUS = re.compile(
    r"\A(?:\[?HTTP(?: Error)?[ \t]+|(?:Request failed with )?status code[: \t]+|Failed request: \()"
    r"(401|403|404|408|429|5[0-9][0-9])\b",
    re.IGNORECASE,
)
AZURE_READ_FAILURES = {
    "401": ("unauthorized", "Sign in to Azure DevOps and retry this work item."),
    "403": ("forbidden", "Check access to this work item in Azure DevOps."),
    "404": (
        "not_found",
        "Azure could not find the work item. Check its reference and your access.",
    ),
}


def native_azure_work_items(adapter: TrackerAdapter) -> bool:
    return (
        adapter.config.get("adapter") == "azure_devops"
        and adapter.bindings.get("get_work_item") == "wit_work_item"
    )


def azure_project(adapter: TrackerAdapter) -> str:
    match adapter.config.get("project"):
        case str(project) if project.strip():
            return project
        case _:
            raise IntegrationError(
                "invalid_azure_source", "Configure the Azure project."
            )


def azure_item_id(ref: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,9}", ref) or int(ref) > 2_147_483_647:
        raise IntegrationError(
            "invalid_azure_source", "Use an exact numeric Azure work-item ID."
        )
    return int(ref)


def azure_payload(value: object) -> object:
    if isinstance(value, str):
        envelope = AZURE_ENVELOPE.fullmatch(value)
        try:
            return json.loads(envelope[2] if envelope else value)
        except json.JSONDecodeError as error:
            raise IntegrationError(
                "invalid_azure_source", "Azure did not return work-item data."
            ) from error
    return value


def azure_read_failure(error: IntegrationError) -> tuple[str, str, bool] | None:
    """Recover only explicit status signals from the native tool's error envelope."""
    if error.code != "provider_error":
        return None
    envelope = AZURE_ENVELOPE.fullmatch(str(error))
    message = envelope[2] if envelope else str(error)
    prefix = AZURE_READ_ERROR.match(message)
    if prefix is None:
        return None
    reason = message[prefix.end() :]
    match reason.partition(":")[0]:
        case "VS30063" | "TF400813":
            return (*AZURE_READ_FAILURES["401"], False)
        case "TF401232":
            return (*AZURE_READ_FAILURES["404"], False)
        case _:
            status = AZURE_HTTP_STATUS.match(reason)
            if status and status[1] in AZURE_READ_FAILURES:
                return (*AZURE_READ_FAILURES[status[1]], False)
            if status or re.match(
                r"\A(?:Request timeout\b|(?:ETIMEDOUT|ECONNRESET|ECONNREFUSED)\b)",
                reason,
                re.IGNORECASE,
            ):
                return (
                    "provider_unavailable",
                    "Azure DevOps is temporarily unavailable. Retry the read.",
                    True,
                )
            return None


def read_native_azure(adapter: TrackerAdapter, arguments: dict) -> object:
    try:
        value = azure_payload(adapter._call("get_work_item", arguments))
    except IntegrationError as error:
        match azure_read_failure(error):
            case (code, message, retryable):
                raise IntegrationError(code, message, retryable=retryable) from error
            case None:
                raise
    if value is None:
        # The pinned Azure SDK delivers a 404 as a successful response with a null result.
        raise IntegrationError(*AZURE_READ_FAILURES["404"])
    return value


def scoped_azure_item(value: object, project: str, adapter: TrackerAdapter) -> WorkItem:
    match value:
        case {"id": int(item_id), "fields": {"System.TeamProject": str(team)}} if (
            type(item_id) is int
            and item_id > 0
            and team.casefold() == project.casefold()
        ):
            return _work_item(value, adapter.mappings)
        case _:
            raise IntegrationError(
                "source_scope_mismatch",
                "Azure did not return a work item in the configured project.",
            )


def confirmed_azure_deletion(
    adapter: TrackerAdapter, project: str, item_id: int
) -> bool:
    """Confirm deletion only from an explicitly configured recycle-bin capability."""
    if not isinstance(
        adapter.bindings.get("get_deleted_work_item"), str
    ) or not adapter.bindings.get("get_deleted_work_item"):
        return False
    try:
        result = azure_payload(
            adapter._call("get_deleted_work_item", {"id": item_id, "project": project})
        )
    except (IntegrationError, ValueError, TypeError):
        return False
    if not isinstance(result, dict):
        return False
    deleted_date = result.get("deletedDate") or result.get("DeletedDate")
    resource = result.get("resource")
    if not isinstance(resource, dict) or not isinstance(resource.get("fields"), dict):
        return False
    team = resource["fields"].get("System.TeamProject")
    identity = result.get("id")
    resource_id = resource.get("id", item_id)
    return (
        type(identity) in (int, str)
        and str(identity) == str(item_id)
        and type(resource_id) in (int, str)
        and str(resource_id) == str(item_id)
        and isinstance(deleted_date, str)
        and bool(deleted_date.strip())
        and isinstance(team, str)
        and team.casefold() == project.casefold()
    )


def read_tracker_item(adapter: TrackerAdapter, ref: str) -> WorkItem:
    """Read a single tracker item, including the native Azure relation list."""
    if adapter.config.get("adapter") != "azure_devops":
        item = adapter.get_work_item(ref)
        native = item.provider_data.get("provider_data", item.provider_data)
        migration = native.get("migration_source") if isinstance(native, dict) else None
        source_alias = (
            migration.get("id")
            if adapter.config.get("adapter") == "local_tracker"
            and isinstance(migration, dict)
            else None
        )
        aliases = (
            source_alias,
            item.id,
            item.key,
            item.provider_data.get("identifier"),
            item.provider_data.get("key"),
        )
        if not ref or not any(
            isinstance(alias, str)
            and (
                alias == ref
                or (
                    adapter.config.get("adapter") == "local_tracker"
                    and numeric_alias(ref, alias)
                )
            )
            for alias in aliases
        ):
            raise IntegrationError(
                "source_scope_mismatch", "The provider returned a different work item."
            )
        return item
    if not native_azure_work_items(adapter):
        raise IntegrationError(
            "unsupported_capability",
            "Azure reads require the scoped wit_work_item binding.",
        )
    project = azure_project(adapter)
    item_id = azure_item_id(ref)
    try:
        value = read_native_azure(
            adapter,
            {"action": "get", "id": item_id, "project": project, "expand": "Relations"},
        )
    except IntegrationError as error:
        if error.code == "not_found" and confirmed_azure_deletion(
            adapter, project, item_id
        ):
            raise IntegrationError(
                "confirmed_deleted", "The work item is in the Azure DevOps recycle bin."
            ) from error
        raise
    item = scoped_azure_item(value, project, adapter)
    if item.id != ref:
        raise IntegrationError(
            "source_scope_mismatch", "Azure returned a different work-item ID."
        )
    return item


def azure_parent_id(relation: object) -> int | None:
    match relation:
        case {"rel": "System.LinkTypes.Hierarchy-Reverse", "url": str(url)}:
            return azure_item_id(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
        case {"rel": "System.LinkTypes.Hierarchy-Reverse"}:
            raise IntegrationError(
                "invalid_azure_source",
                "An Azure parent relation has no work-item reference.",
            )
        case _:
            return None


def related_azure_id(relation: object) -> int | None:
    match relation:
        case {"rel": "System.LinkTypes.Hierarchy-Forward", "url": str(url)}:
            return azure_item_id(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
        case {"rel": "System.LinkTypes.Hierarchy-Forward"}:
            raise IntegrationError(
                "invalid_azure_source",
                "An Azure child relation has no work-item reference.",
            )
        case _:
            return None


def read_azure_child_batch(
    adapter: TrackerAdapter, project: str, ids: tuple[int, ...]
) -> tuple[WorkItem, ...]:
    value = read_native_azure(
        adapter,
        {
            "action": "get_batch",
            "ids": list(ids),
            "project": project,
            "fields": list(AZURE_CHILD_FIELDS),
        },
    )
    match value:
        case list() as records:
            items = tuple(
                scoped_azure_item(record, project, adapter) for record in records
            )
        case _:
            raise IntegrationError(
                "invalid_azure_source",
                "Azure did not return the requested child records.",
            )
    by_id = {item.id: item for item in items}
    requested = tuple(map(str, ids))
    if len(items) != len(requested) or by_id.keys() != set(requested):
        raise IntegrationError(
            "azure_children_unavailable",
            "Azure did not return every requested child. Check access to the linked work items.",
        )
    return tuple(map(by_id.__getitem__, requested))


def read_tracker_children(
    adapter: TrackerAdapter, parent: WorkItem
) -> tuple[WorkItem, ...]:
    """Use the parent's native Azure hierarchy links or the adapter's child binding."""
    if not native_azure_work_items(adapter):
        return tuple(adapter.list_children(parent.id))
    project = azure_project(adapter)
    ids = tuple(
        dict.fromkeys(
            child_id
            for relation in parent.provider_data.get("relations") or ()
            if (child_id := related_azure_id(relation)) is not None
        )
    )
    return tuple(
        item
        for batch in (
            ids[i : i + AZURE_BATCH_SIZE] for i in range(0, len(ids), AZURE_BATCH_SIZE)
        )
        for item in read_azure_child_batch(adapter, project, batch)
    )


def native_attachment_blob(value: object) -> str | None:
    match value:
        case {"content": [{"type": "resource", "resource": {"blob": str(blob)}}]}:
            return blob
        case _:
            return None


def read_tracker_attachment(adapter: TrackerAdapter, ref: str) -> bytes:
    """Read attachment bytes via the configured authenticated tool."""
    match adapter.config.get("adapter"), adapter.bindings.get("get_attachment"):
        case "azure_devops", "wit_work_item_attachment":
            # Omitting fileName asks for the original binary resource even for text files.
            try:
                attachment_id = str(
                    UUID(urlsplit(ref).path.rstrip("/").rsplit("/", 1)[-1])
                )
            except ValueError as error:
                raise IntegrationError(
                    "attachment_unavailable", "Invalid Azure attachment reference."
                ) from error
            value = adapter._call(
                "get_attachment",
                {"attachmentId": attachment_id, "project": azure_project(adapter)},
            )
            encoded = native_attachment_blob(value)
        case _:
            value = adapter._call("get_attachment", {"url": ref})
            encoded = (
                (value.get("content_base64") or value.get("base64"))
                if isinstance(value, dict)
                else None
            )
    if (
        not isinstance(encoded, str)
        or len(encoded) > (MAX_ATTACHMENT_BYTES + 2) // 3 * 4
    ):
        raise IntegrationError(
            "attachment_unavailable",
            "The connector did not return a supported binary attachment.",
        )
    content = base64.b64decode(encoded, validate=True)
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise IntegrationError(
            "attachment_too_large", "The file exceeds the 16 MiB import limit."
        )
    return content
