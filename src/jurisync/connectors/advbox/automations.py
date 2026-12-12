"""ADVBOX Flowter automations, read-only: the list and the editor of one automation.

``POST /automations/<id>`` with no body only OPENS the editor (it is a read although it is a POST). Nothing here
touches the status, order, dependency, edit or delete routes, and ``temp`` (a new automation) is never sent.
"""

from jurisync.connectors.advbox.reports_parsers import (
    parse_automation_editor,
    parse_automation_task_form,
    parse_automations,
)
from jurisync.connectors.advbox.settings_parsers import settings_path
from jurisync.core.errors import NotFound

PAGE_SIZE = 50
MAX_TASK_FORMS = 25  # task events whose delay is read (one request each)
MAX_PAGES = 20  # pages of 50 read to find one automation


class AdvboxAutomations:
    def __init__(self, client):
        self._client = client

    def _table(self, page, archived):
        path = settings_path("automations", page=page, pageSize=PAGE_SIZE, archived=archived)
        return parse_automations(self._client.session.using(lambda session: session.get_json(path)))

    def rows(self, page, archived):
        """``(total, rows)`` of one page of the automations (the archived ones when ``archived``)."""
        return self._table(page, archived)

    def detail(self, automation_id, archived):
        """One automation: its list row and its editor (trigger and events, with the delay of each task event)."""
        row, page = None, 1
        while row is None and page <= MAX_PAGES:
            total, rows = self._table(page, archived)
            row = next((row for row in rows if row["id"] == automation_id), None)
            if not rows or page * PAGE_SIZE >= total:
                break
            page += 1
        if row is None:
            where = "archived" if archived else "active"
            raise NotFound(
                f"no {where} automation {automation_id}",
                next_step=f"liste com advbox_list_automations(archived={str(not archived).lower()}) se ela estiver "
                "no outro grupo, ou confira o id.",
            )
        session = self._client.session
        editor = parse_automation_editor(session.post(f"/automations/{automation_id}", {}))
        tasks = [event for event in editor["events"] if event["kind"] == "task" and event["id"]]
        for event in tasks[:MAX_TASK_FORMS]:
            path = f"/automations/{event['id']}/edit?ev=task"
            html = session.using(lambda current, path=path: current.get_html(path))
            event["delayDays"], event["calendar"] = parse_automation_task_form(html)
        return {**row, "trigger": {"type": row["trigger"], **(editor["trigger"] or {})}, "events": editor["events"]}
