"""The local tools and the command line run the same adapter, with the run's checkpoint as its context.

Every person, CPF, CNPJ and file here is invented.
"""

import json
from itertools import count

import pytest
from curl_cffi.requests import Session

from jurisync.connectors.pje.auth import sso
from jurisync.connectors.pje.filing import run, run_stage, timeline
from jurisync.connectors.pje.filing.local import CreationAmbiguous
from tests.connectors.pje.filing_support import AUTHOR, AUTHOR_CPF, LAWYER, make_server


def test_a_local_run_creates_fills_checks_and_deletes_through_the_adapter(run_dir, monkeypatch):
    server = make_server()
    auth_requests = []

    def auth_request(_session, method, url):
        auth_requests.append(method)

    def login_on(session, *_):
        session.get("https://login.example.invalid")
        session.post("https://login.example.invalid")
        return session

    def login(_):
        with sso._login_once("", "", None, None, None, None):
            return server.session()

    monkeypatch.setattr(Session, "request", auth_request)
    monkeypatch.setattr(sso, "_login_on", login_on)
    monkeypatch.setattr(run, "new_login", login)
    ticks = count(0, 2_000_000)
    monkeypatch.setattr(timeline, "perf_counter_ns", lambda: next(ticks))
    payload, checkpoint = str(run_dir / "payload.json"), str(run_dir / "checkpoint.json")
    result = run_stage("create-fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert result["completed"] == sorted(
        ("create_draft", "subjects", "parties", "characteristics", "documents", "verify")
    )
    assert result["documentStates"] == {"doc-01": {"state": "verified"}, "doc-02": {"state": "verified"}}
    saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert (saved["status"], saved["draftId"], saved["creating"]) == ("complete", "9001", False)
    steps = (run_dir / "filing-steps.json").read_text(encoding="utf-8")
    for secret in (AUTHOR, AUTHOR_CPF, LAWYER, "peticao", "laudo"):
        assert secret not in steps
    timings = json.loads(steps)["timings"]
    by_phase = {entry["phase"]: entry for entry in timings}
    assert list(by_phase) == [
        "login",
        "classification",
        "create_draft",
        "subjects",
        "parties",
        "characteristics",
        "documents",
        "verify",
    ]
    assert all(entry["duration_ms"] == 2 and entry["status"] == "ok" for entry in timings)
    assert sum(entry["duration_ms"] for entry in timings) == 16
    assert [by_phase[phase]["http_requests"] for phase in ("login", "classification", "create_draft")] == [2, 4, 2]
    assert all(entry["http_requests"] > 0 for entry in timings)
    total_requests = len(auth_requests) + len(server.requests)
    assert sum(entry["http_requests"] for entry in timings) == total_requests

    again = run_stage("fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert again["draftId"] == "9001" and server.created == 1
    combined = timeline.StepTimeline(run_dir / "filing-steps.json", None).timings
    assert combined[: len(timings)] == timings
    assert sum(entry["http_requests"] for entry in combined) == len(auth_requests) + len(server.requests)

    status = run_stage("status-check", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert status["conclusion"] == "verified" and status["next"] is None
    assert status["pje"]["documents"]["ok"] == ["doc-01", "doc-02"]
    local = run_stage("status", payload_path=payload, checkpoint_path=checkpoint)
    assert set(local["phases"].values()) == {"done"}

    found = run_stage("pending-search", cpf=AUTHOR_CPF, session=server.session())
    assert [row["draftId"] for row in found["drafts"]] == ["9001"] and found["complete"] is True
    with pytest.raises(Exception, match="nada foi excluído"):
        run_stage(
            "delete-draft", draft_id="9001", name="Outra Pessoa Qualquer", cpf=AUTHOR_CPF, session=server.session()
        )
    assert run_stage("delete-draft", draft_id="9001", name=AUTHOR, cpf=AUTHOR_CPF, session=server.session()) == {
        "draftId": "9001",
        "deleted": True,
    }
    assert server.removed == ["9001"] and server.stale == 0


def test_a_local_creation_without_an_answer_is_never_repeated(run_dir):
    server = make_server()
    server.fault("act:w_incluir", "lose_after")
    payload, checkpoint = str(run_dir / "payload.json"), str(run_dir / "checkpoint.json")
    with pytest.raises(CreationAmbiguous, match="não respondeu") as raised:  # said at once, never "try again"
        run_stage("create-fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert raised.value.code == "filing_creation_ambiguous" and not raised.value.retryable
    saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert saved["creating"] is True and "draftId" not in saved
    failed = timeline.StepTimeline(run_dir / "filing-steps.json", None).timings[-1]
    assert (failed["phase"], failed["status"], failed["http_requests"]) == ("create_draft", "failed", 1)
    with pytest.raises(Exception, match="nova execução|ficou sem resposta|já tem"):
        run_stage("fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    status = run_stage("status", payload_path=payload, checkpoint_path=checkpoint)
    assert status["creationAmbiguous"] is True and status["next"].startswith("needsHuman")
    assert server.created == 1
