"""Offline tests of the ADVBOX parsers and builders added for the customer, lawsuit, settings, agenda and financial reads."""

import unittest

from jurisync.connectors.advbox import parsers, queries
from jurisync.connectors.advbox.parsers import (
    build_create_body,
    build_customer_body,
    build_edit_body,
    build_form_body,
    build_lawsuit_body,
    build_transaction_body,
    customer_overrides,
    lawsuit_overrides,
    money_text,
    money_value,
    parse_activity_details,
    parse_agenda,
    parse_customer_form,
    parse_customer_lawsuits,
    parse_financial_options,
    parse_form,
    parse_last_movement_rows,
    parse_lawsuit_detail,
    parse_lawsuit_history,
    parse_movements,
    parse_settings_table,
    parse_transaction_form,
    settings_path,
    unapplied_fields,
)
from jurisync.core import redaction
from tests.connectors.advbox import samples


class CustomerFormTest(unittest.TestCase):
    def test_the_form_becomes_plain_values(self):
        form = parse_customer_form(samples.customer_form())
        customer = form["customer"]
        self.assertEqual(form["customerId"], samples.CUSTOMER_ID)
        self.assertEqual(
            (customer["name"], customer["personType"], customer["gender"]), ("MARIA FICTICIA", "fisica", "F")
        )
        self.assertEqual((customer["originId"], customer["origin"]), ("22", "CLIENTE ESCRITORIO"))
        self.assertEqual((customer["maritalStatusId"], customer["maritalStatus"]), ("2", "SOLTEIRO(A)"))
        self.assertEqual((customer["birthdate"], customer["registeredAt"]), ("1990-01-02", "2026-12-09T17:12:00"))
        self.assertEqual(customer["country"], "BRASIL")  # the select is filled by script: data-default tells
        self.assertIsNone(customer["email"])
        self.assertIsNone(customer["representative"])
        self.assertEqual([origin["id"] for origin in form["origins"]], ["11", "22"])

    def test_the_create_form_has_no_id(self):
        form = parse_customer_form(samples.customer_form(None))
        self.assertIsNone(form["customerId"])
        self.assertIsNone(form["customer"]["registeredAt"])

    def test_a_representative_is_read_when_there_is_one(self):
        html = samples.customer_form().replace(
            '<input name="rep_name" type="text">', '<input name="rep_name" value="PAI FICTICIO">'
        )
        self.assertEqual(parse_customer_form(html)["customer"]["representative"]["name"], "PAI FICTICIO")


