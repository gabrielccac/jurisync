"""What differs between the PJe portals whose drafts the Jurisync prepares, declared once per portal.

A portal gets a ``PjeFilingProfile`` only after its draft was written *and* read back on the live portal: the profile
holds what that capture showed (the largest PDF it takes, the rows a full Não Protocolados page holds, how it stores a
supporting document's description, the combos of the classification form). Every consumer of the draft flow reads
these values from the profile, never from a constant of its own.

A portal without a profile is refused before any request (``profile_for`` raises ``NotSupported``): there is no
default profile and no fallback to TRF5's values. The rules on parties, roles and areas (``plan.from_spec``) stay the
TRF5 ones for every profile until another portal is captured.

TRF5 1G (live runs, 12/2026): PDFs of up to 10 MB; 20 rows per Não Protocolados page; a supporting document's
description is stored as its file name without ``.pdf``, whatever the row sends; area, jurisdiction and class are
chosen in that order, each choice refreshing the next list.
"""

from dataclasses import dataclass
from typing import Literal

from jurisync.core.errors import NotSupported

DescriptionMode = Literal["filename_stem", "free_text"]
# (plan attribute, combo suffix, key of the answer, key of its option count): the answer keeps the payload's own keys.
Combo = tuple[str, str, str, str]

# The attributes of ``plan.Classification`` a combo may fill (kept here: ``plan`` imports this module).
CLASSIFICATION_ATTRIBUTES = frozenset({"area", "jurisdiction", "judicial_class"})
DESCRIPTION_MODES = frozenset({"filename_stem", "free_text"})

TRF5_COMBOS: tuple[Combo, ...] = (
    ("area", "areaDireitoCombo", "area", "areaOptions"),
    ("jurisdiction", "jurisdicaoCombo", "jurisdiction", "jurisdictionOptions"),
    ("judicial_class", "classeJudicialCombo", "judicialClass", "classOptions"),
)


@dataclass(frozen=True)
class PjeFilingProfile:
    portal: str
    max_document_bytes: int  # the largest PDF the portal takes
    page_capacity: int  # rows of a full Não Protocolados page: the only proof a page before the last lost none
    supporting_description_mode: DescriptionMode  # filename_stem: stored as the file name without .pdf
    classification_combos: tuple[Combo, ...]  # in the order the form refreshes them

    def __post_init__(self) -> None:
        if not self.portal or self.max_document_bytes <= 0 or self.page_capacity <= 0:
            raise ValueError("A PJe filing profile needs a portal, a document limit and a page capacity")
        if self.supporting_description_mode not in DESCRIPTION_MODES:
            raise ValueError("Unknown supporting description mode")
        attributes = [combo[0] for combo in self.classification_combos]
        if (
            not attributes
            or any(len(combo) != 4 or not all(combo) for combo in self.classification_combos)
            or len(set(attributes)) != len(attributes)
            or not set(attributes) <= CLASSIFICATION_ATTRIBUTES
        ):
            raise ValueError("Each classification combo needs a distinct plan attribute, a suffix and answer keys")

    @property
    def remote_combos(self) -> tuple[tuple[str, str], ...]:
        """(plan attribute, combo suffix) of each combo: what the draft's re-read compares."""
        return tuple((attribute, suffix) for attribute, suffix, _, _ in self.classification_combos)

    @property
    def size_text(self) -> str:
        """The document limit as people read it ("10 MB")."""
        return f"{self.max_document_bytes / 1_000_000:g} MB"


TRF5_1G = PjeFilingProfile(
    portal="trf5-1g",
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=TRF5_COMBOS,
)

# Only portals captured live; never a guessed one.
PROFILES: dict[str, PjeFilingProfile] = {TRF5_1G.portal: TRF5_1G}

NO_PROFILE = "O preparo de rascunhos ainda não atende este portal do PJe; nada foi enviado."


def has_profile(portal_key: str) -> bool:
    return portal_key in PROFILES


def profile_for(portal_key: str) -> PjeFilingProfile:
    """The portal's profile; ``NotSupported`` for a portal without one (never a default)."""
    found = PROFILES.get(portal_key)
    if found is None:
        raise NotSupported(NO_PROFILE)
    return found


def supported_portals() -> frozenset[str]:
    return frozenset(PROFILES)


__all__ = [
    "NO_PROFILE",
    "PROFILES",
    "TRF5_1G",
    "TRF5_COMBOS",
    "PjeFilingProfile",
    "has_profile",
    "profile_for",
    "supported_portals",
]
