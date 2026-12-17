"""Durable background filing preparation: strict initial-filing models, the local job store and the runner.

Every party, CPF, CNPJ and process here is fictitious (synthetic CPF, CNJ with check digits 00).
"""

import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from pydantic import TypeAdapter, ValidationError

from jurisync.core import credentials
from jurisync.core.errors import InputError, NotSupported, PortalError, PortalUnavailable
from jurisync.core.filing import (
    ISSUE_NEXT_STEPS,
    REVIEW_REASONS,
    SYSTEM_ACTOR,
    ArtifactRef,
    FilingAttachment,
    FilingBusy,
    FilingCapabilities,
    FilingDraft,
    FilingIssue,
    FilingIssueDetail,
    FilingItemCount,
    FilingNeedsHuman,
    FilingProgress,
    FilingRejected,
    FilingRequestSnapshot,
    FilingRunner,
    FilingSnapshotMismatch,
    FilingStatusSnapshot,
    LeaseLost,
    LocalFilingStore,
    PreparationContext,
    actor_ref,
    issue,
    issue_from,
    next_action,
)
from jurisync.core.filing.models import thaw_json

PARTY_NAMES = ("Fulana Fictícia de Teste", "Empresa Imaginária Ltda", "Município de Lugar Nenhum", "Beltrano Inventado")
CPF = "111.444.777-35"
CNPJ = "11.222.333/0001-81"
DESCRIPTION = "Petição inicial de Fulana Fictícia"
OWNER = "runner:test"
REVIEWER = actor_ref("office-a", "reviewer-1")
PHASES = ("create_draft", "fill_parties", "upload_documents", "verify")


def artifact(index):
    return ArtifactRef(artifact_id=f"art-{index}", sha256=f"{index:x}" * 64, size_bytes=1000 + index, pages=index)


@pytest.fixture
def spec():
    return FilingRequestSnapshot(
        tenant="office-a",
        user="lawyer-1",
        court="court-a",
        request={
            "portal": "portal-a",
            "partes": [
                {"polo": "ativo", "nome": PARTY_NAMES[0], "cpf": CPF},
                {"polo": "passivo", "nome": PARTY_NAMES[1], "cnpj": CNPJ},
                {"polo": "passivo", "nome": PARTY_NAMES[2], "cnpj": "00.000.000/0001-00", "orgao_publico": True},
            ],
            "processo": {"classe": "7", "assuntos": ["10", "11"], "competencia": {"id": 3}, "valor_causa": "1.000,00"},
            "documentos": [
                {"principal": True, "arquivo": "inicial.pdf", "descricao": DESCRIPTION},
                {"arquivo": "anexo-2.pdf", "numero": "1"},
                {"arquivo": "anexo-3.pdf"},
            ],
        },
        artifacts=(artifact(1), artifact(2), artifact(3)),
    )


def other_portal(spec, portal):
    data = thaw_json(spec.request)
    data["portal"] = portal
    return spec.model_validate({**dict(spec), "request": data})


@pytest.fixture
def store(tmp_path):
    with LocalFilingStore(tmp_path / "filing.sqlite") as store:
        yield store


class Portal:
    """The remote side: drafts created, documents attached."""

    def __init__(self):
        self.drafts = {}
        self.created = 0
        self.deleted = []

    def create(self):
        self.created += 1
        draft_id = str(9000 + self.created)
        self.drafts[draft_id] = []
        return draft_id


class Adapter:
    PHASES = PHASES

    def __init__(self, portal, *, modes=("submit",)):
        self.portal = portal
        self.capabilities = FilingCapabilities(
            filing_types=("peticao",), kinds=("intermediaria", "inicial"), modes=modes, supports_draft_delete=True
        )
        self.fail_at_document = None
        self.error = PortalUnavailable("portal fora")
        self.conflict = False
        self.details = ()
        self.conflict_while_creating = False
        self.stop_after_bind = False
        self.calls = []
        self.block = None
        self.delete_block = None
        self.delete_error = None
        self.seen_scope = None

    def phases(self, spec):
        return self.PHASES

    def prepare(self, spec, context: PreparationContext):
        self.seen_scope = (credentials.tenant(), credentials.env("PORTAL_A_USERNAME"))
        if context.remote_draft_id is None:
            context.emit_event("create_draft", "creating")
            context.reserve_remote_creation()
            if self.conflict_while_creating:
                raise FilingNeedsHuman(f"Rascunho de {PARTY_NAMES[0]} já existe")
            context.bind_remote_draft(self.portal.create())
        if context.completed("create_draft") is None:  # also a draft bound by reconciliation
            context.record_phase_done("create_draft", str(context.remote_draft_id))
        if self.stop_after_bind:
            return
        if context.completed("fill_parties") is None:
            self.calls.append("fill_parties")
            for index, party in enumerate(spec.request["partes"], 1):
                pole = {"ativo": "active", "passivo": "passive", "outros": "other"}[party["polo"]]
                context.emit_event("fill_parties", "party_added", item_ref=f"party-{pole}-{index:02d}")
            context.record_phase_done("fill_parties", f"parties-{len(spec.request['partes'])}")
        if context.completed("upload_documents") is None:
            attached = self.portal.drafts[context.remote_draft_id]
            for index, item in enumerate(spec.artifacts, 1):
                assert item is not None
                if self.block is not None:
                    self.block.wait(5)
                    context.heartbeat()
                if item.sha256 in attached:
                    context.emit_event(
                        "upload_documents", "already_attached", item_ref=f"doc-{index:02d}", status="skipped"
                    )
                    continue
                if self.fail_at_document == index:
                    raise self.error
                attached.append(item.sha256)
                self.calls.append(f"upload-{index}")
                context.emit_event("upload_documents", "document_attached", item_ref=f"doc-{index:02d}", duration_ms=5)
                context.update_items("documents", done=index, total=len(spec.artifacts))
            context.record_phase_done("upload_documents", f"docs-{len(spec.artifacts)}")
        if self.conflict:
            raise FilingNeedsHuman(f"O tipo de {PARTY_NAMES[0]} diverge no portal", details=self.details)
        context.record_phase_done("verify", spec.draft_hash[:16])

    def delete_remote_draft(self, spec, remote_draft_id):
        if self.delete_block is not None:
            self.delete_block.wait(5)
        if self.delete_error is not None:
            raise self.delete_error
        self.portal.deleted.append(remote_draft_id)
        self.portal.drafts.pop(remote_draft_id)


@pytest.fixture
def portal():
    return Portal()


@pytest.fixture
def runner(store, portal):
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    yield runner
    assert runner.shutdown(timeout=5)


def adapter_of(runner) -> Adapter:
    return runner._adapters["portal-a"]


def run(runner, spec, key="key-1"):
    snapshot = runner.enqueue(spec, idempotency_key=key)
    assert runner.wait(snapshot.job_id, timeout=5)
    return runner.status(spec.tenant, snapshot.job_id, event_limit=100)


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def started(store, spec, key="key-1", *, owner=OWNER, now=None, ttl=30, phases=PHASES):
    """A job taken by a run: returns (job_id, token)."""
    job = store.create_or_get_job(spec, idempotency_key=key)
    clock = None if now is None else (lambda: now)
    taken = store.start_preparation("office-a", job.id, owner, ttl, phases=phases, clock=clock)
    return job.id, taken.lease_token


def bound(store, spec, key="key-1", remote="9001", *, now=None, ttl=30):
    job_id, token = started(store, spec, key, now=now, ttl=ttl)
    clock = None if now is None else (lambda: now)
    store.reserve_remote_creation("office-a", job_id, token, clock=clock)
    store.bind_remote_draft("office-a", job_id, token, remote, clock=clock)
    return job_id, token


