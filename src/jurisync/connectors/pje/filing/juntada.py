"""Acervo-only access and verified removal of pending PJe documents."""

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag

from jurisync import portals
from jurisync.connectors.pje import acervo, jsf
from jurisync.connectors.pje.parsers import response_html
from jurisync.core.filing.juntada import FilingDeleteUncertain
from jurisync.core.filing.models import FilingNeedsHuman

DETAIL = "Processo/ConsultaProcesso/Detalhe/listProcessoCompletoAdvogado.seam"
TAB = "navbar:linkAbaIncluirPeticoes"
DOCUMENTS = "navbar:linkAbaDocumentos"
TYPE = "cbTDDecoration:cbTD"
DESCRIPTION = "ipDescDecoration:ipDesc"
FORM = "formularioUpload"
SUPPORTED = frozenset({"tjba-1g", "trf1-1g", "tjba-2g", "trf1-2g", "trf3-1g", "trf5-1g"})


def _editor(html: str) -> Tag:
    forms = BeautifulSoup(html, "html.parser").select(f"form#{FORM}")
    if len(forms) != 1:
        raise FilingNeedsHuman("O PJe não retornou o formulário completo de juntada.")
    return forms[0]


def editor_empty(html: str) -> bool:
    """A format-change fragment can be empty even while the full tab still holds a draft."""
    form = _editor(html)
    if len(form.select(f'select[name="{TYPE}"]')) != 1 or len(form.select(f'input[name="{DESCRIPTION}"]')) != 1:
        raise FilingNeedsHuman("O PJe não confirmou os campos da minuta.")
    fields = jsf.form_fields(str(form), FORM)
    if fields.get(TYPE) not in ("", jsf.NO_SELECTION) or fields.get(DESCRIPTION) or fields.get("ipNroDecoration:ipNro"):
        return False
    if form.select_one(
        '[data-dz-name], [id$=":preview"], select[name$=":tipoDoc"], #btnDownloadPdf, #btnExcluirPdf, '
        '#btn-assinador, #divAssinatura, [id$=":commandLinkRemoverArquivo"]'
    ):
        return False
    if any(el.get_text(strip=True) for el in form.select("textarea, .outNomeArquivo")):
        return False
    if any(el.get("value") not in ("", "0") for el in form.select("#quantidadeProcessoDocumento")):
        return False
    return not any(
        re.search(r"\bidProcessoDoc=\d+|\bgetUrlAssinaturas\s*\(", script.get_text())
        for script in form.select("script")
    )


@dataclass(frozen=True, repr=False)
class PendingAttachment:
    name: str
    description: str
    kind: str
    label: str
    order: int


@dataclass(frozen=True, repr=False)
class PendingDraft:
    process_id: str
    document_id: str
    kind: str
    description: str
    attachments: tuple[PendingAttachment, ...]


def _attachments(form: Tag) -> tuple[PendingAttachment, ...]:
    rows = form.select('[id$=":preview"]')
    if not len(rows) == len(form.select("[data-dz-name]")) == len(form.select('select[name$=":tipoDoc"]')):
        raise FilingNeedsHuman("A lista de anexos do PJe está incompleta.")
    result = []
    for position, row in enumerate(rows, start=1):
        prefix = str(row["id"]).removesuffix(":preview")
        names = row.select("[data-dz-name]")
        types = row.find_all("select", attrs={"name": prefix + ":tipoDoc"})
        descriptions = row.find_all("input", attrs={"name": prefix + ":descDoc"})
        orders = row.find_all("input", attrs={"name": prefix + ":ordem"})
        if not len(names) == len(types) == len(descriptions) == len(orders) == 1:
            raise FilingNeedsHuman("O PJe não confirmou os campos do anexo.")
        options = types[0].select("option[selected]")
        if len(options) != 1 or orders[0].get("value") != str(position):
            raise FilingNeedsHuman("O PJe não confirmou o tipo ou a ordem do anexo.")
        result.append(
            PendingAttachment(
                name=str(names[0]["data-dz-name"]),
                description=str(descriptions[0].get("value", "")),
                kind=str(options[0].get("value", "")),
                label=options[0].get_text(" ", strip=True),
                order=position,
            )
        )
    return tuple(result)


