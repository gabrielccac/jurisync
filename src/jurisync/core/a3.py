"""The A3 token (PKCS#11) that signs certificate logins without PJeOffice: the PJe SSO challenge and the Eproc
mutual-TLS handshakes (``core.mtls``) use the same signer and the same cross-process lock (``held_token``).

The private key never leaves the token: the MD5 DigestInfo is built here and the token applies the RSA
PKCS#1 v1.5 padding (``CKM_RSA_PKCS``). Every PJe portal behind the national SSO accepts the same
signature, so this works for any portal registered in ``jurisync.portals``.

The PIN comes from ``PJE_A3_PIN`` or from the system keyring (``jurisync`` / ``a3-pin:<serial>``, falling
back to the gerid-adapter entry for the same token). It is tried once per login: a refused PIN raises
``PinError`` and is never retried, and a token that already counts a wrong PIN is not touched at all.

A cloud A3 works the same way when its app ships a PKCS#11 module: ``PJE_A3_MODULE=certisign`` loads Certisign's
desktopID (RemoteID). Only such a configured cloud module changes the flow (a physical token, PIN pad included, keeps
its PIN login per block): the app authorises (desktopID opens its own window asking the PIN and the app's e-token code
at the first signature), so no PIN is read or sent here; a call not authorised within ``PJE_A3_APPROVAL_TIMEOUT``
seconds (300) gives up and releases the token lock. One authorisation then serves every login of the process
(``held_token``). The token carries the holder's certificate alone; the issuers come from the system's store.

On Linux the same Certisign cloud A3 is signed through RemoteID-linux (``core.remoteid``): ``held_token`` hands that
signer instead, with no PKCS#11 module. It is the only A3 the hosted server uses, for an office that opts in
(``[hosted] a3 = "remoteid"``); any other A3 stays on the office's own computer (``require_local``).

A token with several holder certificates (expired ones, an e-CNPJ beside the lawyer's e-CPF) is set up once:
``python -m jurisync.connectors.pje.auth.a3 choose`` stores the chosen certificate's serial in ``PJE_A3_CERT``, and
every login uses that one until it is chosen again. Nothing is picked at login time.
"""

import argparse
import atexit
import datetime
import getpass
import hashlib
import logging
import math
import os
import ssl
import sys
import threading
import time
import warnings
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Self, cast

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from jurisync.core import credentials, file_lock
from jurisync.core.certificate import java_pkipath64, pkipath64
from jurisync.core.errors import NotEnabled

log = logging.getLogger(__name__)

DEFAULT_MODULES = {
    "darwin": "/Applications/tokenadmin.app/Contents/Frameworks/libaetpkss.dylib",
    "win32": "aetpkss1.dll",
    "linux": "/usr/lib/libaetpkss.so",
}
# Cloud A3 apps whose PKCS#11 module PJE_A3_MODULE takes by name; each one authorises the login in the app, never with
# a PIN. desktopID_Provider.dll is the Windows provider of Certisign's desktopID (RemoteID), a PKCS#11 module as well.
CLOUD_MODULES = {"certisign": "desktopID_Provider.dll"}
# Seconds a cloud A3 call (and a wait for the token lock) waits for the person (PJE_A3_APPROVAL_TIMEOUT).
APPROVAL_TIMEOUT = 300

# DER prefix of DigestInfo for MD5 (RFC 8017 §9.2): the token pads, the caller hashes.
MD5_DIGEST_INFO = bytes.fromhex("3020300c06082a864886f70d020505000410")
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")

# Any of these states blocks the automatic login: one more wrong PIN could lock the token.
UNSAFE_PIN_FLAGS = {
    "CKF_USER_PIN_COUNT_LOW": "a wrong PIN was already tried",
    "CKF_USER_PIN_FINAL_TRY": "only one PIN attempt is left",
    "CKF_USER_PIN_LOCKED": "the PIN is locked",
    "CKF_USER_PIN_TO_BE_CHANGED": "the PIN must be changed",
}

