"""Read the Eproc movement form for a process listed in the lawyer's portfolio."""

import json
import re
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.eproc import client, listas, process, report
from jurisync.connectors.eproc.parsers import parse_panel
from jurisync.core import cnj
from jurisync.core.filing.juntada import JuntadaCatalog, JuntadaDocumentType
from jurisync.core.filing.models import FilingNeedsHuman

ATTACHMENT_LABELS = {"tjsc-1g": "Anexo", "tjsc-2g": "Anexo", "trf6-1g": "ANEXO"}
MOVEMENT = "processo_movimento_consultar"
OWNER = "preparar_processo_futura_movimentacao_subfrm"
PREPARE = "preparar_processo_futura_movimentacao_movimentar"


def _route(target: str, path: str, portal: str, params: dict[str, str]) -> str:
    url = urljoin(target, path)
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    token = query.pop("hash", [])
    if (
        len(token) != 1
        or not re.fullmatch(r"[a-fA-F0-9]{32}", token[0])
        or query != {key: [value] for key, value in params.items()}
    ):
        raise FilingNeedsHuman("O destino da preparação não corresponde ao processo.")
    return client.require_route(url, {params["acao"]}, portal=portal)


def preparation_target(
    session: Any, portal: str, target: str, html: str, number: str, *, staged: int = 0
) -> tuple[str, str]:
    """Resolve only the future-movement form and its single preselected owner, without submitting it."""
    check_form(html, number, staged=staged)
    page = BeautifulSoup(html, "html.parser")
    form = page.select("form#frmProcessoLista")[0]
    actions = form.select('[name="acao"]')
    scripts = "\n".join(el.get_text() for el in page.select("script:not([src])"))
    if (
        portal not in ATTACHMENT_LABELS
        or str(form.get("method")).lower() != "post"
        or len(actions) != 1
        or actions[0].get("type") != "hidden"
        or actions[0].get("value") != MOVEMENT
        or form.select_one('input[type="checkbox"][checked], input[type="radio"][checked]')
        or not form.select_one('input[name="hdnSinJaSolicitadoUsuarioPrepararMovimentacao"][value="N"]')
        or not form.select_one('input[name="hdnIdUsuarioPrepararMovimentacao"][value=""]')
        or not re.search(
            r"document\.getElementById\('acao'\)\.value\s*=\s*'"
            + PREPARE
            + r"';\s*document\.getElementById\('frmProcessoLista'\)\.submit\(\)",
            scripts,
        )
    ):
        raise FilingNeedsHuman("Confira a ação de preparação, o responsável e as seleções da movimentação.")
    digits = cnj.digits(number)
    destination = _route(
        target,
        str(form.get("action", "")),
        portal,
        {
            "acao": MOVEMENT,
            "acao_origem": "processo_consultar",
            "acao_retorno": "processo_consultar",
            "txtNumProcesso": digits,
            "idProcessoPendenteMovimentacao": "",
        },
    )
    links = set(re.findall(r"""controlador\.php\?acao=""" + OWNER + r"""&[^'"\s<>]+""", unescape(scripts)))
    if len(links) != 1:
        raise FilingNeedsHuman("O Eproc não confirmou o seletor de responsável.")
    url = _route(
        target,
        links.pop(),
        portal,
        {
            "acao": OWNER,
            "txtNumProcesso": digits,
            "idUsuarioPrepararMovimentacao": "",
        },
    )
    body, error = client.fetch(session, "GET", url, portal=portal, actions={OWNER})
    choices = BeautifulSoup(body, "html.parser").select("#selIdUsuarioPrepararMovimentacao option") if not error else []
    if (
        len(choices) != 1
        or not choices[0].has_attr("selected")
        or choices[0].has_attr("disabled")
        or not re.fullmatch("[0-9]+", str(choices[0].get("value", "")))
    ):
        raise FilingNeedsHuman("O Eproc não confirmou um único responsável pela minuta.")
    return destination, str(choices[0]["value"])


def movement_url(detail: str, url: str, portal: str, number: str) -> str:
    links = set()
    for anchor in BeautifulSoup(detail, "html.parser").select("a[href]"):
        target = urljoin(url, str(anchor["href"]))
        query = parse_qs(urlsplit(target).query, keep_blank_values=True)
        if (
            query.get("acao") == [MOVEMENT]
            and query.get("acao_origem") == ["movimentar_peticionar"]
            and query.get("txtNumProcesso") in ([number], [cnj.digits(number)])
            and set(query) == {"acao", "acao_origem", "txtNumProcesso", "hash"}
        ):
            links.add(client.require_route(target, {MOVEMENT}, portal=portal))
    if len(links) != 1:
        raise FilingNeedsHuman("O Eproc não confirmou um único link Movimentar/Peticionar.")
    return links.pop()


def check_form(html: str, number: str, *, staged: int = 0) -> None:
    forms = BeautifulSoup(html, "html.parser").select("form#frmProcessoLista")
    if len(forms) != 1:
        raise FilingNeedsHuman("O Eproc não apresentou o formulário de movimentação.")
    form = forms[0]
    numbers = form.select('input[name="hdnTxtNumProcesso"]')
    ids = form.select('input[name="hdnIdProcesso"]')
    if (
        len(numbers) != 1
        or str(numbers[0].get("value")) not in (number, cnj.digits(number))
        or len(ids) != 1
        or not re.fullmatch("[0-9]+", str(ids[0].get("value")))
    ):
        raise FilingNeedsHuman("O Eproc não confirmou o processo no formulário.")
    buttons = form.select("button#btnPrepararMovimentacao")
    if not buttons or any(
        button.get("type") != "button"
        or button.has_attr("disabled")
        or button.get("onclick") != "validarMovimentacaoFutura();"
        for button in buttons
    ):
        raise FilingNeedsHuman("O Eproc não ofereceu a opção Preparar Movimentação.")
    if any(field.get("value") for field in form.select("#numIdMinuta, #idProcessoPendenteMovimentacao")) or any(
        field.get("value") not in (("", "0") if not staged else (str(staged),))
        for field in form.select("#hdnNumDocumentos")
    ):
        raise FilingNeedsHuman("O formulário já contém uma minuta ou documentos.")


