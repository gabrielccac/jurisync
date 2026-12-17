"""An offline PJe that speaks the draft pages' JSF/A4J protocol, for the filing adapter's tests.

Its pages follow the TRF5 1G draft pages as captured (12/2026, read-only, anonymized): Não Protocolados lists the
account's drafts on the GET, 20 per page, with no count and a page slider after the grid; each row's only link carries
the ``ca`` token and the ID is not shown as text; the draft page never names its ``idProcesso``; party grids and the
Informativo have their real columns; answers are ISO-8859-1.

It is strict where the real portal may be lenient: every postback must carry the ViewState of the last answer (an older
one gets HTTP 500 and is counted in ``stale``), a session can expire in the middle of a phase (the login page comes
back), an answer can be lost after PJe acted on the request, and the Não Protocolados and document grids can be paged.

Every person, CPF, CNPJ and file here is invented.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from html import escape
from types import SimpleNamespace
from urllib.parse import parse_qs, parse_qsl, urlsplit

from jurisync.portals import Portal

NO = "org.jboss.seam.ui.NoSelectionConverter.noSelectionValue"
TYPES = ("Petição inicial", "Documento Comprobatório", "Procuração", "Outros Documentos")
PRIORITIES = ("Idoso(a)", "Juízo 100% Digital", "Pessoa com deficiência")
ROLES = ("FISCAL DA LEI", "ÓRGÃO DE CUMPRIMENTO")
REPRESENTATIVE_TYPES = ("ADVOGADO", "PROCURADOR", "CURADOR", "REPRESENTANTE", "TUTOR")
AREAS = ("DIREITO PREVIDENCIÁRIO", "DIREITO CIVIL")
JURISDICTIONS = ("Cidade Fictícia", "Outra Cidade")
CLASSES = ("PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)", "PROCEDIMENTO COMUM CÍVEL (7)")
MS_CLASS = "MANDADO DE SEGURANÇA CÍVEL (120)"
MS_ROLES = {"ativo": "IMPETRANTE", "passivo": "IMPETRADO"}


def digits(value):
    return re.sub(r"\D", "", value or "")


def cpf_text(value):
    d = digits(value)
    return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"


def cnpj_text(value):
    d = digits(value)
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"


def a4j(key, form="f", extra=""):
    return f"A4J.AJAX.Submit('{form}',event,{{'similarityGroupingId':'{key}','containerId':'_viewRoot'{extra}}})"


def option_list(labels, selected=None, *, exclude=()):
    options = [f'<option value="{NO}">Selecione</option>']
    for index, label in enumerate(labels):
        if label in exclude:
            continue
        mark = " selected" if label == selected else ""
        options.append(f'<option value="v{index}"{mark}>{label}</option>')
    return "".join(options)


@dataclass
class Person:
    name: str
    cpf: str
    addresses: list = field(default_factory=list)  # [{"cep", "numero"}]
    profile: dict = field(default_factory=dict)
    contacts: list = field(default_factory=list)
    identification: list = field(default_factory=list)


@dataclass
class Draft:
    id: str
    subjects: list = field(default_factory=list)
    active: list = field(default_factory=list)  # {"kind": "author"|"attorney", "name", "cpf", "address", "oab"}
    passive: list = field(default_factory=list)  # {"name", "cnpj"}
    others: list = field(default_factory=list)  # {"name", "cnpj", "role"}
    legal_aid: str = "false"
    injunction: str = "false"
    claim: str = ""
    priorities: list = field(default_factory=list)
    secret: str = "false"  # segredo de justiça, saved by its own form (frmSegredoSig)
    conflict: str | None = None
    documents: list = field(default_factory=list)  # {"name", "type", "description", "content"}
    main_name: str = ""
    classification: dict = field(default_factory=dict)  # labels chosen at Incluir

    @property
    def token(self):
        """What only the portal's own links carry: a URL built from the ID alone does not open this draft."""
        return f"ca{int(self.id) * 7919 % 100003:05d}"


class FakePortal:
    """The server: drafts, registries and faults shared by every session (login) of the tests."""

    def __init__(self, portal: Portal):
        self.portal = portal
        self.root = portal.root
        self.drafts: dict[str, Draft] = {}
        self.next_id = 9000
        self.people: dict[str, Person] = {}
        self.lawyer_social = {}
        self.source_lawyers = {}
        self.lawyers: dict[str, tuple[str, str]] = {}  # cpf -> (name, "OAB UF123")
        self.bodies: list[tuple[str, str]] = []  # (name, cnpj)
        self.authorities = ("VICE DA AUTORIDADE FICTÍCIA", "AUTORIDADE FICTÍCIA")
        self.authority_asks_address = False
        self.subjects: dict[str, str] = {}  # code -> full path
        self.ceps: set[str] = set()
        self.stale = 0
        self.created = 0
        self.removed: list[str] = []
        self.requests: list[tuple[str, str, str | None]] = []  # (method, path, action)
        self.faults: list[dict] = []
        self._page_size = 20
        self.document_page_size = 0  # 0: never paged
        self.refuse_bytes: set[str] = set()
        self.sessions = []
        self.urls: list[str] = []
        self.pending_row_override = None  # callable(draft, row_html) -> row_html, to break a row on purpose
        self.pending_extra_rows = ""  # raw <tr> rows added to every results page (an unreadable row, say)
        self.pending_count_shown = True
        self.pending_duplicates: set[str] = set()  # draft IDs listed twice
        self.remove_noop = False  # the Remover answers but removes nothing
        self.removed_draft_shell = False  # a removed draft's link returns HTML without the editor (TRF1 1G)
        self.filter_ignored = False  # the search answers with a message and the unfiltered listing
        self.first_page_shown = 1  # the page a new search answers with (a portal that does not start at 1)
        self.hide_slider = False  # results answered with no page slider at all
        self.stateless_pending = False  # Não Protocolados answers carry no ViewState (the old one stays valid)
        self.location_without_token = False  # Incluir answers with a link that has no ca token
        self.silent_unsaved_rows: list[str] = []  # a row save that answers 200, no message, and keeps nothing; once
        self.after_remove = None  # called after each Remover (to change how the next pages look)
        self.remove_posts: list[dict] = []  # firstResult/page/position of each Remover received
        self.document_extra_rows = ""  # raw <tr> rows added to the Informativo grid
        self.subject_extra_rows = ""  # raw <tr> rows added to the draft's subject grid
        self.subject_nodes: set[str] = set()
        self.subject_page_size = 50
        self.digest_is_sha1 = False  # numeroDocumento = SHA-1 of the bytes (a meaning not confirmed on TRF5)
        self.invalid_rows: list[str] = []  # a row save whose file name has one of these answers 200 with an error, once
        # (name, cpf, "OAB UF123"): the lawyer whose A1 logged in, whom PJe adds to the active pole with the author
        self.certificate_holder: tuple[str, str, str] | None = None
        self.opens_by_id = False  # update.seam opens a draft from its idProcesso alone, in any session
        # How each new session says it logged in (``auth.record``): its method and, for an A1, the holder's CPF.
        self.login_method = "certificate_totp"
        self.login_holder: str | None = None
        self.body_page_size = 0  # public-body lookup results per page (0: one page)
        self.passive_role = "RÉU"  # the role PJe gives a body added to the passive pole
        self.incluir_header = None  # callable(location) -> the Location header Incluir answers with (to break it)
        self.incluir_body_extra = ""  # raw HTML added to Incluir's answer
        self.hide_saved_upload_rows = False  # the upload area omits the rows of the supporting PDFs already saved
        self.body_result_extra = ""  # raw <tr> rows added to every public-body result page ("{grid}": its id)
        self.body_selection_shows = None  # callable(cnpj) -> the CNPJ the selection shows (another, to break it)
        self.names_draft_id = False  # the draft page names its idProcesso (TRF5 1G does not)

    @property
    def pending_page_size(self):
        return self._page_size

    @pending_page_size.setter
    def pending_page_size(self, size):
        """A portal whose Não Protocolados pages hold ``size`` rows: its profile, if it has one, says the same."""
        from dataclasses import replace

        from jurisync.connectors.pje.filing import profiles

        self._page_size = size
        if self.portal.key in profiles.PROFILES:
            profiles.PROFILES[self.portal.key] = replace(profiles.PROFILES[self.portal.key], page_capacity=size)

    def session(self):
        from jurisync.connectors.pje.auth.record import record

        session = FakeSession(self)
        if self.login_method is not None:  # None: a session restored from the cache records no login
            record(session, self.login_method, self.login_holder)
        self.sessions.append(session)
        return session

    def fault(self, action, mode="lose_after", times=1):
        """``lose_after``: PJe acts, the answer is lost; ``expire``: the session goes back to the login page."""
        self.faults.append({"action": action, "mode": mode, "times": times})

    def take_fault(self, action):
        for fault in self.faults:
            if fault["times"] > 0 and action.startswith(fault["action"]):
                fault["times"] -= 1
                return fault["mode"]
        return None

    def new_draft(self):
        self.next_id += 1
        self.created += 1
        draft = Draft(str(self.next_id))
        self.drafts[draft.id] = draft
        return draft

    def author_of(self, draft):
        return next((party for party in draft.active if party["kind"] == "author"), None)

    def writes(self):
        return [action for method, _, action in self.requests if method == "WRITE"]


