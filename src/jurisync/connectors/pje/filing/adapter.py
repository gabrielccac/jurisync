"""``PjeFilingAdapter``: prepares a petição inicial draft in any JSF PJe portal for the filing core's runner.

It implements ``AsyncPreparationAdapter`` and ``RemoteDraftDeleter`` and only prepares: the capabilities say
``draft_only``, so the lawyer reviews the draft in Não Protocolados and files it there. There is no send, signature
or receipt here.

Phases (``plan.PHASES``): ``create_draft`` (Incluir, reserved before and bound right after), ``subjects``, ``parties``,
``characteristics``, ``documents`` and ``verify``, which re-reads everything with the transport in read-only mode and
is the only way to ``ready``. A phase recorded with the same fingerprint is skipped on a resume.

What reaches events, issues and logs is codes, counts, opaque item references (``doc-01``, ``party-active-01``) and
exception class names: never a party's name, a CPF, a file name or a draft URL. Errors leave as the core's typed
errors with fixed messages: a lost or expired session and a partial list are retryable (``portal_unavailable``), a
conflict on the draft needs a person (``FilingNeedsHuman``), bad input is ``invalid_input``.
"""

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from jurisync import portals
from jurisync.connectors.pje.filing.author import AuthorStep
from jurisync.connectors.pje.filing.characteristics import CharacteristicsStep
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.documents import DocumentsNeedReview, DocumentsStep
from jurisync.connectors.pje.filing.manifest import DocumentManifest, DocumentMatch
from jurisync.connectors.pje.filing.parties import PartiesStep, attorney_present
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.plan import MAX_DOCUMENT_BYTES, DraftPlan, from_spec
from jurisync.connectors.pje.filing.retry import is_transient
from jurisync.connectors.pje.filing.subjects import SubjectsStep
from jurisync.connectors.pje.filing.transport import (
    DraftMismatch,
    DraftRef,
    Inconclusive,
    PjeTransport,
    ReadOnlyViolation,
    has_draft_flow,
)
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.errors import LOGIN, InputError, JurisyncError, NotFound, PortalError, PortalUnavailable
from jurisync.core.filing import (
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    FilingRejected,
    FilingSpec,
    PreparationContext,
)
from jurisync.core.session_pool import LoginFailed, SessionExpired
from jurisync.portals import Portal

log = logging.getLogger(__name__)

SessionOpener = Callable[[Portal], AbstractContextManager[Any]]
Status = Literal["verified", "missing", "needs_review", "inconclusive"]


class ArtifactSource(Protocol):
    def resolve(self, tenant: str, ref: ArtifactRef) -> tuple[str, bytes]:
        """(stored name, bytes) of the tenant's artifact, checked against ``ref``."""
        ...


class StoredArtifacts:
    """Artifacts of ``core.artifacts``, resolved in the filing's own tenant."""

    def __init__(self, store: ArtifactStore) -> None:
        self.store = store

    def resolve(self, tenant: str, ref: ArtifactRef) -> tuple[str, bytes]:
        try:
            artifact, handle = self.store.get(tenant, ref.artifact_id)
        except FileNotFoundError:
            raise NotFound("Um anexo do protocolo não foi encontrado ou expirou.") from None
        with handle:
            content = handle.read(MAX_DOCUMENT_BYTES + 1)
        if (artifact.sha256, artifact.size, artifact.pages) != (ref.sha256, ref.size_bytes, ref.pages):
            raise InputError("Um anexo não confere com o conteúdo revisado.")
        return artifact.name, content


@dataclass(frozen=True)
class Inspection:
    """What a read-only check of the draft found, per area. Only references and counts: no content."""

    listed: Status
    subjects: Status
    parties: Status
    characteristics: Status
    documents: Status
    match: DocumentMatch | None

    @property
    def areas(self) -> dict[str, Status]:
        return {
            "listed": self.listed,
            "subjects": self.subjects,
            "parties": self.parties,
            "characteristics": self.characteristics,
            "documents": self.documents,
        }

    @property
    def status(self) -> Status:
        found = set(self.areas.values())
        for status in ("inconclusive", "needs_review", "missing"):
            if status in found:
                return status  # type: ignore[return-value]
        return "verified"


