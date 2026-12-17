"""What differs between the PJe portals whose drafts the Jurisync prepares, declared once per portal.

``profile_for`` enables the draft flow after creation and independent verification on the live portal. Profiles hold
the PDF limit, the capacity of Não Protocolados, how supporting descriptions are stored and the controls in
Dados iniciais. An observed catalog can describe a portal while preparation remains disabled.

A portal without a profile is refused before any request (``profile_for`` raises ``NotSupported``): there is no
default profile and no fallback to TRF5's values. The rules on parties, roles and areas of a legacy snapshot stay the
TRF5 ones for every profile until another portal is captured.

TRF5 1G (live runs, 12/2026): PDFs of up to 10 MB; 20 rows per Não Protocolados page; a supporting document's
description is stored as its file name without ``.pdf``, whatever the row sends; area, jurisdiction and class are
chosen in that order, each choice refreshing the next list.
"""

from dataclasses import dataclass
from typing import Literal

from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.core.errors import NotSupported
from jurisync.core.filing.request import folded

DescriptionMode = Literal["filename_stem", "free_text"]
# (plan attribute, combo suffix, key of the answer, key of its option count): the answer keeps the payload's own keys.
Combo = tuple[str, str, str, str]

# The attributes of ``plan.Classification``, each filled and re-read by its own combo (kept here: ``plan`` imports this
# module).
CLASSIFICATION_ATTRIBUTES = frozenset({"area", "jurisdiction", "judicial_class"})
DESCRIPTION_MODES = frozenset({"filename_stem", "free_text"})

TRF5_COMBOS: tuple[Combo, ...] = (
    ("area", "areaDireitoCombo", "area", "areaOptions"),
    ("jurisdiction", "jurisdicaoCombo", "jurisdiction", "jurisdictionOptions"),
    ("judicial_class", "classeJudicialCombo", "judicialClass", "classOptions"),
)
READ_CLASSIFICATION = {
    "tjmg-pje-1g": TRF5_COMBOS,
    "tjba-1g": TRF5_COMBOS,
    "tjba-2g": TRF5_COMBOS,
    "trf1-2g": TRF5_COMBOS,
    "trf3-1g": TRF5_COMBOS,
}


def check_combos(combos: tuple[Combo, ...]) -> tuple[Combo, ...]:
    """``combos`` if each attribute the plan requires (area, jurisdiction and class) has exactly one combo, with its
    suffix and answer keys; the order and the suffixes vary by portal. A combo is both how the attribute is filled and
    how the draft's re-read checks it, so a missing one would leave that attribute blank and still count as verified:
    refused here (``ValueError``), before any request."""
    attributes = [combo[0] for combo in combos]
    if (
        any(len(combo) != 4 or not all(combo) for combo in combos)
        or len(set(attributes)) != len(attributes)
        or set(attributes) != CLASSIFICATION_ATTRIBUTES
    ):
        raise ValueError(
            "The classification needs exactly one combo (plan attribute, suffix, answer keys) for each of area, "
            "jurisdiction and judicial_class"
        )
    # A control is found by the end of its name: two suffixes where one ends the other could name the same control.
    suffixes = [combo[1] for combo in combos]
    if any(a != b and a.endswith(b) for a in suffixes for b in suffixes) or len(set(suffixes)) != len(suffixes):
        raise ValueError("Each classification attribute needs its own combo: the suffixes must be distinct")
    keys = [key for combo in combos for key in combo[2:]]
    if len(set(keys)) != len(keys):
        raise ValueError("Each classification combo needs its own answer keys")
    return combos


@dataclass(frozen=True)
class PjeFilingProfile:
    portal: str
    max_document_bytes: int  # the largest PDF the portal takes
    page_capacity: int  # rows of a full Não Protocolados page: the only proof a page before the last lost none
    supporting_description_mode: DescriptionMode  # filename_stem: stored as the file name without .pdf
    classification_combos: tuple[Combo, ...]  # one per required attribute, in the order the form refreshes them
    allow_delete_confirmation_by_second_search: bool = False
    deletion_shell_keeps_subjects: bool = False
    reuse_draft_view: bool = False
    pending_grid_only_pagination: bool = False
    unassigned_active_label: str | None = None
    reference_control: str | tuple[str, ...] | None = None
    automatic_attorney_omits_oab: bool = False
    additional_active_roles: frozenset[str] = frozenset()
    additional_passive_roles: frozenset[str] = frozenset()
    incidental_classes: tuple[str, ...] = ()
    reference_classes: tuple[str, ...] = ()

    def requires_reference(self, label: str) -> bool:
        """Classes on the regular form can require a CNJ without using Novo processo incidental."""
        return (
            self._matching_class(label, self.reference_classes) is not None or self.incidental_class(label) is not None
        )

    @staticmethod
    def _matching_class(label: str, classes: tuple[str, ...]) -> str | None:
        wanted = folded(label)
        for option in classes:
            full = folded(option)
            title, _, code = full.rpartition(" (")
            if wanted in {full, title, code.removesuffix(")")}:
                return option
        return None

    def incidental_class(self, label: str) -> str | None:
        return self._matching_class(label, self.incidental_classes)

    def __post_init__(self) -> None:
        if not self.portal or self.max_document_bytes <= 0 or self.page_capacity <= 0:
            raise ValueError("A PJe filing profile needs a portal, a document limit and a page capacity")
        if self.supporting_description_mode not in DESCRIPTION_MODES:
            raise ValueError("Unknown supporting description mode")
        check_combos(self.classification_combos)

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
    reference_control="processoReferenciaInput",
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=TRF5_COMBOS,
    reuse_draft_view=True,
)

