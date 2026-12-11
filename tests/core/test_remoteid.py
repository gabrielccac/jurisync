"""Certisign's cloud A3 on Linux through RemoteID-linux (``core.remoteid``), against a fake ``remoteid servir``: the
code opens one session and is never retried, a login without a session asks for the code before anything is sent,
and signatures are SHA-256 only and checked against the certificate. Fictitious certificates, PIN and codes."""

import base64
import datetime
import hashlib
import json
import logging
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa, utils
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID

from jurisync.core import a3, credentials, mtls, remoteid
from jurisync.core.errors import InputError, NotConfigured, NotEnabled, NotSupported, PortalUnavailable

PIN = "246810"  # fictitious
CODE = "135790"  # fictitious
TENANT = "escritorio-teste"


def _cert(name, issuer=None, ca=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_name, signing_key = (issuer[0].subject, issuer[1]) if issuer else (subject, key)
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .sign(signing_key, hashes.SHA256())
    )
    return cert, key


@pytest.fixture(scope="module")
def pki():
    authority = _cert("AC Ficticia", ca=True)
    holder = _cert("FULANA DE TAL FICTICIA", issuer=authority)
    other = _cert("BELTRANO FICTICIO", issuer=authority)
    return {"authority": authority, "holder": holder, "other": other}


def b64(cert):
    return base64.b64encode(cert.public_bytes(Encoding.DER)).decode("ascii")


def serial(cert):
    return format(cert.serial_number, "X").rjust(32, "0")


class FakeRemoteID:
    """``remoteid servir`` as observed on 0.5.3: ``{"op", "id"}`` requests, ``{"id", "ok"|"erro"|"pedir"}`` answers;
    a signature without a session asks for the factors on its id, answered with ``{"id", "fatores"}`` or
    ``{"id", "cancelar": true}``."""

    def __init__(self, pki, *, session=False, outcome="ok", unread_forms=0, asked=None, key=None):
        self.pki = pki
        self.until = time.time() + 900 if session else 0
        self.outcome, self.unread_forms = outcome, unread_forms
        self.asked = asked or {"pedir_pin": False, "pedir_senha": True, "recusa": None, "senha_guardada": False}
        self.key = key or pki["holder"][1]
        self.sent, self.answers, self.pending = [], [], None
        self.opened = self.closed = 0

    # Channel
    def send(self, message):
        self.sent.append(json.loads(json.dumps(message)))
        self.answers.append(self._answer(message))

    def receive(self):
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def close(self):
        self.closed += 1

    # The fake server
    def state(self):
        holder, authority = self.pki["holder"][0], self.pki["authority"][0]
        session = {"aberta": True, "ate": int(self.until)} if self.until > time.time() else {"aberta": False}
        return {
            "preparado": True,
            "certificados": [
                {
                    "ativo": True,
                    "certificado": b64(holder),
                    "cadeia": [authority.subject.rfc4514_string()],  # names only, as estado gives them
                    "serie": serial(holder),
                    "sessao": session,
                    "titular": "FULANA DE TAL FICTICIA",
                },
                {
                    "ativo": False,
                    "certificado": b64(self.pki["other"][0]),
                    "cadeia": [],
                    "serie": serial(self.pki["other"][0]),
                    "sessao": session,
                },
            ],
        }

    def _sign(self, block):
        """What Certisign's API does with the block RemoteID sends (``algorithm`` empty): PKCS#1 v1.5 padding only."""
        prefix, algorithm = remoteid.digest_info_algorithm(block)
        signature = self.key.sign(block[len(prefix) :], padding.PKCS1v15(), utils.Prehashed(algorithm))
        return base64.b64encode(signature).decode()

    def _answer(self, message):
        ident = message.get("id")
        if "fatores" in message:
            if self.unread_forms:
                self.unread_forms -= 1
                return {"id": ident, "erro": {"tipo": "pedido_invalido", "mensagem": "esperava fatores ou cancelar"}}
            if self.outcome == "timeout":
                return PortalUnavailable("RemoteID-linux did not answer within 60 s")
            if self.outcome == "refused":
                return {"id": ident, "pedir": {**self.asked, "recusa": "pin ou e-token incorreto"}}
            if self.outcome == "blocked":
                return {"id": ident, "erro": {"tipo": "pin_bloqueado", "mensagem": "PIN bloqueado"}}
            self.until = time.time() + 900
            self.pending, digest = None, self.pending
            return {"id": ident, "ok": {"assinatura": self._sign(digest)}}
        if message.get("cancelar"):
            self.pending = None
            return {"id": ident, "erro": {"tipo": "cancelado", "mensagem": "Cancelado"}}
        if self.pending is not None:
            return {
                "id": ident,
                "erro": {"tipo": "ocupado", "mensagem": "uma assinatura espera os fatores neste canal"},
            }
        op = message.get("op")
        if op == "estado":
            return {"id": ident, "ok": self.state()}
        if op == "assinar":
            if "digest_info" in message:
                digest = base64.b64decode(message["digest_info"])
            else:
                digest = remoteid.SHA256_DIGEST_INFO + bytes.fromhex(message["hash"])
            if self.until > time.time():
                return {"id": ident, "ok": {"assinatura": self._sign(digest)}}
            self.pending = digest
            return {"id": ident, "pedir": dict(self.asked, titular="FULANA DE TAL FICTICIA")}
        return {"id": ident, "erro": {"tipo": "pedido_invalido", "mensagem": "operação desconhecida"}}

    def ops(self):
        return [message.get("op") or ("fatores" if "fatores" in message else "cancelar") for message in self.sent]

    def factors(self):
        return [message["fatores"] for message in self.sent if "fatores" in message]


