"""Durable state of background filing preparation, in one SQLite file per installation.

Each job is a snapshot of the reviewed spec plus a small state machine. Every transition that matters to the portal is
committed (WAL, ``synchronous = full``) before the caller acts on it: the job enters ``creating_remote`` before the
portal is asked to create a draft and records the draft's ID the moment it returns.

A run holds the job through a lease with a fencing token: every acquisition gets a new random ``lease_token`` and every
write of the run checks, in the same transaction, that the token is still the job's, that the lease has not expired and
that the job is in a state the write expects. A late callback of a run that lost its lease, or of another run with the
same owner name, changes nothing. An expired lease is never renewed: ``recover_expired_leases`` moves the job to a
state that says what is known: ``creation_ambiguous`` (a draft may exist), ``preparing_failed`` (resumable),
``ambiguous`` (a submit may have gone through) or ``needs_human`` (a deletion may have happened).

With the remote ID the adapter may bind an opaque *locator* (the portal's own link to the draft, say), in the same
transaction. The store never reads it: it hands it back to the run that resumes the job and keeps it out of events,
progress, the audit and the status, as sensitive data. A database created before the column existed gets it added
(nullable) when the store opens: its earlier jobs simply have no locator.

Rows hold no personal data: the user is an opaque reference, the idempotency key a digest, audit actors are hex
references, and events only carry codes from fixed vocabularies, declared phases, counts and item references such as
``doc-01``. Only ``preparation_snapshots`` keeps the spec, which a resume needs; it is immutable.
"""

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, Self

from cryptography.exceptions import InvalidTag
from pydantic import TypeAdapter, ValidationError

from jurisync.core.errors import InputError, NotFound, PortalError
from jurisync.core.filing.models import (
    FILING_STATES,
    ISSUE_NEXT_STEPS,
    ITEM_KINDS,
    MAX_ISSUE_DETAILS,
    EventStatus,
    FilingDraft,
    FilingEvent,
    FilingInput,
    FilingIssue,
    FilingIssueDetail,
    FilingItemCount,
    FilingNeedsHuman,
    FilingRequestSnapshot,
    FilingSnapshotMismatch,
    Fingerprint,
    JuntadaRequestSnapshot,
    LegacyFilingSnapshot,
    Owner,
    PreparationCancelled,
    RemoteDraftId,
    Slug,
    StoredFilingInput,
)

log = logging.getLogger(__name__)

Clock = Callable[[], float]
# Events kept per job; older ones are dropped. The audit keeps every transition.
# The adapter's own defect, never the request's: the job must not tell the agent to fix its data and start over.
_BAD_EVENT = "Evento de protocolo inválido: use códigos e referências opacas."
MAX_EVENTS_PER_JOB = 500
MAX_EVENT_PAGE = 100
# The audit actor of what the store does on its own (the recovery of an expired lease, evidence of a late result).
SYSTEM_ACTOR = "0" * 32
_OWNER = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_HEX_ACTOR = re.compile(r"^[0-9a-f]{32,64}$")
_STATE_LIST = ", ".join(f"'{state}'" for state in FILING_STATES)
_IN_FLIGHT = ("creating_remote", "preparing", "sending", "deleting")
# States in which a run works on the job: a lease there means work in progress.
_WORKING = ("queued", *_IN_FLIGHT)
_DELETABLE = ("ready", "confirmed", "preparing_failed", "needs_human", "failed")
# What an expired lease means for each state a run works in. A ``queued`` job only holds a lease while a run has
# taken it, before it reserves the remote creation.
_EXPIRED = {
    "queued": "preparing_failed",
    "creating_remote": "creation_ambiguous",
    "preparing": "preparing_failed",
    "sending": "ambiguous",
    "deleting": "needs_human",
}

SCHEMA = f"""
create table if not exists preparation_jobs (
    id text primary key check (length(id) = 32),
    tenant text not null,
    user text not null,
    portal text not null,
    kind text not null check (kind in ('intermediaria', 'inicial')),
    idempotency_key text not null,
    state text not null check (state in ({_STATE_LIST})),
    draft_hash text not null,
    remote_draft_id text,
    remote_draft_locator text,
    receipt_ref text,
    lease_owner text,
    lease_token text,
    creation_token text,
    lease_until real,
    heartbeat_at real,
    progress_json text not null default '{{}}',
    issue_json text,
    completed_phases_json text not null default '{{}}',
    created real not null,
    updated real not null,
    unique (tenant, idempotency_key)
);
create unique index if not exists preparation_jobs_active_remote on preparation_jobs (tenant, portal, remote_draft_id)
    where remote_draft_id is not null and state not in ('deleted', 'failed');
create index if not exists preparation_jobs_by_lease on preparation_jobs (lease_until) where lease_until is not null;
create table if not exists preparation_snapshots (
    job_id text primary key references preparation_jobs(id),
    tenant text not null,
    payload_json text not null
) without rowid;
create trigger if not exists preparation_snapshots_no_replace before insert on preparation_snapshots
when exists (select 1 from preparation_snapshots where job_id = new.job_id)
begin
    select raise(abort, 'filing snapshots are immutable');
end;
create table if not exists filing_events (
    id integer primary key autoincrement,
    job_id text not null references preparation_jobs(id),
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
create table if not exists preparation_audit (
    id integer primary key autoincrement check (id > 0),
    job_id text not null references preparation_jobs(id),
    event text not null,
    actor text not null,
    at real not null,
    detail text not null
);
create index if not exists preparation_audit_by_job on preparation_audit (job_id, id);
create trigger if not exists preparation_audit_no_update before update on preparation_audit
begin
    select raise(abort, 'filing audit is append-only');
end;
create trigger if not exists preparation_audit_no_delete before delete on preparation_audit
begin
    select raise(abort, 'filing audit is append-only');
end;
create trigger if not exists preparation_audit_no_replace before insert on preparation_audit
when exists (select 1 from preparation_audit where id = new.id)
begin
    select raise(abort, 'filing audit is append-only');
end;
create table if not exists remote_draft_locks (
    tenant text not null,
    portal text not null,
    remote_draft_id text not null,
    lock_token text not null,
    lease_until real not null,
    primary key (tenant, portal, remote_draft_id)
);
create index if not exists remote_draft_locks_by_token on remote_draft_locks (tenant, lock_token);
-- Remote IDs a person may need to reconcile (a draft created after the run lost the job, or one already bound to
-- another job). The audit only names them by digest.
create table if not exists remote_draft_candidates (
    id integer primary key autoincrement,
    job_id text not null references preparation_jobs(id),
    tenant text not null,
    kind text not null check (kind in ('late_remote_draft', 'remote_conflict')),
    remote_draft_id text not null,
    digest text not null,
    at real not null
);
create index if not exists remote_draft_candidates_by_job on remote_draft_candidates (tenant, job_id, id);
"""


