"""Strict models of the portal-neutral filing core: drafts, capabilities, receipts, progress and adapter protocols.

Nothing in the progress models may carry personal data. Event codes and issue codes come from fixed vocabularies
(``EVENT_CODES``, ``ISSUE_NEXT_STEPS``), item references from a fixed set of prefixes (``doc-01``, ``party-active-01``)
and an issue's next step from the table of its code: a party name, a CPF, a URL or a file name cannot reach an event,
an issue or a status snapshot.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Literal, Protocol, get_args, runtime_checkable

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    PlainSerializer,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from jurisync.core import cnj
from jurisync.core.errors import PortalError
from jurisync.core.session_pool import REASONS

NonEmptyText = Annotated[str, StringConstraints(pattern=r"\S")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
OpaqueId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
PositiveCount = Annotated[int, Field(gt=0)]
NonNegative = Annotated[int, Field(ge=0)]
# Phase names, declared in code by the adapter (``phases``): stable snake_case, never free text.
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
# Opaque item references: a fixed prefix, an optional fixed qualifier and a sequence number. Never a name or a number
# taken from the content.
ITEM_REF_PATTERN = r"^(?:doc|party|rep|subject|draft|phase)(?:-(?:active|passive|other|main|supporting))?-[0-9]{2,4}$"
ItemRef = Annotated[str, StringConstraints(pattern=ITEM_REF_PATTERN)]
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
    "deleting",
    "deleted",
]
FILING_STATES: tuple[str, ...] = get_args(FilingState)
Owner = Literal["agent", "user", "support"]
# What the progress counts: a fixed list, so no name taken from the content becomes a key of the status.
ItemKind = Literal["documents", "parties", "subjects", "representatives", "attachments"]
ITEM_KINDS: frozenset[str] = frozenset(get_args(ItemKind))
EventStatus = Literal["ok", "skipped", "failed", "warning"]

# Every code an event may carry: the core's lifecycle and the steps adapters report. A new step is added here, in code.
EVENT_CODES = frozenset(
    {
        # lifecycle, written by the store
        "queued", "started", "resumed", "creating_remote", "remote_bound", "phase_done", "ready", "preparing_failed",
        "creation_ambiguous", "needs_human", "human_fixed", "creation_discarded", "creation_bound", "lease_expired",
        "deleting", "deleted", "delete_refused", "delete_uncertain",
        # adapter steps
        "creating", "item_started", "item_done", "item_skipped", "item_failed", "field_set", "party_added",
        "document_attached", "already_attached", "document_signed", "verified", "mismatch", "retrying",
        # the portal lists what is attached but not its bytes: matched by name, type and order, not by hash
        "hash_unverifiable", "process_in_portfolio",
    }
)  # fmt: skip

_LOGIN_STEP = "refaça o login do portal conforme a orientação do erro de login e retome a preparação."
# The next step of each issue code. An issue never copies an exception's message or next step: either may quote the
# portal or carry a custom text.
ISSUE_NEXT_STEPS: Mapping[str, str] = MappingProxyType(
    {
        **dict.fromkeys(REASONS, _LOGIN_STEP),
        "request_failed": "não repita a mesma chamada sem mudar algo; consulte o status do protocolo.",
        "invalid_input": "corrija os dados do protocolo e crie um novo rascunho.",
        "not_found": "confira os anexos e os dados do protocolo; algum item não foi encontrado.",
        "portal_error": "não repita a mesma chamada; relate o erro ao usuário e consulte o status do protocolo.",
        "not_supported": "não repita; este portal ou operação ainda não é atendido. Avise o usuário.",
        "portal_unavailable": "retome a preparação em alguns minutos; as fases concluídas não são refeitas.",
        "not_configured": "não repita; a configuração do escritório precisa ser completada pelo responsável.",
        "not_enabled": "não repita; peça ao usuário para acionar o suporte do Jurisync.",
        "writes_disabled": "não repita; a escrita não está liberada para este escritório.",
        "busy": "aguarde a operação em curso neste rascunho terminar e consulte o status antes de repetir.",
        "unexpected": "não repita; acione o suporte do Jurisync com a referência.",
        "filing_needs_human": "peça ao advogado para corrigir o rascunho no portal e depois retome a preparação.",
        "filing_process_outside_portfolio": "peça ao advogado para confirmar a habilitação no processo e "
        "a conta usada no portal antes de retomar.",
        "filing_interrupted": "retome a preparação; as fases concluídas não são refeitas.",
        "filing_lease_lost": "consulte o status do protocolo; outra execução assumiu ou a preparação foi interrompida.",
        "filing_creation_ambiguous": "não retome; confira no portal se o rascunho foi criado e vincule-o ou descarte "
        "a tentativa.",
        "filing_ambiguous": "consulte o recibo ou confira o protocolo no portal antes de qualquer nova tentativa.",
        "filing_incomplete": "não repita; a preparação terminou com fases pendentes. Acione o suporte.",
        "filing_delete_uncertain": "confira no portal se o rascunho foi excluído antes de qualquer nova ação.",
        "filing_snapshot_mismatch": "não repita; o conteúdo salvo do protocolo não confere. Acione o suporte.",
    }
)
ISSUE_CODES = frozenset(ISSUE_NEXT_STEPS)

# A ``needs_human`` job is not resumed by the agent, so no step here promises a resume.
_RECREATE = "exclua o rascunho vinculado, se houver, e crie outro preparo com nova chave de idempotência."
_FIX_OR_RECREATE = (
    f"Se o pedido estiver errado, corrija-o. Se o cadastro estiver errado, peça ao advogado para corrigi-lo no portal. "
    f"Depois, {_RECREATE}"
)
# Why a ``filing_needs_human`` stopped: code -> (message, next step). Both texts are fixed here, in code, and never
# quote the request or the portal. An adapter picks a code; a new reason is added to this table.
REVIEW_REASONS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "nome_divergente": (
            "O nome informado para a parte difere do cadastro do documento no portal.",
            f"compare o nome e o CPF ou CNPJ do pedido com o cadastro do portal. {_FIX_OR_RECREATE}",
        ),
        "cadastro_nao_identificado": (
            "O portal não identificou um único cadastro para a parte.",
            f"confira o CPF ou CNPJ do pedido e se a parte tem cadastro no portal. {_FIX_OR_RECREATE}",
        ),
        "endereco_nao_encontrado": (
            "O endereço informado não consta no cadastro da parte no portal.",
            f"compare os campos indicados com os endereços cadastrados da parte. {_FIX_OR_RECREATE}",
        ),
        "endereco_ambiguo": (
            "O endereço informado corresponde a mais de um endereço do cadastro da parte.",
            f"acrescente ao pedido o que distingue o endereço, como complemento ou bairro. Depois, {_RECREATE}",
        ),
        "cadastro_exige_atualizacao": (
            "O cadastro da parte precisa ser criado ou atualizado no portal.",
            f"peça ao advogado para criar ou atualizar o cadastro no portal. Depois, {_RECREATE}",
        ),
        "cadastro_exige_conferencia": (
            "O cadastro da parte precisa de conferência no portal.",
            f"peça ao advogado para conferir o cadastro e o rascunho no portal. Depois, {_RECREATE}",
        ),
    }
)
# The request fields a reason may point at: their catalogue IDs, never their values.
ReviewField = Literal[
    "parte",
    "parte.nome",
    "parte.cpf",
    "parte.cnpj",
    "parte.passaporte",
    "parte.autoridade",
    "parte.endereco",
    "parte.endereco.cep",
    "parte.endereco.uf",
    "parte.endereco.cidade",
    "parte.endereco.bairro",
    "parte.endereco.logradouro",
    "parte.endereco.numero",
    "parte.endereco.complemento",
]
MAX_ISSUE_DETAILS = 20


def _known(vocabulary: frozenset[str], what: str):
    def check(value: str) -> str:
        if value not in vocabulary:
            raise ValueError(f"unknown {what}")
        return value

    return check


EventCode = Annotated[str, AfterValidator(_known(EVENT_CODES, "event code"))]
IssueCode = Annotated[str, AfterValidator(_known(ISSUE_CODES, "issue code"))]
ReviewReason = Annotated[str, AfterValidator(_known(frozenset(REVIEW_REASONS), "review reason"))]


def freeze_json(value: Any) -> Any:
    """A read-only copy: mappings become ``MappingProxyType`` and lists tuples, all the way down."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze_json(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(freeze_json(item) for item in value)
    return value