# Models


def test_initial_snapshot_is_strict_and_needs_one_main_document_and_distinct_artifacts(spec):
    assert spec.kind == "inicial"
    assert FilingDraft.kind == "intermediaria"
    assert FilingRequestSnapshot.model_validate_json(spec.model_dump_json()) == spec
    data = spec.model_dump(mode="json")
    for value in ({**data, "unexpected": 1}, {**data, "version": "2"}):
        with pytest.raises(ValidationError):
            FilingRequestSnapshot.model_validate_json(json.dumps(value))
    original = data["request"]
    for changes in (
        {"partes": []},
        {"documentos": []},
        {"documentos": [{"arquivo": "sem-principal.pdf"}]},
        {"documentos": [{"arquivo": "inicial.pdf", "principal": True}, {"arquivo": "outra.pdf", "principal": True}]},
    ):
        with pytest.raises(ValidationError):
            spec.model_validate({**dict(spec), "request": {**original, **changes}})
    with pytest.raises(ValidationError, match="distinto"):
        spec.model_validate({**dict(spec), "artifacts": (artifact(1), artifact(1), artifact(3))})
    with pytest.raises(ValidationError):
        ArtifactRef(artifact_id="a", sha256="a" * 64, size_bytes="10", pages=1)


def test_capabilities_default_to_the_existing_intermediate_submit_flow():
    caps = FilingCapabilities(filing_types=("juntada",))
    assert (caps.kinds, caps.modes, caps.supports_draft_delete) == (("intermediaria",), ("submit",), False)
    with pytest.raises(ValidationError):
        FilingCapabilities(filing_types=("juntada",), modes=("auto",))


def test_request_hash_seals_every_content_field_and_order(spec):
    base = spec.draft_hash
    data = thaw_json(spec.request)
    parties, docs, process = data["partes"], data["documentos"], data["processo"]
    changes = [
        {"portal": "portal-b"},
        {"processo": {**process, "classe": "8"}},
        {"processo": {**process, "assuntos": ["11", "10"]}},
        {"processo": {**process, "competencia": {"id": 4}}},
        {"processo": {**process, "tutela_liminar": True}},
        {"partes": [parties[1], parties[0], parties[2]]},
        {"partes": [{**parties[0], "nome": "Outra Pessoa Fictícia"}, *parties[1:]]},
        {"partes": [{**parties[0], "representantes": [{"nome": "Defensor Fictício"}]}, *parties[1:]]},
        {"documentos": [docs[0], docs[2], docs[1]]},
        {"documentos": [{**docs[0], "descricao": "Outra"}, *docs[1:]]},
        {"documentos": [docs[0], {**docs[1], "numero": "2"}, docs[2]]},
        {"documentos": [docs[0], {**docs[1], "tipo": "Procuração"}, docs[2]]},
    ]
    hashes = {spec.model_validate({**dict(spec), "request": {**data, **change}}).draft_hash for change in changes}
    assert base not in hashes
    assert len(hashes) == len(changes)
    for key in ("tenant", "court", "user"):
        assert spec.model_validate({**dict(spec), key: "outra-identidade"}).draft_hash != base
    assert spec.model_validate({**dict(spec), "request": dict(reversed(data.items()))}).draft_hash == base


# Store


