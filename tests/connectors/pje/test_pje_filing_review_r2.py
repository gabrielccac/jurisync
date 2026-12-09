"""One test per item of the second review round (Astra 6.2) of c78eef29, each failing there.

Principle of this round: what depends on PJe behaviour not yet proven live fails closed. Every person, CPF, CNPJ,
file and draft here is invented.
"""

import json
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

import pytest

from jurisync.connectors.pje.filing import PjeFilingAdapter, StoredArtifacts, run_stage
from jurisync.connectors.pje.filing.manifest import DocumentManifest, ListedDocument, Listing, ManifestItem, _same_text
from jurisync.connectors.pje.filing.parsing import party_grid, priority_labels
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.plan import from_spec
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.errors import NotSupported, PortalError
from jurisync.core.filing import FilingAddress, FilingRejected, FilingRepresentative
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    INSS,
    TRF5,
    adapter_for,
    make_server,
    make_spec,
    run_to_end,
    runner_for,
)

FIXTURES = Path(__file__).parent / "fixtures" / "filing_trf5"


def drafts_of_the_author(server, count):
    drafts = []
    for _ in range(count):
        draft = server.new_draft()
        draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})
        draft.passive.append({"name": INSS[0], "cnpj": INSS[1]})
        drafts.append(draft)
    return drafts


def transport(server):
    return PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)


def foreign(server, count):
    for _ in range(count):
        draft = server.new_draft()
        draft.active.append({"kind": "author", "name": "OUTRA PESSOA", "cpf": "22233344405", "address": None})


# -- 1. completeness on positive evidence; a fresh ViewState for the Remover ---------------------------------------


def test_r2_1_rows_missing_from_pages_one_and_two_leave_the_deletion_uncertain(server, artifacts):
    drafts = drafts_of_the_author(server, 42)  # 3 pages of 20, the last with 2 rows
    target = drafts[40]
    server.remove_noop = True
    hidden = {drafts[0].id, drafts[20].id, target.id}

    def omit_after_the_remover():
        server.pending_row_override = lambda listed, row: "" if listed.id in hidden else row

    server.after_remove = omit_after_the_remover
    with pytest.raises(PortalError) as raised:
        adapter_for(server, artifacts).delete(target.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert not isinstance(raised.value, FilingRejected)  # the Remover went: the outcome is uncertain
    assert target.id in server.drafts


def test_r2_1_a_first_answer_that_is_not_page_one_is_partial(server):
    drafts_of_the_author(server, 41)
    server.first_page_shown = 2
    assert not PendingStep(transport(server)).search(cpf=AUTHOR_CPF).complete


def test_r2_1_a_full_page_without_a_slider_is_partial(server):
    drafts_of_the_author(server, 25)
    server.hide_slider = True  # 20 rows and no slider: a second page could exist unannounced
    found = PendingStep(transport(server)).search(cpf=AUTHOR_CPF)
    assert not found.complete and found.total is None


def test_r2_1_the_remover_needs_the_viewstate_of_the_fresh_answer(server, artifacts):
    [draft] = drafts_of_the_author(server, 1)
    server.stateless_pending = True
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.remove_posts == [] and server.removed == []


# -- 2. the locator: its shape, and a session with no draft selected ----------------------------------------------


def failed_before_the_author(server, artifacts, store, adapter):
    server.fault("act:r_subject_search", "drop_before")
    runner = runner_for(store, adapter)
    spec = make_spec(artifacts)
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed" and failed.progress.completed_phases == ("create_draft",)
    return spec, runner, failed


def test_r2_2_a_locator_is_not_followed_in_a_session_that_may_show_another_draft(server, artifacts, store):
    other = server.new_draft()
    other.classification = {"area": "DIREITO PREVIDENCIÁRIO", "jurisdiction": "Cidade Fictícia",
                            "judicialClass": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)"}  # fmt: skip

    def dirty_session(_):
        session = server.session()
        session.draft_id = other.id  # another draft already selected in this conversation
        return nullcontext(session)

    adapter = PjeFilingAdapter(TRF5, dirty_session, StoredArtifacts(artifacts), sleep=lambda seconds: None)
    spec, runner, failed = failed_before_the_author(server, artifacts, store, adapter)
    writes = len(server.writes())
    runner.start_or_resume(spec.tenant, failed.job_id)
    assert runner.wait(failed.job_id, 30)
    status = runner.status(spec.tenant, failed.job_id)
    assert (status.state, status.issue.code) == ("needs_human", "filing_needs_human")
    assert len(server.writes()) == writes and server.created == 2
    runner.shutdown()


def test_r2_2_a_creation_link_without_a_token_is_not_kept_as_the_locator(server, artifacts, store):
    server.location_without_token = True
    server.fault("act:r_subject_search", "drop_before")
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, make_spec(artifacts))
    assert store.require_job("office-test", failed.job_id).remote_draft_locator is None
    runner.start_or_resume("office-test", failed.job_id)
    assert runner.wait(failed.job_id, 30)
    status = runner.status("office-test", failed.job_id)
    assert status.state == "needs_human" and server.created == 1
    runner.shutdown()


