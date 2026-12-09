"""ADVBOX BI reports and the user panel: read-only calls of the management screens.

The BI routes are ``POST`` because the screen sends its filter as a form; none of them changes anything.
``AdvboxReports`` reads the tenant's current session on every call, like ``AdvboxDocuments``.
"""

import datetime
import re

from jurisync.connectors.advbox.reports_parsers import (
    parse_bi,
    parse_bi_line,
    parse_overdue,
    parse_panel,
    parse_productivity,
)
from jurisync.core.errors import InputError, NotFound

OVERDUE_PAGE = 10  # rows ADVBOX gives per ``overdue-tasks`` request
# The expense query is heavy (60 s was not enough for a longer span): a short span and a longer timeout for it alone.
EXPENSE_MAX_YEARS = 2
EXPENSE_TIMEOUT = 180


MIN_YEAR = 2000


def _years(period, span=2):
    """``(start, end)`` years of a ``YYYY`` or ``YYYY-YYYY`` period; empty = this year and the ``span - 1`` before."""
    this_year = datetime.date.today().year
    if not period:
        return this_year - span + 1, this_year
    if not re.fullmatch(r"\d{4}(-\d{4})?", period):
        raise InputError(
            f"period {period!r} is not a year range", next_step="use AAAA ou AAAA-AAAA (ano inicial até o final)."
        )
    first, _, last = period.partition("-")
    start, end = int(first), int(last or first)
    if start > end:
        raise InputError(
            f"period {period!r} ends before it starts", next_step="use AAAA-AAAA com o ano inicial primeiro."
        )
    if start < MIN_YEAR or end > this_year:
        raise InputError(
            f"period {period!r} is outside {MIN_YEAR}-{this_year}", next_step="use anos de 2000 até o atual."
        )
    return start, end


def _month(period):
    """The ``date`` the productivity screen takes: ``alltime`` or the first day of a ``YYYY-MM``."""
    if period in ("", "alltime"):
        return "alltime"
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise InputError(f"period {period!r} is not alltime or a month", next_step="use alltime ou AAAA-MM.")
    return f"{period}-01"


class AdvboxReports:
    def __init__(self, client):
        self._client = client

    def _post(self, path, params):
        return self._client.session.post(path, params)

    def my_panel(self):
        """The logged-in user's counters. ADVBOX answers the same figures whatever filter is sent, so none is."""
        return parse_panel(self._post("/user-performance", {}))

    def productivity(self, period):
        """The ranking of the office's users by points, as ADVBOX orders it."""
        date = _month(period)
        return {
            "period": period or "alltime",
            "users": parse_productivity(
                self._post("/management/productivity", {"date": date, "order": "reward", "show": ""})
            ),
        }

    def overdue(self, offset, limit):
        """Overdue tasks counted per task type, from ``offset``: ``(rows, next offset or None)``."""
        rows, start = [], offset
        while len(rows) < limit:
            page = parse_overdue(self._post("/management/overdue-tasks", {"start": start}))
            rows += page
            start += len(page)
            if len(page) < OVERDUE_PAGE:
                return rows, None
        shown = rows[:limit]
        return shown, offset + len(shown)

    def lifetime(self, period, source, action_type_id=""):
        """Average time per phase and fees of the closed cases: of the whole office, or of one action type."""
        start, end = _years(period)
        head = {"source": source, "start": start, "end": end}
        if not action_type_id:
            return {**head, **parse_bi(self._post("/management/lifetime", {**head}))}
        if not action_type_id.isdecimal():
            raise InputError(
                f"actionTypeId {action_type_id!r} is not an id",
                next_step="use um id de advbox_get_settings(table='lawsuit_types').",
            )
        html = self._post("/management/lifetime-type", {"type": action_type_id, **head})
        if not html.strip():
            raise NotFound(
                f"ADVBOX has no lifetime data for action type {action_type_id}",
                next_step="confira o id em advbox_get_settings(table='lawsuit_types'); o tipo pode não ter processos "
                "encerrados no período.",
            )
        return {**head, "actionTypeId": action_type_id, **parse_bi_line(html)}

    def expense(self, period, source):
        """Cost per phase and group over at most ``EXPENSE_MAX_YEARS`` years (the query is slow)."""
        start, end = _years(period, span=1)
        if end - start + 1 > EXPENSE_MAX_YEARS:
            raise InputError(
                f"expense covers at most {EXPENSE_MAX_YEARS} years; asked {start}-{end}",
                next_step="peça no máximo dois anos (ex.: 2025-2026); a consulta é pesada e estoura o tempo em períodos longos.",
            )
        with self._client.session.patient(EXPENSE_TIMEOUT):
            html = self._post("/management/expense", {"source": source, "start": start, "end": end})
        return {"source": source, "start": start, "end": end, **parse_bi(html)}