def test_jobs_are_idempotent_per_key_and_refuse_other_content(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    assert (job.state, job.kind, job.draft_hash, job.remote_draft_id) == ("queued", "inicial", spec.draft_hash, None)
    assert store.create_or_get_job(spec, idempotency_key="key-1").id == job.id
    assert store.spec("office-a", job.id) == spec
    for other in (
        spec.model_copy(update={"court": "court-b"}),
        spec.model_copy(update={"user": "lawyer-2"}),
        other_portal(spec, "portal-b"),
    ):
        with pytest.raises(InputError, match="idempotência"):
            store.create_or_get_job(other, idempotency_key="key-1")
    intermediate = FilingDraft(
        tenant="office-a",
        user="lawyer-1",
        portal="portal-a",
        court="court-a",
        process_number="0000001-00.2026.8.17.0001",
        filing_type="peticao",
        attachments=(FilingAttachment(artifact_id="P1", sha256="a" * 64, pages=1),),
    )
    other = store.create_or_get_job(intermediate, idempotency_key="key-2")
    assert other.kind == "intermediaria"
    assert store.spec("office-a", other.id) == intermediate
    assert store.create_or_get_job(spec.model_copy(update={"tenant": "office-b"}), idempotency_key="key-1").id != job.id
    assert store.job("office-b", job.id) is None


def test_creation_is_reserved_before_the_portal_call_and_bound_right_after(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    with pytest.raises(LeaseLost):
        store.reserve_remote_creation("office-a", job.id, "f" * 32)
    token = store.start_preparation("office-a", job.id, OWNER, 30, phases=PHASES).lease_token
    with pytest.raises(FilingBusy):
        store.acquire_lease("office-a", job.id, "runner:other", 30)
    with pytest.raises(FilingBusy):
        store.start_preparation("office-a", job.id, "runner:other", 30)
    assert store.reserve_remote_creation("office-a", job.id, token).state == "creating_remote"
    with pytest.raises(LeaseLost):
        store.reserve_remote_creation("office-a", job.id, token)
    with pytest.raises(InputError):
        store.bind_remote_draft("office-a", job.id, token, "../9001?x=1")
    bound_job = store.bind_remote_draft("office-a", job.id, token, "9001")
    assert (bound_job.state, bound_job.remote_draft_id) == ("preparing", "9001")
    assert store.remote_lock_holder("office-a", "portal-a", "9001") == token
    assert [row["event"] for row in store.audit("office-a", job.id)] == [
        "queued",
        "preparation_started",
        "creating_remote",
        "remote_bound",
    ]


def test_a_remote_id_owned_by_another_job_is_creation_ambiguous_not_needs_human(store, spec):
    bound(store, spec, "key-1", "9001")
    other_id, token = started(store, spec.model_copy(update={"court": "court-b"}), "key-2")
    store.reserve_remote_creation("office-a", other_id, token)
    with pytest.raises(FilingNeedsHuman):
        store.bind_remote_draft("office-a", other_id, token, "9001")
    settled = store.mark_needs_human("office-a", other_id, token, issue("filing_needs_human", owner="user"))
    assert (settled.state, settled.remote_draft_id) == ("creation_ambiguous", None)
    assert settled.issue is not None and settled.issue.code == "filing_creation_ambiguous"
    assert [row["event"] for row in store.audit("office-a", other_id)][-2:] == ["remote_conflict", "creation_ambiguous"]
    candidates = store.remote_candidates("office-a", other_id)
    assert [item["kind"] for item in candidates] == ["remote_conflict"]
    conflict_row = store.audit("office-a", other_id)[-2]
    assert conflict_row["detail"] == candidates[0]["digest"]
    assert all("9001" not in str(row["detail"]) for row in store._read("select detail from preparation_audit"))
    with pytest.raises(InputError):
        store.resolve_needs_human("office-a", other_id, REVIEWER)


def test_preparation_and_deletion_exclude_each_other_on_the_remote_draft(store, spec):
    job_id, token = bound(store, spec)
    with pytest.raises(FilingBusy):
        store.begin_delete("office-a", job_id, "deleter:1", 30)
    with pytest.raises(FilingBusy):
        store.acquire_remote_lock("office-a", "portal-a", "9001", 30)
    store.mark_preparing_failed("office-a", job_id, token, issue("portal_unavailable", retryable=True))
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    deleting = store.begin_delete("office-a", job_id, "deleter:1", 30)
    assert deleting.state == "deleting"
    for attempt in (
        lambda: store.start_preparation("office-a", job_id, OWNER, 30),
        lambda: store.begin_delete("office-a", job_id, "deleter:1", 30),
        lambda: store.begin_delete("office-a", job_id, "deleter:2", 30),
        lambda: store.acquire_lease("office-a", job_id, OWNER, 30),
    ):
        with pytest.raises(FilingBusy):
            attempt()
    with pytest.raises(LeaseLost):
        store.finish_delete("office-a", job_id, "d" * 32, "deleted")
    deleted = store.finish_delete("office-a", job_id, deleting.lease_token, "deleted")
    assert (deleted.state, deleted.lease_token) == ("deleted", None)
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    with pytest.raises(InputError):
        store.start_preparation("office-a", job_id, OWNER, 30)


def test_snapshots_and_audit_are_append_only(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    with closing(sqlite3.connect(store.path, autocommit=True)) as connection:
        for sql in (
            "update preparation_audit set detail = 'P2'",
            "delete from preparation_audit",
            "insert or replace into preparation_audit select id, job_id, event, actor, at, 'P2' from preparation_audit",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(sql)
        for sql in (
            "update preparation_snapshots set payload_json = '{}'",
            "delete from preparation_snapshots",
            "insert or replace into preparation_snapshots select job_id, tenant, '{}' from preparation_snapshots",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                connection.execute(sql)
    assert len(store.audit("office-a", job.id)) == 1
    assert store.spec("office-a", job.id) == spec
    with closing(sqlite3.connect(store.path)) as connection:
        with pytest.raises(sqlite3.OperationalError, match="rowid"):
            connection.execute("select rowid from preparation_snapshots")


def test_a_snapshot_that_no_longer_matches_the_draft_hash_is_refused(store, spec):
    job_id, token = bound(store, spec)
    for phase in PHASES:
        store.record_phase("office-a", job_id, token, phase, "x")
    store._db.execute("update preparation_jobs set draft_hash = ? where id = ?", ("0" * 64, job_id))
    with pytest.raises(FilingSnapshotMismatch):
        store.spec("office-a", job_id)
    with pytest.raises(FilingSnapshotMismatch):
        store.mark_ready("office-a", job_id, token)
    assert store.require_job("office-a", job_id).state == "preparing"


def test_events_page_by_sequence_and_refuse_anything_but_fixed_vocabularies(store, spec):
    job_id, token = started(store, spec)
    for index in range(1, 6):
        store.append_event(
            "office-a", job_id, token, phase="upload_documents", code="document_attached", item_ref=f"doc-{index:02d}"
        )
    events = store.events("office-a", job_id, since_seq=3, limit=2)
    assert [event.seq for event in events] == [4, 5]
    assert [event.item_ref for event in events] == ["doc-02", "doc-03"]
    assert store.events("office-a", job_id, since_seq=7) == []
    assert len(store.events("office-a", job_id, limit=10_000)) == 7
    assert store.events("office-b", job_id) == []
    for bad in (
        {"item_ref": PARTY_NAMES[0]},
        {"item_ref": "fulana-01"},
        {"item_ref": "doc-11144477735"},
        {"item_ref": "peticao.pdf"},
        {"code": "fulana"},
        {"code": "Falha de Fulana"},
        {"phase": "fulana"},
        {"error_code": "fulana_silva"},
        {"error_code": "https://portal.example/x"},
    ):
        with pytest.raises(InputError, match="opacas") as refused:
            store.append_event(
                "office-a", job_id, token, **{"phase": "upload_documents", "code": "document_attached", **bad}
            )
        assert issue_from(refused.value).code == "unexpected"  # our defect: never "fix the data and start over"
    assert len(store.events("office-a", job_id, limit=100)) == 7


def test_issues_keep_only_fixed_codes_and_next_steps(store, spec):
    custom = PortalError(f"{PARTY_NAMES[0]} {CPF}", next_step=f"ligue para {PARTY_NAMES[0]} em https://portal.example")
    found = issue_from(custom)
    assert (found.code, found.next_step) == ("portal_error", ISSUE_NEXT_STEPS["portal_error"])
    assert issue_from(PortalError("x", code="fulana_silva")).code == "unexpected"
    assert issue_from(RuntimeError(CPF)).code == "unexpected"
    with pytest.raises(ValidationError):
        FilingIssue(code="portal_error", retryable=False, owner="agent", next_step=f"fale com {PARTY_NAMES[0]}")
    with pytest.raises(ValidationError):
        FilingIssue(code="fulana_silva", retryable=False, owner="agent")
    with pytest.raises(ValidationError):
        FilingIssue(code="busy", retryable=True, owner="agent", ref=CPF)
    job_id, _ = started(store, spec)
    store.recover_expired_leases(clock=lambda: time.time() + 60)
    store._db.execute("update preparation_jobs set state = 'needs_human' where id = ?", (job_id,))
    for actor in ("11144477735", CPF, "reviewer:1", PARTY_NAMES[0]):
        with pytest.raises(InputError, match="opaca"):
            store.resolve_needs_human("office-a", job_id, actor)
    assert store.resolve_needs_human("office-a", job_id, REVIEWER).state == "preparing_failed"


# Leases and fencing


def test_two_runners_with_the_same_owner_name_cannot_share_a_job(store, spec, portal):
    adapter = Adapter(portal)
    adapter.block = threading.Event()
    first = FilingRunner(store, {"portal-a": adapter}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    second = FilingRunner(store, {"portal-a": adapter}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    try:
        snapshot = first.enqueue(spec, idempotency_key="key-1")
        wait_for(lambda: store.require_job("office-a", snapshot.job_id).state == "preparing")
        with pytest.raises(FilingBusy):
            second.start_or_resume("office-a", snapshot.job_id)
        adapter.block.set()
        assert first.wait(snapshot.job_id, timeout=5)
        assert first.status("office-a", snapshot.job_id).state == "ready"
        assert portal.created == 1
    finally:
        adapter.block.set()
        assert first.shutdown(timeout=5)
        assert second.shutdown(timeout=5)


def test_an_expired_lease_is_never_renewed(store, spec):
    now = 1_000.0
    job_id, token = started(store, spec, now=now)
    assert store.renew_lease("office-a", job_id, token, 30, clock=lambda: now + 10).lease_until == now + 40
    with pytest.raises(LeaseLost):
        store.renew_lease("office-a", job_id, token, 30, clock=lambda: now + 41)
    assert store.require_job("office-a", job_id).lease_until == now + 40


def test_a_zombie_run_changes_nothing_after_recovery_and_a_new_run(store, spec):
    now = 1_000.0
    job_id, old = bound(store, spec, now=now)
    store.record_phase("office-a", job_id, old, "create_draft", "9001", clock=lambda: now)
    assert store.recover_expired_leases(clock=lambda: now + 31) == [("office-a", job_id, "preparing_failed")]
    new = store.start_preparation("office-a", job_id, OWNER, 30, phases=PHASES, clock=lambda: now + 32).lease_token
    assert new != old
    later = lambda: now + 33  # noqa: E731
    zombie_writes = (
        lambda: store.renew_lease("office-a", job_id, old, 30, clock=later),
        lambda: store.record_phase("office-a", job_id, old, "fill_parties", "x", clock=later),
        lambda: store.append_event("office-a", job_id, old, phase="fill_parties", code="party_added", clock=later),
        lambda: store.update_progress("office-a", job_id, old, clock=later),
        lambda: store.mark_ready("office-a", job_id, old, clock=later),
        lambda: store.mark_preparing_failed("office-a", job_id, old, issue("portal_error"), clock=later),
        lambda: store.mark_needs_human("office-a", job_id, old, issue("filing_needs_human"), clock=later),
    )
    for write in zombie_writes:
        with pytest.raises(LeaseLost):
            write()
    assert store.release_lease("office-a", job_id, old) is False
    job = store.require_job("office-a", job_id)
    assert (job.state, job.lease_token, job.remote_draft_id) == ("preparing", new, "9001")
    assert set(job.completed_phases) == {"create_draft"}
    assert store.remote_lock_holder("office-a", "portal-a", "9001") == new


def test_expired_leases_settle_each_in_flight_state(store, spec):
    now = 1_000.0
    jobs = {}
    jobs["creating"], token = started(store, spec.model_copy(update={"court": "c1"}), "k1", now=now)
    store.reserve_remote_creation("office-a", jobs["creating"], token, clock=lambda: now)
    jobs["preparing"], _ = bound(store, spec.model_copy(update={"court": "c2"}), "k2", "9001", now=now)
    jobs["queued"], _ = started(store, spec.model_copy(update={"court": "c3"}), "k3", now=now)
    # A submit and a deletion in progress, as the PR 3 flow and ``begin_delete`` leave them.
    jobs["sending"], _ = bound(store, spec.model_copy(update={"court": "c4"}), "k4", "9002", now=now)
    store._db.execute("update preparation_jobs set state = 'sending' where id = ?", (jobs["sending"],))
    deleting, token = bound(store, spec.model_copy(update={"court": "c5"}), "k5", "9003", now=now)
    store.mark_preparing_failed("office-a", deleting, token, issue("portal_error"), clock=lambda: now)
    jobs["deleting"] = deleting
    store.begin_delete("office-a", deleting, "deleter:1", 30, clock=lambda: now)

    assert store.recover_expired_leases(clock=lambda: now + 29) == []
    recovered = store.recover_expired_leases(clock=lambda: now + 31)
    assert {job_id: state for _, job_id, state in recovered} == {
        jobs["creating"]: "creation_ambiguous",
        jobs["preparing"]: "preparing_failed",
        jobs["sending"]: "ambiguous",
        jobs["queued"]: "preparing_failed",
        jobs["deleting"]: "needs_human",
    }
    assert store.recover_expired_leases(clock=lambda: now + 100) == []
    preparing = store.require_job("office-a", jobs["preparing"])
    assert (preparing.lease_token, preparing.remote_draft_id) == (None, "9001")
    assert preparing.issue is not None and preparing.issue.retryable
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    deleted = store.require_job("office-a", jobs["deleting"])
    assert deleted.issue is not None and deleted.issue.code == "filing_delete_uncertain"
    ambiguous = store.audit("office-a", jobs["sending"])[-1]
    assert (ambiguous["event"], ambiguous["actor"], ambiguous["detail"]) == (
        "lease_expired",
        SYSTEM_ACTOR,
        "sending->ambiguous",
    )
    assert store.events("office-a", jobs["sending"], limit=100)[-1].error_code == "filing_ambiguous"
    assert not hasattr(store, "mark_confirmed")
    assert not hasattr(store, "begin_sending")
    assert not hasattr(store, "finish_sending")


def test_a_remote_id_arriving_after_recovery_is_kept_as_evidence_only(store, spec):
    now = 1_000.0
    job_id, token = started(store, spec, now=now)
    store.reserve_remote_creation("office-a", job_id, token, clock=lambda: now)
    store.recover_expired_leases(clock=lambda: now + 31)
    with pytest.raises(LeaseLost):
        store.bind_remote_draft("office-a", job_id, token, "9001", clock=lambda: now + 32)
    job = store.require_job("office-a", job_id)
    assert (job.state, job.remote_draft_id) == ("creation_ambiguous", None)
    last = store.audit("office-a", job_id)[-1]
    candidate = store.remote_candidates("office-a", job_id)
    assert [(item["kind"], item["remote_draft_id"]) for item in candidate] == [("late_remote_draft", "9001")]
    assert (last["event"], last["actor"], last["detail"]) == ("late_remote_draft", SYSTEM_ACTOR, candidate[0]["digest"])
    assert all("9001" not in str(row["detail"]) for row in store._read("select detail from preparation_audit"))
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    assert store.remote_candidates("office-b", job_id) == []


def test_a_foreign_token_never_writes_evidence(store, spec):
    now = 1_000.0
    job_id, token = started(store, spec, now=now)
    store.reserve_remote_creation("office-a", job_id, token, clock=lambda: now)
    audit = store.audit("office-a", job_id)
    for foreign in ("f" * 32, "", None):
        with pytest.raises(LeaseLost):
            store.bind_remote_draft("office-a", job_id, foreign, "9001", clock=lambda: now)
    store.recover_expired_leases(clock=lambda: now + 31)
    with pytest.raises(LeaseLost):
        store.bind_remote_draft("office-a", job_id, "f" * 32, "9002", clock=lambda: now + 32)
    assert [row["event"] for row in store.audit("office-a", job_id)] == [
        *(row["event"] for row in audit),
        "lease_expired",
    ]
    assert store.remote_candidates("office-a", job_id) == []


def test_a_write_waiting_for_the_lock_rechecks_the_lease_inside_the_transaction(store, spec):
    now = [1_000.0]
    clock = lambda: now[0]  # noqa: E731
    job_id, token = started(store, spec, now=now[0], ttl=30)
    entered = threading.Event()
    with ThreadPoolExecutor(1) as threads:
        with store._lock:
            pending = threads.submit(store.renew_lease, "office-a", job_id, token, 30, clock=clock)
            time.sleep(0.05)  # the renewal now waits for the store lock
            entered.set()
            now[0] += 31  # the lease expires while it waits
        with pytest.raises(LeaseLost):
            pending.result(timeout=5)
    assert entered.is_set()
    assert store.require_job("office-a", job_id).lease_until == 1_030.0


def test_a_standalone_remote_lock_has_one_holder_per_acquisition(store):
    now = 1_000.0
    first = store.acquire_remote_lock("office-a", "portal-a", "9001", 30, clock=lambda: now)
    with pytest.raises(FilingBusy):
        store.acquire_remote_lock("office-a", "portal-a", "9001", 30, clock=lambda: now + 1)
    store.renew_remote_lock("office-a", "portal-a", "9001", first, 30, clock=lambda: now + 20)
    with pytest.raises(LeaseLost):
        store.renew_remote_lock("office-a", "portal-a", "9001", "f" * 32, 30, clock=lambda: now + 21)
    successor = store.acquire_remote_lock("office-a", "portal-a", "9001", 30, clock=lambda: now + 51)
    assert successor != first
    with pytest.raises(LeaseLost):
        store.renew_remote_lock("office-a", "portal-a", "9001", first, 30, clock=lambda: now + 52)
    assert store.release_remote_lock("office-a", "portal-a", "9001", first) is False
    assert store.remote_lock_holder("office-a", "portal-a", "9001") == successor
    assert store.release_remote_lock("office-a", "portal-a", "9001", successor) is True
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None


def test_progress_items_accept_only_the_fixed_kinds(store, spec):
    job_id, token = started(store, spec)
    store.update_progress("office-a", job_id, token, items={"documents": FilingItemCount(done=1, total=2)})
    for kind in ("fulana_silva", "processos", "Documents"):
        with pytest.raises(InputError):
            store.update_progress("office-a", job_id, token, items={kind: FilingItemCount(done=1, total=2)})
    assert set(store.require_job("office-a", job_id).progress["items"]) == {"documents"}
    with pytest.raises(ValidationError):
        FilingProgress(items={"fulana_silva": FilingItemCount(done=0, total=1)})


def test_creation_ambiguous_refuses_automatic_retry_until_reconciled(store, spec, portal):
    now = time.time() - 100
    job_id, token = started(store, spec, now=now)
    store.reserve_remote_creation("office-a", job_id, token, clock=lambda: now)
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER)
    try:
        snapshot = runner.status("office-a", job_id)
        assert (snapshot.state, snapshot.next_action.action, snapshot.next_action.owner) == (
            "creation_ambiguous",
            "reconcile_portal",
            "user",
        )
        assert snapshot.issue is not None and snapshot.issue.code == "filing_creation_ambiguous"
        with pytest.raises(InputError) as refused:
            runner.start_or_resume("office-a", job_id)
        assert refused.value.code == "filing_creation_ambiguous"
        assert portal.created == 0
        with pytest.raises(InputError):
            store.resolve_creation_ambiguous("office-a", job_id, REVIEWER, resolution="bound")
        with pytest.raises(InputError, match="opaca"):
            store.resolve_creation_ambiguous("office-a", job_id, "reviewer:1", resolution="discarded")
        resolved = store.resolve_creation_ambiguous(
            "office-a", job_id, REVIEWER, resolution="bound", remote_draft_id="7001"
        )
        assert (resolved.state, resolved.remote_draft_id) == ("preparing_failed", "7001")
        assert runner.status("office-a", job_id).next_action.action == "resume"
        portal.drafts["7001"] = []
        runner.start_or_resume("office-a", job_id)
        assert runner.wait(job_id, timeout=5)
        assert runner.status("office-a", job_id).state == "ready"
        assert portal.created == 0
        assert portal.drafts["7001"] == [item.sha256 for item in spec.artifacts if item is not None]
    finally:
        assert runner.shutdown(timeout=5)


def test_creation_ambiguous_can_be_discarded_and_queued_again(store, spec):
    now = 1_000.0
    job_id, token = started(store, spec, now=now)
    store.reserve_remote_creation("office-a", job_id, token, clock=lambda: now)
    store.recover_expired_leases(clock=lambda: now + 60)
    with pytest.raises(InputError):
        store.resolve_creation_ambiguous("office-a", job_id, REVIEWER, resolution="discarded", remote_draft_id="1")
    queued = store.resolve_creation_ambiguous("office-a", job_id, REVIEWER, resolution="discarded")
    assert (queued.state, queued.remote_draft_id, queued.issue) == ("queued", None, None)
    assert store.audit("office-a", job_id)[-1]["event"] == "creation_discarded"


# Runner


def test_runner_prepares_in_the_background_and_asks_for_review(runner, spec, portal, store):
    snapshot = run(runner, spec)
    TypeAdapter(FilingStatusSnapshot).validate_python(snapshot)
    assert (snapshot.state, snapshot.kind, snapshot.remote_draft_id) == ("ready", "inicial", "9001")
    assert snapshot.next_action.action == "review_and_approve"
    assert snapshot.progress.completed_phases == PHASES
    assert snapshot.progress.remaining_phases == ()
    assert snapshot.progress.items["documents"].done == snapshot.progress.items["documents"].total == 3
    assert snapshot.issue is None
    refs = [event.item_ref for event in snapshot.events if event.item_ref]
    assert refs == ["party-active-01", "party-passive-02", "party-passive-03", "doc-01", "doc-02", "doc-03"]
    assert [event.seq for event in snapshot.events] == list(range(1, len(snapshot.events) + 1))
    assert runner.status(spec.tenant, snapshot.job_id, since_seq=snapshot.next_since_seq).events == ()
    assert portal.created == 1
    job = store.require_job(spec.tenant, snapshot.job_id)
    assert (job.lease_owner, job.lease_token, job.lease_until) == (None, None, None)
    assert runner.running() == 0
    assert runner.enqueue(spec, idempotency_key="key-1").job_id == snapshot.job_id
    assert portal.created == 1


def test_the_adapter_runs_in_the_callers_credential_scope(runner, spec):
    with credentials.scope("office-a", {"PORTAL_A_USERNAME": "usuario-ficticio"}):
        run(runner, spec)
    assert adapter_of(runner).seen_scope == ("office-a", "usuario-ficticio")


def test_a_failed_run_resumes_from_its_completed_phases_without_a_new_draft(runner, spec, portal):
    adapter = adapter_of(runner)
    adapter.fail_at_document = 2
    snapshot = run(runner, spec)
    assert snapshot.state == "preparing_failed"
    assert snapshot.issue is not None
    assert (snapshot.issue.code, snapshot.issue.retryable) == ("portal_unavailable", True)
    assert snapshot.next_action.action == "resume"
    assert snapshot.progress.completed_phases == ("create_draft", "fill_parties")
    assert "upload_documents" in snapshot.progress.remaining_phases

    adapter.fail_at_document = None
    runner.start_or_resume(spec.tenant, snapshot.job_id)
    assert runner.wait(snapshot.job_id, timeout=5)
    resumed = runner.status(spec.tenant, snapshot.job_id, event_limit=100)
    assert resumed.state == "ready"
    assert portal.created == 1
    assert adapter.calls == ["fill_parties", "upload-1", "upload-2", "upload-3"]
    assert [event.code for event in resumed.events if event.item_ref == "doc-01"] == [
        "document_attached",
        "already_attached",
    ]
    assert any(event.code == "resumed" for event in resumed.events)


def test_ready_needs_every_declared_phase(runner, spec, store):
    adapter_of(runner).stop_after_bind = True
    snapshot = run(runner, spec)
    assert snapshot.state == "preparing_failed"
    assert snapshot.issue is not None and snapshot.issue.code == "filing_incomplete"
    assert snapshot.progress.remaining_phases == PHASES[1:]
    other_id, token = bound(store, spec.model_copy(update={"court": "court-b"}), "key-2", "9100")
    with pytest.raises(InputError) as refused:
        store.mark_ready("office-a", other_id, token)
    assert refused.value.code == "filing_incomplete"
    assert store.require_job("office-a", other_id).state == "preparing"


def test_a_crashed_preparation_is_recovered_and_resumed_without_recreating_the_draft(store, spec, portal):
    now = time.time()
    job_id, token = started(store, spec, owner="runner:dead", now=now - 10, ttl=1)
    store.reserve_remote_creation("office-a", job_id, token, clock=lambda: now - 10)
    store.bind_remote_draft("office-a", job_id, token, portal.create(), clock=lambda: now - 10)
    store.record_phase("office-a", job_id, token, "create_draft", "9001", clock=lambda: now - 10)
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER)
    try:
        assert runner.recover() == [("office-a", job_id, "preparing_failed")]
        runner.start_or_resume("office-a", job_id)
        assert runner.wait(job_id, timeout=5)
        assert runner.status("office-a", job_id).state == "ready"
        assert portal.created == 1
    finally:
        assert runner.shutdown(timeout=5)


def test_an_outcome_that_cannot_be_saved_keeps_the_lease_for_the_recovery(runner, spec, store, monkeypatch):
    adapter_of(runner).fail_at_document = 2

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "mark_preparing_failed", broken)
    snapshot = runner.enqueue(spec, idempotency_key="key-1")
    assert runner.wait(snapshot.job_id, timeout=5)
    job = store.require_job(spec.tenant, snapshot.job_id)
    assert (job.state, job.lease_owner) == ("preparing", OWNER)
    assert job.lease_token is not None
    monkeypatch.undo()
    assert store.recover_expired_leases(clock=lambda: time.time() + 60) == [
        ("office-a", snapshot.job_id, "preparing_failed")
    ]


def test_a_draft_only_portal_hands_the_ready_draft_to_the_lawyer(store, spec, portal):
    runner = FilingRunner(store, {"portal-a": Adapter(portal, modes=("draft_only",))}, owner=OWNER)
    try:
        snapshot = run(runner, spec)
        assert (snapshot.state, snapshot.next_action.action, snapshot.next_action.owner) == (
            "ready",
            "manual_protocol_in_portal",
            "user",
        )
    finally:
        assert runner.shutdown(timeout=5)


def test_a_portal_conflict_needs_a_human_and_is_not_retried(runner, spec, store):
    adapter = adapter_of(runner)
    adapter.conflict = True
    snapshot = run(runner, spec)
    assert (snapshot.state, snapshot.next_action.action) == ("needs_human", "manual_portal_fix")
    assert snapshot.issue is not None and snapshot.issue.code == "filing_needs_human"
    with pytest.raises(FilingNeedsHuman):
        runner.start_or_resume(spec.tenant, snapshot.job_id)
    adapter.conflict = False
    store.resolve_needs_human(spec.tenant, snapshot.job_id, REVIEWER)
    runner.start_or_resume(spec.tenant, snapshot.job_id)
    assert runner.wait(snapshot.job_id, timeout=5)
    assert runner.status(spec.tenant, snapshot.job_id).state == "ready"


def test_known_review_reasons_reach_the_status_without_the_message(runner, spec, store, caplog):
    adapter = adapter_of(runner)
    adapter.conflict = True
    name = FilingIssueDetail(code="nome_divergente", item_ref="party-active-01", fields=("parte.nome",))
    address = FilingIssueDetail(code="endereco_nao_encontrado", fields=("parte.endereco.cep",))
    forged = FilingIssueDetail.model_construct(code=PARTY_NAMES[0], item_ref=CPF, fields=(DESCRIPTION,))
    adapter.details = (name, forged, PARTY_NAMES[0], address, name)
    caplog.set_level(logging.DEBUG)
    snapshot = run(runner, spec)
    assert (snapshot.state, snapshot.next_action.action) == ("needs_human", "manual_portal_fix")
    assert snapshot.issue is not None and snapshot.issue.details == (name, address)
    assert "issue.details" in snapshot.next_action.reason
    rows = [str(tuple(row)) for row in store._read("select * from preparation_jobs")]
    for text in (snapshot.model_dump_json(), *rows, *(record.getMessage() for record in caplog.records)):
        assert not any(secret in text for secret in (*PARTY_NAMES, CPF, DESCRIPTION))
    # The reason does not loosen anything: the job still waits for a person, and only its linked draft can be deleted.
    with pytest.raises(FilingNeedsHuman):
        runner.start_or_resume(spec.tenant, snapshot.job_id)
    assert runner.delete(spec.tenant, snapshot.job_id).state == "deleted"


def test_review_details_only_accept_known_codes_references_and_fields():
    for bad in (
        {"code": PARTY_NAMES[0]},
        {"code": "nome_divergente", "item_ref": PARTY_NAMES[0]},
        {"code": "nome_divergente", "fields": (CPF,)},
        {"code": "nome_divergente", "message": PARTY_NAMES[0]},
    ):
        with pytest.raises(ValidationError):
            FilingIssueDetail(**bad)
    detail = FilingIssueDetail(code="nome_divergente")
    with pytest.raises(ValidationError):
        issue("invalid_input", details=(detail,))
    assert issue_from(FilingNeedsHuman("x", code="portal_error", details=(detail,))).details == ()
    assert len(issue_from(FilingNeedsHuman("x", details=(detail,) * 50)).details) == 1
    old = '{"code":"filing_needs_human","retryable":false,"owner":"user","next_step":%s,"ref":null}'
    stored = old % json.dumps(ISSUE_NEXT_STEPS["filing_needs_human"])
    assert FilingIssue.model_validate_json(stored).details == ()
    assert all(message.strip() and step.strip() for message, step in REVIEW_REASONS.values())


def test_a_conflict_before_the_draft_is_bound_can_neither_resume_nor_delete(store, spec, portal):
    class Early(Adapter):
        def prepare(self, spec, context):
            raise FilingNeedsHuman("x", details=(FilingIssueDetail(code="nome_divergente"),))

    runner = FilingRunner(store, {"portal-a": Early(portal)}, owner=OWNER)
    try:
        snapshot = run(runner, spec)
        assert (snapshot.state, snapshot.remote_draft_id) == ("needs_human", None)
        with pytest.raises(FilingNeedsHuman):
            runner.start_or_resume(spec.tenant, snapshot.job_id)
        with pytest.raises(InputError):
            runner.delete(spec.tenant, snapshot.job_id)
    finally:
        assert runner.shutdown(timeout=5)


def test_a_conflict_while_creating_the_draft_is_creation_ambiguous(runner, spec, portal):
    adapter_of(runner).conflict_while_creating = True
    snapshot = run(runner, spec)
    assert (snapshot.state, snapshot.remote_draft_id) == ("creation_ambiguous", None)
    assert snapshot.next_action.action == "reconcile_portal"
    with pytest.raises(InputError):
        runner.start_or_resume(spec.tenant, snapshot.job_id)
    assert portal.created == 0


def test_unknown_portal_and_kind_are_refused_before_any_job(store, spec, portal):
    adapter = Adapter(portal)
    adapter.capabilities = FilingCapabilities(filing_types=("peticao",))
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER)
    try:
        with pytest.raises(NotSupported):
            runner.enqueue(spec, idempotency_key="key-1")
        with pytest.raises(NotSupported):
            runner.enqueue(other_portal(spec, "portal-z"), idempotency_key="key-1")
        assert store._read("select id from preparation_jobs") == []
    finally:
        assert runner.shutdown(timeout=5)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError(f"{PARTY_NAMES[0]} {CPF} https://portal.example/doc/peticao.pdf"),
        PortalError(f"{PARTY_NAMES[0]}", next_step=f"ligue para {PARTY_NAMES[0]} ({CPF}) em https://portal.example"),
    ],
)
def test_no_personal_data_reaches_events_issues_logs_or_job_rows(runner, spec, store, caplog, error):
    adapter = adapter_of(runner)
    adapter.fail_at_document = 3
    adapter.error = error
    caplog.set_level(logging.DEBUG)
    snapshot = run(runner, spec)
    assert snapshot.issue is not None
    assert snapshot.issue.next_step == ISSUE_NEXT_STEPS[snapshot.issue.code]
    stored = [
        str(tuple(row))
        for table in ("preparation_jobs", "filing_events", "preparation_audit", "remote_draft_locks")
        for row in store._read(f"select * from {table}")
    ]
    texts = [snapshot.model_dump_json(), *stored, *(record.getMessage() for record in caplog.records)]
    secrets = (*PARTY_NAMES, CPF, CNPJ, "529.982.247-25", DESCRIPTION, "peticao.pdf", "portal.example", "lawyer-1")
    leaked = [(secret, text) for text in texts for secret in secrets if secret in text]
    assert leaked == []


def test_shutdown_interrupts_a_run_cleanly_and_the_job_stays_resumable(store, spec, portal):
    adapter = Adapter(portal)
    adapter.block = threading.Event()
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    snapshot = runner.enqueue(spec, idempotency_key="key-1")
    wait_for(lambda: runner.status(spec.tenant, snapshot.job_id).state == "preparing")
    assert runner.status(spec.tenant, snapshot.job_id).next_action.action == "wait"
    stopping = threading.Thread(target=runner.shutdown, kwargs={"timeout": 5})
    stopping.start()
    wait_for(runner._stopping.is_set)
    adapter.block.set()
    stopping.join(5)
    assert runner.shutdown(timeout=5)
    assert runner.running() == 0
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("filing-")]
    job = store.require_job(spec.tenant, snapshot.job_id)
    assert (job.state, job.lease_token) == ("preparing_failed", None)
    assert job.issue is not None and job.issue.code == "filing_interrupted"
    with pytest.raises(FilingBusy):
        runner.start_or_resume(spec.tenant, snapshot.job_id)
    adapter.block = None
    successor = FilingRunner(store, {"portal-a": adapter}, owner="runner:next")
    try:
        successor.start_or_resume(spec.tenant, snapshot.job_id)
        assert successor.wait(snapshot.job_id, timeout=5)
        assert successor.status(spec.tenant, snapshot.job_id).state == "ready"
        assert portal.created == 1
    finally:
        assert successor.shutdown(timeout=5)


