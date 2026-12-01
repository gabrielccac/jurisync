import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import pyotp
import pytest
from starlette.testclient import TestClient

from jurisync.hosted import cli
from jurisync.hosted import store as hosted_store
from jurisync.hosted.store import Store, digest, totp_step
from jurisync.hosted.throttle import IP_MAX_FAILURES, WINDOW
from jurisync.hosted.vault import generate_key
from tests.hosted.test_signin_security import BASE, PASSWORD, SignInCase, pkce

USER = "user@office-a.test"
NEW_PASSWORD = "senha-nova-ficticia"


class UserMfaTest(SignInCase):
    def setUp(self):
        super().setUp()
        env = pytest.MonkeyPatch()
        self.addCleanup(env.undo)
        env.setenv("JURISYNC_HOSTED_DIR", str(self.store.path.parent))
        env.setenv("JURISYNC_VAULT_KEY", generate_key())
        self.now = time.time()
        env.setattr(hosted_store, "time", type("Clock", (), {"time": lambda _: self.now})())
        self.client = TestClient(self.app, base_url=BASE)
        self.client_id = self.register(self.client)

    def enroll(self, *, invalid=False):
        messages = []

        def confirm(_):
            (uri,) = [message for message in messages if message.startswith("otpauth://")]
            self.otp = pyotp.TOTP(parse_qs(urlsplit(uri).query)["secret"][0])
            return "errado" if invalid else self.otp.at(self.now)

        cli.main(["user", "mfa-enroll", USER], say=messages.append, ask_secret=confirm)
        self.now += 30
        return messages[-8:]

    def start(self, *, client=None, **options):
        client = client if client is not None else self.client
        request_id, _ = self.authorize(client, self.client_id, pkce()[1])
        return request_id, client.post(
            "/login",
            data={"request": request_id, "email": USER, "password": PASSWORD, **options},
            follow_redirects=False,
        )

    def factor(self, request_id, code, *, client=None, **fields):
        client = client if client is not None else self.client
        return client.post("/login", data={"request": request_id, "mfa_code": code, **fields}, follow_redirects=False)

    def test_admin_and_required_tenant_members_must_enroll(self):
        _, response = self.start()
        assert response.status_code == 302
        assert self.store._read("select 1 from codes")
        cli.main(["user", "role", USER, "admin"], say=lambda _: None)
        assert not self.store._read("select 1 from codes")
        request_id, response = self.start()
        assert response.status_code == 403
        assert self.factor(request_id, "123456").status_code == 403
        cli.main(["user", "role", USER, "member"], say=lambda _: None)
        cli.main(["tenant", "mfa", "office-a", "required"], say=lambda _: None)
        _, response = self.start()
        assert response.status_code == 403
        assert not self.store._read("select 1 from codes")

    def test_enrollment_confirmation_and_factor_are_single_use(self):
        with pytest.raises(SystemExit, match="incorreto"):
            self.enroll(invalid=True)
        assert not self.store._read("select 1 from user_mfa")
        recovery = self.enroll()
        row = self.store._read("select * from user_mfa")[0]
        assert self.otp.secret not in row["secret"]
        assert json.loads(row["recovery"]) == [digest(code) for code in recovery]
        assert self.otp.secret not in repr(self.store.history("office-a"))
        first, response = self.start()
        assert "Verificação em duas etapas" in response.text
        assert not self.store._read("select 1 from codes")
        assert self.client.get(f"/login?request={first}").status_code == 200
        second, _ = self.start()
        assert self.factor(first, self.otp.at(self.now)).status_code == 302
        assert self.factor(second, self.otp.at(self.now)).status_code == 400
        assert self.factor(second, self.otp.at(self.now)).status_code == 429
        assert self.factor(second, recovery[0]).status_code == 302
        assert digest(recovery[0]) not in self.store._read("select recovery from user_mfa")[0]["recovery"]
        third, _ = self.start()
        assert self.factor(third, recovery[0]).status_code == 400

    def test_distributed_mfa_failures_are_audited_without_blocking_the_owner(self):
        self.enroll()
        owner, _ = self.start()
        for address in ("192.0.2.1", "192.0.2.2", "192.0.2.3"):
            attacker = TestClient(self.app, base_url=BASE, client=(address, 40000))
            attack, response = self.start(client=attacker)
            assert response.status_code == 200
            for wait in (2, 4, 8):
                assert self.factor(attack, "bad", client=attacker).status_code == 400
                self.now += wait
            assert self.factor(attack, "bad", client=attacker).status_code == 400

        assert self.factor(owner, self.otp.at(self.now)).status_code == 302
        alerts = [event for event in self.store.history("office-a") if event["action"] == "muitas falhas de MFA"]
        assert len(alerts) == 1
        assert "possível vazamento de senha" in alerts[0]["detail"]
        assert USER not in repr(alerts)

    def test_mfa_limit_invalidates_only_the_exhausted_request(self):
        self.enroll()
        exhausted, _ = self.start()
        owner, _ = self.start()
        for wait in (2, 4, 8, 16):
            assert self.factor(exhausted, "bad").status_code == 400
            self.now += wait
        response = self.factor(exhausted, "bad")
        assert response.status_code == 400
        assert "Volte ao aplicativo e conecte de novo" in response.text
        assert self.store.pending(exhausted) is None
        assert self.factor(exhausted, self.otp.at(self.now)).status_code == 400
        assert self.factor(owner, self.otp.at(self.now)).status_code == 302

    def test_mfa_ip_limit_applies_to_verified_requests_and_expires(self):
        recovery, *_ = self.enroll()
        parked, _ = self.start()
        later, _ = self.start()
        window_ends = self.now + WINDOW
        for _ in range(IP_MAX_FAILURES // 5):
            attack, response = self.start()
            assert response.status_code == 200
            for wait in (2, 4, 8, 16, 0):
                assert self.factor(attack, "bad").status_code == 400
                self.now += wait
        assert self.factor(parked, "bad").status_code == 429
        assert self.factor(parked, recovery).status_code == 302
        assert self.factor(later, "bad").status_code == 429
        # Open another request before the IP window ends so the attempt happens after that window, but before expiry.
        self.now = window_ends - 1
        after, _ = self.start()
        self.now += 1
        assert self.factor(after, self.otp.at(self.now)).status_code == 302

    def test_mfa_backoff_survives_restart_and_password_change_requires_factor(self):
        self.enroll()
        request_id, response = self.start(change="1")
        assert 'name="mfa_code"' in response.text
        fields = {"new_password": NEW_PASSWORD, "confirm": NEW_PASSWORD}
        assert "2 s" in self.factor(request_id, "bad", **fields).text
        assert self.store.authenticate(USER, PASSWORD) == "office-a"
        with Store(self.store.path) as other:
            self.client = TestClient(self.build(other), base_url=BASE, cookies=self.client.cookies)
            assert self.factor(request_id, self.otp.at(self.now), **fields).status_code == 429
            self.now += 2
            assert "4 s" in self.factor(request_id, "bad", **fields).text
            self.now += 4
            assert self.factor(request_id, self.otp.at(self.now), **fields).status_code == 302
        assert self.store.authenticate(USER, NEW_PASSWORD) == "office-a"

    def test_recovery_race_and_reset_revoke_pending_and_codes(self):
        code, *_ = self.enroll()
        first, _ = self.start()
        second, _ = self.start()
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(lambda request: self.factor(request, code).status_code, (first, second)))
        assert sorted(results) == [302, 400]
        assert self.store._read("select 1 from codes")
        self.store.set_user_role(USER, True)
        request_id, _ = self.start()
        cli.main(["user", "mfa-reset", USER], say=lambda _: None)
        assert self.factor(request_id, self.otp.at(self.now)).status_code == 400
        assert not self.store._read("select 1 from user_mfa")
        assert not self.store._read("select 1 from codes")
        assert self.store.history("office-a")[0]["action"] == "MFA redefinido"
        assert self.start()[1].status_code == 403

    def test_password_revocation_wins_against_a_factor_submit(self):
        self.enroll()
        request_id, _ = self.start()
        finish = self.store.finish_pending

        def revoked(*args, **kwargs):
            with Store(self.store.path) as other:
                other.set_password(USER, NEW_PASSWORD)
            return finish(*args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self.store, "finish_pending", revoked)
            assert self.factor(request_id, self.otp.at(self.now)).status_code == 400
        assert not self.store._read("select 1 from codes")


def test_rfc_6238_timestamp_uses_the_expected_step():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp_step(secret, "287082", 59) == 1
