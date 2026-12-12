"""How an office reaches each portal (of any court system) and service (ADVBOX, Juridiq), as vault entries: password
+ TOTP, or the office's A1 certificate; and the office's credential scope the server, the CLI and the monitor open.

The vault keeps the same variable names a local ``.env`` uses, so the connectors need no hosted-specific code:

* certificate (office-wide): ``PJE_A1_P12`` (file bytes) and ``PJE_A1_PIN``; a system may have its own
  (``ESAJ_A1_P12``, ``PROJUDI_A1_P12``, ``STJ_A1_P12``, with its ``_A1_PIN`` or the shared one);
* per portal, by its env prefix: ``<PREFIX>_USERNAME``/``_PASSWORD`` for the password login, ``<PREFIX>_CERT=true`` to
  use the certificate on a portal registered for passwords, and ``<PREFIX>_2FA_DATA`` for the authenticator the SSO asks.

``check``/``forget`` test and drop a stored access (``jurisync-hosted portal check``, ``import-bundle --check``).
"""

import hashlib
import hmac
import importlib
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jurisync import customers, portals, registry
from jurisync.core import certificate, credentials, login_refusals, remoteid, session_pool, throttle
from jurisync.core.login_refusals import Refusal
from jurisync.hosted.store import Store, Tenant
from jurisync.hosted.vault import Vault

if TYPE_CHECKING:
    from curl_cffi.requests import Session

PASSWORD = "password"
CERTIFICATE = "certificate"
A3 = "a3"
A1_FILE = "PJE_A1_P12"
A1_PIN = "PJE_A1_PIN"
PORTAL_FIELDS = (
    "USERNAME",
    "PASSWORD",
    "CERT",
    "2FA_DATA",
    "2FA_QR",
    "OTP_PROFILE_MATCH",
    "OTP_PROFILE_INDEX",
    "USER_PROFILE",
    "SESSION_ACCOUNT",
    "LOGIN",
    "LOGIN_PASSWORD",
    *(old for olds in portals.LEGACY_NAMES.values() for old in olds),
)


def portal_names(config: portals.Portal) -> set[str]:
    """Every vault name that configures this portal, current and legacy prefixes."""
    return {
        f"{prefix}_{field}" for prefix in (config.env_prefix, *config.legacy_env_prefixes) for field in PORTAL_FIELDS
    }


# Certificate


@dataclass(frozen=True)
class CertificateInfo:
    holder: str
    expires: str
    expired: bool


def read_certificate(data: bytes | None, pin: str | None) -> CertificateInfo:
    """Open an A1 file with its PIN; ValueError in Portuguese when it does not open."""
    import datetime

    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    if not data:
        raise ValueError("Envie o arquivo do certificado (.pfx ou .p12)")
    try:
        key, cert, _ = pkcs12.load_key_and_certificates(data, (pin or "").encode("utf-8"))
    except (ValueError, TypeError):
        raise ValueError("O certificado não abriu: confira o arquivo e o PIN") from None
    if key is None or cert is None:
        raise ValueError("O arquivo não tem a chave privada do certificado")
    names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    holder = names[0].value if names else cert.subject.rfc4514_string()
    expires = cert.not_valid_after_utc
    return CertificateInfo(
        holder=str(holder),
        expires=expires.strftime("%d/%m/%Y"),
        expired=expires < datetime.datetime.now(datetime.UTC),
    )


def certificate_names(files: Iterable[str]) -> list[str]:
    """The A1 files in a vault: the office's shared one first, then those a system has for itself
    (``<PREFIX>_A1_P12``, read by ``core.certificate.credential_names``)."""
    names = set(files)
    own = sorted(name for name in names if name.endswith("_A1_P12") and name != A1_FILE)
    return [*([A1_FILE] if A1_FILE in names else []), *own]


