"""Snapshots de pedido com anexos fixados e compatibilidade de leitura do SQLite."""

import json
import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from jurisync.core.errors import InputError, NotFound
from jurisync.core.filing import ArtifactRef, FilingRequestSnapshot, FilingSnapshotMismatch, LocalFilingStore
from jurisync.core.filing.models import thaw_json


@pytest.fixture
def request_data():
    return {
        "portal": "trf5-1g",
        "partes": [{"polo": "ativo", "cpf": "12345678909", "nome": "PESSOA FICTÍCIA"}],
        "processo": {"assuntos": [{"codigo": "11946", "busca": "Assistencial", "nome": "Pessoa com Deficiência"}]},
        "documentos": [{"arquivo": "peticao.pdf", "principal": True}],
    }


def snapshot(request_data):
    return FilingRequestSnapshot(
        tenant="tenant-ficticio",
        user="advogado-ficticio",
        court="TRF5",
        request=request_data,
        artifacts=(ArtifactRef(artifact_id="documento-01", sha256="a" * 64, size_bytes=20, pages=1),),
    )


def test_request_snapshot_pins_owned_content_and_is_idempotent(tmp_path, request_data):
    saved = snapshot(request_data)
    digest = saved.draft_hash
    request_data["processo"]["assuntos"][0]["codigo"] = "90000000"
    assert saved.draft_hash == digest
    assert saved.request["processo"]["assuntos"][0]["codigo"] == "11946"
    with pytest.raises(ValidationError, match="fixar"):
        FilingRequestSnapshot.model_validate({**dict(saved), "artifacts": (None,)})
    db = tmp_path / "jobs.sqlite"
    with LocalFilingStore(db) as store:
        job = store.create_or_get_job(saved, idempotency_key="teste")
    with LocalFilingStore(db) as store:
        assert store.spec(saved.tenant, job.id) == saved
        assert store.create_or_get_job(saved, idempotency_key="teste").id == job.id
        with pytest.raises(InputError, match="idempotência"):
            store.create_or_get_job(snapshot(request_data), idempotency_key="teste")
        with pytest.raises(NotFound):
            store.spec("outro-tenant", job.id)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("drop trigger preparation_snapshots_no_update")
        edited = saved.model_dump()
        edited["version"] = 3
        conn.execute("update preparation_snapshots set payload_json = ?", (json.dumps(edited),))
    with LocalFilingStore(db) as store, pytest.raises(FilingSnapshotMismatch):
        store.spec(saved.tenant, job.id)


@pytest.mark.parametrize("what", ["request", "user", "tenant", "artifact"])
def test_request_hash_refuses_a_changed_snapshot(tmp_path, request_data, what):
    saved = snapshot(request_data)
    db = tmp_path / "jobs.sqlite"
    with LocalFilingStore(db) as store:
        job = store.create_or_get_job(saved, idempotency_key="teste")
    data = saved.model_dump(mode="json")
    if what == "request":
        data["request"]["partes"][0]["nome"] = "OUTRA PESSOA FICTÍCIA"
    elif what == "user":
        data["user"] = "outro-advogado"
    elif what == "tenant":
        data["tenant"] = "outro-tenant"
    else:
        data["artifacts"][0]["sha256"] = "b" * 64
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("drop trigger preparation_snapshots_no_update")
        conn.execute("update preparation_snapshots set payload_json = ?", (json.dumps(data),))
    with LocalFilingStore(db) as store, pytest.raises(FilingSnapshotMismatch):
        store.spec(saved.tenant, job.id)


def test_request_snapshot_rejects_non_json_values(request_data):
    saved = snapshot(request_data)
    data = thaw_json(saved.request)
    data["processo"]["invalido"] = float("nan")
    with pytest.raises(ValidationError):
        snapshot(data)
