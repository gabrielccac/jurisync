"""The generic request of a PJe portal becomes the engine's payload, with its portal-specific fields.

Fictitious data only: invented names, CPF 123.456.789-09, CNPJs with invalid check digits.
"""

import copy
import json
from datetime import date

import pytest
from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing import generic, run
from jurisync.connectors.pje.filing.author import AuthorStep
from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.connectors.pje.filing.parties import REPRESENTATIVE_FORM, PartiesStep
from jurisync.connectors.pje.filing.plan import Author
from jurisync.connectors.pje.filing.projection import plan_from_request
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core.errors import InputError
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.filing import request as filing_request
from jurisync.core.filing.request import check_request
from tests.connectors.pje import pje_draft_fake
from tests.connectors.pje.filing_support import AUTHOR_CPF, make_server
from tests.connectors.pje.pje_draft_fake import CLASSES, JURISDICTIONS, PRIORITIES, ROLES, TYPES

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


@pytest.fixture(autouse=True)
def captured_today(monkeypatch):
    class CaptureDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 10)

    monkeypatch.setattr(filing_request, "date", CaptureDate)


@pytest.fixture
def pdfs(tmp_path):
    (tmp_path / "anexos").mkdir()
    for name in ("peticao.pdf", "anexos/procuracao.pdf"):
        (tmp_path / name).write_bytes(b"%PDF-1.4\n%fictitious\n")
    return tmp_path


def _legacy(run_dir):
    from tests.connectors.pje.conftest import legacy_run_payload

    return legacy_run_payload(run_dir)


def _write_request(path, payload):
    from jurisync.connectors.pje.filing.migrate import jsf_request

    path.write_text(json.dumps(jsf_request(payload)), encoding="utf-8")


@pytest.mark.parametrize("portal", ["trf1-1g", "trf5-1g", "trf1-2g", "tjba-2g", "tjdft-2g"])
def test_mandado_de_seguranca_rele_os_papeis_e_os_dois_tipos_de_impetrado(portal, run_dir, monkeypatch):
    server = make_server(portals.pje(portal))
    monkeypatch.setattr(pje_draft_fake, "CLASSES", (*CLASSES, pje_draft_fake.MS_CLASS))
    label = "AUTORIDADE FICTÍCIA"
    server.authorities = (label, label)
    server.people["authority-fixture"] = pje_draft_fake.Person(label, "authority-fixture")
    payload = _legacy(run_dir)
    payload["portal"] = portal
    payload["classification"]["judicialClass"] = pje_draft_fake.MS_CLASS
    payload.pop("attorney")
    payload.pop("otherParticipants")
    _write_request(run_dir / "pedido.json", payload)
    request = json.loads((run_dir / "pedido.json").read_text(encoding="utf-8"))
    author, body = request["partes"]
    author["papel"] = "IMPETRANTE"
    body["papel"] = "IMPETRADO"
    request["partes"].append(
        {
            "polo": "passivo",
            "papel": "IMPETRADO",
            "tipo_pessoa": "Ente ou autoridade",
            "nome": label,
            "autoridade": {"nome": label, "ocorrencia": "2"},
        }
    )
    if portal.endswith("-2g"):
        request["documentos"][1].pop("numero", None)
    if portal == "trf1-1g":
        monkeypatch.setattr(pje_draft_fake, "TYPES", (*TYPES, "Documentos Diversos"))
        request["documentos"][1]["tipo"] = "Documento Diverso"
    path = run_dir / "pedido.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}

    prepared = run.run_stage("create-fill", **paths)
    draft = server.drafts[prepared["draftId"]]
    assert draft.active[0]["role"] == "IMPETRANTE"
    assert [party["role"] for party in draft.passive] == ["IMPETRADO", "IMPETRADO"]
    assert draft.passive[0]["name"] == label and draft.passive[1]["cnpj"] == body["cnpj"]
    expected_attachment = "Documentos Diversos" if portal == "trf1-1g" else "Documento Comprobatório"
    assert [doc["type"] for doc in draft.documents] == ["Petição inicial", expected_attachment]
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    draft.passive[0]["role"] = "RÉU"
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["parties"] == "needs_review"
    assert server.writes() == writes
    if portal == "trf1-1g":
        request["processo"]["classe"] = CLASSES[0]
        with pytest.raises(InputError, match=r"parte\.autoridade:.*classe 120"):
            plan_from_request(request)


def test_a_valid_trf5_request_has_no_problem():
    assert check_request(build_catalog("trf5-1g"), REQUEST) == []
    assert generic.request_problems(REQUEST) == []


def test_defaults_produce_the_plan_with_an_ordered_main_and_supporting_pdf(pdfs):
    plan = plan_from_request(REQUEST, pdfs)
    assert plan.author.cpf == "12345678909"
    assert plan.author.address and plan.author.address.numero == "10"
    assert plan.attorneys[0].oab_number == "12345"
    assert plan.bodies[1].shown_role == "FISCAL DA LEI"
    assert plan.documents is not None
    assert [(doc.role, doc.description, doc.volume) for doc in plan.documents] == [
        ("main", "Petição inicial", ""),
        ("supporting", "procuracao", "1"),
    ]


def test_juizo_100_digital_is_a_flag_where_the_portal_has_it():
    request = _request(portal="trf1-1g")
    request["processo"].update(juizo_100_digital=True, prioridades=[], jurisdicao="Seção Judiciária da Bahia")
    plan = plan_from_request(request)
    assert plan.characteristics is not None
    assert dict(plan.characteristics.flags) == {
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
        (_with_party(0, tipo_pessoa="Jurídica"), "parte.cnpj"),
        (_with_party(1, orgao_publico=False, cnpj=None), "parte.cnpj"),
        (_with_party(2, orgao_publico_nome=""), "parte.orgao_publico_nome"),
        (_with_party(1, endereco={"cep": "00000-000"}), "parte.orgao_publico"),
    ],
)
def test_an_invalid_combination_is_refused_before_login(request_data, field_id):
    with pytest.raises(InputError, match=field_id):
        plan_from_request(request_data)