def certificates(values: Mapping[str, str], files: Mapping[str, bytes]) -> list[tuple[str, CertificateInfo | None]]:
    """``[(file name, CertificateInfo)]`` of every A1 in a vault; the info is None when the file does not open with
    the PIN the login would use (its own ``<PREFIX>_A1_PIN``, else the shared one)."""
    found = []
    for name in certificate_names(files):
        pin = values.get(name.removesuffix("_P12") + "_PIN") or values.get(A1_PIN, "")
        try:
            found.append((name, read_certificate(files[name], pin)))
        except ValueError:
            found.append((name, None))
    return found


# Portal state


@dataclass(frozen=True)
class PortalState:
    key: str
    label: str
    method: str | None
    username: str = ""
    has_authenticator: bool = False


INSTANCES = {"1g": "1º grau", "2g": "2º grau"}


def portal_label(config: portals.Portal) -> str:
    if config.key.endswith("-tru"):
        return f"{config.tribunal} · Turma Regional de Uniformização"
    return f"{config.tribunal} · {INSTANCES.get(config.instance, config.instance)}"


def portal_state(config: portals.Portal, values: Mapping[str, str], files: Mapping[str, bytes]) -> PortalState:
    with credentials.scope("portal-state", values, files):
        return scoped_portal_state(config)


def scoped_portal_state(config: portals.Portal) -> PortalState:
    """Describe the login selected in the current office scope without authenticating."""
    selected = registry.portal_auth_method(config)
    declared = customers.declared_method(config)
    authenticator = bool(config.env("2FA_DATA") or config.env("2FA_QR"))
    method, username = None, ""
    if selected == "a3_totp":
        method = A3
    elif selected == customers.PUBLIC:
        method = customers.PUBLIC
    elif selected and selected.startswith("certificate"):
        prefix = {"esaj": "ESAJ", "projudi": "PROJUDI", "stj": config.env_prefix}.get(config.system, "")
        file_name, _ = certificate.credential_names(prefix)
        if declared or credentials.has(file_name):
            method = CERTIFICATE
    elif selected:
        user, password = (
            ("LOGIN", "LOGIN_PASSWORD")
            if config.system == "jpe" and selected == "password"
            else ("USERNAME", "PASSWORD")
        )
        username = config.env(user) if config.env(password) else ""
        if declared or username:
            method = PASSWORD
    return PortalState(config.key, portal_label(config), method, username, authenticator)


def without_portal(values: Mapping[str, str], config: portals.Portal) -> dict[str, str]:
    return {name: value for name, value in values.items() if name not in portal_names(config)}


# Login check


def fresh_pje_login(portal: str) -> "Session":
    """A new login with the portal's own method, as a call logs in: the A1, the Certisign cloud A3 the server signs
    for an office that opted in, or the password."""
    from jurisync.connectors.pje.auth.sessions import auth_method

    method = auth_method(portal)
    if method == "a3_totp":
        from jurisync.connectors.pje.process import authenticate

        return authenticate(portal)[0]  # a3.require_ready first: without a session, a3_code_required
    if method == "certificate_totp":
        from jurisync.connectors.pje.auth.certificate import cert_login

        return cert_login(portal)
    from jurisync.connectors.pje.auth.sso import login_session
    from jurisync.connectors.pje.process import credentials as password_credentials

    config = portals.pje(portal)
    return login_session(*password_credentials(portal), config.login_url, config.host, portal=portal)[0]


def check_login(portal: str) -> None:
    """Log in to the portal with the current credential scope and close the session. Raises on failure."""
    from jurisync.connectors.pje.auth.sessions import is_authenticated
    from jurisync.connectors.pje.server import sessions

    session = sessions.fresh_login(portal, fresh_pje_login)
    try:
        if not is_authenticated(session, portal):
            raise RuntimeError("o login terminou mas a consulta de processos não abriu")
    finally:
        session.close()


# Everything an office can test from the web area or `jurisync-hosted portal check`.
SERVICES = registry.SERVICES


