"""Filing lifecycle against the real SQLite store and an offline adapter."""

import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event

import pytest
from pydantic import ValidationError

from jurisync.core.errors import InputError, NotFound, NotSupported
from jurisync.core.filing import (
    CONFIRMATION_TTL_SECONDS,
    STALE_SENDING_SECONDS,
    FilingAdapter,
    FilingAmbiguous,
    FilingAttachment,
    FilingCapabilities,
    FilingDraft,
    FilingReceipt,
    FilingRejected,
    FilingService,
    FilingSubmitInProgress,
)
from jurisync.hosted import cli
from jurisync.hosted.store import Store
from jurisync.hosted.vault import Vault


class MemoryAdapter(FilingAdapter):
    capabilities = FilingCapabilities(
        filing_types=("peticao", "juntada"),
        max_attachment_pages=20,
        max_attachment_bytes=10_000,
        required_signatures=("A1", "A3"),
    )

    def __init__(self, store):
        self.store = store
        self.prepared = {}
        self.attached = set()
        self.receipts = {}
        self.calls = []
        self.submit_error = None
        self.receipt_missing = False
        self.verify_barrier = None

    def prepare_draft(self, draft_id, draft):
        self.calls.append("prepare")
        if self.prepared.setdefault(draft_id, draft) != draft:
            raise InputError("Draft is bound to a different snapshot")

    def attach_documents(self, draft_id, draft):
        self.calls.append("attach")
        assert self.prepared[draft_id] == draft
        self.attached.add(draft_id)

    def verify_draft(self, draft_id, draft):
        self.calls.append("verify")
        if self.verify_barrier:
            self.verify_barrier.wait()
        return self.prepared.get(draft_id) == draft and draft_id in self.attached

    def submit(self, draft_id, draft):
        self.calls.append("submit")
        job = self.store.filing_job(draft.tenant, draft_id)
        assert job["state"] == "sending"
        assert self.store.filing_audit(draft.tenant, draft_id)[-1]["event"] == "sending"
        if isinstance(self.submit_error, FilingRejected):
            raise self.submit_error
        assert self.prepared.get(draft_id) == draft
        receipt = FilingReceipt(draft_id=draft_id, receipt_ref="a" * 32, protocol_number="P1")
        self.receipts[draft_id] = receipt
        if self.submit_error:
            raise self.submit_error
        return receipt

    def check_receipt(self, draft_id, draft):
        self.calls.append("check")
        if self.receipt_missing:
            return "not_submitted"
        if self.prepared.get(draft_id) == draft:
            return self.receipts.get(draft_id)
        return None


@pytest.fixture
def draft():
    return FilingDraft(
        tenant="office-a",
        user="p1",
        portal="portal-a",
        court="court-a",
        process_number="P1",
        filing_type="juntada",
        attachments=(FilingAttachment(artifact_id="P1", sha256="a" * 64, pages=2),),
    )


@pytest.fixture
def filing(tmp_path, draft):
    with Store(tmp_path / "store.sqlite") as store:
        store.add_tenant(draft.tenant, "P1")
        vault = Vault(tmp_path / "vault", bytes(32))
        for user in ("p1", "p2"):
            store.add_user(user, draft.tenant, "offline-test-password")
            store.set_filing_permission(draft.tenant, user, draft.portal, allow=True, user_ref="a" * 32)
        adapter = MemoryAdapter(store)
        yield store, vault, adapter


def authorized(*, tenant, user, portal):
    return (tenant, portal) == ("office-a", "portal-a") and user in ("p1", "p2")


def service(filing, **kwargs):
    store, vault, adapter = filing
    return FilingService(store, vault, {"portal-a": adapter}, can_file=authorized, **kwargs)


def prepare_and_confirm(filing_service, draft, key="P1"):
    draft_id = filing_service.prepare(draft, subject=draft.user, idempotency_key=key)
    confirmation = filing_service.confirm(draft_id, draft, subject=draft.user)
    return draft_id, confirmation.confirmation_token.get_secret_value()


