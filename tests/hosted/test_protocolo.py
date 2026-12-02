import asyncio
import hashlib
import json
import os
from pathlib import Path
from unittest import mock

from mcp import types
from mcp.client import Client
from starlette.testclient import TestClient

from jurisync.hosted import cli, protocolo
from jurisync.hosted.app import DEV_FLAG, build_app, caller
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
            self.refuse(send, "complete_envio", ref, "confirmation_token")
            renewed = self.ok(send, "update_confirmacao", ref)
            self.refuse(
                send, "complete_envio", {**ref, "confirmation_token": confirmed["confirmationToken"]}, "inválido"
            )
            submit = {**ref, "confirmation_token": renewed["confirmationToken"]}
            receipt = self.ok(send, "complete_envio", submit)
            self.assertEqual(receipt["status"], "submitted")
            self.assertEqual(self.ok(send, "verify_recibo", ref), receipt)
            self.refuse(send, "complete_envio", submit, "[invalid_input]")
            self.assertEqual(self.adapter.calls.count("submit"), 1)

        calls = self.store.calls("office-a")
        self.assertTrue(calls)
        self.assertEqual({row["user"] for row in calls}, {protocolo.user_ref(self.vault, "office-a", EMAIL)})
        serialized = json.dumps([calls, self.store.filing_audit("office-a", draft_id), self.store.history("office-a")])
        for private in (EMAIL, PROCESS, "P1.pdf", artifact, renewed["confirmationToken"]):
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
            confirmation = self.ok(send, "create_confirmacao", ref)["confirmationToken"]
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

    def test_ambiguous_release_requires_a_human_accepted_form(self):
        self.grant()
        self.adapter.submit_error = TimeoutError()
        with TestClient(self.app, base_url=BASE) as client:
            token, send = self.connect(client)
            artifact, _ = self.upload(client, token)
            ref = {"draft_id": self.ok(send, "create_rascunho", self.args(artifact))["draftId"]}
            confirmation = self.ok(send, "create_confirmacao", ref)["confirmationToken"]
            self.refuse(send, "complete_envio", {**ref, "confirmation_token": confirmation}, "pode ter recebido")
            self.assertEqual(self.ok(send, "get_rascunho", ref)["status"], "ambiguous")
            self.adapter.receipts.clear()
            self.assertEqual(self.ok(send, "verify_recibo", ref)["status"], "ambiguous")
            self.refuse(send, "update_envio_incerto", {**ref, "confirmed_not_submitted": True}, "[not_enabled]")

        server = protocolo.create_server(
            self.store, self.vault, self.app.state.artifacts, caller, adapters={PORTAL: self.adapter}
        )

        async def release(accept):
            async def elicit(_context, params):
                self.assertIn(PROCESS, params.message)
                return (
                    types.ElicitResult(action="accept", content={"portal_checked": "confirmo"})
                    if accept
                    else types.ElicitResult(action="decline")
                )

            marker = caller.set((self.store.tenant("office-a"), EMAIL))
            try:
                async with Client(server, mode="legacy", elicitation_callback=elicit) as client:
                    return await client.call_tool("protocolo_update_envio_incerto", ref)
            finally:
                caller.reset(marker)

        self.assertTrue(asyncio.run(release(False)).is_error)
        accepted = asyncio.run(release(True))
        self.assertFalse(accepted.is_error, accepted.content)
        self.assertEqual(json.loads(accepted.content[0].text)["status"], "failed")
        audit = self.store.filing_audit("office-a", ref["draft_id"])
        self.assertEqual(audit[-1]["event"], "failed")
        self.assertEqual(audit[-1]["detail"], "human_not_submitted")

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
