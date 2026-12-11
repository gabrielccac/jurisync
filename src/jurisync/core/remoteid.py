"""Certisign's cloud A3 on Linux, through RemoteID-linux (``remoteid servir``): the hosted server's A3 backend.

On Windows the cloud A3 is desktopID's PKCS#11 module (``core.a3``), which opens its own window. On Linux the same
certificate is signed by RemoteID-linux, an unofficial client of Certisign's RemoteID API, installed and signed in to
the office's Certisign account once by the operator (``remoteid entrar``). This module drives its JSON line API
(``remoteid servir``) in a child process, one per login block:

* A signature needs a RemoteID session (Certisign's ``tokensessao``, about 15 minutes), opened by the PIN of the
  certificate together with the 6-digit e-Token code of the Certisign app. RemoteID keeps the session in its own state
  (``estado.json``), so one code serves every login of every process of this user until it ends.
* ``authorize(code)`` opens that session: the office's ``PJE_A3_PIN`` goes as the PIN, the code the person read from
  the app as the code, in the API's ``fatores`` message (never on a command line, in the environment or in a log).
  RemoteID asks the PIN where it asks the account password: it would otherwise send the password kept in the desktop
  keyring as the PIN, so the child never reaches a keyring (``DBUS_SESSION_BUS_ADDRESS`` points nowhere) and no window
  (``DISPLAY``, ``WAYLAND_DISPLAY`` and ``REMOTEID_DIALOGO`` removed).
* ``held()`` opens no session: without one it raises ``CodeRequired`` before any portal is contacted, and the agent
  asks the person for a code (``pje_verify_a3_code`` / ``eproc_verify_a3_code``). Nothing ever waits for a person.
* A refused PIN or code is never retried. Certisign counts wrong PINs and its answer does not say which factor was
  wrong, so a refusal blocks every further attempt for the office (a marker in the cache) until the operator checks the
  PIN and runs ``jurisync-hosted a3 liberar <office>`` (locally ``python -m jurisync.core.remoteid liberar``).

A login signs a ready DigestInfo in the ``cru`` format (``digest_info``): RemoteID-linux (since 0.2.0) sends that
block to Certisign's ``requestHashSessionSignature`` with an empty ``algorithm``, which only applies the PKCS#1 v1.5
padding. So the same session signs the Eproc certificate logins (TLS 1.2 client authentication, ``core.mtls``,
SHA-256) and the national PJe SSO challenge (MD5withRSA, as PJeOffice signs it). Only the ``hash`` field of RemoteID
is SHA-256 alone (``o digest tem de ser SHA-256``); it is used for the authorisation only.

The RemoteID account of this machine is one office's. Hosted, the office names its certificate (``PJE_A3_CERT``, the
serial) and a signature is made only with that certificate of the account, so another office never signs with it.
"""

import argparse
import base64
import contextlib
import datetime
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol, Self, cast

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, utils
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from jurisync.core import credentials
from jurisync.core.certificate import java_pkipath64, pkipath64
from jurisync.core.errors import (
    OPERATOR,
    USER,
    InputError,
    JurisyncError,
    NotConfigured,
    NotEnabled,
    NotSupported,
    PortalUnavailable,
)

log = logging.getLogger(__name__)

