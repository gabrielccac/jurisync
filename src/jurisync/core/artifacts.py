"""Expiring files shared between the hosted HTTP API and tools, keyed by office."""

import hashlib
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from uuid import uuid4

from mcp.types import ResourceLink
from pypdf import PdfReader

from jurisync.core import file_lock
from jurisync.paths import STATE_DIR

URL_PATH = "/artifacts"
PDF = "application/pdf"
BINARY = "application/octet-stream"
CHUNK_SIZE = 64 * 1024
_ARTIFACT_ID = re.compile(r"[0-9a-f]{32}")
_OFFICE_DIR = re.compile(r"[0-9a-f]{64}")
_STAGING = "upload-"
_reading_upload = ContextVar("reading_upload", default=False)


def _allow_pdf_log(_record):
    return not _reading_upload.get()


# pypdf diagnostics can include raw tokens from the PDF. Filters on its loggers cover only this parse context.
for _module in tuple(sys.modules):
    if _module == "pypdf" or _module.startswith("pypdf."):
        logging.getLogger(_module).addFilter(_allow_pdf_log)


class InvalidPDF(ValueError):
    pass


class FileTooLarge(ValueError):
    pass


class QuotaExceeded(ValueError):
    pass


@dataclass(frozen=True)
class Artifact:
    id: str
    name: str
    size: int
    pages: int | None
    sha256: str
    expires_at: float

    @property
    def mime_type(self) -> str:
        return PDF if self.pages is not None else BINARY

    def metadata(self) -> dict:
        metadata = asdict(self)
        metadata["expiresAt"] = datetime.fromtimestamp(metadata.pop("expires_at"), UTC).isoformat()
        return metadata

    def resource_link(self, base_url: str) -> ResourceLink:
        """Use the public hosted base URL. The HTTP client supplies its existing OAuth bearer."""
        return ResourceLink(
            uri=f"{base_url.rstrip('/')}{URL_PATH}/{self.id}", name=self.name, size=self.size, mime_type=self.mime_type
        )


def _safe_name(name: str, pdf: bool) -> str:
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    leaf = re.sub(r"[^\w .-]", "_", leaf).strip(". ")
    if pdf:
        stem = leaf[:-4] if leaf.lower().endswith(".pdf") else leaf
        return (stem[:92].rstrip(". ") or "artifact") + ".pdf"
    return leaf[:96].rstrip(". ") or "artifact"


def _pdf_pages(stream: BinaryIO) -> int:
    stream.seek(0)
    if stream.read(5) != b"%PDF-":
        raise InvalidPDF("Expected a PDF document")
    stream.seek(0)
    marker = _reading_upload.set(True)
    try:
        reader = PdfReader(stream, strict=True)
        pages = 0 if reader.is_encrypted else len(reader.pages)
    except Exception:  # noqa: BLE001 - invalid input can surface outside pypdf's own exception hierarchy
        raise InvalidPDF("Invalid PDF document") from None
    finally:
        _reading_upload.reset(marker)
    if not pages:
        raise InvalidPDF("Expected an unencrypted PDF with at least one page")
    return pages


