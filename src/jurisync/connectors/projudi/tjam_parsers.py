"""Parsers of the TJAM Projudi lawyer desk (``tjam``): the desk lists (intimações, citações, processes), the Audiências
list, the "Últimas movimentações" tab, the desk counters and the intimação agenda, with the list forms they post.

Rows never carry a link: the "Visualizar" link of an intimação registers its reading (see ``tjam``'s docstring).
"""

import re
import urllib.parse
from typing import cast

from jurisync.connectors.projudi import base, legacy, tjgo_desk
from jurisync.core import cnj, intimacao

RECORDS = re.compile(r"(\d+)\s+registro\(s\) encontrado\(s\)")


DATE = re.compile(r"\d{2}/\d{2}/\d{4}")
SHOWING = re.compile(r"(\d+)\s+registro\(s\) encontrado\(s\)(?:,\s*exibindo de\s+(\d+)\s+até\s+(\d+))?")
# The list pages and the only actions posted to them: their own paging/instance form. Nothing else is requested.
LIST_PAGES = {
    "processosAdvogado.do",
    "processo/recursal/recursoBusca.do",
    "processo/intimacaoAdvogado.do",
    "citacao/citacaoAdvogado.do",
}
INTIMACOES, CITACOES = "Intimações", "Citações"
# key: (menu section, menu label, the situation (core.intimacao) the list stands for). "novas" is the only list whose
# rows still await reading (ciência). The lists' "Prazo" column is a duration ("15 dias úteis"), not an end date: only
# "Último Dia Para Cumprimento" says when the deadline ends (today); the desk has the dates.
_INTIMATION_SPECS: dict[str, tuple[str, str, intimacao.Situation]] = {
    "novas": (INTIMACOES, "Novas (Aguardando Leitura)", intimacao.AWAITING_CIENCIA),
    "ultimoDia": (INTIMACOES, "Último Dia Para Cumprimento", intimacao.RUNNING),
    "prazoDecorrendo": (INTIMACOES, "Lidas e Com Prazo Decorrendo", intimacao.RUNNING),
    "lidasSemPrazo": (INTIMACOES, "Já Lidas e Sem Prazo para Cumprimento", intimacao.NO_DEADLINE),
    "cumpridas": (INTIMACOES, "Já Cumpridas", intimacao.ANSWERED),
    "prazoPerdido30": (INTIMACOES, "Prazo Perdido (Últimos 30 dias)", intimacao.EXPIRED),
    "prazoPerdido90": (INTIMACOES, "Prazo Perdido (Últimos 90 dias)", intimacao.EXPIRED),
    "prazoPerdido180": (INTIMACOES, "Prazo Perdido (Últimos 180 dias)", intimacao.EXPIRED),
    "citacoesPrazoAguardandoInicio": (CITACOES, "Já Lidas e com Prazo Aguardando Início", intimacao.RUNNING),
    "citacoesPrazoDecorrendo": (CITACOES, "Lidas e Com Prazo Decorrendo", intimacao.RUNNING),
    "citacoesUltimoDia": (CITACOES, "Último Dia Para Cumprimento", intimacao.RUNNING),
    "citacoesLidasSemPrazo": (CITACOES, "Já Lidas e Sem Prazo para Cumprimento", intimacao.NO_DEADLINE),
    "citacoesCumpridas": (CITACOES, "Já Cumpridas", intimacao.ANSWERED),
    "citacoesPrazoPerdido30": (CITACOES, "Prazo Perdido (Últimos 30 dias)", intimacao.EXPIRED),
    "citacoesPrazoPerdido90": (CITACOES, "Prazo Perdido (Últimos 90 dias)", intimacao.EXPIRED),
    "citacoesPrazoPerdido180": (CITACOES, "Prazo Perdido (Últimos 180 dias)", intimacao.EXPIRED),
}
INTIMATION_LISTS = {key: (section, label) for key, (section, label, _situation) in _INTIMATION_SPECS.items()}
LIST_SITUATIONS: dict[str, intimacao.Situation] = {
    key: situation for key, (_section, _label, situation) in _INTIMATION_SPECS.items()
}
LAST_DAY_LISTS = ("ultimoDia", "citacoesUltimoDia")
DEFAULT_INTIMATION_LISTS = tuple(key for key, situation in LIST_SITUATIONS.items() if situation in intimacao.ATTENTION)
PROCESS_SECTIONS = {"1": "Ações 1º Grau", "2": "Ações 2º Grau"}
PROCESS_LISTS = {
    "todos": ("Processos (Todos)", "Recursos (Todos)"),
    "ativos": ("Processos Ativos", "Recursos Ativos"),
    "suspensos": ("Processos Suspensos", "Recursos Suspensos"),
    "arquivadosProvisoriamente": ("Processos Arquivados Provisoriamente", "Recursos Arquivados Provisoriamente"),
    "arquivadosSemDistribuicao": ("Processos Arquivados Sem Distribuição", None),
    "arquivadosEmDefinitivo": ("Processos Arquivados em Definitivo", "Recursos Arquivados em Definitivo"),
}
INSTANCES = {"1": "primeiroGrau", "2": "segundoGrau"}
# Header text (lowercase, no spaces/punctuation) -> output field.
COLUMNS = {
    "númerodoprocessorecurso": "processNumber",
    "processo": "processNumber",
    "recurso": "processNumber",
    "parteintimada": "parte",
    "partecitada": "parte",
    "dtpostagem": "postagem",
    "datadaintimação": "dataIntimacao",
    "prazo": "prazo",
    "tipo": "tipo",
    "citaçãoautomática": "citacaoAutomatica",
    "partes": "partes",
    "dtdistribuiçãodtarquiv": "distribuicao",
    "classeprocessualassuntoprincipal": "classe",
    "classe": "classe",
    "varadeorigem": "varaOrigem",
}
DESK_COUNTS = re.compile(
    r"(Ativos|Suspensos|Arquivados provisoriamente|Arquivados sem distribuição|Arquivados em definitivo):\s*(\d+)"
)
# Audiências / Listagem (observed on TJPR on 2026-11-27): ``audiencia/busca.do`` with a search form posted to
# ``?actionType=listar``; the GET shows no rows until the form is posted. Rows: process, parties, place, date and time,
# type, modality, situation. The list carries no video link.
HEARINGS_MENU = ("Audiências", "Listagem")
HEARINGS_PAGE = "audiencia/busca.do"
HEARING_SITUATIONS = {"aguardando": "5", "movimentadas": "6"}
HEARINGS_PAGE_SIZE = 50
HEARING_COLUMNS = {
    "processorecurso": "processNumber",
    "localdaaudiência": "local",
    "data": "dataHora",
    "tipodaaudiência": "tipo",
    "modalidade": "modalidade",
    "situaçãodaaudiência": "situacao",
}
# Mesa do advogado, "Últimas movimentações" (observed on TJPR and TJAM on 2026-11-30, read-only): the tab posts
# ``usuario/mesaAdvogado.do?actionType=listaUltimasMovimentacoes`` with ``selectedIcon=tabUltimasMovimentacoes`` and the
# page number; it lists the movements of the lawyer's processes of the last days the heading says ("... nos últimos
# 10 dias"), 20 rows a page: date and time, the process (20 digits, linked to ``processo.do`` or ``recurso.do``) with
# the party, and the movement (its title, a line break, the complement). No row has an action; the links are not
# followed nor returned.
RECENT_MOVEMENTS = "usuario/mesaAdvogado.do?actionType=listaUltimasMovimentacoes"
RECENT_FIELDS = {
    "selectedIcon": "tabUltimasMovimentacoes",
    "page": "1",
    "sortColumn": "nomeParte",
    "sortOrder": "asc",
    "sortComparator": "",
}
NUMBER_DIGITS = re.compile(r"\d{20}")


