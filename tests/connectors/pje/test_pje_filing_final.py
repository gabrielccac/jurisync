"""One test per item of the final review round (Astra 6.2) of e7213e15, each failing there.

What the portal did not prove stays closed. Every person, CPF, CNPJ, file and draft here is invented.
"""

import json
import logging
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import pytest

from jurisync import portals
from jurisync.connectors.pje.filing import PjeFilingAdapter, StoredArtifacts, run_stage
from jurisync.connectors.pje.filing import run as run_module
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.parsing import party_grid, priority_labels
from jurisync.connectors.pje.filing.parties import ACTIVE, PartiesStep, masked_cpf
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.profiles import profile_for
from jurisync.connectors.pje.filing.status import pje_check
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core.errors import JurisyncError, PortalError
from jurisync.core.filing import FilingRejected
from jurisync.core.session_pool import SessionPool
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    INSS,
    TRF5,
    adapter_for,
    make_server,
    make_spec,
    resume,
    run_to_end,
    runner_for,
)
from tests.connectors.pje.pje_draft_fake import AREAS, CLASSES, JURISDICTIONS


def listed_drafts(server, count):
    drafts = []
    for _ in range(count):
        draft = server.new_draft()
        draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})
        # Every draft PJe lists was created with a classification, which its editor shows.
        draft.classification = {"area": AREAS[0], "jurisdiction": JURISDICTIONS[0], "judicialClass": CLASSES[0]}
        drafts.append(draft)
    return drafts


# -- 1. a deletion is confirmed by two independent proofs ----------------------------------------------------------


def test_c1_a_deletion_the_only_page_hides_is_not_confirmed(server, artifacts):
    [draft] = listed_drafts(server, 1)
    server.remove_noop = True  # the Remover answers and removes nothing

    def hide_it():
        server.pending_row_override = lambda listed, row: "" if listed.id == draft.id else row

    server.after_remove = hide_it  # ...and the only page then omits the row: the search alone looks confirmed
    with pytest.raises(PortalError) as raised:
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert not isinstance(raised.value, FilingRejected)  # posted: the outcome is uncertain, never "deleted"
    assert draft.id in server.drafts


def test_c1_without_a_new_session_for_the_proof_nothing_is_deleted(server, artifacts):
    [draft] = listed_drafts(server, 1)
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts, fresh=False).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.remove_posts == [] and draft.id in server.drafts


def test_c1_a_deletion_is_confirmed_by_the_search_and_the_drafts_own_link(server, artifacts):
    [draft] = listed_drafts(server, 1)
    adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [draft.id]
    assert any("error" not in url and f"idProcesso={draft.id}" in url and "ca=" in url for url in server.urls[-3:])


