"""``PjeFilingAdapter``: prepares a petição inicial draft in any JSF PJe portal for the filing core's runner.

It implements ``AsyncPreparationAdapter`` and ``RemoteDraftDeleter`` and only prepares: the capabilities say
``draft_only``, so the lawyer reviews the draft in Não Protocolados and files it there. There is no send, signature
or receipt here.

Phases (``plan.PHASES``): ``create_draft`` (Incluir, reserved before and bound right after), ``subjects``, ``parties``,
``characteristics``, ``documents`` and ``verify``, which checks each area's persisted values and is the only way
to ``ready``. A phase recorded with the same fingerprint is skipped on a resume.

What reaches events, issues and logs is codes, counts, opaque item references (``doc-01``, ``party-active-01``) and
exception class names: never a party's name, a CPF, a file name or a draft URL. Errors leave as the core's typed
errors with fixed messages: a lost or expired session and a partial list are retryable (``portal_unavailable``), a
conflict on the draft needs a person (``FilingNeedsHuman``), bad input is ``invalid_input``.
"""

import copy
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urljoin, urlsplit

from jurisync import portals
from jurisync.connectors.pje.auth.metrics import login_requests
from jurisync.connectors.pje.auth.record import logged_in_holder
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.author import AuthorStep
from jurisync.connectors.pje.filing.catalog import CONDITIONAL_REFERENCE_PORTALS
from jurisync.connectors.pje.filing.characteristics import CharacteristicsStep
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.documents import DocumentsNeedReview, DocumentsStep
from jurisync.connectors.pje.filing.incidental import IncidentalStep, editor_origin, origin_tabs
from jurisync.connectors.pje.filing.local import CheckpointContext, CreationAmbiguous
from jurisync.connectors.pje.filing.manifest import DocumentManifest, DocumentMatch
from jurisync.connectors.pje.filing.parsing import ATTORNEY_ROLES, PartyRow, digits, remote_classification
from jurisync.connectors.pje.filing.parties import ACTIVE, OTHERS, PASSIVE, POLES, PartiesStep, representative_matches
from jurisync.connectors.pje.filing.party_fields import PartyFields
from jurisync.connectors.pje.filing.pending import CheckpointDraft, PendingStep
from jurisync.connectors.pje.filing.plan import MAX_DOCUMENT_BYTES, DraftPlan, plan_from_legacy_snapshot
from jurisync.connectors.pje.filing.profiles import PjeFilingProfile, profile_for
from jurisync.connectors.pje.filing.projection import catalog_of, plan_from_request
from jurisync.connectors.pje.filing.retry import is_transient
from jurisync.connectors.pje.filing.subjects import SubjectsStep
from jurisync.connectors.pje.filing.transport import (
    DraftMismatch,
    DraftRef,
    IncidentalReferenceRequired,
    Inconclusive,
    PjeTransport,
    ReadOnlyViolation,
    has_draft_flow,
    is_new_login,
)
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.certificate import CertificateUnreadable
from jurisync.core.errors import (
    LOGIN,
    InputError,
    JurisyncError,
    NotConfigured,
    NotFound,
    NotSupported,
    PortalError,
    PortalUnavailable,
    login_step,
)
from jurisync.core.filing import (
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    FilingRejected,
    FilingRequestSnapshot,
    PreparationContext,
)
from jurisync.core.filing.models import LegacyFilingSnapshot, StoredFilingInput, thaw_json
from jurisync.core.filing.request import label_matches
from jurisync.core.session_pool import LoginFailed, PortalNotAllowed, SessionBusy, SessionExpired
from jurisync.portals import Portal

log = logging.getLogger(__name__)

SessionOpener = Callable[[Portal], AbstractContextManager[Any]]
Status = Literal["verified", "missing", "needs_review", "inconclusive"]
OriginEvidence = Literal["editor", "confirmed_at_creation", "not_shown", "mismatch"]
CERTIFICATE_STEP = "não repita; confira o arquivo do certificado A1 e o PIN configurados e a validade do certificado."
LOGIN_UNREADABLE_STEP = (
    "não repita; confira o login configurado deste portal (o arquivo do certificado A1 e o PIN, ou o autenticador)."
)
BUSY_STEP = "todos os logins do servidor estão em uso; tente de novo em alguns minutos."


class ArtifactSource(Protocol):
    def resolve(self, tenant: str, ref: ArtifactRef) -> tuple[str, bytes]:
        """(stored name, bytes) of the tenant's artifact, checked against ``ref``. The manifest refuses bytes past the
        portal's limit, so a source may read the whole file or stop one byte past a limit of its own."""
        ...


class StoredArtifacts:
    """Artifacts of ``core.artifacts``, resolved in the filing's own tenant."""

    def __init__(self, store: ArtifactStore, *, max_bytes: int | None = None) -> None:
        """``max_bytes``: the portal's document limit; one byte past it is read, so the manifest refuses a larger file
        instead of uploading a cut one. Left out, the adapter sets its profile's (``bounded``), and a direct caller
        reads up to TRF5's."""
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("A document limit is at least one byte")
        self.store = store
        self.max_bytes = max_bytes

    def bounded(self, max_bytes: int) -> "StoredArtifacts":
        """This source under ``max_bytes``, unless it was given a limit of its own: a copy of it (its own class,
        state and ``resolve``, a subclass's included) with the limit set; the caller's object is left as it was."""
        if self.max_bytes is not None:
            return self
        bounded = copy.copy(self)
        bounded.max_bytes = max_bytes
        return bounded

    def resolve(self, tenant: str, ref: ArtifactRef) -> tuple[str, bytes]:
        try:
            artifact, handle = self.store.get(tenant, ref.artifact_id)
        except FileNotFoundError:
            raise NotFound("Um anexo do protocolo não foi encontrado ou expirou.") from None
        with handle:
            content = handle.read((self.max_bytes or MAX_DOCUMENT_BYTES) + 1)
        if (artifact.sha256, artifact.size, artifact.pages) != (ref.sha256, ref.size_bytes, ref.pages):
            raise InputError("Um anexo não confere com o conteúdo revisado.")
        return artifact.name, content


