"""Strict models of the portal-neutral filing core: drafts, capabilities, receipts, progress and adapter protocols.

Nothing in the progress models may carry personal data: phases, codes and item references are short slugs checked by
pattern (``doc-01``, ``party-active-01``), so a party name, a CPF or a file name cannot reach an event or a snapshot.
"""

import hashlib
import json
from typing import Annotated, Any, ClassVar, Literal, Protocol, get_args, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, StringConstraints, model_validator

from jurisync.core.errors import PortalError

NonEmptyText = Annotated[str, StringConstraints(pattern=r"\S")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
OpaqueId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
PositiveCount = Annotated[int, Field(gt=0)]
NonNegative = Annotated[int, Field(ge=0)]
# Phase names, event codes and error codes: stable snake_case, never free text.
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
# Opaque item references: lowercase words and a sequence number (doc-01, party-active-01). Never a name or a number
# taken from the content.
ItemRef = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_]*(?:-[a-z][a-z_]*)*-[0-9]{1,4}$")]
# The portal's own identifier of a draft (digits, a UUID): no spaces, no path, no query string.
RemoteDraftId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
# What a phase recorded as done, so a resume can tell whether it still applies (a hash, a count, a version).
Fingerprint = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]

CONFIRMATION_TTL_SECONDS = 300

FilingKind = Literal["intermediaria", "inicial"]
FilingMode = Literal["draft_only", "submit"]
FilingState = Literal[
    "queued",
    "creating_remote",
    "preparing",
    "ready",
    "confirmed",
    "sending",
    "submitted",
    "creation_ambiguous",
    "preparing_failed",
    "needs_human",
    "ambiguous",
    "failed",
    "deleted",
]
FILING_STATES: tuple[str, ...] = get_args(FilingState)
Owner = Literal["agent", "user", "support"]
EventStatus = Literal["ok", "skipped", "failed", "warning"]


def filing_author_message(tenant: str, subject: str) -> str:
    return f"filing-user:{tenant}:{subject}"