def test_shutdown_and_start_are_serialized(store, spec, portal):
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER)
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    with runner._lock:
        stopping = threading.Thread(target=runner.shutdown, kwargs={"timeout": 5})
        stopping.start()
        time.sleep(0.05)
        assert not runner._stopping.is_set()  # shutdown waits for the start in progress
    stopping.join(5)
    with pytest.raises(FilingBusy):
        runner.start_or_resume("office-a", job.id)
    assert store.require_job("office-a", job.id).state == "queued"
    assert runner.running() == 0


def test_the_heartbeat_keeps_a_long_run_alive(store, spec, portal):
    adapter = Adapter(portal)
    blocked = threading.Event()
    release = threading.Event()

    class UploadGate:
        def wait(self, timeout):
            blocked.set()
            release.wait()

    adapter.block = UploadGate()
    now = time.time()
    runner = FilingRunner(
        store, {"portal-a": adapter}, owner=OWNER, lease_seconds=10, heartbeat_seconds=0.05, clock=lambda: now
    )
    try:
        snapshot = runner.enqueue(spec, idempotency_key="key-1")
        assert blocked.wait(5)
        # Only the heartbeat thread can renew while the upload is blocked.
        for _ in range(5):  # advance through 2.5 leases without racing the CI scheduler
            now += 5
            wait_for(lambda expected=now + 10: store.require_job(spec.tenant, snapshot.job_id).lease_until == expected)
            assert runner.status(spec.tenant, snapshot.job_id).state == "preparing"
        release.set()
        assert runner.wait(snapshot.job_id, timeout=5)
        assert runner.status(spec.tenant, snapshot.job_id).state == "ready"
    finally:
        release.set()
        assert runner.shutdown(timeout=5)


