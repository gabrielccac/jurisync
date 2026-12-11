"""The local tools and the command line run the same adapter, with the run's checkpoint as its context.

Every person, CPF, CNPJ and file here is invented.
"""

import json
from contextlib import nullcontext
from itertools import count

import pytest
from curl_cffi.requests import Session

from jurisync import portals
from jurisync.connectors.pje.auth import sso
from jurisync.connectors.pje.filing import run, run_stage, timeline
from jurisync.connectors.pje.filing.local import CreationAmbiguous
from jurisync.core.errors import InputError, PortalError
from jurisync.core.filing import FilingNeedsHuman, FilingRejected
from tests.connectors.pje.filing_support import AUTHOR, AUTHOR_CPF, LAWYER, make_server
from tests.connectors.pje.pje_draft_fake import FakeSession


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
    payload, checkpoint = str(run_dir / "pedido.json"), str(run_dir / "checkpoint.json")
    result = run_stage("create-fill", request_path=payload, checkpoint_path=checkpoint, session=server.session())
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

    again = run_stage("fill", request_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert again["draftId"] == "9001" and server.created == 1
    combined = timeline.StepTimeline(run_dir / "filing-steps.json", None).timings
    assert combined[: len(timings)] == timings
    assert sum(entry["http_requests"] for entry in combined) == len(auth_requests) + len(server.requests)

    status = run_stage("status-check", request_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert status["conclusion"] == "verified" and status["next"] is None
    assert status["pje"]["documents"]["ok"] == ["doc-01", "doc-02"]
    local = run_stage("status", request_path=payload, checkpoint_path=checkpoint)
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


@pytest.mark.parametrize(
    "mode",
    [
        "delete",
        "incidental_without_date",
        "wrong_class",
        "wrong_date",
        "missing_date",
        "unrelated_date",
        "wrong_id",
        "wrong_tenant",
        "incomplete_proof",
    ],
)
def test_delete_uses_the_checkpoint_id_and_checks_the_office_row(tmp_path, mode):
    server = make_server(portals.pje("trf1-1g"))
    for _ in range(21):
        server.new_draft()
    other_drafts = set(server.drafts)
    draft = server.new_draft()
    draft.active.append({"kind": "author", "name": "Parte da Origem Fictícia", "cpf": "98765432100"})
    checkpoint = {
        "tenant": run._tenant(),
        "portal": server.portal.key,
        "draftId": draft.id,
        "creating": False,
        "draftCreatedAt": "2026-01-02T02:00:00+00:00",
        "createdAt": "2025-12-25T10:00:00+00:00",
        "selectedClassification": {"judicial_class": "PROCEDIMENTO FICTÍCIO (000)"},
    }
    if mode == "incidental_without_date":
        del checkpoint["draftCreatedAt"], checkpoint["createdAt"]
        checkpoint["selectedClassification"] = {
            "flow": "incidental",
            "judicial_class": "CUMPRIMENTO DE SENTENÇA CONTRA A FAZENDA PÚBLICA (12078)",
        }
    if mode == "wrong_tenant":
        checkpoint["tenant"] = "outro-escritorio-ficticio"
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(checkpoint), encoding="utf-8")

    def row_for(listed, html):
        if listed is not draft:
            return html
        html = html.replace("Processo/update.seam", "Processo/CadastroProcessoIncidente/listView.seam")
        if mode == "wrong_class":
            html = html.replace("PROCEDIMENTO FICTÍCIO (000)", "PROCEDIMENTO FICTÍCIO (001)")
        else:
            html = html.replace("PROCEDIMENTO FICTÍCIO (000)", "PROCEDIMENTO FICTÍCIO")
        if mode == "incidental_without_date":
            html = html.replace("PROCEDIMENTO FICTÍCIO", "CumSenFaz - CUMPRIMENTO DE SENTENÇA CONTRA A FAZENDA PÚBLICA")
            html = html.replace("</tr>", "<td><b>Informativo</b></td></tr>")
        if mode not in ("missing_date", "incidental_without_date"):
            when = "02/01/2026" if mode == "wrong_date" else "01/01/2026"
            field = "Última alteração" if mode == "unrelated_date" else "Data de criação"
            html = html.replace("</tr>", f'<td data-label="{field}">{when} 23:00</td></tr>')
        return html

    server.pending_row_override = row_for

    def fresh(_):
        if mode == "incomplete_proof":
            server.pending_extra_rows = "<tr><td>Linha fictícia ilegível</td></tr>"
        return nullcontext(server.session())

    def delete():
        return run_stage(
            "delete-draft",
            checkpoint_path=str(path),
            draft_id="123" if mode == "wrong_id" else None,
            sessions=lambda _: nullcontext(server.session()),
            fresh_sessions=fresh,
        )

    if mode in ("wrong_id", "wrong_tenant"):
        with pytest.raises(InputError):
            delete()
        assert not server.sessions
    elif mode in ("wrong_class", "wrong_date", "missing_date", "unrelated_date"):
        with pytest.raises(FilingRejected, match="classe ou a data"):
            delete()
    elif mode == "incomplete_proof":
        with pytest.raises(PortalError, match="não confirmou"):
            delete()
        assert len(server.sessions) == 2
    else:
        assert delete() == {"draftId": draft.id, "deleted": True}
        original, proof = server.sessions
        assert original.filter == proof.filter == ("", "")

    if mode in ("delete", "incidental_without_date", "incomplete_proof"):
        assert server.removed == [draft.id]
        assert set(server.drafts) == other_drafts
    else:
        assert not server.remove_posts and draft.id in server.drafts
    assert not any(action == "act:r_pending_search" for _, _, action in server.requests)


def test_a_local_creation_without_an_answer_is_never_repeated(run_dir):
    server = make_server()
    server.fault("act:w_incluir", "lose_after")
    payload, checkpoint = str(run_dir / "pedido.json"), str(run_dir / "checkpoint.json")
    with pytest.raises(CreationAmbiguous, match="não respondeu") as raised:  # said at once, never "try again"
        run_stage("create-fill", request_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert raised.value.code == "filing_creation_ambiguous" and not raised.value.retryable
    saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert saved["creating"] is True and "draftId" not in saved
    failed = timeline.StepTimeline(run_dir / "filing-steps.json", None).timings[-1]
    assert (failed["phase"], failed["status"], failed["http_requests"]) == ("create_draft", "failed", 1)
    with pytest.raises(Exception, match="nova execução|ficou sem resposta|já tem"):
        run_stage("fill", request_path=payload, checkpoint_path=checkpoint, session=server.session())
    status = run_stage("status", request_path=payload, checkpoint_path=checkpoint)
    assert status["creationAmbiguous"] is True and status["next"].startswith("needsHuman")
    assert server.created == 1


def test_trf1_explains_same_installation_reference_rejection_without_repeating_incluir(run_dir, monkeypatch):
    portal = "trf1-1g"
    judicial_class = "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)"
    reference = "0000001-00.2026.4.01.0001"
    monkeypatch.setattr("tests.connectors.pje.pje_draft_fake.CLASSES", (judicial_class,))
    server = make_server(portals.pje(portal))
    payload = run_dir / "pedido.json"
    checkpoint = run_dir / "checkpoint.json"
    data = json.loads(payload.read_text(encoding="utf-8"))
    data["portal"] = portal
    data["processo"].update(classe=judicial_class, processo_referencia=reference)
    payload.write_text(json.dumps(data), encoding="utf-8")
    form = FakeSession._register_page
    control = "processoTrfForm:processoReferenciaInput"

    def register_page(session):
        return form(session).replace("</form>", f'<input name="{control}"></form>')

    def incluir(session, url, fields, _files, _action):
        assert fields[control] == reference
        return session._reply(
            url,
            register_page(session)
            + "<p>O campo Processo de referência não pode indicar um processo cadastrado aqui nesta mesma "
            + f"instalação do PJe. Processo de teste: {reference}</p>",
        )

    monkeypatch.setattr(FakeSession, "_register_page", register_page)
    monkeypatch.setattr(FakeSession, "w_incluir", incluir)
    with pytest.raises(CreationAmbiguous, match="da mesma instalação") as raised:
        run_stage("create", request_path=str(payload), checkpoint_path=str(checkpoint), session=server.session())
    assert "Novo processo incidental" in raised.value.next_step and not raised.value.retryable
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert saved["creating"] is True and "draftId" not in saved
    assert reference not in saved["error"] and reference not in str(raised.value)
    with pytest.raises(CreationAmbiguous):
        run_stage("create", request_path=str(payload), checkpoint_path=str(checkpoint), session=server.session())
    assert sum(action == "act:w_incluir" for _, _, action in server.requests) == 1


@pytest.mark.parametrize("portal", ["trf5-1g", "trf1-1g"])
def test_creation_reuses_tabs_only_after_reading_the_last_save(run_dir, monkeypatch, portal):
    server = make_server(portals.pje(portal))
    payload = run_dir / "pedido.json"
    data = json.loads(payload.read_text(encoding="utf-8"))
    data["portal"] = portal
    data["processo"]["segredo_justica"] = True
    payload.write_text(json.dumps(data), encoding="utf-8")
    reads = {}
    original = FakeSession.r_tab

    def track_tab(self, url, fields, files, action):
        tab = next(tab for tab in self.TABS if tab in fields)
        reads.setdefault(tab, []).append(len(server.requests) - 1)
        return original(self, url, fields, files, action)

    monkeypatch.setattr(FakeSession, "r_tab", track_tab)
    paths = {"request_path": str(payload), "checkpoint_path": str(run_dir / "checkpoint.json")}
    run_stage("create-fill", **paths, session=server.session())

    def indices(prefix):
        return [i for i, (_, _, action) in enumerate(server.requests) if action and action.startswith(prefix)]

    assert reads["form"][-1] > indices("act:w_incluir")[-1]
    assert reads["assunto"][-1] > indices("act:w_subject_add")[-1]
    party_writes = indices("act:w_party_insert") + indices("act:w_rep_insert") + indices("act:w_body_insert")
    assert max(party_writes) < reads["tabPartes"][-1] < indices("act:r_party_edit")[-1]
    assert reads["processoPrioridadeProcesso"][-1] > indices("act:w_secret_save")[-1]
    before, after_main, after_supporting = reads["informativo"]
    assert before < indices("act:w_main_save")[-1] < after_main < indices("act:w_row_save")[-1] < after_supporting

    previous = {tab: len(pages) for tab, pages in reads.items()}
    assert run_stage("status-check", **paths, session=server.session())["conclusion"] == "verified"
    assert all(len(reads[tab]) == count + 1 for tab, count in previous.items() if tab != "novoAnexo")


def test_creation_rechecks_author_address_after_the_last_party_write(run_dir, server, monkeypatch):
    original = FakeSession.w_body_insert

    def clears_address(self, url, fields, files, action):
        answer = original(self, url, fields, files, action)
        self.draft.active[0]["address"] = None
        return answer

    monkeypatch.setattr(FakeSession, "w_body_insert", clears_address)
    paths = {"request_path": str(run_dir / "pedido.json"), "checkpoint_path": str(run_dir / "checkpoint.json")}
    with pytest.raises(FilingNeedsHuman, match="não confere"):
        run_stage("create-fill", **paths, session=server.session())
    assert run_stage("status", **paths)["phases"]["verify"] != "done"