def test_trf1_confirms_deletion_with_an_editorless_link_and_a_second_search():
    portal = "trf1-1g"
    server = make_server(portals.pje(portal))
    server.removed_draft_shell = True
    [draft] = listed_drafts(server, 1)
    answer = run_stage(
        "delete-draft",
        portal=portal,
        draft_id=draft.id,
        name=AUTHOR,
        cpf=AUTHOR_CPF,
        sessions=lambda _: nullcontext(server.session()),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    assert answer == {"draftId": draft.id, "deleted": True}
    assert server.removed == [draft.id]
    original, proof = server.sessions
    assert original.filter == proof.filter == ("", masked_cpf(AUTHOR_CPF))


@pytest.mark.parametrize("editor_status", [200, 404])
def test_trf1_confirms_deletion_by_a_second_search_when_the_link_lacks_evidence(artifacts, editor_status):
    portal = "trf1-1g"
    server = make_server(portals.pje(portal))
    [draft] = listed_drafts(server, 1)

    def fresh(_):
        proof = server.session()
        original_get = proof.get

        def get(url, **kwargs):
            if url.startswith(portals.pje(portal).url("Processo/update.seam")):
                return proof._reply(url, '<div id="tabPanel:_form"></div>', status=editor_status)
            return original_get(url, **kwargs)

        proof.get = get
        return nullcontext(proof)

    adapter = PjeFilingAdapter(
        portals.pje(portal),
        lambda _: nullcontext(server.session()),
        StoredArtifacts(artifacts),
        sleep=lambda _: None,
        fresh_sessions=fresh,
    )
    adapter.delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [draft.id]
    _, proof = server.sessions
    assert proof.filter == ("", masked_cpf(AUTHOR_CPF))


def test_trf5_still_requires_an_error_page_after_a_complete_search(server, artifacts, caplog):
    server.removed_draft_shell = True
    [draft] = listed_drafts(server, 1)
    with caplog.at_level(logging.INFO), pytest.raises(PortalError, match="não confirmou"):
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert "DeleteUnconfirmed" in caplog.text
    assert server.removed == [draft.id]


@pytest.mark.parametrize("keeps_subjects", [False, True])
def test_a_deleted_shell_with_subjects_needs_an_explicit_profile_rule(artifacts, keeps_subjects):
    portal = portals.pje("trf1-1g")
    server = make_server(portal)
    [draft] = listed_drafts(server, 1)

    def fresh(_):
        proof = server.session()
        original_get = proof.get
        shell = (
            '<div id="assunto_shifted"><table id="l_processoAssuntoListList">'
            "<tr><td></td><td>12345</td><td>Assunto fictício</td></tr></table></div>"
        )

        def get(url, **kwargs):
            if url.startswith(portal.url("Processo/update.seam")):
                return proof._reply(url, shell)
            return original_get(url, **kwargs)

        proof.get = get
        return nullcontext(proof)

    adapter = PjeFilingAdapter(
        portal,
        lambda _: nullcontext(server.session()),
        StoredArtifacts(artifacts),
        fresh_sessions=fresh,
        profile=replace(profile_for(portal.key), deletion_shell_keeps_subjects=keeps_subjects),
    )
    if keeps_subjects:
        adapter.delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
        assert server.sessions[-1].filter == ("", masked_cpf(AUTHOR_CPF))
    else:
        with pytest.raises(PortalError, match="não confirmou"):
            adapter.delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [draft.id]


@pytest.mark.parametrize("draft_visible_in", ["editor", "editor tabs", "first search", "second search"])
def test_trf1_refuses_confirmation_if_the_editor_or_a_search_still_shows_the_draft(artifacts, caplog, draft_visible_in):
    portal = portals.pje("trf1-1g")
    server = make_server(portal)
    [draft] = listed_drafts(server, 1)
    server.remove_noop = True
    if draft_visible_in != "first search":

        def hide_it():
            server.pending_row_override = lambda listed, row: "" if listed.id == draft.id else row

        server.after_remove = hide_it

    def fresh(_):
        if draft_visible_in == "second search":
            server.removed.append(draft.id)  # the link shows a shell while Não Protocolados lists the draft again
            server.removed_draft_shell = True
            server.pending_row_override = None
        proof = server.session()
        if draft_visible_in == "editor tabs":
            # The editor still shows the draft's number: the draft is there, whatever the search says.
            proof._draft_page = lambda: f'<table id="tabPartes_shifted"><tr><td>Processo {draft.id}</td></tr></table>'
        return nullcontext(proof)

    adapter = PjeFilingAdapter(
        portal,
        lambda _: nullcontext(server.session()),
        StoredArtifacts(artifacts),
        sleep=lambda _: None,
        fresh_sessions=fresh,
    )
    with caplog.at_level(logging.INFO), pytest.raises(PortalError, match="não confirmou"):
        adapter.delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert "DeleteUnconfirmed" in caplog.text
    assert draft.id in server.drafts
    if draft_visible_in == "first search":
        assert len(server.sessions) == 1
    else:
        _, proof = server.sessions
        assert (proof.filter == ("", masked_cpf(AUTHOR_CPF))) == (draft_visible_in == "second search")


# -- 2. a draft is created only in a new session, and its page taken only in that conversation ---------------------


def test_c2_without_a_new_session_no_draft_is_created(server, artifacts, store):
    runner = runner_for(store, adapter_for(server, artifacts, fresh=False))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "needs_human" and server.created == 0
    runner.shutdown()


@pytest.mark.parametrize("touched", [False, True], ids=["not-fresh", "fresh-but-a-draft-was-opened"])
def test_c2_incluir_is_refused_before_the_reservation_in_a_used_conversation(server, artifacts, touched):
    [other] = listed_drafts(server, 1)
    t = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None, fresh=touched)
    if touched:
        PendingStep(t).search(cpf=AUTHOR_CPF)  # Não Protocolados opened in this conversation
    reserve, bind = mock.Mock(), mock.Mock()
    plan = adapter_for(server, artifacts).plan(make_spec(artifacts))
    with pytest.raises(RuntimeError):
        ClassificationStep(t).create(plan.classification, reserve=reserve, bind=bind)
    reserve.assert_not_called() and bind.assert_not_called()
    assert server.created == 1 and other.id in server.drafts


