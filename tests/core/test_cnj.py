"""CNJ numbers: one pattern, the mask, the segments and the check digits."""

import unittest

from jurisync.core import cnj

NUMBER = "0000001-00.2026.4.05.8300"


def numbered(sequence, rest):
    """A fictitious number with valid check digits: NNNNNNN + AAAAJTROOOO."""
    check = 98 - int(sequence + rest + "00") % 97
    return cnj.mask(f"{sequence}{check:02d}{rest}")


class CnjTest(unittest.TestCase):
    def test_parse_splits_a_whole_formatted_number(self):
        self.assertEqual(cnj.parse(NUMBER), ("0000001", "00", "2026", "4", "05", "8300"))
        for wrong in ("00000010020264058300", f" {NUMBER}", f"{NUMBER}\n", NUMBER[:-1]):
            self.assertIsNone(cnj.parse(wrong))

    def test_mask_formats_twenty_digits_only(self):
        self.assertEqual(cnj.mask("00000010020264058300"), NUMBER)
        self.assertEqual(cnj.mask(NUMBER), NUMBER)
        self.assertIsNone(cnj.mask("123"))
        self.assertIsNone(cnj.mask(None))

    def test_word_finds_only_whole_numbers(self):
        text = f"Processo {NUMBER}; 9{NUMBER}"
        self.assertEqual(cnj.NUMBER.findall(text), [NUMBER, NUMBER])
        self.assertEqual(cnj.WORD.findall(text), [NUMBER])

    def test_valid_checks_the_check_digits(self):
        number = numbered("0000001", "20264058300")
        self.assertTrue(cnj.valid(number))
        self.assertTrue(cnj.valid(cnj.digits(number)))
        wrong = number[:8] + str((int(number[8]) + 1) % 10) + number[9:]
        self.assertFalse(cnj.valid(wrong))
        self.assertFalse(cnj.valid("123"))
