"""The ADVBOX report and automation tools as an agent calls them: arguments in, contract-checked answers out, with
what is sent to ADVBOX checked (nothing but reads; the long timeout only for the expense query)."""

import contextlib
import datetime
import json
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from mcp.server.mcpserver.exceptions import ToolError

from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient
from jurisync.connectors.advbox.reports import EXPENSE_TIMEOUT
from jurisync.core import responses
from jurisync.core.contracts import (
    AdvboxAutomation,
    AdvboxAutomationDetail,
    AdvboxBiFigure,
    AdvboxBiGroup,
    AdvboxBiLine,
    AdvboxOverdueType,
    AdvboxPanel,
    AdvboxProductivityUser,
    AdvboxSettingRecord,
)
from tests.connectors.advbox import samples
from tests.connectors.advbox import samples_reports as sample
from tests.connectors.advbox.helpers import fake_session, listed_tools, tool
from tests.connectors.advbox.test_advbox_server_tools import check_listing, valid

THIS_YEAR = datetime.date.today().year


class ReportCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}))
        self.session = fake_session()
        self.session.patient.side_effect = lambda seconds: contextlib.nullcontext(self.session)
        self.answers = {}
        self.session.post.side_effect = lambda path, params=None: self.answers[path]
        self.session.get_html.side_effect = lambda path: self.answers[path]
        self.enterContext(mock.patch.object(server, "client", AdvboxClient(session=self.session)))

    def sent(self):
        """``(path, params)`` of every form POST made."""
        return [(call.args[0], call.args[1]) for call in self.session.post.call_args_list]


class PanelAndRankingTest(ReportCase):
    def test_my_panel_gives_the_three_counters_and_sends_no_filter(self):
        self.answers["/user-performance"] = sample.panel()
        answer = tool("advbox_get_report")(report="my_panel")
        valid(AdvboxPanel, {key: answer[key] for key in ("pending", "completed", "points")})
        self.assertEqual((answer["report"], answer["pending"], answer["points"]), ("my_panel", 3, 1250))
        self.assertEqual(self.sent(), [("/user-performance", {})])

    def test_the_ranking_is_paged_and_matches_the_contract(self):
        self.answers["/management/productivity"] = sample.productivity(5)
        answer = check_listing(tool("advbox_get_report")(report="productivity", limit=2), "users")
        for user in answer["users"]:
            valid(AdvboxProductivityUser, user)
        self.assertEqual((answer["total"], answer["period"], answer["next"]), (5, "alltime", {"offset": 2}))
        last = tool("advbox_get_report")(report="productivity", limit=2, offset=4)
        self.assertEqual((last["returned"], last["next"]), (1, None))
        self.assertEqual(
            self.sent()[0], ("/management/productivity", {"date": "alltime", "order": "reward", "show": ""})
        )

    def test_a_month_becomes_the_first_day_and_anything_else_is_refused_before_sending(self):
        self.answers["/management/productivity"] = sample.productivity(1)
        tool("advbox_get_report")(report="productivity", period="2026-11")
        self.assertEqual(self.sent()[0][1]["date"], "2026-11-01")
        self.session.post.reset_mock()
        for period in ("2026", "2026-13", "x"):
            with self.assertRaises(ToolError) as caught:
                tool("advbox_get_report")(report="productivity", period=period)
            self.assertIn("invalid_input", str(caught.exception))
        self.session.post.assert_not_called()

    def test_a_ranking_over_the_budget_is_cut_and_says_how_to_continue(self):
        self.answers["/management/productivity"] = "".join(
            sample.productivity_user(number, "Usuaria Ficticia " + "x" * 600) for number in range(100)
        )
        answer = tool("advbox_get_report")(report="productivity", limit=100)
        self.assertLess(answer["returned"], 100)
        self.assertEqual(answer["next"], {"offset": answer["returned"]})
        self.assertLessEqual(len(responses.compact(answer)), responses.BUDGET)


