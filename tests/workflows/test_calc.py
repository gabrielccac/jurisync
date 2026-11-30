"""calc.money and calc.digits, which workflows/filing uses for the claim value and CPFs."""

import unittest
from decimal import Decimal

from jurisync.workflows.petitions import calc


class MoneyTest(unittest.TestCase):
    def test_brazilian_and_plain_amounts(self):
        cases = {
            20000: "20000",
            20000.5: "20000.50",
            "20000": "20000",
            "20000.50": "20000.50",
            "20000.5": "20000.5",
            "20.000": "20000",
            "20.000,50": "20000.50",
            "1.234.567,89": "1234567.89",
            "1.234.567": "1234567",
            "1.234": "1234",
            "100,5": "100.5",
            "R$ 5.000,00": "5000.00",
            "R$5.000": "5000",
            "5000,00": "5000.00",
            "0,50": "0.50",
            "0.50": "0.50",
            " 7 ": "7",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(calc.money(value), Decimal(expected))
        self.assertEqual(calc.money(Decimal("12.345")), Decimal("12.345"))
        self.assertIsNone(calc.money(None))
        self.assertIsNone(calc.money(""))

    def test_ambiguous_or_malformed_amounts_are_refused(self):
        for value in (
            "1.23.4",
            "20.0000",
            "01.234",
            "1.234.5",
            "20.000.50",
            "20,000.50",
            "1,2,3",
            "5.000,000",
            "12.34,56",
            "0.000",
            "abc",
            "-5,00",
            "1e3",
            "R$",
            True,
            -5,
            float("nan"),
            ["1"],
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Invalid amount"):
                calc.money(value)

    def test_digits_keeps_only_the_digits(self):
        self.assertEqual(calc.digits("000.000.000-00"), "00000000000")
        self.assertEqual(calc.digits(None), "")


if __name__ == "__main__":
    unittest.main()