# -- 3. find needs a complete search, even when the row is in it ----------------------------------------------------


def test_r2_3_find_refuses_a_partial_search_that_holds_the_row(server):
    [draft] = drafts_of_the_author(server, 1)
    server.pending_extra_rows = "<tr><td>linha ilegível</td><td>?</td></tr>"
    with pytest.raises(Inconclusive):
        PendingStep(transport(server)).find(draft.id, cpf=AUTHOR_CPF, name=AUTHOR)


# -- 4. only the filtered answer is read, and only once it proves its filter ---------------------------------------


def test_r2_4_a_search_answered_with_the_unfiltered_listing_is_refused(server):
    drafts_of_the_author(server, 2)
    foreign(server, 5)
    server.filter_ignored = True
    with pytest.raises(Inconclusive):
        PendingStep(transport(server)).search(cpf=AUTHOR_CPF)


def test_r2_4_the_get_listing_is_never_handed_to_the_grid_parser(server):
    from jurisync.connectors.pje.filing import pending

    drafts_of_the_author(server, 2)
    foreign(server, 5)
    seen = []
    original = pending.pending_page
    with mock.patch.object(
        pending, "pending_page", side_effect=lambda html, path: seen.append(html) or original(html, path)
    ):
        PendingStep(transport(server)).search(cpf=AUTHOR_CPF)
    assert seen and not any("OUTRA PESSOA" in html for html in seen)


# -- 5. totals of the party and priority grids; the address complement ----------------------------------------------


def test_r2_5_a_party_or_priority_grid_announcing_more_rows_than_shown_is_partial():
    parties = (
        (FIXTURES / "partes.html")
        .read_text(encoding="utf-8")
        .replace(
            '<tbody><tr class="rich-table-row rich-table-firstrow"><td class="rich-table-cell table-toolbar"><table><tr><td>Nome da parte</td></tr></table></td><td class="rich-table-cell">ENTE',
            '<tfoot><tr><td>2 resultados encontrados</td></tr></tfoot><tbody><tr class="rich-table-row rich-table-firstrow"><td class="rich-table-cell table-toolbar"><table><tr><td>Nome da parte</td></tr></table></td><td class="rich-table-cell">ENTE',
        )
    )
    grid = party_grid(parties, "poloPassivoDatalistDiv")
    assert grid is not None and not grid.complete
    priorities = (
        (FIXTURES / "prioridades.html")
        .read_text(encoding="utf-8")
        .replace("</tbody></table>", "</tbody><tfoot><tr><td>2 resultados encontrados</td></tr></tfoot></table>")
    )
    assert priority_labels(priorities) == (["Juízo 100% Digital"], False)


def test_r2_5_an_address_complement_that_cannot_be_checked_is_refused_before_the_draft(artifacts):
    spec = make_spec(artifacts)
    author = spec.parties[0].model_copy(
        update={"address": FilingAddress(cep="50000-000", numero="10", complemento="Apto 2")}
    )
    with pytest.raises(NotSupported):
        from_spec(spec.model_copy(update={"parties": (author, *spec.parties[1:])}))


# -- 6. one PDF at a time, only after a prefix of the reviewed order ------------------------------------------------


