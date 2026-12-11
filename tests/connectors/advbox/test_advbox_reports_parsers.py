"""Offline tests of the parsers of the ADVBOX BI answers and of the Flowter screens (invented fragments)."""

import json
import unittest

from jurisync.connectors.advbox.parsers import parse_settings_table, settings_path
from jurisync.connectors.advbox.reports_parsers import (
    parse_automation_editor,
    parse_automation_task_form,
    parse_automations,
    parse_bi,
    parse_bi_line,
    parse_overdue,
    parse_panel,
    parse_productivity,
)
from jurisync.core.errors import PortalError
from tests.connectors.advbox import samples
from tests.connectors.advbox import samples_reports as sample


class PanelAndRankingTest(unittest.TestCase):
    def test_the_panel_counters_are_numbers(self):
        self.assertEqual(parse_panel(sample.panel()), {"pending": 3, "completed": 2, "points": 1250})
        self.assertEqual(parse_panel(json.loads(sample.panel(0, 0, 0)))["points"], 0)

    def test_an_answer_that_is_not_the_counters_is_a_portal_error(self):
        for payload in (
            "<html>login</html>",
            json.dumps({"type": "post"}),
            json.dumps({"pending": "x"}),
            json.dumps({**json.loads(sample.panel()), "reward": "<p>sem total</p>"}),
        ):
            with self.assertRaises(PortalError):
                parse_panel(payload)

    def test_the_ranking_reads_each_user_by_the_title_of_its_figures(self):
        users = parse_productivity(sample.productivity(2))
        self.assertEqual(
            users[0],
            {
                "id": "500",
                "name": "Usuaria Ficticia 0",
                "occupation": "Advogada",
                "points": 1250,
                "resolved": 40,
                "late": 3,
                "involvementPct": 75,
            },
        )
        self.assertEqual([user["id"] for user in users], ["500", "501"])
        self.assertNotIn("Campo novo do ADVBOX", json.dumps(users))

    def test_an_empty_ranking_is_an_empty_list(self):
        self.assertEqual(parse_productivity("<ul></ul>"), [])

    def test_overdue_tasks_are_counted_per_task_type_and_the_end_is_empty(self):
        rows = parse_overdue(sample.overdue_page([("Cobrar pendência fictícia", "2033"), ("Parecer fictício", "965")]))
        self.assertEqual(
            rows, [{"task": "Cobrar pendência fictícia", "overdue": 2033}, {"task": "Parecer fictício", "overdue": 965}]
        )
        self.assertEqual(parse_overdue(sample.overdue_page([])), [])


class BiReportsTest(unittest.TestCase):
    def test_a_lifetime_report_gives_phases_averages_and_groups(self):
        report = parse_bi(sample.LIFETIME)
        self.assertEqual(report["phases"][0], {"label": "Prospecção", "value": 3, "unit": "meses"})
        self.assertEqual([phase["label"] for phase in report["phases"]], ["Prospecção", "Produção", "Rotação completa"])
        self.assertEqual(
            report["averages"],
            [
                {"label": "Média de honorários por processo", "value": 2500.0},
                {"label": "Tempo perdido", "value": "14 meses"},
            ],
        )
        self.assertEqual([group["group"] for group in report["groups"]], ["Previdenciário", "Atendimento"])
        self.assertEqual(
            report["groups"][0],
            {
                "group": "Previdenciário",
                "prospection": "3 meses e 12 dias",
                "production": "menos de 1 dia",
                "execution": "1 mês",
                "cycle": "4 meses e 12 dias",
                "figures": {"MÉDIA DE HONORÁRIOS": 1234.56, "MENSAL": 280.1},
            },
        )

    def test_the_action_type_select_is_not_a_group(self):
        self.assertNotIn("AÇÃO FICTÍCIA", json.dumps(parse_bi(sample.LIFETIME), ensure_ascii=False))

    def test_an_expense_report_has_money_figures_per_group(self):
        report = parse_bi(sample.EXPENSE)
        self.assertEqual(
            report["phases"], [{"label": "Prospecção", "value": 10.5}, {"label": "Custo por ponto", "value": 2.75}]
        )
        self.assertEqual(report["averages"], [{"label": "Custo por processo", "value": 300.0}])
        group = report["groups"][0]
        self.assertEqual((group["group"], group["prospection"], group["production"]), ("Trabalhista", "2 meses", None))
        self.assertEqual(group["figures"], {"CUSTO POR PROCESSO": 100.0, "PESSOAL": 60.0})

    def test_the_line_of_one_action_type(self):
        line = parse_bi_line(sample.LIFETIME_TYPE)
        self.assertEqual((line["prospection"], line["cycle"]), ("3 meses e 12 dias", "4 meses e 12 dias"))
        self.assertEqual(list(line["figures"]), ["MÉDIA DE HONORÁRIOS", "MENSAL"])

    def test_a_page_without_the_known_blocks_is_empty_not_an_error(self):
        self.assertEqual(parse_bi("<div>nada</div>"), {"phases": [], "averages": [], "groups": []})


