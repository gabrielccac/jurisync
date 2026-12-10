"""Offline tests for how the draft filing survives a slow or flaky PJe: retries, login, background resume."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.connectors.pje.auth import certificate
from jurisync.connectors.pje.filing.retry import DELAYS, is_transient, retrying
from jurisync.connectors.pje.filing.transport import PjeTransport

PORTAL = portals.pje("trf5-1g")


def page(body="", state="vs"):
    return f'<html><body><input name="javax.faces.ViewState" value="{state}">{body}</body></html>'


class RetryTests(unittest.TestCase):
    def test_a_transient_error_is_repeated_with_growing_waits_then_succeeds(self):
        calls, waits = [], []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("Timeout: Failed to perform, curl: (28) Operation timed out")
            return "ok"

        self.assertEqual(retrying(flaky, sleep=waits.append), "ok")
        self.assertEqual((len(calls), waits), (3, list(DELAYS)))

    def test_exhausted_retries_raise_the_last_error_and_stop(self):
        calls = []

        def down():
            calls.append(1)
            raise RuntimeError("PJe returned HTTP 503 outside the expected draft page")

        with self.assertRaisesRegex(RuntimeError, "503"):
            retrying(down, sleep=lambda seconds: None)
        self.assertEqual(len(calls), len(DELAYS) + 1)

    def test_errors_a_repeat_cannot_fix_are_raised_at_once(self):
        for error in (ValueError("bad pdf"), RuntimeError("PJe option 'X' is missing or ambiguous")):
            calls = []

            def fails(error=error, calls=calls):
                calls.append(1)
                raise error

            with self.subTest(error=str(error)), self.assertRaises(type(error)):
                retrying(fails, sleep=lambda seconds: None)
            self.assertEqual(len(calls), 1)

    def test_what_counts_as_transient(self):
        self.assertTrue(is_transient(RequestException("Operation timed out")))
        self.assertTrue(is_transient(TimeoutError()))
        self.assertTrue(is_transient(RuntimeError("PJe redirected the draft action to errorUnexpected.seam")))
        self.assertFalse(is_transient(RuntimeError("Draft has a.pdf with a different document type")))


class FakeSession:
    """Answers get/post in order; an entry that is an Exception is raised instead."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def _next(self):
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    get = post = lambda self, *args, **kwargs: self._next()


def reply(body=None):
    body = body or page("<p>ok</p>")
    return SimpleNamespace(
        status_code=200,
        url=f"https://{PORTAL.host}/pje/Processo/cadastrar.seam",
        content=body.encode(),
        text=body,
        headers={},
    )


class TransportRetryTests(unittest.TestCase):
    def transport(self, *answers):
        transport = PjeTransport(PORTAL, FakeSession(*answers), sleep=mock.Mock())
        return transport

    def test_a_get_that_times_out_is_repeated(self):
        transport = self.transport(RequestException("Operation timed out"), reply())
        self.assertIn("ok", transport.get(transport.register_url))
        transport.sleep.assert_called_once_with(DELAYS[0])
        self.assertEqual(transport.retries, 1)

    def test_a_write_postback_is_never_repeated(self):
        transport = self.transport(reply(), RequestException("Operation timed out"), reply())
        transport.get(transport.register_url)
        with self.assertRaises(RequestException):
            transport.post(transport.register_url, {}, read=False)
        self.assertEqual(transport.session.calls, 2)


class LoginRetryTests(unittest.TestCase):
    """cert_login never repeats a whole login: what stopped it is reported (herica tjmt-1g, 23/11: "twice")."""

    def run_login(self, outcomes, account="otp"):
        attempts, waits = [], []

        def fake_login(*args, **kwargs):
            attempts.append(1)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with (
            mock.patch.object(certificate, "_twofa", return_value=account),
            mock.patch.object(certificate, "load_configured", return_value=(1, 2, 3)),
            mock.patch.object(certificate.native_signer, "a1_path", return_value="a1.p12"),
            mock.patch.object(certificate, "_login", side_effect=fake_login),
            mock.patch.object(certificate.requests, "Session", return_value="fresh"),
        ):
            try:
                result = certificate.cert_login("trf5-1g", pin="x", sleep=waits.append, clock=lambda: 100.0)
            except RuntimeError as error:
                result = error
        return result, len(attempts), waits

    def test_a_login_that_stops_short_is_reported_not_repeated(self):
        stop = certificate.LoginFailed("trf5-1g: the SSO accepted the authenticator code, but ...", reason="unexpected")
        result, attempts, waits = self.run_login([stop, "session"])
        self.assertIs(result, stop)
        self.assertEqual((attempts, waits), (1, []))

    def test_a_success_is_returned(self):
        self.assertEqual(self.run_login(["session"])[:2], ("session", 1))