# The serial (hex) of the holder certificate chosen at setup, for a token that carries several.
CHOSEN_CERTIFICATE = "PJE_A3_CERT"
# ICP-Brasil SAN otherName that carries a company's data: the certificate of an e-CNPJ, not of a person.
ICP_BRASIL_CNPJ = "2.16.76.1.3.3"

KEYRING_SERVICE = "jurisync"
GERID_KEYRING_SERVICE = "gerid-adapter"


class PinError(RuntimeError):
    """A PIN problem: never retried automatically. ``reason`` (a ``session_pool.REASONS`` code) is set when the token
    itself refused the PIN (``certificate_refused``) or no PIN is stored (``login_missing``); otherwise a person has
    to act (an authorisation not answered or cancelled in the app)."""

    def __init__(self, message: str = "", *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def module_path() -> str:
    value = os.environ.get("PJE_A3_MODULE", "").strip()
    return CLOUD_MODULES.get(value.lower(), value) or DEFAULT_MODULES.get(sys.platform, "")


def chosen_serial() -> str:
    return normal_serial(os.environ.get(CHOSEN_CERTIFICATE, ""))


def normal_serial(value: str) -> str:
    """A serial as ``serial_hex`` prints it, whatever separators or case it was typed with."""
    return value.strip().lower().replace(":", "").replace(" ", "").lstrip("0")


def serial_hex(cert: x509.Certificate) -> str:
    return format(cert.serial_number, "x")


def approval_timeout() -> float:
    return float(os.environ.get("PJE_A3_APPROVAL_TIMEOUT") or APPROVAL_TIMEOUT)


def _now():
    return time.monotonic()


def lock_path() -> Path:
    default = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "jurisync"
    return default / "a3.lock"


@contextmanager
def token_lock() -> Iterator[None]:
    """One process at a time on the token (parallel MCP calls, other servers using the same A3)."""
    # On Windows the holder may be waiting for a person (the cloud A3's window): retry until the approval timeout.
    wait = approval_timeout() if sys.platform == "win32" else math.inf
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock.locked(lock_path().with_suffix(""), wait=wait, clock=_now))
        except file_lock.LockBusy:
            raise TimeoutError("The A3 token stayed busy with another login (waiting for its authorisation?)") from None
        yield


# The cloud A3 stays logged in for the process, so one authorisation (PIN and app code in desktopID's window) serves
# every portal's login: {"token", "opened", "used"}, read and changed under token_lock. It is logged out when idle or
# too old (PJE_A3_SESSION_IDLE / PJE_A3_SESSION_TTL, minutes), when the module ended it, on a PKCS#11 or PIN error and
# when the process exits.
SESSION_IDLE = 20
SESSION_TTL = 120
_shared = {}
# {"worker": thread} while a call that timed out is still inside the module: the module is not opened again until it
# returns, so a second window never stacks on a pending one.
_pending = {}


def _minutes(name, default):
    return float(os.environ.get(name) or default) * 60


def drop_shared_token() -> None:
    """Log out and close the process's cloud A3 session, if any."""
    token = _shared.get("token")
    _shared.clear()
    if token is not None:
        try:
            token.close()
        except token.pkcs11_error:
            log.info("The cloud A3 session was already closed by its module")


def _shared_token():
    """The process's logged-in cloud A3, or None when there is none or it is idle, too old, abandoned or ended by
    its module (then the caller authorises once more, before any connection)."""
    token = _shared.get("token")
    if token is None:
        return None
    now = _now()
    if (
        token.abandoned
        or now - _shared["opened"] > _minutes("PJE_A3_SESSION_TTL", SESSION_TTL)
        or now - _shared["used"] > _minutes("PJE_A3_SESSION_IDLE", SESSION_IDLE)
        or not token.session_logged_in()
    ):
        drop_shared_token()
        return None
    return token


atexit.register(drop_shared_token)