def _column(header):
    return COLUMNS.get(re.sub(r"[\s./()]", "", header.casefold()))


def _parties(cell):
    """``[{role, names}]`` of the nested parties table of a process row."""
    parties = []
    for row in cell.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        names = [clean(item) for item in row.find_all("li")]
        if len(cells) >= 2 and names:
            parties.append({"role": clean(cells[0]).rstrip(":"), "names": names})
    return parties


def parse_list_page(html):
    """One page of a desk list: ``{"total", "first", "last", "rows"}``. Rows carry what the columns show (process
    number, party, dates, deadline, class) and never a link. A page with neither a result table nor the footer count is
    an error, not an empty list."""
    page = legacy.soup(html)
    table = page.find("table", class_="resultTable")
    counted = SHOWING.search(clean(page))
    if table is None or counted is None:
        raise base.ProjudiParseError("TJAM list page has no result table or record count")
    header = table.find("thead")
    columns = [_column(clean(cell)) for cell in (header.find_all("th") if header else [])]
    body = table.find("tbody") or table
    rows = []
    for row in body.find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(columns) or not cnj.NUMBER.search(clean(row)):
            continue
        item = {}
        for column, cell in zip(columns, cells, strict=True):
            if column == "processNumber":
                number = cnj.NUMBER.search(clean(cell))
                item[column] = number.group(0) if number else clean(cell)
            elif column == "partes":
                item[column] = _parties(cell)
            elif column == "distribuicao":
                dates = DATE.findall(clean(cell))
                item["distribuicao"] = dates[0] if dates else ""
                item["arquivamento"] = dates[1] if len(dates) > 1 else ""
            elif column:
                item[column] = clean(cell)
        if item.get("processNumber"):
            rows.append(item)
    total, first, last = (int(value) if value else None for value in counted.groups())
    return {"total": total, "first": first, "last": last, "rows": rows}


