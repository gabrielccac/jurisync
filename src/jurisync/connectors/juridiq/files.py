"""Files and downloads via the mapped application routes and the tenant artifact store."""

from base64 import b64encode
from datetime import date
from hashlib import sha256
from io import BytesIO
from json import dumps, loads
from mimetypes import guess_type
from typing import Any, Literal
from uuid import UUID, uuid4

from jurisync.connectors.juridiq import parsers
from jurisync.connectors.juridiq.api import JuridiqApi, JuridiqError, _record, _segment, config
from jurisync.connectors.juridiq.reads import (
    FILE_SUMMARY,
    TIME_FILTERS,
    Filters,
    iso_date,
    positive_uuid,
    query,
    read_path_value,
    validate_fields,
    wiki_attachment_paths,
)
from jurisync.connectors.juridiq.writes import approval, confirm, explicit_ids, money, short_text, wiki_private
from jurisync.core import credentials
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.contracts import JuridiqArtifact, JuridiqRead

MAX_UPLOAD = 10_000_000
FILE_FIELDS = frozenset(
    ["id", "nodeId", "name", "path", "size", "type", "createdAt", "folderId", "folderName", "folderPath", "parentId"]
)
type Entity = Literal["person", "lawsuit"]
type Download = Literal[
    "timesheet_report", "signed_document", "drive_zip", "wiki_attachment", "letterhead_pdf", "report"
]


def artifact_tenant() -> str:
    tenant = credentials.tenant()
    return tenant or "juridiq-local-" + sha256(str(config()["sessionFile"]).encode()).hexdigest()


def _root(api: JuridiqApi, entity: Entity, record_id: str) -> str:
    office = _record(api.json("/user/me?scope=office")).get("office")
    if not isinstance(office, dict) or not office.get("id"):
        raise ValueError("Juridiq did not identify the current office.")
    module = "people" if entity == "person" else "lawSuits"
    return f"offices/{UUID(office['id'])}/documents/{module}/{UUID(record_id)}"


def _node(api: JuridiqApi, root: str, node_id: str, *, allow_root: bool = False) -> dict[str, Any]:
    node = _record(api.json(f"/file/nodes/{UUID(node_id)}"))
    path = node.get("path")
    if not isinstance(path, str) or any(part in {".", ".."} for part in path.split("/")):
        raise ValueError("Juridiq did not return a valid path for the node.")
    if (allow_root and path == root) or path.startswith(root + "/"):
        return node
    raise ValueError("This node is outside the selected record's files.")


def _project_listing(value: Any, key: str) -> dict[str, Any]:
    data = _record(value)
    fields = {
        name: [parsers.select(row, FILE_FIELDS) for row in data[name]]
        for name in ("files", "folders")
        if isinstance(data.get(name), list)
    }
    counts = {name: value[name] for name in ("totalResults", "totalPages") if isinstance(value, dict) and name in value}
    return (
        counts
        | fields
        | {key: fields.get(key, [])}
        | ({"folderNodeId": data["folderNodeId"]} if "folderNodeId" in data else {})
    )


def list_files(
    api: JuridiqApi,
    entity: Entity,
    record_id: str,
    *,
    key: Literal["files", "folders"],
    nodes: bool,
    folder_id: str | None,
    name: str | None,
    depth: Literal["all", "level"],
    page: int,
    limit: int,
    offset: int,
    text_offset: int,
) -> JuridiqRead:
    if nodes:
        root = _root(api, entity, record_id)
        folder = _node(api, root, folder_id, allow_root=True)["path"] if folder_id else root
        path = "/file" + query({"folder": folder, "name": name, "page": page, "limit": limit})
    else:
        module = "people" if entity == "person" else "law-suits"
        path = f"/file/{module}/{UUID(record_id)}" + query(
            {"folderId": folder_id, "name": name, "depth": depth, "page": page, "limit": limit}
        )
    value = _project_listing(api.json(path), key)
    # The companion array can have different pagination; report only the requested rows.
    value.pop("folders" if key == "files" else "files", None)
    return parsers.read_result(
        value, list_key=key, page=page, limit=limit, offset=offset, text_offset=text_offset, pagination="page"
    )