class AutomationsTest(unittest.TestCase):
    def test_the_list_row_has_id_trigger_state_and_iso_date(self):
        payload = sample.automations_payload([sample.automation_row(7, on=True), sample.automation_row(8)], total=2)
        total, rows = parse_automations(payload)
        self.assertEqual(total, 2)
        self.assertEqual(
            rows[0],
            {
                "id": "7",
                "name": "Automacao ficticia",
                "trigger": "Concluir tarefa",
                "active": True,
                "fires": "Diligência fictícia",
                "createdAt": "2026-12-03",
            },
        )
        self.assertFalse(rows[1]["active"])
        self.assertEqual(parse_automations({"data": []}), (0, []))

    def test_the_editor_gives_the_trigger_and_the_events_in_order_without_the_hidden_template(self):
        events = (
            sample.task_event(301)
            + sample.other_event("condition pause", "Depende da etapa", "pausa até a etapa mudar")
            + sample.other_event(
                "http",
                "Http Request",
                "post https://example.invalid/hook Authorization: Bearer fictional",
                event_id=302,
            )
        )
        editor = parse_automation_editor(sample.automation_editor(events))
        self.assertEqual(editor["name"], "Automacao ficticia")
        self.assertEqual(editor["trigger"], {"when": "Alterar a etapa para", "target": "Etapa fictícia"})
        self.assertEqual(
            editor["events"],
            [
                {
                    "id": "301",
                    "kind": "task",
                    "title": "Enviar tarefa",
                    "text": "Diligência fictícia",
                    "detail": "Para Ana",
                },
                {
                    "id": None,
                    "kind": "condition",
                    "title": "Depende da etapa",
                    "text": "pausa até a etapa mudar",
                    "detail": None,
                },
                {"id": "302", "kind": "http", "title": "Http Request", "text": None, "detail": None},
            ],
        )
        self.assertNotIn("Modelo", json.dumps(editor))

    def test_an_automation_with_no_events_has_an_empty_list(self):
        self.assertEqual(parse_automation_editor(sample.automation_editor())["events"], [])

    def test_the_task_form_gives_the_delay_and_the_calendar_and_nothing_else(self):
        self.assertEqual(parse_automation_task_form(sample.task_form("2", "calendar_days")), (2, "calendar_days"))
        self.assertEqual(parse_automation_task_form(sample.task_form("0", "business_day")), (0, "business_day"))
        self.assertEqual(parse_automation_task_form(""), (None, None))


class SettingsExtensionsTest(unittest.TestCase):
    def test_archived_asks_for_the_inactive_report(self):
        self.assertIn("report=active", settings_path("origins"))
        self.assertIn("report=inactive", settings_path("origins", archived=True))

    def test_the_squads_table_has_ids_and_the_member_count(self):
        row = [
            '<a href="squads/12/edit" class="link popup click-row">Time ficticio</a>',
            "<ul>" + '<li><div class="user-profile"><img class="profile" title="Nome"></div></li>' * 3 + "</ul>",
            '03/09/2025<div class="buttons-list"><a href="squads/12/edit">e</a><a href="squads/12">x</a></div>',
        ]
        records = parse_settings_table(samples.settings_payload([row]), "squads")["records"]
        self.assertEqual(records, [{"id": "12", "name": "Time ficticio", "createdAt": "2025-09-03", "members": 3}])
        self.assertIn("sColumns=name%2Cusers%2Ccreated_at", settings_path("squads"))
