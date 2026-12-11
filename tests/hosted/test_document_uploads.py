import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from jurisync.core import credentials
from jurisync.core.documents_dir import resolve_saved_document, save_document
from jurisync.hosted import document_uploads
from jurisync.hosted.app import build_app
from jurisync.hosted.store import digest

from .test_office_endpoint import BASE, OfficeCase

TOOL = "advbox_upload_link"
MCP = "/advbox/mcp"


class DocumentUploadsTest(OfficeCase):
    def setUp(self):
        super().setUp()
        self.documents = Path(self.directory.name) / "documents"
        self.enterContext(mock.patch.dict("os.environ", {"JURISYNC_DOCUMENTS_DIR": str(self.documents)}))
        for tenant in ("office-a", "office-b"):
            self.store.update_tenant(tenant, connectors=["advbox"])
        self.app, _ = build_app(BASE, self.store, self.vault, ("advbox",))
        self.browser = self.enterContext(TestClient(self.app, base_url=BASE))

    def access_token(self, tenant):
        return self.token(self.browser, f"user@{tenant}.test", resource=f"{BASE}{MCP}")

    def issue(self, max_files=2):
        send = self.mcp(self.browser, self.access_token("office-a"), MCP)
        result = self.call(send, TOOL, {"maxFiles": max_files})
        self.assertFalse(result.get("isError"), result)
        return self.data(result)

    def test_tool_returns_hashed_one_use_link_for_browser_or_shell(self):
        link = self.issue()
        url = link["url"]
        self.assertTrue(url.startswith(f"{BASE}{document_uploads.PATH}?token="))
        self.assertEqual(len(self.secret(url)), 43)
        self.assertEqual(link["maxFiles"], 2)
        self.assertEqual(link["expiresInSeconds"], 1800)
        rows = self.store._read("select * from document_upload_links")
        self.assertEqual(rows[0]["digest"], digest(self.secret(url)))

        page = self.browser.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertIn('lang="pt-BR"', page.text)
        self.assertIn('name="file" multiple', page.text)
        self.assertNotIn(self.secret(url), page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(page.headers["x-content-type-options"], "nosniff")
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertIn("form-action 'self'", page.headers["content-security-policy"])

        files = [("file", ("minuta.pdf", b"teste")), ("file", ("rascunho.txt", b"ficticio"))]
        response = self.browser.post(url, files=files)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json(), {"savedAs": ["minuta.pdf", "rascunho.txt"]})
        self.assertEqual(response.headers["cache-control"], "no-store")
        with credentials.scope("office-a"):
            self.assertEqual(resolve_saved_document("minuta.pdf").read_bytes(), b"teste")
            self.assertEqual(resolve_saved_document("rascunho.txt").read_bytes(), b"ficticio")
        self.assertEqual(self.browser.get(url).status_code, 404)
        self.assertEqual(self.browser.post(url, files=files).status_code, 404)

    @staticmethod
    def secret(url):
        return parse_qs(urlsplit(url).query)["token"][0]

    def test_link_never_writes_to_the_tenant_in_the_request(self):
        url = self.issue()["url"]
        other = {"Authorization": f"Bearer {self.access_token('office-b')}", "Accept": "text/html"}
        response = self.browser.post(url + "&tenant=office-b", files={"file": ("minuta.pdf", b"teste")}, headers=other)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn("savedAs", response.text)
        self.assertIn("minuta.pdf", response.text)
        with credentials.scope("office-b"), self.assertRaises(FileNotFoundError):
            resolve_saved_document("minuta.pdf")
        with credentials.scope("office-a"):
            self.assertEqual(resolve_saved_document("minuta.pdf").read_bytes(), b"teste")

    def test_expired_link_and_revoked_connector_are_refused(self):
        expired, disabled = self.issue()["url"], self.issue()["url"]
        self.store._run("update document_upload_links set expires = 0 where digest = ?", digest(self.secret(expired)))
        self.assertEqual(self.browser.get(expired).status_code, 404)
        self.assertEqual(self.browser.get(disabled).status_code, 200)
        self.store.update_tenant("office-a", connectors=["pje"])
        for url in (expired, disabled):
            self.assertEqual(self.browser.post(url, files={"file": ("a.pdf", b"x")}).status_code, 404)
        self.assertFalse(self.documents.exists())

    def test_rejects_a_bad_batch_and_sanitizes_names_without_overwriting(self):
        url = self.issue()["url"]
        with credentials.scope("office-a"):
            save_document("Relatorio.pdf", b"anterior")
        file = ("file", ("../../..\\Relatório.PDF", b"novo"))
        invalid = [file, ("file", ("indevido.exe", b"teste"))]
        self.assertEqual(self.browser.post(url, files=invalid).json(), {"error": "unsupported_extension"})
        self.assertEqual(self.browser.post(url, files=[file] * 3).status_code, 400)
        response = self.browser.post(url, files=[file, file])
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["savedAs"], ["Relatorio_1.pdf", "Relatorio_2.pdf"])
        with credentials.scope("office-a"):
            self.assertEqual(resolve_saved_document("Relatorio.pdf").read_bytes(), b"anterior")
            self.assertEqual(resolve_saved_document("Relatorio_1.pdf").read_bytes(), b"novo")

    def test_rejects_oversize_file_and_incomplete_multipart(self):
        url = self.issue()["url"]
        response = self.browser.post(url, files={"file": ("grande.pdf", b"x" * (25 * 1024 * 1024 + 1))})
        self.assertEqual(response.status_code, 413, response.text)
        response = self.browser.post(
            url,
            content=b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\nx',
            headers={"Content-Type": "multipart/form-data; boundary=boundary"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.browser.get(url).status_code, 200)
        self.assertFalse(self.documents.exists())

    def test_two_posts_cannot_redeem_one_link(self):
        url = self.issue()["url"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = pool.map(
                lambda name: self.browser.post(url, files={"file": (name, b"x")}),
                ("primeiro.pdf", "segundo.pdf"),
            )
            self.assertEqual(sorted(response.status_code for response in responses), [201, 404])

    def test_write_grant_controls_tool_visibility_and_use(self):
        self.vault.put("office-a", {"ADVBOX_ALLOW_WRITES": "false"})
        send = self.mcp(self.browser, self.access_token("office-a"), MCP)
        self.assertNotIn(TOOL, self.names(send))
        self.assertTrue(self.call(send, TOOL).get("isError"))
        self.assertFalse(self.store._read("select * from document_upload_links"))


def test_uvicorn_access_log_redacts_link_query():
    for path in (document_uploads.PATH, document_uploads.FILING_PATH):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            "%s %s %s %s %d",
            ("127.0.0.1", "GET", f"{path}?token=ficticio", "1.1", 200),
            None,
        )
        assert document_uploads.redact_access_log(record)
        assert path in record.getMessage()
        assert "ficticio" not in record.getMessage()