def upload(
    api: JuridiqApi, person_id: str, artifact_id: str, folder_id: str | None, store: ArtifactStore
) -> dict[str, Any]:
    api.require_writes()
    artifact, stream = store.get(artifact_tenant(), artifact_id)
    with stream:
        if artifact.size > MAX_UPLOAD:
            raise ValueError("Juridiq accepts files up to 10 MB.")
        content = b64encode(stream.read()).decode("ascii")
    body: dict[str, Any] = {
        "file": {
            "name": artifact.name,
            "mime_type": guess_type(artifact.name)[0] or artifact.mime_type,
            "content_base64": content,
        },
    }
    if folder_id:
        body["folderId"] = str(UUID(folder_id))
    value = api._create(f"/file/people/{UUID(person_id)}/json", body, "file")
    return parsers.select(_record(value), FILE_FIELDS)


def create_folder(
    api: JuridiqApi, entity: Entity, record_id: str, name: str, parent_node_id: str | None
) -> dict[str, Any]:
    api.require_writes()
    if not name.strip() or any(character in name for character in "/\\") or name.strip() in {".", ".."}:
        raise ValueError("Supply a folder name without path separators.")
    root = _root(api, entity, record_id)
    body = {"subfolderName": name}
    if parent_node_id:
        _node(api, root, parent_node_id, allow_root=True)
        body["parentNodeId"] = parent_node_id
    else:
        body["parentFolderPath"] = root
    return _record(api._create("/file/sub-folders", body, "folder"))


def delete_node(
    api: JuridiqApi,
    entity: Entity,
    record_id: str,
    node_id: str,
    is_folder: bool,
    expected: str | None,
    dry_run: bool,
) -> dict[str, Any]:
    if not dry_run:
        api.require_writes()
    if not dry_run and not expected:
        raise ValueError("Use dryRun or supply expect.")
    root = _root(api, entity, record_id)
    node = _node(api, root, node_id)
    confirm(node, "name", expected, dry_run)
    if dry_run:
        return {"dryRun": True, "wouldDelete": parsers.select(node, FILE_FIELDS), "expectField": "name"}
    # A deletion endpoint can apply recursively. Confirm the type using the parent listing before choosing it.
    parent_path = node["path"].rsplit("/", 1)[0]
    path = "/file" + query({"folder": parent_path, "name": node["name"]})
    listing = _record(api.json(path))
    kind = "folders" if is_folder else "files"
    if not any(
        isinstance(row, dict) and (row.get("nodeId") or (row.get("id") if is_folder else None)) == node_id
        for row in listing.get(kind, [])
    ):
        raise ValueError("Juridiq did not list the node as the requested kind in its parent folder.")
    route = "/file/folder" if is_folder else "/file"
    return {"id": node_id, "result": api.json(route + query({"nodeId": node_id}), "DELETE")}


def download(
    api: JuridiqApi,
    store: ArtifactStore,
    resource: Download,
    report_format: Literal["excel", "pdf"],
    record_id: str | None,
    filters: Filters,
) -> JuridiqArtifact:
    if resource not in {"timesheet_report", "signed_document"}:
        return phase2_download(api, store, resource, record_id, filters)
    if resource == "timesheet_report":
        if record_id:
            raise ValueError("Use filters for a timesheet report.")
        validate_fields(filters, TIME_FILTERS)
        path = "/time-sheet/report" + query(filters | {"format": report_format})
        pdf = report_format == "pdf"
        name = "apontamentos.pdf" if pdf else "apontamentos.xlsx"
    else:
        if not record_id or filters:
            raise ValueError("Supply the signature id to download its signed document.")
        signature = _record(api.json(f"/signature/{UUID(record_id)}"))
        key = signature.get("documentKey")
        if signature.get("status") != "signed" or not key:
            raise ValueError("Juridiq has no signed document for this signature.")
        path = f"/signature/download/{_segment(key, 'documentKey')}"
        pdf, name = True, "documento-assinado.pdf"
    response = api.request(path, accept="*/*")
    if not 200 <= response.status_code < 300:
        raise JuridiqError(f"Juridiq returned HTTP {response.status_code} for the download.", response.status_code)
    content = response.content
    if not content.startswith(b"%PDF-" if pdf else b"PK\x03\x04"):
        raise JuridiqError("Juridiq did not return a file in the requested format.")
    return save_artifact(store, name, content, pdf=pdf)


def save_artifact(store: ArtifactStore, name: str, content: bytes, *, pdf: bool = False) -> JuridiqArtifact:
    artifact = store.put(artifact_tenant(), name, BytesIO(content), pdf=pdf)
    return {
        "id": artifact.id,
        "name": artifact.name,
        "size": artifact.size,
        "pages": artifact.pages,
        "sha256": artifact.sha256,
        "expiresAt": artifact.metadata()["expiresAt"],
    }


