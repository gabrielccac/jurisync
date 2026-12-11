"""Local filing runs: one stage or the whole fill, on the same ``PjeFilingAdapter`` the filing core runs.

A run's ``pedido.json`` becomes a ``DraftPlan`` (its PDFs hashed and stored once in the run's artifact store) and
its ``checkpoint.json`` is the ``PreparationContext`` (``local.CheckpointContext``). ``create-fill`` and ``fill`` run
every phase, skip the ones recorded with the same fingerprint, reopen any the draft no longer satisfies and end with
the read-only verification; a single stage runs only the part it names and records nothing. Writes are for
``WRITE_PORTALS`` (the portals with a filing profile, ``profiles``). The run-less stages (``pending-search``,
``delete-draft``) take their portal explicitly (``portal``, ``--portal``), ``DEFAULT_PORTAL`` when none is named, and
check it before any session is opened.
"""

import argparse
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.adapter import (
    PjeFilingAdapter,
    SessionOpener,
    StoredArtifacts,
    carries_token,
    locator_shape,
    translated,
)
from jurisync.connectors.pje.filing.characteristics import CharacteristicsStep
from jurisync.connectors.pje.filing.checkpoint import now, pid_alive, write_checkpoint
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.documents import DocumentsStep
from jurisync.connectors.pje.filing.local import (
    SCHEMA,
    CheckpointContext,
    CreationAmbiguous,
    LocalArtifacts,
    check_pins,
    migrate,
    pin,
    pinned_refs,
)
from jurisync.connectors.pje.filing.parties import PartiesStep
from jurisync.connectors.pje.filing.pending import CheckpointDraft, PendingStep
from jurisync.connectors.pje.filing.plan import DraftPlan
from jurisync.connectors.pje.filing.profiles import READ_CLASSIFICATION, profile_for, supported_portals
from jurisync.connectors.pje.filing.projection import classification_from_request, plan_from_request
from jurisync.connectors.pje.filing.status import pje_check, run_status
from jurisync.connectors.pje.filing.subjects import SubjectsStep
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.connectors.pje.filing.transport import PjeTransport, has_draft_flow
from jurisync.connectors.pje.process import authenticate
from jurisync.core import credentials, errors, file_lock
from jurisync.core.errors import InputError, JurisyncError, NotFound
from jurisync.core.http import enable_request_logging
from jurisync.core.mcp import sanitize_diagnostics
from jurisync.core.responses import listing, slice_budget
from jurisync.core.session_pool import SessionPool
from jurisync.customers import load_env_file
from jurisync.paths import REPO_ROOT

# The portal of the run-less stages when the caller names none (the only one they served before ``portal``).
DEFAULT_PORTAL = "trf5-1g"

STAGES = (
    "classification",
    "create",
    "create-fill",
    "fill",
    "subject-options",
    "subject",
    "author",
    "pending",
    "pending-search",
    "public-bodies",
    "attorney",
    "characteristics",
    "main-document",
    "supporting-documents",
    "documents",
    "status",
    "status-check",
    "delete-draft",
)

WRITE_STAGES = frozenset(
    {
        "create",
        "create-fill",
        "fill",
        "subject",
        "author",
        "public-bodies",
        "attorney",
        "characteristics",
        "main-document",
        "supporting-documents",
        "documents",
        "delete-draft",
    }
)


def read_login(portal_key: str) -> Any:
    """A new login for a CLI read stage by the portal's configured method, keeping the default Keycloak flow retry."""
    return authenticate(portal_key)[0]


def new_login(portal_key: str) -> Any:
    """A new dedicated login of the portal by its configured method (A1, A3 or password, each with its authenticator
    code), never the saved cookie session: ``process.authenticate``, which also asks the A3 to be ready
    (``a3.require_ready``). The credentials are sent once: a password login's Keycloak flow error is not answered with a
    second login here (the pool's rules decide on another attempt)."""
    return authenticate(portal_key, retry_flow=False)[0]


# A run without a caller's session logs in through a pool, so the login semaphore and the budget of refused
# logins apply. Read stages keep the default Keycloak flow retry (``read_login``); dedicated draft logins
# (``fresh_opener``) use ``new_login`` so credentials are sent once. Each run closes its session itself.
logins = SessionPool(
    login=lambda portal: read_login(portal),
    refresh=lambda portal, session: None,
    close=lambda session: None,
    revalidate_after=-1,
)


WRITE_PORTALS = supported_portals()  # the portals whose drafts the local tools may write: those with a profile
# The stages with no run (and so no request naming the portal): the caller names it, or DEFAULT_PORTAL is used.
RUNLESS_STAGES = frozenset({"pending-search", "delete-draft"})
# A single stage runs the part of a phase it names; it records no phase and never marks the run complete.
STAGE_SCOPE: dict[str, tuple[str, frozenset[str] | None]] = {
    "subject": ("subjects", None),
    "author": ("parties", frozenset({"author"})),
    "attorney": ("parties", frozenset({"attorneys"})),
    "public-bodies": ("parties", frozenset({"bodies"})),
    "characteristics": ("characteristics", None),
    "main-document": ("documents", frozenset({"main"})),
    "supporting-documents": ("documents", frozenset({"supporting"})),
    "documents": ("documents", frozenset({"main", "supporting"})),
}


