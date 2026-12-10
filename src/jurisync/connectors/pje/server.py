"""PJe MCP server: TRF1/TRF5/TJAP process context, the Expedientes panel, Push, and TRF5 drafts.

Authenticated sessions stay in memory per portal for the life of the server,
so consecutive calls skip the password/certificate + TOTP login.
"""

import contextvars
import json
import logging
import threading
from datetime import date, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field, StringConstraints

from jurisync import customers, portals
from jurisync.connectors.pje import filing, legacy
from jurisync.connectors.pje.acervo import read_acervo
from jurisync.connectors.pje.audiencias import read_pauta
from jurisync.connectors.pje.auth.sessions import auth_method, is_authenticated
from jurisync.connectors.pje.filing import diagnostics as filing_diagnostics
from jurisync.connectors.pje.filing import run as filing_run
from jurisync.connectors.pje.filing.generic import catalog_of
from jurisync.connectors.pje.filing.local import CreationAmbiguous
from jurisync.connectors.pje.inbox import bucket_situation, read_counters, read_inbox
from jurisync.connectors.pje.parsers import iso_pt, parties_of_sides, party_entries
from jurisync.connectors.pje.process import (
    fetch_process,
    login_portal,
    movement_candidates,
    read_documents,
    require_own_number,
)
from jurisync.connectors.pje.push import read_push
from jurisync.core import a3, calls, certificate, ciencia, credentials, errors, handoff, intimacao, remoteid
from jurisync.core.contracts import FilingGuide, FilingOption, FilingOptionsPage, FilingSubject, FilingSubjectPage
from jurisync.core.documents import validate_document_ids
from jurisync.core.errors import InputError, JurisyncError, NotFound, NotSupported, PortalError, WritesDisabled
from jurisync.core.filing.catalog import render_guide
from jurisync.core.mcp import (
    DESTRUCTIVE,
    MAY_GIVE_CIENCIA,
    READ_ONLY,
    WRITE,
    JurisyncServer,
    require_success,
    sanitize_diagnostics,
    serve,
    tool_error,
    tool_errors,
)
from jurisync.core.redaction import mask_email
from jurisync.core.responses import (
    BUDGET,
    ENVELOPE,
    MARGIN,
    TEXT_BUDGET,
    camel,
    compact,
    fit_texts,
    iso_dates,
    listing,
    more_pages,
    slice_budget,
)
from jurisync.core.runs import run_directory
from jurisync.core.session_pool import SessionPool
from jurisync.customers import load_env_file
from jurisync.portals import PORTAL_HELP, offer_portals

DRAFT_PORTAL_HELP = (
    f"PJe portal of the drafts (default {filing.DEFAULT_PORTAL}): only a portal with a filing profile, today "
    + ", ".join(sorted(filing.supported_portals()))
    + "."
)
if TYPE_CHECKING:
    type Portal = str
    type DraftPortal = str
else:
    Portal = Annotated[Literal[portals.keys("pje")], Field(description=PORTAL_HELP)]
    # Only the portals with a filing profile, never every PJe court. With one profile the schema is a "const", which
    # ``offer_portals`` keeps as it is (never widened to the office's other portals); an office without that portal is
    # refused by the pool before any login.
    DraftPortal = Annotated[Literal[tuple(sorted(filing.supported_portals()))], Field(description=DRAFT_PORTAL_HELP)]
RunId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
DraftReadStage = Literal["classification", "subject-options", "pending"]
DraftWriteStage = Literal[
    "create",
    "create-fill",
    "fill",
    "resume",
    "subject",
    "author",
    "public-bodies",
    "attorney",
    "characteristics",
    "main-document",
    "supporting-documents",
    "documents",
]

log = logging.getLogger(__name__)


def configured_portals():
    """PJe portals this account can log in to: an authenticator plus the A1 (or the A3 token) where the portal takes
    it, else a username and password. Empty when none is; read through the credential scope (the office, hosted).
    An A3 portal is ready only on the office's own computer: hosted, the token is not there (``a3.require_local``), and
    the Certisign cloud A3 the server signs through RemoteID-linux does not sign the SSO's MD5 challenge."""

    def ready(key):
        config, method = portals.pje(key), auth_method(key)
        if method == "a3_totp":
            return a3.available(md5=True)
        if config.pje1x:
            # PJe 1.x (no SSO): the A1 signs the login page's challenge and no authenticator code is asked.
            return method == "certificate_totp" and certificate.is_configured()
        # The national SSO asks the authenticator code on every login, with the A1 or the password alike.
        if not (config.env("2FA_DATA") or config.env("2FA_QR")):
            return False
        if method == "certificate_totp":
            return certificate.is_configured()
        return bool(config.env("USERNAME") and config.env("PASSWORD"))

    return customers.profile_portals(key for key in portals.keys("pje") if ready(key))


sessions = SessionPool(
    login=lambda portal: login_portal(portal)[0],
    refresh=lambda portal, session: session if is_authenticated(session, portal) else None,
    close=lambda session: session.close(),
)


DRAFTS_DISABLED = WritesDisabled(
    "PJe draft writes are disabled for this office.", setting="PJE_ALLOW_DRAFT_WRITES=true"
)


def draft_writes_enabled():
    """Draft writes are opt-in per account: hosted, the office's own setting; locally, the environment."""
    return credentials.env("PJE_ALLOW_DRAFT_WRITES") == "true"


def _notifications(portal, read, process_number=None):
    with tool_errors("PJe"):
        if process_number:
            require_own_number(portal, process_number)  # before the session: a wrong court never costs a login
        return _answered(sessions.run(portal, lambda session: read(portal, session=session)))


def _answered(result):
    """A PJe answer: the connector error check, then camelCase keys (``responses.camel``), before any budget is applied."""
    return camel(require_success("PJe", result))


