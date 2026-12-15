"""Offline coverage of the hosted juntada tools and their draft-only adapter contract."""

import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import pytest
from pydantic import TypeAdapter, ValidationError
from starlette.testclient import TestClient

from jurisync.core import cnj, contracts, credentials, responses
from jurisync.core.errors import PortalUnavailable
from jurisync.core.filing import FilingAttachment, FilingCapabilities, FilingDraft, LocalFilingStore
from jurisync.core.filing.juntada import JuntadaCatalog, JuntadaDocumentType
from jurisync.core.filing.models import ArtifactRef, JuntadaRequest, JuntadaRequestSnapshot
from jurisync.hosted import access, protocolo
from jurisync.hosted.app import build_app
from jurisync.hosted.initial_drafts import catalogues
from jurisync.hosted.juntada_drafts import JuntadaDrafts

from .test_artifacts import make_pdf
from .test_office_endpoint import OfficeCase
from .test_protocolo import EMAIL, PATH, PORTAL, PROCESS
from .test_signin_security import BASE, PASSWORD

KEY = "f" * 32
TOOLS = {"list_portais", "list_opcoes", "create", "get", "resume", "delete"}


class FakeAdapter:
    capabilities = FilingCapabilities(
        filing_types=("p1",),
        max_attachment_bytes=2**20,
        max_attachment_pages=5,
        kinds=("intermediaria",),
        modes=("draft_only",),
        supports_draft_delete=True,
    )
    catalog = JuntadaCatalog(
        petition_types={"p1": "Petição fictícia"},
        principal_types={"d1": JuntadaDocumentType("Peça fictícia")},
        attachment_types={"d2": JuntadaDocumentType("Anexo fictício", supports_secrecy=True)},
    )

    def __init__(self):
        self.portfolio = {PROCESS}
        self.pending = None
        self.created = 0
        self.deleted = []
        self.attached = []
        self.fail_once = False
        self.uncertain_delete = False
        self.opens = 0

    @contextmanager
    def open(self, spec, open_pdf):
        assert (credentials.tenant(), spec.tenant, spec.user, spec.portal) == ("office-a", "office-a", EMAIL, PORTAL)
        self.opens += 1
        yield FakeSession(self, spec, open_pdf)


class FakeSession:
    def __init__(self, portal, spec, open_pdf):
        self.portal = portal
        self.spec = spec
        self.open_pdf = open_pdf

    def in_portfolio(self):
        return self.spec.request.processo in self.portal.portfolio

    def inspect_pending(self, remote_id):
        return self.portal.pending if remote_id in (None, self.portal.pending) else None

    def create_pending(self):
        assert self.in_portfolio()
        assert self.portal.pending is None
        self.portal.created += 1
        self.portal.pending = "j-42"
        return self.portal.pending

    def prepare_documents(self, remote_id, context):
        assert remote_id == self.portal.pending
        documents = zip(self.spec.request.documentos, self.spec.artifacts, strict=True)
        for doc, ref in sorted(documents, key=lambda item: not item[0].principal):
            if doc.arquivo in self.portal.attached:
                continue
            with self.open_pdf(ref) as (_, stream):
                assert hashlib.sha256(stream.read()).hexdigest() == ref.sha256
            self.portal.attached.append(doc.arquivo)
            if self.portal.fail_once:
                self.portal.fail_once = False
                raise PortalUnavailable("Interrupção fictícia depois de anexar o principal.")
        context.update_items("documents", done=len(self.portal.attached), total=len(self.spec.artifacts))

    def verify(self, remote_id, context):
        assert remote_id == self.portal.pending
        assert self.portal.attached == [
            doc.arquivo for doc in sorted(self.spec.request.documentos, key=lambda doc: not doc.principal)
        ]
        context.emit_event("verify", "verified")

    def delete_pending(self, remote_id):
        assert self.in_portfolio()
        assert remote_id == self.portal.pending
        self.portal.deleted.append(remote_id)
        if not self.portal.uncertain_delete:
            self.portal.pending = None


