"""The A1 certificate (``.p12``/``.pfx``): loading it and presenting it in a mutual-TLS handshake.

Locally the file comes from the path in an environment variable; hosted, from the office's vault bytes
(``credentials.read_file``). The PEM pair that ``curl_cffi`` needs for ``cert=`` (the private key without a password)
is written to a private temporary directory only for the duration of the block and removed with it. On the server
that directory is in memory (``pem_root``), so the key never reaches a disk; a killed process leaves the files there
until the service stops.
"""

import base64
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from jurisync.core import credentials
from jurisync.core.session_pool import MissingLogin


def _der_length(n):
    if n < 128:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def pkipath_encode(certs_der):
    """Java CertPath PkiPath: DER SEQUENCE OF Certificate (the chain format of the PJeOffice and A3 signers)."""
    body = b"".join(certs_der)
    return b"\x30" + _der_length(len(body)) + body


def java_pkipath64(path):
    """Base64 of Java's ``CertPath.getEncoded("PkiPath")`` for a holder-first path: Java writes it root first.

    This is what PJeOffice sends as ``cadeiaCertificado``. A server decoding it with ``generateCertPath(.., "PkiPath")``
    gets the holder back at index 0; a holder-first encoding would give it the root CA instead.
    """
    from cryptography.hazmat.primitives.serialization import Encoding

    return base64.b64encode(pkipath_encode([c.public_bytes(Encoding.DER) for c in reversed(path)])).decode("ascii")


def issuer_path(cert, chain):
    """``cert`` followed by its issuers from ``chain``, up to the root: the order a Java KeyStore keeps a chain in.

    A .p12 may store the CA certificates in any order; certificates that are not issuers of the path are dropped.
    """
    by_subject = {c.subject: c for c in chain}
    path, current = [cert], cert
    while current.issuer != current.subject and current.issuer in by_subject and len(path) <= len(chain):
        current = by_subject.pop(current.issuer)
        path.append(current)
    return path


def sign_mensagem(mensagem, key):
    """What PJeOffice's ``cnj.autenticador`` sends for a challenge: raw MD5withRSA bytes, not a CMS envelope."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    if isinstance(mensagem, str):
        mensagem = mensagem.encode("utf-8")
    return key.sign(mensagem, padding.PKCS1v15(), hashes.MD5())


DEFAULT_FILE = "PJE_A1_P12"
DEFAULT_PIN = "PJE_A1_PIN"


def credential_names(prefix=""):
    """``(file_name, pin_name)`` of the A1 credentials: ``<prefix>_A1_P12``/``<prefix>_A1_PIN`` when the account sets
    that file (a certificate for one system only), otherwise the shared ``PJE_A1_P12``/``PJE_A1_PIN``."""
    if prefix and credentials.has(f"{prefix}_A1_P12"):
        own_pin = f"{prefix}_A1_PIN"
        return f"{prefix}_A1_P12", own_pin if credentials.has(own_pin) else DEFAULT_PIN
    return DEFAULT_FILE, DEFAULT_PIN


def load_a1(p12_path, pin, *, name=DEFAULT_FILE):
    """Load ``(key, cert, chain)`` from ``p12_path``, or from the account's ``name`` credential when it is None."""
    from cryptography.hazmat.primitives.serialization import pkcs12

    data = Path(p12_path).read_bytes() if p12_path else credentials.read_file(name)
    key, cert, chain = pkcs12.load_key_and_certificates(data, (pin or "").encode("utf-8"))
    if key is None or cert is None:
        raise ValueError("A1 file has no private key/certificate (wrong PIN?)")
    return key, cert, list(chain or [])


def is_configured(prefix=""):
    """Whether the account sets the A1 file and the PIN ``load_configured(prefix)`` reads."""
    return all(credentials.has(name) for name in credential_names(prefix))


def load_configured(prefix="", *, pin=None, p12_path=None):
    """``(key, cert, chain)`` of the account's A1 (``credential_names(prefix)``), honoring an explicit PIN and path."""
    file_name, pin_name = credential_names(prefix)
    pin = pin or credentials.env(pin_name)
    if not pin:
        raise MissingLogin(f"Set {pin_name} to the A1 certificate password")
    return load_a1(p12_path, pin, name=file_name)


def write_pem(directory, key, cert, chain):
    """``(cert.pem, key.pem)`` paths. cert.pem carries the intermediates: the handshake fails without the chain."""
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    cert_path, key_path = Path(directory) / "cert.pem", Path(directory) / "key.pem"
    cert_path.write_bytes(b"".join(item.public_bytes(Encoding.PEM) for item in (cert, *chain)))
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    key_path.chmod(0o600)
    return str(cert_path), str(key_path)


def pem_root():
    """A directory in memory (tmpfs) for the temporary PEM pair, None when this machine has none.

    The service's ``RuntimeDirectory=`` (``$RUNTIME_DIRECTORY``, under /run: systemd removes it when the service stops)
    comes first, then /dev/shm. Elsewhere (Windows, macOS: a local install on the office's own computer) the pair goes
    to the system's temporary directory.
    """
    for root in (os.environ.get("RUNTIME_DIRECTORY", "").split(os.pathsep)[0], "/dev/shm"):
        if root and os.path.isdir(root) and os.access(root, os.W_OK | os.X_OK):
            return root
    return None


@contextmanager
def client_certificate(key, cert, chain):
    """The ``cert=`` pair for a TLS handshake, valid only inside the block."""
    with tempfile.TemporaryDirectory(prefix="jurisync-mtls-", dir=pem_root()) as directory:
        os.chmod(directory, 0o700)
        yield write_pem(directory, key, cert, chain)
