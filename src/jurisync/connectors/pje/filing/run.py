"""Local filing runs: one stage or the whole fill, on the same ``PjeFilingAdapter`` the filing core runs.

A run's ``payload.json`` becomes a ``DraftPlan`` (its PDFs hashed and stored once in the run's artifact store) and
its ``checkpoint.json`` is the ``PreparationContext`` (``local.CheckpointContext``). ``create-fill`` and ``fill`` run
every phase, skip the ones recorded with the same fingerprint, reopen any the draft no longer satisfies and end with
the read-only verification; a single stage runs only the part it names and records nothing. Writes are for
``WRITE_PORTALS``; the run-less searches (``pending-search``, ``delete-draft``) use ``DEFAULT_PORTAL``.
"""

import argparse
import json
import logging
import os
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.auth.certificate import cert_login
from jurisync.connectors.pje.auth.sessions import auth_method
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.adapter import (
    PjeFilingAdapter,
    StoredArtifacts,
    carries_token,
    locator_shape,
    translated,
)
from jurisync.connectors.pje.filing.checkpoint import now, pid_alive, write_checkpoint
from jurisync.connectors.pje.filing.classification import ClassificationStep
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
from jurisync.connectors.pje.filing.payload import (
    classification_of,
    payload_portal,
    plan_from_payload,
    validate_fill_payload,
)
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.plan import DraftPlan
from jurisync.connectors.pje.filing.status import pje_check, run_status
from jurisync.connectors.pje.filing.subjects import SubjectsStep
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core import certificate, credentials, file_lock
from jurisync.core.errors import InputError, NotFound
from jurisync.core.http import enable_request_logging
from jurisync.core.mcp import sanitize_diagnostics
from jurisync.core.responses import listing, slice_budget
from jurisync.core.session_pool import SessionPool
from jurisync.customers import load_env_file
from jurisync.paths import REPO_ROOT

# The portal of the searches that have no run (and so no payload naming one).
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


# A run without a caller's session logs in through a pool, so the login semaphore and the wait after a refused
# login apply. Each run still gets a new login and closes it itself: the pooled entry is never reused.
logins = SessionPool(
    login=lambda portal: cert_login(portal),
    refresh=lambda portal, session: None,
    close=lambda session: None,
    revalidate_after=-1,
)


WRITE_PORTALS = frozenset({"trf5-1g"})  # the portals whose drafts the local tools may write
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


def _pending_item(draft_id: str, url: str, summary: str) -> dict[str, Any]:
    """One search result, bounded before the answer's budget is applied (one huge row cannot exceed it)."""
    item: dict[str, Any] = {"draftId": draft_id, "draftUrl": url[:2048], "summary": summary[:MAX_SUMMARY]}
    if len(summary) > MAX_SUMMARY:
        item["summaryTruncated"] = True
    return item


def fresh_logins(portal: Any):
    """A brand-new login of the portal, closed after use: a session with no draft selected yet."""
    return _owned_session(portal.key, None)


