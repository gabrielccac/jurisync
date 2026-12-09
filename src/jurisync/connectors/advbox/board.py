"""The ADVBOX CRM board: lawsuits by stage (Etapa) inside one phase (Fase), read only.

``POST /board-crm`` answers a JSON list (although it is sent as text/html), one entry per active stage, each with its
cards as HTML; ``POST /crm-performance`` answers the board's counters. Moving a card is ``advbox_update_lawsuit_stage``.
"""

import html
import json
import re

from jurisync.connectors.advbox.parsers import decode_cell, money_value
from jurisync.core import responses
from jurisync.core.errors import InputError, PortalError

STAGNANT = {"all": "1", "only": "2", "none": "0"}
COLUMN_PAGE = 20  # cards ADVBOX sends per column and call
TOTALS = {"processes": "processes", "stagnant": "stagnant", "recent": "recently", "fees": "fees"}


def _json(raw, what):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise PortalError(
            f"ADVBOX answered {what} with something other than JSON (the session may have expired)"
        ) from None


def _part(markup, pattern):
    found = re.search(pattern, markup, re.S)
    return found[1] if found else None


def _count(text):
    digits = re.sub(r"\D", "", str(text or ""))
    return int(digits) if digits else None


def parse_card(item):
    """A lawsuit card of the board: only what its markup holds in a stable form (parties, group, action type, CNJ
    number, expected fees, days stagnant, responsible)."""
    markup = str(item.get("title") or "")
    lines = [
        decode_cell(line) or None
        for line in re.split(r"<br\s*/?>", _part(markup, r'<p class="description margin-top">(.*?)</p>') or "")
    ]
    fees = re.search(r"\d[\d.]*,\d{2}", decode_cell(_part(markup, r'<p class="description item">(.*?)</p>')))
    responsible = _part(markup, r'title="Respons[^"]*?:\s*([^"]*)"')
    return {
        "lawsuitId": str(item["id"]),
        "parties": decode_cell(_part(markup, r'<p class="title">(.*?)</p>')) or None,
        "group": lines[0],
        "actionType": lines[1] if len(lines) > 1 else None,
        "processNumber": _part(markup, r'data-copy="([^"]*)"') or None,
        "fees": money_value(fees[0]) if fees else None,
        "stagnantDays": _count(_part(markup, r'<p class="tag stagnant" title="([\d.]+)')),
        "responsible": html.unescape(responsible) if responsible else None,
    }


def parse_columns(payload):
    """The board's stages: ``[{"stageId", "name", "count", "cards"}]``."""
    if not isinstance(payload, list):
        raise PortalError("ADVBOX answered the board in a shape this connector does not read")
    return [
        {
            "stageId": str(column["id"]).lstrip("_"),
            "name": decode_cell(re.split(r"<p\b", str(column.get("title") or ""))[0]),
            "count": _count(_part(str(column.get("title") or ""), r'kanban-title-count">([\d.]*)<')),
            "cards": [parse_card(item) for item in column.get("item") or []],
        }
        for column in payload
    ]


def parse_totals(payload):
    """The board counters (``POST /crm-performance``): processes, stagnant, recent and expected fees, as numbers."""
    if not isinstance(payload, dict):
        raise PortalError("ADVBOX answered the board totals in a shape this connector does not read")
    totals = {}
    for key, source in TOTALS.items():
        text = decode_cell(_part(str(payload.get(source) or ""), r'<p class="total">(.*?)</p>'))
        totals[key] = money_value(text) if key == "fees" else _count(text)
    return totals


class AdvboxBoard:
    """The board over the tenant's current client."""

    def __init__(self, client):
        self._client = client

    @property
    def session(self):
        return self._client.session

    def _form(self, step_id, stagnant, search, customer_id, archived):
        form = {
            "sEcho": "1",
            "steps_id": str(step_id),
            "display_stagnant": STAGNANT[stagnant],
            "search": search,
            "report_url": "report/lawsuits",
        }
        if customer_id:
            form["customer"] = str(customer_id)
        if archived:
            form["archived"] = "1"
        return form

    def column(self, step_id, stage_id, offset=0, *, stagnant="all", search="", customer_id="", archived=False):
        """One stage's cards from ``offset`` (the "Carregar mais" call): up to 20 and the stage's own count."""
        form = self._form(step_id, stagnant, search, customer_id, archived)
        columns = parse_columns(
            _json(self.session.post("/board-crm", {**form, "stages_id": stage_id, "items": offset}), "the board")
        )
        stage = next((column for column in columns if column["stageId"] == str(stage_id)), None)
        if stage is None and not offset:  # past the last card ADVBOX answers no column at all
            raise InputError(
                f"stage {stage_id} is not a stage of phase {step_id}",
                next_step="use um stageId lido de advbox_get_board dessa mesma fase (stepId).",
            )
        cards = stage["cards"] if stage else []
        end = offset + len(cards)
        total = stage["count"] if stage else None
        more = {"offset": end} if cards and (end < total if total is not None else len(cards) == COLUMN_PAGE) else None
        return {
            "success": True,
            "stepId": step_id,
            **responses.listing(
                cards, key="cards", total=total, more=more, stageId=str(stage_id), name=stage["name"] if stage else None
            ),
        }

    def overview(self, step_id, *, per_stage=5, stagnant="all", search="", customer_id="", archived=False):
        """Every stage of a phase with its first ``per_stage`` cards (fewer if the answer would not fit), and the
        board's counters."""
        form = self._form(step_id, stagnant, search, customer_id, archived)
        stages = parse_columns(_json(self.session.post("/board-crm", form), "the board"))
        totals = parse_totals(_json(self.session.post("/crm-performance", form), "the board totals"))
        shown, kept = self._fit(stages, per_stage)
        answer = {"success": True, "stepId": step_id, "stages": shown, "totals": totals}
        if kept < per_stage:
            answer["note"] = (
                f"Showing {kept} cards per stage to fit the answer; read one stage with stageId and offset for more."
            )
        return answer

    @staticmethod
    def _fit(stages, per_stage):
        """``(stages, per_stage)``: the stages with at most ``per_stage`` cards each, halved until the answer fits;
        a stage's ``next`` reads the rest."""
        while True:
            shown = []
            for stage in stages:
                cards = stage["cards"][:per_stage]
                left = (stage["count"] if stage["count"] is not None else len(stage["cards"])) > len(cards)
                shown.append(
                    {
                        **stage,
                        "cards": cards,
                        "next": {"stageId": stage["stageId"], "offset": len(cards)} if left else None,
                    }
                )
            if per_stage == 1 or len(responses.compact(shown)) <= responses.BUDGET - responses.MARGIN:
                return shown, per_stage
            per_stage = max(1, per_stage // 2)
