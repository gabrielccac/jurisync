"""ADVBOX customer cloud listing, downloads, folder creation and uploads."""

import json
from typing import Annotated, Any

from mcp.types import CallToolResult, ContentBlock, TextContent
from pydantic import Field

from jurisync.connectors.advbox.attachments import (
    _saved_files,
)
from jurisync.connectors.advbox.documents import UPLOAD_EXTENSIONS, check_upload_names
from jurisync.connectors.advbox.toolkit import (
    Id,
    call,
    write,
)
from jurisync.core import upload_links
from jurisync.core.mcp import (
    READ_ONLY,
    WRITE,
    WRITE_IDEMPOTENT,
)


def _text(value):
    return TextContent(type="text", text=value)


MAX_UPLOAD_FILES = 10


# A customer's cloud takes every type ADVBOX's upload accepts (office documents, images, audio, video, zip, msg).
UPLOAD_SUFFIXES = UPLOAD_EXTENSIONS


FolderPath = Annotated[
    str,
    Field(
        max_length=255,
        pattern=r"^[^\\\x00-\x1f]*$",
        description="Customer folder path as advbox_list_files lists it; empty = root.",
    ),
]


def register(server, documents, *, hosted):
    @server.tool(
        name="advbox_list_files",
        title="List ADVBOX customer files",
        description="Folders (with zipUrl) and files (with url, fileId, size) of a customer; files are customer-scoped. search finds a file by name in every folder; save one with advbox_download_file. Read-only.",
        annotations=READ_ONLY,
    )
    def list_files(
        customerId: Id,
        folder: Annotated[
            str,
            Field(max_length=255, description="Subfolder path as listed; empty = root."),
        ] = "",
        search: Annotated[str, Field(max_length=100, description="File name text, across all folders.")] = "",
    ) -> dict[str, Any]:
        return call(lambda: documents.list_customer_files(customerId, folder, search))

    @server.tool(
        name="advbox_download_file",
        title="Download ADVBOX file",
        description="Save a file (url) or folder zip (zipUrl) from advbox_list_files as a new local file (never overwrites); PDFs return text.",
        annotations=WRITE,
    )
    def download_file(
        url: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2048,
                description="URL from advbox_list_files.",
            ),
        ],
        filename: Annotated[
            str | None,
            Field(min_length=1, max_length=255, description="Save-as name; default from the URL."),
        ] = None,
    ) -> CallToolResult:
        metadata = call(lambda: documents.download_file(url, filename=filename))
        markdown = metadata.pop("markdown", None)
        structured = {**metadata, "textReturned": bool(markdown)}
        content: list[ContentBlock] = [_text(json.dumps(structured, ensure_ascii=False, indent=2))]
        if markdown:
            content.append(_text(f"Extracted PDF Markdown:\n\n{markdown}"))
        return CallToolResult(content=content, structured_content=structured)

    @server.tool(
        name="advbox_download_folder",
        title="Download and parse ADVBOX folder",
        description="Download and parse up to maxFiles of a customer folder and subfolders: PDF text per file, totals, truncation flag.",
        annotations=WRITE,
    )
    def download_folder(
        customerId: Id,
        folder: Annotated[str, Field(min_length=1, max_length=255, description="Folder path from advbox_list_files.")],
        maxFiles: Annotated[int, Field(ge=1, le=100)] = 50,
        ocr: Annotated[bool, Field(description="OCR scanned PDFs (slower).")] = True,
    ) -> CallToolResult:
        result = call(lambda: documents.download_folder(customerId, folder, max_files=maxFiles, ocr=ocr))
        files = result.pop("files")
        structured = {**result, "filesParsed": sum(1 for file in files if file.get("markdown"))}
        content: list[ContentBlock] = [_text(json.dumps(structured, ensure_ascii=False, indent=2))]
        content += [_text(f"--- {file['name']} ---\n\n{file['markdown']}") for file in files if file.get("markdown")]
        return CallToolResult(content=content, structured_content=structured)

    @server.tool(
        name="advbox_save_folder",
        title="Save an ADVBOX folder into the shared documents folder",
        description="Copy a customer folder (with subfolders), unparsed, into a shared-documents subfolder (e.g. for filing_prepare). Never overwrites (repeated names get a suffix); refused names are adjusted and reported with renamedFrom.",
        annotations=WRITE,
    )
    def save_folder(
        customerId: Id,
        folder: Annotated[str, Field(min_length=1, max_length=255, description="Folder path from advbox_list_files.")],
        into: Annotated[
            str,
            Field(
                pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
                description="Shared-documents subfolder, e.g. the filing runId.",
            ),
        ],
        maxFiles: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        return call(lambda: documents.save_folder(customerId, folder, into, max_files=maxFiles))

    @server.tool(
        name="advbox_create_folder",
        title="Create ADVBOX customer folder",
        description="Create a flat (one level) folder in a customer's files. Idempotent: an existing same-name folder is returned with existing=true. If creation is unconfirmed the error says it MAY exist. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=WRITE_IDEMPOTENT,
    )
    def create_folder(
        customerId: Id,
        name: Annotated[str, Field(min_length=1, max_length=40, description="One level, e.g. 'Documentos pessoais'.")],
        dryRun: Annotated[bool, Field(description="Send nothing. Use first.")] = False,
    ) -> dict[str, Any]:
        return write(lambda: documents.create_folder(customerId, name, dry_run=dryRun), dryRun)

    if hosted:

        @server.tool(
            name="advbox_upload_link",
            title="Create a link to upload local files",
            description="Give the user this one-use link (30 min) to choose files on their computer. Then pass the savedAs names to advbox_upload_files.",
            annotations=WRITE,
        )
        def upload_link(
            maxFiles: Annotated[int, Field(ge=1, le=MAX_UPLOAD_FILES)] = MAX_UPLOAD_FILES,
        ) -> upload_links.UploadLink:
            return write(lambda: upload_links.issue("advbox", UPLOAD_EXTENSIONS, maxFiles))

    local_file_flow = (
        " File on the user's computer → advbox_upload_link → user opens the link and chooses the file → advbox_upload_files with savedAs."
        if hosted
        else ""
    )

    @server.tool(
        name="advbox_upload_files",
        title="Upload files into an ADVBOX customer folder",
        description=(
            "Upload shared-document savedAs names into an existing customer folder ('' = root), up to 25 MB each. "
            "Returns storedName (<name>_<number>.<ext>). On clear refusal, attempts to roll back uploaded files. "
            "If the outcome is uncertain, list the folder before retrying to avoid copies. "
            "Writes are disabled by ADVBOX_ALLOW_WRITES=false." + local_file_flow
        ),
        annotations=WRITE,
    )
    def upload_files(
        customerId: Id,
        folder: Annotated[
            FolderPath,
            Field(description="Folder path from advbox_list_files, e.g. '00-PROTOCOLAR'; '' = root."),
        ],
        files: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=128)]],
            Field(
                min_length=1,
                max_length=MAX_UPLOAD_FILES,
                description='Shared-documents file names, no paths, e.g. ["procuracao.pdf"].',
            ),
        ],
        dryRun: Annotated[bool, Field(description="Check without uploading. Use first.")] = False,
    ) -> dict[str, Any]:
        def run():
            check_upload_names(files)
            loaded = _saved_files(files, UPLOAD_SUFFIXES)
            return documents.upload_files(customerId, folder, loaded, dry_run=dryRun)

        return write(run, dryRun)