def available(*, md5: bool = False) -> bool:
    """Whether an A3 login can run here: always locally; hosted, only for an office whose Certisign cloud A3 the server
    signs through RemoteID-linux (``core.remoteid``, opted in by the office's settings.toml). ``md5``: the login signs
    an MD5 digest (the PJe SSO challenge), which RemoteID-linux does not sign."""
    from jurisync.core import remoteid

    if not credentials.tenant():
        return True
    return remoteid.enabled() and (not md5 or remoteid.SIGNS_MD5)


def require_local() -> None:
    """Refuse an A3 login inside a hosted office's call, before anything is sent. The token (or the cloud A3's app) is
    on the office's computer; the module and PIN this process could read are the server's own, never an office's. The
    one exception is an office that opted in to its Certisign cloud A3 through RemoteID-linux (``available``)."""
    if not available():
        raise NotEnabled(
            "The A3 login only works on the office's own computer, where the token is; the server never logs in with it"
        )


def require_ready() -> None:
    """Before an A3 login contacts the portal: ``require_local``, and for the Certisign cloud A3 through RemoteID-linux
    an open session (``core.remoteid.CodeRequired`` otherwise, so the agent asks the person for the app's code)."""
    require_local()
    from jurisync.core import remoteid

    if remoteid.enabled():
        remoteid.require_session()


@contextmanager
def held_token(signer: "A3Signer | None" = None) -> Iterator["A3Signer"]:
    """``signer`` as given (tests, a caller that already holds the token), else the A3 token under ``token_lock`` for
    the whole block, so parallel logins never interleave PIN logins on it.

    A physical token is opened and closed per block. The cloud A3 is authorised on first use, before any connection
    (inside a TLS handshake the server gives up while the person types its window), and then shared by the next blocks
    of this process while it is valid; an expired one is authorised again here, once, never mid-handshake.
    """
    require_local()
    if signer is not None:
        yield signer
        return
    from jurisync.core import remoteid

    if remoteid.enabled():
        # Certisign's cloud A3 on Linux: RemoteID keeps the session; without one this asks for the app's code.
        with token_lock(), remoteid.held() as cloud:
            yield cast(A3Signer, cloud)
        return
    with token_lock():
        worker = _pending.get("worker")
        if worker is not None and worker.is_alive():
            raise PinError("An earlier A3 authorisation is still open in the certificate's app: answer or cancel it")
        _pending.clear()
        token = _shared_token()
        if token is None:
            token = A3Signer()
            if not token.cloud:
                with token:
                    yield token
                return
            try:
                token.authorise()
            except BaseException:
                if not token.abandoned:
                    token.close()
                raise
            _shared.update(token=token, opened=_now())
        _shared["used"] = _now()
        try:
            yield token
        except (PinError, token.pkcs11_error):
            drop_shared_token()
            raise
        _shared["used"] = _now()


def _keyring_pin(serial):
    try:
        import keyring
    except ImportError:
        return None
    for service, account in ((KEYRING_SERVICE, f"a3-pin:{serial}"), (GERID_KEYRING_SERVICE, f"pin:{serial}")):
        try:
            pin = keyring.get_password(service, account)
        except Exception as error:  # noqa: BLE001 - keyring backends can fail differently; try the next source
            log.debug("A3 keyring lookup failed (%s)", type(error).__name__)
            continue
        if pin:
            return pin
    return None


def stored_pin(serial: str) -> str:
    pin = os.environ.get("PJE_A3_PIN", "").strip() or _keyring_pin(serial)
    if not pin:
        raise PinError(
            f"No PIN for A3 token {serial}. Store it with: python -m jurisync.core.a3 pin-set", reason="login_missing"
        )
    return pin