def _process_dates(result):
    """Convert process metadata, timeline and movement candidate dates to ISO."""
    metadata = result.get("metadata") or {}
    for key in ("filedAt", "lastDistribution"):
        if key in metadata:
            metadata[key] = iso_pt(metadata[key])
    for day in [*(result.get("timeline") or []), *(result.get("movementCandidates") or [])]:
        if isinstance(day, dict) and "date" in day:
            day["date"] = iso_pt(day["date"])
    return result


MAX_LIST_PAGES = 50
MAX_TIMELINE_PAGES = 20


def _inbox_envelope(result, max_pages):
    """The common list envelope over the rows of every inbox (rows stay inside their inbox). A reader that knows the
    portal's own count (PJe-JT) sets ``total``; otherwise the inboxes' totals add up, or the bucket's counter when
    the region tree leads to fewer rows."""
    boxes = result.get("inboxes") or []
    for box in boxes:
        for row in box.get("rows") or []:
            if "ciencia" in row:
                row["cienciaDada"] = row.pop("ciencia")
    if "total" in result:
        total = result["total"]
    else:
        shortfall = (result.get("bucketShortfall") or {}).get("bucketCount") or 0
        total = max(sum(box.get("total") or 0 for box in boxes), shortfall)
    return {
        **result,
        "returned": sum(len(box.get("rows") or []) for box in boxes),
        "total": total,
        "next": more_pages(boxes, max_pages, MAX_LIST_PAGES),
    }


def _acervo_envelope(result, max_pages, offset=0):
    """The common list envelope of the Acervo: ``next`` shows the rest of the items read when they did not fit the
    answer budget (``offset``), then reads the jurisdictions left unread, then deeper pages."""
    items = [
        {
            **{key: value for key, value in item.items() if key != "partes"},
            "parties": parties_of_sides(item.get("partes"), include_other_party_count=True),
        }
        for item in result.get("items") or []
    ]
    rest = len(compact({key: value for key, value in result.items() if key != "items"}))
    shown = slice_budget(items, offset=offset, reserve=rest, budget=BUDGET)
    if offset + len(shown) < len(items):
        return {**result, **listing(shown, total=result.get("total"), more={"offset": offset + len(shown)})}
    reset = {"offset": 0} if offset else {}
    boxes = [box for node in result.get("jurisdictions") or [] for box in node.get("boxes") or [node]]
    deeper = more_pages(boxes, max_pages, MAX_LIST_PAGES)
    if not result.get("notRead"):
        return {**result, **listing(shown, total=result.get("total"), more=deeper and {**deeper, **reset})}
    more = {"regions": result["notRead"], "maxPages": max_pages, **reset}
    if deeper:
        result = {
            **result,
            "note": f"{result.get('note', '')} Boxes already read have pages left: after notRead, call again without "
            f"regions and with maxPages={deeper['maxPages']}.".strip(),
        }
    return {**result, **listing(shown, total=result.get("total"), more=more)}


def _pauta_envelope(result, max_pages, offset=0):
    """The common list envelope of the pauta: items that do not fit the answer come with ``next.offset``; when the
    pages read did not reach the portal's count, ``next.maxPages`` reads further."""
    items = result.get("items") or []
    rest = len(compact({key: value for key, value in result.items() if key != "items"}))
    shown = slice_budget(items, offset=offset, reserve=rest, budget=BUDGET)
    if offset + len(shown) < len(items):
        more = {"offset": offset + len(shown)}
    else:
        more = more_pages([result], max_pages, MAX_LIST_PAGES)
        more = more and {**more, **({"offset": 0} if offset else {})}
    return {**result, **listing(shown, total=result.get("total"), more=more)}


def _push_item(item):
    """A Push row with empty texts as None, the inclusion date in ISO and the alternate e-mail masked."""
    item = {key: (None if value == "" else value) for key, value in item.items()}
    item["alternateEmail"] = mask_email(item.get("alternateEmail"))
    return iso_dates(item, "registeredAt")


def _window(date_from, date_to):
    """The pauta's start-date interval: today (or dateFrom) to 90 days after it, unless dateTo says otherwise."""
    first = date.fromisoformat(date_from) if date_from else date.today()
    last = date.fromisoformat(date_to) if date_to else first + timedelta(days=90)
    if last < first:
        raise InputError("dateTo must not be before dateFrom")
    return first.isoformat(), last.isoformat()


def draft_paths(run_id):
    directory = run_directory(run_id)
    return directory / "pedido.json", directory / "checkpoint.json"


BACKGROUND_STAGES = frozenset({"create-fill", "fill", "resume"})
# Fills take minutes, longer than a tool call may last, so they run in a thread of this server and report through
# pje_get_draft_status. A fill that fails before its checkpoint exists can only leave its error here. Both are keyed
# by (tenant, runId), the identity the session pool uses: two offices may pick the same run name.
fill_jobs = {}
fill_errors = {}


def _job_key(run_id):
    return (credentials.tenant(), run_id)


MAX_BACKGROUND_ERROR = 800


def _background_error(error: BaseException) -> str:
    """What a background fill keeps for pje_get_draft_status: an anticipated error as the core renders it (code, fixed
    text and next step, e.g. until when a refused login waits), sanitized and bounded, or a fixed line with a
    reference for anything else. Its text and traceback are never logged (they may name a file or a party); the log
    gets its class, and in the local diagnostic mode its code locations (``filing.diagnostics``)."""
    if isinstance(error, JurisyncError) and (problem := errors.describe(error)) is not None:
        return errors.render("PJe draft", problem, sanitize_diagnostics)[:MAX_BACKGROUND_ERROR]
    ref = calls.current() or calls.new_id()
    filing_diagnostics.stopped(log, f"background draft fill failed (ref={ref})", error, logging.ERROR)
    return f"[unexpected] A preparação parou por um erro inesperado (ref={ref})."


def _pooled():
    """What a draft write runs on: the pooled session, opened only when the run needs it (a fill reuses and refreshes
    it, so a fill and its retries do not log in again each time), and dedicated logins under the same pool's rules
    (``filing.fresh_opener``): creating a draft opens exactly one of those, never the pooled session first."""
    return {"sessions": sessions.session, "fresh_sessions": filing.fresh_opener(sessions)}


