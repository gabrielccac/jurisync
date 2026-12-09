"""Upload file names and how PJe stores them."""

import re
import unicodedata
from pathlib import Path


def ascii_name(name: str) -> str:
    """ASCII filename for uploads: PJe stores UTF-8 names as Latin-1 mojibake (PETIÇÃO -> PETIÃÃO)."""
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r'[\r\n"\\/]', "_", folded).strip()


def upload_name(path: Path) -> str:
    return ascii_name(path.name) or "document.pdf"


def fold(name: str) -> str:
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold()


def normalized_stem(name: str) -> str:
    """What two names have in common when they would read as the same file: accents, case, spacing and punctuation
    removed, without the extension."""
    stem = re.sub(r"\.pdf$", "", fold(name.strip()), flags=re.I)
    return re.sub(r"[^a-z0-9]+", " ", stem).strip()


def upload_name_of(name: str) -> str:
    """The name a document is uploaded with: its reviewed name, folded to ASCII, ending in ``.pdf``."""
    sent = ascii_name(name).strip(" .")
    if not sent:
        return ""
    return sent if sent.lower().endswith(".pdf") else f"{sent}.pdf"


def variants(stored: str) -> set[str]:
    candidates = {stored}
    try:
        candidates.add(stored.encode("latin-1").decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return {fold(candidate).strip() for candidate in candidates}


def same_stored_name(stored: str, expected: str) -> bool:
    """Whether PJe's stored file name is ``expected``, tolerating its mojibake and accent loss."""
    return fold(expected).strip() in variants(stored)


def same_name(stored: str, path: Path) -> bool:
    return same_stored_name(stored, path.name)
