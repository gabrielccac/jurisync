import base64
import json
import secrets
import sqlite3
import time

import pyotp
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from jurisync.core.filing import filing_author_message
from jurisync.core.session_pool import LoginDeferred, LoginRejected
from jurisync.hosted import access, cli
from jurisync.hosted.store import Store
from jurisync.hosted.vault import FORMAT, generate_key, load_key

from .test_refused_logins import Portal

TENANT = "office-a"
OTHER = "office-b"
PORTAL = "trf1-1g"
USER = "user@office-a.test"
NUMBER = "P1"
VALUES = {"PJE_A1_PIN": "valor-ficticio"}
FILES = {"PJE_A1_P12": b"arquivo-ficticio"}


@pytest.fixture
def state(tmp_path, monkeypatch):
    key = generate_key()
    monkeypatch.setenv("JURISYNC_HOSTED_DIR", str(tmp_path))
    monkeypatch.setenv("JURISYNC_VAULT_KEY", key)
    vault = cli.open_vault()
    with cli.open_store() as store:
        for tenant in (TENANT, OTHER):
            store.add_tenant(tenant, tenant)
            vault.put(tenant, VALUES, FILES)
        store.add_user(USER, TENANT, "senha-bem-longa")
        yield store, vault, load_key(key)


def create(store, vault, *, tenant=TENANT, number=NUMBER, legacy=False, ref="initial"):
    process_hash, process_key_id = vault.filing_process_seal(tenant, PORTAL, number)
    return store.create_filing_job(
        tenant,
        user=vault.seal(filing_author_message(tenant, USER)),
        portal=PORTAL,
        process_hash=process_hash,
        process_key_id=process_key_id,
        idempotency_key=ref,
        vault=vault,
        process_number=None if legacy else number,
        author=USER,
    )


def prepare(vault, monkeypatch):
    target = vault.root.parent / "new.credential"
    messages = []
    cli.main(["vault", "prepare", "--out", str(target)], say=messages.append)
    credential = target.read_text(encoding="utf-8")
    parsed = json.loads(credential)
    assert parsed["active"] not in " ".join(messages)
    monkeypatch.setenv("JURISYNC_VAULT_KEY", credential)
    return cli.open_vault()


def legacy_credentials(vault, old_key):
    nonce = secrets.token_bytes(12)
    encoded = {name: base64.b64encode(value).decode() for name, value in FILES.items()}
    box = AESGCM(old_key).encrypt(
        nonce, json.dumps({"values": VALUES, "files": encoded}).encode(), f"{FORMAT}-v1:{TENANT}".encode()
    )
    vault._path(TENANT).write_text(
        json.dumps(
            {
                "format": FORMAT,
                "version": 1,
                "tenant": TENANT,
                "nonce": base64.b64encode(nonce).decode(),
                "ciphertext": base64.b64encode(box).decode(),
            }
        ),
        encoding="utf-8",
    )


def legacy_mfa(store, old_key):
    secret = pyotp.random_base32()
    store.enroll_mfa(USER, store.mfa_enrollment(USER), secret, pyotp.TOTP(secret).at(time.time()))
    nonce = secrets.token_bytes(12)
    context = store._mfa_context(TENANT, USER)
    box = AESGCM(old_key).encrypt(nonce, secret.encode(), context.encode())
    envelope = base64.b64encode(nonce + box).decode()
    store._run("update user_mfa set secret = ? where email = ?", envelope, USER)
    return context, secret, envelope


def record(vault, tenant=TENANT):
    return json.loads(vault._path(tenant).read_text(encoding="utf-8"))


