"""One test per finding of the first live TRF5 run (12/2026), each failing on 4719c958.

What the live portal did not prove stays closed: a link without the portal's token reopens a draft only where the
page names it, an unknown certificate holder is a row for a person to check. Every person, CPF, file and draft here is
invented.
"""

import datetime
import json
import logging
import sys
from unittest import mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import jurisync.connectors.pje.filing.run as run
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.parsing import party_row
from jurisync.connectors.pje.filing.payload import validate_fill_payload
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.subjects import SubjectsStep
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core import certificate, credentials
from jurisync.core.filing import FilingDocument
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    TENANT,
    TRF5,
    adapter_for,
    make_spec,
    resume,
    run_to_end,
    runner_for,
)

HOLDER = "Sicrana Titular do Certificado"
HOLDER_CPF = "55566677788"


def failed_before_the_author(server, artifacts, store, adapter=None):
    server.fault("act:r_subject_search", "drop_before")
    runner = runner_for(store, adapter or adapter_for(server, artifacts))
    spec = make_spec(artifacts)
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed" and failed.progress.completed_phases == ("create_draft",)
    return spec, runner, failed


# -- 1. Incluir's link carries no ca token ------------------------------------------------------------------------


def test_live_1_incluir_link_without_a_token_is_kept_but_proves_nothing_on_trf5(server, artifacts, store):
    server.location_without_token = True  # as TRF5 answers Incluir
    server.opens_by_id = True  # even a portal that opens the draft by its ID alone: the page does not name it
    spec, runner, failed = failed_before_the_author(server, artifacts, store)
    locator = store.require_job(TENANT, failed.job_id).remote_draft_locator
    assert locator is not None and "ca=" not in locator and f"idProcesso={failed.remote_draft_id}" in locator
    writes = len(server.writes())
    status = resume(runner, spec, failed.job_id)
    assert (status.state, status.issue.code) == ("needs_human", "filing_needs_human")
    assert server.created == 1 and len(server.writes()) == writes  # no second draft, nothing written
    runner.shutdown()


def test_live_1_a_link_without_a_token_reopens_where_the_page_names_the_draft(server, artifacts, store):
    server.location_without_token = True
    server.opens_by_id = True
    server.names_draft_id = True  # a portal whose draft page names its idProcesso
    spec, runner, failed = failed_before_the_author(server, artifacts, store)
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    assert status.remote_draft_id == failed.remote_draft_id and server.created == 1
    runner.shutdown()


# -- 2. a Não Protocolados link opens the "Dados iniciais" tab, without the subject list -------------------------


def test_live_2_a_draft_reopened_by_its_pending_row_reads_its_subjects(server, artifacts, store):
    server.fault("act:w_char_save", "drop_before")  # stops after the parties: the resume finds it by its author
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed" and "parties" in failed.progress.completed_phases
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    assert server.created == 1
    runner.shutdown()


def test_live_2_the_subjects_of_a_listed_draft_are_read_from_their_tab(server):
    draft = server.new_draft()
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})
    draft.subjects.append("11946")
    t = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    found = PendingStep(t).draft(draft.id, cpf=AUTHOR_CPF, name=AUTHOR)
    assert found is not None and "tab=form" in found.url
    assert SubjectsStep(t).read(found) == (["11946"], True)


# -- 3. TRF5 stores a supporting document's description as its file name without .pdf ---------------------------


def spec_with_description(artifacts, description):
    spec = make_spec(artifacts)
    documents = list(spec.documents)
    first = documents[1]
    documents[1] = FilingDocument(
        role=first.role, doc_type=first.doc_type, description=description, artifact=first.artifact, volume=first.volume
    )
    return spec.model_copy(update={"documents": tuple(documents)})


def test_live_3_a_description_other_than_the_file_stem_is_refused_before_any_request(server, artifacts, store):
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec_with_description(artifacts, "Documento de teste"))
    assert (failed.state, failed.issue.code) == ("preparing_failed", "invalid_input")
    assert server.requests == [] and server.created == 0
    runner.shutdown()


def test_live_3_the_stored_stem_verifies_even_with_accents_left_out(server, artifacts, store):
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))  # descriptions "Laudo Médico Fulana", "Procuração Fulana"
    assert status.state == "ready", status.issue
    draft = server.drafts[status.remote_draft_id]
    assert [doc["description"] for doc in draft.documents[1:]] == ["Laudo Medico Fulana", "Procuracao Fulana"]
    runner.shutdown()


def test_live_3_a_local_payload_with_another_description_is_refused_before_the_login(run_dir):
    payload_path = run_dir / "payload.json"
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    payload["documents"]["supporting"][0]["description"] = "Documento de teste"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="file name without .pdf"):
        validate_fill_payload(payload, files=False)
    with mock.patch.object(run, "logins") as logins, pytest.raises(ValueError, match="file name without .pdf"):
        run.preflight("fill", str(payload_path), str(run_dir / "checkpoint.json"))
    logins.session.assert_not_called()


# -- 4. PJe adds the certificate holder to the active pole -------------------------------------------------------


def holder_run(server, artifacts, store, method, holder):
    """A run whose sessions record ``method`` and ``holder`` as their login (None: a session from the cache)."""
    server.certificate_holder = (HOLDER, HOLDER_CPF, "OAB PE54321")
    server.login_method, server.login_holder = method, holder
    runner = runner_for(store, adapter_for(server, artifacts))
    return runner, run_to_end(runner, make_spec(artifacts))