@lru_cache(maxsize=1)
def system_issuers() -> tuple[x509.Certificate, ...]:
    """The CA and root certificates of the Windows store (none elsewhere), to complete a chain the token lacks."""
    if sys.platform != "win32":
        return ()
    found = []
    with warnings.catch_warnings():  # the store keeps a few old roots with negative serials
        warnings.simplefilter("ignore")
        for store in ("CA", "ROOT"):
            for der, encoding, _trust in ssl.enum_certificates(store):
                if encoding != "x509_asn":
                    continue
                try:
                    found.append(x509.load_der_x509_certificate(der))
                except ValueError:
                    continue
    return tuple(found)


def holder_certificates[T](certs: Iterable[tuple[T, x509.Certificate]]) -> list[tuple[T, x509.Certificate]]:
    """The ``(ident, cert)`` pairs that are not a CA: the holders' own certificates."""
    leaves = []
    for ident, cert in certs:
        try:
            is_ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        except x509.ExtensionNotFound:
            is_ca = False
        if not is_ca:
            leaves.append((ident, cert))
    return leaves


def is_company(cert: x509.Certificate) -> bool:
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    return any(name.type_id.dotted_string == ICP_BRASIL_CNPJ for name in names.get_values_for_type(x509.OtherName))


def describe(cert: x509.Certificate) -> str:
    """One line about a holder certificate, for choosing it: serial, holder, issuer, validity, kind."""

    def name(value):
        found = value.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        return found[0].value if found else value.rfc4514_string()

    until = cert.not_valid_after_utc
    notes = [f"until {until:%Y-%m-%d}"]
    if until < datetime.datetime.now(datetime.UTC):
        notes.append("expired")
    if is_company(cert):
        notes.append("e-CNPJ")
    return f"{serial_hex(cert)}  {name(cert.subject)} (issuer {name(cert.issuer)}; {', '.join(notes)})"


def certificate_chain[T](
    certs: Sequence[tuple[T, x509.Certificate]], issuers: Iterable[x509.Certificate] = (), chosen: str = ""
) -> tuple[T, list[x509.Certificate]]:
    """The holder's certificate followed by its issuers found on the token, then in ``issuers`` for the ones the
    token does not carry. The holder is the only non-CA certificate, or the one whose serial is ``chosen``."""
    leaves = holder_certificates(certs)
    if chosen:
        leaves = [(ident, cert) for ident, cert in leaves if serial_hex(cert) == chosen]
        if not leaves:
            raise RuntimeError(
                f"The certificate chosen in {CHOSEN_CERTIFICATE} ({chosen}) is not on the A3 token; choose another "
                "with: python -m jurisync.connectors.pje.auth.a3 choose"
            )
    elif len(leaves) > 1:
        raise RuntimeError(
            f"The A3 token carries {len(leaves)} holder certificates; choose the one to log in with, once, with: "
            f"python -m jurisync.connectors.pje.auth.a3 choose (kept in {CHOSEN_CERTIFICATE})"
        )
    if not leaves:
        raise RuntimeError("No holder certificate on the A3 token")
    ident, leaf = leaves[0]
    by_subject = {cert.subject: cert for cert in issuers} | {cert.subject: cert for _, cert in certs}
    chain, current = [leaf], leaf
    while current.issuer != current.subject and current.issuer in by_subject:
        current = by_subject[current.issuer]
        chain.append(current)
    return ident, chain


def md5_digest_info(message: bytes | bytearray) -> bytes:
    return MD5_DIGEST_INFO + hashlib.md5(message).digest()


