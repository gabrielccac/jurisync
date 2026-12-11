"""Draft characteristics: legal aid, injunction, claim value and priorities.

A priority is on the draft only when its own grid lists it: the same label in the selector (the options to add) or
anywhere else in the page proves nothing.
"""

import re
from dataclasses import dataclass, replace

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.catalog import FIELD_BY_ID
from jurisync.connectors.pje.filing.flat import flat_of, set_flat, shows
from jurisync.connectors.pje.filing.parsing import priority_labels
from jurisync.connectors.pje.filing.plan import Characteristics
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport

FORM = "formAdicionarCaracteristicasProcesso"
INCIDENTAL_FORM = "caracteristicaProcessoForm"
TAB = "processoPrioridadeProcesso"


def claim_amount(value: str) -> str:
    return re.sub(r"^R\$\s*", "", value.strip())


@dataclass(frozen=True)
class SavedCharacteristics:
    legal_aid: str | None
    injunction: str | None
    claim_value: str
    priorities: tuple[str, ...] | None  # None: the priority grid could not be read whole
    flags: tuple[tuple[str, bool], ...] = ()  # (catalog id, shows the asked value) of each simple field asked for

    def fields_match(self, wanted: Characteristics) -> bool:
        return (self.legal_aid, self.injunction, self.claim_value) == (
            str(wanted.legal_aid).lower(),
            str(wanted.injunction).lower(),
            wanted.claim_value,
        )

    def matches(self, wanted: Characteristics) -> bool:
        """The three fields and exactly the reviewed priorities: a saved priority the spec lacks is a difference."""
        return (
            self.fields_match(wanted)
            and self.priorities is not None
            and sorted(set(self.priorities)) == sorted(set(wanted.priorities))
            and self.flags_match(wanted)
        )

    def flags_match(self, wanted: Characteristics) -> bool:
        shown = dict(self.flags)
        return all(shown.get(field_id) is True for field_id, _ in wanted.flags)