def parse_hearings_page(html):
    """One page of the Audiências list: ``{"total", "rows"}``; rows carry process, instance, parties by role, place,
    date and time, type, modality and situation, never a link."""
    page = legacy.soup(html)
    table = next(
        (t for t in page.find_all("table", class_="resultTable") if "Local da Audiência" in clean(t.find("tr"))), None
    )
    if table is None:
        raise base.ProjudiParseError("Projudi hearings page has no result table")
    counted = SHOWING.search(clean(page))
    empty = "nenhum registro encontrado" in clean(table).casefold()
    if counted is None and not empty:
        raise base.ProjudiParseError("Projudi hearings page has no record count")
    if empty and (counted is None or int(counted.group(1)) == 0):
        return {"total": 0, "rows": []}
    headers = [_key(clean(cell)) for cell in _headers(table)]
    process_index = next(
        (index for index, header in enumerate(headers) if HEARING_COLUMNS.get(header) == "processNumber"), None
    )
    if process_index is None:
        raise base.ProjudiParseError("Projudi hearings table has no process column")
    rows = []
    for row in (table.find("tbody") or table).find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(headers):
            continue
        number = cnj.NUMBER.search(clean(cells[process_index]))
        if number is None:
            continue
        item = {}
        for header, cell in zip(headers, cells, strict=True):
            if header == "partes":
                item["partes"] = _parties(cell)
            elif HEARING_COLUMNS.get(header) == "processNumber":
                link = cell.find("a", href=True)
                item["processNumber"] = number.group(0)
                item["instance"] = "2" if link is not None and "/recursal/" in link["href"] else "1"
            elif header in HEARING_COLUMNS:
                item[HEARING_COLUMNS[header]] = clean(cell)
        rows.append(item)
    return {"total": int(counted.group(1)) if counted else 0, "rows": rows}


def parse_recent_movements(html):
    """One page of the Mesa's "Últimas movimentações": ``{"total", "first", "last", "window", "rows"}``. Rows carry
    dataHora, processNumber (CNJ), instance ("2" for a recurso), parte, movimentacao (the title) and complemento, never
    a link. A page with no such table or count is an error, not an empty list."""
    page = legacy.soup(html)
    table = next(
        (
            t
            for t in page.find_all("table", class_="resultTable")
            if {"data", "movimentação"} <= {_key(clean(cell)) for cell in _headers(t)}
        ),
        None,
    )
    if table is None:
        raise base.ProjudiParseError("Projudi desk has no 'Últimas movimentações' table")
    container = table.find_parent(id=re.compile(r"^tabprefix\d+$")) or page
    counted = SHOWING.search(clean(container))
    if counted is None and "nenhum registro encontrado" not in clean(table).casefold():
        raise base.ProjudiParseError("Projudi 'Últimas movimentações' has no record count")
    heading = container.find("h4")
    rows = []
    for row in (table.find("tbody") or table).find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 3:
            continue
        link = cells[1].find("a", href=True)
        found = cnj.NUMBER.search(clean(cells[1])) or NUMBER_DIGITS.search(clean(link) if link else "")
        if found is None:
            continue
        digits = re.sub(r"\D", "", found.group(0))
        lines = [" ".join(text.split()) for text in cells[2].get_text("\n").split("\n")]
        lines = [text for text in lines if text]
        strong = cells[1].find("strong")
        rows.append(
            {
                "dataHora": clean(cells[0]),
                "processNumber": f"{digits[:7]}-{digits[7:9]}.{digits[9:13]}.{digits[13]}.{digits[14:16]}.{digits[16:]}",
                "instance": "2" if link is not None and "/recursal/" in link["href"] else "1",
                "parte": clean(strong) if strong else "",
                "movimentacao": lines[0] if lines else "",
                "complemento": " ".join(lines[1:]),
            }
        )
    total, first, last = (int(value) if value else None for value in counted.groups()) if counted else (0, None, None)
    return {"total": total, "first": first, "last": last, "window": clean(heading) if heading else "", "rows": rows}


