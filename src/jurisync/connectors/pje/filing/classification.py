"""Draft creation: the classification form (Dados iniciais) and the Incluir action."""

from collections.abc import Callable
from typing import Any

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import reference_inputs
from jurisync.connectors.pje.filing.plan import Classification
from jurisync.connectors.pje.filing.profiles import (
    READ_CLASSIFICATION,
    TRF5_COMBOS,
    Combo,
    PjeFilingProfile,
    check_combos,
    profile_for,
)
from jurisync.connectors.pje.filing.transport import DraftRef, PjeTransport
from jurisync.core.errors import InputError

# The TRF5 combos, under their former name: (plan attribute, combo, key of the answer, key of its option count).
COMBOS = TRF5_COMBOS
FIELD_IDS = {"area": "processo.materia", "jurisdiction": "processo.jurisdicao", "judicial_class": "processo.classe"}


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
        self.t = transport
        readonly = READ_CLASSIFICATION.get(transport.portal.key) if transport.read_only and profile is None else None
        if readonly is None:
            profile = profile or profile_for(transport.portal.key)
            if profile.portal != transport.portal.key:
                raise ValueError("The filing profile is another portal's")
            readonly = profile.classification_combos
        self.combos = check_combos(combos) if combos is not None else readonly
        self.profile = profile
        self.reference_control = profile.reference_control if profile is not None else None
        self.selected: dict[str, str] = {}

    def _form(
        self,
        labels: dict[str, str],
        *,
        available: dict[str, list[str]] | None = None,
        reference: str | None = None,
        creating: bool = False,
    ) -> tuple[dict[str, str], str, dict[str, Any]]:
        """Select area, jurisdiction and class in order; each choice refreshes the next list (reads, nothing saved)."""
        t = self.t
        html = t.get(t.register_url)
        fields = jsf.form_fields(html, "processoTrfForm")
        soup = BeautifulSoup(html, "html.parser")
        include = str(jsf.field(soup, "incluiProcessoButton")["name"])
        options: dict[str, Any] = {}
        used: set[str] = set()
        self.selected = {}
        for attribute, combo, key, count_key in self.combos:
            selector = jsf.select_field(soup, combo)
            if available is not None and attribute != "area":
                available[FIELD_IDS[attribute]] = jsf.option_labels(selector)
            if attribute not in labels:
                break
            if str(selector["name"]) in used:  # two attributes on one control: one of them would go unfilled
                raise RuntimeError("Two classification attributes resolved to the same PJe control")
            used.add(str(selector["name"]))
            shown, value = jsf.choose_option(selector, labels[attribute])
            fields[str(selector["name"])] = value
            html = t.submit(t.register_url, fields, selector, read=True)
            soup = BeautifulSoup(html, "html.parser")
            self.selected[attribute] = shown
            options.update({key: shown, count_key: len(jsf.option_labels(selector))})
        if (
            creating
            and not reference
            and self.profile
            and self.profile.requires_reference(self.selected["judicial_class"])
        ):
            raise InputError("processo.processo_referencia: esta classe exige o CNJ do processo de referência.")
        self._reference(soup, fields, reference, creating=creating)
        return fields, include, options

    def _reference(self, soup: BeautifulSoup, fields: dict[str, str], reference: str | None, *, creating: bool) -> None:
        controls = reference_inputs(soup, self.reference_control)
        if len(controls) > 1:
            raise InputError("processo.processo_referencia: o PJe mostrou mais de um campo de referência.")
        control = controls[0] if controls else None
        if reference is None:
            label = soup.find("label", attrs={"for": str(control.get("id") or "")}) if control is not None else None
            if (
                creating
                and control is not None
                and (
                    control.has_attr("required")
                    or control.get("aria-required") == "true"
                    or isinstance(label, Tag)
                    and "*" in label.get_text()
                )
            ):
                raise InputError("processo.processo_referencia: esta classe exige o CNJ do processo de referência.")
            return
        if control is None or control.has_attr("disabled") or control.has_attr("readonly"):
            raise InputError("processo.processo_referencia: o PJe não mostrou um campo editável para esta classe.")
        fields[str(control["name"])] = reference
        self.selected["reference_process"] = reference

    def options(self, classification: Classification) -> dict[str, Any]:
        return self._form(
            {attribute: getattr(classification, attribute) for attribute, *_ in self.combos},
            reference=getattr(classification, "reference_process", None),
        )[2]

    def available(self, area: str, jurisdiction: str | None) -> dict[str, list[str]]:
        """List the unselected combos after applying only the supplied dependencies."""
        options: dict[str, list[str]] = {}
        labels = {"area": area}
        if jurisdiction is not None:
            labels["jurisdiction"] = jurisdiction
        self._form(labels, available=options)
        return options

    def create(
        self,
        classification: Classification,
        *,
        reserve: Callable[[], None],
        bind: Callable[[str, str], None],
        classified: Callable[[], None] | None = None,
    ) -> DraftRef:
        """Press Incluir once, in a new session where no draft was selected (``PjeTransport.incluir``, checked before
        the reservation). ``reserve`` runs right before the request; ``bind`` gets the new ID and PJe's own link to it
        right after it, before any other request. A lost answer leaves the reservation unresolved: the draft is never
        created twice."""
        t = self.t
        if not t.fresh or t.touched_draft or t.born_of is not None:
            raise RuntimeError("Incluir needs a new session in which no draft was selected")
        fields, include, _ = self._form(
            {attribute: getattr(classification, attribute) for attribute, *_ in self.combos},
            reference=classification.reference_process,
            creating=True,
        )
        fields[include] = include
        if classified is not None:
            classified()
        reserve()
        draft = t.incluir(fields)
        bind(draft.id, draft.url)
        t.bind(draft.id)
        return draft
