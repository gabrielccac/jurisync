"""Sign the PJe SSO challenge with an A1 certificate, without PJeOffice."""

import argparse
import base64
import json
import os
from pathlib import Path

from jurisync.core import certificate
from jurisync.core.certificate import issuer_path, java_pkipath64, pkipath_encode, sign_mensagem
from jurisync.core.http import IMPERSONATE
from jurisync.core.session_pool import LoginRejected

SSO_CALLBACK = "https://sso.cloud.pje.jus.br/auth/realms/pje/pjeoffice-rest"


def a1_path():
    """The A1 file configured for this customer (PJE_A1_P12), for a local install."""
    path = os.environ.get("PJE_A1_P12")
    if not path:
        raise RuntimeError("Set PJE_A1_P12 to the A1 .p12/.pfx file")
    return Path(path.strip().strip('"')).expanduser()


def certificate_chain64(cert, chain):
    """Base64 PkiPath (Java CertPath): DER SEQUENCE OF certificates.

    Matches signer4j ``Certificates.toByteArray`` (``PkiPath`` encoding),
    NOT raw DER concatenation.
    """
    from cryptography.hazmat.primitives.serialization import Encoding

    blobs = [cert.public_bytes(Encoding.DER)]
    blobs.extend(c.public_bytes(Encoding.DER) for c in chain)
    return base64.b64encode(pkipath_encode(blobs)).decode("ascii")


class A1Signer:
    """The A1 key in memory, with the same interface as the A3 token signer."""

    def __init__(self, key, cert, chain):
        self.key, self.cert, self.chain = key, cert, chain

    def sign(self, mensagem):
        return sign_mensagem(mensagem, self.key)

    def chain64(self):
        return certificate_chain64(self.cert, self.chain)

    def pkipath64(self):
        return java_pkipath64(issuer_path(self.cert, self.chain))


def build_payload(token, mensagem, signature, chain64):
    return {
        "uuid": token,
        "mensagem": mensagem,
        "assinatura": base64.b64encode(signature).decode("ascii"),
        "certChain": chain64,
    }


def post_result(session, payload):
    """Send the callback with the SSO cookies from the challenge session."""
    response = session.post(
        SSO_CALLBACK,
        json=payload,
        headers={"Accept": "application/json", "versao": "2.5.16"},
        impersonate=IMPERSONATE,
        allow_redirects=False,
        timeout=30,
    )
    if not 200 <= response.status_code < 300:
        message = f"SSO rejected the certificate callback (HTTP {response.status_code})"
        if response.status_code in {401, 403}:
            raise LoginRejected(message, reason="certificate_refused")
        raise RuntimeError(message)
    return response


def main():
    parser = argparse.ArgumentParser(description="Preview a native PJe SSO signature offline")
    parser.add_argument("--p12", type=Path, default=None)
    parser.add_argument("--pin", default=os.environ.get("PJE_A1_PIN"))
    parser.add_argument("--mensagem", required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args()
    if not args.pin:
        parser.error("PIN via --pin ou PJE_A1_PIN")
    key, cert, chain = certificate.load_a1(args.p12 or a1_path(), args.pin)
    signature = sign_mensagem(args.mensagem, key)
    payload = build_payload(args.token, args.mensagem, signature, certificate_chain64(cert, chain))
    payload["assinatura"] = payload["assinatura"][:64] + "..."
    print(json.dumps({"ok": True, "payload_preview": payload, "signature_bytes": len(signature)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
