"""Background preparation of filing drafts on top of ``LocalFilingStore``.

The runner keeps nothing that matters in memory: each job's state, lease, completed phases and events are in SQLite.
A run takes the job's lease (with its own fencing token), renews it from a heartbeat thread while the adapter works,
and records the outcome, which releases the lease in the same transaction. If the outcome cannot be recorded, the lease
is left to expire: ``recover`` then settles the job (see ``LocalFilingStore.recover_expired_leases``) and a
``preparing_failed`` job resumes from its completed phases without creating a second remote draft.

Worker and heartbeat threads run in a copy of the caller's context, so the office's credential scope
(``core.credentials``) reaches the adapter.
"""

import contextvars
import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from jurisync.core import calls
from jurisync.core.errors import JurisyncError, NotSupported
from jurisync.core.filing.juntada import JuntadaPreparation
from jurisync.core.filing.models import (
    AsyncPreparationAdapter,
    EventStatus,
    FilingInput,
    FilingIssue,
    FilingItemCount,
    FilingMode,
    FilingNeedsHuman,
    FilingProgress,
    FilingRejected,
    FilingState,
    FilingStatusSnapshot,
    JuntadaRequestSnapshot,
    NextAction,
    PreparationCancelled,
    RemoteDraftDeleter,
    StoredFilingInput,
)
from jurisync.core.filing.store import (
    Clock,
    FilingBusy,
    FilingJob,
    LeaseLost,
    LocalFilingStore,
    iso,
    issue,
    issue_from,
)

log = logging.getLogger(__name__)

POLL_AFTER_SECONDS = 5
_RUNNING_STATES = ("creating_remote", "preparing", "sending", "deleting")


def next_action(
    state: str,
    modes: Sequence[FilingMode],
    found: FilingIssue | None,
    *,
    running: bool,
    poll_after_seconds: int = POLL_AFTER_SECONDS,
) -> NextAction:
    """What the agent (or the lawyer) does next, from the job's state, the portal's modes and the recorded issue."""
    if state in _RUNNING_STATES or (state == "queued" and running):
        return NextAction(
            action="wait",
            poll_after_seconds=poll_after_seconds,
            owner="agent",
            reason="A operação está em andamento; consulte o status de novo.",
        )
    if state == "queued":
        return NextAction(action="resume", owner="agent", reason="O protocolo aguarda o início da preparação.")
    if state == "ready":
        if "submit" in modes:
            return NextAction(
                action="review_and_approve",
                owner="user",
                reason="Rascunho pronto no portal; o advogado revisa e aprova antes do envio.",
            )
        return NextAction(
            action="manual_protocol_in_portal",
            owner="user",
            reason="Rascunho pronto no portal; o advogado confere e protocola por lá.",
        )
    if state == "confirmed":
        return NextAction(
            action="review_and_approve",
            owner="agent",
            reason="Rascunho aprovado; envie com o token de confirmação antes que expire.",
        )
    if state in ("creation_ambiguous", "ambiguous"):
        return NextAction(
            action="reconcile_portal",
            owner="user",
            reason="Não se sabe o que o portal registrou; confira no portal antes de qualquer nova tentativa.",
        )
    if state == "needs_human":
        if found is not None and found.code == "filing_process_outside_portfolio":
            reason = found.next_step
        elif found is not None and found.details:
            reason = "O preparo parou por motivos identificados; siga o próximo passo de cada item de issue.details."
        else:
            reason = "O rascunho no portal precisa de conferência manual antes de retomar."
        return NextAction(
            action="manual_portal_fix",
            owner="user",
            reason=reason,
        )
    if state == "preparing_failed":
        if found is not None and found.code == "invalid_input":
            return NextAction(action="fix_input", owner="agent", reason="Corrija os dados do protocolo e crie outro.")
        owner = found.owner if found is not None and not found.retryable else "agent"
        return NextAction(
            action="resume", owner=owner, reason="A preparação parou; retomar reaproveita as fases concluídas."
        )
    if state == "failed":
        return NextAction(action="fix_input", owner="agent", reason="O portal recusou; corrija e crie outro rascunho.")
    return NextAction(action="done", owner="agent", reason="Nada mais a fazer neste protocolo.")