class A3Signer:
    """Opens the token, logs in once and signs SSO challenges. Use as a context manager."""

    def __init__(self, module: str | None = None, pin: str | None = None, *, select: bool = True) -> None:
        """``select=False`` only reads the token's certificates (``certs``), for choosing one: no chain, no login."""
        import PyKCS11

        self._pkcs11 = PyKCS11
        self.lib = PyKCS11.PyKCS11Lib()
        path = module or module_path()
        if not path:
            raise RuntimeError("Set PJE_A3_MODULE to the token's PKCS#11 library")
        self.lib.load(path)
        slots = self.lib.getSlotList(tokenPresent=True)
        if not slots:
            raise RuntimeError("No A3 token is plugged in")
        if len(slots) > 1:
            raise RuntimeError(f"{len(slots)} tokens are plugged in; leave only one")
        self.slot = slots[0]
        info = self.lib.getTokenInfo(self.slot)
        self.serial = (info.serialNumber or "").strip()
        # The configured cloud A3 module, whose app authorises (no PIN sent here). A physical token with a PIN pad
        # also announces a protected path, but keeps its PIN login: only the cloud module changes the flow.
        cloud_modules = {name.lower() for name in CLOUD_MODULES.values()}
        self.cloud = (
            Path(path).name.lower() in cloud_modules and "CKF_PROTECTED_AUTHENTICATION_PATH" in info.flags2text()
        )
        self.session = self.lib.openSession(self.slot, PyKCS11.CKF_SERIAL_SESSION)
        self.logged_in = False
        self.abandoned = False  # a call still waiting for the person in its thread: the session is not touched again
        self.pkcs11_error = PyKCS11.PyKCS11Error
        self._pin = pin
        self._waiting = threading.Lock()
        self._key = None
        self.certs = certs = self._certificates()
        if not select:
            return
        self.ident, self.chain = certificate_chain(certs, chosen=chosen_serial())
        if self.cloud and len(self.chain) == 1:  # the cloud A3 carries the holder's certificate alone
            self.ident, self.chain = certificate_chain(certs, system_issuers(), chosen_serial())

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _certificates(self):
        pkcs11 = self._pkcs11
        result = []
        for obj in self.session.findObjects([(pkcs11.CKA_CLASS, pkcs11.CKO_CERTIFICATE)]):
            value, ident = self.session.getAttributeValue(obj, [pkcs11.CKA_VALUE, pkcs11.CKA_ID])
            result.append((bytes(ident), x509.load_der_x509_certificate(bytes(value))))
        return result

    def unsafe_pin_state(self) -> list[str]:
        flags = self.lib.getTokenInfo(self.slot).flags2text()
        return [text for flag, text in UNSAFE_PIN_FLAGS.items() if flag in flags]

    def login(self) -> None:
        """A single C_Login. A refused PIN becomes PinError and is not retried."""
        pkcs11 = self._pkcs11
        if self.logged_in:
            return
        problems = self.unsafe_pin_state()
        if problems:
            raise PinError(
                "A3 login cancelled: " + "; ".join(problems) + ". Unlock it in tokenadmin first.",
                reason="certificate_refused",
            )
        pin = None if self.cloud else self._pin or stored_pin(self.serial)
        try:
            self._on_token(lambda: self.session.login(pin, pkcs11.CKU_USER))
        except pkcs11.PyKCS11Error as error:
            if error.value == pkcs11.CKR_USER_ALREADY_LOGGED_IN:
                self.logged_in = True
                return
            if self.cloud and error.value in (pkcs11.CKR_FUNCTION_CANCELED, pkcs11.CKR_PIN_INCORRECT):
                raise PinError(
                    f"The A3 authorisation was cancelled or refused ({pkcs11.CKR[error.value]}); not retrying. "
                    "Approve the request in the certificate's app on the next login."
                ) from None
            if error.value in (pkcs11.CKR_PIN_INCORRECT, pkcs11.CKR_PIN_LOCKED, pkcs11.CKR_PIN_LEN_RANGE):
                raise PinError(
                    f"The A3 token refused the PIN ({pkcs11.CKR[error.value]}); not retrying. "
                    "Check the stored PIN before the next login.",
                    reason="certificate_refused",
                ) from None
            raise RuntimeError(f"The A3 token refused the login ({pkcs11.CKR.get(error.value, error.value)})") from None
        self.logged_in = True

    def _on_token(self, call):
        """``call()``; on the cloud A3, given up after PJE_A3_APPROVAL_TIMEOUT seconds.

        Its app's window (PIN and app code) waits for a person, possibly forever. The PKCS#11 call cannot be
        interrupted, so it is left in a daemon thread: this signer stops using the session, the token lock is released,
        ``held_token`` does not open the module again while the call is pending, and the thread logs out and closes the
        session itself if the person answers later.
        """
        if not self.cloud:
            return call()
        timeout = approval_timeout()
        log.info("A3 waits up to %g s for the authorisation in the certificate's app", timeout)
        outcome = {}

        def run():
            try:
                outcome["value"] = call()
            except Exception as error:  # noqa: BLE001 - re-raised in the caller's thread below
                outcome["error"] = error
            with self._waiting:
                outcome["done"] = True
                if self.abandoned:
                    self.abandoned = False
                    try:
                        self.close()
                    except self.pkcs11_error:
                        log.info("The late A3 session could not be closed")

        worker = threading.Thread(target=run, name="a3-approval", daemon=True)
        worker.start()
        worker.join(timeout)
        with self._waiting:
            if not outcome.get("done"):
                self.abandoned = True
                _pending["worker"] = worker
        if self.abandoned:
            raise PinError(
                f"The A3 was not authorised within {timeout:g} s (was the certificate app's window answered?); "
                "not retrying. Answer it on the next login."
            )
        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]

    def _private_key(self):
        pkcs11 = self._pkcs11
        if self._key is None:
            keys = self.session.findObjects(
                [(pkcs11.CKA_CLASS, pkcs11.CKO_PRIVATE_KEY), (pkcs11.CKA_ID, list(self.ident))]
            )
            if len(keys) != 1:
                raise RuntimeError(f"Expected one private key for the A3 certificate, found {len(keys)}")
            self._key = keys[0]
        return self._key

    def session_logged_in(self) -> bool:
        """Whether the module still counts this session as logged in (the cloud A3's may end it on its own)."""
        pkcs11 = self._pkcs11
        try:
            state = self.session.getSessionInfo().state
        except pkcs11.PyKCS11Error:
            return False
        return state in (pkcs11.CKS_RO_USER_FUNCTIONS, pkcs11.CKS_RW_USER_FUNCTIONS)

    def sign_digest_info(self, digest_info: bytes | bytearray) -> bytes:
        """RSA PKCS#1 v1.5 over a DigestInfo built by the caller (CKM_RSA_PKCS); used by TLS client auth."""
        self.login()
        mechanism = self._pkcs11.Mechanism(self._pkcs11.CKM_RSA_PKCS, None)
        key = self._private_key()
        return bytes(self._on_token(lambda: self.session.sign(key, bytes(digest_info), mechanism)))

    def authorise(self) -> None:
        """Ask the person now: desktopID's C_Login returns at once and its window opens at the first signature (then
        each one takes under a second, idle minutes later too), so one throwaway signature of a fixed local text."""
        self.sign_digest_info(SHA256_DIGEST_INFO + hashlib.sha256(b"jurisync-a3-authorisation").digest())

    def sign(self, mensagem: str | bytes | bytearray) -> bytes:
        """MD5withRSA over the challenge, as PJeOffice does."""
        if isinstance(mensagem, str):
            mensagem = mensagem.encode("utf-8")
        return self.sign_digest_info(md5_digest_info(mensagem))

    def chain64(self) -> str:
        return pkipath64(self.chain)

    def pkipath64(self) -> str:
        return java_pkipath64(self.chain)

    def close(self) -> None:
        if self.abandoned:
            return
        try:
            if self.logged_in:
                self.session.logout()
        finally:
            self.session.closeSession()