def test_cli_rekeys_legacy_and_modern_secrets_and_only_retires_after_all_offices(state, monkeypatch):
    store, vault, old_key = state
    legacy_credentials(vault, old_key)
    context, secret, legacy_secret = legacy_mfa(store, old_key)
    first = create(store, vault, legacy=True)
    snapshot_context = store.filing_snapshot_context(TENANT, first["id"])
    store.remember_filing_snapshot(TENANT, first["id"], vault.encrypt_secret(snapshot_context, '{"test": true}'))
    store._run("update filing_jobs set process_key_id = null, author_ciphertext = null where id = ?", first["id"])
    modern = create(store, vault, tenant=OTHER)
    retired = create(store, vault, tenant=OTHER, number="P2", ref="retired")
    store.remove_tenant(OTHER)
    vault.delete(OTHER)
    assert store.vault_tenants() == {TENANT, OTHER}
    active = prepare(vault, monkeypatch)
    assert active.key_id != vault.key_id
    assert active.get(TENANT) == (VALUES, FILES)
    current = create(store, active, ref="during")
    assert "process_ciphertext" not in current
    assert {row["id"] for row in store.filing_jobs_for_process(TENANT, PORTAL, NUMBER, vault=active)} == {
        first["id"],
        current["id"],
    }
    assert not store.filing_jobs_for_process(TENANT, "another-portal", NUMBER, vault=active)
    assert not store.filing_jobs_for_process(TENANT, PORTAL, "P3", vault=active)
    with pytest.raises(SystemExit, match="pendente"):
        cli.main(["vault", "rotate"], say=lambda _: None)
    assert store.filing_job(OTHER, modern["id"])["process_key_id"] == active.key_id
    assert store.filing_job(OTHER, retired["id"])["process_key_id"] == active.key_id
    assert record(active)["version"] == 1
    assert store._read("select secret from user_mfa")[0]["secret"] == legacy_secret
    target = vault.root.parent / "active.credential"
    with pytest.raises(SystemExit, match="chave anterior"):
        cli.main(["vault", "retire", "--out", str(target)], say=lambda _: None)
    assert not target.exists()
    mapping = vault.root.parent / "processes.json"
    mapping.write_text(json.dumps({first["id"]: "P3"}), encoding="utf-8")
    messages = []
    with pytest.raises(SystemExit, match="pendente"):
        cli.main(["vault", "rotate", "--process-map", str(mapping)], say=messages.append)
    assert "não confere" in " ".join(messages)
    assert "P3" not in " ".join(messages)
    assert store.filing_job(TENANT, first["id"])["process_key_id"] is None
    mapping.write_text(json.dumps({first["id"]: NUMBER}), encoding="utf-8")
    cli.main(["vault", "rotate", "--process-map", str(mapping)], say=messages.append)
    done = record(active)
    cli.main(["vault", "rotate"], say=messages.append)
    assert record(active) == done
    cli.main(["vault", "retire", "--out", str(target)], say=messages.append)
    monkeypatch.setenv("JURISYNC_VAULT_KEY", target.read_text(encoding="utf-8"))
    single = cli.open_vault()
    assert not single.has_old_keys
    assert single.get(TENANT) == (VALUES, FILES)
    assert done["key_id"] == single.key_id
    with pytest.raises(RuntimeError, match="does not open"):
        vault.get(TENANT)
    new_secret = store._read("select secret from user_mfa")[0]["secret"]
    assert new_secret.startswith(single.key_id + ".")
    assert single.decrypt_secret(context, new_secret) == secret
    assert single.decrypt_secret(snapshot_context, store.filing_snapshot(TENANT, first["id"])) == '{"test": true}'
    assert {row["id"] for row in store.filing_jobs_for_process(TENANT, PORTAL, NUMBER, vault=single)} == {
        first["id"],
        current["id"],
    }
    assert create(store, single)["id"] == first["id"]
    assert all(row["process_key_id"] == single.key_id for row in store._read("select * from filing_jobs"))
    archived = store.filing_job(OTHER, retired["id"])
    assert archived["process_hash"] == single.filing_process_seal(OTHER, PORTAL, "P2")[0]
    assert len(store.filing_audit(TENANT, first["id"])) == 1


