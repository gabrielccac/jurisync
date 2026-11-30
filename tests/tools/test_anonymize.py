"""The fixture anonymizer: same fake for the same value, valid CNJ, invalid tax ids, and every other byte kept."""

import json
import re

import pytest

from tools.anonymize import Anonymizer, cnj_valid, cnpj_valid, cpf_valid, names_from_json

SALT = "test-salt"


def anonymize(text, names=(), salt=SALT):
    return Anonymizer(salt, names).anonymize_text(text)


def test_a_salt_is_required():
    with pytest.raises(ValueError):
        Anonymizer("")


def test_the_same_salt_gives_the_same_fakes_and_another_salt_other_fakes():
    text = "<td>5014937-79.2025.8.24.0075</td><td>529.982.247-25</td>"
    assert anonymize(text) == anonymize(text)
    assert anonymize(text) != anonymize(text, salt="other")


def test_a_cnj_number_keeps_year_segment_court_origin_and_valid_check_digits_in_both_spellings():
    out = anonymize('<a href="p.php?num_processo=50149377920258240075">5014937-79.2025.8.24.0075</a>')
    formatted = re.search(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}", out).group(0)
    bare = re.search(r"num_processo=(\d{20})", out).group(1)
    assert formatted.endswith(".2025.8.24.0075")
    assert not formatted.startswith("5014937")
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
        '<td>JOSÉ DA SILVA SAURO</td><span title="Jos&eacute; da Silva Sauro">x</span>'
        '{"nome": "Jos\\u00e9 da Silva Sauro"} q=Jos%C3%A9+Sauro'
    )
    out = anonymize(raw, names=["José da Silva Sauro"])
    for token in ("JOSÉ", "José", "Jos&eacute;", "Jos\\u00e9", "Jos%C3%A9", "SILVA", "Silva", "SAURO", "Sauro"):
        assert token not in out
    upper = re.search(r"<td>([A-Z]+) DA ([A-Z]+) ([A-Z]+)</td>", out)
    title = re.search(r'title="([A-Z][a-z]+) da ([A-Z][a-z]+) ([A-Z][a-z]+)"', out)
    assert upper and title
    assert [g.lower() for g in upper.groups()] == [g.lower() for g in title.groups()]


def test_names_under_name_keys_and_capitalised_runs_are_found_without_a_seed_list():
    out = anonymize('{"nomeParte": "Gertrudes Wanderkamp"} <td>ALFREDINHO QUERUBIM</td> <p>o processo segue</p>')
    assert "Gertrudes" not in out and "Wanderkamp" not in out
    assert "ALFREDINHO" not in out and "QUERUBIM" not in out
    assert "<p>o processo segue</p>" in out


