"""Saved documents and inline attachments for ADVBOX file and task tools."""

import base64
import binascii
import mimetypes
from typing import Annotated

from pydantic import BaseModel, Field

from jurisync.connectors.advbox.documents import UPLOAD_EXTENSIONS
from jurisync.core.documents_dir import resolve_saved_document
from jurisync.core.errors import InputError
from jurisync.core.mcp import (
    tool_error,
)


class Attachment(BaseModel):
    filename: Annotated[str, Field(min_length=1, max_length=255)]
    contentBase64: Annotated[str, Field(min_length=1)]
    contentType: Annotated[str, Field(max_length=127)] = "application/pdf"


MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
ATTACHMENT_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".mp3", ".txt"}
# A customer's cloud takes every type ADVBOX's upload accepts (office documents, images, audio, video, zip, msg).
UPLOAD_SUFFIXES = UPLOAD_EXTENSIONS


def _saved_files(names, suffixes=ATTACHMENT_SUFFIXES):
    """Read files that another tool saved in the shared documents folder (confined to that folder)."""
    files = []
    for name in names:
        path = resolve_saved_document(name)
        if path.suffix.lower() not in suffixes:
            raise ValueError(f"Attachment {name} is not a supported type ({', '.join(sorted(suffixes))})")
        data = path.read_bytes()
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"Attachment {name} is larger than {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
        files.append(
            {
                "filename": path.name,
                "bytes": data,
                "contentType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            }
        )
    return files


def _load_attachments(attachments, names, per):
    """Inline base64 attachments plus files saved in the shared documents folder, at most MAX_ATTACHMENTS."""
    if len(attachments) + len(names) > MAX_ATTACHMENTS:
        raise ValueError(f"At most {MAX_ATTACHMENTS} attachments per {per}")
    try:
        files = [
            {
                "filename": item.filename,
                "bytes": base64.b64decode(item.contentBase64, validate=True),
                "contentType": item.contentType,
            }
            for item in attachments
        ]
    except binascii.Error:
        raise tool_error("ADVBOX", InputError("attachment content is not valid base64")) from None
    return files + _saved_files(names)
