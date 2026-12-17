"""``filing_needs_human`` about one party: its position in the pole, the request field and a reason of ``REVIEW_REASONS``.

Nothing else is accepted, so a name, a document number or an address can never be part of the error.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from jurisync.core.filing.models import FilingIssueDetail, FilingNeedsHuman, ReviewField

PartyPole = Literal["ativo", "passivo", "outros"]
_POLE_REFS: Mapping[PartyPole, str] = MappingProxyType({"ativo": "active", "passivo": "passive", "outros": "other"})


def party_ref(pole: PartyPole, position: int) -> str:
    """The opaque reference of a party: ``party-active-02`` is the second one of the active pole, in request order."""
    return f"party-{_POLE_REFS[pole]}-{position:02d}"


def party_detail(item_ref: str, field: ReviewField, reason: str) -> FilingIssueDetail:
    """Keep party review reasons separate from the connector's public error codes."""
    return FilingIssueDetail(code=reason, item_ref=item_ref, fields=(field,))


class PartyNeedsHuman(FilingNeedsHuman):
    """Message, next step and ``details`` come from the fixed texts of ``reason`` alone."""

    def __init__(self, pole: PartyPole, position: int, field: ReviewField, reason: str) -> None:
        detail = party_detail(party_ref(pole, position), field, reason)
        super().__init__(
            f"{field} (parte {position} do polo {pole}): {detail.message}",
            next_step=detail.next_step,
            details=(detail,),
        )