_IMMUTABLE_PLAINTEXT = """
create trigger if not exists preparation_snapshots_no_update before update on preparation_snapshots
begin
    select raise(abort, 'filing snapshots are immutable');
end;
create trigger if not exists preparation_snapshots_no_delete before delete on preparation_snapshots
begin
    select raise(abort, 'filing snapshots are immutable');
end;
"""


class PreparationCipher(Protocol):
    def encrypt_secret(self, context: str, text: str) -> str: ...

    def decrypt_secret(self, context: str, encrypted: str) -> str: ...


def preparation_context(tenant: str, job_id: str, field: Literal["snapshot", "locator"]) -> str:
    return f"filing-preparation:{tenant}:{job_id}:{field}"


class FilingBusy(PortalError):
    """Another run holds the job or the remote draft (a preparation, a deletion)."""

    code = "busy"
    retryable = True
    next_step = ISSUE_NEXT_STEPS["busy"]


class LeaseLost(PreparationCancelled):
    """This run no longer holds the job: its lease expired, the recovery settled it or another run took it."""

    code = "filing_lease_lost"
    next_step = ISSUE_NEXT_STEPS["filing_lease_lost"]


def actor_ref(tenant: str, user: str) -> str:
    """An opaque, stable reference to the user who asked for the filing (or who reconciled it)."""
    return hashlib.sha256(f"filing-actor:{tenant}:{user}".encode()).hexdigest()[:32]


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


def issue(
    code: str,
    *,
    retryable: bool = False,
    owner: Owner = "agent",
    ref: str | None = None,
    details: tuple[FilingIssueDetail, ...] = (),
) -> FilingIssue:
    return FilingIssue(code=code, retryable=retryable, owner=owner, ref=ref, details=details)


def _review_details(error: BaseException) -> tuple[FilingIssueDetail, ...]:
    """The error's details that pass validation again. A bad one is dropped: it must never change the job's outcome."""
    if not isinstance(error, FilingNeedsHuman) or error.code != FilingNeedsHuman.code:
        return ()
    kept: dict[FilingIssueDetail, None] = {}
    for item in error.details:
        try:
            if not isinstance(item, FilingIssueDetail):
                raise TypeError
            kept[FilingIssueDetail.model_validate(item)] = None
        except (TypeError, ValidationError):
            log.warning("filing issue detail dropped: not a known review reason")
    return tuple(kept)[:MAX_ISSUE_DETAILS]


def issue_from(error: BaseException, *, ref: str | None = None) -> FilingIssue:
    """The issue of a failure: its stable code (when known), whether retrying helps and who resolves it.

    Neither the message nor the error's own next step is kept: either may quote the portal or carry custom text. The
    next step comes from ``ISSUE_NEXT_STEPS`` for the code; an unknown code becomes ``unexpected``. The only specifics
    kept are the ``FilingIssueDetail`` of a ``FilingNeedsHuman``, which hold codes and opaque references.
    """
    code = getattr(error, "code", None)
    if not isinstance(code, str) or code not in ISSUE_NEXT_STEPS or code == "unexpected":
        return issue("unexpected", owner="support", ref=ref)
    actor = getattr(error, "actor", "agent")
    owner: Owner = "agent" if actor == "agent" else "user" if actor == "user" else "support"
    return issue(
        code,
        retryable=getattr(error, "retryable", False) is True,
        owner=owner,
        ref=ref,
        details=_review_details(error),
    )


def _issue_json(found: FilingIssue) -> str:
    """Defaults are left out, so a version from before ``details`` still reads an issue that has none."""
    return found.model_dump_json(exclude_defaults=True)


_RECOVERY_ISSUES = {
    "creation_ambiguous": issue("filing_creation_ambiguous", owner="user"),
    "preparing_failed": issue("filing_interrupted", retryable=True),
    "ambiguous": issue("filing_ambiguous", owner="user"),
    "needs_human": issue("filing_delete_uncertain", owner="user"),
}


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
    lease_token: str | None
    lease_until: float | None
    heartbeat_at: float | None
    progress: dict[str, Any]
    issue: FilingIssue | None
    completed_phases: dict[str, str]
    created: float
    updated: float
    # Opaque and sensitive (a link to the draft): never in a repr, an event, the audit or the status.
    remote_draft_locator: str | None = field(default=None, repr=False)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "FilingJob":
        found = row["issue_json"]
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
            lease_token=row["lease_token"],
            lease_until=row["lease_until"],
            heartbeat_at=row["heartbeat_at"],
            progress=json.loads(row["progress_json"]),
            issue=FilingIssue.model_validate_json(found) if found else None,
            completed_phases=json.loads(row["completed_phases_json"]),
            created=row["created"],
            updated=row["updated"],
            # ``in row`` would look at the values of a sqlite3.Row: its column names come from keys().
            remote_draft_locator=row["remote_draft_locator"] if "remote_draft_locator" in list(row.keys()) else None,
        )

    @property
    def phases(self) -> tuple[str, ...]:
        """The phases the adapter declared for the current run."""
        return tuple(self.progress.get("phases", ()))

    @property
    def pending_phases(self) -> tuple[str, ...]:
        return tuple(phase for phase in self.phases if phase not in self.completed_phases)