def test_duplicate_parties_and_attorneys_do_not_duplicate_the_portal_rows():
    request = _request()
    request["partes"].append(copy.deepcopy(request["partes"][0]))
    with pytest.raises(InputError, match="parte repetida"):
        plan_from_request(request)
    request = _request()
    request["partes"][0]["representantes"].append(dict(request["partes"][0]["representantes"][0]))
    with pytest.raises(InputError, match="vínculo repetido"):
        plan_from_request(request)


def test_priorities_and_lawyers_are_plural():
    request = _request()
    reps = request["partes"][0]["representantes"]
    reps.append({**reps[0], "cpf": "222.333.444-00", "oab_numero": "45678", "nome": "OUTRO PATRONO FICTÍCIO"})
    request["processo"]["prioridades"] = ["Pessoa idosa (60+)", "Pessoa com deficiência"]
    plan = plan_from_request(request)
    assert len(plan.attorneys) == 2
    assert plan.characteristics and plan.characteristics.priorities == ("Pessoa idosa (60+)", "Pessoa com deficiência")


def test_editor_and_confidential_attachment_are_read_from_a_new_session(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    main = payload["documents"]["main"]
    main.pop("path")
    main["editor"] = "<p>Petição fictícia do editor.</p>"
    payload["documents"]["supporting"][0]["confidential"] = True
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    prepared = run.run_stage("create-fill", **paths)
    docs = server.drafts[prepared["draftId"]].documents
    assert docs[0]["editor"] and docs[1]["confidential"]
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    docs[1]["confidential"] = False
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["documents"] == "needs_review"
    docs[1]["confidential"] = True
    docs[0]["content"] = b"<p>Outro texto.</p>"
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["documents"] == "needs_review"
    assert server.writes() == writes


@pytest.mark.parametrize("kind", ("REPRESENTANTE", "TUTOR", "CURADOR"))
def test_representation_is_checked_against_individual_parties(server, run_dir, kind):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    second_cpf, representative_cpf = "22233344400", "33344455500"
    server.people[second_cpf] = pje_draft_fake.Person("SEGUNDA AUTORA FICTÍCIA", second_cpf)
    server.people[representative_cpf] = pje_draft_fake.Person("REPRESENTANTE FICTÍCIO", representative_cpf)
    payload["people"] = [{"cpf": second_cpf, "name": server.people[second_cpf].name}]
    lawyer = payload.pop("attorney")
    payload["attorneys"] = [
        {
            **lawyer,
            "target": {"taxId": second_cpf, "name": server.people[second_cpf].name, "role": "AUTOR"},
        },
        {
            "cpf": representative_cpf,
            "name": server.people[representative_cpf].name,
            "kind": kind,
            "target": {"taxId": AUTHOR_CPF, "name": server.people[AUTHOR_CPF].name, "role": "AUTOR"},
        },
    ]
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    prepared = run.run_stage("create-fill", **paths)
    rows = server.drafts[prepared["draftId"]].active
    legal = next(row for row in rows if row.get("role") == kind)
    assert legal["links"] == [AUTHOR_CPF]
    representative = next(row for row in rows if row.get("role") == "ADVOGADO")
    assert representative["links"] == [second_cpf]
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    legal["links"] = [second_cpf]
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["parties"] == "needs_review"
    assert server.writes() == writes


@pytest.mark.parametrize("outcome", ("linked", "editable_name", "no_link_form"))
def test_legal_representative_cpf_fragment_only_confirms_an_existing_person(server, run_dir, monkeypatch, outcome):
    kind = "REPRESENTANTE"
    payload = _legacy(run_dir)
    payload.pop("attorney")
    cpf, name = "33344455500", "REPRESENTANTE FICTÍCIO"
    server.people[cpf] = pje_draft_fake.Person(name, cpf)
    payload["attorneys"] = [{"cpf": cpf, "name": name, "kind": kind}]
    path = run_dir / "pedido.json"
    _write_request(path, payload)
    fake = pje_draft_fake.FakeSession
    search, confirm = fake.r_rep_search, fake.w_rep_confirm
    form = "preCadastroPessoaFisicaRepresentanteForm"

    def partial_lookup(session, url, fields, files, action):
        search(session, url, fields, files, action)
        readonly = "" if outcome == "editable_name" else " readonly"
        return session._reply(
            url,
            f'<input name="{form}:dsNomeCivil" value="{name}"{readonly}/>'
            f'<input type="button" name="{form}:pesquisarDocumentoPrincipal"/>'
            f'<input type="button" name="{form}:btnLimpar"/>'
            f'<input type="button" name="{form}:btnConfirmarCadastro" '
            f'onclick="{pje_draft_fake.a4j("act:w_rep_confirm", form)}"/>',
        )

    def w_rep_confirm(session, url, fields, files, action):
        assert fields[form] == form
        assert fields[f"{form}:preCadastroPessoaFisicaRepresentante_nrCPF"] == pje_draft_fake.cpf_text(cpf)
        assert fields[f"{form}:dsNomeCivil"] == name
        assert not any(
            key.endswith((":btnLimpar", ":pesquisarDocumentoPrincipal", ":btnConfirmarCadastro")) for key in fields
        )
        if outcome == "no_link_form":
            return session._reply(url, '<div id="passo3AssociarRepresentante"></div>')
        return confirm(session, url, fields, files, action)

    monkeypatch.setattr(fake, "r_rep_search", partial_lookup)
    monkeypatch.setattr(fake, "w_rep_confirm", w_rep_confirm)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    if outcome == "linked":
        result = run.run_stage("create-fill", **paths)
        assert any(row.get("role") == kind for row in server.drafts[result["draftId"]].active)
        assert run.run_stage("status-check", **paths)["pje"]["areas"]["parties"] == "verified"
    else:
        message = "cadastro existente" if outcome == "editable_name" else "vínculo do representante legal"
        with pytest.raises(FilingNeedsHuman, match=message):
            run.run_stage("create-fill", **paths)
        writes = server.writes()
        assert "act:w_rep_insert" not in writes
        assert ("act:w_rep_confirm" in writes) == (outcome == "no_link_form")


@pytest.mark.parametrize("icons", [("", "-uncheck"), ("-uncheck", "-uncheck")])
def test_representative_address_uses_the_portals_selection(monkeypatch, icons):
    form = REPRESENTATIVE_FORM
    editor = f'<table id="{form}:enderecoUsuario_shifted"></table>'
    rows = "".join(
        f'<tr class="rich-table-row"><td><a onclick="selecao"><img src="/radio-button{icon}_16x16.png"/></a></td></tr>'
        for icon in icons
    )
    addresses = (
        f'<table id="{form}:cadastroPartePessoaEnderecoenderecoGridTabList">{rows}</table>'
        f'<input type="hidden" name="{form}:endereco_selection" value="1"/>'
    )
    transport = PjeTransport(portals.get("trf1-1g"), None)

    def open_address_tab(url, fields, control, *, read):
        assert control["id"] == f"{form}:enderecoUsuario_shifted"
        assert read
        return addresses

    monkeypatch.setattr(transport, "submit", open_address_tab)
    step = PartiesStep(transport)
    if "" in icons:
        assert step._representative_address(editor, {form: form}) == {
            form: form,
            f"{form}:endereco_selection": "1",
        }
    else:
        with pytest.raises(FilingNeedsHuman, match="escolher um endereço"):
            step._representative_address(editor, {form: form})


def test_social_name_and_reused_lawyer_are_read_again(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    lawyer = payload.pop("attorney")
    cpf = lawyer["cpf"]
    social = "NOME SOCIAL FICTÍCIO"
    shared = "22233344400"
    other = "33344455500"
    cnj = "0000000-00.2026.4.05.0000"
    server.lawyer_social[cpf] = social
    server.lawyers[shared] = ("PATRONO FICTÍCIO REAPROVEITADO", "OAB PE23456")
    server.lawyers[other] = ("OUTRO PATRONO DA ORIGEM", "OAB PE34567")
    server.source_lawyers[cnj] = (shared, other)
    target = {"name": payload["author"]["name"], "role": "AUTOR", "taxId": AUTHOR_CPF}
    payload["attorneys"] = [
        {**lawyer, "name": social, "socialName": True, "target": target},
        {
            "name": server.lawyers[shared][0],
            "cpf": shared,
            "oabState": "PE",
            "oabNumber": "23456",
            "target": target,
            "sourceProcess": cnj,
        },
    ]
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    prepared = run.run_stage("create-fill", **paths)
    rows = server.drafts[prepared["draftId"]].active
    assert [(row["cpf"], row["links"]) for row in rows if row["kind"] == "attorney"] == [
        (cpf, [AUTHOR_CPF]),
        (shared, [AUTHOR_CPF]),
    ]
    assert next(row for row in rows if row["cpf"] == cpf)["name"] == social
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    assert server.writes() == writes


def test_existing_address_correspondence_is_updated_and_read_again(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    address = {"cep": "50000-000", "numero": "10", "correspondencia": False}
    server.people[AUTHOR_CPF].addresses.append(address)
    payload["author"]["address"]["correspondencia"] = True
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    run.run_stage("create-fill", **paths)
    assert address["correspondencia"] is True
    assert "act:w_address_update" in server.writes()
    assert "act:w_address_save" not in server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"


def test_conflict_saves_in_informativo_and_status_check_reads_that_tab(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["characteristics"]["flags"] = {
        "processo.conflito_competencia": "Câmara Fictícia",
        "processo.segredo_justica": False,
    }
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    prepared = run.run_stage("create-fill", **paths)
    draft = server.drafts[prepared["draftId"]]
    assert draft.conflict == "Câmara Fictícia"
    writes = server.writes()
    assert writes.count("act:w_conflict") == 1
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    draft.conflict = "Órgão Fictício"
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["characteristics"] == "missing"
    assert server.writes() == writes


def test_private_company_with_required_representation_uses_the_reviewed_option():
    name = "formInserirParteProcesso:comboRepresentante"
    html = (
        '<form id="formInserirParteProcesso">'
        f'<label for="{name}">Procuradoria ou Defensoria *</label>'
        f'<select name="{name}" id="{name}"><option value="">Selecione</option>'
        '<option value="1">Procuradoria Fictícia</option></select></form>'
    )
    fields = jsf.form_fields(html, "formInserirParteProcesso")
    with pytest.raises(InputError, match=r"parte\.procuradoria_defensoria.*exige"):
        AuthorStep._pj_representation(html, Author("EMPRESA FICTÍCIA", "11222333000100"), fields)
    company = Author(
        "EMPRESA FICTÍCIA", "11222333000100", fields=(("parte.procuradoria_defensoria", "Procuradoria Fictícia"),)
    )
    AuthorStep._pj_representation(html, company, fields)
    assert fields[name] == "1"


@pytest.mark.parametrize("duplicate", [False, True])
def test_alternative_party_identifications_follow_the_revealed_controls(server, run_dir, duplicate):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    server.people["PASS-FICTICIO"] = pje_draft_fake.Person("ESTRANGEIRA FICTÍCIA", "PASS-FICTICIO")
    server.people["authority-fixture"] = pje_draft_fake.Person("AUTORIDADE FICTÍCIA", "authority-fixture")
    authority = "AUTORIDADE FICTÍCIA"
    if duplicate:
        server.authorities += (authority,)
        authority = {"nome": authority, "ocorrencia": "2"}
        server.authority_asks_address = True
    payload.pop("passive")
    payload["people"] = [
        {
            "pole": "passivo",
            "role": "RÉU",
            "personKind": "F",
            "name": "ESTRANGEIRA FICTÍCIA",
            "entry": {
                "parte.brasileiro": False,
                "parte.passaporte": "PASS-FICTICIO",
                "parte.pais_passaporte": "Argentina",
            },
        },
        {
            "pole": "passivo",
            "role": "RÉU",
            "personKind": "F",
            "name": "ALCUNHA INVENTADA",
            "entry": {
                "parte.nao_individualizada": True,
                "parte.tem_documento_alternativo": False,
                "parte.alcunha": "ALCUNHA INVENTADA",
            },
        },
        {
            "pole": "passivo",
            "role": "RÉU",
            "personKind": "F",
            "name": "PARTE FICTÍCIA COM RG",
            "entry": {
                "parte.nao_individualizada": True,
                "parte.tem_documento_alternativo": True,
                "parte.tipo_documento_alternativo": "RG",
                "parte.numero_documento_alternativo": "RG-FICTICIO",
                "parte.nome_documento_alternativo": "PARTE FICTÍCIA COM RG",
            },
        },
        {
            "pole": "passivo",
            "role": "RÉU",
            "personKind": "A",
            "name": "AUTORIDADE FICTÍCIA",
            "entry": {"parte.autoridade": authority},
        },
    ]
    if duplicate:
        payload["people"] = payload["people"][-1:]
        payload["people"][-1]["fields"] = {"parte.endereco_desconhecido": True}
        payload["portal"] = "tjba-2g"
        payload.pop("attorney")
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    prepared = run.run_stage("create-fill", **paths)
    rows = server.drafts[prepared["draftId"]].passive
    assert [row["name"] for row in rows] == [item["name"] for item in payload["people"]]
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    if duplicate:
        rows[0]["unknown_address"] = False
        expected = "missing"
    else:
        rows[0]["entry"]["comboPaises"] = "outro"
        expected = "inconclusive"
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["parties"] == expected
    assert server.writes() == writes


def test_persists_private_company_other_participant_two_lawyers_and_complement(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    fake_cnpj = "11222333000100"
    participant_cpf = "22233344400"
    second_cpf = "33344455500"
    server.people[fake_cnpj] = pje_draft_fake.Person("EMPRESA INVENTADA", fake_cnpj)
    server.people[participant_cpf] = pje_draft_fake.Person("PARTICIPANTE INVENTADO", participant_cpf)
    server.lawyers[second_cpf] = ("PATRONA INVENTADA", "OAB PE45678")
    payload.pop("passive")
    payload["people"] = [
        {"pole": "passivo", "role": "RÉU", "cnpj": fake_cnpj, "name": "EMPRESA INVENTADA"},
        {"pole": "outros", "role": "FISCAL DA LEI", "cpf": participant_cpf, "name": "PARTICIPANTE INVENTADO"},
    ]
    payload["attorneys"] = [
        payload.pop("attorney"),
        {"cpf": second_cpf, "name": "PATRONA INVENTADA", "oabState": "PE", "oabNumber": "45678"},
    ]
    payload["author"]["address"].update(
        complemento="Sala fictícia",
        logradouro="Rua do Teste",
        bairro="Bairro de Teste",
        cidade="Cidade de Teste",
        uf="UF Fictícia",
    )
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    prepared = run.run_stage("create-fill", **paths)
    draft = server.drafts[prepared["draftId"]]
    assert draft.passive[0]["cnpj"] == fake_cnpj
    assert any(row.get("cpf") == participant_cpf for row in draft.others)
    assert any(row.get("cpf") == second_cpf for row in draft.active)
    assert server.people[AUTHOR_CPF].addresses[0]["complemento"] == "Sala fictícia"
    assert server.people[AUTHOR_CPF].addresses[0]["cidade"] == "Cidade de Teste"
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    assert server.writes() == writes


def test_global_fields_post_only_supplied_changes_and_lists_are_read_again(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["author"]["fields"] = {
        "parte.data_nascimento": "1970-01-01",
        "parte.nome_social": "Nome Social Fictício",
    }
    payload["author"]["lists"] = {
        "contato": [{"tipo": "E-mail", "identificacao": "contato@example.test"}],
        "documento_identificacao": [{"tipo": "RG", "numero": "000TESTE", "nome": "Nome Fictício"}],
    }
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    run.run_stage("create-fill", **paths)
    person = server.people[AUTHOR_CPF]
    assert person.profile == {"informarNomeSocial": "on", "nomeSocial": "Nome Social Fictício"}
    assert person.contacts == [("E-mail", "contato@example.test")]
    assert person.identification == [("Nome Fictício", "RG", "000TESTE")]
    timeline = json.loads((run_dir / "filing-steps.json").read_text(encoding="utf-8"))
    changed = [step["item"] for step in timeline["steps"] if step["code"] == "field_set"]
    assert "parte.nome_social" in changed and "parte.data_nascimento" not in changed
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    assert server.writes() == writes
    person.contacts.clear()
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["parties"] == "missing"


def test_disabled_address_control_is_reported_without_a_global_save(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["author"]["address"]["uf"] = "Outro Estado Fictício"
    _write_request(path, payload)
    with pytest.raises(InputError, match=r"parte\.endereco\.uf: bloqueado .*disabled"):
        run.run_stage("create-fill", request_path=str(path), checkpoint_path=str(run_dir / "checkpoint.json"))
    assert "act:w_address_save" not in server.writes()
    assert server.people[AUTHOR_CPF].addresses == []


def test_invalid_jurisdiction_and_tpu_name_have_actionable_candidates():
    request = _request()
    request["processo"].update(
        materia="direito   previdenciario",
        jurisdicao="Seção Judiciária de Pernambuco",
        assuntos=[{"codigo": "6099", "busca": "Idade", "nome": "Aposentadoria por Idade (Art. 48/51)"}],
    )
    problems = generic.request_problems(request)
    assert len(problems) == 2
    assert problems[0].startswith("processo.jurisdicao")
    assert "PE / Recife/Jaboatão dos Guararapes" in problems[0]
    assert "Consulte ao vivo" in problems[0]
    assert "6099" in problems[1] and "Aposentadoria por Tempo de Serviço" in problems[1]
    assert "6096 — Aposentadoria por Idade" in problems[1] and "linhas selecionáveis" in problems[1]


@pytest.mark.parametrize(("code", "suggestion"), [("7779", "6226"), ("10433", "10435")])
def test_trf5_subject_nodes_refer_back_to_the_selectable_search(code, suggestion):
    request = _request()
    request["processo"]["assuntos"] = [{"codigo": code, "busca": "Dano Moral", "nome": "Indenização por Dano Moral"}]
    problem = generic.request_problems(request)[0]
    assert f"{code} — Indenização por Dano Moral é um nó" in problem
    assert suggestion in problem and "linhas selecionáveis" in problem


def test_unlisted_tpu_code_is_rejected():
    request = _request()
    request["processo"]["assuntos"][0]["codigo"] = "99999999"
    assert "ausente da tabela TPU/CNJ" in generic.request_problems(request)[0]


def test_snapshot_checks_class_for_the_selected_jurisdiction_and_checks_document_and_priority():
    request = _request()
    request["processo"].update(
        materia="previdenciario",
        jurisdicao="Recife",
        classe="Ação Civil Pública Cível (65)",
        prioridades=["Pessoa idosa"],
    )
    request["documentos"][0]["tipo"] = "tipo inventado"
    warnings = []
    problems = generic.request_problems(request, warnings=warnings)
    assert [problem.split(":")[0] for problem in problems] == ["processo.classe"]
    assert [warning.split(":")[0] for warning in warnings] == ["processo.prioridades", "documento.tipo"]
    assert "Candidatas:" in problems[0]
    assert problems[0].split("Candidatas: ", 1)[1].count(";") <= 9
    assert "Pessoa idosa (60+)" in warnings[0] and "Pessoa idosa (80+)" in warnings[0]
    assert all("Consulte ao vivo" in item for item in problems + warnings)
    request["processo"].update(jurisdicao="Arapiraca", prioridades=[])
    request["documentos"][0]["tipo"] = "peticao inicial"
    assert generic.request_problems(request) == []


def test_cli_uses_stale_options_as_warnings(tmp_path, monkeypatch, capsys):
    class FollowingDay(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 11)

    monkeypatch.setattr(filing_request, "date", FollowingDay)
    request = _request()
    request["processo"]["jurisdicao"] = "Nova jurisdição fictícia"
    path = tmp_path / "pedido.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    assert generic.main(["validate", "--request", str(path), "--max-option-age-days", "0"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and not result["problems"]
    assert any("cópia de 2026-12-10" in warning for warning in result["warnings"])
    assert any("Nova jurisdição fictícia" in warning for warning in result["warnings"])


def test_a_portal_field_or_a_bad_value_stops_the_conversion():
    request = _with_party(0, nome_civil="NOME FICTÍCIO")
    [problem] = generic.request_problems(request)
    assert problem.startswith("parte.nome_civil")
    assert "do portal" in problem and "readonly" in problem
    with pytest.raises(InputError, match="parte.nome_civil"):
        plan_from_request(request)
    request = _request()
    request["processo"]["valor_causa"] = "5000"
    with pytest.raises(InputError, match="processo.valor_causa"):
        plan_from_request(request)
    assert generic.request_problems(_request(portal="trf9-1g"))[0].startswith("portal:")


def test_the_engine_s_own_rule_on_supporting_descriptions_is_reported_before_any_login():
    request = _request()
    request["documentos"][1]["descricao"] = "Procuração assinada"
    problems = generic.request_problems(request)
    assert len(problems) == 1 and "documento.descricao" in problems[0]


def test_cli_validate_prints_ok_and_problems(tmp_path, capsys):
    path = tmp_path / "pedido.json"
    path.write_text(json.dumps(REQUEST, ensure_ascii=False), encoding="utf-8")
    assert generic.main(["validate", "--request", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "problems": []}
    path.write_text(json.dumps(_with_party(0, cpf="123"), ensure_ascii=False), encoding="utf-8")
    assert generic.main(["validate", "--request", str(path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and result["problems"][0].startswith("parte.cpf")


@pytest.mark.parametrize("jurisdiction", [None, "ficticia"])
def test_cli_options_reads_classification_without_a_draft(server, monkeypatch, capsys, jurisdiction):
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    args = ["options", "--portal", "trf5-1g", "--materia", "direito   previdenciario"]
    if jurisdiction:
        args += ["--jurisdicao", jurisdiction]
    assert generic.main(args) == 0
    labels = json.loads(capsys.readouterr().out)
    assert labels["processo.jurisdicao"] == list(JURISDICTIONS)
    assert labels.get("processo.classe") == (list(CLASSES) if jurisdiction else None)
    assert "Pessoa com deficiência" in labels["processo.prioridades"]
    assert server.writes() == [] and not server.drafts


@pytest.mark.parametrize(
    ("label", "message"),
    [("Cidade", "ambígua"), ("Fict", "inexistente"), ("Vila Inventada", "inexistente")],
)
def test_unresolved_classification_lists_candidates_before_any_write(server, run_dir, label, message):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["classification"]["jurisdiction"] = label
    _write_request(path, payload)
    with pytest.raises(InputError, match=message) as error:
        run.run_stage("create", request_path=str(path), checkpoint_path=str(run_dir / "checkpoint.json"))
    assert all(candidate in str(error.value) for candidate in JURISDICTIONS)
    assert server.writes() == [] and not server.drafts


def test_exact_normalized_label_precedes_excerpts_and_ambiguous_errors_list_at_most_ten():
    labels = ["Vila Fictícia"] + [f"Vila Fictícia ({index})" for index in range(1, 12)]
    soup = BeautifulSoup(f"<select>{pje_draft_fake.option_list(labels)}</select>", "html.parser")
    assert jsf.choose_option(soup.select_one("select"), "  vila   ficticia ") == (labels[0], "v0")
    with pytest.raises(InputError, match="ambígua") as error:
        jsf.choose_option(soup.select_one("select"), "Vila")
    assert labels[9] in str(error.value) and labels[10] not in str(error.value)


def test_exact_spelling_distinguishes_document_types_that_normalize_to_the_same_label():
    labels = ["Petição inicial", "Petição Inicial", "Apelação", "Apelação"]
    soup = BeautifulSoup(f"<select>{pje_draft_fake.option_list(labels)}</select>", "html.parser")
    select = soup.select_one("select")
    assert jsf.choose_option(select, labels[0]) == (labels[0], "v0")
    assert jsf.choose_option(select, labels[1]) == (labels[1], "v1")
    for label in ("peticao inicial", "Apelação"):
        with pytest.raises(InputError, match="ambígua"):
            jsf.choose_option(select, label)


def test_an_unmatched_subject_is_reported_without_selecting_another(server, run_dir):
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    offered = payload["subjects"][0]["code"]
    payload["subjects"][0]["code"] = "99999999"
    _write_request(path, payload)

    with pytest.raises(InputError, match="linha selecionável com o código 99999999") as error:
        run.run_stage("create-fill", request_path=str(path), checkpoint_path=str(run_dir / "checkpoint.json"))

    # The agent gets the selectable rows to choose from, and resumes the same draft.
    assert f"Linhas selecionáveis: {offered} " in str(error.value)
    assert server.writes() == ["act:w_incluir"]


def test_unique_labels_are_written_and_checked_and_options_reads_the_bound_draft(server, run_dir, monkeypatch, capsys):
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["classification"].update(jurisdiction="ficticia", judicialClass="procedimento do juizado especial civel")
    payload["characteristics"]["priority"] = "pessoa com deficiencia"
    payload["otherParticipants"][0]["role"] = "Fiscal"
    payload["documents"]["main"]["type"] = "Petição"
    payload["documents"]["supporting"][0]["type"] = "Comprobatório"
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    result = run.run_stage("create-fill", **paths)
    draft = server.drafts[result["draftId"]]
    assert draft.classification["jurisdiction"] == JURISDICTIONS[0]
    assert draft.classification["judicialClass"] == CLASSES[0]
    assert draft.priorities == ["Pessoa com deficiência"]
    assert draft.others[0]["role"] == "FISCAL DA LEI"
    assert [doc["type"] for doc in draft.documents] == list(TYPES[:2])
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"

    writes = server.writes()
    args = ["options", "--portal", "trf5-1g", "--materia", "DIREITO PREVIDENCIÁRIO", "--run", str(run_dir)]
    assert generic.main(args) == 0
    labels = json.loads(capsys.readouterr().out)
    assert labels["processo.prioridades"] == [label for label in PRIORITIES if label not in draft.priorities]
    assert labels["documento.tipo"] == list(TYPES)
    assert labels["parte.papel_outros"] == list(ROLES)

    # Even when the portal later offers a different unique completion, the run checks the label it picked.
    replacement = CLASSES[0].replace("(436)", "(999)")
    monkeypatch.setattr(pje_draft_fake, "CLASSES", (replacement, CLASSES[1]))
    draft.classification["judicialClass"] = replacement
    status = run.run_stage("status-check", **paths)
    assert status["pje"]["areas"]["classification"] == "needs_review"
    assert server.writes() == writes


def test_cli_options_caps_json_and_reports_the_next_offset(monkeypatch, capsys):
    labels = [f"Opção fictícia {index:04d} " + "x" * 100 for index in range(1000)]
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    monkeypatch.setattr(run, "filing_options", lambda *args: {"processo.classe": labels})
    args = ["options", "--portal", "trf5-1g", "--materia", "DIREITO PREVIDENCIÁRIO"]
    assert generic.main(args) == 0
    result = capsys.readouterr()
    first_page = json.loads(result.out)["processo.classe"]
    assert len(result.out) <= 60_000
    assert first_page == labels[: len(first_page)]
    assert f"--offset {len(first_page)}" in result.err
    assert generic.main([*args, "--offset", str(len(first_page))]) == 0
    assert json.loads(capsys.readouterr().out)["processo.classe"][0] == labels[len(first_page)]


def test_cli_subject_options_lists_only_selectable_rows_and_uses_the_portal_page(server, run_dir, monkeypatch, capsys):
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    paths = {"request_path": str(run_dir / "pedido.json"), "checkpoint_path": str(run_dir / "checkpoint.json")}
    run.run_stage("create-fill", **paths)
    server.subjects.update(
        {
            "90000": "Tema Fictício (90000)",
            "90001": "Tema Fictício (90000) | Primeiro (90001)",
            "90002": "Tema Fictício (90000) | Segundo (90002)",
        }
    )
    server.subject_nodes.add("90000")
    server.subject_page_size = 2
    writes = server.writes()
    args = ["options", "--portal", "trf5-1g", "--run", str(run_dir), "--assunto", "Tema Fictício"]
    assert generic.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert first == {
        "busca": "Tema Fictício",
        "pagina": 1,
        "total": 3,
        "resultados": [{"codigo": "90001", "nome": "Primeiro", "caminho": server.subjects["90001"]}],
    }
    assert generic.main([*args, "--page", "2"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "busca": "Tema Fictício",
        "pagina": 2,
        "total": 3,
        "resultados": [{"codigo": "90002", "nome": "Segundo", "caminho": server.subjects["90002"]}],
    }
    assert server.writes() == writes

    payload_path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["subjects"].append({"search": second["busca"], "code": "90002", "name": "Segundo"})
    _write_request(payload_path, payload)
    run.run_stage("subject", **paths)
    assert server.drafts["9001"].subjects == ["11946", "90002"]


def test_cli_subject_options_requires_a_bound_run_of_the_portal(server, run_dir, monkeypatch, capsys):
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    args = ["options", "--portal", "trf5-1g", "--assunto", "Tema Fictício"]
    with pytest.raises(SystemExit):
        generic.main(args)
    assert "--assunto exige --run" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        generic.main([*args, "--run", str(run_dir)])
    assert "precisa ter um rascunho vinculado" in capsys.readouterr().err
    assert server.requests == []


@pytest.mark.parametrize(("command", "stage"), [("create-fill", "create-fill"), ("verify", "status-check")])
def test_cli_stages_use_the_reviewed_request(pdfs, monkeypatch, capsys, command, stage):
    calls = []
    monkeypatch.setattr(run, "prepare_cli", lambda: None)
    monkeypatch.setattr(run, "run_stage", lambda *args, **kwargs: calls.append((args, kwargs)) or {"draftId": "1"})
    request = pdfs / "pedido.json"
    request.write_text(json.dumps(REQUEST, ensure_ascii=False), encoding="utf-8")
    run_dir = pdfs / "run"
    assert generic.main([command, "--request", str(request), "--run", str(run_dir)]) == 0
    run_request = run_dir / "pedido.json"
    if command == "create-fill":
        expected = _request()
        for item in expected["documentos"]:
            item["arquivo"] = str((pdfs / item["arquivo"]).resolve())
        assert json.loads(run_request.read_text(encoding="utf-8")) == expected
    else:
        assert not run_request.exists()
    assert calls == [
        (
            (stage,),
            {
                "request_path": str(run_request if command == "create-fill" else request),
                "checkpoint_path": str(run_dir / "checkpoint.json"),
            },
        )
    ]


def test_cli_does_not_run_a_stage_for_a_request_with_problems(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "run_stage", lambda *args, **kwargs: pytest.fail("no stage for a refused request"))
    request = tmp_path / "pedido.json"
    request.write_text(json.dumps(_with_party(0, nome_civil="NOME FICTÍCIO"), ensure_ascii=False), encoding="utf-8")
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


def test_tjmg_requires_existing_address_and_exact_pdf_type_before_creation():
    data = _request(portal="tjmg-pje-1g")
    data["processo"] = {
        "materia": "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO",
        "jurisdicao": "Belo Horizonte",
        "classe": "[CÍVEL] PROCEDIMENTO COMUM CÍVEL (7)",
        "assuntos": [
            {
                "codigo": "10009",
                "busca": "Recurso Administrativo",
                "nome": "Inquérito / Processo / Recurso Administrativo",
            }
        ],
        "valor_causa": "100,00",
        "justica_gratuita": False,
        "tutela_liminar": False,
    }
    author, body = data["partes"][:2]
    data["partes"] = [author, body]
    del author["representantes"], author["endereco"]["complemento"]
    body["papel"] = "RÉU/RÉ"
    data["documentos"][0]["tipo"] = "Petição Inicial"
    data["documentos"][1]["tipo"] = "Documento de Comprovação"
    plan = plan_from_request(data)
    assert plan.bodies[0].shown_role == "RÉU/RÉ"
    data["documentos"][0]["tipo"] = "PETIÇÃO INICIAL"
    with pytest.raises(InputError):
        plan_from_request(data)
    data["documentos"][0]["tipo"] = "Petição Inicial"
    del author["endereco"]
    with pytest.raises(InputError):
        plan_from_request(data)


@pytest.mark.parametrize(
    ("portal", "label"),
    [
        ("trf1-2g", "Agravo de Instrumento (202)"),
        ("tjba-2g", "AGRAVO DE INSTRUMENTO (202)"),
        ("tjba-2g", "Ação Rescisória (47)"),
        ("tjdft-2g", "AGRAVO DE INSTRUMENTO (202)"),
        ("tjdft-2g", "Ação Rescisória (47)"),
        ("trf5-tru", "AGRAVO DE INSTRUMENTO (202)"),
    ],
)
def test_second_degree_requires_origin_before_creating_a_regular_draft(portal, label):
    from jurisync.connectors.pje.filing.catalog import observed
    from jurisync.connectors.pje.filing.profiles import profile_for

    matter, jurisdiction = observed(portal)["exemplo_classificacao"]
    data = copy.deepcopy(REQUEST)
    data["portal"] = portal
    data["processo"].update(materia=matter, jurisdicao=jurisdiction, classe=label)
    data["processo"].pop("prioridades")
    data["partes"] = data["partes"][:1]
    data["partes"][0].pop("representantes")
    data["partes"][0].pop("endereco")
    data["documentos"] = []
    with pytest.raises(InputError, match="processo.processo_referencia"):
        plan_from_request(data)
    data["processo"]["processo_referencia"] = "0000001-00.2026.8.05.0001"
    assert plan_from_request(data).classification.reference_process == data["processo"]["processo_referencia"]
    assert profile_for(portal).incidental_class(label) is None
    data["processo"].pop("processo_referencia")
    data["processo"]["classe"] = "MANDADO DE SEGURANÇA CÍVEL (120)"
    assert plan_from_request(data).classification.reference_process is None
    if portal in {"trf1-2g", "trf5-tru"}:
        data["processo"]["classe"] = "AÇÃO RESCISÓRIA (47)"
        assert plan_from_request(data).classification.reference_process is None


def test_tjdft_first_degree_projects_a_company_and_its_role():
    from jurisync.connectors.pje.filing.catalog import observed

    matter, jurisdiction = observed("tjdft-1g")["exemplo_classificacao"]
    data = copy.deepcopy(REQUEST)
    data["portal"] = "tjdft-1g"
    data["processo"].update(materia=matter, jurisdicao=jurisdiction, classe="PROCEDIMENTO COMUM CÍVEL (7)")
    data["processo"].pop("prioridades")
    data["partes"] = data["partes"][:2]
    data["partes"][0].pop("representantes")
    company = data["partes"][1]
    company.pop("orgao_publico")
    company.pop("orgao_publico_nome")
    company["papel"] = "RÉU"
    data["documentos"] = []
    plan = plan_from_request(data)
    assert plan.people[0].kind == "J" and plan.people[0].tax_id == "11222333000100"
    assert plan.people[0].role == "RÉU" and plan.author.address is not None


def test_disabled_protocol_action_is_reported_without_submitting(server, run_dir, monkeypatch):
    path = run_dir / "pedido.json"
    _write_request(path, _legacy(run_dir))
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    run.run_stage("create-fill", **paths)
    original = pje_draft_fake.FakeSession._conflict_html

    def disabled(session):
        html = original(session)
        return html + '<input id="frm:btnProtocolar" disabled="disabled" type="button">' if html else html

    writes = server.writes()
    monkeypatch.setattr(pje_draft_fake.FakeSession, "_conflict_html", disabled)
    report = run.run_stage("status-check", **paths)
    assert report["pje"]["areas"]["informativo"] == "needs_review"
    assert report["pje"]["areas"]["documents"] == "verified"
    assert server.writes() == writes


@pytest.mark.parametrize("missing", ["tipo", "identificacao"])
def test_contact_requires_both_columns_only_when_supplied(missing):
    data = copy.deepcopy(REQUEST)
    contact = {"tipo": "E-mail", "identificacao": "pessoa@example.test"}
    del contact[missing]
    data["partes"][0]["contato"] = [contact]
    with pytest.raises(InputError, match=f"parte.contato.{missing}"):
        plan_from_request(data)


@pytest.mark.parametrize(
    ("markers", "expected"),
    [
        (("uncheck", "check"), "verified"),
        (("check", "uncheck"), "needs_review"),
        (("check", "check"), "inconclusive"),
        (("uncheck", "uncheck"), "inconclusive"),
        (("unknown", "check"), "inconclusive"),
    ],
)
def test_primary_subject_is_the_checked_row_not_the_first_row(server, run_dir, monkeypatch, markers, expected):
    path = run_dir / "pedido.json"
    _write_request(path, _legacy(run_dir))
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    run.run_stage("create-fill", **paths)
    data = json.loads(path.read_text(encoding="utf8"))
    data["processo"]["assuntos"].append(
        {"codigo": "7769", "busca": "Abatimento", "nome": "Abatimento proporcional do preço"}
    )
    path.write_text(json.dumps(data), encoding="utf8")
    original = pje_draft_fake.FakeSession._subjects_html

    def subjects(session):
        if not original(session):
            return ""
        rows = []
        for code, marker in zip(("7769", "11946"), markers, strict=True):
            suffix = "" if marker == "check" else "-" + marker
            rows.append(
                f'<tr class="rich-table-row"><td></td><td>{code}</td><td><img src="/radio-button{suffix}_16x16.png"></td><td>Assunto</td><td>Não</td></tr>'
            )
        return '<table id="l_processoAssuntoListList">' + "".join(rows) + "</table>"

    writes = server.writes()
    monkeypatch.setattr(pje_draft_fake.FakeSession, "_subjects_html", subjects)
    report = run.run_stage("status-check", **paths)
    assert report["pje"]["areas"]["subjects"] == expected
    assert server.writes() == writes


def test_tjdft_company_and_contact_are_checked_against_the_draft(run_dir):
    server = make_server(portals.pje("tjdft-1g"))
    path = run_dir / "pedido.json"
    payload = _legacy(run_dir)
    payload["portal"] = "tjdft-1g"
    for key in ("passive", "attorney", "otherParticipants"):
        payload.pop(key)
    cnpj = "11222333000100"
    server.people[cnpj] = pje_draft_fake.Person("EMPRESA INVENTADA", cnpj)
    payload["people"] = [{"pole": "passivo", "role": "RÉU", "cnpj": cnpj, "name": "EMPRESA INVENTADA"}]
    payload["author"]["lists"] = {"contato": [{"tipo": "E-mail", "identificacao": "pessoa@example.test"}]}
    _write_request(path, payload)
    paths = {"request_path": str(path), "checkpoint_path": str(run_dir / "checkpoint.json")}
    draft = server.drafts[run.run_stage("create-fill", **paths)["draftId"]]
    assert draft.passive[0]["cnpj"] == cnpj
    writes = server.writes()
    assert run.run_stage("status-check", **paths)["conclusion"] == "verified"
    server.people[AUTHOR_CPF].contacts.clear()
    assert run.run_stage("status-check", **paths)["pje"]["areas"]["parties"] == "missing"
    assert server.writes() == writes