@pytest.fixture
def linux(monkeypatch, tmp_path, pki):
    """A Linux machine with the cloud A3 configured; RemoteID's state (with the DER issuers) and the cache in tmp."""
    monkeypatch.setattr(remoteid.sys, "platform", "linux")
    monkeypatch.setenv("PJE_A3_MODULE", "certisign")
    monkeypatch.setenv("PJE_A3_PIN", PIN)
    monkeypatch.delenv("PJE_A3_CERT", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    state = tmp_path / "state" / "remoteid" / "estado.json"
    state.parent.mkdir(parents=True)
    holder, authority = pki["holder"][0], pki["authority"][0]
    state.write_text(json.dumps({"certificados": [{"base64": b64(holder), "cadeia": [b64(authority)]}]}))

    def use(fake):
        def opened():
            fake.opened += 1
            return fake

        monkeypatch.setattr(remoteid, "open_channel", opened)
        return fake

    return use


def hosted(values):
    return credentials.scope(TENANT, {"PJE_A3_MODULE": "certisign", "PJE_A3_PIN": PIN, **values})


def test_only_certisign_on_linux_and_hosted_only_with_the_profiles_opt_in(linux, monkeypatch, pki):
    assert remoteid.enabled()
    assert a3.available()
    with hosted({}):
        assert not remoteid.enabled()
        assert not a3.available()
        with pytest.raises(NotEnabled):
            a3.require_local()
    with hosted({remoteid.HOSTED_SWITCH: "remoteid"}):
        assert remoteid.enabled()
        assert a3.available()
        a3.require_local()
    monkeypatch.setenv("PJE_A3_MODULE", r"C:\x\aetpkss1.dll")
    assert not remoteid.enabled()
    monkeypatch.setenv("PJE_A3_MODULE", "certisign")
    monkeypatch.setattr(remoteid.sys, "platform", "win32")
    assert not remoteid.enabled()  # Windows: desktopID's PKCS#11 module, as before


def test_the_code_opens_one_session_with_the_pin_where_remoteid_asks_the_password(linux, pki, caplog):
    fake = linux(FakeRemoteID(pki))
    caplog.set_level(logging.DEBUG)
    result = remoteid.authorize(f" {CODE} ")
    assert result["success"] and result["session"] == "open" and result["codeUsed"] is True
    assert datetime.datetime.fromisoformat(result["until"]).utcoffset() == datetime.timedelta(hours=-3)
    assert fake.ops() == ["estado", "assinar", "fatores", "estado"]
    assert fake.factors() == [{"senha": PIN, "otp": CODE}]  # no local PIN
    signing = fake.sent[1]
    assert signing["hash"] == hashlib.sha256(remoteid.AUTHORISATION_TEXT).hexdigest()
    assert signing["certificado"] == serial(pki["holder"][0])
    assert fake.closed == 1
    assert PIN not in caplog.text and CODE not in caplog.text
    assert not remoteid.refused_before()


def test_an_open_session_is_kept_and_the_code_not_used(linux, pki):
    fake = linux(FakeRemoteID(pki, session=True))
    assert remoteid.authorize(CODE)["codeUsed"] is False
    assert fake.ops() == ["estado"]


@pytest.mark.parametrize("outcome", ["refused", "blocked", "timeout"])
def test_a_refusal_is_never_retried_and_blocks_until_support_releases_it(linux, pki, outcome):
    fake = linux(FakeRemoteID(pki, outcome=outcome))
    with pytest.raises(remoteid.Refused) as refused:
        remoteid.authorize(CODE)
    assert refused.value.code == "a3_refused"
    assert len(fake.factors()) == 1
    if outcome == "refused":
        # RemoteID asks again after Certisign's refusal: cancelled, never answered.
        assert fake.sent[-1] == {"id": fake.sent[1]["id"], "cancelar": True}
    assert remoteid.refused_before()

    again = linux(FakeRemoteID(pki))
    with pytest.raises(remoteid.Refused):
        remoteid.authorize("975310")
    assert again.sent == []  # nothing asked of RemoteID, no PIN sent
    with pytest.raises(remoteid.Refused):
        with a3.held_token():
            pass

    assert remoteid.release("")
    assert remoteid.authorize("975310")["codeUsed"] is True
    assert again.factors() == [{"senha": PIN, "otp": "975310"}]


def test_factors_unread_by_remoteid_try_the_next_form_and_nothing_else(linux, pki):
    fake = linux(FakeRemoteID(pki, unread_forms=1))
    assert remoteid.authorize(CODE)["codeUsed"]
    assert fake.factors() == [{"senha": PIN, "otp": CODE}, {"senha": PIN, "pin": None, "otp": CODE}]
    assert not remoteid.refused_before()

    fake = linux(FakeRemoteID(pki, unread_forms=len(remoteid.FACTOR_FORMS)))
    fake.until = 0
    with pytest.raises(RuntimeError, match="nothing was sent"):
        remoteid.authorize(CODE)
    assert not remoteid.refused_before()


@pytest.mark.parametrize(
    "asked",
    [
        {"pedir_pin": False, "pedir_senha": False, "recusa": None, "senha_guardada": True},  # would send a stored one
        {"pedir_pin": True, "pedir_senha": True, "recusa": None, "senha_guardada": False},  # a local PIN
        {"pedir_pin": False, "pedir_senha": True, "recusa": "pin ou e-token incorreto", "senha_guardada": False},
    ],
)
def test_other_requests_for_factors_are_cancelled_without_sending_anything(linux, pki, asked):
    fake = linux(FakeRemoteID(pki, asked=asked))
    with pytest.raises(RuntimeError, match="nothing was sent"):
        remoteid.authorize(CODE)
    assert fake.factors() == []
    assert fake.sent[-1].get("cancelar") is True
    assert not remoteid.refused_before()


@pytest.mark.parametrize("code", ["12345", "1234567", "12a456", ""])
def test_a_code_that_is_not_six_digits_opens_nothing(linux, pki, code):
    fake = linux(FakeRemoteID(pki))
    with pytest.raises(InputError):
        remoteid.authorize(code)
    assert fake.opened == 0


def test_hosted_the_office_names_its_certificate(linux, pki):
    fake = linux(FakeRemoteID(pki))
    with hosted({remoteid.HOSTED_SWITCH: "remoteid"}):
        with pytest.raises(NotConfigured, match="PJE_A3_CERT"):
            remoteid.authorize(CODE)
    with hosted({remoteid.HOSTED_SWITCH: "remoteid", "PJE_A3_CERT": "0123456789abcdef"}):
        with pytest.raises(NotConfigured, match="not in the RemoteID account"):
            remoteid.authorize(CODE)
    assert fake.factors() == []
    other = serial(pki["other"][0])
    with hosted({remoteid.HOSTED_SWITCH: "remoteid", "PJE_A3_CERT": other.lower().lstrip("0")}):
        fake.key = pki["other"][1]
        assert remoteid.authorize(CODE)["codeUsed"]
        assert [message["certificado"] for message in fake.sent if message.get("op") == "assinar"] == [other]
        assert remoteid.refusal_path().name == f"{TENANT}.recusa"
    with pytest.raises(NotEnabled):
        with hosted({}):
            remoteid.authorize(CODE)


def test_without_a_pin_nothing_is_asked(linux, pki, monkeypatch):
    monkeypatch.delenv("PJE_A3_PIN")
    fake = linux(FakeRemoteID(pki))
    with pytest.raises(NotConfigured, match="PJE_A3_PIN"):
        remoteid.authorize(CODE)
    assert fake.ops() == ["estado"]


def test_a_login_without_a_session_asks_for_the_code_before_signing(linux, pki):
    fake = linux(FakeRemoteID(pki))
    with pytest.raises(remoteid.CodeRequired) as required:
        a3.require_ready()
    assert required.value.code == "a3_code_required" and required.value.retryable
    assert "eproc_verify_a3_code" in required.value.next_step
    with pytest.raises(remoteid.CodeRequired):
        with a3.held_token():
            raise AssertionError("never reached")
    assert "assinar" not in fake.ops()


def test_with_a_session_the_login_signs_sha256_checked_against_the_certificate(linux, pki):
    fake = linux(FakeRemoteID(pki, session=True))
    a3.require_ready()
    digest = hashlib.sha256(b"handshake ficticio").digest()
    with a3.held_token() as token:
        assert token.chain == [pki["holder"][0], pki["authority"][0]]  # issuers from RemoteID's state
        assert token.digest_algorithms == ("sha256",)
        signature = token.sign_digest_info(remoteid.SHA256_DIGEST_INFO + digest)
        pki["holder"][0].public_key().verify(signature, digest, padding.PKCS1v15(), utils.Prehashed(hashes.SHA256()))
        assert mtls.tls_settings(token.digest_algorithms).rsaSigHashes == ["sha256"]
        before = len(fake.sent)
        with pytest.raises(NotSupported, match="DigestInfo"):
            token.sign_digest_info(remoteid.SHA256_DIGEST_INFO + digest[:20])  # a truncated block
        with pytest.raises(NotSupported):
            token.sign_digest_info(digest)  # a bare digest, no DigestInfo
        assert len(fake.sent) == before  # nothing asked of RemoteID
    assert fake.closed == 2  # require_ready, then the held block


def test_the_pje_sso_challenge_is_signed_md5withrsa_as_pjeoffice_does(linux, pki):
    """The SSO's challenge goes to RemoteID as a DigestInfo(MD5) in the ``cru`` format; the signature is the one
    PJeOffice sends (MD5withRSA over the UTF-8 challenge), checked against the certificate."""
    fake = linux(FakeRemoteID(pki, session=True))
    with a3.held_token() as token:
        signature = token.sign("desafio ficticio do SSO")
    pki["holder"][0].public_key().verify(signature, b"desafio ficticio do SSO", padding.PKCS1v15(), hashes.MD5())
    signing = [message for message in fake.sent if message.get("op") == "assinar"]
    assert len(signing) == 1 and signing[0]["formato"] == "cru" and "hash" not in signing[0]
    assert base64.b64decode(signing[0]["digest_info"]).startswith(remoteid.MD5_DIGEST_INFO)


@pytest.mark.parametrize("algorithm", [hashes.SHA1(), hashes.SHA384(), hashes.SHA512()])
def test_the_other_digest_infos_are_signed_and_checked(linux, pki, algorithm):
    linux(FakeRemoteID(pki, session=True))
    digest = hashlib.new(algorithm.name, b"ficticio").digest()
    prefix = next(prefix for prefix, known in remoteid.DIGEST_INFOS.items() if known.name == algorithm.name)
    with a3.held_token() as token:
        signature = token.sign_digest_info(prefix + digest)
    pki["holder"][0].public_key().verify(signature, digest, padding.PKCS1v15(), utils.Prehashed(algorithm))


def test_a_signature_by_another_key_is_refused(linux, pki):
    linux(FakeRemoteID(pki, session=True, key=pki["other"][1]))
    with a3.held_token() as token:
        with pytest.raises(RuntimeError, match="not the chosen certificate"):
            token.sign_digest_info(remoteid.SHA256_DIGEST_INFO + hashlib.sha256(b"x").digest())


def test_a_session_that_ended_mid_login_asks_for_the_code_and_cancels(linux, pki):
    fake = linux(FakeRemoteID(pki, session=True))
    with a3.held_token() as token:
        fake.until = 0
        with pytest.raises(remoteid.CodeRequired):
            token.sign_digest_info(remoteid.SHA256_DIGEST_INFO + hashlib.sha256(b"x").digest())
    assert fake.factors() == []
    assert fake.sent[-1].get("cancelar") is True


def test_the_remoteid_child_reaches_no_keyring_and_no_window(monkeypatch):
    captured = {}

    class Popen:
        def __init__(self, argv, **options):
            captured.update(argv=argv, env=options["env"])
            self.stdout = iter(())
            self.stdin = None

    monkeypatch.setattr(remoteid.subprocess, "Popen", Popen)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("REMOTEID_DIALOGO", "zenity")
    remoteid.Process("/opt/remoteid/bin/remoteid")
    assert captured["argv"] == ["/opt/remoteid/bin/remoteid", "servir"]
    assert captured["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/nonexistent"
    assert "DISPLAY" not in captured["env"] and "REMOTEID_DIALOGO" not in captured["env"]
    assert PIN not in json.dumps(captured)