@dataclass(frozen=True)
class Inspection:
    """What a read-only check of the draft found, per area. Only references and counts: no content."""

    listed: Status
    classification: Status
    subjects: Status
    parties: Status
    characteristics: Status
    documents: Status
    match: DocumentMatch | None
    origin: OriginEvidence | None = None

    @property
    def areas(self) -> dict[str, Status]:
        areas: dict[str, Status] = {
            "listed": self.listed,
            "classification": self.classification,
            "subjects": self.subjects,
            "parties": self.parties,
            "characteristics": self.characteristics,
            "documents": self.documents,
        }
        if self.match and self.match.filing_blocked and all(value == "verified" for value in areas.values()):
            areas["informativo"] = "needs_review"
        return areas

    @property
    def status(self) -> Status:
        found = set(self.areas.values())
        for status in ("inconclusive", "needs_review", "missing"):
            if status in found:
                return status  # type: ignore[return-value]
        return "verified"


@dataclass
class PhaseReads:
    """Checks from this run's own reads after the last write to each tab."""

    parties: Status | None = None
    characteristics: Status | None = None
    documents: DocumentMatch | None = None


@contextmanager
def translated() -> Iterator[None]:
    """The core's typed errors, with fixed messages, for whatever a draft step raised."""
    try:
        yield
    except JurisyncError:
        raise  # FilingNeedsHuman, PreparationCancelled and the context's own errors among them
    except DocumentsNeedReview as error:
        diagnostics.stopped(log, "PJe draft step stopped", error)
        raise FilingNeedsHuman("Os documentos do rascunho precisam de conferência no PJe.") from None
    except DraftMismatch as error:
        diagnostics.stopped(log, "PJe draft step stopped", error)
        raise FilingNeedsHuman("O PJe abriu um rascunho diferente do vinculado a este protocolo.") from None
    except (SessionExpired, Inconclusive) as error:
        diagnostics.stopped(log, "PJe draft step stopped", error)
        if isinstance(error, Inconclusive):
            diagnostics.keep_answer("inconclusive", log)  # only in the local diagnostic mode
        raise PortalUnavailable("O PJe não mostrou o rascunho por inteiro; retome a preparação.") from None
    except ReadOnlyViolation as error:
        diagnostics.stopped(log, "PJe draft step stopped", error)
        raise PortalError("A conferência do rascunho tentou alterar o PJe e foi interrompida.") from None
    except ValueError as error:
        diagnostics.stopped(log, "PJe draft step stopped", error)
        raise InputError("Os dados do protocolo não servem para o rascunho do PJe.") from None
    except Exception as error:  # noqa: BLE001 - adapter boundary: becomes a typed error with a fixed message
        diagnostics.stopped(log, "PJe draft step failed", error)
        if is_transient(error):
            raise PortalUnavailable("O PJe não respondeu a tempo; retome a preparação.") from None
        raise PortalError("O PJe respondeu de um jeito inesperado nesta etapa do rascunho.") from None


def _phase(context: PreparationContext, phase: str, t: PjeTransport) -> AbstractContextManager[None]:
    if isinstance(context, CheckpointContext):
        return context.timeline.measure(phase, lambda: t.requests)
    return nullcontext()


@contextmanager
def _login_phase(context: PreparationContext | None) -> Iterator[None]:
    if isinstance(context, CheckpointContext):
        with login_requests() as requests, context.timeline.measure("login", requests):
            yield
    else:
        yield