def open_editor(
    session: Any, panel_html: str, panel_url: str, portal: str, number: str, *, staged: int = 0
) -> tuple[str, str]:
    listing = report.list_processes(
        session=session,
        panel_html=panel_html,
        panel_url=panel_url,
        portal=portal,
        latest_first=True,
        max_pages=report.MAX_REPORT_PAGES,
    )
    rows = listing.get("items") if isinstance(listing, dict) and listing.get("success") else None
    if not isinstance(rows, list) or not any(row["processNumber"] == number for row in rows):
        raise FilingNeedsHuman("A Relação de Processos não confirmou o processo na carteira.")
    pending = listas.list_prepared(
        "movimentacoes", session=session, panel_html=panel_html, panel_url=panel_url, portal=portal
    )
    if pending["total"] != len(pending["peticoes"]) or any(
        not row["processNumber"] or row["processNumber"] == number for row in pending["peticoes"]
    ):
        raise FilingNeedsHuman("Confira as movimentações pendentes antes de preparar uma nova petição.")
    panel = parse_panel(panel_html, portals.eproc(portal).base_url)
    url, error = process._detail_url(session, panel_html, panel, number, panel_url=panel_url, portal=portal)
    if error or not url:
        raise FilingNeedsHuman("O Eproc não localizou o processo da carteira.")
    detail, error = client.fetch(session, "GET", url, portal=portal, actions={"processo_selecionar"})
    if error:
        raise FilingNeedsHuman("O Eproc não abriu o detalhe do processo.")
    target = movement_url(detail, url, portal, number)
    body, error = client.fetch(session, "GET", target, portal=portal, actions={MOVEMENT})
    if error:
        raise FilingNeedsHuman("O Eproc não abriu a movimentação do processo.")
    check_form(body, number, staged=staged)
    return target, body


def petition_catalog(session: Any, portal: str, target: str, html: str) -> JuntadaCatalog:
    """Restrict the document types to those the portal offers for PETIÇÃO in this process."""
    scripts = "\n".join(node.get_text() for node in BeautifulSoup(html, "html.parser").select("script:not([src])"))

    def lookup(action: str, data: dict[str, str]) -> str:
        urls = set(
            re.findall(
                r"""controlador_ajax\.php\?acao_ajax=""" + action + r"""&[^'"\s<>]+(?=['"])""", unescape(scripts)
            )
        )
        if len(urls) != 1:
            raise FilingNeedsHuman("O Eproc não confirmou a consulta de tipos da movimentação.")
        url = urljoin(target, urls.pop())
        query = parse_qs(urlsplit(url).query, keep_blank_values=True)
        allowed = {"acao_ajax", "hash"}
        if action == "tipo_peticao_judicial_auto_completar_movimentacao":
            allowed.update(
                (
                    "tipoPeticao",
                    "sinPeticaoProcurador",
                    "numIdClasseJudicial",
                    "numProcesso",
                    "blnParteSemProcurador",
                    "sinRepresentaAmicusCuriae",
                )
            )
            number = parse_qs(urlsplit(target).query).get("txtNumProcesso", [""])[0]
            if not cnj.mask(number) or cnj.mask(query.get("numProcesso", [""])[0]) != cnj.mask(number):
                raise FilingNeedsHuman("A consulta de eventos não corresponde ao processo.")
        if (
            not set(query) <= allowed
            or not query.get("hash", [""])[0]
            or any(len(values) != 1 for values in query.values())
        ):
            raise FilingNeedsHuman("O Eproc não confirmou os parâmetros da consulta.")
        response, body = client.request(session, "POST", url, actions={action}, portal=portal, ajax=True, data=data)
        if response.status_code != 200:
            raise FilingNeedsHuman("O Eproc não retornou os tipos da movimentação.")
        return body

    events = lookup("tipo_peticao_judicial_auto_completar_movimentacao", {})
    matches = BeautifulSoup(events, "html.parser").select('item[id="52"]')
    if len(matches) != 1 or matches[0].get("descricao") != "PETIÇÃO":
        raise FilingNeedsHuman("O Eproc não confirmou o evento PETIÇÃO.")
    try:
        types = json.loads(lookup("buscar_tipos_docs_possiveis", {"num_id_evento_cod_tipo_peticao": "52"}))
    except json.JSONDecodeError:
        raise FilingNeedsHuman("O Eproc não confirmou os tipos de documento para PETIÇÃO.") from None
    if (
        not isinstance(types, dict)
        or not types
        or not all(re.fullmatch("[0-9]+", k) and isinstance(v, str) and v.strip() for k, v in types.items())
    ):
        raise FilingNeedsHuman("O Eproc não confirmou os tipos de documento para PETIÇÃO.")
    docs = {k: JuntadaDocumentType(v) for k, v in types.items()}
    return JuntadaCatalog({"52": "PETIÇÃO"}, docs, docs)
