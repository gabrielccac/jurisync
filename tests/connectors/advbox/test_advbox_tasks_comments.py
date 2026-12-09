"""Offline tests for reopening a task and for ADVBOX comments (advbox_create_comment, advbox_list_comments).

The fixtures are shortened, invented copies of the structure the parsers read: the task modal
(``GET /posts/<id>/edit?autoread=0``), the feed (``POST /posts/answers``) and the answer form.
"""

import json
import os
import unittest
from datetime import datetime
from unittest import mock

from curl_cffi.requests.exceptions import Timeout
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from jurisync.connectors.advbox import comments as comments_module
from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.connectors.advbox.comments import AdvboxComments, parse_answers, parse_post_status, parse_thread
from jurisync.core import responses
from jurisync.core.contracts import AdvboxComment
from jurisync.core.errors import InputError, PortalError
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session, listed_tools, tool

NOW = datetime(2026, 12, 9, 12, 0, 0)


def modal(
    status="Pendente (1)", description="TESTE FICTICIO - nota", lawsuit="555", token="tok123", title="Comentário"
):
    return f"""
<div class="task-container"><h1 class="task-title">{title}<span class="reward"></span></h1>
<p class="column-label">Processo</p><p class="column-description">TESTE-0001</p>
<p class="description">{description}</p>
<p class="task-item-label">Situação</p><p class="task-status status post--status">{status}</p>
<a href="javascript: void(0);" class="modal-body-history-button load-answers all" data-lawsuit="{lawsuit}" data-token="{token}" data-current="100"></a>
</div>"""


def entry(post_id, when, text, author="Pessoa Ficticia", users=""):
    return f"""<li class="{post_id:0>32}"> <img src="https://example.invalid/a.png" class="activity-profile" onerror="x" />
<p class="activity-name">{author}</p> <p class="activity-time">&bull; {when}</p>
<div class="activity-main"><ul class="activity-main-items">
<li><a href="posts/{post_id}/edit" class="item show-event"><i class="material-icons">reply_all</i></a></li>
<li><a href="posts/{post_id}" class="item delete" data-id="{post_id}"><i class="material-icons">delete</i></a></li></ul></div>
<div class="activity-comment"> <p> <span class="users">{users}</span> {text} </p> </div> </li>"""


FEED = (
    entry("901", "39 segundos atrás", "Primeira linha &amp; segunda", users="@pessoa.ficticia")
    + entry("902", "2 horas atrás", "Reativou o Processo")
    + entry("903", "3 meses atrás", "Alterou a fase do processo para Negociação")
)
TYPES = json.dumps([{"id": 11, "task": "ABRIR INTIMAÇÃO"}, {"id": 381778, "task": "COMENTÁRIO"}])
CREATED = json.dumps(
    {"event": "message", "create": False, "message": "<b>ok</b>", "kanban": {"add": 777, "remove": None}}
)


class Parsers(unittest.TestCase):
    def test_the_feed_is_read_entry_by_entry_with_the_menu_list_left_out(self):
        items = parse_answers(FEED, now=NOW)
        self.assertEqual([item["postId"] for item in items], ["901", "902", "903"])
        first = items[0]
        self.assertEqual(
            (first["author"], first["when"], first["approxAt"]),
            ("Pessoa Ficticia", "39 segundos atrás", "2026-12-09T11:59:21"),
        )
        self.assertEqual((first["assignedTo"], first["text"]), (["@pessoa.ficticia"], "Primeira linha & segunda"))
        self.assertEqual((items[1]["approxAt"], items[1]["assignedTo"]), ("2026-12-09T10:00:00", []))
        self.assertEqual(items[2]["approxAt"], "2026-09-10")

    def test_relative_times_that_are_not_understood_have_no_estimate(self):
        for text in ("agora mesmo", "", "ontem"):
            self.assertIsNone(comments_module.approximate_date(text, NOW))
        self.assertEqual(comments_module.approximate_date("1 mês atrás", NOW), "2026-11-09")
        self.assertEqual(comments_module.approximate_date("2 anos atrás", NOW), "2024-12-09")

    def test_an_empty_feed_is_an_empty_list_and_the_route_guard_an_error(self):
        self.assertEqual(parse_answers(""), [])
        with self.assertRaisesRegex(ValueError, "bot_user_blocking"):
            parse_answers("bot_user_blocking")

    def test_thread_and_status_of_the_task_modal(self):
        self.assertEqual(parse_thread(modal()), {"token": "tok123", "lawsuitId": "555"})
        self.assertEqual(parse_post_status(modal("Pendente (2)")), ("pending", "Pendente (2)"))
        self.assertEqual(parse_post_status(modal("Concluído"))[0], "completed")
        for page in ("<html>login</html>", modal("Algo novo")):
            with self.assertRaises(ValueError):
                parse_post_status(page)
        with self.assertRaises(ValueError):
            parse_thread("<html>login</html>")