def _office_id(api: JuridiqApi) -> str:
    office = _record(api.json("/user/me?scope=office")).get("office")
    return positive_uuid(_record(office).get("id"))


def _drive_root(api: JuridiqApi, root_id: str) -> str:
    roots = api.json("/file/folders")
    if isinstance(roots, list):
        for row in roots:
            if isinstance(row, dict) and row.get("nodeId") == root_id:
                root = row.get("value")
                if (
                    isinstance(root, str)
                    and root.startswith(f"offices/{_office_id(api)}/")
                    and not any(part in {"", ".", ".."} for part in root.split("/"))
                ):
                    return root
    raise ValueError("Use a root node ID from file_roots.")


def _drive_folder(api: JuridiqApi, root: str, folder_id: str) -> str:
    node = _node(api, root, folder_id, allow_root=True)
    path = node["path"]
    if path != root and not any(
        row.get("nodeId", row.get("id")) == folder_id
        for row in _record(api.json("/file" + query({"folder": path.rsplit("/", 1)[0]}))).get("folders", [])
        if isinstance(row, dict)
    ):
        raise ValueError("Juridiq did not confirm the selected folder.")
    return path


def _drive_file(api: JuridiqApi, root: str, node_id: str) -> dict[str, Any]:
    node = _node(api, root, node_id)
    parent_path = node["path"].rsplit("/", 1)[0]
    result = _record(api.json("/file" + query({"folder": parent_path, "name": node.get("name")})))
    if not any(row.get("nodeId") == node_id for row in result.get("files", []) if isinstance(row, dict)):
        raise ValueError("Juridiq did not confirm the selected file.")
    return node


def drive_folder(
    api: JuridiqApi, record: str, filters: Filters, *, page: int, limit: int, offset: int, text_offset: int
) -> JuridiqRead:
    validate_fields(filters, "rootNodeId kind", "rootNodeId")
    kind = filters.get("kind", "files")
    if kind not in ("files", "folders"):
        raise ValueError("Use kind files or folders.")
    root = _drive_root(api, positive_uuid(filters["rootNodeId"]))
    path = _drive_folder(api, root, record)
    value = api.json("/file" + query({"folder": path, "page": page, "limit": limit}))
    data = _record(value)
    result = parsers.fields(value, "totalPages totalResults")
    result[kind] = parsers.fields(
        data.get(kind, []), FILE_SUMMARY + " order", type=lambda v: parsers.fields(v, "extension formatted")
    )
    return parsers.read_result(
        result, list_key=kind, page=page, limit=limit, offset=offset, text_offset=text_offset, pagination="page"
    )


def _artifact_bytes(store: ArtifactStore, artifact_id: Any, maximum: int) -> tuple[str, str, bytes]:
    artifact, stream = store.get(artifact_tenant(), short_text(artifact_id))
    with stream:
        if artifact.size > maximum:
            raise ValueError("The input artifact exceeds the size limit.")
        content = stream.read(maximum + 1)
    if not content or len(content) != artifact.size:
        raise ValueError("The input artifact could not be read.")
    return artifact.name, guess_type(artifact.name)[0] or artifact.mime_type, content


def multipart_file(name: str, mime: str, content: bytes) -> tuple[str, bytes]:
    boundary = uuid4().hex
    safe_name = name.replace('"', "_").replace("\r", "").replace("\n", "")
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe_name}"'
        f"\r\nContent-Type: {mime}\r\n\r\n"
    )
    return f"multipart/form-data; boundary={boundary}", head.encode() + content + f"\r\n--{boundary}--\r\n".encode()


FILE_CREATES = {
    "drive_file": "artifactId rootNodeId folderNodeId",
    "wiki_attachment": "artifactId pageId",
    "transaction_import": "billId content rowKey",
}
FILE_UPDATES = {
    "drive_rename": "rootNodeId newName",
    "drive_move": "rootNodeId destinationNodeId",
    "drive_reorder": "rootNodeId nodeIds",
}
DOWNLOAD_FIELDS = {
    "timesheet_report": TIME_FILTERS,
    "signed_document": "",
    "drive_zip": "rootNodeId nodeIds",
    "wiki_attachment": "attachmentId",
    "letterhead_pdf": "artifactId",
    "report": "job",
}


