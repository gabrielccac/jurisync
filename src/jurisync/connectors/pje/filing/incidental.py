"""Novo processo incidental and the evidence shown by its draft editor."""

import re
import unicodedata
from collections.abc import Callable

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import digits, normalized
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.plan import Classification
from jurisync.connectors.pje.filing.profiles import PjeFilingProfile
from jurisync.connectors.pje.filing.transport import DraftMismatch, DraftRef, Inconclusive, PjeTransport
from jurisync.core import cnj
from jurisync.core.errors import InputError

SEARCH = "frmPesquisaProcessoParadigmaIncidental"
FORM = "form0"
COMPETENCE = ":form0ComboCompetenciaIncidental"
JUDICIAL_CLASS = ":form0ComboClasseJudicial"
REF = f":{SEARCH}inputProcessoParadigma"
ORIGIN_LABELS = frozenset(
    {
        "processo originario",
        "processo de origem",
        "processo referencia",
        "processo de referencia",
        "numero do processo de referencia originario",
    }
)


def _callback(*pages: str, name: str, form: str = "") -> tuple[str, str, dict[str, str]]:
    pattern = re.compile(rf"(?:function\s+{name}\s*\(|\b{name}\s*=\s*function\s*\()[^)]*\)\s*\{{")
    for html in pages:
        if match := pattern.search(html):
            form_id, container, action = jsf.a4j_submit(html[match.end() :].split("</script>", 1)[0], "_viewRoot")
            keys = set(action) - {"ajaxSingle"}
            expected_container = "form0Region" if form else "_viewRoot"
            if (
                (form_id == form if form else re.fullmatch(r"j_id\d+", form_id))
                and len(keys) == 1
                and all(re.fullmatch(rf"{form_id}:j_id\d+", key) and action[key] == key for key in keys)
                and ("ajaxSingle" not in action or action["ajaxSingle"] in keys)
                and container == expected_container
            ):
                return form_id, expected_container, action
            break
    raise Inconclusive("PJe did not render the expected incidental callback")


def _selected(soup: BeautifulSoup, suffix: str) -> str:
    option = jsf.select_field(soup, suffix).find("option", selected=True)
    if option is None or option.get("value") in (None, "", jsf.NO_SELECTION):
        raise Inconclusive("PJe did not show a selection for the incidental classification")
    return jsf.node_text(option)


def _action(t: PjeTransport, control: Tag, fields: dict[str, str]) -> str:
    container, action = jsf.ajax_event(control)
    control_id = str(control["id"])
    keys = set(action) - {"ajaxSingle"}
    if (
        len(keys) != 1
        or any(action[key] != key for key in keys)
        or (action.get("ajaxSingle") != control_id if control.name == "select" else keys != {control_id})
    ):
        raise Inconclusive("PJe did not render the expected incidental action")
    return t.ajax(t.incidental_url, fields, container, action, read=True)