class Case(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.pages = {}
        self.session.get_html.side_effect = lambda path: self.pages[path]
        self.sent = []
        self.answers = {}
        self.session.post.side_effect = self.post
        self.client = AdvboxClient(session=self.session)
        self.feed = AdvboxComments(self.client)

    def post(self, path, params=None):
        self.sent.append((path, params))
        answer = self.answers.get(path)
        if isinstance(answer, Exception):
            raise answer
        return answer if answer is not None else ""

    def writes(self):
        return [call for call in self.sent if call[0] in ("/posts", "/posts/done/100")]


class ReopenTask(Case):
    def setUp(self):
        super().setUp()
        self.path = "/posts/100/edit?autoread=0"
        self.pages[self.path] = modal("Concluído", "NOTA FICTICIA")

    def reopen_with(self, *states, **options):
        pages = [modal(state, "NOTA FICTICIA") for state in states]
        self.session.get_html.side_effect = lambda path: pages.pop(0) if len(pages) > 1 else pages[0]
        return self.client.reopen_task("100", **options)

    def test_it_posts_the_modals_own_request_and_confirms_from_the_modal(self):
        self.assertEqual(
            self.reopen_with("Concluído", "Pendente (1)"),
            {"postId": "100", "reopened": True, "confirmedBy": "the task modal shows it pending"},
        )
        self.assertEqual(self.writes(), [("/posts/done/100", {"id": "100", "done": "0"})])

    def test_dry_run_shows_the_task_and_sends_nothing_even_without_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            result = self.client.reopen_task("100", dry_run=True, expect_comments="FICTICIA")
        self.assertEqual(
            result,
            {"dryRun": True, "action": "reopen", "postId": "100", "title": "Comentário", "comments": "NOTA FICTICIA"},
        )
        self.assertEqual(self.sent, [])

    def test_a_pending_task_and_a_wrong_expected_text_are_refused_before_any_write(self):
        with self.assertRaisesRegex(ValueError, "is not completed"):
            self.reopen_with("Pendente (1)")
        self.session.get_html.side_effect = lambda path: self.pages[path]
        with self.assertRaisesRegex(ValueError, "does not contain the expected text"):
            self.client.reopen_task("100", expect_comments="outro texto")
        self.assertEqual(self.sent, [])

    def test_it_needs_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(Exception) as caught:
            self.client.reopen_task("100")
        self.assertIn("ADVBOX_ALLOW_WRITES", str(caught.exception))

    def test_a_refusal_of_the_server_says_so_in_portuguese_and_changes_nothing(self):
        self.answers["/posts/done/100"] = RuntimeError(
            'ADVBOX POST /posts/done/100 failed (403): {"message":"Você não pode desfazer uma tarefa retroativa"}'
        )
        with self.assertRaises(PortalError) as caught:
            self.client.reopen_task("100")
        self.assertIn("O ADVBOX recusou reabrir a tarefa 100", str(caught.exception))
        self.assertIn("retroativa", caught.exception.next_step)
        self.assertEqual(len(self.writes()), 1)

    def test_an_answer_with_the_task_still_completed_or_no_answer_is_unconfirmed_and_never_replayed(self):
        with self.assertRaisesRegex(UnconfirmedWriteError, "still shows as completed"):
            self.reopen_with("Concluído")
        self.answers["/posts/done/100"] = Timeout("no answer")
        with self.assertRaisesRegex(UnconfirmedWriteError, "not confirmed"):
            self.reopen_with("Concluído")
        self.assertEqual(len(self.writes()), 2)

    def test_the_tool_reopens_instead_of_completing_and_keeps_the_old_call_shape(self):
        with (
            mock.patch.object(server.client, "reopen_task", return_value={"dryRun": True}) as reopen,
            mock.patch.object(server.client, "complete_task", return_value={"dryRun": True}) as complete,
        ):
            tool("advbox_complete_task")("100", expectComments="x", dryRun=True, reopen=True)
            tool("advbox_complete_task")("100", expectComments="x", dryRun=True)
        self.assertEqual(reopen.call_args.kwargs, {"expect_comments": "x", "dry_run": True})
        self.assertEqual(complete.call_args.kwargs, {"expect_comments": "x", "dry_run": True})
        self.assertIn("reopen", listed_tools()["advbox_complete_task"].input_schema["properties"])


class ListComments(Case):
    def test_the_whole_feed_is_asked_with_the_lawsuit_as_anchor_and_no_token(self):
        self.answers["/posts/answers"] = FEED
        self.assertEqual(len(self.feed.list("555")), 3)
        self.assertEqual(self.sent, [("/posts/answers", {"id": "555", "token": "", "lawsuits_id": "555"})])

    def test_a_task_reads_only_its_thread_with_the_token_of_its_modal(self):
        self.pages["/posts/100/edit?autoread=0"] = modal()
        self.answers["/posts/answers"] = entry("901", "1 minuto atrás", "Resposta ficticia")
        self.assertEqual([item["postId"] for item in self.feed.list("555", "100")], ["901"])
        self.assertEqual(self.sent[0][1], {"id": "100", "token": "tok123", "lawsuits_id": "555"})

    def test_a_task_of_another_lawsuit_is_refused_before_the_feed_is_read(self):
        self.pages["/posts/100/edit?autoread=0"] = modal(lawsuit="999")
        with self.assertRaisesRegex(InputError, "belongs to lawsuit 999"):
            self.feed.list("555", "100")
        self.assertEqual(self.sent, [])

    def test_the_guard_body_is_an_input_error(self):
        self.answers["/posts/answers"] = "bot_user_blocking"
        with self.assertRaises(InputError):
            self.feed.list("555")

    def test_the_tool_answers_the_shared_envelope_with_the_contract_rows(self):
        self.answers["/posts/answers"] = FEED
        with mock.patch.object(AdvboxComments, "list", return_value=parse_answers(FEED, now=NOW)):
            answer = tool("advbox_list_comments")(lawsuitId="555", maxTextChars=10)
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (3, 3, None))
        for item in answer["comments"]:
            TypeAdapter(AdvboxComment).validate_python(item, strict=True)
        self.assertEqual(answer["comments"][0]["text"], "Primeira l…")

    def test_a_long_feed_is_cut_to_the_answer_budget_and_says_how_to_continue(self):
        items = [
            {
                "postId": str(number),
                "author": "Pessoa",
                "when": "1 hora atrás",
                "approxAt": None,
                "assignedTo": [],
                "text": "x" * 1500,
            }
            for number in range(200)
        ]
        with mock.patch.object(AdvboxComments, "list", return_value=items):
            answer = tool("advbox_list_comments")(lawsuitId="555", limit=200)
        self.assertLessEqual(len(responses.compact(answer)), responses.BUDGET)
        self.assertLess(answer["returned"], 200)
        self.assertEqual(answer["next"], {"offset": answer["returned"]})


