"""Offline coverage of the hosted filing job and its audit trail."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from jurisync.hosted.store import Store, digest
from jurisync.hosted.vault import Vault

PORTAL = "trf5-1g"
DRAFT_HASH = digest("P1-draft")
RECEIPT_REF = "a" * 32


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "store.sqlite") as store:
        for tenant in ("office-a", "office-b"):
            store.add_tenant(tenant, tenant)
        yield store


def seal(value):
    return Vault(".", bytes(32)).seal(value)


def actor(tenant, subject="P1"):
    return seal(f"filing-user:{tenant}:{subject}")


def create(store, tenant="office-a", key="P1-key", process_hash=None, vault=None):
    vault = vault if vault is not None else Vault(".", bytes(32))
    sealed, key_id = vault.filing_process_seal(tenant, PORTAL, "P1")
    return store.create_filing_job(
        tenant,
        user=actor(tenant),
        portal=PORTAL,
        process_hash=process_hash if process_hash is not None else sealed,
        process_key_id=key_id,
        idempotency_key=key,
    )


def transition(store, job, state, **values):
    return store.transition_filing_job(job["tenant"], job["id"], state, actor=actor(job["tenant"], "P2"), **values)


@pytest.mark.parametrize("outcome", ["submitted", "ambiguous", "failed"])
def test_filing_lifecycle_and_audit(store, outcome):
    job = create(store)
    assert job["state"] == "draft"
    assert job["created"] == job["updated"]
    assert job["draft_hash"] is job["receipt_ref"] is None
    with pytest.raises(ValueError):
        transition(store, job, "confirmed")
    with pytest.raises(ValueError):
        transition(store, job, "ready")

    assert transition(store, job, "ready", draft_hash=DRAFT_HASH)["draft_hash"] == DRAFT_HASH
    with pytest.raises(ValueError):
        transition(store, job, "confirmed", draft_hash=digest("P2-draft"))
    transition(store, job, "confirmed")
    transition(store, job, "sending")
    with pytest.raises(ValueError):
        transition(store, job, "submitted")
    receipt = {"receipt_ref": RECEIPT_REF} if outcome == "submitted" else {}
    saved = transition(store, job, outcome, **receipt)
    assert saved["state"] == outcome
    assert saved["draft_hash"] == DRAFT_HASH
    assert saved["receipt_ref"] == receipt.get("receipt_ref")
    assert saved["created"] == job["created"]
    assert saved["updated"] >= job["updated"]
    assert store.filing_job("office-a", job["id"]) == saved
    with pytest.raises(ValueError):
        transition(store, job, "sending")
    events = store.filing_audit("office-a", job["id"])
    assert [event["event"] for event in events] == ["draft", "ready", "confirmed", "sending", outcome]
    assert [event["detail"] for event in events] == ["", "draft", "ready", "confirmed", "sending"]
    assert [event["actor"] for event in events] == [actor("office-a"), *([actor("office-a", "P2")] * 4)]
    assert events[0]["at"] == saved["created"]
    assert events[-1]["at"] == saved["updated"]


def test_idempotency_and_isolation_are_scoped_to_the_office(store):
    first = create(store)
    ready = transition(store, first, "ready", draft_hash=DRAFT_HASH)
    assert create(store) == ready
    assert len(store.filing_audit("office-a", first["id"])) == 2
    second = create(store, "office-b")
    assert first["id"] != second["id"]
    assert first["process_hash"] != second["process_hash"]
    assert first["user"] != second["user"]
    assert first["idempotency_key"] != second["idempotency_key"]
    assert store.filing_job("office-b", first["id"]) is None
    assert store.filing_audit("office-b", first["id"]) == []
    with pytest.raises(ValueError):
        transition(store, {**first, "tenant": "office-b"}, "confirmed")
    assert store.filing_job("office-a", first["id"]) == ready
    with pytest.raises(ValueError, match="vault seals"):
        create(store, key="P2-key", process_hash="P1")


def test_a_removed_office_id_cannot_be_assigned_again(store):
    job = create(store)
    store.remove_tenant("office-a")
    with Store(store.path) as operator:
        with pytest.raises(ValueError, match="reserved"):
            operator.add_tenant("office-a", "P2")
        with pytest.raises(ValueError, match="hosted tenant"):
            create(operator)
        assert operator.filing_job("office-a", job["id"]) == job
        assert len(operator.filing_audit("office-a", job["id"])) == 1


@pytest.mark.parametrize(
    "sql",
    [
        "insert into tenants (id, name, created) values ('office-a', 'P2', 0)",
        "update tenants set id = 'office-a' where id = 'office-b'",
    ],
)
def test_sql_cannot_reassign_a_removed_office_id(store, sql):
    store.remove_tenant("office-a")
    with closing(sqlite3.connect(store.path)) as other:
        with pytest.raises(sqlite3.IntegrityError, match="reserved"):
            other.execute(sql)
    assert store.tenant("office-a") is None


def test_migration_reserves_removed_office_ids_and_preserves_legacy_jobs(store):
    removed, active = create(store), create(store, "office-b")
    with closing(sqlite3.connect(store.path, autocommit=True)) as old:
        old.execute("drop trigger if exists reserve_removed_tenant_id")
        old.execute("drop trigger if exists reject_retired_tenant_insert")
        old.execute("drop trigger if exists reject_retired_tenant_update")
        old.execute("drop table if exists retired_tenant_ids")
        old.execute("drop index if exists filing_jobs_by_process")
        if "process_key_id" in {column[1] for column in old.execute("pragma table_info(filing_jobs)")}:
            old.execute("alter table filing_jobs drop column process_key_id")
        old.execute("delete from tenants where id = 'office-a'")
    with Store(store.path) as upgraded:
        with pytest.raises(ValueError, match="reserved"):
            upgraded.add_tenant("office-a", "P2")
        for job in (removed, active):
            migrated = upgraded.filing_job(job["tenant"], job["id"])
            assert migrated == {**job, "process_key_id": None}
            assert len(upgraded.filing_audit(job["tenant"], job["id"])) == 1
        assert create(upgraded, "office-b")["id"] == active["id"]


def test_process_seals_store_the_id_of_the_key_that_created_them(store):
    first_vault, rotated_vault = Vault(".", bytes(32)), Vault(".", bytes([1]) * 32)
    first_hash = first_vault.seal(f"filing-process:office-a:{PORTAL}:P1")
    rotated_hash = rotated_vault.seal(f"filing-process:office-a:{PORTAL}:P1")
    assert first_vault.filing_process_seal("office-a", PORTAL, "P1")[0] == first_hash
    assert rotated_vault.filing_process_seal("office-a", PORTAL, "P1")[0] == rotated_hash
    before = create(store, key="P1-key", vault=first_vault)
    after = create(store, key="P2-key", vault=rotated_vault)
    assert before["process_hash"] != after["process_hash"]
    assert before["process_key_id"] != after["process_key_id"]
    assert create(store, key="P3-key", vault=first_vault)["process_key_id"] == before["process_key_id"]
    assert store.filing_job("office-a", after["id"])["process_key_id"] == after["process_key_id"]


def test_two_workers_create_one_draft_and_only_one_enters_sending(store):
    both_ready = threading.Barrier(2, timeout=5)

    def create_together(worker):
        both_ready.wait()
        return create(worker)

    def send_together(worker):
        both_ready.wait()
        try:
            return transition(worker, job, "sending")["state"]
        except ValueError:
            return None

    with Store(store.path) as other, ThreadPoolExecutor(2) as workers:
        job, duplicate = workers.map(create_together, [store, other])
        assert job == duplicate
        transition(store, job, "ready", draft_hash=DRAFT_HASH)
        transition(store, job, "confirmed")
        assert set(workers.map(send_together, [store, other])) == {None, "sending"}
    assert [row["event"] for row in store.filing_audit("office-a", job["id"])] == [
        "draft",
        "ready",
        "confirmed",
        "sending",
    ]


def test_audit_rows_cannot_be_changed_removed_or_replaced(store):
    job = create(store)
    rows = store.filing_audit("office-a", job["id"])
    with closing(sqlite3.connect(store.path, autocommit=True)) as connection:
        for sql in (
            "update filing_audit set detail = 'P2'",
            "delete from filing_audit",
            "insert or replace into filing_audit select id, job_id, event, actor, at, 'P2' from filing_audit",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(sql)
    store.remove_tenant("office-a")
    assert store.tenant("office-a") is None
    assert store.filing_audit("office-a", job["id"]) == rows
    with pytest.raises(ValueError):
        transition(store, job, "ready", draft_hash=DRAFT_HASH)


def test_an_audit_insert_failure_rolls_back_the_job_change(store):
    job = create(store)
    store._run("create trigger reject_audit before insert on filing_audit begin select raise(abort, 'test'); end")
    with pytest.raises(sqlite3.IntegrityError, match="test"):
        transition(store, job, "ready", draft_hash=DRAFT_HASH)
    assert store.filing_job("office-a", job["id"]) == job
    assert len(store.filing_audit("office-a", job["id"])) == 1
    assert store._run("pragma synchronous")[0][0] == 1


def test_a_stale_sending_job_moves_to_ambiguous_and_a_live_one_stays(store):
    stale, live = create(store), create(store, key="P2-key")
    for job in (stale, live):
        transition(store, job, "ready", draft_hash=digest(job["id"]))
        transition(store, job, "confirmed")
        transition(store, job, "sending")
    sent_at = store.filing_job("office-a", live["id"])["updated"]
    with pytest.raises(ValueError, match="vault seal"):
        store.mark_sending_ambiguous("office-a", stale["id"], actor="P1", stale_before=sent_at + 1)
    assert (
        store.mark_sending_ambiguous("office-a", stale["id"], actor=actor("office-a"), stale_before=sent_at - 60)
        is None
    )
    assert store.filing_job("office-a", stale["id"])["state"] == "sending"
    store._run("update filing_jobs set updated = updated - 3600 where id = ?", stale["id"])
    assert store.mark_sending_ambiguous("office-b", stale["id"], actor=actor("office-b"), stale_before=sent_at) is None

    assert store.recover_stale_sending(sent_at - 60) == [("office-a", stale["id"])]
    assert store.filing_job("office-a", stale["id"])["state"] == "ambiguous"
    assert store.filing_job("office-a", live["id"])["state"] == "sending"
    last = store.filing_audit("office-a", stale["id"])[-1]
    assert (last["event"], last["detail"], last["actor"]) == ("ambiguous", "stale_sending", "0" * 32)
    assert store.recover_stale_sending(sent_at - 60) == []
    # From ambiguous, the existing reconciliation paths apply.
    transition(store, stale, "submitted", receipt_ref=RECEIPT_REF, reconciliation="portal_receipt")
    assert store.filing_job("office-a", stale["id"])["state"] == "submitted"