def _pin_set():
    with A3Signer() as token:
        serial = token.serial
    first = getpass.getpass(f"PIN of A3 token {serial}: ")
    if first != getpass.getpass("Repeat the PIN: "):
        raise SystemExit("PINs differ; nothing was stored.")
    import keyring

    keyring.set_password(KEYRING_SERVICE, f"a3-pin:{serial}", first)
    print(f"PIN stored in the system keyring ({KEYRING_SERVICE} / a3-pin:{serial}).")


def env_file() -> Path:
    """The install's credentials file, where the chosen certificate is kept."""
    from jurisync.paths import USER_ENV_FILE

    return Path(os.environ.get("JURISYNC_ENV_FILE") or USER_ENV_FILE)


def _choose(serial):
    """Store in ``PJE_A3_CERT`` the holder certificate to log in with: ``serial`` when given, else the token's only
    valid personal certificate (not expired, not an e-CNPJ). No PIN is used."""
    from jurisync.install.setup import write_env

    with A3Signer(select=False) as token:
        leaves = [cert for _, cert in holder_certificates(token.certs)]
    print("Holder certificates on the token:")
    for cert in leaves:
        print(f"  {describe(cert)}")
    if serial:
        picked = [cert for cert in leaves if serial_hex(cert) == normal_serial(serial)]
        if not picked:
            raise SystemExit(f"No holder certificate with serial {serial} on the token; nothing was stored.")
    else:
        now = datetime.datetime.now(datetime.UTC)
        picked = [cert for cert in leaves if cert.not_valid_after_utc > now and not is_company(cert)]
        if len(picked) != 1:
            raise SystemExit(
                f"{len(picked)} valid personal certificates: choose one with --serial <serial above>; nothing was "
                "stored."
            )
    path = env_file()
    write_env(path, {CHOSEN_CERTIFICATE: serial_hex(picked[0])})
    print(f"Chosen: {describe(picked[0])}")
    print(f"Stored as {CHOSEN_CERTIFICATE} in {path}: every login uses it until another is chosen.")


