"""Locate the pending-document editor exclusively through the lawyer's Acervo."""

import re
from html import unescape
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.pje import acervo, jsf
from jurisync.connectors.pje.parsers import response_html
from jurisync.core.filing.models import FilingNeedsHuman

DETAIL = "Processo/ConsultaProcesso/Detalhe/listProcessoCompletoAdvogado.seam"
TAB = "navbar:linkAbaIncluirPeticoes"
TYPE = "cbTDDecoration:cbTD"


def petition_link(html: str, portal: str, number: str) -> str | None:
    config = portals.pje(portal)
    path = config.root + DETAIL
    pattern = re.compile(rf"""(?:^|['"])({re.escape(path)}\?id=(\d+)&ca=[a-fA-F0-9]{{32,}}&aba=tbAnexar)(?:$|['"])""")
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
        result = tab.search(tab.node(node), number)
        if result and (url := petition_link(result, portal, number)):
            return url
    return None


def open_editor(session: Any, portal: str, number: str) -> str:
    url = find_petition(session, portal, number)
    if not url:
        raise FilingNeedsHuman("O Acervo não confirmou a ação Peticionar para este processo.")
    detail = response_html(jsf.get(session, url, label="PJe Peticionar"))
    actions = BeautifulSoup(detail, "html.parser").find_all("a", id=TAB)
    if len(actions) != 1 or jsf.a4j_submit(str(actions[0].get("onclick", ""))) != ("navbar", None, {TAB: TAB}):
        raise FilingNeedsHuman("O PJe não confirmou a aba Juntar documentos.")
    endpoint = urlsplit(url)._replace(query="").geturl()
    return response_html(
        jsf.post(session, endpoint, jsf.navbar_tab_request(detail, TAB), label="PJe Juntar documentos")
    )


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
    form = "formularioUpload"
    fields = jsf.form_fields(html, form)
    if fields.get(TYPE) not in (None, "", jsf.NO_SELECTION) or fields.get("ipDescDecoration:ipDesc"):
        raise FilingNeedsHuman("O editor do PJe já contém uma petição.")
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
        state = jsf.latest_state(html, state)
    if len(BeautifulSoup(html, "html.parser").select('#dvUploadPDF input[type="file"]')) != 1:
        raise FilingNeedsHuman("O PJe não confirmou o campo de PDF principal.")
    return html