def pedido(principal="1" * 32, attachment="2" * 32):
    return {
        "portal": PORTAL,
        "processo": PROCESS,
        "tipo": "p1",
        "documentos": [
            {"arquivo": attachment, "tipo": "d2", "sigilo": True},
            {"arquivo": principal, "tipo": "d1", "principal": True, "descricao": "Manifestação fictícia"},
        ],
    }


@pytest.mark.parametrize("main_flags", [(True, True), (False, False)])
def test_pedido_exige_um_principal(main_flags):
    request = pedido()
    for document, main in zip(request["documentos"], main_flags, strict=True):
        document["principal"] = main
    with pytest.raises(ValidationError, match="exatamente um documento"):
        JuntadaRequest.model_validate(request)


@pytest.mark.parametrize("number", ["0000001", f"x{PROCESS}", PROCESS.replace("-", "."), 123])
def test_pedido_recusa_cnj_invalido(number):
    with pytest.raises(ValidationError, match="processo"):
        JuntadaRequest.model_validate({**pedido(), "processo": number})


def test_snapshot_hash_normaliza_cnj_e_fixa_metadados_e_ordem():
    request = JuntadaRequest.model_validate(pedido())
    refs = tuple(
        ArtifactRef(artifact_id=doc.arquivo, sha256="a" * 64, size_bytes=100, pages=1) for doc in request.documentos
    )
    spec = JuntadaRequestSnapshot(tenant="office-a", user=EMAIL, court="TRF5", request=request, artifacts=refs)
    normalized = JuntadaRequest.model_validate({**pedido(), "processo": cnj.digits(PROCESS)})
    assert normalized == request
    assert JuntadaRequestSnapshot.model_validate_json(spec.model_dump_json()).draft_hash == spec.draft_hash
    changed = spec.model_copy(update={"artifacts": (refs[0].model_copy(update={"pages": 2}), refs[1])})
    assert changed.draft_hash != spec.draft_hash
    with pytest.raises(ValidationError, match="ordem do pedido"):
        JuntadaRequestSnapshot.model_validate({**spec.model_dump(), "artifacts": refs[::-1]})


