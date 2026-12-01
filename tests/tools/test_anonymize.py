"""The fixture anonymizer: same fake for the same value, valid CNJ, invalid tax ids, and every other byte kept."""

import json
import re

import pytest

from tools.anonymize import Anonymizer, cnj_check, cnj_valid, cnpj_valid, cpf_valid, names_from_json

SALT = "test-salt"
# Invented values only: a CNJ built here with valid check digits, a made-up hash and document id.
CNJ = f"1234567-{cnj_check('1234567', '2026', '8', '26', '0100')}.2026.8.26.0100"
CNJ_DIGITS = CNJ.replace("-", "").replace(".", "")
HASH = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
DOC = "123456789012345678901234567890"


def anonymize(text, names=(), salt=SALT):
    return Anonymizer(salt, names).anonymize_text(text)


def test_a_salt_is_required():
    with pytest.raises(ValueError):
        Anonymizer("")


def test_the_same_salt_gives_the_same_fakes_and_another_salt_other_fakes():
    text = f"<td>{CNJ}</td><td>529.982.247-25</td>"
    assert anonymize(text) == anonymize(text)
    assert anonymize(text) != anonymize(text, salt="other")


def test_a_cnj_number_keeps_year_segment_court_origin_and_valid_check_digits_in_both_spellings():
    assert cnj_valid(CNJ_DIGITS)
    out = anonymize(f'<a href="p.php?num_processo={CNJ_DIGITS}">{CNJ}</a>')
    formatted = re.search(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}", out).group(0)
    bare = re.search(r"num_processo=(\d{20})", out).group(1)
    assert formatted.endswith(".2026.8.26.0100")
    assert not formatted.startswith("1234567")
    assert re.sub(r"\D", "", formatted) == bare
    assert cnj_valid(bare)


def test_cpf_and_cnpj_become_fakes_with_invalid_check_digits_and_masks_stay_masks():
    out = anonymize("CPF 529.982.247-25, bare 52998224725, CNPJ 11.222.333/0001-81, masked ***.982.247-**")
    numbers = re.findall(r"[\d*]{3}\.[\d*]{3}\.[\d*]{3}-[\d*]{2}|\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}|\d{11}", out)
    assert len(numbers) == 4
    assert "529.982.247-25" not in out and "52998224725" not in out and "11.222.333/0001-81" not in out
    for number in numbers:
        digits = re.sub(r"\D", "", number)
        assert not cpf_valid(digits) and not cnpj_valid(digits)
    assert re.search(r"\*\*\*\.\d{3}\.\d{3}-\*\*", out)


def test_names_are_swapped_in_every_spelling_with_their_case():
    raw = (
        '<td>ZULÉIA DA QUIRAPA VANDOLI</td><span title="Zul&eacute;ia da Quirapa Vandoli">x</span>'
        '{"nome": "Zul\\u00e9ia da Quirapa Vandoli"} q=Zul%C3%A9ia+Vandoli'
    )
    out = anonymize(raw, names=["Zuléia da Quirapa Vandoli"])
    for token in (
        "ZULÉIA",
        "Zuléia",
        "Zul&eacute;ia",
        "Zul\\u00e9ia",
        "Zul%C3%A9ia",
        "QUIRAPA",
        "Quirapa",
        "VANDOLI",
        "Vandoli",
    ):
        assert token not in out
    upper = re.search(r"<td>([A-Z]+) DA ([A-Z]+) ([A-Z]+)</td>", out)
    title = re.search(r'title="([A-Z][a-z]+) da ([A-Z][a-z]+) ([A-Z][a-z]+)"', out)
    assert upper and title
    assert [g.lower() for g in upper.groups()] == [g.lower() for g in title.groups()]


def test_names_under_name_keys_and_capitalised_runs_are_found_without_a_seed_list():
    out = anonymize('{"nomeParte": "Tirsolina Wenderkapo"} <td>ALVORINDO QUEBRANTO</td> <p>o processo segue</p>')
    assert "Tirsolina" not in out and "Wenderkapo" not in out
    assert "ALVORINDO" not in out and "QUEBRANTO" not in out
    assert "<p>o processo segue</p>" in out