class LoginOutageTests(unittest.TestCase):
    def test_a_5xx_login_page_is_reported_as_an_outage(self):
        from jurisync.connectors.pje.auth.certificate import _require_available

        with self.assertRaisesRegex(RuntimeError, r"unavailable \(HTTP 503\)"):
            _require_available(SimpleNamespace(status_code=503))
        _require_available(SimpleNamespace(status_code=200))


class ServerResumeTests(unittest.TestCase):
    def setUp(self):
        from jurisync.connectors.pje import server

        self.server = server
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"JURISYNC_FILING_DIR": self.tmp.name, "PJE_ALLOW_DRAFT_WRITES": "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(server.fill_jobs.clear)
        self.addCleanup(server.fill_errors.clear)
        run = Path(self.tmp.name, "run1")
        run.mkdir()
        (run / "pedido.json").write_text(json.dumps({"portal": "trf5-1g"}), encoding="utf-8")
        (run / "checkpoint.json").write_text(json.dumps({"draftId": "1", "draftUrl": "u"}), encoding="utf-8")

    def test_resume_continues_the_same_draft_in_the_background_as_a_fill(self):
        threads = []

        class Job:
            def __init__(self, target, args, name, daemon):
                threads.append((target, args))

            def start(self):
                pass

            def is_alive(self):
                return False

        with (
            mock.patch.object(self.server.filing, "validate_local_request"),
            mock.patch.object(self.server.filing, "preflight"),
            mock.patch.object(self.server.threading, "Thread", Job),
        ):
            answer = self.server._start_fill("run1", "resume")
        self.assertEqual((answer["state"], answer["stage"]), ("started", "resume"))
        # The job runs inside a copy of the caller's context: the thread target is Context.run(job, *args).
        self.assertEqual([args for _, args in threads], [(self.server._fill_job, "run1", "fill")])

    def test_resume_without_a_draft_is_refused(self):
        Path(self.tmp.name, "run1", "checkpoint.json").unlink()
        with (
            mock.patch.object(self.server.filing, "validate_local_request"),
            mock.patch.object(self.server.filing, "preflight"),
            self.assertRaisesRegex(Exception, "no draft yet"),
        ):
            self.server._start_fill("run1", "resume")

    def test_a_background_fill_uses_the_pooled_session_and_keeps_a_login_failure_visible(self):
        seen = {}

        class Pool:
            def session(self, key):
                class Context:
                    def __enter__(self):
                        if seen.get("fail"):
                            raise RuntimeError("trf5-1g login did not reach an authenticated PJe page")
                        return "pooled-session"

                    def __exit__(self, *exc):
                        return False

                return Context()

        def opened(*args, **kwargs):
            with kwargs["sessions"]("trf5-1g") as session:
                seen["session"] = session

        with (
            mock.patch.object(self.server, "sessions", Pool()),
            mock.patch("jurisync.connectors.pje.filing.run.plan_from_request"),  # the stub run has no real payload
            mock.patch.object(self.server.filing, "run_stage", side_effect=opened) as run,
        ):
            self.server._fill_job("run1", "fill")
            self.assertEqual(seen["session"], "pooled-session")  # opened by the run only when it needs it
            self.assertIn("fresh_sessions", run.call_args.kwargs)
            self.assertNotIn(("", "run1"), self.server.fill_errors)
            seen["fail"] = True
            self.server._fill_job("run1", "fill")
        self.assertTrue(self.server.fill_errors[("", "run1")].startswith("[unexpected] "))
        with mock.patch.object(self.server, "_draft_stage", return_value={"result": {"state": "failed"}}):
            status = self.server.create_server()._tool_manager.get_tool("pje_get_draft_status").fn("run1")
        self.assertIn("[unexpected]", status["result"]["lastStartError"])
        self.assertNotIn("authenticated", status["result"]["lastStartError"])


if __name__ == "__main__":
    unittest.main()
