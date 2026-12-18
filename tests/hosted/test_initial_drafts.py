"""Offline checks for the hosted MCP, including its durable reservation and authorization boundaries."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import TypeAdapter
from starlette.testclient import TestClient

from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.core import contracts, credentials, responses
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.filing import (
    REVIEW_REASONS,
    ArtifactRef,
    FilingCapabilities,
    FilingIssueDetail,
    FilingNeedsHuman,
    FilingRequestSnapshot,
    LocalFilingStore,
)
from jurisync.hosted import initial_drafts, protocolo
from jurisync.hosted.app import build_app
from jurisync.hosted.store import digest
from jurisync.hosted.vault import Vault

from .test_artifacts import make_pdf
from .test_office_endpoint import OfficeCase
from .test_protocolo import EMAIL, PATH, PORTAL
from .test_signin_security import BASE, PASSWORD

KZ = "trt5-1g"
KEY = "3" * 32
LOCATOR = "https://portal.example.test/draft?id=812&token=ficcao"


def pedido(portal=PORTAL):
    return {
        "portal": portal,
        "processo": {},
        "partes": [{"polo": "ativo", "nome": "Iara Fictícia", "cpf": "123.456.789-09"}],
        "documentos": [{"principal": True}, {"tipo": "Documento Diverso", "descricao": "Anexo fictício"}],
    }


class FakeDraftAdapter:
    capabilities = FilingCapabilities(
        filing_types=("peticao_inicial",),
        max_attachment_bytes=10 * 2**20,
        kinds=("inicial",),
        modes=("draft_only",),
        supports_draft_delete=True,
    )

    def __init__(self, opened, portal):
        self.opened = opened
        self.portal = portal
        self.bound = []
        self.preparations = []
        self.deletions = []
        self.started = threading.Event()
        self.proceed = threading.Event()
        self.proceed.set()
        self.conflict = None

    def phases(self, _spec):
        return ("create_draft", "documents")

    def prepare(self, spec, context):
        with self.opened(self.portal):
            self.preparations.append((credentials.tenant(), self.portal, context.completed("create_draft")))
            self.started.set()
            if not self.proceed.wait(5):
                raise AssertionError("O teste não liberou o portal fictício.")
            if context.remote_draft_id is None:
                context.reserve_remote_creation()
                context.bind_remote_draft("812", LOCATOR)
                self.bound.append(spec.tenant)
                context.record_phase_done("create_draft", "a" * 64)
            if self.conflict is not None:
                raise self.conflict
            assert context.remote_draft_locator == LOCATOR
            context.record_phase_done("documents", "b" * 64)

    def delete_remote_draft(self, _spec, remote_draft_id):
        with self.opened(self.portal):
            self.deletions.append((credentials.tenant(), remote_draft_id))


class InitialDraftsTest(OfficeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.directory.name)
        self.environment = {**self.environment, "JURISYNC_CUSTOMERS_DIR": str(self.root), "JURISYNC_PROBE_SECONDS": "0"}
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, self.environment).start()
        for tenant in ("office-a", "office-b"):
            profile = self.root / tenant
            profile.mkdir()
            (profile / "settings.toml").write_text("[hosted]\nprotocolo = true\n", encoding="utf-8")
            self.store._run("update tenants set customer = id where id = ?", tenant)
            self.vault.put(tenant, {"FICTITIOUS_PORTALS": f"{PORTAL},{KZ},trf5-2g", "PIN_FICTITIOUS": tenant})
        self.logins = []
        self.sessions = []

        def new_login(portal):
            self.logins.append((credentials.tenant(), portal, credentials.env("PIN_FICTITIOUS")))
            fresh = mock.Mock(spec=["close"])
            self.sessions.append(fresh)
            return fresh

        mock.patch.object(initial_drafts, "new_login", new_login).start()
        mock.patch.object(
            initial_drafts.access,
            "offered_portals",
            lambda _: tuple(credentials.env("FICTITIOUS_PORTALS").split(",")),
        ).start()

        def make_adapters(catalogs, _files, opened):
            self.fake = {key: FakeDraftAdapter(opened, key) for key in catalogs}
            return self.fake

        mock.patch.object(initial_drafts, "adapters_for", make_adapters).start()
        self.app = self.rebuild()

    def rebuild(self):
        app, _ = build_app(BASE, self.store, self.vault, ())
        app.state.artifacts.root = self.root / "artifacts"
        return app

    def grant(self, portal=PORTAL, tenant="office-a", email=None, allow=True):
        email = email or f"user@{tenant}.test"
        self.store.set_filing_permission(
            tenant, email, portal, allow=allow, user_ref=protocolo.user_ref(self.vault, tenant, email)
        )

    def connect(self, client, email=EMAIL):
        token = self.token(client, email, resource=f"{BASE}{PATH}")
        return token, self.mcp(client, token, PATH)

    def upload(self, client, token, name):
        uploaded = client.post(
            "/artifacts",
            content=make_pdf(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/pdf", "X-Filename": name},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        return uploaded.json()["id"]

    def upload_args(self, client, token, portal=PORTAL):
        return {
            "pedido": pedido(portal),
            "artifact_ids": [
                self.upload(client, token, name) for name in ("Peticao ficticia.pdf", "Anexo ficticio.pdf")
            ],
            "idempotency_key": KEY,
        }

    def ok(self, send, tool, args, contract):
        result = self.call(send, f"protocolo_{tool}", args)
        self.assertFalse(result.get("isError"), result)
        content = result["content"][0]["text"]
        self.assertLessEqual(len(content), responses.BUDGET)
        return TypeAdapter(contract).validate_python(self.data(result))

    def refuse(self, send, tool, args, code):
        result = self.call(send, f"protocolo_{tool}", args)
        self.assertTrue(result["isError"], result)
        message = result["content"][0]["text"]
        self.assertIn(f"[{code}]", message)
        self.assertRegex(message, r"c-[0-9a-f]{8}")
        self.assertLessEqual(len(message), responses.BUDGET)
        return message

    def wait_for_status(self, send, job_id, target):
        until = time.monotonic() + 4
        while time.monotonic() < until:
            status = self.ok(send, "get_inicial", {"job_id": job_id}, contracts.InitialFilingStatus)
            if status["status"] == target:
                return status
            time.sleep(0.02)
        self.fail(f"Estado esperado: {target}. Último status: {status}")

    def test_agent_upload_checks_original_bytes_before_initial_preparation(self):
        from io import BytesIO

        from pypdf import PdfWriter

        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            self.refuse(send, "preparar_upload_agente", {}, "not_enabled")
            self.grant()
            link = self.ok(send, "preparar_upload_agente", {}, contracts.AgentFilingUpload)
            pdf = make_pdf()
            other = BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=200, height=200)
            writer.write(other)
            sources = [pdf, other.getvalue()]
            hashes = [sha256(source).hexdigest() for source in sources]
            assert hashes[0] != hashes[1]
            args = {"link_id": link["linkId"], "sha256_esperados": hashes}
            assert self.ok(send, "get_link_upload", args, contracts.FilingUploadStatus)["status"] == "pendente"
            parts = [(link["field"], (f"teste-{i}.pdf", data, "application/pdf")) for i, data in enumerate(sources)]
            response = client.request(
                link["method"], link["url"], files=parts, headers={"Accept": "application/json"}, follow_redirects=False
            )
            assert response.status_code == link["successStatus"]
            assert client.post(link["url"], files=parts).status_code == 404
            for wrong in (hashes[::-1], hashes[:1], ["0" * 64, hashes[1]]):
                message = self.refuse(send, "get_link_upload", {**args, "sha256_esperados": wrong}, "invalid_input")
                assert all(value not in message for value in hashes)
            status = self.ok(send, "get_link_upload", args, contracts.FilingUploadStatus)
            ids = [item["id"] for item in status["artifacts"]]
            job = self.ok(
                send,
                "create_inicial",
                {"pedido": pedido(), "artifact_ids": ids, "idempotency_key": KEY},
                contracts.InitialFilingJob,
            )
            self.wait_for_status(send, job["jobId"], "ready")

    def test_browser_upload_in_order_starts_initial_preparation(self):
        self.grant()
        pdf = make_pdf()
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            link = self.ok(send, "create_link_upload", {}, contracts.FilingUploadLink)
            url = link["url"]
            args = {"link_id": link["linkId"]}
            self.assertEqual(urlsplit(url).path, "/upload/protocolo")
            self.assertEqual(link["expiresInSeconds"], 1800)
            secret = parse_qs(urlsplit(url).query)["token"][0]
            row = self.store._read("select token_digest from filing_upload_links")[0]
            self.assertEqual(row["token_digest"], digest(secret))
            self.assertNotEqual(secret, link["linkId"])
            self.assertEqual(
                self.ok(send, "get_link_upload", args, contracts.FilingUploadStatus),
                {"status": "pendente", "artifacts": []},
            )
            page = client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertIn('name="file" multiple', page.text)
            self.assertIn("Ordem dos PDFs", page.text)
            self.assertIn("script-src 'sha256-", page.headers["content-security-policy"])
            self.assertEqual(page.headers["referrer-policy"], "no-referrer")
            self.assertEqual(page.headers["cache-control"], "no-store")
            self.assertNotIn(secret, page.text)
            # Deliberately reverse alphabetical order.
            uploaded = client.post(
                url,
                files=[("file", ("Z Peticao ficticia.pdf", pdf)), ("file", ("A Anexo ficticio.pdf", pdf))],
                headers={"Accept": "text/html", "Origin": "null", "Sec-Fetch-Site": "same-origin"},
            )
            self.assertEqual(uploaded.status_code, 201, uploaded.text)
            self.assertIn("PDFs recebidos", uploaded.text)
            self.assertNotIn("Z Peticao", uploaded.text)
            status = self.ok(send, "get_link_upload", args, contracts.FilingUploadStatus)
            self.assertEqual(status["status"], "recebido")
            self.assertEqual(
                [item["name"] for item in status["artifacts"]], ["Z Peticao ficticia.pdf", "A Anexo ficticio.pdf"]
            )
            ids = []
            for item in status["artifacts"]:
                self.assertEqual((item["size"], item["pages"], item["sha256"]), (len(pdf), 1, sha256(pdf).hexdigest()))
                self.assertNotIn(item["id"], uploaded.text)
                ids.append(item["id"])
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.post(url, files={"file": ("Outro ficticio.pdf", pdf)}).status_code, 404)
            job = self.ok(
                send,
                "create_inicial",
                {"pedido": pedido(), "artifact_ids": ids, "idempotency_key": KEY},
                contracts.InitialFilingJob,
            )
            self.wait_for_status(send, job["jobId"], "ready")
            with LocalFilingStore(self.store.path, cipher=self.vault) as jobs:
                saved = jobs.spec("office-a", job["jobId"])
                self.assertEqual([ref.artifact_id for ref in saved.artifacts], ids)

    def test_browser_upload_rejects_invalid_pdf_quota_and_oversize_without_partial_batch(self):
        self.grant()
        pdf = make_pdf()
        self.app.state.artifacts.max_bytes = len(pdf)
        self.app.state.artifacts.tenant_bytes = len(pdf) * 2 - 1
        # The router captures max_bytes at startup, while storage checks it for every PDF.
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            link = self.ok(send, "create_link_upload", {}, contracts.FilingUploadLink)
            url = link["url"]
            valid = ("file", ("Minuta ficticia.pdf", pdf))
            different = ("file", ("Outra.pdf", make_pdf(101)))
            for files, status, error in (
                ([valid, ("file", ("Invalido.pdf", b"%PDF-1.7\n%%EOF"))], 400, "invalid_pdf"),
                ([valid, different], 507, "storage_quota_exceeded"),
                ([("file", ("Grande.pdf", pdf + b"x"))], 413, "file_too_large"),
            ):
                response = client.post(url, files=files)
                self.assertEqual((response.status_code, response.json()), (status, {"error": error}))
                read = self.ok(send, "get_link_upload", {"link_id": link["linkId"]}, contracts.FilingUploadStatus)
                self.assertEqual(read, {"status": "pendente", "artifacts": []})
            with mock.patch.object(self.store, "finish_filing_upload", return_value=False):
                self.assertEqual(client.post(url, files=[valid]).status_code, 404)
            # A refused completion must return the entire quota to the office.
            self.assertEqual(client.post(url, files=[valid]).status_code, 201)
            another = self.ok(send, "create_link_upload", {}, contracts.FilingUploadLink)
            self.assertEqual(client.post(another["url"], files=[different]).status_code, 507)
            self.assertEqual(client.post(another["url"], files=[valid, valid]).status_code, 201)

    def test_browser_upload_expires_and_rejects_cross_origin_or_revoked_grants(self):
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            self.refuse(send, "create_link_upload", {}, "not_enabled")
            self.grant()
            expired = self.ok(send, "create_link_upload", {}, contracts.FilingUploadLink)
            self.store._run("update filing_upload_links set expires = 0 where id = ?", expired["linkId"])
            files = {"file": ("Documento ficticio.pdf", make_pdf())}
            self.assertEqual(client.get(expired["url"]).status_code, 404)
            self.assertEqual(client.post(expired["url"], files=files).status_code, 404)
            read = self.ok(send, "get_link_upload", {"link_id": expired["linkId"]}, contracts.FilingUploadStatus)
            self.assertEqual(read, {"status": "expirado", "artifacts": []})

            link = self.ok(send, "create_link_upload", {}, contracts.FilingUploadLink)
            response = client.post(link["url"], files=files, headers={"Origin": "https://indesejado.example.test"})
            self.assertEqual(response.status_code, 403)
            self.grant(allow=False)
            self.assertEqual(client.get(link["url"]).status_code, 404)
            self.assertEqual(client.post(link["url"], files=files).status_code, 404)
            self.refuse(send, "get_link_upload", {"link_id": link["linkId"]}, "not_enabled")

            self.grant()
            (self.root / "office-a" / "settings.toml").write_text("[hosted]\nprotocolo = false\n", encoding="utf-8")
            self.assertEqual(client.get(link["url"]).status_code, 404)
            self.assertEqual(client.post(link["url"], files=files).status_code, 404)

    def test_link_status_is_private_to_issuing_user_and_tenant_and_only_one_post_wins(self):
        colleague = "other@office-a.test"
        self.store.add_user(colleague, "office-a", PASSWORD)
        self.grant()
        self.grant(email=colleague)
        self.grant(tenant="office-b")
        with TestClient(self.app, base_url=BASE) as client:
            _, issuer = self.connect(client)
            _, same_office = self.connect(client, colleague)
            other_token, other_office = self.connect(client, "user@office-b.test")
            link = self.ok(issuer, "create_link_upload", {}, contracts.FilingUploadLink)
            args = {"link_id": link["linkId"]}
            for outsider in (same_office, other_office):
                self.refuse(outsider, "get_link_upload", args, "not_found")

            def post(name):
                return client.post(
                    link["url"] + "&tenant=office-b",
                    files={"file": (name, make_pdf())},
                    headers={"Authorization": f"Bearer {other_token}"},
                ).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(post, ("Primeiro.pdf", "Segundo.pdf"))), [201, 404])
            read = self.ok(issuer, "get_link_upload", args, contracts.FilingUploadStatus)
            self.assertEqual(read["status"], "recebido")
            self.assertEqual(len(read["artifacts"]), 1)
            item = read["artifacts"][0]
            for outsider in (same_office, other_office):
                self.refuse(outsider, "get_link_upload", args, "not_found")
            with self.assertRaises(FileNotFoundError):
                self.app.state.artifacts.stat("office-b", item["id"])
            self.assertEqual(self.app.state.artifacts.stat("office-a", item["id"]).metadata(), item)

    def test_create_is_idempotent_and_background_then_delete(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as client:
            token, send = self.connect(client)
            args = self.upload_args(client, token)
            adapter = self.fake[PORTAL]
            adapter.proceed.clear()
            self.addCleanup(adapter.proceed.set)
            try:
                first = self.ok(send, "create_inicial", args, contracts.InitialFilingJob)
                self.assertTrue(adapter.started.wait(2))
                retry = self.ok(send, "create_inicial", args, contracts.InitialFilingJob)
                self.assertEqual(first["jobId"], retry["jobId"])
                self.refuse(
                    send, "create_inicial", {**args, "artifact_ids": args["artifact_ids"][::-1]}, "invalid_input"
                )
            finally:
                adapter.proceed.set()
            job_id = first["jobId"]
            ready = self.wait_for_status(send, job_id, "ready")
            self.assertEqual(ready["remoteDraftId"], "812")
            self.assertEqual(ready["nextAction"]["action"], "manual_protocol_in_portal")
            self.assertNotIn("receipt", responses.compact(ready))
            self.assertEqual(adapter.bound, ["office-a"])
            self.assertEqual(self.logins, [("office-a", PORTAL, "office-a")])
            with LocalFilingStore(self.store.path, cipher=self.vault) as jobs:
                saved = jobs.spec("office-a", job_id)
                self.assertEqual([ref.artifact_id for ref in saved.artifacts], args["artifact_ids"])
                self.assertNotEqual(jobs.require_job("office-a", job_id).remote_draft_locator, LOCATOR)
            snapshot = self.store._read("select payload_json from preparation_snapshots")[0][0]
            self.assertNotIn("Iara Fictícia", snapshot)
            self.assertNotIn("Anexo ficticio.pdf", snapshot)
            with mock.patch.object(self.app.state.artifacts, "stat", side_effect=FileNotFoundError):
                self.assertEqual(self.ok(send, "create_inicial", args, contracts.InitialFilingJob)["jobId"], job_id)
            for _ in range(2):
                deleted = self.ok(send, "delete_inicial", {"job_id": job_id}, contracts.InitialFilingJob)
                self.assertEqual(deleted["status"], "deleted")
            self.assertEqual(adapter.deletions, [("office-a", "812")])
            for session in self.sessions:
                session.close.assert_called_once()

    def test_intersection_and_refusals_before_portal_or_pdf(self):
        self.grant()
        self.grant("trf1-1g")
        self.grant("trf5-2g")
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            found = self.ok(send, "list_portais_inicial", {}, contracts.InitialFilingPortals)
            self.assertEqual(found, {"portals": [PORTAL]})
            for portal, code in ((KZ, "not_enabled"), ("trf1-1g", "not_configured"), ("trf5-2g", "not_supported")):
                with self.subTest(portal=portal):
                    self.refuse(send, "get_guia_inicial", {"portal": portal}, code)
                    self.refuse(
                        send,
                        "create_inicial",
                        {"pedido": pedido(portal), "artifact_ids": ["1" * 32, "2" * 32], "idempotency_key": KEY},
                        code,
                    )
            self.refuse(send, "create_inicial", {"pedido": {"portal": PORTAL}}, "invalid_input")
        self.assertEqual(self.logins, [])
        self.assertEqual(self.store._read("select id from preparation_jobs"), [])

    def test_isolates_artifacts_and_jobs_between_tenants_and_users(self):
        for tenant in ("office-a", "office-b"):
            self.grant(tenant=tenant)
        second = "segundo@office-a.test"
        self.store.add_user(second, "office-a", PASSWORD)
        self.grant(email=second)
        with TestClient(self.app, base_url=BASE) as client:
            token_a, send_a = self.connect(client)
            token_b, send_b = self.connect(client, "user@office-b.test")
            _, other = self.connect(client, second)
            args_a = self.upload_args(client, token_a)
            self.refuse(send_b, "create_inicial", args_a, "not_found")
            first = self.ok(send_a, "create_inicial", args_a, contracts.InitialFilingJob)
            for sender in (send_b, other):
                for tool in ("get_inicial", "resume_inicial", "delete_inicial"):
                    self.refuse(sender, tool, {"job_id": first["jobId"]}, "not_found")
            self.refuse(other, "create_inicial", args_a, "invalid_input")
            new = self.ok(send_b, "create_inicial", self.upload_args(client, token_b), contracts.InitialFilingJob)
            self.assertNotEqual(first["jobId"], new["jobId"])
            self.wait_for_status(send_a, first["jobId"], "ready")
            self.wait_for_status(send_b, new["jobId"], "ready")
            self.grant(allow=False)
            self.refuse(send_a, "get_inicial", {"job_id": first["jobId"]}, "not_enabled")
        self.assertCountEqual(self.logins, [("office-a", PORTAL, "office-a"), ("office-b", PORTAL, "office-b")])

    def test_needs_human_reason_reaches_the_status_and_keeps_the_guards(self):
        self.grant()
        self.fake[PORTAL].conflict = FilingNeedsHuman(
            "Pessoa Fictícia Sigilosa diverge no portal",
            details=[FilingIssueDetail(code="nome_divergente", item_ref="party-active-01", fields=("parte.nome",))],
        )
        with TestClient(self.app, base_url=BASE) as client:
            token, send = self.connect(client)
            job = self.ok(send, "create_inicial", self.upload_args(client, token), contracts.InitialFilingJob)
            args = {"job_id": job["jobId"]}
            status = self.wait_for_status(send, job["jobId"], "needs_human")
            [detail] = status["issue"]["details"]
            self.assertIn("retomada está bloqueada", status["issue"]["next_step"])
            self.assertEqual(
                (detail["code"], detail["item_ref"], detail["fields"]),
                ("nome_divergente", "party-active-01", ["parte.nome"]),
            )
            self.assertEqual((detail["message"], detail["next_step"]), REVIEW_REASONS["nome_divergente"])
            self.assertNotIn("Sigilosa", str(status))
            refused = self.refuse(send, "resume_inicial", args, "filing_needs_human")
            self.assertNotIn("Sigilosa", refused)
            deleted = self.ok(send, "delete_inicial", args, contracts.InitialFilingJob)
            self.assertEqual(deleted["status"], "deleted")
        self.assertEqual(self.fake[PORTAL].deletions, [("office-a", "812")])

    def test_restart_recovers_bound_checkpoint_and_quarantines_unbound_creation(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as client:
            token, _ = self.connect(client)
            args = self.upload_args(client, token)
        assert not self.logins
        data = pedido()
        refs = []
        for doc, artifact_id in zip(data["documentos"], args["artifact_ids"], strict=True):
            pdf = self.app.state.artifacts.stat("office-a", artifact_id)
            doc["arquivo"] = pdf.name
            refs.append(ArtifactRef(artifact_id=pdf.id, sha256=pdf.sha256, size_bytes=pdf.size, pages=pdf.pages))
        spec = FilingRequestSnapshot(tenant="office-a", user=EMAIL, court="TRF5", request=data, artifacts=tuple(refs))
        with LocalFilingStore(self.store.path, cipher=self.vault, clock=lambda: time.time() - 180) as jobs:
            bound = jobs.create_or_get_job(spec, idempotency_key="4" * 32)
            reserved = jobs.create_or_get_job(spec, idempotency_key="5" * 32)
            for job in (bound, reserved):
                leased = jobs.start_preparation(
                    "office-a", job.id, "runner:crashed", 120, phases=("create_draft", "documents")
                )
                jobs.reserve_remote_creation("office-a", job.id, leased.lease_token)
                if job == bound:
                    jobs.bind_remote_draft("office-a", job.id, leased.lease_token, "812", locator=LOCATOR)
                    jobs.record_phase("office-a", job.id, leased.lease_token, "create_draft", "a" * 64)
        self.app = self.rebuild()
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            failed = self.ok(send, "get_inicial", {"job_id": bound.id}, contracts.InitialFilingStatus)
            self.assertEqual((failed["status"], failed["issue"]["code"]), ("preparing_failed", "filing_interrupted"))
            ambiguous = self.ok(send, "get_inicial", {"job_id": reserved.id}, contracts.InitialFilingStatus)
            self.assertEqual(ambiguous["status"], "creation_ambiguous")
            self.refuse(send, "resume_inicial", {"job_id": reserved.id}, "filing_creation_ambiguous")
            self.assertEqual(self.logins, [])
            self.ok(send, "resume_inicial", {"job_id": bound.id}, contracts.InitialFilingJob)
            self.wait_for_status(send, bound.id, "ready")
        fake = self.fake[PORTAL]
        self.assertEqual(fake.bound, [])
        self.assertEqual(fake.preparations, [("office-a", PORTAL, "a" * 64)])

    def test_catalog_pages_keep_budget_and_continuation(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            guide = self.ok(send, "get_guia_inicial", {"portal": PORTAL}, contracts.FilingGuide)
            self.assertIn("protocolo_create_inicial", guide["text"])
            options = self.ok(
                send,
                "list_opcoes_inicial",
                {"portal": PORTAL, "campo": "processo.materia"},
                contracts.InitialFilingOptionsPage,
            )
            self.assertTrue(options["items"])
            subjects = self.ok(
                send,
                "search_assuntos_inicial",
                {"portal": PORTAL, "busca": "Aposentadoria"},
                contracts.InitialFilingSubjectsPage,
            )
            self.assertEqual(subjects["fonte"], "tpu_cnj")
            self.assertTrue(subjects["items"])
            with mock.patch.object(
                initial_drafts,
                "tpu_subjects",
                return_value={str(index): ("Tema " + "f" * 900, None) for index in range(200)},
            ):
                first = self.ok(
                    send,
                    "search_assuntos_inicial",
                    {"portal": PORTAL, "busca": "Tema"},
                    contracts.InitialFilingSubjectsPage,
                )
                self.assertEqual(first["next"], {"offset": first["returned"]})
                following = self.ok(
                    send,
                    "search_assuntos_inicial",
                    {"portal": PORTAL, "busca": "Tema", **first["next"]},
                    contracts.InitialFilingSubjectsPage,
                )
                self.assertEqual(following["items"][0]["codigo"], str(first["returned"]))
            with mock.patch.object(initial_drafts, "tpu_subjects", return_value={"1": ("F" * 60001, None)}):
                self.refuse(send, "search_assuntos_inicial", {"portal": PORTAL, "busca": "f"}, "portal_error")
        self.assertEqual(self.logins, [])

    def test_kz_reads_routing_and_selectable_subjects_with_a_fresh_office_login(self):
        self.grant(KZ)
        api = mock.Mock()
        api.jurisdictions.return_value = [{"id": 1, "descricao": "Vila Fictícia"}]
        api.classes.return_value = [{"id": 2, "descricao": "Classe Fictícia"}]
        api.subjects.return_value = [
            {"codigo": "10001", "descricao": "Assunto fictício", "podeAdicionarAoProcesso": True},
            {"codigo": "10002", "descricao": "Assunto fictício", "podeAdicionarAoProcesso": False},
        ]
        with mock.patch.object(initial_drafts, "KzFilingApi", return_value=api):
            with TestClient(self.app, base_url=BASE) as client:
                _, send = self.connect(client)
                classes = self.ok(
                    send,
                    "list_opcoes_inicial",
                    {"portal": KZ, "campo": "processo.classe", "dependencias": ["Vila Fictícia"]},
                    contracts.InitialFilingOptionsPage,
                )
                self.assertEqual(classes["items"], [{"campo": "processo.classe", "rotulo": "Classe Fictícia"}])
                subjects = self.ok(
                    send,
                    "search_assuntos_inicial",
                    {"portal": KZ, "busca": "assunto", "jurisdicao": "Vila Fictícia", "classe": "Classe Fictícia"},
                    contracts.InitialFilingSubjectsPage,
                )
                self.assertEqual(subjects["fonte"], "portal")
                self.assertEqual([item["codigo"] for item in subjects["items"]], ["10001"])
                api.json.side_effect = lambda path, **_: {
                    "/estados": [{"id": 29, "sigla": "BA", "nome": "Bahia"}],
                    "/estados/29/municipios": [{"id": 37, "nome": "Município Fictício"}],
                    "/dominio/atividadeseconomicas": [{"id": 9, "nome": "Atividade Fictícia"}],
                }[path]
                for field, parents, label in (
                    ("processo.estado", [], "Bahia"),
                    ("processo.municipio", ["BA"], "Município Fictício"),
                    ("processo.atividade_economica", [], "Atividade Fictícia"),
                ):
                    page = self.ok(
                        send,
                        "list_opcoes_inicial",
                        {"portal": KZ, "campo": field, "dependencias": parents},
                        contracts.InitialFilingOptionsPage,
                    )
                    self.assertEqual((page["fonte"], [item["rotulo"] for item in page["items"]]), ("portal", [label]))
        api.subjects.assert_called_once_with(1, 2)
        self.assertEqual(self.logins, [("office-a", KZ, "office-a")] * 5)

    def test_vault_rotation_preserves_checkpoints_and_tenant_removal_purges_snapshot(self):
        spec = FilingRequestSnapshot(
            tenant="office-a",
            user=EMAIL,
            court="TRF5",
            request={**pedido(), "documentos": [{"principal": True, "arquivo": "P1.pdf"}]},
            artifacts=(ArtifactRef(artifact_id="1" * 32, sha256="a" * 64, size_bytes=10, pages=1),),
        )
        with LocalFilingStore(self.store.path, cipher=self.vault) as jobs:
            job = jobs.create_or_get_job(spec, idempotency_key=KEY)
            lease = jobs.start_preparation("office-a", job.id, "runner:rotate", 120).lease_token
            jobs.reserve_remote_creation("office-a", job.id, lease)
            jobs.bind_remote_draft("office-a", job.id, lease, "812", locator=LOCATOR)
        key = b"n" * 32
        # The original vault key is purely synthetic in this test.
        old_key = next(iter(self.vault._keys.values()))
        vault = Vault(self.vault.root, key, old_keys=[old_key], store_path=self.store.path)
        self.assertTrue(self.store.vault_rotation_pending(vault))
        self.store.rotate_vault_tenant(vault, "office-a", {})
        self.assertFalse(self.store.vault_rotation_pending(vault))
        retired = Vault(self.vault.root, key, store_path=self.store.path)
        with LocalFilingStore(self.store.path, cipher=retired) as jobs:
            self.assertEqual(jobs.spec("office-a", job.id), spec)
            locator = jobs.require_job("office-a", job.id).remote_draft_locator
            self.assertEqual(jobs.open_locator("office-a", job.id, locator), LOCATOR)
        self.store.remove_tenant("office-a")
        self.assertEqual(self.store._read("select payload_json from preparation_snapshots"), [])


def test_factory_uses_writable_profiles_and_kz_catalogues(tmp_path):
    catalogs = initial_drafts.catalogues()
    assert initial_drafts.supported_portals() <= catalogs.keys()
    kz = initial_drafts.kz_catalog
    assert catalogs.keys() & kz.PORTALS == {key for key in kz.PORTALS if not kz.build_catalog(key).write_problem()}
    assert {key for key, catalog in catalogs.items() if catalog.family == "eproc"} == {
        "trf4-1g-pr",
        "trf4-1g-sc",
        "tjsc-1g",
    }
    adapters = initial_drafts.adapters_for(catalogs, ArtifactStore(tmp_path), mock.Mock(side_effect=AssertionError))
    assert adapters.keys() == catalogs.keys()
    assert isinstance(adapters["trf4-1g-pr"], initial_drafts.EprocFilingAdapter)
    assert all(item.capabilities.modes == ("draft_only",) for item in adapters.values())
    assert all(item.capabilities.supports_draft_delete for item in adapters.values())


def test_kz_hosted_draft_refuses_global_registration_write_before_request():
    session = mock.Mock()
    api = KzFilingApi(session, KZ, draft_only=True)
    with pytest.raises(FilingNeedsHuman):
        api.call("POST", "/pessoas/fisicas", label="cadastro fictício")
    assert session.mock_calls == []
