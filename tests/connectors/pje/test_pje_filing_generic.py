"""The generic request of a PJe portal becomes the engine's payload; what a partial field does not cover is refused.

Fictitious data only: invented names, CPF 123.456.789-09, CNPJs with invalid check digits.
"""

import copy
import json

import pytest

from jurisync.connectors.pje.filing import generic, run
from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.connectors.pje.filing.payload import validate_fill_payload
from jurisync.core.errors import InputError
from jurisync.core.filing.request import PENDING_TEXT, check_request

REQUEST = {
    "portal": "trf5-1g",
    "processo": {
        "materia": "DIREITO ASSISTENCIAL",
        "jurisdicao": "PE / Petrolina",
        "classe": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
        "assuntos": [{"codigo": "11946", "busca": "Assistencial", "nome": "Pessoa com Deficiência"}],
        "valor_causa": "5.000,00",
        "justica_gratuita": True,
        "tutela_liminar": False,
        "prioridades": ["pessoa com deficiencia"],
        "segredo_justica": False,
    },
    "partes": [
        {
            "polo": "ativo",
            "papel": "AUTOR",
            "tipo_pessoa": "Física",
            "cpf": "123.456.789-09",
            "nome": "MARIA FICTÍCIA DE TESTE",
            "endereco": {"cep": "00000-000", "numero": "10", "complemento": ""},
            "representantes": [
                {
                    "tipo": "ADVOGADO",
                    "cpf": "111.222.333-00",
                    "nome": "ADVOGADA FICTÍCIA",
                    "oab_numero": "12345",
                    "oab_uf": "PE",
                }
            ],
        },
        {
            "polo": "passivo",
            "papel": "REU",
            "tipo_pessoa": "Jurídica",
            "orgao_publico": True,
            "orgao_publico_nome": "órgão fictício",
            "cnpj": "11.222.333/0001-00",
            "nome": "ÓRGÃO FICTÍCIO",
        },
        {
            "polo": "outros",
            "papel": "fiscal da lei",
            "tipo_pessoa": "Jurídica",
            "orgao_publico": True,
            "orgao_publico_nome": "fiscal fictício",
            "cnpj": "11.222.333/0002-00",
            "nome": "FISCAL FICTÍCIO",
        },
    ],
    "documentos": [
        {"arquivo": "peticao.pdf", "principal": True, "tipo": "Petição inicial", "descricao": "Petição inicial"},
        {"arquivo": "anexos/procuracao.pdf", "tipo": "Procuração", "descricao": "procuracao", "numero": "1"},
    ],
}


def _request(**changes) -> dict:
    request = copy.deepcopy(REQUEST)
    request.update(changes)
    return request


def _with_party(index: int, **changes) -> dict:
    request = _request()
    request["partes"][index].update(changes)
    return request


@pytest.fixture
def pdfs(tmp_path):
    (tmp_path / "anexos").mkdir()
    for name in ("peticao.pdf", "anexos/procuracao.pdf"):
        (tmp_path / name).write_bytes(b"%PDF-1.4\n%fictitious\n")
    return tmp_path


def test_a_valid_trf5_request_has_no_problem():
    assert check_request(build_catalog("trf5-1g"), REQUEST) == []
    assert generic.request_problems(REQUEST) == []


def test_the_payload_is_the_engine_s_and_passes_its_validation(pdfs):
    payload = generic.to_payload(REQUEST, pdfs)
    validate_fill_payload(payload)
    assert payload["classification"] == {
        "area": "DIREITO ASSISTENCIAL",
        "jurisdiction": "PE / Petrolina",
        "judicialClass": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
    }
    assert payload["subjects"] == [{"search": "Assistencial", "code": "11946", "name": "Pessoa com Deficiência"}]
    assert payload["characteristics"] == {
        "claimValue": "5.000,00",
        "legalAid": True,
        "injunction": False,
        "priority": "Pessoa com deficiência",  # the portal's spelling
        "flags": {"processo.segredo_justica": False},
    }
    assert payload["authorCpf"] == "123.456.789-09"
    assert payload["author"] == {"name": "MARIA FICTÍCIA DE TESTE", "address": {"cep": "00000-000", "numero": "10"}}
    assert payload["attorney"] == {
        "cpf": "111.222.333-00",
        "name": "ADVOGADA FICTÍCIA",
        "oabNumber": "12345",
        "oabState": "PE",
    }
    assert payload["passive"] == {"search": "órgão fictício", "cnpj": "11.222.333/0001-00", "name": "ÓRGÃO FICTÍCIO"}
    assert payload["otherParticipants"] == [
        {"role": "FISCAL DA LEI", "search": "fiscal fictício", "cnpj": "11.222.333/0002-00", "name": "FISCAL FICTÍCIO"}
    ]
    main, supporting = payload["documents"]["main"], payload["documents"]["supporting"]
    assert main["path"] == str((pdfs / "peticao.pdf").resolve()) and main["type"] == "Petição inicial"
    assert supporting == [
        {
            "path": str((pdfs / "anexos" / "procuracao.pdf").resolve()),
            "type": "Procuração",
            "description": "procuracao",
            "number": "1",
        }
    ]


def test_juizo_100_digital_is_a_flag_where_the_portal_has_it():
    request = _request(portal="trf1-1g")
    request["processo"].update(juizo_100_digital=True, prioridades=[])
    payload = generic.to_payload(request, ".")
    assert payload["characteristics"]["flags"] == {
        "processo.segredo_justica": False,
        "processo.juizo_100_digital": True,
    }
    trf5 = _request()
    trf5["processo"]["juizo_100_digital"] = True
    assert generic.request_problems(trf5) == [
        "processo.juizo_100_digital (processo.juizo_100_digital): campo desconhecido no portal trf5-1g"
    ]


