"""Offline tests for the ADVBOX workflows: the list (advbox_list_workflows), create and update.

The fixtures are shortened, invented copies of ``/content/workflow`` (a DataTables payload), of the create form
(``GET /workflows/create``: the options ADVBOX offers) and of the edit form (``GET /workflows/<id>/edit``).
"""

import json
import os
import unittest
from unittest import mock

from curl_cffi.requests.exceptions import Timeout
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.connectors.advbox.workflows import (
    AdvboxWorkflows,
    parse_workflow_form,
    parse_workflow_row,
)
from jurisync.core.contracts import AdvboxWorkflow
from jurisync.core.errors import InputError, NotFound
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session, listed_tools, tool

TASKS = '<option value=""></option><option value="11">ABRIR INTIMAÇÃO</option><option value="12">LIGAR PARA CLIENTE</option>'
USERS = '<option value=""></option><option value="7">Pessoa Ficticia</option><option value="8">Outra Pessoa</option>'
CREATE_FORM = f"""<form method="POST" action="https://app.example.invalid/workflows" class="workflow-data">
<input name="_token" type="hidden" value="T"><input maxlength="40" name="name" type="text">
<select class="workflow" name="fake_task">{TASKS}</select><select class="workflow" name="fake_user">{USERS}</select>
<input maxlength="3" name="fake_days" type="text"></form>"""


def row(workflow_id, name, count="2", stage="&nbsp;", day="19/11/2025"):
    return [
        f'<a href="workflows/{workflow_id}/edit" class="link popup click-row">{name}</a>',
        count,
        stage,
        f'{day}<div class="buttons-list"><a href="workflows/{workflow_id}/edit" class="icon popup"><i class="material-icons">mode_edit</i></a></div>',
    ]


def edit_form(name, steps):
    """The edit form with one ``task_id[]/user_id[]/days[]`` trio per ``(task, user, days)``."""

    def select(field, options, chosen):
        marked = options.replace(f'value="{chosen}"', f'value="{chosen}" selected="selected"') if chosen else options
        return f'<select name="{field}[]">{marked}</select>'

    trios = "".join(
        select("task_id", TASKS, task)
        + select("user_id", USERS, user)
        + f'<input maxlength="3" name="days[]" type="text" value="{days}">'
        for task, user, days in steps
    )
    return f"""<form method="POST" action="https://app.example.invalid/workflows/9" class="workflow-data">
<input name="_method" type="hidden" value="PUT"><input maxlength="40" name="name" type="text" value="{name}">
<select class="workflow" name="fake_task">{TASKS}</select>{trios}</form>"""


def table(rows, total=None):
    return {"data": rows, "iTotalDisplayRecords": len(rows) if total is None else total, "iTotalPage": "100"}


SAVED = r'{"url":"workflows\/9\/edit","autotab":0,"message":"ok","event":"workflows"}'  # ADVBOX escapes the slashes
STEPS = [("11", "7", "3"), ("12", "8", "5")]


class Parsers(unittest.TestCase):
    def test_a_table_row_gives_the_id_name_count_stage_and_iso_date(self):
        self.assertEqual(
            parse_workflow_row(row(5, "CONTESTAR &amp; RECORRER", "3", "<a href='stages/1'>Etapa 1</a>")),
            {"id": 5, "name": "CONTESTAR & RECORRER", "tasks": 3, "stage": "Etapa 1", "createdAt": "2025-11-19"},
        )
        self.assertEqual(parse_workflow_row(row(6, "X"))["stage"], None)
        self.assertIsNone(parse_workflow_row(["sem link"]))

    def test_the_form_gives_the_name_and_the_tasks_in_order_even_with_a_blank_user(self):
        form = parse_workflow_form(edit_form("MODELO &amp; TESTE", [("11", "", "3"), ("12", "8", "")]))
        self.assertEqual(form["name"], "MODELO & TESTE")
        self.assertEqual(
            form["tasks"],
            [
                {"taskTypeId": "11", "userId": None, "days": 3},
                {"taskTypeId": "12", "userId": 8, "days": None},
            ],
        )

    def test_a_page_that_is_not_the_form_is_refused(self):
        with self.assertRaises(ValueError):
            parse_workflow_form("<html>login</html>")
        with self.assertRaises(ValueError):
            parse_workflow_form(edit_form("X", STEPS).replace('name="days[]"', 'name="other[]"'))


