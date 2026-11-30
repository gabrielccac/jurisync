"""Amounts and identifiers read from filing documents. The petitions flow that also used this module now lives in
gabrielccac/peticionamento."""

import re
from decimal import Decimal

GROUPED = r"[1-9]\d{0,2}(?:\.\d{3})+"
AMOUNT = re.compile(rf"(?P<whole>\d+|{GROUPED})(?:,(?P<cents>\d{{1,2}}))?")
PLAIN_DECIMAL = re.compile(r"\d+\.\d{1,2}")


def digits(value):
    """Only the digits of a CPF, a case number or any other formatted identifier."""
    return re.sub(r"\D", "", str(value or ""))


def money(value):
    """Read an amount as a Decimal; ``None`` when empty.

    Text is Brazilian: ``.`` separates thousands and ``,`` the cents, so ``"20.000"`` is twenty thousand and
    ``"20.000,50"`` has fifty cents. A dot followed by one or two digits and no comma (``"20000.50"``) is the decimal
    point of a number written by a program. Anything else (``"20.0000"``, ``"1.23.4"``, ``"20,000.50"``) is refused
    instead of guessed.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise ValueError(f"Invalid amount: {value!r}")
        return number
    text = re.sub(r"^R\$", "", str(value).strip(), flags=re.I).strip() if isinstance(value, str) else ""
    match = AMOUNT.fullmatch(text)
    if match:
        return Decimal(f"{match['whole'].replace('.', '')}.{match['cents'] or '0'}".removesuffix(".0"))
    if PLAIN_DECIMAL.fullmatch(text):
        return Decimal(text)
    raise ValueError(f"Invalid amount: {value!r} (write it as 20000,00 or 20.000,00)")