class _JobContext:
    """``PreparationContext`` of one run, fenced by its lease token."""

    def __init__(
        self,
        store: LocalFilingStore,
        job: FilingJob,
        stopping: threading.Event,
        lost: threading.Event,
        lease_seconds: float,
        clock: Clock | None,
    ) -> None:
        if job.lease_token is None:
            raise LeaseLost("A execução não recebeu o protocolo.")
        self._store = store
        self._tenant = job.tenant
        self._job_id = job.id
        self._token = job.lease_token
        self._stopping = stopping
        self._lost = lost
        self._lease_seconds = lease_seconds
        self._clock = clock
        self._remote = job.remote_draft_id
        self._locator = job.remote_draft_locator
        self._completed = dict(job.completed_phases)
        self._creating = False

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def token(self) -> str:
        return self._token

    @property
    def remote_draft_id(self) -> str | None:
        return self._remote

    @property
    def remote_draft_locator(self) -> str | None:
        if self._locator is None:
            return None
        return self._store.open_locator(self._tenant, self._job_id, self._locator)

    def _check(self) -> None:
        if self._lost.is_set():
            raise LeaseLost("Esta execução não detém mais o protocolo.")
        # Between reserving and binding the portal may be creating the draft: the bind must still be recorded.
        if self._stopping.is_set() and not self._creating:
            raise PreparationCancelled("A preparação foi interrompida.")

    def completed(self, phase: str) -> str | None:
        return self._completed.get(phase)

    def reserve_remote_creation(self) -> None:
        self._check()
        self._store.reserve_remote_creation(self._tenant, self._job_id, self._token, clock=self._clock)
        self._creating = True

    def bind_remote_draft(self, remote_draft_id: str, locator: str | None = None) -> None:
        self._creating = False
        job = self._store.bind_remote_draft(
            self._tenant, self._job_id, self._token, remote_draft_id, locator=locator, clock=self._clock
        )
        self._remote = remote_draft_id
        self._locator = job.remote_draft_locator

    def record_phase_done(self, phase: str, fingerprint: str) -> None:
        self._store.record_phase(self._tenant, self._job_id, self._token, phase, fingerprint, clock=self._clock)
        self._completed[phase] = fingerprint

    def emit_event(
        self,
        phase: str,
        code: str,
        *,
        item_ref: str | None = None,
        status: EventStatus = "ok",
        duration_ms: int | None = None,
        error_code: str | None = None,
    ) -> None:
        self._check()
        self._store.append_event(
            self._tenant,
            self._job_id,
            self._token,
            phase=phase,
            code=code,
            item_ref=item_ref,
            status=status,
            duration_ms=duration_ms,
            error_code=error_code,
            clock=self._clock,
        )

    def update_items(self, kind: str, *, done: int, total: int, failed: int = 0, needs_review: int = 0) -> None:
        self._check()
        count = FilingItemCount(done=done, total=total, failed=failed, needs_review=needs_review)
        self._store.update_progress(self._tenant, self._job_id, self._token, items={kind: count}, clock=self._clock)

    def heartbeat(self) -> None:
        self._check()
        self._store.renew_lease(self._tenant, self._job_id, self._token, self._lease_seconds, clock=self._clock)


@dataclass
class _Run:
    """One acquisition of a job by this runner: a preparation thread, or a deletion in the caller's thread."""

    job_id: str
    thread: threading.Thread | None
    done: threading.Event

    def alive(self) -> bool:
        return not self.done.is_set() or (self.thread is not None and self.thread.is_alive())


def _in_context(target: Callable[..., None], *args: object) -> Callable[[], None]:
    """``target(*args)`` in a copy of the current context (the caller's credential scope and call)."""
    context = contextvars.copy_context()
    return lambda: context.run(target, *args)