def search_pending(transport: PjeTransport, name: str | None, cpf: str | None, offset: int = 0) -> dict[str, Any]:
    """Every Não Protocolados result of the search (all pages), in the list envelope and within the answer budget."""
    found = PendingStep(transport).search(name=name, cpf=cpf)
    items = [_pending_item(row.draft_id, row.url, row.row.summary) for row in found.rows]
    shown = slice_budget(items, offset=offset)
    more = {"offset": offset + len(shown)} if offset + len(shown) < len(items) else None
    return listing(
        shown, key="drafts", total=found.total if found.complete else None, more=more, complete=found.complete
    )


MAX_SUMMARY = 600  # characters of a row's summary in the answer; the rest is cut and said so
MAX_URL = 2048  # a longer row link is left out of the answer and said so


def _pending_item(draft_id: str, url: str, summary: str) -> dict[str, Any]:
    """One search result, bounded before the answer's budget is applied (one huge row cannot exceed it)."""
    item: dict[str, Any] = {"draftId": draft_id, "draftUrl": url, "summary": summary[:MAX_SUMMARY]}
    if len(url) > MAX_URL:
        item.update(draftUrl=None, draftUrlTooLong=True)  # never a cut link: it would open nothing, or another page
    if len(summary) > MAX_SUMMARY:
        item["summaryTruncated"] = True
    return item


def fresh_opener(pool: SessionPool) -> SessionOpener:
    """An opener of dedicated logins (no draft selected yet): each one a ``new_login`` made by ``pool.fresh_login``.

    So the pool's rules apply (the portals it serves, the budget of refused logins, ``JURISYNC_MAX_LOGINS``), the
    cookie cache is neither read nor written, the pool keeps nothing and never takes its portal's session lock (the
    run may hold its pooled session). The session is closed however the block ends.
    """

    @contextmanager
    def opened(portal: Any) -> Iterator[Any]:
        fresh = pool.fresh_login(portal.key, lambda key: new_login(key))
        try:
            yield fresh
        finally:
            fresh.close()

    return opened


def draft_portal(stage: str, portal: str | None) -> str:
    """The portal of a run-less stage (``RUNLESS_STAGES``): ``portal``, else ``DEFAULT_PORTAL``. It must be a JSF PJe
    portal with a filing profile, and one of ``WRITE_PORTALS`` for a deletion; checked before any session is opened.
    A portal without a profile is ``NotSupported``, never searched with another portal's page capacity."""
    key = DEFAULT_PORTAL if portal is None else portal  # an empty key is refused below, never taken as the default
    if stage == "delete-draft" and key not in WRITE_PORTALS:
        _pje_portal(key)
        try:
            profile_for(key)
        except errors.NotSupported as error:
            raise InputError(f"A exclusão de rascunhos exige um perfil de protocolo. {error}") from None
    return flow_portal(key)


def _pje_portal(key: str) -> portals.Portal:
    try:
        return portals.pje(key)
    except (KeyError, ValueError):
        raise InputError("O portal informado não é um portal do PJe; nada foi enviado.") from None


def flow_portal(key: str) -> str:
    """``key`` if it is a JSF PJe portal with the draft flow and a filing profile; otherwise refused (``InputError``,
    or ``NotSupported`` for a portal without a profile). Checked before any session is opened."""
    if not has_draft_flow(_pje_portal(key)):
        raise InputError("Este portal do PJe não tem o fluxo de rascunho do Jurisync; nada foi enviado.")
    profile_for(key)
    return key


def run_portal(checkpoint: dict | None, request: dict | None) -> str | None:
    """The portal a read of a run logs in to, shared by ``preflight`` and ``_read_stage``: the checkpoint's pinned
    portal, checked (``flow_portal``); a checkpoint without the key (an older run) falls back to the request's, and
    None when neither says (the caller's default). A key present with anything but a portal's name (``""``,
    ``false``, ``0``, a list) is refused, never taken as the default."""
    if checkpoint is not None and "portal" in checkpoint:
        pinned = checkpoint["portal"]
        if not isinstance(pinned, str) or not pinned:
            raise InputError("A execução fixou um portal inválido; prepare uma nova execução.")
        return flow_portal(pinned)
    return _request_portal(request) if request else None


def _check_write_portal(checkpoint: dict, portal: str) -> None:
    """A write's checkpoint, read by ``run_portal`` as a read's is: a key present with an invalid value (``null``
    among them) is refused, a pinned portal must be the request's, and only a checkpoint without the key (an older
    run) takes the request's portal."""
    if run_portal(checkpoint, None) not in (None, portal):
        raise InputError("Esta execução pertence a outro portal ou escritório; prepare uma nova execução.")