class IncidentalStep:
    def __init__(self, t: PjeTransport, profile: PjeFilingProfile, judicial_class: str) -> None:
        self.t = t
        self.pending = PendingStep(t, profile=profile)
        self.judicial_class = judicial_class
        self.selected: dict[str, str] = {}
        self.prior_ids: set[str] = set()

    def _form(self, classification: Classification) -> dict[str, str]:
        reference = classification.reference_process
        if reference is None:
            raise InputError("processo.processo_referencia: informe o CNJ do processo de origem do incidente.")
        t = self.t
        initial = t.get(t.incidental_url)
        soup = BeautifulSoup(initial, "html.parser")
        query = jsf.field(soup, REF)
        search = jsf.field(soup, f"{SEARCH}:pesquisaProcessoLink", tag="a")
        fields = jsf.form_fields(initial, SEARCH)
        fields[str(query["name"])] = reference
        result = _action(t, search, fields)
        soup = BeautifulSoup(result, "html.parser")
        confirm = jsf.field(soup, ":btnConfirmarProcessoParadigma")
        references = {digits(match.group()) for match in cnj.NUMBER.finditer(soup.get_text(" ", strip=True))}
        if references != {digits(reference)} or normalized(str(confirm.get("value") or "")) != "sim continuar":
            raise InputError("O PJe não confirmou a localização do processo de origem informado.")
        confirm_form = confirm.find_parent("form")
        if confirm_form is None:
            raise Inconclusive("PJe did not render the origin confirmation form")
        confirmed = _action(t, confirm, jsf.form_fields(result, str(confirm_form["id"])))
        soup = BeautifulSoup(confirmed, "html.parser")
        self.selected = {
            "area": _selected(soup, f":{SEARCH}areaDireitoCombo"),
            "jurisdiction": _selected(soup, f":{SEARCH}jurisdicaoCombo"),
            "judicial_class": self.judicial_class,
            "reference_process": reference,
            "flow": "incidental",
        }
        for key, expected in (("area", classification.area), ("jurisdiction", classification.jurisdiction)):
            jsf.option_index([self.selected[key]], expected)
        inherited = _selected(soup, f":{SEARCH}competenciaCombo")
        form, container, action = _callback(confirmed, initial, name=f"{SEARCH}invokeCallbackPesquisaProcessoParadigma")
        t.ajax(t.incidental_url, jsf.form_fields(initial, form), container, action, read=True)
        form, container, action = _callback(initial, name="atualizaInformacoesIncidental")
        refresh = jsf.form_fields(initial, form)
        page = t.ajax(t.incidental_url, refresh, container, action, read=True)
        soup = BeautifulSoup(page, "html.parser")
        competence = jsf.select_field(soup, COMPETENCE)
        fields = jsf.form_fields(page, FORM)
        _, competence_value = jsf.choose_option(competence, inherited)
        fields[str(competence["name"])] = competence_value
        result = _action(t, competence, fields)
        classes = jsf.select_field(BeautifulSoup(result, "html.parser"), JUDICIAL_CLASS)
        fields = jsf.form_fields(result, FORM, previous=fields)
        _, class_value = jsf.choose_option(classes, self.judicial_class)
        fields[str(classes["name"])] = class_value
        chosen = _action(t, classes, fields)
        _, cb_container, cb_action = _callback(
            chosen, result, page, initial, name="form0invokeCallbackSelecaoClasseJudicial", form=FORM
        )
        t.ajax(t.incidental_url, fields, cb_container, cb_action, read=True)
        ready = t.ajax(t.incidental_url, refresh, container, action, read=True)
        submit = jsf.field(BeautifulSoup(ready, "html.parser"), "form0:save")
        fields = jsf.form_fields(ready, FORM)
        if (
            normalized(str(submit.get("value") or "")) != "incluir"
            or jsf.ajax_event(submit) != ("form0Region", {"form0:save": "form0:save"})
            or fields.get(str(classes["name"])) != class_value
            or fields.get(str(competence["name"])) != competence_value
        ):
            raise Inconclusive("PJe did not retain the incidental class and competence for Incluir")
        return fields

    def create(
        self,
        classification: Classification,
        *,
        reserve: Callable[[], None],
        bind: Callable[[str, str], None],
        classified: Callable[[], None],
    ) -> DraftRef:
        self.prior_ids = {row.draft_id for row in self.pending.office_class(self.judicial_class)}
        fields = self._form(classification)
        classified()
        reserve()
        draft = self.t.incluir_incidental(fields)
        if draft is None:
            rows = [row for row in self.pending.office_class(self.judicial_class) if row.draft_id not in self.prior_ids]
            if len(rows) != 1:
                raise Inconclusive("Não Protocolados did not identify one new draft in the incidental class")
            draft = self.t.draft_ref(rows[0].url, rows[0].draft_id, issued=True)
        if not draft.incidental or draft.id in self.prior_ids:
            raise DraftMismatch("Incluir did not identify a new incidental draft")
        bind(draft.id, draft.url)
        self.t.bind(draft.id)
        return draft


def editor_origin(html: str) -> set[str]:
    """Read the origin from explicit reference fields or labelled values in the editor."""
    soup = BeautifulSoup(html, "html.parser")
    found: set[str] = set()
    for field in soup.select(f'input[name$="{REF}"], input[name$=":processoReferenciaInput"]'):
        value = digits(str(field.get("value") or ""))
        if len(value) == 20:
            found.add(value)
    for label in soup.find_all(["label", "th", "dt"]):
        if normalized(jsf.node_text(label)) in ORIGIN_LABELS:
            target = label.find_next_sibling(["td", "dd", "span"])
            if target is not None:
                found.update(digits(match.group()) for match in cnj.NUMBER.finditer(jsf.node_text(target)))
    plain = unicodedata.normalize("NFKD", jsf.node_text(soup)).encode("ascii", "ignore").decode().lower()
    labels = "|".join(sorted(ORIGIN_LABELS))
    for match in re.finditer(rf"\b(?:{labels})\s*:?\s*({cnj.TEXT})\b", plain):
        found.add(digits(match[1]))
    return found


def origin_tabs(html: str) -> set[str]:
    soup = BeautifulSoup(html, "html.parser")
    return {
        str(tab["id"]).removesuffix("_shifted")
        for tab in soup.find_all("table", id=re.compile(r"^[a-zA-Z][a-zA-Z0-9_:]*_shifted$"))
        if normalized(jsf.node_text(tab)) in ORIGIN_LABELS | {"capa"}
    }
