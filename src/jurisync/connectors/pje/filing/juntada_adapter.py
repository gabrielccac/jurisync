"""Draft-only intermediate petition for the JSF lawyer panel."""

import hashlib
import json
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from curl_cffi import CurlMime

from jurisync import portals
from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing import juntada as ui
from jurisync.connectors.pje.filing.documents import UPLOAD_CONTROL, DocumentsStep
from jurisync.connectors.pje.filing.names import upload_name_of, upload_stem
from jurisync.connectors.pje.filing.parsing import refused
from jurisync.connectors.pje.parsers import response_html
from jurisync.core.errors import InputError
from jurisync.core.filing.juntada import JuntadaCatalog, JuntadaDocumentType, OpenPDF
from jurisync.core.filing.models import (
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    JuntadaRequestSnapshot,
    PreparationContext,
)
from jurisync.core.http import IMPERSONATE

_LOCK = threading.Lock()
STATE = "javax.faces.ViewState"
MODE = "raTipoDocPrincipal"
NUMBER = "ipNroDecoration:ipNro"
FORM = ui.FORM
OpenSession = Callable[[str], AbstractContextManager[Any]]


@dataclass(frozen=True, repr=False)
class PDF:
    name: str
    label: str
    description: str
    ref: ArtifactRef


def _check(condition: object) -> None:
    if not condition:
        raise FilingNeedsHuman("O PJe não confirmou o processo, a minuta ou os documentos esperados.")


def _only(options: list[str]) -> str:
    _check(len(options) == 1)
    return options[0]


class Upload:
    """One JSF view. Only the upload controls of the petition editor can be submitted."""

    def __init__(self, session: Any, portal: str, state: str):
        self.session = session
        self.portal = portals.pje(portal)
        self.url = self.portal.url(ui.DETAIL)
        self.state = state
        _check(state)

    def post(self, fields: dict[str, str] | list[tuple[str, str]]) -> str:
        body = response_html(jsf.post(self.session, self.url, fields, label="PJe preparar minuta"))
        self.state = jsf.latest_state(body, self.state)
        return body

    def ajax(self, fields: dict[str, str], action: dict[str, str], container: str = "_viewRoot") -> str:
        _check(
            not any(
                re.search(r"assina|protocola|exclu|remover|juntar|expediente", key, re.I) for key in (*fields, *action)
            )
        )
        return self.post({"AJAXREQUEST": container, **fields, STATE: self.state, **action, "AJAX:EVENTS_COUNT": "1"})

    def multipart(self, fields: dict[str, str], pdf: PDF, data: bytes, *, uid: str = "", cid: str = "") -> Any:
        _check(bool(uid) != bool(cid))
        if cid:
            _check(re.fullmatch(r"[\w-]+", cid))
            url = self.portal.url("seam/resource/upload") + "?cid=" + cid
        else:
            url = (
                self.url
                + f"?_richfaces_upload_uid={uid}&{UPLOAD_CONTROL}={UPLOAD_CONTROL}&_richfaces_upload_file_indicator=true&AJAXREQUEST=_viewRoot"
            )
        mp = CurlMime()
        try:
            for key, val in fields.items():
                mp.addpart(name=key, data=str(val).encode("utf-8" if cid else "iso-8859-1"))
            if cid:
                mp.addpart(name=STATE, data=self.state.encode())
            mp.addpart(
                name="file[]" if cid else UPLOAD_CONTROL + ":file",
                filename=pdf.name,
                content_type="application/pdf",
                data=data,
            )
            if not cid:
                mp.addpart(name=STATE, data=self.state.encode())
            response = self.session.post(
                url,
                multipart=mp,
                headers={"Referer": url.split("?")[0], "Origin": "https://" + self.portal.host},
                impersonate=IMPERSONATE,
                allow_redirects=False,
                timeout=60,
            )
            return jsf.check_page(response, url, "PJe PDF de juntada")
        finally:
            mp.close()

    def main(self, pdf: PDF, data: bytes, fragment: str, kind: str) -> str:
        _check(
            not any(el.get_text(strip=True) for el in BeautifulSoup(fragment, "html.parser").select(".outNomeArquivo"))
        )
        completion = _only(
            re.findall(
                r"onuploadcomplete':function\(event\)\{A4J\.AJAX\.Submit\('formularioUpload',event,\{'similarityGroupingId':'(uploadDocumentoPrincipalDecoration:j_id\d+)'",
                fragment,
            )
        )
        save = _only(
            re.findall(
                r"gravarDocumentoPdf=function\(\)\{A4J\.AJAX\.Submit\('formularioUpload',null,\{'similarityGroupingId':'(j_id\d+)'",
                fragment,
            )
        )
        _check("UPLOAD_SUCCESS" in fragment)
        uid = str(uuid.uuid4().int / 10**39)
        upload = UPLOAD_CONTROL
        fields = {FORM: FORM, ui.DESCRIPTION: pdf.description, NUMBER: "", MODE: "PDF"}

        def progress() -> None:
            self.post(
                [
                    ("AJAXREQUEST", "_viewRoot"),
                    (FORM, FORM),
                    (ui.TYPE, kind),
                    (ui.DESCRIPTION, pdf.description),
                    (NUMBER, ""),
                    (MODE, "PDF"),
                    (upload + ":file", "C:\\fakepath\\" + pdf.name),
                    (upload + ":file", ""),
                    (STATE, self.state),
                    ("formularioUpload_link_hidden_", upload),
                    (upload, upload),
                    ("_richfaces_file_upload_action", "progress"),
                    ("_richfaces_upload_uid", uid),
                    ("ajaxSingle", upload),
                    ("AJAX:EVENTS_COUNT", "1"),
                ]
            )

        progress()
        response = self.multipart(fields, pdf, data, uid=uid)
        self.state = jsf.latest_state(response_html(response), self.state)
        progress()
        fields.update({ui.TYPE: kind, "autoScroll": "", upload + ":file": ""})
        completed = self.ajax(fields, {completion: completion})
        event = BeautifulSoup(completed, "html.parser").find(id="org.ajax4jsf.oncomplete")
        _check(event and "gravarDocumentoPdf();" in event.get_text())
        saved = self.ajax(fields, {save: save})
        _check(not refused(saved))
        return _main_id(saved, pdf.name)


