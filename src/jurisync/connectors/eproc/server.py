"""Eproc MCP server for every configured Eproc portal. Read-only toward the portal, except that opening the document
of a pending intimação may register its ciência. eproc_get_process never refuses for that: it reads the lawyer's
pending queues first and reports what the read did in its ``ciencia`` block, for the client's agent to decide.

Each portal keeps its own session: the Selenium login runs once per portal;
later calls reuse the authenticated cookies and re-read the panel. A call the portal answers with its login page
logs in again once and is repeated.
"""

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from jurisync import customers, portals
from jurisync.connectors.eproc.auth import is_panel
from jurisync.connectors.eproc.client import QUEUE_KINDS, _response_error, auth_method, authenticate, request
from jurisync.connectors.eproc.consulta import MAX_SEARCH_PAGES, search_processes, search_term
from jurisync.connectors.eproc.counters import read_counters
from jurisync.connectors.eproc.filtros import by_process, intimation_dates, page_count, process_digits
from jurisync.connectors.eproc.hearings import MAX_HEARING_PAGES, list_hearings
from jurisync.connectors.eproc.listas import (
    CUSTAS,
    MAX_MESSAGE_PAGES,
    MESSAGE_FILTERS,
    PREPARED,
    list_custas,
    list_messages,
    list_paradas,
    list_prepared,
)
from jurisync.connectors.eproc.notices import list_notices
from jurisync.connectors.eproc.parsers import PRAZO_FILTER
from jurisync.connectors.eproc.process import MAX_EVENT_PAGES, fetch_process
from jurisync.connectors.eproc.report import BUDGET_NOTE, MAX_REPORT_PAGES, list_processes
from jurisync.core import a3, certificate, ciencia, intimacao, remoteid
from jurisync.core.mcp import (
    MAY_GIVE_CIENCIA,
    READ_ONLY,
    JurisyncServer,
    require_success,
    serve,
    tool_errors,
)
from jurisync.core.responses import DATES, ENVELOPE, iso_dates, listing
from jurisync.core.session_pool import SessionExpired, SessionPool
from jurisync.customers import load_env_file
from jurisync.portals import PORTAL_HELP, offer_portals


def refresh_panel(portal, value):
    session, _, panel_url = value
    response, body = request(session, "GET", panel_url, portal=portal)
    if _response_error(response, body) or not is_panel(body):
        return None
    return session, body, panel_url


sessions = SessionPool(login=authenticate, refresh=refresh_panel, close=lambda value: value[0].close())


def configured_portals():
    """Eproc portals whose login is set in the current credentials; ``()`` when none is. A certificate portal needs
    the A1 only (its authenticator is read when the portal asks for a code); a password or A3 portal needs its
    authenticator too. An A3 portal is ready only on the office's own computer: hosted, the token is not there
    (``a3.require_local``), unless the office's Certisign cloud A3 is signed by the server (``core.remoteid``)."""

    def ready(config):
        method = auth_method(config.key)
        authenticator = config.env("2FA_DATA") or config.env("2FA_QR")
        if method == "a3_totp":
            return authenticator and a3.available()
        if method.startswith("certificate"):
            # The A1 is the login; the authenticator is read only if the portal asks for a code after it (TJSE opens
            # the panel with the certificate alone).
            return certificate.is_configured()
        return authenticator and config.env("USERNAME") and config.env("PASSWORD")

    return customers.profile_portals(key for key in portals.keys("eproc") if ready(portals.eproc(key)))


def expired(result):
    """A result whose page was the portal's login page. Such a read stopped before any document was opened."""
    if "session_expired" in result.get("diagnostics", []):
        raise SessionExpired("eproc session expired")
    return result