def _fill_job(run_id, stage):
    key = _job_key(run_id)  # the job runs in a copy of the caller's context, so this is the caller's tenant
    request, checkpoint = draft_paths(run_id)
    try:
        # The guards (portal allowed, run pinned to this portal and office) run before any login.
        filing.preflight(stage, str(request), str(checkpoint))
        filing.run_stage(stage, request_path=str(request), checkpoint_path=str(checkpoint), **_pooled())
        fill_errors.pop(key, None)
    except BaseException as error:  # noqa: BLE001 - background job boundary: the error is kept for pje_get_draft_status
        fill_errors[key] = _background_error(error)


def _start_fill(run_id, requested):
    # `resume` is `fill` under the name an agent reaches for after a failure: it continues the run's own draft,
    # skipping the phases already recorded and sending only the documents PJe's list still lacks.
    stage = "fill" if requested == "resume" else requested
    if not draft_writes_enabled():
        raise tool_error("PJe draft", DRAFTS_DISABLED)
    key = _job_key(run_id)
    running = fill_jobs.get(key)
    if running is not None and running.is_alive():
        return {"runId": run_id, "success": True, "stage": requested, "state": "already-running"}
    request, checkpoint = draft_paths(run_id)
    with tool_errors("PJe draft"):
        filing.preflight(stage, str(request), str(checkpoint))
        filing.validate_local_request(str(request))
        # A checkpoint whose creation never got as far as the reservation (a login that did not go through, a busy
        # login slot) is created again in the same run; the run itself checks its office, portal and documents.
        saved = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
        if stage == "create-fill" and saved.get("draftId"):
            raise tool_error("PJe draft", InputError("This run already has a draft; use stage fill to continue it"))
        if saved.get("creating") and not saved.get("draftId"):
            raise tool_error(
                "PJe draft", CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
            )
        if stage == "fill" and not saved.get("draftId"):
            raise tool_error("PJe draft", InputError("This run has no draft yet; use stage create-fill"))
    fill_errors.pop(key, None)
    # A new thread starts with an empty context: carry the caller's credential scope (the office, when hosted).
    context = contextvars.copy_context()
    job = threading.Thread(target=context.run, args=(_fill_job, run_id, stage), name=f"pje-fill-{run_id}", daemon=True)
    fill_jobs[key] = job
    job.start()
    return {
        "runId": run_id,
        "success": True,
        "stage": requested,
        "state": "started",
        "next": "Call pje_get_draft_status with this runId to follow progress; it finishes on its own.",
    }


def _draft_stage(label, stage, run_id=None, **options):
    if stage in filing.WRITE_STAGES and not draft_writes_enabled():
        raise tool_error("PJe draft", DRAFTS_DISABLED)
    if run_id is not None:
        request, checkpoint = draft_paths(run_id)
        options["checkpoint_path"] = str(checkpoint)
        options["request_path"] = str(request)
    if stage == "status":  # reads local files only: no login needed
        with tool_errors(label):
            result = filing.run_stage(stage, **options)
    elif stage in filing.WRITE_STAGES:
        # A write is never repeated on its own: a second create would leave two drafts. Its guards run before login.
        with tool_errors(label):
            filing.preflight(
                stage, options.get("request_path"), options.get("checkpoint_path"), portal=options.get("portal")
            )
            result = filing.run_stage(stage, **options, **_pooled())
    else:
        with tool_errors(label):
            # The portal is checked (draft flow, filing profile) before the pool is asked for a session of it.
            target = filing.preflight(
                stage, options.get("request_path"), options.get("checkpoint_path"), portal=options.get("portal")
            )
            fresh = filing.fresh_opener(sessions)
            result = sessions.run(
                target or filing.DEFAULT_PORTAL,
                lambda session: filing.run_stage(stage, session=session, fresh_sessions=fresh, **options),
            )
    return {**({"runId": run_id} if run_id is not None else {}), "success": True, "stage": stage, "result": result}


HANDOFF_UNAVAILABLE = NotSupported(
    "Abrir o rascunho logado no navegador precisa do endpoint de troca do Jurisync hospedado; este servidor local "
    "não tem um.",
    next_step=(
        "não repita aqui; use o conector hospedado do Jurisync para esta tool, ou peça ao usuário para abrir o rascunho "
        "em Não Protocolados no próprio PJe (pje_search_pending_drafts acha o número)."
    ),
)
HANDOFF_WARNING = (
    "Este código entrega uma sessão autenticada do PJe do advogado, equivalente ao certificado dele: quem a tiver pode "
    "protocolar em nome dele enquanto ela durar. Não compartilhe o link nem o código, e nada é protocolado sem o "
    "advogado."
)


def _handoff_steps(open_first: str) -> list[str]:
    return [
        "Abra uma janela anônima ou um perfil limpo do navegador (ou o navegador embutido), sem sessão do PJe aberta.",
        f"Nessa janela, abra {open_first}.",
        "Rode o snippet no console dessa página, uma vez: o código vale só para essa origem e por 2 minutos.",
        "O rascunho abre logado: mostre-o ao usuário para revisão (a aba Protocolar inicial traz o resumo).",
        "Nunca clique em Protocolar nem altere o rascunho por conta própria: só o advogado decide o protocolo.",
        "Terminada a revisão, feche a janela anônima.",
    ]


