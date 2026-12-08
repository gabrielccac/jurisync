"""Durable state of background filing preparation, in one SQLite file per installation.

Each job is a snapshot of the reviewed spec plus a small state machine. Every transition that matters to the portal is
committed (WAL, ``synchronous = full``) before the caller acts on it: the job enters ``creating_remote`` before the
portal is asked to create a draft and records the draft's ID the moment it returns. A worker holds the job through a
lease it renews; a crashed worker's lease expires and ``recover_expired_leases`` moves the job to a state that says what
is known: ``creation_ambiguous`` (a draft may exist), ``preparing_failed`` (resumable) or ``ambiguous`` (a submit may
have gone through).

Rows hold no personal data: the user is an opaque reference, the idempotency key a digest, and events only slugs,
counts and item references such as ``doc-01``. Only ``filing_snapshots`` keeps the spec, which the resume needs.
"""

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import TypeAdapter, ValidationError

from jurisync.core.errors import InputError, NotFound, PortalError
from jurisync.core.filing.models import (
    FILING_STATES,
    EventStatus,
    FilingAmbiguous,
    FilingDraft,
    FilingEvent,
    FilingIssue,
    FilingItemCount,
    FilingNeedsHuman,
    FilingSpec,
    Fingerprint,
    InitialFilingDraft,
    Owner,
    PreparationCancelled,
    RemoteDraftId,
    Slug,
)

Clock = Callable[[], float]
# Events kept per job; older ones are dropped. The audit keeps every transition.
MAX_EVENTS_PER_JOB = 500
MAX_EVENT_PAGE = 100
_ACTOR = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,79}$")
_STATE_LIST = ", ".join(f"'{state}'" for state in FILING_STATES)
_IN_FLIGHT = ("creating_remote", "preparing", "sending")
# What an expired lease means for each in-flight state.
# A ``queued`` job only holds a lease while a run has taken it, before it reserves the remote creation.
_EXPIRED = {
    "queued": "preparing_failed",
    "creating_remote": "creation_ambiguous",
    "preparing": "preparing_failed",
    "sending": "ambiguous",
}
_DELETABLE = ("ready", "confirmed", "preparing_failed", "needs_human", "failed")

SCHEMA = f"""
create table if not exists filing_jobs (
    id text primary key check (length(id) = 32),
    tenant text not null,
    user text not null,
    portal text not null,
    kind text not null check (kind in ('intermediaria', 'inicial')),
    idempotency_key text not null,
    state text not null check (state in ({_STATE_LIST})),
    draft_hash text not null,
    remote_draft_id text,
    receipt_ref text,
    lease_owner text,
    lease_until real,
    heartbeat_at real,
    progress_json text not null default '{{}}',
    issue_json text,
    completed_phases_json text not null default '{{}}',
    created real not null,
    updated real not null,
    unique (tenant, idempotency_key)
);
create unique index if not exists filing_jobs_active_remote on filing_jobs (tenant, portal, remote_draft_id)
    where remote_draft_id is not null and state not in ('deleted', 'failed');
create index if not exists filing_jobs_by_lease on filing_jobs (lease_until) where lease_until is not null;
create table if not exists filing_snapshots (
    job_id text primary key references filing_jobs(id),
    tenant text not null,
    payload_json text not null
);
create trigger if not exists filing_snapshots_no_update before update on filing_snapshots
begin
    select raise(abort, 'filing snapshots are immutable');
end;
create trigger if not exists filing_snapshots_no_delete before delete on filing_snapshots
begin
    select raise(abort, 'filing snapshots are immutable');
end;
create table if not exists filing_events (
    id integer primary key autoincrement,
    job_id text not null references filing_jobs(id),
    seq integer not null,
    at real not null,
    phase text not null,
    code text not null,
    item_ref text,
    status text not null check (status in ('ok', 'skipped', 'failed', 'warning')),
    duration_ms integer,
    error_code text,
    unique (job_id, seq)
);
create table if not exists filing_audit (
    id integer primary key autoincrement check (id > 0),
    job_id text not null references filing_jobs(id),
    event text not null,
    actor text not null,
    at real not null,
    detail text not null
);
create index if not exists filing_audit_by_job on filing_audit (job_id, id);
create trigger if not exists filing_audit_no_update before update on filing_audit
begin
    select raise(abort, 'filing audit is append-only');
end;
create trigger if not exists filing_audit_no_delete before delete on filing_audit
begin
    select raise(abort, 'filing audit is append-only');
end;
create trigger if not exists filing_audit_no_replace before insert on filing_audit
when exists (select 1 from filing_audit where id = new.id)
begin
    select raise(abort, 'filing audit is append-only');
end;
create table if not exists remote_draft_locks (
    tenant text not null,
    portal text not null,
    remote_draft_id text not null,
    holder text not null,
    lease_until real not null,
    primary key (tenant, portal, remote_draft_id)
);
"""


