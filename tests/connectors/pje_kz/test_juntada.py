import base64
import json
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from jurisync.connectors.pje.kz import API, TOKEN
from jurisync.connectors.pje.kz_filing.juntada import KzJuntadaAdapter, KzJuntadaApi
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.errors import InputError, PortalError, PortalUnavailable
from jurisync.core.filing.juntada import FilingDeleteUncertain, FilingOutsidePortfolio, JuntadaPreparation
from jurisync.core.filing.models import FilingEvent, FilingNeedsHuman, JuntadaRequestSnapshot
from tests.connectors.pje.filing_support import TENANT, pdf, stored
from tests.connectors.pje.kz_filing_fake import LAWYER_ID, Response, _token

PORTAL = "trt10-1g"
CNJ = "0000001-00.2026.5.10.0001"
PROCESS = 100
DOCUMENT = 200
MINUTE = f"/processos/id/{PROCESS}/documentos/minuta/A/metadados"
PARAMETERS = f"/processos/id/{PROCESS}/documentos/minuta/A/parametros"
ATTACH = f"/processos/id/{PROCESS}/documentos/"
REMOVE = f"/processos/id/{PROCESS}/documentos/id/{DOCUMENT}"
FIXTURE = Path(__file__).parent / "fixtures" / "intermediaria" / f"{PORTAL}.json"


class Portal:
    cookies = {}

    def __init__(self):
        self.parameters = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.main = None
        self.requests = []
        self.in_portfolio = True
        self.portfolio_row = {"id": PROCESS, "numeroProcesso": CNJ}
        self.process_details = {"numero": CNJ, "labelFaseProcessual": "Conhecimento"}
        self.tramitando = True
        self.interrupt_upload = False
        self.delete_persists = True
        self.uncertain_read = False
        self.user = LAWYER_ID

    def _request(self, method, url, *, params, data, **kwargs):
        path = urlsplit(url).path.removeprefix(API)
        self.requests.append((method, path))
        body = json.loads(data) if data else None
        match method, path:
            case "GET", p if p == TOKEN:
                return Response(200, {"access_token": _token(self.user)})
            case "GET", p if p == f"/paineladvogado/{self.user}/totalizadores":
                return Response(
                    200,
                    [
                        {
                            "idAgrupamentoProcessoTarefa": 1,
                            "nomeAgrupamentoTarefa": "Acervo Geral",
                            "quantidadeProcessos": 1,
                        }
                    ],
                )
            case "GET", p if p == f"/paineladvogado/{self.user}/processos":
                assert params["tipoPainelAdvogado"] == 1
                if not self.in_portfolio:
                    return Response(200, {"qtdPaginas": 0, "totalRegistros": 0})
                return Response(200, {"qtdPaginas": 1, "resultado": [self.portfolio_row]})
            case "GET", p if p == f"/processos/id/{PROCESS}":
                return Response(200, self.process_details)
            case "GET", p if p == f"/processos/id/{PROCESS}/tramitacao":
                return Response(200, {"tramitandoNestaInstancia": self.tramitando})
            case "GET", p if p == PARAMETERS:
                return Response(200, self.parameters)
            case "GET", p if p == MINUTE:
                if self.uncertain_read:
                    return Response(200, [])
                if self.main is None:
                    return Response(204)
                metadata = deepcopy(self.main)
                if metadata.get("anexos") == []:
                    del metadata["anexos"]
                return Response(200, metadata)
            case "POST", p if p == MINUTE:
                assert self.main is None
                assert body["responder"] is False
                assert body["estruturaDocumento"]["id"] == 74
                self.main = self._save_pdf(body, DOCUMENT)
                return Response(200, deepcopy(self.main))
            case "POST", p if p == ATTACH:
                assert self.main is not None and body["idDocumentoPrincipal"] == self.main["id"]
                row = self._save_pdf(body, DOCUMENT + body["numeroOrdem"])
                self.main["anexos"].append(row)
                if self.interrupt_upload:
                    self.interrupt_upload = False
                    return Response(503)
                return Response(200, deepcopy(row))
            case "DELETE", p if p == REMOVE:
                assert self.main is not None and self.main["assinado"] is False
                if self.delete_persists:
                    self.main = None
                return Response(204)
        pytest.fail(f"Rota inesperada no portal fictício: {method} {path}")

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._request("DELETE", url, **kwargs)

    @staticmethod
    def _save_pdf(body, doc_id):
        assert base64.b64decode(body["conteudoBase64"]).startswith(b"%PDF")
        assert body["persistirPDF"] and body["mimeType"] == "application/pdf"
        return {
            **{key: value for key, value in body.items() if key != "conteudoBase64"},
            "id": doc_id,
            "idProcesso": PROCESS,
            "idTipoDocumento": body["idTipo"],
            "assinado": False,
            "ativo": True,
        }

    @property
    def writes(self):
        return [(method, path) for method, path in self.requests if method != "GET"]