class CharacteristicsStep:
    PRIORITY_CONTROL = "prioridadeProcessoDecoration:prioridadeProcesso"

    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport

    def panel(self, draft: DraftRef) -> str:
        return self.t.open_tab(draft, TAB)

    @classmethod
    def resolve(cls, html: str, wanted: Characteristics, saved: tuple[str, ...]) -> Characteristics:
        if not wanted.priorities:
            return wanted
        select = jsf.select_field(BeautifulSoup(html, "html.parser"), cls.PRIORITY_CONTROL)
        options = jsf.option_labels(select)
        # TRF5 removes a priority from the selector once it is saved in the grid.
        labels = [*options, *(label for label in dict.fromkeys(saved) if label not in options)]
        return replace(wanted, priorities=tuple(labels[jsf.option_index(labels, label)] for label in wanted.priorities))

    @staticmethod
    def _names(html: str) -> tuple[str, str, str]:
        soup = BeautifulSoup(html, "html.parser")
        return (
            str(jsf.field(soup, "justicaGratuitaSelectOneRadio:0")["name"]),
            str(jsf.field(soup, "tutelaLiminarSelectOneRadio:0")["name"]),
            str(jsf.field(soup, "valorCausaDecoration:valorCausa")["name"]),
        )

    def read(
        self, draft: DraftRef, html: str | None = None, flags: tuple[tuple[str, bool | str], ...] = ()
    ) -> SavedCharacteristics:
        """What the draft holds now, and whether each simple field of ``flags`` shows its asked value. A read."""
        html = html if html is not None else self.panel(draft)
        legal_aid, injunction, claim = self._names(html)
        saved = jsf.form_fields(html, INCIDENTAL_FORM if draft.incidental else FORM)
        labels = priority_labels(html, incidental=draft.incidental)
        pages = {TAB: html}
        shown = []
        for field_id, value in flags:
            flat = flat_of(field_id)
            if flat.tab not in pages:
                pages[flat.tab] = self.t.open_tab(draft, flat.tab)
            shown.append((field_id, shows(pages[flat.tab], flat, value)))
        return SavedCharacteristics(
            saved.get(legal_aid),
            saved.get(injunction),
            claim_amount(saved.get(claim, "")),
            tuple(labels[0]) if labels is not None and labels[1] else None,
            tuple(shown),
        )

    def ensure(self, draft: DraftRef, wanted: Characteristics) -> tuple[dict[str, bool], str]:
        """Save the requested changes and return what changed with the tab that shows the saved values."""
        t = self.t
        html = self.panel(draft)
        current = self.read(draft, html)
        if current.priorities is None and wanted.priorities:
            raise Inconclusive("PJe did not show the draft's whole priority list")
        priorities = self.resolve(html, wanted, current.priorities or ()).priorities
        legal_aid, injunction, claim = self._names(html)
        saved_fields = False
        if (current.legal_aid, current.injunction, current.claim_value) != (
            str(wanted.legal_aid).lower(),
            str(wanted.injunction).lower(),
            wanted.claim_value,
        ):
            fields = jsf.form_fields(html, INCIDENTAL_FORM if draft.incidental else FORM)
            fields.update(
                {
                    legal_aid: str(wanted.legal_aid).lower(),
                    injunction: str(wanted.injunction).lower(),
                    claim: wanted.claim_value,
                }
            )
            save = jsf.field(BeautifulSoup(html, "html.parser"), "salvaCaracteristicaProcessoButton")
            t.submit(t.update_url, fields, save, read=False)
            html = self.panel(draft)
            current = self.read(draft, html)
            saved_fields = True
            if (current.legal_aid, current.injunction, current.claim_value) != (
                str(wanted.legal_aid).lower(),
                str(wanted.injunction).lower(),
                wanted.claim_value,
            ):
                raise RuntimeError("PJe did not retain the draft characteristics")
        added = False
        for label in priorities:
            if current.priorities is None:
                raise Inconclusive("PJe did not show the draft's whole priority list")
            if label in current.priorities:
                continue
            soup = BeautifulSoup(html, "html.parser")
            selector, value, shown = jsf.select_option(soup, self.PRIORITY_CONTROL, label)
            if shown != label:
                raise Inconclusive("PJe changed the priority options during preparation")
            form = "processoPrioridadeProcessoForm" if draft.incidental else "formAddPrioridadeProcesso"
            fields = jsf.form_fields(html, form)
            fields[str(selector["name"])] = value
            save_priority = jsf.field(soup, f"{form}:save")
            t.submit(t.update_url, fields, selector, read=True)
            t.submit(t.update_url, fields, save_priority, read=False)
            html = self.panel(draft)
            current = self.read(draft, html)
            if current.priorities is None or label not in current.priorities:
                raise RuntimeError("PJe did not retain the requested priority")
            added = True
        # Each simple field (segredo de justiça, Juízo 100% Digital...) by the generic engine, from its catalog place.
        # A field that another reveals (the segredo's motivo) is set with it, in the same save.
        flags_saved = False
        asked = dict(wanted.flags)
        tab, tab_html = TAB, html
        for field_id, value in wanted.flags:
            if any(parent in asked for parent in FIELD_BY_ID[field_id].depends_on):
                continue
            dependents = tuple(
                (flat_of(child), child_value)
                for child, child_value in wanted.flags
                if field_id in FIELD_BY_ID[child].depends_on
            )
            flat = flat_of(field_id)
            if tab != flat.tab:
                tab = flat.tab
                tab_html = t.open_tab(draft, tab)
            saved, tab_html = set_flat(t, draft, tab_html, flat, value, dependents)
            if tab == TAB:
                html = tab_html
            flags_saved = saved or flags_saved
        return {"fieldsSaved": saved_fields, "priorityAdded": added, "flagsSaved": flags_saved}, html