@contextmanager
def translated() -> Iterator[None]:
    """The core's typed errors, with fixed messages, for whatever a draft step raised."""
    try:
        yield
    except JurisyncError:
        raise  # FilingNeedsHuman, PreparationCancelled and the context's own errors among them
    except DocumentsNeedReview:
        raise FilingNeedsHuman("Os documentos do rascunho precisam de conferência no PJe.") from None
    except DraftMismatch:
        raise FilingNeedsHuman("O PJe abriu um rascunho diferente do vinculado a este protocolo.") from None
    except (SessionExpired, Inconclusive) as error:
        log.info("PJe draft step stopped (%s)", type(error).__name__)
        raise PortalUnavailable("O PJe não mostrou o rascunho por inteiro; retome a preparação.") from None
    except ReadOnlyViolation:
        raise PortalError("A conferência do rascunho tentou alterar o PJe e foi interrompida.") from None
    except ValueError:
        raise InputError("Os dados do protocolo não servem para o rascunho do PJe.") from None
    except Exception as error:  # noqa: BLE001 - adapter boundary: becomes a typed error with a fixed message
        log.info("PJe draft step failed (%s)", type(error).__name__)
        if is_transient(error):
            raise PortalUnavailable("O PJe não respondeu a tempo; retome a preparação.") from None
        raise PortalError("O PJe respondeu de um jeito inesperado nesta etapa do rascunho.") from None


