"""Background preparation of filing drafts on top of ``LocalFilingStore``.

The runner keeps nothing that matters in memory: each job's state, lease, completed phases and events are in SQLite.
A run takes the job's lease, renews it from a heartbeat thread while the adapter works, and records the outcome. If the
process dies, the lease expires and ``recover`` settles the job (see ``LocalFilingStore.recover_expired_leases``); a
``preparing_failed`` job resumes from its completed phases without creating a second remote draft.
"""

import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from jurisync.core.errors import JurisyncError, NotSupported
from jurisync.core.filing.models import (
    AsyncPreparationAdapter,
    EventStatus,
    FilingIssue,
    FilingItemCount,
    FilingMode,
    FilingNeedsHuman,
    FilingProgress,
    FilingSpec,
    FilingStatusSnapshot,
    NextAction,
    PreparationCancelled,
    RemoteDraftDeleter,
)
from jurisync.core.filing.store import (
    Clock,
    FilingBusy,
    FilingJob,
    LeaseLost,
    LocalFilingStore,
    iso,
    issue_from,
)

log = logging.getLogger(__name__)

POLL_AFTER_SECONDS = 5
_RUNNING_STATES = ("creating_remote", "preparing", "sending")


def _action(*, action: str, owner: str, why: str, poll_after_seconds: int | None = None) -> NextAction:
    # A dict, not keywords: ``reason`` here is text for the agent, never an error code.
    return NextAction.model_validate(
        {"action": action, "owner": owner, "reason": why, "poll_after_seconds": poll_after_seconds}
    )


def next_action(
    state: str,
    modes: Sequence[FilingMode],
    issue: FilingIssue | None,
    *,
    running: bool,
    poll_after_seconds: int = POLL_AFTER_SECONDS,
) -> NextAction:
    """What the agent (or the lawyer) does next, from the job's state, the portal's modes and the recorded issue."""
    if state in _RUNNING_STATES or (state == "queued" and running):
        return _action(
            action="wait",
            poll_after_seconds=poll_after_seconds,
            owner="agent",
            why="A operação está em andamento; consulte o status de novo.",
        )
    if state == "queued":
        return _action(action="resume", owner="agent", why="O protocolo aguarda o início da preparação.")
    if state == "ready":
        if "submit" in modes:
            return _action(
                action="review_and_approve",
                owner="user",
                why="Rascunho pronto no portal; o advogado revisa e aprova antes do envio.",
            )
        return _action(
            action="manual_protocol_in_portal",
            owner="user",
            why="Rascunho pronto no portal; o advogado confere e protocola por lá.",
        )
    if state == "confirmed":
        return _action(
            action="review_and_approve",
            owner="agent",
            why="Rascunho aprovado; envie com o token de confirmação antes que expire.",
        )
    if state in ("creation_ambiguous", "ambiguous"):
        return _action(
            action="reconcile_portal",
            owner="user",
            why="Não se sabe o que o portal registrou; confira no portal antes de qualquer nova tentativa.",
        )
    if state == "needs_human":
        return _action(
            action="manual_portal_fix",
            owner="user",
            why="O rascunho no portal precisa de correção manual antes de retomar.",
        )
    if state == "preparing_failed":
        if issue is not None and issue.code == "invalid_input":
            return _action(action="fix_input", owner="agent", why="Corrija os dados do protocolo e crie outro.")
        owner = issue.owner if issue is not None and not issue.retryable else "agent"
        return _action(action="resume", owner=owner, why="A preparação parou; retomar reaproveita as fases concluídas.")
    if state == "failed":
        return _action(action="fix_input", owner="agent", why="O portal recusou; corrija e crie outro rascunho.")
    return _action(action="done", owner="agent", why="Nada mais a fazer neste protocolo.")


