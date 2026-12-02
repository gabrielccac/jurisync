import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from jurisync.core import credentials
from jurisync.hosted import cli, protocolo
from jurisync.hosted.app import DEV_FLAG, build_app
from tests.core.test_filing import MemoryAdapter

from .test_artifacts import make_pdf
from .test_office_endpoint import OfficeCase, servers
from .test_signin_security import BASE, PASSWORD

PATH = "/protocolo/mcp"
EMAIL = "user@office-a.test"
PORTAL = "trf5-1g"
PROCESS = "0000001-00.2026.4.05.0001"
KEY = "1" * 32


class ProtocoloTest(OfficeCase):
    def setUp(self):
        super().setUp()
        root = Path(self.directory.name)
        self.profile = root / "profiles" / "office-a" / "settings.toml"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text("[hosted]\nprotocolo = true\n", encoding="utf-8")
        self.store._run("update tenants set customer = id where id = 'office-a'")
        self.environment = {**self.environment, "JURISYNC_CUSTOMERS_DIR": str(root / "profiles")}
        patches = mock.patch.dict(os.environ, self.environment)
        patches.start()
        self.addCleanup(patches.stop)
        self.adapter = MemoryAdapter(self.store)
        self.app = self.rebuild()

    def rebuild(self):
        made = servers()
        app, _ = build_app(
            BASE,
            self.store,
            self.vault,
            made,
            load=lambda name: (made[name], None),
            filing_adapters={PORTAL: self.adapter},
        )
        app.state.artifacts.root = Path(self.directory.name) / "artifacts"
        return app

    def grant(self, allow=True, email=EMAIL, portal=PORTAL):
        self.store.set_filing_permission(
            "office-a", email, portal, allow=allow, user_ref=protocolo.user_ref(self.vault, "office-a", email)
        )

    def upload(self, client, token):
        pdf = make_pdf()
        uploaded = client.post(
            "/artifacts",
            content=pdf,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/pdf",
                "X-Filename": "P1.pdf",
            },
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        return uploaded.json()["id"], hashlib.sha256(pdf).hexdigest()[:12]

    def args(self, artifact, **overrides):
        return {
            "process_number": PROCESS,
            "portal": PORTAL,
            "filing_type": "juntada",
            "artifact_ids": [artifact],
            "idempotency_key": KEY,
            **overrides,
        }

    def connect(self, client, email=EMAIL):
        token = self.token(client, email, resource=f"{BASE}{PATH}")
        return token, self.mcp(client, token, PATH)

    def ok(self, send, tool, args):
        result = self.call(send, f"protocolo_{tool}", args)
        self.assertFalse(result.get("isError"), result)
        return self.data(result)

    def refuse(self, send, tool, args, message):
        result = self.call(send, f"protocolo_{tool}", args)
        self.assertTrue(result.get("isError"), result)
        self.assertIn(message, result["content"][0]["text"])

    def open_approval(self, browser, review, email=EMAIL):
        start = browser.get(review["approvalUrl"], follow_redirects=False)
        self.assertEqual(start.status_code, 303, start.text)
        request_id = parse_qs(urlsplit(start.headers["location"]).query)["request"][0]
        login = self.submit(browser, request_id, email)
        self.assertEqual(login.status_code, 302, login.text)
        callback = login.headers["location"]
        return callback, parse_qs(urlsplit(callback).query)["code"][0]

    def approve(self, browser, review):
        callback, code = self.open_approval(browser, review)
        shown = browser.get(callback)
        self.assertEqual(shown.status_code, 200, shown.text)
        self.assertIn(PROCESS, shown.text)
        self.assertNotIn('id="confirmation-token"', shown.text)
        result = browser.post(review["approvalUrl"], data={"code": code})
        self.assertEqual(result.status_code, 200, result.text)
        return re.findall(r'<output id="confirmation-token">([^<]+)', result.text)[0]

    def test_browser_approval_and_renewal_use_the_owners_vault(self):
        self.grant()
        seen = []
        verify = self.adapter.verify_draft

        def verify_with_credentials(draft_id, draft):
            seen.append((credentials.tenant(), credentials.env("PJE_A1_PIN"), credentials.env("PJE_PASSWORD")))
            return verify(draft_id, draft)

        with (
            mock.patch.dict(os.environ, {"PJE_A1_PIN": "process-pin", "PJE_PASSWORD": "process-password"}),
            TestClient(self.app, base_url=BASE) as browser,
        ):
            token, send = self.connect(browser)
            artifact, _ = self.upload(browser, token)
            ref = self.ok(send, "create_rascunho", self.args(artifact))
            args = {"draft_id": ref["draftId"]}
            with mock.patch.object(self.adapter, "verify_draft", side_effect=verify_with_credentials):
                self.approve(browser, self.ok(send, "create_confirmacao", args))
                self.approve(browser, self.ok(send, "update_confirmacao", args))
        assert seen == [("office-a", "pin-office-a", "")] * 2

    def test_full_flow_with_upload_restart_renewal_and_receipt(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as client:
            token, send = self.connect(client)
            artifact, sha = self.upload(client, token)
            caps = self.ok(send, "get_capacidades", {"portal": PORTAL})
            self.assertIn("juntada", caps["filingTypes"])
            args = self.args(artifact)
            draft_id = self.ok(send, "create_rascunho", args)["draftId"]
            self.assertEqual(self.ok(send, "create_rascunho", args)["draftId"], draft_id)
            self.assertEqual(self.adapter.calls.count("prepare"), 1)
            snap = self.store.filing_snapshot("office-a", draft_id)
            self.assertNotIn(PROCESS, snap)
            self.assertNotIn(EMAIL, snap)

        with TestClient(self.rebuild(), base_url=BASE) as client:
            send = self.mcp(client, token, PATH)
            ref = {"draft_id": draft_id}
            self.assertEqual(self.ok(send, "get_rascunho", ref)["status"], "ready")
            confirmed = self.ok(send, "create_confirmacao", ref)
            self.assertEqual(
                confirmed["summary"],
                {
                    "processNumber": PROCESS,
                    "court": "TRF5",
                    "portal": PORTAL,
                    "filingType": "juntada",
                    "files": [{"artifactId": artifact, "pages": 1, "sha256Short": sha, "name": "P1.pdf"}],
                },
            )
            invalid = {"secret-sentinel": "private-sentinel"}
            self.refuse(send, "complete_envio", ref, "[invalid_input]")
            bad = self.call(send, "protocolo_complete_envio", {**ref, "confirmation_token": invalid})
            self.assertTrue(bad["isError"])
            self.assertIn("[invalid_input]", bad["content"][0]["text"])
            self.assertNotIn("sentinel", json.dumps(bad))
            self.assertNotIn("confirmationToken", confirmed)
            with TestClient(self.rebuild(), base_url=BASE) as browser:
                confirmation = self.approve(browser, confirmed)
                renewed = self.ok(send, "update_confirmacao", ref)
                self.assertNotIn("confirmationToken", renewed)
                replacement = self.approve(browser, renewed)
            self.refuse(send, "complete_envio", {**ref, "confirmation_token": confirmation}, "inválido")
            submit = {**ref, "confirmation_token": replacement}
            receipt = self.ok(send, "complete_envio", submit)
            self.assertEqual(receipt["status"], "submitted")
            self.assertEqual(self.ok(send, "verify_recibo", ref), receipt)
            self.refuse(send, "complete_envio", submit, "[invalid_input]")
            self.assertEqual(self.adapter.calls.count("submit"), 1)

        calls = self.store.calls("office-a")
        self.assertTrue(calls)
        self.assertEqual({row["user"] for row in calls}, {protocolo.user_ref(self.vault, "office-a", EMAIL)})
        serialized = json.dumps([calls, self.store.filing_audit("office-a", draft_id), self.store.history("office-a")])
        for private in (EMAIL, PROCESS, "P1.pdf", artifact, replacement):
            self.assertNotIn(private, serialized)

    def test_permissions_gate_preparation_and_submission_even_with_a_token(self):
        other = "colleague@office-a.test"
        self.store.add_user(other, "office-a", PASSWORD)
        self.grant(email=other)
        with TestClient(self.app, base_url=BASE) as client:
            token, send = self.connect(client)
            artifact, _ = self.upload(client, token)
            args = self.args(artifact)
            self.refuse(send, "create_rascunho", {**args, "user": other}, "[not_enabled]")
            self.grant(portal="trf5-2g")
            self.refuse(send, "create_rascunho", args, "[not_enabled]")
            self.assertEqual(self.adapter.calls, [])
            self.grant()
            draft_id = self.ok(send, "create_rascunho", args)["draftId"]
            ref = {"draft_id": draft_id}
            confirmation = self.approve(client, self.ok(send, "create_confirmacao", ref))
            _, stranger = self.connect(client, other)
            submit = {**ref, "confirmation_token": confirmation}
            self.refuse(stranger, "get_rascunho", ref, "[not_found]")
            self.refuse(stranger, "complete_envio", submit, "[not_found]")
            self.grant(allow=False)
            self.refuse(send, "complete_envio", submit, "[not_enabled]")
            self.assertNotIn("submit", self.adapter.calls)

    def test_disabled_office_wrong_audience_and_development_bypass(self):
        with TestClient(self.app, base_url=BASE) as client:
            self.assertEqual(client.post(PATH).status_code, 401)
            for email, resource, status in (
                ("user@office-b.test", f"{BASE}{PATH}", 404),
                (EMAIL, f"{BASE}/mcp", 401),
                (EMAIL, None, 401),
            ):
                token = self.token(client, email, resource=resource)
                self.assertEqual(client.post(PATH, headers={"Authorization": f"Bearer {token}"}).status_code, status)
            legacy = self.mcp(client, self.token(client, resource=f"{BASE}/mcp"))
            self.assertEqual(self.names(legacy), {"alpha_whoami", "alpha_fail", "alpha_draft_write"})

        with mock.patch.dict(os.environ, {DEV_FLAG: "1"}):
            dev, _ = build_app(BASE, self.store, self.vault, (), open_tenant="office-a")
        with TestClient(dev, base_url=BASE) as client:
            self.assertEqual(client.post(PATH).status_code, 404)

    def test_unavailable_adapter_and_cross_tenant_artifact(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as client:
            _, send = self.connect(client)
            self.refuse(send, "get_capacidades", {"portal": "trf5-2g"}, "[not_supported]")
            self.refuse(send, "create_rascunho", self.args("a" * 32, portal="trf5-2g"), "ainda não está disponível")
            other = self.token(client, "user@office-b.test", resource=f"{BASE}/mcp")
            artifact, _ = self.upload(client, other)
            self.refuse(send, "create_rascunho", self.args(artifact), "[not_found]")
            self.assertEqual(self.adapter.calls, [])

    def test_bearer_cannot_approve_or_use_a_review_bound_to_another_browser_or_hash(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as agent, TestClient(self.rebuild(), base_url=BASE) as browser:
            token, send = self.connect(agent)
            artifact, _ = self.upload(agent, token)
            ref = {"draft_id": self.ok(send, "create_rascunho", self.args(artifact))["draftId"]}
            review = self.ok(send, "create_confirmacao", ref)
            url = review["approvalUrl"]
            self.assertEqual(agent.post(url, headers={"Authorization": f"Bearer {token}"}).status_code, 403)
            self.refuse(send, "complete_envio", {**ref, "confirmation_token": "fake"}, "[invalid_input]")
            callback, code = self.open_approval(browser, review)
            self.assertEqual(agent.get(callback).status_code, 403)
            self.assertEqual(agent.post(url, data={"code": code}).status_code, 403)
            wrong_hash = url.replace(review["draftHash"], "0" * 64)
            self.assertEqual(browser.post(wrong_hash, data={"code": code}).status_code, 403)
            self.assertEqual(self.store.filing_job("office-a", ref["draft_id"])["state"], "ready")
            self.assertNotIn("submit", self.adapter.calls)

    def test_revocation_immediately_before_token_consumption_blocks_sending(self):
        self.grant()
        with TestClient(self.app, base_url=BASE) as client:
            token, send = self.connect(client)
            artifact, _ = self.upload(client, token)
            ref = {"draft_id": self.ok(send, "create_rascunho", self.args(artifact))["draftId"]}
            confirmation = self.approve(client, self.ok(send, "create_confirmacao", ref))
            transition = self.store.transition_filing_job

            def revoke_before_transition(tenant, job_id, state, **kwargs):
                if state == "sending":
                    self.grant(allow=False)
                return transition(tenant, job_id, state, **kwargs)

            with mock.patch.object(self.store, "transition_filing_job", side_effect=revoke_before_transition):
                self.refuse(send, "complete_envio", {**ref, "confirmation_token": confirmation}, "[not_enabled]")
            self.assertNotIn("submit", self.adapter.calls)
            job = self.store.filing_job("office-a", ref["draft_id"])
            self.assertEqual(job["state"], "confirmed")
            self.assertIsNotNone(job["confirmation_ref"])

    def ambiguous(self, client):
        self.grant()
        self.adapter.submit_error = TimeoutError()
        token, send = self.connect(client)
        artifact, _ = self.upload(client, token)
        ref = {"draft_id": self.ok(send, "create_rascunho", self.args(artifact))["draftId"]}
        confirmation = self.approve(client, self.ok(send, "create_confirmacao", ref))
        self.refuse(send, "complete_envio", {**ref, "confirmation_token": confirmation}, "pode ter recebido")
        self.assertEqual(self.ok(send, "get_rascunho", ref)["status"], "ambiguous")
        return token, send, ref

    def test_ambiguous_release_requires_browser_approval(self):
        with TestClient(self.app, base_url=BASE) as client:
            token, send, ref = self.ambiguous(client)
            self.adapter.receipt_missing = True
            self.assertTrue(self.ok(send, "verify_recibo", ref)["portalReportsNotSubmitted"])
            release = self.ok(send, "update_envio_incerto", {**ref, "confirmed_not_submitted": True})
            url = release["approvalUrl"]
            self.assertEqual(client.post(url, headers={"Authorization": f"Bearer {token}"}).status_code, 403)
            self.assertEqual(self.ok(send, "get_rascunho", ref)["status"], "ambiguous")
            callback, code = self.open_approval(client, release)
            self.assertIn("Conferi no portal", client.get(callback).text)
            self.assertEqual(client.post(url, data={"code": code}).status_code, 200)
            self.assertEqual(client.post(url, data={"code": code}).status_code, 403)
            self.assertEqual(self.ok(send, "get_rascunho", ref)["status"], "failed")
        audit = self.store.filing_audit("office-a", ref["draft_id"])
        self.assertEqual(audit[-1]["event"], "failed")
        self.assertEqual(audit[-1]["detail"], "human_not_submitted")

    def test_recovered_receipt_prevents_release_from_an_already_open_review(self):
        with TestClient(self.app, base_url=BASE) as client:
            _, send, ref = self.ambiguous(client)
            release = self.ok(send, "update_envio_incerto", ref)
            callback, code = self.open_approval(client, release)
            self.assertEqual(client.get(callback).status_code, 200)
            receipt = self.ok(send, "verify_recibo", ref)
            self.assertEqual(receipt["status"], "submitted")
            self.assertEqual(self.ok(send, "get_rascunho", ref)["receiptRef"], receipt["receiptRef"])
            denied = client.post(release["approvalUrl"], data={"code": code})
            self.assertEqual(denied.status_code, 403)
            self.refuse(send, "update_envio_incerto", ref, "[invalid_input]")
        audit = self.store.filing_audit("office-a", ref["draft_id"])
        self.assertEqual((audit[-1]["event"], audit[-1]["detail"]), ("submitted", "portal_receipt"))

    def test_admin_grants_are_audited_and_do_not_follow_user_moves_or_removal(self):
        with (
            mock.patch.object(cli, "data_dir", return_value=self.store.path.parent),
            mock.patch.object(cli, "open_vault", return_value=self.vault),
        ):
            args = ["office-a", EMAIL.upper(), PORTAL]
            cli.main(["protocolo", "grant", *args], say=lambda _: None)
            self.assertTrue(self.store.can_file(tenant="office-a", user=EMAIL, portal=PORTAL))
            cli.main(["protocolo", "revoke", *args], say=lambda _: None)
            self.assertFalse(self.store.can_file(tenant="office-a", user=EMAIL, portal=PORTAL))
        self.assertEqual(
            [row["action"] for row in self.store.history("office-a")], ["protocolo revogado", "protocolo concedido"]
        )
        self.grant()
        self.store.add_user(EMAIL, "office-b", PASSWORD)
        self.store.add_user(EMAIL, "office-a", PASSWORD)
        self.assertFalse(self.store.can_file(tenant="office-a", user=EMAIL, portal=PORTAL))
        self.grant()
        self.store.remove_user(EMAIL)
        self.store.add_user(EMAIL, "office-a", PASSWORD)
        self.assertFalse(self.store.can_file(tenant="office-a", user=EMAIL, portal=PORTAL))
        revocations = [row for row in self.store.history("office-a") if row["action"] == "protocolo revogado"]
        sealed = protocolo.user_ref(self.vault, "office-a", EMAIL)
        self.assertEqual([row["detail"] for row in revocations], [f"{PORTAL} {sealed}"] * 3)

    def test_user_move_and_removal_roll_back_if_automatic_revocation_cannot_be_audited(self):
        self.grant()
        self.grant(portal="trf5-2g")
        self.store._run(
            "create trigger reject_revocation before insert on audit when new.detail like 'trf5-2g %' "
            "begin select raise(abort, 'test'); end"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_user(EMAIL, "office-b", PASSWORD)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.remove_user(EMAIL)
        self.assertEqual(self.store.user_tenant(EMAIL), "office-a")
        for portal in (PORTAL, "trf5-2g"):
            self.assertTrue(self.store.can_file(tenant="office-a", user=EMAIL, portal=portal))
        self.assertEqual([row["action"] for row in self.store.history("office-a")], ["protocolo concedido"] * 2)