class PjeFilingAdapter:
    def __init__(
        self,
        portal: Portal | str,
        sessions: SessionOpener,
        artifacts: ArtifactSource | None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        fresh_sessions: SessionOpener | None = None,
        profile: PjeFilingProfile | None = None,
    ) -> None:
        """``fresh_sessions`` opens a session with no draft selected yet (a new login like the others): the only kind
        in which a draft is created, reopened by its locator, or its deletion confirmed. Without it, creating and
        deleting are refused before anything is sent, and a reopening is left to a person.

        ``profile`` is the portal's filing profile (``profiles``), by default its registered one: a portal without
        one is refused here (``NotSupported``), before any session is opened.

        PJe adds the lawyer who logged in to the active pole. One ADVOGADO row with that CPF and the OAB evidence
        required by the profile is expected only when the session records a login that proves the holder's CPF
        (``auth.record.logged_in_holder``: an e-CPF A1 or A3, or a password login whose username is a CPF). Otherwise
        (an e-CNPJ, another username, a session restored from the cache) it needs a person."""
        self.portal = portals.pje(portal) if isinstance(portal, str) else portal
        if not has_draft_flow(self.portal):
            raise ValueError("This portal has no JSF PJe draft flow")
        if profile is not None and profile.portal != self.portal.key:
            raise ValueError("The filing profile is another portal's")
        self.profile = profile or profile_for(self.portal.key)
        self._sessions = sessions
        self._fresh_sessions = fresh_sessions
        # Any ``ArtifactSource`` keeps its two-argument ``resolve``; the store's own reader takes the profile's limit.
        self._artifacts = (
            artifacts.bounded(self.profile.max_document_bytes) if isinstance(artifacts, StoredArtifacts) else artifacts
        )
        self._sleep = sleep
        self.capabilities = FilingCapabilities(
            filing_types=("peticao_inicial",),
            max_attachment_bytes=self.profile.max_document_bytes,
            kinds=("inicial",),
            modes=("draft_only",),
            supports_draft_delete=True,
        )

    # -- core protocols ------------------------------------------------------------------------------------------

    def plan(self, spec: StoredFilingInput) -> DraftPlan:
        if isinstance(spec, FilingRequestSnapshot):
            if spec.portal != self.profile.portal:
                raise InputError("O protocolo é de outro portal.")
            refs = iter(
                ref
                for doc, ref in zip(
                    sorted(thaw_json(spec.request).get("documentos", ()), key=lambda doc: not doc.get("principal")),
                    spec.ordered_refs,
                    strict=True,
                )
                if doc.get("arquivo")
            )
            plan = plan_from_request(
                thaw_json(spec.request),
                tenant=spec.tenant,
                resolve=lambda path: next(refs),
                catalog=catalog_of(spec.portal),
                profile=self.profile,
            )
            return replace(plan, seal=spec.draft_hash)
        if not isinstance(spec, LegacyFilingSnapshot):
            raise NotSupported("No PJe o Jurisync só prepara rascunhos de petição inicial.")
        plan = plan_from_legacy_snapshot(spec, profile=self.profile)
        if plan.portal != self.portal.key:
            raise InputError("O protocolo é de outro portal.")
        return plan

    def phases(self, spec: StoredFilingInput) -> tuple[str, ...]:
        return self.plan(spec).phases

    def prepare(self, spec: StoredFilingInput, context: PreparationContext) -> None:
        self.run(self.plan(spec), context)

    def delete_remote_draft(self, spec: StoredFilingInput, remote_draft_id: str) -> None:
        plan = self.plan(spec)
        incidental_class = self.profile.incidental_class(plan.classification.judicial_class)
        if incidental_class:
            self.delete(remote_draft_id, checkpoint=CheckpointDraft(remote_draft_id, incidental_class, None, True))
        else:
            self.delete(remote_draft_id, name=plan.author.name, cpf=plan.author.cpf)

    # -- the work ------------------------------------------------------------------------------------------------

    @contextmanager
    def transport(self, *, context: PreparationContext | None = None) -> Iterator[PjeTransport]:
        """A transport on a session of the portal. A login that does not go through keeps its reason as the code."""
        with ExitStack() as stack:
            with _login_phase(context):
                session = _opened(stack, self._sessions, self.portal)
            yield PjeTransport(self.portal, session, sleep=self._sleep)

    def _fresh_transport(
        self, stack: ExitStack, refused: str, *, context: PreparationContext | None = None
    ) -> PjeTransport:
        """A transport on a new login with no draft selected; ``refused`` when this adapter cannot open one.

        Only a session a login has just made qualifies (``is_new_login``): one restored from the cookie cache (it
        records no login) or one any transport already ran on (the run's own, borrowed from a pool, a search's, or an
        earlier fresh one) is refused before anything is sent, so before any reservation."""
        if self._fresh_sessions is None:
            raise FilingNeedsHuman(refused)
        with _login_phase(context):
            session = _opened(stack, self._fresh_sessions, self.portal)
        if not is_new_login(session):
            log.info("PJe draft: the session offered as new was not a new login; nothing was sent")
            raise FilingNeedsHuman(refused)
        return PjeTransport(self.portal, session, sleep=self._sleep, fresh=True)

    def manifest(self, plan: DraftPlan) -> DocumentManifest:
        artifacts = self._artifacts
        if artifacts is None:
            raise InputError("Este uso do adaptador não resolve anexos.")
        return DocumentManifest.build(
            plan.documents or (), lambda ref: artifacts.resolve(plan.tenant, ref), profile=self.profile
        )

    def run(
        self,
        plan: DraftPlan,
        context: PreparationContext,
        *,
        only: frozenset[str] | None = None,
        force: bool = False,
        parts: frozenset[str] | None = None,
        record: bool = True,
    ) -> None:
        """Run the plan's phases.

        A complete run (``only`` None) re-reads a draft it resumes, reopens every recorded phase the draft no longer
        satisfies and always ends with verification. ``only`` runs some phases (``force``: even when
        recorded); ``parts`` limits them further (``author``, ``attorneys``, ``bodies``, ``main``, ``supporting``)
        and ``record=False`` records nothing, for a single local stage.
        """
        if self.profile.portal == "tjmg-pje-1g":
            plan.check_tjmg()
        recorded = context.completed("create_draft")
        checkpoint = context.checkpoint if isinstance(context, CheckpointContext) else {}
        fingerprint = plan.fingerprint("create_draft")
        if (
            context.remote_draft_id is None
            and self.profile.incidental_class(plan.classification.judicial_class)
            and plan.classification.reference_process is None
        ):
            raise InputError("processo.processo_referencia: informe o CNJ do processo de origem do incidente.")
        if context.remote_draft_id is not None and (
            recorded not in (None, fingerprint)
            or checkpoint.get("classificationFingerprint") not in (None, fingerprint)
        ):
            raise InputError(
                "A classificação mudou depois de criado o rascunho; confira o rascunho no PJe ou prepare uma nova "
                "execução."
            )
        manifest = self.manifest(plan) if plan.documents else None  # bytes checked before any request
        with ExitStack() as stack, translated():
            # The branch is chosen before any session is opened: a creation runs whole on one new login (the only
            # session it opens), a resume on the run's own session.
            created = context.remote_draft_id is None
            selected = checkpoint.get("selectedClassification")
            if created:
                t = self._fresh_transport(
                    stack, "Criar o rascunho exige uma sessão nova do portal; nada foi criado.", context=context
                )
                t.reuse_draft_view = only is None and self.profile.reuse_draft_view
                draft, selected = self._create(plan, t, context)
            else:
                t = stack.enter_context(self.transport(context=context))
                draft, t = self._resume(plan, t, context, stack, selected)
                with _phase(context, "classification", t):
                    self._check_classification(
                        plan, t, draft, selected, locator=context.remote_draft_locator if draft.incidental else None
                    )
            if record and recorded is None:
                context.record_phase_done("create_draft", fingerprint)
            phases = [phase for phase in plan.phases[1:-1] if only is None or phase in only]
            pending = [p for p in phases if force or context.completed(p) != plan.fingerprint(p)]
            if only is None and not created and any(context.completed(p) for p in phases):
                with _phase(context, "verify_resume", t):
                    pending = self._reopened(plan, t, draft, manifest, phases, pending, selected)
            reads = PhaseReads()
            # Only this creation can prove which edits preceded these reads. The remaining writes use other tabs.
            reuse_reads = t.reuse_draft_view
            for phase in phases:
                if phase not in pending:
                    continue
                with _phase(context, phase, t):
                    context.heartbeat()
                    if phase == "subjects":
                        self._subjects(plan, t, draft, context)
                    elif phase == "parties":
                        reads.parties = self._parties(plan, t, draft, context, parts, check=reuse_reads)
                    elif phase == "characteristics":
                        reads.characteristics = self._characteristics(plan, t, draft, context, check=reuse_reads)
                    else:
                        match = self._documents(manifest, t, draft, context, parts)
                        if reuse_reads:
                            reads.documents = match
                    if record:
                        context.record_phase_done(phase, plan.fingerprint(phase))
            if only is None or "verify" in only:
                with _phase(context, "verify", t):
                    self._verify(plan, manifest, t, draft, context, selected=selected, reads=reads)
                    if record:
                        context.record_phase_done("verify", plan.fingerprint("verify"))

    def _reopened(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        draft: DraftRef,
        manifest: DocumentManifest | None,
        phases: list[str],
        pending: list[str],
        selected: dict[str, str] | None,
    ) -> list[str]:
        """The phases to run on a resumed draft: the pending ones, plus each recorded one the draft no longer shows.

        A conflict a run cannot settle (another subject, an extra party or PDF) stops before any write.
        """
        found = self.inspect(plan, t, draft, manifest, selected=selected)
        if "needs_review" in found.areas.values():
            raise FilingNeedsHuman("O rascunho no PJe diverge do protocolo revisado em algo que só uma pessoa resolve.")
        missing = {area for area, status in found.areas.items() if status == "missing"}
        return [phase for phase in phases if phase in pending or phase in missing]

    def _check_classification(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        draft: DraftRef,
        selected: dict[str, str] | None,
        *,
        locator: str | None = None,
    ) -> None:
        """A draft bound before this run must show the reviewed area, jurisdiction and class before any write."""
        if draft.incidental:
            evidence = self._origin_evidence(plan, t, draft, selected, locator=locator)
            if evidence == "not_shown":
                raise Inconclusive("PJe did not show the origin of the incidental draft")
            if evidence == "mismatch":
                raise FilingNeedsHuman("O processo de origem no editor incidental diverge do protocolo revisado.")
            return
        shown = self._shown_classification(t, draft)  # the "Dados iniciais" tab
        if shown is None:
            raise Inconclusive("PJe did not show the draft's classification")
        if not self._classification_matches(plan, t, shown, selected):
            raise FilingNeedsHuman("A classificação do rascunho no PJe não é a do protocolo revisado.")

    def _create(self, plan: DraftPlan, t: PjeTransport, context: PreparationContext) -> tuple[DraftRef, dict[str, str]]:
        """Create the draft on ``t``, a new login where no draft was selected (``_fresh_transport``).

        The conversation Incluir starts there shows only the draft it created, so its page is taken as that draft until
        the author's CPF search finds its row (``PjeTransport.born_of``). The draft is reserved right before Incluir
        and bound right after it, with Incluir's own link as the job's locator when that link has the shape of one
        (``locator_shape``), in one write. TRF5's Incluir link carries no ``ca`` token (live run 12/2026); it is kept
        all the same. The rest of the run goes on in this same conversation.

        Anything that stops the creation once the reservation is made and before the draft is bound (a lost answer to
        Incluir among them) is ``CreationAmbiguous`` at once: the draft may exist, so it is never repeated.
        """
        reserved = False

        def reserve() -> None:
            nonlocal reserved
            if isinstance(step, IncidentalStep) and isinstance(context, CheckpointContext):
                context.checkpoint["incidentalPriorIds"] = sorted(step.prior_ids)
            context.reserve_remote_creation()
            reserved = True

        context.emit_event("create_draft", "creating")
        incidental_class = self.profile.incidental_class(plan.classification.judicial_class)
        step = (
            IncidentalStep(t, self.profile, incidental_class)
            if incidental_class
            else ClassificationStep(t, profile=self.profile)
        )

        def bind(draft_id: str, url: str) -> None:
            locator = url if locator_shape(t, url, draft_id) else None
            if isinstance(context, CheckpointContext):
                context.bind_remote_draft(
                    draft_id, locator, classification=(plan.fingerprint("create_draft"), step.selected)
                )
            else:
                context.bind_remote_draft(draft_id, locator)

        with ExitStack() as timing:
            timing.enter_context(_phase(context, "classification", t))

            def classified() -> None:
                timing.close()
                timing.enter_context(_phase(context, "create_draft", t))

            try:
                draft = step.create(plan.classification, reserve=reserve, bind=bind, classified=classified)
            except IncidentalReferenceRequired:
                raise CreationAmbiguous(
                    "O TRF1 recusou o processo de referência da mesma instalação em Novo processo.",
                    next_step="Confira Não Protocolados e use Novo processo incidental no PJe para essa referência.",
                ) from None
            except Exception as error:
                if not reserved or context.remote_draft_id is not None or isinstance(error, CreationAmbiguous):
                    raise
                diagnostics.stopped(log, "PJe draft creation unanswered", error)
                raise CreationAmbiguous(
                    "O PJe não respondeu à criação do rascunho; ele pode ter sido criado."
                ) from None
            context.emit_event("create_draft", "item_done", item_ref="draft-01")
            t.open_draft(draft)
            # Keep the immediate reread on profiles with an observed reference control.
            # On conditional profiles the final verification suffices when no CNJ was supplied.
            observed_reference = (
                self.profile.reference_control and self.profile.portal not in CONDITIONAL_REFERENCE_PORTALS
            )
            if observed_reference or plan.classification.reference_process or draft.incidental:
                self._check_classification(plan, t, draft, step.selected)
        return draft, step.selected

    def _resume(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        context: PreparationContext,
        stack: ExitStack,
        selected: dict[str, str] | None = None,
    ) -> tuple[DraftRef, PjeTransport]:
        """(the bound draft, the transport the run goes on with) for a draft an earlier run created.

        It is reopened by its Não Protocolados row, found by a complete search by the author's CPF (the account's other
        drafts are never read). A draft with no author yet is not listed that way: it is reopened by the locator
        (``_reopen_by_locator``). Anything short of that stops the job for a person, and the draft is never created
        again.
        """
        remote = context.remote_draft_id
        assert remote is not None  # only a bound run resumes
        with _phase(context, "reopen_draft", t):
            t.bind(remote)
            pending = PendingStep(t, profile=self.profile)
            incidental_class = self.incidental_class(plan)
            if incidental_class:
                incidental_class = self.incidental_class(plan, context.remote_draft_locator)
            if incidental_class:
                draft = pending.incidental_draft(remote, incidental_class)
                if draft is None:
                    raise FilingNeedsHuman("O rascunho incidental vinculado não aparece em Não Protocolados.")
            else:
                draft = pending.draft(
                    remote,
                    cpf=plan.author.cpf or None,
                    name=plan.author.name,
                    allow_unassigned=context.completed("parties") is None,
                )
            if draft is not None:
                t.open_draft(draft)
                return draft, t
        return self._reopen_by_locator(plan, remote, context.remote_draft_locator, stack, selected, context=context)

    def _reopen_by_locator(
        self,
        plan: DraftPlan,
        remote: str,
        locator: str | None,
        stack: ExitStack,
        selected: dict[str, str] | None = None,
        *,
        context: PreparationContext,
    ) -> tuple[DraftRef, PjeTransport]:
        """Reopen, in a fresh session, a draft the author search cannot find, by the link Incluir gave.

        The page must prove it is this draft and show the reviewed classification. The classification alone proves
        little (many drafts share it), and so does a fresh session: it rules out a draft left on screen by an earlier
        action, not a portal that ignores the link. The proof is the portal's own ``ca`` token in the link, or a page
        that names exactly this ``idProcesso`` (``PjeTransport.open_draft``). TRF5 gives neither for Incluir's link
        (no ``ca``; its draft page names no ``idProcesso``), so there such a draft is left to a person. Anything short
        of the proof is for a person to check; a dropped connection or an expired session stays retryable."""
        refused = "O link guardado não reabriu o rascunho vinculado; confira-o no portal."
        if not locator:
            raise FilingNeedsHuman("O rascunho vinculado não tem autor nem link guardado; confira-o no portal.")
        t = self._fresh_transport(
            stack, "Reabrir o rascunho pelo link guardado exige uma sessão nova; confira-o no portal.", context=context
        )
        if not locator_shape(t, locator, remote):
            raise FilingNeedsHuman(refused)
        t.bind(remote)
        with _phase(context, "reopen_draft", t):
            try:
                draft = t.draft_ref(locator, remote, issued=carries_token(t, locator))
                t.open_draft(draft)
                shown = self._shown_classification(t, draft)
                if shown is None or not self._classification_matches(plan, t, shown, selected):
                    raise DraftMismatch("The page the locator opened does not show the draft's classification")
            except (DraftMismatch, Inconclusive):
                raise FilingNeedsHuman(refused) from None
            except RuntimeError as error:
                if isinstance(error, SessionExpired) or is_transient(error):
                    raise
                raise FilingNeedsHuman(refused) from None
        return draft, t

    def _subjects(self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, context: PreparationContext) -> None:
        total = len(plan.subjects)

        def on_item(position: int, added: bool) -> None:
            ref = f"subject-{position:02d}"
            context.emit_event(
                "subjects", "item_done" if added else "item_skipped", item_ref=ref, status="ok" if added else "skipped"
            )
            context.update_items("subjects", done=position, total=total)

        SubjectsStep(t).ensure(draft, plan.subjects, on_item)

    def _parties(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        draft: DraftRef,
        context: PreparationContext,
        parts: frozenset[str] | None = None,
        *,
        check: bool = False,
    ) -> Status | None:
        parties = PartiesStep(t)
        panel = parties.panel(draft)
        if draft.incidental and parts is None:
            with t.reading():
                current = self._parties_status(plan, t, draft, panel)
            if current == "needs_review":
                raise FilingNeedsHuman("As partes trazidas pelo PJe divergem das partes revisadas do incidente.")
            if current == "inconclusive":
                raise Inconclusive("PJe did not show all the parties of the incidental draft")
            if current == "verified":
                panel = parties.panel(draft)
        parts = parts or frozenset({"author", "attorneys", "bodies"})
        people = (plan.author, *plan.people) if "author" in parts else ()
        attorneys = plan.attorneys if "attorneys" in parts else ()
        bodies = plan.bodies if "bodies" in parts else ()
        total = len(people) + len(attorneys) + len(bodies)
        done = 0

        def report(added: bool, ref: str) -> None:
            nonlocal done
            done += 1
            context.emit_event(
                "parties", "party_added" if added else "item_skipped", item_ref=ref, status="ok" if added else "skipped"
            )
            context.update_items("parties", done=done, total=total)

        def changed(field_id: str) -> None:
            if isinstance(context, CheckpointContext):
                context.emit_event("parties", "field_set", item_ref=field_id)

        step = AuthorStep(t, parties, changed)
        pole_labels = {"ativo": "active", "passivo": "passive", "outros": "other"}
        for index, person in enumerate(people, 1):
            result = step.ensure(draft, person, panel)
            ref = f"party-{pole_labels[person.pole]}-{index:02d}"
            report(result["added"], ref)
            if result["added"] or result["addressChanged"]:
                context.emit_event("parties", "field_set", item_ref=ref)
                panel = parties.panel(draft)
            if person.fields or person.lists:
                PartyFields(t, lambda person=person: step.editor(draft, person), person).apply(
                    write=True,
                    on_change=changed,
                )
                panel = parties.panel(draft)
        for index, body in enumerate(bodies, 1):
            added, panel = parties.ensure_body(draft, body, panel)
            report(added, f"party-{pole_labels[body.shown_pole]}-{index:02d}")
        for index, attorney in enumerate(attorneys, 1):
            added, panel = parties.ensure_attorney(draft, attorney, panel)
            report(added, f"rep-{index:02d}")
        if check:
            with t.reading():
                return self._parties_status(plan, t, draft, panel)
        return None

    def _characteristics(
        self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, context: PreparationContext, *, check: bool
    ) -> Status | None:
        assert plan.characteristics is not None  # the phase only exists with them
        step = CharacteristicsStep(t)
        saved, html = step.ensure(draft, plan.characteristics)
        changed = any(saved.values())
        context.emit_event(
            "characteristics", "field_set" if changed else "item_skipped", status="ok" if changed else "skipped"
        )
        return self._characteristics_status(plan, step, draft, html) if check else None

    def _documents(
        self,
        manifest: DocumentManifest | None,
        t: PjeTransport,
        draft: DraftRef,
        context: PreparationContext,
        parts: frozenset[str] | None = None,
    ) -> DocumentMatch:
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
            roles = frozenset({"main", "supporting"}) & (parts or frozenset({"main", "supporting"}))
            match = DocumentsStep(t).ensure(draft, manifest, on_round=on_round, sleep=self._sleep, roles=roles)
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
            if parts is not None and item.role not in parts:
                continue
            if first.get(item.index) == "verified":
                context.emit_event("documents", "already_attached", item_ref=item.ref, status="skipped")
            else:
                context.emit_event("documents", "document_attached", item_ref=item.ref)
        return match

    # -- read-only verification ----------------------------------------------------------------------------------

    def _shown_classification(self, t: PjeTransport, draft: DraftRef) -> dict[str, str] | None:
        """What the draft's "Dados iniciais" tab shows in the profile's combos."""
        return remote_classification(
            t.open_tab(draft, "form"), self.profile.remote_combos, reference_control=self.profile.reference_control
        )

    def incidental_class(self, plan: DraftPlan, locator: str | None = None) -> str | None:
        if locator and not DraftRef("", locator).incidental:
            return None  # a draft from before the incidental flow can still use the regular editor
        return self.profile.incidental_class(plan.classification.judicial_class)

    def _origin_evidence(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        draft: DraftRef,
        selected: dict[str, str] | None,
        *,
        locator: str | None = None,
    ) -> OriginEvidence:
        expected = digits(plan.classification.reference_process or "")
        html = t.open_draft(draft)
        found = editor_origin(html)
        found.update(editor_origin(t.open_tab(draft, "form")))
        for tab in sorted(origin_tabs(html) - {"form"}):
            found.update(editor_origin(t.open_tab(draft, tab)))
        if not found:
            found.update(editor_origin(t.open_tab(draft, "informativo")))
        if found:
            return "editor" if found == {expected} else "mismatch"
        confirmed = (
            selected is not None
            and selected.get("flow") == "incidental"
            and digits(selected.get("reference_process", "")) == expected
        )
        # Hosted jobs bind the locator to their immutable request in the same transaction as the ID.
        if expected and (
            confirmed or locator and DraftRef(draft.id, locator).incidental and locator_shape(t, locator, draft.id)
        ):
            return "confirmed_at_creation"
        return "not_shown"

    def _classification_labels(self, plan: DraftPlan) -> dict[str, str]:
        """The reviewed choice of each of the profile's combos, keyed as ``remote_classification`` keys them."""
        labels = {attribute: getattr(plan.classification, attribute) for attribute, _ in self.profile.remote_combos}
        if plan.classification.reference_process is not None:
            labels["reference_process"] = plan.classification.reference_process
        return labels

    def _classification_matches(
        self, plan: DraftPlan, t: PjeTransport, shown: dict[str, str], selected: dict[str, str] | None
    ) -> bool:
        if selected is not None:
            return shown == selected
        expected = self._classification_labels(plan)
        if shown == expected:
            return True
        if shown.keys() != expected.keys() or any(
            not label_matches([shown[key]], label) for key, label in expected.items()
        ):
            return False
        step = ClassificationStep(t, profile=self.profile)
        try:
            step.options(plan.classification)
        except InputError:
            return False
        return shown == step.selected

    def inspect(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        draft: DraftRef,
        manifest: DocumentManifest | None,
        *,
        selected: dict[str, str] | None = None,
    ) -> Inspection:
        """Read the whole draft without changing it (the transport refuses any write meanwhile)."""
        with t.reading():
            return self._inspect(plan, t, draft, manifest, selected, PhaseReads())

    def _inspect(
        self,
        plan: DraftPlan,
        t: PjeTransport,
        draft: DraftRef,
        manifest: DocumentManifest | None,
        selected: dict[str, str] | None,
        reads: PhaseReads,
        *,
        locator: str | None = None,
    ) -> Inspection:
        """Every area compared whole: what the spec asks for, nothing else, from grids read entirely."""
        origin = None
        if draft.incidental:
            origin = self._origin_evidence(plan, t, draft, selected, locator=locator)
            classification: Status = (
                "needs_review" if origin == "mismatch" else "inconclusive" if origin == "not_shown" else "verified"
            )
        else:
            shown = self._shown_classification(t, draft)
            classification = (
                "inconclusive"
                if shown is None
                else "verified"
                if self._classification_matches(plan, t, shown, selected)
                else "needs_review"
            )
        codes, complete, primary = SubjectsStep(t).inspect(draft)
        wanted = {subject.code for subject in plan.subjects}
        subjects: Status = (
            "inconclusive"
            if not complete or (codes and primary is None)
            else "needs_review"
            if set(codes) - wanted or len(codes) != len(set(codes)) or (codes and primary != plan.subjects[0].code)
            else "verified"
            if wanted <= set(codes)
            else "missing"
        )
        parties = reads.parties or self._parties_status(plan, t, draft)
        characteristics = reads.characteristics or self._characteristics_status(plan, CharacteristicsStep(t), draft)
        documents: Status = "verified"
        match = None
        if manifest is not None:
            match = reads.documents if reads.documents is not None else DocumentsStep(t).match(draft, manifest)
            documents = (
                "inconclusive"
                if not match.complete
                else "needs_review"
                if match.needs_review
                else "verified"
                if match.verified
                else "missing"
            )
        # The search leaves the draft editor and replaces its ViewState.
        try:
            pending = PendingStep(t, profile=self.profile)
            if draft.incidental:
                judicial_class = self.profile.incidental_class(plan.classification.judicial_class)
                if judicial_class is None:
                    raise DraftMismatch("Unexpected incidental class")
                found_row = pending.incidental_draft(draft.id, judicial_class)
            else:
                found_row = pending.find(draft.id, cpf=plan.author.cpf or None, name=plan.author.name)
            listed: Status = "verified" if found_row else "missing"
        except Inconclusive:
            listed = "inconclusive"
        except DraftMismatch:
            listed = "needs_review"
        return Inspection(listed, classification, subjects, parties, characteristics, documents, match, origin)

    @staticmethod
    def _characteristics_status(
        plan: DraftPlan, step: CharacteristicsStep, draft: DraftRef, html: str | None = None
    ) -> Status:
        if plan.characteristics is None:
            return "verified"
        html = step.panel(draft) if html is None else html
        saved = step.read(draft, html, flags=plan.characteristics.flags)
        if saved.priorities is None:
            return "inconclusive"
        wanted = step.resolve(html, plan.characteristics, saved.priorities)
        if saved.matches(wanted):
            return "verified"
        return "needs_review" if set(saved.priorities) - set(wanted.priorities) else "missing"

    def _parties_status(self, plan: DraftPlan, t: PjeTransport, draft: DraftRef, panel: str | None = None) -> Status:
        """Each pole holds exactly the reviewed parties, each one row matched by its own fields."""
        step = PartiesStep(t)
        panel = step.panel(draft) if panel is None else panel
        active, passive, others = (step.grid(panel, panel_id) for panel_id in (ACTIVE, PASSIVE, OTHERS))
        if not (active.complete and passive.complete and others.complete):
            return "inconclusive"
        people = (plan.author, *plan.people)
        expected_by_pole: dict[str, list[Callable[[PartyRow], bool]]] = {pole: [] for pole in POLES}
        for person in people:
            expected_by_pole[person.pole].append(lambda row, person=person: AuthorStep.matches(row, person))
        for attorney in plan.attorneys:
            expected_by_pole[attorney.pole].append(lambda row, attorney=attorney: representative_matches(row, attorney))
        for body in plan.bodies:
            role = body.shown_role
            if (
                body.shown_pole == "outros"
                and any(row.is_body(body.cnpj, None) for row in others.rows)
                and not any(row.is_body(body.cnpj, role) for row in others.rows)
            ):
                try:
                    [role] = step.resolve_other_roles(panel, [role])
                except InputError:
                    return "needs_review"
            expected_by_pole[body.shown_pole].append(lambda row, cnpj=body.cnpj, role=role: row.is_body(cnpj, role))
        found: list[Status] = []
        for pole, grid in zip(POLES, (active, passive, others), strict=True):
            expected = expected_by_pole[pole]
            claimed = [sum(test(row) for row in grid.rows) for test in expected]
            extra = [row for row in grid.rows if not any(test(row) for test in expected)]
            if grid is active:
                # The lawyer PJe added by itself: one row at most, and only when the login proved the holder's CPF.
                holder = [
                    row
                    for row in extra
                    if is_certificate_holder(
                        row,
                        logged_in_holder(t.session),
                        omits_oab=self.profile.automatic_attorney_omits_oab or draft.incidental,
                    )
                ]
                extra = [row for row in extra if row not in holder] + holder[1:]
            found.append(
                "needs_review"
                if extra or any(count > 1 for count in claimed)
                else "missing"
                if 0 in claimed
                else "verified"
            )
        if "needs_review" in found:
            return "needs_review"
        if "missing" in found:
            return "missing"
        for attorney in plan.attorneys:
            if attorney.targets:
                try:
                    linked = step.representative_linked(step.panel(draft), attorney)
                except Inconclusive:
                    return "inconclusive"
                if not linked:
                    return "needs_review"
        author_step = AuthorStep(t, step)
        for index, person in enumerate(people):
            if not author_step.entry_selected(draft, person):
                return "inconclusive"
            if person.address is not None and not author_step.address_selected(
                draft, person, panel if index == 0 and not any(rep.targets for rep in plan.attorneys) else None
            ):
                return "missing"
            if (person.fields or person.lists) and not PartyFields(
                t, lambda person=person: author_step.editor(draft, person), person
            ).apply(write=False, on_change=lambda _: None):
                return "missing"
        return "verified"

    def _verify(
        self,
        plan: DraftPlan,
        manifest: DocumentManifest | None,
        t: PjeTransport,
        draft: DraftRef,
        context: PreparationContext,
        *,
        selected: dict[str, str] | None = None,
        reads: PhaseReads,
    ) -> None:
        with t.reading():
            found = self._inspect(
                plan,
                t,
                draft,
                manifest,
                selected,
                reads,
                locator=context.remote_draft_locator if draft.incidental else None,
            )
        for area, status in found.areas.items():
            if status != "verified":
                log.info("PJe draft check: %s is %s", area, status)
        if "informativo" in found.areas:
            raise FilingNeedsHuman("O PJe desabilitou Protocolar. Confira as pendências na aba Protocolar inicial.")
        if found.status == "inconclusive":
            raise Inconclusive("PJe did not show the whole draft")
        if found.status != "verified":
            context.emit_event("verify", "mismatch", status="failed", error_code="filing_needs_human")
            raise FilingNeedsHuman("O rascunho no PJe não confere com o protocolo revisado.")
        if manifest is not None and (found.match is None or len(found.match.proven) < len(manifest.items)):
            # Name, type, description, count and order were proven; the bytes and pages PJe holds were not (unless
            # its numeroDocumento matched every document's SHA-1, a meaning not confirmed on the live portal).
            context.emit_event("verify", "hash_unverifiable", status="warning")
        context.emit_event("verify", "verified")

    # -- deletion ------------------------------------------------------------------------------------------------

    def delete(
        self, draft_id: str, *, name: str = "", cpf: str = "", checkpoint: CheckpointDraft | None = None
    ) -> None:
        """Delete the draft from Não Protocolados under the column guards; see ``PendingStep.delete``.

        ``FilingRejected`` means nothing was posted (a typed refusal before the Remover keeps its own code and next
        step); any other error means the outcome is uncertain.
        """
        step: PendingStep | None = None

        def gone(link: str) -> bool:
            with ExitStack() as stack:
                fresh = self._fresh_transport(stack, "Confirmar a exclusão exige uma sessão nova do portal.")
                if checkpoint is not None:
                    result = PendingStep(fresh, profile=self.profile).search_checkpoint(checkpoint)
                    return result.complete and not result.with_id(draft_id)
                status = fresh.deletion_link_status(
                    link, shell_keeps_subjects=self.profile.deletion_shell_keeps_subjects
                )
                if status == "error_page":
                    return True
                if status != "inconclusive" or not self.profile.allow_delete_confirmation_by_second_search:
                    return False
                result = PendingStep(fresh, profile=self.profile).search(cpf=cpf)
                return result.complete and not result.with_id(draft_id)

        try:
            with self.transport() as t:
                step = PendingStep(t, profile=self.profile)
                step.delete(
                    draft_id,
                    name=name,
                    cpf=cpf,
                    checkpoint=checkpoint,
                    gone=gone if self._fresh_sessions is not None else None,
                )
        except FilingRejected:
            raise
        except JurisyncError as error:
            diagnostics.stopped(log, "PJe draft deletion stopped", error)
            if step is None or not step.posted:
                # Refused before the Remover (no login for the portal, a busy login slot...): still a refusal, with
                # the cause's own code, text and next step.
                raise FilingRejected(
                    str(error),
                    code=error.code,
                    next_step=error.next_step,
                    retryable=error.retryable,
                    actor=error.actor,
                ) from None
            raise PortalError("O PJe não confirmou a exclusão do rascunho; confira em Não Protocolados.") from None
        except Exception as error:  # noqa: BLE001 - classified by whether the Remover was posted
            diagnostics.stopped(log, "PJe draft deletion stopped", error)
            if step is None or not step.posted:
                raise FilingRejected("A exclusão não foi enviada ao PJe; nada foi excluído.") from None
            raise PortalError("O PJe não confirmou a exclusão do rascunho; confira em Não Protocolados.") from None