def hearings_form(html, config):
    """``(action, fields)`` of the Audiências search form, as a browser posts it (no button)."""
    form = legacy.soup(html).find("form", attrs={"name": "audienciaForm"})
    if form is None:
        raise base.ProjudiParseError("Projudi hearings page has no search form")
    action = config.url(cast(str, form.get("action") or "").removeprefix(config.root))
    split = urllib.parse.urlsplit(action)
    if split.path.removeprefix(config.root) != HEARINGS_PAGE or "actionType=listar" not in split.query:
        raise base.ProjudiParseError("Projudi hearings form posts somewhere other than its own list")
    return action, dict(_form_fields(form))


def list_form(html, config):
    """``(action, fields)`` of the list page's own form: the fields a browser posts (no button or row checkbox)."""
    form = next(
        (
            form
            for form in legacy.soup(html).find_all("form")
            if form.find(None, attrs={"name": re.compile(r"PageNumber$")})
        ),
        None,
    )
    if form is None:
        raise base.ProjudiParseError("TJAM list page has no paging form")
    action = config.url(cast(str, form.get("action") or "").removeprefix(config.root))
    split = urllib.parse.urlsplit(action)
    query = urllib.parse.parse_qs(split.query)
    if split.path.removeprefix(config.root) not in LIST_PAGES or not query.get("actionType", [""])[0].startswith(
        "listar"
    ):
        raise base.ProjudiParseError("TJAM list form posts somewhere other than its own list")
    return action, _form_fields(form)


def _form_fields(form):
    """``[(name, value)]`` a browser posts for ``form``: no button, row checkbox or unchecked radio."""
    fields = []
    for field in form.find_all(["input", "select"]):
        name, kind = field.get("name"), (field.get("type") or "").lower()
        if not name or kind in {"button", "submit", "image", "reset", "checkbox"}:
            continue
        if kind == "radio" and not field.has_attr("checked"):
            continue
        if field.name == "select":
            chosen = field.find_all("option", selected=True) or field.find_all("option")[:1]
            fields.append((name, chosen[-1].get("value", "") if chosen else ""))
        else:
            fields.append((name, field.get("value", "")))
    return fields


def desk_counts(html):
    """``{"1": {...}, "2": {...}}`` of the desk's process counters (tab ``tabprefix0``)."""
    tab = legacy.soup(html).find(id="tabprefix0")
    counts = {}
    for instance, part in zip(("1", "2"), re.split(r"2º Grau", clean(tab) if tab else ""), strict=False):
        found = {label.casefold(): int(value) for label, value in DESK_COUNTS.findall(part)}
        if found:
            counts[instance] = found
    return counts


def list_situation(key):
    """The ``core.intimacao`` fields of a row of the menu list ``key``."""
    situacao = LIST_SITUATIONS[key]
    if key in LAST_DAY_LISTS:
        return intimacao.fields(situacao, tjgo_desk.today().isoformat(), "estimado")
    return intimacao.fields(situacao)


def clean(node):
    return " ".join((node.get_text(" ") if hasattr(node, "get_text") else str(node or "")).split())


def _key(header):
    return re.sub(r"[\s./()]", "", header.casefold())


def _headers(table):
    """The ``th`` cells of a table's own header row (a nested table's headers are not its columns)."""
    head = table.find("thead") or table
    row = head.find("tr")
    return row.find_all("th", recursive=False) if row is not None else []


def pending_intimations(html):
    """Process numbers in the desk's intimação agenda, and whether the page lists every entry it counts."""
    tab = legacy.soup(html).find(id="tabprefix1") or legacy.soup(html)
    text = clean(tab)
    numbers = set(cnj.NUMBER.findall(text))
    counted = RECORDS.search(text)
    if counted is None:
        raise base.ProjudiParseError("TJAM intimação agenda has an unexpected shape")
    return numbers, int(counted.group(1)) <= len(numbers) or int(counted.group(1)) == 0