def canonical_json(value: Any) -> str:
    """Sorted keys, no spaces, no NaN: the same content always gives the same bytes."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


class _FilingModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class FilingAttachment(_FilingModel):
    artifact_id: NonEmptyText
    sha256: Sha256
    pages: PositiveCount


class FilingDraft(_FilingModel):
    """A snapshot to review. The workflow supplies the canonical process number for the portal."""

    kind: ClassVar[FilingKind] = "intermediaria"

    tenant: NonEmptyText
    user: NonEmptyText
    portal: NonEmptyText
    court: NonEmptyText
    process_number: NonEmptyText
    filing_type: NonEmptyText
    attachments: Annotated[tuple[FilingAttachment, ...], Field(min_length=1)]

    @property
    def draft_hash(self) -> str:
        """Hash the ordered content with unambiguous field boundaries."""
        content = [self.process_number, self.court, self.filing_type, [item.sha256 for item in self.attachments]]
        return hashlib.sha256(
            json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


class ArtifactRef(_FilingModel):
    """A stored upload (``core.artifacts``), pinned by its bytes."""

    artifact_id: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveCount
    pages: PositiveCount


class FilingDocument(_FilingModel):
    role: Literal["main", "supporting"]
    doc_type: NonEmptyText
    description: NonEmptyText
    artifact: ArtifactRef
    volume: NonEmptyText | None = None


class FilingAddress(_FilingModel):
    cep: NonEmptyText
    numero: NonEmptyText
    complemento: NonEmptyText | None = None


class FilingRepresentative(_FilingModel):
    name: NonEmptyText
    cpf: NonEmptyText
    oab_number: NonEmptyText
    oab_state: NonEmptyText


class FilingParty(_FilingModel):
    pole: Literal["active", "passive", "other"]
    role: NonEmptyText
    person_type: Literal["PF", "PJ", "public_body"]
    name: NonEmptyText
    tax_id: NonEmptyText
    address: FilingAddress | None = None
    representatives: tuple[FilingRepresentative, ...] = ()


class FilingAttributes(_FilingModel):
    claim_value_cents: NonNegative | None = None
    legal_aid: bool = False
    injunction: bool = False
    priorities: tuple[NonEmptyText, ...] = ()
    secrecy_level: NonNegative = 0


class InitialFilingDraft(_FilingModel):
    """A new case (petição inicial). ``routing`` is the system's own block (class, subject, jurisdiction), validated by
    its adapter; the core only requires canonical JSON."""

    kind: ClassVar[FilingKind] = "inicial"

    tenant: NonEmptyText
    user: NonEmptyText
    portal: NonEmptyText
    court: NonEmptyText
    parties: Annotated[tuple[FilingParty, ...], Field(min_length=1)]
    attributes: FilingAttributes = FilingAttributes()
    documents: Annotated[tuple[FilingDocument, ...], Field(min_length=1)]
    routing: dict[str, JsonValue]

    @model_validator(mode="after")
    def _check_documents_and_routing(self) -> "InitialFilingDraft":
        if sum(item.role == "main" for item in self.documents) != 1:
            raise ValueError("exactly one main document is required")
        artifacts = [item.artifact.artifact_id for item in self.documents]
        if len(set(artifacts)) != len(artifacts):
            raise ValueError("each document needs its own artifact")
        try:
            canonical_json(self.routing)
        except ValueError:
            raise ValueError("routing must be canonical JSON") from None
        return self

    @property
    def draft_hash(self) -> str:
        """Seal every content field in order; the artifact ID is excluded because the bytes are already pinned."""
        content = [
            "inicial-v1",
            self.court,
            self.portal,
            self.routing,
            [party.model_dump(mode="json") for party in self.parties],
            self.attributes.model_dump(mode="json"),
            [
                [
                    item.role,
                    item.doc_type,
                    item.description,
                    item.volume,
                    item.artifact.sha256,
                    item.artifact.size_bytes,
                    item.artifact.pages,
                ]
                for item in self.documents
            ],
        ]
        return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


FilingSpec = FilingDraft | InitialFilingDraft


class FilingCapabilities(_FilingModel):
    """Limits per attachment and signing methods accepted when a signature is mandatory.

    ``modes`` says whether the core may submit (``submit``) or only leaves a ready draft in the portal for the lawyer
    to file there (``draft_only``).
    """

    filing_types: Annotated[tuple[NonEmptyText, ...], Field(min_length=1)]
    max_attachment_bytes: PositiveCount | None = None
    max_attachment_pages: PositiveCount | None = None
    required_signatures: tuple[Literal["A1", "A3"], ...] = ()
    kinds: tuple[FilingKind, ...] = ("intermediaria",)
    modes: tuple[FilingMode, ...] = ("submit",)
    supports_draft_delete: bool = False


class FilingConfirmation(_FilingModel):
    draft_id: OpaqueId
    draft_hash: Sha256
    confirmation_token: SecretStr
    expires_at: PositiveCount  # Unix time in seconds.


class FilingReceipt(_FilingModel):
    model_config = ConfigDict(revalidate_instances="always")

    draft_id: OpaqueId
    receipt_ref: OpaqueId
    protocol_number: NonEmptyText


class FilingRejected(PortalError):
    """The portal definitively did not accept the filing."""


class FilingAmbiguous(PortalError):
    """The portal may have accepted the filing."""

    next_step = "consulte o recibo ou confira o protocolo no portal antes de qualquer nova tentativa."


class FilingNeedsHuman(PortalError):
    """The remote draft conflicts with the snapshot in a way only a person can settle (a different type already chosen,
    a document already attached twice). Nothing is retried automatically."""

    code = "filing_needs_human"
    actor = "user"
    next_step = "não repita; peça ao advogado para corrigir o rascunho no portal e depois retome a preparação."


class FilingAdapter(Protocol):
    """Bind each draft_id to this exact snapshot. Preparation and attachment must tolerate retries and races.

    Resolve artifacts in the draft's tenant and verify their bytes, size, page counts, order and signing requirements.
    Only submit may finalize a filing. It must ensure the snapshot still matches and send it once, without retrying.
    """

    @property
    def capabilities(self) -> FilingCapabilities: ...

    def prepare_draft(self, draft_id: str, draft: FilingDraft) -> None: ...

    def attach_documents(self, draft_id: str, draft: FilingDraft) -> None: ...

    def verify_draft(self, draft_id: str, draft: FilingDraft) -> bool:
        """Read-only check that the exact bound snapshot is ready to submit."""
        ...

    def submit(self, draft_id: str, draft: FilingDraft) -> FilingReceipt:
        """Raise FilingRejected only if there is definitive evidence the filing was not accepted."""
        ...

    def check_receipt(self, draft_id: str, draft: FilingDraft) -> FilingReceipt | Literal["not_submitted"] | None:
        """Look up this exact draft. Use not_submitted only with definitive portal evidence; None means inconclusive."""
        ...


class FilingPermission(Protocol):
    def __call__(self, *, tenant: str, user: str, portal: str) -> bool: ...


# Progress the agent polls. Every field is a slug, a count, a time or an opaque reference.


class FilingEvent(_FilingModel):
    seq: PositiveCount
    at: NonEmptyText  # ISO 8601, UTC
    phase: Slug
    code: Slug
    item_ref: ItemRef | None = None
    status: EventStatus = "ok"
    duration_ms: NonNegative | None = None
    error_code: Slug | None = None


class FilingItemCount(_FilingModel):
    done: NonNegative
    total: NonNegative
    failed: NonNegative = 0
    needs_review: NonNegative = 0


class FilingProgress(_FilingModel):
    current_phase: Slug | None = None
    completed_phases: tuple[Slug, ...] = ()
    remaining_phases: tuple[Slug, ...] = ()
    items: dict[Slug, FilingItemCount] = {}
    elapsed_seconds: Annotated[float, Field(ge=0)] = 0.0
    heartbeat_at: NonEmptyText | None = None


class FilingIssue(_FilingModel):
    code: Slug
    retryable: bool
    owner: Owner
    next_step: NonEmptyText
    ref: NonEmptyText | None = None


class NextAction(_FilingModel):
    action: Literal[
        "wait",
        "resume",
        "review_and_approve",
        "manual_protocol_in_portal",
        "reconcile_portal",
        "manual_portal_fix",
        "fix_input",
        "done",
    ]
    poll_after_seconds: PositiveCount | None = None
    owner: Owner
    reason: NonEmptyText


class FilingStatusSnapshot(_FilingModel):
    job_id: OpaqueId
    portal: NonEmptyText
    kind: FilingKind
    state: FilingState
    draft_hash: Sha256 | None
    remote_draft_id: RemoteDraftId | None
    receipt_ref: OpaqueId | None
    progress: FilingProgress
    events: tuple[FilingEvent, ...]
    next_since_seq: NonNegative
    issue: FilingIssue | None
    next_action: NextAction


class PreparationCancelled(PortalError):
    """The runner is shutting down or lost the job's lease: the adapter stops at its next callback."""

    code = "filing_interrupted"
    retryable = True
    next_step = "retome a preparação; as fases concluídas não são refeitas."


