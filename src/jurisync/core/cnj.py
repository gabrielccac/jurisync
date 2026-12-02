"""CNJ process numbers (NNNNNNN-DD.AAAA.J.TR.OOOO): one pattern, the segments and the mask."""

import re
from typing import cast

TEXT = r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}"
NUMBER = re.compile(TEXT)
WORD = re.compile(rf"\b{TEXT}\b")
_PARTS = re.compile(r"(\d{7})-(\d{2})\.(\d{4})\.(\d)\.(\d{2})\.(\d{4})")


def digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def parse(value: str | None) -> tuple[str, ...] | None:
    """The six segments of a whole formatted number, or None."""
    match = _PARTS.fullmatch(cast(str, value))
    return match.groups() if match else None


def mask(value: str | None) -> str | None:
    """The formatted number of the 20 digits in ``value``, or None."""
    value = digits(value)
    if len(value) != 20:
        return None
    return f"{value[:7]}-{value[7:9]}.{value[9:13]}.{value[13]}.{value[14:16]}.{value[16:]}"