def offered_portals(connector: str) -> tuple[str, ...] | None:
    """The portals offered to the current office: every one its profile declares, with a login or not, plus those it
    has a login for; None for a connector without portals. A declared portal is never left out because its login is
    incomplete, refused or kept local (A3): calling it answers that reason, so the office learns what to fix."""
    spec = registry.CONNECTORS.get(connector)
    if spec is None or not spec.portals():
        return None
    configured = getattr(importlib.import_module(spec.module), "configured_portals", None)
    if configured is None:
        return spec.portals()
    offered = set(configured()) | set(customers.declared_portals(spec.portals()))
    return tuple(key for key in spec.portals() if key in offered)


def served_portals() -> tuple[str, ...]:
    """Every portal of every connector, in registry order."""
    return tuple(key for connector in registry.CONNECTORS.values() for key in connector.portals())


def check_targets() -> tuple[str, ...]:
    return (*served_portals(), *SERVICES)


def check(target: str, ask_code: Callable[[tuple[str, ...]], str | None] | None = None) -> None:
    """Log in to a portal, ADVBOX or Juridiq with the current credential scope. Raises on failure.

    A fresh login is forced: a cached cookie or token would otherwise pass without proving the new password.
    ``ask_code(emails)`` (the operator's terminal, with the lawyer at hand) answers a code the login mails (tjnet);
    without it that login stops with ``code_required``.
    """
    if target in portals.keys("pje"):
        return check_login(target)
    if target in portals.keys("tjnet"):
        from jurisync.connectors.tjnet import client, server

        # The login keeps its session on disk (client.save_session): the server's next call opens the panel with it
        # instead of mailing the lawyer another code.
        client.forget_session(target)
        server.sessions.fresh_login(target, lambda key: client.login(key, ask_code=ask_code)).close()
        return None
    if target in served_portals():
        return registry.of_portal(target).sessions().check(target)
    if target == "advbox":
        from jurisync.connectors.advbox.client import AdvboxClient
        from jurisync.connectors.advbox.session import session_file

        session_file().unlink(missing_ok=True)
        client = AdvboxClient()
        try:
            client.ensure_session()
        finally:
            client.close()
        return None
    if target == "juridiq":
        from jurisync.connectors.juridiq.api import JuridiqApi, config

        config()["sessionFile"].unlink(missing_ok=True)
        JuridiqApi().token()
        return None
    raise ValueError(f"Unknown access {target}")


def forget(target: str) -> None:
    """After a change: drop the office's open login and cached cookie or token for this access."""
    if target in portals.keys("pje"):
        return forget_sessions(target)
    if target in served_portals():
        try:
            registry.of_portal(target).sessions().forget(target)
            if target in portals.keys("tjnet"):
                from jurisync.connectors.tjnet.client import forget_session

                forget_session(target)
        except ImportError:  # a connector whose optional dependencies are not installed has no login to drop
            pass
        return None
    if target == "advbox":
        from jurisync.connectors.advbox.server import client
        from jurisync.connectors.advbox.session import session_file

        client.forget()
        session_file().unlink(missing_ok=True)
        return None
    if target == "juridiq":
        from jurisync.connectors.juridiq.api import config

        config()["sessionFile"].unlink(missing_ok=True)
        return None
    raise ValueError(f"Unknown access {target}")


def forget_sessions(portal: str) -> None:
    """Drop the pooled login and the cookie cache of this portal for the current tenant."""
    from jurisync.connectors.pje.auth.sessions import cache_path

    try:
        from jurisync.connectors.pje.server import sessions

        sessions.forget(portal)
    except ImportError:
        pass
    path = cache_path(portal)
    if path is not None:
        path.unlink(missing_ok=True)


# Values the server renews itself (``credentials.save``). They stay out of the signature: renewing one must not drop
# the office's other logins.
SERVER_RENEWED = ("ADVBOX_DEVICE_ID",)