_SLUG = TypeAdapter(Slug)
_FINGERPRINT = TypeAdapter(Fingerprint)
_REMOTE_ID = TypeAdapter(RemoteDraftId)


def _check(adapter: TypeAdapter[str], value: object, what: str) -> str:
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError:
        raise InputError(f"{what} inválido.") from None


def _check_owner(owner: str) -> str:
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise InputError("Identificador de execução inválido.")
    return owner


def _check_actor(actor: str) -> str:
    if not isinstance(actor, str) or not _HEX_ACTOR.fullmatch(actor):
        raise InputError("O responsável precisa ser uma referência opaca.")
    return actor


MAX_LOCATOR = 4096


def _check_locator(locator: object) -> None:
    """An opaque locator: text, bounded, without control characters. Its content is never checked or shown."""
    if locator is None:
        return
    if not isinstance(locator, str) or not 0 < len(locator) <= MAX_LOCATOR or any(ord(c) < 32 for c in locator):
        raise InputError("Localizador do rascunho inválido.")


def _dump(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


class LocalFilingStore:
    """Jobs, snapshots, events, audit and remote-draft locks. Thread-safe: one connection behind a lock."""

    def __init__(self, path: str | Path, *, clock: Clock = time.time, cipher: PreparationCipher | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._clock = clock
        self._cipher = cipher
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("pragma busy_timeout = 5000")
        self._db.execute("pragma journal_mode = wal")
        self._db.execute("pragma synchronous = normal")
        self._db.execute("pragma foreign_keys = on")
        self._lock = threading.RLock()
        if cipher is None:
            self._migrate_local_names()
        schema = SCHEMA + (_IMMUTABLE_PLAINTEXT if cipher is None else "")
        with self._db:
            self._db.executescript("begin immediate;\n" + schema)
        with self._db:
            self._db.execute("begin immediate")
            columns = {row["name"] for row in self._db.execute("pragma table_info(preparation_jobs)")}
            if "remote_draft_locator" not in columns:  # a database from before the column: add it, once
                self._db.execute("alter table preparation_jobs add column remote_draft_locator text")

    def _migrate_local_names(self) -> None:
        """Older standalone databases used the names reserved for the hosted submission workflow."""
        with self._write() as db:
            columns = {row["name"] for row in db.execute("pragma table_info(filing_jobs)")}
            if "completed_phases_json" in columns:
                for old, new in (
                    ("filing_jobs", "preparation_jobs"),
                    ("filing_snapshots", "preparation_snapshots"),
                    ("filing_audit", "preparation_audit"),
                ):
                    db.execute(f"alter table {old} rename to {new}")

    def _protect(self, tenant: str, job_id: str, field: Literal["snapshot", "locator"], text: str) -> str:
        if self._cipher is None:
            return text
        return self._cipher.encrypt_secret(preparation_context(tenant, job_id, field), text)

    def _unprotect(self, tenant: str, job_id: str, field: Literal["snapshot", "locator"], text: str) -> str:
        if self._cipher is None:
            return text
        try:
            return self._cipher.decrypt_secret(preparation_context(tenant, job_id, field), text)
        except (InvalidTag, ValueError):
            raise FilingSnapshotMismatch("Não foi possível abrir os dados salvos do rascunho.") from None

    def open_locator(self, tenant: str, job_id: str, locator: str) -> str:
        return self._unprotect(tenant, job_id, "locator", locator)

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
        row = db.execute("select * from preparation_jobs where tenant = ? and id = ?", (tenant, job_id)).fetchone()
        if row is None:
            raise NotFound("Protocolo não encontrado.")
        return row

    @staticmethod
    def _holds(row: sqlite3.Row, token: str, now: float, states: Sequence[str]) -> bool:
        """The fencing check: this acquisition's token, a live lease and an expected state."""
        return (
            isinstance(token, str)
            and row["lease_token"] == token
            and row["lease_until"] is not None
            and row["lease_until"] > now
            and row["state"] in states
        )

    @classmethod
    def _fenced(
        cls, db: sqlite3.Connection, tenant: str, job_id: str, token: str, now: float, states: Sequence[str]
    ) -> sqlite3.Row:
        row = cls._row(db, tenant, job_id)
        if not cls._holds(row, token, now, states):
            raise LeaseLost("Esta execução não detém mais o protocolo.")
        return row

    @staticmethod
    def _audit(db: sqlite3.Connection, job_id: str, event: str, actor: str, at: float, detail: str = "") -> None:
        _check_actor(actor)
        db.execute(
            "insert into preparation_audit (job_id, event, actor, at, detail) values (?, ?, ?, ?, ?)",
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
            raise InputError(_BAD_EVENT, code="unexpected") from None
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
            f"update preparation_jobs set {columns}, updated = ? where id = ? returning *",
            (*values.values(), at, job_id),
        ).fetchone()
        return FilingJob.from_row(row)

    @staticmethod
    def _progress(row: sqlite3.Row, **changes: object) -> str:
        progress = json.loads(row["progress_json"])
        progress.update(changes)
        return _dump(progress)

    @staticmethod
    def _cleared(row: sqlite3.Row, now: float, **changes: object) -> dict[str, object]:
        """The columns that end a run: no lease, no current phase."""
        return {
            "lease_owner": None,
            "lease_token": None,
            "lease_until": None,
            "progress_json": LocalFilingStore._progress(row, current_phase=None, finished_at=now, **changes),
        }

    # Remote draft locks

    @staticmethod
    def _lock_remote(
        db: sqlite3.Connection, tenant: str, portal: str, remote_draft_id: str, token: str, until: float, now: float
    ) -> None:
        """Hold the remote draft under ``token``. A live lock under any other token is refused."""
        current = db.execute(
            "select lock_token, lease_until from remote_draft_locks "
            "where tenant = ? and portal = ? and remote_draft_id = ?",
            (tenant, portal, remote_draft_id),
        ).fetchone()
        if current is not None and current["lock_token"] != token and current["lease_until"] > now:
            raise FilingBusy("O rascunho no portal está em uso por outra operação.")
        db.execute(
            "insert into remote_draft_locks (tenant, portal, remote_draft_id, lock_token, lease_until) "
            "values (?, ?, ?, ?, ?) on conflict (tenant, portal, remote_draft_id) "
            "do update set lock_token = excluded.lock_token, lease_until = excluded.lease_until",
            (tenant, portal, remote_draft_id, token, until),
        )

    def acquire_remote_lock(
        self, tenant: str, portal: str, remote_draft_id: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> str:
        """Hold the remote draft exclusively, outside a job's run. Returns this acquisition's ``lock_token``; a second
        acquisition is refused while the lock is live, whoever asks."""
        _check(_REMOTE_ID, remote_draft_id, "ID do rascunho no portal")
        token = secrets.token_hex(16)
        with self._write() as db:
            now = self._now(clock)
            self._lock_remote(db, tenant, portal, remote_draft_id, token, now + ttl_seconds, now)
        return token

    def renew_remote_lock(
        self,
        tenant: str,
        portal: str,
        remote_draft_id: str,
        lock_token: str,
        ttl_seconds: float,
        *,
        clock: Clock | None = None,
    ) -> None:
        """Extend a live lock of this acquisition. An expired or replaced lock is never revived."""
        with self._write() as db:
            now = self._now(clock)
            renewed = db.execute(
                "update remote_draft_locks set lease_until = ? where tenant = ? and portal = ? and remote_draft_id = ? "
                "and lock_token = ? and lease_until > ?",
                (now + ttl_seconds, tenant, portal, remote_draft_id, lock_token, now),
            ).rowcount
        if not renewed:
            raise LeaseLost("A trava do rascunho no portal venceu ou passou a outra operação.")

    def release_remote_lock(self, tenant: str, portal: str, remote_draft_id: str, lock_token: str) -> bool:
        """Release the lock of this acquisition only; a successor's lock stays."""
        with self._write() as db:
            return bool(
                db.execute(
                    "delete from remote_draft_locks where tenant = ? and portal = ? and remote_draft_id = ? "
                    "and lock_token = ?",
                    (tenant, portal, remote_draft_id, lock_token),
                ).rowcount
            )

    def remote_lock_holder(self, tenant: str, portal: str, remote_draft_id: str) -> str | None:
        """The token holding the remote draft (a run's lease token or a ``lock_token``), or None."""
        rows = self._read(
            "select lock_token from remote_draft_locks where tenant = ? and portal = ? and remote_draft_id = ?",
            tenant,
            portal,
            remote_draft_id,
        )
        return rows[0]["lock_token"] if rows else None

    def remote_candidates(self, tenant: str, job_id: str) -> list[dict[str, Any]]:
        """Remote IDs recorded for a person to reconcile (``late_remote_draft``, ``remote_conflict``)."""
        rows = self._read(
            "select kind, remote_draft_id, digest, at from remote_draft_candidates "
            "where tenant = ? and job_id = ? order by id",
            tenant,
            job_id,
        )
        return [dict(row) for row in rows]

    @staticmethod
    def _candidate(db: sqlite3.Connection, row: sqlite3.Row, kind: str, remote_draft_id: str, now: float) -> None:
        """Keep a remote ID for reconciliation; the audit gets only its digest."""
        digest = hashlib.sha256(f"{row['tenant']}:{row['portal']}:{remote_draft_id}".encode()).hexdigest()[:32]
        db.execute(
            "insert into remote_draft_candidates (job_id, tenant, kind, remote_draft_id, digest, at) "
            "values (?, ?, ?, ?, ?, ?)",
            (row["id"], row["tenant"], kind, remote_draft_id, digest, now),
        )
        LocalFilingStore._audit(db, row["id"], kind, SYSTEM_ACTOR, now, digest)

    # Jobs and snapshots

    @staticmethod
    def _key_digest(tenant: str, key: str) -> str:
        return hashlib.sha256(f"{tenant}:{key}".encode()).hexdigest()

    def job_for_key(self, tenant: str, key: str) -> FilingJob | None:
        rows = self._read(
            "select * from preparation_jobs where tenant = ? and idempotency_key = ?",
            tenant,
            self._key_digest(tenant, key),
        )
        return FilingJob.from_row(rows[0]) if rows else None

    def create_or_get_job(self, spec: FilingInput, *, idempotency_key: str, clock: Clock | None = None) -> FilingJob:
        """Queue the spec once per office and key. Reusing a key for other content, portal or kind is refused."""
        if not isinstance(spec, (FilingDraft, FilingRequestSnapshot, JuntadaRequestSnapshot)):
            raise InputError("Use um snapshot de pedido para criar um protocolo.")
        if not idempotency_key:
            raise InputError("Informe a chave de idempotência.")
        key = self._key_digest(spec.tenant, idempotency_key)
        user = actor_ref(spec.tenant, spec.user)
        with self._write() as db:
            now = self._now(clock)
            row = db.execute(
                "select * from preparation_jobs where tenant = ? and idempotency_key = ?", (spec.tenant, key)
            ).fetchone()
            if row is not None:
                if (row["portal"], row["kind"], row["draft_hash"], row["user"]) != (
                    spec.portal,
                    spec.kind,
                    spec.draft_hash,
                    user,
                ):
                    raise InputError("A chave de idempotência já está vinculada a outro conteúdo.")
                if self._cipher is not None and isinstance(spec, FilingRequestSnapshot):
                    saved = self._spec(db, spec.tenant, row["id"])
                    if not isinstance(saved, FilingRequestSnapshot) or saved.artifacts != spec.artifacts:
                        raise InputError("A chave de idempotência já está vinculada a outros PDFs.")
                return FilingJob.from_row(row)
            job_id = secrets.token_hex(16)
            row = db.execute(
                "insert into preparation_jobs (id, tenant, user, portal, kind, idempotency_key, state, draft_hash, "
                "progress_json, created, updated) values (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?) returning *",
                (
                    job_id,
                    spec.tenant,
                    user,
                    spec.portal,
                    spec.kind,
                    key,
                    spec.draft_hash,
                    _dump({"started_at": None, "finished_at": None}),
                    now,
                    now,
                ),
            ).fetchone()
            db.execute(
                "insert into preparation_snapshots (job_id, tenant, payload_json) values (?, ?, ?)",
                (job_id, spec.tenant, self._protect(spec.tenant, job_id, "snapshot", spec.model_dump_json())),
            )
            self._audit(db, job_id, "queued", user, now)
            self._event(db, job_id, now, "lifecycle", "queued")
            return FilingJob.from_row(row)

    def job(self, tenant: str, job_id: str) -> FilingJob | None:
        rows = self._read("select * from preparation_jobs where tenant = ? and id = ?", tenant, job_id)
        return FilingJob.from_row(rows[0]) if rows else None

    def require_job(self, tenant: str, job_id: str) -> FilingJob:
        if (job := self.job(tenant, job_id)) is None:
            raise NotFound("Protocolo não encontrado.")
        return job

    def _spec(self, db: sqlite3.Connection, tenant: str, job_id: str) -> StoredFilingInput:
        """The snapshot, refused unless it still hashes to the job's draft hash."""
        row = db.execute(
            "select s.payload_json, j.kind, j.draft_hash, j.user, j.portal from preparation_snapshots s join preparation_jobs j on j.id = s.job_id "
            "where s.tenant = ? and s.job_id = ? and j.tenant = s.tenant",
            (tenant, job_id),
        ).fetchone()
        if row is None:
            raise NotFound("Protocolo não encontrado.")
        try:
            payload = self._unprotect(tenant, job_id, "snapshot", row["payload_json"])
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError("snapshot inválido")
            if row["kind"] == "inicial":
                spec = (
                    FilingRequestSnapshot.model_validate_json(payload)
                    if "version" in data
                    else LegacyFilingSnapshot(data=data)
                )
            else:
                spec = (
                    JuntadaRequestSnapshot.model_validate_json(payload)
                    if "version" in data
                    else FilingDraft.model_validate_json(payload)
                )
            found = (spec.draft_hash, spec.tenant, actor_ref(tenant, spec.user), spec.portal)
        except (KeyError, ValueError, TypeError):
            raise FilingSnapshotMismatch("Não foi possível ler o snapshot salvo do protocolo.") from None
        if found != (row["draft_hash"], tenant, row["user"], row["portal"]):
            raise FilingSnapshotMismatch("O conteúdo salvo do protocolo não confere com o revisado.")
        return spec

    def spec(self, tenant: str, job_id: str) -> StoredFilingInput:
        with self._lock:
            return self._spec(self._db, tenant, job_id)

    def events(self, tenant: str, job_id: str, *, since_seq: int = 0, limit: int = 20) -> list[FilingEvent]:
        limit = max(1, min(limit, MAX_EVENT_PAGE))
        rows = self._read(
            "select e.* from filing_events e join preparation_jobs j on j.id = e.job_id "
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
            "select a.* from preparation_audit a join preparation_jobs j on j.id = a.job_id "
            "where j.tenant = ? and a.job_id = ? order by a.id",
            tenant,
            job_id,
        )
        return [dict(row) for row in rows]

    # Leases

    @staticmethod
    def _busy(row: sqlite3.Row, now: float) -> bool:
        """A run holds the job: a live lease, or an expired one the recovery has not settled yet."""
        if row["lease_token"] is None:
            return row["state"] in _IN_FLIGHT
        return row["lease_until"] > now or row["state"] in _WORKING

    def acquire_lease(
        self, tenant: str, job_id: str, owner: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Hold a job no run is working on. Returns the job with this acquisition's ``lease_token``."""
        _check_owner(owner)
        with self._write() as db:
            now = self._now(clock)
            row = self._row(db, tenant, job_id)
            if self._busy(row, now):
                raise FilingBusy("Outra execução detém este protocolo.")
            return self._update(
                db,
                job_id,
                now,
                lease_owner=owner,
                lease_token=secrets.token_hex(16),
                lease_until=now + ttl_seconds,
                heartbeat_at=now,
            )

    def renew_lease(
        self, tenant: str, job_id: str, token: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Extend a live lease, and the remote draft's lock with it. An expired lease is never renewed."""
        with self._write() as db:
            now = self._now(clock)
            row = self._row(db, tenant, job_id)
            if row["lease_token"] != token or row["lease_until"] is None or row["lease_until"] <= now:
                raise LeaseLost("Esta execução não detém mais o protocolo.")
            until = now + ttl_seconds
            db.execute(
                "update remote_draft_locks set lease_until = ? where tenant = ? and portal = ? and lock_token = ?",
                (until, tenant, row["portal"], token),
            )
            return self._update(
                db,
                job_id,
                now,
                lease_until=until,
                heartbeat_at=now,
                progress_json=self._progress(row, heartbeat_at=now),
            )

    def release_lease(self, tenant: str, job_id: str, token: str) -> bool:
        """Give back a lease taken with ``acquire_lease``. A job a run works on keeps its lease until the run records
        an outcome or the recovery settles it, so this refuses those states."""
        with self._write() as db:
            row = self._row(db, tenant, job_id)
            if row["lease_token"] != token or row["state"] in _WORKING:
                return False
            db.execute("delete from remote_draft_locks where tenant = ? and lock_token = ?", (tenant, token))
            db.execute(
                "update preparation_jobs set lease_owner = null, lease_token = null, lease_until = null where id = ?",
                (job_id,),
            )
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
        queued_only: bool = False,
        clock: Clock | None = None,
    ) -> FilingJob:
        """Take a ``queued`` or ``preparing_failed`` job for a new run, with a new fencing token. A bound draft resumes
        in ``preparing``. ``phases`` are the phases the run must complete before the job can be ``ready``."""
        _check_owner(owner)
        planned = [_check(_SLUG, phase, "Fase") for phase in phases]
        with self._write() as db:
            now = self._now(clock)
            row = self._row(db, tenant, job_id)
            state = row["state"]
            if queued_only and state != "queued":
                raise FilingBusy("A preparação deste protocolo já foi iniciada.")
            if state == "creation_ambiguous":
                raise InputError(
                    "Não se sabe se o rascunho foi criado no portal.",
                    code="filing_creation_ambiguous",
                    next_step=ISSUE_NEXT_STEPS["filing_creation_ambiguous"],
                    actor="user",
                )
            if state == "needs_human":
                raise FilingNeedsHuman("O rascunho no portal precisa de conferência manual antes de retomar.")
            if self._busy(row, now):
                raise FilingBusy("A preparação ou a exclusão deste protocolo já está em andamento.")
            if state not in ("queued", "preparing_failed"):
                raise InputError("Este protocolo não está aguardando preparação.")
            token, until = secrets.token_hex(16), now + ttl_seconds
            remote = row["remote_draft_id"]
            if remote is not None:
                self._lock_remote(db, tenant, row["portal"], remote, token, until, now)
            completed = json.loads(row["completed_phases_json"])
            progress = json.loads(row["progress_json"])
            progress.update(
                phases=planned,
                current_phase=None,
                remaining_phases=[phase for phase in planned if phase not in completed],
                started_at=progress.get("started_at") or now,
                finished_at=None,
                heartbeat_at=now,
            )
            self._audit(db, job_id, "preparation_started", token, now, state)
            self._event(db, job_id, now, "lifecycle", "resumed" if state == "preparing_failed" else "started")
            return self._update(
                db,
                job_id,
                now,
                state="preparing" if remote is not None else "queued",
                lease_owner=owner,
                lease_token=token,
                lease_until=until,
                heartbeat_at=now,
                issue_json=None,
                progress_json=_dump(progress),
            )

    def reserve_remote_creation(self, tenant: str, job_id: str, token: str, *, clock: Clock | None = None) -> FilingJob:
        """Commit ``creating_remote`` before the portal is asked to create the draft."""
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("queued",))
            if row["remote_draft_id"] is not None:
                raise InputError("O rascunho no portal já foi criado para este protocolo.")
            self._audit(db, job_id, "creating_remote", token, now, "queued")
            self._event(db, job_id, now, "lifecycle", "creating_remote")
            return self._update(db, job_id, now, state="creating_remote", creation_token=token)

    def bind_remote_draft(
        self,
        tenant: str,
        job_id: str,
        token: str,
        remote_draft_id: str,
        *,
        locator: str | None = None,
        clock: Clock | None = None,
    ) -> FilingJob:
        """Record the draft the portal created (and its opaque ``locator``), lock it for this run and move to
        ``preparing``, in one transaction.

        A run that lost the job meanwhile gets ``LeaseLost``. If it is the run that reserved the creation, the ID it
        brings is kept as a reconciliation candidate (the audit names it only by digest) and the job is left as the
        recovery settled it. Any other token changes nothing.
        """
        _check(_REMOTE_ID, remote_draft_id, "ID do rascunho no portal")
        _check_locator(locator)
        late = conflict = False
        with self._write() as db:
            now = self._now(clock)
            row = self._row(db, tenant, job_id)
            if not self._holds(row, token, now, ("creating_remote",)):
                if isinstance(token, str) and (
                    row["creation_token"] == token
                    or db.execute(
                        "select 1 from preparation_audit where job_id = ? and event = 'creating_remote' and actor = ? limit 1",
                        (job_id, token),
                    ).fetchone()
                    is not None
                ):
                    self._candidate(db, row, "late_remote_draft", remote_draft_id, now)
                late = True
            elif db.execute(
                "select 1 from preparation_jobs where tenant = ? and portal = ? and remote_draft_id = ? and id <> ? "
                "and state not in ('deleted', 'failed')",
                (tenant, row["portal"], remote_draft_id, job_id),
            ).fetchone():
                self._candidate(db, row, "remote_conflict", remote_draft_id, now)
                conflict = True
            else:
                self._lock_remote(db, tenant, row["portal"], remote_draft_id, token, row["lease_until"], now)
                self._audit(db, job_id, "remote_bound", token, now, "creating_remote")
                self._event(db, job_id, now, "lifecycle", "remote_bound")
                return self._update(
                    db,
                    job_id,
                    now,
                    state="preparing",
                    remote_draft_id=remote_draft_id,
                    remote_draft_locator=self._protect(tenant, job_id, "locator", locator) if locator else None,
                )
        if late or not conflict:
            raise LeaseLost("Esta execução perdeu o protocolo antes de registrar o rascunho criado.")
        raise FilingNeedsHuman("O portal devolveu um rascunho que já pertence a outro protocolo.")

    def record_phase(
        self, tenant: str, job_id: str, token: str, phase: str, fingerprint: str, *, clock: Clock | None = None
    ) -> FilingJob:
        _check(_SLUG, phase, "Fase")
        _check(_FINGERPRINT, fingerprint, "Marca da fase")
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("queued", "preparing"))
            progress = json.loads(row["progress_json"])
            if phase not in progress.get("phases", ()):
                raise InputError("Fase não declarada pelo adaptador.")
            completed = json.loads(row["completed_phases_json"])
            completed[phase] = fingerprint
            progress["remaining_phases"] = [item for item in progress.get("remaining_phases", []) if item != phase]
            if progress.get("current_phase") == phase:
                progress["current_phase"] = None
            self._event(db, job_id, now, phase, "phase_done")
            return self._update(db, job_id, now, completed_phases_json=_dump(completed), progress_json=_dump(progress))

    def append_event(
        self,
        tenant: str,
        job_id: str,
        token: str,
        *,
        phase: str,
        code: str,
        item_ref: str | None = None,
        status: EventStatus = "ok",
        duration_ms: int | None = None,
        error_code: str | None = None,
        clock: Clock | None = None,
    ) -> int:
        """Add an event of the run holding ``token``; ``phase`` must be one the adapter declared and becomes current."""
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("queued", "creating_remote", "preparing"))
            progress = json.loads(row["progress_json"])
            if phase not in progress.get("phases", ()):
                raise InputError(_BAD_EVENT, code="unexpected")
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
            if phase not in json.loads(row["completed_phases_json"]):
                db.execute(
                    "update preparation_jobs set progress_json = ? where id = ?",
                    (self._progress(row, current_phase=phase), job_id),
                )
            return seq

    def update_progress(
        self,
        tenant: str,
        job_id: str,
        token: str,
        *,
        items: Mapping[str, FilingItemCount] | None = None,
        clock: Clock | None = None,
    ) -> FilingJob:
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("queued", "creating_remote", "preparing"))
            counts = json.loads(row["progress_json"]).get("items", {})
            for kind, count in (items or {}).items():
                if kind not in ITEM_KINDS:
                    raise InputError("Tipo de item inválido.")
                counts[kind] = FilingItemCount.model_validate(count).model_dump()
            return self._update(db, job_id, now, progress_json=self._progress(row, items=counts))

    def _finish(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        token: str,
        target: str,
        now: float,
        *,
        event: str,
        found: FilingIssue | None,
        **progress: object,
    ) -> FilingJob:
        """Leave the run: record ``target``, release the lease and the remote lock, in the caller's transaction."""
        job_id = row["id"]
        db.execute("delete from remote_draft_locks where tenant = ? and lock_token = ?", (row["tenant"], token))
        self._audit(db, job_id, target, token, now, row["state"])
        self._event(
            db,
            job_id,
            now,
            "lifecycle",
            event,
            status="ok" if found is None else "failed",
            error_code=found.code if found else None,
        )
        return self._update(
            db,
            job_id,
            now,
            state=target,
            issue_json=_issue_json(found) if found else None,
            **self._cleared(row, now, **progress),
        )

    def mark_ready(self, tenant: str, job_id: str, token: str, *, clock: Clock | None = None) -> FilingJob:
        """``ready`` only when every declared phase is complete and the snapshot still matches the draft hash."""
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("preparing",))
            phases = json.loads(row["progress_json"]).get("phases", [])
            completed = json.loads(row["completed_phases_json"])
            if any(phase not in completed for phase in phases):
                raise InputError(
                    "A preparação terminou com fases pendentes.",
                    code="filing_incomplete",
                    next_step=ISSUE_NEXT_STEPS["filing_incomplete"],
                    actor="operator",
                )
            self._spec(db, tenant, job_id)
            return self._finish(db, row, token, "ready", now, event="ready", found=None, remaining_phases=[])

    def mark_preparing_failed(
        self, tenant: str, job_id: str, token: str, found: FilingIssue, *, clock: Clock | None = None
    ) -> FilingJob:
        """A failure while preparing is resumable; one while the portal was creating the draft is not: a draft may
        exist, so the job becomes ``creation_ambiguous``."""
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("queued", "creating_remote", "preparing"))
            if row["state"] == "creating_remote":
                ambiguous = _RECOVERY_ISSUES["creation_ambiguous"]
                return self._finish(
                    db, row, token, "creation_ambiguous", now, event="creation_ambiguous", found=ambiguous
                )
            return self._finish(db, row, token, "preparing_failed", now, event="preparing_failed", found=found)

    def mark_needs_human(
        self, tenant: str, job_id: str, token: str, found: FilingIssue, *, clock: Clock | None = None
    ) -> FilingJob:
        """A conflict in the portal. During ``creating_remote`` it is ``creation_ambiguous`` instead: resuming
        without the draft's ID would create a second one."""
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("queued", "creating_remote", "preparing"))
            if row["state"] == "creating_remote":
                ambiguous = _RECOVERY_ISSUES["creation_ambiguous"]
                return self._finish(
                    db, row, token, "creation_ambiguous", now, event="creation_ambiguous", found=ambiguous
                )
            return self._finish(db, row, token, "needs_human", now, event="needs_human", found=found)

    def resolve_needs_human(self, tenant: str, job_id: str, actor: str, *, clock: Clock | None = None) -> FilingJob:
        """The lawyer fixed (or checked) the remote draft: the job may resume."""
        _check_actor(actor)
        with self._write() as db:
            now = self._now(clock)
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
        try:
            with self._write() as db:
                now = self._now(clock)
                row = self._row(db, tenant, job_id)
                if row["state"] != "creation_ambiguous":
                    raise InputError("Este protocolo não está com a criação do rascunho incerta.")
                self._audit(db, job_id, f"creation_{resolution}", actor, now, "creation_ambiguous")
                self._event(db, job_id, now, "lifecycle", f"creation_{resolution}")
                if resolution == "discarded":
                    return self._update(db, job_id, now, state="queued", issue_json=None)
                return self._update(
                    db,
                    job_id,
                    now,
                    state="preparing_failed",
                    remote_draft_id=remote_draft_id,
                    issue_json=_issue_json(_RECOVERY_ISSUES["preparing_failed"]),
                )
        except sqlite3.IntegrityError:
            raise InputError("Este rascunho do portal já está vinculado a outro protocolo.") from None

    # Deletion of the remote draft: a durable, exclusive ``deleting`` state under its own lease.

    def begin_delete(
        self, tenant: str, job_id: str, owner: str, ttl_seconds: float, *, clock: Clock | None = None
    ) -> FilingJob:
        """Enter ``deleting`` with a new fencing token. Refused while a run (preparation, submit, another deletion)
        holds the job or the remote draft."""
        _check_owner(owner)
        with self._write() as db:
            now = self._now(clock)
            row = self._row(db, tenant, job_id)
            if self._busy(row, now):
                raise FilingBusy("A preparação, o envio ou a exclusão deste protocolo está em andamento.")
            if row["state"] not in _DELETABLE or row["remote_draft_id"] is None:
                raise InputError("Este rascunho não pode ser excluído neste estado.")
            found = row_issue(row)
            if found is not None and found.code == "filing_delete_uncertain":
                raise InputError(
                    "Uma exclusão anterior deste rascunho ficou incerta.",
                    code="filing_delete_uncertain",
                    next_step=ISSUE_NEXT_STEPS["filing_delete_uncertain"],
                    actor="user",
                )
            token, until = secrets.token_hex(16), now + ttl_seconds
            self._lock_remote(db, tenant, row["portal"], row["remote_draft_id"], token, until, now)
            self._audit(db, job_id, "deleting", token, now, row["state"])
            self._event(db, job_id, now, "lifecycle", "deleting")
            return self._update(
                db,
                job_id,
                now,
                state="deleting",
                lease_owner=owner,
                lease_token=token,
                lease_until=until,
                heartbeat_at=now,
                progress_json=self._progress(row, delete_from=row["state"]),
            )

    def finish_delete(
        self,
        tenant: str,
        job_id: str,
        token: str,
        outcome: Literal["deleted", "refused", "uncertain"],
        *,
        clock: Clock | None = None,
    ) -> FilingJob:
        """``deleted``; ``refused`` only when the portal refused before any effect (the previous state returns);
        ``uncertain`` otherwise: the job needs a person to check the portal."""
        with self._write() as db:
            now = self._now(clock)
            row = self._fenced(db, tenant, job_id, token, now, ("deleting",))
            if outcome == "deleted":
                return self._finish(db, row, token, "deleted", now, event="deleted", found=None)
            if outcome == "refused":
                previous = json.loads(row["progress_json"]).get("delete_from")
                if previous not in _DELETABLE:
                    raise InputError("Estado anterior à exclusão desconhecido.")
                return self._finish(db, row, token, previous, now, event="delete_refused", found=row_issue(row))
            return self._finish(
                db, row, token, "needs_human", now, event="delete_uncertain", found=_RECOVERY_ISSUES["needs_human"]
            )

    # Recovery

    def recover_expired_leases(self, *, clock: Clock | None = None) -> list[tuple[str, str, str]]:
        """Settle every job whose run stopped renewing. Returns ``(tenant, job_id, new_state)`` of each one.

        ``creating_remote`` becomes ``creation_ambiguous`` (a draft may exist: a person reconciles before any retry),
        ``queued`` and ``preparing`` become ``preparing_failed`` (resumable from the completed phases), ``sending``
        becomes ``ambiguous`` (the receipt is checked before anything else) and ``deleting`` becomes ``needs_human``
        (the draft may be gone).
        """
        recovered = []
        with self._write() as db:
            now = self._now(clock)
            rows = db.execute(
                "select * from preparation_jobs where lease_until is not null and lease_until <= ? order by updated",
                (now,),
            ).fetchall()
            for row in rows:
                job_id, state = row["id"], row["state"]
                db.execute(
                    "delete from remote_draft_locks where tenant = ? and lock_token = ?",
                    (row["tenant"], row["lease_token"]),
                )
                target = _EXPIRED.get(state)
                if target is None:
                    db.execute(
                        "update preparation_jobs set lease_owner = null, lease_token = null, lease_until = null "
                        "where id = ?",
                        (job_id,),
                    )
                    continue
                found = _RECOVERY_ISSUES[target]
                self._audit(db, job_id, "lease_expired", SYSTEM_ACTOR, now, f"{state}->{target}")
                self._event(db, job_id, now, "lifecycle", "lease_expired", status="warning", error_code=found.code)
                self._update(
                    db,
                    job_id,
                    now,
                    state=target,
                    issue_json=_issue_json(found),
                    lease_owner=None,
                    lease_token=None,
                    lease_until=None,
                    progress_json=self._progress(row, current_phase=None),
                )
                recovered.append((row["tenant"], job_id, target))
            db.execute("delete from remote_draft_locks where lease_until <= ?", (now,))
        return recovered


def row_issue(row: sqlite3.Row) -> FilingIssue | None:
    found = row["issue_json"]
    return FilingIssue.model_validate_json(found) if found else None
