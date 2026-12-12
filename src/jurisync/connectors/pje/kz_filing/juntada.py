"""Preparo de juntada em PDF pelo editor Peticionar do PJe-JT."""

import base64
import json
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.kz import API, PAGE_SIZE, TOKEN, parse_buckets
from jurisync.connectors.pje.kz_filing.adapter import MAX_DOCUMENT_BYTES
from jurisync.connectors.pje.kz_filing.api import WRITE_TIMEOUT, KzFilingApi
from jurisync.connectors.pje.kz_search import parse_details
from jurisync.core import cnj
from jurisync.core.errors import InputError, JurisyncError, PortalError
from jurisync.core.filing.juntada import (
    FilingDeleteUncertain,
    FilingOutsidePortfolio,
    JuntadaCatalog,
    JuntadaDocumentType,
    OpenPDF,
)
from jurisync.core.filing.models import (
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    JuntadaDocument,
    JuntadaRequest,
    JuntadaRequestSnapshot,
    PreparationContext,
)

OBSERVED = Path(__file__).with_name("observed") / "juntada"
VALIDATED_PORTALS = ("trt10-1g", "trt20-1g")
CAPABILITIES = FilingCapabilities(
    filing_types=("juntada",),
    modes=("draft_only",),
    max_attachment_bytes=MAX_DOCUMENT_BYTES,
    supports_draft_delete=True,
)
MINUTA = "/processos/id/{process}/documentos/minuta/A"
NUMBER = r"[1-9][0-9]*"
ACTIVE_PHASES = {"conhecimento", "liquidação", "execução"}
READ_ROUTES = re.compile(
    rf"{API}/(?:paineladvogado/{NUMBER}/(?:totalizadores|processos)|"
    rf"processos/id/{NUMBER}(?:/tramitacao|/documentos/minuta/A/(?:parametros|metadados))?)"
)
_CREATE_LOCK = Lock()
WRITE_ROUTES = {
    "POST": re.compile(rf"{API}/processos/id/{NUMBER}/documentos/(?:minuta/A/metadados)?"),
    "DELETE": re.compile(rf"{API}/processos/id/{NUMBER}/documentos/id/{NUMBER}"),
}


def _id(value: object) -> bool:
    return type(value) is int and value > 0


class KzJuntadaCatalog(JuntadaCatalog):
    def validate(self, request: JuntadaRequest) -> None:
        super().validate(request)
        if next(doc.tipo for doc in request.documentos if doc.principal) != request.tipo:
            raise InputError("Na juntada do PJe, use o mesmo tipo para a petição e o documento principal.")


def _catalog(parameters: dict[str, Any]) -> JuntadaCatalog:
    principal: dict[str, JuntadaDocumentType] = {}
    attachments: dict[str, JuntadaDocumentType] = {}
    rows = parameters.get("tiposDocumentoProcessoRecurso")
    if not isinstance(rows, list):
        raise PortalError("O PJe não devolveu os tipos de documento da juntada.")
    for row in rows:
        kind = row.get("tipo") if isinstance(row, dict) else None
        if not isinstance(kind, dict):
            raise PortalError("O PJe devolveu um tipo de documento incompleto.")
        if kind.get("ativo") is not True:
            continue
        label = kind.get("nomeTipoProcessoDocumento")
        if not isinstance(label, str) or not label.strip() or not _id(kind.get("id")):
            raise PortalError("O PJe devolveu um tipo de documento sem código ou rótulo.")
        code = str(kind["id"])
        if row.get("documentoPrincipalPdf") is True:
            principal[code] = JuntadaDocumentType(label)
        if row.get("documentoAnexo") is True:
            attachments[code] = JuntadaDocumentType(label)
    return KzJuntadaCatalog({code: option.label for code, option in principal.items()}, principal, attachments)


@cache
def observed_catalog(portal: str) -> JuntadaCatalog:
    return _catalog(json.loads((OBSERVED / f"{portal}.json").read_text(encoding="utf-8")))