# PJE_A3_MODULE value of Certisign's cloud A3 (``core.a3.CLOUD_MODULES``).
CERTISIGN = "certisign"
# Set by the hosted server (never by a vault) for an office whose settings.toml opts in: [hosted] a3 = "remoteid".
HOSTED_SWITCH = "PJE_A3_HOSTED"
HOSTED_VALUE = "remoteid"
# The machine's RemoteID-linux executable, when it is not ``remoteid`` on the PATH.
BINARY = "JURISYNC_REMOTEID_BIN"
PIN = "PJE_A3_PIN"
CHOSEN_CERTIFICATE = "PJE_A3_CERT"
CODE = re.compile(r"\d{6}")
# Seconds before the RemoteID session ends from which a login asks a new code instead of starting.
MARGIN = 60
# Seconds one exchange with RemoteID may take: it calls Certisign's API.
TIMEOUT = 60
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
MD5_DIGEST_INFO = bytes.fromhex("3020300c06082a864886f70d020505000410")
# The DigestInfo prefixes (RFC 8017, 9.2) a login may ask signed: the block goes as it is, and the signature is checked
# against the certificate with the same digest.
DIGEST_INFOS: dict[bytes, hashes.HashAlgorithm] = {
    MD5_DIGEST_INFO: hashes.MD5(),
    bytes.fromhex("3021300906052b0e03021a05000414"): hashes.SHA1(),
    SHA256_DIGEST_INFO: hashes.SHA256(),
    bytes.fromhex("3041300d060960864801650304020205000430"): hashes.SHA384(),
    bytes.fromhex("3051300d060960864801650304020305000440"): hashes.SHA512(),
}
# The fixed local text whose SHA-256 the authorisation signs to open the session; the signature is thrown away.
AUTHORISATION_TEXT = b"jurisync-a3-authorisation"
# RemoteID errors that come before anything reaches Certisign: no PIN or code was used.
NOT_SENT = {"pedido_invalido", "ocupado", "cancelado"}
AUTHORIZE_TOOLS = "eproc_verify_a3_code (ou pje_verify_a3_code, a que estiver disponível)"
BRASILIA = datetime.timezone(datetime.timedelta(hours=-3))


# The tool the agent calls with the person's code (``pje_verify_a3_code`` and ``eproc_verify_a3_code``: one session for
# both systems), its description and the code's field.
AUTHORIZE_TITLE = "Authorize the cloud A3 certificate"
AUTHORIZE_DESCRIPTION = (
    "Open the session of the office's Certisign cloud A3 certificate on the server, with the 6-digit e-Token code the "
    "user reads in the Certisign app. Call it only after a read answered a3_code_required: ask the user for a fresh "
    "code, never guess or reuse one. One session (about 15 minutes) serves every A3 login of the office; "
    "then repeat the read. A refused code is not retried: it answers a3_refused and support has to release it. "
    "Answer: session, until (ISO), codeUsed (false when a session was already open)."
)
CODE_DESCRIPTION = "The 6-digit e-Token code shown now in the Certisign app."


class CodeRequired(JurisyncError):
    """No RemoteID session is open: the person gives the app's code to the authorize tool, then the call is repeated."""

    code = "a3_code_required"
    actor = USER
    retryable = True
    next_step = (
        "peça ao usuário o código de 6 dígitos do e-Token do certificado em nuvem (app da Certisign) e chame "
        f"{AUTHORIZE_TOOLS} com ele; depois repita esta chamada. Nunca invente nem reaproveite um código."
    )


class Refused(JurisyncError):
    """Certisign refused the PIN or the code (or the PIN is blocked): no attempt until the operator releases it."""

    code = "a3_refused"
    actor = OPERATOR
    next_step = (
        "não repita; o A3 em nuvem fica bloqueado para novas tentativas (cada PIN errado conta no HSM da Certisign). "
        "Peça ao usuário para acionar o suporte do Jurisync, que confere o PIN cadastrado e libera."
    )


def enabled() -> bool:
    """Whether the A3 of the current office (or of this local install) is Certisign's cloud A3 through RemoteID-linux:
    ``PJE_A3_MODULE=certisign`` on Linux, and hosted only for an office that opts in (``HOSTED_SWITCH``)."""
    if not sys.platform.startswith("linux") or credentials.env("PJE_A3_MODULE").strip().lower() != CERTISIGN:
        return False
    return not credentials.tenant() or hosted_opt_in()


def hosted_opt_in() -> bool:
    return credentials.env(HOSTED_SWITCH).strip().lower() == HOSTED_VALUE


def require_enabled() -> None:
    if not enabled():
        raise NotEnabled(
            "The cloud A3 authorisation is only for Certisign's cloud certificate on the Linux server (RemoteID), "
            "enabled for this office; here the certificate's own app or token asks for it"
        )