# Deletion


def test_delete_removes_the_remote_draft(runner, spec, portal):
    snapshot = run(runner, spec)
    deleted = runner.delete(spec.tenant, snapshot.job_id)
    assert (deleted.state, deleted.next_action.action) == ("deleted", "done")
    assert portal.deleted == ["9001"]
    with pytest.raises(InputError):
        runner.delete(spec.tenant, snapshot.job_id)


def test_two_deletions_in_the_same_runner_exclude_each_other(runner, spec, portal):
    snapshot = run(runner, spec)
    adapter = adapter_of(runner)
    adapter.delete_block = threading.Event()
    first = threading.Thread(target=runner.delete, args=(spec.tenant, snapshot.job_id))
    first.start()
    try:
        wait_for(lambda: runner.status(spec.tenant, snapshot.job_id).state == "deleting")
        assert runner.status(spec.tenant, snapshot.job_id).next_action.action == "wait"
        with pytest.raises(FilingBusy):
            runner.delete(spec.tenant, snapshot.job_id)
        with pytest.raises(FilingBusy):
            runner.start_or_resume(spec.tenant, snapshot.job_id)
    finally:
        adapter.delete_block.set()
        first.join(5)
    assert portal.deleted == ["9001"]
    assert runner.status(spec.tenant, snapshot.job_id).state == "deleted"