def _draft_handoff(draft_id: str, cpf: str, name: str | None, portal: str | None) -> dict[str, Any]:
    """Every guard before the one dedicated login: the office's draft-write grant, the draft's number and the author's
    CPF, a portal with a filing profile, an exchange endpoint in this process and room for one more pending code. The
    login is not ended (the browser goes on with it); its HTTP client is closed (``fresh_opener``). The answer carries
    the exchange URL and the code (in the snippet), never a cookie."""
    if not draft_writes_enabled():
        raise tool_error("PJe draft handoff", DRAFTS_DISABLED)
    tenant = credentials.tenant() or "local"
    with tool_errors("PJe draft handoff"):
        filing.check_identity(draft_id, cpf)
        key = filing.handoff_portal(portal)
        exchange = handoff.active()
        if exchange is None:
            raise HANDOFF_UNAVAILABLE
        exchange.require_room(tenant)
        name = (name or "").strip() or None
        with filing.fresh_opener(sessions)(portals.pje(key)) as live:
            found = filing.review_session(key, live, draft_id, cpf=cpf, name=name)
        code, expires_at = exchange.issue(
            tenant=tenant,
            portal=key,
            origin=found.origin,
            subject=found.draft_id,
            target=found.url,
            cookies=found.cookies,
        )
    open_first = f"{found.origin}/robots.txt"
    exchange_url = exchange.exchange_url
    return {
        "success": True,
        "portal": key,
        "draftId": found.draft_id,
        "exchangeUrl": exchange_url,
        "openFirst": open_first,
        "snippet": handoff.snippet(exchange_url, code, found.origin),
        "expiresAt": expires_at,
        "expiresInSeconds": exchange.ttl,
        "steps": _handoff_steps(open_first),
        "aviso": HANDOFF_WARNING,
    }