def pending_draft(html: str) -> PendingDraft | None:
    """Read the original full tab before any format switch. Never follow document or signing links."""
    if editor_empty(html):
        return None
    form = _editor(html)
    scripts = "\n".join(node.get_text() for node in form.select("script"))
    pairs = re.findall(r"[?&]idProcessoDoc=(\d+)&idProcessoTrf=(\d+)(?=['\"&])", scripts)
    if len(pairs) != 1 or len(form.select("#btn-assinador:not([disabled])")) != 1:
        raise FilingNeedsHuman("O PJe não confirmou a identidade e o estado pendente da minuta.")
    document_id, process_id = pairs[0]
    fields = jsf.form_fields(str(form), FORM)
    kind = fields[TYPE]
    description = fields[DESCRIPTION]
    if kind not in principal_types(html) or not description:
        raise FilingNeedsHuman("O PJe não confirmou o tipo e a descrição da minuta.")
    return PendingDraft(process_id, document_id, kind, description, _attachments(form))


def attachment_row_pattern(portal: str) -> str:
    return r"repeatAnexos:\d+" if portal == "trf3-1g" else r"j_id\d+:\d+"


def petition_id_parameter(portal: str) -> str:
    return "idProcesso" if portal == "trf5-1g" else "id"


def petition_link(html: str, portal: str, number: str) -> str | None:
    config = portals.pje(portal)
    path = config.root + DETAIL
    pattern = re.compile(
        rf"""(?:^|['"])({re.escape(path)}\?{petition_id_parameter(portal)}=(\d+)&ca=[a-fA-F0-9]{{32,}}&aba=tbAnexar)(?:$|['"])"""
    )
    body = BeautifulSoup(unescape(html), "html.parser").find(id=f"{acervo.LISTING}:tbProcessos:tb")
    if body is None:
        return None
    links = set()
    for row in body.find_all("tr", recursive=False):
        parsed = acervo.parse_row(row)
        if parsed["processNumber"] != number:
            continue
        for control in row.find_all(["a", "button", "input"]):
            if not any("Peticionar" in str(control.get(attr)) for attr in ("title", "aria-label", "value")):
                continue
            for attr in ("href", "onclick"):
                match = pattern.search(str(control.get(attr, "")))
                if match and (not parsed["processId"] or str(parsed["processId"]) == match[2]):
                    links.add(match[1])
    if len(links) > 1:
        raise FilingNeedsHuman("O Acervo mostrou mais de um destino para a juntada.")
    return f"https://{config.host}{links.pop()}" if links else None


def find_petition(session: Any, portal: str, number: str) -> str | None:
    tab = acervo.Tab(session, portal)
    for node in [n for n in tab.open() if n["count"] != 0][: acervo.MAX_NODES]:
        listing = tab.node(node)
        if url := petition_link(listing, portal, number):
            return url
        result = tab.search(listing, number)
        if result and (url := petition_link(result, portal, number)):
            return url
    return None


def open_editor(session: Any, portal: str, number: str, *, process_id: str | None = None) -> str:
    html = _open_tab(session, portal, number, process_id, TAB)
    form = _editor(html)
    # The default HTML view can hide an intact PDF. Never discard an existing attachment grid.
    if process_id and not form.select_one("#btn-assinador") and not editor_empty(html):
        _check_edits(form)
        return _render_pdf(session, portal, html)
    return html


def _require_view(value: object) -> None:
    if not value:
        raise FilingNeedsHuman("O PJe não confirmou o formato da minuta.")