class FilingBusy(PortalError):
    """Another worker holds the job or the remote draft (a preparation, a deletion)."""

    code = "busy"
    retryable = True
    next_step = "aguarde a operação em curso neste rascunho terminar e consulte o status antes de repetir."


class LeaseLost(PreparationCancelled):
    """This worker no longer holds the job: another took it over or the recovery released it."""

    code = "filing_lease_lost"
    next_step = "consulte o status do protocolo; outra execução assumiu ou a preparação foi interrompida."


def actor_ref(tenant: str, user: str) -> str:
    """An opaque, stable reference to the user who asked for the filing."""
    return hashlib.sha256(f"filing-actor:{tenant}:{user}".encode()).hexdigest()[:32]


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


def issue_from(error: BaseException, *, ref: str | None = None) -> FilingIssue:
    """The stable code, owner and next step of a failure. The message is never kept: it may quote the portal."""
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
        return FilingIssue(
            code="unexpected",
            retryable=False,
            owner="support",
            next_step="não repita; acione o suporte do Jurisync com a referência.",
            ref=ref,
        )
    actor = getattr(error, "actor", "agent")
    owner: Owner = "agent" if actor == "agent" else "user" if actor == "user" else "support"
    return FilingIssue(
        code=code,
        retryable=bool(getattr(error, "retryable", False)),
        owner=owner,
        next_step=str(getattr(error, "next_step", "") or "consulte o status do protocolo."),
        ref=ref,
    )


@dataclass(frozen=True)
class FilingJob:
    id: str
    tenant: str
    user: str
    portal: str
    kind: str
    state: str
    draft_hash: str
    remote_draft_id: str | None
    receipt_ref: str | None
    lease_owner: str | None
    lease_until: float | None
    heartbeat_at: float | None
    progress: dict[str, Any]
    issue: FilingIssue | None
    completed_phases: dict[str, str]
    created: float
    updated: float

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "FilingJob":
        issue = row["issue_json"]
        return cls(
            id=row["id"],
            tenant=row["tenant"],
            user=row["user"],
            portal=row["portal"],
            kind=row["kind"],
            state=row["state"],
            draft_hash=row["draft_hash"],
            remote_draft_id=row["remote_draft_id"],
            receipt_ref=row["receipt_ref"],
            lease_owner=row["lease_owner"],
            lease_until=row["lease_until"],
            heartbeat_at=row["heartbeat_at"],
            progress=json.loads(row["progress_json"]),
            issue=FilingIssue.model_validate_json(issue) if issue else None,
            completed_phases=json.loads(row["completed_phases_json"]),
            created=row["created"],
            updated=row["updated"],
        )


_SLUG = TypeAdapter(Slug)
_FINGERPRINT = TypeAdapter(Fingerprint)
_REMOTE_ID = TypeAdapter(RemoteDraftId)


def _check(adapter: TypeAdapter[str], value: object, what: str) -> str:
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError:
        raise InputError(f"{what} inválido.") from None


def _check_actor(actor: str) -> str:
    if not isinstance(actor, str) or not _ACTOR.fullmatch(actor):
        raise InputError("Identificador de execução inválido.")
    return actor


