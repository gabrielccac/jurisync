"""One test per finding of the PR 2 review (Astra 6.2), each failing on 576997cb, plus the cases the old delete and
phase tests covered. Every person, CPF, CNPJ, file and draft here is invented.
"""

import json
import os
import shutil
from contextlib import nullcontext

import pytest

from jurisync.connectors.pje.filing import run_stage
from jurisync.connectors.pje.filing.manifest import DocumentManifest, ListedDocument, Listing, ManifestItem
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core import file_lock
from jurisync.core.errors import InputError, PortalError
from jurisync.core.filing import FilingRejected
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    INSS,
    TRF5,
    adapter_for,
    make_server,
    make_spec,
    pdf,
    ready_draft,
    run_to_end,
    runner_for,
)


def drafts_of_the_author(server, count, name=AUTHOR):
    drafts = []
    for _ in range(count):
        draft = server.new_draft()
        draft.active.append({"kind": "author", "name": name, "cpf": AUTHOR_CPF, "address": None})
        draft.passive.append({"name": INSS[0], "cnpj": INSS[1]})
        drafts.append(draft)
    return drafts


def link(server, draft):
    return f"https://{TRF5.host}{TRF5.root}Processo/update.seam?idProcesso={draft.id}&id={draft.id}&ca={draft.token}"


def paths(run_dir):
    return str(run_dir / "payload.json"), str(run_dir / "checkpoint.json")


def edit_payload(run_dir, change):
    path = run_dir / "payload.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    change(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")