def _render_pdf(session: Any, portal: str, html: str) -> str:
    doc = BeautifulSoup(html, "html.parser")
    if editor_empty(html):
        return html
    fields = jsf.form_fields(html, FORM)
    state = jsf.view_state(html)
    if fields.get("raTipoDocPrincipal") == "HTML":
        controls = doc.select('input[name="raTipoDocPrincipal"][value="PDF"]')
        _require_view(len(controls) == 1 and not controls[0].has_attr("disabled"))
        form, container, params = jsf.a4j_submit(str(controls[0].get("onclick") or controls[0].get("onchange") or ""))
        _require_view(
            form == FORM
            and not container
            and params.get("ajaxSingle") == "raTipoDocPrincipal"
            and len(params) == 2
            and any(re.fullmatch(r"j_id\d+", key) and value == key for key, value in params.items())
        )
        fields["raTipoDocPrincipal"] = "PDF"
        fragment = response_html(
            jsf.post(
                session,
                portals.pje(portal).url(DETAIL),
                {
                    "AJAXREQUEST": "_viewRoot",
                    **fields,
                    **params,
                    "javax.faces.ViewState": state,
                    "AJAX:EVENTS_COUNT": "1",
                },
                label="PJe conferir PDF",
            )
        )
        state = jsf.latest_state(fragment, state)
        replacement = BeautifulSoup(fragment, "html.parser").find(id="divArquivos")
        original = doc.find(id="divArquivos")
        if not replacement or not original:
            raise FilingNeedsHuman("O PJe não confirmou o painel do PDF.")
        original.replace_with(replacement)
        for radio in doc.select('input[name="raTipoDocPrincipal"]'):
            if radio.get("value") == "PDF":
                radio["checked"] = "checked"
            else:
                radio.attrs.pop("checked", None)

    _require_view(fields.get("raTipoDocPrincipal") == "PDF")
    for field in doc.select('input[name="javax.faces.ViewState"]'):
        field["value"] = state
    return str(doc)


def _open_tab(session: Any, portal: str, number: str, process_id: str | None, tab: str) -> str:
    if tab not in (TAB, DOCUMENTS):
        raise ValueError("Aba não autorizada.")
    url = find_petition(session, portal, number)
    if not url:
        raise FilingNeedsHuman("O Acervo não confirmou a ação Peticionar para este processo.")
    if process_id is not None and parse_qs(urlsplit(url).query).get(petition_id_parameter(portal)) != [process_id]:
        raise FilingNeedsHuman("O identificador do processo mudou no Acervo.")
    detail = response_html(jsf.get(session, url, label="PJe Peticionar"))
    actions = BeautifulSoup(detail, "html.parser").find_all("a", id=tab)
    if len(actions) != 1 or jsf.a4j_submit(str(actions[0].get("onclick", ""))) != ("navbar", None, {tab: tab}):
        raise FilingNeedsHuman("O PJe não confirmou a aba solicitada.")
    endpoint = urlsplit(url)._replace(query="").geturl()
    return response_html(
        jsf.post(session, endpoint, jsf.navbar_tab_request(detail, tab), label="PJe aba de documentos")
    )


def _document_rows(html: str) -> dict[str, Tag]:
    page = BeautifulSoup(html, "html.parser")
    grids = page.select("table#processoDocumentoGridList")
    if (
        len(grids) != 1
        or grids[0].select_one('[class*="rich-datascr"], tfoot a, tfoot button')
        or len(grids[0].select("thead th")) not in (11, 12)
    ):
        raise FilingNeedsHuman("O PJe não mostrou a grade completa de documentos.")
    headers = [th.get_text(" ", strip=True) for th in grids[0].select("thead th")]
    offset = len(headers) - 11
    if offset and (headers[1] != "Id" or headers[7:9] != ["Documento", "Tipo"]):
        raise FilingNeedsHuman("O PJe não confirmou as colunas da grade de documentos.")
    rows = grids[0].select('tbody[id="processoDocumentoGridList:tb"] > tr')
    result: dict[str, Tag] = {}
    for row in rows:
        cells = row.find_all("td", recursive=False)
        key = cells[offset].get_text(strip=True) if len(cells) == len(headers) else ""
        if not re.fullmatch(r"\d+", key) or key in result:
            raise FilingNeedsHuman("O PJe não confirmou a identificação de cada documento.")
        result[key] = row
    if not result:
        raise FilingNeedsHuman("O PJe não apresentou linhas na grade de documentos.")
    return result