def test_an_uncertain_deletion_needs_a_human_and_a_refusal_restores_the_draft(runner, spec, portal):
    snapshot = run(runner, spec)
    adapter = adapter_of(runner)
    adapter.delete_error = FilingRejected("o portal recusou")
    with pytest.raises(FilingRejected):
        runner.delete(spec.tenant, snapshot.job_id)
    assert runner.status(spec.tenant, snapshot.job_id).state == "ready"
    adapter.delete_error = PortalUnavailable("tempo esgotado")
    with pytest.raises(PortalUnavailable):
        runner.delete(spec.tenant, snapshot.job_id)
    after = runner.status(spec.tenant, snapshot.job_id)
    assert (after.state, after.next_action.action) == ("needs_human", "manual_portal_fix")
    assert after.issue is not None and after.issue.code == "filing_delete_uncertain"
    assert portal.deleted == []
    adapter.delete_error = None
    with pytest.raises(InputError) as refused:
        runner.delete(spec.tenant, snapshot.job_id)
    assert refused.value.code == "filing_delete_uncertain"
    assert portal.deleted == []
    store = runner._store
    store.resolve_needs_human(spec.tenant, snapshot.job_id, REVIEWER)
    assert runner.delete(spec.tenant, snapshot.job_id).state == "deleted"
    assert portal.deleted == ["9001"]