def test_r2_6_a_save_that_silently_kept_nothing_is_seen_before_the_next_pdf(server, artifacts, store):
    server.silent_unsaved_rows = ["Laudo"]  # 200, no message, not saved
    status = run_to_end(runner_for(store, adapter_for(server, artifacts)), make_spec(artifacts))
    assert status.state == "ready", status.issue
    documents = server.drafts[status.remote_draft_id].documents
    assert [doc["description"] for doc in documents] == ["Petição inicial", "Anexo 1", "Anexo 2"]


def test_r2_6_documents_that_are_not_a_prefix_of_the_reviewed_order_stop_before_any_write(server, artifacts, store):
    spec = make_spec(artifacts)
    adapter = adapter_for(server, artifacts)
    manifest = adapter.manifest(adapter.plan(spec))
    server.fault("act:w_main_meta", "drop_before", times=3)  # the documents phase stops; the rest is done
    runner = runner_for(store, adapter)
    failed = run_to_end(runner, spec)
    draft = server.drafts[failed.remote_draft_id]
    for item in (manifest.items[0], manifest.items[2]):  # the main petition and doc-03, without doc-02
        draft.documents.append(
            {"name": item.upload_name, "type": item.doc_type, "description": item.description, "content": b"%PDF-1"}
        )
    writes = len(server.writes())
    runner.start_or_resume(spec.tenant, failed.job_id)
    assert runner.wait(failed.job_id, 30)
    status = runner.status(spec.tenant, failed.job_id)
    assert status.state == "needs_human"
    assert [w for w in server.writes()[writes:] if "row" in w or "main" in w or "register" in w] == []
    runner.shutdown()


# -- 7. what the adapter does not prepare is refused before the draft exists -----------------------------------------


@pytest.mark.parametrize("change", ["passive_role", "passive_representative", "body_address"])
def test_r2_7_parties_the_adapter_cannot_prepare_are_refused(artifacts, change):
    spec = make_spec(artifacts)
    passive = spec.parties[1]
    if change == "passive_role":
        passive = passive.model_copy(update={"role": "INTERESSADO"})
    elif change == "passive_representative":
        rep = FilingRepresentative(name="Procurador Fictício", cpf="00000000000", oab_number="1", oab_state="PE")
        passive = passive.model_copy(update={"representatives": (rep,)})
    else:
        passive = passive.model_copy(update={"address": FilingAddress(cep="50000-000", numero="1")})
    with pytest.raises(NotSupported):
        from_spec(spec.model_copy(update={"parties": (spec.parties[0], passive, *spec.parties[2:])}))


# -- medium items -----------------------------------------------------------------------------------------------


def test_r2_m_a_draft_reference_never_shows_its_link():
    ref = DraftRef("4100", "https://pje1g.trf5.jus.br/pje/Processo/update.seam?idProcesso=4100&ca=abc123", True)
    assert "ca=" not in repr(ref) and "abc123" not in repr(ref)


def test_r2_m_a_background_failure_keeps_a_fixed_line_not_the_exceptions_text(tmp_path, monkeypatch):
    from jurisync.connectors.pje import server as pje_server

    monkeypatch.setenv("JURISYNC_FILING_DIR", str(tmp_path))
    run = tmp_path / "run1"
    run.mkdir()
    (run / "payload.json").write_text(json.dumps({"portal": "trf5-1g"}), encoding="utf-8")
    monkeypatch.setattr(pje_server, "sessions", mock.MagicMock())
    monkeypatch.setattr(
        pje_server.filing, "run_stage", mock.Mock(side_effect=PermissionError("cannot read laudo-fulana.pdf"))
    )
    pje_server._fill_job("run1", "fill")
    error = pje_server.fill_errors[("", "run1")]
    pje_server.fill_errors.clear()
    assert error.startswith("[unexpected]") and "laudo" not in error


def test_r2_m_document_states_keep_a_closed_vocabulary():
    from jurisync.connectors.pje.filing.local import migrate

    migrated = migrate({"documentStates": {"doc-01": {"state": "Fulana da Silva"}, "doc-02": {"state": "verified"}}})
    assert migrated["documentStates"] == {"doc-02": {"state": "verified"}}