def _opened(stack: ExitStack, opener: SessionOpener, portal: Portal) -> Any:
    """The session ``opener`` gives, entered on ``stack``. A login the pool or the portal did not let through leaves
    as the core's typed error with its own code and next step (credentials suspended after wrong answers, a busy login slot, a portal
    the office has no login for); nothing of the draft was sent."""
    try:
        return stack.enter_context(opener(portal))
    except JurisyncError:
        raise  # an A3 not enabled here, the cloud A3's code to ask for...
    except LoginFailed as error:
        reason = error.reason if error.reason in LOGIN else "unexpected"
        actor, retryable = LOGIN[reason]
        log.info("PJe login for the draft failed (%s)", reason)
        raise PortalError(
            "O login no portal não foi concluído.",
            code=reason,
            next_step=login_step(
                reason, retryable, error.suspended, error.refusals, shared_account=error.shared_account
            ),  # with the suspension after the budget of wrong answers, if any
            retryable=retryable,
            actor=actor,
        ) from None
    except SessionBusy:
        log.info("PJe login for the draft waited too long for a login slot")
        raise PortalUnavailable(
            "Os logins do servidor estão ocupados; nada foi enviado.", code="busy", next_step=BUSY_STEP
        ) from None
    except CertificateUnreadable:
        log.info("PJe login for the draft: the A1 certificate could not be opened with its PIN")
        raise NotConfigured(
            "O certificado A1 configurado não abriu com o PIN; nada foi enviado ao portal.",
            code="certificate_unreadable",
            next_step=CERTIFICATE_STEP,
        ) from None
    except PortalNotAllowed:
        log.info("PJe login for the draft refused: no login configured for the portal")
        raise NotConfigured("O escritório não tem login configurado neste portal; nada foi enviado.") from None
    except ValueError as error:
        # The login could not read what is configured for it (an authenticator secret, a file): not a refusal by
        # the portal, and not a missing login either. Its text may name a file: only the class is logged.
        diagnostics.stopped(log, "PJe login for the draft could not read its configuration", error)
        raise PortalError(
            "O login no portal não foi concluído; nenhum rascunho foi criado.",
            code="unexpected",
            next_step=LOGIN_UNREADABLE_STEP,
            actor="operator",
        ) from None