def create_server(keys=None):
    keys = tuple(keys or portals.keys("eproc"))

    class ToolTypes:
        if TYPE_CHECKING:
            type Portal = str
            type Queue = str
            type Prazo = str
            type Message = str
            type Prepared = str
            type Custas = str
        else:
            Portal = Annotated[Literal[keys], Field(description=PORTAL_HELP)]
            Queue = Literal[tuple(QUEUE_KINDS)]
            Prazo = Literal[tuple(PRAZO_FILTER)]
            Message = Literal[tuple(MESSAGE_FILTERS)]
            Prepared = Literal[tuple(PREPARED)]
            Custas = Literal[tuple(CUSTAS)]

        Process = Annotated[
            str | None,
            Field(description="Only this process (CNJ number, e.g. '5000001-00.2026.4.04.7200'), among the rows read."),
        ]

    server = JurisyncServer("eproc")

    def call(portal, read):
        with tool_errors("Eproc"):
            return require_success(
                "Eproc",
                sessions.run(
                    portal,
                    lambda value: expired(
                        read(session=value[0], panel_html=value[1], panel_url=value[2], portal=portal)
                    ),
                ),
            )

    QUEUE_DATES = ("requestedAt", "deadlineStart", "deadlineEnd", "sessionStart", "sessionEnd")

    def enveloped(result, dates, max_pages=None, process_number=None):
        """The common list envelope, the items' ``dates`` in ISO; ``next`` only when pages remain that a larger maxPages
        reaches (the pager's count, or one estimated from the rows of a page: ``filtros.page_count``).

        With ``process_number`` only that process' rows stay (``filtros.by_process``)."""
        result, total = by_process(result, process_number)
        for item in result["items"]:
            iso_dates(item, *dates)
        pagination = result.get("pagination") or {}
        pages = page_count(pagination) or 0
        more = None
        budget = BUDGET_NOTE in result.get("notes", [])
        if max_pages and not pagination.get("complete") and not budget and max_pages < min(pages, MAX_REPORT_PAGES):
            more = {"maxPages": min(pages, MAX_REPORT_PAGES)}
        return {**result, **listing(result["items"], total=total, more=more)}

    @server.tool(
        name="eproc_list_intimacoes",
        title="List Eproc intimações",
        description=(
            "List the lawyer's citações/intimações of an Eproc portal. Without queue: what needs attention, the "
            "pending queues (awaiting ciência or the DJEN publication) and the open deadlines together, each "
            "intimação once. Read-only: opens no intimação.\n"
            "Cost: queue reads that queue only (counts of every queue: eproc_get_counters); processNumber keeps "
            "one process among the rows read.\n"
            "Answer: "
            + intimacao.DESCRIPTION
            + " Rows carry queue, cienciaPendente (about this row only: the ciência check of eproc_get_process "
            "covers the whole process), processNumber, court, parties, class, subject, deadlineEvent, "
            "requestedAt, deadlineStart and deadlineEnd. " + DATES + " " + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_intimacoes(
        portal: ToolTypes.Portal,
        queue: Annotated[
            ToolTypes.Queue | None,
            Field(
                description=(
                    "Omit for what needs attention. 'pending': awaiting ciência or publication; 'pending_urgent', "
                    "'pending_agreement', 'art334': the other pending queues; 'open_deadlines': prazo aberto, deadline "
                    "running; 'urgent': open urgent deadlines; 'due_today': deadlines ending today; "
                    "'expired_deadline': deadlines that ended in the last 30 days (decurso de prazo); 'hearing_notice': "
                    "intimações de pauta."
                )
            ),
        ] = None,
        processNumber: ToolTypes.Process = None,
    ) -> dict[str, Any]:
        with tool_errors("Eproc"):
            wanted = process_digits(processNumber)
        result = call(portal, lambda **context: list_notices(queue, **context))
        return enveloped(result, QUEUE_DATES, process_number=wanted)

    @server.tool(
        name="eproc_get_counters",
        title="Get Eproc panel counters",
        description=(
            "Read the counters of the lawyer's Eproc panel. panel: each fieldset the panel fills (citações/intimações, "
            "audiências, perícias, conciliações, depósitos judiciais, petições iniciais preparadas, movimentações "
            "pendentes, recursos, substabelecimentos...) with label and count per counter; a fieldset the portal fails "
            "to answer carries error. instances: the citações/intimações counters of every instance tab of the panel "
            "(the portal's own section, the court of appeal, sister sections), named as the eproc_list_intimacoes "
            "queues; current=true is the instance this portal lists, the others are read in their own portal. "
            "dueToday: deadlines ending today. "
            "Read-only: opens nothing."
        ),
        annotations=READ_ONLY,
    )
    def eproc_get_counters(portal: ToolTypes.Portal) -> dict[str, Any]:
        return call(portal, lambda **context: read_counters(**context))

    @server.tool(
        name="eproc_list_audiencias",
        title="List Eproc audiências",
        description=(
            "List the lawyer's audiências in an Eproc portal from the panel's lists: upcoming (default, soonest "
            "first), held or not held (latest first), each with its conciliation twin. Use it for the hearing "
            "agenda (one process: eproc_get_process). Read-only: nothing is opened, no ciência.\n"
            "Cost: one page of each list by default; maxPages reads more; kind reads only one of the two.\n"
            "Answer: kind (audiencia or conciliacao), processNumber, court, parties, event, location, start and "
            "end, date (items without one come last) and observation; lists[] says what each list gave (problem "
            "when it could not be read). " + DATES + " " + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_audiencias(
        portal: ToolTypes.Portal,
        situation: Annotated[
            Literal["upcoming", "held", "not_held"],
            Field(
                description=(
                    "'upcoming': designada, redesignada, prorrogada, adiada, antecipada; 'held': realizadas; "
                    "'not_held': canceladas or não realizadas."
                )
            ),
        ] = "upcoming",
        kind: Annotated[
            Literal["audiencia", "conciliacao"] | None,
            Field(description="Only the hearings list or only the conciliation list; both when omitted."),
        ] = None,
        processNumber: Annotated[
            str | None,
            Field(description="CNJ number with punctuation: keep only this process' audiências."),
        ] = None,
        maxPages: Annotated[
            int,
            Field(ge=1, le=MAX_HEARING_PAGES, description="Pages of each list to read when the portal pages it."),
        ] = 1,
        offset: Annotated[
            int,
            Field(ge=0, description="Items to skip, from next when an answer was cut to fit the size budget."),
        ] = 0,
    ) -> dict[str, Any]:
        result = call(
            portal,
            lambda **context: list_hearings(
                situation, kind, processNumber, max_pages=maxPages, offset=offset, **context
            ),
        )
        for hearing in result.get("audiencias") or []:
            iso_dates(hearing, "start", "end")
        return result

    @server.tool(
        name="eproc_list_processes",
        title="List Eproc lawyer processes",
        description=(
            "List the authenticated lawyer's own processes (Relação de Processos); not a court-wide search (that "
            "is eproc_search_processes). Baixados (archived) stay out unless includeArchived=true. Read-only.\n"
            "Cost: maxPages of 50 rows; prazo (the intimação deadline state) and intimationDateFrom/To each cost "
            "one more request; latestMovementFirst orders by the latest movement.\n"
            "Answer: processNumber, parties (pole; the procedural role is in eproc_get_process), class, subject, "
            "last event, dates, claim value; pagination.totalItems is the portal's count and "
            "pagination.complete=false means rows remain unread. Details and documents: eproc_get_process. "
            + DATES
            + " "
            + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_processes(
        portal: ToolTypes.Portal,
        maxPages: Annotated[
            int,
            Field(ge=1, le=MAX_REPORT_PAGES, description="Pages to read (50 rows each, more on some portals)."),
        ] = 1,
        includeArchived: Annotated[
            bool | None,
            Field(
                description="true also lists baixados (Listar processos baixados); omitted: the portal's default, without them."
            ),
        ] = None,
        prazo: Annotated[
            ToolTypes.Prazo | None,
            Field(description="Only processes whose intimação deadline is in this state; omitted: all."),
        ] = None,
        latestMovementFirst: Annotated[
            bool,
            Field(description="true: latest movement first (the panel's Últimas movimentações)."),
        ] = False,
        intimationDateFrom: Annotated[
            str | None,
            Field(
                pattern=r"^\d{4}-\d{2}-\d{2}$",
                description="YYYY-MM-DD, first intimation day (Data Início; Data da Intimação where it is the only one).",
            ),
        ] = None,
        intimationDateTo: Annotated[
            str | None,
            Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD, last intimation day (Data Fim)."),
        ] = None,
        processNumber: ToolTypes.Process = None,
    ) -> dict[str, Any]:
        with tool_errors("Eproc"):
            wanted = process_digits(processNumber)
            start, end = intimation_dates(intimationDateFrom, intimationDateTo)
        result = call(
            portal,
            lambda **context: list_processes(
                max_pages=maxPages,
                include_archived=includeArchived,
                prazo=prazo,
                latest_first=latestMovementFirst,
                date_from=start,
                date_to=end,
                **context,
            ),
        )
        return enveloped(result, ("lastEventAt", "filedAt"), maxPages, wanted)

    @server.tool(
        name="eproc_search_processes",
        title="Search Eproc court processes",
        description=(
            "Search the court (Consulta Processual) by party name, CPF/CNPJ, OAB or originating process number, with "
            "exactly one criterion per call. A court-wide public search: it returns other lawyers' and third parties' "
            "processes, unlike eproc_list_processes (the lawyer's own Relação). Read-only.\n"
            "Cost: one request for the search page plus one per result page (maxPages); includeClosed adds baixados.\n"
            "Answer: processes (processNumber, caseClass, parties with pole, subject, court, status, filedAt and the "
            "portal's other columns in extra). " + ENVELOPE + " " + DATES + " Details and documents: eproc_get_process."
        ),
        annotations=READ_ONLY,
    )
    def eproc_search_processes(
        portal: ToolTypes.Portal,
        partyName: Annotated[
            str | None, Field(description="Party name, at least name and surname (Nome da Parte).")
        ] = None,
        taxId: Annotated[
            str | None, Field(description="CPF (11 digits) or CNPJ (14), digits with optional . - / punctuation.")
        ] = None,
        oab: Annotated[
            str | None, Field(description="OAB registration: UF and number, e.g. 'SC123456' or '12345/SC'.")
        ] = None,
        originNumber: Annotated[
            str | None, Field(description="Originating or related process number (Originário/Relacionado).")
        ] = None,
        includeClosed: Annotated[bool, Field(description="true also shows baixados (Exibir Baixados).")] = False,
        maxPages: Annotated[int, Field(ge=1, le=MAX_SEARCH_PAGES, description="Result pages to read.")] = 1,
    ) -> dict[str, Any]:
        with tool_errors("Eproc"):
            term = search_term(party_name=partyName, tax_id=taxId, oab=oab, origin_number=originNumber)
        return call(
            portal,
            lambda **context: search_processes(term, include_closed=includeClosed, max_pages=maxPages, **context),
        )

    @server.tool(
        name="eproc_list_mensagens",
        title="List Eproc messages",
        description=(
            "Read the lawyer's Caixa de Mensagens (court notices sent through the portal), unread or read. Only the "
            "list is read: no message is opened, since opening one marks it read. "
            "status picks the portal's own filter; page is the portal's page (0-based) and offset continues a page cut "
            "to fit the answer: follow next. notes says when the portal has rows this call could not reach. "
            "Rows: sentAt (ISO), title, text as the list shows it (CPFs masked). "
            + ENVELOPE
            + " "
            + DATES
            + " Read-only."
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_mensagens(
        portal: ToolTypes.Portal,
        status: Annotated[
            ToolTypes.Message,
            Field(description="'unread': não lidas (the portal's default view); 'read': lidas."),
        ] = "unread",
        page: Annotated[
            int, Field(ge=0, le=MAX_MESSAGE_PAGES - 1, description="Portal page to read (0-based), from next.page.")
        ] = 0,
        offset: Annotated[int, Field(ge=0, description="Messages of that page to skip, from next.offset.")] = 0,
    ) -> dict[str, Any]:
        return call(portal, lambda **context: list_messages(status, page, offset, **context))

    @server.tool(
        name="eproc_list_paradas",
        title="List Eproc system outages and deadline suspensions",
        description=(
            "Read the portal's Relatório de Paradas: system outages, whether each one extended deadlines "
            "(prorrogação de prazo), and the dates deadlines were suspended. Use it to check whether a deadline's "
            'final day moved; the portal\'s own "Final Prazo" is what the queues show. One page, no parameters. '
            "paradas: description, prorrogacao (true/false, null when the portal says neither), start, end (ISO); "
            "suspensoes: date (ISO), type. " + ENVELOPE + " " + DATES + " Read-only."
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_paradas(portal: ToolTypes.Portal) -> dict[str, Any]:
        return call(portal, list_paradas)

    @server.tool(
        name="eproc_list_peticoes_preparadas",
        title="List Eproc prepared filings",
        description=(
            "List what the lawyer prepared in the portal and has not filed yet: petições iniciais pendentes de "
            "distribuição or movimentações pendentes (petições intercorrentes). A draft left here was not filed, so a "
            "deadline may be at risk. Only the list is read; nothing is distributed or filed. "
            "kind picks the list; one page. "
            "Rows: processNumber (when the row shows one) and columns (each cell under its header, dates ISO). An empty list is reported only when the page says so; another layout is an error. "
            "notes flags that this list was not checked against real rows and any row whose cells did not match the "
            "headers (kept unlabelled in cells). " + ENVELOPE + " " + DATES + " Read-only."
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_peticoes_preparadas(
        portal: ToolTypes.Portal,
        kind: Annotated[
            ToolTypes.Prepared,
            Field(
                description="'iniciais': petições iniciais pendentes de distribuição; 'movimentacoes': movimentações pendentes."
            ),
        ] = "iniciais",
    ) -> dict[str, Any]:
        return call(portal, lambda **context: list_prepared(kind, **context))

    @server.tool(
        name="eproc_list_custas",
        title="List Eproc generated payment guias",
        description=(
            "List the guias the user already generated in the portal: custas, or depósitos judiciais. A portal whose "
            "menu has no such list answers not_available. Nothing is generated or paid. "
            "kind picks the list; one page. "
            "Rows: processNumber (when shown) and columns (each cell under its header, dates ISO). An empty list is reported only when the page says so; another layout is an error. "
            "notes flags that this list was not checked against real rows and any row whose cells did not match the "
            "headers (kept unlabelled in cells). " + ENVELOPE + " " + DATES + " Read-only."
        ),
        annotations=READ_ONLY,
    )
    def eproc_list_custas(
        portal: ToolTypes.Portal,
        kind: Annotated[
            ToolTypes.Custas,
            Field(description="'custas': guias de custas; 'depositos': guias de depósito judicial."),
        ] = "custas",
    ) -> dict[str, Any]:
        return call(portal, lambda **context: list_custas(kind, **context))

    @server.tool(
        name="eproc_get_process",
        title="Get Eproc process context",
        description=(
            "Read one Eproc process: parties, events, document inventory and, with documentIds, the texts of "
            "those documents. "
            + ciencia.NOTICE
            + ": here, documentIds of a process with a citação/intimação awaiting ciência (cienciaPendente in "
            "eproc_list_intimacoes); without documentIds nothing is opened and the block says whether one is "
            "pending.\n"
            "Cost: when the timeline is incomplete, or with inventory='tree', the Árvore lists"
            " every document, 150 per answer (inventory.next); save=true stores the read documents.\n"
            "Answer: timeline, documentInventory, prazos (each intimação's deadline), "
            "metadata.additionalInformation, audiencias, pericias, ciencia. " + DATES
        ),
        annotations=MAY_GIVE_CIENCIA,
    )
    def eproc_get_process(
        portal: ToolTypes.Portal,
        processNumber: Annotated[
            str,
            Field(min_length=1, description="CNJ process number with punctuation, e.g. '5004320-76.2026.4.04.7104'."),
        ],
        scope: Annotated[
            Literal["latest", "page"],
            Field(description="'page': loaded events. 'latest': newest date only."),
        ] = "page",
        documentIds: Annotated[
            list[Annotated[str, Field(min_length=1)]],
            Field(
                max_length=5,
                description="JSON list of document ids from documentInventory (looked up in all of it, whatever the scope).",
            ),
        ] = [],
        save: Annotated[
            bool,
            Field(description="true returns savedAs file names (shared documents folder)."),
        ] = False,
        inventory: Annotated[
            Literal["auto", "timeline", "tree"],
            Field(description="'auto': list the Árvore only when the timeline is incomplete. 'tree' or 'timeline'."),
        ] = "auto",
        inventoryOffset: Annotated[
            int,
            Field(
                ge=0, description="First documentInventory entry to show when the Árvore was listed (inventory.next)."
            ),
        ] = 0,
        maxEventPages: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_EVENT_PAGES,
                description="Event pages to read. Deadlines cover loaded events only. Check pagination.complete.",
            ),
        ] = MAX_EVENT_PAGES,
        includeExtras: Annotated[
            bool,
            Field(description="false skips additional information, hearings and exams, saving up to three requests."),
        ] = True,
    ) -> dict[str, Any]:
        result = call(
            portal,
            lambda **context: fetch_process(
                processNumber,
                scope,
                documentIds or None,
                save=save,
                inventory=inventory,
                inventory_offset=inventoryOffset,
                include_extras=includeExtras,
                max_event_pages=maxEventPages,
                **context,
            ),
        )
        iso_dates((result.get("metadata") or {}).get("cover") or {}, "filedAt")
        for document in result.get("documentInventory") or []:
            iso_dates(document, "date")
        for event in result.get("timeline") or []:
            iso_dates(event, "dateTime")
        for hearing in result.get("audiencias") or []:
            iso_dates(hearing, "start", "end")
        for prazo in result.get("prazos") or []:
            iso_dates(prazo, "dateTime")
        block = result.get("ciencia") or {}
        for row in block.get("intimacoes") or []:
            iso_dates(row, *QUEUE_DATES)
        for marker in block.get("eventos") or []:
            iso_dates(marker, "dateTime")
        return result

    @server.tool(
        name="eproc_verify_a3_code",
        title=remoteid.AUTHORIZE_TITLE,
        description=remoteid.AUTHORIZE_DESCRIPTION,
        annotations=READ_ONLY,
    )
    def eproc_verify_a3_code(
        code: Annotated[str, Field(pattern=r"^\s*\d{6}\s*$", description=remoteid.CODE_DESCRIPTION)],
    ) -> dict[str, Any]:
        with tool_errors("Eproc"):
            return remoteid.authorize(code)

    return server


def main():
    load_env_file()
    keys = configured_portals() or portals.keys("eproc")
    sessions.only(keys)
    server = create_server(keys)
    offer_portals(server, keys)
    serve(server, on_exit=sessions.close)


if __name__ == "__main__":
    main()