class PreparationContext(Protocol):
    """What an adapter sees of its job while preparing. Every call is durable before it returns.

    Call ``reserve_remote_creation`` right before the portal call that creates the draft and ``bind_remote_draft`` as
    soon as the portal returns its ID: a crash in between leaves the job ``creation_ambiguous`` for a person to
    reconcile, never a second draft. ``bind_remote_draft`` and ``record_phase_done`` always record what already happened
    in the portal; the other callbacks raise ``PreparationCancelled`` when the runner stops.
    """

    @property
    def job_id(self) -> str: ...

    @property
    def remote_draft_id(self) -> str | None: ...

    def completed(self, phase: str) -> str | None:
        """The fingerprint a previous run recorded for ``phase``, or None if it still has to run."""
        ...

    def reserve_remote_creation(self) -> None: ...

    def bind_remote_draft(self, remote_draft_id: str) -> None: ...

    def record_phase_done(self, phase: str, fingerprint: str) -> None: ...

    def emit_event(
        self,
        phase: str,
        code: str,
        *,
        item_ref: str | None = None,
        status: EventStatus = "ok",
        duration_ms: int | None = None,
        error_code: str | None = None,
    ) -> None: ...

    def update_items(self, kind: str, *, done: int, total: int, failed: int = 0, needs_review: int = 0) -> None: ...

    def heartbeat(self) -> None: ...


class AsyncPreparationAdapter(Protocol):
    """Prepares a remote draft in the background, resumable phase by phase.

    ``prepare`` must skip every phase ``context.completed`` reports and reuse ``context.remote_draft_id`` when set. It
    raises ``FilingNeedsHuman`` for a conflict in the portal and any ``JurisyncError`` for a failure worth a retry. It
    never submits: the filing itself stays behind the reviewed approval.
    """

    @property
    def capabilities(self) -> FilingCapabilities: ...

    def phases(self, spec: FilingSpec) -> tuple[str, ...]:
        """The phases ``prepare`` runs, in order, for the progress the agent sees."""
        ...

    def prepare(self, spec: FilingSpec, context: PreparationContext) -> None: ...


@runtime_checkable
class RemoteDraftDeleter(Protocol):
    """An adapter with ``supports_draft_delete`` also removes the remote draft it prepared."""

    def delete_remote_draft(self, spec: FilingSpec, remote_draft_id: str) -> None: ...
