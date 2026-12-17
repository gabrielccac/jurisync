"""Vários integrantes por polo no PJe-JT: referências, retomada sem duplicar e diagnóstico por parte.

Toda pessoa, CPF, CNPJ, endereço e rascunho aqui é inventado.
"""

from collections import Counter
from copy import deepcopy
from typing import cast

import pytest

from jurisync.connectors.pje.kz_filing import KzFilingAdapter, KzFilingApi
from jurisync.connectors.pje.kz_filing.run import KzStoredArtifacts
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.filing import FilingRequestSnapshot, LocalFilingStore, PreparationContext
from jurisync.core.filing.diagnostics import PartyNeedsHuman
from jurisync.core.filing.models import FilingNeedsHuman
from tests.connectors.pje.filing_support import Context, pdf, resume, run_to_end, runner_for, stored
from tests.connectors.pje.kz_filing_fake import ADDRESS, AUTHOR, DEFENDANT, DRAFT_ID, FakeKz

TENANT = "office-test"
KEY = "trt5-1g"
EXTRA_COMPANIES = [
    {"id": 602, "nome": "AUTORA INVENTADA UM LTDA", "cnpj": "22333444000100"},
    {"id": 603, "nome": "AUTORA INVENTADA DOIS LTDA", "cnpj": "33444555000100"},
]
SECOND_DEFENDANT = {"id": 604, "nome": "SEGUNDA RÉ INVENTADA LTDA", "cnpj": "44555666000100"}
EXTRA_PEOPLE = [
    {"id": 510 + index, "nome": f"Pessoa Inventada {name}", "cpf": f"0000000010{index}"}
    for index, name in enumerate(("Um", "Dois", "Três", "Quatro"))
]
ACTIVE = [AUTHOR, EXTRA_COMPANIES[0], *EXTRA_PEOPLE[:2], EXTRA_COMPANIES[1], *EXTRA_PEOPLE[2:]]
PASSIVE = [DEFENDANT, SECOND_DEFENDANT]


def party(pole, row):
    key = "cpf" if "cpf" in row else "cnpj"
    kind = "Física" if key == "cpf" else "Jurídica"
    return {"polo": pole, "tipo_pessoa": kind, "nome": row["nome"], key: row[key]}


def request():
    return {
        "portal": KEY,
        "processo": {
            "jurisdicao": "Salvador",
            "classe": "ATOrd",
            "assuntos": [{"codigo": "14010", "busca": "14010", "nome": "Indenização por Dano Moral"}],
            "valor_causa": "10.000,00",
            "cadastrar_autor": True,
            "estado": "BA",
            "municipio": "Município Fictício",
            "atividade_economica": "Atividade Fictícia",
        },
        "partes": [*(party("ativo", row) for row in ACTIVE), *(party("passivo", row) for row in PASSIVE)],
        "documentos": [{"principal": True, "arquivo": "peticao.pdf", "descricao": "Petição Inicial"}],
    }


@pytest.fixture
def portal():
    fake = FakeKz()
    fake.people.update({row["id"]: deepcopy(row) for row in EXTRA_PEOPLE})
    fake.companies.update({row["id"]: deepcopy(row) for row in (*EXTRA_COMPANIES, SECOND_DEFENDANT)})
    return fake


@pytest.fixture
def artifacts(tmp_path):
    return ArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def store(tmp_path):
    found = LocalFilingStore(tmp_path / "filing.sqlite")
    yield found
    found.close()


def snapshot(artifacts, data):
    ref = stored(artifacts, "peticao.pdf", pdf("peticao"))
    return FilingRequestSnapshot(tenant=TENANT, user="lawyer-test", court="TRT5", request=data, artifacts=(ref,))


def adapter(portal, artifacts, **options):
    return KzFilingAdapter(KzFilingApi(portal.session(), KEY, **options), KzStoredArtifacts(artifacts))


def party_events(status, *codes):
    return [event.item_ref for event in status.events if event.phase == "parties" and event.code in codes]


def included(portal):
    return [body["idPessoa"] for _, path, body, _ in portal.calls if path.endswith("/partes/") and body]


def assert_every_party_once(portal):
    parties = portal.drafts[DRAFT_ID]["parties"]
    assert [row["idPessoa"] for row in parties["ATIVO"]] == [row["id"] for row in ACTIVE]
    assert [row["idPessoa"] for row in parties["PASSIVO"]] == [row["id"] for row in PASSIVE]
    assert all(len(row["representantes"]) == 1 for row in parties["ATIVO"])
    assert len(portal.drafts) == 1