def _delete_fields(html: str, expected: PendingDraft, label: str) -> dict[str, str]:
    row = _document_rows(html).get(expected.document_id)
    if row is None or expected.attachments:
        raise FilingNeedsHuman("A minuta não foi encontrada ou ainda tem anexos.")
    cells = row.find_all("td", recursive=False)[-11:]
    # Inspect the pending control's target as metadata only. Never follow it.
    pending = cells[10].select('a[href*="/assinaDocumento.seam?"]')
    if (
        not re.search(r"\bnão juntado\b", cells[5].get_text(" ", strip=True), re.I)
        or cells[6].get_text(strip=True) != expected.description
        or cells[7].get_text(strip=True) != label
        or len(pending) != 1
        or parse_qs(urlsplit(str(pending[0]["href"])).query).get("idProcessoDocumento") != [expected.document_id]
    ):
        raise FilingNeedsHuman("O PJe não confirmou o documento pendente na linha da minuta.")
    forms = cells[10].select('form[id$=":formExclusaoDocumentos"]')
    if len(forms) != 1:
        raise FilingNeedsHuman("O PJe não apresentou um formulário exclusivo para a exclusão.")
    form = forms[0]
    fid = str(form["id"])
    links = form.select('a[title="Excluir"]')
    if (
        len(links) != 1
        or not re.fullmatch(r"processoDocumentoGridList:\d+:j_id\d+:formExclusaoDocumentos", fid)
        or form.get("action") != "/pje/" + DETAIL
        or str(form.get("method")).lower() != "post"
    ):
        raise FilingNeedsHuman("O PJe não confirmou a ação Excluir na linha do documento.")
    control = str(links[0].get("id", ""))
    script = str(links[0].get("onclick", ""))
    params = {control: control, "ajaxSingle": control}
    if (
        not re.fullmatch(re.escape(fid) + r":j_id\d+", control)
        or script.count("A4J.AJAX.Submit(") != 1
        or "excluir o documento?" not in script
        or jsf.a4j_submit(script) != (fid, None, params)
    ):
        raise FilingNeedsHuman("A ação de exclusão não corresponde à minuta.")
    return {
        "AJAXREQUEST": "_viewRoot",
        fid: fid,
        "autoScroll": "",
        "javax.faces.ViewState": jsf.view_state(str(form)),
        **params,
        "AJAX:EVENTS_COUNT": "1",
    }


def remove_main(session: Any, portal: str, number: str, expected: PendingDraft) -> None:
    """Delete the pending row in Documentos. Excluir PDF did not remove the pending row."""
    if portal not in SUPPORTED or expected.attachments:
        raise FilingNeedsHuman("Confira o portal e remova os anexos antes de excluir a minuta.")
    editor = open_editor(session, portal, number, process_id=expected.process_id)
    _check_edits(_editor(editor))
    if pending_draft(editor) != expected:
        raise FilingNeedsHuman("A minuta mudou desde a conferência.")
    grid = _open_tab(session, portal, number, expected.process_id, DOCUMENTS)
    payload = _delete_fields(grid, expected, principal_types(editor)[expected.kind])
    jsf.post(session, portals.pje(portal).url(DETAIL), payload, label="PJe excluir minuta não juntada")


def confirm_deletion(session: Any, portal: str, number: str, expected: PendingDraft) -> None:
    """Reopen from the Acervo in a new session, not from the deletion's partial response."""
    try:
        html = open_editor(session, portal, number, process_id=expected.process_id)
        if editor_empty(html):
            grid = _open_tab(session, portal, number, expected.process_id, DOCUMENTS)
            rows = _document_rows(grid)
            if expected.document_id not in rows:
                return
    except FilingNeedsHuman:
        pass
    raise FilingDeleteUncertain("O PJe não confirmou a remoção da minuta e de todos os anexos.")


