"""PjeFilingAdapter against an offline PJe (``pje_draft_fake``), run by the filing core's runner.

Every person, CPF, CNPJ, file and draft here is invented.
"""

import json
import logging
from dataclasses import replace

import pytest

from jurisync.connectors.pje.filing import PjeFilingAdapter, StoredArtifacts
from jurisync.connectors.pje.filing.profiles import TRF5_1G
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    HOMONYM_CPF,
    INSS,
    TENANT,
    TRF5,
    Context,
    adapter_for,
    assert_no_personal_data,
    bound_transport,
    draft_link,
    make_server,
    make_spec,
    ready_draft,
    resume,
    run_to_end,
    runner_for,
)
from tests.connectors.pje.pje_draft_fake import FakeSession, Person, a4j, cpf_text


def test_the_runner_prepares_a_complete_draft_end_to_end(server, artifacts, store, caplog):
    caplog.set_level(logging.DEBUG)
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert status.issue is None, status.issue
    assert status.state == "ready"
    assert status.next_action.action == "manual_protocol_in_portal"
    assert server.created == 1 and server.stale == 0
    draft = server.drafts[status.remote_draft_id]
    assert draft.subjects == ["11946"]
    assert [party["kind"] for party in draft.active] == ["author", "attorney"]
    assert draft.passive == [{"name": INSS[0], "cnpj": INSS[1], "role": "RÉU"}]
    assert draft.others[0]["role"] == "FISCAL DA LEI"
    assert (draft.legal_aid, draft.claim, draft.priorities) == ("true", "5.000,00", ["Juízo 100% Digital"])
    assert [doc["type"] for doc in draft.documents] == ["Petição inicial", "Documento Comprobatório", "Procuração"]
    assert [doc.get("number") for doc in draft.documents[1:]] == ["1/1", ""]
    assert server.people[AUTHOR_CPF].addresses == [{"cep": "50000-000", "numero": "10"}]
    codes = [event.code for event in status.events]
    assert "hash_unverifiable" in codes and codes[-1] == "ready"
    assert_no_personal_data(caplog, status, store.audit(spec.tenant, status.job_id))
    runner.shutdown()


# -- transport -----------------------------------------------------------------------------------------------------


def test_the_fake_portal_refuses_an_old_viewstate_and_the_transport_always_sends_the_last(server):
    from jurisync.connectors.pje.filing import PjeTransport

    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    transport.get(transport.register_url)
    old = transport.state
    fields = {"processoTrfForm": "processoTrfForm"}
    transport.ajax(transport.register_url, fields, "_viewRoot", {"act:r_combo:x": "act:r_combo:x"}, read=True)
    assert transport.state != old and server.stale == 0
    transport.state = old
    with pytest.raises(RuntimeError, match="HTTP 500"):
        transport.ajax(transport.register_url, fields, "_viewRoot", {"act:r_combo:x": "act:r_combo:x"}, read=True)
    assert server.stale == 1


def test_a_verification_cannot_write_and_a_write_needs_the_bound_draft_open(server, artifacts):
    from jurisync.connectors.pje.filing.transport import DraftMismatch, ReadOnlyViolation

    draft = server.new_draft()
    adapter, transport = bound_transport(server, artifacts, draft.id)
    transport.open_draft(transport.draft_ref(draft_link(transport, draft), draft.id, issued=True))
    transport.read_only = True
    with pytest.raises(ReadOnlyViolation):
        transport.ajax(transport.update_url, {}, "_viewRoot", {"act:w_char_save": "act:w_char_save"}, read=False)
    transport.read_only = False
    transport.bind("123")
    with pytest.raises(DraftMismatch):
        transport.ajax(transport.update_url, {}, "_viewRoot", {"act:w_char_save": "act:w_char_save"}, read=False)
    with pytest.raises(DraftMismatch):
        transport.draft_ref(f"https://outro.example.invalid/pje/Processo/update.seam?idProcesso={draft.id}", draft.id)
    with pytest.raises(DraftMismatch):
        transport.draft_ref(f"{transport.update_url}?idProcesso=1", draft.id)
    assert server.writes() == []