def _main_id(html: str, name: str) -> str:
    doc = BeautifulSoup(html, "html.parser")
    _check([x.get_text(strip=True) for x in doc.select(".outNomeArquivo")] == [name])
    buttons = doc.select("#btnDownloadPdf")
    _check(len(buttons) == 1 and len(doc.select("#btnExcluirPdf")) == 1)
    return _only(re.findall(r"/downloadProcessoDocumento\.seam\?id=(\d+)&", str(buttons[0].get("onclick", ""))))


def _pdf_view(session: Any, portal: str, html: str, name: str) -> tuple[str, str, str]:
    panel = ui._render_pdf(session, portal, html)
    return panel, jsf.view_state(panel), _main_id(panel, name)


def _attach(session: Any, portal: str, html: str, state: str, pdf: PDF, data: bytes) -> None:
    view = Upload(session, portal, state)
    form = ui._editor(html)
    cid = form.select_one("input[name=cid]")
    script = form.select_one("script#acaoAjaxAdicionarProcessoDocumento")
    if cid is None or script is None:
        raise FilingNeedsHuman("O PJe não apresentou o controle para anexar.")
    container = _only(re.findall(r"containerId':'([^']+)'", script.get_text()))
    base = jsf.form_fields(str(form), FORM)
    base[MODE] = "PDF"
    reg = "acaoAjaxAdicionarProcessoDocumento"
    files = [{"nome": pdf.name, "tamanho": len(data), "mime": "application/pdf"}]
    fragment = view.ajax(
        base,
        {"jsonProcessoDocumento": json.dumps({"array": json.dumps(files)}), reg: reg, "ajaxSingle": reg},
        container,
    )
    panel = BeautifulSoup(fragment, "html.parser")
    controls = [el for el in panel.select('select[name$=":tipoDoc"]') if DocumentsStep._row_name(el) == pdf.name]
    _check(len(controls) == 1)
    sel = controls[0]
    prefix = str(sel["name"]).removesuffix(":tipoDoc")
    _check(re.fullmatch(ui.attachment_row_pattern(portal), prefix))
    kind = _only(
        [str(o["value"]) for o in sel.select("option[value]:not([disabled])") if o.get_text(strip=True) == pdf.label]
    )
    fields = {
        **base,
        **DocumentsStep._row_fields(fragment),
        prefix + ":tipoDoc": kind,
        prefix + ":descDoc": pdf.description,
        prefix + ":numeroDoc": "",
    }

    def submit(control: Any) -> str:
        block, params = jsf.ajax_event(control)
        _check(
            params
            and all(
                (key == "ajaxSingle" or key.startswith(prefix + ":")) and val.startswith(prefix + ":")
                for key, val in params.items()
            )
        )
        return view.ajax(fields, params, block)

    row = BeautifulSoup(submit(sel), "html.parser")
    update = row.find(id=prefix + ":commandLinkAtualizarComboTipoDocumento") or panel.find(
        id=prefix + ":commandLinkAtualizarComboTipoDocumento"
    )
    commit = row.find(id=prefix + ":commandLinkGravar") or panel.find(id=prefix + ":commandLinkGravar")
    _check(update and commit)
    result = view.multipart(fields, pdf, data, cid=str(cid["value"])).json()
    _check(result.get("requisicao") and len(result.get("arquivos", [])) == 1)
    file = result["arquivos"][0]
    _check(file.get("upload") and str(file.get("tamanho", len(data))) == str(len(data)))
    submit(update)
    _check(not refused(submit(commit)))


