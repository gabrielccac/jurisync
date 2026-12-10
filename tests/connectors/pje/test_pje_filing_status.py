import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jurisync.connectors.pje.filing import StepTimeline, plan_from_payload
from jurisync.connectors.pje.filing.run import _run_phases
from jurisync.connectors.pje.filing.status import next_step, run_state, run_status

PAYLOAD = {
    "portal": "trf5-1g",
    "classification": {"area": "A", "jurisdiction": "J", "judicialClass": "C"},
    "subject": {"search": "s", "code": "1", "name": "S"},
    "authorCpf": "12345678909",
    "author": {"name": "EXAMPLE"},
}


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def plan():
    return plan_from_payload(PAYLOAD, tenant="office-test")


class Stub:
    """Stands in for the adapter in _run_phases: records every phase done, or raises what it is told to."""

    def __init__(self, outcome=None):
        self.outcome = outcome

    def run(self, plan, context, *, only=None, force=False):
        if self.outcome:
            raise self.outcome
        for phase in plan.phases:
            context.record_phase_done(phase, plan.fingerprint(phase))


class FillStatusTests(unittest.TestCase):
    def run_fill(self, adapter, checkpoint=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name, "checkpoint.json")
        checkpoint = checkpoint or {"draftId": "1", "stage": "created"}
        return checkpoint, path, lambda: _run_phases(adapter, plan(), checkpoint, str(path), "fill")

    def test_a_finished_fill_records_complete_with_its_process_id(self):
        checkpoint, path, run = self.run_fill(Stub())
        result = run()
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((saved["status"], saved["pid"], saved["error"]), ("complete", os.getpid(), None))
        self.assertEqual(saved["stage"], "verify_complete")
        self.assertEqual(result["completed"], sorted(plan().phases))

    def test_a_failed_fill_keeps_the_error_and_a_cancelled_one_is_interrupted(self):
        for outcome, status in ((RuntimeError("PJe said no"), "failed"), (KeyboardInterrupt(), "interrupted")):
            checkpoint, path, run = self.run_fill(Stub(outcome))
            with self.assertRaises(type(outcome)):
                run()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], status)
            self.assertIn(type(outcome).__name__, saved["error"])

    def test_a_second_fill_is_refused_while_another_process_is_filling_the_same_draft(self):
        live_other = os.getppid()
        checkpoint = {"draftId": "1", "status": "running", "pid": live_other}
        _, _, run = self.run_fill(Stub(), checkpoint)
        with self.assertRaisesRegex(Exception, "already running"):
            run()
        stale = {"draftId": "1", "status": "running", "pid": dead_pid()}
        _, path, run = self.run_fill(Stub(), stale)
        run()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "complete")


class TimelineTests(unittest.TestCase):
    def test_steps_hold_codes_and_references_and_accumulate_across_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "filing-steps.json"
            first = StepTimeline(path, "fill")
            first.record("parties", "party_added", item="party-active-01")
            first.record("documents", "document_attached", item="doc-01")
            again = StepTimeline(path, "fill")
            again.record("verify", "verified")
            saved = json.loads(path.read_text(encoding="utf-8"))["steps"]
        self.assertEqual([step["code"] for step in saved], ["party_added", "document_attached", "verified"])
        self.assertNotEqual(saved[0]["run"], saved[2]["run"])
        self.assertEqual(set(saved[0]), {"run", "stage", "phase", "code", "item", "status", "at", "error"})