class Case(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.pages = {"/workflows/create": CREATE_FORM, "/workflows/9/edit": edit_form("MODELO", STEPS)}
        self.session.get_html.side_effect = lambda path: self.pages[path]
        self.active = [row(3, "OUTRO MODELO")]
        self.archived = [row(4, "MODELO ANTIGO", day="01/02/2024")]
        self.queries = []
        self.session.get_json.side_effect = self.get_json
        self.sent = []
        self.answers = {}
        self.session.post.side_effect = self.post
        self.client = AdvboxClient(session=self.session)
        self.workflows = AdvboxWorkflows(self.client)

    def get_json(self, path):
        self.queries.append(path)
        rows = self.archived if "report=inactive" in path else self.active
        return table(rows)

    def post(self, path, params=None):
        self.sent.append((path, params))
        answer = self.answers.get(path, SAVED)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ListWorkflows(Case):
    def test_it_reads_the_active_table_and_the_archived_one(self):
        self.assertEqual([item["id"] for item in self.workflows.list()], [3])
        self.assertEqual([item["id"] for item in self.workflows.list(archived=True)], [4])
        self.assertIn("report=active", self.queries[0])
        self.assertIn("report=inactive", self.queries[1])
        self.assertTrue(all(path.startswith("/content/workflow?") for path in self.queries))

    def test_it_reads_every_page_of_the_table(self):
        full = [row(number, f"M{number}") for number in range(100)]
        self.session.get_json.side_effect = lambda path: table(
            full if "iDisplayStart=0" in path else [row(900, "ULTIMO")], 101
        )
        self.assertEqual(len(self.workflows.list()), 101)

    def test_when_the_table_does_not_open_it_falls_back_to_the_task_forms_names(self):
        self.session.get_json.side_effect = RuntimeError("ADVBOX GET /content/workflow failed (404)")
        self.client.list_workflows = mock.Mock(return_value=[{"id": 3, "name": "OUTRO MODELO"}])
        self.assertEqual(
            self.workflows.list(), [{"id": 3, "name": "OUTRO MODELO", "tasks": None, "stage": None, "createdAt": None}]
        )
        with self.assertRaises(RuntimeError):
            self.workflows.list(archived=True)  # the fallback cannot tell the archived ones

    def test_another_failure_is_not_hidden_by_the_fallback(self):
        self.session.get_json.side_effect = RuntimeError("ADVBOX GET /content/workflow failed (500)")
        with self.assertRaises(RuntimeError):
            self.workflows.list()

    def test_the_tool_keeps_result_id_and_name_and_follows_the_contract(self):
        listed = [{"id": 3, "name": "OUTRO MODELO", "tasks": 2, "stage": None, "createdAt": "2025-11-19"}]
        with mock.patch.object(AdvboxWorkflows, "list", return_value=listed):
            answer = tool("advbox_list_workflows")(archived=False)
        self.assertEqual((answer["returned"], answer["total"], answer["next"], answer["archived"]), (1, 1, None, False))
        self.assertEqual(answer["result"][0]["id"], 3)
        self.assertEqual(answer["result"][0]["name"], "OUTRO MODELO")
        TypeAdapter(AdvboxWorkflow).validate_python(answer["result"][0], strict=True)
        self.assertEqual(
            sorted(listed_tools()["advbox_list_workflows"].input_schema["properties"]), ["archived", "offset"]
        )


class CreateWorkflow(Case):
    def tasks(self, *steps):
        return [
            {"taskTypeId": task, "userId": user, "days": days}
            for task, user, days in (steps or [(11, 7, 3), (12, 8, 5)])
        ]

    def test_the_body_is_the_forms_parallel_lists_and_the_id_comes_from_the_answers_url(self):
        self.pages["/workflows/9/edit"] = edit_form("MODELO DE TESTE", STEPS)
        result = self.workflows.create("  Modelo   de teste ", self.tasks())
        self.assertEqual(self.sent[0][0], "/workflows")
        self.assertEqual(
            self.sent[0][1],
            {"name": "Modelo de teste", "task_id[]": ["11", "12"], "user_id[]": ["7", "8"], "days[]": ["3", "5"]},
        )
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((result["workflowId"], result["confirmed"]), (9, True))  # ADVBOX stores the name in capitals

    def test_it_reads_the_workflow_back_and_confirms_a_match(self):
        self.pages["/workflows/9/edit"] = edit_form("MODELO DE TESTE", STEPS)
        result = self.workflows.create("Modelo de teste", self.tasks())
        self.assertEqual((result["name"], result["confirmed"]), ("MODELO DE TESTE", True))
        self.assertEqual([task["taskType"] for task in result["tasks"]], ["ABRIR INTIMAÇÃO", "LIGAR PARA CLIENTE"])

    def test_a_stored_workflow_that_differs_is_reported_not_hidden(self):
        self.pages["/workflows/9/edit"] = edit_form("MODELO", [("11", "7", "4"), ("12", "8", "5")])
        result = self.workflows.create("Modelo", self.tasks())
        self.assertFalse(result["confirmed"])
        self.assertIn("differs", result["warnings"][0])

    def test_dry_run_checks_and_sends_nothing_even_without_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            result = self.workflows.create("Modelo", self.tasks(), dry_run=True)
        self.assertEqual((result["dryRun"], result["body"]["task_id[]"]), (True, ["11", "12"]))
        self.assertEqual(self.sent, [])

    def test_it_needs_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(Exception) as caught:
            self.workflows.create("Modelo", self.tasks())
        self.assertIn("ADVBOX_ALLOW_WRITES", str(caught.exception))

    def test_invalid_input_is_refused_before_any_write(self):
        cases = [
            ("", self.tasks()),
            ("x" * 41, self.tasks()),
            ("Modelo", []),
            ("Modelo", self.tasks(*[(11, 7, 1)] * 2)),  # the same task type twice
            ("Modelo", self.tasks((99, 7, 1))),  # a type the office does not have
            ("Modelo", self.tasks((11, 99, 1))),  # a user the office does not have
            ("Modelo", self.tasks((11, 7, 1000))),
            ("Modelo", self.tasks((11, 7, -1))),
            ("Modelo", [{"taskTypeId": 11, "userId": 7, "days": 1}] * 21),
            ("outro modelo", self.tasks()),  # the name of an active workflow
        ]
        for name, tasks in cases:
            with self.assertRaises(InputError, msg=(name, tasks[:1])):
                self.workflows.create(name, tasks)
        self.assertEqual(self.sent, [])

    def test_no_answer_a_5xx_or_an_answer_without_the_url_are_unconfirmed_and_never_replayed(self):
        for answer in (
            Timeout("slow"),
            RuntimeError("ADVBOX POST /workflows failed (502)"),
            json.dumps({"message": "ok"}),
        ):
            self.answers["/workflows"] = answer
            with self.assertRaisesRegex(UnconfirmedWriteError, "MAY have been saved"):
                self.workflows.create("Modelo", self.tasks())
        self.assertEqual(len(self.sent), 3)

    def test_the_tool_passes_the_steps_and_refuses_without_the_write_gate(self):
        with mock.patch.object(AdvboxWorkflows, "create", return_value={"workflowId": 9}) as create:
            answer = tool("advbox_create_workflow")(name="Modelo", tasks=[server_task(11, 7, 3)], dryRun=True)
        self.assertEqual(answer, {"success": True, "workflowId": 9})
        self.assertEqual(create.call_args.args, ("Modelo", [{"taskTypeId": 11, "userId": 7, "days": 3}]))
        self.assertEqual(create.call_args.kwargs, {"dry_run": True})
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(ToolError):
            tool("advbox_create_workflow")(name="Modelo", tasks=[server_task(11, 7, 3)])
        listed = listed_tools()["advbox_create_workflow"]
        self.assertEqual(sorted(listed.input_schema["required"]), ["name", "tasks"])


def server_task(task, user, days):
    from jurisync.connectors.advbox.tools_tasks import WorkflowTask

    return WorkflowTask(taskTypeId=task, userId=user, days=days)


class UpdateWorkflow(Case):
    def test_it_changes_only_what_was_passed_and_sends_the_whole_list_as_a_put(self):
        result = self.workflows.update(
            9, tasks=[{"taskTypeId": 11, "userId": 7, "days": 9}, {"taskTypeId": 12, "userId": 8, "days": 5}]
        )
        path, body = self.sent[0]
        self.assertEqual(path, "/workflows/9")
        self.assertEqual(
            body,
            {
                "name": "MODELO",
                "task_id[]": ["11", "12"],
                "user_id[]": ["7", "8"],
                "days[]": ["9", "5"],
                "_method": "PUT",
            },
        )
        self.assertTrue(result["changed"])

    def test_a_rename_keeps_the_stored_tasks_even_when_one_has_no_user(self):
        self.pages["/workflows/9/edit"] = edit_form("MODELO", [("11", "", "3"), ("12", "8", "5")])
        self.workflows.update(9, name="Novo nome")
        body = self.sent[0][1]
        self.assertEqual((body["name"], body["task_id[]"], body["user_id[]"]), ("Novo nome", ["11", "12"], ["", "8"]))

    def test_a_request_equal_to_the_stored_workflow_sends_nothing(self):
        same = [{"taskTypeId": 11, "userId": 7, "days": 3}, {"taskTypeId": 12, "userId": 8, "days": 5}]
        result = self.workflows.update(9, name="modelo", tasks=same)
        self.assertEqual(result["changed"], False)
        self.assertEqual(self.sent, [])

    def test_the_confirmation_reads_the_workflow_again(self):
        stored = [edit_form("MODELO", STEPS), edit_form("NOVO", STEPS)]
        self.session.get_html.side_effect = lambda path: (
            stored.pop(0) if path == "/workflows/9/edit" else self.pages[path]
        )
        result = self.workflows.update(9, name="Novo")
        self.assertEqual((result["name"], result["confirmed"]), ("NOVO", True))

    def test_dry_run_shows_the_stored_workflow_and_sends_nothing_even_without_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            result = self.workflows.update(9, name="Novo", dry_run=True)
        self.assertEqual((result["dryRun"], result["current"]["name"], result["name"]), (True, "MODELO", "Novo"))
        self.assertEqual(self.sent, [])

    def test_refusals_happen_before_any_write(self):
        with self.assertRaisesRegex(InputError, "name and/or tasks"):
            self.workflows.update(9)
        with self.assertRaises(InputError):
            self.workflows.update(9, name="x" * 41)
        with self.assertRaises(InputError):
            self.workflows.update(
                9, tasks=[{"taskTypeId": 11, "userId": 7, "days": 1}, {"taskTypeId": 11, "userId": 7, "days": 2}]
            )
        with self.assertRaises(InputError):
            self.workflows.update(9, tasks=[{"taskTypeId": 11, "userId": 99, "days": 1}])
        self.assertEqual(self.sent, [])

    def test_a_workflow_that_does_not_exist_is_not_found(self):
        self.pages["/workflows/77/edit"] = "<html>nada</html>"
        with self.assertRaises(NotFound):
            self.workflows.update(77, name="Novo")
        self.session.get_html.side_effect = RuntimeError("ADVBOX GET /workflows/77/edit failed (404)")
        with self.assertRaises(NotFound):
            self.workflows.read(77)

    def test_an_unknown_outcome_is_unconfirmed_and_never_replayed(self):
        self.answers["/workflows/9"] = Timeout("slow")
        with self.assertRaisesRegex(UnconfirmedWriteError, "MAY have been saved"):
            self.workflows.update(9, name="Novo")
        self.assertEqual(len(self.sent), 1)

    def test_the_tool_is_destructive_and_omits_what_is_kept(self):
        listed = listed_tools()["advbox_update_workflow"]
        self.assertTrue(listed.annotations.destructive_hint)
        self.assertEqual(listed.input_schema["required"], ["workflowId"])
        with mock.patch.object(AdvboxWorkflows, "update", return_value={"workflowId": 9}) as update:
            tool("advbox_update_workflow")(workflowId="9", name="Novo")
        self.assertEqual(update.call_args.args[1:], ("Novo", None))
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(ToolError):
            tool("advbox_update_workflow")(workflowId="9", name="Novo")