class FilingRunner:
    """Runs adapters' preparations in background threads, one per job, under fenced leases."""

    def __init__(
        self,
        store: LocalFilingStore,
        adapters: Mapping[str, AsyncPreparationAdapter],
        *,
        juntada_adapters: Mapping[str, JuntadaPreparation] | None = None,
        owner: str | None = None,
        lease_seconds: float = 120.0,
        heartbeat_seconds: float = 15.0,
        poll_after_seconds: int = POLL_AFTER_SECONDS,
        clock: Clock | None = None,
    ) -> None:
        if heartbeat_seconds >= lease_seconds:
            raise ValueError("The heartbeat must be shorter than the lease")
        self._store = store
        self._adapters = dict(adapters)
        self._juntada_adapters = dict(juntada_adapters or {})
        self.owner = owner or f"runner:{secrets.token_hex(6)}"
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._poll_after = poll_after_seconds
        self._clock = clock
        # By lease token: every acquisition, including a resumed run whose predecessor is still finishing.
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()

    def _now(self) -> float:
        return (self._clock or time.time)()

    def _adapter(self, spec: StoredFilingInput) -> AsyncPreparationAdapter:
        adapter = (
            self._juntada_adapters.get(spec.portal)
            if isinstance(spec, JuntadaRequestSnapshot)
            else self._adapters.get(spec.portal)
        )
        if adapter is None:
            raise NotSupported("Preparação de protocolo indisponível neste portal.")
        return adapter

    def running(self) -> int:
        """Runs of this runner still in progress."""
        with self._lock:
            return len(self._runs)

    def recover(self) -> list[tuple[str, str, str]]:
        """Settle the jobs whose run died. Call once at startup; ``status`` also does it for the job it reads."""
        recovered = self._store.recover_expired_leases(clock=self._clock)
        for _, job_id, state in recovered:
            log.warning("filing job %s recovered as %s", job_id, state)
        return recovered

    def enqueue(self, spec: FilingInput, *, idempotency_key: str, start: bool = True) -> FilingStatusSnapshot:
        """Queue the spec (idempotent per key) and, unless told otherwise, start preparing it."""
        adapter = self._adapter(spec)
        if spec.kind not in adapter.capabilities.kinds:
            raise NotSupported("Este tipo de protocolo ainda não é atendido neste portal.")
        job = self._store.create_or_get_job(spec, idempotency_key=idempotency_key, clock=self._clock)
        if start and job.state == "queued" and job.lease_token is None:
            try:
                return self._start(job.tenant, job.id, queued_only=True)
            except FilingBusy:
                pass  # A concurrent call may have already started the same idempotent job.
        return self.status(job.tenant, job.id)

    def start_or_resume(self, tenant: str, job_id: str) -> FilingStatusSnapshot:
        """Start a ``queued`` job or resume a ``preparing_failed`` one. ``creation_ambiguous`` and ``needs_human`` are
        refused until a person reconciles the portal."""
        return self._start(tenant, job_id, queued_only=False)

    def _start(self, tenant: str, job_id: str, *, queued_only: bool) -> FilingStatusSnapshot:
        spec = self._store.spec(tenant, job_id)
        adapter = self._adapter(spec)
        with self._lock:
            if self._stopping.is_set():
                raise FilingBusy("O executor de protocolos está encerrando.")
            job = self._store.start_preparation(
                tenant,
                job_id,
                self.owner,
                self._lease_seconds,
                phases=adapter.phases(spec),
                queued_only=queued_only,
                clock=self._clock,
            )
            token = str(job.lease_token)
            done = threading.Event()
            thread = threading.Thread(
                target=_in_context(self._work, job, adapter, spec, done), name=f"filing-{job_id[:8]}", daemon=True
            )
            self._runs[token] = _Run(job_id, thread, done)
            try:
                thread.start()
            except BaseException:
                # The job keeps its lease: it expires and the recovery settles the job.
                del self._runs[token]
                raise
        return self.status(tenant, job_id)

    def wait(self, job_id: str, timeout: float | None = None) -> bool:
        """Block until every run of the job in this runner ends. True if they ended (or none is running)."""
        with self._lock:
            runs = [run for run in self._runs.values() if run.job_id == job_id]
        deadline = None if timeout is None else time.monotonic() + timeout
        return all(run.done.wait(None if deadline is None else max(0.0, deadline - time.monotonic())) for run in runs)

    def _forget(self, token: str) -> None:
        with self._lock:
            self._runs.pop(token, None)

    def _work(
        self, job: FilingJob, adapter: AsyncPreparationAdapter, spec: StoredFilingInput, done: threading.Event
    ) -> None:
        tenant, job_id = job.tenant, job.id
        ref = calls.current() or job_id
        lost, beat_stop = threading.Event(), threading.Event()
        context = _JobContext(self._store, job, self._stopping, lost, self._lease_seconds, self._clock)
        beat = threading.Thread(
            target=_in_context(self._beat, tenant, job_id, context.token, beat_stop, lost), daemon=True
        )
        try:
            beat.start()
            adapter.prepare(spec, context)
            self._complete(tenant, job_id, context.token)
        except LeaseLost:
            log.warning("filing job %s lost its lease", job_id)
        except FilingNeedsHuman as error:
            self._settle(self._store.mark_needs_human, tenant, job_id, context.token, issue_from(error, ref=ref))
        except JurisyncError as error:
            self._settle(self._store.mark_preparing_failed, tenant, job_id, context.token, issue_from(error, ref=ref))
        except Exception as error:  # noqa: BLE001 - background job boundary: the job records it; the text may quote the portal
            log.warning("filing job %s failed unexpectedly (%s)", job_id, type(error).__name__)
            self._settle(self._store.mark_preparing_failed, tenant, job_id, context.token, issue_from(error, ref=ref))
        finally:
            # No lease release here: a recorded outcome already released it, and an unrecorded one must leave the
            # lease to expire so the recovery settles the job.
            beat_stop.set()
            if beat.is_alive():
                beat.join()
            self._forget(context.token)
            done.set()

    def _complete(self, tenant: str, job_id: str, token: str) -> None:
        """``ready`` when the draft is bound and every declared phase is done; otherwise an incomplete run."""
        current = self._store.require_job(tenant, job_id)
        if current.lease_token != token:
            raise LeaseLost("Esta execução não detém mais o protocolo.")
        if current.state == "preparing" and not current.pending_phases:
            self._store.mark_ready(tenant, job_id, token, clock=self._clock)
            return
        log.warning("filing job %s ended with %d pending phases", job_id, len(current.pending_phases))
        incomplete = issue("filing_incomplete", owner="support")
        self._settle(self._store.mark_preparing_failed, tenant, job_id, token, incomplete)

    def _settle(self, mark: Callable[..., FilingJob], tenant: str, job_id: str, token: str, found: FilingIssue) -> None:
        try:
            mark(tenant, job_id, token, found, clock=self._clock)
        except LeaseLost:
            log.warning("filing job %s lost its lease before recording the outcome", job_id)
        except sqlite3.Error as error:
            # The lease stays: it expires and the recovery records the interruption.
            log.warning("filing job %s could not record its outcome (%s)", job_id, type(error).__name__)

    def _beat(self, tenant: str, job_id: str, token: str, stop: threading.Event, lost: threading.Event) -> None:
        while not stop.wait(self._heartbeat_seconds):
            try:
                self._store.renew_lease(tenant, job_id, token, self._lease_seconds, clock=self._clock)
            except LeaseLost:
                lost.set()
                return
            except sqlite3.Error as error:
                log.warning("filing job %s heartbeat failed (%s)", job_id, type(error).__name__)

    def delete(self, tenant: str, job_id: str) -> FilingStatusSnapshot:
        """Delete the remote draft under an exclusive ``deleting`` state. Refused while a preparation, a submit or
        another deletion holds the job. A failure other than a definitive refusal leaves the job ``needs_human``."""
        spec = self._store.spec(tenant, job_id)
        adapter = self._adapter(spec)
        if not adapter.capabilities.supports_draft_delete or not isinstance(adapter, RemoteDraftDeleter):
            raise NotSupported("Este portal não permite excluir o rascunho por aqui.")
        done = threading.Event()
        with self._lock:
            if self._stopping.is_set():
                raise FilingBusy("O executor de protocolos está encerrando.")
            job = self._store.begin_delete(tenant, job_id, self.owner, self._lease_seconds, clock=self._clock)
            token = str(job.lease_token)
            self._runs[token] = _Run(job_id, None, done)
        lost, beat_stop = threading.Event(), threading.Event()
        beat = threading.Thread(target=_in_context(self._beat, tenant, job_id, token, beat_stop, lost), daemon=True)
        try:
            try:
                beat.start()
                self._remove_remote(adapter, spec, tenant, job_id, token, str(job.remote_draft_id))
            finally:
                beat_stop.set()
                if beat.is_alive():
                    beat.join()
            return self.status(tenant, job_id)
        finally:
            self._forget(token)
            done.set()

    def _remove_remote(
        self, adapter: RemoteDraftDeleter, spec: StoredFilingInput, tenant: str, job_id: str, token: str, remote: str
    ) -> None:
        try:
            adapter.delete_remote_draft(spec, remote)
        except FilingRejected:
            self._store.finish_delete(tenant, job_id, token, "refused", clock=self._clock)
            raise
        except BaseException:
            try:
                self._store.finish_delete(tenant, job_id, token, "uncertain", clock=self._clock)
            except (LeaseLost, sqlite3.Error) as error:
                # The lease expires and the recovery leaves the job needs_human.
                log.warning("filing job %s could not record the deletion outcome (%s)", job_id, type(error).__name__)
            raise
        self._store.finish_delete(tenant, job_id, token, "deleted", clock=self._clock)

    def status(self, tenant: str, job_id: str, *, since_seq: int = 0, event_limit: int = 20) -> FilingStatusSnapshot:
        """The job's state, progress, events after ``since_seq`` and the next action, without personal data."""
        now = self._now()
        job = self._store.require_job(tenant, job_id)
        if job.lease_until is not None and job.lease_until <= now:
            self.recover()
            job = self._store.require_job(tenant, job_id)
        events = self._store.events(tenant, job_id, since_seq=since_seq, limit=event_limit)
        adapter = self._adapters.get(job.portal)
        modes: Sequence[FilingMode] = adapter.capabilities.modes if adapter is not None else ("draft_only",)
        if (
            job.kind == "intermediaria"
            and "submit" in modes
            and job.portal in self._juntada_adapters
            and isinstance(self._store.spec(tenant, job_id), JuntadaRequestSnapshot)
        ):
            modes = ("draft_only",)
        progress = job.progress
        started, finished = progress.get("started_at"), progress.get("finished_at")
        elapsed = max(0.0, (finished or now) - started) if started else 0.0
        running = job.lease_until is not None and job.lease_until > now
        state: FilingState = job.state  # pyright: ignore[reportAssignmentType] - checked by the table's constraint
        return FilingStatusSnapshot(
            job_id=job.id,
            portal=job.portal,
            kind="inicial" if job.kind == "inicial" else "intermediaria",
            state=state,
            draft_hash=job.draft_hash,
            remote_draft_id=job.remote_draft_id,
            receipt_ref=job.receipt_ref,
            progress=FilingProgress(
                current_phase=progress.get("current_phase"),
                completed_phases=tuple(job.completed_phases),
                remaining_phases=tuple(progress.get("remaining_phases", ())),
                items={
                    kind: FilingItemCount.model_validate(count) for kind, count in progress.get("items", {}).items()
                },
                elapsed_seconds=round(float(elapsed), 1),
                heartbeat_at=iso(job.heartbeat_at) if job.heartbeat_at is not None else None,
            ),
            events=tuple(events),
            next_since_seq=events[-1].seq if events else max(since_seq, 0),
            issue=job.issue,
            next_action=next_action(job.state, modes, job.issue, running=running, poll_after_seconds=self._poll_after),
        )

    def shutdown(self, timeout: float = 10.0) -> bool:
        """Stop accepting runs, ask running adapters to stop at their next callback and wait for them.

        Interrupted jobs end ``preparing_failed`` (resumable). True if every run ended within ``timeout``.
        """
        with self._lock:
            self._stopping.set()
            runs = list(self._runs.values())
        deadline = time.monotonic() + timeout
        for run in runs:
            run.done.wait(max(0.0, deadline - time.monotonic()))
            if run.thread is not None:
                run.thread.join(max(0.0, deadline - time.monotonic()))
        return not any(run.alive() for run in runs)