class Channel(Protocol):
    """One ``remoteid servir`` conversation: a JSON object per line each way."""

    def send(self, message: Mapping[str, Any]) -> None: ...

    def receive(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


class Process:
    """``remoteid servir`` in a child process that reaches no keyring and opens no window."""

    def __init__(self, binary: str, timeout: float = TIMEOUT) -> None:
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("DBUS_", "REMOTEID_DIALOGO")) and name not in ("DISPLAY", "WAYLAND_DISPLAY")
        }
        # Without a session bus RemoteID cannot read the account password it would send as the certificate's PIN.
        environment["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent"
        self.timeout = timeout
        self.process = subprocess.Popen(  # noqa: S603 - the operator's RemoteID-linux, no shell
            [binary, "servir"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # its diagnostics go to its own redacted files
            text=True,
            encoding="utf-8",
            env=environment,
        )
        self._lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, name="remoteid-reader", daemon=True).start()

    def _read(self) -> None:
        stdout = self.process.stdout
        assert stdout is not None
        for line in stdout:
            self._lines.put(line)
        self._lines.put("")

    def send(self, message: Mapping[str, Any]) -> None:
        stdin = self.process.stdin
        assert stdin is not None
        try:
            stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            stdin.flush()
        except (BrokenPipeError, OSError):
            raise PortalUnavailable("RemoteID-linux closed its API (remoteid servir)") from None

    def receive(self) -> dict[str, Any]:
        try:
            line = self._lines.get(timeout=self.timeout)
        except queue.Empty:
            raise PortalUnavailable(f"RemoteID-linux did not answer within {self.timeout:g} s") from None
        if not line:
            raise PortalUnavailable("RemoteID-linux closed its API (remoteid servir) without an answer")
        try:
            answer = json.loads(line)
        except ValueError:
            raise RuntimeError("RemoteID-linux answered something that is not JSON") from None
        if not isinstance(answer, dict):
            raise RuntimeError("RemoteID-linux answered something that is not a JSON object")
        return answer

    def close(self) -> None:
        with contextlib.suppress(OSError):
            if self.process.stdin is not None:
                self.process.stdin.close()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(5)


def binary() -> str:
    found = credentials.machine(BINARY) or shutil.which("remoteid") or ""
    if not found:
        raise NotEnabled(
            f"RemoteID-linux is not installed on this machine (remoteid on the PATH or {BINARY}): the cloud A3 cannot "
            "sign here"
        )
    return found


def open_channel() -> Channel:
    """A new ``remoteid servir`` conversation (tests replace it)."""
    return Process(binary())


class Conversation:
    """Requests with ids on one channel. A signature without a session answers with a request for the factors
    (``pedir``) and waits for them on the same id (``reply``); closing the conversation cancels it."""

    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self._next = 0
        self.pending: int | None = None  # the signature that waits for its factors

    def _answer(self, ident: int) -> dict[str, Any]:
        while True:
            answer = self.channel.receive()
            if answer.get("id") in (ident, None):
                return answer
            log.debug("RemoteID answered an earlier request (%s); skipped", answer.get("id"))

    def ask(self, message: Mapping[str, Any]) -> dict[str, Any]:
        self._next += 1
        self.channel.send({**message, "id": self._next})
        answer = self._answer(self._next)
        if wants_factors(answer):
            self.pending = self._next
        return answer

    def reply(self, message: Mapping[str, Any]) -> dict[str, Any]:
        """``message`` (the factors) for the signature that asked for them. It keeps waiting after an answer it could
        not read (``pedido_invalido``) and after a new request for factors."""
        if self.pending is None:
            raise RuntimeError("No RemoteID signature waits for factors")
        ident = self.pending
        self.channel.send({**message, "id": ident})
        answer = self._answer(ident)
        if not wants_factors(answer) and error_of(answer)[0] != "pedido_invalido":
            self.pending = None
        return answer

    def close(self) -> None:
        try:
            if self.pending is not None:
                # Nothing was sent to Certisign for it: RemoteID answers "cancelado".
                self.channel.send({"id": self.pending, "cancelar": True})
                self.channel.receive()
        except (JurisyncError, RuntimeError, OSError):
            log.info("RemoteID did not confirm the cancelled signature request")
        finally:
            self.pending = None
            self.channel.close()


def wants_factors(answer: Mapping[str, Any]) -> bool:
    """Whether RemoteID asks for the factors (PIN and code) before it signs: no session is open."""
    return "pedir" in answer


# What RemoteID-linux 0.5.3 takes for its factors, tried in order while it answers that it could not read them
# (``pedido_invalido``: read locally, nothing sent): the certificate's PIN where it asks the account password (that is
# what it sends to Certisign as the PIN) and the app's code; no local PIN (no file vault is used).
FACTOR_FORMS = (
    lambda pin, code: {"senha": pin, "otp": code},
    lambda pin, code: {"senha": pin, "pin": None, "otp": code},
    lambda pin, code: {"senha": pin, "pin": "", "otp": code},
)


def submit_factors(conversation: Conversation, request: Mapping[str, Any], pin: str, code: str) -> dict[str, Any]:
    """Answer RemoteID's request for factors once. Only a first request that asks the account password (the slot of
    the certificate's PIN) and no local PIN is answered: a request after a refusal (``recusa``) or one that would use
    a stored password is not."""
    asked = request.get("pedir")
    if not isinstance(asked, Mapping) or asked.get("recusa") or asked.get("pedir_pin") or not asked.get("pedir_senha"):
        raise RuntimeError(
            "RemoteID-linux asked for other factors than the certificate's PIN and code (a local PIN, a stored "
            "password or after a refusal); nothing was sent"
        )
    for form in FACTOR_FORMS:
        answer = conversation.reply({"fatores": form(pin, code)})
        if error_of(answer)[0] != "pedido_invalido":
            return answer
    raise RuntimeError("RemoteID-linux did not read the factors in any known form; nothing was sent")


def ok(answer: Mapping[str, Any]) -> Any:
    """The ``ok`` part of an answer; an ``erro`` becomes an exception that names RemoteID's own reason."""
    if "erro" in answer:
        kind, message = error_of(answer)
        if kind == "ocupado":
            raise PortalUnavailable(f"RemoteID-linux is busy with another signature ({message})")
        raise RuntimeError(f"RemoteID-linux refused the request: {kind}: {message}")
    if "ok" not in answer:
        raise RuntimeError("RemoteID-linux answered without ok or erro")
    return answer["ok"]


def error_of(answer: Mapping[str, Any]) -> tuple[str, str]:
    """``(tipo, mensagem)`` of an ``erro`` answer; ``("", "")`` for any other."""
    if "erro" not in answer:
        return "", ""
    error = answer.get("erro")
    if not isinstance(error, Mapping):
        return "erro", str(error or "")
    return str(error.get("tipo") or "erro"), str(error.get("mensagem") or "")


def normal_serial(value: str) -> str:
    return value.strip().lower().replace(":", "").replace(" ", "").lstrip("0")


def choose_certificate(state: Mapping[str, Any]) -> dict[str, Any]:
    """The certificate of the account to sign with: the one ``PJE_A3_CERT`` names; locally, without it, the only (or
    the active) one. Hosted, the office has to name it."""
    if not state.get("preparado"):
        raise NotEnabled(
            "RemoteID-linux is not signed in to a Certisign account on this machine (the operator runs remoteid entrar)"
        )
    certificates = [entry for entry in state.get("certificados") or [] if isinstance(entry, dict)]
    chosen = normal_serial(credentials.env(CHOSEN_CERTIFICATE))
    if chosen:
        found = [entry for entry in certificates if normal_serial(str(entry.get("serie", ""))) == chosen]
        if not found:
            raise NotConfigured(
                "The cloud A3 certificate chosen for this office is not in the RemoteID account of this machine",
                setting=CHOSEN_CERTIFICATE,
            )
        return found[0]
    if credentials.tenant():
        raise NotConfigured(
            "The office has not named its cloud A3 certificate (serial) for the server", setting=CHOSEN_CERTIFICATE
        )
    active = [entry for entry in certificates if entry.get("ativo")] or certificates
    if len(active) != 1:
        raise NotConfigured(
            f"The RemoteID account has {len(active)} certificates; name the one to sign with",
            setting=CHOSEN_CERTIFICATE,
        )
    return active[0]


def session_until(certificate: Mapping[str, Any]) -> float:
    """When the RemoteID session of this certificate ends (epoch seconds), or 0 when none is open."""
    session = certificate.get("sessao")
    if not isinstance(session, Mapping) or not session.get("aberta"):
        return 0
    try:
        return float(session.get("ate") or 0)
    except (TypeError, ValueError):
        return 0


def session_open(certificate: Mapping[str, Any], now: float | None = None) -> bool:
    return session_until(certificate) - MARGIN > (time.time() if now is None else now)


def _certificate(text: str) -> x509.Certificate:
    text = text.strip()
    if "-----BEGIN" in text:
        return x509.load_pem_x509_certificate(text.encode("ascii"))
    return x509.load_der_x509_certificate(base64.b64decode(text, validate=True))


def state_file() -> Path:
    """RemoteID-linux's own state (read only here, for the issuers it downloaded)."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "remoteid" / "estado.json"


def stored_issuers(leaf: str) -> list[str]:
    """The issuers (base64 DER) RemoteID keeps for the certificate whose base64 DER is ``leaf``; [] when unknown. The
    ``estado`` answer names them only."""
    try:
        state = json.loads(state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    for entry in state.get("certificados") or [] if isinstance(state, dict) else []:
        if isinstance(entry, dict) and str(entry.get("base64") or "").strip() == leaf.strip():
            return [str(text) for text in entry.get("cadeia") or []]
    return []


def chain_of(certificate: Mapping[str, Any]) -> list[x509.Certificate]:
    """The holder's certificate followed by its issuers: the ones the answer carries, else the ones RemoteID keeps."""
    text = str(certificate.get("certificado") or "")
    leaf = _certificate(text)
    chain = [leaf]
    for issuer_text in certificate.get("cadeia") or []:
        try:
            issuer = _certificate(str(issuer_text))
        except ValueError:
            continue  # ``estado`` lists the issuers by name
        if issuer not in chain:
            chain.append(issuer)
    if len(chain) == 1:
        for issuer_text in stored_issuers(text):
            try:
                issuer = _certificate(issuer_text)
            except ValueError:
                continue
            if issuer not in chain:
                chain.append(issuer)
    if len(chain) == 1:
        log.warning("The cloud A3 chain has the holder's certificate only: RemoteID keeps no issuers for it")
    return chain


def iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, BRASILIA).replace(microsecond=0).isoformat()