@pytest.mark.parametrize("legacy", [False, True])
def test_filing_survives_vault_rotation_and_retirement(filing, draft, tmp_path, monkeypatch, legacy):
    store, previous, adapter = filing
    monkeypatch.setenv("JURISYNC_HOSTED_DIR", str(tmp_path))
    monkeypatch.setenv("JURISYNC_VAULT_KEY", previous.rotation_config(retire=True))
    now = time.time()
    old_worker = service(filing, clock=lambda: now)
    draft_id, token = prepare_and_confirm(old_worker, draft)
    if legacy:
        store._run("update filing_jobs set author_ciphertext = null, confirmation_key_id = null where id = ?", draft_id)

    prepared = tmp_path / "rotating.credential"
    cli.main(["vault", "prepare", "--out", str(prepared)], say=lambda _: None)
    monkeypatch.setenv("JURISYNC_VAULT_KEY", prepared.read_text(encoding="utf-8"))
    active = cli.open_vault()
    worker = service((store, active, adapter), clock=lambda: now)
    assert worker.prepare(draft, subject=draft.user, idempotency_key="P1") == draft_id
    impostor = draft.model_copy(update={"user": "p2"})
    with pytest.raises(InputError, match="outro rascunho"):
        worker.prepare(impostor, subject=impostor.user, idempotency_key="P1")
    with pytest.raises(NotFound):
        worker.submit(draft_id, impostor, subject=impostor.user, confirmation_token=token)

    rotate = ["vault", "rotate"]
    if legacy:
        store.remove_user(draft.user)
        messages = []
        with pytest.raises(SystemExit, match="pendente"):
            cli.main(rotate, say=messages.append)
        assert any("autor original" in message for message in messages)
        mapping = tmp_path / "authors.json"
        rotate += ["--author-map", str(mapping)]
        mapping.write_text(json.dumps({draft_id: impostor.user}), encoding="utf-8")
        with pytest.raises(SystemExit, match="pendente"):
            cli.main(rotate, say=lambda _: None)
        mapping.write_text(json.dumps({draft_id: draft.user}), encoding="utf-8")
    cli.main(rotate, say=lambda _: None)
    if legacy:
        store.add_user(draft.user, draft.tenant, "offline-test-password")
        store.set_filing_permission(draft.tenant, draft.user, draft.portal, allow=True, user_ref="a" * 32)
    assert worker.prepare(draft, subject=draft.user, idempotency_key="P1") == draft_id
    retired = tmp_path / "active.credential"
    retire = ["vault", "retire", "--out", str(retired)]
    with pytest.raises(SystemExit, match="confirmações de protocolo válidas"):
        cli.main(retire, say=lambda _: None)
    assert not retired.exists()

    if legacy:
        now += CONFIRMATION_TTL_SECONDS + 1
        monkeypatch.setattr("jurisync.hosted.store.time.time", lambda: now)
        with pytest.raises(InputError, match="expirado"):
            worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    else:
        assert worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token).draft_id == draft_id
    new_draft = draft.model_copy(update={"process_number": "P2"})
    new_id, new_token = prepare_and_confirm(worker, new_draft, key="P2")

    cli.main(retire, say=lambda _: None)
    monkeypatch.setenv("JURISYNC_VAULT_KEY", retired.read_text(encoding="utf-8"))
    single = cli.open_vault()
    assert not single.has_old_keys
    worker = service((store, single, adapter), clock=lambda: now)
    assert worker.prepare(draft, subject=draft.user, idempotency_key="P1") == draft_id
    assert worker.submit(new_id, new_draft, subject=new_draft.user, confirmation_token=new_token).draft_id == new_id
    if legacy:
        renewed = worker.confirm(draft_id, draft, subject=draft.user)
        assert (
            worker.submit(
                draft_id, draft, subject=draft.user, confirmation_token=renewed.confirmation_token.get_secret_value()
            ).draft_id
            == draft_id
        )


def test_strict_models_and_ordered_content_hash(draft):
    with pytest.raises(ValidationError):
        FilingAttachment(artifact_id="P1", sha256="a" * 64, pages="2")
    with pytest.raises(ValidationError):
        FilingAttachment(artifact_id="P1", sha256="a", pages=2)
    with pytest.raises(ValidationError):
        FilingDraft.model_validate({**draft.model_dump(), "unexpected": "P1"})
    with pytest.raises(ValidationError):
        FilingDraft.model_validate({**draft.model_dump(), "attachments": ()})
    with pytest.raises(ValidationError):
        FilingCapabilities(filing_types=("juntada",), required_signatures=("P1",))
    assert FilingDraft.model_validate_json(draft.model_dump_json()) == draft
    other = FilingAttachment(artifact_id="P2", sha256="b" * 64, pages=1)
    ordered = draft.model_copy(update={"attachments": (*draft.attachments, other)})
    reversed_draft = ordered.model_copy(update={"attachments": tuple(reversed(ordered.attachments))})
    expected = '["P1","court-a","juntada",["' + "a" * 64 + '","' + "b" * 64 + '"]]'
    assert ordered.draft_hash == hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assert ordered.draft_hash != reversed_draft.draft_hash