def test_contacts_tokens_and_session_values_are_swapped():
    raw = (
        "mail fulano.tal@gmail.com fone (48) 99999-1234 CEP 88015-200 OAB/SC 98.765 SC059999 "
        f'<a href="x.php?acao=ver&hash={HASH}&doc={DOC}">'
        '<input type="hidden" name="javax.faces.ViewState" value="-1234567890123:987654321" />'
        '<a href="/pje/x.seam;jsessionid=AbC123xYz789QQ">'
        "\nCookie: PHPSESSID=abcdef123456; other=1\n"
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlMTIz"
    )
    out = anonymize(raw)
    for secret in (
        "fulano.tal",
        "99999-1234",
        "88015-200",
        "98.765",
        "059999",
        HASH,
        DOC,
        "1234567890123:987654321",
        "AbC123xYz789QQ",
        "abcdef123456",
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0",
    ):
        assert secret not in out, secret
    assert re.search(r"hash=[0-9a-f]{32}&doc=\d{30}\"", out)
    assert 'name="javax.faces.ViewState" value="-' in out
    assert "acao=ver" in out


def test_the_same_id_maps_to_the_same_fake_in_a_list_and_a_detail():
    out = anonymize(f'<a id="evento_{DOC}"></a>{{"id": "{DOC}"}}')
    ids = re.findall(r"\d{30}", out)
    assert len(ids) == 2 and ids[0] == ids[1]


def test_timestamps_and_dates_are_kept():
    raw = '{"data": 1764417600000, "dt": "2026-11-30", "compact": "20261130", "br": "30/11/2026 10:56"}'
    assert anonymize(raw) == raw


def test_every_byte_outside_the_swapped_values_is_kept_even_in_malformed_html():
    template = (
        "<html><body><table><tr><td class=x>{}<td>{}</tr><p unclosed <b>Evento 12 - Juntada &nbsp; "
        "<!-- comentário --></table>\r\n<script>var a = '{}';</script>"
    )
    raw = template.format(CNJ, "MERVALINO TRUZZEPI", HASH)
    out = anonymize(raw)
    skeleton = re.escape(template).replace(re.escape("{}"), "(.+?)")
    match = re.fullmatch(skeleton, out, flags=re.S)
    assert match
    assert all(value not in out for value in ("1234567", "MERVALINO", "TRUZZEPI", HASH[:10]))


def test_json_stays_valid_json():
    raw = '{"a": [{"nome": "Ermiralda Fonteluzi", "cpf": "529.982.247-25", "n": 98765432101234}], "ok": true}'
    out = anonymize(raw)
    data = json.loads(out)
    assert data["ok"] is True and data["a"][0]["nome"] != "Ermiralda Fonteluzi"


def test_latin1_pages_stay_latin1_and_keep_their_accents():
    raw = "<td>Ação de cobrança</td><td>ERMIVALDO PASCOLUZZI</td>".encode("latin-1")
    out = Anonymizer(SALT).anonymize_bytes(raw)
    text = out.decode("latin-1")
    assert "<td>Ação de cobrança</td>" in text
    assert "ERMIVALDO" not in text


def test_names_from_json_reads_person_names_at_any_depth_and_skips_labels():
    data = {
        "partes": [{"nome": "Anelira Betuzzo", "polo": "ATIVO"}],
        "x": {"advogado": "Caivaldo Deltrino", "id": 1},
        "classe": {"nome": "Apelação Cível", "codigo": 198},
        "menu": [{"name": "Acervo geral"}],
    }
    assert set(names_from_json(data)) == {"Anelira Betuzzo", "Caivaldo Deltrino"}


def test_a_known_name_is_swapped_whole_in_any_case_even_when_its_words_are_ordinary_vocabulary():
    anonymizer = Anonymizer(SALT, ["Pedra de Vento Nuvem Filho"], vocabulary=["pedra", "vento", "nuvem", "filho"])
    out = anonymizer.anonymize_text("<b>PEDRA DE VENTO NUVEM FILHO</b> <i>pedra de vento nuvem filho</i> filho")
    assert "VENTO" not in out and "vento" not in out and "NUVEM" not in out
    assert re.search(r"<b>[A-Z]+ DE [A-Z]+ [A-Z]+ [A-Z]+</b> <i>[a-z]+ de [a-z]+ [a-z]+ [a-z]+</i> filho$", out)


def test_a_known_name_word_that_is_ordinary_vocabulary_is_kept_in_labels():
    anonymizer = Anonymizer(SALT, ["Recurso Tartavelli"], vocabulary=["recurso"])
    out = anonymizer.anonymize_text("<th>Processo/Recurso</th><td>Recurso Tartavelli</td><td>TARTAVELLI</td>")
    assert "<th>Processo/Recurso</th>" in out
    assert "Tartavelli" not in out and "TARTAVELLI" not in out


def test_initials_of_a_known_name_are_swapped():
    out = Anonymizer(SALT, ["J. S. M."]).anonymize_text('{"nome": "J. S. M."} parte J.S.M. recorrente')
    assert "J. S. M." not in out and "J.S.M." not in out
    assert re.search(r'"nome": "[A-Z]\. [A-Z]\. [A-Z]\."', out)


