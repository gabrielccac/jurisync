"""Expiring files shared between the hosted HTTP API and tools, keyed by office."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

from jurisync.core import file_lock
from jurisync.paths import STATE_DIR

if TYPE_CHECKING:
    from mcp.types import ResourceLink

if sys.platform != "win32":
    import fcntl

URL_PATH = "/artifacts"
PDF = "application/pdf"
BINARY = "application/octet-stream"
CHUNK_SIZE = 64 * 1024
PDF_VALIDATION_TIMEOUT = 10
PDF_VALIDATION_MEMORY = 256 * 2**20
_INVALID_PDF_EXIT = 3
_ARTIFACT_ID = re.compile(r"[0-9a-f]{32}")
_OFFICE_DIR = re.compile(r"[0-9a-f]{64}")
_STAGING = "upload-"


class InvalidPDF(ValueError):
    pass


class PDFValidationFailed(InvalidPDF):
    pass


class FileTooLarge(ValueError):
    pass


class QuotaExceeded(ValueError):
    pass


class UnsafeArtifactPath(OSError):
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

    def resource_link(self, base_url: str) -> "ResourceLink":
        """Use the public hosted base URL. The HTTP client supplies its existing OAuth bearer."""
        from mcp.types import ResourceLink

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


def _ends_at_pdf_eof(stream: BinaryIO) -> bool:
    end = stream.seek(0, os.SEEK_END)
    while end:
        start = max(0, end - CHUNK_SIZE)
        stream.seek(start)
        tail = stream.read(end - start).rstrip(b" \t\r\n\f")
        if tail:
            end = start + len(tail)
            if end < 6:
                return False
            stream.seek(end - 6)
            return stream.read(6) in (b"\r%%EOF", b"\n%%EOF")
        end = start
    return False


def _pdf_worker() -> int:
    # shortcut: Windows has the parent-enforced timeout, add a Job Object if Windows is used for hosting.
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (PDF_VALIDATION_MEMORY, PDF_VALIDATION_MEMORY))

    with os.fdopen(os.dup(0), "rb") as stream:
        if stream.read(5) != b"%PDF-" or not _ends_at_pdf_eof(stream):
            return _INVALID_PDF_EXIT
        stream.seek(0)
        from pypdf import PdfReader

        try:
            reader = PdfReader(stream, strict=True)
            pages = 0 if reader.is_encrypted else len(reader.pages)
        except MemoryError:
            return 2
        except Exception:  # noqa: BLE001 - malformed input can raise outside pypdf's exception hierarchy
            return _INVALID_PDF_EXIT
    if not pages:
        return _INVALID_PDF_EXIT
    sys.stdout.write(str(pages))
    return 0


def _pdf_pages(stream: BinaryIO) -> int:
    stream.seek(0)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-m", __name__],
            stdin=stream,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # Parser diagnostics can include raw PDF content.
            timeout=PDF_VALIDATION_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PDFValidationFailed("PDF validation timed out") from None
    except OSError:
        raise PDFValidationFailed("Could not start PDF validation") from None
    if result.returncode == _INVALID_PDF_EXIT and not result.stdout:
        raise InvalidPDF("Invalid PDF document")
    if result.returncode == 0 and result.stdout.isdigit() and 0 < len(result.stdout) <= 10:
        return int(result.stdout)
    raise PDFValidationFailed("PDF validation exceeded its resource budget or failed")


def _checked(path: Path, kind: int) -> os.stat_result:
    info = path.lstat()
    if stat.S_IFMT(info.st_mode) != kind or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise UnsafeArtifactPath("Unexpected file type in artifact storage")
    return info


def _check_root(root: Path, *, create: bool = False) -> None:
    root = root.absolute()
    for directory in (*reversed(root.parents), root):
        try:
            _checked(directory, stat.S_IFDIR)
        except FileNotFoundError:
            if not create:
                raise
            directory.mkdir(mode=0o700, exist_ok=True)
            _checked(directory, stat.S_IFDIR)


def _private_open(path: str, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise UnsafeArtifactPath("Unexpected file type in artifact storage")
    return fd


def _locked(office: Path, *, wait: float = 5):
    _checked(office, stat.S_IFDIR)
    lock_file = office / ".artifacts.lock"
    try:
        _checked(lock_file, stat.S_IFREG)
    except FileNotFoundError:
        os.close(_private_open(str(lock_file), os.O_WRONLY | os.O_CREAT))
    return file_lock.locked(office / ".artifacts", wait=wait)


def _load(directory: Path) -> Artifact:
    _checked(directory, stat.S_IFDIR)
    metadata = directory / "metadata.json"
    _checked(metadata, stat.S_IFREG)
    with open(metadata, encoding="utf-8", opener=_private_open) as handle:
        return Artifact(id=directory.name, **json.load(handle))


def _pin(handle: BinaryIO) -> None:
    # Windows handles opened by Python deny deletion until closed. POSIX needs an explicit shared lock.
    if sys.platform != "win32":
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)


def _discard(directory: Path) -> bool:
    _checked(directory, stat.S_IFDIR)
    payload, metadata = directory / "file", directory / "metadata.json"
    for path in (payload, metadata):
        try:
            _checked(path, stat.S_IFREG)
        except FileNotFoundError:
            continue
    try:
        if sys.platform == "win32":
            payload.unlink(missing_ok=True)
        else:
            try:
                with open(payload, "rb", opener=_private_open) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    payload.unlink()
            except FileNotFoundError:
                pass
    except (BlockingIOError, PermissionError):
        return False
    metadata.unlink(missing_ok=True)
    directory.rmdir()
    return True


def _share_pdf(source: Path, target: Path, digest: str) -> bool:
    """Share only verified, immutable bytes within one office. Fall back to a charged copy."""
    link = target.with_name("shared")
    try:
        _checked(source, stat.S_IFREG)
        with open(source, "rb", opener=_private_open) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return False
        os.link(source, link, follow_symlinks=False)
        os.replace(link, target)
    except (OSError, NotImplementedError):
        link.unlink(missing_ok=True)
        return False
    return True


def _rollback_new(directory: Path) -> None:
    # This ID was never visible outside the office lock. A reader may have pinned a
    # different ID sharing the inode, so don't try to acquire its exclusive lock.
    (directory / "file").unlink()
    (directory / "metadata.json").unlink()
    directory.rmdir()


class StagedUpload:
    def __init__(self, directory: Path, payload: BinaryIO, max_bytes: int, tenant_bytes: int) -> None:
        self.directory = directory
        self.payload = payload
        self.max_bytes = max_bytes
        self.tenant_bytes = tenant_bytes
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, chunk: bytes) -> None:
        size = self.size + len(chunk)
        if size > self.max_bytes:
            raise FileTooLarge("Artifact exceeds the per-file size limit")
        if size > self.tenant_bytes:
            raise QuotaExceeded("Office artifact quota exceeded")
        remaining = memoryview(chunk)
        while remaining:
            written = self.payload.write(remaining)
            if not written:
                raise OSError("Could not store the uploaded artifact")
            remaining = remaining[written:]
        self.digest.update(chunk)
        self.size = size


class ArtifactStore:
    def __init__(
        self,
        root: Path | None = None,
        *,
        ttl: int | None = None,
        max_bytes: int | None = None,
        tenant_bytes: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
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
        self._office_limits: dict[str, int] = {}
        if tenant_bytes is None:
            limits = json.loads(os.environ.get("JURISYNC_ARTIFACT_OFFICE_LIMITS", "{}"))
            if not isinstance(limits, dict) or any(type(n) is not int or n <= 0 for n in limits.values()):
                raise ValueError("Office limits must map tenant IDs to positive byte counts")
            self._office_limits = limits
        self._clock = clock

    def _office(self, tenant: str) -> Path:
        if not tenant or not tenant.strip():
            raise ValueError("A tenant is required")
        return self.root / hashlib.sha256(tenant.encode()).hexdigest()

    def _directory(self, tenant: str, artifact_id: str) -> Path:
        office = self._office(tenant)
        if not _ARTIFACT_ID.fullmatch(artifact_id):
            raise FileNotFoundError("Artifact not found")
        _check_root(self.root)
        _checked(office, stat.S_IFDIR)
        return office / artifact_id

    def _find(self, directory: Path) -> Artifact:
        artifact = _load(directory)
        if artifact.expires_at <= self._clock():
            raise FileNotFoundError("Artifact not found")
        _checked(directory / "file", stat.S_IFREG)
        return artifact

    def _prune(self, office: Path, copies: dict[str, Path] | None = None) -> int:
        """While holding the office lock, discard expired/interrupted writes and count remaining bytes."""
        now = self._clock()
        total = 0
        seen: set[tuple[int, int]] = set()
        for directory in office.iterdir():
            try:
                if directory.name.startswith(_STAGING):
                    _discard(directory)
                    continue
                if not _ARTIFACT_ID.fullmatch(directory.name):
                    continue
                _checked(directory, stat.S_IFDIR)
                payload = directory / "file"
                size = 0
                identity = None
                try:
                    info = _checked(payload, stat.S_IFREG)
                    identity = (info.st_dev, info.st_ino)
                    size = info.st_size if not info.st_ino or identity not in seen else 0
                    artifact = _load(directory)
                    if artifact.expires_at > now:
                        if copies is not None and artifact.pages is not None and artifact.size == info.st_size:
                            copies[artifact.sha256] = payload
                        seen.add(identity)
                        total += size
                        continue
                except (FileNotFoundError, ValueError, TypeError):
                    pass
                if not _discard(directory):
                    if identity is not None:
                        seen.add(identity)
                    total += size
            except FileNotFoundError:
                # A staged upload can close and remove its own temporary directory during a sweep.
                continue
        return total

    def sweep(self) -> None:
        """Clean up closed, expired files, including offices that have stopped making requests."""
        try:
            _check_root(self.root)
        except (FileNotFoundError, UnsafeArtifactPath):
            return
        for office in self.root.iterdir():
            if _OFFICE_DIR.fullmatch(office.name):
                try:
                    with _locked(office, wait=0):
                        self._prune(office)
                except (file_lock.LockBusy, FileNotFoundError, UnsafeArtifactPath):
                    continue

    @contextmanager
    def stage(self, tenant: str) -> Iterator[StagedUpload]:
        """Allocate a private, pinned temporary file without holding the office lock while bytes arrive."""
        _check_root(self.root, create=True)
        office = self._office(tenant)
        office.mkdir(mode=0o700, exist_ok=True)
        with ExitStack() as cleanup:
            with _locked(office):
                directory = Path(cleanup.enter_context(TemporaryDirectory(dir=office, prefix=_STAGING)))
                payload = cleanup.enter_context(open(directory / "file", "x+b", buffering=0, opener=_private_open))
                _pin(payload)
            yield StagedUpload(directory, payload, self.max_bytes, self._office_limits.get(tenant, self.tenant_bytes))

    def commit(self, upload: StagedUpload, name: str, *, pdf: bool = True) -> Artifact:
        return self._commit_batch([(upload, name)], pdf=pdf)[0]

    def _commit_batch(
        self,
        uploads: list[tuple[StagedUpload, str]],
        *,
        pdf: bool,
        record: Callable[[list[Artifact]], None] | None = None,
    ) -> list[Artifact]:
        office = uploads[0][0].directory.parent
        pages = []
        for upload, _ in uploads:
            if not upload.size:
                if pdf:
                    raise InvalidPDF("Invalid PDF document")
                raise ValueError("Artifact is empty")
            pages.append(_pdf_pages(upload.payload) if pdf else None)
        _check_root(self.root)
        with _locked(office), ExitStack() as rollback:
            copies: dict[str, Path] = {}
            used = self._prune(office, copies if pdf else None)
            expires = self._clock() + self.ttl
            result = []
            for (upload, name), count in zip(uploads, pages, strict=True):
                artifact = Artifact(
                    uuid4().hex, _safe_name(name, pdf), upload.size, count, upload.digest.hexdigest(), expires
                )
                directory = upload.directory
                if directory.parent != office:
                    raise ValueError("All uploads must belong to the same office")
                upload.payload.close()
                source = copies.get(artifact.sha256)
                if source is None or not _share_pdf(source, directory / "file", artifact.sha256):
                    used += artifact.size
                if used > upload.tenant_bytes:
                    raise QuotaExceeded("Office artifact quota exceeded")
                metadata = asdict(artifact)
                del metadata["id"]
                with open(directory / "metadata.json", "x", encoding="utf-8", opener=_private_open) as handle:
                    json.dump(metadata, handle)
                published = directory.rename(office / artifact.id)
                rollback.callback(_rollback_new, published)
                if pdf:
                    copies[artifact.sha256] = published / "file"
                result.append(artifact)
            if record is not None:
                record(result)
            rollback.pop_all()
            return result

    @staticmethod
    def _copy(upload: StagedUpload, source: BinaryIO) -> None:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            upload.write(chunk)

    def put(self, tenant: str, name: str, source: BinaryIO, *, pdf: bool = True) -> Artifact:
        """Copy a stream from its current position. Trusted download producers may store opaque bytes with pdf=False."""
        with self.stage(tenant) as upload:
            self._copy(upload, source)
            return self.commit(upload, name, pdf=pdf)

    def put_pdfs(
        self, tenant: str, sources: list[tuple[str, BinaryIO]], *, record: Callable[[list[Artifact]], None]
    ) -> None:
        """Publish an ordered PDF batch within the office quota, rolling it back if recording fails."""
        if not sources:
            raise InvalidPDF("Expected at least one PDF")
        with ExitStack() as cleanup:
            uploads = []
            for name, source in sources:
                upload = cleanup.enter_context(self.stage(tenant))
                self._copy(upload, source)
                uploads.append((upload, name))
            self._commit_batch(uploads, pdf=True, record=record)

    def get(self, tenant: str, artifact_id: str) -> tuple[Artifact, BinaryIO]:
        """Open the payload while it is live. The caller owns and closes the returned file."""
        directory = self._directory(tenant, artifact_id)
        with _locked(directory.parent), ExitStack() as cleanup:
            artifact = self._find(directory)
            payload = cleanup.enter_context(open(directory / "file", "rb", opener=_private_open))
            _pin(payload)
            cleanup.pop_all()
            return artifact, payload

    def stat(self, tenant: str, artifact_id: str) -> Artifact:
        directory = self._directory(tenant, artifact_id)
        with _locked(directory.parent):
            return self._find(directory)

    def delete(self, tenant: str, artifact_id: str) -> bool:
        try:
            directory = self._directory(tenant, artifact_id)
            with _locked(directory.parent):
                self._find(directory)
                return _discard(directory)
        except FileNotFoundError:
            return False


if __name__ == "__main__":
    raise SystemExit(_pdf_worker())
