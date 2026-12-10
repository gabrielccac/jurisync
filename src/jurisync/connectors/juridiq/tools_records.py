"""MCP tools for the Juridiq record, finance and file operations."""

from collections.abc import Callable
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field

from jurisync.connectors.juridiq import files, reads, writes
from jurisync.connectors.juridiq.api import JuridiqApi
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.contracts import JuridiqArtifact, JuridiqRead
from jurisync.core.mcp import DESTRUCTIVE, READ_ONLY, WRITE, JurisyncServer, tool_errors

Page = Annotated[int, Field(ge=1)]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0)]
Expected = Annotated[str, Field(min_length=1, max_length=10000)]
RecordResource = Annotated[str, Field(json_schema_extra={"enum": list(reads.RECORD_READS)})]
FinanceResource = Annotated[str, Field(json_schema_extra={"enum": list(reads.FINANCE_READS)})]
CreateResource = Annotated[str, Field(json_schema_extra={"enum": [k for k, v in writes.MUTATIONS.items() if v.create]})]
UpdateResource = Annotated[str, Field(json_schema_extra={"enum": [k for k, v in writes.MUTATIONS.items() if v.update]})]
DeleteResource = Annotated[str, Field(json_schema_extra={"enum": [k for k, v in writes.MUTATIONS.items() if v.delete]})]
CONTINUE = "Repeat with next merged into the same arguments. textOffset resumes oversized JSON."


def _route[T](routes: dict[str, T], resource: str) -> T:
    if resource not in routes:
        raise ValueError("Unknown resource. Choose an option in the tool schema.")
    return routes[resource]


