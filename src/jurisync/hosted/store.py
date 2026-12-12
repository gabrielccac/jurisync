"""Tenants, their users, and OAuth state, in one SQLite file.

A tenant is one office (one set of portal credentials in the vault). A user signs in with an e-mail and password and
belongs to exactly one tenant; every token issued to that user acts for that tenant only. Tokens and authorization codes
are stored as SHA-256 hashes, so a copy of this file does not let anyone call the server.
"""

import hmac
import secrets
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path

from jurisync.core.filing import filing_author_message
from jurisync.core.filing.store import preparation_context
from jurisync.hosted.store_accounts import MIN_PASSWORD as MIN_PASSWORD
from jurisync.hosted.store_accounts import SCRYPT as SCRYPT
from jurisync.hosted.store_accounts import MfaFailure as MfaFailure
from jurisync.hosted.store_accounts import Tenant as Tenant
from jurisync.hosted.store_accounts import check_password as check_password
from jurisync.hosted.store_accounts import hash_password as hash_password
from jurisync.hosted.store_accounts import totp_step as totp_step
from jurisync.hosted.store_db import SCHEMA as SCHEMA
from jurisync.hosted.store_db import digest as digest
from jurisync.hosted.store_filing import FILING_REFERENCE as FILING_REFERENCE
from jurisync.hosted.store_filing import FilingStore
from jurisync.hosted.store_monitoring import CALLS_KEPT as CALLS_KEPT
from jurisync.hosted.store_monitoring import client_name as client_name
from jurisync.hosted.store_oauth import OAuthStore
from jurisync.hosted.store_uploads import FILING_UPLOAD_HISTORY, UploadStore
from jurisync.hosted.store_uploads import FILING_UPLOAD_MAX_FILES as FILING_UPLOAD_MAX_FILES
from jurisync.hosted.store_uploads import DocumentUploadLink as DocumentUploadLink
from jurisync.hosted.store_uploads import FilingUpload as FilingUpload
from jurisync.hosted.vault import Vault


class Store(OAuthStore, FilingStore, UploadStore):
    """Hosted persistence over one set of SQLite connections."""

    def __init__(self, path: str | Path) -> None:
        super().__init__(path)
        self._migrate_filing()
        self._reports.execute("pragma temp_store = memory")
        self.path.chmod(0o600)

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