def created(run_dir, server):
    payload, checkpoint = paths(run_dir)
    run_stage(
        "create-fill",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    return payload, checkpoint


# -- 1. deletion on the target's own page, from one search with one occurrence ------------------------------------


def test_1_a_duplicated_id_is_never_deleted(server, artifacts):
    [draft] = drafts_of_the_author(server, 1)
    server.pending_duplicates = {draft.id}
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [] and server.remove_posts == []


def test_1_a_partial_search_is_never_the_ground_for_a_deletion(server, artifacts):
    [draft] = drafts_of_the_author(server, 1)
    server.pending_extra_rows = "<tr><td>linha sem link</td><td>?</td></tr>"
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [] and server.remove_posts == []


def test_1_the_remover_is_posted_from_the_targets_own_page_with_its_paging_values(server, artifacts):
    server.pending_page_size = 2
    drafts = drafts_of_the_author(server, 5)
    adapter_for(server, artifacts).delete(drafts[0].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [drafts[0].id]
    assert server.remove_posts == [{"firstResult": "0", "page": "1", "position": 0, "draft": drafts[0].id}]
    adapter_for(server, artifacts).delete(drafts[3].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [drafts[0].id, drafts[3].id]
    assert server.remove_posts[-1] == {"firstResult": "2", "page": "2", "position": 0, "draft": drafts[3].id}


# -- 2. a deletion is confirmed only by a listing that proves the absence ------------------------------------------


def test_2_an_unreadable_listing_after_the_remover_leaves_the_deletion_uncertain(server, artifacts):
    [draft] = drafts_of_the_author(server, 1)
    server.remove_noop = True

    def unreadable():
        server.pending_count_shown = False
        server.pending_row_override = lambda listed, row: row.replace("href=", "data-x=")

    server.after_remove = unreadable
    with pytest.raises(PortalError) as raised:
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert not isinstance(raised.value, FilingRejected)
    assert draft.id in server.drafts


# -- 3. a bound draft is this portal's, proven by the page, and the local writes stay in TRF5 1G ------------------


def test_3_a_url_built_from_the_id_alone_is_not_trusted_to_be_the_draft(server):
    first, second = server.new_draft(), server.new_draft()
    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    transport.bind(first.id)
    transport.open_draft(DraftRef(first.id, link(server, first), issued=True))
    guessed = f"{transport.update_url}?idProcesso={second.id}&id={second.id}"
    transport.bind(second.id)
    with pytest.raises(Inconclusive):
        # TRF5 answers a URL built from the ID with a draft page that never names its ID: nothing proves which it is
        transport.open_draft(DraftRef(second.id, guessed))
    assert transport.opened is None


def test_3_a_local_run_bound_in_one_portal_is_refused_in_another(run_dir):
    server = make_server()
    payload, checkpoint = created(run_dir, server)
    edit_payload(run_dir, lambda data: data.update(portal="trf1-1g"))
    requests = len(server.urls)
    with pytest.raises(InputError):
        run_stage(
            "fill",
            payload_path=payload,
            checkpoint_path=checkpoint,
            session=server.session(),
            fresh_sessions=lambda _: nullcontext(server.session()),
        )
    assert len(server.urls) == requests


def test_3_local_writes_are_only_for_trf5_first_instance(run_dir):
    server = make_server()
    edit_payload(run_dir, lambda data: data.update(portal="trf1-1g"))
    payload, checkpoint = paths(run_dir)
    with pytest.raises(InputError):
        run_stage(
            "create-fill",
            payload_path=payload,
            checkpoint_path=checkpoint,
            session=server.session(),
            fresh_sessions=lambda _: nullcontext(server.session()),
        )
    assert server.urls == [] and not (run_dir / "checkpoint.json").exists()


# -- 4. the classification is checked, never overwritten -----------------------------------------------------------


def test_4_a_classification_changed_after_the_draft_exists_stops_the_run(run_dir):
    server = make_server()
    payload, checkpoint = created(run_dir, server)
    requests = len(server.urls)
    edit_payload(run_dir, lambda data: data["classification"].update(jurisdiction="Outra Cidade"))
    with pytest.raises(InputError):
        run_stage(
            "fill",
            payload_path=payload,
            checkpoint_path=checkpoint,
            session=server.session(),
            fresh_sessions=lambda _: nullcontext(server.session()),
        )
    assert len(server.urls) == requests


def test_4_the_inspection_reads_the_remote_classification(server, artifacts, store):
    spec, remote = ready_draft(server, artifacts, store)
    server.drafts[remote].classification["jurisdiction"] = "Outra Cidade"
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(spec)
    with adapter.transport() as transport:
        transport.bind(remote)
        found = adapter.inspect(
            plan, transport, DraftRef(remote, link(server, server.drafts[remote]), issued=True), None
        )
    assert found.status != "verified"
    assert found.areas["classification"] == "needs_review"


# -- 5. every complete run ends with a fresh inspection --------------------------------------------------------


def test_5_a_fill_after_completion_restores_what_was_removed_in_pje(run_dir):
    server = make_server()
    payload, checkpoint = created(run_dir, server)
    [draft] = server.drafts.values()
    draft.subjects.clear()  # removed by hand in PJe
    run_stage(
        "fill",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    assert draft.subjects == ["11946"]
    status = run_stage("status-check", payload_path=payload, checkpoint_path=checkpoint, session=server.session())
    assert status["conclusion"] == "verified"


# -- 6. one manifest item per remote row, under the reviewed name --------------------------------------------------


LONG = "Documento comprobatório de residência e de atividade rural da parte autora"


def test_6_names_that_differ_only_after_sixty_characters_are_two_documents(server, artifacts, store):
    content = pdf("same bytes")
    names = ("Petição inicial.pdf", f"{LONG} - parte 1.pdf", f"{LONG} - parte 2.pdf")
    spec = make_spec(artifacts, names=names, contents=[pdf("main"), content, content])
    status = run_to_end(runner_for(store, adapter_for(server, artifacts)), spec)
    assert status.state == "ready", status.issue
    assert len(server.drafts[status.remote_draft_id].documents) == 3


def test_6_the_uploaded_name_is_the_reviewed_name(server, artifacts, store):
    _, remote = ready_draft(server, artifacts, store)
    names = [doc["name"] for doc in server.drafts[remote].documents]
    assert names == ["Peticao inicial de Fulana.pdf", "Laudo Medico Fulana.pdf", "Procuracao Fulana.pdf"]


def test_6_two_items_never_claim_one_row():
    def item(index):
        return ManifestItem(index, "main" if index == 1 else "supporting", "T", "D", "", "a" * 64, 10, 1, "x.pdf", b"")

    manifest = DocumentManifest((item(1), item(2)))
    match = manifest.match(Listing((ListedDocument("x.pdf", "T", "D"),), True))
    assert not match.verified and match.needs_review


def test_6_names_equal_once_folded_are_refused_before_any_request(server, artifacts, store):
    spec = make_spec(artifacts, names=("Petição.pdf", "Laudo médico.pdf", "Laudo medico.pdf"))
    status = run_to_end(runner_for(store, adapter_for(server, artifacts)), spec)
    assert (status.state, status.issue.code) == ("preparing_failed", "invalid_input")
    assert server.urls == []


# -- 7. a partial grid or an unknown row is never verified ---------------------------------------------------------


def inspect_ready(server, artifacts, store, change, **spec_options):
    spec, remote = ready_draft(server, artifacts, store, make_spec(artifacts, **spec_options))
    change(server.drafts[remote])
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(spec)
    with adapter.transport() as transport:
        transport.bind(remote)
        return adapter.inspect(
            plan, transport, DraftRef(remote, link(server, server.drafts[remote]), issued=True), adapter.manifest(plan)
        )


def test_7_an_unreadable_subject_row_is_inconclusive(server, artifacts, store):
    def change(draft):
        server.subject_extra_rows = "<tr><td></td><td>???</td><td>linha</td><td>Não</td></tr>"

    assert inspect_ready(server, artifacts, store, change).subjects == "inconclusive"


def test_7_a_saved_priority_the_spec_does_not_ask_for_is_not_verified(server, artifacts, store):
    found = inspect_ready(server, artifacts, store, lambda draft: draft.priorities.append("Idoso(a)"), priorities=())
    assert found.characteristics == "needs_review"


def test_7_a_short_document_row_is_inconclusive(server, artifacts, store):
    def change(draft):
        server.document_extra_rows = "<tr><td>linha curta</td></tr>"

    assert inspect_ready(server, artifacts, store, change).documents == "inconclusive"


def test_7_a_party_the_spec_does_not_have_is_not_verified(server, artifacts, store):
    found = inspect_ready(
        server, artifacts, store, lambda draft: draft.passive.append({"name": "ENTE A MAIS", "cnpj": "44555666000100"})
    )
    assert found.parties == "needs_review"


# -- 8. identity from its own field, with its role and the whole name ----------------------------------------------


def test_8_a_shorter_name_does_not_authorise_a_deletion(server, artifacts):
    [draft] = drafts_of_the_author(server, 1)
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(draft.id, name="Fulana Teste", cpf=AUTHOR_CPF)
    assert server.removed == []


def test_8_an_attorney_row_is_not_the_author(server, artifacts):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Author

    draft = server.new_draft()
    draft.active.append({"kind": "attorney", "name": AUTHOR, "cpf": AUTHOR_CPF, "oab": "OAB PE1"})
    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    transport.bind(draft.id)
    result = AuthorStep(transport, PartiesStep(transport)).ensure(
        DraftRef(draft.id, link(server, draft), issued=True), Author(AUTHOR, AUTHOR_CPF)
    )
    assert result["added"] is True


# -- 9. one local process per run --------------------------------------------------------------------------------


def test_9_a_second_process_on_the_same_run_does_not_start(run_dir):
    server = make_server()
    payload, checkpoint = paths(run_dir)
    with file_lock.locked(checkpoint):
        with pytest.raises(InputError):
            run_stage(
                "create-fill",
                payload_path=payload,
                checkpoint_path=checkpoint,
                session=server.session(),
                fresh_sessions=lambda _: nullcontext(server.session()),
            )
    assert server.urls == [] and server.created == 0


# -- 10. a save refused with HTTP 200 stops the batch --------------------------------------------------------------


def test_10_a_row_refused_with_a_validation_message_stops_the_batch_and_keeps_the_order(server, artifacts, store):
    server.invalid_rows = ["Laudo"]
    status = run_to_end(runner_for(store, adapter_for(server, artifacts)), make_spec(artifacts))
    assert status.state == "ready", status.issue
    documents = server.drafts[status.remote_draft_id].documents
    assert [doc["description"] for doc in documents] == ["Petição inicial", "Laudo Medico Fulana", "Procuracao Fulana"]


# -- 11. personal data written by the old version is not carried forward -----------------------------------------


def test_11_a_legacy_timeline_and_checkpoint_lose_their_personal_data(run_dir):
    payload, checkpoint = paths(run_dir)
    secret = AUTHOR.upper()
    (run_dir / "filing-steps.json").write_text(
        json.dumps(
            {
                "steps": [
                    {"run": "old", "stage": "fill", "step": "other participant", "party": secret, "status": "ok"},
                    {
                        "run": "old",
                        "step": "supporting document",
                        "document": "laudo fulana.pdf",
                        "status": "failed",
                        "error": f"RuntimeError: Draft 4100 does not belong to {secret}",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "checkpoint.json").write_text(
        json.dumps(
            {
                "draftId": "4100",
                "draftUrl": "https://pje1g.trf5.jus.br/pje/Processo/update.seam?idProcesso=4100",
                "status": "failed",
                "error": f"RuntimeError: Draft 4100 does not belong to {secret}",
                "documentStates": {"laudo fulana.pdf": {"state": "missing", "error": f"x {secret}"}},
            }
        ),
        encoding="utf-8",
    )
    status = json.dumps(run_stage("status", checkpoint_path=checkpoint))
    for leaked in (secret, "laudo fulana", "idProcesso"):
        assert leaked not in status
    from jurisync.connectors.pje.filing.timeline import StepTimeline

    StepTimeline(run_dir / "filing-steps.json", "fill").record("verify", "verified")
    steps = (run_dir / "filing-steps.json").read_text(encoding="utf-8")
    for leaked in (secret, "laudo fulana", "does not belong"):
        assert leaked not in steps


# -- 12. a single stage does only what it names ------------------------------------------------------------------


def test_12_single_stages_stay_within_their_scope(run_dir):
    server = make_server()
    payload, checkpoint = paths(run_dir)
    run_stage(
        "create",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert saved["status"] != "complete"
    [draft] = server.drafts.values()
    run_stage(
        "author",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    assert [party["kind"] for party in draft.active] == ["author"] and draft.passive == [] and draft.others == []
    run_stage(
        "main-document",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    assert [doc["type"] for doc in draft.documents] == ["Petição inicial"]
    status = run_stage("status", payload_path=payload, checkpoint_path=checkpoint)
    assert status["state"] != "complete" and status["next"].startswith("resume")


# -- 13. each local read needs only what it reads, and a status writes nothing ---------------------------------------


def test_13_local_reads_need_only_what_they_read(run_dir, tmp_path):
    server = make_server()
    payload, checkpoint = paths(run_dir)
    run_stage(
        "create",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    options = run_stage("subject-options", checkpoint_path=checkpoint, search="Benefício", session=server.session())
    assert [item["code"] for item in options["results"]] == ["11946", "6101"]
    classification = run_stage("classification", payload_path=payload, session=server.session())
    assert classification["classOptions"] == 2
    run_stage(
        "fill",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    for name in ("peticao.pdf", "laudo.pdf"):
        shutil.move(tmp_path / name, tmp_path / f"moved-{name}")
    before = sorted(path.name for path in (run_dir / "artifacts").rglob("*"))
    status = run_stage("status", payload_path=payload, checkpoint_path=checkpoint)
    assert set(status["phases"].values()) == {"done"}
    assert sorted(path.name for path in (run_dir / "artifacts").rglob("*")) == before


# -- 14. the search answer: absolute, checked links within the answer budget -------------------------------------


def test_14_the_search_answer_has_checked_absolute_links_and_pages_within_the_budget():
    server = make_server()
    server.pending_page_size = 50
    drafts_of_the_author(server, 400, name=f"{AUTHOR} {'X' * 120}")
    answer = run_stage("pending-search", cpf=AUTHOR_CPF, session=server.session())
    assert answer["total"] == 400 and answer["returned"] < 400 and answer["next"] == {"offset": answer["returned"]}
    assert all(row["draftUrl"].startswith(f"https://{TRF5.host}{TRF5.root}") for row in answer["drafts"])
    assert len(json.dumps(answer)) < 60_000
    rest = run_stage("pending-search", cpf=AUTHOR_CPF, offset=answer["returned"], session=server.session())
    assert rest["drafts"][0]["draftId"] != answer["drafts"][0]["draftId"]


# -- 15. a local PDF replaced in place is noticed -----------------------------------------------------------------


def test_15_a_pdf_replaced_with_the_same_size_and_time_is_not_reused(run_dir, tmp_path):
    server = make_server()
    payload, checkpoint = created(run_dir, server)
    path = tmp_path / "laudo.pdf"
    info = path.stat()
    content = path.read_bytes()
    replaced = content.replace(b"(laudo", b"(LAUDO")  # same size, other bytes, still a valid PDF
    assert replaced != content
    path.write_bytes(replaced)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert path.stat().st_size == info.st_size
    with pytest.raises(InputError):
        run_stage(
            "fill",
            payload_path=payload,
            checkpoint_path=checkpoint,
            session=server.session(),
            fresh_sessions=lambda _: nullcontext(server.session()),
        )


# -- restored: a changed payload reruns only its phase ------------------------------------------------------------


def test_a_changed_payload_reruns_only_its_phase(run_dir):
    server = make_server()
    payload, checkpoint = created(run_dir, server)
    writes = len(server.writes())
    edit_payload(run_dir, lambda data: data["characteristics"].update(claimValue="7.000,00"))
    run_stage(
        "fill",
        payload_path=payload,
        checkpoint_path=checkpoint,
        session=server.session(),
        fresh_sessions=lambda _: nullcontext(server.session()),
    )
    assert server.writes()[writes:] == ["act:w_char_save"]
    [draft] = server.drafts.values()
    assert draft.claim == "7.000,00"


# -- facts of the TRF5 capture (12/2026) ----------------------------------------------------------------------------


def test_a_slider_page_shorter_than_the_first_makes_the_search_partial(server, artifacts):
    from jurisync.connectors.pje.filing.pending import PendingStep

    server.pending_page_size = 2
    drafts = drafts_of_the_author(server, 5)
    server.pending_row_override = lambda listed, row: "" if listed.id == drafts[2].id else row  # page 2 loses a row
    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    found = PendingStep(transport).search(cpf=AUTHOR_CPF)
    assert not found.complete and found.total is None
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(drafts[4].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.remove_posts == []


def test_a_search_without_the_authors_name_or_cpf_is_refused_before_any_request(server):
    from jurisync.connectors.pje.filing.pending import PendingStep

    drafts_of_the_author(server, 3)
    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    with pytest.raises(ValueError):
        PendingStep(transport).search()
    with pytest.raises(ValueError):
        PendingStep(transport).find(next(iter(server.drafts)), cpf=None, name=None)
    assert server.urls == []


def test_only_the_filtered_result_is_paged_never_the_accounts_other_drafts(server, artifacts):
    from jurisync.connectors.pje.filing.pending import PendingStep

    for _ in range(45):  # ~3 pages of drafts that are not ours
        foreign = server.new_draft()
        foreign.active.append({"kind": "author", "name": "OUTRA PESSOA", "cpf": "22233344405", "address": None})
    ours = drafts_of_the_author(server, 25)  # 2 pages once filtered by our author
    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    found = PendingStep(transport).search(cpf=AUTHOR_CPF)
    assert found.complete and [row.draft_id for row in found.rows] == [draft.id for draft in ours]
    assert [a for _, _, a in server.requests if a == "act:r_pending_page"] == ["act:r_pending_page"]
    adapter_for(server, artifacts).delete(ours[22].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [ours[22].id]
    assert all(entry["draft"] in (None, ours[22].id) for entry in server.remove_posts)


def test_document_bytes_count_as_proven_only_when_the_portal_digest_is_their_sha1(server, artifacts, store):
    server.digest_is_sha1 = True
    status = run_to_end(runner_for(store, adapter_for(server, artifacts)), make_spec(artifacts))
    assert status.state == "ready"
    codes = [event.code for event in status.events]
    assert "hash_unverifiable" not in codes and "verified" in codes
