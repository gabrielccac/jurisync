"""MCP tools for the Juridiq record, finance and file operations."""

from collections.abc import Callable
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field, JsonValue

from jurisync.connectors.juridiq import files, parsers, reads, writes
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
CREATE_SCHEMA: dict[str, JsonValue] = {
    "enum": [*[k for k, v in writes.MUTATIONS.items() if v.create], *files.FILE_CREATES]
}
UPDATE_SCHEMA: dict[str, JsonValue] = {
    "enum": [*[k for k, v in writes.MUTATIONS.items() if v.update], *files.FILE_UPDATES]
}
CreateResource = Annotated[str, Field(json_schema_extra=CREATE_SCHEMA)]
UpdateResource = Annotated[str, Field(json_schema_extra=UPDATE_SCHEMA)]
DeleteResource = Annotated[str, Field(json_schema_extra={"enum": [k for k, v in writes.MUTATIONS.items() if v.delete]})]
CONTINUE = "Repeat with next merged into the same arguments. textOffset resumes oversized JSON."


def _route[T](routes: dict[str, T], resource: str) -> T:
    if resource not in routes:
        raise ValueError("Unknown resource. Choose an option in the tool schema.")
    return routes[resource]


def register(
    server: JurisyncServer,
    api: JuridiqApi,
    allow_writes: bool,
    call: Callable[[Callable[[], Any]], dict[str, Any]],
    legacy_fields: Callable[[str], dict[str, Any]],
) -> None:
    store = ArtifactStore()

    @server.tool(title="Get Juridiq record fields", annotations=READ_ONLY)
    def juridiq_get_record_fields(resource: str) -> dict[str, Any]:
        """List supported filters and write fields for a resource. Use the resource name from the tool schema."""

        def describe() -> dict[str, Any]:
            read = reads.RECORD_READS.get(resource) or reads.FINANCE_READS.get(resource)
            write = writes.MUTATIONS.get(resource)
            data: dict[str, Any] = legacy_fields(resource)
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
                    update: dict[str, Any] = {
                        "fields": (write.fields + " " + write.update_only).split(),
                        "required": write.update_required.split(),
                    }
                    if resource in writes.CONFIRMED_CHANGES:
                        update.update(confirmation=True, requiresId=resource not in writes.BATCH_ID_IN_PAYLOAD)
                    data["update"] = update
                if write.delete:
                    data["delete"] = {
                        "expectField": "preview.expect" if resource == "wiki_page" else write.expect_field
                    }
            if resource in files.FILE_CREATES:
                create: dict[str, Any] = {
                    "fields": files.FILE_CREATES[resource].split(),
                    "required": files.FILE_CREATES[resource].split(),
                }
                if resource == "transaction_import":
                    create["confirmation"] = True
                data["create"] = create
            if resource in files.FILE_UPDATES:
                data["update"] = {
                    "fields": files.FILE_UPDATES[resource].split(),
                    "required": files.FILE_UPDATES[resource].split(),
                    "requiresId": True,
                    "confirmation": True,
                }
            if resource in files.DOWNLOAD_FIELDS:
                data["download"] = {"filters": files.DOWNLOAD_FIELDS[resource].split()}
            if resource == "report_export":
                data["read"]["types"] = {
                    kind: {"required": rule[0].split(), "fields": list(rule[1])} for kind, rule in files.REPORTS.items()
                }
            if not data:
                raise ValueError("Unknown resource. Choose an option in the read or write tool schema.")
            return data

        return call(describe)

    @server.tool(
        title="Read Juridiq records",
        annotations=READ_ONLY,
        description=(
            "Read cases, people, tasks, wiki, workflows, dashboards and reports. "
            "See juridiq_get_record_fields. " + CONTINUE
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
            if resource == "drive_folder":
                if id is None or cursor:
                    raise ValueError("Supply the folder node as id and use page for pagination.")
                return files.drive_folder(
                    api, str(id), filters or {}, page=page, limit=limit, offset=offset, text_offset=textOffset
                )
            if resource in {"report_export", "report_status"}:
                if id or page != 1 or cursor or offset or textOffset:
                    raise ValueError("Use filters only for report jobs.")
                return {"result": files.report(api, store, resource, filters or {}), "next": None}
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
        description=("Read finance and interest calculations. See juridiq_get_record_fields. " + CONTINUE),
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
            if resource == "transaction_import_preview":
                if id or page != 1 or cursor:
                    raise ValueError("Use filters and offset for the CSV preview.")
                args = filters or {}
                reads.validate_fields(args, files.IMPORT_FILTERS, files.IMPORT_FILTERS)
                value = files.import_preview(api, args["billId"], args["content"])
                projected = parsers.fields(
                    value,
                    "errorCount needsMapping",
                    rows=reads.shape("key date amount type status"),
                    summary=reads.shape("total new duplicate closed matched suggested income expense"),
                )
                return parsers.read_result(
                    projected,
                    list_key="rows",
                    page=1,
                    limit=limit,
                    offset=offset,
                    text_offset=textOffset,
                    pagination="local",
                )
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
        resource: files.Download,
        format: Literal["excel", "pdf"] = "excel",
        id: UUID | None = None,
        filters: reads.Filters | None = None,
    ) -> JuridiqArtifact:
        """Save a file as a tenant artifact. See juridiq_get_record_fields."""
        with tool_errors("Juridiq"):
            return files.download(api, store, resource, format, str(id) if id else None, filters or {})

    if not allow_writes:
        return

    @server.tool(title="Create Juridiq record", annotations=WRITE)
    def juridiq_create_record(
        resource: CreateResource,
        payload: dict[str, Any],
        parentId: UUID | None = None,
        dryRun: bool = False,
        expect: Expected | None = None,
    ) -> dict[str, Any]:
        """Create a record. See juridiq_get_record_fields. Wiki note comments may notify. Task timesheets start a timer."""

        def run() -> dict[str, Any]:
            if resource in files.FILE_CREATES:
                if parentId:
                    raise ValueError("Use fields in payload for this resource.")
                if resource == "transaction_import":
                    return files.import_one(api, payload, expect, dryRun)
                if dryRun or expect is not None:
                    raise ValueError("This creation has no preview.")
                return files.create_drive_record(api, store, resource, payload)
            return writes.mutate(
                api,
                "create",
                resource,
                None,
                str(parentId) if parentId else None,
                payload,
                dry_run=dryRun,
                expected=expect,
            )

        return call(run)

    @server.tool(title="Update Juridiq record", annotations=DESTRUCTIVE)
    def juridiq_update_record(
        resource: UpdateResource,
        payload: dict[str, Any],
        id: UUID | None = None,
        parentId: UUID | None = None,
        dryRun: bool = False,
        expect: Expected | None = None,
    ) -> dict[str, Any]:
        """Update records. See juridiq_get_record_fields. For confirmed operations use dryRun, then pass its expect."""

        def run() -> dict[str, Any]:
            if resource in files.FILE_UPDATES:
                if id is None or parentId:
                    raise ValueError("Supply the file or parent folder node as id.")
                return files.update_drive_record(api, resource, str(id), payload, expect, dryRun)
            return writes.mutate(
                api,
                "update",
                resource,
                str(id) if id else None,
                str(parentId) if parentId else None,
                payload,
                dry_run=dryRun,
                expected=expect,
            )

        return call(run)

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
