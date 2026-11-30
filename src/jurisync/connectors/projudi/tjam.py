"""Projudi "legacy-local" generation (TJAM): a local login form in front of the Projudi lawyer desk.

Validated live on 2026-11-16 (one login, a lawyer account): login, desk, process search, process page, parties,
movement files and one PDF download. Routes and shapes observed then:

- Login: ``GET usuario/logon.do?actionType=inicio`` returns ``form#formLogin`` (``login``, ``senha``, hidden ``tck``,
  ``latitude``, ``longitude``, ``locationGranted``). Its ``submitLogin()`` sets ``tck = md5(<per-render salt> + login)``
  and disables the submit button, so a browser sends no button. The POST redirects to ``usuario/postLogon.do``, a
  frameset whose script builds the menu with ``add_menu("<label>", "/<path>?_tj=<token>", ...)`` calls. There is no
  A1/mTLS login and no second factor.
- Session check: the lawyer desk ``usuario/mesaAdvogado.do?actionType=listaInicio`` (logout link present). A session
  the portal dropped answers 200 with "A sessao expirou" on every page.
- Search: menu "Processos 1º Grau" opens ``form[name=buscaProcessosQualquerInstanciaForm]``; the number goes in
  ``numeroProcesso`` as digits only (the formatted number is ignored and the page asks for a party name).
- Process: the result row links to ``processo.do?_tj=...``. Movements are ``tr[id^=mov]`` rows (expand icon, sequence,
  date and time, event, author). A movement's files load with a POST of ``tipoLayout=1`` to the
  ``movimentacaoArquivoDocumento.do?_tj=...`` address the page declares for it; each file links to ``arquivo.do?_tj=``.
  Parties are the ``tabPartes`` tab of ``processoForm`` (only names, roles and lawyers are kept: no CPF or address).

Safety rules (the generic read rules are in ``legacy.py``):
- one credential POST per ``login``; no retry (a wrong password counts toward a lock) and ``SessionPool`` blocks
  further logins after ``LoginRejected``;
- a WAF/CAPTCHA page (F5 "Request Rejected") stops the login (``HumanVerificationRequired``), never bypassed;
- before a document is opened, the desk's intimação agenda ("Aguardando Ciência") says whether the process awaits
  ciência (``pending_ciencia``): opening a file there could count as reading the intimação, so the caller decides;
- the connector never asks for or uses the internal Projudi certificate password.

Lists (observed live on 2026-11-23, one login): the frameset menu groups its ``add_menu`` links under section headers
(``add_menu("Intimações")``), and the same label repeats across sections ("Já Cumpridas" under Intimações and
Citações), so the lists are found by (section, label). Each list is a GET of its menu link (page 1) and, for more
pages or the 2nd instance, a POST of the page's own list form to its ``actionType=listar...`` action with the page
number (or ``instancia``) changed: the same request its paging links and radio make. The rows' "Visualizar" link
(``intimacao.do``) is what registers the reading; it is never followed, and no link of a row is returned. A page past
the end answers the last rows again ("exibindo de 21 até 1"), so paging stops at the count the footer declares.
"""

import hashlib
import html as entities
import math
import re
import urllib.parse
import weakref

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.connectors.projudi import base, legacy, parsers, tjgo_desk
from jurisync.connectors.projudi.legacy import HumanVerificationRequired, MissingCredentials
from jurisync.core import intimacao
from jurisync.core.http import REDIRECTS, TIMEOUT, follow_redirects, impersonate_for, log_request, require_url
from jurisync.core.session_pool import LoginRejected, SessionExpired

