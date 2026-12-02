"""Draft creation: the classification form (Dados iniciais) and the Incluir action."""

from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.constants import PORTAL, REGISTER_URL, UPDATE_URL

if TYPE_CHECKING:
    from jurisync.connectors.pje.filing.client import DraftClient


class ClassificationMixin:
    def _classification_form(self, classification):
        client = cast("DraftClient", self)
        html = client.get(REGISTER_URL)
        fields = jsf.form_fields(html, "processoTrfForm")
        state = jsf.view_state(html)
        soup = BeautifulSoup(html, "html.parser")
        include = jsf.field(soup, "incluiProcessoButton")["name"]
        options = {}
        for key, combo, count_key in (
            ("area", "areaDireitoCombo", "areaOptions"),
            ("jurisdiction", "jurisdicaoCombo", "jurisdictionOptions"),
            ("judicialClass", "classeJudicialCombo", "classOptions"),
        ):
            selector, value, count = jsf.select_option(soup, combo, classification[key])
            fields[selector["name"]] = value
            container, action = jsf.ajax_event(selector)
            html = client.post(
                REGISTER_URL,
                {
                    **fields,
                    "AJAXREQUEST": container,
                    "javax.faces.ViewState": state,
                    "AJAX:EVENTS_COUNT": "1",
                    **action,
                },
            )
            state = jsf.view_state(html)
            soup = BeautifulSoup(html, "html.parser")
            options.update({key: classification[key], count_key: count})
        return html, fields, include, options

    def classification_options(self, classification):
        return self._classification_form(classification)[3]

    def create_draft(self, classification):
        client = cast("DraftClient", self)
        html, fields, include, options = self._classification_form(classification)
        fields[include] = include
        html = client.ajax(REGISTER_URL, jsf.view_state(html), fields, "_viewRoot", {})
        soup = BeautifulSoup(html, "html.parser")
        redirect = soup.find("meta", attrs={"name": "Location"})
        location = redirect.get("content", "") if redirect else ""
        draft_url = urljoin(REGISTER_URL, cast(str, location))
        parsed = urlsplit(draft_url)
        process_ids = parse_qs(parsed.query).get("idProcesso", [])
        if parsed.hostname != PORTAL.host or parsed.path != urlsplit(UPDATE_URL).path or len(process_ids) != 1:
            raise RuntimeError("PJe did not return a new draft URL after Incluir")
        opened = client.get(draft_url)
        jsf.view_state(opened)
        return {"draftId": process_ids[0], "draftUrl": draft_url, "classification": options}