def tenant_values(tenant: Tenant, values: Mapping[str, str]) -> dict[str, str]:
    """What a call of this office reads: its vault ``values``, its customer and its profile's pinned values
    (``[env].set``). The profile wins over the vault: the configuration chosen at setup lives in portals.toml."""
    values = dict(values)
    # Only the profile turns the server's cloud A3 on (settings.toml [hosted] a3), never a value in the vault.
    values.pop(remoteid.HOSTED_SWITCH, None)
    if tenant["customer"]:
        values["JURISYNC_CUSTOMER"] = tenant["customer"]
        values.update(customers.fixed_variables(tenant["customer"]))
        values.pop(remoteid.HOSTED_SWITCH, None)
        if customers.hosted_cloud_a3(tenant["customer"]):
            values[remoteid.HOSTED_SWITCH] = remoteid.HOSTED_VALUE
    return values


def tenant_scope(
    tenant: Tenant,
    values: Mapping[str, str],
    files: Mapping[str, bytes],
    saver: Callable[[str, str], None] | None = None,
) -> AbstractContextManager[None]:
    """The credentials scope of an office (a store row) as the server opens it for every call."""
    values = tenant_values(tenant, values)
    signature = credentials.digest(values, files, skip=SERVER_RENEWED)
    return credentials.scope(tenant["id"], values, files, saver=saver, signature=signature)


# Rows written before refusals stopped waiting for a time carry their ``next_at`` (now ignored) and wrong answers
# counted within a 12 h window. Read back, only those of the last 12 h still count, as they did then: an old count
# never suspends credentials after the deploy. A row written now has ``next_at`` 0.
LEGACY_WINDOW = 12 * 3600