LOGIN_PATH = "usuario/logon.do"
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9]{3,30}")
SALT = re.compile(r'hex_md5\(\s*"([0-9a-fA-F]{16,128})"\s*\+\s*login\s*\)')
REJECTED = ("usuário ou senha inválidos", "usuario ou senha invalidos", "bloquead")
ERROR_PAGE = "erro de acesso ao projudi"
POST_LOGON = "usuario/postLogon.do?actionType=iniciar"
DESK = "usuario/mesaAdvogado.do?actionType=listaInicio"
MENU_ITEM = re.compile(r'add_menu\(\s*"([^"]*)"\s*,\s*"(/[^"]+)"')
SEARCH_MENU = "Processos 1º Grau"
SEARCH_FORM = "buscaProcessosQualquerInstanciaForm"
APPEAL_SEARCH_MENU = "Processos 2º Grau"
APPEAL_PAGE = "processo/recursal/recurso.do"
# A 2º grau process (recurso or originária) of a state court has the origin code 0000.
APPEAL_NUMBER = re.compile(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.0000$")
FILES_SCRIPT = re.compile(
    r'"(/projudi/processo/movimentacaoArquivoDocumento\.do\?_tj=[0-9a-fA-F]+)",\s*\{\s*sourceClass:\s*"([\w-]+)"'
)
FILES_LINK = re.compile(r"^linkArquivosmovimentacoes(?:Recurso)?\d+$")
# A movement's intimações (recipient, reading date, decurso, status): the row's "Intimações" expander loads them with a
# POST of ``tipoLayout=1`` to ``movimentacao.do``. Observed live on 2026-11-27: the answer is a table with no link or
# action; reading an intimação is ``intimacao.do``, never requested.
INTIMATIONS_SCRIPT = re.compile(
    r'"(/projudi/movimentacao\.do\?_tj=[0-9a-fA-F]+)",\s*\{\s*sourceClass:\s*"(linkIntimacoesmovimentacoes(?:Recurso)?\d+)"'
)
INTIMATIONS_LINK = re.compile(r"^linkIntimacoesmovimentacoes(?:Recurso)?\d+$")
MOVEMENT_INTIMATION_COLUMNS = {
    "nome": "destinatario",
    "prazo": "prazo",
    "urgente": "urgente",
    "intimaçãopessoal": "pessoal",
    "intimaçãoonline": "online",
    "datadeleitura": "dataLeitura",
    "datadecumprimento": "dataCumprimento",
    "datadecurso": "dataDecurso",
    "dataderenúnciadeprazo": "dataRenuncia",
    "status": "status",
}
APPEAL_TABLES = {
    # The recurso's own intimações, its sessions (with the judgment result) and its DJEN publications.
    "intimacoes": {
        "datadeleitura": "dataLeitura",
        "prazo": "prazo",
        "datacumprimento": "dataCumprimento",
        "datadecurso": "dataDecurso",
        "datainterrupção": "dataInterrupcao",
        "status": "status",
        "tipo": "tipo",
    },
    "sessoes": {
        "pautadasessão": "pauta",
        "dataderealização": "dataRealizacao",
        "situação": "situacao",
        "motivo": "motivo",
        "observação": "observacao",
    },
    "publicacoes": {
        "publicação": "publicacao",
        "tipodedocumento": "tipoDocumento",
        "datadageração": "dataGeracao",
        "situação": "situacao",
    },
}
PARTY_SECTIONS = {"informações adicionais", "endereço", "e-mail", "telefones"}
DJEN_DATE = re.compile(r"veicula[çc][ãa]o no DJEN:\s*(\d{2}/\d{2}/\d{4})", re.I)
TOKEN = re.compile(r"[0-9a-fA-F]{16,512}")
FILE_LINK = re.compile(r"arquivo\.do\?_tj=([0-9a-fA-F]{16,512})$")
FILE_LABEL = re.compile(r"^(\d+)\.(\d+)\s*Arquivo:\s*(.*)$", re.S)
RECORDS = re.compile(r"(\d+)\s+registro\(s\) encontrado\(s\)")
DOCUMENT_ID = re.compile(r"(\d{1,6})(\d{3})")
MENU_ENTRY = re.compile(r'add_menu\(\s*"([^"]*)"\s*(?:,\s*"(/[^"]+)")?')
CNJ = re.compile(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}")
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
# key: (menu section, menu label). "novas" is the only list whose rows still await reading (ciência).
INTIMATION_LISTS = {
    "novas": (INTIMACOES, "Novas (Aguardando Leitura)"),
    "ultimoDia": (INTIMACOES, "Último Dia Para Cumprimento"),
    "prazoDecorrendo": (INTIMACOES, "Lidas e Com Prazo Decorrendo"),
    "lidasSemPrazo": (INTIMACOES, "Já Lidas e Sem Prazo para Cumprimento"),
    "cumpridas": (INTIMACOES, "Já Cumpridas"),
    "prazoPerdido30": (INTIMACOES, "Prazo Perdido (Últimos 30 dias)"),
    "prazoPerdido90": (INTIMACOES, "Prazo Perdido (Últimos 90 dias)"),
    "prazoPerdido180": (INTIMACOES, "Prazo Perdido (Últimos 180 dias)"),
    "citacoesPrazoAguardandoInicio": (CITACOES, "Já Lidas e com Prazo Aguardando Início"),
    "citacoesPrazoDecorrendo": (CITACOES, "Lidas e Com Prazo Decorrendo"),
    "citacoesUltimoDia": (CITACOES, "Último Dia Para Cumprimento"),
    "citacoesLidasSemPrazo": (CITACOES, "Já Lidas e Sem Prazo para Cumprimento"),
    "citacoesCumpridas": (CITACOES, "Já Cumpridas"),
    "citacoesPrazoPerdido30": (CITACOES, "Prazo Perdido (Últimos 30 dias)"),
    "citacoesPrazoPerdido90": (CITACOES, "Prazo Perdido (Últimos 90 dias)"),
    "citacoesPrazoPerdido180": (CITACOES, "Prazo Perdido (Últimos 180 dias)"),
}
# The situation (core.intimacao) each list stands for. The lists' "Prazo" column is a duration ("15 dias úteis"), not
# an end date: only "Último Dia Para Cumprimento" says when the deadline ends (today); the desk has the dates.
LIST_SITUATIONS = {
    "novas": intimacao.AWAITING_CIENCIA,
    "ultimoDia": intimacao.RUNNING,
    "prazoDecorrendo": intimacao.RUNNING,
    "lidasSemPrazo": intimacao.NO_DEADLINE,
    "cumpridas": intimacao.ANSWERED,
    "prazoPerdido30": intimacao.EXPIRED,
    "prazoPerdido90": intimacao.EXPIRED,
    "prazoPerdido180": intimacao.EXPIRED,
    "citacoesPrazoAguardandoInicio": intimacao.RUNNING,
    "citacoesPrazoDecorrendo": intimacao.RUNNING,
    "citacoesUltimoDia": intimacao.RUNNING,
    "citacoesLidasSemPrazo": intimacao.NO_DEADLINE,
    "citacoesCumpridas": intimacao.ANSWERED,
    "citacoesPrazoPerdido30": intimacao.EXPIRED,
    "citacoesPrazoPerdido90": intimacao.EXPIRED,
    "citacoesPrazoPerdido180": intimacao.EXPIRED,
}
LAST_DAY_LISTS = ("ultimoDia", "citacoesUltimoDia")
DEFAULT_INTIMATION_LISTS = (
    "novas",
    "ultimoDia",
    "prazoDecorrendo",
    "citacoesPrazoAguardandoInicio",
    "citacoesPrazoDecorrendo",
    "citacoesUltimoDia",
)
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


class NotFoundError(ValueError):
    """The search did not find the process (or the session has no such search)."""


# Per-session navigation state (menu tokens, the process last opened): Projudi keeps the "current process" on its side.
_state = weakref.WeakKeyDictionary()


def login_credentials(config):
    """``(login, password)``: a ``UF000`` login or a CPF/CNPJ. Raises before any request when one is missing."""
    username = "".join(config.env("USERNAME").split())
    if re.fullmatch(r"[\d.\-/]+", username):
        username = re.sub(r"\D", "", username)
    password = config.env("PASSWORD")
    missing = [config.env_name(name) for name, value in (("USERNAME", username), ("PASSWORD", password)) if not value]
    if missing:
        raise MissingCredentials(
            f"precisa de login e senha da cliente: set {' and '.join(missing)} (Projudi {config.tribunal})"
        )
    if not USERNAME_PATTERN.fullmatch(username) or len(password) > 30:
        raise ValueError(f"{config.env_name('USERNAME')} must be a UF000 login or a CPF/CNPJ; password up to 30 chars")
    return username, password


def login_key(salt, username):
    """The ``tck`` field, as the page's ``hex_md5(salt + login)`` computes it (a standard MD5 over 8-bit characters)."""
    return hashlib.md5((salt + username).encode("latin-1"), usedforsecurity=False).hexdigest()


def is_logged_in_page(html):
    """An authenticated Projudi page: no login form and a logout link."""
    return "formlogin" not in html.casefold() and "actionType=logout" in html


def menu_links(html):
    """``{label: path}`` of the frameset's ``add_menu`` script calls (paths start at the application root)."""
    links = {}
    for label, path in MENU_ITEM.findall(html or ""):
        links.setdefault(" ".join(label.split()), path)
    return links


def menu_entries(html):
    """``[(section, label, path)]`` of the frameset's ``add_menu`` calls; a call without a path opens a section."""
    entries, section = [], ""
    for label, path in MENU_ENTRY.findall(html or ""):
        label = " ".join(entities.unescape(label).split())
        if not path:
            section = label
        else:
            entries.append((section, label, path))
    return entries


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
        if len(cells) != len(columns) or not CNJ.search(clean(row)):
            continue
        item = {}
        for column, cell in zip(columns, cells, strict=True):
            if column == "processNumber":
                number = CNJ.search(clean(cell))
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
    if counted is None and "nenhum registro encontrado" not in clean(table).casefold():
        raise base.ProjudiParseError("Projudi hearings page has no record count")
    headers = [_key(clean(cell)) for cell in _headers(table)]
    rows = []
    for row in (table.find("tbody") or table).find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(headers) or not CNJ.search(clean(cells[0])):
            continue
        item = {}
        for header, cell in zip(headers, cells, strict=True):
            if header == "partes":
                item["partes"] = _parties(cell)
            elif HEARING_COLUMNS.get(header) == "processNumber":
                link = cell.find("a", href=True)
                item["processNumber"] = CNJ.search(clean(cell)).group(0)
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
        found = CNJ.search(clean(cells[1])) or NUMBER_DIGITS.search(clean(link) if link else "")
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
    action = config.url((form.get("action") or "").removeprefix(config.root))
    split = urllib.parse.urlsplit(action)
    if split.path.removeprefix(config.root) != HEARINGS_PAGE or "actionType=listar" not in split.query:
        raise base.ProjudiParseError("Projudi hearings form posts somewhere other than its own list")
    fields = {}
    for field in form.find_all(["input", "select"]):
        name, kind = field.get("name"), (field.get("type") or "").lower()
        if not name or kind in {"button", "submit", "image", "reset", "checkbox"}:
            continue
        if kind == "radio":
            if field.has_attr("checked"):
                fields[name] = field.get("value", "")
            continue
        if field.name == "select":
            chosen = field.find_all("option", selected=True) or field.find_all("option")[:1]
            fields[name] = chosen[-1].get("value", "") if chosen else ""
        else:
            fields[name] = field.get("value", "")
    return action, fields


def list_form(html, config):
    """``(action, fields)`` of the list page's own form: the fields a browser posts (no button or row checkbox)."""
    form = next(
        (form for form in legacy.soup(html).find_all("form") if form.find(attrs={"name": re.compile(r"PageNumber$")})),
        None,
    )
    if form is None:
        raise base.ProjudiParseError("TJAM list page has no paging form")
    action = config.url((form.get("action") or "").removeprefix(config.root))
    split = urllib.parse.urlsplit(action)
    query = urllib.parse.parse_qs(split.query)
    if split.path.removeprefix(config.root) not in LIST_PAGES or not query.get("actionType", [""])[0].startswith(
        "listar"
    ):
        raise base.ProjudiParseError("TJAM list form posts somewhere other than its own list")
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
    return action, fields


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


def document_id(sequence, item):
    """A numeric id for file ``<sequence>.<item>``: the sequence followed by the item in three digits."""
    if not (sequence.isdigit() and item.isdigit() and 0 < int(item) < 1000):
        raise base.ProjudiParseError("Projudi file label has an unexpected shape")
    return f"{int(sequence)}{int(item):03d}"


def parse_process_page(html, number):
    """Case fields and movements of a TJAM ``processo.do`` page, with each movement's file-list address."""
    page = legacy.soup(html)
    if number not in clean(page):
        raise ValueError("Process not found or not accessible to this account")
    fields = {}
    for label in page.select("td.label"):
        value = label.find_next_sibling("td")
        name = clean(label).rstrip(":")
        if value is not None and name and name not in fields and len(fields) < 20:
            fields[name] = clean(value)
        if name == "Nível de Sigilo":
            break
    scripts = {source: path for path, source in FILES_SCRIPT.findall(html)}
    movements, files = [], {}
    for row in page.select('tr[id^="mov"]'):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 5:
            continue
        sequence = clean(cells[1])
        moment = clean(cells[2]).split()
        anchor = row.find("a", class_=FILES_LINK)
        source = next((c for c in (anchor.get("class") if anchor else []) if c.startswith("linkArquivos")), None)
        if sequence.isdigit() and source in scripts:
            files[sequence] = scripts[source]
        movements.append(
            {
                "sequence": sequence,
                "movementId": sequence if sequence.isdigit() else "",
                "description": clean(cells[3]),
                "date": moment[0] if moment else "",
                "time": moment[1] if len(moment) > 1 else "",
                "user": clean(cells[4]),
                "hasFiles": sequence in files,
            }
        )
    if not movements and "registro(s) encontrado(s)" not in clean(page):
        raise base.ProjudiParseError("TJAM process page has no movements table")
    return {"number": number, "fields": fields, "movements": movements}, files


def intimation_sources(html):
    """``{sequence: path}`` of the movements whose row has the "Intimações" expander (``movimentacao.do``)."""
    scripts = {source: path for path, source in INTIMATIONS_SCRIPT.findall(html)}
    sources = {}
    for row in legacy.soup(html).select('tr[id^="mov"]'):
        cells = row.find_all("td", recursive=False)
        anchor = row.find("a", class_=INTIMATIONS_LINK)
        source = next((c for c in (anchor.get("class") if anchor else []) if INTIMATIONS_LINK.match(c)), None)
        sequence = clean(cells[1]) if len(cells) > 1 else ""
        if sequence.isdigit() and source in scripts:
            sources[sequence] = scripts[source]
    return sources


def _key(header):
    return re.sub(r"[\s./()]", "", header.casefold())


def _headers(table):
    """The ``th`` cells of a table's own header row (a nested table's headers are not its columns)."""
    head = table.find("thead") or table
    row = head.find("tr")
    return row.find_all("th", recursive=False) if row is not None else []


def table_rows(table, columns):
    """``[(tr, item)]`` of a ``resultTable``: each row as a dict of the ``columns`` (normalized header -> key), "-"
    read as empty; rows with another cell count (details, "Nenhum registro encontrado") are skipped."""
    headers = [_key(clean(cell)) for cell in _headers(table)]
    rows = []
    for row in (table.find("tbody") or table).find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(headers):
            continue
        item = {
            columns[header]: "" if clean(cell) == "-" else clean(cell)
            for header, cell in zip(headers, cells, strict=True)
            if header in columns
        }
        if any(item.values()):
            rows.append((row, item))
    return rows


def parse_movement_intimations(html):
    """A movement's intimações: recipient, deadline, how it was sent, reading date (``leituraAutomatica`` when the
    system read it), decurso, status and the DJEN date. The reader's name is left out."""
    table = legacy.soup(html).find("table", class_="resultTable")
    if table is None:
        raise base.ProjudiParseError("Projudi movement intimações have no result table")
    items = []
    for row, item in table_rows(table, MOVEMENT_INTIMATION_COLUMNS):
        djen = next((DJEN_DATE.search(img["title"]) for img in row.find_all("img", title=DJEN_DATE)), None)
        item["djen"] = djen.group(1) if djen else ""
        item["leituraAutomatica"] = "leitura automática" in clean(row).casefold()
        items.append(item)
    return items


def tab_fields(html):
    """``{label: value}`` of the one process tab a tab POST answers (``div#tabprefixN``)."""
    tab = legacy.soup(html).find(id=re.compile(r"^tabprefix\d+$"))
    return _labels(tab) if tab is not None else {}


def _labels(node):
    fields = {}
    for label in node.select("td.label"):
        value = label.find_next_sibling("td")
        name = clean(label).rstrip(":").strip()
        if value is not None and name and clean(value) and name not in fields and len(fields) < 40:
            fields[name] = clean(value)
    return fields


def parse_appeal_page(html):
    """What a 2º grau ``recurso.do`` page holds besides its header and movements (every tab is on the page): the
    general data (dates, origin, value), the parties by role (names and lawyers only), the recurso's own intimações,
    its sessions (with the judgment result) and its DJEN publications."""
    page = legacy.soup(html)
    general = page.find(id="tabprefix0")
    result = {"fields": _labels(general) if general is not None else {}, "parties": []}
    tables = [(table, {_key(clean(h)) for h in _headers(table)}) for table in page.find_all("table", "resultTable")]
    for key, columns in APPEAL_TABLES.items():
        table = next((table for table, headers in tables if set(columns) <= headers), None)
        result[key] = [item for _row, item in table_rows(table, columns)] if table is not None else []
    parties = page.find(id="tabprefix1")
    for table in parties.find_all("table", class_="resultTable") if parties is not None else []:
        headers = [clean(cell) for cell in _headers(table)]
        if "Nome" not in headers or "Advogados" not in headers:
            continue
        role = next(
            (
                clean(heading)
                for heading in table.find_all_previous(["legend", "h4"])
                if clean(heading).casefold() not in PARTY_SECTIONS
            ),
            "",
        )
        for row in (table.find("tbody") or table).find_all("tr", recursive=False):
            cells = row.find_all("td", recursive=False)
            if len(cells) != len(headers) or not clean(cells[headers.index("Nome")]):
                continue
            lawyers = clean(cells[headers.index("Advogados")])
            result["parties"].append(
                {
                    "role": role,
                    "name": clean(cells[headers.index("Nome")]),
                    "lawyers": "" if lawyers == "Parte sem advogado" else lawyers,
                }
            )
    return result


def parse_parties(html):
    """``[{role, name, lawyers}]`` of the ``tabPartes`` tab. Documents, RG and addresses are left out."""
    tab = legacy.soup(html).find(id="tabprefix2")
    parties = []
    for heading in tab.find_all("h4") if tab is not None else []:
        table = heading.find_next_sibling("table")
        if table is None or "resultTable" not in (table.get("class") or []):
            continue
        for row in table.select("tbody > tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) >= 6 and row.find("img", id=re.compile(r"^icon")):
                lawyers = clean(cells[5])
                parties.append(
                    {
                        "role": clean(heading),
                        "name": clean(cells[1]),
                        "lawyers": "" if lawyers == "Parte sem advogado" else lawyers,
                    }
                )
    return parties


def parse_movement_files(html, sequence):
    """Files of one movement: ``[{id, label, description, signer, name, hash}]`` (``hash`` is the download token)."""
    files = []
    for row in legacy.soup(html).find_all("tr"):
        cells = row.find_all("td", recursive=False)
        link = row.find("a", href=re.compile(r"arquivo\.do\?_tj="))
        if not cells or link is None:
            continue
        label = FILE_LABEL.match(clean(cells[0]))
        token = FILE_LINK.search(legacy.strip_path_params(link["href"]))
        if label is None or token is None or label.group(1) != sequence:
            raise base.ProjudiParseError("TJAM movement file row has an unexpected shape")
        signer = next((clean(c).removeprefix("Ass.:").strip() for c in cells if clean(c).startswith("Ass.:")), "")
        files.append(
            {
                "id": document_id(label.group(1), label.group(2)),
                "label": f"{label.group(1)}.{label.group(2)}",
                "description": label.group(3).strip(),
                "signer": signer,
                "name": clean(link),
                "hash": token.group(1),
            }
        )
    return files


def pending_intimations(html):
    """Process numbers in the desk's intimação agenda, and whether the page lists every entry it counts."""
    tab = legacy.soup(html).find(id="tabprefix1") or legacy.soup(html)
    text = clean(tab)
    numbers = set(re.findall(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}", text))
    counted = RECORDS.search(text)
    if counted is None:
        raise base.ProjudiParseError("TJAM intimação agenda has an unexpected shape")
    return numbers, int(counted.group(1)) <= len(numbers) or int(counted.group(1)) == 0


class TjamAdapter(legacy.LegacyAdapter):
    flavor = "legacy-local"

    def _follow(self, session, config, response):
        return follow_redirects(
            session,
            response,
            check=lambda url: require_url(url, hosts={config.host}, label="Projudi login redirect"),
            rewrite=legacy.strip_path_params,
            impersonate=impersonate_for(config),
        )

    def _state(self, session):
        try:
            return _state.setdefault(session, {})
        except TypeError:  # an object without weak references (test doubles): no cached navigation
            return {}

    def login(self, portal, *, session=None):
        config = portals.projudi(portal)
        username, password = login_credentials(config)  # nothing is requested before the credentials exist
        session = session or requests.Session()
        first = session.get(
            config.url(f"{LOGIN_PATH}?actionType=inicio"),
            impersonate=impersonate_for(config),
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        page = self._follow(session, config, first)
        html = parsers.decode(page.content)
        if legacy.has_human_verification(html):
            raise HumanVerificationRequired("precisa de uma pessoa: o TJAM bloqueou a página (WAF/CAPTCHA)")
        form = legacy.soup(html).find("form", id="formLogin")
        salt = SALT.search(html)
        if page.status_code != 200 or form is None or salt is None:
            raise base.ProjudiParseError("TJAM login page has no login form or salt")
        # The action keeps ``;jsessionid`` and ``_tj`` exactly as the page wrote them; only its target is validated.
        action = urllib.parse.urljoin(page.url, form.get("action") or "")
        require_url(
            legacy.strip_path_params(action),
            hosts={config.host},
            path=f"{config.root}{LOGIN_PATH}",
            label="Projudi login form",
        )
        data = {
            **legacy.hidden_fields(form),
            "login": username,
            "senha": password,
            "tck": login_key(salt.group(1), username),
            "locationGranted": "false",
        }
        response = session.post(
            action, data=data, impersonate=impersonate_for(config), allow_redirects=False, timeout=TIMEOUT
        )
        log_request("POST", legacy.strip_path_params(action), response.status_code)
        result = self._follow(session, config, response) if response.status_code in REDIRECTS else response
        text = parsers.decode(result.content)
        lowered = text.casefold()
        if legacy.has_human_verification(text):
            raise HumanVerificationRequired("precisa de uma pessoa: o TJAM pediu verificação (WAF/CAPTCHA)")
        if any(marker in lowered for marker in REJECTED):
            raise LoginRejected("Projudi did not accept the login and password")
        if ERROR_PAGE in lowered:
            raise RuntimeError("Projudi answered a generic access error to the login")
        if self.refresh(portal, session) is None:
            raise RuntimeError("Projudi login did not reach an authenticated page")
        menu = menu_links(text)
        if menu:
            self._state(session)["menu"] = menu
            self._state(session)["entries"] = menu_entries(text)
        return session

    def refresh(self, portal, session):
        config = portals.projudi(portal)
        try:
            response = session.get(
                config.url(DESK), impersonate=impersonate_for(config), allow_redirects=False, timeout=TIMEOUT
            )
        except RequestException:
            return None
        if response.status_code != 200:
            return None
        return session if is_logged_in_page(parsers.decode(response.content)) else None

    # Reads ------------------------------------------------------------------------------------------------------------

    def _menu(self, session, portal):
        state = self._state(session)
        if not state.get("menu"):
            _url, html = self._get_page(session, portal, portals.projudi(portal).url(POST_LOGON))
            state["menu"] = menu_links(html)
        return state["menu"]

    def _entries(self, session, portal):
        state = self._state(session)
        if not state.get("entries"):
            _url, html = self._get_page(session, portal, portals.projudi(portal).url(POST_LOGON))
            state["entries"] = menu_entries(html)
        return state["entries"]

    def _read_list(self, session, portal, section, label, *, instance="1", max_pages=10):
        """Every page of one desk list, up to ``max_pages``: ``{section, label, instance, total, returned, complete,
        rows}``. Only the menu link and the list's own form are requested."""
        config = portals.projudi(portal)
        path = next((p for s, lbl, p in self._entries(session, portal) if (s, lbl) == (section, label)), None)
        if path is None:
            raise base.ProjudiParseError(f"Projudi menu has no '{section} / {label}' list for this session")
        if urllib.parse.urlsplit(path).path.lstrip("/") not in LIST_PAGES:
            raise base.ProjudiParseError(f"Projudi menu link '{label}' is not a list page")
        _url, html = self._get_page(session, portal, config.url(path))
        page = parse_list_page(html)
        action, fields = list_form(html, config)
        if instance != "1":
            if not any(name == "instancia" for name, _ in fields):
                raise ValueError(f"the '{label}' list has no instance choice")
            fields = [(n, INSTANCES[instance] if n == "instancia" else v) for n, v in fields]
            html = self._post_list(session, portal, action, fields)
            page = parse_list_page(html)
        rows = list(page["rows"])
        size = next((int(v) for n, v in fields if n.endswith("PageSize") and v.isdigit()), 0) or len(rows) or 1
        total = page["total"] or 0
        pages = max(1, math.ceil(total / size))
        for number in range(2, min(pages, max_pages) + 1):
            fields = [(n, str(number) if n.endswith("PageNumber") else v) for n, v in fields]
            rows.extend(parse_list_page(self._post_list(session, portal, action, fields))["rows"])
        return {
            "section": section,
            "label": label,
            "instance": instance,
            "total": page["total"],
            "returned": len(rows),
            "complete": page["total"] is not None and len(rows) == page["total"],
            "pages": pages,
            "rows": rows,
        }

    def _post_list(self, session, portal, action, fields):
        config = portals.projudi(portal)
        response = self.request(session, portal, "POST", action[len(config.base_url) :], data=fields)
        if response.status_code != 200:
            raise RuntimeError(f"Projudi list page failed (HTTP {response.status_code})")
        return parsers.decode(response.content)

    def _awaiting(self, session, portal):
        """Process numbers with an intimação awaiting ciência, and whether that is all of them."""
        response = self.request(session, portal, "POST", DESK, data={"selectedIcon": "tabIntimacoes"})
        return pending_intimations(parsers.decode(response.content))

    def pending_ciencia(self, session, portal, process_number):
        """Whether the desk shows this process with an intimação awaiting reading: opening its files could register it."""
        try:
            numbers, complete = self._awaiting(session, portal)
        except SessionExpired:
            raise
        except (RuntimeError, ValueError, RequestException) as error:
            return {"items": [], "unchecked": f"the desk's pending intimations could not be read ({str(error)[:120]})"}
        items = [{"kind": "intimação aguardando leitura", "process": process_number}] * (process_number in numbers)
        unchecked = None if complete else "the desk's pending intimations could not be read in full"
        return {"items": items, "unchecked": unchecked}

    def list_intimations(self, session, portal, *, lists=None, instances=("1",), max_pages=10):
        """The desk's intimação and citação lists (default: the ones awaiting reading or with a running deadline),
        per instance, without opening any. Rows of ``novas`` await reading: opening them registers the ciência."""
        wanted = list(lists or DEFAULT_INTIMATION_LISTS)
        unknown = [key for key in wanted if key not in INTIMATION_LISTS]
        if unknown:
            raise ValueError(f"unknown TJAM list(s) {unknown}; valid: {', '.join(INTIMATION_LISTS)}")
        result = []
        for key in wanted:
            section, label = INTIMATION_LISTS[key]
            for instance in instances:
                read = self._read_list(session, portal, section, label, instance=instance, max_pages=max_pages)
                for row in read["rows"]:
                    row["cienciaPendente"] = key == "novas"
                    row.update(list_situation(key))
                result.append({"list": key, **read})
        numbers, agenda_complete = self._awaiting(session, portal)
        return {
            "lists": result,
            "awaitingCiencia": {"processNumbers": sorted(numbers), "complete": agenda_complete},
            "complete": all(item["complete"] for item in result) and agenda_complete,
        }

    def list_hearings(self, session, portal, *, situation="aguardando", instances=("1", "2"), max_pages=10):
        """The lawyer's hearings (Audiências / Listagem) per instance: every type and modality, ``aguardando``
        (awaiting) or ``movimentadas`` (held). Only the menu page and its own search form are requested."""
        if situation not in HEARING_SITUATIONS:
            raise ValueError(f"unknown hearing situation {situation!r}; valid: {', '.join(HEARING_SITUATIONS)}")
        config = portals.projudi(portal)
        path = next((p for s, lbl, p in self._entries(session, portal) if (s, lbl) == HEARINGS_MENU), None)
        if path is None or urllib.parse.urlsplit(path).path.lstrip("/") != HEARINGS_PAGE:
            raise base.ProjudiParseError("Projudi menu has no 'Audiências / Listagem' for this session")
        _url, html = self._get_page(session, portal, config.url(path))
        action, fields = hearings_form(html, config)
        groups = []
        for instance in instances:
            fields.update(
                idSituacaoAudiencia=HEARING_SITUATIONS[situation],
                codModalidadeAudienciaFiltro="-1",
                apenasSemLinkAcesso="false",
                segundaInstancia="true" if instance == "2" else "false",
                audienciaPageSize=str(HEARINGS_PAGE_SIZE),
            )
            rows, total = [], 0
            for number in range(1, max_pages + 1):
                fields["audienciaPageNumber"] = str(number)
                page = parse_hearings_page(self._post_list(session, portal, action, list(fields.items())))
                total = page["total"]
                rows.extend(page["rows"])
                if not page["rows"] or len(rows) >= total:
                    break
            rows = rows[:total]
            groups.append(
                {"instance": instance, "total": total, "returned": len(rows), "complete": len(rows) == total}
                | {"pages": math.ceil(total / HEARINGS_PAGE_SIZE), "hearings": rows}
            )
        return {
            "situation": situation,
            "groups": groups,
            "complete": all(group["complete"] for group in groups),
            "note": "The portal's hearing list shows no video link.",
        }

    def list_recent_movements(self, session, portal, *, max_pages=10):
        """The Mesa do advogado's "Últimas movimentações" (both instances), page by page up to ``max_pages``. A page
        that does not start where the last one ended stops the reading (``complete=false``): rows are never guessed."""
        rows, total, window, size = [], 0, "", 0
        for number in range(1, max_pages + 1):
            response = self.request(
                session, portal, "POST", RECENT_MOVEMENTS, data={**RECENT_FIELDS, "pageNumber": str(number)}
            )
            if response.status_code != 200:
                raise RuntimeError(f"Projudi desk movements failed (HTTP {response.status_code})")
            page = parse_recent_movements(parsers.decode(response.content))
            total, window = page["total"], page["window"] or window
            if page["first"] is not None and page["first"] != len(rows) + 1:
                break
            rows.extend(page["rows"])
            size = size or len(page["rows"])
            if not page["rows"] or len(rows) >= total:
                break
        rows = rows[:total]
        return {
            "window": window,
            "total": total,
            "complete": len(rows) == total,
            "pages": math.ceil(total / (size or 1)),
            "items": rows,
        }

    def list_processes(self, session, portal, *, situation="ativos", instances=("1", "2"), max_pages=10):
        """The lawyer's processes (1st instance) and appeals (2nd) in one situation, with the desk's counters."""
        if situation not in PROCESS_LISTS:
            raise ValueError(f"unknown TJAM situation {situation!r}; valid: {', '.join(PROCESS_LISTS)}")
        groups = []
        for instance in instances:
            label = PROCESS_LISTS[situation][int(instance) - 1]
            if label is None:
                continue
            groups.append(
                self._read_list(session, portal, PROCESS_SECTIONS[instance], label, max_pages=max_pages)
                | {"instance": instance}
            )
        _url, desk = self._get_page(session, portal, portals.projudi(portal).url(DESK))
        for group in groups:
            group["processes"] = group.pop("rows")
        return {
            "situation": situation,
            "groups": groups,
            "deskCounts": desk_counts(desk),
            "complete": all(group["complete"] for group in groups),
        }

    def open_process(self, session, portal, process_number):
        """A 1º grau process (``processo.do``) or a 2º grau one (``recurso.do``): a number with the origin 0000 is
        searched at the 2º grau first, any other at the 1º grau first, and a number one search does not find is looked
        up in the other (the desk lists name both kinds)."""
        searches = [self._open_first, self._open_appeal]
        if APPEAL_NUMBER.fullmatch(process_number):
            searches.reverse()
        try:
            return searches[0](session, portal, process_number)
        except NotFoundError as missing:
            try:
                return searches[1](session, portal, process_number)
            except NotFoundError:
                raise missing from None

    def _search(self, session, portal, menu_label, fields):
        """``(result page, result url)`` of the menu search ``menu_label`` posted with ``fields``."""
        config = portals.projudi(portal)
        path = self._menu(session, portal).get(menu_label)
        if not path:
            missing = NotFoundError if menu_label == APPEAL_SEARCH_MENU else base.ProjudiParseError
            raise missing(f"Projudi menu has no '{menu_label}' search for this session")
        url, html = self._get_page(session, portal, config.url(path))
        form = legacy.soup(html).find("form", attrs={"name": SEARCH_FORM})
        if form is None:
            raise base.ProjudiParseError("Projudi search page has no process search form")
        action = legacy.strip_path_params(urllib.parse.urljoin(url, form.get("action") or ""))
        base.require_portal_url(config, action)
        data = {**legacy.hidden_fields(form), "filtroAdvogado": "qualquerAdvogado", **fields}
        response = self.request(session, portal, "POST", action[len(config.base_url) :], data=data)
        if response.status_code != 200:
            raise RuntimeError(f"Projudi process search failed (HTTP {response.status_code})")
        return parsers.decode(response.content), response.url or action

    def _found(self, portal, result, result_url, process_number, page):
        """The result's link to ``page`` whose text is the number (a recurso's adds its class, "... AI")."""
        config = portals.projudi(portal)
        link = next(
            (
                link
                for text, link in legacy.page_links(result, result_url)
                if (text == process_number or text.startswith(process_number + " "))
                and urllib.parse.urlsplit(link).path == f"{config.root}{page}"
            ),
            None,
        )
        if link is None:
            raise NotFoundError("Process not found or not accessible to this account")
        return link

    def _open_first(self, session, portal, process_number):
        result, url = self._search(
            session,
            portal,
            SEARCH_MENU,
            {"numeroProcesso": re.sub(r"\D", "", process_number), "flagNumeroProcessoUnico": "true"},
        )
        page_url, page = self._get_page(
            session, portal, self._found(portal, result, url, process_number, "processo.do")
        )
        process, files = parse_process_page(page, process_number)
        process["instance"] = "1"
        process["parties"] = self._parties(session, portal, page_url, page)
        self._state(session)["process"] = {
            "number": process_number,
            "files": files,
            "intimacoes": intimation_sources(page),
            "page": (page_url, page),
        }
        return process

    def _open_appeal(self, session, portal, process_number):
        """A 2º grau process through the "Processos 2º Grau" search: its ``recurso.do`` page has every tab."""
        result, url = self._search(
            session,
            portal,
            APPEAL_SEARCH_MENU,
            {"numeroRecurso": re.sub(r"\D", "", process_number), "opcao": "ambos", "tipoCompetencia": ""},
        )
        page_url, page = self._get_page(session, portal, self._found(portal, result, url, process_number, APPEAL_PAGE))
        process, files = parse_process_page(page, process_number)
        appeal = parse_appeal_page(page)
        for name, value in appeal.pop("fields").items():
            process["fields"].setdefault(name, value)
        process.update(instance="2", **appeal)
        self._state(session)["process"] = {
            "number": process_number,
            "files": files,
            "intimacoes": intimation_sources(page),
            "page": None,
        }
        return process

    def process_details(self, session, portal, process, *, intimations=True):
        """What ``projudi_get_process`` adds to the opened process: the 1º grau "Dados do Processo" tab (valor da
        causa, situação, trânsito em julgado...) into ``fields`` and "Dados Adicionais" as ``additionalData`` (a 2º
        grau page already has its data), and, with ``intimations``, each movement's intimações. Tabs are best effort."""
        state = self._process_files(session)
        if state.get("page"):
            page_url, page = state["page"]
            for name, value in self._tab(session, portal, page_url, page, "tabDadosProcesso").items():
                process["fields"].setdefault(name, value)
            additional = self._tab(session, portal, page_url, page, "tabDadosAdicionais")
            if additional:
                process["additionalData"] = additional
        if intimations:
            for movement in process["movements"]:
                path = state.get("intimacoes", {}).get(movement.get("movementId"))
                if path:
                    movement["intimacoes"] = self.movement_intimations(session, portal, path)
        return process

    def _tab(self, session, portal, page_url, page, tab):
        """``{label: value}`` of one tab of the process page: its form posted with ``selectedIcon`` (navigation)."""
        config = portals.projudi(portal)
        form = legacy.soup(page).find("form", id="processoForm")
        if form is None:
            return {}
        action = legacy.strip_path_params(urllib.parse.urljoin(page_url, form.get("action") or ""))
        base.require_portal_url(config, action)
        fields = {**legacy.hidden_fields(form), "selectedIcon": tab}
        response = self.request(session, portal, "POST", action[len(config.base_url) :], data=fields)
        return tab_fields(parsers.decode(response.content)) if response.status_code == 200 else {}

    def movement_intimations(self, session, portal, path):
        """One movement's intimações (``movimentacao.do``, a list with no action; see ``INTIMATIONS_SCRIPT``)."""
        if urllib.parse.urlsplit(path).path != f"{portals.projudi(portal).root}movimentacao.do":
            raise base.ProjudiParseError("Projudi movement intimações address is not movimentacao.do")
        response = self.request(
            session, portal, "POST", path.removeprefix(portals.projudi(portal).root), data={"tipoLayout": "1"}
        )
        if response.status_code != 200:
            raise RuntimeError(f"Projudi movement intimações failed (HTTP {response.status_code})")
        return parse_movement_intimations(parsers.decode(response.content))

    def _parties(self, session, portal, page_url, page):
        """The parties tab: the process form posted with ``selectedIcon=tabPartes``. Best effort: [] when it differs."""
        config = portals.projudi(portal)
        form = legacy.soup(page).find("form", id="processoForm")
        if form is None:
            return []
        action = legacy.strip_path_params(urllib.parse.urljoin(page_url, form.get("action") or ""))
        base.require_portal_url(config, action)
        fields = {**legacy.hidden_fields(form), "selectedIcon": "tabPartes"}
        response = self.request(session, portal, "POST", action[len(config.base_url) :], data=fields)
        return parse_parties(parsers.decode(response.content)) if response.status_code == 200 else []

    def _process_files(self, session):
        process = self._state(session).get("process")
        if not process:
            raise base.ProjudiParseError("No TJAM process is open in this session")
        return process

    def movement_files(self, session, portal, movement_id):
        path = self._process_files(session)["files"].get(str(movement_id))
        if path is None:
            return []
        response = self.request(
            session, portal, "POST", path.removeprefix(portals.projudi(portal).root), data={"tipoLayout": "1"}
        )
        if response.status_code != 200:
            raise RuntimeError(f"Projudi movement files failed (HTTP {response.status_code})")
        return parse_movement_files(parsers.decode(response.content), str(movement_id))

    def fetch_index(self, session, portal):
        """One entry per movement with files, newest first, as the page lists them (one POST per movement)."""
        files = self._process_files(session)["files"]
        return [
            {
                "title": sequence,
                "complement": "",
                "movementId": sequence,
                "files": self.movement_files(session, portal, sequence),
            }
            for sequence in files
        ]

    def align_index(self, index, movements):
        by_movement = {entry["movementId"]: entry["files"] for entry in index}
        return [{**movement, "files": by_movement.get(movement["movementId"], [])} for movement in movements]

    def download_url(self, portal, document_id, hash_value):
        if not TOKEN.fullmatch(hash_value or ""):
            raise ValueError("Invalid Projudi file token")
        return portals.projudi(portal).url(f"arquivo.do?_tj={hash_value}")

    def download(self, session, portal, document_id, hash_value):
        """A file. The ciência of the process is checked once per call, before it is opened (``pending_ciencia``)."""
        content, kind = base.Adapter.download(self, session, portal, document_id, hash_value)
        if (
            content is not None
            and not content.lstrip().startswith(b"%PDF-")
            and legacy.session_expired(parsers.decode(content))
        ):
            raise base.ProjudiSessionExpired("Projudi session expired")
        return content, kind


ADAPTER = TjamAdapter()