class LocalFilingStore:
    """Jobs, snapshots, events, audit and remote-draft locks. Thread-safe: one connection behind a lock."""

    def __init__(self, path: str | Path, *, clock: Clock = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._clock = clock
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("pragma busy_timeout = 5000")
        self._db.execute("pragma journal_mode = wal")
        self._db.execute("pragma synchronous = normal")
        self._db.execute("pragma foreign_keys = on")
        self._lock = threading.RLock()
        with self._db:
            self._db.executescript("begin immediate;\n" + SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One immediate transaction, synced to disk before the caller acts on its result."""
        with self._lock:
            self._db.execute("pragma synchronous = full")
            try:
                with self._db:
                    self._db.execute("begin immediate")
                    yield self._db
            finally:
                self._db.execute("pragma synchronous = normal")

    def _read(self, sql: str, *args: object) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _now(self, clock: Clock | None) -> float:
        return (clock or self._clock)()

    # Rows

    @staticmethod
    def _row(db: sqlite3.Connection, tenant: str, job_id: str) -> sqlite3.Row:
        row = db.execute("select * from filing_jobs where tenant = ? and id = ?", (tenant, job_id)).fetchone()
        if row is None:
            raise NotFound("Protocolo não encontrado.")
        return row

    @staticmethod
    def _owned(db: sqlite3.Connection, tenant: str, job_id: str, owner: str) -> sqlite3.Row:
        row = LocalFilingStore._row(db, tenant, job_id)
        if row["lease_owner"] != owner:
            raise LeaseLost("Esta execução não detém mais o protocolo.")
        return row

    @staticmethod
    def _audit(db: sqlite3.Connection, job_id: str, event: str, actor: str, at: float, detail: str = "") -> None:
        db.execute(
            "insert into filing_audit (job_id, event, actor, at, detail) values (?, ?, ?, ?, ?)",
            (job_id, event, actor, at, detail),
        )

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        job_id: str,
        at: float,
        phase: str,
        code: str,
        *,
        item_ref: str | None = None,
        status: EventStatus = "ok",
        duration_ms: int | None = None,
        error_code: str | None = None,
    ) -> int:
        last = db.execute("select coalesce(max(seq), 0) from filing_events where job_id = ?", (job_id,)).fetchone()[0]
        try:
            event = FilingEvent(
                seq=last + 1,
                at=iso(at),
                phase=phase,
                code=code,
                item_ref=item_ref,
                status=status,
                duration_ms=duration_ms,
                error_code=error_code,
            )
        except ValidationError:
            raise InputError("Evento de protocolo inválido: use códigos e referências opacas.") from None
        db.execute(
            "insert into filing_events (job_id, seq, at, phase, code, item_ref, status, duration_ms, error_code) "
            "values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, event.seq, at, phase, code, item_ref, status, duration_ms, error_code),
        )
        db.execute("delete from filing_events where job_id = ? and seq <= ?", (job_id, event.seq - MAX_EVENTS_PER_JOB))
        return event.seq

    @staticmethod
    def _update(db: sqlite3.Connection, job_id: str, at: float, **values: object) -> FilingJob:
        columns = ", ".join(f"{name} = ?" for name in values)
        row = db.execute(
            f"update filing_jobs set {columns}, updated = ? where id = ? returning *",
            (*values.values(), at, job_id),
        ).fetchone()
        return FilingJob.from_row(row)

    @staticmethod
    def _progress(row: sqlite3.Row, **changes: object) -> str:
        progress = json.loads(row["progress_json"])
        progress.update(changes)
        return json.dumps(progress, separators=(",", ":"))

    # Remote draft locks

    @staticmethod
    def _lock_remote(
        db: sqlite3.Connection, tenant: str, portal: str, remote_draft_id: str, holder: str, until: float, now: float
    ) -> None:
        current = db.execute(
            "select holder, lease_until from remote_draft_locks where tenant = ? and portal = ? and remote_draft_id = ?",
            (tenant, portal, remote_draft_id),
        ).fetchone()
        if current is not None and current["holder"] != holder and current["lease_until"] > now:
            raise FilingBusy("O rascunho no portal está em uso por outra operação.")
        db.execute(
            "insert into remote_draft_locks (tenant, portal, remote_draft_id, holder, lease_until) "
            "values (?, ?, ?, ?, ?) on conflict (tenant, portal, remote_draft_id) "
            "do update set holder = excluded.holder, lease_until = excluded.lease_until",
            (tenant, portal, remote_draft_id, holder, until),
        )

    @staticmethod
    def _unlock_remote(db: sqlite3.Connection, tenant: str, portal: str, remote_draft_id: str, holder: str) -> None:
        db.execute(
            "delete from remote_draft_locks where tenant = ? and portal = ? and remote_draft_id = ? and holder = ?",
            (tenant, portal, remote_draft_id, holder),
        )

    def acquire_remote_lock(
        self,
        tenant: str,
        portal: str,
        remote_draft_id: str,
        holder: str,
        ttl_seconds: float,
        *,
        clock: Clock | None = None,
    ) -> None:
        """Hold the remote draft exclusively until the TTL passes or ``release_remote_lock``."""
        _check(_REMOTE_ID, remote_draft_id, "ID do rascunho no portal")
        _check_actor(holder)
        now = self._now(clock)
        with self._write() as db:
            self._lock_remote(db, tenant, portal, remote_draft_id, holder, now + ttl_seconds, now)

    def release_remote_lock(self, tenant: str, portal: str, remote_draft_id: str, holder: str) -> None:
        with self._write() as db:
            self._unlock_remote(db, tenant, portal, remote_draft_id, holder)

    def remote_lock_holder(self, tenant: str, portal: str, remote_draft_id: str) -> str | None:
        rows = self._read(
            "select holder from remote_draft_locks where tenant = ? and portal = ? and remote_draft_id = ?",
            tenant,
            portal,
            remote_draft_id,
        )
        return rows[0]["holder"] if rows else None

    # Jobs and snapshots

    def create_or_get_job(self, spec: FilingSpec, *, idempotency_key: str, clock: Clock | None = None) -> FilingJob:
        """Queue the spec once per office and key. Reusing a key for other content, portal or kind is refused."""
        if not idempotency_key:
            raise InputError("Informe a chave de idempotência.")
        key = hashlib.sha256(f"{spec.tenant}:{idempotency_key}".encode()).hexdigest()
        user = actor_ref(spec.tenant, spec.user)
        now = self._now(clock)
        with self._write() as db:
            row = db.execute(
                "select * from filing_jobs where tenant = ? and idempotency_key = ?", (spec.tenant, key)
            ).fetchone()
            if row is not None:
                if (row["portal"], row["kind"], row["draft_hash"], row["user"]) != (
                    spec.portal,
                    spec.kind,
                    spec.draft_hash,
                    user,
                ):
                    raise InputError("A chave de idempotência já está vinculada a outro conteúdo.")
                return FilingJob.from_row(row)
            job_id = secrets.token_hex(16)
            row = db.execute(
                "insert into filing_jobs (id, tenant, user, portal, kind, idempotency_key, state, draft_hash, "
                "progress_json, created, updated) values (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?) returning *",
                (
                    job_id,
                    spec.tenant,
                    user,
                    spec.portal,
                    spec.kind,
                    key,
                    spec.draft_hash,
                    json.dumps({"started_at": None, "finished_at": None}),
                    now,
                    now,
                ),
            ).fetchone()
            db.execute(
                "insert into filing_snapshots (job_id, tenant, payload_json) values (?, ?, ?)",
                (job_id, spec.tenant, spec.model_dump_json()),
            )
            self._audit(db, job_id, "queued", user, now)
            self._event(db, job_id, now, "lifecycle", "queued")
            return FilingJob.from_row(row)

    def job(self, tenant: str, job_id: str) -> FilingJob | None:
        rows = self._read("select * from filing_jobs where tenant = ? and id = ?", tenant, job_id)
        return FilingJob.from_row(rows[0]) if rows else None

    def require_job(self, tenant: str, job_id: str) -> FilingJob:
        if (job := self.job(tenant, job_id)) is None:
            raise NotFound("Protocolo não encontrado.")
        return job

    def spec(self, tenant: str, job_id: str) -> FilingSpec:
        rows = self._read(
            "select s.payload_json, j.kind from filing_snapshots s join filing_jobs j on j.id = s.job_id "
            "where s.tenant = ? and s.job_id = ?",
            tenant,
            job_id,
        )
        if not rows:
            raise NotFound("Protocolo não encontrado.")
        model = InitialFilingDraft if rows[0]["kind"] == "inicial" else FilingDraft
        return model.model_validate_json(rows[0]["payload_json"])

    def events(self, tenant: str, job_id: str, *, since_seq: int = 0, limit: int = 20) -> list[FilingEvent]:
        limit = max(1, min(limit, MAX_EVENT_PAGE))
        rows = self._read(
            "select e.* from filing_events e join filing_jobs j on j.id = e.job_id "
            "where j.tenant = ? and e.job_id = ? and e.seq > ? order by e.seq limit ?",
            tenant,
            job_id,
            max(since_seq, 0),
            limit,
        )
        return [
            FilingEvent(
                seq=row["seq"],
                at=iso(row["at"]),
                phase=row["phase"],
                code=row["code"],
                item_ref=row["item_ref"],
                status=row["status"],
                duration_ms=row["duration_ms"],
                error_code=row["error_code"],
            )
            for row in rows
        ]

    def audit(self, tenant: str, job_id: str) -> list[dict[str, Any]]:
        rows = self._read(
            "select a.* from filing_audit a join filing_jobs j on j.id = a.job_id "
            "where j.tenant = ? and a.job_id = ? order by a.id",
            tenant,
            job_id,
        )
        return [dict(row) for row in rows]

    # Leases

    def acquire_lease(
        self, tenant: str, job_id: str, owner: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Hold the job. A live lease of another owner, or an expired one still in flight, is refused."""
        _check_actor(owner)
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["lease_owner"] not in (None, owner) and (row["lease_until"] > now or row["state"] in _IN_FLIGHT):
                raise FilingBusy("Outra execução detém este protocolo.")
            return self._update(db, job_id, now, lease_owner=owner, lease_until=now + ttl_seconds, heartbeat_at=now)

    def renew_lease(
        self, tenant: str, job_id: str, owner: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Extend the lease, and the remote draft's lock with it. ``LeaseLost`` if another owner or the recovery took it."""
        now = self._now(clock)
        with self._write() as db:
            row = self._owned(db, tenant, job_id, owner)
            until = now + ttl_seconds
            if row["remote_draft_id"] is not None and row["state"] in _IN_FLIGHT:
                self._lock_remote(db, tenant, row["portal"], row["remote_draft_id"], f"job:{job_id}", until, now)
            return self._update(
                db,
                job_id,
                now,
                lease_until=until,
                heartbeat_at=now,
                progress_json=self._progress(row, heartbeat_at=now),
            )

    def release_lease(self, tenant: str, job_id: str, owner: str) -> bool:
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["lease_owner"] != owner:
                return False
            if row["remote_draft_id"] is not None:
                self._unlock_remote(db, tenant, row["portal"], row["remote_draft_id"], f"job:{job_id}")
            db.execute("update filing_jobs set lease_owner = null, lease_until = null where id = ?", (job_id,))
            return True

    # Preparation

    def start_preparation(
        self,
        tenant: str,
        job_id: str,
        owner: str,
        ttl_seconds: float,
        *,
        phases: Sequence[str] = (),
        clock: Clock | None = None,
    ) -> FilingJob:
        """Take a ``queued`` or ``preparing_failed`` job for a (new) run. A bound draft resumes in ``preparing``."""
        _check_actor(owner)
        planned = [_check(_SLUG, phase, "Fase") for phase in phases]
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            state = row["state"]
            if state == "creation_ambiguous":
                raise InputError(
                    "Não se sabe se o rascunho foi criado no portal.",
                    code="filing_creation_ambiguous",
                    next_step="não retome; confira no portal e vincule o rascunho existente ou descarte a tentativa.",
                    actor="user",
                )
            if state == "needs_human":
                raise FilingNeedsHuman("O rascunho no portal precisa de correção manual antes de retomar.")
            live = row["lease_until"] is not None and row["lease_until"] > now
            if state in _IN_FLIGHT or (live and row["lease_owner"] != owner):
                raise FilingBusy("A preparação deste protocolo já está em andamento.")
            if state not in ("queued", "preparing_failed"):
                raise InputError("Este protocolo não está aguardando preparação.")
            until = now + ttl_seconds
            remote = row["remote_draft_id"]
            if remote is not None:
                self._lock_remote(db, tenant, row["portal"], remote, f"job:{job_id}", until, now)
            completed = json.loads(row["completed_phases_json"])
            progress = json.loads(row["progress_json"])
            progress.update(
                current_phase=None,
                remaining_phases=[phase for phase in planned if phase not in completed],
                started_at=progress.get("started_at") or now,
                finished_at=None,
                heartbeat_at=now,
            )
            self._audit(db, job_id, "preparation_started", owner, now, state)
            self._event(db, job_id, now, "lifecycle", "resumed" if state == "preparing_failed" else "started")
            return self._update(
                db,
                job_id,
                now,
                state="preparing" if remote is not None else "queued",
                lease_owner=owner,
                lease_until=until,
                heartbeat_at=now,
                issue_json=None,
                progress_json=json.dumps(progress, separators=(",", ":")),
            )

    def reserve_remote_creation(self, tenant: str, job_id: str, owner: str, *, clock: Clock | None = None) -> FilingJob:
        """Commit ``creating_remote`` before the portal is asked to create the draft."""
        now = self._now(clock)
        with self._write() as db:
            row = self._owned(db, tenant, job_id, owner)
            if row["state"] != "queued" or row["remote_draft_id"] is not None:
                raise InputError("O rascunho no portal já foi criado ou reservado para este protocolo.")
            self._audit(db, job_id, "creating_remote", owner, now, "queued")
            self._event(db, job_id, now, "lifecycle", "creating_remote")
            return self._update(db, job_id, now, state="creating_remote")

    def bind_remote_draft(
        self, tenant: str, job_id: str, owner: str, remote_draft_id: str, *, clock: Clock | None = None
    ) -> FilingJob:
        """Record the draft the portal created, lock it for this job and move to ``preparing``."""
        _check(_REMOTE_ID, remote_draft_id, "ID do rascunho no portal")
        now = self._now(clock)
        try:
            with self._write() as db:
                row = self._owned(db, tenant, job_id, owner)
                if row["state"] != "creating_remote":
                    raise LeaseLost("A criação do rascunho não estava reservada para esta execução.")
                self._lock_remote(db, tenant, row["portal"], remote_draft_id, f"job:{job_id}", row["lease_until"], now)
                self._audit(db, job_id, "remote_bound", owner, now, "creating_remote")
                self._event(db, job_id, now, "lifecycle", "remote_bound")
                return self._update(db, job_id, now, state="preparing", remote_draft_id=remote_draft_id)
        except sqlite3.IntegrityError:
            raise FilingNeedsHuman("O portal devolveu um rascunho que já pertence a outro protocolo.") from None

    def record_phase(
        self, tenant: str, job_id: str, owner: str, phase: str, fingerprint: str, *, clock: Clock | None = None
    ) -> FilingJob:
        _check(_SLUG, phase, "Fase")
        _check(_FINGERPRINT, fingerprint, "Marca da fase")
        now = self._now(clock)
        with self._write() as db:
            row = self._owned(db, tenant, job_id, owner)
            if row["state"] not in ("queued", "preparing"):
                raise LeaseLost("O protocolo não está em preparação.")
            completed = json.loads(row["completed_phases_json"])
            completed[phase] = fingerprint
            progress = json.loads(row["progress_json"])
            progress["remaining_phases"] = [item for item in progress.get("remaining_phases", []) if item != phase]
            if progress.get("current_phase") == phase:
                progress["current_phase"] = None
            self._event(db, job_id, now, phase, "phase_done")
            return self._update(
                db,
                job_id,
                now,
                completed_phases_json=json.dumps(completed, separators=(",", ":")),
                progress_json=json.dumps(progress, separators=(",", ":")),
            )

    def append_event(
        self,
        tenant: str,
        job_id: str,
        *,
        phase: str,
        code: str,
        owner: str | None = None,
        item_ref: str | None = None,
        status: EventStatus = "ok",
        duration_ms: int | None = None,
        error_code: str | None = None,
        clock: Clock | None = None,
    ) -> int:
        """Add an event. With ``owner`` the lease is checked and ``phase`` becomes the current phase."""
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id) if owner is None else self._owned(db, tenant, job_id, owner)
            seq = self._event(
                db,
                job_id,
                now,
                phase,
                code,
                item_ref=item_ref,
                status=status,
                duration_ms=duration_ms,
                error_code=error_code,
            )
            if owner is not None and phase not in json.loads(row["completed_phases_json"]):
                db.execute(
                    "update filing_jobs set progress_json = ? where id = ?",
                    (self._progress(row, current_phase=phase), job_id),
                )
            return seq

    def update_progress(
        self,
        tenant: str,
        job_id: str,
        owner: str,
        *,
        items: Mapping[str, FilingItemCount] | None = None,
        remaining_phases: Sequence[str] | None = None,
        clock: Clock | None = None,
    ) -> FilingJob:
        changes: dict[str, object] = {}
        if remaining_phases is not None:
            changes["remaining_phases"] = [_check(_SLUG, phase, "Fase") for phase in remaining_phases]
        now = self._now(clock)
        with self._write() as db:
            row = self._owned(db, tenant, job_id, owner)
            if items:
                counts = json.loads(row["progress_json"]).get("items", {})
                for kind, count in items.items():
                    counts[_check(_SLUG, kind, "Tipo de item")] = FilingItemCount.model_validate(count).model_dump()
                changes["items"] = counts
            return self._update(db, job_id, now, progress_json=self._progress(row, **changes))

    def _finish(
        self,
        tenant: str,
        job_id: str,
        owner: str,
        states: Mapping[str, str],
        *,
        event: str,
        issue: FilingIssue | None,
        clock: Clock | None,
        **progress: object,
    ) -> FilingJob:
        """Leave preparation: ``states`` maps each allowed current state to the next one. Releases lease and lock."""
        now = self._now(clock)
        with self._write() as db:
            row = self._owned(db, tenant, job_id, owner)
            target = states.get(row["state"])
            if target is None:
                raise LeaseLost("O protocolo não está mais em preparação.")
            if row["remote_draft_id"] is not None:
                self._unlock_remote(db, tenant, row["portal"], row["remote_draft_id"], f"job:{job_id}")
            self._audit(db, job_id, target, owner, now, row["state"])
            self._event(
                db,
                job_id,
                now,
                "lifecycle",
                event,
                status="ok" if issue is None else "failed",
                error_code=issue.code if issue else None,
            )
            return self._update(
                db,
                job_id,
                now,
                state=target,
                lease_owner=None,
                lease_until=None,
                issue_json=issue.model_dump_json() if issue else None,
                progress_json=self._progress(row, current_phase=None, finished_at=now, **progress),
            )

    def mark_ready(self, tenant: str, job_id: str, owner: str, *, clock: Clock | None = None) -> FilingJob:
        states = {"preparing": "ready"}
        return self._finish(tenant, job_id, owner, states, event="ready", issue=None, clock=clock, remaining_phases=[])

    def mark_preparing_failed(
        self, tenant: str, job_id: str, owner: str, issue: FilingIssue, *, clock: Clock | None = None
    ) -> FilingJob:
        """A failure while preparing is resumable; one while the portal was creating the draft is not: a draft may
        exist, so the job becomes ``creation_ambiguous``."""
        states = {
            "queued": "preparing_failed",
            "preparing": "preparing_failed",
            "creating_remote": "creation_ambiguous",
        }
        return self._finish(tenant, job_id, owner, states, event="preparing_failed", issue=issue, clock=clock)

    def mark_needs_human(
        self, tenant: str, job_id: str, owner: str, issue: FilingIssue, *, clock: Clock | None = None
    ) -> FilingJob:
        states = {"queued": "needs_human", "creating_remote": "needs_human", "preparing": "needs_human"}
        return self._finish(tenant, job_id, owner, states, event="needs_human", issue=issue, clock=clock)

    def resolve_needs_human(self, tenant: str, job_id: str, actor: str, *, clock: Clock | None = None) -> FilingJob:
        """The lawyer fixed the remote draft: the job may resume."""
        _check_actor(actor)
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["state"] != "needs_human":
                raise InputError("Este protocolo não aguarda correção manual.")
            self._audit(db, job_id, "human_fixed", actor, now, "needs_human")
            self._event(db, job_id, now, "lifecycle", "human_fixed")
            return self._update(db, job_id, now, state="preparing_failed", issue_json=None)

    def resolve_creation_ambiguous(
        self,
        tenant: str,
        job_id: str,
        actor: str,
        *,
        resolution: Literal["discarded", "bound"],
        remote_draft_id: str | None = None,
        clock: Clock | None = None,
    ) -> FilingJob:
        """After a person checked the portal: ``discarded`` (no draft was created, or it was removed) queues the job
        again; ``bound`` attaches the draft found there and leaves the job resumable."""
        _check_actor(actor)
        if (resolution == "bound") != (remote_draft_id is not None) or resolution not in ("discarded", "bound"):
            raise InputError("Informe o ID do rascunho somente ao vincular o rascunho encontrado no portal.")
        if remote_draft_id is not None:
            _check(_REMOTE_ID, remote_draft_id, "ID do rascunho no portal")
        now = self._now(clock)
        try:
            with self._write() as db:
                row = self._row(db, tenant, job_id)
                if row["state"] != "creation_ambiguous":
                    raise InputError("Este protocolo não está com a criação do rascunho incerta.")
                self._audit(db, job_id, f"creation_{resolution}", actor, now, "creation_ambiguous")
                self._event(db, job_id, now, "lifecycle", f"creation_{resolution}")
                if resolution == "discarded":
                    return self._update(db, job_id, now, state="queued", issue_json=None)
                issue = FilingIssue(
                    code="filing_interrupted",
                    retryable=True,
                    owner="agent",
                    next_step=PreparationCancelled.next_step,
                )
                return self._update(
                    db,
                    job_id,
                    now,
                    state="preparing_failed",
                    remote_draft_id=remote_draft_id,
                    issue_json=issue.model_dump_json(),
                )
        except sqlite3.IntegrityError:
            raise InputError("Este rascunho do portal já está vinculado a outro protocolo.") from None

    # Deletion of the remote draft

    def begin_delete(
        self, tenant: str, job_id: str, owner: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Lock the remote draft for deletion. Refused while a preparation (or a submit) holds the job."""
        _check_actor(owner)
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["state"] in _IN_FLIGHT:
                raise FilingBusy("A preparação ou o envio deste protocolo está em andamento.")
            if row["state"] not in _DELETABLE or row["remote_draft_id"] is None:
                raise InputError("Este rascunho não pode ser excluído neste estado.")
            self._lock_remote(
                db, tenant, row["portal"], row["remote_draft_id"], f"delete:{owner}", now + ttl_seconds, now
            )
            return FilingJob.from_row(row)

    def abort_delete(self, tenant: str, job_id: str, owner: str) -> None:
        job = self.require_job(tenant, job_id)
        if job.remote_draft_id is not None:
            self.release_remote_lock(tenant, job.portal, job.remote_draft_id, f"delete:{owner}")

    def mark_deleted(self, tenant: str, job_id: str, owner: str, *, clock: Clock | None = None) -> FilingJob:
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            remote = row["remote_draft_id"]
            holder = db.execute(
                "select holder from remote_draft_locks where tenant = ? and portal = ? and remote_draft_id = ?",
                (tenant, row["portal"], remote),
            ).fetchone()
            if holder is None or holder["holder"] != f"delete:{owner}":
                raise LeaseLost("A exclusão do rascunho não está reservada para esta execução.")
            self._unlock_remote(db, tenant, row["portal"], remote, f"delete:{owner}")
            self._audit(db, job_id, "deleted", owner, now, row["state"])
            self._event(db, job_id, now, "lifecycle", "deleted")
            return self._update(db, job_id, now, state="deleted", lease_owner=None, lease_until=None)

    # Approval and submission. The caller verifies the reviewed approval before ``mark_confirmed``.

    def mark_confirmed(self, tenant: str, job_id: str, actor: str, *, clock: Clock | None = None) -> FilingJob:
        _check_actor(actor)
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["state"] != "ready":
                raise InputError("O rascunho precisa estar pronto para ser aprovado.")
            self._audit(db, job_id, "confirmed", actor, now, "ready")
            self._event(db, job_id, now, "lifecycle", "confirmed")
            return self._update(db, job_id, now, state="confirmed")

    def begin_sending(
        self, tenant: str, job_id: str, owner: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Commit ``sending`` under a lease before the submit: a crash leaves it to the recovery as ``ambiguous``."""
        _check_actor(owner)
        now = self._now(clock)
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["state"] != "confirmed":
                raise InputError("O rascunho não está disponível para envio.")
            self._audit(db, job_id, "sending", owner, now, "confirmed")
            self._event(db, job_id, now, "lifecycle", "sending")
            return self._update(
                db, job_id, now, state="sending", lease_owner=owner, lease_until=now + ttl_seconds, heartbeat_at=now
            )

    def finish_sending(
        self,
        tenant: str,
        job_id: str,
        owner: str,
        outcome: Literal["submitted", "failed", "ambiguous"],
        *,
        receipt_ref: str | None = None,
        clock: Clock | None = None,
    ) -> FilingJob:
        if (outcome == "submitted") != (receipt_ref is not None) or (
            receipt_ref is not None and not re.fullmatch(r"[0-9a-f]{32}", receipt_ref)
        ):
            raise InputError("Um protocolo enviado exige a referência opaca do recibo.")
        now = self._now(clock)
        with self._write() as db:
            row = self._owned(db, tenant, job_id, owner)
            if row["state"] != "sending":
                raise LeaseLost("O envio deste protocolo não está mais em curso.")
            self._audit(db, job_id, outcome, owner, now, "sending")
            self._event(db, job_id, now, "lifecycle", outcome, status="ok" if outcome == "submitted" else "failed")
            return self._update(
                db, job_id, now, state=outcome, receipt_ref=receipt_ref, lease_owner=None, lease_until=None
            )

    # Recovery

    def recover_expired_leases(self, *, clock: Clock | None = None) -> list[tuple[str, str, str]]:
        """Settle every job whose worker stopped renewing. Returns ``(tenant, job_id, new_state)`` of each one.

        ``creating_remote`` becomes ``creation_ambiguous`` (a draft may exist: a person reconciles before any retry),
        ``preparing`` becomes ``preparing_failed`` (resumable from its completed phases) and ``sending`` becomes
        ``ambiguous`` (the receipt is checked before anything else).
        """
        now = self._now(clock)
        recovered = []
        with self._write() as db:
            rows = db.execute(
                "select * from filing_jobs where lease_until is not null and lease_until <= ? order by updated", (now,)
            ).fetchall()
            for row in rows:
                job_id, state = row["id"], row["state"]
                target = _EXPIRED.get(state, state)
                if row["remote_draft_id"] is not None:
                    self._unlock_remote(db, row["tenant"], row["portal"], row["remote_draft_id"], f"job:{job_id}")
                changes: dict[str, object] = {"lease_owner": None, "lease_until": None}
                if target != state:
                    issue = _RECOVERY_ISSUES[str(target)]
                    changes.update(
                        state=target,
                        issue_json=issue.model_dump_json(),
                        progress_json=self._progress(row, current_phase=None),
                    )
                    self._audit(db, job_id, "lease_expired", "recovery", now, f"{state}->{target}")
                    self._event(db, job_id, now, "lifecycle", "lease_expired", status="warning", error_code=issue.code)
                    recovered.append((row["tenant"], job_id, target))
                self._update(db, job_id, now, **changes)
            db.execute("delete from remote_draft_locks where lease_until <= ?", (now,))
        return recovered


_RECOVERY_ISSUES = {
    "creation_ambiguous": FilingIssue(
        code="filing_creation_ambiguous",
        retryable=False,
        owner="user",
        next_step="não retome; confira no portal se o rascunho foi criado e vincule-o ou descarte a tentativa.",
    ),
    "preparing_failed": FilingIssue(
        code="filing_interrupted", retryable=True, owner="agent", next_step=PreparationCancelled.next_step
    ),
    "ambiguous": FilingIssue(
        code="filing_ambiguous", retryable=False, owner="user", next_step=FilingAmbiguous.next_step
    ),
}