def test_every_party_of_each_pole_is_included_under_the_durable_runner(portal, artifacts, store):
    status = run_to_end(
        runner_for(store, adapter(portal, artifacts, draft_only=True), KEY), snapshot(artifacts, request())
    )
    assert status.state == "ready", status.issue
    assert_every_party_once(portal)
    refs = party_events(status, "party_added")
    assert [ref for ref in refs if ref and ref.startswith("party-")] == [
        "party-active-01",
        "party-passive-01",
        *(f"party-active-{index:02d}" for index in range(2, 8)),
        "party-passive-02",
    ]


@pytest.mark.parametrize("applied", [False, True], ids=["refused", "applied-without-an-answer"])
def test_a_run_that_stops_on_the_second_active_party_resumes_without_doubling(
    portal, artifacts, store, monkeypatch, applied
):
    original, sent = portal.post, Counter()

    def post(draft, rest, body):
        if rest == "partes/":
            sent[body["idPessoa"]] += 1
            if body["idPessoa"] == EXTRA_COMPANIES[0]["id"] and sent[body["idPessoa"]] == 1:
                if applied:
                    original(draft, rest, body)
                raise ConnectionError("conexão fictícia interrompida")
        return original(draft, rest, body)

    monkeypatch.setattr(portal, "post", post)
    spec = snapshot(artifacts, request())
    runner = runner_for(store, adapter(portal, artifacts, draft_only=True), KEY)
    status = run_to_end(runner, spec)
    assert status.state == "preparing_failed" and "parties" not in status.progress.completed_phases
    status = resume(runner, spec, status.job_id)
    assert status.state == "ready", status.issue
    assert_every_party_once(portal)
    assert sent.pop(EXTRA_COMPANIES[0]["id"]) == (1 if applied else 2)
    assert set(sent.values()) == {1}


@pytest.mark.parametrize(("n_active", "n_passive"), [(1, 2), (2, 1), (7, 2)])
def test_companies_first_preserves_each_pole_even_after_a_passive_interruption(
    portal, artifacts, store, monkeypatch, n_active, n_passive
):
    active = [*EXTRA_COMPANIES, AUTHOR, *EXTRA_PEOPLE][:n_active]
    passive = PASSIVE[:n_passive]
    data = request()
    data["partes"] = [*(party("ativo", row) for row in active), *(party("passivo", row) for row in passive)]
    original = portal.post

    def post(draft, rest, body):
        result = original(draft, rest, body)
        if rest == "partes/" and body["idPessoa"] == SECOND_DEFENDANT["id"]:
            raise ConnectionError("Resposta da inclusão perdida")
        return result

    monkeypatch.setattr(portal, "post", post)
    spec = snapshot(artifacts, data)
    runner = runner_for(store, adapter(portal, artifacts, draft_only=True), KEY)
    status = run_to_end(runner, spec)
    if n_passive == 2:
        assert status.state == "preparing_failed", status.issue
        status = resume(runner, spec, status.job_id)
    assert status.state == "ready", status.issue
    assert len(portal.drafts) == 1
    assert Counter(included(portal)) == Counter(row["id"] for row in active + passive)
    for pole, expected in (("ATIVO", active), ("PASSIVO", passive)):
        actual = portal.drafts[DRAFT_ID]["parties"][pole]
        assert [row["idPessoa"] for row in actual] == [row["id"] for row in expected]


@pytest.mark.parametrize(
    ("change", "field", "reason"),
    [
        ({"nome": "Nome Divergente Inventado"}, "parte.nome", "nome_divergente"),
        ({"endereco": {"cep": "40020999", "numero": "1"}}, "parte.endereco.cep", "endereco_nao_encontrado"),
    ],
)
def test_second_defendant_issue_survives_the_job_store(portal, artifacts, store, change, field, reason):
    data = request()
    data["partes"][-1].update(change)
    runner = runner_for(store, adapter(portal, artifacts, draft_only=True), KEY)
    status = run_to_end(runner, snapshot(artifacts, data))
    assert status.state == "needs_human"
    issue = runner.status(TENANT, status.job_id).issue
    assert issue is not None and issue.code == "filing_needs_human"
    (detail,) = issue.details
    assert (detail.item_ref, detail.fields, detail.code) == ("party-passive-02", (field,), reason)
    assert detail.next_step and detail.message
    assert not portal.drafts