# A refusal blocks the office's next attempts: a marker file, kept apart per office, that holds no secret.
def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "jurisync" / "remoteid"


def refusal_path(tenant: str | None = None) -> Path:
    tenant = credentials.tenant() if tenant is None else tenant
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", tenant) or "local"
    return cache_dir() / f"{name}.recusa"


def refused_before() -> bool:
    return refusal_path().exists()


def _block(kind: str) -> None:
    path = refusal_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(f"{int(time.time())} {kind}\n", encoding="utf-8")
    log.warning("The cloud A3 refused the authorisation (%s); further attempts are blocked until released", kind)


def release(tenant: str = "") -> bool:
    """Lift the block a refusal left for an office (``""``: this local install); True when there was one."""
    path = refusal_path(tenant)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def _state(conversation: Conversation) -> dict[str, Any]:
    state = ok(conversation.ask({"op": "estado"}))
    if not isinstance(state, dict):
        raise RuntimeError("RemoteID-linux answered estado without an object")
    return state


def _signature(value: Any) -> bytes:
    """The raw RSA signature of a ``cru`` answer (its ``assinatura``, base64), checked by the caller."""
    if isinstance(value, Mapping):
        value = value.get("assinatura") or value.get("cru") or value.get("base64")
    if not isinstance(value, str) or not value:
        raise RuntimeError("RemoteID-linux answered the signature without its bytes")
    return base64.b64decode(value)


