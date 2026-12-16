"""Offline checks that the logins added after the first rollout (JPe by A1, A3, tjnet) are served right per office."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

from jurisync.connectors.eproc import server as eproc_server
from jurisync.connectors.jpe import server as jpe_server
from jurisync.connectors.pje import server as pje_server
from jurisync.connectors.tjnet import client as tjnet
from jurisync.core import a3, credentials, errors
from jurisync.hosted import access, cli, provision
from jurisync.hosted.app import offered_portals
from jurisync.hosted.vault import generate_key
from tests.portability import assert_mode

from .test_hosted import make_p12_bytes

JPE = "tjmg-jpe-2g"
A1 = ({"PJE_A1_PIN": "pin-ficticio"}, {"PJE_A1_P12": b"a1-ficticio"})


class OfficeFolders(unittest.TestCase):
    """A customers folder of its own; ``office`` writes one profile there and returns the office's store row."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        environment = mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def office(self, name, profile):
        (self.root / name).mkdir()
        (self.root / name / "portals.toml").write_text(profile, encoding="utf-8")
        return {"id": name, "customer": name}

    def offered(self, connector, office, values=None, files=None):
        with access.tenant_scope(office, values or {}, files or {}):
            return offered_portals(connector)


class JpeCertificateTest(OfficeFolders):
    BY_A1 = f'[{JPE}]\nmethod = "certificate_challenge"\nsecrets = ["PJE_A1_P12", "PJE_A1_PIN"]\n'
    BY_PASSWORD = f'[{JPE}]\nmethod = "password_totp"\nsecrets = []\n'

    def test_a_declared_portal_is_offered_with_or_without_its_login(self):
        # The office's list wins: a portal it declares is offered while its login is incomplete, and the call answers
        # what is missing, never "not configured".
        office = self.office("alfa", self.BY_A1)
        for values, files in (A1, ({}, {}), (A1[0], {})):
            self.assertEqual(self.offered("jpe", office, values, files), (JPE,))
        with access.tenant_scope(office, {}, {}):
            self.assertEqual(jpe_server.configured_portals(), ())  # ready: still the login alone
        self.assertEqual(self.offered("jpe", self.office("vazio", '[trf1-1g]\nmethod = "password_totp"\n')), ())

    def test_the_route_switch_decides_which_login_is_ready(self):
        def ready(values, files=None):
            with access.tenant_scope(office, values, files or {}):
                return jpe_server.configured_portals()

        office = self.office("beta", self.BY_PASSWORD)
        switch = {"TJMG_JPE_2G_AUTH": "certificado"}
        self.assertEqual(ready({**A1[0], **switch}, A1[1]), (JPE,))
        self.assertEqual(ready(switch), ())
        own = {"TJMG_JPE_2G_LOGIN": "login-ficticio", "TJMG_JPE_2G_LOGIN_PASSWORD": "senha-ficticia"}
        self.assertEqual(ready(own), (JPE,))
        pdpj = {"TJMG_JPE_2G_USERNAME": "12345678909", "TJMG_JPE_2G_PASSWORD": "senha-ficticia"}
        self.assertEqual(ready(pdpj), ())
        self.assertEqual(ready({**pdpj, "TJMG_JPE_2G_2FA_DATA": "JBSWY3DPEHPK3PXP"}), (JPE,))
        # A configuration the login refuses before sending anything is not ready, never an error of the listing.
        self.assertEqual(ready({**pdpj, "TJMG_JPE_2G_USERNAME": "login-ficticio"}), ())
        self.assertEqual(ready({**A1[0], "TJMG_JPE_2G_AUTH": "token"}, A1[1]), ())
        # Offered either way: the office declares it.
        self.assertEqual(self.offered("jpe", office, switch), (JPE,))

    def test_the_route_switch_reaches_the_vault_and_the_a3_switch_does_not(self):
        local = {"TJMG_JPE_2G_AUTH": "certificado", "TJPE_1G_AUTH": "A3", "PJE_AUTH": "a3", "EPROC_AUTH": " a3 "}
        self.assertEqual(cli.normalize(local, {}, set())[0], {"TJMG_JPE_2G_AUTH": "certificado"})
        self.office("gama", self.BY_PASSWORD + '\n[env]\nsecrets = ["PJE_A1_P12", "PJE_A1_PIN"]\n')
        (self.root / "gama" / "a1.pfx").write_bytes(A1[1]["PJE_A1_P12"])
        env = {**local, **A1[0], "PJE_A1_P12": "a1.pfx"}
        plan = provision.plan_office("gama", env)
        values, files = provision.vault_content(plan, env)
        self.assertEqual(plan.portals, [JPE])
        self.assertEqual(values, {"TJMG_JPE_2G_AUTH": "certificado", **A1[0]})
        self.assertEqual(files, A1[1])
        self.assertEqual(self.offered("jpe", {"id": "gama", "customer": "gama"}, values, files), (JPE,))


