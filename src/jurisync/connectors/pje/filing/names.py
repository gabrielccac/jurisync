"""Upload file names and how PJe stores them."""

import re
import unicodedata
from pathlib import Path

# Characters of the stored name kept from the artifact's own name: the rest of the name is its hash tag.
STEM_LENGTH = 60
TAG_LENGTH = 12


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


def tagged_name(name: str, sha256: str) -> str:
    """The name a manifest item is uploaded with: its own (ASCII) stem and a tag of its bytes' hash.

    The tag ties a row PJe lists to one manifest item: a file with the same name and other bytes does not match it.
    """
    stem = re.sub(r"\.pdf$", "", ascii_name(name), flags=re.I)
    stem = re.sub(r"\s+", " ", stem).strip(" .-_")[:STEM_LENGTH].strip(" .-_") or "documento"
    return f"{stem}-{sha256[:TAG_LENGTH]}.pdf"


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
