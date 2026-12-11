"""Portal-neutral filing in an existing process, backed by the hosted filing job store."""

import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Literal, Protocol

from pydantic import SecretStr

from jurisync.core.errors import InputError, NotFound, NotSupported
from jurisync.core.filing.models import (
    CONFIRMATION_TTL_SECONDS,
    FilingAdapter,
    FilingAmbiguous,
    FilingConfirmation,
    FilingDraft,
    FilingPermission,
    FilingReceipt,
    FilingRejected,
    filing_author_message,
)

# A submit that has not recorded an outcome after this long is treated as interrupted: the job leaves ``sending`` for
# ``ambiguous``, where a receipt lookup or the lawyer's attestation settles it. Portals answer a submit in seconds.
STALE_SENDING_SECONDS = 900
_TOKEN = re.compile(r"([0-9]{1,12})\.[0-9a-f]{32}")
log = logging.getLogger(__name__)

# While a submit is in flight its job's ``updated`` is touched this often, so another process never sweeps a live,
# slow submit as stale.
SENDING_HEARTBEAT_SECONDS = STALE_SENDING_SECONDS / 3

# Submits in flight in this process: (tenant, draft_id) -> the attempt's token. However long the portal takes, a lookup
# in this process never declares one of them stale; only another process (or a restart) can, after
# STALE_SENDING_SECONDS without a heartbeat.
_IN_FLIGHT: dict[tuple[str, str], str] = {}
_IN_FLIGHT_LOCK = threading.Lock()


class FilingSubmitInProgress(FilingAmbiguous, InputError):
    """Another submit of the same draft is in flight in this process. This attempt sent nothing."""

    code = "busy"
    next_step = "não repita; outro envio deste rascunho está em curso. Consulte o recibo depois que ele terminar."


@contextmanager
def _sending(tenant: str, draft_id: str) -> Iterator[None]:
    """Register this attempt; a second concurrent attempt is refused, and only this attempt removes its own entry."""
    key, attempt = (tenant, draft_id), secrets.token_hex(16)
    with _IN_FLIGHT_LOCK:
        if key in _IN_FLIGHT:
            raise FilingSubmitInProgress("O envio deste rascunho já está em andamento.")
        _IN_FLIGHT[key] = attempt
    try:
        yield
    finally:
        with _IN_FLIGHT_LOCK:
            if _IN_FLIGHT.get(key) == attempt:
                del _IN_FLIGHT[key]


