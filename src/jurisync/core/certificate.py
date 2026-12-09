"""The A1 certificate (``.p12``/``.pfx``): loading it and presenting it in a mutual-TLS handshake.

Locally the file comes from the path in an environment variable; hosted, from the office's vault bytes
(``credentials.read_file``). The PEM pair that ``curl_cffi`` needs for ``cert=`` (the private key without a password)
is written to a private temporary directory only for the duration of the block and removed with it. On the server
that directory is in memory (``pem_root``), so the key never reaches a disk; a killed process leaves the files there
until the service stops. On a machine without tmpfs (Windows: the local install) the key does go through the disk,
in the user's temporary directory, for the length of the handshake; a pair a killed process left there is removed the
next time an A1 is loaded (``remove_stale_pems``).
"""

import base64
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from cryptography.x509 import Certificate

from jurisync.core import credentials
from jurisync.core.session_pool import MissingLogin


def _der_length(n):
    if n < 128:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def pkipath_encode(certs_der: Iterable[bytes]) -> bytes:
    """Java CertPath PkiPath: DER SEQUENCE OF Certificate (the chain format of the PJeOffice and A3 signers)."""
    body = b"".join(certs_der)
    return b"\x30" + _der_length(len(body)) + body


def pkipath64(certs: Sequence[Certificate], root_first: bool = False) -> str:
    """Base64 PkiPath of ``certs`` in their order, or reversed when ``root_first``."""
    from cryptography.hazmat.primitives.serialization import Encoding

    ordered = reversed(certs) if root_first else certs
    return base64.b64encode(pkipath_encode([c.public_bytes(Encoding.DER) for c in ordered])).decode("ascii")


def java_pkipath64(path: Sequence[Certificate]) -> str:
    """Base64 of Java's ``CertPath.getEncoded("PkiPath")`` for a holder-first path: Java writes it root first.

    This is what PJeOffice sends as ``cadeiaCertificado``. A server decoding it with ``generateCertPath(.., "PkiPath")``
    gets the holder back at index 0; a holder-first encoding would give it the root CA instead.
    """
    return pkipath64(path, root_first=True)


def issuer_path(cert: Certificate, chain: Sequence[Certificate]) -> list[Certificate]:
    """``cert`` followed by its issuers from ``chain``, up to the root: the order a Java KeyStore keeps a chain in.

    A .p12 may store the CA certificates in any order; certificates that are not issuers of the path are dropped.
    """
    by_subject = {c.subject: c for c in chain}
    path, current = [cert], cert
    while current.issuer != current.subject and current.issuer in by_subject and len(path) <= len(chain):
        current = by_subject.pop(current.issuer)
        path.append(current)
    return path