def create_server():
    server = JurisyncServer("pje")

    @server.tool(
        name="pje_get_process",
        title="Get PJe process context",
        description=(
            "Read one PJe process: metadata, parties, timeline and document inventory (ids and titles; the texts "
            "come from pje_read_documents). Opens no document and gives no ciência. Read-only.\n"
            "Cost: scope 'page' reads the first timeline page, 'latest' the newest date, 'all' every page (slow);"
            " maxPages caps the inventory.\n"
            "Answer: parties [{pole, role, name, taxId}] (CPF masked); expedientes, each communication per "
            "recipient with cienciaDada {por, em}, days, PJe's deadline (limite) and the open ones (abertos: not "
            "answered, not closed, ciência pending or deadline running), complete=false when not read in full; "
            "pericias and audiencias where the portal has those tabs (the lawyer's hearings across processes: "
            "pje_list_audiencias); pagination.complete. The timeline is movements, not confirmed publications."
        ),
        annotations=READ_ONLY,
    )
    def get_process(
        processNumber: Annotated[
            str,
            Field(min_length=1, description="CNJ process number with punctuation, e.g. '0005231-50.2026.4.05.8203'."),
        ],
        portal: Portal,
        scope: Annotated[
            Literal["latest", "page", "all"],
            Field(description="'page': first timeline page. 'latest': newest date only. 'all': every page, slower."),
        ] = "page",
        maxPages: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_TIMELINE_PAGES,
                description="Timeline pages read for the inventory (and scope 'all'); raise it when pagination.limit says the timeline was cut.",
            ),
        ] = 5,
    ) -> dict[str, Any]:
        with tool_errors("PJe"):
            require_own_number(portal, processNumber)  # before the session: a wrong court never costs a login
            result = sessions.run(
                portal,
                lambda session: fetch_process(processNumber, scope, portal=portal, session=session, max_pages=maxPages),
            )
        result["movement_candidates"] = movement_candidates(result)
        result.pop("numero_processo", None)
        if isinstance(result.get("parties"), dict):
            result["parties"] = party_entries(result["parties"])
        return _process_dates(_answered(result))

    @server.tool(
        name="pje_read_documents",
        title="Read PJe documents",
        description=(
            "Read the text of 1-5 documents of a PJe process by documentId (from pje_get_process). "
            + ciencia.NOTICE
            + ": here, the act of a pending communication, its attachments, or any document of a process whose "
            "pending communication has no document id.\n"
            "Cost: textLimit and offset page long texts (truncated.nextOffset); save=true stores the original "
            "files in the shared documents folder.\n"
            "Answer: per document, status and text or why it was not read (extracted_unnumbered: the text omits "
            "the process number; short_html: a short cover with its anexos). A Certidão de Intimação also returns"
            " its parsed expedientes. ciencia: nenhuma, dada or desconhecida, with an aviso."
        ),
        # A read may register the ciência and start a deadline, and save=true writes a file.
        annotations=MAY_GIVE_CIENCIA,
    )
    def read_documents_tool(
        processNumber: Annotated[str, Field(min_length=1, description="CNJ process number with punctuation.")],
        portal: Portal,
        documentIds: Annotated[
            list[Annotated[str, Field(pattern=r"^[0-9]+$")]],
            Field(
                min_length=1,
                max_length=5,
                description='JSON list of documentId values from pje_get_process, e.g. ["195268244"].',
            ),
        ],
        textLimit: Annotated[int, Field(ge=200, le=100000, description="Max characters per text.")] = 20000,
        offset: Annotated[
            int, Field(ge=0, description="Start each text here: a cut text's truncated.nextOffset reads the rest.")
        ] = 0,
        save: Annotated[
            bool,
            Field(description="true returns savedAs file names."),
        ] = False,
    ) -> dict[str, Any]:
        # A repeat after an expired session only re-runs the search and the expedientes: read_documents does not
        # report an expiry once documents are being opened.
        with tool_errors("PJe"):
            require_own_number(portal, processNumber)
            validate_document_ids(documentIds)
            result = sessions.run(
                portal,
                lambda session: read_documents(
                    processNumber,
                    documentIds,
                    portal=portal,
                    session=session,
                    save=save,
                ),
            )
        result = _answered(result)
        reads = [read for document in result.get("documents", []) for read in (document, *document.get("anexos", []))]
        if fit_texts(reads, offset=offset, limit=textLimit):
            result["note"] = (
                f"Texts were cut to fit {TEXT_BUDGET} characters per answer: read the rest with the same documentIds "
                "(or only the cut one) and offset=truncated.nextOffset."
            )
        return result

    @server.tool(
        name="pje_read_expediente_ato",
        title="Read the act behind a PJe expediente",
        description=(
            "Open the act of one communication (expedienteId from pje_list_intimacoes or pje_get_process "
            "expedientes) and return its full text. "
            + ciencia.NOTICE
            + ": here, the act of an expediente without cienciaDada (cienciaPendente in pje_list_intimacoes).\n"
            "Cost: one act per call; textLimit cuts its text.\n"
            "Answer: the expediente box, the act's text and its attached documents (documentId, title: "
            "pje_read_documents reads them). ciencia: nenhuma (already registered, or nothing opened), dada (a "
            "pending one opened now), pendente (no act link, nothing requested; ato.error says why) or "
            "desconhecida (the act did not come back: the ciência may be registered), with an aviso."
        ),
        # Opening a pending act registers the ciência and starts a deadline: not a read-only, repeatable call.
        annotations=MAY_GIVE_CIENCIA,
    )
    def read_expediente_ato_tool(
        processNumber: Annotated[str, Field(min_length=1, description="CNJ process number with punctuation.")],
        portal: Portal,
        expedienteId: Annotated[
            str,
            Field(
                pattern=r"^[0-9]+$",
                description="Expediente id from pje_list_intimacoes or pje_get_process expedientes.",
            ),
        ],
        textLimit: Annotated[int, Field(ge=200, le=100000, description="Max characters of the act text.")] = 20000,
    ) -> dict[str, Any]:
        # An expired session shows up before the act is served, so a repeat never opens it twice.
        with tool_errors("PJe"):
            require_own_number(portal, processNumber)
            result = sessions.run(
                portal,
                lambda session: fetch_process(
                    processNumber,
                    "latest",
                    portal=portal,
                    session=session,
                    ato_expediente=expedienteId,
                    ato_text_limit=textLimit,
                ),
            )
        if result.get("success") and result.get("ato") is None:
            # The act's link comes from the expedientes: without them it cannot be found, so nothing was opened.
            result["ato"] = {
                "expedienteId": expedienteId,
                "error": "the process' expedientes could not be read, so the act was not opened; try again later",
            }
        answer = _answered(
            {k: result[k] for k in ("success", "source", "portal", "processNumber", "ato", "ciencia", "diagnostics")}
            | {
                "expediente": next(
                    (
                        i
                        for i in (result.get("expedientes") or {}).get("items", [])
                        if i["expedienteId"] == expedienteId
                    ),
                    None,
                )
            },
        )
        return answer

    @server.tool(
        name="pje_get_counters",
        title="List PJe Expedientes counters",
        description=(
            "Read the PJe panel's Expedientes buckets with their counts: the quick look before "
            "pje_list_intimacoes. Read-only: opens no expediente, gives no ciência.\n"
            "Cost: one request; regions=true or bucket also lists the regions and inboxes under the buckets "
            "(slow).\n"
            "Answer: per bucket index, label, count and situacao, the situação its rows are expected to have "
            "(null when they are told apart row by row: the default Pendentes de ciência ou de resposta and the "
            "Acervo buckets). Buckets and their order differ by portal: most panels have 7, some 8 (the indexes "
            "shift), and PJe-JT has 3 with its own ids (Acervo Geral, Meus Expedientes, Arquivados)."
        ),
        annotations=READ_ONLY,
    )
    def expediente_counters(
        portal: Portal,
        regions: Annotated[
            bool, Field(description="true lists regions and inboxes under every non-empty bucket (slow).")
        ] = False,
        bucket: Annotated[
            str | None,
            Field(description="Bucket index (e.g. '0') or part of its label: regions and inboxes of that bucket only."),
        ] = None,
    ) -> dict[str, Any]:
        result = _notifications(
            portal, lambda name, session: read_counters(name, session=session, tree=regions, bucket=bucket)
        )
        for item in result.get("buckets") or []:
            item["situacao"] = bucket_situation(item.get("label"))
        return result

    @server.tool(
        name="pje_list_intimacoes",
        title="List PJe Expedientes inbox rows",
        description=(
            "List the lawyer's expedientes of one PJe panel bucket; without bucket, the pending one (Pendentes de"
            " ciência ou de resposta; Meus Expedientes on PJe-JT): what needs attention. Read-only: never takes "
            "ciência.\n"
            "Cost: maxPages of 40 rows per inbox. bucket takes a situação ('aguardando_ciencia', "
            "'prazo_correndo', 'prazo_vencido', 'sem_prazo', 'respondido'), an index or a label "
            "(pje_get_counters); the other parameters narrow it.\n"
            "Answer: rows by inbox with expedienteId, cienciaDada {por, em}, cienciaPendente, days, limite and "
            "processNumber. "
            + intimacao.DESCRIPTION
            + " PJe counts as answered only a reply made through Responder. inboxes[].complete. "
            + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def list_inbox(
        portal: Portal,
        bucket: Annotated[
            str | None,
            Field(
                description="A situação ('prazo_vencido', 'aguardando_ciencia', ...), a bucket index or part of its label (see pje_get_counters). Empty: the pending bucket (Pendentes de ciência ou de resposta, or Meus Expedientes where the panel names it so). 'prazo_vencido' lists the deadlines that ended in the last 10 days without an answer. An unknown bucket errors listing the valid ones."
            ),
        ] = None,
        regions: Annotated[
            list[str] | None,
            Field(
                description='JSON list, not a plain string: keeps inboxes whose path contains any text, e.g. ["Serra Talhada"].'
            ),
        ] = None,
        processNumber: Annotated[str | None, Field(description="CNJ process number with punctuation.")] = None,
        expedidoDe: Annotated[
            Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None,
            Field(
                description="Expedited from, ISO YYYY-MM-DD (DD/MM/AAAA is refused).",
            ),
        ] = None,
        expedidoAte: Annotated[
            Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None,
            Field(
                description="Expedited until, ISO YYYY-MM-DD; same as expedidoDe for one day.",
            ),
        ] = None,
        expedienteId: Annotated[
            Annotated[str, Field(pattern=r"^[0-9]+$")] | None, Field(description="Finds one row.")
        ] = None,
        maxPages: Annotated[int, Field(ge=1, le=50, description="Pages of 40 rows per inbox.")] = 5,
    ) -> dict[str, Any]:
        filters = {
            key: value
            for key, value in {
                "processNumber": processNumber,
                "from": expedidoDe,
                "to": expedidoAte,
                "expedienteId": expedienteId,
            }.items()
            if value is not None
        }
        with tool_errors("PJe"):  # a wrong filter never costs a login
            if processNumber is not None and not processNumber.strip():
                raise InputError("processNumber is empty: give a CNJ number or leave it out")
            if portals.pje(portal).pje1x:
                legacy.inbox_filters(portal, filters)
        result = _notifications(
            portal,
            lambda name, session: read_inbox(
                name, bucket=bucket, regions=regions, filters=filters or None, max_pages=maxPages, session=session
            ),
            processNumber,
        )
        return _inbox_envelope(result, maxPages)

    @server.tool(
        name="pje_list_watched_processes",
        title="List PJe Push watched processes",
        description="List the PJe Push registry (Processos cadastrados): limit rows from offset, with total and hasMore; while hasMore, call again with offset += limit (next gives it). total is null when pages were left unread and the portal shows no count; complete is true only when the whole registry was read (a portal that prints no count is complete when its last page has no next page). Items: processNumber, registeredAt (ISO), alternateEmail (masked), observation, processId; empty values are null. "
        + ENVELOPE
        + " processNumber returns only that process' registrations (total 0: not watched). Registrations only, no movements. Read-only.",
        annotations=READ_ONLY,
    )
    def watched_processes(
        portal: Portal,
        limit: Annotated[int, Field(ge=1, le=500, description="Rows to return.")] = 100,
        offset: Annotated[int, Field(ge=0, description="Rows to skip.")] = 0,
        processNumber: Annotated[
            str | None, Field(description="CNJ process number with punctuation: only that process.")
        ] = None,
    ) -> dict[str, Any]:
        result = _notifications(
            portal,
            lambda name, session: read_push(
                name, session=session, limit=limit, offset=offset, process_number=processNumber or None
            ),
            processNumber,
        )
        items = [_push_item(item) for item in result.get("items") or []]
        more = {"offset": offset + limit} if result.get("hasMore") else None
        return {**result, **listing(items, total=result.get("total"), more=more)}

    @server.tool(
        name="pje_list_processes",
        title="List the lawyer's PJe processes (Acervo)",
        description=(
            "List the lawyer's own processes from the PJe panel's Acervo, per jurisdiction and box; archived ones"
            " are included and flagged (arquivado). Read-only: opens nothing, gives no ciência.\n"
            "Cost: maxPages per box, up to 60 jurisdictions a call (the others come in notRead, and next passes "
            "them as regions); regions narrows by jurisdiction name; offset continues an answer that did not fit.\n"
            "Answer: processNumber, class, subject (null where hidden), parties [{pole, name, andOthers?, "
            "otherPartyCount?}] (roles: pje_get_process), órgão julgador, distribution date, last movement, "
            "jurisdiction, box, arquivado. complete is true only when every box was read in full and matches the "
            "counters (PJe 1.x: first page only). " + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def list_processes(
        portal: Portal,
        regions: Annotated[
            list[str] | None,
            Field(
                description='JSON list, not a plain string: keeps jurisdictions whose name contains any text, e.g. ["Belo Horizonte"].'
            ),
        ] = None,
        maxPages: Annotated[int, Field(ge=1, le=50, description="Pages to read per box.")] = 5,
        offset: Annotated[int, Field(ge=0, description="Items read to skip, from next.offset.")] = 0,
    ) -> dict[str, Any]:
        result = _notifications(
            portal,
            lambda name, session: read_acervo(name, session=session, regions=regions or None, max_pages=maxPages),
        )
        return _acervo_envelope(result, maxPages, offset)

    @server.tool(
        name="pje_list_audiencias",
        title="List the lawyer's PJe hearings (Pauta de audiência)",
        description=(
            "List the hearings of the lawyer's processes from the PJe Pauta de audiência (PJe-JT: Minha Pauta), "
            "oldest first. Read-only: opens no process.\n"
            "Cost: dateFrom/dateTo bound the start date (default: today to 90 days ahead); maxPages of the pauta;"
            " offset continues a cut answer.\n"
            "Answer: start (ISO date and time), processNumber, classe, partes and parties, orgaoJulgador, tipo, "
            "sala, situacao (designada, realizada, cancelada, redesignada...); PJe-JT adds end, virtual and "
            "linkSalaVirtual (other panels: the room link is in pje_get_process audiencias). complete is true "
            "when every row PJe counts was read. Not on PJe 1.x panels; a panel that refuses the page answers "
            "not_available. " + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def list_audiencias(
        portal: Portal,
        dateFrom: Annotated[
            Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None,
            Field(description="First hearing date, ISO YYYY-MM-DD; default today."),
        ] = None,
        dateTo: Annotated[
            Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None,
            Field(description="Last hearing date, ISO YYYY-MM-DD; default 90 days after dateFrom or today."),
        ] = None,
        maxPages: Annotated[int, Field(ge=1, le=MAX_LIST_PAGES, description="Pages of the pauta to read.")] = 20,
        offset: Annotated[int, Field(ge=0, description="Items read to skip, from next.offset.")] = 0,
    ) -> dict[str, Any]:
        with tool_errors("PJe"):
            first, last = _window(dateFrom, dateTo)  # a wrong date never costs a login
        result = _notifications(
            portal, lambda name, session: read_pauta(session, name, first, last, max_pages=maxPages)
        )
        for item in result.get("items") or []:
            item["parties"] = parties_of_sides(item.get("partes"))
        return _pauta_envelope(result, maxPages, offset)

    @server.tool(
        name="pje_get_filing_guide",
        title="Get the PJe initial filing guide",
        description="Read the portal's generated initial filing guide as Markdown. Use truncated.nextOffset to continue.",
        annotations=READ_ONLY,
    )
    def get_filing_guide(
        portal: DraftPortal,
        offset: Annotated[int, Field(ge=0, description="Characters to skip, from truncated.nextOffset.")] = 0,
    ) -> FilingGuide:
        with tool_errors("PJe"):
            answer: dict[str, Any] = {"portal": portal, "text": render_guide(catalog_of(portal))}
            fit_texts([answer], offset=offset, budget=BUDGET // 2 - MARGIN)
            return FilingGuide(**answer)

    @server.tool(
        name="pje_list_filing_options",
        title="List PJe initial filing options",
        description=(
            "Read the portal's current jurisdictions for a matéria and classes for a selected jurisdiction. "
            "A linked local run also gives priorities, document types of the main petition, and other party roles "
            "from its draft. Copy the rotulo for each campo. " + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def list_filing_options(
        portal: DraftPortal,
        materia: Annotated[str, Field(min_length=1, max_length=200, description="Matéria (area of law).")],
        jurisdicao: Annotated[
            str | None, Field(min_length=1, max_length=200, description="Jurisdiction for listing its classes.")
        ] = None,
        runId: RunId | None = None,
        offset: Annotated[int, Field(ge=0, description="Items to skip, from next.offset.")] = 0,
    ) -> FilingOptionsPage:
        with tool_errors("PJe"):
            directory = run_directory(runId) if runId is not None else None
            options = filing_run.filing_options(portal, materia, jurisdicao, directory, sessions=sessions.session)
            items = [FilingOption(campo=field, rotulo=label) for field, labels in options.items() for label in labels]
            shown = slice_budget(items, offset=offset)
            end = offset + len(shown)
            answer = FilingOptionsPage(
                items=shown, returned=len(shown), total=len(items), next={"offset": end} if end < len(items) else None
            )
            if len(compact(answer)) > BUDGET:
                raise PortalError("O PJe retornou um rótulo acima do limite da resposta.")
            return answer

    @server.tool(
        name="pje_search_filing_subjects",
        title="Search selectable PJe filing assuntos",
        description=(
            "Search selectable assuntos in a linked draft of this portal and office using its local runId. "
            "Copy codigo and nome from the same row. PJe omits assuntos already associated with this draft. "
            "The total is PJe's count before filtering selectable rows. Refine searches that span more than 50 pages. "
            + ENVELOPE
        ),
        annotations=READ_ONLY,
    )
    def search_filing_subjects(
        portal: DraftPortal,
        runId: RunId,
        search: Annotated[str, Field(min_length=1, max_length=200, description="Assunto text to search in PJe.")],
        page: Annotated[int, Field(ge=1, le=MAX_LIST_PAGES, description="PJe results page, from next.page.")] = 1,
        offset: Annotated[int, Field(ge=0, description="Items to skip on this page, from next.offset.")] = 0,
        rowsBeforePage: Annotated[
            int, Field(ge=0, description="Portal rows on earlier pages, from next.rowsBeforePage.")
        ] = 0,
    ) -> FilingSubjectPage:
        with tool_errors("PJe"):
            result = filing_run.filing_subject_options(
                portal, run_directory(runId), search, page, sessions=sessions.session
            )
            items = [
                FilingSubject(
                    codigo=row["code"], nome=row["name"], caminho=row["path"], complementar=row["complementary"]
                )
                for row in result["results"]
            ]
            shown = slice_budget(items, offset=offset, reserve=len(compact(result["search"])))
            end = offset + len(shown)
            total, rows = result["total"], result["rows"]
            seen = rowsBeforePage + rows
            more: dict[str, object] | None = None
            if end < len(items):
                more = {"offset": end}
            elif page < MAX_LIST_PAGES and rows and (total is None or seen < total):
                more = {"page": page + 1, "offset": 0, "rowsBeforePage": seen}
            answer = FilingSubjectPage(
                items=shown, returned=len(shown), total=total, next=more, busca=result["search"], pagina=page
            )
            if len(compact(answer)) > BUDGET:
                raise PortalError("O PJe retornou um assunto acima do limite da resposta.")
            return answer

    @server.tool(
        name="pje_get_draft",
        title="Inspect TRF5 PJe draft",
        description="Read current TRF5 1G classification choices, subject search results, or whether an existing draft appears in Não Protocolados. Uses pedido.json and checkpoint.json in a named local filing run. No draft mutation.",
        annotations=READ_ONLY,
    )
    def draft_inspect(
        runId: RunId,
        stage: DraftReadStage,
        search: Annotated[
            str | None,
            Field(
                min_length=1,
                max_length=200,
                description="Text to search subjects; required for stage 'subject-options'.",
            ),
        ] = None,
        page: Annotated[int, Field(ge=1, le=50, description="Page of results.")] = 1,
    ) -> dict[str, Any]:
        if stage == "subject-options" and not (search or "").strip():
            raise tool_error("PJe", InputError("Subject search text is required"))
        return _draft_stage("PJe draft", stage, runId, search=search, page=page)

    @server.tool(
        name="pje_search_pending_drafts",
        title="Search TRF5 PJe drafts in Não Protocolados",
        description="Search the authenticated Não Protocolados list of a PJe portal with a filing profile (portal, default trf5-1g: TRF5 1G) by party name, CPF, or both. Read-only; does not require a filing run.\nCost: reads every results page; offset continues a long answer.\nAnswer: drafts [{draftId, draftUrl (absolute, checked), summary}], returned, total, next, complete (false when a page or a row could not be read: an absence then proves nothing).",
        annotations=READ_ONLY,
    )
    def search_pending_drafts(
        name: Annotated[
            str | None, Field(max_length=200, description="Party name, up to 200 characters. Give name, cpf, or both.")
        ] = None,
        cpf: Annotated[
            str | None,
            Field(max_length=30, description="Party CPF, with or without punctuation. Give name, cpf, or both."),
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Drafts already read to skip, from next.offset.")] = 0,
        portal: DraftPortal = filing.DEFAULT_PORTAL,
    ) -> dict[str, Any]:
        name, cpf = (name or "").strip() or None, (cpf or "").strip() or None
        if not (name or cpf):
            raise tool_error("PJe", InputError("Name or CPF is required"))
        return _draft_stage("PJe pending search", "pending-search", name=name, cpf=cpf, offset=offset, portal=portal)

    @server.tool(
        name="pje_fill_draft",
        title="Create or fill TRF5 PJe draft",
        description="Create or fill a TRF5 1G draft from the reviewed pedido.json of a named filing run; it stays in Não Protocolados and is never protocolled. Requires PJE_ALLOW_DRAFT_WRITES=true. create-fill, fill and resume run in the background and return at once: follow them with pje_get_draft_status. After a failed or interrupted run use resume: it continues the same draft and uploads only the documents PJe still lacks (never create-fill again). Single stages run within the call and can time out on a slow portal, so prefer resume.",
        annotations=WRITE,
    )
    def draft_write(runId: RunId, stage: DraftWriteStage) -> dict[str, Any]:
        if stage in BACKGROUND_STAGES:
            return _start_fill(runId, stage)
        return _draft_stage("PJe draft", stage, runId)

    @server.tool(
        name="pje_delete_draft",
        title="Delete a TRF5 PJe draft",
        description="Delete one draft from Não Protocolados of a PJe portal with a filing profile (portal, default trf5-1g: TRF5 1G) by its draft number. Searches by the author's CPF through every page; the draft must be listed once, with exactly that number and the author's full name in the active pole, otherwise nothing is deleted. Uses the row's own Remover on its page and confirms the draft is gone from a complete new search. Irreversible. Requires PJE_ALLOW_DRAFT_WRITES=true.",
        annotations=DESTRUCTIVE,
    )
    def draft_delete(
        draftId: Annotated[str, StringConstraints(pattern=r"^\d{1,12}$")],
        authorName: Annotated[str, Field(min_length=3, max_length=200, description="The author's full name.")],
        authorCpf: Annotated[str, Field(min_length=11, max_length=14, description="The author's CPF.")],
        portal: DraftPortal = filing.DEFAULT_PORTAL,
    ) -> dict[str, Any]:
        return _draft_stage(
            "PJe draft delete", "delete-draft", name=authorName, cpf=authorCpf, draft_id=draftId, portal=portal
        )

    @server.tool(
        name="pje_create_draft_handoff",
        title="Open a PJe draft logged in, in the user's browser",
        description=(
            "Open one Não Protocolados draft (draftId + authorCpf) logged in, in the user's own browser, for a "
            "person to review. Hands over the lawyer's authenticated PJe session, able to protocolar: never press "
            "Protocolar or edit the draft yourself. Needs PJE_ALLOW_DRAFT_WRITES=true and the hosted Jurisync.\n"
            "Cost: one dedicated PJe login and a search by CPF; up to 3 pending codes per office.\n"
            "Answer: snippet (carries the one-use code in its POST body, valid expiresInSeconds), exchangeUrl, "
            "openFirst, steps, aviso; never a cookie."
        ),
        annotations=WRITE,
    )
    def draft_handoff(
        draftId: Annotated[str, StringConstraints(pattern=r"^\d{1,12}$")],
        authorCpf: Annotated[str, Field(min_length=11, max_length=14, description="The author's CPF.")],
        authorName: Annotated[
            str | None,
            Field(max_length=200, description="The author's full name, checked in the active pole."),
        ] = None,
        portal: DraftPortal = filing.DEFAULT_PORTAL,
    ) -> dict[str, Any]:
        return _draft_handoff(draftId, authorCpf, authorName, portal)

    @server.tool(
        name="pje_get_draft_status",
        title="TRF5 PJe draft run status",
        description="Report where a filing run stands: running, interrupted, failed, partial or complete; which phases are recorded; the current phase and the latest steps (phase, code, item, status, time). checkPje=true also reads the whole draft in PJe and compares it with the request, which is the real test that a draft is complete. Read only.",
        annotations=READ_ONLY,
    )
    def draft_status(runId: RunId, checkPje: bool = False) -> dict[str, Any]:
        _, checkpoint = draft_paths(runId)
        key = _job_key(runId)
        job = fill_jobs.get(key)
        if not checkpoint.exists():
            if job is not None and job.is_alive():
                return {"runId": runId, "success": True, "result": {"state": "starting", "conclusion": "not_checked"}}
            if key in fill_errors:
                return {"runId": runId, "success": True, "result": {"state": "failed", "error": fill_errors[key]}}
            raise tool_error("PJe draft", NotFound("This run has no checkpoint yet"))
        response = _draft_stage("PJe draft status", "status-check" if checkPje else "status", runId)
        if job is not None and job.is_alive() and response["result"]["state"] == "unknown":
            response["result"]["state"] = "running"
        if key in fill_errors and not (job is not None and job.is_alive()):
            # A start that failed before it touched the checkpoint (a login that did not go through) is not in the
            # checkpoint; without this line the run would still look as if nothing had been tried.
            response["result"]["lastStartError"] = fill_errors[key]
        return response

    @server.tool(
        name="pje_verify_a3_code",
        title=remoteid.AUTHORIZE_TITLE,
        description=remoteid.AUTHORIZE_DESCRIPTION,
        annotations=READ_ONLY,
    )
    def pje_verify_a3_code(
        code: Annotated[str, Field(pattern=r"^\s*\d{6}\s*$", description=remoteid.CODE_DESCRIPTION)],
    ) -> dict[str, Any]:
        with tool_errors("PJe"):
            return remoteid.authorize(code)

    return server


def main():
    load_env_file()
    keys = configured_portals() or portals.keys("pje")
    server = create_server()
    offer_portals(server, keys)
    sessions.only(keys)
    serve(server, on_exit=sessions.close)


if __name__ == "__main__":
    main()
