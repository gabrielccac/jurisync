import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pyotp
import pytest
from starlette.testclient import TestClient

from jurisync.hosted import cli, store_accounts, store_monitoring, store_oauth
from jurisync.hosted.store import Store, digest, totp_step
from jurisync.hosted.throttle import WINDOW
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
        clock = type("Clock", (), {"time": lambda _: self.now})()
        for module in (store_accounts, store_monitoring, store_oauth):
            env.setattr(module, "time", clock)
        self.client = TestClient(self.app, base_url=BASE)
        self.client_id = self.register(self.client)

    def enroll(self, *, invalid=False, email=USER):
        messages = []

        def confirm(_):
            (uri,) = [message for message in messages if message.startswith("otpauth://")]
            self.otp = pyotp.TOTP(parse_qs(urlsplit(uri).query)["secret"][0])
            return "errado" if invalid else self.otp.at(self.now)

        cli.main(["user", "mfa-enroll", email], say=messages.append, ask_secret=confirm)
        self.now += 30
        return messages[-8:]

    def start(self, *, client=None, email=USER, **options):
        client = client if client is not None else self.client
        request_id, _ = self.authorize(client, self.client_id, pkce()[1])
        return request_id, client.post(
            "/login",
            data={"request": request_id, "email": email, "password": PASSWORD, **options},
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
        assert self.store._read("select totp_failures from user_mfa")[0]["totp_failures"] == 0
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

    def test_distributed_totp_failures_suspend_the_account_until_recovery(self):
        recovery, *_ = self.enroll()
        for number in range(1, 21):
            if number == 12:
                self.now += WINDOW
            attacker = TestClient(self.app, base_url=BASE, client=(f"192.0.2.{number}", 40000))
            attack, response = self.start(client=attacker)
            assert response.status_code == 200
            response = self.factor(attack, "bad", client=attacker)
            assert response.status_code == (403 if number == 20 else 400)
        assert "código de recuperação" in response.text and "administrador" in response.text
        self.now += WINDOW
        with Store(self.store.path) as reopened:
            self.client = TestClient(self.build(reopened), base_url=BASE, client=("192.0.2.21", 40000))
            request_id, _ = self.authorize(self.client, self.client_id, pkce()[1])
            wrong_password = self.submit(self.client, request_id, password="senha-incorreta")
            assert "incorretos" in wrong_password.text
            assert "suspenso" not in wrong_password.text
            request_id, response = self.start()
            assert "suspenso" in response.text
            assert "suspenso" in self.client.get(f"/login?request={request_id}").text
            assert self.factor(request_id, self.otp.at(self.now)).status_code == 403
            assert self.factor(request_id, "bad").status_code == 403
            assert reopened._read("select totp_failures from user_mfa")[0]["totp_failures"] == 20
            assert not reopened._read("select 1 from codes")
            assert self.factor(request_id, recovery).status_code == 302
            assert reopened._read("select totp_failures from user_mfa")[0]["totp_failures"] == 0
            request_id, _ = self.start()
            assert self.factor(request_id, self.otp.at(self.now)).status_code == 302
        alerts = [event for event in self.store.history("office-a") if event["action"] == "TOTP suspenso"]
        assert len(alerts) == 1
        assert "possível vazamento de senha" in alerts[0]["detail"]

    def test_ip_account_limit_keeps_other_users_on_the_same_ip_working(self):
        self.enroll()
        colleague = "p2@office-a.test"
        self.store.add_user(colleague, "office-a", PASSWORD)
        self.enroll(email=colleague)
        window_ends = self.now + WINDOW
        for _ in range(2):
            attack, _ = self.start()
            for wait in (2, 4, 8, 16, 0):
                assert self.factor(attack, "bad").status_code == 400
                self.now += wait
        parked, _ = self.start()
        assert self.factor(parked, "bad").status_code == 429
        coworker, _ = self.start(email=colleague)
        assert self.factor(coworker, self.otp.at(self.now)).status_code == 302
        self.now = window_ends - 1
        after, _ = self.start()
        self.now += 1
        assert self.factor(after, "bad").status_code == 400

    def test_totp_global_ip_limit_counts_multiple_accounts_and_allows_recovery(self):
        self.enroll()
        colleague = "p2@office-a.test"
        self.store.add_user(colleague, "office-a", PASSWORD)
        recovery, *_ = self.enroll(email=colleague)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(store_accounts, "TOTP_IP_MAX_FAILURES", 3)
            for email in (USER, colleague, USER):
                request_id, _ = self.start(email=email)
                assert self.factor(request_id, "bad").status_code == 400
            request_id, _ = self.start(email=colleague)
            assert self.factor(request_id, self.otp.at(self.now)).status_code == 429
            assert self.factor(request_id, recovery).status_code == 302

    def test_recovery_limits_are_per_account_and_per_ip_with_their_own_wait(self):
        recovery, *_ = self.enroll()
        otp = self.otp
        colleague = "p2@office-a.test"
        self.store.add_user(colleague, "office-a", PASSWORD)
        colleague_recovery, *_ = self.enroll(email=colleague)
        wrong_code = "f" * 32
        window_ends = self.now + WINDOW
        for email in (USER, colleague):
            request_id, _ = self.start(email=email)
            for _ in range(5):
                assert self.factor(request_id, wrong_code).status_code == 400
        other_ip = TestClient(self.app, base_url=BASE, client=("192.0.2.1", 40000))
        request_id, _ = self.start(client=other_ip)
        blocked = self.factor(request_id, recovery, client=other_ip)
        assert blocked.status_code == 429
        assert "900 s" in blocked.text
        assert self.factor(request_id, otp.at(self.now), client=other_ip).status_code == 302

        third = "p3@office-a.test"
        self.store.add_user(third, "office-a", PASSWORD)
        third_recovery, *_ = self.enroll(email=third)
        request_id, _ = self.start(email=third)
        assert self.factor(request_id, third_recovery).status_code == 429
        self.now = window_ends
        request_id, _ = self.start(email=colleague)
        assert self.factor(request_id, colleague_recovery).status_code == 302

    def test_account_suspension_on_the_fifth_failure_still_invalidates_the_request(self):
        self.enroll()
        self.store._run("update user_mfa set totp_failures = 15")
        request_id, _ = self.start()
        for wait in (2, 4, 8, 16):
            assert self.factor(request_id, "bad").status_code == 400
            self.now += wait
        response = self.factor(request_id, "bad")
        assert "suspenso" in response.text and "Volte ao aplicativo" in response.text
        assert self.store.pending(request_id) is None
        cli.main(["user", "mfa-reset", USER], say=lambda _: None)
        assert self.store.history("office-a")[0]["action"] == "MFA redefinido"
        self.enroll()
        request_id, _ = self.start()
        assert self.factor(request_id, self.otp.at(self.now)).status_code == 302

    def test_concurrent_totp_failures_only_suspend_the_account_once(self):
        self.enroll()
        self.store._run("update user_mfa set totp_failures = 19")
        first, _ = self.start()
        with Store(self.store.path) as other:
            client = TestClient(self.build(other), base_url=BASE, client=("192.0.2.1", 40000))
            second, _ = self.start(client=client)
            with ThreadPoolExecutor(2) as workers:
                one = workers.submit(self.factor, first, "bad")
                two = workers.submit(self.factor, second, "bad", client=client)
                assert one.result().status_code == two.result().status_code == 403
        assert self.store._read("select totp_failures from user_mfa")[0]["totp_failures"] == 20
        assert [event["action"] for event in self.store.history("office-a")].count("TOTP suspenso") == 1

    def test_existing_mfa_records_and_ip_windows_survive_the_migration(self):
        recovery, *_ = self.enroll()
        with closing(sqlite3.connect(self.store.path)) as old, old:
            old.execute("alter table user_mfa drop column totp_failures")
            old.execute("alter table mfa_failures rename to mfa_ip_failures")
            old.execute(
                "insert into mfa_ip_failures values (?, ?, ?)", (digest("recovery:testclient"), 10, self.now + WINDOW)
            )
        with Store(self.store.path) as updated:
            self.client = TestClient(self.build(updated), base_url=BASE)
            request_id, _ = self.start()
            assert self.factor(request_id, recovery).status_code == 429
            assert self.factor(request_id, self.otp.at(self.now)).status_code == 302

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
