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

    def start(self, **options):
        request_id, _ = self.authorize(self.client, self.client_id, pkce()[1])
        return request_id, self.client.post(
            "/login",
            data={"request": request_id, "email": USER, "password": PASSWORD, **options},
            follow_redirects=False,
        )

    def factor(self, request_id, code, **fields):
        return self.client.post(
            "/login", data={"request": request_id, "mfa_code": code, **fields}, follow_redirects=False
        )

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
        assert self.factor(second, recovery[0]).status_code == 429
        self.now += 2
        assert self.factor(second, recovery[0]).status_code == 302
        assert digest(recovery[0]) not in self.store._read("select recovery from user_mfa")[0]["recovery"]
        third, _ = self.start()
        assert self.factor(third, recovery[0]).status_code == 400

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