def _check(sign):
    """Token, certificate and PIN state; with --sign, one offline test signature verified locally."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    with A3Signer(select=False) as token:
        leaves = holder_certificates(token.certs)
        if len(leaves) > 1 or chosen_serial():
            print("holder certificates on the token:")
            for _, cert in leaves:
                marker = "*" if serial_hex(cert) == chosen_serial() else " "
                print(f" {marker} {describe(cert)}")
    with held_token() as token:
        leaf = token.chain[0]
        print(f"token: {token.serial}")
        print(f"holder: {leaf.subject.rfc4514_string()}")
        print(f"valid until: {leaf.not_valid_after_utc:%Y-%m-%d}; chain: {len(token.chain)} certificates")
        print(f"unsafe PIN state: {token.unsafe_pin_state() or 'none'}")
        if token.cloud:
            print("PIN: none here; the token or its app asks for it (desktopID: its window, PIN and e-token, or push)")
        else:
            print(f"PIN stored: {bool(os.environ.get('PJE_A3_PIN') or _keyring_pin(token.serial))}")
        if sign:
            message = b"jurisync-a3-selftest"
            signature = token.sign(message)
            cast(RSAPublicKey, leaf.public_key()).verify(signature, message, padding.PKCS1v15(), hashes.MD5())
            print(f"signature: ok ({len(signature)} bytes, verified with the certificate)")


def main() -> None:
    parser = argparse.ArgumentParser(description="A3 token for the PJe SSO certificate login")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("pin-set", help="store the token PIN in the system keyring")
    choose = sub.add_parser(
        "choose",
        help=f"choose, once, the holder certificate to log in with (kept in {CHOSEN_CERTIFICATE}; no PIN used)",
    )
    choose.add_argument("--serial", help="the certificate's serial, as listed (default: the only valid e-CPF)")
    check = sub.add_parser("check", help="token, certificate and PIN state (no PIN used)")
    check.add_argument(
        "--sign", action="store_true", help="also log in once (or ask the token's app) and verify a test signature"
    )
    args = parser.parse_args()
    if args.command == "pin-set":
        _pin_set()
    elif args.command == "choose":
        _choose(args.serial)
    else:
        _check(args.sign)


if __name__ == "__main__":
    main()