def test_idempotent_prepare_and_one_time_submit_with_complete_audit(filing, draft):
    store, vault, adapter = filing
    worker = service(filing)
    draft_id = worker.prepare(draft, subject=draft.user, idempotency_key="P1")
    assert worker.prepare(draft, subject=draft.user, idempotency_key="P1") == draft_id
    assert adapter.calls == ["prepare", "attach", "verify"]
    confirmation = worker.confirm(draft_id, draft, subject=draft.user)
    assert confirmation.draft_hash == draft.draft_hash
    token = confirmation.confirmation_token.get_secret_value()
    assert token not in repr(confirmation)
    with pytest.raises(InputError):
        worker.confirm(draft_id, draft, subject=draft.user)
    # A different worker can use the token. SQLite is the authority for consumption.
    worker = service(filing)
    receipt = worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == receipt
    assert worker.prepare(draft, subject=draft.user, idempotency_key="P1") == draft_id
    with pytest.raises(InputError):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert adapter.calls.count("submit") == 1

    job = store.filing_job(draft.tenant, draft_id)
    assert job["draft_hash"] == draft.draft_hash
    assert job["receipt_ref"] == receipt.receipt_ref
    assert job["state"] == "submitted"
    assert (job["process_hash"], job["process_key_id"]) == vault.filing_process_seal(
        draft.tenant, draft.portal, draft.process_number
    )
    actor = vault.seal(f"filing-user:{draft.tenant}:{draft.user}")
    events = store.filing_audit(draft.tenant, draft_id)
    assert [(row["event"], row["detail"], row["actor"]) for row in events] == [
        ("draft", "", actor),
        ("ready", "draft", actor),
        ("confirmed", "ready", actor),
        ("sending", "confirmed", actor),
        ("submitted", "sending", actor),
    ]


@pytest.mark.parametrize("attachment_change", [{"sha256": "b" * 64}, {"artifact_id": "P2"}, {"pages": 3}])
def test_original_token_cannot_send_a_changed_attachment(filing, draft, attachment_change):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    changed = draft.model_copy(update={"attachments": (draft.attachments[0].model_copy(update=attachment_change),)})
    assert (draft.draft_hash != changed.draft_hash) == ("sha256" in attachment_change)
    if "sha256" in attachment_change:
        with pytest.raises(InputError, match="idempotência"):
            worker.prepare(changed, subject=changed.user, idempotency_key="P1")
    with pytest.raises(InputError):
        worker.submit(draft_id, changed, subject=draft.user, confirmation_token=token)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "confirmed"
    assert "submit" not in adapter.calls


def test_portal_change_after_confirmation_prevents_submit(filing, draft):
    _, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.attached.clear()
    with pytest.raises(InputError, match="conteúdo revisado"):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert "submit" not in adapter.calls


def test_invalid_expired_cross_user_and_cross_draft_tokens(filing, draft):
    store, _, adapter = filing
    now = 10_000
    worker = service(filing, clock=lambda: now)
    draft_id, token = prepare_and_confirm(worker, draft)
    other_draft = draft.model_copy(update={"process_number": "P2"})
    other_id, _ = prepare_and_confirm(worker, other_draft, key="P2")
    with pytest.raises(InputError, match="Token"):
        worker.submit(other_id, other_draft, subject=draft.user, confirmation_token=token)
    with pytest.raises(InputError, match="Token"):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token + "0")
    with pytest.raises(PermissionError):
        worker.submit(draft_id, draft, subject="p2", confirmation_token=token)
    other_user = draft.model_copy(update={"user": "p2"})
    with pytest.raises(NotFound):
        worker.submit(draft_id, other_user, subject=other_user.user, confirmation_token=token)
    with pytest.raises(InputError, match="idempotência"):
        worker.prepare(other_user, subject=other_user.user, idempotency_key="P1")
    now = int(token.split(".")[0])
    with pytest.raises(InputError, match="expirado"):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "confirmed"
    assert "submit" not in adapter.calls


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError, RuntimeError])
def test_uncertain_submit_blocks_retry_and_allows_read_only_receipt_lookup(filing, draft, error):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.submit_error = error("P2")
    for _ in range(2):
        with pytest.raises(FilingAmbiguous):
            worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert worker.prepare(draft, subject=draft.user, idempotency_key="P1") == draft_id
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == adapter.receipts[draft_id]
    with pytest.raises(InputError):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    with pytest.raises(InputError, match="mesmo conteúdo"):
        worker.prepare(draft, subject=draft.user, idempotency_key="P2")
    assert adapter.calls.count("submit") == 1
    assert store.filing_job(draft.tenant, draft_id)["state"] == "submitted"
    assert [row["event"] for row in store.filing_audit(draft.tenant, draft_id)] == [
        "draft",
        "ready",
        "confirmed",
        "sending",
        "ambiguous",
        "submitted",
    ]