def thaw_json(value: Any) -> Any:
    """Plain JSON again: dicts and lists."""
    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [thaw_json(item) for item in value]
    return value


# A JSON object frozen on validation and serialized back as plain JSON.
FrozenJsonObject = Annotated[
    dict[str, JsonValue],
    BeforeValidator(thaw_json),
    AfterValidator(freeze_json),
    PlainSerializer(thaw_json, return_type=dict[str, JsonValue]),
]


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


class FilingRequestSnapshot(_FilingModel):
    """Pedido inicial com a identidade do contexto autenticado e os anexos resolvidos por esse tenant."""

    kind: ClassVar[FilingKind] = "inicial"

    version: Literal[2] = 2
    tenant: NonEmptyText
    user: NonEmptyText
    court: NonEmptyText
    request: FrozenJsonObject
    artifacts: tuple[ArtifactRef | None, ...]

    @model_validator(mode="after")
    def _check_request(self) -> "FilingRequestSnapshot":
        from jurisync.core.filing.request import parse_request

        request = parse_request(thaw_json(self.request))
        canonical_json(thaw_json(self.request))
        if sum(doc.principal for doc in request.documentos) != 1:
            raise ValueError("O snapshot precisa de exatamente um documento principal.")
        if len(request.documentos) != len(self.artifacts):
            raise ValueError("O snapshot precisa fixar todos os anexos.")
        if any(doc.arquivo and ref is None for doc, ref in zip(request.documentos, self.artifacts, strict=True)):
            raise ValueError("Falta fixar um PDF do pedido.")
        if len({ref.artifact_id for ref in self.artifacts if ref is not None}) != sum(
            ref is not None for ref in self.artifacts
        ):
            raise ValueError("Cada documento exige um anexo distinto.")
        return self

    @property
    def portal(self) -> str:
        portal = self.request["portal"]
        assert isinstance(portal, str)
        return portal

    @property
    def ordered_refs(self) -> tuple[ArtifactRef | None, ...]:
        docs = thaw_json(self.request.get("documentos", ()))
        return tuple(
            ref
            for _, ref in sorted(zip(docs, self.artifacts, strict=True), key=lambda item: not item[0].get("principal"))
        )

    @property
    def draft_hash(self) -> str:
        content = [
            "inicial-v2",
            self.tenant,
            self.user,
            self.court,
            thaw_json(self.request),
            [[ref.sha256, ref.size_bytes, ref.pages] if ref else None for ref in self.artifacts],
        ]
        return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