def test_court_codes_and_numbers_outside_cnj_are_swapped_but_dates_beside_them_are_kept():
    raw = (
        '<div id="divProcesso01000L4Q80000">cdProcesso=01000L4Q80000</div> TJ 1.0000.25.123456-7/001 '
        'OAB 987651-0-MG "dataRegistroProtocolo": "2025-03-12T10:00:00"'
    )
    out = anonymize(raw)
    assert "01000L4Q80000" not in out and "123456-7" not in out and "987651-0" not in out
    assert re.search(r'id="divProcesso([0-9A-Z]{13})">cdProcesso=\1<', out)
    assert re.search(r"TJ 1\.0000\.25\.\d{6}-\d/\d{3}", out)
    assert '"2025-03-12T10:00:00"' in out


def test_initials_that_are_also_connectors_are_swapped_and_lowercase_identifiers_are_kept():
    anonymizer = Anonymizer(SALT, ["E. O. A.", "Pessoa Tartavelli"])
    out = anonymizer.anonymize_text('{"nome": "E. O. A."} acao=pessoa_alterar <td>Pessoa Tartavelli</td>')
    assert "E. O. A." not in out
    assert "acao=pessoa_alterar" in out


def test_an_oab_written_as_digits_and_state_is_swapped():
    out = anonymize('<input type="hidden" value="987650SP">')
    assert "987650SP" not in out and re.search(r'value="\d{6}SP"', out)


def test_registry_class_and_publication_numbers_are_swapped_even_as_json_numbers():
    raw = '{"numeroRegistro": "202501234567", "numeroProcessoClasse": 123456, "nuSeqPub": 4567, "dataRegistro": "2025-01-02"}'
    data = json.loads(anonymize(raw))
    assert data["numeroRegistro"] != "202501234567" and len(data["numeroRegistro"]) == 12
    assert data["numeroProcessoClasse"] != 123456 and len(str(data["numeroProcessoClasse"])) == 6
    assert data["nuSeqPub"] != 4567
    assert data["dataRegistro"] == "2025-01-02"


def test_a_name_in_a_person_position_is_swapped_even_when_its_words_are_ordinary():
    raw = (
        "Para Dr(a). Pedra Nuvem Vento. Responsável: Areia Chuva de Folha\n"
        "<td>Magistrado:</td><td>Cevada Orvalho</td> Polo ativo: CASCATA RELVA"
    )
    out = Anonymizer(
        SALT, vocabulary=["pedra", "nuvem", "vento", "areia", "chuva", "folha", "cevada", "orvalho"]
    ).anonymize_text(raw)
    for word in ("Pedra", "Nuvem", "Vento", "Areia", "Chuva", "Folha", "Cevada", "Orvalho", "CASCATA", "RELVA"):
        assert word not in out, word
    assert "Para Dr(a). " in out and "Responsável: " in out and "<td>Magistrado:</td><td>" in out


def test_a_registry_number_that_looks_like_a_date_and_time_is_still_swapped_but_page_totals_are_kept():
    raw = '{"numeroRegistro": "202512011030", "totalRegistros": 32, "id": "cdLocalPub=12,nuSeqPub=345678"}'
    data = json.loads(anonymize(raw))
    assert data["numeroRegistro"] != "202512011030"
    assert data["totalRegistros"] == 32
    assert re.fullmatch(r"cdLocalPub=\d{2},nuSeqPub=\d{6}", data["id"]) and "345678" not in data["id"]


def test_the_same_number_gets_the_same_fake_as_json_number_string_and_parameter():
    out = anonymize('{"nuSeqPub": 345678} {"nuSeqPub": "345678"} x?nuSeqPub=345678&a=1')
    fakes = re.findall(r"(?<!\d)\d{6}(?!\d)", out)
    assert len(fakes) == 3 and len(set(fakes)) == 1 and fakes[0] != "345678"


def test_video_meeting_ids_passwords_and_links_are_swapped():
    raw = (
        '"url": "https://x.zoom.us/j/98765432101?pwd=AbCdEfGh12345678IjKlMn  ID da reunião: 987 6543 2101 Senha: 445566"'
        " https://meet.google.com/abc-defg-hij"
    )
    out = anonymize(raw)
    for secret in ("98765432101", "AbCdEfGh12345678IjKlMn", "987 6543 2101", "445566", "abc-defg-hij"):
        assert secret not in out, secret
    assert re.search(r"ID da reunião: \d{3} \d{4} \d{4} Senha: \d{6}", out)