class JuntadaDraftsTest(OfficeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.directory.name)
        profile = self.root / "office-a"
        profile.mkdir()
        (profile / "settings.toml").write_text("[hosted]\nprotocolo = true\n", encoding="utf-8")
        self.store._run("update tenants set customer = id where id = 'office-a'")
        env = mock.patch.dict(
            os.environ, {**self.environment, "JURISYNC_CUSTOMERS_DIR": str(self.root), "JURISYNC_PROBE_SECONDS": "0"}
        )
        env.start()
        self.addCleanup(env.stop)
        self.configured = (PORTAL,)
        offered = mock.patch.object(
            access, "offered_portals", lambda family: self.configured if family == "pje" else ()
        )
        offered.start()
        self.addCleanup(offered.stop)
        self.adapter = FakeAdapter()

    def app_for(self, adapters=None):
        app, _ = build_app(BASE, self.store, self.vault, (), juntada_adapters=adapters)
        app.state.artifacts.root = self.root / "artifacts"
        return app

    def grant(self, email=EMAIL, *, portal=PORTAL):
        self.store.set_filing_permission(
            "office-a", email, portal, allow=True, user_ref=protocolo.user_ref(self.vault, "office-a", email)
        )

    def connect(self, client, email=EMAIL):
        token = self.token(client, email, resource=f"{BASE}{PATH}")
        return token, self.mcp(client, token, PATH)

    def upload(self, client, token):
        uploaded = client.post(
            "/artifacts",
            content=make_pdf(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/pdf", "X-Filename": "P1.pdf"},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        return uploaded.json()["id"]

    def ok(self, send, tool, contract, **args):
        result = self.call(send, f"protocolo_{tool}_juntada", args)
        assert not result.get("isError"), result
        assert len(result["content"][0]["text"]) <= responses.BUDGET
        return TypeAdapter(contract).validate_python(self.data(result))

    def refuse(self, send, tool, code, **args):
        result = self.call(send, f"protocolo_{tool}_juntada", args)
        assert result["isError"], result
        message = result["content"][0]["text"]
        assert f"[{code}]" in message
        self.assertRegex(message, r"c-[0-9a-f]{8}")

    def create(self, send, request):
        return self.ok(send, "create", contracts.JuntadaFilingJob, pedido=request, idempotency_key=KEY)["jobId"]

    def status(self, send, job_id, target):
        deadline = time.monotonic() + 5
        while True:
            status = self.ok(send, "get", contracts.JuntadaFilingStatus, job_id=job_id)
            if status["status"] == target:
                return status
            if time.monotonic() >= deadline:
                self.fail(f"Estado esperado: {target}. Último status: {status}")
            time.sleep(0.02)

    def test_agent_upload_to_juntada(self):
        self.grant()
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            _, send = self.connect(client)
            link = TypeAdapter(contracts.AgentFilingUpload).validate_python(
                self.data(self.call(send, "protocolo_preparar_upload_agente", {}))
            )
            pdf = make_pdf()
            parts = [(link["field"], (name, pdf, "application/pdf")) for name in ("Principal.pdf", "Anexo.pdf")]
            assert client.post(link["url"], files=parts).status_code == 201
            result = self.call(
                send,
                "protocolo_get_link_upload",
                {"link_id": link["linkId"], "sha256_esperados": [hashlib.sha256(pdf).hexdigest()] * 2},
            )
            status = TypeAdapter(contracts.FilingUploadStatus).validate_python(self.data(result))
            ids = [item["id"] for item in status["artifacts"]]
            assert self.adapter.created == 0
            job = self.create(send, pedido(*ids))
            self.status(send, job, "ready")
            assert self.adapter.attached == ids

    def test_defaults_require_permission_and_can_be_disabled(self):
        self.configured = ("tjba-1g", "tjba-2g", "tjsc-1g", "tjsc-2g", "trf1-1g", "trf1-2g", "tjdft-1g", PORTAL)
        with TestClient(self.app_for(), base_url=BASE) as client:
            _, send = self.connect(client)
            assert self.ok(send, "list_portais", contracts.JuntadaFilingPortals) == {"portals": []}
            for portal in self.configured:
                self.store.set_filing_permission(
                    "office-a", EMAIL, portal, allow=True, user_ref=protocolo.user_ref(self.vault, "office-a", EMAIL)
                )
            assert self.ok(send, "list_portais", contracts.JuntadaFilingPortals) == {
                "portals": ["tjba-1g", "tjba-2g", "tjsc-1g", "tjsc-2g", "trf1-1g", "trf1-2g"]
            }
        with TestClient(self.app_for({}), base_url=BASE) as client:
            _, send = self.connect(client)
            assert self.ok(send, "list_portais", contracts.JuntadaFilingPortals) == {"portals": []}

    def test_capabilities_match_both_lists_without_enabling_submission(self):
        self.configured = ("trf5-1g", "trt10-1g", "tjsc-2g", "tjba-1g", "tjrj-eproc-1g")
        for portal in (*self.configured, "tjba-2g"):
            self.grant(portal=portal)
        with TestClient(self.app_for(), base_url=BASE) as client:
            _, send = self.connect(client)
            lists = {}
            for kind in ("inicial", "juntada"):
                lists[kind] = set(self.data(self.call(send, f"protocolo_list_portais_{kind}", {}))["portals"])
            assert lists["inicial"] - lists["juntada"] == {"trf5-1g"}
            assert lists["juntada"] - lists["inicial"] == {"tjsc-2g"}
            for portal in lists["inicial"] | lists["juntada"]:
                result = self.call(send, "protocolo_get_capacidades", {"portal": portal})
                assert not result.get("isError"), result
                caps = self.data(result)
                assert caps["mode"] == "draft_only"
                assert set(caps["drafts"]) == {kind for kind, keys in lists.items() if portal in keys}
                for kind, flow in caps["drafts"].items():
                    assert flow["createTool"] == f"protocolo_create_{kind}"
                    assert flow["filingTypes"] and flow["requiredSignatures"] == []
                    assert 0 < caps["maxAttachmentBytes"] <= flow["maxAttachmentBytes"]
            for portal, code in (
                ("tjba-2g", "not_configured"),
                ("tjrj-eproc-1g", "not_supported"),
                ("trf1-1g", "not_enabled"),
            ):
                result = self.call(send, "protocolo_get_capacidades", {"portal": portal})
                assert result["isError"] and f"[{code}]" in result["content"][0]["text"], result

    def test_default_tools_offer_only_validated_installations_with_own_catalog(self):
        self.configured = ("trt10-1g", "trt20-1g", "trt10-2g", "trt5-1g", "trt5-2g", "tst", "trt20-2g")
        for portal in self.configured:
            self.grant(portal=portal)
        with TestClient(self.app_for(), base_url=BASE) as client:
            _, send = self.connect(client)
            assert {name for name in self.names(send) if name.endswith("_juntada")} == {
                f"protocolo_{tool}_juntada" for tool in TOOLS
            }
            listed = self.ok(send, "list_portais", contracts.JuntadaFilingPortals)
            assert listed == {"portals": ["trt10-1g", "trt10-2g", "trt20-1g", "trt5-1g", "trt5-2g", "tst"]}
            for portal, code in (("trt10-1g", "1012"), ("trt20-1g", "485")):
                options = self.ok(send, "list_opcoes", contracts.JuntadaFilingOptionsPage, portal=portal)
                assert {
                    "campo": "tipo",
                    "codigo": code,
                    "rotulo": "Acordo",
                } in options["items"]
            self.refuse(send, "list_opcoes", "not_supported", portal="trt20-2g")

    def test_catalog_respects_portal_configuration_and_user_grant(self):
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            _, send = self.connect(client)
            assert self.ok(send, "list_portais", contracts.JuntadaFilingPortals) == {"portals": []}
            self.refuse(send, "list_opcoes", "not_enabled", portal=PORTAL)
        self.grant()
        self.configured = ()
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            _, send = self.connect(client)
            assert self.ok(send, "list_portais", contracts.JuntadaFilingPortals) == {"portals": []}
            self.refuse(send, "list_opcoes", "not_configured", portal=PORTAL)

    def test_resume_ready_and_confirmed_delete(self):
        self.grant()
        self.adapter.fail_once = True
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            token, send = self.connect(client)
            assert self.ok(send, "list_portais", contracts.JuntadaFilingPortals) == {"portals": [PORTAL]}
            options = self.ok(send, "list_opcoes", contracts.JuntadaFilingOptionsPage, portal=PORTAL)
            assert [(item["codigo"], item.get("aceitaSigilo")) for item in options["items"]] == [
                ("p1", None),
                ("d1", False),
                ("d2", True),
            ]
            principal, attachment = self.upload(client, token), self.upload(client, token)
            request = pedido(principal, attachment)
            job_id = self.create(send, request)
            stalled = self.status(send, job_id, "preparing_failed")
            assert stalled["progress"]["completed_phases"] == ["create_draft"]
            assert self.adapter.attached == [principal]
            self.ok(send, "resume", contracts.JuntadaFilingJob, job_id=job_id)
            ready = self.status(send, job_id, "ready")
            assert ready["nextAction"]["action"] == "manual_protocol_in_portal"
            assert ready["progress"]["completed_phases"] == ["create_draft", "documents", "verify"]
            assert ready["remoteDraftId"] == "j-42"
            assert self.adapter.attached == [principal, attachment]
            assert self.create(send, {**request, "processo": cnj.digits(PROCESS)}) == job_id
            self.refuse(send, "create", "invalid_input", pedido={**request, "tipo": "outro"}, idempotency_key=KEY)
            assert self.adapter.created == 1
            for _ in range(2):
                assert self.ok(send, "delete", contracts.JuntadaFilingJob, job_id=job_id)["status"] == "deleted"
            assert self.adapter.deleted == ["j-42"] and self.adapter.pending is None

    def test_foreign_draft_stops_before_any_write(self):
        self.grant()
        self.adapter.pending = "alheio-1"
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            token, send = self.connect(client)
            job_id = self.create(send, pedido(self.upload(client, token), self.upload(client, token)))
            status = self.status(send, job_id, "needs_human")
            assert status["issue"]["code"] == "filing_needs_human"
            assert status["issue"]["owner"] == "user"
            assert status["remoteDraftId"] is None
            self.refuse(send, "resume", "filing_needs_human", job_id=job_id)
            self.refuse(send, "delete", "invalid_input", job_id=job_id)
        assert self.adapter.pending == "alheio-1"
        assert self.adapter.created == 0 and not self.adapter.attached and not self.adapter.deleted

    def test_process_outside_portfolio_is_refused_before_writing(self):
        self.grant()
        self.adapter.portfolio.clear()
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            token, send = self.connect(client)
            job_id = self.create(send, pedido(self.upload(client, token), self.upload(client, token)))
            status = self.status(send, job_id, "needs_human")
            assert status["issue"]["code"] == "filing_process_outside_portfolio"
            assert status["remoteDraftId"] is None
        assert self.adapter.created == 0 and not self.adapter.attached

    def test_delete_with_no_confirmed_absence_quarantines_the_job(self):
        self.grant()
        self.adapter.uncertain_delete = True
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            token, send = self.connect(client)
            job_id = self.create(send, pedido(self.upload(client, token), self.upload(client, token)))
            self.status(send, job_id, "ready")
            self.refuse(send, "delete", "filing_delete_uncertain", job_id=job_id)
            status = self.status(send, job_id, "needs_human")
            assert status["issue"]["code"] == "filing_delete_uncertain"
            self.refuse(send, "delete", "filing_delete_uncertain", job_id=job_id)
        assert self.adapter.deleted == ["j-42"]

    def test_invalid_catalog_and_foreign_pdf_are_refused_before_enqueuing(self):
        self.grant()
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            token, send = self.connect(client)
            own_pdf = self.upload(client, token)
            other_token = self.token(client, "user@office-b.test", resource=f"{BASE}/mcp")
            foreign_pdf = self.upload(client, other_token)
            request = pedido(own_pdf, foreign_pdf)
            self.refuse(send, "create", "not_found", pedido=request, idempotency_key=KEY)
            request["documentos"][1]["sigilo"] = False
            self.refuse(send, "create", "invalid_input", pedido=request, idempotency_key=KEY)
            self.refuse(
                send, "create", "invalid_input", pedido={**request, "tipo": "desconhecido"}, idempotency_key=KEY
            )
        assert self.adapter.opens == 0

    def test_juntada_cannot_open_legacy_snapshot_or_another_users_job(self):
        self.grant()
        other = "outra@office-a.test"
        self.store.add_user(other, "office-a", PASSWORD)
        self.grant(other)
        with TestClient(self.app_for({PORTAL: self.adapter}), base_url=BASE) as client:
            token, send = self.connect(client)
            principal, attachment = self.upload(client, token), self.upload(client, token)
            job_id = self.create(send, pedido(principal, attachment))
            _, other_send = self.connect(client, other)
            self.refuse(other_send, "get", "not_found", job_id=job_id)
            legacy = FilingDraft(
                tenant="office-a",
                user=EMAIL,
                portal=PORTAL,
                court="TRF5",
                process_number=PROCESS,
                filing_type="legado",
                attachments=(FilingAttachment(artifact_id=principal, sha256="a" * 64, pages=1),),
            )
            jobs = LocalFilingStore(self.store.path, cipher=self.vault)
            try:
                old = jobs.create_or_get_job(legacy, idempotency_key="legado")
                assert jobs.spec("office-a", old.id) == legacy
                assert isinstance(jobs.spec("office-a", job_id), JuntadaRequestSnapshot)
            finally:
                jobs.close()
            self.refuse(send, "get", "not_found", job_id=old.id)


def test_regional_coverage_matches_default_registrations():
    report = Path(__file__).resolve().parents[2] / "docs/protocolo/cobertura-regionais.md"
    rows = [line.split("|") for line in report.read_text(encoding="utf-8").splitlines() if line.startswith("| ")][2:]
    initials = catalogues()
    petitions = JuntadaDrafts(mock.Mock()).preparations
    assert len(rows) == len({row[1].strip() for row in rows}) == 26
    for _, key, initial, petition, _, _ in rows:
        assert (key.strip() in initials) == (initial.strip() == "Disponível"), key
        assert (key.strip() in petitions) == (petition.strip() == "Ciclo"), key