def _is_sending(tenant: str, draft_id: str) -> bool:
    with _IN_FLIGHT_LOCK:
        return (tenant, draft_id) in _IN_FLIGHT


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

    def mark_sending_ambiguous(
        self, tenant: str, job_id: str, *, actor: str, stale_before: float
    ) -> Mapping[str, object] | None: ...

    def touch_sending(self, tenant: str, job_id: str) -> bool: ...

    def filing_audit(self, tenant: str, job_id: str) -> Sequence[Mapping[str, object]]: ...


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
        stale_sending_seconds: float = STALE_SENDING_SECONDS,
        sending_heartbeat_seconds: float = SENDING_HEARTBEAT_SECONDS,
    ) -> None:
        self._store = store
        self._vault = vault
        self._adapters = dict(adapters)
        self._can_file = can_file
        self._clock = clock
        self._stale_sending_seconds = stale_sending_seconds
        self._sending_heartbeat_seconds = sending_heartbeat_seconds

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
    def _require_submit(adapter: FilingAdapter) -> None:
        if "submit" not in adapter.capabilities.modes:
            raise NotSupported("Neste portal o Jurisync só prepara o rascunho; o advogado protocola no próprio portal.")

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
        adapter = self._adapter(draft)
        self._require_submit(adapter)
        if self._job(draft_id, draft)["state"] not in ("ready", "confirmed"):
            raise InputError("O rascunho precisa estar pronto e com o envio ainda por iniciar.")
        self._verify(adapter, draft_id, draft)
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
        self._require_submit(self._adapter(draft))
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
        with _sending(draft.tenant, draft_id):
            return self._send(adapter, draft_id, draft, actor=actor, subject=subject, confirmation_ref=stored_ref)

    def _send(
        self,
        adapter: FilingAdapter,
        draft_id: str,
        draft: FilingDraft,
        *,
        actor: str,
        subject: str,
        confirmation_ref: str,
    ) -> FilingReceipt:
        self._store.transition_filing_job(
            draft.tenant,
            draft_id,
            "sending",
            actor=actor,
            confirmation_ref=confirmation_ref,
            permission_subject=subject,
            clock=self._clock,
        )
        try:
            with self._sending_heartbeat(draft.tenant, draft_id):
                answer = adapter.submit(draft_id, draft)
            receipt = FilingReceipt.model_validate(answer)
            if receipt.draft_id != draft_id:
                raise InputError("O recibo não corresponde ao rascunho.")
            self._record_receipt(draft_id, draft, actor, receipt)
        except FilingRejected:
            try:
                self._store.transition_filing_job(draft.tenant, draft_id, "failed", actor=actor)
            except (sqlite3.Error, ValueError) as save_error:
                # The job left sending meanwhile (declared stale elsewhere): it stays for the lawyer to reconcile.
                log.warning("could not record the filing refusal (%s)", type(save_error).__name__)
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

    @contextmanager
    def _sending_heartbeat(self, tenant: str, draft_id: str) -> Iterator[None]:
        """Touch the ``sending`` job periodically while the portal answers."""
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(self._sending_heartbeat_seconds):
                try:
                    if not self._store.touch_sending(tenant, draft_id):
                        return
                except sqlite3.Error as error:
                    log.warning("filing submit heartbeat failed (%s)", type(error).__name__)

        thread = threading.Thread(target=beat, name="filing-sending", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def _record_receipt(self, draft_id: str, draft: FilingDraft, actor: str, receipt: FilingReceipt) -> None:
        """Persist the receipt of this submit. If the job left ``sending`` meanwhile (another process declared it
        stale, and maybe the lawyer then attested it was not filed), the receipt is still positive evidence: it settles
        the job as a portal receipt, never discarded."""
        try:
            self._store.transition_filing_job(
                draft.tenant, draft_id, "submitted", actor=actor, receipt_ref=receipt.receipt_ref
            )
        except InputError:
            job = self._store.filing_job(draft.tenant, draft_id)
            if job is None or job["state"] not in ("ambiguous", "failed"):
                raise
            self._store.transition_filing_job(
                draft.tenant,
                draft_id,
                "submitted",
                actor=actor,
                receipt_ref=receipt.receipt_ref,
                reconciliation="portal_receipt",
            )
            log.warning("late filing receipt recorded after the submit was declared stale")

    def _released_as_not_submitted(self, tenant: str, draft_id: str) -> bool:
        return any(
            entry.get("event") == "failed" and entry.get("detail") == "human_not_submitted"
            for entry in self._store.filing_audit(tenant, draft_id)
        )

    def check_receipt(
        self, draft_id: str, draft: FilingDraft, *, subject: str
    ) -> FilingReceipt | Literal["not_submitted"] | None:
        """Look up a receipt and persist positive evidence for a sending, ambiguous or human-released job."""
        actor = self._authorize(draft, subject)
        job = self._unstick_sending(self._job(draft_id, draft), draft, actor)
        state = job["state"]
        if state == "failed":
            if not self._released_as_not_submitted(draft.tenant, draft_id):
                raise InputError("O envio deste rascunho não foi iniciado ou foi recusado.")
        elif state not in ("sending", "ambiguous", "submitted"):
            raise InputError("O envio deste rascunho não foi iniciado ou foi recusado.")
        receipt = self._adapter(draft).check_receipt(draft_id, draft)
        if receipt == "not_submitted":
            return receipt if state in ("ambiguous", "failed") else None
        if receipt is None:
            return None
        receipt = FilingReceipt.model_validate(receipt)
        if receipt.draft_id != draft_id or (state == "submitted" and receipt.receipt_ref != job["receipt_ref"]):
            raise InputError("O recibo não corresponde ao protocolo registrado.")
        if state != "submitted":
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

    def _unstick_sending(self, job: Mapping[str, object], draft: FilingDraft, actor: str) -> Mapping[str, object]:
        """Move a submit that never recorded its outcome (the worker died) from ``sending`` to ``ambiguous``."""
        updated = job["updated"]
        if (
            job["state"] != "sending"
            or not isinstance(updated, int | float)
            or _is_sending(draft.tenant, str(job["id"]))
        ):
            return job
        stale_before = self._clock() - self._stale_sending_seconds
        if updated > stale_before:
            return job
        moved = self._store.mark_sending_ambiguous(draft.tenant, str(job["id"]), actor=actor, stale_before=stale_before)
        if moved is not None:
            log.warning("filing submit without outcome moved to ambiguous")
            return moved
        return self._job(str(job["id"]), draft)

    def recover_stale_sending(self, draft_id: str, draft: FilingDraft, *, subject: str) -> str:
        """Release a job stuck in ``sending`` into ``ambiguous`` once the submit is surely no longer running.

        Returns the job's state. A recent ``sending`` stays as it is: the submit may still be in flight.
        """
        actor = self._authorize(draft, subject)
        return str(self._unstick_sending(self._job(draft_id, draft), draft, actor)["state"])
