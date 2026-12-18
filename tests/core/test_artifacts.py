import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pypdf
import pytest
from pypdf import PdfWriter

from jurisync.core import artifacts


def make_pdf(*, encrypted=False, width=100):
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    writer.add_blank_page(width=100, height=100)
    if encrypted:
        writer.encrypt("example")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_artifacts_are_private_and_tenant_scoped(tmp_path):
    files = artifacts.ArtifactStore(tmp_path / "artifacts")
    data = make_pdf()
    artifact = files.put("office-a", "../../P0\\..\\exemplo\n.pdf", BytesIO(data))
    assert artifact.name == "exemplo_.pdf"
    assert artifact.size == len(data)
    assert artifact.pages == 2
    assert artifact.sha256 == hashlib.sha256(data).hexdigest()
    link = artifact.resource_link("https://example.test/")
    assert link.type == "resource_link"
    assert link.uri == f"https://example.test/artifacts/{artifact.id}"
    assert link.mime_type == "application/pdf"
    reopened = artifacts.ArtifactStore(files.root)
    metadata, payload = reopened.get("office-a", artifact.id)
    with payload:
        assert payload.read() == data
    assert metadata == reopened.stat("office-a", artifact.id) == artifact
    for operation in (reopened.get, reopened.stat):
        with pytest.raises(FileNotFoundError):
            operation("office-b", artifact.id)
        with pytest.raises(FileNotFoundError):
            operation("office-a", "../" + artifact.id)
    assert not reopened.delete("office-b", artifact.id)
    if os.name == "posix":
        for path in (files.root, *files.root.rglob("*")):
            assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)
    assert reopened.delete("office-a", artifact.id)
    assert not reopened.delete("office-a", artifact.id)


def test_expiration_and_cleanup_reclaim_quota(tmp_path):
    data = make_pdf()
    now = 1_000
    files = artifacts.ArtifactStore(tmp_path, ttl=20, tenant_bytes=len(data), clock=lambda: now)
    first = files.put("office-a", "P1", BytesIO(data))
    assert first.metadata()["expiresAt"] == "1970-01-01T00:17:00+00:00"
    with pytest.raises(artifacts.QuotaExceeded):
        files.put("office-a", "P2", BytesIO(make_pdf(width=101)))
    second = files.put("office-b", "P3", BytesIO(data))
    now += 20
    with pytest.raises(FileNotFoundError):
        files.get("office-a", first.id)
    assert list(tmp_path.glob(f"*/{first.id}"))
    new = files.put("office-a", "P4", BytesIO(data))
    assert not list(tmp_path.glob(f"*/{first.id}"))
    files.sweep()
    assert not list(tmp_path.glob(f"*/{second.id}"))
    assert files.stat("office-a", new.id) == new


def test_simultaneous_writes_cannot_exceed_office_quota(tmp_path):
    data = make_pdf()

    def save(width):
        files = artifacts.ArtifactStore(tmp_path, tenant_bytes=len(data))
        try:
            return files.put("office-a", "P1", BytesIO(make_pdf(width=width)))
        except artifacts.QuotaExceeded:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, (100, 101)))
    assert sum(result is not None for result in results) == 1
    assert len(list(tmp_path.glob("*/*/file"))) == 1


def test_repeated_pdfs_share_bytes_only_within_one_office(tmp_path, monkeypatch):
    data = make_pdf()
    now = 1000
    monkeypatch.setenv("JURISYNC_ARTIFACT_TENANT_BYTES", str(len(data)))
    monkeypatch.setenv("JURISYNC_ARTIFACT_OFFICE_LIMITS", json.dumps({"office-a": 2 * len(data)}))
    files = artifacts.ArtifactStore(tmp_path, ttl=60, clock=lambda: now)
    first = files.put("office-a", "first.pdf", BytesIO(data))
    now += 10
    batch = []
    files.put_pdfs("office-a", [("new.pdf", BytesIO(data)), ("other.pdf", BytesIO(data))], record=batch.extend)
    second, third = batch
    assert len({first.id, second.id, third.id}) == 3
    assert second.name == "new.pdf" and third.name == "other.pdf"
    assert second.expires_at == first.expires_at + 10
    other = files.put("office-b", "first.pdf", BytesIO(data))
    paths = {p.parent.name: p for p in tmp_path.glob("*/*/file")}
    assert paths[first.id].samefile(paths[second.id])
    assert not paths[first.id].samefile(paths[other.id])
    files.put("office-a", "different.pdf", BytesIO(make_pdf(width=101)))
    with pytest.raises(artifacts.QuotaExceeded):
        files.put("office-b", "different.pdf", BytesIO(make_pdf(width=101)))
    assert files.delete("office-a", third.id)
    now += 50
    files.sweep()
    assert not paths[first.id].exists()
    with files.get("office-a", second.id)[1] as handle:
        assert handle.read() == data