# -- 3. the producer's descriptions are the ones the consumer accepts: see tests/workflows ---------------------------


# -- 4. dedicated logins by the configured method (more in test_pje_filing_single_login) -------------------------


def test_h4_a_cli_resume_by_the_locator_does_not_wait_for_its_own_pooled_session(
    server, artifacts, run_dir, monkeypatch
):
    pool = SessionPool(
        login=lambda portal: server.session(),
        refresh=lambda portal, session: session,
        close=lambda session: None,
        revalidate_after=-1,
        session_wait=0.2,
    )
    monkeypatch.setattr(run_module, "logins", pool)
    server.fault("act:r_subject_search", "drop_before")  # stops before the author: resumed by the locator
    payload, checkpoint = str(run_dir / "pedido.json"), str(run_dir / "checkpoint.json")
    with pytest.raises(JurisyncError):
        run_stage("create-fill", request_path=payload, checkpoint_path=checkpoint)
    result = run_stage("fill", request_path=payload, checkpoint_path=checkpoint)
    assert "verify" in result["completed"] and server.created == 1


# -- 5. the A4J redirect is taken from Incluir alone, and only whole ------------------------------------------------


def answer(html, headers=None, url="https://pje1g.trf5.jus.br/pje/Processo/update.seam"):
    return SimpleNamespace(
        status_code=200,
        url=url,
        content=f"<html><body>{html}</body></html>".encode("iso-8859-1"),
        text=html,
        headers={"Content-Type": "text/html; charset=ISO-8859-1", **(headers or {})},
    )


def transport_answering(response):
    session = SimpleNamespace(post=lambda *args, **kwargs: response, get=lambda *args, **kwargs: response)
    t = PjeTransport(TRF5, session, sleep=lambda seconds: None)
    t.state = "s1"
    return t


def test_h5_a_redirect_header_on_another_action_is_refused():
    target = "https://pje1g.trf5.jus.br/pje/Processo/update.seam?idProcesso=9001&id=9001"
    t = transport_answering(answer("<p>ok</p>", {"Ajax-Response": "redirect", "Location": target}))
    with pytest.raises(RuntimeError):
        t.post(t.update_url, {"tabPartes": "tabPartes"}, read=True)


def test_h5_an_error_page_named_in_a_200_body_is_refused():
    t = transport_answering(answer('<script>location="/pje/errorUnexpected.seam"</script>'))
    with pytest.raises(RuntimeError):
        t.post(t.update_url, {"tabPartes": "tabPartes"}, read=True)


@pytest.mark.parametrize(
    ("header", "extra"),
    [
        (lambda location: location.replace("9001", "9002"), ""),  # the header names another draft than the meta
        (lambda location: "https://pje1g.trf5.jus.br/pje/error.seam", ""),
        (None, '<form id="loginform"></form>'),  # a login page behind the redirect
    ],
    ids=["header-and-meta-disagree", "error-page", "login-page"],
)
def test_h5_incluir_is_taken_only_when_header_and_meta_name_the_same_draft_page(
    server, artifacts, store, header, extra
):
    server.incluir_header = header
    server.incluir_body_extra = extra
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state in ("creation_ambiguous", "preparing_failed") and status.remote_draft_id is None
    runner.shutdown()


# -- 6. no text, no raw traceback --------------------------------------------------------------------------------


