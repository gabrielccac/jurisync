"""Portal-neutral filing in an existing process, backed by the hosted filing job store."""

import hashlib
import json
import logging
import math
import re
import secrets
import sqlite3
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
_TOKEN = re.compile(r"([0-9]{1,12})\.[0-9a-f]{32}")
log = logging.getLogger(__name__)


def filing_author_message(tenant: str, subject: str) -> str:
    return f"filing-user:{tenant}:{subject}"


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

    def check_receipt(self, draft_id: str, draft: FilingDraft) -> FilingReceipt | Literal["not_submitted"] | None:
        """Look up this exact draft. Use not_submitted only with definitive portal evidence; None means inconclusive."""
        ...


class FilingPermission(Protocol):
    def __call__(self, *, tenant: str, user: str, portal: str) -> bool: ...


class _FilingStore(Protocol):
    def create_filing_job(
        self,
        tenant: str,
        *,
        user: str,
        portal: str,
        process_hash: str,
        process_key_id: str,
        idempotency_key: str,
        vault: "_FilingVault",
        process_number: str,
        author: str,
    ) -> Mapping[str, object]: ...

    def filing_job(self, tenant: str, job_id: str) -> Mapping[str, object] | None: ...

    def require_filing_available(
        self, tenant: str, portal: str, draft_hash: str, *, idempotency_key: str, allow_duplicate: bool
    ) -> None: ...

    def transition_filing_job(
        self,
        tenant: str,
        job_id: str,
        state: str,
        *,
        actor: str,
        draft_hash: str | None = None,
        receipt_ref: str | None = None,
        confirmation_ref: str | None = None,
        confirmation_expires_at: int | None = None,
        confirmation_key_id: str | None = None,
        replace_confirmation: bool = False,
        allow_duplicate: bool = False,
        reconciliation: Literal["human_not_submitted", "portal_receipt"] | None = None,
        permission_subject: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> Mapping[str, object]: ...


class _FilingVault(Protocol):
    @property
    def key_id(self) -> str: ...

    def seal(self, text: str) -> str: ...

    def matches_seal(self, text: str, sealed: str) -> bool: ...

    def filing_process_seal(self, tenant: str, portal: str, process_number: str) -> tuple[str, str]: ...

    def filing_process_seals(self, tenant: str, portal: str, process_number: str) -> dict[str, str]: ...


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
    ) -> None:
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
        return self._vault.seal(filing_author_message(draft.tenant, subject))

    def _adapter(self, draft: FilingDraft) -> FilingAdapter:
        if (adapter := self._adapters.get(draft.portal)) is None:
            raise NotSupported("Protocolo indisponível neste portal.")
        return adapter

    def _matches_author(self, job: Mapping[str, object], draft: FilingDraft) -> bool:
        user = job["user"]
        return isinstance(user, str) and self._vault.matches_seal(filing_author_message(draft.tenant, draft.user), user)

    def _job(self, draft_id: str, draft: FilingDraft) -> Mapping[str, object]:
        job = self._store.filing_job(draft.tenant, draft_id)
        if job is None or not self._matches_author(job, draft) or job["portal"] != draft.portal:
            raise NotFound("Rascunho de protocolo não encontrado.")
        if job["draft_hash"] != draft.draft_hash:
            raise InputError("O conteúdo do rascunho mudou ou ainda não foi verificado.")
        return job

    @staticmethod
    def _verify(adapter: FilingAdapter, draft_id: str, draft: FilingDraft) -> None:
        if adapter.verify_draft(draft_id, draft) is not True:
            raise InputError("O rascunho do portal não corresponde ao conteúdo revisado.")

    def prepare(
        self,
        draft: FilingDraft,
        *,
        subject: str,
        idempotency_key: str,
        allow_duplicate: bool = False,
        remember: Callable[[str, FilingDraft], None] | None = None,
    ) -> str:
        """Prepare once per key. A repeat of a submitted filing also needs explicit duplicate confirmation."""
        actor = self._authorize(draft, subject)
        adapter = self._adapter(draft)
        caps = adapter.capabilities
        if draft.filing_type not in caps.filing_types:
            raise NotSupported("Tipo de petição ou documento indisponível neste portal.")
        if caps.max_attachment_pages is not None and any(
            item.pages > caps.max_attachment_pages for item in draft.attachments
        ):
            raise InputError("Um anexo excede o limite de páginas do portal.")

        self._store.require_filing_available(
            draft.tenant,
            draft.portal,
            draft.draft_hash,
            idempotency_key=idempotency_key,
            allow_duplicate=allow_duplicate,
        )
        process_hash, process_key_id = self._vault.filing_process_seal(draft.tenant, draft.portal, draft.process_number)
        job = self._store.create_filing_job(
            draft.tenant,
            user=actor,
            portal=draft.portal,
            process_hash=process_hash,
            process_key_id=process_key_id,
            idempotency_key=idempotency_key,
            vault=self._vault,
            process_number=draft.process_number,
            author=subject,
        )
        seals = self._vault.filing_process_seals(draft.tenant, draft.portal, draft.process_number)
        if (
            not self._matches_author(job, draft)
            or job["portal"] != draft.portal
            or not any(
                job["process_hash"] == seal and job["process_key_id"] in (None, key_id)
                for key_id, seal in seals.items()
            )
        ):
            raise InputError("A chave de idempotência já está vinculada a outro rascunho.")
        draft_id = str(job["id"])
        if job["state"] != "draft" and job["draft_hash"] != draft.draft_hash:
            raise InputError("A chave de idempotência já está vinculada a outro conteúdo.")
        if remember is not None:
            remember(draft_id, draft)
        if job["state"] != "draft":
            return draft_id

        adapter.prepare_draft(draft_id, draft)
        adapter.attach_documents(draft_id, draft)
        self._verify(adapter, draft_id, draft)
        try:
            self._store.transition_filing_job(
                draft.tenant,
                draft_id,
                "ready",
                actor=actor,
                draft_hash=draft.draft_hash,
                allow_duplicate=allow_duplicate,
            )
        except ValueError:
            # A concurrent preparation may already have committed the same content.
            job = self._store.filing_job(draft.tenant, draft_id)
            if job is None or job["state"] == "draft":
                raise
            self._job(draft_id, draft)
        return draft_id

    # Tokens from the previous MCP flow require a new approval.
    def _confirmation_message(self, draft_id: str, draft: FilingDraft, token: str) -> str:
        return f"filing-confirmation-v2:{draft_id}:{token}:{draft.draft_hash}:{draft.model_dump_json()}"

    def confirm(
        self,
        draft_id: str,
        draft: FilingDraft,
        *,
        subject: str,
        allow_duplicate: bool = False,
        replace_confirmation: bool = False,
    ) -> FilingConfirmation:
        """Issue or renew a confirmation. Replacing a live token requires an explicit renewal request.

        Set allow_duplicate only after explicit approval by the signed-in user.
        """
        actor = self._authorize(draft, subject)
        if self._job(draft_id, draft)["state"] not in ("ready", "confirmed"):
            raise InputError("O rascunho precisa estar pronto e com o envio ainda por iniciar.")
        self._verify(self._adapter(draft), draft_id, draft)
        expires_at = math.ceil(self._clock() + CONFIRMATION_TTL_SECONDS)
        token = f"{expires_at}.{secrets.token_hex(16)}"
        self._store.transition_filing_job(
            draft.tenant,
            draft_id,
            "confirmed",
            actor=actor,
            confirmation_ref=self._vault.seal(self._confirmation_message(draft_id, draft, token)),
            confirmation_expires_at=expires_at,
            confirmation_key_id=self._vault.key_id,
            replace_confirmation=replace_confirmation,
            allow_duplicate=allow_duplicate,
            permission_subject=subject,
            clock=self._clock,
        )
        return FilingConfirmation(
            draft_id=draft_id,
            draft_hash=draft.draft_hash,
            confirmation_token=SecretStr(token),
            expires_at=expires_at,
        )

    def submit(self, draft_id: str, draft: FilingDraft, *, subject: str, confirmation_token: str) -> FilingReceipt:
        """Consume the token through the store's atomic transition to sending before dispatching the filing."""
        actor = self._authorize(draft, subject)
        job = self._job(draft_id, draft)
        state = job["state"]
        if state in ("sending", "ambiguous"):
            raise FilingAmbiguous("O envio já foi iniciado. Confira o recibo no portal.")
        if state != "confirmed":
            raise InputError("O rascunho não está disponível para envio.")

        token = _TOKEN.fullmatch(confirmation_token)
        if token is None:
            raise InputError("Token de confirmação inválido.")
        if self._clock() >= int(token[1]):
            raise InputError("Token de confirmação expirado. Confirme o rascunho novamente.")
        stored_ref = job["confirmation_ref"]
        if not isinstance(stored_ref, str) or not self._vault.matches_seal(
            self._confirmation_message(draft_id, draft, confirmation_token), stored_ref
        ):
            raise InputError("Token de confirmação inválido para este rascunho. Confirme novamente se expirou.")

        adapter = self._adapter(draft)
        self._verify(adapter, draft_id, draft)
        self._authorize(draft, subject)
        self._store.transition_filing_job(
            draft.tenant,
            draft_id,
            "sending",
            actor=actor,
            confirmation_ref=stored_ref,
            permission_subject=subject,
            clock=self._clock,
        )
        try:
            receipt = FilingReceipt.model_validate(adapter.submit(draft_id, draft))
            if receipt.draft_id != draft_id:
                raise InputError("O recibo não corresponde ao rascunho.")
            self._store.transition_filing_job(
                draft.tenant, draft_id, "submitted", actor=actor, receipt_ref=receipt.receipt_ref
            )
        except FilingRejected:
            self._store.transition_filing_job(draft.tenant, draft_id, "failed", actor=actor)
            raise
        except Exception as error:  # noqa: BLE001 - only definitive rejection is safe to mark failed
            try:
                self._store.transition_filing_job(draft.tenant, draft_id, "ambiguous", actor=actor)
            except (sqlite3.Error, ValueError) as save_error:
                # The committed sending state still guards against another attempt if SQLite is unavailable.
                log.warning("could not record ambiguous filing outcome (%s)", type(save_error).__name__)
            log.warning("filing submit outcome unknown (%s)", type(error).__name__)
            raise FilingAmbiguous("O portal pode ter recebido o protocolo. Confira o recibo.") from None
        return receipt

    def check_receipt(
        self, draft_id: str, draft: FilingDraft, *, subject: str
    ) -> FilingReceipt | Literal["not_submitted"] | None:
        """Look up a receipt and persist positive evidence for a sending or ambiguous job."""
        actor = self._authorize(draft, subject)
        job = self._job(draft_id, draft)
        if job["state"] not in ("sending", "ambiguous", "submitted"):
            raise InputError("O envio deste rascunho não foi iniciado ou foi recusado.")
        receipt = self._adapter(draft).check_receipt(draft_id, draft)
        if receipt == "not_submitted":
            return receipt if job["state"] == "ambiguous" else None
        if receipt is None:
            return None
        receipt = FilingReceipt.model_validate(receipt)
        if receipt.draft_id != draft_id or (job["state"] == "submitted" and receipt.receipt_ref != job["receipt_ref"]):
            raise InputError("O recibo não corresponde ao protocolo registrado.")
        if job["state"] != "submitted":
            self._store.transition_filing_job(
                draft.tenant,
                draft_id,
                "submitted",
                actor=actor,
                receipt_ref=receipt.receipt_ref,
                reconciliation="portal_receipt",
            )
        return receipt

    def resolve_ambiguous(
        self, draft_id: str, draft: FilingDraft, *, subject: str, confirmed_not_submitted: bool
    ) -> None:
        """Resolve an ambiguous job only on the signed-in human's explicit attestation after checking the portal."""
        actor = self._authorize(draft, subject)
        if confirmed_not_submitted is not True or self._job(draft_id, draft)["state"] != "ambiguous":
            raise InputError(
                "Para liberar o envio incerto, confirme que você verificou o portal e não houve protocolo."
            )
        self._store.transition_filing_job(
            draft.tenant,
            draft_id,
            "failed",
            actor=actor,
            reconciliation="human_not_submitted",
            permission_subject=subject,
        )