TRF5_TRU = PjeFilingProfile(
    portal="trf5-tru",
    reference_control=("processoReferenciaInput", "IdProcessoReferenciaSemMascaraSemValidacao"),
    reference_classes=("AGRAVO DE INSTRUMENTO (202)",),
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=TRF5_COMBOS,
    reuse_draft_view=True,
)

TJDFT_1G = PjeFilingProfile(
    portal="tjdft-1g",
    reference_control="processoReferenciaInput",
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=TRF5_COMBOS,
    reuse_draft_view=True,
)

TJDFT_2G = PjeFilingProfile(
    portal="tjdft-2g",
    reference_classes=("AGRAVO DE INSTRUMENTO (202)", "AÇÃO RESCISÓRIA (47)"),
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=TRF5_COMBOS,
    reuse_draft_view=True,
    reference_control="processoReferenciaInput",
    additional_active_roles=frozenset({"impetrante"}),
)

# TRF1 1G (read-only capture, 12/2026): the same classification combos as TRF5 (area, jurisdiction and class, each
# refreshing the next list) and a Não Protocolados page of 20 rows. The document limit and how a supporting
# document's description is stored are TRF5's until the first live draft confirms them.
TRF1_1G = PjeFilingProfile(
    portal="trf1-1g",
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=TRF5_COMBOS,
    pending_grid_only_pagination=True,
    allow_delete_confirmation_by_second_search=True,
    reuse_draft_view=True,
    reference_control="processoReferenciaInput",
    additional_active_roles=frozenset({"exequente"}),
    additional_passive_roles=frozenset({"executado", "executada"}),
    incidental_classes=("CUMPRIMENTO DE SENTENÇA CONTRA A FAZENDA PÚBLICA (12078)",),
)

# TJBA 1G (10/12/2026): PDFs anunciados até 10 MB, descrição do anexo pelo nome do arquivo,
# 20 linhas e paginação que só redesenha a grade, e página de erro no link após a exclusão.
TJBA_1G = PjeFilingProfile(
    portal="tjba-1g",
    reference_control="processoReferenciaInput",
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=READ_CLASSIFICATION["tjba-1g"],
    pending_grid_only_pagination=True,
    unassigned_active_label="Não encontrado",
)

TJBA_2G = PjeFilingProfile(
    portal="tjba-2g",
    reference_classes=(
        "AGRAVO DE INSTRUMENTO (202)",
        "AÇÃO RESCISÓRIA (47)",
    ),
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=READ_CLASSIFICATION["tjba-2g"],
    pending_grid_only_pagination=True,
    unassigned_active_label="Não encontrado",
    reference_control="processoReferenciaInput",
    automatic_attorney_omits_oab=True,
    additional_active_roles=frozenset({"agravante"}),
    additional_passive_roles=frozenset({"agravado"}),
)

TRF1_2G = PjeFilingProfile(
    portal="trf1-2g",
    reference_classes=("AGRAVO DE INSTRUMENTO (202)",),
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=READ_CLASSIFICATION["trf1-2g"],
    allow_delete_confirmation_by_second_search=True,
    deletion_shell_keeps_subjects=True,
    reference_control="processoReferenciaInput",
    automatic_attorney_omits_oab=True,
    additional_active_roles=frozenset({"agravante"}),
    additional_passive_roles=frozenset({"agravado"}),
)

TRF3_1G = PjeFilingProfile(
    portal="trf3-1g",
    max_document_bytes=50_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=READ_CLASSIFICATION["trf3-1g"],
)

TJMG_1G = PjeFilingProfile(
    portal="tjmg-pje-1g",
    max_document_bytes=10_000_000,
    page_capacity=20,
    supporting_description_mode="filename_stem",
    classification_combos=READ_CLASSIFICATION["tjmg-pje-1g"],
    allow_delete_confirmation_by_second_search=True,
    reuse_draft_view=True,
    additional_passive_roles=frozenset({"reu/re"}),
)

# Access still requires the catalog's evidence of live writing.
PROFILES: dict[str, PjeFilingProfile] = {
    p.portal: p for p in (TRF5_1G, TRF5_TRU, TJDFT_1G, TJDFT_2G, TRF1_1G, TJBA_1G, TJBA_2G, TRF1_2G, TRF3_1G, TJMG_1G)
}

NO_PROFILE = "O preparo de rascunhos ainda não atende este portal do PJe; nada foi enviado."


def has_profile(portal_key: str) -> bool:
    try:
        profile_for(portal_key)
    except NotSupported:
        return False
    return True


def profile_for(portal_key: str) -> PjeFilingProfile:
    """The portal's profile; ``NotSupported`` for a portal without one (never a default)."""
    try:
        problem = build_catalog(portal_key).write_problem()
    except KeyError:
        problem = None
    if problem:
        raise NotSupported(problem)
    found = PROFILES.get(portal_key)
    if found is None:
        raise NotSupported(NO_PROFILE)
    return found


def supported_portals() -> frozenset[str]:
    return frozenset(portal for portal in PROFILES if has_profile(portal))


__all__ = [
    "NO_PROFILE",
    "PROFILES",
    "TJBA_1G",
    "TRF5_1G",
    "TRF5_COMBOS",
    "PjeFilingProfile",
    "check_combos",
    "has_profile",
    "profile_for",
    "supported_portals",
]