class JsfJuntadaAdapter:
    capabilities = FilingCapabilities(
        filing_types=("peticao",), max_attachment_bytes=10_000_000, modes=("draft_only",), supports_draft_delete=True
    )

    def __init__(self, portal: str, opener: OpenSession):
        self.portal = portal
        self.opener = opener
        if portal not in ui.SUPPORTED:
            raise InputError("Portal sem perfil de juntada JSF.")
        label = "Petição" if portal.startswith("tjba-") else "Manifestação"
        self.catalog = JuntadaCatalog(
            {"peticao": label},
            {"peticao": JuntadaDocumentType(label)},
            {
                "anexo": JuntadaDocumentType(
                    "Outros documentos"
                    if portal.startswith("tjba-")
                    else ("Documento Comprobatório" if portal == "trf3-1g" else "Documentos Diversos")
                )
            },
        )

    @contextmanager
    def open(self, spec: JuntadaRequestSnapshot, open_pdf: OpenPDF) -> Iterator["JsfSession"]:
        _check(spec.portal == self.portal)
        self.catalog.validate(spec.request)
        with self.opener(self.portal) as session:
            yield JsfSession(self, spec, session, open_pdf)


class JsfSession:
    def __init__(self, adapter: JsfJuntadaAdapter, spec: JuntadaRequestSnapshot, session: Any, open_pdf: OpenPDF):
        self.adapter = adapter
        self.portal = spec.portal
        self.number = spec.request.processo
        self.session = session
        self.open_pdf = open_pdf
        self.process = ""
        self.removed: ui.PendingDraft | None = None
        self.owner = hashlib.sha256(f"{spec.tenant}:{spec.user}:{spec.draft_hash}".encode()).hexdigest()[:24]
        self.attachments: list[PDF] = []
        names = set()
        for document, ref in zip(spec.request.documentos, spec.artifacts, strict=True):
            with open_pdf(ref) as (original, _):
                name = upload_name_of(original)
            if not name or name.casefold() in names or len(name) > 200:
                raise InputError("Use nomes de PDFs distintos de até 200 caracteres.")
            names.add(name.casefold())
            description = document.descricao or upload_stem(name)
            if document.principal:
                if not description or not _latin(description):
                    raise InputError("Use uma descrição compatível com o PJe.")
                self.main = PDF(name, adapter.catalog.petition_types[document.tipo], description, ref)
            else:
                if description != upload_stem(name):
                    raise InputError("O PJe usa o nome do PDF sem extensão como descrição do anexo.")
                self.attachments.append(
                    PDF(name, adapter.catalog.attachment_types[document.tipo].label, description, ref)
                )

    def _bytes(self, pdf: PDF) -> bytes:
        with self.open_pdf(pdf.ref) as (_, handle):
            data = handle.read(pdf.ref.size_bytes + 1)
        _check(len(data) == pdf.ref.size_bytes and hashlib.sha256(data).hexdigest() == pdf.ref.sha256)
        return data

    def in_portfolio(self) -> bool:
        link = ui.find_petition(self.session, self.portal, self.number)
        if not link:
            return False
        self.process = parse_qs(urlsplit(link).query)[ui.petition_id_parameter(self.portal)][0]
        return True

    def _ref(self, doc: str) -> str:
        return f"jsf-j-{self.owner}-{self.process}-{doc}"

    def _read(self) -> str:
        _check(self.process)
        return ui.open_editor(self.session, self.portal, self.number, process_id=self.process)

    def inspect_pending(self, remote_id: str | None) -> str | None:
        if self.removed is not None and remote_id == self._ref(self.removed.document_id):
            with self.adapter.opener(self.portal) as fresh:
                ui.confirm_deletion(fresh, self.portal, self.number, self.removed)
            return None
        pending = ui.pending_draft(self._read())
        if pending is None:
            return None
        ref = self._ref(pending.document_id)
        _check(pending.process_id == self.process and (remote_id is None or remote_id == ref))
        return ref

    def create_pending(self) -> str:
        data = self._bytes(self.main)
        with _LOCK:
            grid = ui._open_tab(self.session, self.portal, self.number, self.process, ui.DOCUMENTS)
            rows = ui._document_rows(grid)
            _check(not any("não juntado" in x.get_text(" ", strip=True).lower() for x in rows.values()))
            html = self._read()
            kind = _only([key for key, label in ui.principal_types(html).items() if label == self.main.label])
            fragment = ui.pdf_controls(self.session, self.portal, html, kind, self.main.label)
            view = Upload(self.session, self.portal, jsf.latest_state(fragment, ""))
            doc = view.main(self.main, data, fragment, kind)
            _check(doc not in rows)
            return self._ref(doc)

    def _checked(self, remote_id: str) -> tuple[ui.PendingDraft, str, str]:
        html = self._read()
        pending = ui.pending_draft(html)
        if pending is None:
            raise FilingNeedsHuman("O PJe não mostrou a minuta vinculada.")
        _check(
            pending.process_id == self.process
            and self._ref(pending.document_id) == remote_id
            and pending.description == self.main.description
            and ui.principal_types(html)[pending.kind] == self.main.label
        )
        ui._check_edits(ui._editor(html))
        _check(len(pending.attachments) <= len(self.attachments))
        for position, item in enumerate(pending.attachments):
            pdf = self.attachments[position]
            _check((item.name, item.label, item.description) == (pdf.name, pdf.label, pdf.description))
        panel, state, doc = _pdf_view(self.session, self.portal, html, self.main.name)
        _check(doc == pending.document_id)
        return pending, panel, state

    def prepare_documents(self, remote_id: str, context: PreparationContext) -> None:
        pending, html, state = self._checked(remote_id)
        while True:
            count = len(pending.attachments)
            context.update_items("documents", done=count + 1, total=len(self.attachments) + 1)
            if count == len(self.attachments):
                return
            pdf = self.attachments[count]
            context.heartbeat()
            _attach(self.session, self.portal, html, state, pdf, self._bytes(pdf))
            context.emit_event("documents", "document_attached", item_ref=f"doc-{count + 2:02d}")
            pending, html, state = self._checked(remote_id)
            _check(len(pending.attachments) == count + 1)

    def verify(self, remote_id: str, context: PreparationContext) -> None:
        _check(len(self._checked(remote_id)[0].attachments) == len(self.attachments))
        context.emit_event("verify", "hash_unverifiable")

    def delete_pending(self, remote_id: str) -> None:
        pending, _, _ = self._checked(remote_id)
        ui.delete_pending(lambda: self.adapter.opener(self.portal), self.portal, self.number, pending)
        self.removed = pending


def _latin(text: str) -> bool:
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True
