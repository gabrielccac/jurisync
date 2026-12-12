"""ADVBOX workflows (templates of a task sequence): the list, and creating and editing one.

The link of a workflow to a lawsuit stage is made in the stages screen, not here, and archiving is
``advbox_update_archive`` (kind workflow).
"""

import re
from html import unescape
from urllib.parse import quote

from jurisync.connectors.advbox.common_parsers import br_to_iso, decode_cell
from jurisync.connectors.advbox.session import require_writes
from jurisync.connectors.advbox.settings_parsers import settings_path
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain
from jurisync.core.errors import InputError, NotFound

MAX_NAME_CHARS = 40
MAX_TASKS = 20
MAX_DAYS = 999
PAGE_SIZE = 100
MAX_PAGES = 5
OPTION = re.compile(r'<option\b[^>]*\bvalue="(\d+)"[^>]*>([^<]*)</option>')


def parse_workflow_row(row):
    """A row of ``/content/workflow``: id, name, number of tasks, the stage that triggers it and its creation date."""
    link = re.search(r'href="workflows/(\d+)/edit"[^>]*>([\s\S]*?)</a>', str(row[0]))
    if not link:
        return None
    count = re.search(r"\d+", decode_cell(row[1]) if len(row) > 1 else "")
    created = re.search(r"\d{2}/\d{2}/\d{4}", decode_cell(row[3]) if len(row) > 3 else "")
    return {
        "id": int(link[1]),
        "name": unescape(re.sub(r"<[^>]*>", "", link[2])).strip(),
        "tasks": int(count[0]) if count else None,
        "stage": (decode_cell(row[2]) if len(row) > 2 else "") or None,
        "createdAt": br_to_iso(created[0]) if created else None,
    }


def _options(html, name):
    """``{id: label}`` of the options of the form select ``name``."""
    select = re.search(rf'<select\b[^>]*\sname="{re.escape(name)}"[^>]*>([\s\S]*?)</select>', html)
    return {found[1]: unescape(found[2]).strip() for found in OPTION.finditer(select[1])} if select else {}


def parse_workflow_form(html):
    """The workflow form (``GET /workflows/<id>/edit``): ``name`` and the ordered ``tasks`` of ``taskTypeId``,
    ``userId`` and ``days`` (as ADVBOX keeps them)."""
    form = re.search(r'<form\b[^>]*\bclass="workflow-data"[^>]*>([\s\S]*?)</form>', str(html))
    if not form:
        raise ValueError("ADVBOX returned no workflow form")
    name = re.search(r'<input\b[^>]*\sname="name"[^>]*>', form[1])
    value = re.search(r'\svalue="([^"]*)"', name[0]) if name else None

    def selected(field):
        chosen = []
        for select in re.finditer(rf'<select\b[^>]*\sname="{field}\[\]"[^>]*>([\s\S]*?)</select>', form[1]):
            option = re.search(r'<option\b[^>]*\bvalue="(\d+)"[^>]*\bselected', select[1])
            chosen.append(option[1] if option else "")
        return chosen

    days = [
        found[1] if (found := re.search(r'\svalue="([^"]*)"', tag[0])) else ""
        for tag in re.finditer(r'<input\b[^>]*\sname="days\[\]"[^>]*>', form[1])
    ]
    kinds, users = selected("task_id"), selected("user_id")
    if not (len(kinds) == len(users) == len(days)):
        raise ValueError("ADVBOX workflow form has task, user and days lists of different sizes")
    return {
        "name": unescape(value[1]) if value else "",
        "tasks": [
            {"taskTypeId": kind, "userId": int(user) if user else None, "days": int(day) if day.isdigit() else None}
            for kind, user, day in zip(kinds, users, days, strict=True)
        ],
    }


def workflow_name(name):
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text or len(text) > MAX_NAME_CHARS:
        raise InputError(f"name must have 1 to {MAX_NAME_CHARS} characters")
    return text