def test_duplicate_batch_rollback_and_link_failure(tmp_path, monkeypatch):
    data = make_pdf()
    files = artifacts.ArtifactStore(tmp_path, tenant_bytes=len(data))
    first = files.put("office-a", "original.pdf", BytesIO(data))

    def reject(_):
        raise RuntimeError("rejected")

    with pytest.raises(RuntimeError, match="rejected"):
        files.put_pdfs("office-a", [("again.pdf", BytesIO(data))], record=reject)
    assert [p.parent.name for p in tmp_path.glob("*/*/file")] == [first.id]

    def unavailable(*args, **kwargs):
        raise OSError("no hard links")

    monkeypatch.setattr(os, "link", unavailable)
    with pytest.raises(artifacts.QuotaExceeded):
        files.put("office-a", "again.pdf", BytesIO(data))


@pytest.mark.parametrize("content", [b"plain text", b"%PDF-1.7\ncorrupt data", make_pdf(encrypted=True)])
def test_invalid_pdf_leaves_no_payload(tmp_path, content):
    files = artifacts.ArtifactStore(tmp_path)
    with pytest.raises(artifacts.InvalidPDF):
        files.put("office-a", "P1.pdf", BytesIO(content))
    assert not list(tmp_path.glob("*/*/file"))


def test_pdf_parser_diagnostics_are_suppressed(tmp_path, monkeypatch, capfd):
    run = subprocess.run

    def noisy_child(_args, **kwargs):
        code = "import sys; sys.stderr.write('test diagnostic from PDF'); sys.exit(3)"
        return run([sys.executable, "-c", code], **kwargs)

    monkeypatch.setattr(subprocess, "run", noisy_child)
    with pytest.raises(artifacts.InvalidPDF, match="^Invalid PDF document$"):
        artifacts.ArtifactStore(tmp_path).put("office-a", "P1.pdf", BytesIO(make_pdf()))
    assert "test diagnostic from PDF" not in capfd.readouterr().err


def test_parser_is_only_called_in_the_child(tmp_path, monkeypatch):
    def unexpected_reader(*_args, **_kwargs):
        raise AssertionError("Parser ran in the server process")

    monkeypatch.setattr(artifacts, "PdfReader", unexpected_reader, raising=False)
    monkeypatch.setattr(pypdf, "PdfReader", unexpected_reader)
    assert artifacts.ArtifactStore(tmp_path).put("office-a", "P1", BytesIO(make_pdf())).pages == 2


def test_parser_timeout_kills_the_child_and_discards_staging(tmp_path, monkeypatch):
    run = subprocess.run

    def stalled_child(_args, **kwargs):
        return run([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)

    monkeypatch.setattr(subprocess, "run", stalled_child)
    monkeypatch.setattr(artifacts, "PDF_VALIDATION_TIMEOUT", 0.2, raising=False)
    started = time.monotonic()
    with pytest.raises(artifacts.InvalidPDF, match="timed out"):
        artifacts.ArtifactStore(tmp_path).put("office-a", "P1", BytesIO(make_pdf()))
    assert time.monotonic() - started < 10
    assert not list(tmp_path.glob("*/*/file"))


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (OSError("synthetic launch failure"), "Could not start PDF validation"),
        (subprocess.CompletedProcess([], 0, stdout=b"unexpected"), "resource budget or failed"),
    ],
)
def test_pdf_validator_failure_discards_staging(tmp_path, monkeypatch, outcome, message):
    def run(_args, **_kwargs):
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    monkeypatch.setattr(subprocess, "run", run)
    files = artifacts.ArtifactStore(tmp_path)
    with pytest.raises(artifacts.PDFValidationFailed, match=message):
        files.put("office-a", "P1.pdf", BytesIO(make_pdf()))
    assert not list(tmp_path.glob("*/*/file"))