def test_contacts_tokens_and_session_values_are_swapped():
    raw = (
        "mail fulano.tal@gmail.com fone (48) 99999-1234 CEP 88015-200 OAB/SC 12.345 SC059999 "
        '<a href="x.php?acao=ver&hash=8cfe7d901d428fe8aa5cde9bac1c9aa6&doc=311762428514959887484951568486">'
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
        "12.345",
        "059999",
        "8cfe7d901d428fe8aa5cde9bac1c9aa6",
        "311762428514959887484951568486",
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
    out = anonymize('<a id="evento_311762428514959887484951568486"></a>{"id": "311762428514959887484951568486"}')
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
    raw = template.format("5014937-79.2025.8.24.0075", "MARCOLINO TREVISAN", "8cfe7d901d428fe8aa5cde9bac1c9aa6")
    out = anonymize(raw)
    skeleton = re.escape(template).replace(re.escape("{}"), "(.+?)")
    match = re.fullmatch(skeleton, out, flags=re.S)
    assert match
    assert all(value not in out for value in ("5014937", "MARCOLINO", "TREVISAN", "8cfe7d901d"))


def test_json_stays_valid_json():
    raw = '{"a": [{"nome": "Ermengarda Fontoura", "cpf": "529.982.247-25", "n": 31176242851495}], "ok": true}'
    out = anonymize(raw)
    data = json.loads(out)
    assert data["ok"] is True and data["a"][0]["nome"] != "Ermengarda Fontoura"


def test_latin1_pages_stay_latin1_and_keep_their_accents():
    raw = "<td>Ação de cobrança</td><td>ERMENEGILDO PASCOALINO</td>".encode("latin-1")
    out = Anonymizer(SALT).anonymize_bytes(raw)
    text = out.decode("latin-1")
    assert "<td>Ação de cobrança</td>" in text
    assert "ERMENEGILDO" not in text


def test_names_from_json_reads_person_names_at_any_depth_and_skips_labels():
    data = {
        "partes": [{"nome": "Ana Beta", "polo": "ATIVO"}],
        "x": {"advogado": "Caio Delta", "id": 1},
        "classe": {"nome": "Apelação Cível", "codigo": 198},
        "menu": [{"name": "Acervo geral"}],
    }
    assert set(names_from_json(data)) == {"Ana Beta", "Caio Delta"}


def test_a_known_name_is_swapped_whole_in_any_case_even_when_its_words_are_ordinary_vocabulary():
    anonymizer = Anonymizer(SALT, ["José de Souza Batista Filho"], vocabulary=["jose", "souza", "batista", "filho"])
    out = anonymizer.anonymize_text("<b>JOSÉ DE SOUZA BATISTA FILHO</b> <i>josé de souza batista filho</i> filho")
    assert "SOUZA" not in out and "souza" not in out and "BATISTA" not in out
    assert re.search(r"<b>[A-Z]+ DE [A-Z]+ [A-Z]+ [A-Z]+</b> <i>[a-z]+ de [a-z]+ [a-z]+ [a-z]+</i> filho$", out)


def test_a_known_name_word_that_is_ordinary_vocabulary_is_kept_in_labels():
    anonymizer = Anonymizer(SALT, ["Recurso Tartaglione"], vocabulary=["recurso"])
    out = anonymizer.anonymize_text("<th>Processo/Recurso</th><td>Recurso Tartaglione</td><td>TARTAGLIONE</td>")
    assert "<th>Processo/Recurso</th>" in out
    assert "Tartaglione" not in out and "TARTAGLIONE" not in out


def test_initials_of_a_known_name_are_swapped():
    out = Anonymizer(SALT, ["J. S. M."]).anonymize_text('{"nome": "J. S. M."} parte J.S.M. recorrente')
    assert "J. S. M." not in out and "J.S.M." not in out
    assert re.search(r'"nome": "[A-Z]\. [A-Z]\. [A-Z]\."', out)


def test_court_codes_and_numbers_outside_cnj_are_swapped_but_dates_beside_them_are_kept():
    raw = (
        '<div id="divProcesso01000L4Q80000">cdProcesso=01000L4Q80000</div> TJ 1.0000.25.123456-7/001 '
        'OAB 123456-0-MG "dataRegistroProtocolo": "2025-03-12T10:00:00"'
    )
    out = anonymize(raw)
    assert "01000L4Q80000" not in out and "123456-7" not in out and "123456-0" not in out
    assert re.search(r'id="divProcesso([0-9A-Z]{13})">cdProcesso=\1<', out)
    assert re.search(r"TJ 1\.0000\.25\.\d{6}-\d/\d{3}", out)
    assert '"2025-03-12T10:00:00"' in out


def test_initials_that_are_also_connectors_are_swapped_and_lowercase_identifiers_are_kept():
    anonymizer = Anonymizer(SALT, ["E. O. A.", "Pessoa Tartaglione"])
    out = anonymizer.anonymize_text('{"nome": "E. O. A."} acao=pessoa_alterar <td>Pessoa Tartaglione</td>')
    assert "E. O. A." not in out
    assert "acao=pessoa_alterar" in out


def test_an_oab_written_as_digits_and_state_is_swapped():
    out = anonymize('<input type="hidden" value="123456SP">')
    assert "123456SP" not in out and re.search(r'value="\d{6}SP"', out)