class _JobContext:
    """``PreparationContext`` of one run, bound to the job's lease."""

    def __init__(
        self,
        store: LocalFilingStore,
        job: FilingJob,
        owner: str,
        stopping: threading.Event,
        lost: threading.Event,
        lease_seconds: float,
        clock: Clock | None,
    ) -> None:
        self._store = store
        self._tenant = job.tenant
        self._job_id = job.id
        self._owner = owner
        self._stopping = stopping
        self._lost = lost
        self._lease_seconds = lease_seconds
        self._clock = clock
        self._remote = job.remote_draft_id
        self._completed = dict(job.completed_phases)
        self._creating = False

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def remote_draft_id(self) -> str | None:
        return self._remote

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
        self._store.reserve_remote_creation(self._tenant, self._job_id, self._owner, clock=self._clock)
        self._creating = True

    def bind_remote_draft(self, remote_draft_id: str) -> None:
        self._store.bind_remote_draft(self._tenant, self._job_id, self._owner, remote_draft_id, clock=self._clock)
        self._remote = remote_draft_id
        self._creating = False

    def record_phase_done(self, phase: str, fingerprint: str) -> None:
        self._store.record_phase(self._tenant, self._job_id, self._owner, phase, fingerprint, clock=self._clock)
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
            owner=self._owner,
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
        self._store.update_progress(self._tenant, self._job_id, self._owner, items={kind: count}, clock=self._clock)

    def heartbeat(self) -> None:
        self._check()
        self._store.renew_lease(self._tenant, self._job_id, self._owner, self._lease_seconds, clock=self._clock)


@dataclass
class _Run:
    thread: threading.Thread
    done: threading.Event


