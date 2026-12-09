"""The local tools and the command line run the same adapter, with the run's checkpoint as its context.

Every person, CPF, CNPJ and file here is invented.
"""

import json

import pytest

from jurisync.connectors.pje.filing import run_stage
from jurisync.connectors.pje.filing.local import CreationAmbiguous
from tests.connectors.pje.filing_support import AUTHOR, AUTHOR_CPF, LAWYER, make_server


def test_a_local_run_creates_fills_checks_and_deletes_through_the_adapter(run_dir):
    server = make_server()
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

    again = run_stage("fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert again["draftId"] == "9001" and server.created == 1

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
    with pytest.raises(Exception, match="nova execução|ficou sem resposta|já tem"):
        run_stage("fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    status = run_stage("status", payload_path=payload, checkpoint_path=checkpoint)
    assert status["creationAmbiguous"] is True and status["next"].startswith("needsHuman")
    assert server.created == 1