def test_h6_a_background_failure_never_logs_its_text_or_traceback(tmp_path, monkeypatch, caplog):
    from jurisync.connectors.pje import server as pje_server

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(pje_server, "draft_paths", lambda run_id: (tmp_path / "p.json", tmp_path / "c.json"))
    monkeypatch.setattr(pje_server.filing, "preflight", lambda *args: "trf5-1g")
    monkeypatch.setattr(pje_server, "sessions", mock.MagicMock())
    failing = mock.Mock(side_effect=PermissionError("cannot read laudo-fulana.pdf"))
    monkeypatch.setattr(pje_server.filing, "run_stage", failing)
    pje_server._fill_job("run1", "fill")
    failing.assert_called_once()
    error = pje_server.fill_errors.pop(("", "run1"))
    assert error.startswith("[unexpected]") and "laudo" not in error
    assert "laudo" not in caplog.text and "Traceback" not in caplog.text


# -- 7. roles and grids ---------------------------------------------------------------------------------------------


def test_h7_a_passive_body_in_another_role_is_not_the_reviewed_one(server, artifacts, store):
    server.passive_role = "ASSISTENTE"
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state in ("needs_human", "preparing_failed") and status.state != "ready"
    runner.shutdown()


def test_h7_the_author_row_must_show_the_reviewed_role(server, artifacts, store):
    runner = runner_for(store, adapter_for(server, artifacts))
    spec = make_spec(artifacts)
    status = run_to_end(runner, spec)
    assert status.state == "ready", status.issue
    draft = server.drafts[status.remote_draft_id]
    draft.active[0]["role"] = "REQUERENTE"  # another author role than the reviewed AUTOR
    adapter = adapter_for(server, artifacts)
    with adapter.transport() as t:
        found = adapter.inspect(adapter.plan(spec), t, PendingStep(t).draft(draft.id, cpf=AUTHOR_CPF, name=None), None)
    assert found.parties != "verified"
    runner.shutdown()


def test_h7_a_missing_grid_is_empty_only_with_evidence():
    assert PartiesStep.grid("<div>nada</div>", ACTIVE).complete is False  # no panel at all
    assert party_grid('<div id="x"><p>carregando</p></div>', "x").complete is False
    assert party_grid('<div id="x"><span>Nenhum registro encontrado</span></div>', "x").complete is True
    assert priority_labels('<form id="formAddPrioridadeProcesso"></form>') == ([], False)


def test_h7_the_upload_area_must_match_the_saved_supporting_documents(server, artifacts, store):
    server.hide_saved_upload_rows = True  # a saved PDF without its row: a state this client does not know
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "preparing_failed"
    registered = [action for action in server.writes() if action.startswith("act:w_register_rows")]
    assert len(registered) == 1  # the first supporting PDF only; nothing after the mismatch
    runner.shutdown()


# -- 8. the local stages' outputs -----------------------------------------------------------------------------------


def test_h8_create_answers_the_draft_link_again(server, run_dir):
    payload, checkpoint = str(run_dir / "pedido.json"), str(run_dir / "checkpoint.json")
    result = run_stage("create", request_path=payload, checkpoint_path=checkpoint, session=server.session())
    saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert result["draftUrl"] == saved["draftUrl"] and result["stage"] == "created" and result["draftId"]


def test_h8_a_draft_link_too_long_is_left_out_and_said_so():
    item = run_module._pending_item("9001", "https://pje1g.trf5.jus.br/pje/Processo/update.seam?x=" + "a" * 3000, "s")
    assert item["draftUrl"] is None and item["draftUrlTooLong"] is True


def test_h8_subject_options_without_payload_and_a_link_without_token_is_refused_plainly(server, run_dir):
    payload, checkpoint = str(run_dir / "pedido.json"), str(run_dir / "checkpoint.json")
    server.location_without_token = True
    run_stage("create", request_path=payload, checkpoint_path=checkpoint, session=server.session())
    with pytest.raises(ValueError, match="needs the run's request"):
        run_stage("subject-options", checkpoint_path=checkpoint, search="Benefício", session=server.session())


# -- public bodies: a lookup read whole -------------------------------------------------------------------------------


def paged_bodies(server):
    server.body_page_size = 1
    server.bodies = [("INSTITUTO FICTÍCIO DE ARQUIVO", "44555666000100"), INSS, *server.bodies[1:]]


def test_b_a_body_on_the_second_result_page_is_found_by_the_lookups_own_slider(server, artifacts, store):
    paged_bodies(server)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "ready", status.issue
    runner.shutdown()


