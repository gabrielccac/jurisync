"""Filing jobs, permissions, snapshots, and audits."""

import hmac
import re
import secrets
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from jurisync.core.errors import InputError, NotEnabled
from jurisync.core.filing import filing_author_message
from jurisync.hosted.store_db import digest
from jurisync.hosted.store_monitoring import MonitoringStore
from jurisync.hosted.vault import Vault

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


class FilingStore(MonitoringStore):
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