class CreateComment(Case):
    def setUp(self):
        super().setUp()
        self.answers["/tasks/autocomplete"] = TYPES
        self.answers["/posts"] = CREATED
        self.pages["/posts/777/edit?autoread=0"] = modal(description="TESTE FICTICIO - nota", lawsuit="555")
        self.pages["/posts/100/edit?autoread=0"] = modal(lawsuit="555", token="thread-token")

    def test_the_body_is_the_answer_form_with_only_the_logged_in_user_and_no_notification(self):
        result = self.feed.create("555", "  TESTE FICTICIO - nota  ")
        self.assertEqual(
            result, {"postId": "777", "lawsuitId": "555", "inThread": False, "confirmed": True, "state": "pending"}
        )
        (path, body) = self.writes()[0]
        self.assertEqual(path, "/posts")
        self.assertEqual(
            (body["guests[]"], body["tasks_id"], body["comments"]), (["216759"], "381778", "TESTE FICTICIO - nota")
        )
        self.assertEqual((body["lawsuits_id"], body["token"], body["v2"]), ("555", "", "1"))
        for absent in ("send_sms", "send_email", "create", "editing", "private"):
            self.assertNotIn(absent, body)
        self.assertRegex(body["date"], r"^\d{2}/\d{2}/\d{4}$")
        self.assertEqual(self.sent[0], ("/tasks/autocomplete", {"steps_id": "1", "elite": "true"}))

    def test_a_reply_carries_the_token_of_the_tasks_thread(self):
        result = self.feed.create("555", "Resposta ficticia", "100")
        self.assertTrue(result["inThread"])
        self.assertEqual(self.writes()[0][1]["token"], "thread-token")

    def test_dry_run_checks_everything_and_sends_nothing_even_without_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            result = self.feed.create("555", "Nota ficticia", "100", dry_run=True)
        self.assertEqual((result["dryRun"], result["inThread"], result["body"]["token"]), (True, True, "<thread>"))
        self.assertEqual(self.writes(), [])

    def test_the_comment_type_is_found_by_name_never_by_a_fixed_id(self):
        self.answers["/tasks/autocomplete"] = json.dumps([{"id": 42, "task": "Comentario"}])
        self.assertEqual(self.feed.comment_type_id(), "42")
        for answer in (
            json.dumps([{"id": 11, "task": "ABRIR INTIMAÇÃO"}]),
            "<html>",
            TYPES.replace("]", ',{"id":9,"task":"comentário"}]'),
        ):
            self.answers["/tasks/autocomplete"] = answer
            with self.assertRaisesRegex(InputError, "COMENTÁRIO"):
                self.feed.comment_type_id()
        self.assertEqual(self.writes(), [])

    def test_bad_arguments_and_an_unknown_user_are_refused_before_any_write(self):
        for text in ("", "   ", "x" * 2001):
            with self.assertRaises(InputError):
                self.feed.create("555", text)
        self.pages["/posts/100/edit?autoread=0"] = modal(lawsuit="999")
        with self.assertRaises(InputError):
            self.feed.create("555", "Nota", "100")
        with mock.patch.dict(os.environ, {"ADVBOX_UPLOAD_FOLDER": ""}):
            self.pages["/posts/create"] = "<html>no folder</html>"
            with self.assertRaisesRegex(InputError, "could not be identified"):
                self.feed.create("555", "Nota")
        self.assertEqual(self.writes(), [])

    def test_it_needs_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(Exception) as caught:
            self.feed.create("555", "Nota")
        self.assertIn("ADVBOX_ALLOW_WRITES", str(caught.exception))

    def test_a_rejection_is_reported_with_its_fields_and_not_replayed(self):
        self.answers["/posts"] = RuntimeError(
            'ADVBOX POST /posts failed (422): {"errors":{"date":["A data é inválida"]}}'
        )
        with self.assertRaisesRegex(InputError, "date: A data é inválida"):
            self.feed.create("555", "Nota")
        self.assertEqual(len(self.writes()), 1)

    def test_no_answer_a_5xx_or_an_answer_without_an_id_are_unconfirmed_and_never_replayed(self):
        for answer in (Timeout("slow"), RuntimeError("ADVBOX POST /posts failed (502)"), json.dumps({"kanban": {}})):
            self.answers["/posts"] = answer
            with self.assertRaisesRegex(UnconfirmedWriteError, "MAY have been posted"):
                self.feed.create("555", "Nota")
        self.assertEqual(len(self.writes()), 3)

    def test_a_comment_that_cannot_be_read_back_still_returns_its_id(self):
        self.pages["/posts/777/edit?autoread=0"] = modal(description="OUTRO TEXTO")
        result = self.feed.create("555", "TESTE FICTICIO - nota")
        self.assertEqual((result["postId"], result["confirmed"]), ("777", False))
        self.assertIn("do not post it again", result["warnings"][0])

    def test_the_tool_is_a_write_with_a_dry_run_and_posts_through_the_service(self):
        listed = listed_tools()["advbox_create_comment"]
        self.assertFalse(listed.annotations.read_only_hint)
        self.assertEqual(sorted(listed.input_schema["properties"]), ["comments", "dryRun", "lawsuitId", "postId"])
        self.assertEqual(sorted(listed.input_schema["required"]), ["comments", "lawsuitId"])
        with mock.patch.object(AdvboxComments, "create", return_value={"postId": "777"}) as create:
            answer = tool("advbox_create_comment")(lawsuitId="555", comments="Nota", postId="100", dryRun=True)
        self.assertEqual(answer, {"success": True, "postId": "777"})
        self.assertEqual(create.call_args.args[1:], ("Nota", "100"))
        self.assertEqual(create.call_args.kwargs, {"dry_run": True})
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(ToolError) as caught:
            tool("advbox_create_comment")(lawsuitId="555", comments="Nota")
        self.assertIn("ADVBOX_ALLOW_WRITES", str(caught.exception))