def test_order_numbers_document_numbers_with_year_and_user_data_ids_are_swapped():
    raw = (
        '{"numeroOrdemDJ": 8701, "textoFase": "Ofício nº 004321/2019-XY e Petição nº 765432/2026"}'
        '<body data-usuario-id="765123" data-usuario-nome="Zuléia Quirapa">'
    )
    out = anonymize(raw)
    data = json.loads(out[: out.index("}") + 1])
    assert data["numeroOrdemDJ"] != 8701
    assert "004321/2019" not in out and "765432/2026" not in out
    assert re.search(r"Ofício nº \d{6}/2019-XY e Petição nº \d{6}/2026", out)
    assert 'data-usuario-id="765123"' not in out and re.search(r'data-usuario-id="\d{6}"', out)


def test_party_row_ids_monitoring_page_ids_and_short_year_numbers_are_swapped():
    raw = (
        '{"seq": 4321, "seqParteProcesso": 7, "tipo": "Parte"} '
        '<script src="a.js|rid=RID_12345678|rpid=-1234567890|domain=x"></script> '
        "informado (54321/2011 ou 54321/11 retorna"
    )
    out = anonymize(raw)
    data = json.loads(out[: out.index("}") + 1])
    assert data["seq"] != 4321
    assert "1234567890" not in out and re.search(r"\|rpid=-\d{10}\|domain=x", out)
    assert "54321/" not in out and re.search(r"\(\d{5}/2011 ou \d{5}/11 retorna", out)


def test_landline_phones_in_signatures_lists_and_spaced_forms_are_swapped():
    raw = "<br>Fone: (51) 3213.4567</td> Secretaria (51 3213 4568 ou 51 3213 4569). cep: 79002-123, telefones: 3317-8821, 3317-8822."
    out = anonymize(raw)
    for real in ("3213.4567", "3213 4568", "3213 4569", "3317-8821", "3317-8822", "79002-123"):
        assert real not in out, real
    assert re.search(r"Fone: \(\d{2}\) \d{4}\.\d{4}</td> Secretaria \(\d{2} \d{4} \d{4} ou \d{2} \d{4} \d{4}\)", out)
    assert re.search(r"telefones: \d{4}-\d{4}, \d{4}-\d{4}\.", out)


def test_process_fields_and_any_class_acronym_with_a_number_are_swapped_whatever_the_class():
    raw = (
        '{"processo": "XQZ 123", "siglaClasse": "XQZ", "numeroProcessoClasse": 123, "numeroProcesso": "AbCd 2345678"}'
        " AbCd 1.234.567 e Ztq 4567 em 2025"
    )
    out = anonymize(raw)
    data = json.loads(out[: out.index("}") + 1])
    assert data["processo"].startswith("XQZ ") and data["processo"] != "XQZ 123"
    assert data["processo"] == f"XQZ {data['numeroProcessoClasse']}" and data["siglaClasse"] == "XQZ"
    assert re.fullmatch(r"AbCd \d{7}", data["numeroProcesso"]) and "2345678" not in out
    assert "1.234.567" not in out and re.search(r"AbCd \d\.\d{3}\.\d{3} e Ztq \d{4} em 2025", out)
    assert "Ztq 4567" not in out


def test_amounts_and_claim_values_become_fakes_of_the_same_shape():
    raw = (
        '<span title="R$ 12.345,67">R$ 12.345,67</span> {"valorCausa": "15000.00", "valorAcao": 2500}'
        ' <div id="valorAcaoProcesso"><span title="23.456,78">23.456,78</span> <!-- GET 200 x -->'
    )
    out = anonymize(raw)
    assert "12.345,67" not in out and "15000.00" not in out and '"valorAcao": 2500' not in out
    fakes = re.findall(r"R\$ (\d{2}\.\d{3},\d{2})", out)
    assert len(fakes) == 2 and fakes[0] == fakes[1]
    assert re.search(r'"valorCausa": "\d{5}\.\d{2}", "valorAcao": \d{4}\}', out)
    assert "23.456,78" not in out and re.search(r'title="(\d{2}\.\d{3},\d{2})">\1</span>', out)
    assert "<!-- GET 200 x -->" in out


def test_long_decision_text_in_json_is_replaced_but_short_labels_are_kept():
    decision = "Ante o exposto, declaro a nulidade da senten\\u00e7a e determino o retorno dos autos, " * 3
    raw = json.dumps({"descricao": decision, "titulo": "Mero expediente"}, ensure_ascii=False).replace("\\\\u", "\\u")
    raw += ' {"descricao": "Intimação das partes."}'
    out = anonymize(raw)
    data = json.loads(out[: out.index("}") + 1])
    assert "exposto" not in data["descricao"] and len(data["descricao"]) == len(
        json.loads(raw[: raw.index("}") + 1])["descricao"]
    )
    assert data["titulo"] == "Mero expediente" and '{"descricao": "Intimação das partes."}' in out