class DeclaredWithoutLoginTest(OfficeFolders):
    """A portal on the office's list with its login incomplete: listed, and its call names what is missing."""

    PROFILE = (
        '[tjpa-1g]\nmethod = "password_totp"\nsecrets = ["TJPA_1G_USERNAME", "TJPA_1G_PASSWORD", "TJPA_1G_2FA_DATA"]\n'
    )

    def test_the_call_answers_login_missing_and_sends_nothing(self):
        from curl_cffi import requests

        from jurisync.connectors.pje import process as pje

        office = self.office("para", self.PROFILE)
        self.assertEqual(self.offered("pje", office, {"TJPA_1G_USERNAME": "12345678909"}), ("tjpa-1g",))
        with (
            mock.patch.object(requests.Session, "request") as sent,
            access.tenant_scope(office, {"TJPA_1G_USERNAME": "12345678909"}, {}),
            self.assertRaises(Exception) as raised,
        ):
            pje.authenticate("tjpa-1g")
        problem = errors.describe(raised.exception)
        self.assertEqual(problem.code, "login_missing")
        self.assertNotIn("not configured", str(raised.exception).lower())
        sent.assert_not_called()


class A3StaysLocalTest(OfficeFolders):
    """An office with password portals and A3 portals: the server serves the first and never tries the second."""

    MIXED = "".join(
        f'[{key}]\nmethod = "{method}"\nsecrets = []\n\n'
        for key, method in (("trf1-1g", "a3_totp"), ("trf1-2g", "password_totp"), ("trf4-1g-sc", "a3_totp"))
    )
    VALUES = {
        **{f"TRF1_{grade}_{name}": "ficticio" for grade in ("1G", "2G") for name in ("USERNAME", "PASSWORD")},
        "TRF1_1G_2FA_DATA": "JBSWY3DPEHPK3PXP",
        "TRF1_2G_2FA_DATA": "JBSWY3DPEHPK3PXP",
        "TRF4_1G_SC_2FA_DATA": "JBSWY3DPEHPK3PXP",
    }
    # What a server with a token of its own would have: an office's call must never reach it.
    SERVER = {"PJE_A3_MODULE": "modulo-do-servidor", "PJE_A3_PIN": "pin-do-servidor"}

    def test_an_a3_portal_is_listed_to_an_office_and_its_login_refused(self):
        # Declared, so listed: the call answers why the server does not log in there (the next test).
        office = self.office("misto", self.MIXED)
        self.assertEqual(self.offered("pje", office), ("trf1-1g", "trf1-2g"))
        self.assertEqual(self.offered("eproc", office), ("trf4-1g-sc",))
        with access.tenant_scope(office, self.VALUES, {}):
            self.assertEqual(pje_server.configured_portals(), ("trf1-2g",))
            self.assertEqual(eproc_server.configured_portals(), ())
        # The same profile on the office's own computer keeps its A3 portals.
        with mock.patch.dict(os.environ, {**self.VALUES, "JURISYNC_CUSTOMER": "misto"}):
            self.assertEqual(offered_portals("pje"), ("trf1-1g", "trf1-2g"))
            self.assertEqual(offered_portals("eproc"), ("trf4-1g-sc",))

    def test_an_a3_login_is_refused_inside_an_office_before_anything_is_sent(self):
        from jurisync.connectors.eproc import client as eproc
        from jurisync.connectors.eproc import http_login
        from jurisync.connectors.pje import process as pje
        from jurisync.connectors.pje.auth import certificate

        office = self.office("misto", self.MIXED)
        with (
            mock.patch.dict(os.environ, self.SERVER),
            mock.patch.object(a3, "A3Signer") as signer,
            mock.patch.object(certificate, "_login") as pje_login,
            mock.patch.object(http_login, "login") as eproc_login,
            access.tenant_scope(office, self.VALUES, {}),
        ):
            for login in (lambda: pje.authenticate("trf1-1g"), lambda: eproc.authenticate("trf4-1g-sc")):
                with self.assertRaises(errors.NotEnabled) as raised:
                    login()
                problem = errors.describe(raised.exception)
                self.assertEqual((problem.code, problem.actor, problem.retryable), ("not_enabled", "operator", False))
            with self.assertRaises(errors.NotEnabled), a3.held_token():
                self.fail("the server's token was opened for an office")
        for sent in (signer, pje_login, eproc_login):
            sent.assert_not_called()

    def test_a_signer_handed_in_is_refused_too_and_a_local_install_is_not(self):
        with credentials.scope("misto"), self.assertRaises(errors.NotEnabled), a3.held_token("signer"):
            self.fail("a signer handed in was used for an office")
        with a3.held_token("signer") as token:
            self.assertEqual(token, "signer")
        a3.require_local()


