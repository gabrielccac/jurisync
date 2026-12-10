"""The PJe-JT (KZ) draft flow against an offline REST API (``kz_filing_fake``): local runs, resume, delete, errors.

Every person, CPF, CNPJ, file and draft here is invented.
"""

import json

import pytest

from jurisync.connectors.pje.filing.local import CreationAmbiguous
from jurisync.connectors.pje.kz_filing import KzFilingAdapter, KzFilingApi, plan_from_spec
from jurisync.connectors.pje.kz_filing import run as kz_run
from jurisync.connectors.pje.kz_filing.api import created_id
from jurisync.core.errors import InputError
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.filing.models import FilingAddress, FilingRepresentative
from tests.connectors.pje.filing_support import Context, pdf
from tests.connectors.pje.kz_filing_fake import AUTHOR, DEFENDANT, DRAFT_ID, LAWYER_ID, FakeKz, Response


def payload(**changes):
    base = {
        "portal": "trt5-1g",
        "jurisdicao": "Salvador",
        "classe": "ATOrd",
        "assuntos": ["14010", "13875"],
        "autor": {"nome": AUTHOR["nome"], "cpf": "123.456.789-09"},
        "reu": {"nome": "Empresa Fictícia Ltda", "cnpj": "11.222.333/0001-00"},
        "valorCausa": "10.000,00",
        "justicaGratuita": True,
        "documentos": {
            "principal": {"arquivo": "peticao.pdf", "titulo": "Petição Inicial"},
            "anexos": [{"arquivo": "procuracao.pdf", "titulo": "Procuração", "tipo": 52}],
        },
    }
    base.update(changes)
    return base


@pytest.fixture
def files(tmp_path):
    (tmp_path / "peticao.pdf").write_bytes(pdf("peticao"))
    (tmp_path / "procuracao.pdf").write_bytes(pdf("procuracao"))
    return tmp_path


def write_request(folder, **changes):
    data = payload(**changes)
    names = {"14010": "Indenização por Dano Moral", "13875": "Adicional de Insalubridade"}
    process = {
        "jurisdicao": data["jurisdicao"],
        "classe": data["classe"],
        "assuntos": [{"codigo": code, "nome": names[code], "busca": code} for code in data["assuntos"]],
        "valor_causa": data["valorCausa"],
        "justica_gratuita": data["justicaGratuita"],
        "cadastrar_autor": True,
    }
    main, *supporting = (data["documentos"]["principal"], *data["documentos"]["anexos"])
    request = {
        "portal": data["portal"],
        "processo": process,
        "partes": [{"polo": "ativo", **data["autor"]}, {"polo": "passivo", **data["reu"]}],
        "documentos": [
            {"principal": True, "arquivo": main["arquivo"], "descricao": main.get("titulo", "Petição Inicial")},
            *[
                {"arquivo": doc["arquivo"], "tipo": str(doc.get("tipo") or ""), "descricao": doc.get("titulo")}
                for doc in supporting
            ],
        ],
    }
    path = folder / "pedido.json"
    path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    return str(path)


def login_of(portal):
    sessions = []

    def login(key):
        assert key == "trt5-1g"
        sessions.append(portal.session())
        return sessions[-1]

    login.sessions = sessions  # type: ignore[attr-defined]
    return login