@pytest.mark.parametrize(
    ("request_data", "field_id"),
    [
        (_with_party(0, tipo_pessoa="Jurídica"), "parte.tipo_pessoa"),
        (_with_party(0, papel="REQUERENTE"), "parte.papel_polo_ativo"),
        (_with_party(0, data_nascimento="2000-01-01"), "parte.data_nascimento"),
        (_with_party(1, orgao_publico=False, cnpj=None), "parte.orgao_publico"),
        (_with_party(1, papel="LITISCONSORTE"), "parte.papel_polo_passivo"),
        (_with_party(2, orgao_publico_nome=""), "parte.orgao_publico_nome"),
        (_with_party(1, endereco={"cep": "00000-000"}), "parte.endereco"),
    ],
)
def test_what_a_partial_field_does_not_cover_is_refused_with_the_reason(request_data, field_id):
    assert check_request(build_catalog("trf5-1g"), request_data) == []
    with pytest.raises(InputError, match=field_id):
        generic.to_payload(request_data, ".")


def test_one_author_one_passive_body_and_one_attorney():
    request = _request()
    request["partes"].append(copy.deepcopy(request["partes"][0]))
    with pytest.raises(InputError, match="exatamente um autor"):
        generic.to_payload(request, ".")
    request = _request()
    request["partes"].append(copy.deepcopy(request["partes"][1]))
    with pytest.raises(InputError, match="um órgão público no polo passivo"):
        generic.to_payload(request, ".")
    request = _request()
    request["partes"][0]["representantes"].append(dict(request["partes"][0]["representantes"][0]))
    with pytest.raises(InputError, match="um advogado"):
        generic.to_payload(request, ".")
    request = _request()
    request["partes"][0]["representantes"][0]["tipo"] = "CURADOR"
    with pytest.raises(InputError, match="ADVOGADO"):
        generic.to_payload(request, ".")
    request = _request()
    request["processo"]["prioridades"] = ["Pessoa idosa (60+)", "Pessoa com deficiência"]
    with pytest.raises(InputError, match="uma prioridade"):
        generic.to_payload(request, ".")


def test_a_pending_field_or_a_bad_value_stops_the_conversion():
    request = _with_party(0, endereco={"cep": "00000-000", "numero": "10", "complemento": "casa 1"})
    assert generic.request_problems(request) == [
        f"parte.endereco.complemento (partes[0].endereco.complemento): {PENDING_TEXT}"
    ]
    with pytest.raises(InputError, match="parte.endereco.complemento"):
        generic.to_payload(request, ".")
    request = _request()
    request["processo"]["valor_causa"] = "5000"
    with pytest.raises(InputError, match="processo.valor_causa"):
        generic.to_payload(request, ".")
    assert generic.request_problems(_request(portal="trf9-1g"))[0].startswith("portal:")


def test_the_engine_s_own_rule_on_supporting_descriptions_is_reported_before_any_login():
    request = _request()
    request["documentos"][1]["descricao"] = "Procuração assinada"
    problems = generic.request_problems(request)
    assert len(problems) == 1 and "validação do motor" in problems[0]


def test_cli_validate_prints_ok_and_problems(tmp_path, capsys):
    path = tmp_path / "pedido.json"
    path.write_text(json.dumps(REQUEST, ensure_ascii=False), encoding="utf-8")
    assert generic.main(["validate", "--request", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "problems": []}
    path.write_text(json.dumps(_with_party(0, cpf="123"), ensure_ascii=False), encoding="utf-8")
    assert generic.main(["validate", "--request", str(path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and result["problems"][0].startswith("parte.cpf")


@pytest.mark.parametrize(("command", "stage"), [("create-fill", "create-fill"), ("verify", "status-check")])
def test_cli_writes_the_payload_and_runs_the_stage_of_the_run(pdfs, monkeypatch, capsys, command, stage):
    calls = []
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    monkeypatch.setattr(run, "run_stage", lambda *args, **kwargs: calls.append((args, kwargs)) or {"draftId": "1"})
    request = pdfs / "pedido.json"
    request.write_text(json.dumps(REQUEST, ensure_ascii=False), encoding="utf-8")
    run_dir = pdfs / "run"
    assert generic.main([command, "--request", str(request), "--run", str(run_dir)]) == 0
    payload_path = run_dir / "payload.json"
    assert json.loads(payload_path.read_text(encoding="utf-8")) == generic.to_payload(REQUEST, pdfs)
    assert calls == [
        ((stage,), {"payload_path": str(payload_path), "checkpoint_path": str(run_dir / "checkpoint.json")})
    ]
    assert json.loads(capsys.readouterr().out) == {"draftId": "1"}


def test_cli_does_not_run_a_stage_for_a_request_with_problems(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "run_stage", lambda *args, **kwargs: pytest.fail("no stage for a refused request"))
    request = tmp_path / "pedido.json"
    request.write_text(json.dumps(_with_party(0, papel="REQUERENTE"), ensure_ascii=False), encoding="utf-8")
    assert generic.main(["create-fill", "--request", str(request), "--run", str(tmp_path / "run")]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert not (tmp_path / "run").exists()


def test_the_segredo_motivo_is_required_only_with_segredo():
    from jurisync.connectors.pje.filing.catalog import build_catalog

    catalog = build_catalog("trf5-1g")
    request = _request()
    request["processo"]["segredo_justica"] = True
    assert any("segredo_justica_motivo" in problem for problem in check_request(catalog, request))
    request["processo"]["segredo_justica_motivo"] = "Lei 5.869/73 Art.155 I - Exigência do interesse público."
    assert check_request(catalog, request) == []