class CustomerBodyTest(unittest.TestCase):
    def test_overrides_are_validated_and_formatted_like_the_screens_masks(self):
        overrides = customer_overrides(
            {
                "name": " Ana Ficticia ",
                "identification": "12345678909",
                "personType": "juridica",
                "birthdate": "1991-03-04",
                "cellphone": "81987654321",
                "phone": "8133334444",
                "postalCode": "50000100",
                "gender": "M",
                "notes": None,
            }
        )
        self.assertEqual(
            overrides,
            {
                "name": "Ana Ficticia",
                "identification": "123.456.789-09",
                "type": "2",
                "birthdate": "04/03/1991",
                "cellphone": "(81) 98765-4321",
                "phone": "(81) 3333-4444",
                "postalcode": "50000-100",
                "gender": "M",
            },
        )
        self.assertEqual(
            customer_overrides({"identification": "11222333000181"})["identification"], "11.222.333/0001-81"
        )

    def test_bad_values_are_refused(self):
        for changes in (
            {"unknown": "x"},
            {"personType": "outra"},
            {"gender": "X"},
            {"identification": "123"},
            {"birthdate": "1991-02-30"},
            {"postalCode": "123"},
            {"name": ""},
            {"originId": "abc"},
            {"name": "x" * 121},
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                customer_overrides(changes)

    def test_the_body_is_the_whole_form_with_only_the_changes_and_without_ui_only_fields(self):
        form = parse_customer_form(samples.customer_form())
        body = build_customer_body(form, {"notes": "novo", "occupation": ""})
        self.assertEqual((body["notes"], body["occupation"], body["name"]), ("novo", "", "MARIA FICTICIA"))
        self.assertEqual(body["_method"], "PUT")
        self.assertNotIn("_token", body)
        self.assertFalse([name for name in body if name.endswith("-fake")])
        self.assertEqual(body["country"], "BRASIL")  # not in the HTML's fields: sent as the screen's script would
        self.assertNotIn("representative", body)  # an unchecked box is not sent

    def test_unapplied_fields_ignore_case_and_masks_but_see_real_differences(self):
        pairs = [["notes", "TEXTO"], ["cellphone", "81987654321"], ["city", "RECIFE"]]
        overrides = {"notes": "texto", "cellphone": "(81) 98765-4321", "city": "Olinda", "country": "BRASIL"}
        self.assertEqual(unapplied_fields(overrides, pairs), ["city"])

    def test_the_customer_lawsuits_table_gives_ids_numbers_and_the_short_date(self):
        found = parse_customer_lawsuits(samples.customer_lawsuits())
        self.assertEqual(
            found,
            [
                {
                    "lawsuitId": samples.LAWSUIT_ID,
                    "actionType": "Previdenciário",
                    "parties": "MARIA FICTICIA",
                    "processNumber": "0000001-00.2026.8.17.0001",
                    "date": "2026-12-09",
                }
            ],
        )
        self.assertEqual(parse_customer_lawsuits(samples.NO_LAWSUITS), [])
        self.assertIsNone(parsers.short_date("hoje"))
        self.assertEqual(parsers.short_date("30 jan. 2025"), "2025-01-30")

    def test_the_masked_identification_keeps_a_cnpj_whole(self):
        self.assertEqual(
            redaction.mask_cpf(parse_customer_form(samples.customer_form())["customer"]["identification"]),
            "123.***.***-09",
        )


class LawsuitFormTest(unittest.TestCase):
    def test_the_form_becomes_plain_values(self):
        detail = parse_lawsuit_detail(samples.lawsuit_form())
        self.assertEqual(detail["lawsuitId"], samples.LAWSUIT_ID)
        self.assertEqual(
            (detail["folder"], detail["protocolNumber"], detail["date"]), ("PASTA FICTICIA", "PROTO-0001", "2026-12-10")
        )
        self.assertEqual((detail["feesExpec"], detail["feesMoney"]), (1500.0, 0.0))
        self.assertEqual((detail["groupId"], detail["group"]), ("98378", "ESCRITORIO"))
        self.assertEqual((detail["stageId"], detail["stage"], detail["subStageId"]), ("1", "Negociação", "7090"))
        self.assertEqual((detail["responsibleId"], detail["responsible"]), ("216759", "CONTROLADORIA"))
        self.assertEqual(detail["customers"], [{"id": samples.CUSTOMER_ID, "name": "MARIA FICTICIA"}])
        self.assertEqual(detail["registeredOn"], "2026-12-09")
        self.assertIsNone(detail["processNumber"])

    def test_a_view_only_form_has_empty_classification_fields(self):
        detail = parse_lawsuit_detail(samples.lawsuit_form(complete=False))
        self.assertEqual((detail["groupId"], detail["stageId"], detail["responsibleId"]), (None, None, None))
        self.assertEqual(detail["folder"], "PASTA FICTICIA")

    def test_overrides_are_validated(self):
        self.assertEqual(
            lawsuit_overrides(
                {
                    "folder": "X",
                    "date": "2026-12-30",
                    "feesExpec": "1500.5",
                    "processNumber": "0000001-00.2026.8.17.0001",
                    "closureDate": "",
                    "notes": None,
                    "groupId": 98378,
                    "actionTypeId": 215158,
                }
            ),
            {
                "folder": "X",
                "date": "30/12/2026",
                "fees_expec": "1.500,50",
                "process_number": "0000001-00.2026.8.17.0001",
                "status_closure": "",
                "groups_id": "98378",
                "type_lawsuits_id": "215158",
            },
        )
        for changes in (
            {"unknown": 1},
            {"groupId": 1},  # the group and the type go together
            {"actionTypeId": 1},
            {"processNumber": "123"},
            {"folder": "x" * 31},
            {"feesExpec": "abc"},
            {"date": "2026-02-30"},
            {"feesPercentage": "1000"},
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                lawsuit_overrides(changes)

    def test_the_body_keeps_every_field_and_repeats_the_party_lists(self):
        form = parse_form(samples.lawsuit_form(), "lawsuit-data")
        body = build_lawsuit_body(form, {"folder": "NOVA"}, {"customer_list[]": ["1", "2"], "steps_id": "3"})
        self.assertEqual((body["folder"], body["steps_id"], body["customer_list[]"]), ("NOVA", "3", ["1", "2"]))
        self.assertEqual((body["_method"], body["fees_expec"], body["users_id"]), ("PUT", "1.500,00", "216759"))
        self.assertNotIn("_token", body)

    def test_the_stage_body_still_changes_only_the_two_stage_fields(self):
        form = parsers.parse_lawsuit_form(samples.lawsuit_form())
        body = parsers.build_lawsuit_stage_body(form, "3", "7091")
        again = build_form_body(form["pairs"], {})
        self.assertEqual({key for key in body if body[key] != again[key]}, {"steps_id", "stages_id"})


class MovementsAndHistoryTest(unittest.TestCase):
    def test_movements_tell_court_from_manual_and_carry_the_manual_id(self):
        movements = parse_movements(samples.MOVEMENTS_HTML)
        self.assertEqual(
            movements,
            [
                {"movementId": None, "date": "2026-12-03", "text": "Juntada de petição fictícia", "origin": "court"},
                {
                    "movementId": "3300001",
                    "date": "2026-12-30",
                    "text": "Reunião com o cliente (texto digitado)",
                    "origin": "manual",
                },
            ],
        )
        self.assertEqual(parse_movements(""), [])

    def test_the_placeholder_of_a_lawsuit_without_movements_is_not_a_movement(self):
        html = '<li class="no_rows movement hidden"><div class="warning-content"><p class="warning">Nenhum andamento</p></div></li>'
        self.assertEqual(parse_movements(html), [])

    def test_the_last_movement_link_is_read_whatever_the_order_of_its_attributes(self):
        row = [
            "[P] Ana",
            "tipo",
            "0000001-00.2026.8.17.0001",
            "01/01/2026",
            '<a title="29/01/2025 - Texto" class="x" href="lawsuits/800001/edit?tab=movements">x</a>',
            "",
        ]
        record = parse_last_movement_rows({"data": [row], "iTotalDisplayRecords": 1})["records"][0]
        self.assertEqual((record["lawsuitId"], record["date"], record["text"]), ("800001", "2025-01-29", "Texto"))

    def test_history_lists_tasks_stage_changes_publications_entries_and_the_registration(self):
        items = parse_lawsuit_history(samples.HISTORY_HTML)
        self.assertEqual(
            [item["kind"] for item in items],
            ["stage", "task", "task", "task", "publication", "transaction", "registered"],
        )
        stage, done, pending, deleted, notice, entry, registered = items
        self.assertEqual(
            (stage["title"], stage["text"], stage["date"]),
            ("Mudança de fase", "Fase alterada para Judicial.", "2026-12-05T10:30:00"),
        )
        self.assertEqual(
            (done["id"], done["title"], done["completed"], done["state"]),
            ("177000001", "ABRIR INTIMAÇÃO", True, "current"),
        )
        self.assertEqual((done["date"], done["createdAt"]), ("2026-12-01", "2026-11-28T09:00:00"))
        self.assertEqual(done["users"], ["Ana Responsavel: Concluiu em 02/12/2026 09:10"])
        self.assertEqual((pending["completed"], pending["id"]), (False, "177000002"))
        self.assertEqual(deleted["state"], "deleted")
        self.assertEqual((notice["title"], notice["id"]), ("TRF5 - 1ª Turma Recursal", "177000009"))
        self.assertIn("Processo: 0000001-00.2026.8.17.0001\nParte: Maria", notice["text"])
        self.assertEqual(entry["id"], "700001")
        self.assertEqual(registered["title"], "Processo cadastrado")

    def test_the_last_movement_is_the_title_of_the_movement_link_and_a_lawsuit_without_one_is_left_out(self):
        row = [
            '<a href="customers/9/edit">[PASTA] Maria Ficticia</a>',
            '<a href="lawsuits/800001/edit" title="Previdenciário">Previdenciário</a>',
            '<a href="lawsuits/800001/edit" title="Ver">0000001-00.2026.8.17.0001</a>',
            "12/09/2024",
            '<a href="lawsuits/800001/edit?tab=movements" title="29/01/2025 - Juntada &amp; despacho"><span>x</span>y</a>',
            "29/01/2025<div>botões</div>",
        ]
        empty = [*row[:4], '<a href="lawsuits/800002/edit?tab=movements" title="N/A">N/A</a>', "N/A"]
        result = parse_last_movement_rows({"data": [row, empty], "iTotalDisplayRecords": 2})
        self.assertEqual((result["total"], result["scanned"]), (2, 2))
        self.assertEqual(
            result["records"],
            [
                {
                    "lawsuitId": "800001",
                    "processNumber": "0000001-00.2026.8.17.0001",
                    "parties": "[PASTA] Maria Ficticia",
                    "actionType": "Previdenciário",
                    "date": "2025-01-29",
                    "text": "Juntada & despacho",
                }
            ],
        )


class SettingsTest(unittest.TestCase):
    def test_a_table_row_gives_its_id_and_fields(self):
        payload = samples.settings_payload(
            [
                [
                    '<a href="stages/7090/edit" class="link">1 - ATENDIMENTO</a>',
                    "1",
                    "Negociação",
                    "01/08/2017<div>botões Encerrar</div>",
                ]
            ],
            total=68,
        )
        table = parse_settings_table(payload, "stages")
        self.assertEqual(table["total"], 68)
        self.assertEqual(
            table["records"],
            [{"id": "7090", "name": "1 - ATENDIMENTO", "order": "1", "stage": "Negociação", "createdAt": "2017-08-01"}],
        )

    def test_users_carry_their_toggles(self):
        user = parse_settings_table(samples.settings_payload([samples.USER_ROW]), "users")["records"][0]
        self.assertEqual(
            (user["id"], user["role"], user["financialAccess"], user["editTasks"]),
            ("137077", "Administrador", "high", False),
        )

    def test_the_query_is_the_screens_datatables_one(self):
        path = settings_path("users", page=2, pageSize=50, search="ana")
        self.assertTrue(path.startswith("/content/users_list?"))
        self.assertIn("iDisplayStart=50", path)
        self.assertIn("sSearch=ana", path)
        self.assertIn("report=active", path)
        with self.assertRaises(ValueError):
            settings_path("nada")

    def test_financial_options_come_from_the_new_entry_form(self):
        options = parse_financial_options(samples.FINANCIAL_PAGE)
        self.assertEqual(options["accounts"][0], {"id": "60866", "name": "ASAAS", "creditCard": False, "asaas": True})
        self.assertTrue(options["accounts"][2]["creditCard"])
        self.assertEqual(options["costCenters"], [{"id": "59253", "name": "ADMINISTRATIVO"}])
        self.assertEqual(options["expenseCategories"], [{"id": "34", "name": "HONORARIOS"}])
        self.assertEqual(options["revenueCategories"], [{"id": "27866", "name": "RECEITA X"}])


class TransactionTest(unittest.TestCase):
    def test_an_entry_is_read_from_its_form(self):
        entry = parse_transaction_form(samples.TRANSACTION_FORM)
        self.assertEqual(entry["transactionId"], samples.TRANSACTION_ID)
        self.assertEqual(
            (entry["entryType"], entry["accountId"], entry["costCenterId"], entry["categoryId"]),
            ("expense", "1343", "59253", "34"),
        )
        self.assertEqual(
            (entry["amount"], entry["dateDue"], entry["datePayment"], entry["competence"]),
            (1250.5, "2027-12-31", None, "2027-12"),
        )
        self.assertEqual(
            (entry["registeredBy"], entry["internalOnly"], entry["chargeEnabled"]), ("Controladoria", False, False)
        )

    def body(self, **overrides):
        form = parse_form(samples.CREATE_TRANSACTION_FORM, "transaction-data")
        options = parse_financial_options(samples.CREATE_TRANSACTION_FORM)
        arguments = {
            "entry_type": "expense",
            "account_id": "1343",
            "cost_center_id": "59253",
            "category_id": "34",
            "amount": "250.5",
            "date_due": "2027-12-31",
            "description": " Honorários fictícios ",
        }
        return build_transaction_body(form, options, **{**arguments, **overrides})

    def test_the_body_is_the_form_filled_without_any_charge(self):
        body = self.body()
        self.assertEqual(
            (body["type"], body["debit_account"], body["categories_expense"], body["categories_revenue"]),
            ("1", "1343", "34", ""),
        )
        self.assertEqual(
            (body["amount"], body["date_due"], body["competence"], body["date_payment"]),
            ("250,50", "31/12/2027", "12/2027", ""),
        )
        self.assertEqual(body["description"], "Honorários fictícios")
        for name in ("enable_ticket", "billing_type", "is_internal", "_token", "file[]"):
            self.assertNotIn(name, body)
        income = self.body(entry_type="income", category_id="27866")
        self.assertEqual(
            (income["type"], income["categories_revenue"], income["categories_expense"]), ("2", "27866", "")
        )

    def test_what_the_tool_must_not_create_is_refused(self):
        cases = (
            {"account_id": "60866"},  # issues charges (Asaas)
            {"account_id": "5005"},  # credit card
            {"account_id": "1"},  # unknown account
            {"category_id": "27866"},  # a revenue category on an expense
            {"cost_center_id": "1"},
            {"department_id": "9"},
            {"lawsuit_id": "5"},  # a lawsuit needs its customer
            {"amount": "0"},
            {"amount": "abc"},
            {"entry_type": "transfer"},
            {"date_due": "31/12/2027"},
            {"date_payment": "31-12-2027"},
        )
        for case in cases:
            with self.subTest(case), self.assertRaises(ValueError):
                self.body(**case)

    def test_money_helpers(self):
        self.assertEqual(money_text("1500"), "1.500,00")
        self.assertEqual(money_text("1234567,8"), "1.234.567,80")
        self.assertEqual(money_value("1.250,50"), 1250.5)
        self.assertIsNone(money_value(""))
        with self.assertRaises(ValueError):
            money_text("1.5.0")


class AgendaTest(unittest.TestCase):
    def test_events_are_compact_and_keep_the_flags_of_each_user(self):
        (event,) = parse_agenda(samples.FULLCALENDAR)
        self.assertEqual(
            (event["postId"], event["status"], event["deadline"], event["start"]),
            ("555", "overdue", "2026-12-31", "2026-12-30T10:00:00"),
        )
        self.assertEqual(
            event["users"],
            [{"id": "216759", "name": "Controladoria", "important": True, "urgent": False, "completedAt": None}],
        )
        self.assertNotIn("title", event)
        self.assertEqual(parse_agenda({"unexpected": "shape"}), [])


class TaskBodiesTest(unittest.TestCase):
    ARGS = {"lawsuitId": "9", "tasksId": "2", "guests": [216759], "date": "30/12/2026"}

    def test_creation_sends_local_flags_agenda_and_the_end(self):
        body = build_create_body(
            **self.ARGS,
            hour="10:00",
            local="Sala 1",
            important=True,
            urgent=True,
            displaySchedule=True,
            endDate="30/12/2026",
            endHour="11:00",
        )
        self.assertEqual((body["local"], body["date_end"], body["hour_end"]), ("Sala 1", "30/12/2026", "11:00"))
        for flag in ("toggle_end", "important", "urgent", "display_schedule"):
            self.assertEqual(body[flag], "1")
        plain = build_create_body(**self.ARGS)
        for flag in ("toggle_end", "important", "urgent", "display_schedule"):
            self.assertNotIn(flag, plain)

    def test_bad_end_values_are_refused(self):
        for extra in (
            {"endHour": "11:00"},  # an end hour needs the end date
            {"endDate": "29/12/2026"},  # before the start
            {"endDate": "31/02/2026"},
            {"endDate": "30/12/2026", "endHour": "25:61x"},
            {"deadline": "31-12-2026"},
        ):
            with self.subTest(extra), self.assertRaises(ValueError):
                build_create_body(**self.ARGS, **extra)

    def test_an_edit_sends_back_the_flags_it_was_given(self):
        form = {
            "editing": "1",
            "createToken": "t",
            "lawsuitId": "9",
            "tasksId": "2",
            "guests": [216759],
            "hasPartner": "0",
            "workflowId": "0",
            "workflowSequence": "1",
            "workflowLimit": "0",
            "date": "30/12/2026",
            "hour": "",
            "deadline": "",
            "dateEnd": "",
            "hourEnd": "",
            "local": "",
            "comments": "x",
            "recurrence": "",
            "repeatOnWeek": "all",
            "flags": {"important": False, "urgent": False, "display_schedule": True},
            "files": [],
        }
        body = build_edit_body(form, flags={"important": True, "urgent": False})
        self.assertEqual((body["important"], body["display_schedule"]), ("1", "1"))
        self.assertNotIn("urgent", body)
        self.assertNotIn("important", build_edit_body(form))


class ActivityDetailsTest(unittest.TestCase):
    def test_an_intimacao_keeps_its_title_and_its_text(self):
        html = """
        <h1 class="task-title" style="margin-top: 30px;">TRF5 - 1ª Turma</h1>
        <div class="task-item"><p class="description">
           Processo: 0000001-00.2026.8.17.0001<br />
<br />
Teor fictício da intimação.<br />Segunda linha
        </p></div>
        <p class="column-label">Processo</p><p class="column-description">0000001-00.2026.8.17.0001</p>
        """
        details = parse_activity_details(html)
        self.assertEqual(details["title"], "TRF5 - 1ª Turma")
        self.assertEqual(
            details["description"], "Processo: 0000001-00.2026.8.17.0001\n\nTeor fictício da intimação.\nSegunda linha"
        )
        self.assertEqual(details["fields"], {"Processo": "0000001-00.2026.8.17.0001"})

    def test_a_task_without_a_text_has_an_empty_description(self):
        self.assertEqual(parse_activity_details('<h1 class="task-title">TAREFA</h1>')["description"], "")


class TableQueryTest(unittest.TestCase):
    def test_customer_filters_reach_the_query(self):
        path = queries.table_path(
            "customers",
            filters={"type": "birthdays_month", "state": "PE", "customer_origin_id": [5, 6], "archive": True},
        )
        for expected in (
            "type=birthdays_month",
            "state=PE",
            "customer_origin_id%5B%5D=5",
            "customer_origin_id%5B%5D=6",
            "archive=1",
        ):
            self.assertIn(expected, path)
        self.assertNotIn("archive", queries.table_path("customers"))

    def test_lawsuit_filters_replace_the_default_phases_and_keep_the_default_preset(self):
        default = queries.table_path("lawsuits")
        self.assertIn("captured=all", default)
        self.assertEqual(default.count("steps_id%5B%5D="), len(queries.DEFAULT_STEPS))
        path = queries.table_path(
            "lawsuits",
            filters={"captured": "no_update_30", "steps_id": [3], "users_id": [7], "customer": "9", "archive": True},
        )
        self.assertIn("captured=no_update_30", path)
        self.assertEqual(path.count("steps_id%5B%5D="), 1)
        self.assertIn("users_id%5B%5D=7", path)
        self.assertIn("customer=9", path)

    def test_bad_filters_are_refused(self):
        for kind, filters in (
            ("customers", {"type": "todos"}),
            ("customers", {"nope": 1}),
            ("lawsuits", {"captured": "ontem"}),
            ("lawsuits", {"users_id": [1, 2]}),  # ADVBOX answers 413 to two responsibles
            ("lawsuits", {"customer": "x1"}),
            ("lawsuits", {"groups_id": ["a"]}),
            ("lawsuits", {"contingency": "ALTA"}),
        ):
            with self.subTest(filters), self.assertRaises(ValueError):
                queries.table_path(kind, filters=filters)

    def test_the_task_list_can_filter_on_each_date_column(self):
        for column in queries.ACTIVITY_DATE_COLUMNS:
            completed = "concluidas" if column == "completed" else "pendentes"
            body = queries.build_activities_body("tok", column=column, completed=completed)
            self.assertIn(f"column={column}", body)
        with self.assertRaises(ValueError):
            queries.build_activities_body("tok", column="created")
        with self.assertRaises(ValueError):
            queries.build_activities_body("tok", column="completed")  # only completed tasks have it


if __name__ == "__main__":
    unittest.main()