def test_a_reused_viewstate_that_expired_is_reopened_before_reading_the_tab(server, artifacts):
    draft = server.new_draft()
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)
    transport.open_draft(ref)
    transport.reuse_draft_view = True
    transport.state = "expired-view"

    assert "r_processoAssunto" in transport.open_tab(ref, "assunto")
    assert [(method, action) for method, _, action in server.requests[-3:]] == [
        ("POST", "stale"),
        ("GET", None),
        ("POST", "act:r_tab"),
    ]
    assert transport.opened == draft.id and server.writes() == []


# -- creation ------------------------------------------------------------------------------------------------------


def test_a_lost_answer_to_incluir_leaves_the_creation_ambiguous_and_never_creates_twice(
    server, artifacts, store, caplog
):
    server.fault("act:w_incluir", "lose_after")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert status.state == "creation_ambiguous"
    assert status.issue.code == "filing_creation_ambiguous"
    assert status.next_action.action == "reconcile_portal"
    from jurisync.core.errors import InputError

    with pytest.raises(InputError):
        runner.start_or_resume(spec.tenant, status.job_id)
    assert server.created == 1
    assert_no_personal_data(caplog, status)
    runner.shutdown()


def test_a_draft_url_on_another_host_after_incluir_is_never_bound(server, artifacts, store, monkeypatch):
    from types import SimpleNamespace

    from tests.connectors.pje import pje_draft_fake

    def elsewhere(self, url, fields, files, action):
        draft = self.server.new_draft()
        body = (
            '<meta name="Ajax-Response" content="redirect"/>'
            f'<meta name="Location" content="https://outro.example.invalid/pje/Processo/update.seam?idProcesso={draft.id}"/>'
        )
        return self._reply(url, body, state=False)

    monkeypatch.setattr(pje_draft_fake.FakeSession, "w_incluir", elsewhere)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert (status.state, status.remote_draft_id) == ("creation_ambiguous", None)
    assert SimpleNamespace(created=server.created).created == 1
    runner.shutdown()


def test_a_failure_after_the_bind_resumes_the_same_draft_found_by_its_author(server, artifacts, store, caplog):
    server.fault("act:w_char_save", "drop_before")  # the author is on the draft already
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed"
    assert (failed.issue.code, failed.issue.retryable) == ("portal_unavailable", True)
    assert failed.progress.completed_phases == ("create_draft", "subjects", "parties")
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready" and status.remote_draft_id == failed.remote_draft_id
    assert server.created == 1 and server.stale == 0
    assert_no_personal_data(caplog, failed, status)
    runner.shutdown()


def failed_before_the_author(server, artifacts, store):
    """A run that bound its draft and stopped before adding the author, among the account's other drafts."""
    server.fault("act:r_subject_search", "drop_before")
    for _ in range(45):  # the account's other drafts, which are never read
        foreign = server.new_draft()
        foreign.active.append({"kind": "author", "name": "OUTRA PESSOA", "cpf": "22233344405", "address": None})
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed" and failed.progress.completed_phases == ("create_draft",)
    return spec, runner, failed


def test_a_failure_before_the_author_resumes_the_same_draft_by_its_locator(server, artifacts, store, caplog):
    caplog.set_level(logging.DEBUG)
    spec, runner, failed = failed_before_the_author(server, artifacts, store)
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    assert status.remote_draft_id == failed.remote_draft_id and server.created == 46
    assert not [a for _, _, a in server.requests if a == "act:r_pending_page"]  # the whole listing is never read
    token = server.drafts[status.remote_draft_id].token
    shown = (
        status.model_dump_json()
        + failed.model_dump_json()
        + json.dumps(store.audit(spec.tenant, status.job_id))
        + repr(store.job(spec.tenant, status.job_id))
        + caplog.text
    )
    assert token not in shown and "ca=" not in shown and "update.seam" not in shown
    runner.shutdown()


@pytest.mark.parametrize(
    "locator",
    [
        None,
        "https://pje1g.trf5.jus.br/pje/Processo/update.seam?idProcesso={id}&id={id}",
        "https://outro.example.invalid/x",
    ],
    ids=["missing", "built-without-token", "elsewhere"],
)
def test_a_missing_or_useless_locator_leaves_the_draft_to_a_person(server, artifacts, store, locator):
    spec, runner, failed = failed_before_the_author(server, artifacts, store)
    value = locator.format(id=failed.remote_draft_id) if locator else None
    store._db.execute("update preparation_jobs set remote_draft_locator = ? where id = ?", (value, failed.job_id))
    writes = len(server.writes())
    status = resume(runner, spec, failed.job_id)
    assert (status.state, status.issue.code) == ("needs_human", "filing_needs_human")
    assert server.created == 46 and len(server.writes()) == writes  # no second create, nothing written
    runner.shutdown()