def _same_pending(form: Tag, current: PendingDraft | None, expected: PendingDraft) -> bool:
    """Seam may assign a different select value on reopening the same attachment."""
    if current is None or replace(current, attachments=expected.attachments) != expected:
        return False
    if len(current.attachments) != len(expected.attachments):
        return False
    for actual, saved, select in zip(
        current.attachments, expected.attachments, form.select('select[name$=":tipoDoc"]'), strict=True
    ):
        if replace(actual, kind=saved.kind) != saved:
            return False
        if actual.kind != saved.kind:
            options = select.select("option[value]")
            if (
                not actual.kind.isdecimal()
                or not saved.kind.isdecimal()
                or any(option["value"] == saved.kind for option in options)
                or sum(option.get_text(" ", strip=True) == saved.label for option in options) != 1
            ):
                return False
    return True


def _check_edits(form: Tag) -> None:
    if (
        form.select_one('input[type="checkbox"][checked]')
        or any(el.get_text(strip=True) for el in form.select("textarea"))
        or any(el.get("value") for el in form.select('input[name="ipNroDecoration:ipNro"], input[name$=":numeroDoc"]'))
    ):
        raise FilingNeedsHuman("O PJe mostra edição ou seleção adicional na minuta.")


def _remove_fields(html: str, expected: PendingDraft, portal: str = "tjba-1g") -> dict[str, str]:
    """Resolve only the last attachment in the exact still-pending collection."""
    form = _editor(html)
    if not expected.attachments or not _same_pending(form, pending_draft(html), expected):
        raise FilingNeedsHuman("A minuta ou a lista de anexos mudou desde a conferência.")
    _check_edits(form)
    row = form.select('[id$=":preview"]')[-1]
    control = str(row["id"]).removesuffix(":preview") + ":commandLinkRemoverArquivo"
    links = row.find_all("a", id=control)
    if len(links) != 1 or not re.fullmatch(attachment_row_pattern(portal) + ":commandLinkRemoverArquivo", control):
        raise FilingNeedsHuman("O PJe não confirmou o botão individual de exclusão do anexo.")
    script = str(links[0].get("onclick", ""))
    source, container, action = jsf.a4j_submit(script)
    params = {control: control}
    callback = "removerArquivo(event, this)"
    if portal in ("trf1-1g", "trf1-2g"):
        params["ajaxSingle"] = control
        callback = "acaoSincronizarDropzoneAposRemocao();removeComplete();"
    if (
        source != FORM
        or not container
        or not re.fullmatch(r"j_id\d+", container)
        or action != params
        or script.count("A4J.AJAX.Submit(") != 1
        or "documento anexo?" not in script
        or callback not in script
    ):
        raise FilingNeedsHuman("O PJe não confirmou a ação de exclusão individual.")
    fields = jsf.form_fields(str(form), FORM)
    if any(
        re.search(r"assinar|assinador|protocolar|excluir|remover|juntar|limparcolecao", key, re.I) for key in fields
    ):
        raise FilingNeedsHuman("O formulário contém outra ação de escrita.")
    return {
        **fields,
        "AJAXREQUEST": container,
        "javax.faces.ViewState": jsf.view_state(str(form)),
        **params,
        "AJAX:EVENTS_COUNT": "1",
    }


def remove_last_attachment(session: Any, portal: str, number: str, expected: PendingDraft) -> None:
    """One targeted post. The caller must inspect the full tab in a new session before proceeding."""
    if portal not in SUPPORTED:
        raise FilingNeedsHuman("A exclusão individual ainda não foi validada neste portal.")
    html = open_editor(session, portal, number, process_id=expected.process_id)
    payload = _remove_fields(html, expected, portal)
    jsf.post(session, portals.pje(portal).url(DETAIL), payload, label="PJe excluir anexo da minuta")