class FilingRunner:
    """Runs adapters' preparations in background threads, one per job, under durable leases."""

    def __init__(
        self,
        store: LocalFilingStore,
        adapters: Mapping[str, AsyncPreparationAdapter],
        *,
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
        self.owner = owner or f"runner:{secrets.token_hex(6)}"
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._poll_after = poll_after_seconds
        self._clock = clock
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()

    def _now(self) -> float:
        return (self._clock or time.time)()

    def _adapter(self, portal: str) -> AsyncPreparationAdapter:
        if (adapter := self._adapters.get(portal)) is None:
            raise NotSupported("Preparação de protocolo indisponível neste portal.")
        return adapter

    def recover(self) -> list[tuple[str, str, str]]:
        """Settle the jobs whose worker died. Call once at startup; ``status`` also does it for the job it reads."""
        recovered = self._store.recover_expired_leases(clock=self._clock)
        for _, job_id, state in recovered:
            log.warning("filing job %s recovered as %s", job_id, state)
        return recovered

    def enqueue(self, spec: FilingSpec, *, idempotency_key: str, start: bool = True) -> FilingStatusSnapshot:
        """Queue the spec (idempotent per key) and, unless told otherwise, start preparing it."""
        adapter = self._adapter(spec.portal)
        if spec.kind not in adapter.capabilities.kinds:
            raise NotSupported("Este tipo de protocolo ainda não é atendido neste portal.")
        job = self._store.create_or_get_job(spec, idempotency_key=idempotency_key, clock=self._clock)
        if start and job.state == "queued" and job.lease_owner is None:
            return self.start_or_resume(job.tenant, job.id)
        return self.status(job.tenant, job.id)

    def start_or_resume(self, tenant: str, job_id: str) -> FilingStatusSnapshot:
        """Start a ``queued`` job or resume a ``preparing_failed`` one. ``creation_ambiguous`` and ``needs_human`` are
        refused until a person reconciles the portal."""
        if self._stopping.is_set():
            raise FilingBusy("O executor de protocolos está encerrando.")
        job = self._store.require_job(tenant, job_id)
        adapter = self._adapter(job.portal)
        spec = self._store.spec(tenant, job_id)
        with self._lock:
            current = self._runs.get(job_id)
            if current is not None and current.thread.is_alive():
                return self.status(tenant, job_id)
            job = self._store.start_preparation(
                tenant, job_id, self.owner, self._lease_seconds, phases=adapter.phases(spec), clock=self._clock
            )
            done = threading.Event()
            thread = threading.Thread(
                target=self._work,
                args=(job, adapter, spec, done),
                name=f"filing-{job_id[:8]}",
                daemon=True,
            )
            self._runs[job_id] = _Run(thread, done)
            thread.start()
        return self.status(tenant, job_id)

    def wait(self, job_id: str, timeout: float | None = None) -> bool:
        """Block until the job's run in this runner ends. True if it ended (or none is running)."""
        with self._lock:
            run = self._runs.get(job_id)
        return run is None or run.done.wait(timeout)

    def _work(self, job: FilingJob, adapter: AsyncPreparationAdapter, spec: FilingSpec, done: threading.Event) -> None:
        tenant, job_id = job.tenant, job.id
        lost, beat_stop = threading.Event(), threading.Event()
        beat = threading.Thread(target=self._beat, args=(tenant, job_id, beat_stop, lost), daemon=True)
        beat.start()
        context = _JobContext(self._store, job, self.owner, self._stopping, lost, self._lease_seconds, self._clock)
        try:
            adapter.prepare(spec, context)
            current = self._store.require_job(tenant, job_id)
            if current.state == "preparing":
                self._store.mark_ready(tenant, job_id, self.owner, clock=self._clock)
            else:
                incomplete = FilingIssue(
                    code="filing_incomplete",
                    retryable=False,
                    owner="support",
                    next_step="não repita; a preparação terminou sem rascunho no portal. Acione o suporte.",
                )
                self._settle(self._store.mark_preparing_failed, tenant, job_id, incomplete)
        except LeaseLost:
            log.warning("filing job %s lost its lease", job_id)
        except FilingNeedsHuman as error:
            self._settle(self._store.mark_needs_human, tenant, job_id, issue_from(error))
        except JurisyncError as error:
            self._settle(self._store.mark_preparing_failed, tenant, job_id, issue_from(error))
        except Exception as error:  # noqa: BLE001 - background job boundary: the job records it; the text may quote the portal
            log.warning("filing job %s failed unexpectedly (%s)", job_id, type(error).__name__)
            self._settle(self._store.mark_preparing_failed, tenant, job_id, issue_from(error))
        finally:
            beat_stop.set()
            beat.join()
            try:
                self._store.release_lease(tenant, job_id, self.owner)
            except sqlite3.Error as error:
                log.warning("filing job %s could not release its lease (%s)", job_id, type(error).__name__)
            done.set()

    def _settle(self, mark, tenant: str, job_id: str, issue: FilingIssue) -> None:
        try:
            mark(tenant, job_id, self.owner, issue, clock=self._clock)
        except LeaseLost:
            log.warning("filing job %s lost its lease before recording the outcome", job_id)
        except sqlite3.Error as error:
            # The lease expires and the recovery records the interruption instead.
            log.warning("filing job %s could not record its outcome (%s)", job_id, type(error).__name__)

    def _beat(self, tenant: str, job_id: str, stop: threading.Event, lost: threading.Event) -> None:
        while not stop.wait(self._heartbeat_seconds):
            try:
                self._store.renew_lease(tenant, job_id, self.owner, self._lease_seconds, clock=self._clock)
            except LeaseLost:
                lost.set()
                return
            except sqlite3.Error as error:
                log.warning("filing job %s heartbeat failed (%s)", job_id, type(error).__name__)

    def delete(self, tenant: str, job_id: str) -> FilingStatusSnapshot:
        """Delete the remote draft. Refused while a preparation holds it, and vice versa."""
        job = self._store.require_job(tenant, job_id)
        adapter = self._adapter(job.portal)
        if not adapter.capabilities.supports_draft_delete or not isinstance(adapter, RemoteDraftDeleter):
            raise NotSupported("Este portal não permite excluir o rascunho por aqui.")
        job = self._store.begin_delete(tenant, job_id, self.owner, self._lease_seconds, clock=self._clock)
        try:
            adapter.delete_remote_draft(self._store.spec(tenant, job_id), str(job.remote_draft_id))
        except BaseException:
            self._store.abort_delete(tenant, job_id, self.owner)
            raise
        self._store.mark_deleted(tenant, job_id, self.owner, clock=self._clock)
        return self.status(tenant, job_id)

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
        progress = job.progress
        started, finished = progress.get("started_at"), progress.get("finished_at")
        elapsed = max(0.0, (finished or now) - started) if started else 0.0
        running = job.lease_until is not None and job.lease_until > now
        return FilingStatusSnapshot(
            job_id=job.id,
            portal=job.portal,
            kind="inicial" if job.kind == "inicial" else "intermediaria",
            state=job.state,  # pyright: ignore[reportArgumentType] - checked by the table's constraint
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
        self._stopping.set()
        deadline = time.monotonic() + timeout
        with self._lock:
            runs = list(self._runs.values())
        for run in runs:
            run.thread.join(max(0.0, deadline - time.monotonic()))
        return not any(run.thread.is_alive() for run in runs)