class TjnetProvisionTest(OfficeFolders):
    TJNET = "tjse-portaladv"
    PROFILE = (
        '[tjse-portaladv]\nmethod = "password_email"\n'
        'secrets = ["TJSE_PORTALADV_USERNAME", "TJSE_PORTALADV_PASSWORD"]\n\n'
        '[trf1-1g]\nmethod = "password_totp"\nsecrets = ["TRF1_1G_USERNAME", "TRF1_1G_PASSWORD", "TRF1_1G_2FA_DATA"]\n'
    )
    ENV = {
        "TJSE_PORTALADV_USERNAME": "123.456.789-09",
        "TJSE_PORTALADV_PASSWORD": "senha-ficticia",
        "TRF1_1G_USERNAME": "12345678909",
        "TRF1_1G_PASSWORD": "senha-ficticia",
        "TRF1_1G_2FA_DATA": "JBSWY3DPEHPK3PXP",
    }

    def test_a_login_that_mails_a_code_is_served_but_left_out_of_the_unattended_checks(self):
        self.office("sergipe", self.PROFILE)
        plan = provision.plan_office("sergipe", self.ENV)
        self.assertEqual(plan.portals, [self.TJNET, "trf1-1g"])
        self.assertEqual(plan.connectors, ["pje", "tjnet", "djen"])
        self.assertEqual(plan.checks, ["trf1-1g"])  # what deploy/check-office.sh logs in to, stopping at a failure
        self.assertEqual(plan.notes, [f"{self.TJNET}: {provision.CODE_BY_EMAIL}"])
        self.assertEqual(provision.vault_content(plan, self.ENV), (self.ENV, {}))
        # Without its password the portal stays listed like any other, with no check and the missing names.
        missing = provision.plan_office("sergipe", {"TJSE_PORTALADV_USERNAME": "123.456.789-09"})
        self.assertEqual((missing.portals, missing.checks, missing.skipped), ([self.TJNET, "trf1-1g"], [], {}))
        self.assertIn("TJSE_PORTALADV_PASSWORD", missing.notes[0])
        self.assertEqual(missing.connectors, ["pje", "tjnet", "djen"])


TJNET_PAGES = Path(__file__).parents[1] / "connectors" / "tjnet" / "fixtures"


class FakeCookies:
    """The cookie jar of one HTTP session, with the two members the connector uses (``jar`` and ``set``)."""

    def __init__(self):
        self.jar = []

    def set(self, name, value, domain="", path="/", secure=False):
        kept = [item for item in self.jar if item.name != name]
        self.jar = [*kept, SimpleNamespace(name=name, value=value, domain=domain, path=path, secure=secure)]

    def get(self, name):
        return next((item.value for item in self.jar if item.name == name), None)


