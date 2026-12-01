"""Portal-neutral filing in an existing process, backed by the hosted filing job store."""

import hashlib
import hmac
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints

from jurisync.core.errors import InputError, NotFound, NotSupported, PortalError

NonEmptyText = Annotated[str, StringConstraints(pattern=r"\S")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
OpaqueId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
PositiveCount = Annotated[int, Field(gt=0)]

CONFIRMATION_TTL_SECONDS = 300
_TOKEN = re.compile(r"([0-9]{1,12})\.([0-9a-f]{32})")
log = logging.getLogger(__name__)


class _FilingModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class FilingAttachment(_FilingModel):
    artifact_id: NonEmptyText
    sha256: Sha256
    pages: PositiveCount


class FilingDraft(_FilingModel):
    """A snapshot to review. The workflow supplies the canonical process number for the portal."""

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


class FilingCapabilities(_FilingModel):
    """Limits per attachment and signing methods accepted when a signature is mandatory."""

    filing_types: Annotated[tuple[NonEmptyText, ...], Field(min_length=1)]
    max_attachment_bytes: PositiveCount | None = None
    max_attachment_pages: PositiveCount | None = None
    required_signatures: tuple[Literal["A1", "A3"], ...] = ()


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

    def check_receipt(self, draft_id: str, draft: FilingDraft) -> FilingReceipt | None:
        """Read-only lookup for this exact draft. Return None when a receipt cannot be confirmed."""
        ...


class FilingPermission(Protocol):
    def __call__(self, *, tenant: str, user: str, portal: str) -> bool: ...


class _FilingStore(Protocol):
    def create_filing_job(
        self, tenant: str, *, user: str, portal: str, process_hash: str, process_key_id: str, idempotency_key: str
    ) -> Mapping[str, object]: ...

    def filing_job(self, tenant: str, job_id: str) -> Mapping[str, object] | None: ...

    def transition_filing_job(
        self,
        tenant: str,
        job_id: str,
        state: str,
        *,
        actor: str,
        draft_hash: str | None = None,
        receipt_ref: str | None = None,
    ) -> Mapping[str, object]: ...


class _FilingVault(Protocol):
    def seal(self, text: str) -> str: ...

    def filing_process_seal(self, tenant: str, portal: str, process_number: str) -> tuple[str, str]: ...


class FilingService:
    """Orchestrate filings using the authenticated subject and the workflow's original draft snapshot."""

    def __init__(
        self,
        store: _FilingStore,
        vault: _FilingVault,
        adapters: Mapping[str, FilingAdapter],
        *,
        can_file: FilingPermission | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self._store = store
        self._vault = vault
        self._adapters = dict(adapters)
        self._can_file = can_file
        self._clock = clock

    def _authorize(self, draft: FilingDraft, subject: str) -> str:
        if (
            subject != draft.user
            or self._can_file is None
            or self._can_file(tenant=draft.tenant, user=subject, portal=draft.portal) is not True
        ):
            raise PermissionError("Usuário sem permissão para protocolar neste escritório e portal.")
        return self._vault.seal(f"filing-user:{draft.tenant}:{subject}")

    def _adapter(self, draft: FilingDraft) -> FilingAdapter:
        if (adapter := self._adapters.get(draft.portal)) is None:
            raise NotSupported("Protocolo indisponível neste portal.")
        return adapter

    def _job(self, draft_id: str, draft: FilingDraft, actor: str) -> Mapping[str, object]:
        job = self._store.filing_job(draft.tenant, draft_id)
        if job is None or job["user"] != actor or job["portal"] != draft.portal:
            raise NotFound("Rascunho de protocolo não encontrado.")
        if job["draft_hash"] != draft.draft_hash:
            raise InputError("O conteúdo do rascunho mudou ou ainda não foi verificado.")
        return job

    @staticmethod
    def _verify(adapter: FilingAdapter, draft_id: str, draft: FilingDraft) -> None:
        if adapter.verify_draft(draft_id, draft) is not True:
            raise InputError("O rascunho do portal não corresponde ao conteúdo revisado.")

    def prepare(self, draft: FilingDraft, *, subject: str, idempotency_key: str) -> str:
        """Prepare once per key and return the job ID. Revisions need a new draft ID."""
        actor = self._authorize(draft, subject)
        adapter = self._adapter(draft)
        caps = adapter.capabilities
        if draft.filing_type not in caps.filing_types:
            raise NotSupported("Tipo de petição ou documento indisponível neste portal.")
        if caps.max_attachment_pages is not None and any(
            item.pages > caps.max_attachment_pages for item in draft.attachments
        ):
            raise InputError("Um anexo excede o limite de páginas do portal.")

        process_hash, process_key_id = self._vault.filing_process_seal(draft.tenant, draft.portal, draft.process_number)
        job = self._store.create_filing_job(
            draft.tenant,
            user=actor,
            portal=draft.portal,
            process_hash=process_hash,
            process_key_id=process_key_id,
            idempotency_key=idempotency_key,
        )
        if (job["user"], job["portal"], job["process_hash"]) != (actor, draft.portal, process_hash):
            raise InputError("A chave de idempotência já está vinculada a outro rascunho.")
        draft_id = str(job["id"])
        if job["state"] != "draft":
            if job["draft_hash"] != draft.draft_hash:
                raise InputError("A chave de idempotência já está vinculada a outro conteúdo.")
            return draft_id

        adapter.prepare_draft(draft_id, draft)
        adapter.attach_documents(draft_id, draft)
        self._verify(adapter, draft_id, draft)
        try:
            self._store.transition_filing_job(draft.tenant, draft_id, "ready", actor=actor, draft_hash=draft.draft_hash)
        except ValueError:
            # A concurrent preparation may already have committed the same content.
            self._job(draft_id, draft, actor)
        return draft_id

    def _confirmation_seal(self, draft_id: str, draft: FilingDraft, expires_at: int) -> str:
        return self._vault.seal(
            f"filing-confirmation:{draft_id}:{expires_at}:{draft.draft_hash}:{draft.model_dump_json()}"
        )

    def confirm(self, draft_id: str, draft: FilingDraft, *, subject: str) -> FilingConfirmation:
        """Record the user's confirmation and give them a short-lived token for this snapshot."""
        actor = self._authorize(draft, subject)
        if self._job(draft_id, draft, actor)["state"] != "ready":
            raise InputError("Somente um rascunho pronto pode ser confirmado.")
        self._verify(self._adapter(draft), draft_id, draft)
        expires_at = math.ceil(self._clock() + CONFIRMATION_TTL_SECONDS)
        seal = self._confirmation_seal(draft_id, draft, expires_at)
        self._store.transition_filing_job(draft.tenant, draft_id, "confirmed", actor=actor)
        return FilingConfirmation(
            draft_id=draft_id,
            draft_hash=draft.draft_hash,
            confirmation_token=SecretStr(f"{expires_at}.{seal}"),
            expires_at=expires_at,
        )

    def submit(self, draft_id: str, draft: FilingDraft, *, subject: str, confirmation_token: str) -> FilingReceipt:
        """Consume the token through the store's atomic transition to sending before dispatching the filing."""
        actor = self._authorize(draft, subject)
        state = self._job(draft_id, draft, actor)["state"]
        if state in ("sending", "ambiguous"):
            raise FilingAmbiguous("O envio já foi iniciado. Confira o recibo no portal.")
        if state != "confirmed":
            raise InputError("O rascunho não está disponível para envio.")

        token = _TOKEN.fullmatch(confirmation_token)
        if token is None:
            raise InputError("Token de confirmação inválido.")
        expires_at = int(token[1])
        if self._clock() >= expires_at or not hmac.compare_digest(
            token[2], self._confirmation_seal(draft_id, draft, expires_at)
        ):
            raise InputError("Token de confirmação inválido ou expirado para este rascunho.")

        adapter = self._adapter(draft)
        self._verify(adapter, draft_id, draft)
        self._authorize(draft, subject)
        if self._clock() >= expires_at:
            raise InputError("Token de confirmação expirado.")
        self._store.transition_filing_job(draft.tenant, draft_id, "sending", actor=actor)
        try:
            receipt = FilingReceipt.model_validate(adapter.submit(draft_id, draft))
            if receipt.draft_id != draft_id:
                raise InputError("O recibo não corresponde ao rascunho.")
        except FilingRejected:
            self._store.transition_filing_job(draft.tenant, draft_id, "failed", actor=actor)
            raise
        except Exception as error:  # noqa: BLE001 - only definitive rejection is safe to mark failed
            self._store.transition_filing_job(draft.tenant, draft_id, "ambiguous", actor=actor)
            log.warning("filing submit outcome unknown (%s)", type(error).__name__)
            raise FilingAmbiguous("O portal pode ter recebido o protocolo. Confira o recibo.") from None
        self._store.transition_filing_job(
            draft.tenant, draft_id, "submitted", actor=actor, receipt_ref=receipt.receipt_ref
        )
        return receipt

    def check_receipt(self, draft_id: str, draft: FilingDraft, *, subject: str) -> FilingReceipt | None:
        """Look up a receipt without changing the original job outcome or enabling another send."""
        actor = self._authorize(draft, subject)
        job = self._job(draft_id, draft, actor)
        if job["state"] not in ("sending", "ambiguous", "submitted"):
            raise InputError("O envio deste rascunho não foi iniciado ou foi recusado.")
        receipt = self._adapter(draft).check_receipt(draft_id, draft)
        if receipt is None:
            return None
        receipt = FilingReceipt.model_validate(receipt)
        if receipt.draft_id != draft_id or (job["state"] == "submitted" and receipt.receipt_ref != job["receipt_ref"]):
            raise InputError("O recibo não corresponde ao protocolo registrado.")
        return receipt