def preflight(stage: str, payload_path: str | None, checkpoint_path: str | None) -> str | None:
    """The guards a stage needs before any session is opened; returns the portal its session must be of.

    A write needs a payload of ``WRITE_PORTALS``; a run already bound keeps its pinned portal and tenant, and a run
    whose creation went unanswered is refused. Reads go to the run's pinned portal.
    """
    payload = _load(payload_path)
    checkpoint = _read_checkpoint(checkpoint_path) if checkpoint_path else None
    if checkpoint is not None and checkpoint.get("tenant") not in (None, _tenant()):
        raise InputError("Esta execução pertence a outro escritório; prepare uma nova execução.")
    if stage not in WRITE_STAGES or stage == "delete-draft":
        pinned = checkpoint.get("portal") if checkpoint else None
        return str(pinned) if pinned else (payload_portal(payload) if payload else None)
    if payload is None:
        raise ValueError("A payload is required for this stage")
    portal = payload_portal(payload)
    if portal not in WRITE_PORTALS:
        raise InputError("As etapas locais de escrita só atendem o TRF5 1º grau por enquanto.")
    validate_fill_payload(payload, files=False)  # the documents' descriptions among them, before any login
    if checkpoint is not None:
        if checkpoint.get("portal") not in (None, portal):
            raise InputError("Esta execução pertence a outro portal ou escritório; prepare uma nova execução.")
        if checkpoint.get("creating") and not checkpoint.get("draftId"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
    return portal


def _load(path: str | None) -> dict | None:
    if not path or not Path(path).exists():
        return None
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def _tenant() -> str:
    return credentials.tenant() or "local"


def _store(checkpoint_path: str) -> LocalArtifacts:
    return LocalArtifacts(Path(checkpoint_path).parent / "artifacts", _tenant())


def _adapter(
    portal: str, session: Any, checkpoint_path: str | None, fresh: Any = None, holder: str | None = None
) -> PjeFilingAdapter:
    artifacts = StoredArtifacts(_store(checkpoint_path).store) if checkpoint_path else None
    return PjeFilingAdapter(
        portal, lambda _: nullcontext(session), artifacts, fresh_sessions=fresh, certificate_holder_cpf=holder
    )


def certificate_holder(portal: str, lent: bool) -> str | None:
    """The CPF of the A1 holder the run's sessions log in with, or None when they do not log in with an A1.

    A run's own logins (``logins``, ``fresh_logins``) always use the A1; a session the caller lends (the MCP server's
    pool) does when the portal's method is the certificate. PJe adds that lawyer to the active pole by itself.
    """
    if lent and auth_method(portal) != "certificate_totp":
        return None
    return certificate.configured_holder_cpf()


@contextmanager
def _owned_session(portal_key: str, session: Any):
    if session is not None:
        yield session
        return
    with logins.session(portal_key) as owned:
        try:
            yield owned
        finally:
            owned.close()


@contextmanager
def _run_lock(checkpoint_path: str):
    """One process per run, held from the first read of the checkpoint to the last write."""
    try:
        with file_lock.locked(checkpoint_path, wait=0):
            yield
    except file_lock.LockBusy:
        raise InputError("Outra execução está usando este rascunho agora; aguarde ela terminar.") from None


def _read_checkpoint(checkpoint_path: str) -> dict[str, Any] | None:
    path = Path(checkpoint_path)
    return migrate(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None


def _context(checkpoint: dict, checkpoint_path: str, stage: str) -> CheckpointContext:
    timeline = StepTimeline(Path(checkpoint_path).with_name("filing-steps.json"), stage)
    return CheckpointContext(checkpoint, lambda data: write_checkpoint(checkpoint_path, data), timeline)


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
        # Read back by pje_get_draft_status: the adapter's messages are fixed texts; no URL, path or token.
        message = sanitize_diagnostics(f"{type(error).__name__}: {error}")[:300]
        checkpoint.update(status="failed" if failed else "interrupted", error=message)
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


def _read_plan(payload: dict | None, checkpoint: dict | None) -> DraftPlan | None:
    """The plan for a read: the run's pinned documents, no file opened; None when the payload is not usable.

    A checkpoint from before the manifest pins no document: the plan then has no documents (``documents`` None),
    so the author, the parties and the phases without documents can still be read, and the documents are reported
    as not checkable rather than guessed from the local files.
    """
    if payload is None:
        return None
    try:
        if (checkpoint or {}).get("manifest") is None and payload.get("documents"):
            return plan_from_payload(
                {key: value for key, value in payload.items() if key != "documents"}, tenant=_tenant()
            )
        return plan_from_payload(payload, tenant=_tenant(), pinned=pinned_refs(checkpoint or {}))
    except ValueError:
        return None


def run_stage(
    stage: str,
    *,
    payload_path: str | None = None,
    checkpoint_path: str | None = None,
    search: str | None = None,
    page: int = 1,
    name: str | None = None,
    cpf: str | None = None,
    session: Any = None,
    verify_all: bool = False,
    draft_id: str | None = None,
    offset: int = 0,
    fresh_sessions: Any = None,
) -> Any:
    """Run one draft stage; pass an authenticated session of the run's portal to reuse it.

    Reads take only what they read: ``status`` the local files (nothing is written, no PDF is opened),
    ``classification`` the payload, ``subject-options`` and ``pending`` the checkpoint. Writes hold the run's lock,
    check the pinned portal, tenant and documents before login, and are limited to ``WRITE_PORTALS``.
    """
    if stage not in STAGES:
        raise ValueError(f"Unknown draft stage: {stage}")
    payload = _load(payload_path)
    if stage == "status":
        if not checkpoint_path:
            raise ValueError("status requires a checkpoint")
        checkpoint = _read_checkpoint(checkpoint_path) or {}
        return run_status(checkpoint_path, _read_plan(payload, checkpoint))
    if stage == "pending-search":
        if not (name or cpf):
            raise ValueError("pending-search requires a name or CPF")
        with _owned_session(DEFAULT_PORTAL, session) as live, translated():
            return search_pending(PjeTransport(portals.pje(DEFAULT_PORTAL), live), name, cpf, offset)
    if stage == "delete-draft":
        if not (draft_id and name and cpf):
            raise ValueError("delete-draft requires the draft number, the author's name and the author's CPF")
        with _owned_session(DEFAULT_PORTAL, session) as live:
            _adapter(DEFAULT_PORTAL, live, None).delete(str(draft_id), name=str(name), cpf=str(cpf))
            return {"draftId": draft_id, "deleted": True}
    if stage == "classification":
        if payload is None:
            raise ValueError("classification requires a payload")
        portal = payload_portal(payload)
        with _owned_session(portal, session) as live, _adapter(portal, live, None).transport() as t, translated():
            return ClassificationStep(t).options(classification_of(payload))
    if not checkpoint_path:
        raise ValueError("--checkpoint is required for this stage")
    if stage in ("subject-options", "pending", "status-check"):
        return _read_stage(stage, payload, checkpoint_path, search, page, session)
    if payload is None:
        raise ValueError("A payload is required for this stage")
    # A draft reopened by its locator needs a session with no draft selected: a new login, unless the caller gives
    # its own opener of fresh sessions. A caller that lends its own session and no opener gets no reopening.
    fresh = fresh_sessions if fresh_sessions is not None else (fresh_logins if session is None else None)
    return _write_stage(stage, payload, checkpoint_path, session, verify_all, fresh)


def _read_stage(stage: str, payload: dict | None, checkpoint_path: str, search, page, session) -> Any:
    checkpoint = _read_checkpoint(checkpoint_path)
    if checkpoint is None or not checkpoint.get("draftId"):
        raise NotFound("This run has no draft yet; use stage create-fill")
    draft_id = str(checkpoint["draftId"])
    portal = str(checkpoint.get("portal") or (payload_portal(payload) if payload else DEFAULT_PORTAL))
    plan = _read_plan(payload, checkpoint)
    if stage == "subject-options" and (not search or page < 1):
        raise ValueError("subject-options requires search text and a positive page")
    with _owned_session(portal, session) as live:
        adapter = _adapter(portal, live, checkpoint_path, holder=certificate_holder(portal, session is not None))
        with adapter.transport() as t, translated():
            pending = PendingStep(t)
            if stage == "pending":
                if plan is None:
                    raise ValueError("pending requires the run's payload: Não Protocolados is searched by its author")
                found = pending.find(draft_id, cpf=plan.author.cpf, name=plan.author.name)
                return {"draftId": draft_id, "inNaoProtocolados": found is not None}
            known = checkpoint.get("draftUrl")
            if stage == "subject-options":
                # Only lists the portal's subject choices (nothing of the draft is read or written).
                if known and locator_shape(t, str(known), draft_id) and carries_token(t, str(known)):
                    draft = t.draft_ref(str(known), draft_id, issued=True)
                elif plan is not None:
                    draft = pending.draft(draft_id, cpf=plan.author.cpf, name=plan.author.name)
                else:
                    raise ValueError("This run keeps no draft link; give its payload to search by the author")
                if draft is None:
                    raise NotFound("The draft was not found in Não Protocolados")
                return SubjectsStep(t).search(draft, str(search), page)
            if plan is None:
                raise ValueError("status-check requires the run's payload")
            # The check reports on the draft: it is opened only by its row in a complete search by its author.
            draft = pending.draft(draft_id, cpf=plan.author.cpf, name=plan.author.name)
            if draft is None:
                raise NotFound("The draft is not listed by its author in Não Protocolados; check it in PJe")
            manifest = adapter.manifest(plan) if plan.documents else None
            found = adapter.inspect(plan, t, draft, manifest)
            documents_expected = bool((payload or {}).get("documents"))
            return run_status(checkpoint_path, plan, pje_check(found, manifest, documents_expected))


def _write_stage(stage: str, payload: dict, checkpoint_path: str, session: Any, verify_all: bool, fresh: Any) -> Any:
    portal = payload_portal(payload)
    if portal not in WRITE_PORTALS:
        raise InputError("As etapas locais de escrita só atendem o TRF5 1º grau por enquanto.")
    if stage in ("create-fill", "fill"):
        validate_fill_payload(payload)
    with _run_lock(checkpoint_path):
        checkpoint = _read_checkpoint(checkpoint_path)
        if checkpoint is not None and checkpoint.get("creating") and not checkpoint.get("draftId"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
        creating = stage in ("create", "create-fill")
        if creating and checkpoint is not None:
            raise InputError("This run already has a checkpoint; use stage fill to continue it")
        if not creating and (checkpoint is None or not checkpoint.get("draftId")):
            raise NotFound("This run has no draft yet; use stage create-fill")
        plan = plan_from_payload(payload, tenant=_tenant(), store=_store(checkpoint_path).put)
        if checkpoint is not None:
            checkpoint.setdefault("portal", DEFAULT_PORTAL)  # an older run had no pin: it could only be TRF5 1G
            check_pins(checkpoint, plan, _tenant())
        checkpoint = checkpoint if checkpoint is not None else _new_checkpoint(checkpoint_path)
        pin(checkpoint, plan, _tenant())
        with _owned_session(plan.portal, session) as live:
            holder = certificate_holder(plan.portal, session is not None)
            adapter = _adapter(plan.portal, live, checkpoint_path, fresh, holder)
            if stage == "create":
                return _run_phases(
                    adapter, plan, checkpoint, checkpoint_path, stage, full=False, only=frozenset({"create_draft"})
                )
            if stage in ("create-fill", "fill"):
                return _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, force=verify_all)
            phase, parts = STAGE_SCOPE[stage]
            if phase not in plan.phases:
                raise InputError("The payload has nothing for this stage")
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


def main() -> None:
    load_env_file(os.environ.get("JURISYNC_ENV_FILE") or REPO_ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    parser = argparse.ArgumentParser(description="Prepare a PJe draft (never protocolled) via direct requests")
    parser.add_argument("--payload")
    parser.add_argument("--stage", choices=STAGES, default="classification")
    parser.add_argument("--checkpoint")
    parser.add_argument("--search", help="Assunto text for the read-only subject-options stage")
    parser.add_argument("--name", help="Parte name for the read-only pending-search stage")
    parser.add_argument("--cpf", help="Parte CPF for the read-only pending-search stage")
    parser.add_argument("--page", type=int, default=1, help="Assunto result page (default: 1)")
    parser.add_argument("--draft-id", help="Draft number for the delete-draft stage")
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
            payload_path=args.payload,
            checkpoint_path=args.checkpoint,
            search=args.search,
            page=args.page,
            name=args.name,
            cpf=args.cpf,
            verify_all=args.verify_all,
            draft_id=args.draft_id,
        )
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
    "STAGES",
    "WRITE_PORTALS",
    "WRITE_STAGES",
    "fresh_logins",
    "main",
    "preflight",
    "run_stage",
    "search_pending",
]