class FakeTjse:
    """One HTTP session against an offline TJSE: the login page gives it a session cookie, the login always mails a
    code, ``CODE`` is the one accepted, and the panel opens only for a cookie in ``live`` (shared by the sessions of
    one test, as the portal's own memory)."""

    CODE = "4321"

    def __init__(self, live=None, panel=200):
        self.requests, self.closed, self.cookies = [], False, FakeCookies()
        self.live = set() if live is None else live
        self.panel = panel

    def request(self, method, url, data=None, **_):
        path = urlsplit(url).path
        self.requests.append((method, path, data))
        if (method, path) == ("GET", tjnet.ENTRY):
            self.cookies.set("JSESSIONID", f"sessao-ficticia-{id(self)}", domain="www.tjse.jus.br", secure=True)
            return self.answer(text=(TJNET_PAGES / "synthetic_login.html").read_text(encoding="utf-8"))
        if (method, path) == ("POST", tjnet.LOGIN):
            return self.answer(text=json.dumps({"params2FA": "[advogada@exemplo.test],[79900000000]"}))
        if (method, path) == ("POST", tjnet.GENERATE):
            return self.answer(text=json.dumps({"tokenIdentificacaoEmail": "tok-exemplo"}))
        if (method, path) == ("POST", tjnet.VALIDATE):
            if json.loads(data)["tokenValidacao"] != self.CODE:
                return self.answer(status=401)
            self.live.add(self.cookies.get("JSESSIONID"))
            return self.answer()
        if (method, path) == ("GET", tjnet.HOME):
            if self.panel != 200:
                return self.answer(status=self.panel)
            if self.cookies.get("JSESSIONID") not in self.live:
                return self.answer(status=302, headers={"location": tjnet.ENTRY})
            return self.answer(text=(TJNET_PAGES / "synthetic_painel.html").read_text(encoding="utf-8"))
        if (method, path) == ("GET", tjnet.SEARCH_FORM):
            if self.panel != 200:
                return self.answer(status=self.panel)
            if self.cookies.get("JSESSIONID") not in self.live:
                return self.answer(status=302, headers={"location": "/tjnet/sessaoExpirou.wsp"})
            return self.answer(text="<form></form>")
        raise AssertionError(f"unexpected request {method} {path}")

    @staticmethod
    def answer(status=200, text="", headers=None):
        return SimpleNamespace(status_code=status, text=text, content=text.encode("utf-8"), headers=headers or {})

    def posts(self, path=None):
        return [item for item in self.requests if item[0] == "POST" and path in (None, item[1])]

    def close(self):
        self.closed = True


