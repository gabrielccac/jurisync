"""No fixture may carry a real-looking CPF or CNPJ: every one with valid check digits must be on the fictitious list."""

import re
from pathlib import Path

import pytest

from tools.anonymize import cnpj_valid, cpf_valid

ROOT = Path(__file__).parent
FIXTURES = sorted(p for p in ROOT.rglob("*") if p.is_file() and "fixtures" in p.relative_to(ROOT).parts)

# Invented numbers some fixtures use on purpose; anything else with valid check digits is treated as real.
FICTITIOUS = frozenset({"123.456.789-09", "12345678909"})

# Any mix of dots, dashes, slashes or single spaces between the groups, including partial punctuation.
FORMATTED = re.compile(
    r"(?<![\d.])(\d{3}[. -]?\d{3}[. -]?\d{3}[. -]?\d{2}|\d{2}[. ]?\d{3}[. ]?\d{3}[/ ]?\d{4}[. -]?\d{2})(?![\d-])"
)
BARE = re.compile(r"(?<!\d)(\d{11}|\d{14})(?!\d)")


def valid_tax_ids(text):
    found = set()
    for match in FORMATTED.finditer(text):
        digits = re.sub(r"\D", "", match.group(1))
        if cpf_valid(digits) or cnpj_valid(digits):
            found.add(match.group(1))
    for match in BARE.finditer(text):
        digits = match.group(1)
        if (len(digits) == 11 and cpf_valid(digits)) or (len(digits) == 14 and cnpj_valid(digits)):
            found.add(digits)
    return found


def test_there_are_fixtures_to_scan():
    assert len(FIXTURES) > 50


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_no_fixture_carries_a_valid_cpf_or_cnpj_outside_the_fictitious_list(path):
    text = path.read_bytes().decode("utf-8", errors="replace")
    assert valid_tax_ids(text) - FICTITIOUS == set()


def test_the_scan_catches_formatted_and_bare_numbers():
    assert valid_tax_ids("cpf 529.982.247-25 e 52998224725, cnpj 11.222.333/0001-81") == {
        "529.982.247-25",
        "52998224725",
        "11.222.333/0001-81",
    }
    assert valid_tax_ids("cpf 529 982 247 25, 529.982247-25, 529982.247 25") == {
        "529 982 247 25",
        "529.982247-25",
        "529982.247 25",
    }
    assert valid_tax_ids("529.982.247-26 11222333000182 123456789012") == set()