def test_a_slow_deletion_keeps_its_lease_and_shutdown_waits_for_it(store, spec, portal):
    adapter = Adapter(portal)
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER, lease_seconds=0.5, heartbeat_seconds=0.05)
    snapshot = run(runner, spec)
    adapter.delete_block = threading.Event()
    deleting = threading.Thread(target=runner.delete, args=(spec.tenant, snapshot.job_id))
    deleting.start()
    try:
        wait_for(lambda: runner.status(spec.tenant, snapshot.job_id).state == "deleting")
        for _ in range(12):  # more than twice the lease: the heartbeat keeps it
            time.sleep(0.1)
            assert runner.status(spec.tenant, snapshot.job_id).state == "deleting"
        assert runner.running() == 1
        assert not runner.shutdown(timeout=0.2)  # still deleting
        with pytest.raises(FilingBusy):
            runner.delete(spec.tenant, snapshot.job_id)
    finally:
        adapter.delete_block.set()
        deleting.join(5)
    assert runner.shutdown(timeout=5)
    assert runner.running() == 0
    assert store.require_job(spec.tenant, snapshot.job_id).state == "deleted"
    assert portal.deleted == ["9001"]


def test_runs_are_tracked_per_acquisition_and_a_failed_thread_start_leaves_none(store, spec, portal, monkeypatch):
    adapter = Adapter(portal)
    adapter.fail_at_document = 2
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER)
    try:
        snapshot = run(runner, spec)
        assert snapshot.state == "preparing_failed"
        assert runner.running() == 0

        def refuse(self):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(threading.Thread, "start", refuse)
        with pytest.raises(RuntimeError):
            runner.start_or_resume(spec.tenant, snapshot.job_id)
        monkeypatch.undo()
        assert runner.running() == 0
        job = store.require_job(spec.tenant, snapshot.job_id)
        assert job.state == "preparing" and job.lease_token is not None  # left to the recovery
        store.recover_expired_leases(clock=lambda: time.time() + 300)
        adapter.fail_at_document = None
        adapter.block = threading.Event()
        runner.start_or_resume(spec.tenant, snapshot.job_id)
        first = store.require_job(spec.tenant, snapshot.job_id).lease_token
        assert set(runner._runs) == {first}
        adapter.block.set()
        assert runner.wait(snapshot.job_id, timeout=5)
        assert runner.running() == 0
        assert runner.status(spec.tenant, snapshot.job_id).state == "ready"
    finally:
        if adapter.block is not None:
            adapter.block.set()
        assert runner.shutdown(timeout=5)