class Checkpoint:
    def __init__(self):
        self.remote_draft_id = None
        self.phases = {}
        self.events = []
        self.refs = []

    def reserve_remote_creation(self):
        assert self.remote_draft_id is None

    def bind_remote_draft(self, remote_draft_id):
        self.remote_draft_id = remote_draft_id

    def completed(self, phase):
        return self.phases.get(phase)

    def record_phase_done(self, phase, fingerprint):
        self.phases[phase] = fingerprint

    def emit_event(self, phase, code, **kwargs):
        # The hosted store validates every event; an invalid reference fails the job after the upload.
        FilingEvent(seq=len(self.events) + 1, at="2026-01-01T00:00:00Z", phase=phase, code=code, **kwargs)
        self.events.append((phase, code))
        self.refs.append(kwargs.get("item_ref"))

    def update_items(self, *args, **kwargs):
        pass

    def heartbeat(self):
        pass


@pytest.fixture
def scenario(tmp_path):
    portal = Portal()
    adapter = KzJuntadaAdapter(PORTAL, lambda _: nullcontext(portal))
    files = ArtifactStore(tmp_path)
    request = {"portal": PORTAL, "processo": CNJ, "tipo": "38", "documentos": []}
    refs = []
    for order, kind in enumerate(("115", "38", "1196")):
        label = f"Documento fictício {order}"
        ref = stored(files, f"{label}.pdf", pdf(label))
        request["documentos"].append({"arquivo": ref.artifact_id, "tipo": kind, "principal": kind == "38"})
        refs.append(ref)
    spec = JuntadaRequestSnapshot(
        tenant=TENANT, user="advogada-ficticia", court="TRT10", request=request, artifacts=tuple(refs)
    )
    return portal, adapter, JuntadaPreparation(adapter, files, lambda _: None), spec


def test_prepare_resume_and_delete(scenario):
    portal, _, preparation, spec = scenario
    checkpoint = Checkpoint()
    portal.interrupt_upload = True
    with pytest.raises(PortalUnavailable):
        preparation.prepare(spec, checkpoint)
    assert checkpoint.remote_draft_id == f"kz-a:{LAWYER_ID}:{PROCESS}:{DOCUMENT}"
    assert portal.writes == [("POST", MINUTE), ("POST", ATTACH)]

    preparation.prepare(spec, checkpoint)
    assert portal.writes == [("POST", MINUTE), ("POST", ATTACH), ("POST", ATTACH)]
    assert portal.main["idTipoDocumento"] == 38
    assert [(row["numeroOrdem"], row["idTipoDocumento"], row["sigiloso"]) for row in portal.main["anexos"]] == [
        (1, 115, False),
        (2, 1196, False),
    ]
    assert ("verify", "hash_unverifiable") in checkpoint.events

    preparation.delete_remote_draft(spec, checkpoint.remote_draft_id)
    assert portal.writes[-1] == ("DELETE", REMOVE)
    assert portal.main is None


def test_each_attachment_is_reported_by_its_opaque_position(scenario):
    _, _, preparation, spec = scenario
    checkpoint = Checkpoint()
    preparation.prepare(spec, checkpoint)
    assert [ref for ref in checkpoint.refs if ref] == ["doc-02", "doc-03"]


def test_foreign_draft_is_preserved(scenario):
    portal, _, preparation, spec = scenario
    portal.main = {"id": DOCUMENT, "idProcesso": PROCESS, "assinado": False}
    with pytest.raises(FilingNeedsHuman, match="Já existe"):
        preparation.prepare(spec, Checkpoint())
    assert not portal.writes


def test_outside_portfolio_never_reads_or_writes_draft(scenario):
    portal, _, preparation, spec = scenario
    portal.in_portfolio = False
    with pytest.raises(FilingOutsidePortfolio):
        preparation.prepare(spec, Checkpoint())
    assert all("/documentos" not in path for _, path in portal.requests)


def test_acervo_date_does_not_override_current_active_phase(scenario):
    portal, adapter, _, spec = scenario
    portal.portfolio_row["dataArquivamento"] = "2026-01-02T03:04:05"
    with adapter.open(spec, lambda _: nullcontext()) as session:
        assert session.in_portfolio()
        assert session.process == PROCESS
    assert not portal.writes


@pytest.mark.parametrize(
    ("phase", "same_instance"), [("Arquivado", True), ("Finalizado", True), (None, True), ("Conhecimento", False)]
)
def test_refuses_process_without_active_phase_here(scenario, phase, same_instance):
    portal, _, preparation, spec = scenario
    portal.process_details["labelFaseProcessual"] = phase
    portal.tramitando = same_instance
    with pytest.raises(FilingOutsidePortfolio):
        preparation.prepare(spec, Checkpoint())
    assert all("/documentos" not in path for _, path in portal.requests)