def test_definitive_portal_refusal_is_failed(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.submit_error = FilingRejected("P2")
    with pytest.raises(FilingRejected):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "failed"
    assert store.filing_audit(draft.tenant, draft_id)[-1]["event"] == "failed"


@pytest.mark.parametrize("expected_state", ["ambiguous", "sending"])
def test_receipt_commit_failure_is_ambiguous_and_can_be_checked(filing, draft, expected_state):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    store._run(
        "create trigger reject_submitted_audit before insert on filing_audit "
        "when new.event = 'submitted' "
        + ("or new.event = 'ambiguous' " if expected_state == "sending" else "")
        + "begin select raise(abort, 'test'); end"
    )
    with pytest.raises(FilingAmbiguous, match="recibo"):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    worker = service(filing)
    with pytest.raises(FilingAmbiguous):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    with pytest.raises(sqlite3.IntegrityError):
        worker.check_receipt(draft_id, draft, subject=draft.user)
    assert store.filing_job(draft.tenant, draft_id)["receipt_ref"] is None
    assert store.filing_job(draft.tenant, draft_id)["state"] == expected_state
    assert store.filing_audit(draft.tenant, draft_id)[-1]["event"] == expected_state
    store._run("drop trigger reject_submitted_audit")
    if expected_state == "sending":
        adapter.receipt_missing = True
        assert worker.check_receipt(draft_id, draft, subject=draft.user) is None
        with pytest.raises(InputError, match="mesmo conteúdo"):
            worker.prepare(draft, subject=draft.user, idempotency_key="P2", allow_duplicate=True)
        adapter.receipt_missing = False
    receipt = adapter.receipts[draft_id]
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == receipt
    job = store.filing_job(draft.tenant, draft_id)
    assert job["state"] == "submitted"
    assert job["receipt_ref"] == receipt.receipt_ref
    assert store.filing_audit(draft.tenant, draft_id)[-1]["detail"] == "portal_receipt"
    assert adapter.calls.count("submit") == 1


@pytest.mark.parametrize("lookup_wins", [False, True])
def test_concurrent_submission_and_receipt_lookup_record_one_outcome(filing, draft, monkeypatch, lookup_wins):
    store, _, adapter = filing
    sender, checker = service(filing), service(filing)
    draft_id, token = prepare_and_confirm(sender, draft)
    submit = adapter.submit
    check = adapter.check_receipt
    sent, looked_up = Event(), Event()

    def submit_overlapping(draft_id, draft):
        receipt = submit(draft_id, draft)
        sent.set()
        assert looked_up.wait(timeout=5)
        return receipt

    def check_overlapping(draft_id, draft):
        receipt = check(draft_id, draft)
        if not lookup_wins:
            looked_up.set()
            assert pending.result(timeout=5) == receipt
        return receipt

    monkeypatch.setattr(adapter, "submit", submit_overlapping)
    monkeypatch.setattr(adapter, "check_receipt", check_overlapping)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(sender.submit, draft_id, draft, subject=draft.user, confirmation_token=token)
        try:
            assert sent.wait(timeout=5)
            receipt = checker.check_receipt(draft_id, draft, subject=draft.user)
        finally:
            looked_up.set()
        assert pending.result(timeout=5) == receipt == adapter.receipts[draft_id]
    job = store.filing_job(draft.tenant, draft_id)
    assert job["state"] == "submitted"
    assert job["receipt_ref"] == receipt.receipt_ref
    outcomes = [row["detail"] for row in store.filing_audit(draft.tenant, draft_id) if row["event"] == "submitted"]
    assert outcomes == ["portal_receipt" if lookup_wins else "sending"]


def test_permissions_deny_by_default_and_are_rechecked_after_confirmation(filing, draft):
    store, vault, adapter = filing
    denied = FilingService(store, vault, {"portal-a": adapter})
    with pytest.raises(PermissionError):
        denied.prepare(draft, subject=draft.user, idempotency_key="P1")
    assert adapter.calls == []
    assert store._read("select id from filing_jobs") == []
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    with pytest.raises(PermissionError):
        denied.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    with pytest.raises(PermissionError):
        denied.check_receipt(draft_id, draft, subject=draft.user)
    assert "submit" not in adapter.calls


def test_capabilities_are_checked_before_creating_a_portal_draft(filing, draft):
    _, _, adapter = filing
    worker = service(filing)
    with pytest.raises(NotSupported):
        worker.prepare(draft.model_copy(update={"filing_type": "P2"}), subject=draft.user, idempotency_key="P1")
    large = draft.model_copy(update={"attachments": (draft.attachments[0].model_copy(update={"pages": 21}),)})
    with pytest.raises(InputError, match="páginas"):
        worker.prepare(large, subject=draft.user, idempotency_key="P1")
    assert adapter.calls == []


def test_two_workers_cannot_submit_with_the_same_token(filing, draft):
    store, vault, adapter = filing
    first = service(filing)
    draft_id, token = prepare_and_confirm(first, draft)

    def submit(worker):
        try:
            return worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
        except ValueError:
            return None

    with Store(store.path) as other, ThreadPoolExecutor(2) as workers:
        second = service((other, vault, adapter))
        adapter.verify_barrier = Barrier(2, timeout=5)
        receipts = list(workers.map(submit, [first, second]))
    assert receipts.count(None) == 1
    assert adapter.calls.count("submit") == 1
    assert store.filing_job(draft.tenant, draft_id)["state"] == "submitted"


def test_concurrent_confirmations_with_different_keys_allow_only_one_send(filing, draft):
    store, vault, adapter = filing
    first = service(filing)
    # The same ordered content can be prepared by different users before either confirms.
    other_draft = draft.model_copy(update={"user": "p2"})
    first_id = first.prepare(draft, subject=draft.user, idempotency_key="P1")
    other_id = first.prepare(other_draft, subject=other_draft.user, idempotency_key="P2")

    def confirm(entry):
        worker, draft_id, snapshot = entry
        try:
            return worker.confirm(draft_id, snapshot, subject=snapshot.user)
        except InputError as error:
            assert "mesmo conteúdo" in str(error)
            return None

    with Store(store.path) as other, ThreadPoolExecutor(2) as workers:
        second = service((other, vault, adapter))
        adapter.verify_barrier = Barrier(2, timeout=5)
        entries = [(first, first_id, draft), (second, other_id, other_draft)]
        confirmations = list(workers.map(confirm, entries))
        adapter.verify_barrier = None
        assert confirmations.count(None) == 1
        for (worker, draft_id, snapshot), confirmation in zip(entries, confirmations, strict=True):
            if confirmation is not None:
                with pytest.raises(InputError, match="mesmo conteúdo"):
                    worker.prepare(snapshot, subject=snapshot.user, idempotency_key="P3")
                worker.submit(
                    draft_id,
                    snapshot,
                    subject=snapshot.user,
                    confirmation_token=confirmation.confirmation_token.get_secret_value(),
                )
    assert adapter.calls.count("submit") == 1
    assert len(store._read("select id from filing_jobs")) == 2


def test_submitted_content_requires_audited_duplicate_confirmation(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    with pytest.raises(InputError, match="mesmo conteúdo"):
        worker.prepare(draft, subject=draft.user, idempotency_key="P2")
    duplicate = worker.prepare(draft, subject=draft.user, idempotency_key="P2", allow_duplicate=True)
    with pytest.raises(InputError, match="mesmo conteúdo"):
        worker.confirm(duplicate, draft, subject=draft.user)
    confirmation = worker.confirm(duplicate, draft, subject=draft.user, allow_duplicate=True)
    with pytest.raises(InputError, match="mesmo conteúdo"):
        worker.prepare(draft, subject=draft.user, idempotency_key="P3", allow_duplicate=True)
    worker.submit(
        duplicate, draft, subject=draft.user, confirmation_token=confirmation.confirmation_token.get_secret_value()
    )
    assert adapter.calls.count("submit") == 2
    events = store.filing_audit(draft.tenant, duplicate)
    assert events[3]["event"] == "duplicate_confirmed"
    assert events[3]["actor"] == store.filing_job(draft.tenant, duplicate)["user"]


def test_ambiguous_filing_blocks_retry_until_audited_resolution(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.submit_error = TimeoutError()
    with pytest.raises(FilingAmbiguous):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    adapter.receipts.clear()
    assert worker.check_receipt(draft_id, draft, subject=draft.user) is None
    with pytest.raises(InputError, match="mesmo conteúdo"):
        worker.prepare(draft, subject=draft.user, idempotency_key="P2", allow_duplicate=True)

    adapter.receipt_missing = True
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == "not_submitted"
    assert store.filing_job(draft.tenant, draft_id)["state"] == "ambiguous"
    with pytest.raises(InputError):
        worker.resolve_ambiguous(draft_id, draft, subject=draft.user, confirmed_not_submitted=False)
    with pytest.raises(PermissionError):
        worker.resolve_ambiguous(draft_id, draft, subject="p2", confirmed_not_submitted=True)
    worker.resolve_ambiguous(draft_id, draft, subject=draft.user, confirmed_not_submitted=True)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "failed"
    event = store.filing_audit(draft.tenant, draft_id)[-1]
    assert event["detail"] == "human_not_submitted"
    assert event["actor"] == store.filing_job(draft.tenant, draft_id)["user"]

    adapter.submit_error = None
    new_id, new_token = prepare_and_confirm(worker, draft, key="P2")
    assert new_id != draft_id
    worker.submit(new_id, draft, subject=draft.user, confirmation_token=new_token)


def test_confirmation_expiring_while_waiting_for_sqlite_never_sends(filing, draft, monkeypatch):
    store, _, adapter = filing
    now = 10_000
    worker = service(filing, clock=lambda: now)
    draft_id, token = prepare_and_confirm(worker, draft)
    attempting_write = Event()
    original_write = store._filing_write

    @contextmanager
    def observed_write():
        attempting_write.set()
        with original_write() as db:
            yield db

    monkeypatch.setattr(store, "_filing_write", observed_write)
    with Store(store.path) as blocker, ThreadPoolExecutor(1) as threads:
        with blocker.transaction():
            result = threads.submit(worker.submit, draft_id, draft, subject=draft.user, confirmation_token=token)
            assert attempting_write.wait(timeout=5)
            now = int(token.split(".")[0])
        with pytest.raises(InputError, match="expirado"):
            result.result(timeout=5)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "confirmed"
    assert "submit" not in adapter.calls


def test_expired_confirmation_can_be_renewed_for_the_same_job(filing, draft):
    store, _, adapter = filing
    now = 10_000
    worker = service(filing, clock=lambda: now)
    draft_id, old_token = prepare_and_confirm(worker, draft)
    expiry = int(old_token.split(".")[0])
    now = expiry
    renewed = worker.confirm(draft_id, draft, subject=draft.user)
    new_token = renewed.confirmation_token.get_secret_value()
    assert renewed.draft_id == draft_id
    assert new_token != old_token
    assert store.filing_audit(draft.tenant, draft_id)[-1]["event"] == "confirmation_renewed"
    now = expiry - 1  # Even if the clock moves back, the old token is no longer the current confirmation.
    with pytest.raises(InputError, match="Token"):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=old_token)
    worker.submit(draft_id, draft, subject=draft.user, confirmation_token=new_token)
    assert adapter.calls.count("submit") == 1


def test_managed_confirmation_cannot_enter_sending_without_its_token(filing, draft):
    store, _, _ = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    actor = store.filing_job(draft.tenant, draft_id)["user"]
    with pytest.raises(InputError, match="Token"):
        store.transition_filing_job(draft.tenant, draft_id, "sending", actor=actor)
    worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert store.filing_job(draft.tenant, draft_id)["confirmation_ref"] is None


class WorkerDied(BaseException):
    """The process stops in the middle of a submit: no outcome is recorded."""


def test_a_submit_that_never_recorded_its_outcome_leaves_sending_after_the_grace_period(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.submit_error = WorkerDied()
    with pytest.raises(WorkerDied):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "sending"
    adapter.receipts.clear()
    adapter.receipt_missing = True
    # A recent sending may still be in flight: it stays and the lookup stays inconclusive.
    assert worker.recover_stale_sending(draft_id, draft, subject=draft.user) == "sending"
    assert worker.check_receipt(draft_id, draft, subject=draft.user) is None
    with pytest.raises(InputError):
        worker.resolve_ambiguous(draft_id, draft, subject=draft.user, confirmed_not_submitted=True)

    later = service(filing, clock=lambda: time.time() + STALE_SENDING_SECONDS + 1)
    with pytest.raises(PermissionError):
        later.recover_stale_sending(draft_id, draft, subject="p2")
    assert later.check_receipt(draft_id, draft, subject=draft.user) == "not_submitted"
    assert store.filing_job(draft.tenant, draft_id)["state"] == "ambiguous"
    assert later.recover_stale_sending(draft_id, draft, subject=draft.user) == "ambiguous"
    events = store.filing_audit(draft.tenant, draft_id)
    assert [(row["event"], row["detail"]) for row in events[-2:]] == [
        ("sending", "confirmed"),
        ("ambiguous", "stale_sending"),
    ]
    assert events[-1]["actor"] == store.filing_job(draft.tenant, draft_id)["user"]
    with pytest.raises(FilingAmbiguous):
        later.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    later.resolve_ambiguous(draft_id, draft, subject=draft.user, confirmed_not_submitted=True)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "failed"
    assert adapter.calls.count("submit") == 1


def test_a_draft_only_portal_refuses_confirmation_and_submission(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.capabilities = adapter.capabilities.model_copy(update={"modes": ("draft_only",)})
    with pytest.raises(NotSupported):
        worker.confirm(draft_id, draft, subject=draft.user, replace_confirmation=True)
    with pytest.raises(NotSupported):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "confirmed"
    assert "submit" not in adapter.calls


def hold_submit(adapter, monkeypatch):
    """The portal accepts the filing but its answer only arrives once ``release`` is set; ``entered`` marks the wait."""
    entered, release = Event(), Event()
    submit = adapter.submit

    def slow_submit(draft_id, draft):
        receipt = submit(draft_id, draft)
        entered.set()
        assert release.wait(timeout=5)
        return receipt

    monkeypatch.setattr(adapter, "submit", slow_submit)
    return entered, release


def test_a_submit_in_flight_in_this_process_is_never_declared_stale(filing, draft, monkeypatch):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    entered, release = hold_submit(adapter, monkeypatch)
    with ThreadPoolExecutor(1) as threads:
        pending = threads.submit(worker.submit, draft_id, draft, subject=draft.user, confirmation_token=token)
        try:
            assert entered.wait(timeout=5)
            later = service(filing, clock=lambda: time.time() + STALE_SENDING_SECONDS + 1)
            assert later.recover_stale_sending(draft_id, draft, subject=draft.user) == "sending"
            adapter.receipt_missing = True  # the portal does not show it yet
            assert later.check_receipt(draft_id, draft, subject=draft.user) is None
            adapter.receipt_missing = False
            assert store.filing_job(draft.tenant, draft_id)["state"] == "sending"
        finally:
            release.set()
        receipt = pending.result(timeout=5)
    job = store.filing_job(draft.tenant, draft_id)
    assert (job["state"], job["receipt_ref"]) == ("submitted", receipt.receipt_ref)
    assert store.filing_audit(draft.tenant, draft_id)[-1]["detail"] == "sending"


def test_a_late_receipt_after_another_process_declared_the_submit_stale_is_kept(filing, draft, monkeypatch):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    entered, release = hold_submit(adapter, monkeypatch)
    with ThreadPoolExecutor(1) as threads:
        pending = threads.submit(worker.submit, draft_id, draft, subject=draft.user, confirmation_token=token)
        try:
            assert entered.wait(timeout=5)
            # Another process, which cannot see this one's submit, sweeps it as stale.
            assert store.recover_stale_sending(time.time() + 1) == [(draft.tenant, draft_id)]
            assert store.filing_job(draft.tenant, draft_id)["state"] == "ambiguous"
            # Meanwhile nothing may file the same content again.
            with pytest.raises(InputError, match="mesmo conteúdo"):
                worker.prepare(draft, subject=draft.user, idempotency_key="P2", allow_duplicate=True)
        finally:
            release.set()
        receipt = pending.result(timeout=5)
    job = store.filing_job(draft.tenant, draft_id)
    assert (job["state"], job["receipt_ref"]) == ("submitted", receipt.receipt_ref)
    events = store.filing_audit(draft.tenant, draft_id)
    assert [(row["event"], row["detail"]) for row in events[-3:]] == [
        ("sending", "confirmed"),
        ("ambiguous", "stale_sending"),
        ("submitted", "portal_receipt"),
    ]
    assert adapter.calls.count("submit") == 1


def test_two_concurrent_submits_in_one_process_never_unregister_the_winner(filing, draft, monkeypatch):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    entered, release = hold_submit(adapter, monkeypatch)
    adapter.verify_barrier = Barrier(2, timeout=5)

    def submit():
        try:
            return worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
        except FilingSubmitInProgress:
            return "refused"

    with ThreadPoolExecutor(2) as threads:
        attempts = [threads.submit(submit) for _ in range(2)]
        try:
            assert entered.wait(timeout=5)
            done = [attempt for attempt in attempts if attempt.done()]
            wait_until = time.monotonic() + 5
            while not done and time.monotonic() < wait_until:
                time.sleep(0.01)
                done = [attempt for attempt in attempts if attempt.done()]
            assert [attempt.result() for attempt in done] == ["refused"]
            # The refused attempt left the winner registered: it is still not declared stale.
            later = service(filing, clock=lambda: time.time() + STALE_SENDING_SECONDS + 1)
            assert later.recover_stale_sending(draft_id, draft, subject=draft.user) == "sending"
        finally:
            release.set()
        results = [attempt.result(timeout=5) for attempt in attempts]
    assert sorted(result == "refused" for result in results) == [False, True]
    assert store.filing_job(draft.tenant, draft_id)["state"] == "submitted"
    assert adapter.calls.count("submit") == 1


def test_a_live_slow_submit_keeps_its_sending_job_fresh(filing, draft, monkeypatch):
    store, _, adapter = filing
    worker = service(filing, sending_heartbeat_seconds=0.05)
    draft_id, token = prepare_and_confirm(worker, draft)
    entered, release = hold_submit(adapter, monkeypatch)
    with ThreadPoolExecutor(1) as threads:
        pending = threads.submit(worker.submit, draft_id, draft, subject=draft.user, confirmation_token=token)
        try:
            assert entered.wait(timeout=5)
            sent_at = store.filing_job(draft.tenant, draft_id)["updated"]
            deadline = time.monotonic() + 5
            while store.filing_job(draft.tenant, draft_id)["updated"] <= sent_at + 0.1:
                assert time.monotonic() < deadline
                time.sleep(0.02)
            # Another process sweeping with a cutoff after the submit began finds it alive.
            assert store.recover_stale_sending(sent_at + 0.05) == []
        finally:
            release.set()
        pending.result(timeout=5)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "submitted"
    assert store.touch_sending(draft.tenant, draft_id) is False


def test_a_late_receipt_after_the_lawyer_attested_no_filing_is_kept(filing, draft, monkeypatch):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    entered, release = hold_submit(adapter, monkeypatch)
    with ThreadPoolExecutor(1) as threads:
        pending = threads.submit(worker.submit, draft_id, draft, subject=draft.user, confirmation_token=token)
        try:
            assert entered.wait(timeout=5)
            assert store.recover_stale_sending(time.time() + 1) == [(draft.tenant, draft_id)]
            service(filing).resolve_ambiguous(draft_id, draft, subject=draft.user, confirmed_not_submitted=True)
            assert store.filing_job(draft.tenant, draft_id)["state"] == "failed"
        finally:
            release.set()
        receipt = pending.result(timeout=5)
    job = store.filing_job(draft.tenant, draft_id)
    assert (job["state"], job["receipt_ref"]) == ("submitted", receipt.receipt_ref)
    events = store.filing_audit(draft.tenant, draft_id)
    assert [(row["event"], row["detail"]) for row in events[-3:]] == [
        ("ambiguous", "stale_sending"),
        ("failed", "human_not_submitted"),
        ("submitted", "portal_receipt"),
    ]


def test_a_definitive_failure_is_never_overwritten_by_a_receipt(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.submit_error = FilingRejected("P2")
    with pytest.raises(FilingRejected):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    actor = store.filing_job(draft.tenant, draft_id)["user"]
    with pytest.raises(InputError):
        store.transition_filing_job(
            draft.tenant, draft_id, "submitted", actor=actor, receipt_ref="b" * 32, reconciliation="portal_receipt"
        )
    assert store.filing_job(draft.tenant, draft_id)["state"] == "failed"
    with pytest.raises(InputError):
        worker.check_receipt(draft_id, draft, subject=draft.user)


def test_check_receipt_recovers_a_receipt_available_after_human_not_submitted(filing, draft):
    store, _, adapter = filing
    worker = service(filing)
    draft_id, token = prepare_and_confirm(worker, draft)
    adapter.submit_error = RuntimeError("timeout")
    with pytest.raises(FilingAmbiguous):
        worker.submit(draft_id, draft, subject=draft.user, confirmation_token=token)
    adapter.receipt_missing = True
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == "not_submitted"
    worker.resolve_ambiguous(draft_id, draft, subject=draft.user, confirmed_not_submitted=True)
    assert store.filing_job(draft.tenant, draft_id)["state"] == "failed"
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == "not_submitted"
    late = FilingReceipt(draft_id=draft_id, receipt_ref="c" * 32, protocol_number="P-LATE-00")
    adapter.receipt_missing = False
    adapter.receipts[draft_id] = late
    assert worker.check_receipt(draft_id, draft, subject=draft.user) == late
    job = store.filing_job(draft.tenant, draft_id)
    assert (job["state"], job["receipt_ref"]) == ("submitted", late.receipt_ref)
