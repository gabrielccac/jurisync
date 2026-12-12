"""OAuth clients, sign-in requests, codes, and tokens."""

import json
import sqlite3
import time
from collections.abc import Iterable, Mapping
from typing import Any

from jurisync.hosted.store_accounts import MFA_POLICY_SQL, AccountStore, MfaFailure, hash_password
from jurisync.hosted.store_db import digest


class OAuthStore(AccountStore):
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