def test_b_a_cnpj_listed_twice_across_pages_is_refused(server, artifacts, store):
    paged_bodies(server)
    server.bodies.insert(2, ("INSTITUTO FICTÍCIO DE SEGURO (DUPLICADO)", INSS[1]))
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state != "ready" and not any(a.startswith("act:w_body_insert") for a in server.writes())
    runner.shutdown()


def test_b_an_unreadable_result_row_leaves_the_lookup_inconclusive(server, artifacts, store):
    server.body_result_extra = '<tr class="rich-table-row"><td>linha ilegível</td></tr>'
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert (status.state, status.issue.code, status.issue.retryable) == (
        "preparing_failed",
        "portal_unavailable",
        True,
    )
    runner.shutdown()


def test_b_a_selection_showing_another_cnpj_is_not_inserted(server, artifacts, store):
    server.body_selection_shows = lambda cnpj: "22333444000100"
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state != "ready" and not any(a.startswith("act:w_body_insert") for a in server.writes())
    runner.shutdown()


# -- addendum: a status without a manifest -----------------------------------------------------------------------------


def test_status_without_a_manifest_reports_the_documents_area_as_inconclusive():
    found = SimpleNamespace(
        listed="verified",
        status="verified",
        match=None,
        origin=None,
        areas={
            "listed": "verified",
            "classification": "verified",
            "subjects": "verified",
            "parties": "verified",
            "characteristics": "verified",
            "documents": "verified",
        },
    )
    check = pje_check(found, None, documents_expected=True)  # type: ignore[arg-type]
    assert check["documents"] == {"checked": False} and check["areas"]["documents"] == "inconclusive"
    assert check["verified"] is False


def test_resume_by_the_cpf_still_reaches_ready(server, artifacts, store):
    server.fault("act:w_char_save", "drop_before")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert resume(runner, spec, failed.job_id).state == "ready" and server.created == 1
    runner.shutdown()


def test_an_adapter_without_fresh_sessions_still_resumes_by_the_cpf(server, artifacts, store):
    server.fault("act:w_char_save", "drop_before")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    runner.shutdown()
    plain = PjeFilingAdapter(
        TRF5, lambda _: nullcontext(server.session()), StoredArtifacts(artifacts), sleep=lambda seconds: None
    )
    second = runner_for(store, plain)
    assert resume(second, spec, failed.job_id).state == "ready"
    second.shutdown()
    assert INSS[1] in {body["cnpj"] for body in server.drafts[failed.remote_draft_id].passive}


# -- the live lookup answers without a <form> (TRF5, 12/2026) --------------------------------------------------------


LOOKUP = "preCadastroPessoaFisicaForm"


def lookup_answer():
    from pathlib import Path

    return (Path(__file__).parent / "fixtures" / "filing_trf5" / "orgao-publico-busca.html").read_text(encoding="utf-8")


def test_live_lookup_answer_without_a_form_is_read_in_its_region():
    from jurisync.connectors.pje import jsf
    from jurisync.connectors.pje.filing.parties import merged, region, row_of

    html = lookup_answer()
    step = PartiesStep.__new__(PartiesStep)
    grid, rows, unreadable, slider = step._results(html, LOOKUP)
    assert grid == f"{LOOKUP}:orgaoPublicoList" and unreadable == 0
    assert rows == [("00000000000100", 0), ("00000000000200", 1)]
    assert slider is not None and (slider.page, slider.pages, slider.field) == (1, 2, f"{LOOKUP}:j_id3118")
    assert jsf.ajax_event({"onchange": slider.onchange}) == (
        f"{LOOKUP}:j_id3051",
        {f"{LOOKUP}:j_id3119": f"{LOOKUP}:j_id3119", "ajaxSingle": f"{LOOKUP}:j_id3118"},
    )
    row = row_of(region(html, LOOKUP), grid, 1)
    assert row is not None and len(row.find_all("a", onclick=True)) == 1  # the link inside radionButtonOrgao
    posted = merged({f"{LOOKUP}:tipoPessoa": "J"}, html, LOOKUP)
    assert posted[f"{LOOKUP}:tipoPessoa"] == "J" and posted[f"{LOOKUP}:_nomePJ"] == "instituto"


