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

This module is the flow (login, menu, lists, process search and files); ``tjam_parsers`` reads the desk and its lists
and ``tjam_documents`` the process pages and the movement files.
"""

import hashlib
import html as entities
import math
import re
import urllib.parse
import weakref
from typing import cast

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.connectors.projudi import base, legacy, parsers
from jurisync.connectors.projudi.legacy import HumanVerificationRequired
from jurisync.connectors.projudi.tjam_documents import (
    TOKEN,
    intimation_sources,
    parse_appeal_page,
    parse_movement_files,
    parse_movement_intimations,
    parse_parties,
    parse_process_page,
    tab_fields,
)
from jurisync.connectors.projudi.tjam_parsers import (
    DEFAULT_INTIMATION_LISTS,
    HEARING_SITUATIONS,
    HEARINGS_MENU,
    HEARINGS_PAGE,
    HEARINGS_PAGE_SIZE,
    INSTANCES,
    INTIMATION_LISTS,
    LIST_PAGES,
    PROCESS_LISTS,
    PROCESS_SECTIONS,
    RECENT_FIELDS,
    RECENT_MOVEMENTS,
    desk_counts,
    hearings_form,
    list_form,
    list_situation,
    parse_hearings_page,
    parse_list_page,
    parse_recent_movements,
    pending_intimations,
)
from jurisync.core.http import REDIRECTS, TIMEOUT, impersonate_for, log_request, require_url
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


MENU_ENTRY = re.compile(r'add_menu\(\s*"([^"]*)"\s*(?:,\s*"(/[^"]+)")?')


class NotFoundError(ValueError):
    """The search did not find the process (or the session has no such search)."""


# Per-session navigation state (menu tokens, the process last opened): Projudi keeps the "current process" on its side.
_state = weakref.WeakKeyDictionary()


def _login(value):
    username = "".join(value.split())
    return re.sub(r"\D", "", username) if re.fullmatch(r"[\d.\-/]+", username) else username


def login_credentials(config):
    """``(login, password)``: a ``UF000`` login or a CPF/CNPJ. Raises before any request when one is missing."""
    username, password = legacy.require_credentials(config, _login)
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


class TjamAdapter(legacy.LegacyAdapter):
    flavor = "legacy-local"
    refresh_path = DESK

    def logged_in(self, html):
        return is_logged_in_page(html)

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
        action = urllib.parse.urljoin(page.url, cast(str, form.get("action") or ""))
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

    # Reads ------------------------------------------------------------------------------------------------------------

    def _menu(self, session, portal):
        state = self._state(session)
        if not state.get("menu"):
            _url, html = self._load_page(session, portal, portals.projudi(portal).url(POST_LOGON))
            state["menu"] = menu_links(html)
        return state["menu"]

    def _entries(self, session, portal):
        state = self._state(session)
        if not state.get("entries"):
            _url, html = self._load_page(session, portal, portals.projudi(portal).url(POST_LOGON))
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
        _url, html = self._load_page(session, portal, config.url(path))
        page = parse_list_page(html)
        action, fields = list_form(html, config)
        if instance != "1":
            if not any(name == "instancia" for name, _ in fields):
                raise ValueError(f"the '{label}' list has no instance choice")
            fields = [(n, INSTANCES[instance] if n == "instancia" else v) for n, v in fields]
            _url, html = self._load_page(session, portal, action, "POST", "list page", data=fields)
            page = parse_list_page(html)
        rows = list(page["rows"])
        size = next((int(v) for n, v in fields if n.endswith("PageSize") and v.isdigit()), 0) or len(rows) or 1
        total = page["total"] or 0
        pages = max(1, math.ceil(total / size))
        for number in range(2, min(pages, max_pages) + 1):
            fields = [(n, str(number) if n.endswith("PageNumber") else v) for n, v in fields]
            _url, html = self._load_page(session, portal, action, "POST", "list page", data=fields)
            rows.extend(parse_list_page(html)["rows"])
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
        _url, html = self._load_page(session, portal, config.url(path))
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
                _url, html = self._load_page(session, portal, action, "POST", "list page", data=list(fields.items()))
                page = parse_hearings_page(html)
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
            page = parse_recent_movements(parsers.decode(base.ok(response, "desk movements").content))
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
        _url, desk = self._load_page(session, portal, portals.projudi(portal).url(DESK))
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
        url, html = self._load_page(session, portal, config.url(path))
        form = legacy.soup(html).find("form", attrs={"name": SEARCH_FORM})
        if form is None:
            raise base.ProjudiParseError("Projudi search page has no process search form")
        action = legacy.strip_path_params(urllib.parse.urljoin(url, cast(str, form.get("action") or "")))
        data = {**legacy.hidden_fields(form), "filtroAdvogado": "qualquerAdvogado", **fields}
        result_url, result = self._load_page(session, portal, action, "POST", "process search", data=data)
        return result, result_url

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
        page_url, page = self._load_page(
            session, portal, self._found(portal, result, url, process_number, "processo.do")
        )
        process, files = parse_process_page(page, process_number)
        process["instance"] = "1"
        process["parties"] = self._tab(session, portal, page_url, page, "tabPartes", parse_parties) or []
        self._opened(session, process_number, files, page, (page_url, page))
        return process

    def _open_appeal(self, session, portal, process_number):
        """A 2º grau process through the "Processos 2º Grau" search: its ``recurso.do`` page has every tab."""
        result, url = self._search(
            session,
            portal,
            APPEAL_SEARCH_MENU,
            {"numeroRecurso": re.sub(r"\D", "", process_number), "opcao": "ambos", "tipoCompetencia": ""},
        )
        page_url, page = self._load_page(session, portal, self._found(portal, result, url, process_number, APPEAL_PAGE))
        process, files = parse_process_page(page, process_number)
        appeal = parse_appeal_page(page)
        for name, value in appeal.pop("fields").items():
            process["fields"].setdefault(name, value)
        process.update(instance="2", **appeal)
        self._opened(session, process_number, files, page, None)
        return process

    def _opened(self, session, process_number, files, page, tabs):
        """Keep the opened process: its file and intimação addresses and, for a 1º grau page, its tabs' page."""
        self._state(session)["process"] = {
            "number": process_number,
            "files": files,
            "intimacoes": intimation_sources(page),
            "page": tabs,
        }

    def process_details(self, session, portal, process, *, intimations=True):
        """What ``projudi_get_process`` adds to the opened process: the 1º grau "Dados do Processo" tab (valor da
        causa, situação, trânsito em julgado...) into ``fields`` and "Dados Adicionais" as ``additionalData`` (a 2º
        grau page already has its data), and, with ``intimations``, each movement's intimações. Tabs are best effort."""
        state = self._process_files(session)
        if state.get("page"):
            page_url, page = state["page"]
            for name, value in (self._tab(session, portal, page_url, page, "tabDadosProcesso") or {}).items():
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

    def _tab(self, session, portal, page_url, page, tab, parse=tab_fields):
        """``parse`` of one tab of the process page: its form posted with ``selectedIcon`` (navigation). Best effort:
        None when the page has no such form or the portal does not answer 200."""
        config = portals.projudi(portal)
        form = legacy.soup(page).find("form", id="processoForm")
        if form is None:
            return None
        action = legacy.strip_path_params(urllib.parse.urljoin(page_url, cast(str, form.get("action") or "")))
        base.require_portal_url(config, action)
        fields = {**legacy.hidden_fields(form), "selectedIcon": tab}
        response = self.request(session, portal, "POST", action[len(config.base_url) :], data=fields)
        return parse(parsers.decode(response.content)) if response.status_code == 200 else None

    def movement_intimations(self, session, portal, path):
        """One movement's intimações (``movimentacao.do``, a list with no action; see ``INTIMATIONS_SCRIPT``)."""
        if urllib.parse.urlsplit(path).path != f"{portals.projudi(portal).root}movimentacao.do":
            raise base.ProjudiParseError("Projudi movement intimações address is not movimentacao.do")
        response = self.request(
            session, portal, "POST", path.removeprefix(portals.projudi(portal).root), data={"tipoLayout": "1"}
        )
        return parse_movement_intimations(parsers.decode(base.ok(response, "movement intimações").content))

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
        return parse_movement_files(parsers.decode(base.ok(response, "movement files").content), str(movement_id))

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