def create_drive_record(api: JuridiqApi, store: ArtifactStore, resource: str, body: dict[str, Any]) -> dict[str, Any]:
    api.require_writes()
    names = FILE_CREATES[resource]
    validate_fields(body, names, names)
    if resource == "wiki_attachment":
        page_id = positive_uuid(body["pageId"])
        wiki_private(api, page_id)
        name, mime, content = _artifact_bytes(store, body["artifactId"], 20_000_000)
        response = api.request(
            f"/wiki/pages/{page_id}/attachments", "POST", multipart=multipart_file(name, mime, content)
        )
        if not 200 <= response.status_code < 300:
            raise JuridiqError(f"Juridiq rejected the attachment (HTTP {response.status_code}).", response.status_code)
        value = _record(response.json())
        path = _wiki_attachment_path(value.get("path"), _office_id(api))
        reference = store.put(
            artifact_tenant(),
            "juridiq-wiki-attachment.json",
            BytesIO(dumps({"pageId": page_id, "path": path}).encode()),
            pdf=False,
        )
        return {**parsers.fields(value, "name mime size"), "attachmentId": reference.id, "pageId": page_id}
    name, mime, content = _artifact_bytes(store, body["artifactId"], MAX_UPLOAD)
    if name in {".", ".."} or any(character in name for character in "/\\"):
        raise ValueError("The artifact name must be a filename.")
    root = _drive_root(api, positive_uuid(body["rootNodeId"]))
    folder = _drive_folder(api, root, positive_uuid(body["folderNodeId"]))
    staged = _record(
        api.json(
            "/file/uploads",
            "POST",
            {
                "path": f"{folder}/{name}",
                "contentType": mime,
                "size": len(content),
            },
        )
    )
    signed_headers = _record(staged.get("headers"))
    signed_mime = signed_headers.get("Content-Type", signed_headers.get("content-type", mime))
    if signed_mime != mime:
        raise ValueError("Juridiq returned an unexpected upload content type.")
    key = short_text(staged.get("key"), 2000)
    api.signed_file("PUT", short_text(staged.get("uploadUrl"), 8192), content=content, mime=mime)
    value = _record(api._create("/file/uploads/complete", {"key": key, "name": name}, "file"))
    return parsers.fields(value, FILE_SUMMARY, type=lambda v: parsers.fields(v, "extension formatted"))


def update_drive_record(
    api: JuridiqApi, resource: str, record: str, body: dict[str, Any], expected: str | None, dry_run: bool
) -> dict[str, Any]:
    api.require_writes()
    names = FILE_UPDATES[resource]
    validate_fields(body, names, names)
    root = _drive_root(api, positive_uuid(body["rootNodeId"]))
    if resource == "drive_reorder":
        parent = _drive_folder(api, root, record)
        ordered = explicit_ids(body["nodeIds"])
        listing = _record(api.json("/file" + query({"folder": parent, "limit": 100})))
        children = [row for row in listing.get("files", []) + listing.get("folders", []) if isinstance(row, dict)]
        current = [row.get("nodeId", row.get("id")) for row in children]
        if (
            listing.get("totalPages", 1) > 1
            or not current
            or len(current) != len(ordered)
            or set(current) != set(ordered)
        ):
            raise ValueError("Supply every immediate child ID once for a folder of up to 50 items.")
        affected = parsers.fields(children, FILE_SUMMARY + " order")
        request = {"parentNodeId": record, "nodeIds": ordered}
        path, method = "/file/reorder", "POST"
    else:
        node = _drive_file(api, root, record)
        affected = parsers.fields(node, FILE_SUMMARY)
        request = {"nodeId": record, "type": "file"}
        if resource == "drive_rename":
            name = short_text(body["newName"])
            if any(character in name for character in "/\\") or name.strip() in {".", ".."}:
                raise ValueError("Supply a filename without path separators.")
            request["newName"] = name
            path, method = "/file", "PATCH"
        else:
            destination = positive_uuid(body["destinationNodeId"])
            _drive_folder(api, root, destination)
            request["destinationNodeId"] = destination
            path, method = "/file/move", "POST"
    preview = approval(resource, request, affected, expected, dry_run)
    if preview is not None:
        return preview
    value = _record(api.json(path, method, request))
    return {
        "nodeId": record,
        **parsers.fields(value, "name movedObjects"),
        **({"nodeIds": request["nodeIds"]} if resource == "drive_reorder" else {}),
    }


