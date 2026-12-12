"""Tenants, their users, and OAuth state, in one SQLite file.

A tenant is one office (one set of portal credentials in the vault). A user signs in with an e-mail and password and
belongs to exactly one tenant; every token issued to that user acts for that tenant only. Tokens and authorization codes
are stored as SHA-256 hashes, so a copy of this file does not let anyone call the server.
"""

import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self, TypedDict, cast

import pyotp
from cryptography.exceptions import InvalidTag

from jurisync.core.errors import InputError, NotEnabled
from jurisync.core.filing import filing_author_message
from jurisync.core.filing.store import SCHEMA as PREPARATION_SCHEMA
from jurisync.core.filing.store import preparation_context
from jurisync.hosted.throttle import WINDOW
from jurisync.hosted.vault import Vault, require_tenant_id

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

# Tool calls and logins are kept this long, then dropped by ``purge``.
CALLS_KEPT = 90 * 24 * 3600
FILING_UPLOAD_HISTORY = 24 * 3600
FILING_UPLOAD_MAX_FILES = 10
_ACTIVE_FILING_UPLOAD = (
    "l.token_digest = ? and l.expires > ? "
    "and exists (select 1 from filing_permissions p join tenants t on t.id = p.tenant "
    "where p.tenant = l.tenant and p.email = l.email and t.mode = 'hosted')"
)
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
MIN_PASSWORD = 12
MFA_REQUEST_FAILURES = 5
MFA_ALERT_FAILURES = 10
TOTP_ACCOUNT_MAX_FAILURES = 20  # consecutive failures, with no time window
TOTP_IP_ACCOUNT_MAX_FAILURES = 10
TOTP_IP_MAX_FAILURES = 120  # shared by all accounts at this address
RECOVERY_ACCOUNT_MAX_FAILURES = 5
RECOVERY_IP_MAX_FAILURES = 10
FILING_REFERENCE = re.compile(r"[0-9a-f]{32}")
FILING_PREVIOUS_STATE = {
    "ready": "draft",
    "confirmed": "ready",
    "sending": "confirmed",
    "submitted": "sending",
    "ambiguous": "sending",
    "failed": "sending",
}
# The audit actor of a transition the server makes on its own (a submit that never recorded its outcome).
FILING_SYSTEM_ACTOR = "0" * 32
FILING_CONFLICTS = (
    "select distinct state from filing_jobs where tenant = ? and portal = ? and draft_hash = ? "
    "and idempotency_key <> ? and state in ('confirmed', 'sending', 'ambiguous', 'submitted')"
)

MFA_POLICY_SQL = """
    select u.tenant, u.password, u.must_change, u.mfa_epoch, m.secret, m.recovery, m.last_step,
           m.alert_failures, m.alert_until, m.totp_failures,
           (u.admin or t.require_mfa) as required
    from users u join tenants t on t.id = u.tenant left join user_mfa m on m.email = u.email
    where u.email = ?
"""


@dataclass(frozen=True)
class MfaFailure:
    reason: Literal["missing", "required", "invalid", "blocked", "exhausted", "unavailable", "suspended"]
    wait: int = 0
    request_expired: bool = False


def totp_step(secret: str, code: str, now: float) -> int | None:
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    totp = pyotp.TOTP(secret)
    step = int(now) // totp.interval
    for candidate in (step + 1, step, step - 1):
        if candidate >= 0 and hmac.compare_digest(totp.generate_otp(candidate), code):
            return candidate
    return None


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT)
    return f"scrypt${salt.hex()}${derived.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, expected = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    derived = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), **SCRYPT)
    return hmac.compare_digest(derived.hex(), expected)


def client_name(info: str | None) -> str:
    """The name an OAuth client registered with ("Claude", "ChatGPT"); empty when it gave none."""
    try:
        return str(json.loads(info or "{}").get("client_name") or "")
    except ValueError:
        return ""


class Tenant(TypedDict):
    id: str
    name: str
    customer: str
    connectors: list[str]
    created: int
    mode: str
    reason: str
    require_mfa: int


@dataclass(frozen=True)
class DocumentUploadLink:
    tenant: str
    extensions: tuple[str, ...]
    max_files: int


@dataclass(frozen=True)
class FilingUpload:
    tenant: str
    expires: float
    artifact_ids: tuple[str, ...] | None
    max_files: int = FILING_UPLOAD_MAX_FILES