def diagnose(portal, artifacts, data, **options):
    context = Context()
    with pytest.raises(PartyNeedsHuman) as caught:
        adapter(portal, artifacts, **options).prepare(snapshot(artifacts, data), cast(PreparationContext, context))
    error = caught.value
    (detail,) = error.details
    ref = detail.item_ref
    assert ("parties", "mismatch", ref, "failed") in context.events
    personal = [value for row in data["partes"] for key in ("nome", "cpf", "cnpj") if (value := row.get(key))]
    personal += [ADDRESS["nroCep"], "40020999", "Nome Divergente"]
    blob = f"{error} {error.next_step} {detail.model_dump_json()} {context.events}"
    assert not any(value in blob for value in personal)
    return detail.item_ref, detail.fields, detail.code, str(error)


def test_a_diverging_name_points_to_the_party(portal, artifacts):
    data = request()
    data["partes"][2]["nome"] = "Nome Divergente Inventado"
    ref, fields, reason, message = diagnose(portal, artifacts, data)
    assert (ref, fields, reason) == ("party-active-03", ("parte.nome",), "nome_divergente")
    assert message.startswith("parte.nome (parte 3 do polo ativo): ")
    assert EXTRA_PEOPLE[0]["id"] not in included(portal)


def test_a_document_without_a_register_points_to_the_party(portal, artifacts):
    del portal.companies[SECOND_DEFENDANT["id"]]
    ref, fields, reason, _ = diagnose(portal, artifacts, request())
    assert (ref, fields, reason) == ("party-passive-02", ("parte.cnpj",), "cadastro_nao_identificado")


def test_the_job_status_carries_the_party_the_field_and_the_reason(portal, artifacts, store):
    data = request()
    data["partes"][3]["nome"] = "Nome Divergente Inventado"
    status = run_to_end(runner_for(store, adapter(portal, artifacts, draft_only=True), KEY), snapshot(artifacts, data))
    assert status.state == "needs_human" and status.issue is not None
    assert [(item.item_ref, item.fields, item.code) for item in status.issue.details] == [
        ("party-active-04", ("parte.nome",), "nome_divergente")
    ]
    assert party_events(status, "mismatch") == ["party-active-04"]
    assert "Inventad" not in status.model_dump_json()


@pytest.mark.parametrize(
    ("address", "field", "reason"),
    [
        ({"cep": "40020999", "numero": "1"}, "parte.endereco.cep", "endereco_nao_encontrado"),
        ({"cep": ADDRESS["nroCep"], "numero": "99"}, "parte.endereco.numero", "endereco_nao_encontrado"),
        (
            {"cep": ADDRESS["nroCep"], "numero": "1", "complemento": "Outra sala"},
            "parte.endereco.complemento",
            "endereco_nao_encontrado",
        ),
        ({"cep": ADDRESS["nroCep"], "numero": "1"}, "parte.endereco", "endereco_ambiguo"),
    ],
)
def test_an_address_outside_the_register_points_to_the_field_before_the_party_is_included(
    portal, artifacts, address, field, reason
):
    if reason == "endereco_ambiguo":
        portal.address_book[EXTRA_COMPANIES[0]["id"]] = [{**ADDRESS, "id": 20}, {**ADDRESS, "id": 21}]
    data = request()
    data["partes"][1]["endereco"] = address
    found = diagnose(portal, artifacts, data)
    assert found[:3] == ("party-active-02", (field,), reason)
    assert EXTRA_COMPANIES[0]["id"] not in included(portal)


def test_a_hosted_run_that_would_register_the_author_names_the_party(portal, artifacts):
    portal.author_registered = False
    found = diagnose(portal, artifacts, request(), draft_only=True)
    assert found[:3] == ("party-active-01", ("parte.cpf",), "cadastro_exige_atualizacao")
    assert not portal.drafts


def test_the_final_check_refers_to_the_party_that_differs(portal, artifacts):
    spec, context = snapshot(artifacts, request()), Context()
    adapter(portal, artifacts).prepare(spec, cast(PreparationContext, context))
    portal.drafts[DRAFT_ID]["parties"]["ATIVO"][1]["nome"] = "Nome Divergente Inventado"
    del context.done["verify"]
    with pytest.raises(FilingNeedsHuman, match="parte-01.parte") as caught:
        adapter(portal, artifacts).prepare(spec, cast(PreparationContext, context))
    (detail,) = caught.value.details
    assert (detail.item_ref, detail.code, detail.fields) == ("party-active-02", "nome_divergente", ("parte.nome",))
    assert context.events[-1] == ("verify", "mismatch", "party-active-02", "failed")