def sign_mensagem(mensagem: str | bytes, key: PrivateKeyTypes) -> bytes:
    """What PJeOffice's ``cnj.autenticador`` sends for a challenge: raw MD5withRSA bytes, not a CMS envelope."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    if isinstance(mensagem, str):
        mensagem = mensagem.encode("utf-8")
    return cast(RSAPrivateKey, key).sign(mensagem, padding.PKCS1v15(), hashes.MD5())


DEFAULT_FILE = "PJE_A1_P12"
DEFAULT_PIN = "PJE_A1_PIN"


def credential_names(prefix: str = "") -> tuple[str, str]:
    """``(file_name, pin_name)`` of the A1 credentials: ``<prefix>_A1_P12``/``<prefix>_A1_PIN`` when the account sets
    that file (a certificate for one system only), otherwise the shared ``PJE_A1_P12``/``PJE_A1_PIN``."""
    if prefix and credentials.has(f"{prefix}_A1_P12"):
        own_pin = f"{prefix}_A1_PIN"
        return f"{prefix}_A1_P12", own_pin if credentials.has(own_pin) else DEFAULT_PIN
    return DEFAULT_FILE, DEFAULT_PIN


class CertificateUnreadable(ValueError):
    """The A1 file could not be opened with its PIN (a wrong PIN, or not a PKCS#12 file); nothing was sent anywhere."""


def load_a1(
    p12_path: str | Path | None, pin: str | None, *, name: str = DEFAULT_FILE
) -> tuple[PrivateKeyTypes, Certificate, list[Certificate]]:
    """Load ``(key, cert, chain)`` from ``p12_path``, or from the account's ``name`` credential when it is None."""
    from cryptography.hazmat.primitives.serialization import pkcs12

    remove_stale_pems()

    data = Path(p12_path).read_bytes() if p12_path else credentials.read_file(name)
    try:
        key, cert, chain = pkcs12.load_key_and_certificates(data, (pin or "").encode("utf-8"))
    except ValueError:
        raise CertificateUnreadable(
            "The A1 file could not be opened with its PIN (wrong PIN or not a PKCS#12 file)"
        ) from None
    if key is None or cert is None:
        raise CertificateUnreadable("A1 file has no private key/certificate (wrong PIN?)")
    return key, cert, list(chain or [])


def is_configured(prefix: str = "") -> bool:
    """Whether the account sets the A1 file and the PIN ``load_configured(prefix)`` reads."""
    return all(credentials.has(name) for name in credential_names(prefix))


def load_configured(
    prefix: str = "", *, pin: str | None = None, p12_path: str | Path | None = None
) -> tuple[PrivateKeyTypes, Certificate, list[Certificate]]:
    """``(key, cert, chain)`` of the account's A1 (``credential_names(prefix)``), honoring an explicit PIN and path."""
    file_name, pin_name = credential_names(prefix)
    pin = pin or credentials.env(pin_name)
    if not pin:
        raise MissingLogin(f"Set {pin_name} to the A1 certificate password")
    return load_a1(p12_path, pin, name=file_name)


# ICP-Brasil e-CPF: the holder's common name ends in ``:<CPF>``.
ICP_CPF = re.compile(r":(\d{11})$")


def holder_cpf(cert: Certificate) -> str | None:
    """The CPF of an ICP-Brasil e-CPF (the digits after ``:`` in its common name); None for any other certificate."""
    from cryptography.x509.oid import NameOID

    names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    match = ICP_CPF.search(str(names[0].value).strip()) if names else None
    return match.group(1) if match else None


# ICP-Brasil SAN otherName with a natural person's data (DOC-ICP-04, 7.1.2.2 c and f): birth date (DDMMAAAA), CPF
# (11 digits), NIS (11 digits), RG (15 positions), then the RG's issuer and its state in up to 10 positions, only
# the ones needed, and left out when there is no RG; a value the holder lacks is filled with zeros.
ICP_BRASIL_PERSON = "2.16.76.1.3.1"
ICP_PERSON_FIELD = re.compile(
    r"(?P<birth>\d{8})(?P<cpf>\d{11})(?P<nis>\d{11})(?P<rg>[0-9A-Za-z ./-]{15})(?P<issuer>[0-9A-Za-z ./-]{0,10})"
)
# An issuer and its state: the issuing body in letters (two or more, possibly split by one separator), then the
# state's two letters, optionally after one separator ("SSPPE", "SSP/PE", "SDS-PE", "SSP PE"); padding after it in
# spaces or zeros. Never punctuation alone, a lone letter nor a body without its state.
ICP_ISSUER = re.compile(r"(?P<body>[A-Za-z]{2,}(?:[ ./-][A-Za-z]+)*?)[ ./-]?(?P<state>[A-Za-z]{2})[ 0]*")
BRAZIL_STATES = frozenset(
    [
        "AC",
        "AL",
        "AP",
        "AM",
        "BA",
        "CE",
        "DF",
        "ES",
        "GO",
        "MA",
        "MT",
        "MS",
        "MG",
        "PA",
        "PB",
        "PR",
        "PE",
        "PI",
        "RJ",
        "RN",
        "RS",
        "RO",
        "RR",
        "SC",
        "SP",
        "SE",
        "TO",
    ]
)
# The string types the otherName's value is encoded as (OCTET STRING, UTF8String, PrintableString, IA5String).
_ICP_STRING_TAGS = frozenset({0x04, 0x0C, 0x13, 0x16})


def _der_text(value: bytes) -> str | None:
    """The text of one DER string TLV (short or long length); None for anything else."""
    if len(value) < 2 or value[0] not in _ICP_STRING_TAGS:
        return None
    length, start = value[1], 2
    if length & 0x80:
        size = length & 0x7F
        if not 1 <= size <= 2 or len(value) < 2 + size:
            return None
        length, start = int.from_bytes(value[2 : 2 + size], "big"), 2 + size
    if len(value) != start + length:
        return None
    try:
        return value[start:].decode("ascii")
    except UnicodeDecodeError:
        return None


def _person_field_cpf(value: bytes) -> str | None:
    """The CPF of one well-formed natural person's field: the whole layout matches, the birth date is a real date,
    the issuer agrees with the RG (left out without one, letters with one) and the CPF's check digits are right.
    None otherwise."""
    import datetime

    text = _der_text(value)
    match = ICP_PERSON_FIELD.fullmatch(text) if text is not None else None
    if match is None:
        return None
    birth = match["birth"]
    try:
        datetime.date(int(birth[4:]), int(birth[2:4]), int(birth[:2]))
    except ValueError:
        return None
    rg, issuer = match["rg"].strip(" 0"), match["issuer"]
    if not rg and issuer.strip():
        return None  # no RG: its issuer is left out
    if rg and not re.search(r"[0-9A-Za-z]", rg):
        return None  # an RG of punctuation alone: malformed
    issued = ICP_ISSUER.fullmatch(issuer) if rg else None
    if rg and (issued is None or issued["state"].upper() not in BRAZIL_STATES):
        return None  # an RG: its issuing body and a real state, in letters
    cpf = match["cpf"]
    return cpf if cpf_valid(cpf) else None


def cpf_valid(cpf: str) -> bool:
    """Whether ``cpf`` is 11 digits, not all the same, whose two check digits are right."""
    if not re.fullmatch(r"\d{11}", cpf) or len(set(cpf)) == 1:
        return False
    digits = [int(char) for char in cpf]
    for size in (9, 10):
        total = sum(digit * weight for digit, weight in zip(digits[:size], range(size + 1, 1, -1), strict=True))
        if (total * 10) % 11 % 10 != digits[size]:
            return False
    return True


def person_cpf(cert: Certificate) -> str | None:
    """The CPF an ICP-Brasil certificate of a natural person carries in its own field: the one otherName
    ``2.16.76.1.3.1`` of its Subject Alternative Name, well formed (``ICP_PERSON_FIELD``). None, never a guess from the
    common name, when the certificate has no such field (an e-CNPJ, a self-signed or any other certificate), has more
    than one (identical or not), or the field is malformed; and when the certificate's extensions cannot be read
    (a duplicated extension, a name type the library does not know, bad DER)."""
    from cryptography import x509

    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        fields = [
            name.value
            for name in names.get_values_for_type(x509.OtherName)
            if name.type_id.dotted_string == ICP_BRASIL_PERSON
        ]
    except x509.ExtensionNotFound:
        return None
    except (ValueError, x509.DuplicateExtension, x509.UnsupportedGeneralNameType):
        return None
    if len(fields) != 1:
        return None
    return _person_field_cpf(fields[0])


def write_pem(
    directory: str | Path, key: PrivateKeyTypes, cert: Certificate, chain: Iterable[Certificate]
) -> tuple[str, str]:
    """``(cert.pem, key.pem)`` paths. cert.pem carries the intermediates: the handshake fails without the chain."""
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    cert_path, key_path = Path(directory) / "cert.pem", Path(directory) / "key.pem"
    cert_path.write_bytes(b"".join(item.public_bytes(Encoding.PEM) for item in (cert, *chain)))
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    key_path.chmod(0o600)
    return str(cert_path), str(key_path)


def pem_root() -> str | None:
    """A directory in memory (tmpfs) for the temporary PEM pair, None when this machine has none.

    The service's ``RuntimeDirectory=`` (``$RUNTIME_DIRECTORY``, under /run: systemd removes it when the service stops)
    comes first, then /dev/shm. Elsewhere (Windows, macOS: a local install on the office's own computer) the pair goes
    to the system's temporary directory.
    """
    for root in (os.environ.get("RUNTIME_DIRECTORY", "").split(os.pathsep)[0], "/dev/shm"):
        if root and os.path.isdir(root) and os.access(root, os.W_OK | os.X_OK):
            return root
    return None


PEM_PREFIX = "jurisync-mtls-"
# A PEM folder older than this was left by a process that died inside the block: no handshake lasts that long.
STALE_PEM_SECONDS = 3600


def remove_stale_pems(now: float | None = None) -> None:
    """Delete the ``jurisync-mtls-*`` folders a killed process left on disk (a machine without tmpfs: Windows). Under
    tmpfs nothing is done: the files never reached a disk and systemd removes the service's directory."""
    if pem_root() is not None:
        return
    now = time.time() if now is None else now
    root = Path(tempfile.gettempdir())
    for folder in root.glob(f"{PEM_PREFIX}*"):
        try:
            stale = folder.is_dir() and now - folder.stat().st_mtime > STALE_PEM_SECONDS
        except OSError:
            continue
        if stale:
            shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def client_certificate(
    key: PrivateKeyTypes, cert: Certificate, chain: Iterable[Certificate]
) -> Iterator[tuple[str, str]]:
    """The ``cert=`` pair for a TLS handshake, valid only inside the block."""
    with tempfile.TemporaryDirectory(prefix=PEM_PREFIX, dir=pem_root()) as directory:
        os.chmod(directory, 0o700)
        yield write_pem(directory, key, cert, chain)
