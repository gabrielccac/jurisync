"""Draft creation: the classification form (Dados iniciais) and the Incluir action."""

from collections.abc import Callable
from typing import Any

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.plan import Classification
from jurisync.connectors.pje.filing.profiles import TRF5_COMBOS, Combo, PjeFilingProfile, check_combos, profile_for
from jurisync.connectors.pje.filing.transport import DraftRef, PjeTransport

# The TRF5 combos, under their former name: (plan attribute, combo, key of the answer, key of its option count).
COMBOS = TRF5_COMBOS


class ClassificationStep:
    def __init__(
        self,
        transport: PjeTransport,
        *,
        profile: PjeFilingProfile | None = None,
        combos: tuple[Combo, ...] | None = None,
    ) -> None:
        """The profile is ``profile``, else the transport portal's own: a portal without one is refused before any
        request (``NotSupported``), and a profile of another portal too (``ValueError``), whatever ``combos`` says.
        The combos are then ``combos`` when given, else the profile's; either way one per required attribute
        (``profiles.check_combos``), so no attribute is left blank."""
        profile = profile or profile_for(transport.portal.key)
        if profile.portal != transport.portal.key:
            raise ValueError("The filing profile is another portal's")
        self.t = transport
        self.combos = check_combos(combos) if combos is not None else profile.classification_combos

    def _form(self, classification: Classification) -> tuple[dict[str, str], str, dict[str, Any]]:
        """Select area, jurisdiction and class in order; each choice refreshes the next list (reads, nothing saved)."""
        t = self.t
        html = t.get(t.register_url)
        fields = jsf.form_fields(html, "processoTrfForm")
        soup = BeautifulSoup(html, "html.parser")
        include = str(jsf.field(soup, "incluiProcessoButton")["name"])
        options: dict[str, Any] = {}
        used: set[str] = set()
        for attribute, combo, key, count_key in self.combos:
            label = getattr(classification, attribute)
            selector, value, count = jsf.select_option(soup, combo, label)
            if str(selector["name"]) in used:  # two attributes on one control: one of them would go unfilled
                raise RuntimeError("Two classification attributes resolved to the same PJe control")
            used.add(str(selector["name"]))
            fields[str(selector["name"])] = value
            html = t.submit(t.register_url, fields, selector, read=True)
            soup = BeautifulSoup(html, "html.parser")
            options.update({key: label, count_key: count})
        return fields, include, options

    def options(self, classification: Classification) -> dict[str, Any]:
        return self._form(classification)[2]

    def create(
        self, classification: Classification, *, reserve: Callable[[], None], bind: Callable[[str, str], None]
    ) -> DraftRef:
        """Press Incluir once, in a new session where no draft was selected (``PjeTransport.incluir``, checked before
        the reservation). ``reserve`` runs right before the request; ``bind`` gets the new ID and PJe's own link to it
        right after it, before any other request. A lost answer leaves the reservation unresolved: the draft is never
        created twice."""
        t = self.t
        if not t.fresh or t.touched_draft or t.born_of is not None:
            raise RuntimeError("Incluir needs a new session in which no draft was selected")
        fields, include, _ = self._form(classification)
        fields[include] = include
        reserve()
        draft = t.incluir(fields)
        bind(draft.id, draft.url)
        t.bind(draft.id)
        return draft