class StoredRefusals:
    """``session_pool.refusals`` kept in the store: the wrong answers counted survive a restart, so a deploy does not
    send again credentials that spent the portal's budget, and the server and the operator's CLI see the same state.

    The store holds the credentials' signature, and an SSO account's key and refused secrets (digests of the user and
    of what was sent), only sealed with the vault key (``Vault.seal``): a copy of the store gives nothing to search the
    credentials for.
    """

    def __init__(self, store: Store, vault: Vault, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.vault = vault
        self.clock = clock

    def get(self, tenant: str, portal: str, signature: str) -> Refusal | None:
        row = self.store.refusal(tenant, portal)
        if row is None:
            return None
        if not self._reseal(row, signature):
            self.store.clear_refusal(tenant, portal)  # refused under other credentials: over
            return None
        return self._refusal(row)

    def _reseal(self, row, signature):
        expected = self.vault.seal(signature)
        if hmac.compare_digest(row["signature"], expected):
            return True
        if not self.vault.matches_old_seal(signature, row["signature"]):
            return False
        self.store.reseal_refusal(row["tenant"], row["portal"], row["signature"], expected)
        return True

    def reseal_tenant(self, tenant: str) -> None:
        """Keep the state of each portal whose current credentials still match the stored seal."""
        rows = self.store.refusals(tenant)
        if not (rows or self.store.refusal_accounts(tenant)) or (office := self.store.tenant(tenant)) is None:
            return
        with tenant_scope(office, *self.vault.get(tenant)):
            for row in rows:
                self._reseal(row, login_refusals.signature(row["portal"]))
            self._reseal_accounts(tenant)

    def _reseal_accounts(self, tenant):
        """Seal again with the active key the SSO accounts' rows (key and refused secrets) that the current credentials
        of the office still name; a retired key would leave them unmatched and the account's count gone."""
        rows = self.store.refusal_accounts(tenant)
        if not rows:
            return
        accounts = {account for key in portals.PORTALS if (account := login_refusals.account(key)) is not None}
        for row in rows:
            account = next((found for found in accounts if self.vault.matches_seal(found.key, row["account"])), None)
            if account is None:
                continue
            secrets = [
                self.vault.seal(account.secret) if self.vault.matches_old_seal(account.secret, sealed) else sealed
                for sealed in row["secrets"]
            ]
            refusal = Refusal(
                row["reason"], row["refusals"], row["refused_at"], tuple(row["counted"]), row["sso"], tuple(secrets)
            )
            self.store.clear_refusal_account(tenant, row["account"])
            self.put_account(tenant, account.key, refusal, None)

    def put(self, tenant: str, portal: str, signature: str, refusal: Refusal) -> None:
        self.store.save_refusal(
            tenant,
            portal,
            self.vault.seal(signature),
            refusal.reason,
            refusal.count,
            refusal.refused_at,
            refusal.counted,
        )

    def clear(self, tenant: str, portal: str) -> None:
        self.store.clear_refusal(tenant, portal)

    def account(self, tenant: str, key: str) -> Refusal | None:
        row = self._account_row(tenant, key)
        if row is None:
            return None
        counted, secrets = tuple(row["counted"]), tuple(row["secrets"])
        return Refusal(row["reason"], row["refusals"], row["refused_at"], counted, row["sso"], secrets)

    def _account_row(self, tenant, key):
        """The account's row, found by its seal; one sealed under a retiring key is sealed again with the active one."""
        expected = self.vault.seal(key)
        for row in self.store.refusal_accounts(tenant):
            if hmac.compare_digest(row["account"], expected):
                return row
            if self.vault.matches_old_seal(key, row["account"]):
                self.store.reseal_refusal_account(tenant, row["account"], expected)
                return {**row, "account": expected}
        return None

    def put_account(self, tenant: str, key: str, refusal: Refusal, secret: str | None) -> None:
        secrets = list(refusal.secrets)
        if secret is not None and not self.refused_secret(refusal, secret):
            secrets.append(self.vault.seal(secret))
        self.store.save_refusal_account(
            tenant,
            self.vault.seal(key),
            refusal.sso,
            refusal.reason,
            refusal.count,
            refusal.refused_at,
            refusal.counted,
            secrets,
        )

    def refused_secret(self, refusal: Refusal, secret: str) -> bool:
        return any(self.vault.matches_seal(secret, sealed) for sealed in refusal.secrets)

    def clear_account(self, tenant: str, key: str) -> None:
        if (row := self._account_row(tenant, key)) is not None:
            self.store.clear_refusal_account(tenant, row["account"])

    def all(self) -> list[tuple[str, str, Refusal]]:
        return [(row["tenant"], row["portal"], self._refusal(row)) for row in self.store.refusals()] + [
            (
                row["tenant"],
                row["sso"],
                Refusal(row["reason"], row["refusals"], row["refused_at"], tuple(row["counted"]), row["sso"]),
            )
            for row in self.store.refusal_accounts()
        ]

    def _refusal(self, row):
        counted = tuple(row["counted"])
        if row["next_at"]:  # a legacy row: its window still applies to what it counted
            counted = tuple(moment for moment in counted if self.clock() - moment < LEGACY_WINDOW)
        return Refusal(row["reason"], row["refusals"], row["refused_at"], counted)


@contextmanager
def stored_refusals(store: Store, vault: Vault) -> Iterator[None]:
    """Inside the block every session pool keeps its refused logins in the store."""
    previous = session_pool.refusals
    session_pool.refusals = StoredRefusals(store, vault)
    try:
        yield
    finally:
        session_pool.refusals = previous


class StoredThrottle:
    """``throttle.pacer.state`` kept in the store: a court's block survives a restart, and the server and the operator's
    CLI (``jurisync-hosted portal throttle``) see and change the same cooldown and count the same requests."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def cooldown(self, host: str) -> throttle.Cooldown | None:
        row = self.store.portal_cooldown(host)
        return None if row is None else throttle.Cooldown(row["until"], row["since"], row["status"])

    def set_cooldown(self, host: str, cooldown: throttle.Cooldown | None) -> None:
        if cooldown is None:
            self.store.clear_portal_cooldown(host)
        else:
            self.store.save_portal_cooldown(host, cooldown.until, cooldown.since, cooldown.status)

    def record(self, host: str, at: float) -> None:
        self.store.record_portal_request(host, at)

    def sent(self, host: str, since: float) -> list[float]:
        return self.store.portal_requests(host, since)


@contextmanager
def stored_throttle(store: Store) -> Iterator[None]:
    """Inside the block the paced court hosts keep their requests and cooldowns in the store."""
    previous = throttle.pacer.state
    throttle.pacer.state = StoredThrottle(store)
    try:
        yield
    finally:
        throttle.pacer.state = previous


def profile_stamp(customer: str) -> tuple[tuple[str, str | None], ...]:
    """What changes whenever a customer's committed profile does: the path and a hash of the contents of its
    ``portals.toml`` and ``settings.toml`` (None for a file it lacks); two small files, read on every request so that
    no rewrite in place within one tick of the file system's clock goes unseen. ``()`` without a customer."""
    if not customer:
        return ()
    stamps = []
    for name in ("portals.toml", "settings.toml"):
        path = customers.customer_dir(customer) / name
        try:
            stamps.append((str(path), hashlib.sha256(path.read_bytes()).hexdigest()))
        except FileNotFoundError:
            stamps.append((str(path), None))
    return tuple(stamps)


class OfficeCache:
    """What the server works out again for every request although it only changes with the office's vault entry or
    profile: the credentials scope (vault read and decrypted, profile values pinned, signature hashed) and the portals
    each connector offers the office.

    Nothing is kept past a change. A scope is reused only while the vault entry's ``stamp`` and the ``profile_stamp``
    are the ones it was read under (the stamps are taken before the read, so a write in between is caught by the next
    request). The offered portals are kept per (office, connector) under the scope's signature and the profile stamp:
    any change of the credentials, by the operator's CLI in another process included, gives another signature. One
    entry per office and connector, so it never grows past the offices served.
    """

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self._scopes = {}  # tenant id -> (stamps, (values, files, signature))
        self._offered = {}  # (tenant id, connector) -> ((signature, profile stamp), portals)
        self._lock = threading.Lock()

    def credentials(self, tenant: Tenant) -> tuple[dict[str, str], dict[str, bytes], str]:
        """``(values, files, signature)`` of an office (a store row), as ``tenant_scope`` reads them."""
        stamps = (tenant["customer"], self.vault.stamp(tenant["id"]), profile_stamp(tenant["customer"]))
        with self._lock:
            kept = self._scopes.get(tenant["id"])
        if kept is not None and kept[0] == stamps:
            return kept[1]
        read = self._read_credentials(tenant)
        with self._lock:
            self._scopes[tenant["id"]] = (stamps, read)
        return read

    def _read_credentials(self, tenant: Tenant) -> tuple[dict[str, str], dict[str, bytes], str]:
        values, files = self.vault.get(tenant["id"])
        values = tenant_values(tenant, values)
        return values, files, credentials.digest(values, files, skip=SERVER_RENEWED)

    def scope(self, tenant: Tenant, saver: Callable[[str, str], None] | None = None) -> AbstractContextManager[None]:
        """``tenant_scope`` of the office's stored credentials. The scope copies the values: what a call saves or
        changes in its own scope never reaches the kept ones."""
        values, files, signature = self.credentials(tenant)
        return credentials.scope(
            tenant["id"],
            values,
            files,
            saver=saver,
            signature=signature,
            read_signature=lambda: self._read_credentials(tenant)[2],
        )

    def offered(self, connector: str, compute: Callable[[str], tuple[str, ...] | None]) -> tuple[str, ...] | None:
        """``compute(connector)`` for the office of the current scope, worked out once per signature and profile."""
        key = (credentials.tenant(), connector)
        under = (credentials.signature(), profile_stamp(credentials.customer_name()))
        with self._lock:
            kept = self._offered.get(key)
        if kept is not None and kept[0] == under:
            return kept[1]
        found = compute(connector)
        with self._lock:
            self._offered[key] = (under, found)
        return found