def digest_info_algorithm(digest_info: bytes) -> tuple[bytes, hashes.HashAlgorithm]:
    """The DigestInfo prefix of ``digest_info`` and its digest; ``NotSupported`` (nothing sent) for any other block."""
    for prefix, algorithm in DIGEST_INFOS.items():
        if digest_info.startswith(prefix) and len(digest_info) == len(prefix) + algorithm.digest_size:
            return prefix, algorithm
    raise NotSupported(
        "The cloud A3 through RemoteID-linux signs a DigestInfo of MD5, SHA-1 or SHA-2 only; this login asked another "
        "block. Nothing was sent"
    )


class RemoteIDSigner:
    """The ``A3Signer`` surface (``chain``, ``sign``, ``sign_digest_info``, ``chain64``, ``pkipath64``) on a RemoteID
    session that is already open. Use as a context manager: it ends the ``remoteid servir`` child."""

    cloud = True
    abandoned = False
    # The digests the TLS client authentication offers (``core.mtls``): SHA-256, proven with the Eproc logins.
    digest_algorithms = ("sha256",)

    def __init__(self, conversation: Conversation, certificate: Mapping[str, Any]) -> None:
        self.conversation = conversation
        self.serial = str(certificate.get("serie") or "")
        self.chain = chain_of(certificate)
        self.signatures = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def unsafe_pin_state(self) -> list[str]:
        return []

    def session_logged_in(self) -> bool:
        return True

    def sign_digest_info(self, digest_info: bytes | bytearray) -> bytes:
        """RSA PKCS#1 v1.5 over a DigestInfo (MD5, SHA-1, SHA-256, SHA-384 or SHA-512), in the HSM; checked against
        the certificate before it is used."""
        digest_info = bytes(digest_info)
        prefix, algorithm = digest_info_algorithm(digest_info)
        answer = self.conversation.ask(
            {
                "op": "assinar",
                "formato": "cru",
                "digest_info": base64.b64encode(digest_info).decode("ascii"),
                "certificado": self.serial,
            }
        )
        if wants_factors(answer):
            # Cancelled when the conversation closes: nothing reaches Certisign.
            raise CodeRequired("The cloud A3 session ended before this login signed; nothing was sent to the portal")
        signature = _signature(ok(answer))
        public = cast(RSAPublicKey, self.chain[0].public_key())
        try:
            public.verify(signature, digest_info[len(prefix) :], padding.PKCS1v15(), utils.Prehashed(algorithm))
        except InvalidSignature:
            raise RuntimeError("RemoteID-linux signed with a key that is not the chosen certificate's") from None
        self.signatures += 1
        return signature

    def authorise(self) -> None:
        """Nothing to ask here: ``held`` gives this signer only with a session open."""

    def sign(self, mensagem: str | bytes | bytearray) -> bytes:
        """MD5withRSA over the challenge, as PJeOffice signs the PJe SSO's (``sso.autenticador``)."""
        if isinstance(mensagem, str):
            mensagem = mensagem.encode("utf-8")
        return self.sign_digest_info(MD5_DIGEST_INFO + hashlib.md5(mensagem).digest())

    def chain64(self) -> str:
        return pkipath64(self.chain)

    def pkipath64(self) -> str:
        return java_pkipath64(self.chain)

    def close(self) -> None:
        self.conversation.close()


