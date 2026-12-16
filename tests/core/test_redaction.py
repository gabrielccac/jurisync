import pytest

from jurisync.core.redaction import mask_cpf


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("123.456.789-09", "123.***.***-09"),
        ("12345678909", "123.***.***-09"),
        ("123456789-09", "123.***.***-09"),
        ("123.456.78909", "123.***.***-09"),
        (" 123456.789-09 ", "123.***.***-09"),
        ("PARTE - CPF: 123.456.789-09 (AUTOR)", "PARTE - CPF: 123.***.***-09 (AUTOR)"),
        ("PARTE - CPF: 123456789-09 (AUTOR)", "PARTE - CPF: 123******09 (AUTOR)"),
        ("PARTE - CPF: 12345678909", "PARTE - CPF: 123******09"),
        ("Cadastro de Pessoas Físicas: 12345678909", "Cadastro de Pessoas Físicas: 123******09"),
        (
            "Cadastro Nacional de Pessoas Jurídicas: 12345678000190",
            "Cadastro Nacional de Pessoas Jurídicas: 12345678000190",
        ),
        ("12.345.678/0001-90", "12.345.678/0001-90"),
        ("12345678000190", "12345678000190"),
        ("5000001-23.2026.4.04.0000", "5000001-23.2026.4.04.0000"),
        ("OAB/SC 123.456", "OAB/SC 123.456"),
        ("SC123456", "SC123456"),
        ("processo 1234567890123", "processo 1234567890123"),
        ("", ""),
        (None, None),
    ],
)
def test_mask_cpf(value, expected):
    assert mask_cpf(value) == expected


def test_mask_email_keeps_the_first_letter_and_the_domain():
    from jurisync.core.redaction import mask_email

    assert mask_email("fulana.teste@example.com") == "f***@example.com"
    assert mask_email("contato: a@b.example.org; ok") == "contato: a***@b.example.org; ok"
    assert mask_email(None) is None and mask_email("sem e-mail") == "sem e-mail"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("processo 0001234-56.2024.8.25.0001 não encontrado", "processo [processo] não encontrado"),
        ("processo 00012345620248250001", "processo [processo]"),
        ("CPF 123.456.789-09", "CPF 123.***.***-09"),
        ("CNPJ 12.345.678/0001-90", "CNPJ [número]"),
        ("fulana@example.com recusada", "f***@example.com recusada"),
        ("em 2026-12-02 GET [path] -> 302 após 4500 ms", "em 2026-12-02 GET [path] -> 302 após 4500 ms"),
        ("OAB/SE 12345, portal tjse-portaladv", "OAB/SE 12345, portal tjse-portaladv"),
    ],
)
def test_mask_identifiers_keeps_what_explains_a_failure_and_drops_who_it_was_about(value, expected):
    from jurisync.core.redaction import mask_identifiers

    assert mask_identifiers(value) == expected