def is_certificate_holder(row: PartyRow, holder: str | None, *, omits_oab: bool = False) -> bool:
    """The active-pole lawyer the PJe itself adds: the login holder's CPF, with OAB where the portal renders it.
    Without a proven holder (``auth.record.logged_in_holder``) no row is."""
    return holder is not None and row.role in ATTORNEY_ROLES and row.tax_id == holder and (bool(row.oab) or omits_oab)


def locator_shape(t: PjeTransport, url: str, draft_id: str) -> bool:
    """Whether ``url`` has the shape of a link to this draft: this portal's ``update.seam`` with one ``idProcesso``
    equal to the draft's ID, an ``id`` (if any) equal to it, and at most one ``ca`` token, not empty. Keeping such a
    link proves nothing by itself; see ``carries_token`` and ``PjeFilingAdapter._reopen_by_locator``."""
    try:
        t.draft_ref(url, draft_id)
    except DraftMismatch:
        return False
    query = parse_qs(urlsplit(urljoin(t.update_url, url)).query)
    tokens = query.get("ca", [])
    return query.get("id", [draft_id]) == [draft_id] and len(tokens) <= 1 and all(token.strip() for token in tokens)


def carries_token(t: PjeTransport, url: str) -> bool:
    """Whether the link carries the portal's ``ca`` token: one only the portal issues for that draft (Não
    Protocolados rows have it; TRF5's Incluir link does not)."""
    tokens = parse_qs(urlsplit(urljoin(t.update_url, url)).query).get("ca", [])
    return len(tokens) == 1 and bool(tokens[0].strip())