class TjnetCase(unittest.TestCase):
    """One office with a tjnet login in its vault, and the operator's ``portal check`` against an offline TJSE."""

    TJNET = "tjse-portaladv"
    VALUES = {"TJSE_PORTALADV_USERNAME": "123.456.789-09", "TJSE_PORTALADV_PASSWORD": "senha-ficticia"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        environment = mock.patch.dict(
            os.environ,
            {
                "JURISYNC_HOSTED_DIR": str(self.root / "hosted"),
                "JURISYNC_VAULT_KEY": generate_key(),
                "TJNET_SESSION_DIR": str(self.root / "sessions"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        tjnet._pending.clear()
        self.addCleanup(tjnet._pending.clear)
        self.addCleanup(self.forget)  # the cool-down a refused code leaves in the connector's pool
        self.said, self.asked = [], []
        cli.main(["tenant", "add", "office-a", "--name", "A"], say=self.said.append)
        cli.open_vault().put("office-a", self.VALUES, {})

    def forget(self):
        from jurisync.connectors.tjnet import server

        with credentials.scope("office-a"):
            server.sessions.forget(self.TJNET)

    def portal(self, http):
        """The connector's login against ``http`` instead of the TJSE, with the CAPTCHA already read."""
        login = tjnet.login

        def offline(key=tjnet.PORTAL, **options):
            return login(key, **{**options, "http_factory": lambda: http, "solve": lambda *_: "123456"})

        return mock.patch.object(tjnet, "login", offline)

    def check(self, answer=None):
        def ask(prompt):
            self.asked.append(prompt)
            return answer

        self.said.clear()
        cli.main(
            ["portal", "check", "office-a", self.TJNET], say=self.said.append, ask=ask if answer is not None else None
        )


class TjnetCheckTest(TjnetCase):
    """``portal check`` of a login that mails a code: the operator types the code the lawyer reads out."""

    def test_the_code_typed_at_the_terminal_finishes_the_same_login(self):
        http = FakeTjse()
        with self.portal(http):
            self.check(f" {FakeTjse.CODE} ")
        self.assertEqual(self.said[-1], f"{self.TJNET}: login OK")
        (prompt,) = self.asked
        self.assertIn("a***@exemplo.test", prompt)
        self.assertNotIn("advogada@", prompt)
        self.assertEqual(len(http.posts(tjnet.LOGIN)), 1)  # the password went once
        self.assertEqual(json.loads(http.posts(tjnet.VALIDATE)[0][2])["tokenValidacao"], FakeTjse.CODE)
        self.assertTrue(http.closed)
        cli.main(["history", "office-a"], say=self.said.append)
        cli.main(["portal", "list", "office-a"], say=self.said.append)
        told = " ".join(self.said)
        self.assertIn("teste de login OK", told)
        for secret in (FakeTjse.CODE, "senha-ficticia", "tok-exemplo"):
            self.assertNotIn(secret, told)

    def test_without_a_terminal_or_a_code_the_check_fails_as_code_required(self):
        for answer in (None, ""):
            http = FakeTjse()
            with self.portal(http), self.assertRaises(SystemExit):
                self.check(answer)
            self.assertIn("[code_required]", self.said[-1])
            self.assertEqual((len(http.posts(tjnet.LOGIN)), http.posts(tjnet.VALIDATE)), (1, []))
            tjnet._pending.clear()

    def test_a_wrong_code_is_a_refusal_and_is_not_asked_again(self):
        http = FakeTjse()
        with self.portal(http), self.assertRaises(SystemExit):
            self.check("0000")
        self.assertIn("[otp_refused]", self.said[-1])
        self.assertEqual((len(self.asked), len(http.posts(tjnet.LOGIN)), http.closed), (1, 1, True))


class TjnetSavedSessionTest(TjnetCase):
    """The panel session is kept on disk per office, so a restart of the server asks nobody for a new code."""

    OFFICE = {"id": "office-a", "customer": ""}

    def setUp(self):
        super().setUp()
        self.live = set()
        with self.portal(FakeTjse(self.live)):
            self.check(FakeTjse.CODE)  # the operator's check, with the lawyer reading the code out
        (self.kept,) = (self.root / "sessions").rglob("*.json")

    def open(self, http, office=None):
        """What the server's pool does for a call of the office in a process that holds no session yet."""
        with self.portal(http), access.tenant_scope(office or self.OFFICE, self.VALUES, {}):
            return tjnet.open_session(self.TJNET, http_factory=lambda: http)

    def test_the_file_is_private_per_office_and_carries_only_the_cookies(self):
        self.assertEqual(self.kept.parent, self.root / "sessions" / "tenants" / "office-a")
        assert_mode(self, self.kept, 0o600)
        assert_mode(self, self.kept.parent, 0o700)
        text = self.kept.read_text(encoding="utf-8")
        self.assertEqual(set(json.loads(text)), {"portal", "cookies"})
        for secret in ("senha-ficticia", "12345678909", "123.456.789-09", FakeTjse.CODE, "tok-exemplo"):
            self.assertNotIn(secret, str(self.kept) + text)

    def test_after_a_restart_the_kept_session_opens_the_panel_with_no_login(self):
        from jurisync.connectors.tjnet import server
        from jurisync.core.session_pool import SessionPool

        http = FakeTjse(self.live)
        pool = SessionPool(login=lambda key: self.open(http), refresh=tjnet.refresh, close=lambda item: item.close())
        with mock.patch.object(server, "sessions", pool), access.tenant_scope(self.OFFICE, self.VALUES, {}):
            html = server.call(lambda session: session.home.html)
        self.assertIn("Meus Processos", html)
        self.assertEqual(
            http.requests, [("GET", tjnet.HOME, None), ("GET", tjnet.SEARCH_FORM, None)]
        )  # no password, no CAPTCHA, no code
        self.assertTrue(self.kept.exists())

    def test_another_office_never_opens_it(self):
        http = FakeTjse(self.live)
        with self.assertRaises(tjnet.CodeRequired):
            self.open(http, {"id": "office-b", "customer": ""})
        self.assertEqual(len(http.posts(tjnet.LOGIN)), 1)
        self.assertNotIn(("GET", tjnet.HOME, None), http.requests)

    def test_a_session_the_portal_dropped_is_forgotten_and_one_login_follows(self):
        self.live.clear()
        http = FakeTjse(self.live)
        with self.assertRaises(tjnet.CodeRequired):
            self.open(http)
        self.assertFalse(self.kept.exists())
        self.assertEqual(len(http.posts(tjnet.LOGIN)), 1)

    def test_a_portal_that_is_down_keeps_the_file_and_sends_no_password(self):
        http = FakeTjse(self.live, panel=503)
        with self.assertRaises(tjnet.TjnetError):
            self.open(http)
        self.assertTrue(self.kept.exists())
        self.assertEqual((http.posts(), http.closed), ([], True))

    def test_a_file_that_cannot_be_read_is_dropped(self):
        self.kept.write_text("{", encoding="utf-8")
        http = FakeTjse(self.live)
        with self.assertRaises(tjnet.CodeRequired):
            self.open(http)
        self.assertFalse(self.kept.exists())

    def test_a_new_check_and_a_removed_access_drop_it(self):
        with self.portal(FakeTjse(self.live)), self.assertRaises(SystemExit):
            self.check("")  # proving the access again starts from a fresh login; this one got no code
        self.assertFalse(self.kept.exists())
        tjnet._pending.clear()
        with self.portal(FakeTjse(self.live)):
            self.check(FakeTjse.CODE)
        self.assertTrue(self.kept.exists())
        cli.main(["portal", "remove", "office-a", self.TJNET], say=self.said.append)
        self.assertFalse(self.kept.exists())

    def kept_for(self, values):
        with access.tenant_scope(self.OFFICE, values, {}):
            return tjnet.session_file(tjnet.config(self.TJNET))

    def test_an_import_that_changes_the_login_drops_the_old_and_the_new_accounts_sessions(self):
        other = {**self.VALUES, "TJSE_PORTALADV_USERNAME": "987.654.321-00"}
        stale = self.kept_for(other)  # a session the other CPF left from an earlier time
        stale.write_text(self.kept.read_text(encoding="utf-8"), encoding="utf-8")
        with cli.open_store() as store:
            office, vault = store.tenant("office-a"), cli.open_vault()
            cli.merge(vault, office, {"DJEN_SEARCHES": "[]"}, {}, self.said.append)  # nothing of tjnet changes
            self.assertTrue(self.kept.exists() and stale.exists())
            cli.merge(vault, office, other, {}, self.said.append)
        self.assertFalse(self.kept.exists() or stale.exists())

    def test_an_import_with_a_new_password_drops_the_session(self):
        with cli.open_store() as store:
            cli.merge(
                cli.open_vault(), store.tenant("office-a"), {"TJSE_PORTALADV_PASSWORD": "outra"}, {}, self.said.append
            )
        self.assertFalse(self.kept.exists())

    def test_provision_apply_drops_the_session_when_the_bundle_changes_the_login(self):
        with cli.open_store() as store:
            vault = cli.open_vault()
            provision.replace_vault(store, vault, "office-a", dict(self.VALUES), {}, [self.TJNET], "", self.said.append)
            self.assertTrue(self.kept.exists())
            provision.replace_vault(store, vault, "office-a", {}, {}, [], "", self.said.append)
        self.assertFalse(self.kept.exists())


class SystemCertificateTest(TjnetCase):
    """An A1 a system has for itself (``<PREFIX>_A1_P12``) is listed and removed like the office's shared one."""

    def test_every_a1_in_the_vault_is_listed_and_removed(self):
        shared, _ = make_p12_bytes("Advogada Compartilhada", "pin-ficticio")
        esaj, _ = make_p12_bytes("Advogada do Esaj", "pin-do-esaj")
        stj, _ = make_p12_bytes("Advogada do STJ", "pin-ficticio")
        closed, _ = make_p12_bytes("Advogada Fechada", "pin-perdido")
        values = {**self.VALUES, "PJE_A1_PIN": "pin-ficticio", "ESAJ_A1_PIN": "pin-do-esaj", "PROJUDI_A1_PIN": "errado"}
        files = {"STJ_A1_P12": stj, "PJE_A1_P12": shared, "ESAJ_A1_P12": esaj, "PROJUDI_A1_P12": closed}
        cli.open_vault().put("office-a", values, files)
        self.said.clear()
        cli.main(["portal", "list", "office-a"], say=self.said.append)
        self.assertEqual(
            [line.split(", válido")[0] for line in self.said[:4]],
            [
                "Certificado A1: Advogada Compartilhada",
                "Certificado A1 (ESAJ_A1_P12): Advogada do Esaj",  # opened with its own PIN
                "Certificado A1 (PROJUDI_A1_P12): não abre com o PIN do cofre",
                "Certificado A1 (STJ_A1_P12): Advogada do STJ",  # no PIN of its own: the shared one
            ],
        )
        cli.main(["certificate", "remove", "office-a"], say=self.said.append)
        self.assertEqual(cli.open_vault().get("office-a"), (self.VALUES, {}))
        self.said.clear()
        cli.main(["portal", "list", "office-a"], say=self.said.append)
        cli.main(["history", "office-a", "--limit", "1"], say=self.said.append)
        self.assertEqual(self.said[0], "Certificado A1: não cadastrado")
        self.assertIn("certificado A1 removido: PJE_A1_P12, ESAJ_A1_P12, PROJUDI_A1_P12, STJ_A1_P12", self.said[-1])
        for secret in ("pin-ficticio", "pin-do-esaj", "pin-perdido"):
            self.assertNotIn(secret, " ".join(self.said))