def test_create_fill_prepares_the_whole_draft_and_never_files(files):
    portal = FakeKz()
    login = login_of(portal)
    result = kz_run.create_fill(write_request(files), str(files / "run"), login=login)

    assert result["draftId"] == str(DRAFT_ID) and result["problems"] == []
    assert all(result["checks"].values())
    draft = portal.drafts[DRAFT_ID]
    assert draft["process"]["valorDaCausa"] == 10000.0 and draft["process"]["justicaGratuita"] is True
    assert draft["process"]["processoJT"]["idProcesso"] == DRAFT_ID
    assert [row["assunto"]["codigo"] for row in draft["subjects"]] == ["14010", "13875"]
    assert [row["principal"] for row in draft["subjects"]] == [True, False]
    author = draft["parties"]["ATIVO"][0]
    assert author["idTipoParte"] == 2 and author["representantes"] == [portal.lawyer(LAWYER_ID)]
    assert draft["parties"]["PASSIVO"][0]["idPessoa"] == DEFENDANT["id"]
    assert draft["main"]["idTipoDocumento"] == 12
    assert [row["idDocumentoPrincipal"] for row in draft["documents"]] == [7001]
    assert not any("protocolo" in path or "assinatura" in path for _, path in portal.writes())
    # Every write carried the XSRF cookie's value; the session was closed.
    assert all(headers.get("X-XSRF-TOKEN") for method, _, _, headers in portal.calls if method != "GET")
    assert login.sessions[0].closed
    checkpoint = json.loads((files / "run" / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == "complete" and checkpoint["draftId"] == str(DRAFT_ID)
    assert set(checkpoint["completed"]) == {
        "create_draft",
        "subjects",
        "parties",
        "characteristics",
        "documents",
        "verify",
    }
    steps = (files / "run" / "filing-steps.json").read_text(encoding="utf-8")
    for secret in (AUTHOR["nome"], AUTHOR["cpf"], "peticao.pdf", "Procuração"):
        assert secret not in steps


def test_a_second_run_resumes_without_writing_again(files):
    portal = FakeKz()
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    writes = len(portal.writes())
    result = kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    assert result["problems"] == [] and len(portal.writes()) == writes


def test_phases_reopened_after_a_failure_skip_what_the_draft_already_has(files):
    portal = FakeKz(fail={"POST /documentos/$": 500})
    with pytest.raises(Exception):  # noqa: B017 - the portal's 5xx, retryable
        kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    checkpoint = json.loads((files / "run" / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == "failed" and "documents" not in checkpoint["completed"]
    result = kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    draft = portal.drafts[DRAFT_ID]
    assert result["problems"] == []
    assert len(draft["documents"]) == 1 and len(portal.drafts) == 1  # the petition was not saved twice


def test_pje_adding_the_lawyer_by_itself_is_kept(files):
    portal = FakeKz(auto_lawyer=True)
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    assert not any(path.endswith("porParteAdvogados") for _, path in portal.writes())


def test_a_name_that_differs_from_the_cpf_register_stops_before_the_party(files):
    portal = FakeKz()
    changed = payload()["autor"] | {"nome": "Outra Pessoa Inventada"}
    with pytest.raises(FilingNeedsHuman):
        kz_run.create_fill(write_request(files, autor=changed), str(files / "run"), login=login_of(portal))
    assert portal.drafts[DRAFT_ID]["parties"]["ATIVO"] == []


def test_an_unregistered_cpf_is_registered_from_the_receita_as_the_app_does(files):
    portal = FakeKz(author_registered=False)
    result = kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    assert result["problems"] == []
    assert ("POST", "/pje-comum-api/api/pessoas/fisicas") in portal.writes()


def test_an_unanswered_creation_is_ambiguous_and_never_repeated(files):
    portal = FakeKz(fail={"POST dadosiniciaisautuacao": 502})
    with pytest.raises(CreationAmbiguous):
        kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    with pytest.raises(CreationAmbiguous):
        kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    assert [path for _, path in portal.writes()].count("/pje-comum-api/api/processos/dadosiniciaisautuacao/") == 1


def test_an_expired_token_is_renewed_and_the_call_repeated_once(files):
    portal = FakeKz(fail={"POST assuntos/$": 401})
    result = kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    assert result["problems"] == []
    assert any(path == "/pje-seguranca/api/token/refresh" for _, path, _, _ in portal.calls)


def test_a_changed_payload_is_refused_on_the_same_run(files):
    portal = FakeKz()
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    with pytest.raises(InputError):
        kz_run.create_fill(write_request(files, valorCausa="20.000,00"), str(files / "run"), login=login_of(portal))


def test_an_attachment_type_the_autuacao_does_not_take_is_refused_before_it_is_sent(files):
    portal = FakeKz()
    anexos = [{"arquivo": "procuracao.pdf", "titulo": "Sentença", "tipo": 7}]
    documents = {"principal": {"arquivo": "peticao.pdf", "titulo": "Petição Inicial"}, "anexos": anexos}
    with pytest.raises(InputError):
        kz_run.create_fill(write_request(files, documentos=documents), str(files / "run"), login=login_of(portal))
    assert portal.drafts[DRAFT_ID]["documents"] == []


def test_verify_reports_what_differs(files):
    portal = FakeKz()
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    portal.drafts[DRAFT_ID]["process"]["valorDaCausa"] = 1.0
    portal.drafts[DRAFT_ID]["parties"]["ATIVO"][0]["representantes"] = []
    report = kz_run.verify(write_request(files), str(files / "run"), login=login_of(portal))
    assert report["problems"] == ["advogado", "valor_causa"]
    assert json.loads((files / "run" / "report.json").read_text(encoding="utf-8"))["problems"] == report["problems"]


def test_delete_removes_the_runs_draft_and_confirms(files):
    portal = FakeKz()
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    result = kz_run.delete(str(files / "run"), None, None, login=login_of(portal))
    assert result == {"draftId": str(DRAFT_ID), "deleted": True, "wasListed": True}
    removal = [body for method, path, body, _ in portal.calls if method == "PATCH"]
    assert removal == [[DRAFT_ID]] and DRAFT_ID not in portal.drafts
    checkpoint = json.loads((files / "run" / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == "deleted"


@pytest.mark.parametrize("signed", [False, True])
def test_delete_cleans_draft_documents_only_when_unsigned(files, signed):
    portal = FakeKz(draft_requires_document_cleanup=True)
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    portal.drafts[DRAFT_ID]["documents"][0]["assinado"] = signed
    start = len(portal.writes())
    if signed:
        with pytest.raises(InputError, match="sem assinatura"):
            kz_run.delete(str(files / "run"), None, None, login=login_of(portal))
        assert DRAFT_ID in portal.drafts and len(portal.writes()) == start + 1
    else:
        assert kz_run.delete(str(files / "run"), None, None, login=login_of(portal))["deleted"]
        assert DRAFT_ID not in portal.drafts
        assert [method for method, _ in portal.writes()[start:]] == ["PATCH", "PATCH", "DELETE", "PATCH"]


def test_delete_refuses_another_portal_and_a_foreign_draft_id(files):
    portal = FakeKz()
    kz_run.create_fill(write_request(files), str(files / "run"), login=login_of(portal))
    with pytest.raises(InputError):
        kz_run.delete(None, "123", "trt2-1g", login=login_of(portal))
    with pytest.raises(InputError, match="--portal"):
        kz_run.delete(str(files / "run"), None, "trt1-1g", login=lambda _: pytest.fail("delete fez login"))
    with pytest.raises(InputError):
        kz_run.delete(str(files / "run"), "123", None, login=login_of(portal))
    assert DRAFT_ID in portal.drafts


@pytest.mark.parametrize(
    "changes",
    [
        {"portal": "trt2-1g"},
        {"portal": ["trt5-1g"]},
        {"valorCausa": 1000},
        {"valorCausa": "1000"},
        {"autor": {"nome": "X", "cpf": "123"}},
        {"reu": {"nome": "Y", "cnpj": "123"}},
        {"assuntos": []},
        {"documentos": {"principal": {"arquivo": "peticao.pdf"}, "anexos": [{"arquivo": "procuracao.pdf"}]}},
    ],
)
def test_payload_errors_are_refused_before_any_login(files, changes):
    def login(key):
        raise AssertionError("no login for an invalid payload")

    with pytest.raises(InputError):
        kz_run.create_fill(write_request(files, **changes), str(files / "run"), login=login)


def test_options_lists_what_a_payload_needs(files):
    portal = FakeKz()
    found = kz_run.options("trt5-1g", "Salvador", "ATOrd", "dano", login=login_of(portal))
    assert [item["codigo"] for item in found["assuntos"]] == ["14010"]
    assert found["tipoPeticaoInicial"] == 12 and found["tiposParte"]["idTipoPartePoloAtivo"] == 2
    assert portal.writes() == []


def test_the_adapter_serves_the_core_protocol(files):
    from jurisync.connectors.pje.filing.local import LocalArtifacts
    from jurisync.connectors.pje.kz_filing.plan import spec_from_payload

    local = LocalArtifacts(files / "artifacts", "office-test")
    spec = spec_from_payload(payload(), files, local.put, tenant="office-test")
    portal = FakeKz()
    from jurisync.connectors.pje.filing.adapter import StoredArtifacts

    adapter = KzFilingAdapter(KzFilingApi(portal.session(), "trt5-1g"), StoredArtifacts(local.store))
    assert adapter.capabilities.modes == ("draft_only",) and adapter.capabilities.supports_draft_delete
    context = Context()
    assert adapter.phases(spec)[-1] == "verify"
    adapter.prepare(spec, context)
    assert context.remote == str(DRAFT_ID) and context.done["verify"] == plan_from_spec(spec).fingerprint
    adapter.delete_remote_draft(spec, str(DRAFT_ID))
    assert portal.drafts == {}


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (Response(200, text="Processo incluído: 1772193"), "1772193"),
        (Response(200, 1772193), "1772193"),
        (Response(200, {"id": 1772193}), "1772193"),
    ],
)
def test_the_created_id_is_read_from_any_answer_shape(response, expected):
    assert created_id(response) == expected


@pytest.mark.parametrize(
    "change",
    [
        {"attributes": {"priorities": ("IDOSO", "Idoso")}},
        {"attributes": {"secrecy_level": 2}},
        {"party": {"address": FilingAddress(cep="40020", numero="1")}},
        {
            "party": {
                "representatives": (
                    FilingRepresentative(
                        name="Advogada Fictícia", cpf="111.444.777-35", oab_number="12345", oab_state="BA"
                    ),
                    FilingRepresentative(
                        name="Advogado Fictício", cpf="123.456.789-09", oab_number="4321", oab_state="BA"
                    ),
                )
            }
        },
    ],
)
def test_what_the_flow_does_not_fill_is_refused_never_dropped(files, change):
    from jurisync.connectors.pje.filing.local import LocalArtifacts
    from jurisync.connectors.pje.kz_filing.plan import spec_from_payload

    local = LocalArtifacts(files / "artifacts", "office-test")
    spec = spec_from_payload(payload(), files, local.put, tenant="office-test")
    if "attributes" in change:
        spec = spec.model_copy(update={"attributes": spec.attributes.model_copy(update=change["attributes"])})
    else:
        author = spec.parties[0].model_copy(update=change["party"])
        spec = spec.model_copy(update={"parties": (author, *spec.parties[1:])})
    with pytest.raises(InputError):
        plan_from_spec(spec)


def test_kz_adapter_prepares_a_request_snapshot(files):
    from pathlib import Path

    from jurisync.connectors.pje.kz_filing.run import KzArtifacts, KzStoredArtifacts
    from jurisync.core.filing import FilingRequestSnapshot

    tenant = "office-test"
    request = json.loads(Path(write_request(files)).read_text(encoding="utf-8"))
    local = KzArtifacts(files / "artifacts", tenant)
    refs = tuple(local.put(files / item["arquivo"]) for item in request["documentos"])
    spec = FilingRequestSnapshot(request=request, artifacts=refs, tenant=tenant, user="lawyer-test", court="TRT5")
    portal = FakeKz()
    adapter = KzFilingAdapter(KzFilingApi(portal.session(), "trt5-1g"), KzStoredArtifacts(local.store))
    context = Context()
    adapter.prepare(spec, context)
    assert context.remote == str(DRAFT_ID)
    assert context.done["verify"] == f"kz2:{spec.draft_hash[:24]}"