def _wiki_attachment_path(value: Any, office: str) -> str:
    path = short_text(value, 2000)
    parts = path.split("/")
    if len(parts) != 5 or parts[:3] != ["offices", office, "wiki"] or parts[-1] in {"", ".", ".."} or "\\" in path:
        raise ValueError("The wiki attachment is outside the current office.")
    positive_uuid(parts[3])
    return path


def tenant_reference(store: ArtifactStore, reference_id: Any, kind: str) -> dict[str, Any]:
    artifact, stream = store.get(artifact_tenant(), short_text(reference_id))
    with stream:
        if artifact.name != f"juridiq-{kind}.json" or artifact.size > 4096:
            raise ValueError("Use a Juridiq reference issued for this operation.")
        return _record(loads(stream.read(4097)))


def phase2_download(
    api: JuridiqApi,
    store: ArtifactStore,
    resource: Download,
    record_id: str | None,
    filters: Filters,
) -> JuridiqArtifact:
    fields = DOWNLOAD_FIELDS[resource]
    validate_fields(filters, fields, fields)
    if bool(record_id) != (resource == "wiki_attachment"):
        raise ValueError("Supply id only for a wiki attachment's page.")
    if resource == "drive_zip":
        root = _drive_root(api, positive_uuid(filters["rootNodeId"]))
        ids = explicit_ids(filters["nodeIds"], maximum=25)
        for node_id in ids:
            _drive_file(api, root, node_id)
        response = api.request(
            "/file/zip", "POST", {"items": [{"nodeId": item, "type": "file"} for item in ids]}, accept="*/*"
        )
        name, magic = "arquivos.zip", b"PK\x03\x04"
    elif resource == "wiki_attachment":
        page_id = positive_uuid(record_id)
        page = _record(api.json(f"/wiki/pages/{page_id}"))
        if page.get("id") != page_id:
            raise ValueError("Juridiq did not confirm access to the wiki page.")
        attachment_id = short_text(filters["attachmentId"])
        if "-" in attachment_id:
            raw_path = wiki_attachment_paths(page.get("content")).get(positive_uuid(attachment_id))
        else:
            reference = tenant_reference(store, attachment_id, "wiki-attachment")
            if reference.get("pageId") != page_id:
                raise ValueError("The attachment does not belong to that page.")
            raw_path = reference.get("path")
        path = _wiki_attachment_path(raw_path, _office_id(api))
        result = _record(api.json("/wiki/attachments/url" + query({"path": path})))
        response = api.signed_file("GET", short_text(result.get("url"), 8192))
        name, magic = path.rsplit("/", 1)[-1], b""
    elif resource == "letterhead_pdf":
        name, mime, content = _artifact_bytes(store, filters["artifactId"], MAX_UPLOAD)
        if not name.lower().endswith(".docx") or not content.startswith(b"PK\x03\x04"):
            raise ValueError("Supply a DOCX artifact.")
        response = api.request(
            "/document-template/letterhead/convert",
            "POST",
            accept="application/pdf",
            multipart=multipart_file(name, mime, content),
        )
        name, magic = "papel-timbrado.pdf", b"%PDF-"
    else:
        job_id = report_id(store, filters["job"])
        if _record(api.json(f"/reports/status/{job_id}")).get("status") != "completed":
            raise ValueError("Check report_status until the report is completed.")
        response = api.request(f"/reports/download/{job_id}", accept="*/*")
        name, magic = "relatorio.xlsx", b"PK\x03\x04"
    if not 200 <= response.status_code < 300:
        raise JuridiqError(f"Juridiq returned HTTP {response.status_code} for the download.", response.status_code)
    if not response.content or not response.content.startswith(magic):
        raise JuridiqError("Juridiq did not return a file in the requested format.")
    return save_artifact(store, name, response.content, pdf=magic == b"%PDF-")


def report_id(store: ArtifactStore, job: Any) -> str:
    return positive_uuid(tenant_reference(store, job, "report-job").get("jobId"))


REPORTS = {
    "audiences": ("initialDate finalDate", {"title": "Título"}),
    "lawsuits": ("processNumber", {"processNumber": "Número do processo"}),
    "people": ("name", {"name": "Nome"}),
    "tasks": ("title initialDate finalDate", {"title": "Título"}),
    "partners": ("partnerId", {"name": "Nome"}),
    "partners-metrics": ("startDate endDate partnerId", {}),
}
IMPORT_FILTERS = "billId content"