class FakeSession:
    """One login: the ViewState chain, the open draft and whatever modal the last action opened."""

    def __init__(self, server: FakePortal):
        self.server = server
        self.counter = 0
        self.state = None
        self.expired = False
        self.draft_id = None
        self.modal = None
        self.ctx = {}  # what the open modal is about (cpf, pending address, chosen body...)
        self.rows = {}  # upload rows registered in this page session
        self.pending_main = None
        self.doc_mode = "PDF"
        self.search = None
        self.page, self.page_rows = 1, []
        self.filter = ("", "")
        self.tab = None
        self.closed = False

    def close(self):
        self.closed = True

    # -- plumbing ------------------------------------------------------------------------------------------------

    def _new_state(self):
        self.counter += 1
        self.state = f"s{self.counter}"
        return self.state

    def _reply(self, url, body, *, status=200, state=True):
        if state:
            body = body + f'<input type="hidden" name="javax.faces.ViewState" value="{self._new_state()}"/>'
        html = f"<html><body>{body}</body></html>"
        return SimpleNamespace(
            status_code=status,
            url=url,
            content=html.encode("iso-8859-1", errors="xmlcharrefreplace"),
            text=html,
            headers={"Content-Type": "text/html; charset=ISO-8859-1"},
        )

    def _login_page(self, url):
        return self._reply(url, '<form id="loginform"><input name="username"/></form>', state=False)

    def _path(self, url):
        return urlsplit(url).path.removeprefix(self.server.root)

    def get(self, url, **kwargs):
        self.server.urls.append(url)
        path = self._path(url)
        self.server.requests.append(("GET", path, None))
        if self.expired:
            return self._login_page(url)
        self.modal, self.ctx, self.rows, self.tab = None, {}, {}, None
        self.doc_mode = "PDF"
        if path == "Processo/cadastrar.seam":
            return self._reply(url, self._register_page())
        if path == "Processo/update.seam":
            query = parse_qs(urlsplit(url).query)
            ids, tokens = query.get("idProcesso", []), query.get("ca", [])
            if ids and ids[0] in self.server.removed:
                if self.server.removed_draft_shell:
                    action = f"{self.server.root}Processo/update.seam"
                    return self._reply(url, f'<form id="menu" action="{action}"></form><p>Dados do processo</p>')
                # A removed draft's own link lands on the portal's error page.
                answer = self._reply(url, "", status=302, state=False)
                answer.headers["Location"] = f"{self.server.root}error.seam"
                return answer
            draft = self.server.drafts.get(ids[0]) if ids else None
            # The tab the page shows first: "assunto" unless the link names another (Não Protocolados: tab=form).
            self.tab = query.get("tab", ["assunto"])[0]
            if draft is None or (tokens != [draft.token] and not self.server.opens_by_id):
                # Without the portal's own link the page shows whatever the conversation had open, or nothing.
                if self.draft_id in self.server.drafts:
                    return self._reply(url, self._draft_page())
                return self._reply(url, "<p>Acesso negado</p>")
            self.draft_id = ids[0]
            return self._reply(url, self._draft_page())
        if path == "Processo/ConsultaProcessoNaoProtocolado/listView.seam":
            self.filter = ("", "")
            self.search = list(self.server.drafts.values())  # the GET already lists every draft of the account
            return self._render_search(url, 1, post=False)
        return self._reply(url, "", status=404)

    def post(self, url, data=None, headers=None, **kwargs):
        self.server.urls.append(url)
        path = self._path(url)
        content_type = (headers or {}).get("Content-Type", "")
        if content_type.startswith("multipart/form-data"):
            fields, files = self._multipart(data, content_type)
        else:
            pairs = parse_qsl(data or "", keep_blank_values=True)
            fields, files = dict(pairs), {}
            links = [
                value for name, value in pairs if name == "formInserirRepresentanteProcesso:checkTipoRepresentacao"
            ]
            if links:
                fields["formInserirRepresentanteProcesso:checkTipoRepresentacao"] = links
        if self.expired:
            self.server.requests.append(("POST", path, "expired"))
            return self._login_page(url)
        if fields.get("javax.faces.ViewState") != self.state:
            self.server.stale += 1
            self.server.requests.append(("POST", path, "stale"))
            return self._reply(url, "<p>View expired</p>", status=500, state=False)
        action = "act:w_main_bytes" if files and path == "Processo/update.seam" else self._action(path, fields)
        mode = self.server.take_fault(action)
        if mode == "expire":
            self.expired = True
            self.server.requests.append(("POST", path, "expired"))
            return self._login_page(url)
        if mode == "drop_before":
            raise TimeoutError("Operation timed out")
        handler = self._dispatch(path, action)
        writes = handler.__name__.startswith("w_")
        self.server.requests.append(("WRITE" if writes else "POST", path, action))
        reply = handler(url, fields, files, action)
        if mode == "lose_after":
            raise TimeoutError("Operation timed out")
        return reply

    @staticmethod
    def _multipart(data, content_type):
        boundary = content_type.split("boundary=", 1)[1].encode()
        fields, files = {}, {}
        for part in bytes(data).split(b"--" + boundary):
            if b"\r\n\r\n" not in part:
                continue
            head, value = part.split(b"\r\n\r\n", 1)
            value = value.removesuffix(b"\r\n")
            name = re.search(rb'name="([^"]+)"', head)
            filename = re.search(rb'filename="([^"]+)"', head)
            if name is None:
                continue
            if filename:
                files[name.group(1).decode()] = (filename.group(1).decode(), value)
            else:
                fields[name.group(1).decode("utf-8", "replace")] = value.decode("utf-8", "replace")
        return fields, files

    SPECIAL = {
        "supResetarVincRepPA": "act:r_rep_open",
        "supResetarVincPartePP": "act:r_body_open_passive",
        "supResetarVincParteOP": "act:r_body_open_other",
        "uploadDocumentoPrincipalDecoration:j_id101": "act:r_upload_complete",
        "j_id202": "act:w_main_save",
        "processoTrfForm:incluiProcessoButton": "act:w_incluir",
        "jsonProcessoDocumento": "act:w_register_rows",
        "carregaProtocolarDocumentoBean": "act:w_main_meta",
    }
    TABS = ("assunto", "tabPartes", "novoAnexo", "informativo", "processoPrioridadeProcesso", "form")

    @classmethod
    def _action(cls, path, fields):
        if path == "seam/resource/upload":
            return "act:w_upload_bytes"
        if fields.get("_richfaces_file_upload_action") == "progress":
            return "act:r_progress"
        # An A4J action is posted as {id: id}; a field that merely mentions an action id is not one.
        for key, value in fields.items():
            if value == key and (key.startswith("act:") or ":act:" in key):
                return key[key.index("act:") :]
        for key, action in cls.SPECIAL.items():
            if any(name == key or name.endswith(":" + key) for name in fields):
                return action
        for tab in cls.TABS:
            if tab in fields:
                return "act:r_tab"
        return "act:r_unknown"

    def _dispatch(self, path, action):
        return getattr(self, action.split(":")[1], self.r_unknown)

    def r_rep_open(self, url, fields, files, action):
        self.modal, self.ctx = "rep_type", {}
        return self._page(url)

    def r_body_open_passive(self, url, fields, files, action):
        modal = "party_role" if self.draft.classification.get("judicialClass") == MS_CLASS else "body_lookup"
        self.modal, self.ctx = modal, {"role": None, "pole": "passivo"}
        return self._page(url)

    def r_body_open_other(self, url, fields, files, action):
        self.modal, self.ctx = "role", {}
        return self._page(url)

    def r_upload_complete(self, url, fields, files, action):
        return self._reply(url, '<span id="org.ajax4jsf.oncomplete">gravarDocumentoPdf();</span>')

    def r_unknown(self, url, fields, files, action):
        return self._reply(url, "<p>Ação desconhecida</p>", status=500, state=False)

    @property
    def draft(self) -> Draft:
        return self.server.drafts[self.draft_id]

    # -- registration --------------------------------------------------------------------------------------------

    def _register_page(self):
        combos = (("areaDireitoCombo", AREAS), ("jurisdicaoCombo", JURISDICTIONS), ("classeJudicialCombo", CLASSES))
        selects = "".join(
            f'<select name="processoTrfForm:{name}" onchange="{a4j("act:r_combo:" + name)}">{option_list(labels)}</select>'
            for name, labels in combos
        )
        return (
            f'<form id="processoTrfForm">{selects}'
            '<input type="submit" name="processoTrfForm:incluiProcessoButton" value="Incluir"/></form>'
        )

    def r_combo(self, url, fields, files, action):
        return self._reply(url, self._register_page())

    def w_incluir(self, url, fields, files, action):
        draft = self.server.new_draft()
        for name, labels in (("area", AREAS), ("jurisdiction", JURISDICTIONS), ("judicialClass", CLASSES)):
            combo = {
                "area": "areaDireitoCombo",
                "jurisdiction": "jurisdicaoCombo",
                "judicialClass": "classeJudicialCombo",
            }
            value = fields.get(f"processoTrfForm:{combo[name]}", "")
            draft.classification[name] = labels[int(value[1:])] if value.startswith("v") else None
        location = f"{self.server.root}Processo/update.seam?idProcesso={draft.id}&id={draft.id}&ca={draft.token}"
        if self.server.location_without_token:
            location = f"{self.server.root}Processo/update.seam?idProcesso={draft.id}&id={draft.id}"
        body = f'<meta name="Ajax-Response" content="redirect"/><meta name="Location" content="{location}"/>'
        answer = self._reply(url, body + self.server.incluir_body_extra, state=False)
        # As TRF5 answers (live run, 12/2026): A4J's redirect is a 200 that also names the page in its headers.
        header = self.server.incluir_header(location) if self.server.incluir_header else location
        answer.headers.update({"Ajax-Response": "redirect", "Location": header})
        return answer

    # -- the draft page ------------------------------------------------------------------------------------------

    def _identity_html(self):
        draft = self.draft
        if self.tab != "form":
            return ""  # the "Dados iniciais" tab; the page never names the draft's idProcesso
        action = f"{self.server.root}Processo/update.seam"
        combos = (
            ("areaDireitoCombo", AREAS, "area"),
            ("jurisdicaoCombo", JURISDICTIONS, "jurisdiction"),
            ("classeJudicialCombo", CLASSES, "judicialClass"),
        )
        selects = "".join(
            f'<select name="dadosIniciais:{name}" disabled="disabled">'
            f"{option_list(labels, draft.classification.get(key))}</select>"
            for name, labels, key in combos
        )
        return f'<form id="dadosIniciais" action="{action}">{selects}</form>'

    def _draft_page(self):
        named = (
            f'<input type="hidden" name="dadosIniciais:idProcesso" value="{self.draft.id}"/>'
            if self.server.names_draft_id
            else ""
        )
        return "".join(
            (
                named,
                self._identity_html(),
                self._subjects_html(),
                self._parties_html(),
                self._characteristics_html(),
                self._upload_html(),
                self._documents_html(),
                self._conflict_html(),
                self._modal_html(),
            )
        )

    def r_tab(self, url, fields, files, action):
        if self.draft_id not in self.server.drafts:
            return self._reply(url, "<p>Acesso negado</p>")  # no draft open in this conversation
        self.modal, self.ctx = None, {}
        self.tab = next((tab for tab in (*self.TABS, "form") if tab in fields), None)
        return self._reply(url, self._draft_page())

    def _page(self, url):
        return self._reply(url, self._draft_page())

    # subjects

    def _subjects_html(self):
        if self.tab != "assunto":
            # As TRF5 renders it (live run, 12/2026): the subject list and its search live in the "assunto" tab only;
            # a page opened on another tab (Não Protocolados links open "form") has neither.
            return ""
        rows = "".join(
            f'<tr class="rich-table-row"><td></td><td>{code}</td>'
            f'<td><img src="/radio-button{"" if code == self.draft.subjects[0] else "-uncheck"}_16x16.png"/></td>'
            f"<td>{self.server.subjects[code]}</td><td>Não</td></tr>"
            for code in self.draft.subjects
        )
        results = ""
        if self.modal == "subject_results":
            term = self.ctx["term"].casefold()
            found = [
                (c, p) for c, p in self.server.subjects.items() if term in p.casefold() and c not in self.draft.subjects
            ]
            size = self.server.subject_page_size
            offset = (self.ctx["page"] - 1) * size
            results = (
                '<form id="r_processoAssuntoListForm"><input type="hidden" name="r_processoAssuntoListForm" '
                'value="r_processoAssuntoListForm"/><table id="r_processoAssuntoListList">'
                + "".join(
                    f"<tr><td>{self._subject_action(code)}</td><td>{code}</td><td>{path}</td><td>Não</td></tr>"
                    for code, path in found[offset : offset + size]
                )
                + f"</table><span>{len(found)} resultados encontrados</span></form>"
            )
        return (
            f'<table id="l_processoAssuntoListList">{rows}{self.server.subject_extra_rows}</table>'
            '<form id="r_processoAssuntoListSearchForm"><input name="r_processoAssuntoListSearchForm:assuntoCompleto"/>'
            '<input type="hidden" name="r_processoAssuntoListSearchForm:page" value="1"/>'
            '<input type="hidden" name="r_processoAssuntoListSearchForm:searching" value="false"/>'
            f'<input type="button" name="r_processoAssuntoListSearchForm:search" onclick="{a4j("act:r_subject_search")}"/>'
            f"</form>{results}"
        )

    def _subject_action(self, code):
        if code in self.server.subject_nodes:
            return ""
        return f'<a onclick="{a4j("act:w_subject_add:" + code, "r_processoAssuntoListForm")}">+</a>'

    def r_subject_search(self, url, fields, files, action):
        self.modal, self.ctx = (
            "subject_results",
            {
                "term": fields["r_processoAssuntoListSearchForm:assuntoCompleto"],
                "page": int(fields["r_processoAssuntoListSearchForm:page"]),
            },
        )
        return self._page(url)

    def w_subject_add(self, url, fields, files, action):
        code = action.rsplit(":", 1)[1]
        if code not in self.draft.subjects:
            self.draft.subjects.append(code)
        self.modal = None
        return self._page(url)

    # parties

    PARTY_TOOLBAR = (
        '<table class="rich-table"><tr><td>Nome da parte</td></tr><tr><td>Número do processo</td></tr></table>'
    )

    def _party_grid(self, panel, grid, rows):
        """A pole as PJe renders it: its toolbar form, then the grid, whose first cell holds actions and a nested
        table, the second the party, and a footer with a datascroller hidden while it fits one page."""
        body = "".join(
            f'<tr class="rich-table-row"><td class="rich-table-cell table-toolbar">{self.PARTY_TOOLBAR}{actions}</td>'
            f'<td class="rich-table-cell">{label}</td></tr>'
            for label, actions in rows
        )
        return (
            f'<table id="{grid}"><thead><tr class="rich-table-subheader"><th></th><th>Parte</th></tr></thead>'
            f'<tfoot><tr class="rich-table-footer"><td colspan="2"><form id="{grid}:pg">'
            f'<div class="rich-datascr" id="{grid}:pg:ds" style=" ; display: none"></div></form></td></tr></tfoot>'
            f"<tbody>{body}</tbody></table>"
        )

    def _parties_html(self):
        def rows(items, grid):
            result = []
            for index, party in enumerate(items):
                cpf, cnpj = party.get("cpf"), party.get("cnpj")
                role = party.get("role", "AUTOR")
                edit = ""
                if party.get("kind") in ("author", "attorney"):
                    form = f"f{grid}{index}"
                    key = "r_party_edit" if party["kind"] == "author" else "r_rep_edit"
                    link = a4j(f"act:{key}:" + (cpf or cnpj or party["entry_key"]), form)
                    edit = (
                        f'<form id="{form}"><input type="hidden" name="{form}" value="{form}"/>'
                        f'<a id="{grid}List:{index}:x:{grid}Edit" onclick="{link}">e</a></form>'
                    )
                    if party["kind"] == "author" and cpf and self.server.source_lawyers:
                        modal = f"{grid}List:{index}:x:aproveitarAdvOutrosProcessosForm"
                        edit += (
                            f'<form id="{form}Reuse"><a id="{grid}List:{index}:x:AproveitarAdvogados" '
                            f'onclick="{a4j("act:r_reuse_open:" + cpf, form)}">Aproveitar</a></form>'
                            f'<form id="{modal}"></form>'
                        )
                label = f"{party['name']}"
                if party.get("oab"):
                    label += f" - {party['oab']}"
                    role = party.get("role", "ADVOGADO")
                if cpf:
                    label += f" - CPF: {cpf_text(cpf)}"
                elif cnpj:
                    label += f" - CNPJ: {cnpj_text(cnpj)}"
                elif party.get("entry_doc"):
                    label += f" - {party['entry_doc']}: {party['entry_key']}"
                result.append((f"{label} ({role})", edit))
            return result

        active = rows(self.draft.active, "gridPartesPoloAtivo")
        passive = rows(self.draft.passive, "gridPartesPoloPassivo")
        others = rows(self.draft.others, "gridPartesOutrosParticipantes")
        return (
            '<div id="poloAtivoDatalistDiv">'
            '<form id="formVincularPoloAtivo"><input type="hidden" name="formVincularPoloAtivo" value="formVincularPoloAtivo"/>'
            f'<table><tr><td onclick="{a4j("formVincularPoloAtivo:act:r_add_author", "formVincularPoloAtivo")}">'
            '<span id="addParteA">+</span></td>'
            f'<td onclick="{a4j("formVincularPoloAtivo:supResetarVincRepPA", "formVincularPoloAtivo")}">r</td></tr></table></form>'
            f"{self._party_grid('poloAtivoDatalistDiv', 'gridPartesPoloAtivoList', active)}</div>"
            '<div id="poloPassivoDatalistDiv">'
            '<form id="formVincularPoloPassivo"><input type="hidden" name="formVincularPoloPassivo" value="formVincularPoloPassivo"/>'
            f'<a onclick="{a4j("formVincularPoloPassivo:supResetarVincPartePP", "formVincularPoloPassivo")}">p</a></form>'
            f"{self._party_grid('poloPassivoDatalistDiv', 'gridPartesPoloPassivoList', passive)}</div>"
            '<div id="outrosParticipantesDatalistDiv">'
            '<form id="formVincularOutrosParticipantes"><input type="hidden" name="formVincularOutrosParticipantes" '
            'value="formVincularOutrosParticipantes"/>'
            f'<a onclick="{a4j("formVincularOutrosParticipantes:supResetarVincParteOP", "formVincularOutrosParticipantes")}">o</a></form>'
            f"{self._party_grid('outrosParticipantesDatalistDiv', 'gridPartesOutrosParticipantesList', others)}</div>"
        )

    def _modal_html(self):
        modal, ctx = self.modal, self.ctx
        if modal == "party_role":
            form = "formTipoParte"
            role = MS_ROLES[ctx["pole"]]
            return (
                f'<div id="regionAssociarParte"><form id="{form}">'
                f'<select name="{form}:j_id1" onchange="{a4j("act:r_party_role", form)}">'
                f"{option_list((role,))}</select></form></div>"
            )
        if modal in ("person_type", "body_lookup", "pf_cpf", "pj_cnpj", "pf_found", "pj_found"):
            form = self._lookup_form()
            html = (
                f'<form id="{form}">'
                f'<input type="radio" name="{form}:tipoPessoa" value="F" onclick="{a4j("act:r_person_f", form)}"/>'
                f'<input type="radio" name="{form}:tipoPessoa" value="J" onclick="{a4j("act:r_person_j", form)}"/>'
                f'<input type="radio" name="{form}:tipoPessoa" value="A" onclick="{a4j("act:r_person_a", form)}"/>'
            )
            if modal == "pf_cpf":
                html += (
                    f'<input type="radio" name="{form}:isBrasileiroSelectOneRadio" value="true"/>'
                    f'<input type="radio" name="{form}:isBrasileiroSelectOneRadio" value="false" onclick="{a4j("act:r_foreign", form)}"/>'
                    f'<input type="checkbox" name="{form}:isPessoaNaoIndividualizada" onclick="{a4j("act:r_unassigned", form)}"/>'
                    f'<input name="{form}:{form.removesuffix("Form")}_nrCPF"/>'
                )
            if modal in ("body_lookup", "pj_cnpj"):
                html += (
                    f'<input type="radio" name="{form}:isOrgaoPublico1SelectOneRadio" value="true"/>'
                    f'<input type="radio" name="{form}:isOrgaoPublico1SelectOneRadio" value="false" '
                    f'onclick="{a4j("act:r_person_private", form)}"/>'
                    f'<input name="{form}:_nomePJ"/>'
                    f'<input type="button" name="{form}:btnPesquisarOrgaoPublico" onclick="{a4j("act:r_body_search")}"/>'
                    f'<input name="{form}:{form.removesuffix("Form")}_nrCPJ"/>'
                )
            if modal in ("pf_cpf", "pj_cnpj"):
                html += f'<input type="button" name="{form}:pesquisarDocumentoPrincipal" onclick="{a4j("act:r_person_search")}"/>'
            if modal in ("pf_found", "pj_found"):
                person = self.server.people.get(ctx["cpf"])
                name = person.name if person else ""
                control = "dsNomeCivil" if modal == "pf_found" else "dsNomePJ"
                html += (
                    f'<input name="{form}:{control}" value="{name}" readonly/>'
                    f'<input type="button" name="{form}:btnConfirmarCadastro" onclick="{a4j("act:w_person_confirm")}"/>'
                )
            return html + "</form>"
        if modal in ("foreign", "foreign_found", "unassigned", "authority"):
            form = self._lookup_form()
            html = f'<form id="{form}">'
            if modal.startswith("foreign"):
                html += (
                    f'<input name="{form}:nrPAS"/>'
                    f'<select name="{form}:comboPaises">{option_list(("Argentina",))}</select>'
                    f'<input type="button" name="{form}:pesquisarDocumentoPrincipal" onclick="{a4j("act:r_person_search")}"/>'
                )
                if modal == "foreign_found":
                    html += f'<input name="{form}:dsNomeCivil" value="{ctx["entry_name"]}" readonly/>'
            elif modal == "unassigned":
                html += (
                    f'<select name="{form}:hasDocumentoAlternativo" onchange="{a4j("act:r_alternate", form)}">'
                    '<option value="">Selecione</option><option value="false">Não</option><option value="true">Sim</option></select>'
                )
                if ctx.get("alternate") == "false":
                    html += f'<input name="{form}:dsNomeAlcunha"/>'
                elif ctx.get("alternate") == "true":
                    html += (
                        f'<select name="{form}:comboTipoDocumentoAlternativo">{option_list(("RG",))}</select>'
                        f'<input name="{form}:nrDocumentoAlternativo"/><input name="{form}:dsNomeDocAlternativo"/>'
                    )
            else:
                html += (
                    f'<input id="{form}:pessoaAutoridadeSuggest" name="{form}:pessoaAutoridadeSuggest"/>'
                    f"<script>new RichFaces.Suggestion('{form}','{form}:pessoaAutoridadeSuggest','act:r_authority_search',"
                    "{'containerId':'_viewRoot','onselect':function(){"
                    f"{a4j('act:r_authority_pick', form)}}}}});</script>"
                )
            html += f'<input type="button" name="{form}:btnConfirmarCadastro" onclick="{a4j("act:w_person_confirm")}"/>'
            return html + "</form>"
        if modal in ("insert_party", "edit_party"):
            return self._party_form()
        if modal == "rep_type":
            return (
                '<form id="formTipoRepresentacao"><select name="formTipoRepresentacao:comboRepresentacao" '
                f'onchange="{a4j("act:r_rep_type")}">{option_list(REPRESENTATIVE_TYPES)}</select></form>'
            )
        if modal == "rep_cpf":
            return (
                '<form id="preCadastroAdvogadoForm"><input name="preCadastroAdvogadoForm:preCadastroAdvogado_nrCPF"/>'
                f'<input type="button" name="preCadastroAdvogadoForm:btnPesquisarAdvogado" onclick="{a4j("act:r_rep_search")}"/></form>'
            )
        if modal == "rep_found":
            name = self.server.lawyers.get(ctx["cpf"], ("", ""))[0]
            social = self.server.lawyer_social.get(ctx["cpf"])
            selected = ctx.get("social")
            toggle = (
                '<input type="checkbox" name="preCadastroAdvogadoForm:verificarNomeSocialAdvogado"'
                f'onclick="{a4j("act:r_rep_social")}"{" checked" if selected else ""}/>'
                if social
                else ""
            )
            field = "dsNomeAdvogadoSocial" if selected else "dsNomeAdvogadoCivil"
            return (
                f'<form id="preCadastroAdvogadoForm"><input name="preCadastroAdvogadoForm:{field}" '
                f'value="{social if selected else name}"/>{toggle}'
                f'<input type="button" name="preCadastroAdvogadoForm:btnConfirmarCadastro" onclick="{a4j("act:w_rep_confirm")}"/></form>'
            )
        if modal == "reuse":
            return self._reuse_form()
        if modal in ("rep_person", "rep_person_found"):
            form = "preCadastroPessoaFisicaRepresentanteForm"
            name = self.server.people[ctx["cpf"]].name if modal == "rep_person_found" else ""
            cpf = cpf_text(ctx["cpf"]) if modal == "rep_person_found" else ""
            return (
                f'<form id="{form}"><input name="{form}:preCadastroPessoaFisicaRepresentante_nrCPF" value="{cpf}"/>'
                f'<input type="button" name="{form}:pesquisarDocumentoPrincipal" onclick="{a4j("act:r_rep_search")}"/>'
                f'<input name="{form}:dsNomeCivil" value="{name}" readonly/>'
                f'<input type="button" name="{form}:btnConfirmarCadastro" onclick="{a4j("act:w_rep_confirm")}"/></form>'
            )
        if modal == "rep_insert":
            table = "formInserirRepresentanteProcesso:checkTipoRepresentacao"
            links = ""
            for index, party in enumerate(self.draft.active):
                if party["kind"] != "author":
                    continue
                value = party.get("cpf") or party.get("cnpj")
                mark = " checked" if value in ctx.get("links", []) else ""
                links += (
                    f'<tr><td><input id="{table}:{index}" name="{table}" type="checkbox" value="{value}"{mark}/>'
                    f'<label for="{table}:{index}">{party["name"]} ({party.get("role", "AUTOR")})</label></td></tr>'
                )
            return (
                '<form id="formInserirRepresentanteProcesso"><input type="hidden" name="formInserirRepresentanteProcesso" '
                f'value="formInserirRepresentanteProcesso"/><table id="{table}">{links}</table><input type="button" '
                f'name="formInserirRepresentanteProcesso:btnInserirRepresentante" onclick="{a4j("act:w_rep_insert")}"/></form>'
            )
        if modal == "role":
            return (
                '<form id="formPasso1AssociarParticipante"><select name="formPasso1AssociarParticipante:comboParticipacao" '
                f'onchange="{a4j("act:r_body_role")}">{option_list(ROLES)}</select></form>'
            )
        if modal in ("body_lookup", "body_results", "body_insert"):
            form = self._lookup_form()
            return (
                f'<form id="{form}"><input type="radio" name="{form}:tipoPessoa" value="F"/>'
                f'<input type="radio" name="{form}:tipoPessoa" value="J"/>'
                f'<input type="radio" name="{form}:isOrgaoPublico1SelectOneRadio" value="true"/>'
                f'<input type="radio" name="{form}:isOrgaoPublico1SelectOneRadio" value="false"/>'
                f'<input name="{form}:_nomePJ"/>'
                f'<input type="button" name="{form}:btnPesquisarOrgaoPublico" onclick="{a4j("act:r_body_search")}"/>'
                "</form>"
            )
        return ""

    def _lookup_form(self):
        return (
            "preCadastroParticipantePessoaFisicaForm"
            if self.ctx.get("pole") == "outros"
            else "preCadastroPessoaFisicaForm"
        )

    def _lookup_page(self):
        """(rows shown, page, pages) of the public-body lookup."""
        term = self.ctx["term"].casefold()
        found = [(name, cnpj) for name, cnpj in self.server.bodies if term in name.casefold()]
        size = self.server.body_page_size or max(len(found), 1)
        pages = max(1, -(-len(found) // size))
        page = min(self.ctx.get("page", 1), pages)
        return found[(page - 1) * size : page * size], page, pages

    def _lookup_region(self, selected=None):
        """The lookup's answer as TRF5 sends it (live run, 12/2026): a partial A4J region with no <form>, every id
        carrying the form's prefix; each row selected by the link inside its radionButtonOrgao div (an image of a
        radio), its CNPJ only in its own cell; the page slider after the grid, posting its own A4J action."""
        form = self._lookup_form()
        grid = f"{form}:orgaoPublicoList"
        shown, page, pages = self._lookup_page()
        rows = ""
        for index, (name, cnpj) in enumerate(shown):
            if selected == index and self.server.body_selection_shows:
                cnpj = self.server.body_selection_shows(cnpj)
            pick = (
                f"A4J.AJAX.Submit('{form}',event,{{'similarityGroupingId':'{grid}:act:r_body_pick:{index}',"
                f"'containerId':'{grid}:{index}:regionInserirParte','parameters':{{'{grid}:act:r_body_pick:{index}':"
                f"'{grid}:act:r_body_pick:{index}'}}}});return false;"
            )
            rows += (
                f'<tr class="rich-table-row"><td class="rich-table-cell" id="{grid}:{index}:j_id3054">'
                f'<div id="{grid}:{index}:radionButtonOrgao"><a href="#" id="{grid}:{index}:j_id3058" '
                f'onclick="{pick}"><img src="/pje/img/jbpm/{"radio-button" if selected == index else "radio-button-uncheck"}'
                '_16x16.png"/></a></div></td>'
                f'<td class="rich-table-cell" id="{grid}:{index}:c1">{name}</td>'
                f'<td class="rich-table-cell" id="{grid}:{index}:c2">Órgão público</td>'
                f'<td class="rich-table-cell" id="{grid}:{index}:c3">{cnpj_text(cnpj)}</td></tr>'
            )
        html = (
            f'<div id="{form}:orgaoPublicoListPanel"><table class="rich-table" id="{grid}">'
            '<thead><tr class="rich-table-subheader"><th></th><th>Nome</th><th>Tipo de pessoa</th><th>CNPJ</th>'
            f"</tr></thead><tbody>{rows}{self.server.body_result_extra.replace('{grid}', grid)}</tbody></table>"
        )
        if pages > 1:
            action = f"{form}:act:r_body_page"
            # Inside the script's own string, as TRF5 writes it: every quote escaped with a backslash.
            change = (
                f"A4J.AJAX.Submit('{form}',event,{{'similarityGroupingId':'{action}',"
                f"'containerId':'{form}:j_id3051','parameters':{{'{action}':'{action}'}}}} )"
            ).replace("'", "\\'")
            numbers = f"'minValue':'1','maxValue':'{pages}','sliderValue':'{page}'"
            html += (
                f'<table class="rich-inslider rich-slider" id="{form}:j_id3118"><tr><td>'
                f'<input class="rich-inslider-field" name="{form}:j_id3118" value="{page}"/></td><td><script>'
                f"new Richfaces.Slider(\"{form}:j_id3118\",{{{numbers},'onchange':'{change}'}});</script></td></tr></table>"
            )
        if selected is not None:
            html += (
                f'<div id="{grid}:{selected}:regionInserirParte">'
                f'<input type="button" name="{form}:btnInserirOrgPub" onclick="{a4j("act:w_body_insert")}"/></div>'
            )
        return html + "</div>"

    def r_add_author(self, url, fields, files, action):
        modal = "party_role" if self.draft.classification.get("judicialClass") == MS_CLASS else "person_type"
        self.modal, self.ctx = modal, {"pole": "ativo"}
        return self._page(url)

    def r_party_role(self, url, fields, files, action):
        assert fields["formTipoParte:j_id1"] == "v0"
        self.ctx["role"] = MS_ROLES[self.ctx["pole"]]
        self.modal = "person_type"
        return self._page(url)

    def r_person_f(self, url, fields, files, action):
        self.modal = "pf_cpf"
        return self._page(url)

    def r_person_j(self, url, fields, files, action):
        self.modal = "body_lookup"
        return self._page(url)

    def r_person_a(self, url, fields, files, action):
        self.modal = "authority"
        return self._page(url)

    def r_foreign(self, url, fields, files, action):
        self.modal = "foreign"
        return self._page(url)

    def r_unassigned(self, url, fields, files, action):
        self.modal = "unassigned"
        return self._page(url)

    def r_alternate(self, url, fields, files, action):
        self.ctx["alternate"] = fields[f"{self._lookup_form()}:hasDocumentoAlternativo"]
        return self._page(url)

    def r_authority_search(self, url, fields, files, action):
        rows = "".join(
            f'<tr class="richfaces_suggestionEntry"><td>{name}</td><td>{name}</td></tr>'
            for name in self.server.authorities
        )
        return self._reply(url, f'<table id="act:r_authority_search:suggest">{rows}</table>')

    def r_authority_pick(self, url, fields, files, action):
        index = int(fields["act:r_authority_search_selection"])
        self.ctx["entry_name"] = self.server.authorities[index]
        return self._page(url)

    def r_person_private(self, url, fields, files, action):
        self.modal = "pj_cnpj"
        return self._page(url)

    def r_person_search(self, url, fields, files, action):
        if self.modal == "foreign":
            self.modal = "foreign_found"
            form = self._lookup_form()
            self.ctx["entry_name"] = self.server.people[fields[f"{form}:nrPAS"]].name
            return self._page(url)
        kind = "CPF" if self.modal == "pf_cpf" else "CPJ"
        form = self._lookup_form()
        self.ctx["cpf"] = digits(fields[f"{form}:{form.removesuffix('Form')}_nr{kind}"])
        self.modal = "pf_found" if kind == "CPF" else "pj_found"
        return self._page(url)

    def w_person_confirm(self, url, fields, files, action):
        if self.modal in ("foreign_found", "unassigned", "authority"):
            form = self._lookup_form()
            entry = {key.split(":")[-1]: value for key, value in fields.items() if key.startswith(form + ":")}
            tax_id = entry.get("nrPAS") or entry.get("nrDocumentoAlternativo")
            name = (
                self.ctx.get("entry_name")
                or entry.get("dsNomeDocAlternativo")
                or entry.get("dsNomeAlcunha")
                or entry.get("pessoaAutoridadeSuggest")
            )
            if self.modal == "authority":
                key = "authority-fixture"
                assert self.server.people[key].name == self.ctx["entry_name"] == name
            else:
                key = tax_id or f"entry-{len(self.server.people)}"
                self.server.people.setdefault(key, Person(name, key))
            self.ctx.update(
                cpf=key,
                entry=entry,
                entry_doc="PASSAPORTE" if entry.get("nrPAS") else "RG" if tax_id else "",
            )
        self.modal = "insert_party"
        self.ctx.update(address_tab=False, selection=None, cep=None, suggestions=False)
        return self._page(url)

    # the party form (insert or edit) and its address tab

    def _party_form(self):
        ctx = self.ctx
        person = self.server.people[ctx["cpf"]]
        edit = self.modal == "edit_party"
        html = (
            '<form id="formInserirParteProcesso">'
            f'<input name="formInserirParteProcesso:nomeDecoration:nome" value="{person.name}"/>'
            '<input name="formInserirParteProcesso:nomeGenitoraDecoration:nomeGenitora" value="Mãe Inventada"/>'
            '<input name="formInserirParteProcesso:dataNascimentoDecoration:dataNascimentoInputDate" value="01/01/1970"/>'
            '<input type="hidden" name="formInserirParteProcesso:tpParteAlteracao" value="1"/>'
            '<input type="hidden" name="formInserirParteProcesso:comboParteSigilosa" value="false"/>'
            '<input type="hidden" name="formInserirParteProcesso:comboMoradorRua" value="false"/>'
            '<input type="hidden" name="formInserirParteProcesso:comboRepresentante" value="false"/>'
            f'<table id="formInserirParteProcesso:enderecoUsuario_shifted" onclick="{a4j("act:r_address_tab", "formInserirParteProcesso")}"></table>'
        )
        if edit:
            party = next(
                (
                    part
                    for pole in (self.draft.active, self.draft.passive, self.draft.others)
                    for part in pole
                    if part.get("entry_key") == ctx["cpf"]
                ),
                {},
            )
            for control, value in party.get("entry", {}).items():
                name = f"formInserirParteProcesso:{control}"
                if control in ("comboPaises", "comboTipoDocumentoAlternativo"):
                    label = "Argentina" if control == "comboPaises" else "RG"
                    html += f'<select name="{name}">{option_list((label,), selected=label if value == "v0" else None)}</select>'
                else:
                    html += f'<input name="{name}" value="{escape(value)}"/>'
            for tab, at in (
                ("informacoesPessoaisRichTab", "profile"),
                ("meioContatoRichTab", "contact"),
                ("pessoaDocumentoIdentificacaoRichTab", "identification"),
            ):
                html += f'<table id="formInserirParteProcesso:{tab}_shifted" onclick="{a4j("act:r_cadastro_tab:" + at)}"></table>'
            if ctx.get("section"):
                return self._cadastro_html(person, ctx["section"])
        if ctx["cpf"] == "authority-fixture" and self.server.authority_asks_address:
            unknown = party.get("unknown_address") if edit else ctx.get("unknown_address")
            field = "formInserirParteProcesso:cadastroPartePessoaEnderecochbkxIsEnderecoDesconhecido"
            html += (
                f'<input type="checkbox" name="{field}" value="on"{" checked" if unknown else ""} '
                f'onclick="{a4j("act:r_address_unknown", "formInserirParteProcesso")}"/>'
            )
        if edit:
            html += f'<input type="button" name="formInserirParteProcesso:btnAtualizarParte" onclick="{a4j("act:w_party_update", "formInserirParteProcesso")}"/>'
        else:
            html += f'<input type="button" name="formInserirParteProcesso:btnInserirParteProcesso" onclick="{a4j("act:w_party_insert", "formInserirParteProcesso")}"/>'
        if ctx.get("address_tab"):
            selected = self._selected_address()
            existing = person.addresses[ctx["address_edit"]] if "address_edit" in ctx else {}
            rows = "".join(
                f'<tr class="rich-table-row"><td><a title="Editar" onclick="{a4j(f"act:r_address_edit:{i}", "formEnderecos")}">Editar</a></td>'
                f"<td></td><td>{a['cep']}</td><td>{a.get('logradouro', 'Rua Inventada')}</td><td>{a.get('bairro', 'Bairro')}</td>"
                f'<td>{a["numero"]}</td><td>{a.get("complemento", "")}</td><td><a onclick="{a4j(f"act:w_address_pick:{i}", "formEnderecos")}">'
                f'<img src="/img/radio-button{"" if i == selected else "-uncheck"}_16x16.png"/></a></td></tr>'
                for i, a in enumerate(person.addresses)
            )
            cep_value = ctx.get("cep") or ""
            html += (
                '<input id="formInserirParteProcesso:cadastroPartePessoaEnderecoCEP" '
                f'name="formInserirParteProcesso:cadastroPartePessoaEnderecoCEP" value="{cep_value}"/>'
                '<input name="formInserirParteProcesso:cadastroPartePessoaEndereconomeLogradouro" value=""/>'
                '<input name="formInserirParteProcesso:cadastroPartePessoaEndereconomeBairro" value=""/>'
                f'<input name="formInserirParteProcesso:cadastroPartePessoaEndereconomeCidade" value="{existing.get("cidade", "Cidade Fictícia")}"/>'
                f'<input name="formInserirParteProcesso:cadastroPartePessoaEndereconomeEstado" value="{existing.get("uf", "UF Fictícia")}" disabled/>'
                '<input name="formInserirParteProcesso:cadastroPartePessoaEndereconumeroEndereco" value=""/>'
                '<input name="formInserirParteProcesso:cadastroPartePessoaEnderecocomplemento" value=""/>'
                '<input type="hidden" name="formInserirParteProcesso:sugCEP_selection" value=""/>'
                f'<input type="checkbox" name="formInserirParteProcesso:cadastroPartePessoaEnderecoinCorrespondencia"'
                f"{' checked' if existing.get('correspondencia') else ''}/>"
                f'<input type="button" name="formInserirParteProcesso:cadastroPartePessoaEnderecobtnGravarEndereco" onclick="{a4j("act:w_address_save", "formInserirParteProcesso")}"/>'
                f'<input type="button" name="formInserirParteProcesso:cadastroPartePessoaEnderecobtnAtualizarEndereco" onclick="{a4j("act:w_address_update", "formInserirParteProcesso")}"/>'
                "<script>new RichFaces.Suggestion('formInserirParteProcesso','formInserirParteProcesso:cadastroPartePessoaEnderecoCEP',"
                "'formInserirParteProcesso:act:r_cep',{'containerId':'cepRegion','onselect':function(suggestion,event)"
                "{A4J.AJAX.Submit('formInserirParteProcesso',event,{'similarityGroupingId':'act:r_cep_pick'})}})</script>"
            )
            if ctx.get("suggestions"):
                html += '<table><tr class="richfaces_suggestionEntry"><td>Rua Inventada</td></tr></table>'
            html += "</form>"
            html += (
                '<form id="formEnderecos"><input type="hidden" name="formEnderecos" value="formEnderecos"/>'
                f'<table id="formInserirParteProcesso:cadastroPartePessoaEnderecoenderecoGridTabList">{rows}</table></form>'
            )
            return html
        return html + "</form>"

    def _cadastro_html(self, person, section):
        form = "formInserirParteProcesso"
        if section == "profile":
            profile = person.profile
            social = self.ctx.get("show_social", bool(profile.get("nomeSocial")))
            checked = "checked" if social else ""
            disabled = "" if social else "disabled"
            return (
                f'<input name="{form}:nome" value="{person.name}" readonly/>'
                f'<input name="{form}:nomeGenitor" value="{profile.get("nomeGenitor", "")}"/>'
                f'<input name="{form}:dataNascimentoInputDate" value="{profile.get("dataNascimentoInputDate", "01/01/1970")}"/>'
                f'<input type="checkbox" name="{form}:informarNomeSocial" {checked} onclick="{a4j("act:r_cadastro_social", form)}"/>'
                f'<input name="{form}:nomeSocial" {disabled} value="{profile.get("nomeSocial", "")}"/>'
                f'<input type="button" name="{form}:btnComplementarDadosParte" onclick="{a4j("act:w_cadastro_save", form)}"/>'
            )
        if section == "contact":
            rows = "".join(
                f'<tr class="rich-table-row"><td></td><td></td><td>{kind}</td><td>{value}</td></tr>'
                for kind, value in person.contacts
            )
            return (
                f'<select name="{form}:tipoContato" onchange="{a4j("act:r_cadastro_dependent", form)}">'
                f"{option_list(('E-mail', 'Telefone'), self.ctx.get('choice'))}</select>"
                f'<input name="{form}:identificacaoMeioContatoText" {"disabled" if not self.ctx.get("choice") else ""}/>'
                f'<input type="button" name="{form}:j_id1" value="Incluir" onclick="{a4j("act:w_cadastro_add", form)}"/>'
                f'<table id="{form}:idCPPMCgridProcessoParteVinculoPessoaMeioContatoList">{rows}</table>'
            )
        rows = "".join(
            f'<tr class="rich-table-row"><td></td><td>{name}</td><td>{kind}</td><td>{number}</td><td>Ativo</td></tr>'
            for name, kind, number in person.identification
        )
        return (
            f'<select name="{form}:tipoDocumento" onchange="{a4j("act:r_cadastro_dependent", form)}">'
            f"{option_list(('RG', 'PASSAPORTE'), self.ctx.get('choice'))}</select>"
            f'<input name="{form}:tipoDocumentonumeroDocumento"/>'
            f'<input name="{form}:nome"/>'
            f'<input type="button" name="{form}:j_id2" value="Incluir" onclick="{a4j("act:w_cadastro_add", form)}"/>'
            f'<table id="{form}:pessoaDocumentoIdentificacaoTabList">{rows}</table>'
        )

    def r_cadastro_tab(self, url, fields, files, action):
        self.ctx["section"] = action.rsplit(":", 1)[1]
        self.ctx.pop("choice", None)
        return self._page(url)

    def r_cadastro_social(self, url, fields, files, action):
        self.ctx["show_social"] = fields.get("formInserirParteProcesso:informarNomeSocial") == "on"
        return self._page(url)

    def r_cadastro_dependent(self, url, fields, files, action):
        form = "formInserirParteProcesso"
        if self.ctx["section"] == "contact":
            self.ctx["choice"] = ("E-mail", "Telefone")[int(fields[f"{form}:tipoContato"][1:])]
        else:
            self.ctx["choice"] = ("RG", "PASSAPORTE")[int(fields[f"{form}:tipoDocumento"][1:])]
        return self._page(url)

    def w_cadastro_save(self, url, fields, files, action):
        person = self.server.people[self.ctx["cpf"]]
        person.profile.update(
            {key.split(":")[-1]: value for key, value in fields.items() if key.startswith("formInserirParteProcesso:")}
        )
        return self._page(url)

    def w_cadastro_add(self, url, fields, files, action):
        form = "formInserirParteProcesso"
        person = self.server.people[self.ctx["cpf"]]
        if self.ctx["section"] == "contact":
            person.contacts.append((self.ctx["choice"], fields[f"{form}:identificacaoMeioContatoText"]))
        else:
            person.identification.append(
                (fields[f"{form}:nome"], self.ctx["choice"], fields[f"{form}:tipoDocumentonumeroDocumento"])
            )
        return self._page(url)

    def _selected_address(self):
        if self.ctx.get("selection") is not None:
            return self.ctx["selection"]
        party = next((p for p in self.draft.active if p.get("cpf") == self.ctx["cpf"]), None)
        return party.get("address") if party else None

    def r_address_tab(self, url, fields, files, action):
        self.ctx["address_tab"] = True
        return self._page(url)

    def r_address_edit(self, url, fields, files, action):
        self.ctx["address_edit"] = int(action.rsplit(":", 1)[1])
        return self._page(url)

    def r_cep(self, url, fields, files, action):
        self.ctx["suggestions"] = fields.get("inputvalue") in self.server.ceps
        return self._page(url)

    def r_cep_pick(self, url, fields, files, action):
        self.ctx["cep"] = fields.get("formInserirParteProcesso:cadastroPartePessoaEnderecoCEP")
        self.ctx["suggestions"] = False
        return self._page(url)

    def w_address_save(self, url, fields, files, action):
        person = self.server.people[self.ctx["cpf"]]
        person.addresses.append(
            {
                "cep": self.ctx["cep"],
                "numero": fields["formInserirParteProcesso:cadastroPartePessoaEndereconumeroEndereco"],
            }
        )
        for key, suffix in (
            ("complemento", "complemento"),
            ("bairro", "nomeBairro"),
            ("logradouro", "nomeLogradouro"),
            ("cidade", "nomeCidade"),
        ):
            control = f"formInserirParteProcesso:cadastroPartePessoaEndereco{suffix}"
            if control in fields:
                person.addresses[-1][key] = fields[control]
        self.ctx["selection"] = len(person.addresses) - 1  # a new address comes marked "Usar no processo"
        if "formInserirParteProcesso:cadastroPartePessoaEnderecoinCorrespondencia" in fields:
            person.addresses[-1]["correspondencia"] = True
        self.ctx["cep"] = None
        return self._page(url)

    def w_address_update(self, url, fields, files, action):
        person = self.server.people[self.ctx["cpf"]]
        person.addresses[self.ctx["address_edit"]]["correspondencia"] = (
            "formInserirParteProcesso:cadastroPartePessoaEnderecoinCorrespondencia" in fields
        )
        return self._page(url)

    def w_address_pick(self, url, fields, files, action):
        self.ctx["selection"] = int(action.rsplit(":", 1)[1])
        return self._page(url)

    def r_address_unknown(self, url, fields, files, action):
        self.ctx["unknown_address"] = (
            "formInserirParteProcesso:cadastroPartePessoaEnderecochbkxIsEnderecoDesconhecido" in fields
        )
        return self._page(url)

    def w_party_insert(self, url, fields, files, action):
        person = self.server.people[self.ctx["cpf"]]
        pole = self.ctx.get("pole", "ativo")
        rows = {"ativo": self.draft.active, "passivo": self.draft.passive, "outros": self.draft.others}[pole]
        role = self.ctx.get("role") or ("AUTOR" if pole == "ativo" else self.server.passive_role)
        item = {
            "kind": "author",
            "name": person.name,
            "address": self.ctx.get("selection"),
            "cpf" if len(person.cpf) == 11 else "cnpj": person.cpf,
        }
        item["role"] = role
        if "entry" in self.ctx:
            item.pop("cpf", None)
            item.pop("cnpj", None)
            item.update(entry=self.ctx["entry"], entry_key=person.cpf, entry_doc=self.ctx["entry_doc"])
        if person.cpf == "authority-fixture" and self.server.authority_asks_address:
            assert self.ctx.get("unknown_address")
            item["unknown_address"] = True
        rows.append(item)
        holder = self.server.certificate_holder
        if holder is not None and pole == "ativo" and not any(p.get("cpf") == holder[1] for p in self.draft.active):
            # As TRF5 does (live run, 12/2026): the lawyer whose certificate logged in joins the active pole.
            self.draft.active.append({"kind": "attorney", "name": holder[0], "cpf": holder[1], "oab": holder[2]})
        self.modal, self.ctx = None, {}
        return self._page(url)

    def r_party_edit(self, url, fields, files, action):
        self.modal = "edit_party"
        self.ctx = {"cpf": action.rsplit(":", 1)[1], "address_tab": False, "selection": None}
        return self._page(url)

    def w_party_update(self, url, fields, files, action):
        party = next(p for p in self.draft.active if p.get("cpf") == self.ctx["cpf"])
        if self.ctx.get("selection") is not None:
            party["address"] = self.ctx["selection"]
        self.modal, self.ctx = None, {}
        return self._page(url)

    # attorney

    def r_rep_type(self, url, fields, files, action):
        role = REPRESENTATIVE_TYPES[int(fields["formTipoRepresentacao:comboRepresentacao"][1:])]
        self.modal = "rep_cpf" if role == "ADVOGADO" else "rep_person"
        self.ctx["rep_role"] = role
        return self._page(url)

    def r_rep_search(self, url, fields, files, action):
        if self.modal == "rep_cpf":
            self.modal = "rep_found"
            control = "preCadastroAdvogadoForm:preCadastroAdvogado_nrCPF"
        else:
            self.modal = "rep_person_found"
            control = "preCadastroPessoaFisicaRepresentanteForm:preCadastroPessoaFisicaRepresentante_nrCPF"
        self.ctx["cpf"] = digits(fields[control])
        return self._page(url)

    def w_rep_confirm(self, url, fields, files, action):
        self.modal = "rep_insert"
        return self._page(url)

    def r_rep_social(self, url, fields, files, action):
        self.ctx["social"] = True
        return self._page(url)

    def w_rep_insert(self, url, fields, files, action):
        cpf = self.ctx["cpf"]
        role = self.ctx["rep_role"]
        name, oab = self.server.lawyers[cpf] if role == "ADVOGADO" else (self.server.people[cpf].name, "")
        if self.ctx.get("social"):
            name = self.server.lawyer_social[cpf]
        links = fields.get("formInserirRepresentanteProcesso:checkTipoRepresentacao", [])
        rep = next((row for row in self.draft.active if row.get("cpf") == cpf and row.get("role", "") == role), None)
        if rep is None:
            self.draft.active.append(
                {"kind": "attorney", "name": name, "cpf": cpf, "oab": oab, "role": role, "links": links}
            )
        else:
            rep["links"] = links
        self.modal, self.ctx = None, {}
        return self._page(url)

    def r_rep_edit(self, url, fields, files, action):
        cpf = action.rsplit(":", 1)[1]
        rep = next(row for row in self.draft.active if row["kind"] == "attorney" and row.get("cpf") == cpf)
        self.modal = "rep_insert"
        self.ctx = {"cpf": cpf, "rep_role": rep.get("role", "ADVOGADO"), "links": rep.get("links", [])}
        return self._page(url)

    def _reuse_form(self):
        form = self.ctx["reuse_form"]
        fields = (
            '<input type="radio" name="' + form + ':pesquisarNomeParteSelect" value="false" '
            f'onclick="{a4j("act:r_reuse_number", form)}"/>'
        )
        if self.ctx.get("number_mode"):
            fields += "".join(
                f'<input name="{form}:{name}"/>'
                for name in (
                    "numeroSequencial",
                    "numeroDigitoVerificador",
                    "aproveitarAno",
                    "ramoJustica",
                    "respectivoTribunal",
                    "aproveitarNumeroOrgaoJustica",
                )
            )
            fields += f'<input type="button" name="{form}:btnPesquisar" onclick="{a4j("act:r_reuse_search", form)}"/>'
        if cnj := self.ctx.get("source_cnj"):
            fields += f"<p>{cnj}</p><table>"
            for cpf in self.server.source_lawyers.get(cnj, ()):
                name, oab = self.server.lawyers[cpf]
                fields += (
                    f'<tr><td><input type="checkbox" name="{form}:advogado" value="{cpf}"/></td>'
                    f"<td>{name} - {oab} - CPF: {cpf_text(cpf)} (ADVOGADO)</td></tr>"
                )
            fields += f'</table><input type="button" name="{form}:btnVincularAdvogados" onclick="{a4j("act:w_reuse", form)}"/>'
        return f'<form id="{form}">{fields}</form>'

    def r_reuse_open(self, url, fields, files, action):
        cpf = action.rsplit(":", 1)[1]
        index = next(i for i, row in enumerate(self.draft.active) if row.get("cpf") == cpf)
        self.modal = "reuse"
        self.ctx = {"cpf": cpf, "reuse_form": f"gridPartesPoloAtivoList:{index}:x:aproveitarAdvOutrosProcessosForm"}
        return self._reply(url, self._reuse_form())

    def r_reuse_number(self, url, fields, files, action):
        self.ctx["number_mode"] = True
        return self._reply(url, self._reuse_form())

    def r_reuse_search(self, url, fields, files, action):
        f = self.ctx["reuse_form"]
        self.ctx["source_cnj"] = (
            f"{fields[f + ':numeroSequencial']}-{fields[f + ':numeroDigitoVerificador']}."
            f"{fields[f + ':aproveitarAno']}.{fields[f + ':ramoJustica']}."
            f"{fields[f + ':respectivoTribunal']}.{fields[f + ':aproveitarNumeroOrgaoJustica']}"
        )
        return self._reply(url, self._reuse_form())

    def w_reuse(self, url, fields, files, action):
        cpf = fields[self.ctx["reuse_form"] + ":advogado"]
        assert cpf in self.server.source_lawyers[self.ctx["source_cnj"]]
        name, oab = self.server.lawyers[cpf]
        self.draft.active.append(
            {"kind": "attorney", "cpf": cpf, "name": name, "oab": oab, "role": "ADVOGADO", "links": [self.ctx["cpf"]]}
        )
        self.modal, self.ctx = None, {}
        return self._page(url)

    # public bodies

    def r_body_role(self, url, fields, files, action):
        chosen = fields["formPasso1AssociarParticipante:comboParticipacao"]
        self.modal, self.ctx = "body_lookup", {"role": ROLES[int(chosen[1:])], "pole": "outros"}
        return self._page(url)

    def r_body_search(self, url, fields, files, action):
        self.modal = "body_results"
        self.ctx["term"] = fields[f"{self._lookup_form()}:_nomePJ"]
        self.ctx["page"] = 1
        return self._reply(url, self._lookup_region())

    def r_body_page(self, url, fields, files, action):
        self.ctx["page"] = int(fields[f"{self._lookup_form()}:j_id3118"])
        return self._reply(url, self._lookup_region())

    def r_body_pick(self, url, fields, files, action):
        index = int(action.rsplit(":", 1)[1])
        shown, _, _ = self._lookup_page()
        self.modal = "body_insert"
        self.ctx["cnpj"] = shown[index][1]
        return self._reply(url, self._lookup_region(selected=index))

    def w_body_insert(self, url, fields, files, action):
        name = next(n for n, c in self.server.bodies if c == self.ctx["cnpj"])
        if self.ctx["pole"] == "passivo":
            role = self.ctx.get("role") or self.server.passive_role
            self.draft.passive.append({"name": name, "cnpj": self.ctx["cnpj"], "role": role})
        else:
            self.draft.others.append({"name": name, "cnpj": self.ctx["cnpj"], "role": self.ctx["role"]})
        self.modal, self.ctx = None, {}
        return self._page(url)

    # characteristics

    def _characteristics_html(self):
        draft = self.draft

        def radio(name, value):
            return "".join(
                f'<input type="radio" id="formAdicionarCaracteristicasProcesso:{name}:{i}" '
                f'name="formAdicionarCaracteristicasProcesso:{name}" value="{v}"{" checked" if v == value else ""}/>'
                for i, v in enumerate(("true", "false"))
            )

        grid = '<tr class="rich-table-subheader"><th></th><th>Prioridade do Processo</th></tr>' + "".join(
            f'<tr class="rich-table-row"><td><a title="Remover">x</a></td><td>{label}</td></tr>'
            for label in draft.priorities
        )
        return (
            '<form id="formAdicionarCaracteristicasProcesso">'
            + radio("justicaGratuitaSelectOneRadio", draft.legal_aid)
            + radio("tutelaLiminarSelectOneRadio", draft.injunction)
            + f'<input name="formAdicionarCaracteristicasProcesso:valorCausaDecoration:valorCausa" value="{draft.claim}"/>'
            + f'<input type="button" name="formAdicionarCaracteristicasProcesso:salvaCaracteristicaProcessoButton" onclick="{a4j("act:w_char_save")}"/>'
            + "</form>"
            + '<form id="formAddPrioridadeProcesso"><select name="formAddPrioridadeProcesso:prioridadeProcessoDecoration:prioridadeProcesso" '
            + f'onchange="{a4j("act:r_priority_pick")}">{option_list(PRIORITIES, exclude=draft.priorities)}</select>'
            + f'<input type="button" name="formAddPrioridadeProcesso:save" onclick="{a4j("act:w_priority_save")}"/></form>'
            + f'<table id="processoPrioridadeProcessoAbaList">{grid}</table>'
            + '<form id="frmSegredoSig">'
            + "".join(
                f'<input type="radio" id="frmSegredoSig:selectOneRadio:{i}" name="frmSegredoSig:selectOneRadio" '
                f'value="{v}"{" checked" if v == draft.secret else ""} onclick="{a4j("act:r_secret_pick", "frmSegredoSig")}"/>'
                for i, v in enumerate(("true", "false"))
            )
            + f'<input type="button" name="frmSegredoSig:grvSegredo" onclick="{a4j("act:w_secret_save", "frmSegredoSig")}"/>'
            + "</form>"
        )

    def r_secret_pick(self, url, fields, files, action):
        return self._page(url)

    def w_secret_save(self, url, fields, files, action):
        self.draft.secret = fields["frmSegredoSig:selectOneRadio"]
        return self._page(url)

    def w_char_save(self, url, fields, files, action):
        prefix = "formAdicionarCaracteristicasProcesso:"
        self.draft.legal_aid = fields[prefix + "justicaGratuitaSelectOneRadio"]
        self.draft.injunction = fields[prefix + "tutelaLiminarSelectOneRadio"]
        self.draft.claim = fields[prefix + "valorCausaDecoration:valorCausa"]
        return self._page(url)

    def _conflict_html(self):
        if self.tab != "informativo":
            return ""
        form = "j_id2014"
        return (
            f'<form id="{form}"><select name="{form}:comboConflitoCompetencia" '
            f'onchange="{a4j("act:w_conflict", form)}">'
            f"{option_list(('Câmara Fictícia', 'Órgão Fictício'), self.draft.conflict)}</select></form>"
        )

    def w_conflict(self, url, fields, files, action):
        value = fields["j_id2014:comboConflitoCompetencia"]
        self.draft.conflict = ("Câmara Fictícia", "Órgão Fictício")[int(value[1:])]
        return self._page(url)

    def r_priority_pick(self, url, fields, files, action):
        return self._page(url)

    def w_priority_save(self, url, fields, files, action):
        value = fields["formAddPrioridadeProcesso:prioridadeProcessoDecoration:prioridadeProcesso"]
        label = PRIORITIES[int(value[1:])]
        if label not in self.draft.priorities:
            self.draft.priorities.append(label)
        return self._page(url)

    # documents

    def _upload_html(self):
        rows = ""
        # As TRF5 shows it (live run, 12/2026): a supporting PDF already saved keeps its row in the upload area, with
        # its type chosen, in every later page session, until the draft is signed or filed.
        saved_rows = [] if self.server.hide_saved_upload_rows else self.draft.documents
        for number, saved in enumerate(d for d in saved_rows if d["name"] != self.draft.main_name):
            prefix = f"formularioUpload:saved:{number}"
            rows += (
                f'<div data-dz-name="{saved["name"]}"><select name="{prefix}:tipoDoc">'
                f"{option_list(TYPES, saved['type'])}</select>"
                f'<input type="checkbox" name="{prefix}:sigDoc"{" checked" if saved.get("confidential") else ""}/></div>'
            )
        for key, row in self.rows.items():
            prefix = f"formularioUpload:docs:{key}"
            rows += (
                f'<div data-dz-name="{row["name"]}"><select name="{prefix}:tipoDoc" onchange="{a4j(f"act:w_row_type:{key}", "formularioUpload")}">'
                f"{option_list(TYPES)}</select>"
                f'<input name="{prefix}:descDoc" value=""/><input name="{prefix}:numeroDoc" value=""/>'
                f'<input type="checkbox" name="{prefix}:sigDoc"/>'
                f'<input type="hidden" name="{prefix}:ordem" value="{key}"/>'
                f'<a id="{prefix}:commandLinkAtualizarComboTipoDocumento" onclick="{a4j(f"act:w_row_update:{key}", "formularioUpload")}"></a>'
                f'<a id="{prefix}:commandLinkGravar" onclick="{a4j(f"act:w_row_save:{key}", "formularioUpload")}"></a></div>'
            )
        if self.doc_mode == "HTML":
            item = next((doc for doc in self.draft.documents if doc.get("editor")), None)
            saved = escape(item["content"].decode()) if item else ""
            upload = (
                f'<textarea name="docPrincipalEditorTextArea">{saved}</textarea>'
                "<script>gravarRascunho=function(){A4J.AJAX.Submit('formularioUpload',null,"
                "{'similarityGroupingId':'act:w_editor_save'})}</script>"
            )
        else:
            upload = '<input type="file" name="uploadDocumentoPrincipalDecoration:uploadDocumentoPrincipal:file"/>'
        return (
            '<form id="formularioUpload"><input type="hidden" name="cid" value="77"/>'
            '<input type="hidden" name="formularioUpload" value="formularioUpload"/>'
            f'<input type="radio" name="raTipoDocPrincipal" value="PDF"{" checked" if self.doc_mode == "PDF" else ""} onclick="{a4j("act:r_pdf_mode", "formularioUpload")}"/>'
            f'<input type="radio" name="raTipoDocPrincipal" value="HTML"{" checked" if self.doc_mode == "HTML" else ""} onclick="{a4j("act:r_html_mode", "formularioUpload")}"/>'
            f'<div id="divArquivos"><select name="formularioUpload:cbTDDecoration:cbTD">{option_list(TYPES)}</select>'
            '<input name="formularioUpload:ipDescDecoration:ipDesc"/><input name="formularioUpload:ipNroDecoration:ipNro"/>'
            f'<input type="checkbox" name="formularioUpload:sigDPCB"/>{upload}</div>'
            f"{rows}</form>"
            f'<div id="divNomeArquivo"><span class="outNomeArquivo">{self.draft.main_name}</span></div>'
            "<script id=\"acaoAjaxAdicionarProcessoDocumento\">var x={'containerId':'docRows'}</script>"
            "<script>var u={'onuploadcomplete':function(event){A4J.AJAX.Submit('formularioUpload',event,{"
            "'similarityGroupingId':'uploadDocumentoPrincipalDecoration:j_id101'})}};"
            "gravarDocumentoPdf=function(){A4J.AJAX.Submit('formularioUpload',null,{'similarityGroupingId':'j_id202'})}</script>"
        )

    def _documents_html(self):
        documents = self.draft.documents
        size = self.server.document_page_size
        shown = documents[:size] if size else documents
        rows = ""
        for number, d in enumerate(shown, 1):
            digest = (
                hashlib.sha1(d["content"], usedforsecurity=False).hexdigest()
                if self.server.digest_is_sha1
                else f"{(int(self.draft.id) * 977 + number):040x}"
            )
            link = (
                f"{self.server.root}Processo/update.seam?idBin={700000 + number}&amp;numeroDocumento={digest}"
                f"&amp;nomeArqProcDocBin={d['name']}"
            )
            doc_link = (
                '<a title="Visualizar"><i class="fa-file-text-o"></i></a>'
                if d.get("editor")
                else f'<a href="{link}" title="{d["name"]} ({len(d["content"]) // 1024 + 1},00 KB)">abrir</a>'
            )
            rows += (
                f'<tr class="rich-table-row"><td>{800000 + number}</td><td></td><td></td><td>1º Grau</td><td></td>'
                f"<td>{doc_link}</td>"
                f"<td>{d['description']}</td><td>{d['type']}</td><td></td><td></td><td></td></tr>"
            )
        pager = '<div class="rich-datascr" id="dsDocs"></div>' if size and len(documents) > size else ""
        header = '<thead><tr class="rich-table-subheader">' + "<th>c</th>" * 11 + "</tr></thead>"
        extra = self.server.document_extra_rows
        footer = f'<tfoot><tr class="rich-table-footer"><td colspan="11">{pager}</td></tr></tfoot>'
        return (
            f'<form id="fDocs"><table id="processoDocumentoGridList">{header}{footer}<tbody>{rows}{extra}</tbody>'
            "</table></form>"
        )

    def r_pdf_mode(self, url, fields, files, action):
        self.doc_mode = "PDF"
        return self._page(url)

    def r_html_mode(self, url, fields, files, action):
        self.doc_mode = "HTML"
        return self._page(url)

    def w_editor_save(self, url, fields, files, action):
        self.draft.documents.insert(
            0,
            {
                "name": "",
                "type": TYPES[int(fields["formularioUpload:cbTDDecoration:cbTD"][1:])],
                "description": fields["formularioUpload:ipDescDecoration:ipDesc"],
                "content": fields["docPrincipalEditorTextArea"].encode(),
                "editor": True,
            },
        )
        return self._page(url)

    def w_main_meta(self, url, fields, files, action):
        self.pending_main = {
            "type": TYPES[int(fields["formularioUpload:cbTDDecoration:cbTD"][1:])],
            "description": fields["formularioUpload:ipDescDecoration:ipDesc"],
        }
        return self._page(url)

    def r_progress(self, url, fields, files, action):
        return self._reply(url, "<span>progress</span>")

    def w_main_bytes(self, url, fields, files, action):
        name, content = files["uploadDocumentoPrincipalDecoration:uploadDocumentoPrincipal:file"]
        self.pending_main.update(name=name, content=content)
        return self._reply(url, "<p>uploaded</p>")

    def w_main_save(self, url, fields, files, action):
        main = self.pending_main
        self.draft.documents.insert(
            0,
            {
                "name": main["name"],
                "type": main["type"],
                "description": main["description"],
                "content": main["content"],
            },
        )
        self.draft.main_name = main["name"]
        return self._page(url)

    def w_register_rows(self, url, fields, files, action):
        entries = json.loads(json.loads(fields["jsonProcessoDocumento"])["array"])
        start = len(self.rows)
        for offset, entry in enumerate(entries):
            self.rows[str(start + offset)] = {"name": entry["nome"], "size": entry["tamanho"]}
        return self._page(url)

    def w_row_type(self, url, fields, files, action):
        key = action.rsplit(":", 1)[1]
        value = fields[f"formularioUpload:docs:{key}:tipoDoc"]
        self.rows[key]["type"] = TYPES[int(value[1:])]
        return self._page(url)

    def w_upload_bytes(self, url, fields, files, action):
        name, content = files["file[]"]
        row = next(row for row in self.rows.values() if row["name"] == name)
        ok = not any(part in name for part in self.server.refuse_bytes)
        if ok:
            row["content"] = content
        body = json.dumps({"requisicao": ok, "arquivos": [{"upload": ok, "nome": name, "tamanho": len(content)}]})
        return SimpleNamespace(
            status_code=200, url=url, content=body.encode(), text=body, headers={}, json=lambda: json.loads(body)
        )

    def w_row_update(self, url, fields, files, action):
        return self._page(url)

    def w_row_save(self, url, fields, files, action):
        key = action.rsplit(":", 1)[1]
        row = self.rows[key]
        silent = next((part for part in self.server.silent_unsaved_rows if part in row["name"]), None)
        if silent is not None:
            self.server.silent_unsaved_rows.remove(silent)
            return self._reply(url, self._draft_page())  # 200, no message, nothing kept
        refused = next((part for part in self.server.invalid_rows if part in row["name"]), None)
        if refused is not None:
            self.server.invalid_rows.remove(refused)
            return self._reply(url, self._draft_page() + '<span class="rich-messages-label">Erro: tipo inválido</span>')
        if "content" in row:
            self.draft.documents.append(
                {
                    "name": row["name"],
                    "type": row["type"],
                    # As TRF5 stores it (live run, 12/2026): the file name without .pdf, whatever descDoc said.
                    "description": row["name"].rsplit(".", 1)[0],
                    "number": fields[f"formularioUpload:docs:{key}:numeroDoc"],
                    "content": row["content"],
                    "confidential": f"formularioUpload:docs:{key}:sigDoc" in fields,
                }
            )
        return self._page(url)

    # Não Protocolados

    def _pending_page(self, rows_html="", pages=1, page=1):
        form = "consultaProcessoNaoProtocoladoForm"
        shown_name, shown_cpf = self.filter  # the search form echoes the filter of the result it shows
        search = (
            f'<form id="{form}"><input name="{form}:nomeParte:nomeParteDecoration:nomeParte" value="{shown_name}"/>'
            f'<input type="radio" name="{form}:numeroCPFCNPJ:numeroCPFCNPJRadioCPFCNPJ:j_id217" value="false"/>'
            f'<input type="radio" name="{form}:numeroCPFCNPJ:numeroCPFCNPJRadioCPFCNPJ:j_id217" value="true"/>'
            f'<input name="{form}:numeroCPFCNPJ:numeroCPFCNPJRadioCPFCNPJ:numeroCPFCNPJCPF" value="{shown_cpf}"/>'
            f'<input type="button" name="{form}:consulta" onclick="{a4j("act:r_pending_search", form)}"/></form>'
        )
        # Another list's datascroller, hidden, as on the real page: it is not this grid's pager.
        other = (
            '<form id="j_id166"><div class="rich-datascr" id="j_id166:outraLista:idPaginador" style=" ; display: none">'
            "</div></form>"
        )
        slider = ""
        if pages > 1:
            change = (
                "'A4J.AJAX.Submit('pg',event,{'similarityGroupingId':'pg:act:r_pending_page',"
                "'parameters':{'pg:act:r_pending_page':'pg:act:r_pending_page'}} )'"
            )
            numbers = f"'minValue':'1','maxValue':'{pages}','sliderValue':'{page}'"
            script = 'new Richfaces.Slider("pg:slider",{' + numbers + ",'onchange':" + change + "} )"
            slider = (
                '<form id="pg"><table class="rich-inslider rich-slider" id="pg:slider"><tr>'
                f'<td class="rich-inslider-left-num">1</td><td class="rich-inslider-right-num">{pages}</td>'
                f'<td><input class="rich-inslider-field-right rich-inslider-field" name="pg:slider" value="{page}"/></td>'
                f'<td><script type="text/javascript">{script}</script></td></tr></table>'
                '<input type="hidden" name="pg" value="pg"/></form>'
            )
        header = (
            '<thead><tr class="rich-table-subheader"><th></th><th>Todos</th><th>Processo</th><th>Situação</th></tr>'
            '</thead><tfoot><tr class="rich-table-footer"><td colspan="4"></td></tr></tfoot>'
        )
        return (
            f'{search}{other}<table id="consultaProcessoNaoProtocoladoGridList">{header}<tbody>{rows_html}</tbody>'
            f"</table>{slider}"
        )

    def _pending_row(self, position, page, draft):
        author = self.server.author_of(draft) or {"name": "SEM AUTOR"}
        passive = draft.passive[0]["name"] if draft.passive else "ENTE PÚBLICO"
        size = self.server.pending_page_size
        form = f"consultaProcessoNaoProtocoladoGridList:{position}:f"
        key = f"consultaProcessoNaoProtocoladoGridList:{position}:act:w_remove"
        remover = a4j(key, form, f",'parameters':{{'firstResult':{(page - 1) * size},'{key}':'{key}','page':{page}}}")
        link = (
            f"{self.server.root}Processo/update.seam?idProcesso={draft.id}&amp;id={draft.id}&amp;tab=form"
            f"&amp;ca={draft.token}&amp;cid=1"
        )
        row = (
            f'<tr class="rich-table-row"><td class="rich-table-cell table-toolbar"><form id="{form}"><div>'
            f'<a href="{link}" title="Abrir"><i class="fa fa-pencil"></i></a>'
            f'<a href="#" title="Remover" onclick="if (!confirm(\'Deseja realmente excluir o processo?\')) return false;;'
            f'{remover};return false;"><i class="fa fa-trash-o"></i></a></div>'
            f'<input type="hidden" name="{form}" value="{form}"/></form></td>'
            '<td class="rich-table-cell"><input type="checkbox"/></td>'
            '<td class="rich-table-cell"><span><div class="col-sm-12"><div><b>PROCEDIMENTO FICTÍCIO (000)</b>'
            f"<h6>Benefício Fictício</h6><h6></h6><div>{author['name']} X {passive}</div></div></div></span></td>"
            '<td class="rich-table-cell"></td></tr>'
        )
        if self.server.pending_row_override is not None:
            row = self.server.pending_row_override(draft, row)
        return row

    def _render_search(self, url, page, *, post=True):
        found, size = self.search, self.server.pending_page_size
        pages = max(1, -(-len(found) // size))
        shown = found[(page - 1) * size : page * size]
        self.page, self.page_rows = page, shown  # the Remover acts on a row of the page on screen, by position
        rows = "".join(self._pending_row(i, page, draft) for i, draft in enumerate(shown))
        body = self._pending_page(rows + self.server.pending_extra_rows, 1 if self.server.hide_slider else pages, page)
        return self._reply(url, body, state=not (post and self.server.stateless_pending))

    def r_pending_search(self, url, fields, files, action):
        form = "consultaProcessoNaoProtocoladoForm"
        name = fields.get(f"{form}:nomeParte:nomeParteDecoration:nomeParte", "").casefold()
        cpf = digits(fields.get(f"{form}:numeroCPFCNPJ:numeroCPFCNPJRadioCPFCNPJ:numeroCPFCNPJCPF", ""))
        found = []
        for draft in self.server.drafts.values():
            author = self.server.author_of(draft)
            if not (name or cpf):
                found.append(draft)  # no filter: every draft of the account
            elif author is None:
                continue  # a draft without an author is not found by a party search
            elif (cpf and author["cpf"] == cpf) or (name and name in author["name"].casefold()):
                found.append(draft)
            if draft.id in self.server.pending_duplicates and found and found[-1] is draft:
                found.append(draft)
        self.search = found
        self.filter = (fields.get(f"{form}:nomeParte:nomeParteDecoration:nomeParte", ""), cpf_text(cpf) if cpf else "")
        if self.server.filter_ignored:  # a validation answer that comes back with the account's whole listing
            self.search, self.filter = list(self.server.drafts.values()), ("", "")
            return self._reply(url, self._pending_page() + '<span class="rich-messages-label">Erro: filtro</span>')
        return self._render_search(url, self.server.first_page_shown)

    def r_pending_page(self, url, fields, files, action):
        return self._render_search(url, int(fields["pg:slider"]))

    def w_remove(self, url, fields, files, action):
        size = self.server.pending_page_size
        key = next(k for k in fields if k.endswith(":act:w_remove"))
        position = int(key.split(":")[1])
        expected = {"firstResult": str((self.page - 1) * size), "page": str(self.page)}
        posted = {name: fields.get(name) for name in expected}
        if posted != expected or position >= len(self.page_rows):
            self.server.remove_posts.append({**posted, "position": position, "draft": None})
            return self._reply(url, self._pending_page() + '<span class="rich-messages-label">Erro: linha</span>')
        draft = self.page_rows[position]
        self.server.remove_posts.append({**expected, "position": position, "draft": draft.id})
        if self.server.after_remove is not None:
            self.server.after_remove()
        if not self.server.remove_noop:
            self.server.drafts.pop(draft.id, None)
            self.server.removed.append(draft.id)
            self.search = [item for item in self.search or [] if item.id != draft.id]
        return self._render_search(url, 1)
