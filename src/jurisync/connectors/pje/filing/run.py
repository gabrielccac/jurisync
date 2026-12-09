"""Local filing runs: one stage or the whole fill, on the same ``PjeFilingAdapter`` the filing core runs.

A run's ``payload.json`` becomes a ``DraftPlan`` (its PDFs stored once in the run's artifact store) and its
``checkpoint.json`` is the ``PreparationContext`` (``local.CheckpointContext``). ``create-fill`` and ``fill`` run every
phase, skipping the ones recorded with the same fingerprint; a single stage runs its phase again. The portal comes
from the payload; the run-less searches (``pending-search``, ``delete-draft``) use ``DEFAULT_PORTAL``.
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
from jurisync.connectors.pje.filing.adapter import PjeFilingAdapter, StoredArtifacts, translated
from jurisync.connectors.pje.filing.checkpoint import now, pid_alive, write_checkpoint
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.local import CheckpointContext, CreationAmbiguous, LocalArtifacts
from jurisync.connectors.pje.filing.payload import plan_from_payload, validate_fill_payload
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.plan import DraftPlan
from jurisync.connectors.pje.filing.status import pje_check, run_status
from jurisync.connectors.pje.filing.subjects import SubjectsStep
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core import credentials
from jurisync.core.errors import InputError, NotFound
from jurisync.core.http import enable_request_logging
from jurisync.core.mcp import sanitize_diagnostics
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

# A single stage runs the phase that holds it (the party stages run the whole parties phase, the document stages the
# whole documents phase: both only add what the draft still lacks).
PHASE_OF = {
    "create": "create_draft",
    "subject": "subjects",
    "author": "parties",
    "attorney": "parties",
    "public-bodies": "parties",
    "characteristics": "characteristics",
    "main-document": "documents",
    "supporting-documents": "documents",
    "documents": "documents",
}

# A run without a caller's session logs in through a pool, so the login semaphore and the wait after a refused
# login apply. Each run still gets a new login and closes it itself: the pooled entry is never reused.
logins = SessionPool(
    login=lambda portal: cert_login(portal),
    refresh=lambda portal, session: None,
    close=lambda session: None,
    revalidate_after=-1,
)


def search_pending(transport: PjeTransport, name: str | None, cpf: str | None) -> list[dict[str, Any]]:
    """Every Não Protocolados result of the search (all pages)."""
    found = PendingStep(transport).search(name=name, cpf=cpf)
    return [{"draftId": row.draft_id, "draftUrl": row.url, "summary": row.summary} for row in found.rows] + (
        [] if found.complete else [{"partial": True}]
    )


def _load(path: str | None) -> dict | None:
    if not path:
        return None
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def _tenant() -> str:
    return credentials.tenant() or "local"


def _plan(payload: dict, checkpoint_path: str | None) -> DraftPlan:
    if not checkpoint_path:
        raise ValueError("--checkpoint is required for this stage")
    store = LocalArtifacts(Path(checkpoint_path).parent / "artifacts", _tenant())
    return plan_from_payload(payload, tenant=_tenant(), store=store.put)


def _adapter(plan_portal: str, session: Any, checkpoint_path: str | None) -> PjeFilingAdapter:
    root = Path(checkpoint_path).parent / "artifacts" if checkpoint_path else Path(".")
    store = LocalArtifacts(root, _tenant()).store
    return PjeFilingAdapter(plan_portal, lambda portal: nullcontext(session), StoredArtifacts(store))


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


def _context(checkpoint: dict, checkpoint_path: str, stage: str) -> CheckpointContext:
    timeline = StepTimeline(Path(checkpoint_path).with_name("filing-steps.json"), stage)
    return CheckpointContext(checkpoint, lambda data: write_checkpoint(checkpoint_path, data), timeline)


def _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, *, only=None, force=False):
    """Run the adapter on the checkpoint, recording running/complete/failed for the status."""
    if checkpoint.get("creating") and not checkpoint.get("draftId"):
        raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
    holder = checkpoint.get("pid")
    if checkpoint.get("status") == "running" and holder and holder != os.getpid() and pid_alive(holder):
        raise InputError("Another fill is already running for this draft")
    context = _context(checkpoint, checkpoint_path, stage)
    checkpoint.update(status="running", pid=os.getpid(), startedAt=now(), error=None)
    context.save()
    try:
        adapter.run(plan, context, only=only, force=force)
    except BaseException as error:
        failed = isinstance(error, Exception)
        # Read back by pje_get_draft_status: no URLs, local paths or session tokens in the recorded text.
        message = sanitize_diagnostics(f"{type(error).__name__}: {error}")[:300]
        checkpoint.update(status="failed" if failed else "interrupted", error=message)
        context.save()
        raise
    checkpoint.update(status="complete", error=None)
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
    checkpoint = {"runId": destination.parent.name, "stage": "starting", "createdAt": now()}
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(checkpoint, output, ensure_ascii=False, indent=2)
    return checkpoint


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
) -> Any:
    """Run one draft stage; pass an authenticated session of the payload's portal to reuse it.

    ``fill`` and ``create-fill`` skip phases the checkpoint records as done for this payload; ``verify_all`` runs
    every phase again (each still only adds what the draft lacks).
    """
    if stage not in STAGES:
        raise ValueError(f"Unknown draft stage: {stage}")
    payload = _load(payload_path)
    if stage == "status":
        if not checkpoint_path:
            raise ValueError("status requires a checkpoint")
        plan = _plan(payload, checkpoint_path) if payload else None
        return run_status(checkpoint_path, plan)
    if stage in ("pending-search", "delete-draft"):
        if stage == "pending-search" and not (name or cpf):
            raise ValueError("pending-search requires a name or CPF")
        if stage == "delete-draft" and not (draft_id and name):
            raise ValueError("delete-draft requires the draft number and the author's name")
        with _owned_session(DEFAULT_PORTAL, session) as live:
            if stage == "pending-search":
                transport = PjeTransport(portals.pje(DEFAULT_PORTAL), live)
                with translated():
                    return search_pending(transport, name, cpf)
            adapter = PjeFilingAdapter(DEFAULT_PORTAL, lambda portal: nullcontext(live), None)
            adapter.delete(str(draft_id), name=str(name))
            return {"draftId": draft_id, "deleted": True}
    if payload is None:
        raise ValueError("A payload is required for this stage")
    if stage == "subject-options" and (not search or page < 1):
        raise ValueError("subject-options requires search text and a positive page")
    if stage in ("create-fill", "fill"):
        validate_fill_payload(payload)
    plan = _plan(payload, checkpoint_path)  # documents stored and checked before any login
    with _owned_session(plan.portal, session) as live:
        return _run(stage, plan, live, str(checkpoint_path), search, page, verify_all)


def _run(stage: str, plan: DraftPlan, session: Any, checkpoint_path: str, search, page, verify_all) -> Any:
    adapter = _adapter(plan.portal, session, checkpoint_path)
    if stage == "classification":
        with adapter.transport() as t, translated():
            return ClassificationStep(t).options(plan.classification)
    if stage in ("create", "create-fill"):
        if Path(checkpoint_path).exists():
            raise InputError("This run already has a checkpoint; use stage fill to continue it")
        checkpoint = _new_checkpoint(checkpoint_path)
        only = frozenset({"create_draft"}) if stage == "create" else None
        return _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, only=only)
    if not Path(checkpoint_path).exists():
        raise NotFound("This run has no draft yet; use stage create-fill")
    checkpoint = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
    if stage == "fill":
        return _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, force=verify_all)
    if stage in PHASE_OF:
        phase = PHASE_OF[stage]
        if phase not in plan.phases:
            raise InputError("The payload has nothing for this stage")
        return _run_phases(adapter, plan, checkpoint, checkpoint_path, stage, only=frozenset({phase}), force=True)
    draft_id = checkpoint.get("draftId")
    if not draft_id:
        raise NotFound("This run has no draft yet; use stage create-fill")
    with adapter.transport() as t, translated():
        draft = PendingStep(t).draft(str(draft_id), cpf=plan.author.cpf, name=plan.author.name)
        if stage == "pending":
            return {"draftId": draft_id, "inNaoProtocolados": draft is not None}
        if draft is None:
            raise NotFound("The draft was not found in Não Protocolados")
        if stage == "subject-options":
            return SubjectsStep(t).search(draft, str(search), page)
        manifest = adapter.manifest(plan) if plan.documents else None
        found = adapter.inspect(plan, t, draft, manifest)
        return run_status(checkpoint_path, plan, pje_check(found, manifest))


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
    parser.add_argument("--mcp", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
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


__all__ = ["DEFAULT_PORTAL", "STAGES", "WRITE_STAGES", "main", "run_stage", "search_pending"]
