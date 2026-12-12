"""SQLite schema, migrations, and shared connection management."""

import hashlib
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Self

from jurisync.core.filing.store import SCHEMA as PREPARATION_SCHEMA

SCHEMA = """
create table if not exists tenants (
    id text primary key,
    name text not null,
    customer text not null default '',
    connectors text not null default 'pje',
    created integer not null,
    mode text not null default 'hosted',
    reason text not null default ''
);
create table if not exists retired_tenant_ids (id text primary key);
create trigger if not exists reject_retired_tenant_insert before insert on tenants
when exists (select 1 from retired_tenant_ids where id = new.id)
begin
    select raise(abort, 'Tenant ID is permanently reserved');
end;
create trigger if not exists reject_retired_tenant_update before update of id on tenants
when exists (select 1 from retired_tenant_ids where id = new.id)
begin
    select raise(abort, 'Tenant ID is permanently reserved');
end;
create trigger if not exists reserve_removed_tenant_id after delete on tenants
begin
    insert or ignore into retired_tenant_ids (id) values (old.id);
end;
create table if not exists users (
    email text primary key,
    tenant text not null references tenants(id) on delete cascade,
    password text not null,
    created integer not null,
    must_change integer not null default 0
);
create table if not exists user_mfa (
    email text primary key references users(email) on delete cascade,
    secret text not null,
    recovery text not null,
    last_step integer not null
);
create table if not exists mfa_failures (
    bucket text primary key,
    failures integer not null,
    until real not null
);
create table if not exists clients (
    client_id text primary key,
    info text not null,
    created integer not null
);
create table if not exists codes (
    digest text primary key,
    tenant text not null,
    record text not null,
    expires real not null,
    subject text not null default ''
);
create table if not exists oauth_pending (
    digest text primary key,
    browser_digest text not null,
    client_id text not null,
    client_name text,
    params text not null,
    expires real not null,
    verified_email text,
    verified_tenant text,
    credential_digest text
);
create index if not exists oauth_pending_by_expiry on oauth_pending (expires);
create table if not exists document_upload_links (
    digest text primary key,
    tenant text not null references tenants(id) on delete cascade,
    connector text not null,
    extensions text not null,
    max_files integer not null,
    expires real not null
);
create index if not exists document_upload_links_by_expiry on document_upload_links (expires);
create table if not exists filing_upload_links (
    id text primary key,
    token_digest text unique,
    tenant text not null,
    email text not null,
    expires real not null,
    artifact_ids text,
    foreign key (tenant, email) references users(tenant, email) on delete cascade
);
create index if not exists filing_upload_links_by_expiry on filing_upload_links (expires);
create trigger if not exists remove_filing_upload_links_on_move before update of tenant on users
when old.tenant <> new.tenant
begin
    delete from filing_upload_links where tenant = old.tenant and email = old.email;
end;
drop table if exists web_sessions;
create table if not exists audit (
    id integer primary key autoincrement,
    at integer not null,
    tenant text not null,
    actor text not null,
    action text not null,
    detail text not null default ''
);
create table if not exists calls (
    id integer primary key autoincrement,
    at integer not null,
    tenant text not null,
    user text not null,
    connector text not null,
    tool text not null,
    ok integer not null,
    error text not null default '',
    duration_ms integer not null,
    portal text not null default '',
    reason text not null default '',
    error_code text not null default ''
);
create index if not exists calls_by_tenant on calls (tenant, id);
create index if not exists calls_by_time on calls (at);
create table if not exists logins (
    id integer primary key autoincrement,
    at integer not null,
    tenant text not null,
    portal text not null,
    reason text not null,
    duration_ms integer not null
);
create index if not exists logins_by_time on logins (at);
create table if not exists portal_checks (
    tenant text not null,
    portal text not null,
    ok integer not null,
    message text not null,
    at integer not null,
    primary key (tenant, portal)
);
create table if not exists login_refusals (
    tenant text not null,
    portal text not null,
    signature text not null,
    reason text not null,
    refusals integer not null,
    refused_at real not null,
    next_at real not null, -- legacy: 0 on rows written since refusals stopped waiting (``access.StoredRefusals``)
    counted text not null default '[]',
    primary key (tenant, portal)
);
-- The state of an account at an SSO several portals share (core.login_refusals): ``account`` and each of ``secrets``
-- only sealed with the vault key, ``sso`` its host and realm.
create table if not exists login_refusal_accounts (
    tenant text not null,
    account text not null,
    sso text not null,
    reason text not null,
    refusals integer not null,
    refused_at real not null,
    counted text not null default '[]',
    secrets text not null default '[]',
    primary key (tenant, account)
);
-- The court hosts the server paces (core.throttle), shared by every office: no request goes to ``host`` before
-- ``until``; ``status`` is the HTTP status of the block that started it, 0 when the operator set it.
create table if not exists portal_cooldowns (
    host text primary key,
    until real not null,
    since real not null,
    status integer not null
);
-- One row per request sent to a paced host, kept for an hour: its hourly budget.
create table if not exists portal_requests (
    host text not null,
    at real not null
);
create index if not exists portal_requests_by_host on portal_requests (host, at);
create table if not exists filing_jobs (
    id text primary key,
    tenant text not null,
    user text not null,
    portal text not null,
    process_hash text not null,
    state text not null check (state in ('draft', 'ready', 'confirmed', 'sending', 'submitted', 'ambiguous', 'failed')),
    idempotency_key text not null,
    draft_hash text,
    receipt_ref text,
    created real not null,
    updated real not null,
    process_key_id text,
    unique (tenant, idempotency_key)
);
create index if not exists filing_jobs_by_identity on filing_jobs (tenant, portal, draft_hash)
    where state in ('confirmed', 'sending', 'ambiguous', 'submitted');
create table if not exists filing_audit (
    id integer primary key autoincrement check (id > 0),
    job_id text not null references filing_jobs(id),
    event text not null,
    actor text not null,
    at real not null,
    detail text not null
);
create table if not exists vault_rotations (
    id text primary key,
    tenant text not null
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
create table if not exists tokens (
    digest text primary key,
    kind text not null,
    client_id text not null,
    tenant text not null,
    subject text not null,
    scopes text not null,
    resource text,
    expires integer not null,
    pair text not null,
    family text not null default '',
    rotated integer not null default 0
);
create unique index if not exists users_by_tenant_email on users (tenant, email);
create table if not exists filing_permissions (
    tenant text not null,
    email text not null,
    portal text not null,
    user_ref text not null,
    primary key (tenant, email, portal),
    foreign key (tenant, email) references users(tenant, email) on delete cascade
);
create table if not exists filing_snapshots (
    job_id text primary key references filing_jobs(id),
    tenant text not null references tenants(id) on delete cascade,
    ciphertext text not null
);
create index if not exists filing_snapshots_by_tenant on filing_snapshots (tenant);
"""


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class StoreDatabase:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        # serve, jurisync-admin and backup.sh open this file from separate processes: readers never block the writer,
        # and a writer waits for another instead of failing with "database is locked".
        self._db.execute("pragma busy_timeout = 5000")
        self._db.execute("pragma journal_mode = wal")
        # With the WAL a commit is appended and synced at the next checkpoint: a crash of the machine may lose the last
        # call-log lines, never the file's consistency. FULL synced the disk once per tool call.
        self._db.execute("pragma synchronous = normal")
        self._db.execute("pragma foreign_keys = on")
        self._lock = threading.RLock()
        with self._db:
            self._db.executescript("begin immediate;\n" + SCHEMA + PREPARATION_SCHEMA)
            scrub_codes = self._migrate()
        if scrub_codes:
            # Rebuild free pages that may still contain legacy codes, then flush the clean pages and discard old frames.
            self._db.execute("vacuum")
            if self._db.execute("pragma wal_checkpoint(truncate)").fetchone()[0]:
                self._db.close()
                raise sqlite3.OperationalError(
                    "OAuth code cleanup needs a WAL checkpoint; close other readers and retry"
                )
            self._db.execute("pragma user_version = 4")
        # Reads have their own connections: with the WAL a reader never waits for the writer. One answers the lookups
        # of every request (office, token, user), the other the operator's lists and counts, so checking a token queues
        # neither behind a call being logged nor behind a report over 90 days of calls.
        self._reader, self._read_lock = self._read_only(), threading.Lock()
        self._reports, self._report_lock = self._read_only(), threading.Lock()

    def _read_only(self):
        connection = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("pragma busy_timeout = 5000")
        connection.execute("pragma query_only = on")
        return connection

    def close(self) -> None:
        for connection, lock in (
            (self._db, self._lock),
            (self._reader, self._read_lock),
            (self._reports, self._report_lock),
        ):
            with lock:
                connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _migrate(self):
        for table, column, definition in (
            ("tenants", "mode", "text not null default 'hosted'"),  # stores created before local-only offices existed
            ("tenants", "reason", "text not null default ''"),
            ("tenants", "require_mfa", "integer not null default 0"),
            ("calls", "portal", "text not null default ''"),  # and before the monitoring API
            ("calls", "reason", "text not null default ''"),
            ("calls", "error_code", "text not null default ''"),  # and before errors had one format
            ("users", "must_change", "integer not null default 0"),  # and before users could choose their own
            ("users", "admin", "integer not null default 0"),
            ("users", "mfa_epoch", "integer not null default 0"),
            ("user_mfa", "alert_failures", "integer not null default 0"),
            ("user_mfa", "alert_until", "real not null default 0"),
            ("user_mfa", "totp_failures", "integer not null default 0"),
            ("oauth_pending", "change_password", "integer not null default 1"),  # all previously verified stages
            ("oauth_pending", "mfa_failures", "integer not null default 0"),
            ("oauth_pending", "mfa_retry_at", "real not null default 0"),
            ("codes", "subject", "text not null default ''"),  # and before a new password ended pending codes
            ("tokens", "family", "text not null default ''"),  # and before a reused refresh token ended its family
            ("tokens", "rotated", "integer not null default 0"),
        ):
            if column not in {row["name"] for row in self._db.execute(f"pragma table_info({table})")}:
                self._db.execute(f"alter table {table} add column {column} {definition}")
        if self._db.execute("select 1 from sqlite_master where type = 'table' and name = 'mfa_ip_failures'").fetchone():
            self._db.execute("insert or ignore into mfa_failures select bucket, failures, until from mfa_ip_failures")
            self._db.execute("drop table mfa_ip_failures")
        version = self._db.execute("pragma user_version").fetchone()[0]
        if version < 1:
            # Once: an earlier version marked every existing user, and every new one, for a forced change. No user is
            # forced to change the password any more.
            self._db.execute("update users set must_change = 0")
        if version < 4:
            # Earlier code and token writes could race with password changes or removal of a user.
            self._db.execute("delete from codes")
            self._db.execute("delete from tokens")
        return version < 4

    def _run(self, sql, *args):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group writes on this connection. BEGIN IMMEDIATE serializes them with writers in other processes."""
        with self._lock, self._db:
            self._db.execute("begin immediate")
            yield

    def _read(self, sql, *args):
        """A lookup on its read connection: it sees every statement already committed by ``_run``."""
        with self._read_lock:
            return self._reader.execute(sql, args).fetchall()

    def _report(self, sql, *args):
        """A list or a count for the operator, on the connection that never holds up a request's lookups."""
        with self._report_lock:
            return self._reports.execute(sql, args).fetchall()