class LegacyFilingSnapshot(_FilingModel):
    """Leitura de jobs v1 persistidos. O conteúdo original é lacrado antes de chegar ao adapter."""

    data: FrozenJsonObject

    @property
    def tenant(self) -> str:
        return self._identity("tenant")

    @property
    def user(self) -> str:
        return self._identity("user")

    @property
    def portal(self) -> str:
        return self._identity("portal")

    def _identity(self, key: str) -> str:
        value = self.data[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Identidade inválida no snapshot.")
        return value

    @property
    def draft_hash(self) -> str:
        data = thaw_json(self.data)
        documents = [
            [
                item["role"],
                item["doc_type"],
                item["description"],
                item["volume"],
                item["artifact"]["sha256"],
                item["artifact"]["size_bytes"],
                item["artifact"]["pages"],
            ]
            for item in data["documents"]
        ]
        content = [
            "inicial-v1",
            data["court"],
            self.portal,
            data["routing"],
            data["parties"],
            data["attributes"],
            documents,
        ]
        return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


JuntadaCode = Annotated[NonEmptyText, Field(max_length=128)]


class JuntadaDocument(_FilingModel):
    arquivo: Annotated[OpaqueId, Field(description="ID do PDF recebido no upload de Protocolo.")]
    tipo: Annotated[JuntadaCode, Field(description="Código do tipo de documento no catálogo do portal.")]
    principal: bool = False
    descricao: Annotated[NonEmptyText, Field(max_length=255)] | None = None
    sigilo: Annotated[bool | None, Field(description="Informe somente se o catálogo indicar aceitaSigilo.")] = None


class JuntadaRequest(_FilingModel):
    portal: Annotated[NonEmptyText, Field(max_length=128)]
    processo: Annotated[str, Field(description="Número CNJ do processo, com ou sem pontuação.")]
    tipo: Annotated[JuntadaCode, Field(description="Código do tipo de petição ou evento no catálogo do portal.")]
    documentos: Annotated[tuple[JuntadaDocument, ...], Field(min_length=1, max_length=100)]

    @field_validator("documentos", mode="before")
    @classmethod
    def _from_json(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @field_validator("processo")
    @classmethod
    def _cnj(cls, value: str) -> str:
        value = value.strip()
        masked = cnj.mask(value)
        if masked is None or not value.isascii() or value not in (masked, cnj.digits(masked)):
            raise ValueError("Informe um número CNJ completo, com ou sem pontuação.")
        return masked

    @model_validator(mode="after")
    def _check_documents(self) -> "JuntadaRequest":
        if sum(doc.principal for doc in self.documentos) != 1:
            raise ValueError("Marque exatamente um documento com principal=true.")
        if len({doc.arquivo for doc in self.documentos}) != len(self.documentos):
            raise ValueError("Informe um PDF distinto por documento.")
        return self


class JuntadaRequestSnapshot(_FilingModel):
    """Pedido draft_only e PDFs fixados no tenant da conta autenticada."""

    kind: ClassVar[FilingKind] = "intermediaria"

    version: Literal[2] = 2
    tenant: NonEmptyText
    user: NonEmptyText
    court: NonEmptyText
    request: JuntadaRequest
    artifacts: tuple[ArtifactRef, ...]

    @model_validator(mode="after")
    def _check_artifacts(self) -> "JuntadaRequestSnapshot":
        if tuple(doc.arquivo for doc in self.request.documentos) != tuple(ref.artifact_id for ref in self.artifacts):
            raise ValueError("O snapshot precisa fixar todos os PDFs na ordem do pedido.")
        return self

    @property
    def portal(self) -> str:
        return self.request.portal

    @property
    def draft_hash(self) -> str:
        content = ["juntada", self.model_dump(mode="json")]
        return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


FilingInput = FilingDraft | FilingRequestSnapshot | JuntadaRequestSnapshot
StoredFilingInput = FilingInput | LegacyFilingSnapshot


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


class FilingSnapshotMismatch(PortalError):
    """The stored snapshot no longer hashes to the job's draft hash."""

    code = "filing_snapshot_mismatch"
    actor = "operator"
    next_step = ISSUE_NEXT_STEPS["filing_snapshot_mismatch"]


class FilingIssueDetail(_FilingModel):
    """One reason a person is needed: a known code, the item by opaque reference and the request fields involved.

    It has no place for a value or a free text, so nothing read from the request or the portal fits in it. Only the
    codes are stored; the texts come from ``REVIEW_REASONS`` when the status is read.
    """

    model_config = ConfigDict(revalidate_instances="always")

    code: ReviewReason
    item_ref: ItemRef | None = None
    fields: Annotated[tuple[ReviewField, ...], Field(max_length=8, strict=False)] = ()

    @property
    def message(self) -> str:
        return REVIEW_REASONS[self.code][0]

    @property
    def next_step(self) -> str:
        return REVIEW_REASONS[self.code][1]


class FilingNeedsHuman(PortalError):
    """The remote draft conflicts with the snapshot in a way only a person can settle (a different type already chosen,
    a document already attached twice). Nothing is retried automatically.

    The message stays in the process. ``details`` is what reaches the job's status (see ``issue_from``).
    """

    code = "filing_needs_human"
    actor = "user"
    next_step = ISSUE_NEXT_STEPS["filing_needs_human"]
    details: tuple[FilingIssueDetail, ...] = ()

    def __init__(
        self,
        message: str = "",
        *,
        details: Iterable[FilingIssueDetail] = (),
        code: str | None = None,
        next_step: str | None = None,
        retryable: bool | None = None,
        actor: str | None = None,
    ) -> None:
        super().__init__(message, code=code, next_step=next_step, retryable=retryable, actor=actor)
        self.details = tuple(details)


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
    code: EventCode
    item_ref: ItemRef | None = None
    status: EventStatus = "ok"
    duration_ms: NonNegative | None = None
    error_code: IssueCode | None = None


class FilingItemCount(_FilingModel):
    done: NonNegative
    total: NonNegative
    failed: NonNegative = 0
    needs_review: NonNegative = 0


class FilingProgress(_FilingModel):
    current_phase: Slug | None = None
    completed_phases: tuple[Slug, ...] = ()
    remaining_phases: tuple[Slug, ...] = ()
    items: dict[ItemKind, FilingItemCount] = {}
    elapsed_seconds: Annotated[float, Field(ge=0)] = 0.0
    heartbeat_at: NonEmptyText | None = None


class FilingIssue(_FilingModel):
    """A stable code, whether retrying helps, who resolves it, the fixed next step of that code and, for
    ``filing_needs_human``, the known reasons."""

    code: IssueCode
    retryable: bool
    owner: Owner
    next_step: str = ""  # filled from ISSUE_NEXT_STEPS
    ref: Annotated[str, StringConstraints(pattern=r"^(?:c-[0-9a-f]{8}|[0-9a-f]{32})$")] | None = None
    details: Annotated[tuple[FilingIssueDetail, ...], Field(max_length=MAX_ISSUE_DETAILS, strict=False)] = ()

    @model_validator(mode="before")
    @classmethod
    def _default_next_step(cls, data: Any) -> Any:
        if isinstance(data, dict) and "next_step" not in data and data.get("code") in ISSUE_NEXT_STEPS:
            return {**data, "next_step": ISSUE_NEXT_STEPS[data["code"]]}
        return data

    @model_validator(mode="after")
    def _fixed_next_step(self) -> "FilingIssue":
        if self.next_step != ISSUE_NEXT_STEPS[self.code]:
            raise ValueError("the next step is fixed by the issue code")
        if self.details and self.code != "filing_needs_human":
            raise ValueError("only filing_needs_human carries details")
        return self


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
    next_step = ISSUE_NEXT_STEPS["filing_interrupted"]


class PreparationContext(Protocol):
    """What an adapter sees of its job while preparing. Every call is durable before it returns.

    Call ``reserve_remote_creation`` right before the portal call that creates the draft and ``bind_remote_draft`` as
    soon as the portal returns its ID: a crash in between leaves the job ``creation_ambiguous`` for a person to
    reconcile, never a second draft. ``bind_remote_draft`` and ``record_phase_done`` always record what already happened
    in the portal; the other callbacks raise ``PreparationCancelled`` when the runner stops.

    ``bind_remote_draft`` may also take an opaque ``locator`` (the portal's own link to the draft): it is kept with the
    ID, in the same transaction, and comes back as ``remote_draft_locator`` to a run that resumes the job. It is
    sensitive: it never reaches an event, the progress, the audit or the status.
    """

    @property
    def job_id(self) -> str: ...

    @property
    def remote_draft_id(self) -> str | None: ...

    @property
    def remote_draft_locator(self) -> str | None: ...

    def completed(self, phase: str) -> str | None:
        """The fingerprint a previous run recorded for ``phase``, or None if it still has to run."""
        ...

    def reserve_remote_creation(self) -> None: ...

    def bind_remote_draft(self, remote_draft_id: str, locator: str | None = None) -> None: ...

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

    ``prepare`` must skip every phase ``context.completed`` reports and reuse ``context.remote_draft_id`` when set (a
    draft bound by a person's reconciliation arrives that way, with its creation phase still to record). The job is
    ``ready`` only when every phase of ``phases`` is recorded done. It
    raises ``FilingNeedsHuman`` for a conflict in the portal and any ``JurisyncError`` for a failure worth a retry. It
    never submits: the filing itself stays behind the reviewed approval.
    """

    @property
    def capabilities(self) -> FilingCapabilities: ...

    def phases(self, spec: StoredFilingInput) -> tuple[str, ...]:
        """The phases ``prepare`` runs, in order, for the progress the agent sees."""
        ...

    def prepare(self, spec: StoredFilingInput, context: PreparationContext) -> None: ...


@runtime_checkable
class RemoteDraftDeleter(Protocol):
    """An adapter with ``supports_draft_delete`` also removes the remote draft it prepared."""

    def delete_remote_draft(self, spec: StoredFilingInput, remote_draft_id: str) -> None: ...
