import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from pypdf import PdfWriter

from jurisync.core import artifacts


def make_pdf(*, encrypted=False):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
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
        files.put("office-a", "P2", BytesIO(data))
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

    def save():
        files = artifacts.ArtifactStore(tmp_path, tenant_bytes=len(data))
        try:
            return files.put("office-a", "P1", BytesIO(data))
        except artifacts.QuotaExceeded:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: save(), range(2)))
    assert sum(result is not None for result in results) == 1
    assert len(list(tmp_path.glob("*/*/file"))) == 1


@pytest.mark.parametrize("content", [b"plain text", b"%PDF-1.7\ncorrupt data", make_pdf(encrypted=True)])
def test_invalid_pdf_leaves_no_payload(tmp_path, content):
    files = artifacts.ArtifactStore(tmp_path)
    with pytest.raises(artifacts.InvalidPDF):
        files.put("office-a", "P1.pdf", BytesIO(content))
    assert not list(tmp_path.glob("*/*/file"))


def test_pdf_parser_diagnostics_are_suppressed(tmp_path, monkeypatch, caplog):
    def noisy_reader(*_args, **_kwargs):
        logging.getLogger("pypdf._reader").warning("test diagnostic from PDF")
        raise ValueError("test diagnostic from PDF")

    monkeypatch.setattr(artifacts, "PdfReader", noisy_reader)
    with pytest.raises(artifacts.InvalidPDF, match="^Invalid PDF document$"):
        artifacts.ArtifactStore(tmp_path).put("office-a", "P1.pdf", BytesIO(make_pdf()))
    assert "test diagnostic from PDF" not in caplog.text


def test_trusted_binary_artifact_uses_same_size_limit(tmp_path):
    files = artifacts.ArtifactStore(tmp_path, max_bytes=3)
    with pytest.raises(artifacts.FileTooLarge):
        files.put("office-a", "P1.zip", BytesIO(b"abcd"), pdf=False)
    assert not list(tmp_path.glob("*/*/file"))
    artifact = files.put("office-a", "P1.zip", BytesIO(b"abc"), pdf=False)
    assert artifact.pages is None
    assert artifact.mime_type == "application/octet-stream"
