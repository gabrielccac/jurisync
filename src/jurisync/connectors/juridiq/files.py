"""Files and downloads via the mapped application routes and the tenant artifact store."""

from base64 import b64encode
from hashlib import sha256
from io import BytesIO
from mimetypes import guess_type
from typing import Any, Literal
from uuid import UUID

from jurisync.connectors.juridiq import parsers
from jurisync.connectors.juridiq.api import JuridiqApi, JuridiqError, _record, _segment, config
from jurisync.connectors.juridiq.reads import TIME_FILTERS, Filters, query, validate_fields
from jurisync.connectors.juridiq.writes import confirm
from jurisync.core import credentials
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.contracts import JuridiqArtifact, JuridiqRead

MAX_UPLOAD = 10_000_000
FILE_FIELDS = frozenset(
    ["id", "nodeId", "name", "path", "size", "type", "createdAt", "folderId", "folderName", "folderPath", "parentId"]
)
type Entity = Literal["person", "lawsuit"]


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
    resource: Literal["timesheet_report", "signed_document"],
    report_format: Literal["excel", "pdf"],
    record_id: str | None,
    filters: Filters,
) -> JuridiqArtifact:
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
    artifact = store.put(artifact_tenant(), name, BytesIO(content), pdf=pdf)
    return {
        "id": artifact.id,
        "name": artifact.name,
        "size": artifact.size,
        "pages": artifact.pages,
        "sha256": artifact.sha256,
        "expiresAt": artifact.metadata()["expiresAt"],
    }