class OverdueTest(ReportCase):
    def pages(self, *counts):
        """ADVBOX answers 10 rows per request, from the ``start`` it is given; the rest is the empty page."""
        rows = [(f"Tipo ficticio {number}", 100 - number) for number in range(sum(counts))]
        self.session.post.side_effect = lambda path, params=None: sample.overdue_page(rows[params["start"] :][:10])

    def test_overdue_reads_pages_of_ten_until_the_limit_and_continues_from_the_offset(self):
        self.pages(25)
        answer = tool("advbox_get_report")(report="overdue", limit=15)
        self.assertEqual([starts["start"] for _, starts in self.sent()], [0, 10])
        for row in answer["tasks"]:
            valid(AdvboxOverdueType, row)
        self.assertEqual((answer["returned"], answer["next"], answer["total"]), (15, {"offset": 15}, None))
        more = tool("advbox_get_report")(report="overdue", limit=15, offset=15)
        self.assertEqual((more["returned"], more["next"]), (10, None))

    def test_the_last_page_ends_the_list(self):
        self.pages(7)
        answer = tool("advbox_get_report")(report="overdue", limit=50)
        self.assertEqual((answer["returned"], answer["next"], len(self.sent())), (7, None, 1))


class LifetimeAndExpenseTest(ReportCase):
    def check_groups(self, answer):
        for group in answer["groups"]:
            valid(AdvboxBiGroup, group)
        for figure in answer["phases"] + answer["averages"]:
            valid(AdvboxBiFigure, figure)

    def test_lifetime_defaults_to_the_last_two_years_and_matches_the_contract(self):
        self.answers["/management/lifetime"] = sample.LIFETIME
        answer = tool("advbox_get_report")(report="lifetime")
        self.check_groups(answer)
        self.assertEqual((answer["start"], answer["end"]), (THIS_YEAR - 1, THIS_YEAR))
        self.assertEqual(
            self.sent(), [("/management/lifetime", {"source": "all", "start": THIS_YEAR - 1, "end": THIS_YEAR})]
        )

    def test_lifetime_period_and_source_go_to_the_query(self):
        self.answers["/management/lifetime"] = sample.LIFETIME
        tool("advbox_get_report")(report="lifetime", period="2019-2026", source="win")
        self.assertEqual(self.sent()[0][1], {"source": "win", "start": 2019, "end": 2026})
        self.session.post.reset_mock()
        for period in ("26", "2026-12", "2026-2025"):
            with self.assertRaises(ToolError):
                tool("advbox_get_report")(report="lifetime", period=period)
        self.session.post.assert_not_called()

    def test_one_action_type_reads_only_its_line(self):
        self.answers["/management/lifetime-type"] = sample.LIFETIME_TYPE
        answer = tool("advbox_get_report")(report="lifetime", period="2025", actionTypeId="241724")
        valid(
            AdvboxBiLine, {key: answer[key] for key in ("prospection", "production", "execution", "cycle", "figures")}
        )
        self.assertEqual(
            self.sent(),
            [("/management/lifetime-type", {"type": "241724", "source": "all", "start": 2025, "end": 2025})],
        )

    def test_an_unknown_action_type_is_not_found_and_a_bad_id_is_refused(self):
        self.answers["/management/lifetime-type"] = ""
        with self.assertRaises(ToolError) as caught:
            tool("advbox_get_report")(report="lifetime", actionTypeId="1")
        self.assertIn("not_found", str(caught.exception))
        self.session.post.reset_mock()
        with self.assertRaises(ToolError):
            tool("advbox_get_report")(report="lifetime", actionTypeId="1; DROP")
        self.session.post.assert_not_called()

    def test_expense_waits_longer_only_for_its_own_query(self):
        self.answers["/management/expense"] = sample.EXPENSE
        answer = tool("advbox_get_report")(report="expense", period="2025-2026")
        self.check_groups(answer)
        self.session.patient.assert_called_once_with(EXPENSE_TIMEOUT)
        self.assertGreaterEqual(EXPENSE_TIMEOUT, 120)
        self.assertEqual(self.sent(), [("/management/expense", {"source": "all", "start": 2025, "end": 2026})])
        self.answers["/management/lifetime"] = sample.LIFETIME
        tool("advbox_get_report")(report="lifetime")
        self.session.patient.assert_called_once()

    def test_expense_over_two_years_is_refused_before_anything_is_sent(self):
        with self.assertRaises(ToolError) as caught:
            tool("advbox_get_report")(report="expense", period="2024-2026")
        self.assertIn("invalid_input", str(caught.exception))
        self.session.post.assert_not_called()
        self.session.patient.assert_not_called()

    def test_a_server_error_comes_back_as_a_tool_error_not_a_crash(self):
        self.session.post.side_effect = RuntimeError("ADVBOX POST /management/expense failed (504)")
        with self.assertRaises(ToolError):
            tool("advbox_get_report")(report="expense", period="2026")