def test_resume_before_and_after_the_atomic_commit(state, monkeypatch):
    store, previous, old_key = state
    job = create(store, previous)
    context, secret, old_mfa = legacy_mfa(store, old_key)
    active = prepare(previous, monkeypatch)
    store._run("create trigger fail_cutover before insert on vault_rotations begin select raise(abort, 'cutover'); end")
    with pytest.raises(sqlite3.IntegrityError, match="cutover"):
        store.rotate_vault_tenant(active, TENANT, {})
    staged = record(active)
    assert staged["before"]["key_id"] == previous.key_id
    assert staged["after"]["key_id"] == active.key_id
    assert previous.get(TENANT) == (VALUES, FILES)
    assert store.filing_job(TENANT, job["id"])["process_key_id"] == previous.key_id
    assert store._read("select secret from user_mfa")[0]["secret"] == old_mfa
    store._run("drop trigger fail_cutover")

    def interrupted(*args):
        raise OSError("compaction interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(active, "finish_rotation", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            store.rotate_vault_tenant(active, TENANT, {})

    assert "rotation" in record(active)
    with pytest.raises(RuntimeError, match="does not open"):
        previous.get(TENANT)
    assert active.get(TENANT) == (VALUES, FILES)
    assert store.filing_job(TENANT, job["id"])["process_key_id"] == active.key_id
    assert active.decrypt_secret(context, store._read("select secret from user_mfa")[0]["secret"]) == secret
    with Store(store.path) as restarted:
        restarted.rotate_vault_tenant(cli.open_vault(), TENANT, {})
    assert "rotation" not in record(active)
    assert record(active)["key_id"] == active.key_id


def test_active_key_authenticates_envelope_version_and_secret_context(state, monkeypatch):
    _, previous, _ = state
    active = prepare(previous, monkeypatch)
    active.update(TENANT, "ADVBOX_DEVICE_ID", "dispositivo-ficticio")
    assert record(active)["key_id"] == active.key_id
    encrypted = active.encrypt_secret("scope-a", NUMBER)
    with pytest.raises(InvalidTag):
        active.decrypt_secret("scope-b", encrypted)
    with pytest.raises(InvalidTag):
        active.decrypt_secret("scope-a", previous.key_id + encrypted[32:])
    tampered = record(active)
    tampered["key_id"] = previous.key_id
    active._path(TENANT).write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(RuntimeError, match="does not open"):
        active.get(TENANT)


@pytest.mark.parametrize(
    ("rewrite_header", "message"),
    [(False, "unexpected header"), (True, "does not open")],
)
def test_vault_entry_cannot_be_replayed_under_another_tenant(state, rewrite_header, message):
    _, vault, _ = state
    entry = record(vault)
    if rewrite_header:
        entry["tenant"] = OTHER
    vault._path(OTHER).write_text(json.dumps(entry), encoding="utf-8")
    with pytest.raises(RuntimeError, match=message):
        vault.get(OTHER)
    assert vault.get(TENANT) == (VALUES, FILES)


@pytest.mark.parametrize("called_during_rotation", [False, True])
def test_refused_portal_login_stays_blocked_after_the_old_key_is_retired(state, monkeypatch, called_during_rotation):
    store, previous, _ = state
    office = store.tenant(TENANT)
    portal = Portal()
    with access.stored_refusals(store, previous), access.tenant_scope(office, VALUES, FILES):
        for _ in range(3):  # the budget of wrong answers is spent: the credentials are suspended
            with pytest.raises(LoginRejected) as refused:
                portal.pool.check(PORTAL)
    assert refused.value.suspended
    original = store.refusal(TENANT, PORTAL)
    active = prepare(previous, monkeypatch)
    if called_during_rotation:
        with access.stored_refusals(store, active), access.tenant_scope(office, VALUES, FILES):
            with pytest.raises(LoginDeferred) as held:
                portal.pool.check(PORTAL)
            assert held.value.refusals == refused.value.refusals
            assert store.refusal(TENANT, PORTAL)["signature"] != original["signature"]
    cli.main(["vault", "rotate"], say=lambda _: None)
    target = active.root.parent / "active.credential"
    cli.main(["vault", "retire", "--out", str(target)], say=lambda _: None)
    monkeypatch.setenv("JURISYNC_VAULT_KEY", target.read_text(encoding="utf-8"))
    single = cli.open_vault()
    assert not single.has_old_keys
    with access.stored_refusals(store, single), access.tenant_scope(office, VALUES, FILES):
        with pytest.raises(LoginDeferred) as held:
            portal.pool.check(PORTAL)
    assert portal.sent == 3
    assert held.value.refusals == refused.value.refusals
    resealed = store.refusal(TENANT, PORTAL)
    assert resealed.pop("signature") != original.pop("signature")
    assert resealed == original


def test_a_spent_sso_account_stays_held_after_the_old_key_is_retired(state, monkeypatch):
    """The PJe TRF5 logs in with the office's A1 behind the PDPJ's SSO: its state is the account's, sealed apart from
    any portal row, and a rotation that no call touched in between must not lose it."""
    store, previous, _ = state
    office = store.tenant(TENANT)
    portal = Portal()
    with access.stored_refusals(store, previous), access.tenant_scope(office, VALUES, FILES):
        assert access.login_refusals.account("trf5-1g") is not None
        for _ in range(3):
            with pytest.raises(LoginRejected):
                portal.pool.check("trf5-1g")
    (original,) = store.refusal_accounts(TENANT)
    prepare(previous, monkeypatch)
    cli.main(["vault", "rotate"], say=lambda _: None)
    target = previous.root.parent / "active.credential"
    cli.main(["vault", "retire", "--out", str(target)], say=lambda _: None)
    monkeypatch.setenv("JURISYNC_VAULT_KEY", target.read_text(encoding="utf-8"))
    single = cli.open_vault()
    assert not single.has_old_keys
    with access.stored_refusals(store, single), access.tenant_scope(office, VALUES, FILES):
        with pytest.raises(LoginDeferred):
            portal.pool.check("trf5-1g")
    assert portal.sent == 3
    (resealed,) = store.refusal_accounts(TENANT)
    assert resealed["account"] != original["account"] and resealed["secrets"] != original["secrets"]
    assert resealed["counted"] == original["counted"]