def _portal_option(stage: str, portal: str | None) -> None:
    if portal is not None and stage not in RUNLESS_STAGES:
        raise ValueError("portal is only for pending-search and delete-draft; a run uses its request's portal")


def preflight(
    stage: str, request_path: str | None = None, checkpoint_path: str | None = None, *, portal: str | None = None
) -> str | None:
    """The guards a stage needs before any session is opened; returns the portal its session must be of.

    A run-less stage checks its portal (``draft_portal``). A write needs a request of ``WRITE_PORTALS``; a run already
    bound keeps its pinned portal and tenant, and a run whose creation went unanswered is refused. Reads go to the
    run's pinned portal.
    """
    _portal_option(stage, portal)
    if stage in RUNLESS_STAGES:
        return draft_portal(stage, portal)
    request = _load(request_path)
    checkpoint = _read_checkpoint(checkpoint_path) if checkpoint_path else None
    if checkpoint is not None and checkpoint.get("tenant") not in (None, _tenant()):
        raise InputError("Esta execução pertence a outro escritório; prepare uma nova execução.")
    if stage not in WRITE_STAGES:
        target = run_portal(checkpoint, request)
        if request is not None and _request_portal(request) != target:
            raise InputError("O pedido pertence a outro portal.")
        if stage == "classification" and request is not None:
            _request_classification(request, target)
        if stage in {"pending", "status-check"}:
            if checkpoint is None or not checkpoint.get("draftId"):
                raise NotFound("Esta execução ainda não tem rascunho.")
            plan = _read_plan(request, checkpoint)
            if plan is None:
                raise InputError(f"{stage} exige um pedido válido.")
            check_pins(checkpoint, plan, _tenant(), check_documents=plan.documents is not None)
        return target
    if request is None:
        raise ValueError("A request is required for this stage")
    portal = _request_portal(request)
    if portal not in WRITE_PORTALS:
        raise InputError("As etapas locais de escrita só atendem o TRF5 1º grau por enquanto.")
    if checkpoint is not None:
        _check_write_portal(checkpoint, portal)
        if checkpoint.get("creating") and not checkpoint.get("draftId"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
    plan_from_request(request)
    return portal


def _load(path: str | None) -> dict | None:
    if not path or not Path(path).exists():
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise InputError("Não foi possível ler o pedido.json.") from None
    if not isinstance(data, dict):
        raise InputError("O pedido precisa ser um objeto JSON.")
    return data


def _request_portal(request: dict) -> str:
    key = request.get("portal")
    if not isinstance(key, str) or not key:
        raise InputError("Informe o portal do pedido.")
    try:
        return flow_portal(key)
    except errors.NotSupported as error:
        raise InputError(f"O preparo de rascunhos exige um perfil de protocolo. {error}") from None


def _request_classification(request: dict, portal: str | None):
    process = request.get("processo")
    if not isinstance(process, dict) or portal is None:
        raise InputError("Informe processo com matéria, jurisdição e classe no pedido.")
    classification = classification_from_request(process)
    if classification.reference_process and profile_for(portal).reference_control is None:
        raise InputError("processo.processo_referencia: este portal não atende o campo.")
    return classification


def _put_document(store: LocalArtifacts, path: Path, portal: str):
    profile = profile_for(portal)
    if path.suffix.lower() != ".pdf" or not path.is_file() or path.stat().st_size > profile.max_document_bytes:
        raise InputError(f"Cada documento precisa ser um PDF existente de até {profile.size_text}.")
    return store.put(path)


def validate_local_request(path: str) -> None:
    request = _load(path)
    if request is None:
        raise InputError("A execução precisa de pedido.json.")
    profile = profile_for(_request_portal(request))

    def check(path: Path) -> None:
        if not path.is_file() or path.stat().st_size > profile.max_document_bytes:
            raise InputError(f"Cada documento precisa ser um PDF existente de até {profile.size_text}.")

    plan_from_request(request, Path(path).parent, resolve=check)


def _tenant() -> str:
    return credentials.tenant() or "local"


def _store(checkpoint_path: str) -> LocalArtifacts:
    return LocalArtifacts(Path(checkpoint_path).parent / "artifacts", _tenant())


def _adapter(
    portal: str, sessions: SessionOpener, checkpoint_path: str | None, fresh: SessionOpener | None = None
) -> PjeFilingAdapter:
    """The adapter on the run's session (``sessions``, opened only when a step needs it); ``fresh`` opens its
    dedicated logins (``fresh_opener`` of this module's pool unless the caller gave one)."""
    artifacts = StoredArtifacts(_store(checkpoint_path).store) if checkpoint_path else None
    return PjeFilingAdapter(portal, sessions, artifacts, fresh_sessions=fresh or fresh_opener(logins))


def _given(session: Any) -> SessionOpener:
    return lambda _: nullcontext(session)


@contextmanager
def _owned_session(portal_key: str, session: Any, sessions: Callable[[str], AbstractContextManager[Any]] | None = None):
    """The caller's ``session``, else one from the caller's ``sessions`` (the server's pool), else a login of this
    module's pool, closed at the end."""
    if session is not None:
        yield session
        return
    if sessions is not None:
        with sessions(portal_key) as pooled:
            yield pooled
        return
    with logins.session(portal_key) as owned:
        try:
            yield owned
        finally:
            owned.close()


@contextmanager
def _run_lock(checkpoint_path: Path | str):
    """One process per run, held from the first read of the checkpoint to the last write."""
    try:
        with file_lock.locked(checkpoint_path, wait=0):
            yield
    except file_lock.LockBusy:
        raise InputError("Outra execução está usando este rascunho agora; aguarde ela terminar.") from None


def _read_checkpoint(checkpoint_path: str) -> dict[str, Any] | None:
    path = Path(checkpoint_path)
    return migrate(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None


def _checkpoint_draft(checkpoint: dict[str, Any], draft_id: str | None) -> CheckpointDraft:
    bound = checkpoint.get("draftId")
    if (
        not isinstance(bound, str)
        or len(bound) > 12
        or not bound.isascii()
        or not bound.isdecimal()
        or checkpoint.get("creating")
    ):
        raise InputError("O checkpoint não tem um rascunho confirmado.")
    if draft_id is not None and draft_id != bound:
        raise InputError("O ID indicado diverge do rascunho no checkpoint.")
    selected = checkpoint.get("selectedClassification")
    judicial_class = selected.get("judicial_class") if isinstance(selected, dict) else None
    if not isinstance(judicial_class, str) or not judicial_class.strip():
        raise InputError("O checkpoint precisa identificar a classe do rascunho.")
    if (
        isinstance(selected, dict)
        and selected.get("flow") == "incidental"
        and checkpoint.get("portal") == "trf1-1g"
        and profile_for("trf1-1g").incidental_class(judicial_class) is not None
    ):
        return CheckpointDraft(bound, judicial_class, None, incidental=True)
    created_at = checkpoint.get("draftCreatedAt", checkpoint.get("createdAt"))
    if not isinstance(created_at, str):
        raise InputError("O checkpoint precisa identificar a data de criação do rascunho.")
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        raise InputError("O checkpoint tem uma data de criação inválida.") from None
    if created.tzinfo is None:
        raise InputError("O checkpoint tem uma data de criação sem fuso horário.")
    return CheckpointDraft(bound, judicial_class, created.astimezone(ZoneInfo("America/Sao_Paulo")).date())


def _context(checkpoint: dict, checkpoint_path: str, stage: str) -> CheckpointContext:
    timeline = StepTimeline(Path(checkpoint_path).with_name("filing-steps.json"), stage)
    return CheckpointContext(checkpoint, lambda data: write_checkpoint(checkpoint_path, data), timeline)


MAX_ERROR = 600  # characters of a stopped run's error kept in its checkpoint


def error_line(error: BaseException) -> str:
    """What a stopped run keeps for its status (``pje_get_draft_status``): a typed error's class, code, fixed text and
    next step (credentials suspended after wrong answers say so); any other error only its class, as its text may quote
    a label or a name. Sanitized (no URL, path or token) and bounded."""
    if not isinstance(error, JurisyncError):
        return type(error).__name__
    line = f"{type(error).__name__}: [{error.code}] {error} Próximo passo: {error.next_step}"
    return sanitize_diagnostics(line)[:MAX_ERROR]


def _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, *, full=True, **options):
    """Run the adapter on the checkpoint. Only a full run that passed the final verification is ``complete``."""
    if checkpoint.get("creating") and not checkpoint.get("draftId"):
        raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
    holder = checkpoint.get("pid")
    if checkpoint.get("status") == "running" and holder and holder != os.getpid() and pid_alive(holder):
        raise InputError("Another fill is already running for this draft")
    context = _context(checkpoint, checkpoint_path, stage)
    checkpoint.update(status="running", pid=os.getpid(), startedAt=now(), error=None)
    context.save()
    try:
        adapter.run(plan, context, **options)
    except BaseException as error:
        failed = isinstance(error, Exception)
        if checkpoint.get("creating") and not checkpoint.get("draftId") and not isinstance(error, CreationAmbiguous):
            # The creation was reserved and never bound: the draft may exist. Said at once, never "try again".
            ambiguous = CreationAmbiguous("O PJe não respondeu à criação do rascunho; ele pode ter sido criado.")
            checkpoint.update(status="failed" if failed else "interrupted", error=error_line(ambiguous))
            context.save()
            if failed:
                raise ambiguous from None
            raise
        checkpoint.update(status="failed" if failed else "interrupted", error=error_line(error))
        context.save()
        raise
    checkpoint.update(status="complete" if full else "partial", error=None)
    context.save()
    return {
        "draftId": checkpoint.get("draftId"),
        "completed": sorted(checkpoint.get("completed", {})),
        **({"items": checkpoint["items"]} if checkpoint.get("items") else {}),
        **({"documentStates": checkpoint["documentStates"]} if checkpoint.get("documentStates") else {}),
    }


def _new_checkpoint(checkpoint_path: str) -> dict:
    """Create the run's checkpoint before anything is sent, so the creation can be reserved in it."""
    destination = Path(checkpoint_path)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    checkpoint = {"schema": SCHEMA, "runId": destination.parent.name, "stage": "starting", "createdAt": now()}
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(checkpoint, output, ensure_ascii=False, indent=2)
    return checkpoint


def _read_plan(request: dict | None, checkpoint: dict | None) -> DraftPlan | None:
    """The plan for a read: the run's pinned documents, no file opened; None when the request is not usable.

    A checkpoint from before the manifest pins no document: the plan then has no documents (``documents`` None),
    so the author, the parties and the phases without documents can still be read, and the documents are reported
    as not checkable rather than guessed from the local files.
    """
    if request is None:
        return None
    try:
        pins = (checkpoint or {}).get("manifest")
        if pins is None:
            return replace(plan_from_request(request, tenant=_tenant()), documents=None)
        refs = iter(pinned_refs(checkpoint or {}))

        def pinned(path: Path):
            try:
                return next(refs)
            except StopIteration:
                raise InputError("Os anexos do pedido não conferem com os da execução.") from None

        plan = plan_from_request(request, tenant=_tenant(), resolve=pinned)
        if next(refs, None) is not None:
            raise InputError("Os anexos do pedido não conferem com os da execução.")
        return plan
    except ValueError:
        return None


def _bound_options_plan(checkpoint: dict, request: dict | None, portal: str) -> DraftPlan:
    if run_portal(checkpoint, request) != portal or checkpoint.get("tenant") != _tenant():
        raise InputError("A execução indicada pertence a outro portal ou escritório.")
    plan = _read_plan(request, checkpoint)
    if plan is None or plan.portal != portal:
        raise InputError("A execução indicada precisa ter um pedido válido do mesmo portal.")
    check_pins(checkpoint, plan, _tenant())
    return plan


def filing_subject_options(
    portal: str,
    run_dir: Path,
    search: str,
    page: int,
    *,
    sessions: Callable[[str], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Read subject choices in a local run bound to this portal and tenant."""
    key = flow_portal(portal)
    run_dir = run_dir.expanduser().resolve()
    checkpoint_path = run_dir / "checkpoint.json"
    if not checkpoint_path.is_file():
        raise NotFound("A execução indicada precisa ter um rascunho vinculado.")
    with _run_lock(checkpoint_path):
        return _read_stage(
            "subject-options",
            _load(str(run_dir / "pedido.json")),
            str(checkpoint_path),
            search,
            page,
            None,
            sessions,
            None,
            required_portal=key,
        )


def filing_options(
    portal: str,
    area: str,
    jurisdiction: str | None,
    run_dir: Path | None = None,
    *,
    sessions: Callable[[str], AbstractContextManager[Any]] | None = None,
) -> dict[str, list[str]]:
    """Read the registration combos and, for a bound local run, the attachment and priority selectors."""
    key = portal if run_dir is None and portal in READ_CLASSIFICATION else flow_portal(portal)
    if not area.strip() or (jurisdiction is not None and not jurisdiction.strip()):
        raise InputError("Informe a matéria e, se indicada, uma jurisdição não vazia.")
    checkpoint, plan = None, None
    if run_dir is not None:
        checkpoint = _read_checkpoint(str(run_dir / "checkpoint.json"))
        if checkpoint is None or not checkpoint.get("draftId"):
            raise NotFound("A execução indicada precisa ter um rascunho vinculado.")
        request = _load(str(run_dir / "pedido.json"))
        plan = _bound_options_plan(checkpoint, request, key)

    with _owned_session(key, None, sessions) as live, translated():
        t = PjeTransport(portals.pje(key), live)
        t.read_only = True
        options = ClassificationStep(t).available(area, jurisdiction)
        if checkpoint is not None and plan is not None:
            pending = PendingStep(t)
            draft_id = str(checkpoint["draftId"])
            selected = checkpoint.get("selectedClassification")
            incidental_class = profile_for(key).incidental_class(plan.classification.judicial_class)
            if incidental_class and isinstance(selected, dict) and selected.get("flow") == "incidental":
                draft = pending.incidental_draft(draft_id, incidental_class)
            else:
                draft = pending.draft(draft_id, cpf=plan.author.cpf or None, name=plan.author.name)
            if draft is None:
                raise NotFound("O rascunho indicado não foi encontrado em Não Protocolados.")
            for field, html, suffix in (
                ("documento.tipo", DocumentsStep(t).panel(draft), DocumentsStep.TYPE_CONTROL),
                ("processo.prioridades", CharacteristicsStep(t).panel(draft), CharacteristicsStep.PRIORITY_CONTROL),
            ):
                options[field] = jsf.option_labels(jsf.select_field(BeautifulSoup(html, "html.parser"), suffix))
            parties = PartiesStep(t)
            options["parte.papel_outros"] = jsf.option_labels(parties.other_role_select(parties.panel(draft)))
    return options


def run_stage(
    stage: str,
    *,
    request_path: str | None = None,
    checkpoint_path: str | None = None,
    search: str | None = None,
    page: int = 1,
    name: str | None = None,
    cpf: str | None = None,
    session: Any = None,
    verify_all: bool = False,
    draft_id: str | None = None,
    offset: int = 0,
    fresh_sessions: SessionOpener | None = None,
    sessions: Callable[[str], AbstractContextManager[Any]] | None = None,
    portal: str | None = None,
) -> Any:
    """Run one draft stage; pass an authenticated session of the run's portal (``session``), or an opener of the
    server's pooled one by portal key (``sessions``), to reuse it. ``portal`` names the portal of a run-less stage
    (``pending-search``, ``delete-draft``; ``DEFAULT_PORTAL`` when None), checked before any session is opened; any
    other stage uses its run's portal.

    Reads take only what they read: ``status`` the local files (nothing is written, no PDF is opened),
    ``classification`` the request, ``subject-options`` and ``pending`` the checkpoint. Writes hold the run's lock,
    check the pinned portal, tenant and documents before login, and are limited to ``WRITE_PORTALS``. A write opens
    the run's session only when a step needs it: creating a draft opens just one dedicated login (``fresh_sessions``,
    default ``fresh_opener(logins)``), and the whole run goes on in it.
    """
    if stage not in STAGES:
        raise ValueError(f"Unknown draft stage: {stage}")
    _portal_option(stage, portal)
    if stage == "status":
        if not checkpoint_path:
            raise ValueError("status requires a checkpoint")
        checkpoint = _read_checkpoint(checkpoint_path) or {}
        if checkpoint.get("tenant") not in (None, _tenant()):
            raise InputError("Esta execução pertence a outro escritório.")
        try:
            request = _load(request_path)
        except InputError:
            request = None
        return run_status(checkpoint_path, _read_plan(request, checkpoint))
    request = None if stage in RUNLESS_STAGES else _load(request_path)
    if stage == "pending-search":
        if not (name or cpf):
            raise ValueError("pending-search requires a name or CPF")
        key = draft_portal(stage, portal)
        with _owned_session(key, session, sessions) as live, translated():
            return search_pending(PjeTransport(portals.pje(key), live), name, cpf, offset)
    if stage == "delete-draft":
        if checkpoint_path is not None:
            with _run_lock(checkpoint_path):
                checkpoint = _read_checkpoint(checkpoint_path) or {}
                if checkpoint.get("tenant") != _tenant() or not checkpoint.get("portal"):
                    raise InputError("O checkpoint precisa identificar o escritório e o portal da execução.")
                key = draft_portal(stage, run_portal(checkpoint, None))
                if portal is not None and portal != key:
                    raise InputError("O portal indicado diverge do portal no checkpoint.")
                target = _checkpoint_draft(checkpoint, draft_id)
                opener = _run_sessions(key, session, sessions)
                _adapter(key, opener, None, fresh_sessions).delete(target.id, checkpoint=target)
                return {"draftId": target.id, "deleted": True}
        if not (draft_id and name and cpf):
            raise ValueError("delete-draft requires the draft number, the author's name and the author's CPF")
        key = draft_portal(stage, portal)
        # The Remover runs on the run's session; the draft link is checked with a dedicated login.
        opener = _run_sessions(key, session, sessions)
        _adapter(key, opener, None, fresh_sessions).delete(str(draft_id), name=str(name), cpf=str(cpf))
        return {"draftId": draft_id, "deleted": True}
    if stage == "classification":
        if request is None:
            raise ValueError("classification requires a request")
        portal = _request_portal(request)
        classification = _request_classification(request, portal)
        adapter = _adapter(portal, _run_sessions(portal, session, sessions), None, fresh_sessions)
        with adapter.transport() as t, translated():
            t.read_only = True
            return ClassificationStep(t).options(classification)
    if not checkpoint_path:
        raise ValueError("--checkpoint is required for this stage")
    if stage in ("subject-options", "pending", "status-check"):
        return _read_stage(stage, request, checkpoint_path, search, page, session, sessions, fresh_sessions)
    if request is None:
        raise ValueError("A request is required for this stage")
    assert request_path is not None
    return _write_stage(
        stage, request, Path(request_path).parent, checkpoint_path, session, verify_all, fresh_sessions, sessions
    )


def _run_sessions(portal_key: str, session: Any, sessions: Callable[[str], AbstractContextManager[Any]] | None):
    """The adapter's opener of the run's session (``_owned_session``): nothing is opened until a step asks for it."""
    return lambda _: _owned_session(portal_key, session, sessions)


def _read_stage(
    stage: str,
    request: dict | None,
    checkpoint_path: str,
    search,
    page,
    session,
    sessions,
    fresh,
    *,
    required_portal: str | None = None,
) -> Any:
    checkpoint = _read_checkpoint(checkpoint_path)
    if checkpoint is None or not checkpoint.get("draftId"):
        if required_portal:
            raise NotFound("A execução indicada precisa ter um rascunho vinculado.")
        raise NotFound("This run has no draft yet; use stage create-fill")
    draft_id = str(checkpoint["draftId"])
    # The same resolution as ``preflight``: a run of a portal without the draft flow or a profile, or pinned to an
    # invalid value, is refused before any login.
    portal = flow_portal(run_portal(checkpoint, request) or DEFAULT_PORTAL)
    if request and _request_portal(request) != portal:
        raise InputError("O pedido pertence a outro portal.")
    plan = (
        _bound_options_plan(checkpoint, request, required_portal)
        if required_portal
        else _read_plan(request, checkpoint)
    )
    if stage == "subject-options" and (not search or not str(search).strip() or page < 1):
        raise InputError("Informe um texto de busca e uma página maior ou igual a 1.")
    if plan is not None:
        check_pins(checkpoint, plan, _tenant(), check_documents=plan.documents is not None)
    elif stage in ("pending", "status-check"):
        raise InputError(f"{stage} requires a valid request")
    known = checkpoint.get("draftUrl")
    shape = PjeTransport(portals.pje(portal), None)  # URL checks only: no request
    tokened = bool(known) and locator_shape(shape, str(known), draft_id) and carries_token(shape, str(known))
    if stage == "subject-options" and not tokened and plan is None:
        # A link without the portal's ca token (TRF5's Incluir link) does not say which draft it opens; refused
        # before any login, in plain words.
        raise ValueError(
            "subject-options needs the run's request (the draft is found by its author) unless the run keeps a draft "
            "link with the portal's ca token"
        )
    with _owned_session(portal, session, sessions) as live:
        adapter = _adapter(portal, _given(live), checkpoint_path, fresh)
        with adapter.transport() as t, translated():
            pending = PendingStep(t)
            incidental_class = adapter.incidental_class(plan, known) if plan else None

            def find_draft():
                assert plan is not None
                if incidental_class:
                    return pending.incidental_draft(draft_id, incidental_class)
                return pending.draft(draft_id, cpf=plan.author.cpf or None, name=plan.author.name)

            if stage == "pending":
                return {"draftId": draft_id, "inNaoProtocolados": find_draft() is not None}
            if stage == "subject-options":
                # Only lists the portal's subject choices (nothing of the draft is read or written).
                t.read_only = True
                if tokened:
                    draft = t.draft_ref(str(known), draft_id, issued=True)
                else:
                    draft = find_draft()
                if draft is None:
                    raise NotFound("The draft was not found in Não Protocolados")
                return SubjectsStep(t).search(draft, str(search), page)
            assert plan is not None
            draft = find_draft()
            if draft is None:
                raise NotFound("The draft is not listed in Não Protocolados; check it in PJe")
            manifest = adapter.manifest(plan) if plan.documents else None
            selected = (
                checkpoint.get("selectedClassification")
                if checkpoint.get("classificationFingerprint") == plan.fingerprint("create_draft")
                else None
            )
            found = adapter.inspect(plan, t, draft, manifest, selected=selected)
            documents_expected = bool((request or {}).get("documentos"))
            return run_status(checkpoint_path, plan, pje_check(found, manifest, documents_expected))


def _write_stage(
    stage: str,
    request: dict,
    base: Path,
    checkpoint_path: str,
    session: Any,
    verify_all: bool,
    fresh: SessionOpener | None,
    sessions: Callable[[str], AbstractContextManager[Any]] | None,
) -> Any:
    portal = _request_portal(request)
    if portal not in WRITE_PORTALS:
        raise InputError("As etapas locais de escrita só atendem o TRF5 1º grau por enquanto.")
    with _run_lock(checkpoint_path):
        checkpoint = _read_checkpoint(checkpoint_path)
        if checkpoint is not None:
            _check_write_portal(checkpoint, portal)  # first, under the lock: before the draft, the plan or any file
        if checkpoint is not None and checkpoint.get("creating") and not checkpoint.get("draftId"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
        creating = stage in ("create", "create-fill")
        if creating and checkpoint is not None and checkpoint.get("draftId"):
            raise InputError("This run already has a draft; use stage fill to continue it")
        # A checkpoint with nothing reserved nor bound (a login that did not go through, a busy login slot) is
        # created again in the same run, once its tenant, portal and documents are checked below under this lock.
        if not creating and (checkpoint is None or not checkpoint.get("draftId")):
            raise NotFound("This run has no draft yet; use stage create-fill")
        store = _store(checkpoint_path)
        plan = plan_from_request(
            request, base, tenant=_tenant(), resolve=lambda path: _put_document(store, path, portal)
        )
        if checkpoint is not None:
            checkpoint.setdefault("portal", DEFAULT_PORTAL)  # an older run had no pin: it could only be TRF5 1G
            check_pins(checkpoint, plan, _tenant())
        checkpoint = checkpoint if checkpoint is not None else _new_checkpoint(checkpoint_path)
        pin(checkpoint, plan, _tenant())
        # The run's session is opened by the adapter only for a draft already bound: a creation (no draft yet) opens
        # one dedicated login (``fresh``) and nothing else.
        adapter = _adapter(plan.portal, _run_sessions(plan.portal, session, sessions), checkpoint_path, fresh)
        if stage == "create":
            created = _run_phases(
                adapter, plan, checkpoint, checkpoint_path, stage, full=False, only=frozenset({"create_draft"})
            )
            # As before the adapter: the new draft's number and Incluir's link to it (the run's locator).
            return {**created, "draftUrl": checkpoint.get("draftUrl"), "stage": "created"}
        if stage in ("create-fill", "fill"):
            return _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, force=verify_all)
        phase, parts = STAGE_SCOPE[stage]
        if phase not in plan.phases:
            raise InputError("The request has nothing for this stage")
        return _run_phases(
            adapter,
            plan,
            checkpoint,
            checkpoint_path,
            stage,
            full=False,
            only=frozenset({phase}),
            force=True,
            parts=parts,
            record=False,
        )


def prepare_cli() -> None:
    """A command line's setup before a stage: the local ``.env``, plain log lines and the request log."""
    load_env_file(os.environ.get("JURISYNC_ENV_FILE") or REPO_ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    enable_request_logging()


def cli_error(parser: argparse.ArgumentParser, error: Exception) -> None:
    """End a command line on a stage's error: a typed one rendered by the core (code, text, next step), any other
    ``ValueError`` as a usage error."""
    if isinstance(error, JurisyncError):
        problem = errors.describe(error)
        assert problem is not None  # a typed error always describes itself
        parser.exit(1, errors.render("PJe draft", problem, sanitize_diagnostics) + "\n")
    parser.error(str(error))


def main() -> None:
    load_env_file(os.environ.get("JURISYNC_ENV_FILE") or REPO_ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    parser = argparse.ArgumentParser(description="Prepare a PJe draft (never protocolled) via direct requests")
    parser.add_argument("--request")
    parser.add_argument("--stage", choices=STAGES, default="classification")
    parser.add_argument("--checkpoint", help="Arquivo da execução, inclusive para excluir seu próprio rascunho")
    parser.add_argument("--search", help="Assunto text for the read-only subject-options stage")
    parser.add_argument("--name", help="Parte name for the read-only pending-search stage")
    parser.add_argument("--cpf", help="Parte CPF for the read-only pending-search stage")
    parser.add_argument("--page", type=int, default=1, help="Assunto result page (default: 1)")
    parser.add_argument("--draft-id", help="Draft number for the delete-draft stage")
    parser.add_argument(
        "--portal",
        help=f"PJe portal of the pending-search and delete-draft stages (default: {DEFAULT_PORTAL}); a run uses its "
        "request's",
    )
    parser.add_argument(
        "--verify-all", action="store_true", help="Run every phase again instead of trusting the checkpoint"
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help=f"Log a stopped step's sanitized message and code locations (also {diagnostics.ENV}=1); local only",
    )
    parser.add_argument("--mcp", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.diagnostics:
        diagnostics.enable()
    enable_request_logging()
    try:
        result = run_stage(
            args.stage,
            request_path=args.request,
            checkpoint_path=args.checkpoint,
            search=args.search,
            page=args.page,
            name=args.name,
            cpf=args.cpf,
            verify_all=args.verify_all,
            draft_id=args.draft_id,
            portal=args.portal,
        )
    except JurisyncError as error:
        if args.mcp:
            raise
        problem = errors.describe(error)
        assert problem is not None  # a typed error always describes itself
        # The core's rendering: code, fixed text and the next step (credentials suspended after wrong answers say so).
        parser.exit(1, errors.render("PJe draft", problem, sanitize_diagnostics) + "\n")
    except ValueError as error:
        if args.mcp:
            raise
        parser.error(str(error))
    print(  # noqa: T201 - command-line output
        json.dumps(
            {"success": True, "stage": args.stage, "result": result} if args.mcp else result,
            ensure_ascii=False,
            indent=2,
        )
    )


__all__ = [
    "DEFAULT_PORTAL",
    "RUNLESS_STAGES",
    "STAGES",
    "WRITE_PORTALS",
    "WRITE_STAGES",
    "cli_error",
    "draft_portal",
    "fresh_opener",
    "main",
    "new_login",
    "preflight",
    "prepare_cli",
    "run_stage",
    "search_pending",
]