@pytest.mark.parametrize(
    ("state", "modes", "running", "expected"),
    [
        ("queued", ("submit",), True, "wait"),
        ("queued", ("submit",), False, "resume"),
        ("preparing", ("submit",), True, "wait"),
        ("deleting", ("submit",), True, "wait"),
        ("ready", ("submit", "draft_only"), False, "review_and_approve"),
        ("ready", ("draft_only",), False, "manual_protocol_in_portal"),
        ("ambiguous", ("submit",), False, "reconcile_portal"),
        ("creation_ambiguous", ("submit",), False, "reconcile_portal"),
        ("needs_human", ("submit",), False, "manual_portal_fix"),
        ("preparing_failed", ("submit",), False, "resume"),
        ("failed", ("submit",), False, "fix_input"),
        ("submitted", ("submit",), False, "done"),
    ],
)
def test_next_action_follows_state_and_modes(state, modes, running, expected):
    action = next_action(state, modes, None, running=running)
    assert action.action == expected
    assert (action.poll_after_seconds is not None) == (expected == "wait")
    assert next_action("preparing_failed", ("submit",), issue("invalid_input"), running=False).action == "fix_input"


def test_a_second_creation_reservation_does_not_discard_evidence_from_the_first(store, spec):
    now = 1_000.0
    job_id, first = started(store, spec, now=now)
    store.reserve_remote_creation("office-a", job_id, first, clock=lambda: now)
    store.recover_expired_leases(clock=lambda: now + 31)
    store.resolve_creation_ambiguous("office-a", job_id, REVIEWER, resolution="discarded", clock=lambda: now + 32)
    resumed = store.start_preparation("office-a", job_id, OWNER, 30, clock=lambda: now + 33)
    second = str(resumed.lease_token)
    store.reserve_remote_creation("office-a", job_id, second, clock=lambda: now + 33)
    with pytest.raises(LeaseLost):
        store.bind_remote_draft("office-a", job_id, first, "9001", clock=lambda: now + 34)
    current = store.require_job("office-a", job_id)
    assert (current.state, current.lease_token, current.remote_draft_id) == ("creating_remote", second, None)
    assert [(item["kind"], item["remote_draft_id"]) for item in store.remote_candidates("office-a", job_id)] == [
        ("late_remote_draft", "9001")
    ]


def test_shutdown_waits_for_delete_final_status_read(store, spec, portal, monkeypatch):
    adapter = Adapter(portal)
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER)
    snapshot = run(runner, spec)
    in_status, release_status = threading.Event(), threading.Event()
    original_status = runner.status

    def paused_status(tenant, job_id, *, since_seq=0, event_limit=20):
        in_status.set()
        assert release_status.wait(5)
        return original_status(tenant, job_id, since_seq=since_seq, event_limit=event_limit)

    monkeypatch.setattr(runner, "status", paused_status)
    result = {}

    def do_delete():
        result["snapshot"] = runner.delete(spec.tenant, snapshot.job_id)

    deleting = threading.Thread(target=do_delete)
    deleting.start()
    try:
        assert in_status.wait(5)
        shut_done = threading.Event()

        def do_shutdown():
            result["shutdown"] = runner.shutdown(timeout=5)
            shut_done.set()

        stopper = threading.Thread(target=do_shutdown)
        stopper.start()
        assert not shut_done.wait(0.1)
        release_status.set()
        stopper.join(5)
        deleting.join(5)
    finally:
        release_status.set()
    assert result["shutdown"] is True
    assert result["snapshot"].state == "deleted"
    assert runner.running() == 0


# The remote draft's locator: opaque, kept with the ID, handed back to the resuming run, never shown.

LOCATOR = "https://portal.example.invalid/drafts/edit?draft=9001&token=s3cr3t-l0cat0r"


def test_the_locator_is_bound_with_the_id_and_handed_back_to_the_next_run(store, spec, portal):
    job_id, token = started(store, spec)
    store.reserve_remote_creation("office-a", job_id, token)
    job = store.bind_remote_draft("office-a", job_id, token, "9001", locator=LOCATOR)
    assert (job.remote_draft_id, job.remote_draft_locator) == ("9001", LOCATOR)
    assert LOCATOR not in repr(job)
    seen = {}

    class Reader(Adapter):
        def prepare(self, spec, context):
            seen["locator"] = context.remote_draft_locator
            super().prepare(spec, context)

    store.mark_preparing_failed("office-a", job_id, token, issue("portal_unavailable", retryable=True))
    runner = FilingRunner(store, {"portal-a": Reader(portal)}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    portal.drafts["9001"] = []
    runner.start_or_resume("office-a", job_id)
    assert runner.wait(job_id, 5)
    status = runner.status("office-a", job_id, event_limit=100)
    assert seen["locator"] == LOCATOR and status.state == "ready"
    shown = status.model_dump_json() + json.dumps(store.audit("office-a", job_id)) + repr(store.job("office-a", job_id))
    assert LOCATOR not in shown and "s3cr3t" not in shown
    runner.shutdown()


def test_a_locator_must_be_bounded_text_without_control_characters(store, spec):
    job_id, token = started(store, spec)
    store.reserve_remote_creation("office-a", job_id, token)
    for bad in ("", "x" * 5000, "line\nbreak", 42):
        with pytest.raises(InputError):
            store.bind_remote_draft("office-a", job_id, token, "9001", locator=bad)
    assert store.require_job("office-a", job_id).state == "creating_remote"


def test_a_locator_stays_in_its_tenant(store, spec):
    other = spec.model_copy(update={"tenant": "office-b"})
    job_a, token_a = started(store, spec, "key-a")
    store.reserve_remote_creation("office-a", job_a, token_a)
    store.bind_remote_draft("office-a", job_a, token_a, "9001", locator=LOCATOR)
    job_b = store.create_or_get_job(other, idempotency_key="key-b")
    token_b = store.start_preparation("office-b", job_b.id, OWNER, 30, phases=PHASES).lease_token
    store.reserve_remote_creation("office-b", job_b.id, token_b)
    store.bind_remote_draft("office-b", job_b.id, token_b, "9001")  # the same portal number in another office
    assert store.job("office-b", job_a) is None
    assert store.require_job("office-b", job_b.id).remote_draft_locator is None
    assert store.require_job("office-a", job_a).remote_draft_locator == LOCATOR


def test_a_database_from_before_the_locator_column_gains_it_once(tmp_path, spec):
    from jurisync.core.filing import store as store_module

    path = tmp_path / "old.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(store_module.SCHEMA.replace("    remote_draft_locator text,\n", ""))
    with LocalFilingStore(path) as old:
        job_id, token = started(old, spec)
        old.reserve_remote_creation("office-a", job_id, token)
        job = old.bind_remote_draft("office-a", job_id, token, "9001", locator=LOCATOR)
        assert (job.remote_draft_id, job.remote_draft_locator) == ("9001", LOCATOR)  # a new bind keeps its locator
        assert old.require_job("office-a", job_id).state == "preparing"
    with LocalFilingStore(path) as again:  # the migration runs once: opening again changes nothing
        assert again.require_job("office-a", job_id).remote_draft_locator == LOCATOR
