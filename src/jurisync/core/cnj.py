"""CNJ process numbers (Res. CNJ 65/2008): NNNNNNN-DD.AAAA.J.TR.OOOO, one pattern for every connector.

``NUMBER`` finds a formatted number inside a text, ``WORD`` only a whole one (not glued to other digits or letters).
``parse`` splits a formatted number into its six segments, ``mask`` formats the 20 digits a portal sends without
punctuation, and ``valid`` checks the two check digits (DD, ISO 7064 mod 97-10).
"""

import re

TEXT = r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}"
NUMBER = re.compile(TEXT)
WORD = re.compile(rf"\b{TEXT}\b")
PARTS = re.compile(r"(\d{7})-(\d{2})\.(\d{4})\.(\d)\.(\d{2})\.(\d{4})")


def digits(value):
    """The digits of a number given with or without punctuation."""
    return re.sub(r"\D", "", value or "")


def parse(value):
    """``(NNNNNNN, DD, AAAA, J, TR, OOOO)`` of a formatted number (the whole text), or None."""
    match = PARTS.fullmatch(value)
    return match.groups() if match else None


def mask(value):
    """The formatted number of the 20 digits in ``value`` (punctuation ignored), or None when there are not 20."""
    value = digits(value)
    if len(value) != 20:
        return None
    return f"{value[:7]}-{value[7:9]}.{value[9:13]}.{value[13]}.{value[14:16]}.{value[16:]}"


def valid(value):
    """Whether the check digits (DD) of a number, formatted or as 20 digits, match the rest."""
    value = digits(value)
    return len(value) == 20 and int(value[:7] + value[9:] + value[7:9]) % 97 == 1