@pytest.mark.parametrize("change", ["order", "type", "process", "user", "signature", "secrecy"])
def test_resume_refuses_changed_draft(scenario, change):
    portal, _, preparation, spec = scenario
    checkpoint = Checkpoint()
    portal.interrupt_upload = True
    with pytest.raises(PortalUnavailable):
        preparation.prepare(spec, checkpoint)
    if change == "user":
        portal.user += 1
    elif change == "process":
        portal.main["idProcesso"] += 1
    elif change == "signature":
        portal.main["assinado"] = True
    else:
        changes = {"order": ("numeroOrdem", 2), "type": ("idTipoDocumento", 42), "secrecy": ("sigiloso", True)}
        field, value = changes[change]
        portal.main["anexos"][0][field] = value
    with pytest.raises(FilingNeedsHuman):
        preparation.prepare(spec, checkpoint)
    assert portal.writes == [("POST", MINUTE), ("POST", ATTACH)]


def test_edit_between_uploads_stops_before_next_attachment(scenario):
    portal, _, preparation, spec = scenario

    class EditingCheckpoint(Checkpoint):
        def emit_event(self, phase, code, **kwargs):
            super().emit_event(phase, code, **kwargs)
            if code == "document_attached":
                portal.main["anexos"][0]["sigiloso"] = True

    with pytest.raises(FilingNeedsHuman):
        preparation.prepare(spec, EditingCheckpoint())
    assert portal.writes == [("POST", MINUTE), ("POST", ATTACH)]


def test_delete_preserves_edited_attachment(scenario):
    portal, _, preparation, spec = scenario
    checkpoint = Checkpoint()
    preparation.prepare(spec, checkpoint)
    portal.main["anexos"][0]["numeroOrdem"] = 99
    with pytest.raises(FilingDeleteUncertain):
        preparation.delete_remote_draft(spec, checkpoint.remote_draft_id)
    assert not any(method == "DELETE" for method, _ in portal.writes)


def test_delete_requires_confirmation(scenario):
    portal, _, preparation, spec = scenario
    checkpoint = Checkpoint()
    preparation.prepare(spec, checkpoint)
    portal.delete_persists = False
    with pytest.raises(FilingDeleteUncertain):
        preparation.delete_remote_draft(spec, checkpoint.remote_draft_id)
    assert portal.main["id"] == DOCUMENT


def test_ambiguous_read_does_not_allow_creation(scenario):
    portal, _, preparation, spec = scenario
    portal.uncertain_read = True
    with pytest.raises(PortalError, match="metadados"):
        preparation.prepare(spec, Checkpoint())
    assert not portal.writes


def test_catalog_uses_type_ids_and_refuses_drift_and_unverified_secrecy(scenario):
    portal, adapter, preparation, spec = scenario
    assert adapter.catalog.principal_types["38"].label == "Manifestação"
    assert adapter.catalog.attachment_types["115"].label == "Documento Diverso"
    request = spec.request.model_dump()
    request["documentos"][0]["sigilo"] = True
    with pytest.raises(InputError, match="sigilo"):
        adapter.catalog.validate(type(spec.request).model_validate(request))
    row = next(row for row in portal.parameters["tiposDocumentoProcessoRecurso"] if row["tipo"]["id"] == 38)
    row["tipo"]["nomeTipoProcessoDocumento"] = "Outro título fictício"
    with pytest.raises(FilingNeedsHuman, match="catálogo"):
        preparation.prepare(spec, Checkpoint())
    assert not portal.writes


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", MINUTE),
        ("POST", PARAMETERS),
        ("GET", ATTACH),
        ("DELETE", MINUTE),
        ("POST", f"/processos/id/{PROCESS}/documentos/id/{DOCUMENT}/assinatura"),
        ("GET", f"/processos/id/{PROCESS}/documentos/id/{DOCUMENT}/assinatura"),
        ("PUT", f"/processos/{PROCESS}/protocolo"),
        ("POST", f"/processos/id/{PROCESS}/documentos/juntar"),
        ("POST", f"/processos/id/{PROCESS}/documentos/minuta/U/metadados"),
        ("POST", ATTACH + "../assinatura"),
        ("POST", MINUTE + "?assinar=true"),
        ("PATCH", f"/pessoas/{LAWYER_ID}"),
    ],
)
def test_juntada_client_allowlist(method, path):
    portal = Portal()
    with pytest.raises(ValueError, match="fora do preparo"):
        KzJuntadaApi(portal, PORTAL).call(method, path, label="rota fictícia")
    assert not portal.requests