def test_a_session_that_expires_mid_phase_stops_resumably_and_the_resume_finishes(server, artifacts, store, caplog):
    server.fault("act:w_body_insert", "expire")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed"
    assert (failed.issue.code, failed.issue.retryable) == ("portal_unavailable", True)
    assert failed.progress.completed_phases == ("create_draft", "subjects")
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    draft = server.drafts[status.remote_draft_id]
    assert len(draft.passive) == 1 and len(draft.others) == 1 and len(draft.active) == 2
    assert server.created == 1
    assert_no_personal_data(caplog, failed, status)
    runner.shutdown()


def test_a_login_that_does_not_go_through_keeps_its_reason(server, artifacts, store):
    from jurisync.core.session_pool import LoginFailed

    def refused(portal):
        raise LoginFailed("refused", reason="otp_refused")

    # A creation's only login is the dedicated one: its refusal keeps the reason, and nothing else is opened.
    adapter = PjeFilingAdapter(TRF5, refused, StoredArtifacts(artifacts), fresh_sessions=refused)
    runner = runner_for(store, adapter)
    status = run_to_end(runner, make_spec(artifacts))
    assert (status.state, status.issue.code, status.issue.owner) == ("preparing_failed", "otp_refused", "support")
    assert server.requests == []
    runner.shutdown()


# -- identity in the grids -----------------------------------------------------------------------------------------


def test_cpf_lookup_fragment_keeps_the_identification_fields_without_posting_other_buttons(
    server, artifacts, monkeypatch
):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Author

    form = "preCadastroPessoaFisicaForm"
    cpf = f"{form}:preCadastroPessoaFisica_nrCPF"
    search = FakeSession.r_person_search
    confirm = FakeSession.w_person_confirm

    def partial_lookup(session, url, fields, files, action):
        search(session, url, fields, files, action)
        return session._reply(
            url,
            f'<div id="{form}:divDocumentoPrincipal"><input name="{cpf}" value="{cpf_text(AUTHOR_CPF)}"/>'
            f'<input type="button" name="{form}:pesquisarDocumentoPrincipal" value="Pesquisar"/>'
            f'<input type="button" name="{form}:btnLimpar" value="Limpar"/></div>'
            f'<div id="{form}:divResultadoPesquisaPessoa"><input name="{form}:dsNomeCivil" value="{AUTHOR}" readonly/></div>'
            f'<input type="button" name="{form}:btnConfirmarCadastro" onclick="{a4j("act:w_person_confirm", form)}"/>',
        )

    def checked_confirmation(session, url, fields, files, action):
        assert fields[form] == form
        assert fields[f"{form}:tipoPessoa"] == "F"
        assert fields[f"{form}:isBrasileiroSelectOneRadio"] == "true"
        assert fields[cpf] == cpf_text(AUTHOR_CPF)
        assert fields[f"{form}:dsNomeCivil"] == AUTHOR
        assert not any(
            key.endswith((":btnLimpar", ":pesquisarDocumentoPrincipal", ":btnConfirmarCadastro")) for key in fields
        )
        return confirm(session, url, fields, files, action)

    monkeypatch.setattr(FakeSession, "r_person_search", partial_lookup)
    monkeypatch.setattr(FakeSession, "w_person_confirm", checked_confirmation)
    draft = server.new_draft()
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)

    result = AuthorStep(transport, PartiesStep(transport)).ensure(ref, Author(AUTHOR, AUTHOR_CPF))

    assert result["added"] is True
    assert [party["cpf"] for party in draft.active] == [AUTHOR_CPF]


def test_a_homonym_with_another_cpf_is_not_the_author(server, artifacts):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Author

    draft = server.new_draft()
    server.people[HOMONYM_CPF] = Person(AUTHOR, HOMONYM_CPF)
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": HOMONYM_CPF, "address": None})
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)
    result = AuthorStep(transport, PartiesStep(transport)).ensure(ref, Author(AUTHOR, AUTHOR_CPF))
    assert result["added"] is True
    assert [party["cpf"] for party in draft.active] == [HOMONYM_CPF, AUTHOR_CPF]