def report(
    api: JuridiqApi,
    store: ArtifactStore,
    resource: str,
    filters: Filters,
) -> dict[str, Any]:
    if resource == "report_status":
        validate_fields(filters, "job", "job")
        job_id = report_id(store, filters["job"])
        value = _record(api.json(f"/reports/status/{job_id}"))
        return parsers.fields(value, "status progress")
    report_type = filters.get("type")
    if not isinstance(report_type, str) or report_type not in REPORTS:
        raise ValueError("Choose a supported report type using juridiq_get_record_fields.")
    fields, columns = REPORTS[report_type]
    validate_fields(filters, "type fields " + fields, fields)
    scoped = {key: filters[key] for key in fields.split()}
    for first, last in (("initialDate", "finalDate"), ("startDate", "endDate")):
        if first in scoped:
            start, end = (date.fromisoformat(iso_date(scoped[key])) for key in (first, last))
            if not 0 <= (end - start).days <= 31:
                raise ValueError("Use an ordered report interval of at most 31 days.")
    if "partnerId" in scoped:
        scoped["partnerId"] = positive_uuid(scoped["partnerId"])
    if "processNumber" in scoped:
        scoped["processNumber"] = read_path_value("lawsuit_registration_preview", scoped["processNumber"])
    for key in ("name", "title"):
        if key in scoped and len(short_text(scoped[key]).strip()) < 3:
            raise ValueError("Use at least three characters for the report search.")
    requested = filters.get("fields", list(columns))
    if not isinstance(requested, list) or len(requested) != len(set(requested)) or not set(requested) <= columns.keys():
        raise ValueError("Choose only the allowed columns for this report.")
    if columns and not requested:
        raise ValueError("Choose at least one report column.")
    body: dict[str, Any] = {
        "type": report_type,
        "format": "excel",
        "fileName": "relatorio",
        "filters": scoped,
    }
    if report_type == "partners-metrics":
        body["section"] = "all"
        scoped["periodType"] = "custom"
    else:
        body["selectedFields"] = [{"id": key, "label": columns[key]} for key in requested]
    value = _record(api._create(f"/reports/{report_type}", body, "report job"))
    job_id = positive_uuid(value.get("jobId"))
    reference = store.put(
        artifact_tenant(), "juridiq-report-job.json", BytesIO(dumps({"jobId": job_id}).encode()), pdf=False
    )
    return {"job": reference.id, **parsers.fields(value, "status")}


def import_preview(api: JuridiqApi, bill_id: Any, content: Any) -> dict[str, Any]:
    wallet = positive_uuid(bill_id)
    csv_content = short_text(content, 50_000)
    bill = _record(api.json(f"/financial/bills/{wallet}"))
    if bill.get("id") != wallet or "bankAccount" not in bill or bill["bankAccount"] is not None:
        raise ValueError("Use a verified standalone wallet.")
    return _record(
        api.json(
            "/financial/transactions/import/preview",
            "POST",
            {"billId": wallet, "format": "csv", "content": csv_content},
        )
    )


def import_one(api: JuridiqApi, body: dict[str, Any], expected: str | None, dry_run: bool) -> dict[str, Any]:
    api.require_writes()
    validate_fields(body, IMPORT_FILTERS + " rowKey", IMPORT_FILTERS + " rowKey")
    key = short_text(body["rowKey"])
    wallet = positive_uuid(body["billId"])
    result = import_preview(api, wallet, body["content"])
    rows = result.get("rows", [])
    row = next((row for row in rows if isinstance(row, dict) and row.get("key") == key), {})
    if row.get("status") != "new" or row.get("match") or row.get("suggestion") or result.get("statement"):
        raise ValueError("Select one new CSV row without a reconciliation candidate.")
    amount = row.get("amount")
    if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount == 0:
        raise ValueError("The selected row has no valid nonzero amount.")
    row = {
        "key": key,
        "date": iso_date(row.get("date")),
        "description": short_text(row.get("description"), 1000),
        "amount": float(money(abs(amount))) * (1 if amount > 0 else -1),
        "markAsPaid": False,
    }
    payload = {"billId": wallet, "source": "csv", "rows": [row]}
    preview = approval("transaction_import", payload, {"billId": wallet, "row": row}, expected, dry_run)
    if preview is not None:
        return preview
    value = _record(api._create("/financial/transactions/import", payload, "transaction import"))
    return parsers.fields(value, "created reconciled skippedDuplicates skippedClosed")