class KzJuntadaApi(KzFilingApi):
    """Reaproveita o transporte KZ com uma lista fechada de métodos e rotas."""

    def _send(self, method: str, url: str, params: dict | None, data: str | None, timeout: float) -> Any:
        path = url.removeprefix(self.origin)
        route = READ_ROUTES if method == "GET" else WRITE_ROUTES.get(method)
        if (
            not url.startswith(self.origin + "/")
            or not (route and route.fullmatch(path) or method == "GET" and path == TOKEN)
            or (method != "GET" and params is not None)
            or (method != "POST" and data is not None)
        ):
            raise ValueError("Método ou rota fora do preparo de juntada.")
        return super()._send(method, url, params, data, timeout)

    def _log_url(self, url: str) -> str:
        return re.sub(r"/[0-9]+(?=/|$)", "/<ID>", url)

    def _error_message(self, path: str, response: Any) -> str:
        return ""

    def portfolio(self) -> Iterator[dict]:
        panel = f"/paineladvogado/{self.user}"
        totals = self.json(
            f"{panel}/totalizadores", label="PJe totalizadores do acervo", params={"tipoPainelAdvogado": 0}
        )
        if not isinstance(totals, list) or not all(isinstance(row, dict) for row in totals):
            raise PortalError("O PJe não devolveu os totalizadores do Acervo Geral.")
        bucket = next((item for item in parse_buckets(totals) if item["label"].casefold() == "acervo geral"), None)
        if bucket is None:
            raise PortalError("O PJe não devolveu o Acervo Geral do advogado.")
        page, pages = 1, 1
        while bucket["count"] and page <= pages:
            data = self.json(
                f"{panel}/processos",
                label="PJe Acervo Geral",
                params={
                    "idPainelAdvogadoEnum": bucket["index"],
                    "tipoPainelAdvogado": bucket["index"],
                    "pagina": page,
                    "tamanhoPagina": PAGE_SIZE,
                },
            )
            if not isinstance(data, dict) or type(data.get("qtdPaginas")) is not int:
                raise PortalError("O PJe não confirmou a página do Acervo Geral.")
            pages = data["qtdPaginas"]
            rows = data.get("resultado", [])
            if (
                not isinstance(rows, list)
                or (page <= pages and not rows)
                or not all(isinstance(row, dict) for row in rows)
            ):
                raise PortalError("O PJe não confirmou os processos do Acervo Geral.")
            yield from rows
            page += 1

    def process_is_active(self, process: int, number: str) -> bool:
        # O Acervo Geral pode trazer dataArquivamento inclusive para processos em Conhecimento.
        details = self.json(f"/processos/id/{process}", label="PJe detalhe do processo")
        if not isinstance(details, dict) or details.get("numero") != number:
            return False
        phase = parse_details(details)["phase"]
        if not isinstance(phase, str) or phase.strip().casefold() not in ACTIVE_PHASES:
            return False
        routing = self.json(f"/processos/id/{process}/tramitacao", label="PJe tramitação do processo")
        return isinstance(routing, dict) and routing.get("tramitandoNestaInstancia") is True

    def minute(self, process: int) -> dict | None:
        response = self.call("GET", MINUTA.format(process=process) + "/metadados", label="PJe minuta de juntada")
        if response.status_code == 204:
            return None
        return self._metadata(response)

    @staticmethod
    def _metadata(response: Any) -> dict:
        try:
            row = response.json()
        except ValueError:
            row = None
        if not isinstance(row, dict) or not _id(row.get("id")):
            raise PortalError("O PJe não devolveu o identificador dos metadados da minuta.")
        return row

    def create_minute(self, process: int, body: dict) -> dict:
        response = self.call(
            "POST",
            MINUTA.format(process=process) + "/metadados",
            label="PJe salvar minuta de juntada",
            body=body,
            timeout=WRITE_TIMEOUT,
        )
        return self._metadata(response)


class KzJuntadaAdapter:
    capabilities = CAPABILITIES

    def __init__(self, portal: str, opened: Callable[[str], AbstractContextManager[Any]]) -> None:
        self.portal = portal
        self.opened = opened

    @property
    def catalog(self) -> JuntadaCatalog:
        return observed_catalog(self.portal)

    @contextmanager
    def open(self, spec: JuntadaRequestSnapshot, open_pdf: OpenPDF) -> Iterator["KzJuntadaSession"]:
        config = portals.get(self.portal)
        parts = cnj.parse(spec.request.processo)
        if (
            spec.portal != self.portal
            or spec.court != config.tribunal
            or (not parts or parts[3] != config.justice or not config.owns_number(parts))
        ):
            raise InputError("A juntada pertence a outra instalação.")
        with self.opened(self.portal) as session:
            yield KzJuntadaSession(KzJuntadaApi(session, self.portal), spec, open_pdf)


