from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest import mock

import anyio
from pypdf import PdfWriter
from starlette.requests import Request
from starlette.testclient import TestClient

from jurisync.core import artifacts
from jurisync.hosted import app as hosted
from jurisync.hosted.app import DEV_FLAG, REQUIRE_RESOURCE_FLAG, build_app

from .test_office_endpoint import OfficeCase
from .test_signin_security import BASE

PATH = "/artifacts"
PDF_HEADERS = {"Content-Type": "application/pdf"}


def make_pdf(width=100):
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    target = BytesIO()
    writer.write(target)
    return target.getvalue()


class ArtifactRoutesTest(OfficeCase):
    def setUp(self):
        super().setUp()
        self.files = self.app.state.artifacts
        self.files.root = Path(self.directory.name) / "artifacts"
        self.data = make_pdf()

    def bearer(self, client, *, tenant="office-a", resource=f"{BASE}/alpha/mcp"):
        return {"Authorization": f"Bearer {self.token(client, f'user@{tenant}.test', resource=resource)}"}

    def test_upload_and_download_require_bearer(self):
        with TestClient(self.app, base_url=BASE) as client:
            response = client.post(PATH, content=self.data, headers=PDF_HEADERS)
            self.assertEqual(response.status_code, 401)
            self.assertIn("Bearer", response.headers["www-authenticate"])
            self.assertEqual(client.get(f"{PATH}/anything").status_code, 401)
            self.assertEqual(client.get(f"{PATH}/anything", headers={"Authorization": "Bearer bogus"}).status_code, 401)

    def test_development_bypass_does_not_apply_to_artifacts(self):
        with mock.patch.dict("os.environ", {DEV_FLAG: "1"}):
            app, _ = build_app(BASE, self.store, self.vault, (), open_tenant="office-a")
        with TestClient(app, base_url=BASE) as client:
            self.assertEqual(client.post(PATH, content=self.data, headers=PDF_HEADERS).status_code, 401)
            self.assertEqual(client.get(f"{PATH}/anything").status_code, 401)

    def test_artifacts_are_only_served_to_their_tenant(self):
        with TestClient(self.app, base_url=BASE) as client:
            owner = self.bearer(client)
            other = self.bearer(client, tenant="office-b")
            response = client.post(
                PATH,
                headers={**owner, **PDF_HEADERS, "X-Filename": "..%2F..%5CP1%20inventado.pdf"},
                content=self.data,
            )
            self.assertEqual(response.status_code, 201)
            metadata = response.json()
            self.assertEqual(metadata["name"], "P1 inventado.pdf")
            self.assertEqual(metadata["size"], len(self.data))
            self.assertEqual(metadata["pages"], 1)
            self.assertIn("expiresAt", metadata)
            url = f"{PATH}/{metadata['id']}"
            response = client.get(url, headers=owner)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, self.data)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.headers["content-type"], "application/pdf")
            self.assertIn("P1%20inventado.pdf", response.headers["content-disposition"])
            self.assertEqual(client.head(url, headers=owner).headers["content-length"], str(len(self.data)))
            self.assertEqual(client.get(url, headers=other).status_code, 404)
            self.assertEqual(client.get(f"{PATH}/%2E%2E", headers=owner).status_code, 404)

    def test_tokens_must_be_for_an_enabled_mcp_resource(self):
        with TestClient(self.app, base_url=BASE) as client:
            self.assertEqual(
                client.get(f"{PATH}/P1", headers=self.bearer(client, resource=f"{BASE}/x/mcp")).status_code, 401
            )
            denied = self.bearer(client, resource=f"{BASE}/beta/mcp")
            self.assertEqual(client.get(f"{PATH}/P1", headers=denied).status_code, 403)
            legacy = self.bearer(client, resource=None)
            self.assertEqual(client.get(f"{PATH}/P1", headers=legacy).status_code, 404)
        with mock.patch.dict("os.environ", {REQUIRE_RESOURCE_FLAG: "1"}):
            strict, _ = build_app(BASE, self.store, self.vault, ())
        with TestClient(strict, base_url=BASE) as client:
            self.assertEqual(client.get(f"{PATH}/P1", headers=legacy).status_code, 401)

    def test_upload_rejects_invalid_content_and_limits(self):
        self.files.max_bytes = self.files.tenant_bytes = len(self.data)
        with TestClient(self.app, base_url=BASE) as client:
            owner = self.bearer(client)
            self.assertEqual(client.post(PATH, content=self.data, headers=owner).status_code, 415)
            headers = {**owner, **PDF_HEADERS}
            self.assertEqual(client.post(PATH, content=b"%PDF-1.7\ncorrupt", headers=headers).status_code, 400)
            too_large = client.post(PATH, content=iter((self.data, b"x")), headers=headers)
            self.assertEqual(too_large.status_code, 413)
            self.assertEqual(client.post(PATH, content=self.data, headers=headers).status_code, 201)
            self.assertEqual(client.post(PATH, content=self.data, headers=headers).status_code, 201)
            self.assertEqual(client.post(PATH, content=make_pdf(101), headers=headers).status_code, 507)

    def pause_upload_body(self, reached, resume):
        original = Request.stream
        data = self.data

        async def stream(request):
            if request.url.path == PATH and request.headers.get("x-test-pause"):
                yield data[:100]
                reached.set()
                while not resume.is_set():
                    await anyio.sleep(0.01)
                yield data[100:]
            else:
                async for chunk in original(request):
                    yield chunk

        return mock.patch.object(Request, "stream", stream)

    def test_upload_streams_to_disk_and_removes_partial_body_after_deadline(self):
        reached, resume = Event(), Event()
        with (
            self.pause_upload_body(reached, resume),
            TestClient(self.app, base_url=BASE) as client,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            owner = {**self.bearer(client), **PDF_HEADERS}
            # First verify the partial body is streamed to disk and survives sweep() without racing a short timeout.
            upload = pool.submit(client.post, PATH, headers={**owner, "X-Test-Pause": "1"})
            try:
                self.assertTrue(reached.wait(10))
                self.files.sweep()
                paths = list(self.files.root.glob("*/upload-*/file"))
                self.assertEqual([path.read_bytes() for path in paths], [self.data[:100]])
            finally:
                resume.set()
            self.assertEqual(upload.result(timeout=artifacts.PDF_VALIDATION_TIMEOUT + 5).status_code, 201)

            # Then verify a stalled upload expires with 408 and removes its staged partial file.
            reached.clear()
            resume.clear()
            with mock.patch.object(hosted, "UPLOAD_BODY_TIMEOUT", 1, create=True):
                stalled = pool.submit(client.post, PATH, headers={**owner, "X-Test-Pause": "1"})
                try:
                    response = stalled.result(timeout=10)
                    self.assertEqual((response.status_code, response.json()), (408, {"error": "upload_timeout"}))
                    self.assertFalse(list(self.files.root.glob("*/upload-*/file")))
                    self.assertEqual(client.post(PATH, content=self.data, headers=owner).status_code, 201)
                finally:
                    resume.set()

    def test_upload_slots_are_bounded_by_office_and_global_deadlines(self):
        reached, resume = Event(), Event()
        for global_slots, other_status in ((2, 201), (1, 429)):
            with (
                self.subTest(global_slots=global_slots),
                self.pause_upload_body(reached, resume),
                mock.patch.object(hosted, "OFFICE_UPLOAD_SLOTS", 1, create=True),
                mock.patch.object(hosted, "GLOBAL_UPLOAD_SLOTS", global_slots, create=True),
                mock.patch.object(hosted, "UPLOAD_SLOT_TIMEOUT", 0.2, create=True),
                mock.patch.dict("os.environ", {REQUIRE_RESOURCE_FLAG: ""}),
            ):
                app, _ = build_app(BASE, self.store, self.vault, ())
                app.state.artifacts.root = self.files.root
                with TestClient(app, base_url=BASE) as client, ThreadPoolExecutor(max_workers=1) as pool:
                    owner = {**self.bearer(client, resource=None), **PDF_HEADERS}
                    other = {**self.bearer(client, tenant="office-b", resource=None), **PDF_HEADERS}
                    upload = pool.submit(client.post, PATH, headers={**owner, "X-Test-Pause": "1"})
                    try:
                        self.assertTrue(reached.wait(10))
                        retry = client.post(PATH, content=self.data, headers=owner)
                        self.assertEqual((retry.status_code, retry.json()), (429, {"error": "upload_busy"}))
                        self.assertEqual(client.post(PATH, content=self.data, headers=other).status_code, other_status)
                    finally:
                        resume.set()
                    # The resumed upload still runs the real PDF validation child, bounded by its own deadline.
                    result = upload.result(timeout=artifacts.PDF_VALIDATION_TIMEOUT + 5)
                    self.assertEqual(result.status_code, 201)
                reached.clear()
                resume.clear()

    def test_hosted_lifespan_cleans_up_expired_payloads(self):
        now = 1_000
        self.files._clock = lambda: now
        self.files.ttl = 1
        artifact = self.files.put("office-a", "P1", BytesIO(self.data))
        now += 1
        done = Event()
        actual_sweep = self.files.sweep

        def sweep():
            actual_sweep()
            done.set()

        with mock.patch.object(self.files, "sweep", sweep), TestClient(self.app, base_url=BASE):
            self.assertTrue(done.wait(10))
            self.assertFalse(list(self.files.root.glob(f"*/{artifact.id}")))
