"""The deadline calculator: generated base calendar, local court calendars and the CPC art. 220 suspension."""

import json
import runpy
import sys
import unittest
from datetime import date

import pytest

from jurisync.connectors.djen import client, deadlines
from jurisync.connectors.djen.deadlines import base_closure, calculate_deadline, easter, in_cpc_220


class BaseCalendar(unittest.TestCase):
    def test_easter_is_computed_for_any_year(self):
        known = {2024: (3, 31), 2025: (4, 20), 2026: (4, 5), 2027: (3, 28), 2028: (4, 16), 2038: (4, 25)}
        for year, (month, day) in known.items():
            self.assertEqual(easter(year), date(year, month, day))

    def test_national_holidays_close_every_court(self):
        for month, day in ((1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (11, 20), (12, 25)):
            self.assertIsNotNone(base_closure(date(2027, month, day), federal=False), (month, day))
        self.assertEqual(base_closure(date(2027, 3, 26), federal=False), "Sexta-feira Santa")
        self.assertIsNone(base_closure(date(2027, 3, 23), federal=False))

    def test_federal_justice_days_of_lei_5010(self):
        closed = [
            date(2027, 2, 8),  # Carnival Monday
            date(2027, 2, 9),  # Carnival Tuesday
            date(2027, 3, 24),  # Holy Wednesday
            date(2027, 3, 25),
            date(2027, 3, 26),
            date(2027, 5, 27),  # Corpus Christi
            date(2027, 8, 11),
            date(2027, 11, 1),
            date(2027, 12, 8),
            date(2026, 12, 21),  # recess
            date(2027, 1, 6),
        ]
        for day in closed:
            self.assertIsNotNone(base_closure(day), day)
        for day in (date(2027, 2, 10), date(2027, 3, 23), date(2027, 1, 7), date(2026, 12, 18)):
            self.assertIsNone(base_closure(day), day)
        # A state court only gets the national layer; its own closures need a local calendar.
        for day in (date(2027, 2, 8), date(2027, 3, 24), date(2027, 5, 27), date(2027, 8, 11), date(2026, 12, 21)):
            self.assertIsNone(base_closure(day, federal=False), day)

    def test_cpc_220_window_is_inclusive(self):
        self.assertFalse(in_cpc_220(date(2026, 12, 19)))
        self.assertTrue(in_cpc_220(date(2026, 12, 20)))
        self.assertTrue(in_cpc_220(date(2027, 1, 20)))
        self.assertFalse(in_cpc_220(date(2027, 1, 21)))


class Deadlines(unittest.TestCase):
    def test_inside_the_local_calendar_the_result_is_unchanged_and_complete(self):
        result = calculate_deadline("2026-10-06", 10, "jfpe-2026-q4")
        self.assertEqual((result["publicationOn"], result["startsOn"]), ("2026-10-07", "2026-10-08"))
        self.assertEqual(result["dueOn"], "2026-10-22")  # 12/10 is not counted
        self.assertEqual(result["calendar"]["id"], "jfpe-2026-q4")
        self.assertTrue(result["calendarComplete"])
        self.assertEqual(result["warnings"], [])
        # The local file adds 30/10 (Dia do Servidor moved by Portaria JFPE 173/2026) to the base layer.
        local = calculate_deadline("2026-10-27", 1, court="JFPE")
        other = calculate_deadline("2026-10-27", 1, court="JFPB")
        self.assertEqual((local["dueOn"], other["dueOn"]), ("2026-10-29", "2026-10-29"))
        self.assertEqual(calculate_deadline("2026-10-27", 2, court="JFPE")["dueOn"], "2026-11-03")
        self.assertEqual(calculate_deadline("2026-10-27", 2, court="JFPB")["dueOn"], "2026-10-30")

    def test_publication_skips_local_closure_weekend_and_national_holiday(self):
        result = calculate_deadline("2026-10-29", 4, court="JFPE")
        self.assertEqual(result["availableOn"], "2026-10-29")
        self.assertEqual(result["publicationOn"], "2026-11-03")
        self.assertEqual(result["startsOn"], "2026-11-04")
        self.assertEqual(result["countedDates"], ["2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"])
        self.assertEqual((result["dueOn"], result["dueOnBr"]), ("2026-11-09", "09/11/2026"))
        self.assertTrue(result["calendarComplete"])

    def test_one_day_term_starts_and_ends_after_holiday_weekend(self):
        result = calculate_deadline("2026-10-08", 1, court="JFPE")
        self.assertEqual(result["publicationOn"], "2026-10-09")
        self.assertEqual((result["startsOn"], result["dueOn"]), ("2026-10-13", "2026-10-13"))
        self.assertEqual(result["countedDates"], ["2026-10-13"])

    def test_term_crossing_the_year_skips_the_suspension(self):
        result = calculate_deadline("2026-12-07", 15, court="JFPE")
        self.assertEqual((result["publicationOn"], result["startsOn"]), ("2026-12-09", "2026-12-10"))  # 08/12 closed
        counted = result["countedDates"]
        self.assertEqual(counted[:7][-1], "2026-12-18")
        self.assertEqual(counted[7], "2027-01-21")
        self.assertFalse(any("2026-12-20" <= day <= "2027-01-20" for day in counted))
        self.assertEqual(result["dueOn"], "2027-02-01")
        self.assertTrue(result["cpc220Suspension"])
        self.assertFalse(result["calendarComplete"])
        self.assertTrue(any("JFPE após 19/12/2026" in warning for warning in result["warnings"]))

    def test_thirty_days_from_today_no_longer_fails(self):
        result = calculate_deadline("2026-11-09", 30, court="JFPE")
        self.assertEqual(result["startsOn"], "2026-11-11")
        self.assertNotIn("2026-11-20", result["countedDates"])
        self.assertNotIn("2026-12-08", result["countedDates"])
        self.assertEqual(result["dueOn"], "2027-01-26")
        self.assertFalse(result["calendarComplete"])

    def test_availability_inside_the_suspension_starts_on_21_january(self):
        recess = calculate_deadline("2026-12-22", 5, court="JFPE")
        self.assertEqual((recess["publicationOn"], recess["startsOn"]), ("2027-01-07", "2027-01-21"))
        self.assertEqual(recess["dueOn"], "2027-01-27")
        late = calculate_deadline("2027-01-19", 5, court="JFPE")
        self.assertEqual((late["publicationOn"], late["startsOn"]), ("2027-01-20", "2027-01-21"))

    def test_carnival_and_holy_week_2027(self):
        carnival = calculate_deadline("2027-02-03", 5, court="JFPE")  # publication 04/02, starts 05/02
        self.assertEqual(
            carnival["countedDates"], ["2027-02-05", "2027-02-10", "2027-02-11", "2027-02-12", "2027-02-15"]
        )
        holy = calculate_deadline("2027-03-19", 5, court="TRF5")  # publication 22/03, starts 23/03
        self.assertEqual(holy["countedDates"], ["2027-03-23", "2027-03-29", "2027-03-30", "2027-03-31", "2027-04-01"])
        state = calculate_deadline("2027-03-19", 5, court="TJPE")
        self.assertEqual(state["dueOn"], "2027-03-30")  # only Good Friday is in the national layer

    def test_court_without_local_calendar_is_computed_and_flagged(self):
        result = calculate_deadline("2026-10-06", 10, court="tjsp")
        self.assertEqual(result["court"], "TJSP")
        self.assertEqual(result["dueOn"], "2026-10-22")
        self.assertEqual(result["calendar"]["id"], "base")
        self.assertEqual(result["localCalendars"], [])
        self.assertFalse(result["calendarComplete"])
        self.assertTrue(any("Feriados locais e suspensões de expediente de TJSP" in w for w in result["warnings"]))
        self.assertTrue(any("não é da Justiça Federal" in w for w in result["warnings"]))

    def test_term_before_local_calendar_coverage_warns_with_start_of_coverage(self):
        result = calculate_deadline("2026-09-18", 2, court="JFPE")
        self.assertEqual(result["publicationOn"], "2026-09-21")
        self.assertEqual(result["countedDates"], ["2026-09-22", "2026-09-23"])
        self.assertEqual(result["calendar"]["id"], "base")
        self.assertFalse(result["calendarComplete"])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("JFPE antes de 25/09/2026", result["warnings"][0])

    def test_deadline_with_uncovered_publication_and_due_date_warns_about_both_gaps(self):
        result = calculate_deadline("2026-09-22", 100, court="JFPE")
        self.assertEqual((result["publicationOn"], result["startsOn"]), ("2026-09-23", "2026-09-24"))
        self.assertEqual(result["dueOn"], "2027-03-29")
        self.assertFalse(result["calendarComplete"])
        (warning,) = result["warnings"]
        self.assertIn("JFPE antes de 25/09/2026 e após 19/12/2026", warning)

    def test_no_court_falls_back_to_jfpe_and_says_so(self):
        result = calculate_deadline("2026-10-06", 10)
        self.assertEqual(result["court"], "JFPE")
        self.assertTrue(result["calendarComplete"])
        self.assertTrue(any("Nenhum tribunal informado" in w for w in result["warnings"]))

    def test_refusals(self):
        for arguments in (("2025-01-01", 5), ("2026-10-06", 0), ("2026-10-06", 5, "nope"), ("06/10/2026", 5)):
            with self.assertRaises(ValueError):
                calculate_deadline(*arguments)
        with self.assertRaises(ValueError):
            calculate_deadline("2026-10-06", 5, court="../x")

    def test_invalid_days_are_rejected(self):
        for days in (True, 1.0, "1", -1, 366):
            with self.subTest(days=days), self.assertRaisesRegex(ValueError, "days must be an integer from 1 to 365"):
                calculate_deadline("2026-10-06", days)

    def test_malformed_calendar_id_is_rejected_even_with_court(self):
        with self.assertRaisesRegex(ValueError, "invalid calendar ID"):
            calculate_deadline("2026-10-06", 5, calendar_id="../jfpe-2026-q4", court="JFPE")

    def test_local_calendar_agrees_with_the_base_layer(self):
        (calendar,) = deadlines.local_calendars("JFPE")
        only_local = [day for day in calendar["_closed"] if base_closure(day) is None]
        self.assertEqual(only_local, [date(2026, 10, 30)])


def test_calendar_id_must_match_the_local_filename(tmp_path, monkeypatch):
    (tmp_path / "jfpe-fixture.json").write_text(json.dumps({"id": "different"}), encoding="utf-8")
    monkeypatch.setattr(deadlines, "CALENDARS", tmp_path)

    with pytest.raises(ValueError, match="court calendar ID mismatch"):
        calculate_deadline("2026-10-06", 1, court="JFPE")


def test_deadline_warning_includes_gap_between_local_calendars(monkeypatch):
    (calendar,) = deadlines.local_calendars("JFPE")
    next_calendar = {
        "id": "jfpe-fixture",
        "coverage_start": "2027-01-25",
        "coverage_end": "2027-02-28",
        "_start": date(2027, 1, 25),
        "_end": date(2027, 2, 28),
        "_closed": set(),
        "sources": [],
    }
    monkeypatch.setattr(deadlines, "local_calendars", lambda _: [calendar, next_calendar])

    result = calculate_deadline("2026-09-22", 100, court="JFPE")

    assert not result["calendarComplete"]
    (warning,) = result["warnings"]
    assert "antes de 25/09/2026 e de 20/12/2026 a 24/01/2027 e após 28/02/2027" in warning


@pytest.mark.parametrize(("days", "exit_code"), [("1", 0), ("0", 1)])
def test_deadline_cli_prints_json_and_sets_exit_code(monkeypatch, capsys, days, exit_code):
    monkeypatch.setattr(sys, "argv", ["deadlines", "--available", "2026-10-08", "--days", days, "--court", "JFPE"])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(deadlines.__file__, run_name="__main__")

    assert exit_info.value.code == exit_code
    result = json.loads(capsys.readouterr().out)
    if exit_code == 0:
        assert result["success"] is True
        assert result["dueOn"] == "2026-10-13"
    else:
        assert result == {"success": False, "error": "days must be an integer from 1 to 365"}


@pytest.mark.parametrize(("available", "days"), [("9999-12-31", "1"), ("9999-12-16", "5")])
def test_deadline_cli_prints_json_when_date_range_is_exhausted(monkeypatch, capsys, available, days):
    monkeypatch.setattr(sys, "argv", ["deadlines", "--available", available, "--days", days, "--court", "JFPE"])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(deadlines.__file__, run_name="__main__")

    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["success"] is False
    assert "31/12/9999" in result["error"]
    assert not captured.err


class SearchPageErrors(unittest.TestCase):
    def test_api_error_with_http_200_passes_the_message_through(self):
        from unittest.mock import patch

        payload = {"status": "error", "message": "Parâmetros inválidos: janela máxima excedida"}
        with patch.object(client, "_read_json", return_value=(payload, 200)) as read:
            with self.assertRaisesRegex(client.DjenError, "API error: Parâmetros inválidos"):
                client.search_page({"nomeParte": "FULANO"})
        self.assertEqual(read.call_count, 1)  # a refusal is not retried

    def test_window_span(self):
        client._check_window("2026-10-01", "2026-10-31", 31)
        with self.assertRaisesRegex(ValueError, "máximo é 31 dias"):
            client._check_window("2026-10-01", "2026-11-01", 31)


if __name__ == "__main__":
    unittest.main()
