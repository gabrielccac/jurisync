"""Tenants, user accounts, passwords, and MFA."""

import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, cast

import pyotp
from cryptography.exceptions import InvalidTag

from jurisync.hosted.store_db import digest
from jurisync.hosted.store_monitoring import MonitoringStore
from jurisync.hosted.throttle import WINDOW
from jurisync.hosted.vault import Vault, require_tenant_id

SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
MIN_PASSWORD = 12
MFA_REQUEST_FAILURES = 5
MFA_ALERT_FAILURES = 10
TOTP_ACCOUNT_MAX_FAILURES = 20  # consecutive failures, with no time window
TOTP_IP_ACCOUNT_MAX_FAILURES = 10
TOTP_IP_MAX_FAILURES = 120  # shared by all accounts at this address
RECOVERY_ACCOUNT_MAX_FAILURES = 5
RECOVERY_IP_MAX_FAILURES = 10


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


class Tenant(TypedDict):
    id: str
    name: str
    customer: str
    connectors: list[str]
    created: int
    mode: str
    reason: str
    require_mfa: int


class AccountStore(MonitoringStore):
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