def _require_open(certificate: Mapping[str, Any]) -> None:
    if session_open(certificate):
        return
    if refused_before():
        raise Refused("The cloud A3 refused an earlier authorisation; no new attempt until support releases it")
    raise CodeRequired("The cloud A3 certificate needs the 6-digit e-Token code of the Certisign app (no open session)")


def require_session() -> None:
    """``CodeRequired`` (or ``Refused``) unless the office's RemoteID session is open: checked before a login starts."""
    conversation = Conversation(open_channel())
    try:
        _require_open(choose_certificate(_state(conversation)))
    finally:
        conversation.close()


@contextlib.contextmanager
def held() -> Iterator[RemoteIDSigner]:
    """The office's cloud A3 when its RemoteID session is open; ``CodeRequired`` before any portal is contacted
    otherwise. The caller holds ``core.a3.token_lock``."""
    conversation = Conversation(open_channel())
    try:
        certificate = choose_certificate(_state(conversation))
        _require_open(certificate)
        signer = RemoteIDSigner(conversation, certificate)
    except BaseException:
        conversation.close()
        raise
    with signer:
        yield signer


def authorize(code: str) -> dict[str, Any]:
    """Open the office's RemoteID session with its PIN and the app's ``code``: one attempt, never repeated. An open
    session is kept as it is and the code is not used."""
    from jurisync.core.a3 import token_lock

    require_enabled()
    code = code.strip()
    if not CODE.fullmatch(code):
        raise InputError("The e-Token code of the Certisign app has 6 digits")
    with token_lock():
        if refused_before():
            raise Refused("The cloud A3 refused an earlier authorisation; no new attempt until support releases it")
        conversation = Conversation(open_channel())
        try:
            certificate = choose_certificate(_state(conversation))
            if session_open(certificate):
                return answer(certificate, used=False)
            pin = credentials.env(PIN).strip()
            if not pin:
                raise NotConfigured("The cloud A3 certificate's PIN is not stored for this office", setting=PIN)
            serial = str(certificate.get("serie") or "")
            request = conversation.ask(
                {
                    "op": "assinar",
                    "formato": "cru",
                    "hash": hashlib.sha256(AUTHORISATION_TEXT).hexdigest(),
                    "certificado": serial,
                }
            )
            if wants_factors(request):
                try:
                    result = submit_factors(conversation, request, pin, code)
                except PortalUnavailable:
                    # No answer after the factors went out: Certisign may have counted them. Treated as a refusal.
                    _block("sem_resposta")
                    raise Refused(
                        "RemoteID-linux gave no answer after the PIN and code were sent; not retrying"
                    ) from None
                if wants_factors(result):
                    # RemoteID asks again after Certisign's refusal: never answered (cancelled when it closes).
                    _block("recusa")
                    raise Refused("Certisign refused the cloud A3 PIN or code; not retrying")
                kind, message = error_of(result)
                if kind in NOT_SENT:
                    raise RuntimeError(f"RemoteID-linux did not send the factors: {kind}: {message}")
                if kind:
                    _block(kind)
                    raise Refused(f"Certisign refused the cloud A3 authorisation ({kind}: {message}); not retrying")
                ok(result)
            else:
                ok(request)  # a session opened meanwhile (another process): signed without asking
            certificate = choose_certificate(_state(conversation))
            if not session_open(certificate):
                raise RuntimeError("RemoteID-linux signed, but shows no open session afterwards")
            log.info("Cloud A3 session opened until %s", iso(session_until(certificate)))
            return answer(certificate, used=True)
        finally:
            conversation.close()


def answer(certificate: Mapping[str, Any], *, used: bool) -> dict[str, Any]:
    return {
        "success": True,
        "session": "open",
        "until": iso(session_until(certificate)),
        "codeUsed": used,
    }


def status() -> dict[str, Any]:
    """The session of the office's certificate, without asking anything."""
    conversation = Conversation(open_channel())
    try:
        certificate = choose_certificate(_state(conversation))
    finally:
        conversation.close()
    until = session_until(certificate)
    return {
        "session": "open" if session_open(certificate) else "closed",
        "until": iso(until) if until else None,
        "blocked": refused_before(),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Certisign's cloud A3 through RemoteID-linux")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("estado", help="the RemoteID session of the chosen certificate (nothing is asked or sent)")
    freeing = sub.add_parser("liberar", help="allow new authorisations after a refusal, once the PIN was checked")
    freeing.add_argument("tenant", nargs="?", default="", help="the hosted office (default: this local install)")
    args = parser.parse_args(argv)
    if args.command == "liberar":
        released = release(args.tenant)
        print("Liberado." if released else "Nada a liberar: não havia recusa registrada.")
        return
    print(json.dumps(status(), ensure_ascii=False))


if __name__ == "__main__":
    main()