class Store:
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
        self._migrate_filing()
        self._reports.execute("pragma temp_store = memory")
        self.path.chmod(0o600)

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

    def save_document_upload_link(
        self, token: str, tenant: str, connector: str, extensions: Iterable[str], max_files: int, expires: float
    ) -> None:
        self._run(
            "insert into document_upload_links (digest, tenant, connector, extensions, max_files, expires) "
            "values (?, ?, ?, ?, ?, ?)",
            digest(token),
            tenant,
            connector,
            json.dumps(sorted(extensions)),
            max_files,
            expires,
        )

    def document_upload_link(self, token: str) -> DocumentUploadLink | None:
        rows = self._read(
            "select l.tenant, l.extensions, l.max_files from document_upload_links l join tenants t on t.id = l.tenant "
            "where l.digest = ? and l.expires > ? and t.mode = 'hosted' "
            "and instr(',' || t.connectors || ',', ',' || l.connector || ',') > 0",
            digest(token),
            time.time(),
        )
        if not rows:
            return None
        row = rows[0]
        return DocumentUploadLink(row["tenant"], tuple(json.loads(row["extensions"])), row["max_files"])

    def consume_document_upload_link(self, token: str) -> bool:
        with self.transaction():
            if self.document_upload_link(token) is None:
                return False
            self._run("delete from document_upload_links where digest = ?", digest(token))
            return True

    def save_filing_upload_link(self, link_id: str, token: str, tenant: str, email: str, expires: float) -> None:
        self._run(
            "insert into filing_upload_links (id, token_digest, tenant, email, expires) values (?, ?, ?, ?, ?)",
            link_id,
            digest(token),
            tenant,
            email,
            expires,
        )

    @staticmethod
    def _filing_upload(rows: Sequence[sqlite3.Row]) -> FilingUpload | None:
        if not rows:
            return None
        row = rows[0]
        ids = row["artifact_ids"]
        return FilingUpload(row["tenant"], row["expires"], tuple(json.loads(ids)) if ids else None)

    def filing_upload_status(self, link_id: str, tenant: str, email: str) -> FilingUpload | None:
        return self._filing_upload(
            self._read(
                "select tenant, expires, artifact_ids from filing_upload_links where id = ? and tenant = ? and email = ?",
                link_id,
                tenant,
                email,
            )
        )

    def filing_upload_for_token(self, token: str) -> FilingUpload | None:
        return self._filing_upload(
            self._read(
                "select l.tenant, l.expires, l.artifact_ids from filing_upload_links l where " + _ACTIVE_FILING_UPLOAD,
                digest(token),
                time.time(),
            )
        )

    def finish_filing_upload(self, token: str, ids: list[str], expires: float) -> bool:
        return bool(
            self._run(
                "update filing_upload_links as l set token_digest = null, artifact_ids = ?, expires = ? where "
                + _ACTIVE_FILING_UPLOAD
                + " returning 1",
                json.dumps(ids),
                expires,
                digest(token),
                time.time(),
            )
        )

    # Court filing jobs and their append-only history

    def _migrate_filing(self):
        with self._filing_write() as db:
            permissions = {row["name"] for row in db.execute("pragma table_info(filing_permissions)")}
            if "user_ref" not in permissions:
                db.execute("alter table filing_permissions add column user_ref text")
                # Legacy grants did not store an opaque reference on the row.
                db.execute("update filing_permissions set user_ref = lower(hex(randomblob(16)))")
            db.execute("drop trigger if exists revoke_filing_permissions_on_move")
            for name, action, condition in (
                ("move", "update of tenant", "when old.tenant <> new.tenant"),
                ("delete", "delete", ""),
            ):
                db.execute(f"""
                    create trigger if not exists audit_filing_permissions_on_{name} before {action} on users
                    {condition}
                    begin
                        insert into audit (at, tenant, actor, action, detail)
                        select unixepoch(), tenant, 'operador', 'protocolo revogado', portal || ' ' || user_ref
                        from filing_permissions where tenant = old.tenant and email = old.email;
                        delete from filing_permissions where tenant = old.tenant and email = old.email;
                    end
                """)
            columns = {row["name"] for row in db.execute("pragma table_info(filing_jobs)")}
            if "process_key_id" not in columns:
                db.execute("alter table filing_jobs add column process_key_id text")
                # The audit remains addressable by the old ID even if the corresponding office is already gone.
                db.execute(
                    "insert or ignore into retired_tenant_ids (id) "
                    "select distinct j.tenant from filing_jobs j "
                    "where not exists (select 1 from tenants t where t.id = j.tenant)"
                )
            if "confirmation_ref" not in columns:
                db.execute("alter table filing_jobs add column confirmation_ref text")
                db.execute("alter table filing_jobs add column confirmation_expires_at integer")
            if "process_ciphertext" not in columns:
                db.execute("alter table filing_jobs add column process_ciphertext text")
            if "author_ciphertext" not in columns:
                db.execute("alter table filing_jobs add column author_ciphertext text")
            if "confirmation_key_id" not in columns:
                db.execute("alter table filing_jobs add column confirmation_key_id text")
            db.execute(
                "create index if not exists filing_jobs_by_process "
                "on filing_jobs (tenant, portal, process_hash, process_key_id)"
            )

    @contextmanager
    def _filing_write(self):
        """Commit the job and audit together, syncing the WAL before a caller acts on the result."""
        with self._lock:
            self._db.execute("pragma synchronous = full")
            try:
                with self._db:
                    self._db.execute("begin immediate")
                    yield self._db
            finally:
                self._db.execute("pragma synchronous = normal")

    def create_filing_job(
        self,
        tenant: str,
        *,
        user: str,
        portal: str,
        process_hash: str,
        process_key_id: str,
        idempotency_key: str,
        vault: Vault | None = None,
        process_number: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Create a draft for the office or return the job already associated with this idempotency key."""
        if not FILING_REFERENCE.fullmatch(user) or not FILING_REFERENCE.fullmatch(process_hash):
            raise ValueError("Filing user and process references must be vault seals")
        if not FILING_REFERENCE.fullmatch(process_key_id):
            raise ValueError("Filing process key ID must be a vault seal")
        if not portal or not idempotency_key:
            raise ValueError("A portal and an idempotency key are required")
        job_id, ciphertext, author_ciphertext = secrets.token_hex(16), None, None
        if process_number is not None or (vault is not None and author is None):
            if vault is None or not isinstance(process_number, str) or not process_number:
                raise ValueError("Filing process encryption requires the vault and the process number")
            if vault.filing_process_seal(tenant, portal, process_number) != (process_hash, process_key_id):
                raise ValueError("Filing process does not match the active vault seal")
            ciphertext = vault.encrypt_secret(self._filing_context(tenant, job_id), process_number)
        if author is not None:
            if not author or vault is None or vault.seal(filing_author_message(tenant, author)) != user:
                raise ValueError("Filing author does not match the active vault seal")
            author_ciphertext = vault.encrypt_secret(self._filing_author_context(tenant, job_id), author)
        key = digest(f"{tenant}:{idempotency_key}")
        with self._filing_write() as db:
            now = time.time()
            rows = db.execute(
                "insert into filing_jobs "
                "(id, tenant, user, portal, process_hash, process_key_id, state, idempotency_key, created, updated, "
                "process_ciphertext, author_ciphertext) "
                "select ?, id, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ? from tenants where id = ? and mode = 'hosted' "
                "on conflict (tenant, idempotency_key) do nothing returning *",
                (
                    job_id,
                    user,
                    portal,
                    process_hash,
                    process_key_id,
                    key,
                    now,
                    now,
                    ciphertext,
                    author_ciphertext,
                    tenant,
                ),
            ).fetchall()
            if rows:
                job = rows[0]
                db.execute(
                    "insert into filing_audit (job_id, event, actor, at, detail) values (?, 'draft', ?, ?, '')",
                    (job["id"], user, now),
                )
                return self._filing_summary(job)
            job = db.execute(
                "select j.* from filing_jobs j join tenants t on t.id = j.tenant "
                "where j.tenant = ? and j.idempotency_key = ? and t.mode = 'hosted'",
                (tenant, key),
            ).fetchone()
            if job is None:
                raise ValueError("Filing requires a hosted tenant")
            return self._filing_summary(job)

    def filing_job(self, tenant: str, job_id: str) -> dict[str, Any] | None:
        rows = self._read("select * from filing_jobs where tenant = ? and id = ?", tenant, job_id)
        return self._filing_summary(rows[0]) if rows else None

    @staticmethod
    def _filing_summary(row):
        summary = dict(row)
        summary.pop("process_ciphertext")
        summary.pop("author_ciphertext")
        return summary

    @staticmethod
    def _filing_context(tenant, job_id):
        return f"jurisync-filing-process:{tenant}:{job_id}"

    @staticmethod
    def _filing_author_context(tenant, job_id):
        return f"jurisync-filing-author:{tenant}:{job_id}"

    def filing_jobs_for_process(
        self, tenant: str, portal: str, process_number: str, *, vault: Vault
    ) -> list[dict[str, Any]]:
        seals = vault.filing_process_seals(tenant, portal, process_number)
        pairs = ", ".join("(?, ?)" for _ in seals)
        values = [item for pair in seals.items() for item in pair]
        rows = self._read(
            f"with seals(key_id, hash) as (values {pairs}) "
            "select j.* from filing_jobs j where j.tenant = ? and j.portal = ? and exists ("
            "select 1 from seals s where s.hash = j.process_hash "
            "and (j.process_key_id is null or s.key_id = j.process_key_id)) order by j.created, j.id",
            *values,
            tenant,
            portal,
        )
        return [self._filing_summary(row) for row in rows]

    @staticmethod
    def _check_filing_conflicts(rows, allow_duplicate):
        if rows and (allow_duplicate is not True or any(row["state"] != "submitted" for row in rows)):
            raise InputError(
                "Já existe um envio com o mesmo conteúdo neste escritório e portal. Confira o envio anterior."
            )
        return bool(rows)

    def require_filing_available(
        self, tenant: str, portal: str, draft_hash: str, *, idempotency_key: str, allow_duplicate: bool
    ) -> None:
        rows = self._read(FILING_CONFLICTS, tenant, portal, draft_hash, digest(f"{tenant}:{idempotency_key}"))
        self._check_filing_conflicts(rows, allow_duplicate)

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
        confirmation_expires_at: float | None = None,
        confirmation_key_id: str | None = None,
        replace_confirmation: bool = False,
        allow_duplicate: bool = False,
        reconciliation: str | None = None,
        permission_subject: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> dict[str, Any]:
        """Apply and audit a transition. Repeating a submission with the same receipt is idempotent."""
        previous = FILING_PREVIOUS_STATE.get(state)
        if previous is None:
            raise ValueError("Invalid filing job state")
        if not FILING_REFERENCE.fullmatch(actor):
            raise ValueError("Filing actor reference must be a vault seal")
        if (state == "ready") != (draft_hash is not None) or (
            draft_hash is not None and not re.fullmatch(r"[0-9a-f]{64}", draft_hash)
        ):
            raise ValueError("The ready transition requires a SHA-256 draft hash")
        if (state == "submitted") != (receipt_ref is not None) or (
            receipt_ref is not None and not FILING_REFERENCE.fullmatch(receipt_ref)
        ):
            raise ValueError("The submitted transition requires an opaque receipt ID")
        if confirmation_ref is not None and (
            state not in ("confirmed", "sending") or not FILING_REFERENCE.fullmatch(confirmation_ref)
        ):
            raise ValueError("Invalid filing confirmation reference")
        if (state == "confirmed" and confirmation_ref is not None) != (confirmation_expires_at is not None):
            raise ValueError("A confirmation reference requires an expiry when issued")
        if confirmation_key_id is not None and (
            state != "confirmed" or confirmation_ref is None or not FILING_REFERENCE.fullmatch(confirmation_key_id)
        ):
            raise ValueError("Invalid filing confirmation key ID")
        if reconciliation is not None:
            if (state, reconciliation) not in (
                ("failed", "human_not_submitted"),
                ("submitted", "portal_receipt"),
            ):
                raise ValueError("Invalid filing reconciliation")
            if reconciliation == "human_not_submitted":
                previous = "ambiguous"
        with self._filing_write() as db:
            job = db.execute(
                "select j.* from filing_jobs j join tenants t on t.id = j.tenant "
                "where j.tenant = ? and j.id = ? and t.mode = 'hosted'",
                (tenant, job_id),
            ).fetchone()
            if job is None:
                raise ValueError("Filing job missing or transition invalid for its current state")
            if (
                permission_subject is not None
                and not db.execute(
                    "select 1 from filing_permissions where tenant = ? and email = ? and portal = ?",
                    (tenant, permission_subject, job["portal"]),
                ).fetchone()
            ):
                raise NotEnabled("Usuário sem permissão para protocolar neste escritório e portal.")
            if state == "submitted" and job["state"] == "submitted" and job["receipt_ref"] == receipt_ref:
                return self._filing_summary(job)
            if reconciliation == "portal_receipt" and job["state"] == "ambiguous":
                previous = "ambiguous"
            if (
                reconciliation == "portal_receipt"
                and job["state"] == "failed"
                and db.execute(
                    "select 1 from filing_audit where job_id = ? and event = 'failed' and detail = 'human_not_submitted'",
                    (job_id,),
                ).fetchone()
            ):
                # A receipt arriving after the lawyer attested no filing: positive evidence wins over the attestation.
                previous = "failed"
            event = state
            if state == "confirmed" and confirmation_ref is not None:
                at = clock()
                if job["state"] == "confirmed":
                    expiry = job["confirmation_expires_at"]
                    if not replace_confirmation and expiry is not None and at < expiry:
                        raise InputError("O rascunho já tem uma confirmação válida.")
                    previous, event = "confirmed", "confirmation_renewed"
                if confirmation_expires_at is not None and at >= confirmation_expires_at:
                    raise InputError("A confirmação expirou. Confirme o rascunho novamente.")
            if job["state"] != previous:
                raise InputError("O rascunho mudou de estado. Confira o envio antes de tentar novamente.")

            if state == "sending":
                stored_ref = job["confirmation_ref"]
                if not hmac.compare_digest(stored_ref or "", confirmation_ref or ""):
                    raise InputError("Token de confirmação inválido para este rascunho. Confirme novamente se expirou.")
                allow_duplicate = (
                    db.execute(
                        "select 1 from filing_audit where job_id = ? and event = 'duplicate_confirmed' limit 1",
                        (job_id,),
                    ).fetchone()
                    is not None
                )
            if state in ("ready", "confirmed", "sending"):
                rows = db.execute(
                    FILING_CONFLICTS, (tenant, job["portal"], draft_hash or job["draft_hash"], job["idempotency_key"])
                ).fetchall()
                duplicate = self._check_filing_conflicts(rows, allow_duplicate)
            else:
                duplicate = False

            if state == "sending" and confirmation_ref is not None and clock() >= job["confirmation_expires_at"]:
                raise InputError("Token de confirmação expirado. Confirme o rascunho novamente.")
            now = time.time()
            saved = db.execute(
                "update filing_jobs set state = ?, updated = ?, "
                "draft_hash = coalesce(?, draft_hash), receipt_ref = coalesce(?, receipt_ref), "
                "confirmation_ref = ?, confirmation_expires_at = ?, confirmation_key_id = ? where id = ? returning *",
                (
                    state,
                    now,
                    draft_hash,
                    receipt_ref,
                    confirmation_ref if state == "confirmed" else None,
                    confirmation_expires_at,
                    confirmation_key_id,
                    job_id,
                ),
            ).fetchall()
            db.execute(
                "insert into filing_audit (job_id, event, actor, at, detail) values (?, ?, ?, ?, ?)",
                (job_id, event, actor, now, reconciliation or previous),
            )
            if state == "confirmed" and duplicate:
                db.execute(
                    "insert into filing_audit (job_id, event, actor, at, detail) values (?, 'duplicate_confirmed', ?, ?, '')",
                    (job_id, actor, now),
                )
            return self._filing_summary(saved[0])

    def mark_sending_ambiguous(
        self, tenant: str, job_id: str, *, actor: str, stale_before: float
    ) -> dict[str, Any] | None:
        """Move a job left in ``sending`` since before ``stale_before`` to ``ambiguous``, audited as ``stale_sending``.

        Returns the updated job, or None when it is not (or no longer) a stale ``sending``: a live submit keeps its state.
        """
        if not FILING_REFERENCE.fullmatch(actor):
            raise ValueError("Filing actor reference must be a vault seal")
        with self._filing_write() as db:
            saved = db.execute(
                "update filing_jobs set state = 'ambiguous', updated = ? "
                "where tenant = ? and id = ? and state = 'sending' and updated <= ? returning *",
                (time.time(), tenant, job_id, stale_before),
            ).fetchall()
            if not saved:
                return None
            db.execute(
                "insert into filing_audit (job_id, event, actor, at, detail) "
                "values (?, 'ambiguous', ?, ?, 'stale_sending')",
                (job_id, actor, saved[0]["updated"]),
            )
            return self._filing_summary(saved[0])

    def touch_sending(self, tenant: str, job_id: str) -> bool:
        """Mark a submit still in flight: a live ``sending`` job is never swept as stale. False once it left sending."""
        with self._filing_write() as db:
            return bool(
                db.execute(
                    "update filing_jobs set updated = ? where tenant = ? and id = ? and state = 'sending'",
                    (time.time(), tenant, job_id),
                ).rowcount
            )

    def recover_stale_sending(self, stale_before: float) -> list[tuple[str, str]]:
        """Sweep every office for submits that never recorded an outcome. Returns ``(tenant, job_id)`` of each one moved."""
        rows = self._read(
            "select tenant, id from filing_jobs where state = 'sending' and updated <= ? order by updated", stale_before
        )
        return [
            (row["tenant"], row["id"])
            for row in rows
            if self.mark_sending_ambiguous(
                row["tenant"], row["id"], actor=FILING_SYSTEM_ACTOR, stale_before=stale_before
            )
        ]

    def filing_audit(self, tenant: str, job_id: str) -> list[dict[str, Any]]:
        rows = self._read(
            "select a.* from filing_audit a join filing_jobs j on j.id = a.job_id "
            "where j.tenant = ? and j.id = ? order by a.id",
            tenant,
            job_id,
        )
        return [dict(row) for row in rows]

    # Master key rotation

    def vault_tenants(self) -> set[str]:
        return {
            row[0]
            for row in self._read(
                "select id from tenants union select tenant from filing_jobs union select tenant from preparation_jobs"
            )
        }

    def rotate_vault_tenant(
        self, vault: Vault, tenant: str, process_map: Mapping[str, str], *, author_map: Mapping[str, str] | None = None
    ) -> None:
        from jurisync.hosted.access import StoredRefusals

        if vault.store_path.resolve() != self.path.resolve():
            raise ValueError("Vault rotation must use the corresponding store")
        rotation = secrets.token_hex(16)
        prefix = vault.key_id + "."
        with vault.locked(tenant):
            with self._filing_write() as db:
                self._rotate_filing_processes(db, vault, tenant, process_map, prefix)
                self._rotate_filing_authors(db, vault, tenant, author_map or {}, prefix)
                self._rotate_preparations(db, vault, tenant, prefix)
                for snapshot in db.execute(
                    "select job_id, ciphertext from filing_snapshots where tenant = ?", (tenant,)
                ):
                    if not snapshot["ciphertext"].startswith(prefix):
                        context = self.filing_snapshot_context(tenant, snapshot["job_id"])
                        payload = vault.decrypt_secret(context, snapshot["ciphertext"])
                        db.execute(
                            "update filing_snapshots set ciphertext = ? where job_id = ?",
                            (vault.encrypt_secret(context, payload), snapshot["job_id"]),
                        )
                StoredRefusals(self, vault).reseal_tenant(tenant)
                for mfa in db.execute(
                    "select m.email, m.secret from user_mfa m join users u on u.email = m.email where u.tenant = ?",
                    (tenant,),
                ).fetchall():
                    context = self._mfa_context(tenant, mfa["email"])
                    secret = vault.decrypt_secret(context, mfa["secret"])
                    if not mfa["secret"].startswith(prefix):
                        db.execute(
                            "update user_mfa set secret = ? where email = ?",
                            (vault.encrypt_secret(context, secret), mfa["email"]),
                        )
                current = vault.stage_rotation(tenant, rotation)
                if current is not None:
                    db.execute("insert into vault_rotations (id, tenant) values (?, ?)", (rotation, tenant))
            if current is not None:
                vault.finish_rotation(tenant, current)

    @staticmethod
    def _rotate_preparations(db: sqlite3.Connection, vault: Vault, tenant: str, prefix: str) -> None:
        for row in db.execute("select job_id, payload_json from preparation_snapshots where tenant = ?", (tenant,)):
            job_id, ciphertext = row
            if not ciphertext.startswith(prefix):
                context = preparation_context(tenant, job_id, "snapshot")
                db.execute(
                    "update preparation_snapshots set payload_json = ? where job_id = ? and tenant = ?",
                    (vault.encrypt_secret(context, vault.decrypt_secret(context, ciphertext)), job_id, tenant),
                )
        for row in db.execute(
            "select id, remote_draft_locator from preparation_jobs where tenant = ? and remote_draft_locator is not null",
            (tenant,),
        ):
            job_id, ciphertext = row
            if not ciphertext.startswith(prefix):
                context = preparation_context(tenant, job_id, "locator")
                db.execute(
                    "update preparation_jobs set remote_draft_locator = ? where id = ? and tenant = ?",
                    (vault.encrypt_secret(context, vault.decrypt_secret(context, ciphertext)), job_id, tenant),
                )

    def _rotate_filing_processes(self, db, vault, tenant, process_map, prefix):
        for job in db.execute("select * from filing_jobs where tenant = ?", (tenant,)).fetchall():
            job_id, portal = job["id"], job["portal"]
            ciphertext, key_id = job["process_ciphertext"], job["process_key_id"]
            if key_id == vault.key_id and (not ciphertext or ciphertext.startswith(prefix)):
                continue
            context = self._filing_context(tenant, job_id)
            number = vault.decrypt_secret(context, ciphertext) if ciphertext else process_map.get(job_id)
            if not number:
                raise ValueError(f"Falta o número original do job {job_id}")
            seals = vault.filing_process_seals(tenant, portal, number)
            candidates = seals.values() if key_id is None else (seals.get(key_id) or "",)
            if not any(hmac.compare_digest(candidate, job["process_hash"]) for candidate in candidates):
                raise ValueError(f"O número ou a chave de leitura do job {job_id} não confere com o HMAC")
            db.execute(
                "update filing_jobs set process_hash = ?, process_key_id = ?, process_ciphertext = ? where id = ?",
                (seals[vault.key_id], vault.key_id, vault.encrypt_secret(context, number), job_id),
            )

    def _rotate_filing_authors(self, db, vault, tenant, author_map, prefix):
        users = [row["email"] for row in db.execute("select email from users where tenant = ?", (tenant,))]
        for job in db.execute("select id, user, author_ciphertext from filing_jobs where tenant = ?", (tenant,)):
            job_id, ciphertext = job["id"], job["author_ciphertext"]
            if ciphertext and ciphertext.startswith(prefix):
                continue
            context = self._filing_author_context(tenant, job_id)
            if ciphertext:
                candidates = (vault.decrypt_secret(context, ciphertext),)
            elif job_id in author_map:
                candidates = (author_map[job_id],)
            else:
                candidates = users
            author = next(
                (user for user in candidates if vault.matches_seal(filing_author_message(tenant, user), job["user"])),
                None,
            )
            if author is None:
                raise ValueError(f"Falta um autor original que confira com o HMAC do job {job_id}")
            db.execute(
                "update filing_jobs set user = ?, author_ciphertext = ? where id = ?",
                (vault.seal(filing_author_message(tenant, author)), vault.encrypt_secret(context, author), job_id),
            )

    def vault_rotation_pending(self, vault: Vault) -> bool:
        prefix = vault.key_id + ".%"
        return bool(
            self._read(
                "select 1 from user_mfa where secret not like ? "
                "union all select 1 from filing_jobs where process_key_id is null or process_key_id != ? "
                "or process_ciphertext not like ? or author_ciphertext is null or author_ciphertext not like ? "
                "union all select 1 from filing_snapshots where ciphertext not like ? "
                "union all select 1 from preparation_snapshots where payload_json not like ? "
                "union all select 1 from preparation_jobs where remote_draft_locator not like ? limit 1",
                prefix,
                vault.key_id,
                prefix,
                prefix,
                prefix,
                prefix,
                prefix,
            )
        )

    def vault_confirmations_pending(self, vault: Vault) -> bool:
        return bool(
            self._read(
                "select 1 from filing_jobs where state = 'confirmed' and confirmation_ref is not null "
                "and confirmation_expires_at > ? and (confirmation_key_id is null or confirmation_key_id != ?) limit 1",
                time.time(),
                vault.key_id,
            )
        )

    # Tenants and users

    def require_available_tenant_id(self, tenant: str) -> None:
        require_tenant_id(tenant)
        if self._run("select 1 from retired_tenant_ids where id = ?", tenant):
            raise ValueError(f"Tenant ID {tenant} is permanently reserved")

    def add_tenant(
        self,
        tenant: str,
        name: str,
        *,
        customer: str = "",
        connectors: Iterable[str] = ("pje",),
        mode: str = "hosted",
        reason: str = "",
    ) -> None:
        """``mode="local"``: an office that stays on its own install; it is remembered here with no connectors."""
        require_tenant_id(tenant)
        if mode not in ("hosted", "local"):
            raise ValueError("mode must be hosted or local")
        added = self._run(
            "insert into tenants (id, name, customer, connectors, created, mode, reason) "
            "select ?, ?, ?, ?, ?, ?, ? where not exists (select 1 from retired_tenant_ids where id = ?) returning id",
            tenant,
            name,
            customer,
            "" if mode == "local" else ",".join(connectors),
            int(time.time()),
            mode,
            reason,
            tenant,
        )
        if not added:
            raise ValueError(f"Tenant ID {tenant} is permanently reserved")

    def tenant(self, tenant: str) -> Tenant | None:
        rows = self._read("select * from tenants where id = ?", tenant)
        return self._office(rows[0]) if rows else None

    @staticmethod
    def _office(row: sqlite3.Row) -> Tenant:
        office = dict(row)
        office["connectors"] = [name for name in office["connectors"].split(",") if name]
        return cast(Tenant, office)

    def update_tenant(
        self,
        tenant: str,
        *,
        name: str | None = None,
        connectors: Iterable[str] | None = None,
        mode: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Change an office's display name, connectors or mode; its users, tokens and vault stay.

        A local office never has connectors: setting ``mode="local"`` clears them.
        """
        if name is not None:
            self._run("update tenants set name = ? where id = ?", name, tenant)
        if mode is not None:
            if mode not in ("hosted", "local"):
                raise ValueError("mode must be hosted or local")
            self._run("update tenants set mode = ? where id = ?", mode, tenant)
        if reason is not None:
            self._run("update tenants set reason = ? where id = ?", reason, tenant)
        if connectors is not None:
            self._run("update tenants set connectors = ? where id = ?", ",".join(connectors), tenant)
        self._run("update tenants set connectors = '' where id = ? and mode = 'local' and connectors <> ''", tenant)

    def tenants(self) -> list[Tenant]:
        return [self._office(row) for row in self._read("select * from tenants order by id")]

    def remove_tenant(self, tenant: str) -> None:
        with self.transaction():
            self._run("delete from portal_checks where tenant = ?", tenant)
            self._run("delete from login_refusals where tenant = ?", tenant)
            self._run("delete from login_refusal_accounts where tenant = ?", tenant)
            self._run("delete from calls where tenant = ?", tenant)
            self._run("delete from logins where tenant = ?", tenant)
            self._run("delete from tokens where tenant = ?", tenant)
            self._run("delete from codes where tenant = ?", tenant)
            self._run("delete from oauth_pending where verified_tenant = ?", tenant)
            self._run("delete from preparation_snapshots where tenant = ?", tenant)
            self._run("update preparation_jobs set remote_draft_locator = null where tenant = ?", tenant)
            self._run("delete from tenants where id = ?", tenant)

    def add_user(
        self, email: str, tenant: str, password: str, *, must_change: bool = False, admin: bool = False
    ) -> None:
        """``must_change``: the user has to pick a new password at the next sign-in. No caller sets it today.

        Adding an e-mail that already exists replaces its password (and moves it, when another office is given): as with
        any new password, the tokens and pending codes issued before end.
        """
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"Use a password of at least {MIN_PASSWORD} characters")
        email, hashed = email.strip().lower(), hash_password(password)
        with self.transaction():
            office = self._run("select mode from tenants where id = ?", tenant)
            if not office:
                raise ValueError(f"Unknown tenant {tenant}")
            if office[0]["mode"] == "local":
                raise ValueError(f"{tenant} uses its local install: it has no users on the server")
            self._run(
                "delete from user_mfa where email in (select email from users where email = ? and tenant != ?)",
                email,
                tenant,
            )
            self._run(
                "insert into users (email, tenant, password, created, must_change, admin) values (?, ?, ?, ?, ?, ?) "
                "on conflict(email) do update set tenant = excluded.tenant, password = excluded.password, "
                "must_change = excluded.must_change, "
                "admin = excluded.admin or (users.tenant = excluded.tenant and users.admin)",
                email,
                tenant,
                hashed,
                int(time.time()),
                int(must_change),
                int(admin),
            )
            self._end_grants(email)

    def user_tenant(self, email: str) -> str | None:
        """The office the user belongs to now; None when there is no such user."""
        rows = self._run("select tenant from users where email = ?", email.strip().lower())
        return rows[0]["tenant"] if rows else None

    def credential(self, email: str, password: str) -> tuple[str, str] | None:
        """``(tenant id, stored hash)`` when the password matches, else None. Each password update gets a new hash."""
        rows = self._read("select tenant, password from users where email = ?", email.strip().lower())
        if not rows:
            check_password(password, hash_password("timing-equalizer"))
            return None
        return (rows[0]["tenant"], rows[0]["password"]) if check_password(password, rows[0]["password"]) else None

    def authenticate(self, email: str, password: str) -> str | None:
        """The user's tenant id when the password matches, else None."""
        found = self.credential(email, password)
        return found[0] if found else None

    def users(self, tenant: str | None = None) -> list[dict[str, Any]]:
        sql, args = "select email, tenant, created, admin from users", ()
        if tenant:
            sql, args = sql + " where tenant = ?", (tenant,)
        return [dict(row) for row in self._read(sql + " order by email", *args)]

    def must_change(self, email: str) -> bool:
        """Whether the user has to pick a new password at the next sign-in."""
        rows = self._read("select must_change from users where email = ?", email.strip().lower())
        return bool(rows and rows[0]["must_change"])

    def set_password(self, email: str, password: str, *, must_change: bool = False) -> None:
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"Use a password of at least {MIN_PASSWORD} characters")
        email, hashed = email.strip().lower(), hash_password(password)
        with self.transaction():
            self._run("update users set password = ?, must_change = ? where email = ?", hashed, int(must_change), email)
            self._end_grants(email)

    def remove_user(self, email: str) -> None:
        email = email.strip().lower()
        with self.transaction():
            self._end_grants(email)
            self._run("delete from users where email = ?", email)

    def _end_grants(self, email):
        """Revoke the user's OAuth state in the same write transaction as the account change."""
        self._run("delete from tokens where subject = ?", email)
        self._run("delete from codes where subject = ?", email)
        self._run("delete from oauth_pending where verified_email = ?", email)

    # Jurisync user MFA

    def set_mfa_policy(self, tenant: str, required: bool) -> None:
        with self.transaction():
            changed = self._run(
                "update tenants set require_mfa = ? where id = ? and mode = 'hosted' and require_mfa != ? returning id",
                required,
                tenant,
                required,
            )
            if not changed:
                if not self._run("select 1 from tenants where id = ? and mode = 'hosted'", tenant):
                    raise ValueError("Escritório hospedado desconhecido")
                return
            for user in self._run("select email from users where tenant = ?", tenant):
                self._end_grants(user["email"])
            self.log(tenant, "operador", "política de MFA alterada", "required" if required else "optional")

    def set_user_role(self, email: str, admin: bool) -> None:
        with self.transaction():
            changed = self._run(
                "update users set admin = ?, mfa_epoch = mfa_epoch + 1 where email = ? and admin != ? returning tenant",
                admin,
                email,
                admin,
            )
            if not changed:
                if not self._run("select 1 from users where email = ?", email):
                    raise ValueError("Usuário desconhecido")
                return
            self._end_grants(email)
            self.log(changed[0]["tenant"], "operador", "papel do usuário alterado", email)

    def mfa_status(self, email: str) -> Literal["suspended", "enrolled", "missing", "optional"]:
        rows = self._read(MFA_POLICY_SQL, email)
        if rows and rows[0]["secret"] is not None:
            return "suspended" if rows[0]["totp_failures"] >= TOTP_ACCOUNT_MAX_FAILURES else "enrolled"
        return "missing" if rows and rows[0]["required"] else "optional"

    def mfa_enrollment(self, email: str) -> tuple[str, str, int]:
        rows = self._read(MFA_POLICY_SQL, email)
        if not rows:
            raise ValueError("Usuário desconhecido")
        user = rows[0]
        if user["secret"] is not None:
            raise ValueError("MFA já cadastrado. Redefina-o antes de cadastrar novamente.")
        return user["tenant"], user["password"], user["mfa_epoch"]

    def _mfa_vault(self):
        return Vault.from_config(self.path.parent / "vault")

    @staticmethod
    def _mfa_context(tenant, email):
        return "jurisync-mfa:" + json.dumps([tenant, email])

    def enroll_mfa(self, email: str, enrollment: tuple[str, str, int], secret: str, code: str) -> list[str]:
        step = totp_step(secret, code.strip(), time.time())
        if step is None:
            raise ValueError("Código de confirmação incorreto. Inicie o cadastro novamente.")
        tenant = enrollment[0]
        recovery = [secrets.token_hex(16) for _ in range(8)]
        with self.transaction():
            rows = self._run(MFA_POLICY_SQL, email)
            if not rows or tuple(rows[0][name] for name in ("tenant", "password", "mfa_epoch")) != enrollment:
                raise ValueError("Usuário alterado durante o cadastro. Inicie novamente.")
            if rows[0]["secret"] is not None:
                raise ValueError("MFA já cadastrado")
            encrypted = self._mfa_vault().encrypt_secret(self._mfa_context(tenant, email), secret)
            self._run(
                "insert into user_mfa (email, secret, recovery, last_step) values (?, ?, ?, ?)",
                email,
                encrypted,
                json.dumps([digest(value) for value in recovery]),
                step,
            )
            self._end_grants(email)
            self.log(tenant, "operador", "MFA cadastrado", email)
        return recovery

    def reset_mfa(self, email: str) -> None:
        with self.transaction():
            changed = self._run("update users set mfa_epoch = mfa_epoch + 1 where email = ? returning tenant", email)
            if not changed:
                raise ValueError("Usuário desconhecido")
            self._run("delete from user_mfa where email = ?", email)
            self._end_grants(email)
            self.log(changed[0]["tenant"], "operador", "MFA redefinido", email)

    def _audit_mfa_failure(self, user, email, now):
        until = user["alert_until"]
        failures = user["alert_failures"] if until > now else 0
        if failures >= MFA_ALERT_FAILURES:
            return
        failures += 1
        self._run(
            "update user_mfa set alert_failures = ?, alert_until = ? where email = ?",
            failures,
            until if until > now else now + WINDOW,
            email,
        )
        if failures == MFA_ALERT_FAILURES:
            self.log(
                user["tenant"],
                "sistema",
                "muitas falhas de MFA",
                f"{failures} falhas após senha válida indicam possível vazamento de senha.",
            )

    def _attempt_mfa(self, user, email, pending, address, code, now):
        code = code.strip().lower()
        is_recovery = bool(re.fullmatch(r"[0-9a-f]{32}", code))
        account = (email, user["mfa_epoch"])
        totp_bucket = digest("totp-account:" + json.dumps((address, *account)))
        if is_recovery:
            buckets = (
                (digest("recovery-account:" + json.dumps(account)), RECOVERY_ACCOUNT_MAX_FAILURES),
                (digest(f"recovery:{address}"), RECOVERY_IP_MAX_FAILURES),
            )
        else:
            if user["totp_failures"] >= TOTP_ACCOUNT_MAX_FAILURES:
                return MfaFailure("suspended")
            if pending["mfa_retry_at"] > now:
                return MfaFailure("blocked", math.ceil(pending["mfa_retry_at"] - now))
            buckets = ((totp_bucket, TOTP_IP_ACCOUNT_MAX_FAILURES), (digest(f"totp:{address}"), TOTP_IP_MAX_FAILURES))

        counters = []
        for bucket, limit in buckets:
            rows = self._run("select failures, until from mfa_failures where bucket = ? and until > ?", bucket, now)
            failures, until = (rows[0]["failures"], rows[0]["until"]) if rows else (0, now + WINDOW)
            counters.append((bucket, limit, failures, until))
        blocked_until = max((until for _, limit, failures, until in counters if failures >= limit), default=now)
        if blocked_until > now:
            return MfaFailure("blocked", math.ceil(blocked_until - now))

        recovery = user["recovery"]
        step = None
        recovered = False
        if is_recovery:
            codes = json.loads(recovery)
            hashed = digest(code)
            if hashed in codes:
                codes.remove(hashed)
                recovery = json.dumps(codes)
                recovered = True
        elif re.fullmatch(r"[0-9]{6}", code):
            try:
                secret = self._mfa_vault().decrypt_secret(self._mfa_context(user["tenant"], email), user["secret"])
                step = totp_step(secret, code, now)
            except (InvalidTag, RuntimeError, ValueError):
                return MfaFailure("unavailable")

        if not recovered and (step is None or step <= user["last_step"]):
            for bucket, _, failures, until in counters:
                self._run(
                    "insert into mfa_failures (bucket, failures, until) values (?, ?, ?) "
                    "on conflict(bucket) do update set failures = excluded.failures, until = excluded.until",
                    bucket,
                    failures + 1,
                    until,
                )
            self._audit_mfa_failure(user, email, now)
            if is_recovery:
                wait_until = max(
                    (until for _, limit, failures, until in counters if failures + 1 >= limit), default=now
                )
                return MfaFailure("invalid", math.ceil(wait_until - now))

            consecutive = user["totp_failures"] + 1
            self._run("update user_mfa set totp_failures = ? where email = ?", consecutive, email)
            failures = pending["mfa_failures"] + 1
            exhausted = failures >= MFA_REQUEST_FAILURES
            wait = 2**failures
            if exhausted:
                self._run("delete from oauth_pending where digest = ?", pending["digest"])
            else:
                self._run(
                    "update oauth_pending set mfa_failures = ?, mfa_retry_at = ? where digest = ?",
                    failures,
                    now + wait,
                    pending["digest"],
                )
            if consecutive == TOTP_ACCOUNT_MAX_FAILURES:
                self.log(
                    user["tenant"],
                    "sistema",
                    "TOTP suspenso",
                    f"{consecutive} falhas consecutivas após senha válida indicam possível vazamento de senha.",
                )
                return MfaFailure("suspended", request_expired=exhausted)
            if exhausted:
                return MfaFailure("exhausted")
            return MfaFailure("invalid", wait)

        self._run(
            "update user_mfa set recovery = ?, last_step = ?, totp_failures = 0 where email = ?",
            recovery,
            step if step is not None else user["last_step"],
            email,
        )
        # Keep the address-wide counters so signing in to one account cannot clear a scan of others.
        self._run("delete from mfa_failures where bucket in (?, ?)", totp_bucket, buckets[0][0])
        return None

    # OAuth clients, pending sign-ins, codes and tokens

    def save_client(self, client_id: str, info_json: str) -> None:
        self._run(
            "insert into clients (client_id, info, created) values (?, ?, ?) "
            "on conflict(client_id) do update set info = excluded.info",
            client_id,
            info_json,
            int(time.time()),
        )

    def client(self, client_id: str) -> str | None:
        rows = self._read("select info from clients where client_id = ?", client_id)
        return rows[0]["info"] if rows else None

    def prune_clients(self, cap: int) -> int:
        """Past ``cap`` registered clients, forget the oldest ones that hold no live token. Returns how many went."""
        excess = self._run("select count(*) as total from clients")[0]["total"] - cap
        if excess <= 0:
            return 0
        idle = self._run(
            "select client_id from clients where not exists ("
            "select 1 from tokens where tokens.client_id = clients.client_id and tokens.expires >= ? "
            "and tokens.kind in ('access', 'refresh')"
            ") order by created, rowid limit ?",
            int(time.time()),
            excess,
        )
        for row in idle:
            self._run("delete from clients where client_id = ?", row["client_id"])
        return len(idle)

    def save_pending(
        self, request_id: str, browser: str, client_id: str, client_name: str | None, params: str, ttl: float, cap: int
    ) -> None:
        with self.transaction():
            now = time.time()
            self._run("delete from oauth_pending where expires < ?", now)
            self._run(
                "insert into oauth_pending (digest, browser_digest, client_id, client_name, params, expires) "
                "values (?, ?, ?, ?, ?, ?)",
                digest(request_id),
                digest(browser),
                client_id,
                client_name,
                params,
                now + ttl,
            )
            self._run(
                "delete from oauth_pending where rowid in "
                "(select rowid from oauth_pending order by rowid desc limit -1 offset ?)",
                cap,
            )

    def pending(self, request_id: str) -> sqlite3.Row | None:
        rows = self._read(
            "select p.*, u.password as current from oauth_pending p "
            "left join users u on u.email = p.verified_email and u.tenant = p.verified_tenant "
            "where p.digest = ? and p.expires >= ?",
            digest(request_id),
            time.time(),
        )
        return rows[0] if rows else None

    def verify_pending(
        self, request_id: str, email: str, tenant: str, current: str, change_password: bool = True
    ) -> bool:
        return bool(
            self._run(
                "update oauth_pending set verified_email = ?, verified_tenant = ?, credential_digest = ?, "
                "change_password = ? where digest = ? and expires >= ? and verified_email is null and exists ("
                "select 1 from users where email = ? and tenant = ? and password = ?) returning digest",
                email,
                tenant,
                digest(current),
                change_password,
                digest(request_id),
                time.time(),
                email,
                tenant,
                current,
            )
        )

    def finish_pending(
        self,
        request_id: str,
        code: str,
        tenant: str,
        current: str,
        record: Mapping[str, Any],
        expires: float,
        *,
        new_password: str | None = None,
        mfa_code: str | None = None,
        address: str = "unknown",
    ) -> bool | MfaFailure:
        email = record["subject"]
        hashed = hash_password(new_password) if new_password is not None else None
        with self.transaction():
            users = self._run(MFA_POLICY_SQL, email)
            if not users or (users[0]["tenant"], users[0]["password"]) != (tenant, current):
                return False
            user = users[0]
            now = time.time()
            rows = self._run(
                "select digest, verified_email, change_password, mfa_failures, mfa_retry_at from oauth_pending "
                "where digest = ? and expires >= ? "
                "and (verified_email is null or "
                "(verified_email = ? and verified_tenant = ? and credential_digest = ?))",
                digest(request_id),
                now,
                email,
                tenant,
                digest(current),
            )
            if not rows:
                return False
            pending = rows[0]
            verified = pending["verified_email"] is not None
            change = bool(user["must_change"] or (verified and pending["change_password"]))
            if (change and hashed is None) or (hashed is not None and not verified):
                return False
            if user["secret"] is not None:
                if not verified or mfa_code is None:
                    return MfaFailure("required")
                failure = self._attempt_mfa(user, email, pending, address, mfa_code, now)
                if failure:
                    return failure
            elif user["required"]:
                return MfaFailure("missing")
            self._run("delete from oauth_pending where digest = ?", pending["digest"])
            if hashed is not None:
                self._run("update users set password = ?, must_change = 0 where email = ?", hashed, email)
                self._end_grants(email)
                self.log(tenant, email, "senha trocada pelo usuário")
            self.save_code(code, tenant, record, expires)
            return True

    def save_code(self, code: str, tenant: str, record: Mapping[str, Any], expires: float) -> None:
        """``record["subject"]`` (the user's e-mail) is kept beside the code, so a new password can end it."""
        record = {key: value for key, value in record.items() if key != "code"}
        self._run(
            "insert into codes (digest, tenant, record, expires, subject) values (?, ?, ?, ?, ?)",
            digest(code),
            tenant,
            json.dumps(record),
            expires,
            str(record.get("subject") or ""),
        )

    def code(self, code: str) -> tuple[str, dict[str, Any]] | None:
        rows = self._read("select tenant, record, expires from codes where digest = ?", digest(code))
        if not rows or rows[0]["expires"] < time.time():
            return None
        return rows[0]["tenant"], json.loads(rows[0]["record"])

    def take_code(self, code: str, client_id: str) -> tuple[str, dict[str, Any]] | None:
        """Consume an unexpired code belonging to this client and return its record to the sole winner."""
        rows = self._run(
            "delete from codes where digest = ? and expires >= ? and json_extract(record, '$.client_id') = ? "
            "and exists (select 1 from users where email = codes.subject and tenant = codes.tenant) "
            "returning tenant, record",
            digest(code),
            time.time(),
            client_id,
        )
        return (rows[0]["tenant"], json.loads(rows[0]["record"])) if rows else None

    def save_token(
        self,
        token: str,
        *,
        kind: str,
        client_id: str,
        tenant: str,
        subject: str,
        scopes: Iterable[str],
        resource: str | None,
        expires: float,
        pair: str,
        family: str = "",
    ) -> None:
        """``family``: the id every token descending from one sign-in carries, through each rotation; a token saved
        without one starts its own."""
        self._run(
            "insert into tokens (digest, kind, client_id, tenant, subject, scopes, resource, expires, pair, family) "
            "values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            digest(token),
            kind,
            client_id,
            tenant,
            subject,
            " ".join(scopes),
            resource,
            expires,
            pair,
            family or pair,
        )

    def token(self, token: str, kind: str) -> dict[str, Any] | None:
        rows = self._read(
            "select * from tokens where digest = ? and kind = ? "
            "and (kind <> 'access' or exists ("
            "select 1 from users where email = tokens.subject and tenant = tokens.tenant))",
            digest(token),
            kind,
        )
        if not rows or rows[0]["expires"] < time.time():
            return None
        row = dict(rows[0])
        row["scopes"] = [scope for scope in row["scopes"].split(" ") if scope]
        return row

    def delete_pair(self, token: str) -> bool:
        """Revoke a token and the access/refresh token issued with it; whether this call removed them (one statement:
        of two rotations of one refresh token only one gets True)."""
        return bool(
            self._run(
                "delete from tokens where pair = (select pair from tokens where digest = ?) returning digest",
                digest(token),
            )
        )

    def rotate(self, token: str) -> str | None:
        """Use a refresh token up: its access token goes, and the row stays as ``rotated`` until it expires so a later
        presentation is recognised (``refresh_reuse``). Returns the family for the next pair; None when this call did
        not rotate it (one statement: of two rotations of one refresh token only one gets the family)."""
        rows = self._run(
            "update tokens set kind = 'rotated', rotated = ?, family = case when family = '' then pair else family end "
            "where digest = ? and kind = 'refresh' returning pair, family",
            int(time.time()),
            digest(token),
        )
        if not rows:
            return None
        self._run("delete from tokens where pair = ? and kind = 'access'", rows[0]["pair"])
        return rows[0]["family"]

    def refresh_reuse(self, token: str, grace: float, *, revoke: bool = False) -> dict[str, Any] | None:
        """A refresh token presented again more than ``grace`` seconds after its rotation: maybe a copy in someone
        else's hands, maybe a client that kept the old one. With ``revoke`` every token of its family goes, the live
        ones included; without it the row only becomes ``reused``, so it is reported once. Returns
        ``{tenant, subject, client_id, seconds, revoked}`` the first time, else None (not a rotated token, inside the
        grace, or already reported).
        """
        rows = self._run(
            "select tenant, subject, client_id, family, rotated from tokens where digest = ? and kind = 'rotated'",
            digest(token),
        )
        if not rows:
            return None
        row, seconds = rows[0], int(time.time() - rows[0]["rotated"])
        if seconds <= grace:
            return None
        if revoke:
            changed = self._run("delete from tokens where family = ? returning digest", row["family"])
        else:
            changed = self._run(
                "update tokens set kind = 'reused' where digest = ? and kind = 'rotated' returning digest",
                digest(token),
            )
        if not changed:
            return None
        found = {name: row[name] for name in ("tenant", "subject", "client_id")}
        return {**found, "seconds": seconds, "revoked": revoke}

    # Audit trail and portal checks

    def log(self, tenant: str, actor: str, action: str, detail: str = "") -> None:
        self._run(
            "insert into audit (at, tenant, actor, action, detail) values (?, ?, ?, ?, ?)",
            int(time.time()),
            tenant,
            actor,
            action,
            detail,
        )

    def history(self, tenant: str, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._report("select * from audit where tenant = ? order by id desc limit ?", tenant, limit)
        return [dict(row) for row in rows]

    def log_call(
        self,
        tenant: str,
        user: str,
        connector: str,
        tool: str,
        error: str,
        duration_ms: int,
        portal: str = "",
        reason: str = "",
        error_code: str = "",
    ) -> None:
        """One line per tool call: who, which tool and portal, how it ended (``reason``: why a login failed;
        ``error_code``: the code of the error the agent got, as in docs/padroes.md, section 5).

        Arguments and results are never stored; ``portal`` is only ever a portal key.
        """
        self._run(
            "insert into calls (at, tenant, user, connector, tool, ok, error, duration_ms, portal, reason, error_code) "
            "values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            int(time.time()),
            tenant,
            user,
            connector,
            tool,
            int(not error),
            error,
            duration_ms,
            portal,
            reason,
            error_code,
        )

    def calls(self, tenant: str, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._report("select * from calls where tenant = ? order by id desc limit ?", tenant, limit)
        return [dict(row) for row in rows]

    def recent_calls(
        self, *, tenant: str = "", connector: str = "", portal: str = "", errors: bool = False, limit: int = 100
    ) -> list[dict[str, Any]]:
        """The latest calls of every office, narrowed by the filters given."""
        where, args = [], []
        for column, value in (("tenant", tenant), ("connector", connector), ("portal", portal)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        if errors:
            where.append("ok = 0")
        clause = f" where {' and '.join(where)}" if where else ""
        rows = self._report(f"select * from calls{clause} order by id desc limit ?", *args, limit)
        return [dict(row) for row in rows]

    def call_groups(self, since: float, tenant: str = "") -> list[dict[str, Any]]:
        """The calls since ``since`` (of one office with ``tenant``) counted by SQLite, one row per office, system,
        portal, tool and user: ``chamadas``, ``erros``, ``ultima`` and ``durations``, each call's milliseconds.

        A call refused because the office already had its share running (``error_code = 'busy'``) never reached the
        portal: it is counted apart (``ocupadas``), never as a call, an error or a duration of the portal.

        The operator's reports add these rows up however they group them; a call's own row never leaves SQLite.
        """
        where, args = ["at >= ?"], list[int | str]([int(since)])
        if tenant:
            where.append("tenant = ?")
            args.append(tenant)
        rows = self._report(
            "select tenant, connector, portal, tool, user, sum(error_code != 'busy') as chamadas, "
            "sum(ok = 0 and error_code != 'busy') as erros, sum(error_code = 'busy') as ocupadas, max(at) as ultima, "
            "group_concat(case when error_code != 'busy' then duration_ms end) as durations "
            f"from calls where {' and '.join(where)} group by tenant, connector, portal, tool, user",
            *args,
        )
        return [
            {**dict(row), "durations": [int(spent) for spent in (row["durations"] or "").split(",") if spent]}
            for row in rows
        ]

    def call_errors(self, since: float, tenant: str = "") -> dict[str, int]:
        """How many calls since ``since`` failed for each cause (the login reason, else the error type), most first. A
        call refused as busy is not a failure of anything it would have called (``call_groups`` counts it)."""
        return self._counted(
            "calls",
            "case when reason != '' then reason else error end",
            since,
            tenant,
            "ok = 0 and error_code != 'busy'",
        )

    def login_results(self, since: float, tenant: str = "") -> dict[str, int]:
        """How many portal logins since ``since`` ended each way: ``ok`` or the reason they failed, most first."""
        return self._counted("logins", "case when reason = '' then 'ok' else reason end", since, tenant)

    def _counted(self, table, what, since, tenant, condition=""):
        where, args = ["at >= ?"], list[int | str]([int(since)])
        if tenant:
            where.append("tenant = ?")
            args.append(tenant)
        if condition:
            where.append(condition)
        rows = self._report(
            f"select {what} as name, count(*) as total from {table} where {' and '.join(where)} "
            "group by name order by total desc, name",
            *args,
        )
        return {row["name"]: row["total"] for row in rows}

    def last_portal_calls(self) -> list[dict[str, Any]]:
        """The latest call of each office on each portal that reached it (a call refused as busy did not)."""
        rows = self._report(
            "select * from calls where id in (select max(id) from calls where portal != '' and error_code != 'busy' "
            "group by tenant, portal)"
        )
        return [dict(row) for row in rows]

    def log_login(self, tenant: str, portal: str, reason: str, duration_ms: int) -> None:
        """One line per portal login tried; ``reason`` is empty when it got in."""
        self._run(
            "insert into logins (at, tenant, portal, reason, duration_ms) values (?, ?, ?, ?, ?)",
            int(time.time()),
            tenant,
            portal,
            reason,
            duration_ms,
        )

    def logins_since(self, at: float) -> list[dict[str, Any]]:
        return [dict(row) for row in self._report("select * from logins where at >= ?", int(at))]

    def signed_in(self) -> list[dict[str, Any]]:
        """Users with a live sign-in, per client (Claude, ChatGPT) and address; never the tokens."""
        rows = self._report(
            "select tenant, subject, tokens.client_id, resource, clients.info, max(expires) as until, "
            "(select max(at) from calls where calls.tenant = tokens.tenant and user = subject) as last_call "
            "from tokens left join clients on clients.client_id = tokens.client_id "
            "where expires >= ? and kind in ('access', 'refresh') "
            "group by tenant, subject, tokens.client_id, resource order by tenant, subject",
            int(time.time()),
        )
        return [
            {
                "escritorio": row["tenant"],
                "usuario": row["subject"],
                "cliente": client_name(row["info"]),
                "conector": row["resource"] or "",
                "valido_ate": row["until"],
                "ultima_chamada": row["last_call"],
            }
            for row in rows
        ]

    def save_check(self, tenant: str, portal: str, ok: bool, message: str) -> None:
        self._run(
            "insert into portal_checks (tenant, portal, ok, message, at) values (?, ?, ?, ?, ?) "
            "on conflict(tenant, portal) do update set ok = excluded.ok, message = excluded.message, at = excluded.at",
            tenant,
            portal,
            int(bool(ok)),
            message,
            int(time.time()),
        )

    def checks(self, tenant: str) -> dict[str, dict[str, Any]]:
        rows = self._read("select portal, ok, message, at from portal_checks where tenant = ?", tenant)
        return {row["portal"]: dict(row) for row in rows}

    # What follows a login a portal refused (core.login_refusals), kept here so that it survives a restart

    def refusal(self, tenant: str, portal: str) -> dict[str, Any] | None:
        """The row kept for the office's portal, or None. ``signature`` is a sealed mark, never the credentials'."""
        rows = self._read("select * from login_refusals where tenant = ? and portal = ?", tenant, portal)
        return {**dict(rows[0]), "counted": json.loads(rows[0]["counted"])} if rows else None

    def save_refusal(
        self,
        tenant: str,
        portal: str,
        signature: str,
        reason: str,
        refusals: int,
        refused_at: float,
        counted: Sequence[float],
    ) -> None:
        self._run(
            "insert into login_refusals (tenant, portal, signature, reason, refusals, refused_at, next_at, counted) "
            "values (?, ?, ?, ?, ?, ?, ?, ?) on conflict(tenant, portal) do update set signature = excluded.signature, "
            "reason = excluded.reason, refusals = excluded.refusals, refused_at = excluded.refused_at, "
            "next_at = excluded.next_at, counted = excluded.counted",
            tenant,
            portal,
            signature,
            reason,
            refusals,
            refused_at,
            0,
            json.dumps(list(counted)),
        )

    def clear_refusal(self, tenant: str, portal: str) -> None:
        self._run("delete from login_refusals where tenant = ? and portal = ?", tenant, portal)

    def reseal_refusal(self, tenant: str, portal: str, previous: str, current: str) -> None:
        self._run(
            "update login_refusals set signature = ? where tenant = ? and portal = ? and signature = ?",
            current,
            tenant,
            portal,
            previous,
        )

    def refusals(self, tenant: str | None = None) -> list[dict[str, Any]]:
        if tenant is None:
            rows = self._report("select * from login_refusals order by tenant, portal")
        else:
            rows = self._read("select * from login_refusals where tenant = ? order by portal", tenant)
        return [{**dict(row), "counted": json.loads(row["counted"])} for row in rows]

    def refusal_accounts(self, tenant: str | None = None) -> list[dict[str, Any]]:
        """The SSO accounts' states, of one office or of all. ``account`` and ``secrets`` are sealed marks."""
        if tenant is None:
            rows = self._report("select * from login_refusal_accounts order by tenant, sso")
        else:
            rows = self._read("select * from login_refusal_accounts where tenant = ? order by sso", tenant)
        return [
            {**dict(row), "counted": json.loads(row["counted"]), "secrets": json.loads(row["secrets"])} for row in rows
        ]

    def save_refusal_account(
        self,
        tenant: str,
        account: str,
        sso: str,
        reason: str,
        refusals: int,
        refused_at: float,
        counted: Sequence[float],
        secrets: Sequence[str],
    ) -> None:
        self._run(
            "insert into login_refusal_accounts (tenant, account, sso, reason, refusals, refused_at, counted, secrets) "
            "values (?, ?, ?, ?, ?, ?, ?, ?) on conflict(tenant, account) do update set sso = excluded.sso, "
            "reason = excluded.reason, refusals = excluded.refusals, refused_at = excluded.refused_at, "
            "counted = excluded.counted, secrets = excluded.secrets",
            tenant,
            account,
            sso,
            reason,
            refusals,
            refused_at,
            json.dumps(list(counted)),
            json.dumps(list(secrets)),
        )

    def clear_refusal_account(self, tenant: str, account: str) -> None:
        self._run("delete from login_refusal_accounts where tenant = ? and account = ?", tenant, account)

    def reseal_refusal_account(self, tenant: str, previous: str, current: str) -> None:
        self._run(
            "update login_refusal_accounts set account = ? where tenant = ? and account = ?", current, tenant, previous
        )

    # Paced court hosts (``core.throttle``; ``access.StoredThrottle``)

    def portal_cooldown(self, host: str) -> dict[str, Any] | None:
        rows = self._read("select * from portal_cooldowns where host = ?", host)
        return dict(rows[0]) if rows else None

    def save_portal_cooldown(self, host: str, until: float, since: float, status: int) -> None:
        self._run(
            "insert into portal_cooldowns (host, until, since, status) values (?, ?, ?, ?) on conflict(host) do update "
            "set until = excluded.until, since = excluded.since, status = excluded.status",
            host,
            until,
            since,
            status,
        )

    def clear_portal_cooldown(self, host: str) -> None:
        self._run("delete from portal_cooldowns where host = ?", host)

    def record_portal_request(self, host: str, at: float) -> None:
        with self.transaction():
            self._db.execute("insert into portal_requests (host, at) values (?, ?)", (host, at))
            self._db.execute("delete from portal_requests where host = ? and at < ?", (host, at - 2 * 3600))

    def portal_requests(self, host: str, since: float) -> list[float]:
        rows = self._read("select at from portal_requests where host = ? and at > ? order by at", host, since)
        return [row["at"] for row in rows]

    def forget_check(self, tenant: str, portal: str) -> None:
        self._run("delete from portal_checks where tenant = ? and portal = ?", tenant, portal)

    def purge(self) -> None:
        now = time.time()
        self._run("delete from oauth_pending where expires < ?", now)
        self._run("delete from document_upload_links where expires <= ?", now)
        self._run("delete from filing_upload_links where expires <= ?", now - FILING_UPLOAD_HISTORY)
        self._run("delete from mfa_failures where until <= ?", now)
        self._run("delete from codes where expires < ?", now)
        self._run("delete from tokens where expires < ?", int(now))
        self._run("delete from calls where at < ?", int(now) - CALLS_KEPT)
        self._run("delete from logins where at < ?", int(now) - CALLS_KEPT)

    # Hosted filing permissions and snapshots

    def can_file(self, *, tenant: str, user: str, portal: str) -> bool:
        return bool(
            self._read(
                "select 1 from filing_permissions p join tenants t on t.id = p.tenant "
                "where p.tenant = ? and p.email = ? and p.portal = ? and t.mode = 'hosted'",
                tenant,
                user,
                portal,
            )
        )

    def can_file_any(self, tenant: str, user: str) -> bool:
        return bool(self._read("select 1 from filing_permissions where tenant = ? and email = ? limit 1", tenant, user))

    def set_filing_permission(self, tenant: str, user: str, portal: str, *, allow: bool, user_ref: str) -> None:
        if not FILING_REFERENCE.fullmatch(user_ref):
            raise ValueError("Filing user reference must be a vault seal")
        user = user.strip().lower()
        with self.transaction():
            if not self._run(
                "select 1 from users u join tenants t on t.id = u.tenant "
                "where u.tenant = ? and u.email = ? and t.mode = 'hosted'",
                tenant,
                user,
            ):
                raise ValueError("Usuário não pertence a este escritório hospedado.")
            if allow:
                changed = self._run(
                    "insert into filing_permissions (tenant, email, portal, user_ref) values (?, ?, ?, ?) "
                    "on conflict do nothing returning 1",
                    tenant,
                    user,
                    portal,
                    user_ref,
                )
            else:
                changed = self._run(
                    "delete from filing_permissions where tenant = ? and email = ? and portal = ? returning 1",
                    tenant,
                    user,
                    portal,
                )
            if changed:
                action = "protocolo concedido" if allow else "protocolo revogado"
                self.log(tenant, "operador", action, f"{portal} {user_ref}")

    def remember_filing_snapshot(self, tenant: str, job_id: str, ciphertext: str) -> str:
        """Keep the first snapshot bound to a job even if preparation is retried or races."""
        with self._filing_write() as db:
            db.execute(
                "insert into filing_snapshots (job_id, tenant, ciphertext) "
                "select id, tenant, ? from filing_jobs where id = ? and tenant = ? "
                "on conflict (job_id) do nothing",
                (ciphertext, job_id, tenant),
            )
            return db.execute(
                "select ciphertext from filing_snapshots where tenant = ? and job_id = ?", (tenant, job_id)
            ).fetchone()[0]

    def filing_snapshot(self, tenant: str, job_id: str) -> str | None:
        rows = self._read("select ciphertext from filing_snapshots where tenant = ? and job_id = ?", tenant, job_id)
        return rows[0]["ciphertext"] if rows else None

    @staticmethod
    def filing_snapshot_context(tenant: str, job_id: str) -> str:
        return f"jurisync-filing-snapshot:{tenant}:{job_id}"