def _private_open(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _locked(office: Path, *, wait: float = 5):
    lock = office / ".artifacts"
    lock_file = office / ".artifacts.lock"
    if not lock_file.exists():
        lock_file.touch(mode=0o600, exist_ok=True)
    return file_lock.locked(lock, wait=wait)


def _load(directory: Path) -> Artifact:
    return Artifact(id=directory.name, **json.loads((directory / "metadata.json").read_text(encoding="utf-8")))


def _discard(directory: Path) -> None:
    # Remove the payload first so a Windows download holding it open leaves the artifact intact for the next sweep.
    (directory / "file").unlink(missing_ok=True)
    (directory / "metadata.json").unlink(missing_ok=True)
    directory.rmdir()


class ArtifactStore:
    def __init__(
        self,
        root: Path | None = None,
        *,
        ttl: int | None = None,
        max_bytes: int | None = None,
        tenant_bytes: int | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.root = root if root is not None else STATE_DIR / "artifacts"
        self.ttl = ttl if ttl is not None else int(os.environ.get("JURISYNC_ARTIFACT_TTL_SECONDS", "86400"))
        self.max_bytes = (
            max_bytes if max_bytes is not None else int(os.environ.get("JURISYNC_ARTIFACT_MAX_BYTES", str(50 * 2**20)))
        )
        self.tenant_bytes = (
            tenant_bytes
            if tenant_bytes is not None
            else int(os.environ.get("JURISYNC_ARTIFACT_TENANT_BYTES", str(256 * 2**20)))
        )
        if min(self.ttl, self.max_bytes, self.tenant_bytes) <= 0:
            raise ValueError("Artifact limits and TTL must be positive")
        self._clock = clock

    def _office(self, tenant: str) -> Path:
        if not tenant or not tenant.strip():
            raise ValueError("A tenant is required")
        return self.root / hashlib.sha256(tenant.encode()).hexdigest()

    def _directory(self, tenant: str, artifact_id: str) -> Path:
        office = self._office(tenant)
        if not _ARTIFACT_ID.fullmatch(artifact_id) or not office.is_dir():
            raise FileNotFoundError("Artifact not found")
        return office / artifact_id

    def _find(self, directory: Path) -> Artifact:
        artifact = _load(directory)
        if artifact.expires_at <= self._clock() or not (directory / "file").is_file():
            raise FileNotFoundError("Artifact not found")
        return artifact

    def _prune(self, office: Path) -> int:
        """While holding the office lock, discard expired/interrupted writes and count remaining bytes."""
        now = self._clock()
        total = 0
        for directory in office.iterdir():
            if directory.name.startswith(_STAGING):
                _discard(directory)
            elif _ARTIFACT_ID.fullmatch(directory.name):
                payload = directory / "file"
                try:
                    size = payload.stat().st_size
                    if _load(directory).expires_at > now:
                        total += size
                        continue
                except (FileNotFoundError, ValueError, TypeError):
                    size = payload.stat().st_size if payload.exists() else 0
                try:
                    _discard(directory)
                except PermissionError:
                    total += size
        return total

    def sweep(self) -> None:
        """Clean up closed, expired files, including offices that have stopped making requests."""
        if not self.root.is_dir():
            return
        for office in self.root.iterdir():
            if _OFFICE_DIR.fullmatch(office.name) and office.is_dir():
                try:
                    with _locked(office, wait=0):
                        self._prune(office)
                except file_lock.LockBusy:
                    continue

    def put(self, tenant: str, name: str, source: BinaryIO, *, pdf: bool = True) -> Artifact:
        """Copy a stream from its current position. Trusted download producers may store opaque bytes with pdf=False."""
        office = self._office(tenant)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        office.mkdir(mode=0o700, exist_ok=True)
        with _locked(office):
            available = self.tenant_bytes - self._prune(office)
            size, digest = 0, hashlib.sha256()
            with TemporaryDirectory(dir=office, prefix=_STAGING) as stage:
                directory = Path(stage)
                with open(directory / "file", "x+b", opener=_private_open) as payload:
                    for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise FileTooLarge("Artifact exceeds the per-file size limit")
                        if size > available:
                            raise QuotaExceeded("Office artifact quota exceeded")
                        payload.write(chunk)
                        digest.update(chunk)
                    pages = _pdf_pages(payload) if pdf else None
                if not size:
                    raise ValueError("Artifact is empty")
                artifact = Artifact(
                    uuid4().hex, _safe_name(name, pdf), size, pages, digest.hexdigest(), self._clock() + self.ttl
                )
                metadata = asdict(artifact)
                del metadata["id"]
                with open(directory / "metadata.json", "x", encoding="utf-8", opener=_private_open) as handle:
                    json.dump(metadata, handle)
                directory.rename(office / artifact.id)
        return artifact

    def get(self, tenant: str, artifact_id: str) -> tuple[Artifact, BinaryIO]:
        """Open the payload while it is live. The caller owns and closes the returned file."""
        directory = self._directory(tenant, artifact_id)
        with _locked(directory.parent):
            return self._find(directory), (directory / "file").open("rb")

    def stat(self, tenant: str, artifact_id: str) -> Artifact:
        directory = self._directory(tenant, artifact_id)
        with _locked(directory.parent):
            return self._find(directory)

    def delete(self, tenant: str, artifact_id: str) -> bool:
        try:
            directory = self._directory(tenant, artifact_id)
            with _locked(directory.parent):
                self._find(directory)
                _discard(directory)
        except FileNotFoundError:
            return False
        return True