def delete_pending(
    fresh_session: Callable[[], AbstractContextManager[Any]], portal: str, number: str, expected: PendingDraft
) -> None:
    """Use the saved identity throughout. Each subsequent write requires a fresh read of the remaining items."""
    if portal not in SUPPORTED:
        raise FilingNeedsHuman("A exclusão de minuta ainda não foi validada neste portal.")
    remaining = expected
    written = False
    try:
        while remaining.attachments:
            with fresh_session() as session:
                remove_last_attachment(session, portal, number, remaining)
                written = True
            remaining = replace(remaining, attachments=remaining.attachments[:-1])
        with fresh_session() as session:
            remove_main(session, portal, number, remaining)
            written = True
        with fresh_session() as session:
            confirm_deletion(session, portal, number, expected)
    except FilingNeedsHuman:
        if not written:
            raise
        raise FilingDeleteUncertain("O estado da minuta divergiu após a remoção de um anexo.") from None
    except FilingDeleteUncertain:
        raise
    except Exception:  # noqa: BLE001 - a lost response must not trigger a second write or expose portal data
        raise FilingDeleteUncertain("O PJe não confirmou a exclusão. Confira a minuta antes de prosseguir.") from None


def principal_types(html: str) -> dict[str, str]:
    page = BeautifulSoup(html, "html.parser")
    selectors = page.select(f'form#formularioUpload select[name="{TYPE}"]')
    if len(selectors) != 1:
        raise FilingNeedsHuman("O PJe não apresentou o seletor de tipo da juntada.")
    catalog: dict[str, str] = {}
    for option in selectors[0].select("option[value]:not([disabled])"):
        value = str(option["value"])
        if value.isascii() and value.isdecimal():
            if value in catalog:
                raise FilingNeedsHuman("O PJe repetiu um código de tipo de documento.")
            catalog[value] = option.get_text(" ", strip=True)
    if not catalog:
        raise FilingNeedsHuman("O PJe não apresentou tipos de documento.")
    return catalog


def pdf_controls(session: Any, portal: str, html: str, code: str, label: str) -> str:
    """Render the PDF selector using only the type and format change events."""
    config = portals.pje(portal)
    endpoint = f"https://{config.host}{config.root}{DETAIL}"
    catalog = principal_types(html)
    if catalog.get(code) != label:
        raise FilingNeedsHuman("O PJe não confirmou o código e o rótulo da petição.")
    form = FORM
    if not editor_empty(html):
        raise FilingNeedsHuman("O editor do PJe já contém uma petição.")
    _check_edits(_editor(html))
    fields = jsf.form_fields(html, form)
    fields[TYPE] = code
    state = jsf.view_state(html)
    for name, selector, pattern in (
        (TYPE, f'select[name="{TYPE}"]', r"cbTDDecoration:j_id[0-9]+"),
        ("raTipoDocPrincipal", 'input[name="raTipoDocPrincipal"][value="PDF"]', r"j_id[0-9]+"),
    ):
        controls = BeautifulSoup(html, "html.parser").select(selector)
        if len(controls) != 1 or controls[0].has_attr("disabled"):
            raise FilingNeedsHuman("O PJe não ofereceu o controle de tipo ou formato.")
        control = controls[0]
        source, container, params = jsf.a4j_submit(str(control.get("onchange") or control.get("onclick") or ""))
        action = params.pop("ajaxSingle", None)
        if (
            source != form
            or container is not None
            or action != name
            or len(params) != 1
            or not all(re.fullmatch(pattern, key) and key == value for key, value in params.items())
        ):
            raise FilingNeedsHuman("O PJe não confirmou a ação de escolha do tipo ou formato.")
        if name != TYPE:
            fields.update({"ipDescDecoration:ipDesc": label, name: "PDF"})
        payload = {
            **fields,
            "AJAXREQUEST": "_viewRoot",
            "ajaxSingle": name,
            **params,
            "javax.faces.ViewState": state,
            "AJAX:EVENTS_COUNT": "1",
        }
        html = response_html(jsf.post(session, endpoint, payload, label="PJe formato da juntada"))
        _check_edits(BeautifulSoup(html, "html.parser"))
        state = jsf.latest_state(html, state)
    if len(BeautifulSoup(html, "html.parser").select('#dvUploadPDF input[type="file"]')) != 1:
        raise FilingNeedsHuman("O PJe não confirmou o campo de PDF principal.")
    return html