class KzJuntadaSession:
    def __init__(self, api: KzJuntadaApi, spec: JuntadaRequestSnapshot, open_pdf: OpenPDF) -> None:
        self.api = api
        self.spec = spec
        self.open_pdf = open_pdf
        self._process: int | None = None
        documents = list(zip(spec.request.documentos, spec.artifacts, strict=True))
        self.principal = next(item for item in documents if item[0].principal)
        self.attachments = [item for item in documents if not item[0].principal]

    def in_portfolio(self) -> bool:
        if self._process is not None:
            return True
        wanted = self.spec.request.processo
        for row in self.api.portfolio():
            if (
                cnj.mask(str(row.get("numeroProcesso", ""))) == wanted
                and _id(row.get("id"))
                and self.api.process_is_active(row["id"], wanted)
            ):
                self._process = row["id"]
                return True
        return False

    @property
    def process(self) -> int:
        if self._process is None:
            raise FilingOutsidePortfolio("Confirme o processo no acervo do advogado.")
        return self._process

    def _ref(self, document_id: int) -> str:
        return f"{self._prefix}{document_id}"

    @property
    def _prefix(self) -> str:
        return f"kz-a:{self.api.user}:{self.process}:"

    def _require_remote_id(self, remote_id: str) -> None:
        if not re.fullmatch(re.escape(self._prefix) + NUMBER, remote_id):
            raise FilingNeedsHuman("A referência da minuta pertence a outro processo ou usuário.")

    def _owned(self, remote_id: str | None) -> dict | None:
        if remote_id is not None:
            self._require_remote_id(remote_id)
        main = self.api.minute(self.process)
        if main is not None and (
            main.get("idProcesso") != self.process
            or main.get("assinado") is not False
            or main.get("ativo") is False
            or remote_id is not None
            and self._ref(main["id"]) != remote_id
        ):
            raise FilingNeedsHuman("O PJe apresentou uma minuta diferente da pendência esperada.")
        return main

    def inspect_pending(self, remote_id: str | None) -> str | None:
        main = self._owned(remote_id)
        return self._ref(main["id"]) if main is not None else None

    def _parameters(self) -> tuple[dict, JuntadaCatalog]:
        data = self.api.json(MINUTA.format(process=self.process) + "/parametros", label="PJe opções de juntada")
        if not isinstance(data, dict):
            raise PortalError("O PJe não devolveu as opções de juntada.")
        catalog = _catalog(data)
        catalog.validate(self.spec.request)
        expected = observed_catalog(self.spec.portal)
        for doc in self.spec.request.documentos:
            live = catalog.principal_types if doc.principal else catalog.attachment_types
            saved = expected.principal_types if doc.principal else expected.attachment_types
            if live[doc.tipo] != saved.get(doc.tipo):
                raise FilingNeedsHuman("O tipo de documento mudou no catálogo da instalação.")
        return data, catalog

    def _pdf(self, doc: JuntadaDocument, ref: ArtifactRef, option: JuntadaDocumentType) -> dict:
        with self.open_pdf(ref) as (name, stream):
            content = stream.read(ref.size_bytes + 1)
        if len(content) != ref.size_bytes:
            raise InputError("O tamanho do PDF diverge do snapshot da juntada.")
        return {
            "idTipo": int(doc.tipo),
            "tipo": option.label,
            "titulo": doc.descricao or Path(name).stem,
            "sigiloso": doc.sigilo is True,
            "tipoArquivo": "PDF",
            "persistirPDF": True,
            "nomeArquivo": name,
            "mimeType": "application/pdf",
            "tamanho": len(content),
            "conteudoBase64": base64.b64encode(content).decode("ascii"),
        }

    def create_pending(self) -> str:
        data, catalog = self._parameters()
        structures = [row for row in data.get("estruturasDocumento", []) if row.get("padraoFuncionalidade") is True]
        if len(structures) != 1 or not _id(structures[0].get("id")):
            raise PortalError("O PJe não confirmou a estrutura padrão de juntada.")
        doc, ref = self.principal
        body = self._pdf(doc, ref, catalog.principal_types[doc.tipo])
        # O POST sem ID cria uma minuta. Serializamos a sondagem e a criação entre os jobs do executor.
        with _CREATE_LOCK:
            if self.inspect_pending(None) is not None:
                raise FilingNeedsHuman("Já existe uma minuta no processo. Peça ao advogado para conferi-la.")
            main = self.api.create_minute(
                self.process, {**body, "estruturaDocumento": structures[0], "anexos": [], "responder": False}
            )
        if main.get("idProcesso") != self.process:
            raise FilingNeedsHuman("O PJe não confirmou o processo da minuta gravada.")
        return self._ref(main["id"])

    def _matches(self, row: dict, doc: JuntadaDocument, ref: ArtifactRef) -> bool:
        with self.open_pdf(ref) as (name, _):
            title = doc.descricao or Path(name).stem
        return (
            _id(row.get("id"))
            and row.get("idProcesso") == self.process
            and row.get("assinado") is False
            and row.get("ativo") is not False
            and row.get("tipoArquivo") == "PDF"
            and (row.get("idTipoDocumento") or row.get("idTipo")) == int(doc.tipo)
            and row.get("titulo") == title
            and row.get("tamanho") == ref.size_bytes
            and row.get("sigiloso") is (doc.sigilo is True)
        )

    def _checked(self, remote_id: str) -> tuple[dict, int]:
        main = self._owned(remote_id)
        if main is None or not self._matches(main, *self.principal):
            raise FilingNeedsHuman("A minuta principal diverge do pedido de juntada.")
        # O PJe omite a chave quando a minuta ainda só tem o documento principal.
        attachments = main.get("anexos", [])
        if not isinstance(attachments, list) or len(attachments) > len(self.attachments):
            raise FilingNeedsHuman("O PJe não confirmou a lista de anexos da minuta.")
        seen = {main["id"]}
        for order, row in enumerate(attachments, 1):
            if (
                not isinstance(row, dict)
                or not self._matches(row, *self.attachments[order - 1])
                or row["id"] in seen
                or row.get("idDocumentoPrincipal") != main["id"]
                or row.get("numeroOrdem") != order
            ):
                raise FilingNeedsHuman("Os anexos da minuta divergem do pedido de juntada.")
            seen.add(row["id"])
        return main, len(attachments)

    def prepare_documents(self, remote_id: str, context: PreparationContext) -> None:
        _, catalog = self._parameters()
        main, attached = self._checked(remote_id)
        total = len(self.attachments)
        context.update_items("documents", done=attached + 1, total=total + 1)
        for order, (doc, ref) in enumerate(self.attachments[attached:], attached + 1):
            context.heartbeat()
            body = self._pdf(doc, ref, catalog.attachment_types[doc.tipo])
            current = self._owned(remote_id)
            if current is None or not isinstance(rows := current.get("anexos", []), list) or len(rows) != order - 1:
                raise FilingNeedsHuman("A minuta mudou durante a inclusão dos anexos.")
            self.api.save_attachment(
                str(self.process),
                {**body, "idProcesso": self.process, "idDocumentoPrincipal": main["id"], "numeroOrdem": order},
            )
            context.emit_event("documents", "document_attached", item_ref=ref.artifact_id)
            context.update_items("documents", done=order + 1, total=total + 1)
            context.update_items("attachments", done=order, total=total)

    def verify(self, remote_id: str, context: PreparationContext) -> None:
        _, count = self._checked(remote_id)
        if count != len(self.attachments):
            raise FilingNeedsHuman("A minuta ainda não contém todos os anexos.")
        context.emit_event("verify", "hash_unverifiable")

    def delete_pending(self, remote_id: str) -> None:
        main = self._owned(remote_id)
        if main is None:
            raise FilingNeedsHuman("O PJe não confirmou a minuta pendente para exclusão.")
        try:
            self.api.remove_main_document(str(self.process), main["id"])
            if self.inspect_pending(remote_id) is None:
                return
        except JurisyncError:
            pass
        raise FilingDeleteUncertain("O PJe não confirmou a exclusão da minuta.")