class RunStatusTests(unittest.TestCase):
    def write(self, tmp, checkpoint, steps=None):
        path = Path(tmp, "checkpoint.json")
        path.write_text(json.dumps(checkpoint), encoding="utf-8")
        if steps is not None:
            Path(tmp, "filing-steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
        return path

    def test_state_comes_from_the_run_record_and_process_liveness(self):
        self.assertEqual(run_state({"status": "running", "pid": os.getpid()}), "running")
        self.assertEqual(run_state({"status": "running", "pid": dead_pid()}), "interrupted")
        self.assertEqual(run_state({"status": "failed"}), "failed")
        self.assertEqual(run_state({"stage": "documents_complete"}), "complete")
        self.assertEqual(run_state({"stage": "created"}), "unknown")

    def test_phases_compare_the_record_with_the_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = plan()
            path = self.write(tmp, {"draftId": "1", "completed": {"subjects": current.fingerprint("subjects")}}, [])
            result = run_status(path, current)
        self.assertEqual(
            result["phases"], {"create_draft": "pending", "subjects": "done", "parties": "pending", "verify": "pending"}
        )
        self.assertEqual(result["conclusion"], "not_checked")

    def test_the_live_check_decides_completeness_not_the_local_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, {"draftId": "1", "status": "complete", "completed": {}}, [])
            verified = run_status(path, plan(), {"verified": True, "areas": {"documents": "verified"}})
            missing = run_status(path, plan(), {"verified": False, "areas": {"documents": "missing"}})
            review = run_status(path, plan(), {"verified": False, "areas": {"documents": "needs_review"}})
        self.assertEqual(verified["conclusion"], "complete_in_pje_record_incomplete")
        self.assertEqual(missing["conclusion"], "incomplete")
        self.assertIn("resume", missing["next"])
        self.assertIn("needsHuman", review["next"])

    def test_an_unanswered_creation_asks_a_person_to_check_the_portal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, {"creating": True, "status": "failed"})
            result = run_status(path)
        self.assertTrue(result["creationAmbiguous"])
        self.assertIn("needsHuman", result["next"])
        self.assertIn("wait", next_step("running", {"conclusion": "not_checked"}))