def test_an_address_with_the_right_cep_and_another_number_is_not_reused(server, artifacts):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Address, Author

    draft = server.new_draft()
    server.people[AUTHOR_CPF].addresses.append({"cep": "50000-000", "numero": "99"})
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": 0})
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)
    step = AuthorStep(transport, PartiesStep(transport))
    author = Author(AUTHOR, AUTHOR_CPF, Address("50000-000", "10"))
    assert step.address_selected(ref, author) is False
    assert step.ensure(ref, author) == {"added": False, "addressChanged": True}
    assert server.people[AUTHOR_CPF].addresses == [
        {"cep": "50000-000", "numero": "99"},
        {"cep": "50000-000", "numero": "10"},
    ]
    assert draft.active[0]["address"] == 1
    assert step.address_selected(ref, author) is True


@pytest.mark.parametrize("numbers", [[], ["99"], ["10", "10"], ["10"]])
def test_tjmg_only_selects_one_existing_address(artifacts, numbers):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Address, Author

    portal = replace(TRF5, key="tjmg-pje-1g")
    server = make_server(portal)
    draft = server.new_draft()
    addresses = [{"cep": "50000-000", "numero": number} for number in numbers]
    server.people[AUTHOR_CPF].addresses.extend(addresses)
    author = Author(AUTHOR, AUTHOR_CPF, Address("50000-000", "10"))
    with adapter_for(server, artifacts, portal).transport() as transport:
        transport.bind(draft.id)
        ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)
        step = AuthorStep(transport, PartiesStep(transport))
        if numbers == ["10"]:
            assert step.ensure(ref, author)["added"]
            assert step.address_selected(ref, author)
        else:
            with pytest.raises(RuntimeError, match="one registered address"):
                step.ensure(ref, author)
            assert not draft.active
        assert server.people[AUTHOR_CPF].addresses == addresses


def test_a_priority_shown_only_in_the_selector_is_still_added(server, artifacts):
    from jurisync.connectors.pje.filing.characteristics import CharacteristicsStep
    from jurisync.connectors.pje.filing.plan import Characteristics

    draft = server.new_draft()
    draft.legal_aid, draft.claim = "true", "5.000,00"
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)
    wanted = Characteristics("5.000,00", True, False, ("Idoso(a)",))
    step = CharacteristicsStep(transport)
    assert step.read(ref).matches(wanted) is False  # "Idoso(a)" is an option of the selector, not a saved priority
    changes, html = step.ensure(ref, wanted)
    assert changes == {"fieldsSaved": False, "priorityAdded": True, "flagsSaved": False}
    assert draft.priorities == ["Idoso(a)"] and step.read(ref, html).matches(wanted)
    changes, _ = step.ensure(ref, wanted)
    assert changes == {"fieldsSaved": False, "priorityAdded": False, "flagsSaved": False}


# -- Não Protocolados ----------------------------------------------------------------------------------------------


def drafts_of_the_author(server, count):
    drafts = []
    for _ in range(count):
        draft = server.new_draft()
        draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})
        draft.passive.append({"name": INSS[0], "cnpj": INSS[1]})
        drafts.append(draft)
    return drafts