class AutomationsTest(ReportCase):
    def rows(self, archived, rows):
        self.session.get_json.side_effect = lambda path: (
            sample.automations_payload(rows)
            if (parse_qs(urlsplit(path).query)["report"] == ["inactive" if archived else "active"])
            else sample.automations_payload([])
        )

    def test_the_list_reads_the_active_or_the_archived_ones(self):
        self.rows(True, [sample.automation_row(7), sample.automation_row(8, on=True)])
        archived = check_listing(tool("advbox_list_automations")(archived=True), "automations")
        for row in archived["automations"]:
            valid(AdvboxAutomation, row)
        self.assertEqual([row["active"] for row in archived["automations"]], [False, True])
        active = tool("advbox_list_automations")()
        self.assertEqual((active["returned"], active["total"], active["next"]), (0, 0, None))
        self.assertTrue(self.session.get_json.call_args.args[0].startswith("/content/automations?"))

    def test_the_detail_opens_the_editor_and_reads_the_delay_of_task_events_only(self):
        self.rows(True, [sample.automation_row(7)])
        events = sample.task_event(301) + sample.other_event("http", "Http Request", "post", event_id=302)
        self.answers["/automations/7"] = sample.automation_editor(events)
        self.answers["/automations/301/edit?ev=task"] = sample.task_form("2", "calendar_days")
        answer = tool("advbox_list_automations")(automationId="7", archived=True)["automation"]
        valid(AdvboxAutomationDetail, answer)
        self.assertEqual(
            answer["trigger"], {"type": "Concluir tarefa", "when": "Alterar a etapa para", "target": "Etapa fictícia"}
        )
        self.assertEqual(
            [(event["kind"], event.get("delayDays")) for event in answer["events"]], [("task", 2), ("http", None)]
        )
        self.assertEqual(answer["events"][0]["calendar"], "calendar_days")
        # The editor is opened with no body (only the token the session adds); no event form of an http event is read.
        self.assertEqual(self.sent(), [("/automations/7", {})])
        self.assertEqual(
            [call.args[0] for call in self.session.get_html.call_args_list], ["/automations/301/edit?ev=task"]
        )
        self.assertNotIn("exemplo.invalido", json.dumps(answer))

    def test_an_unknown_id_is_not_found_and_nothing_is_opened(self):
        self.rows(False, [])
        with self.assertRaises(ToolError) as caught:
            tool("advbox_list_automations")(automationId="99")
        self.assertIn("not_found", str(caught.exception))
        self.assertEqual(self.sent(), [])


class SettingsTest(ReportCase):
    def test_squads_and_the_archived_lists(self):
        row = [
            '<a href="squads/12/edit">Time ficticio</a>',
            '<li><div class="user-profile"></div></li>' * 2,
            "03/09/2025",
        ]
        self.session.get_json.return_value = samples.settings_payload([row], total=1)
        answer = check_listing(tool("advbox_get_settings")(table="squads", archived=True), "records")
        valid(AdvboxSettingRecord, {"id": answer["records"][0]["id"], "name": answer["records"][0]["name"]})
        self.assertEqual(answer["records"][0]["members"], 2)
        self.assertIn("report=inactive", self.session.get_json.call_args.args[0])
        tool("advbox_get_settings")(table="squads")
        self.assertIn("report=active", self.session.get_json.call_args.args[0])

    def test_archived_is_refused_where_the_table_has_no_archive(self):
        self.session.get_json.reset_mock()
        for table in ("users", "partners", "task_types", "financial", "courts", "systems"):
            with self.assertRaises(ToolError) as caught:
                tool("advbox_get_settings")(table=table, archived=True)
            self.assertIn("invalid_input", str(caught.exception))
        self.session.get_json.assert_not_called()
        self.session.get_html.assert_not_called()


class SurfaceTest(unittest.TestCase):
    def test_both_tools_are_read_only_and_within_the_description_limit(self):
        tools = listed_tools()
        for name in ("advbox_get_report", "advbox_list_automations"):
            self.assertTrue(tools[name].annotations.read_only_hint)
            self.assertLessEqual(len(tools[name].description), 800)
        self.assertIn("never run", tools["advbox_list_automations"].description)
        # Only digits reach the editor route: ``temp`` (which would open a new automation) is refused by the schema.
        self.assertEqual(
            tools["advbox_list_automations"].input_schema["properties"]["automationId"]["anyOf"][0]["pattern"],
            r"^[0-9]+$",
        )