class BackgroundFillTests(unittest.TestCase):
    def test_create_fill_returns_at_once_and_the_job_runs_on(self):
        import threading

        from jurisync.connectors.pje import server

        release, started = threading.Event(), threading.Event()

        def slow_run_stage(stage, **options):
            started.set()
            release.wait(5)

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp, "run1")
            run_dir.mkdir()
            from jurisync.connectors.pje.filing.migrate import jsf_request

            request = jsf_request(PAYLOAD)
            request["processo"]["assuntos"] = [
                {"busca": "Assistencial", "codigo": "11946", "nome": "Pessoa com Deficiência"}
            ]
            request["processo"].update(
                materia="DIREITO ASSISTENCIAL",
                jurisdicao="PE / Petrolina",
                classe="PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
                valor_causa="5.000,00",
            )
            run_dir.joinpath("pedido.json").write_text(json.dumps(request), encoding="utf-8")
            env = {"JURISYNC_FILING_DIR": tmp, "PJE_ALLOW_DRAFT_WRITES": "true"}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(server.filing, "run_stage", slow_run_stage),
                mock.patch.object(server, "sessions", mock.MagicMock()),  # the job borrows a pooled session
            ):
                first = server._start_fill("run1", "create-fill")
                started.wait(5)
                again = server._start_fill("run1", "create-fill")
                status = server.create_server()._tool_manager.get_tool("pje_get_draft_status").fn("run1")
                release.set()
                server.fill_jobs[("", "run1")].join(5)
        self.assertEqual(first["state"], "started")
        self.assertEqual(again["state"], "already-running")
        self.assertEqual(status["result"]["state"], "starting")

    def test_writes_stay_disabled_without_the_flag(self):
        from mcp.server.mcpserver.exceptions import ToolError

        from jurisync.connectors.pje import server

        with mock.patch.dict(os.environ, {"PJE_ALLOW_DRAFT_WRITES": ""}):
            with self.assertRaises(ToolError):
                server._start_fill("run1", "create-fill")

    def test_a_hosted_office_does_not_inherit_the_server_flag(self):
        from jurisync.connectors.pje import server
        from jurisync.core import credentials

        with mock.patch.dict(os.environ, {"PJE_ALLOW_DRAFT_WRITES": "true"}):
            self.assertTrue(server.draft_writes_enabled())
            with credentials.scope("office-a", {}):
                self.assertFalse(server.draft_writes_enabled())
            with credentials.scope("office-b", {"PJE_ALLOW_DRAFT_WRITES": "true"}):
                self.assertTrue(server.draft_writes_enabled())

    def test_the_background_fill_keeps_the_callers_credential_scope(self):
        from jurisync.connectors.pje import server
        from jurisync.core import credentials

        seen = {}

        def job(run_id, stage):
            seen["tenant"] = credentials.tenant()

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"JURISYNC_FILING_DIR": tmp}):
            with (
                credentials.scope("office-a", {"PJE_ALLOW_DRAFT_WRITES": "true"}),
                mock.patch.object(server, "_fill_job", job),
                mock.patch.object(server, "draft_paths") as paths,
                mock.patch.object(server.filing, "validate_local_request"),
                mock.patch.object(server.filing, "preflight"),
            ):
                payload = Path(tmp) / "pedido.json"
                payload.write_text("{}", encoding="utf-8")
                paths.return_value = (payload, Path(tmp) / "checkpoint.json")
                server._start_fill("run-ctx", "create-fill")
                server.fill_jobs[("office-a", "run-ctx")].join(5)
        self.assertEqual(seen["tenant"], "office-a")

    def test_fill_jobs_and_errors_are_kept_per_office(self):
        from jurisync.connectors.pje import server
        from jurisync.core import credentials

        self.addCleanup(server.fill_errors.clear)

        class Pool:
            def session(self, key):
                raise RuntimeError(
                    "login failed at https://pje1g.trf5.jus.br/pje/login.seam?ca=abc123 reading /home/office/a1.p12"
                )

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"JURISYNC_FILING_DIR": tmp}):
            with mock.patch.object(server, "sessions", Pool()):
                with credentials.scope("office-a", {}):
                    server._fill_job("same-run", "fill")
                    failed = server.create_server()._tool_manager.get_tool("pje_get_draft_status").fn("same-run")
                with credentials.scope("office-b", {}):
                    with self.assertRaisesRegex(Exception, "no checkpoint yet"):
                        server.create_server()._tool_manager.get_tool("pje_get_draft_status").fn("same-run")
        self.assertEqual(list(server.fill_errors), [("office-a", "same-run")])
        error = failed["result"]["error"]
        self.assertEqual(failed["result"]["state"], "failed")
        self.assertTrue(error.startswith("[unexpected] "))  # a fixed line: the exception's text stays in the log
        for leaked in ("https://", "abc123", "/home/office", "a1.p12"):
            self.assertNotIn(leaked, error)

    def test_recorded_run_errors_reach_the_agent_without_paths_or_urls(self):
        from jurisync.connectors.pje.filing.status import run_status

        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp, "checkpoint.json")
            checkpoint.write_text(
                json.dumps(
                    {
                        "schema": 2,
                        "status": "failed",
                        "error": "OSError: cannot read /home/office/docs/laudo.pdf from https://pje1g.trf5.jus.br/pje/x",
                    }
                ),
                encoding="utf-8",
            )
            error = run_status(checkpoint)["error"]
        self.assertIn("OSError: cannot read", error)
        self.assertNotIn("/home/office", error)
        self.assertNotIn("https://", error)
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp, "checkpoint.json")
            checkpoint.write_text(json.dumps({"status": "complete"}), encoding="utf-8")
            self.assertIsNone(run_status(checkpoint)["error"])

    def test_only_the_act_reader_is_marked_as_not_read_only(self):
        import asyncio

        from jurisync.connectors.pje import server

        tools = {tool.name: tool.annotations for tool in asyncio.run(server.create_server().list_tools())}
        ato = tools["pje_read_expediente_ato"]
        self.assertEqual(
            (ato.read_only_hint, ato.destructive_hint, ato.idempotent_hint, ato.open_world_hint),
            (False, True, False, True),
        )
        for name in (
            "pje_get_process",
            "pje_list_intimacoes",
            "pje_get_counters",
            "pje_list_watched_processes",
            "pje_list_processes",
            "pje_list_audiencias",
        ):
            self.assertTrue(tools[name].read_only_hint, name)
        self.assertFalse(tools["pje_read_documents"].read_only_hint)

    def test_watched_processes_tool_takes_a_window_and_a_process_filter(self):
        import asyncio

        from jurisync.connectors.pje import server

        tools = {tool.name: tool for tool in asyncio.run(server.create_server().list_tools())}
        properties = tools["pje_list_watched_processes"].input_schema["properties"]
        self.assertEqual((properties["limit"]["default"], properties["limit"]["maximum"]), (100, 500))
        self.assertEqual(properties["offset"]["default"], 0)
        self.assertIn("processNumber", properties)
        self.assertIn("bucket", tools["pje_get_counters"].input_schema["properties"])


if __name__ == "__main__":
    unittest.main()