def test_r2_m_the_local_cache_keeps_the_reviewed_name(tmp_path):
    from jurisync.connectors.pje.filing.local import LocalArtifacts
    from tests.connectors.pje.filing_support import pdf

    content = pdf("same")
    first, second = tmp_path / "laudo antigo.pdf", tmp_path / "laudo novo.pdf"
    first.write_bytes(content)
    second.write_bytes(content)
    local = LocalArtifacts(tmp_path / "artifacts", "office-test")
    one, two = local.put(first), local.put(second)
    assert local.store.stat("office-test", two.artifact_id).name == "laudo novo.pdf"
    assert one.artifact_id != two.artifact_id


def test_r2_m_a_shorter_description_needs_a_sign_that_it_was_cut():
    full = "Documento comprobatório de residência rural"
    assert not _same_text("Documento comprobatório de resid", full)
    assert _same_text("Documento comprobatório de resid...", full)


def test_r2_m_a_checkpoint_from_before_the_manifest_still_reads_the_author_and_says_documents_are_unchecked(run_dir):
    server = make_server()
    payload, checkpoint = str(run_dir / "payload.json"), str(run_dir / "checkpoint.json")
    run_stage("create-fill", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
    saved.pop("manifest")
    (run_dir / "checkpoint.json").write_text(json.dumps(saved), encoding="utf-8")
    found = run_stage("pending", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert found["inNaoProtocolados"] is True
    status = run_stage("status-check", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert status["pje"]["documents"] == {"checked": False} and status["pje"]["verified"] is False


def test_r2_m_one_huge_row_still_fits_the_answer(server):
    from jurisync.connectors.pje.filing.run import search_pending

    draft = server.new_draft()
    draft.active.append({"kind": "author", "name": "FULANA " + "X" * 100_000, "cpf": AUTHOR_CPF, "address": None})
    answer = search_pending(transport(server), None, AUTHOR_CPF)
    assert len(json.dumps(answer)) <= 60_000
    assert answer["drafts"][0]["summaryTruncated"] is True


def test_r2_m_classification_options_keep_the_payloads_key(run_dir):
    server = make_server()
    options = run_stage("classification", payload_path=str(run_dir / "payload.json"), session=server.session())
    assert {"area", "jurisdiction", "judicialClass", "classOptions"} <= set(options)


def test_r2_m_a_write_tool_refuses_another_portal_before_any_login(tmp_path, monkeypatch):
    from jurisync.connectors.pje import server as pje_server

    monkeypatch.setenv("JURISYNC_FILING_DIR", str(tmp_path))
    monkeypatch.setenv("PJE_ALLOW_DRAFT_WRITES", "true")
    run = tmp_path / "run1"
    run.mkdir()
    payload = {"portal": "trf1-1g", "classification": {"area": "A", "jurisdiction": "J", "judicialClass": "C"},
               "subject": {"search": "s", "code": "1", "name": "S"}, "authorCpf": AUTHOR_CPF, "author": {"name": AUTHOR}}  # fmt: skip
    (run / "payload.json").write_text(json.dumps(payload), encoding="utf-8")
    sessions = mock.MagicMock()
    monkeypatch.setattr(pje_server, "sessions", sessions)
    tool = pje_server.create_server()._tool_manager.get_tool("pje_fill_draft")
    with pytest.raises(Exception, match="TRF5"):
        tool.fn("run1", "subject")
    assert not sessions.session.called and not sessions.run.called


def test_r2_m_the_search_tool_answers_in_the_list_envelope(monkeypatch):
    from jurisync.connectors.pje import server as pje_server

    fake = make_server()
    drafts_of_the_author(fake, 2)

    class Pool:
        def run(self, portal, read):
            return read(fake.session())

    monkeypatch.setattr(pje_server, "sessions", Pool())
    tool = pje_server.create_server()._tool_manager.get_tool("pje_search_pending_drafts")
    answer = tool.fn(cpf=AUTHOR_CPF)["result"]
    assert set(answer) == {"drafts", "returned", "total", "next", "complete"}
    assert answer["returned"] == 2 and answer["complete"] is True and answer["next"] is None


def test_r2_m_the_status_counts_every_listed_row():
    item = ManifestItem(1, "main", "T", "D", "", "a" * 64, 10, 1, "x.pdf", b"")
    match = DocumentManifest((item,)).match(Listing((ListedDocument("x.pdf", "T", "D"),) * 2, True))
    assert match.listed == 2 and match.states[1] == "duplicate"