class AdvboxWorkflows:
    """Workflows of the office; reads the tenant's current client on every call (see ``AdvboxDocuments``)."""

    def __init__(self, client):
        self._client = client

    def list(self, archived=False):
        """The workflows (``archived`` = the archived ones) from the settings table; the plain id/name list of the task
        form when the table does not open (404/403) and the active ones are wanted."""
        records, total, page = [], None, 1
        try:
            while page <= MAX_PAGES and (total is None or len(records) < total):
                path = settings_path("workflows", page=page, pageSize=PAGE_SIZE)
                if archived:
                    path = path.replace("&report=active&", "&report=inactive&")
                payload = self._client.session.using(lambda s, path=path: s.get_json(path))
                rows = [parse_workflow_row(row) for row in payload.get("data") or []]
                total = int(payload.get("iTotalDisplayRecords") or 0)
                records += [row for row in rows if row]
                if not rows:
                    break
                page += 1
        except RuntimeError as error:
            if archived or not re.search(r"failed \((403|404)\)", str(error)):
                raise
            return [{**item, "tasks": None, "stage": None, "createdAt": None} for item in self._client.list_workflows()]
        return records

    def read(self, workflow_id):
        """The stored form of one workflow (it also opens for an archived one)."""
        try:
            html = self._client.session.using(
                lambda s: s.get_html(f"/workflows/{quote(str(workflow_id), safe='')}/edit")
            )
            return parse_workflow_form(html)
        except RuntimeError as error:
            if not re.search(r"failed \((403|404)\)", str(error)):
                raise
            raise NotFound(f"ADVBOX workflow {workflow_id} was not found") from None
        except ValueError:
            raise NotFound(f"ADVBOX workflow {workflow_id} was not found") from None

    def _checked(self, tasks):
        """``tasks`` as the form's rows, after checking each id against what ADVBOX's own form offers."""
        if not 1 <= len(tasks) <= MAX_TASKS:
            raise InputError(f"a workflow has 1 to {MAX_TASKS} tasks")
        html = self._client.session.using(lambda s: s.get_html("/workflows/create"))
        kinds, users = _options(html, "fake_task"), _options(html, "fake_user")
        rows, seen = [], set()
        for task in tasks:
            kind, user, days = str(task["taskTypeId"]), str(task["userId"]), task["days"]
            if kind not in kinds:
                raise InputError(
                    f"task type {kind} is not offered by the workflow form",
                    next_step="use um id de taskTypes de advbox_list_task_filters; tipos de recado/comentário não servem em workflow.",
                )
            if user not in users:
                raise InputError(
                    f"user {user} is not one of the office's users",
                    next_step="leia os usuários em advbox_list_members e use um id de users.",
                )
            if kind in seen:
                raise InputError(
                    f"task type {kind} appears twice: ADVBOX keeps one task of each type per workflow",
                    next_step="use cada tipo de tarefa uma vez só; para repetir, crie outro workflow.",
                )
            if not 0 <= days <= MAX_DAYS:
                raise InputError(f"days must be 0 to {MAX_DAYS}")
            seen.add(kind)
            rows.append({"taskTypeId": kind, "taskType": kinds[kind], "userId": int(user), "days": days})
        return rows

    @staticmethod
    def _body(name, rows):
        return {
            "name": name,
            "task_id[]": [row["taskTypeId"] for row in rows],
            "user_id[]": ["" if row["userId"] is None else str(row["userId"]) for row in rows],
            "days[]": ["" if row["days"] is None else str(row["days"]) for row in rows],
        }

    def _write(self, path, body, what):
        """POST once; the id in the answer's ``url``. A write whose outcome is unknown is never replayed."""
        answer, cause = self._client._post_once(path, body, what)
        found = re.search(r"workflows\\?/(\d+)\\?/edit", str(answer or ""))  # the JSON answer escapes the slashes
        if cause is None and found:
            return int(found[1])
        raise UnconfirmedWriteError(
            f"ADVBOX did not confirm the request: the workflow MAY have been saved. Read advbox_list_workflows "
            f"and advbox_list_workflow_tasks before retrying; do not repeat the call without checking. "
            f"Cause: {_plain(cause or answer)[:200] or '(empty answer)'}"
        )

    def _confirmed(self, workflow_id, name, rows):
        """The workflow read back, and whether it holds what was sent (ADVBOX stores the name in capitals)."""
        stored = self.read(workflow_id)
        wanted = [(row["taskTypeId"], row["userId"], row["days"]) for row in rows]
        held = [(item["taskTypeId"], item["userId"], item["days"]) for item in stored["tasks"]]
        result = {"workflowId": workflow_id, "name": stored["name"], "tasks": rows, "confirmed": False}
        if stored["name"].casefold() == name.casefold() and sorted(held) == sorted(wanted):
            return {**result, "confirmed": True}
        return {**result, "stored": stored["tasks"], "warnings": ["The stored workflow differs from the request."]}

    def create(self, name, tasks, *, dry_run=False):
        """Create a workflow; refused when an active one already has the name (use ``update``)."""
        if not dry_run:
            require_writes()
        name = workflow_name(name)
        with self._client._exclusive():
            rows = self._checked(tasks)
            same = [item for item in self.list() if item["name"].casefold() == name.casefold()]
            if same:
                raise InputError(
                    f"an active workflow named {same[0]['name']} already exists (id {same[0]['id']})",
                    next_step="use advbox_update_workflow nesse id, ou escolha outro nome.",
                )
            body = self._body(name, rows)
            if dry_run:
                return {"dryRun": True, "name": name, "tasks": rows, "body": body}
            workflow_id = self._write("/workflows", body, "the workflow")
        return self._confirmed(workflow_id, name, rows)

    def update(self, workflow_id, name=None, tasks=None, *, dry_run=False):
        """Change a workflow's name and/or replace its whole task list; what is not passed stays as it is."""
        if not dry_run:
            require_writes()
        if name is None and tasks is None:
            raise InputError("pass name and/or tasks to change")
        with self._client._exclusive():
            current = self.read(workflow_id)
            new_name = workflow_name(name) if name is not None else current["name"]
            rows = self._checked(tasks) if tasks is not None else current["tasks"]
            body = {**self._body(new_name, rows), "_method": "PUT"}
            same = new_name.casefold() == current["name"].casefold() and [
                (row["taskTypeId"], row["userId"], row["days"]) for row in rows
            ] == [(item["taskTypeId"], item["userId"], item["days"]) for item in current["tasks"]]
            if same:
                return {"workflowId": int(workflow_id), "changed": False, "name": current["name"], "tasks": rows}
            if dry_run:
                return {
                    "dryRun": True,
                    "workflowId": int(workflow_id),
                    "current": current,
                    "name": new_name,
                    "tasks": rows,
                }
            self._write(f"/workflows/{quote(str(workflow_id), safe='')}", body, "the workflow")
        return {**self._confirmed(int(workflow_id), new_name, rows), "changed": True}