@pytest.mark.parametrize(
    ("method", "holder", "state"),
    [
        ("certificate_totp", HOLDER_CPF, "ready"),
        ("certificate_totp", None, "needs_human"),
        ("certificate_totp", "99988877766", "needs_human"),
        # PR B: an e-CPF A3 and a password login whose username is a CPF prove the holder too (auth.record).
        ("a3_totp", HOLDER_CPF, "ready"),
        ("a3_totp", None, "needs_human"),
        ("password_totp", HOLDER_CPF, "ready"),
        ("password_totp", None, "needs_human"),
        (None, None, "needs_human"),
    ],
    ids=[
        "a1-holder",
        "a1-holder-unknown",
        "another-holder",
        "a3-holder",
        "a3-e-cnpj-or-unknown",
        "password-cpf-username",
        "password-other-username",
        "cached-session",
    ],
)
def test_live_4_the_certificate_holders_row_is_expected_only_when_the_session_proves_it(
    server, artifacts, store, method, holder, state
):
    runner, status = holder_run(server, artifacts, store, method, holder)
    assert status.state == state, status.issue
    runner.shutdown()


def test_live_4_two_rows_of_the_holder_need_a_person(server, artifacts, store):
    runner, status = holder_run(server, artifacts, store, "certificate_totp", HOLDER_CPF)
    assert status.state == "ready", status.issue
    draft = server.drafts[status.remote_draft_id]
    draft.active.append({"kind": "attorney", "name": HOLDER, "cpf": HOLDER_CPF, "oab": "OAB PE54321"})
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(make_spec(artifacts))
    with adapter.transport() as t:
        found = adapter.inspect(plan, t, PendingStep(t).draft(draft.id, cpf=AUTHOR_CPF, name=AUTHOR), None)
    assert found.parties == "needs_review"
    runner.shutdown()


def self_signed(common_name, person=None):
    """``person``: the CPF of the ICP-Brasil natural person's SAN field (2.16.76.1.3.1), invented."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
    )
    if person is not None:
        text = f"01011990{person}{'0' * 11}{'0' * 15}".encode("ascii")  # no RG, so no issuer
        field = x509.OtherName(
            x509.ObjectIdentifier(certificate.ICP_BRASIL_PERSON), b"\x04" + bytes([len(text)]) + text
        )
        builder = builder.add_extension(x509.SubjectAlternativeName([field]), critical=False)
    return builder.sign(key, hashes.SHA256())


def test_live_4_the_holder_cpf_comes_from_the_e_cpf_in_the_core():
    assert certificate.holder_cpf(self_signed(f"{HOLDER.upper()}:{HOLDER_CPF}")) == HOLDER_CPF
    assert certificate.holder_cpf(self_signed("EMPRESA FICTICIA LTDA")) is None


def test_live_4_the_a1_login_records_its_holder_on_the_session():
    from jurisync.connectors.pje.auth import certificate as cert_login
    from jurisync.connectors.pje.auth.record import certificate_holder

    session = mock.Mock()
    accepted = "61305728408"  # inventado, com DV válido: o campo de PF só é aceito com o CPF conferido
    cert = self_signed(f"{HOLDER.upper()}:{accepted}", person=accepted)
    with (
        mock.patch.object(cert_login, "load_configured", return_value=("key", cert, [])),
        mock.patch.object(cert_login, "_login", return_value=session),
    ):
        assert certificate_holder(cert_login.cert_login("trf5-1g", "JBSWY3DPEHPK3PXP")) == accepted


# -- 5. the author's name stays strict ----------------------------------------------------------------------------


def test_live_5_an_abbreviated_author_name_is_not_the_author():
    row = party_row("FULANA F. DE TESTE - CPF: 123.456.789-09 (AUTOR)")
    assert row is not None and not row.is_author(AUTHOR_CPF, AUTHOR)


# -- diagnostic mode ------------------------------------------------------------------------------------------------


def failure():
    try:
        raise RuntimeError(
            "PJe did not render the draft's subject list at https://pje1g.trf5.jus.br/pje/x?ca=abc CPF 123.456.789-09"
        )
    except RuntimeError as error:
        return error


def test_diagnostics_are_off_by_default_and_never_in_a_hosted_call(caplog):
    caplog.set_level(logging.INFO)
    log = logging.getLogger("test.diagnostics")
    diagnostics.stopped(log, "step stopped", failure())
    assert caplog.messages == ["step stopped (RuntimeError)"]
    diagnostics.enable()
    try:
        with credentials.scope(TENANT, values={diagnostics.ENV: "1"}):
            assert not diagnostics.enabled()
    finally:
        diagnostics.enable(False)


def test_diagnostics_log_code_locations_and_never_the_text(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv(diagnostics.ENV, "1")
    diagnostics.stopped(logging.getLogger("test.diagnostics"), "step stopped", failure())
    [message] = caplog.messages
    assert "test_pje_filing_live_r3.py" in message and "failure" in message and "RuntimeError" in message
    assert "subject list" not in message and "ca=abc" not in message and "123.456.789-09" not in message


def test_the_cli_flag_turns_the_diagnostics_on(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["filing", "--stage", "status", "--checkpoint", "x", "--diagnostics"])
    seen = {}
    monkeypatch.setattr(run, "run_stage", lambda *a, **k: seen.setdefault("on", diagnostics.enabled()) or {})
    monkeypatch.setattr(run, "load_env_file", lambda *a: None)
    try:
        run.main()
    finally:
        diagnostics.enable(False)
    assert seen == {"on": True}