def test_live_a_lookup_answered_without_a_form_reaches_ready(server, artifacts, store):
    paged_bodies(server)  # the fake answers the lookup, its pages and the selection as TRF5: no <form>
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "ready", status.issue
    assert [body["cnpj"] for body in server.drafts[status.remote_draft_id].passive] == [INSS[1]]
    runner.shutdown()


def test_live_a_listed_body_without_a_cnpj_is_skipped_not_unreadable(server, artifacts, store):
    # TRF5 (live run, 12/2026): the "inss" lookup lists, on its second page, a body registered without a CNPJ.
    paged_bodies(server)
    server.body_result_extra = (
        '<tr class="rich-table-row"><td class="rich-table-cell" id="{grid}:9:j_id3054">'
        '<img src="/pje/img/jbpm/radio-button-uncheck_16x16.png"/></td>'
        '<td class="rich-table-cell" id="{grid}:9:c1">ÓRGÃO FICTÍCIO SEM CNPJ</td></tr>'
    )
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "ready", status.issue
    assert [body["cnpj"] for body in server.drafts[status.remote_draft_id].passive] == [INSS[1]]
    runner.shutdown()


def test_live_the_selection_is_proven_by_the_marked_row_only(server, artifacts, store):
    # TRF5 (live run, 12/2026): the selection answer repeats the rows; only the chosen one has the checked radio icon.
    from jurisync.connectors.pje.filing.parties import selection_shows

    grid = "f:orgaoPublicoList"

    def row(at, icon, cnpj):
        return (
            f'<tr class="rich-table-row"><td id="{grid}:{at}:a"><img src="/pje/img/jbpm/{icon}_16x16.png"/></td>'
            f'<td id="{grid}:{at}:b">{cnpj}</td></tr>'
        )

    def answer(*rows):
        return f'<div id="f:x"><table id="{grid}"><tbody>{"".join(rows)}</tbody></table></div>'

    digits = INSS[1]  # the fictitious body's CNPJ (sintético, DV inválido), shown masked as PJe shows it
    other, inss = "00.000.000/0000-01", f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"
    good = answer(row(0, "radio-button-uncheck", other), row(1, "radio-button", inss))
    assert selection_shows(good, "f", grid, 1, digits)
    assert not selection_shows(good, "f", grid, 0, digits)  # another row is the marked one
    two = answer(row(0, "radio-button", other), row(1, "radio-button", inss))
    assert not selection_shows(two, "f", grid, 1, digits)
    unmarked = answer(row(0, "radio-button-uncheck", other), row(1, "radio-button-uncheck", inss))
    assert not selection_shows(unmarked, "f", grid, 1, digits)


def test_diagnostics_keep_the_inconclusive_answer_sanitized(server, artifacts, store, monkeypatch, tmp_path):
    from jurisync.connectors.pje.filing import diagnostics

    monkeypatch.setenv(diagnostics.ENV, "1")
    monkeypatch.setenv(diagnostics.ENV + "_DIR", str(tmp_path / "kept"))
    server.body_result_extra = '<tr class="rich-table-row"><td>FULANA INVENTADA 1234567</td></tr>'
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    runner.shutdown()
    assert status.issue.code == "portal_unavailable"
    [kept] = list((tmp_path / "kept").iterdir())
    text = kept.read_text(encoding="utf-8")
    assert "orgaoPublicoList" in text and "rich-table" in text  # the structure stays
    assert "FULANA" not in text and "INVENTADA" not in text and "1234567" not in text and "0000000" in text
    assert "javax.faces.ViewState" not in text


def test_without_the_mode_no_answer_is_kept(server, artifacts, store, monkeypatch, tmp_path):
    from jurisync.connectors.pje.filing import diagnostics

    monkeypatch.delenv(diagnostics.ENV, raising=False)
    monkeypatch.setenv(diagnostics.ENV + "_DIR", str(tmp_path / "kept"))
    server.body_result_extra = '<tr class="rich-table-row"><td>linha</td></tr>'
    runner = runner_for(store, adapter_for(server, artifacts))
    run_to_end(runner, make_spec(artifacts))
    runner.shutdown()
    assert not (tmp_path / "kept").exists()