class PjeFilingAdapter:
    def __init__(
        self,
        portal: Portal | str,
        sessions: SessionOpener,
        artifacts: ArtifactSource | None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.portal = portals.pje(portal) if isinstance(portal, str) else portal
        if not has_draft_flow(self.portal):
            raise ValueError("This portal has no JSF PJe draft flow")
        self._sessions = sessions
        self._artifacts = artifacts
        self._sleep = sleep
        self.capabilities = FilingCapabilities(
            filing_types=("peticao_inicial",),
            max_attachment_bytes=MAX_DOCUMENT_BYTES,
            kinds=("inicial",),
            modes=("draft_only",),
            supports_draft_delete=True,
        )

    # -- core protocols ------------------------------------------------------------------------------------------

    def plan(self, spec: FilingSpec) -> DraftPlan:
        plan = from_spec(spec)
        if plan.portal != self.portal.key:
            raise InputError("O protocolo é de outro portal.")
        return plan

    def phases(self, spec: FilingSpec) -> tuple[str, ...]:
        return self.plan(spec).phases

    def prepare(self, spec: FilingSpec, context: PreparationContext) -> None:
        self.run(self.plan(spec), context)

    def delete_remote_draft(self, spec: FilingSpec, remote_draft_id: str) -> None:
        plan = self.plan(spec)
        self.delete(remote_draft_id, name=plan.author.name, cpf=plan.author.cpf)

    # -- the work ------------------------------------------------------------------------------------------------

    @contextmanager
    def transport(self) -> Iterator[PjeTransport]:
        """A transport on a session of the portal. A login that does not go through keeps its reason as the code."""
        with ExitStack() as stack:
            try:
                session = stack.enter_context(self._sessions(self.portal))
            except LoginFailed as error:
                actor, retryable = LOGIN.get(error.reason, ("operator", False))
                log.info("PJe login for the draft failed (%s)", error.reason)
                raise PortalError(
                    "O login no portal não foi concluído.", code=error.reason, retryable=retryable, actor=actor
                ) from None
            yield PjeTransport(self.portal, session, sleep=self._sleep)

    def manifest(self, plan: DraftPlan) -> DocumentManifest:
        artifacts = self._artifacts
        if artifacts is None:
            raise InputError("Este uso do adaptador não resolve anexos.")
        return DocumentManifest.build(plan.documents or (), lambda ref: artifacts.resolve(plan.tenant, ref))

    def run(
        self, plan: DraftPlan, context: PreparationContext, *, only: frozenset[str] | None = None, force: bool = False
    ) -> None:
        """Run the plan's phases (``only`` some of them; ``force`` even when recorded with the same fingerprint)."""
        manifest = self.manifest(plan) if plan.documents else None  # bytes checked before any request
        with self.transport() as t, translated():
            draft = self._draft(plan, t, context)
            if context.completed("create_draft") != plan.fingerprint("create_draft"):
                context.record_phase_done("create_draft", plan.fingerprint("create_draft"))
            for phase in plan.phases[1:]:
                fingerprint = plan.fingerprint(phase)
                if (only is not None and phase not in only) or (not force and context.completed(phase) == fingerprint):
                    continue
                context.heartbeat()
                if phase == "subjects":
                    self._subjects(plan, t, draft, context)
                elif phase == "parties":
                    self._parties(plan, t, draft, context)
                elif phase == "characteristics":
                    self._characteristics(plan, t, draft, context)
                elif phase == "documents":
                    self._documents(manifest, t, draft, context)
                else:
                    self._verify(plan, manifest, t, draft, context)
                context.record_phase_done(phase, fingerprint)

    def _draft(self, plan: DraftPlan, t: PjeTransport, context: PreparationContext) -> DraftRef:
        """The bound draft, or a new one: reserved right before Incluir and bound right after it."""
        remote = context.remote_draft_id
        if remote is None:
            context.emit_event("create_draft", "creating")
            draft = ClassificationStep(t).create(
                plan.classification, reserve=context.reserve_remote_creation, bind=context.bind_remote_draft
            )
            context.emit_event("create_draft", "item_done", item_ref="draft-01")
            return draft
        # The listing's own link when the draft already shows its author; otherwise the draft page of the bound ID
        # (a draft without an author is not found by a party search). Either URL is checked against the ID.
        draft = None
        with suppress(Inconclusive):
            draft = PendingStep(t).draft(remote, cpf=plan.author.cpf, name=plan.author.name)
        if draft is None:
            draft = t.draft_ref(f"{t.update_url}?idProcesso={remote}&id={remote}", remote)
        t.bind(remote)
        return draft

    def _subjects(self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, context: PreparationContext) -> None:
        total = len(plan.subjects)

        def on_item(position: int, added: bool) -> None:
            ref = f"subject-{position:02d}"
            context.emit_event(
                "subjects", "item_done" if added else "item_skipped", item_ref=ref, status="ok" if added else "skipped"
            )
            context.update_items("subjects", done=position, total=total)

        SubjectsStep(t).ensure(draft, plan.subjects, on_item)

    def _parties(self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, context: PreparationContext) -> None:
        parties = PartiesStep(t)
        total = 1 + len(plan.attorneys) + len(plan.bodies)
        done = 0

        def report(code_added: str, added: bool, ref: str) -> None:
            nonlocal done
            done += 1
            context.emit_event(
                "parties", code_added if added else "item_skipped", item_ref=ref, status="ok" if added else "skipped"
            )
            context.update_items("parties", done=done, total=total)

        panel: str | None = parties.panel(draft)
        result = AuthorStep(t, parties).ensure(draft, plan.author, panel)
        report("party_added", result["added"], "party-active-01")
        if result["added"] or result["addressChanged"]:
            context.emit_event("parties", "field_set", item_ref="party-active-01")
            panel = None
        for index, attorney in enumerate(plan.attorneys, 1):
            added = parties.ensure_attorney(draft, attorney, panel)
            report("party_added", added, f"rep-{index:02d}")
            panel = None if added else panel
        counters = {"passive": 0, "other": 0}
        for body in plan.bodies:
            pole = "passive" if body.role is None else "other"
            counters[pole] += 1
            added = parties.ensure_body(draft, body, panel)
            report("party_added", added, f"party-{pole}-{counters[pole]:02d}")
            panel = None if added else panel

    def _characteristics(self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, context: PreparationContext) -> None:
        assert plan.characteristics is not None  # the phase only exists with them
        saved = CharacteristicsStep(t).ensure(draft, plan.characteristics)
        changed = saved["fieldsSaved"] or saved["priorityAdded"]
        context.emit_event(
            "characteristics", "field_set" if changed else "item_skipped", status="ok" if changed else "skipped"
        )

    def _documents(
        self, manifest: DocumentManifest | None, t: PjeTransport, draft: DraftRef, context: PreparationContext
    ) -> None:
        assert manifest is not None  # the phase only exists with documents
        first: dict[int, str] = {}

        def on_round(match: DocumentMatch, attempts: dict[int, int]) -> None:
            if not first:
                first.update(match.states)
            context.update_items(
                "documents",
                done=len(match.of("verified")),
                total=len(manifest.items),
                needs_review=len(match.of("wrong_type")) + len(match.of("duplicate")) + len(match.extras),
            )
            context.heartbeat()

        try:
            DocumentsStep(t).ensure(draft, manifest, on_round=on_round, sleep=self._sleep)
        except DocumentsNeedReview as error:
            if error.match is not None:
                for item in manifest.items:
                    if error.match.states[item.index] in ("wrong_type", "duplicate"):
                        context.emit_event(
                            "documents", "mismatch", item_ref=item.ref, status="failed", error_code="filing_needs_human"
                        )
                if error.match.extras or not error.match.ordered:
                    context.emit_event("documents", "mismatch", status="failed", error_code="filing_needs_human")
            raise
        for item in manifest.items:
            if first.get(item.index) == "verified":
                context.emit_event("documents", "already_attached", item_ref=item.ref, status="skipped")
            else:
                context.emit_event("documents", "document_attached", item_ref=item.ref)

    # -- read-only verification ----------------------------------------------------------------------------------

    def inspect(
        self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, manifest: DocumentManifest | None
    ) -> Inspection:
        """Read the whole draft without changing it (the transport refuses any write meanwhile)."""
        t.read_only = True
        try:
            return self._inspect(plan, t, draft, manifest)
        finally:
            t.read_only = False

    def _inspect(
        self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, manifest: DocumentManifest | None
    ) -> Inspection:
        try:
            listed: Status = (
                "verified" if PendingStep(t).find(draft.id, cpf=plan.author.cpf, name=plan.author.name) else "missing"
            )
        except Inconclusive:
            listed = "inconclusive"
        codes, complete = SubjectsStep(t).read(draft)
        wanted = {subject.code for subject in plan.subjects}
        subjects: Status = (
            "needs_review"
            if set(codes) - wanted
            else "verified"
            if wanted <= set(codes)
            else "missing"
            if complete
            else "inconclusive"
        )
        parties_step = PartiesStep(t)
        panel = parties_step.panel(draft)
        checks = [PartiesStep.author_present(panel, plan.author.cpf, plan.author.name)]
        active_rows, active_complete = PartiesStep.rows(panel, "poloAtivoDatalistDiv")
        checks += [(attorney_present(active_rows, item), active_complete) for item in plan.attorneys]
        checks += [parties_step.body_present(panel, body) for body in plan.bodies]
        parties: Status = (
            "verified"
            if all(present for present, _ in checks)
            else "inconclusive"
            if not all(conclusive for _, conclusive in checks)
            else "missing"
        )
        if parties == "verified" and plan.author.address is not None:
            parties = "verified" if AuthorStep(t, parties_step).address_selected(draft, plan.author) else "missing"
        characteristics: Status = "verified"
        if plan.characteristics is not None:
            saved = CharacteristicsStep(t).read(draft)
            characteristics = (
                "inconclusive"
                if saved.priorities is None
                else "verified"
                if saved.matches(plan.characteristics)
                else "missing"
            )
        documents: Status = "verified"
        match = None
        if manifest is not None:
            match = manifest.match(DocumentsStep(t).listing(draft))
            documents = (
                "needs_review"
                if match.needs_review
                else "verified"
                if match.verified
                else "inconclusive"
                if not match.complete
                else "missing"
            )
        return Inspection(listed, subjects, parties, characteristics, documents, match)

    def _verify(
        self,
        plan: DraftPlan,
        manifest: DocumentManifest | None,
        t: PjeTransport,
        draft: DraftRef,
        context: PreparationContext,
    ) -> None:
        found = self.inspect(plan, t, draft, manifest)
        for area, status in found.areas.items():
            if status != "verified":
                log.info("PJe draft check: %s is %s", area, status)
        if found.status == "inconclusive":
            raise Inconclusive("PJe did not show the whole draft")
        if found.status != "verified":
            context.emit_event("verify", "mismatch", status="failed", error_code="filing_needs_human")
            raise FilingNeedsHuman("O rascunho no PJe não confere com o protocolo revisado.")
        if manifest is not None:
            # Name (with the hash tag), type, description and order were proven; the bytes PJe holds were not.
            context.emit_event("verify", "hash_unverifiable", status="warning")
        context.emit_event("verify", "verified")

    # -- deletion ------------------------------------------------------------------------------------------------

    def delete(self, draft_id: str, *, name: str, cpf: str | None = None) -> None:
        """Delete the draft from Não Protocolados under the column guards; see ``PendingStep.delete``.

        ``FilingRejected`` means nothing was posted; any other error means the outcome is uncertain.
        """
        step: PendingStep | None = None
        try:
            with self.transport() as t:
                step = PendingStep(t)
                step.delete(draft_id, name=name, cpf=cpf)
        except FilingRejected:
            raise
        except Exception as error:  # noqa: BLE001 - classified by whether the Remover was posted
            log.info("PJe draft deletion stopped (%s)", type(error).__name__)
            if step is None or not step.posted:
                raise FilingRejected("A exclusão não foi enviada ao PJe; nada foi excluído.") from None
            raise PortalError("O PJe não confirmou a exclusão do rascunho; confira em Não Protocolados.") from None