@pytest.mark.skipif(sys.platform != "linux", reason="The worker sets RLIMIT_AS on Linux")
def test_pdf_worker_rejects_allocation_over_its_memory_limit(tmp_path, monkeypatch):
    run = subprocess.run

    def child(_args, **kwargs):
        code = """
from jurisync.core.artifacts import PDF_VALIDATION_MEMORY, _pdf_worker
import pypdf

def allocate(*args, **kwargs):
    bytearray(PDF_VALIDATION_MEMORY)

pypdf.PdfReader = allocate
raise SystemExit(_pdf_worker())
"""
        result = run([sys.executable, "-I", "-c", code], **kwargs)
        assert result.returncode == 2
        return result

    monkeypatch.setattr(subprocess, "run", child)
    with pytest.raises(artifacts.PDFValidationFailed, match="resource budget"):
        artifacts.ArtifactStore(tmp_path).put("office-a", "P1", BytesIO(make_pdf()))
    assert not list(tmp_path.glob("*/*/file"))


def test_pdf_allows_only_whitespace_after_eof(tmp_path):
    files = artifacts.ArtifactStore(tmp_path)
    # Several chunks of trailing whitespace, but few line breaks: pypdf walks the tail back one line at a time, and
    # one line per 4 bytes made the child take seconds and race PDF_VALIDATION_TIMEOUT under `pytest -n auto`.
    data = make_pdf() + b" \t" * (2 * artifacts.CHUNK_SIZE - 1) + b"\r\n"
    assert files.put("office-a", "P1", BytesIO(data)).size == len(data)
    with pytest.raises(artifacts.InvalidPDF):
        files.put("office-a", "P1", BytesIO(data + b"P2\n"))


@pytest.mark.parametrize("component", ["root", "office", "artifact", "file", "metadata.json", ".artifacts.lock"])
def test_artifact_paths_do_not_follow_links(tmp_path, component):
    files = artifacts.ArtifactStore(tmp_path / "artifacts")
    artifact = files.put("office-a", "P1", BytesIO(b"P1"), pdf=False)
    payload = next(files.root.glob("*/*/file"))
    path = {
        "root": files.root,
        "office": payload.parent.parent,
        "artifact": payload.parent,
        "file": payload,
        "metadata.json": payload.with_name("metadata.json"),
        ".artifacts.lock": payload.parent.parent / ".artifacts.lock",
    }[component]
    outside = tmp_path / "outside"
    path.rename(outside)
    if os.name == "nt" and outside.is_dir():
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(path), str(outside)], check=True, timeout=5)
    else:
        try:
            path.symlink_to(outside, target_is_directory=outside.is_dir())
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlinks require Developer Mode or elevated privileges")
            raise
    with pytest.raises(OSError):
        files.get("office-a", artifact.id)
    with pytest.raises(OSError):
        files.put("office-a", "P2", BytesIO(b"P2"), pdf=False)
    files.sweep()
    assert outside.exists()


def test_expired_download_keeps_quota_until_its_file_is_closed(tmp_path):
    now = 1_000
    files = artifacts.ArtifactStore(tmp_path, ttl=1, tenant_bytes=2, clock=lambda: now)
    sweeper = artifacts.ArtifactStore(tmp_path, tenant_bytes=2, clock=lambda: now)
    first = files.put("office-a", "P1", BytesIO(b"P1"), pdf=False)
    _, payload = files.get("office-a", first.id)
    with payload:
        assert not sweeper.delete("office-a", first.id)
        now += 1
        sweeper.sweep()
        assert list(tmp_path.glob(f"*/{first.id}/file"))
        with pytest.raises(artifacts.QuotaExceeded):
            sweeper.put("office-a", "P2", BytesIO(b"P2"), pdf=False)
        assert payload.read() == b"P1"
    assert sweeper.put("office-a", "P2", BytesIO(b"P2"), pdf=False).size == 2
    assert not list(tmp_path.glob(f"*/{first.id}"))


def test_trusted_binary_artifact_uses_same_size_limit(tmp_path):
    files = artifacts.ArtifactStore(tmp_path, max_bytes=3)
    with pytest.raises(artifacts.FileTooLarge):
        files.put("office-a", "P1.zip", BytesIO(b"abcd"), pdf=False)
    assert not list(tmp_path.glob("*/*/file"))
    artifact = files.put("office-a", "P1.zip", BytesIO(b"abc"), pdf=False)
    assert artifact.pages is None
    assert artifact.mime_type == "application/octet-stream"