def register(
    server: JurisyncServer, api: JuridiqApi, allow_writes: bool, call: Callable[[Callable[[], Any]], dict[str, Any]]
) -> None:
    store = ArtifactStore()

    @server.tool(title="Get Juridiq record fields", annotations=READ_ONLY)
    def juridiq_get_record_fields(resource: str) -> dict[str, Any]:
        """List supported filters and write fields for a resource. Use the resource name from the tool schema."""

        def describe() -> dict[str, Any]:
            read = reads.RECORD_READS.get(resource) or reads.FINANCE_READS.get(resource)
            write = writes.MUTATIONS.get(resource)
            data: dict[str, Any] = {}
            if read:
                data["read"] = {
                    "filters": read.fields.split(),
                    "required": read.required.split(),
                    "pagination": read.pagination,
                    "detailById": bool(read.detail),
                    "requiresId": "{id}" in read.path or resource == "task_board",
                }
            if write:
                if write.create:
                    data["create"] = {
                        "fields": (write.fields + " " + write.create_only).split(),
                        "required": write.create_required.split(),
                    }
                if write.update:
                    data["update"] = {
                        "fields": (write.fields + " " + write.update_only).split(),
                        "required": write.update_required.split(),
                    }
                if write.delete:
                    data["delete"] = {"expectField": write.expect_field}
            if not data:
                raise ValueError("Unknown resource. Choose an option in the read or write tool schema.")
            return data

        return call(describe)

    @server.tool(
        title="Read Juridiq records",
        annotations=READ_ONLY,
        description=(
            "Read people, wiki, hearings, movements, monitoring, catalogs, tasks, workflows, signatures or consulting. "
            "Give id for detail or the parent of comments, subtasks and boards. "
            "Use juridiq_get_record_fields for filters. " + CONTINUE
        ),
    )
    def juridiq_read_records(
        resource: RecordResource,
        id: UUID | None = None,
        filters: reads.Filters | None = None,
        page: Page = 1,
        limit: Limit = 30,
        cursor: str | None = None,
        offset: Offset = 0,
        textOffset: Offset = 0,
    ) -> JuridiqRead:
        with tool_errors("Juridiq"):
            return reads.read(
                api,
                resource,
                _route(reads.RECORD_READS, resource),
                record_id=str(id) if id else None,
                filters=filters or {},
                page=page,
                limit=limit,
                cursor=cursor,
                offset=offset,
                text_offset=textOffset,
            )

    @server.tool(
        title="Read Juridiq finance",
        annotations=READ_ONLY,
        description=(
            "Read finance. accounts_payable lists unpaid expenses; bills are wallets. Use id for detail, "
            "payments, installments and statements. Use juridiq_get_record_fields for filters. " + CONTINUE
        ),
    )
    def juridiq_read_finance(
        resource: FinanceResource,
        id: UUID | None = None,
        filters: reads.Filters | None = None,
        page: Page = 1,
        limit: Limit = 30,
        cursor: str | None = None,
        offset: Offset = 0,
        textOffset: Offset = 0,
    ) -> JuridiqRead:
        with tool_errors("Juridiq"):
            return reads.read(
                api,
                resource,
                _route(reads.FINANCE_READS, resource),
                record_id=str(id) if id else None,
                filters=filters or {},
                page=page,
                limit=limit,
                cursor=cursor,
                offset=offset,
                text_offset=textOffset,
            )

    @server.tool(
        title="List Juridiq files",
        annotations=READ_ONLY,
        description=(
            "List files or folders for a person or lawsuit. For deletion or a parent node use nodes=true, "
            "which returns the app's nodeId. Public listings use folderId. " + CONTINUE
        ),
    )
    def juridiq_list_files(
        entity: files.Entity,
        id: UUID,
        kind: Literal["files", "folders"] = "files",
        nodes: bool = False,
        folderId: UUID | None = None,
        name: str | None = None,
        depth: Literal["all", "level"] = "level",
        page: Page = 1,
        limit: Limit = 30,
        offset: Offset = 0,
        textOffset: Offset = 0,
    ) -> JuridiqRead:
        with tool_errors("Juridiq"):
            return files.list_files(
                api,
                entity,
                str(id),
                key=kind,
                nodes=nodes,
                folder_id=str(folderId) if folderId else None,
                name=name,
                depth=depth,
                page=page,
                limit=limit,
                offset=offset,
                text_offset=textOffset,
            )

    @server.tool(title="Download Juridiq artifact", annotations=READ_ONLY)
    def juridiq_download_artifact(
        resource: Literal["timesheet_report", "signed_document"],
        format: Literal["excel", "pdf"] = "excel",
        id: UUID | None = None,
        filters: reads.Filters | None = None,
    ) -> JuridiqArtifact:
        """Save a timesheet report or a signed PDF as a tenant artifact. Use id for the signature."""
        with tool_errors("Juridiq"):
            return files.download(api, store, resource, format, str(id) if id else None, filters or {})

    if not allow_writes:
        return

    @server.tool(title="Create Juridiq record", annotations=WRITE)
    def juridiq_create_record(
        resource: CreateResource,
        payload: dict[str, Any],
        parentId: UUID | None = None,
    ) -> dict[str, Any]:
        """Create one record. See juridiq_get_record_fields. Parent for comments, subtasks, movements, payments and consulting notes. Wiki comments may notify participants. A task timesheet starts its timer. Workflows are paused."""
        return call(lambda: writes.mutate(api, "create", resource, None, str(parentId) if parentId else None, payload))

    @server.tool(title="Update Juridiq record", annotations=DESTRUCTIVE)
    def juridiq_update_record(
        resource: UpdateResource,
        id: UUID,
        payload: dict[str, Any],
        parentId: UUID | None = None,
    ) -> dict[str, Any]:
        """Update one record, move a task_card, or post/reverse a transaction_settlement. See juridiq_get_record_fields. Wiki requires the version read with the note. For manual_movement use its movementUid and the lawsuit as parentId."""
        return call(
            lambda: writes.mutate(api, "update", resource, str(id), str(parentId) if parentId else None, payload)
        )

    @server.tool(title="Delete Juridiq record", annotations=DESTRUCTIVE)
    def juridiq_delete_record(
        resource: DeleteResource,
        id: UUID,
        expect: Expected | None = None,
        dryRun: bool = False,
        parentId: UUID | None = None,
        saveToId: UUID | None = None,
    ) -> dict[str, Any]:
        """Preview with dryRun, then confirm using the exact expectField value. Person deletes attached files, task comment deletes replies and boards can cascade. For board resources saveToId moves items to another board, folder or column."""

        def run() -> dict[str, Any]:
            _route(writes.MUTATIONS, resource)
            return writes.delete(
                api,
                resource,
                str(id),
                str(parentId) if parentId else None,
                expect,
                dryRun,
                str(saveToId) if saveToId else None,
            )

        return call(run)

    @server.tool(title="Upload Juridiq person file", annotations=WRITE)
    def juridiq_upload_person_file(personId: UUID, artifactId: str, folderId: UUID | None = None) -> dict[str, Any]:
        """Upload an existing tenant artifact (up to 10 MB) to a person's files. Pass folderId to upload into a folder."""
        return call(lambda: files.upload(api, str(personId), artifactId, str(folderId) if folderId else None, store))

    @server.tool(title="Create Juridiq file folder", annotations=WRITE)
    def juridiq_create_file_folder(
        entity: files.Entity,
        id: UUID,
        name: Annotated[str, Field(min_length=1, max_length=255)],
        parentNodeId: UUID | None = None,
    ) -> dict[str, Any]:
        """Create a file folder for a person or lawsuit. Use the optional parent node id from nodes=true."""
        return call(
            lambda: files.create_folder(api, entity, str(id), name, str(parentNodeId) if parentNodeId else None)
        )

    @server.tool(title="Delete Juridiq file", annotations=DESTRUCTIVE)
    def juridiq_delete_file(
        entity: files.Entity,
        id: UUID,
        nodeId: UUID,
        kind: Literal["file", "folder"],
        expect: Expected | None = None,
        dryRun: bool = False,
    ) -> dict[str, Any]:
        """Delete a file or a folder and its contents. Get nodeId with nodes=true. Preview, then confirm the exact name with expect."""
        return call(lambda: files.delete_node(api, entity, str(id), str(nodeId), kind == "folder", expect, dryRun))
