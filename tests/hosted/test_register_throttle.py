"""``/register`` is open to anyone, so one address gets only so many registrations per window."""

from starlette.testclient import TestClient

from jurisync.hosted.throttle import WINDOW
from tests.hosted.test_signin_security import BASE, CALLBACK, SignInCase

BODY = {
    "redirect_uris": [CALLBACK],
    "token_endpoint_auth_method": "none",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
}


class RegisterThrottleTest(SignInCase):
    patches = {"MAX_REGISTRATIONS": 3}

    def clients(self):
        return self.store._run("select count(*) as n from clients")[0]["n"]

    def test_one_address_is_stopped_after_the_limit_and_another_is_not(self):
        client = TestClient(self.app, base_url=BASE, client=("127.0.0.1", 40000))
        here, there = {"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-For": "203.0.113.50"}
        for _ in range(3):
            self.assertEqual(client.post("/register", json=BODY, headers=here).status_code, 201)
        with self.assertLogs("jurisync.hosted.oauth", "WARNING") as logged:
            blocked = client.post("/register", json=BODY, headers=here)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(len(logged.output), 1)
        self.assertIn("registration limit reached for address 203.0.113.9", logged.output[0])
        self.assertEqual(blocked.json()["error"], "too_many_requests")
        self.assertEqual(blocked.headers["retry-after"], str(WINDOW))
        self.assertEqual(self.clients(), 3)
        self.assertEqual(client.post("/register", json=BODY, headers=there).status_code, 201)

    def test_refused_registrations_count_too(self):
        client = TestClient(self.app, base_url=BASE)
        refused = {**BODY, "redirect_uris": ["https://exemplo.invalid/callback"]}
        for _ in range(3):
            self.assertEqual(client.post("/register", json=refused).status_code, 400)
        self.assertEqual(client.post("/register", json=BODY).status_code, 429)
        self.assertEqual(self.clients(), 0)

    def test_the_metadata_and_the_preflight_are_not_counted(self):
        client = TestClient(self.app, base_url=BASE)
        for _ in range(5):
            self.assertEqual(client.get("/.well-known/oauth-authorization-server").status_code, 200)
            client.options(
                "/register", headers={"Origin": "https://claude.ai", "Access-Control-Request-Method": "POST"}
            )
        self.assertEqual(client.post("/register", json=BODY).status_code, 201)