def test_a_draft_on_the_second_page_is_found_and_deleted_after_reading_every_page(server, artifacts):
    from jurisync.connectors.pje.filing.pending import PendingStep

    server.pending_page_size = 2
    drafts = drafts_of_the_author(server, 5)
    _, transport = bound_transport(server, artifacts, None)
    step = PendingStep(transport)
    found = step.search(cpf=AUTHOR_CPF)
    assert found.complete and [row.draft_id for row in found.rows] == [draft.id for draft in drafts]
    assert step.find(drafts[3].id, cpf=AUTHOR_CPF, name=AUTHOR) is not None
    adapter = adapter_for(server, artifacts)
    adapter.delete(drafts[3].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [drafts[3].id]
    assert sum(action == "act:r_pending_page" for _, _, action in server.requests) >= 4


def test_a_partial_listing_never_proves_a_deletion(server, artifacts):
    from jurisync.core.errors import PortalError

    server.pending_page_size = 2
    drafts = drafts_of_the_author(server, 4)
    adapter = adapter_for(server, artifacts)
    original = server.take_fault
    calls = {"removed": False}

    def after_remove(action):
        if action.startswith("act:w_remove"):
            calls["removed"] = True
        if calls["removed"] and action == "act:r_pending_page":
            return "drop_before"  # after the Remover, the second page never comes
        return original(action)

    server.take_fault = after_remove
    with pytest.raises(PortalError):
        adapter.delete(drafts[0].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [drafts[0].id]  # it happened, but the adapter could not prove it


@pytest.mark.parametrize("break_row", ["wrong_id", "author_in_the_other_pole"])
def test_a_delete_is_refused_without_the_exact_id_and_the_author_in_the_active_pole(server, artifacts, break_row):
    from jurisync.core.filing import FilingRejected

    [draft] = drafts_of_the_author(server, 1)

    def broken(listed, row):
        if listed.id != draft.id:
            return row
        if break_row == "wrong_id":
            return row.replace(f"&amp;id={draft.id}&amp;", f"&amp;id={draft.id}0&amp;")
        return row.replace(f"{AUTHOR} X {INSS[0]}", f"{INSS[0]} X {AUTHOR}")

    server.pending_row_override = broken
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [] and server.writes() == []


def test_the_runner_deletes_the_prepared_draft_under_the_guards(server, artifacts, store):
    spec, remote = ready_draft(server, artifacts, store)
    runner = runner_for(store, adapter_for(server, artifacts))
    [job] = list(store._read("select id from preparation_jobs"))  # the test's only job
    status = runner.delete(spec.tenant, job["id"])
    assert status.state == "deleted" and server.removed == [remote]
    runner.shutdown()


# -- documents -----------------------------------------------------------------------------------------------------


def test_names_that_collide_once_normalized_are_refused_before_any_request(server, artifacts, store):
    names = ("Petição inicial.pdf", "Laudo médico.pdf", "LAUDO  MEDICO.pdf")
    spec = make_spec(artifacts, names=names)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert (status.state, status.issue.code, status.next_action.action) == (
        "preparing_failed",
        "invalid_input",
        "fix_input",
    )
    assert server.created == 0 and server.requests == []
    runner.shutdown()


def test_a_row_is_an_item_by_its_reviewed_name_type_and_description_in_order(server, artifacts):
    from jurisync.connectors.pje.filing.manifest import DocumentManifest, ListedDocument, Listing

    spec = make_spec(artifacts)
    plan = adapter_for(server, artifacts).plan(spec)
    manifest = DocumentManifest.build(plan.documents, lambda ref: StoredArtifacts(artifacts).resolve(TENANT, ref))
    assert [item.upload_name for item in manifest.items] == [
        "Peticao inicial de Fulana.pdf",
        "Laudo Medico Fulana.pdf",
        "Procuracao Fulana.pdf",
    ]
    listed = [ListedDocument(item.upload_name, item.doc_type, item.description) for item in manifest.items]
    other = ListedDocument("Outro arquivo.pdf", "Documento Comprobatório", "Anexo 1")
    match = manifest.match(Listing((listed[0], other, listed[2]), True))
    assert match.states == {1: "verified", 2: "missing", 3: "verified"}
    assert match.extras == (1,) and match.needs_review and not match.verified
    retyped = manifest.match(
        Listing((listed[0], ListedDocument(listed[1].name, "Procuração", "Anexo 1"), listed[2]), True)
    )
    assert retyped.states[2] == "wrong_type" and retyped.needs_review
    reordered = manifest.match(Listing((listed[0], listed[2], listed[1]), True))
    assert reordered.of("verified") == [1, 2, 3] and not reordered.ordered and reordered.needs_review
    partial = manifest.match(Listing(tuple(listed), False))
    assert not partial.verified and not partial.needs_review


def test_an_extra_pdf_on_the_draft_needs_review_and_is_never_verified(server, artifacts, store, caplog):
    spec, remote = ready_draft(server, artifacts, store)
    server.drafts[remote].documents.append(
        {"name": "Outro arquivo.pdf", "type": "Outros Documentos", "description": "x", "content": b"%PDF-1"}
    )
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(spec)
    from jurisync.core.filing import FilingNeedsHuman

    context = Context(remote, {})
    with pytest.raises(FilingNeedsHuman):
        adapter.run(plan, context, only=frozenset({"documents"}), force=True)
    assert "documents" not in context.done
    assert ("documents", "mismatch", None, "failed") in context.events
    with adapter.transport() as transport:
        transport.bind(remote)
        draft = transport.draft_ref(draft_link(transport, server.drafts[remote]), remote, issued=True)
        writes = len(server.writes())
        found = adapter.inspect(plan, transport, draft, adapter.manifest(plan))
    assert found.documents == "needs_review" and found.status == "needs_review"
    assert len(server.writes()) == writes  # the inspection wrote nothing
    assert_no_personal_data(caplog, context.events)


def test_the_order_holds_after_a_resume(server, artifacts, store):
    server.refuse_bytes = {"Laudo"}  # doc-02's bytes are refused every time in the first run
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed"
    draft = server.drafts[failed.remote_draft_id]
    assert [doc["type"] for doc in draft.documents] == ["Petição inicial"]  # doc-03 waited behind doc-02
    server.refuse_bytes = set()
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    assert [doc["description"] for doc in draft.documents] == [
        "Petição inicial",
        "Laudo Medico Fulana",
        "Procuracao Fulana",
    ]
    runner.shutdown()


def test_a_lost_answer_after_gravar_does_not_upload_the_row_twice(server, artifacts, store):
    server.fault("act:w_row_save", "lose_after")
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "ready", status.issue
    assert len(server.drafts[status.remote_draft_id].documents) == 3
    runner.shutdown()


def test_a_paged_document_grid_is_inconclusive_never_verified(server, artifacts, store):
    server.document_page_size = 2
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "preparing_failed" and status.issue.code == "portal_unavailable"
    assert "documents" not in status.progress.completed_phases
    runner.shutdown()


# -- capabilities and other portals --------------------------------------------------------------------------------


def test_the_adapter_only_prepares_drafts(server, artifacts):
    from jurisync.core.errors import NotSupported
    from jurisync.core.filing import FilingService, RemoteDraftDeleter

    adapter = adapter_for(server, artifacts)
    assert adapter.capabilities.modes == ("draft_only",)
    assert adapter.capabilities.kinds == ("inicial",) and adapter.capabilities.supports_draft_delete
    assert isinstance(adapter, RemoteDraftDeleter)
    assert not hasattr(adapter, "submit") and not hasattr(adapter, "check_receipt")
    with pytest.raises(NotSupported):
        FilingService._require_submit(adapter)  # pyright: ignore[reportArgumentType] - confirm and submit both call it


def test_another_portal_with_another_root_runs_the_same_flow(artifacts, store):
    other = replace(TRF5, key="trf9-1g", tribunal="TRF9", host="pje.trf9.example.invalid", root="/pje1g/")
    server = make_server(other)
    # A portal of the tests only: it has no registered profile, so the adapter is given one (TRF5's values).
    adapter = adapter_for(server, artifacts, other, profile=replace(TRF5_1G, portal="trf9-1g"))
    runner = runner_for(store, adapter, key="trf9-1g")
    status = run_to_end(runner, make_spec(artifacts, portal="trf9-1g"))
    assert status.state == "ready", status.issue
    assert server.urls and all(url.startswith("https://pje.trf9.example.invalid/pje1g/") for url in server.urls)
    adapter.delete(status.remote_draft_id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [status.remote_draft_id]
    runner.shutdown()


def test_segredo_de_justica_is_filled_and_read_back_by_the_generic_simple_field_engine(server, artifacts):
    from jurisync.connectors.pje.filing.characteristics import CharacteristicsStep
    from jurisync.connectors.pje.filing.plan import Characteristics

    draft = server.new_draft()
    draft.legal_aid, draft.claim = "true", "5.000,00"
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(draft_link(transport, draft), draft.id, issued=True)
    wanted = Characteristics("5.000,00", True, False, (), (("processo.segredo_justica", True),))
    step = CharacteristicsStep(transport)
    flags = wanted.flags
    assert step.read(ref, flags=flags).matches(wanted) is False
    changes, html = step.ensure(ref, wanted)
    assert changes == {"fieldsSaved": False, "priorityAdded": False, "flagsSaved": True}
    assert draft.secret == "true" and step.read(ref, html, flags=flags).matches(wanted)
    changes, _ = step.ensure(ref, wanted)
    assert changes["flagsSaved"] is False


def test_runner_resumes_a_verified_v1_snapshot_after_reopening_db(server, artifacts, tmp_path):
    import sqlite3
    from contextlib import closing

    from jurisync.core.filing import LocalFilingStore
    from jurisync.core.filing.models import thaw_json
    from tests.connectors.pje.filing_support import legacy_snapshot

    path = tmp_path / "runner.sqlite"
    spec = make_spec(artifacts)
    legacy = legacy_snapshot(spec)
    with LocalFilingStore(path) as store:
        job = store.create_or_get_job(spec, idempotency_key="k1")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("drop trigger preparation_snapshots_no_update")
        db.execute("update preparation_snapshots set payload_json = ?", (json.dumps(thaw_json(legacy.data)),))
        db.execute("update preparation_jobs set draft_hash = ?", (legacy.draft_hash,))
    server.refuse_bytes = {"Laudo"}
    with LocalFilingStore(path) as store:
        runner = runner_for(store, adapter_for(server, artifacts))
        failed = resume(runner, spec, job.id)
        assert failed.state == "preparing_failed" and failed.remote_draft_id
        assert runner.shutdown()
    assert server.created == 1
    server.refuse_bytes.clear()
    with LocalFilingStore(path) as store:
        assert store.spec(spec.tenant, failed.job_id).draft_hash == legacy.draft_hash
        runner = runner_for(store, adapter_for(server, artifacts))
        ready = resume(runner, spec, failed.job_id)
        assert ready.state == "ready" and ready.remote_draft_id == failed.remote_draft_id
        assert server.created == 1
        assert sum(doc["type"] == "Petição inicial" for doc in server.drafts[ready.remote_draft_id].documents) == 1
        assert runner.delete(spec.tenant, ready.job_id).state == "deleted"
        assert runner.shutdown()


def test_runner_prepares_from_a_versioned_request(server, artifacts, store, run_dir):
    from pathlib import Path

    from jurisync.core.filing import FilingRequestSnapshot
    from tests.connectors.pje.filing_support import stored

    request = json.loads((run_dir / "pedido.json").read_text(encoding="utf-8"))
    refs = tuple(
        stored(artifacts, path.name, path.read_bytes())
        for doc in request["documentos"]
        if (path := Path(doc["arquivo"]))
    )
    spec = FilingRequestSnapshot(tenant=TENANT, user="lawyer-1", court="TRF5", request=request, artifacts=refs)
    adapter = adapter_for(server, artifacts)
    assert adapter.plan(spec).seal == spec.draft_hash
    runner = runner_for(store, adapter)
    status = run_to_end(runner, spec)
    assert status.state == "ready" and server.created == 1
    assert status.next_action.action == "manual_protocol_in_portal"
    assert runner.shutdown()


@pytest.mark.parametrize("persist", [True, False])
def test_tjmg_auto_save_needs_grid_confirmation_and_never_repeats_main(server, artifacts, monkeypatch, persist):
    import hashlib
    from unittest.mock import Mock

    from jurisync.connectors.pje.filing.documents import DocumentsNeedReview, DocumentsStep
    from jurisync.connectors.pje.filing.manifest import ListedDocument, Listing

    adapter = adapter_for(server, artifacts)
    manifest = adapter.manifest(adapter.plan(make_spec(artifacts)))
    item = manifest.main
    session = server.session()
    session.draft_id = server.new_draft().id
    html = session._upload_html().split("gravarDocumentoPdf=function")[0]
    t = Mock()
    t.portal.key = "tjmg-pje-1g"
    t.update_url = "https://example.invalid/"
    t.ajax.return_value = "<div></div>"
    step = DocumentsStep(t)
    monkeypatch.setattr(step, "panel", lambda draft: html)
    listed = ListedDocument(
        item.upload_name,
        item.doc_type,
        item.description,
        digest=hashlib.sha1(item.content, usedforsecurity=False).hexdigest(),
    )
    for digest in ("", "0" * 40):
        assert not step.match(Mock(), manifest, Listing((replace(listed, digest=digest),), True)).complete
    listings = iter([Listing((), True), Listing((listed,) if persist else (), True)])
    monkeypatch.setattr(step, "listing", lambda *args, **kw: next(listings))

    def upload():
        return step.ensure(Mock(), manifest, on_round=lambda *_: None, sleep=lambda _: None, roles=frozenset({"main"}))

    if persist:
        assert upload().states[1] == "verified"
    else:
        with pytest.raises(DocumentsNeedReview):
            upload()
    t.multipart.assert_called_once()
    assert t.ajax.call_count == 2
