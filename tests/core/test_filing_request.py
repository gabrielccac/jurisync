"""The generic filing request checked against a portal's catalog: every problem named by its field id, in pt-BR."""

from jurisync.core.filing.catalog import CatalogField, PortalCatalog, example_request, render_guide
from jurisync.core.filing.request import PENDING_TEXT, check_request


def _field(field_id: str, scope: str, kind: str, status: str = "preenche", **extra) -> CatalogField:
    notes = extra.pop("notes", "cobre parte" if status == "parcial" else "")
    data = {"id": field_id, "scope": scope, "label": field_id, "kind": kind, "status": status, "notes": notes}
    return CatalogField.model_validate({**data, **extra}, strict=False)


CATALOG = PortalCatalog(
    portal="x-1g",
    family="teste",
    source="catálogo de teste",
    fields=(
        _field("processo.materia", "processo", "choice", options=("DIREITO CIVIL", "DIREITO PREVIDENCIÁRIO")),
        _field("processo.valor_causa", "processo", "money", required=True),
        _field("processo.gratuita", "processo", "boolean"),
        _field("processo.data_fato", "processo", "date"),
        _field("processo.prioridades", "processo", "multi_choice", repeated=True, options=("Idoso", "Deficiência")),
        _field("parte.polo", "parte", "choice", "parcial", options=("ativo", "passivo", "outros")),
        _field("parte.cpf", "parte", "cpf"),
        _field("parte.cnpj", "parte", "cnpj", "pendente"),
        _field("parte.orgao_publico", "parte", "boolean", "parcial"),
        _field("parte.endereco.cep", "parte.endereco", "cep", repeated=True),
        _field("parte.endereco.complemento", "parte.endereco", "text", "pendente", repeated=True),
        _field("representante.oab_uf", "representante", "choice", repeated=True, options=("PE", "SP")),
        _field("documento.arquivo", "documento", "file", repeated=True, required=True),
        _field("documento.tipo", "documento", "choice", repeated=True, options_from="a lista do portal"),
    ),
)


def _request(**changes) -> dict:
    request = {
        "portal": "x-1g",
        "processo": {
            "materia": "direito previdenciario",
            "valor_causa": "1.234,56",
            "gratuita": True,
            "data_fato": "2020-02-29",
            "prioridades": ["idoso"],
        },
        "partes": [
            {
                "polo": "ativo",
                "cpf": "123.456.789-09",
                "nome": "PESSOA FICTÍCIA",
                "endereco": {"cep": "00000-000"},
                "representantes": [{"oab_uf": "pe", "nome": "ADVOGADA FICTÍCIA"}],
            },
            {"polo": "passivo", "orgao_publico": True, "cnpj": "11.222.333/0001-00", "nome": "ÓRGÃO FICTÍCIO"},
        ],
        "documentos": [{"arquivo": "peticao.pdf", "principal": True, "tipo": "Petição inicial"}],
    }
    request.update(changes)
    return request


def test_a_request_with_known_fields_in_their_format_has_no_problem():
    assert check_request(CATALOG, _request()) == []


def test_an_unknown_field_is_named_by_its_id():
    request = _request(processo={**_request()["processo"], "campo_novo": "x"})
    assert check_request(CATALOG, request) == [
        "processo.campo_novo (processo.campo_novo): campo desconhecido no portal x-1g"
    ]


def test_each_kind_has_its_format():
    processo = {
        "materia": "DIREITO CIVIL",
        "valor_causa": "1234.56",
        "gratuita": "sim",
        "data_fato": "29/02/2020",
        "prioridades": "Idoso",
    }
    problems = check_request(CATALOG, _request(processo=processo))
    assert [problem.split(" ", 1)[0] for problem in problems] == [
        "processo.valor_causa",
        "processo.gratuita",
        "processo.data_fato",
        "processo.prioridades",
    ]
    party = {"polo": "ativo", "cpf": "123.456.789", "endereco": {"cep": "1234"}}
    problems = check_request(CATALOG, _request(partes=[party]))
    assert any(p.startswith("parte.cpf") and "11 dígitos" in p for p in problems)
    assert any(p.startswith("parte.endereco.cep") and "8 dígitos" in p for p in problems)
    public = {"polo": "passivo", "orgao_publico": True, "cnpj": "11.222.333/0001", "nome": "ÓRGÃO FICTÍCIO"}
    assert any(
        p.startswith("parte.cnpj") and "14 dígitos" in p for p in check_request(CATALOG, _request(partes=[public]))
    )


def test_an_option_the_portal_does_not_offer_is_refused_ignoring_accents_and_case():
    processo = {**_request()["processo"], "materia": "DIREITO PENAL", "prioridades": ["Idoso", "Gestante"]}
    problems = check_request(CATALOG, _request(processo=processo))
    assert len(problems) == 2
    assert problems[0].startswith("processo.materia") and "não é uma opção deste portal" in problems[0]
    assert problems[1].startswith("processo.prioridades") and "Gestante" in problems[1]


def test_a_long_list_read_in_the_portal_is_not_checked_here():
    documents = [{"arquivo": "peticao.pdf", "principal": True, "tipo": "Qualquer tipo do portal"}]
    assert check_request(CATALOG, _request(documentos=documents)) == []


def test_a_required_processo_field_missing_is_named():
    processo = {key: value for key, value in _request()["processo"].items() if key != "valor_causa"}
    assert check_request(CATALOG, _request(processo=processo)) == [
        "processo.valor_causa (processo): campo obrigatório neste portal"
    ]


def test_a_pending_field_is_refused_with_the_reason_never_dropped():
    party = {**_request()["partes"][0], "endereco": {"cep": "00000-000", "complemento": "casa 1"}}
    company = {"polo": "passivo", "cnpj": "11.222.333/0001-00", "nome": "EMPRESA FICTÍCIA"}
    problems = check_request(CATALOG, _request(partes=[party, company]))
    assert problems == [
        f"parte.endereco.complemento (partes[0].endereco.complemento): {PENDING_TEXT}",
        f"parte.cnpj (partes[1].cnpj): {PENDING_TEXT}",
    ]
    # An empty value says nothing and is not refused.
    party = {**_request()["partes"][0], "endereco": {"cep": "00000-000", "complemento": ""}}
    assert check_request(CATALOG, _request(partes=[party])) == []


def test_the_shape_and_the_documents_are_checked():
    assert check_request(CATALOG, {"portal": "x-1g", "partes": [{"polo": "lateral"}]})[0].startswith("partes.0.polo")
    assert check_request(CATALOG, _request(extra=1))[0].startswith("extra")
    documents = [{"arquivo": "a.pdf"}, {"arquivo": "b.docx", "principal": False}]
    problems = check_request(CATALOG, _request(documentos=documents))
    assert "exatamente um documento como principal" in problems[0]
    assert problems[1].startswith("documento.arquivo (documentos[1].arquivo)")
    assert check_request(CATALOG, _request(portal="y-1g"))[0].startswith("portal:")


def test_the_guide_shows_the_request_format_and_its_example_checks():
    guide = render_guide(CATALOG)
    assert "## Formato do pedido" in guide and "| money | texto em reais" in guide
    assert "| long_text |" not in guide  # only the kinds this portal has
    assert check_request(CATALOG, example_request(CATALOG)) == []
