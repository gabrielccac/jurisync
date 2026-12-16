"""Offline tests of the ADVBOX customer, lawsuit, movement, financial and agenda operations against a fake session."""

import json
import os
import unittest
from unittest import mock

from curl_cffi.requests.exceptions import Timeout

from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.connectors.advbox.session import AdvboxSession
from jurisync.core.errors import InputError, NotFound, WritesDisabled
from tests.connectors.advbox import samples
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session

CID, LID = samples.CUSTOMER_ID, samples.LAWSUIT_ID


class FlowCase(unittest.TestCase):
    """A client over a spec'd session whose pages and answers the test lays out."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.pages = {}
        self.answers = {}
        self.posted = []
        self.session.get_html.side_effect = self.get_html
        self.session.post.side_effect = self.post
        self.client = AdvboxClient(session=self.session)

    def get_html(self, path):
        page = self.pages[path]
        if isinstance(page, list):  # successive reads of one page
            return page.pop(0) if len(page) > 1 else page[0]
        if isinstance(page, Exception):
            raise page
        return page

    def post(self, path, params=None):
        self.posted.append((path, params))
        answer = self.answers.get(path, "")
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, list):
            return answer.pop(0) if len(answer) > 1 else answer[0]
        return answer

    READS = ("/filter-movements", "/typesLawsuits/", "/stages/", "/lawsuits/exists/", "/lawsuits/history/")

    def writes(self):
        """The POSTs that change something (the others are reads the app does with POST)."""
        return [item for item in self.posted if not item[0].startswith(self.READS)]


class GetCustomerTest(FlowCase):
    def test_the_customer_comes_with_its_lawsuits_and_its_whole_cpf(self):
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form()
        self.pages[f"/search/lawsuits/{CID}"] = samples.customer_lawsuits()
        result = self.client.get_customer(CID)
        self.assertEqual(result["customer"]["identification"], "123.456.789-09")
        self.assertEqual(result["customer"]["name"], "MARIA FICTICIA")
        self.assertEqual([item["lawsuitId"] for item in result["lawsuits"]], [LID])

    def test_lawsuits_can_be_left_out_and_a_missing_customer_is_not_found(self):
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form()
        self.assertIsNone(self.client.get_customer(CID, with_lawsuits=False)["lawsuits"])
        self.pages["/customers/1/edit"] = RuntimeError("ADVBOX GET /customers/1/edit failed (404)")
        with self.assertRaises(NotFound):
            self.client.get_customer("1")

    def test_a_cnpj_stays_whole(self):
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form(cpf="11.222.333/0001-81")
        self.assertEqual(
            self.client.get_customer(CID, with_lawsuits=False)["customer"]["identification"], "11.222.333/0001-81"
        )


class CreateCustomerTest(FlowCase):
    FIELDS = {"name": "Joana Ficticia", "originId": "22", "identification": samples.CPF}

    def setUp(self):
        super().setUp()
        self.pages["/customers/create"] = samples.customer_form(None)
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form(CID, name="JOANA FICTICIA")
        self.client.list_customers = mock.Mock(return_value={"records": []})
        self.answers["/customers"] = json.dumps({"url": "x", "message": "Cadastrado"})

    def test_a_dry_run_sends_nothing_and_shows_the_whole_cpf(self):
        result = self.client.create_customer(self.FIELDS, dry_run=True)
        self.assertEqual(self.writes(), [])
        self.assertEqual(result["body"]["identification"], "123.456.789-09")
        self.assertEqual((result["body"]["customers_origins_id"], result["body"]["country"]), ("22", "BRASIL"))

    def test_the_new_customer_is_found_by_listing_before_and_after(self):
        self.client.list_customers.side_effect = [
            {"records": []},  # the same CPF: nobody
            {"records": [{"customerId": "5"}]},  # before: another customer of that name
            {"records": [{"customerId": "5"}, {"customerId": CID}]},  # after
        ]
        result = self.client.create_customer(self.FIELDS)
        self.assertEqual((result["created"], result["customerId"]), (True, CID))
        ((path, body),) = self.writes()
        self.assertEqual(
            (path, body["name"], body["identification"], body["type"]),
            ("/customers", "Joana Ficticia", samples.CPF, "1"),
        )
        self.assertNotIn("_method", body)

    def test_the_same_cpf_is_refused_with_the_existing_id(self):
        self.client.list_customers.return_value = {"records": [{"customerId": CID}]}
        with self.assertRaises(InputError) as caught:
            self.client.create_customer(self.FIELDS)
        self.assertEqual(caught.exception.code, "duplicate")
        self.assertIn(CID, str(caught.exception))
        self.assertEqual(self.writes(), [])

    def test_missing_name_or_origin_and_an_unknown_origin_are_refused_before_sending(self):
        for fields in ({"originId": "22"}, {"name": "Ana"}, {"name": "Ana", "originId": "99"}):
            with self.subTest(fields), self.assertRaises(ValueError):
                self.client.create_customer(fields)
        self.assertEqual(self.writes(), [])

    def test_an_answer_that_does_not_lead_to_the_customer_is_unconfirmed(self):
        self.client.list_customers.side_effect = [{"records": []}, {"records": []}, {"records": []}]
        with self.assertRaisesRegex(UnconfirmedWriteError, "did not confirm"):
            self.client.create_customer(self.FIELDS)

    def test_a_lost_answer_is_settled_by_looking_for_the_customer(self):
        self.answers["/customers"] = Timeout("no answer")
        self.client.list_customers.side_effect = [{"records": []}, {"records": []}, {"records": [{"customerId": CID}]}]
        self.assertEqual(self.client.create_customer(self.FIELDS)["customerId"], CID)
        self.assertEqual(len(self.writes()), 1)  # never replayed

    def test_a_refusal_names_the_fields_and_says_nothing_was_saved(self):
        self.answers["/customers"] = RuntimeError(
            'ADVBOX POST /customers failed (422): {"message":"x","errors":{"identification":["Informe um CPF/CNPJ válido"]}}'
        )
        with self.assertRaisesRegex(InputError, "identification: Informe um CPF/CNPJ válido"):
            self.client.create_customer(self.FIELDS)

    def test_the_write_gate_applies_but_not_to_a_dry_run(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            self.client.create_customer(self.FIELDS, dry_run=True)
            with self.assertRaises(WritesDisabled):
                self.client.create_customer(self.FIELDS)
        self.assertEqual(self.writes(), [])


class UpdateCustomerTest(FlowCase):
    def setUp(self):
        super().setUp()
        self.after = samples.customer_form(CID, notes="NOVA NOTA", extra="")
        self.pages[f"/customers/{CID}/edit"] = [samples.customer_form(CID), self.after]
        self.client.list_customers = mock.Mock(return_value={"records": []})
        self.answers[f"/customers/{CID}"] = json.dumps({"message": "Dados atualizados"})

    def test_the_whole_form_goes_back_with_only_the_change_and_is_confirmed_by_reading_it_again(self):
        result = self.client.update_customer(CID, {"notes": "nova nota"})
        ((path, body),) = self.writes()
        self.assertEqual(
            (path, body["_method"], body["notes"], body["name"]),
            (f"/customers/{CID}", "PUT", "nova nota", "MARIA FICTICIA"),
        )
        self.assertEqual(result["changed"], ["notes"])
        self.assertEqual(result["customer"]["notes"], "NOVA NOTA")
        self.assertEqual(result["customer"]["identification"], "123.456.789-09")

    def test_a_form_that_reads_back_unchanged_is_not_confirmed(self):
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form(CID)  # still the old note
        with self.assertRaisesRegex(UnconfirmedWriteError, "NOT confirmed"):
            self.client.update_customer(CID, {"notes": "nova nota"})

    def test_a_cpf_of_another_customer_is_refused(self):
        self.client.list_customers.return_value = {"records": [{"customerId": "77"}]}
        self.pages["/customers/77/edit"] = samples.customer_form("77", name="OUTRA PESSOA")
        with self.assertRaises(InputError) as caught:
            self.client.update_customer(CID, {"identification": samples.CPF})
        self.assertEqual(caught.exception.code, "duplicate")
        self.assertEqual(self.writes(), [])

    def test_nothing_to_change_and_dry_run(self):
        with self.assertRaisesRegex(ValueError, "nothing to change"):
            self.client.update_customer(CID, {"notes": None})
        preview = self.client.update_customer(CID, {"notes": "x"}, dry_run=True)
        self.assertEqual((preview["dryRun"], preview["fields"]), (True, ["notes"]))
        self.assertEqual(self.writes(), [])

    def test_a_lost_answer_and_an_unreadable_form_are_unconfirmed(self):
        self.answers[f"/customers/{CID}"] = Timeout("no answer")
        self.pages[f"/customers/{CID}/edit"] = [samples.customer_form(CID), RuntimeError("ADVBOX GET failed (500)")]
        with self.assertRaisesRegex(UnconfirmedWriteError, "NOT confirmed"):
            self.client.update_customer(CID, {"notes": "x"})


class LawsuitReadAndUpdateTest(FlowCase):
    def setUp(self):
        super().setUp()
        self.pages[f"/lawsuits/{LID}/edit"] = samples.lawsuit_form()
        self.answers[f"/lawsuits/{LID}"] = json.dumps({"url": f"lawsuits/{LID}/edit"})

    def test_get_lawsuit_reads_the_form_and_a_view_only_form_has_fewer_fields(self):
        self.assertEqual(self.client.get_lawsuit(LID)["folder"], "PASTA FICTICIA")
        self.pages[f"/lawsuits/{LID}/edit"] = samples.lawsuit_form(complete=False)
        self.assertIsNone(self.client.get_lawsuit(LID)["groupId"])
        self.pages["/lawsuits/9/edit"] = RuntimeError("ADVBOX GET /lawsuits/9/edit failed (404)")
        with self.assertRaises(NotFound):
            self.client.get_lawsuit("9")

    def test_update_sends_the_whole_form_and_confirms_by_reading_it_again(self):
        self.pages[f"/lawsuits/{LID}/edit"] = [
            samples.lawsuit_form(),
            samples.lawsuit_form(folder="NOVA PASTA", fees="2.000,00"),
        ]
        result = self.client.update_lawsuit(LID, {"folder": "NOVA PASTA", "feesExpec": "2000"})
        ((path, body),) = self.writes()
        self.assertEqual(
            (path, body["_method"], body["folder"], body["fees_expec"]),
            (f"/lawsuits/{LID}", "PUT", "NOVA PASTA", "2.000,00"),
        )
        self.assertEqual((body["steps_id"], body["stages_id"], body["users_id"]), ("1", "7090", "216759"))
        self.assertEqual(result["changed"], ["feesExpec", "folder"])
        self.assertEqual(result["lawsuit"]["feesExpec"], 2000.0)

    def test_an_edit_the_form_does_not_show_is_not_confirmed(self):
        with self.assertRaisesRegex(UnconfirmedWriteError, "NOT confirmed"):
            self.client.update_lawsuit(LID, {"folder": "NOVA PASTA"})

    def test_a_view_only_form_is_refused_because_saving_it_would_blank_fields(self):
        self.pages[f"/lawsuits/{LID}/edit"] = samples.lawsuit_form(complete=False)
        with self.assertRaises(InputError):
            self.client.update_lawsuit(LID, {"folder": "X"})
        self.assertEqual(self.writes(), [])

    def test_a_new_cnj_that_exists_is_refused_and_the_group_and_type_are_checked(self):
        self.answers["/lawsuits/exists/0000001-00.2026.8.17.0001"] = "<a>Ver dados</a>"
        with self.assertRaises(InputError) as caught:
            self.client.update_lawsuit(LID, {"processNumber": "0000001-00.2026.8.17.0001"})
        self.assertEqual(caught.exception.code, "duplicate")
        self.answers["/typesLawsuits/98377"] = json.dumps([{"id": 1, "type": "A", "is_active": 1}])
        with self.assertRaisesRegex(InputError, "does not belong"):
            self.client.update_lawsuit(LID, {"groupId": 98377, "actionTypeId": 2})
        self.assertEqual(self.writes(), [])

    def test_dry_run_sends_nothing(self):
        self.assertEqual(self.client.update_lawsuit(LID, {"notes": "x"}, dry_run=True)["fields"], ["notes"])
        self.assertEqual(self.writes(), [])


class CreateLawsuitTest(FlowCase):
    FIELDS = {"groupId": 98378, "actionTypeId": 215158, "folder": "PASTA NOVA", "feesExpec": "1500"}

    def setUp(self):
        super().setUp()
        self.pages[f"/lawsuits/create?id={CID}"] = samples.lawsuit_form(None)
        self.pages[f"/lawsuits/{LID}/edit"] = samples.lawsuit_form(folder="PASTA NOVA")
        self.pages[f"/search/lawsuits/{CID}"] = [samples.NO_LAWSUITS, samples.customer_lawsuits()]
        self.answers["/typesLawsuits/98378"] = json.dumps([{"id": 215158, "type": "INTERNO", "is_active": 1}])
        self.answers["/stages/1"] = json.dumps(
            [{"id": 7090, "stage": "1 - ATENDIMENTO", "is_active": 1, "workflows_id": None}]
        )
        self.answers["/lawsuits"] = json.dumps({"url": f"lawsuits/{LID}/edit", "message": "ok"})

    def create(self, **options):
        return self.client.create_lawsuit(self.FIELDS, [int(CID)], stage_id=1, sub_stage_id=7090, **options)

    def test_the_body_is_the_create_form_with_parties_and_stage_and_the_new_lawsuit_is_read_back(self):
        result = self.create()
        ((path, body),) = self.writes()
        self.assertEqual(path, "/lawsuits")
        self.assertEqual((body["customer_list[]"], body["contrary_list[]"]), ([CID], []))
        self.assertEqual(
            (body["groups_id"], body["type_lawsuits_id"], body["steps_id"], body["stages_id"]),
            ("98378", "215158", "1", "7090"),
        )
        self.assertEqual((body["folder"], body["fees_expec"], body["users_id"]), ("PASTA NOVA", "1.500,00", "216759"))
        self.assertNotIn("_method", body)
        self.assertEqual((result["created"], result["lawsuit"]["lawsuitId"]), (True, LID))

    def test_a_dry_run_validates_and_sends_nothing(self):
        self.assertTrue(self.create(dry_run=True)["dryRun"])
        self.assertEqual(self.writes(), [])

    def test_a_sub_stage_that_starts_a_workflow_is_refused_because_it_would_create_tasks(self):
        self.answers["/stages/1"] = json.dumps([{"id": 7090, "stage": "x", "is_active": 1, "workflows_id": 12}])
        with self.assertRaisesRegex(InputError, "workflow"):
            self.create()
        self.assertEqual(self.writes(), [])

    def test_unknown_classification_and_stage_ids_are_refused(self):
        cases = (
            ({**self.FIELDS, "groupId": 5}, 1, 7090, "unknown action group"),
            ({**self.FIELDS, "actionTypeId": 9}, 1, 7090, "does not belong"),
            (self.FIELDS, 5, 7090, "unknown stage"),
            (self.FIELDS, 1, 1, "unknown sub-stage"),
        )
        for fields, stage, sub_stage, message in cases:
            with self.subTest(message), self.assertRaisesRegex(InputError, message):
                self.client.create_lawsuit(fields, [int(CID)], stage_id=stage, sub_stage_id=sub_stage)
        self.assertEqual(self.writes(), [])

    def test_a_cnj_that_already_exists_is_refused(self):
        self.answers["/lawsuits/exists/0000001-00.2026.8.17.0001"] = "<a>Ver dados</a>"
        with self.assertRaises(InputError) as caught:
            self.client.create_lawsuit(
                {**self.FIELDS, "processNumber": "0000001-00.2026.8.17.0001"}, [int(CID)], stage_id=1, sub_stage_id=7090
            )
        self.assertEqual(caught.exception.code, "duplicate")
        self.assertEqual(self.writes(), [])

    def test_group_and_type_and_a_party_are_required(self):
        with self.assertRaises(ValueError):
            self.client.create_lawsuit({"folder": "X"}, [int(CID)], stage_id=1, sub_stage_id=7090)
        with self.assertRaises(ValueError):
            self.client.create_lawsuit(self.FIELDS, [], stage_id=1, sub_stage_id=7090)

    def test_a_lost_answer_finds_the_lawsuit_among_the_customers_new_ones(self):
        self.answers["/lawsuits"] = Timeout("no answer")
        self.assertEqual(self.create()["lawsuit"]["lawsuitId"], LID)
        self.assertEqual(len(self.writes()), 1)

    def test_an_answer_that_leads_nowhere_is_unconfirmed(self):
        self.answers["/lawsuits"] = Timeout("no answer")
        self.pages[f"/search/lawsuits/{CID}"] = samples.NO_LAWSUITS
        with self.assertRaisesRegex(UnconfirmedWriteError, "did not confirm"):
            self.create()


class MovementTest(FlowCase):
    def setUp(self):
        super().setUp()
        self.client.list_movements = mock.Mock(side_effect=self.listed)
        self.manual = []
        self.answers["/movements"] = json.dumps({"url": "x", "message": "Andamento cadastrado com sucesso."})

    def listed(self, lawsuit_id, origin=None):
        court = {"movementId": None, "date": "2026-12-03", "text": "Juntada", "origin": "court"}
        items = [court, *self.manual]
        return [item for item in items if origin in (None, item["origin"])]

    def test_a_new_movement_is_confirmed_by_listing_and_carries_its_id(self):
        def post(path, params):
            self.manual.append(
                {
                    "movementId": "42",
                    "date": params["date"] and "2026-12-30",
                    "text": params["movement"],
                    "origin": "manual",
                }
            )
            return "{}"

        self.session.post.side_effect = lambda path, params=None: (
            self.posted.append((path, params)),
            post(path, params),
        )[1]
        result = self.client.create_movement(LID, "2026-12-30", "Reunião com o cliente fictício")
        ((path, body),) = self.writes()
        self.assertEqual((path, body["date"], body["lawsuit_id"]), ("/movements", "30/12/2026", LID))
        self.assertEqual((result["created"], result["movement"]["movementId"]), (True, "42"))

    def test_the_same_text_on_the_same_day_is_returned_not_created_again(self):
        self.manual.append(
            {"movementId": "42", "date": "2026-12-30", "text": "Reunião com o cliente fictício", "origin": "manual"}
        )
        result = self.client.create_movement(LID, "2026-12-30", "Reunião com o cliente fictício")
        self.assertEqual((result["created"], result["duplicate"]), (False, True))
        self.assertEqual(self.writes(), [])

    def test_a_text_with_line_breaks_is_recognised_in_the_listing_that_collapses_white_space(self):
        """The movement is sent as typed; ADVBOX lists it with its white space collapsed: it must still be found."""

        def post(path, params=None):
            self.posted.append((path, params))
            self.manual.append(
                {
                    "movementId": "42",
                    "date": "2026-12-30",
                    "text": " ".join(params["movement"].split()),
                    "origin": "manual",
                }
            )
            return "{}"

        self.session.post.side_effect = post
        text = "Primeira linha do andamento" + chr(10) * 2 + "segunda  linha"
        result = self.client.create_movement(LID, "2026-12-30", text)
        self.assertEqual(self.writes()[0][1]["movement"], text)
        self.assertEqual(result["movement"]["movementId"], "42")
        again = self.client.create_movement(LID, "2026-12-30", text)  # the same text again is a duplicate
        self.assertTrue(again["duplicate"])
        self.assertEqual(len(self.writes()), 1)

    def test_a_movement_that_never_shows_up_is_unconfirmed_and_never_replayed(self):
        self.answers["/movements"] = Timeout("no answer")
        with self.assertRaisesRegex(UnconfirmedWriteError, "did not confirm"):
            self.client.create_movement(LID, "2026-12-30", "Reunião com o cliente fictício")
        self.assertEqual(len(self.writes()), 1)

    def test_short_texts_and_missing_dates_are_refused(self):
        with self.assertRaises(ValueError):
            self.client.create_movement(LID, "2026-12-30", "curto")
        with self.assertRaises(ValueError):
            self.client.create_movement(LID, "", "texto suficientemente longo")
        with self.assertRaises(ValueError):
            self.client.create_movement(LID, "2026-02-30", "texto suficientemente longo")

    def test_a_dry_run_sends_nothing(self):
        result = self.client.create_movement(LID, "2026-12-30", "Reunião com o cliente fictício", dry_run=True)
        self.assertEqual((result["dryRun"], result["manualMovements"]), (True, 0))
        self.assertEqual(self.writes(), [])

    def test_only_a_manual_movement_of_that_lawsuit_can_be_deleted_and_it_is_confirmed_by_listing(self):
        self.manual.append({"movementId": "42", "date": "2026-12-30", "text": "x", "origin": "manual"})
        with self.assertRaises(NotFound):
            self.client.delete_movement(LID, "7")  # not one of this lawsuit's manual movements
        self.assertEqual(self.client.delete_movement(LID, "42", dry_run=True)["movement"]["movementId"], "42")
        self.session.delete.side_effect = lambda path: self.manual.clear()
        result = self.client.delete_movement(LID, "42")
        self.session.delete.assert_called_once_with("/movements/42")
        self.assertEqual((result["deleted"], result["confirmedBy"]), (True, "listed again"))

    def test_a_deletion_that_leaves_the_movement_listed_is_not_confirmed(self):
        self.manual.append({"movementId": "42", "date": "2026-12-30", "text": "x", "origin": "manual"})
        with self.assertRaisesRegex(UnconfirmedWriteError, "still listed"):
            self.client.delete_movement(LID, "42")

    def test_a_failed_deletion_says_it_was_not_deleted(self):
        self.manual.append({"movementId": "42", "date": "2026-12-30", "text": "x", "origin": "manual"})
        self.session.delete.side_effect = RuntimeError("ADVBOX DELETE /movements/42 failed (402)")
        with self.assertRaisesRegex(RuntimeError, "not deleted"):
            self.client.delete_movement(LID, "42")


class SessionDeleteTest(unittest.TestCase):
    def test_only_a_movement_can_be_deleted_and_the_request_carries_the_csrf_header(self):
        session = AdvboxSession()
        self.addCleanup(session.close)
        sent = []
        with (
            mock.patch.dict(os.environ, WRITE_ENV),
            mock.patch.object(AdvboxSession, "using", lambda self, handler: handler(self)),
            mock.patch.object(AdvboxSession, "csrf_token", return_value="tok"),
            mock.patch.object(
                AdvboxSession,
                "_send",
                lambda self, method, url, **kwargs: (
                    sent.append((method, url, kwargs)) or mock.Mock(status_code=200, text="200", headers={})
                ),
            ),
        ):
            for path in ("/customers/1", "/lawsuits/1", "/transactions/1", "/movements/x", "/movements/1/extra"):
                with self.subTest(path), self.assertRaises(ValueError):
                    session.delete(path)
            self.assertEqual(sent, [])
            self.assertEqual(session.delete("/movements/42"), "200")
        method, url, kwargs = sent[0]
        self.assertEqual(
            (method, url.endswith("/movements/42"), kwargs["headers"]["X-CSRF-TOKEN"]), ("DELETE", True, "tok")
        )

    def test_an_archive_takes_one_of_two_fixed_actions_and_nothing_else(self):
        session = AdvboxSession()
        self.addCleanup(session.close)
        sent = []
        with (
            mock.patch.dict(os.environ, WRITE_ENV),
            mock.patch.object(AdvboxSession, "using", lambda self, handler: handler(self)),
            mock.patch.object(AdvboxSession, "csrf_token", return_value="tok"),
            mock.patch.object(
                AdvboxSession,
                "_send",
                lambda self, method, url, **kwargs: (
                    sent.append((method, url, kwargs)) or mock.Mock(status_code=200, text="{}", headers={})
                ),
            ),
        ):
            # Any other value restores the record in ADVBOX, so a value outside the two never leaves the connector.
            for path, params in (
                ("/customers/1", None),
                ("/customers/1", {}),
                ("/customers/1", {"action": ""}),
                ("/customers/1", {"action": "excluir"}),
                ("/customers/1", {"action": "ARQUIVAR"}),
                ("/lawsuits/1", {"action": "arquivar", "x": "1"}),
                ("/lawsuits/1/edit", {"action": "arquivar"}),
                ("/transactions/1", {"action": "arquivar"}),
                ("/movements/1", {"action": "arquivar"}),
            ):
                with self.subTest(path=path, params=params), self.assertRaises(ValueError):
                    session.delete(path, params)
            self.assertEqual(sent, [])
            for path in ("/customers/1", "/lawsuits/2", "/workflows/3", "/documents/4"):
                for action in ("arquivar", "desarquivar"):
                    self.assertEqual(session.delete(path, {"action": action}), "{}")
        self.assertEqual(len(sent), 8)
        self.assertEqual({kwargs["data"] for _, _, kwargs in sent}, {"action=arquivar", "action=desarquivar"})

    def test_a_delete_needs_the_write_grant(self):
        session = AdvboxSession()
        self.addCleanup(session.close)
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}), self.assertRaises(WritesDisabled):
            session.delete("/movements/42")


class TransactionFlowTest(FlowCase):
    ARGS = {
        "entry_type": "expense",
        "account_id": "1343",
        "cost_center_id": "59253",
        "category_id": "34",
        "amount": "0.01",
        "date_due": "2027-12-31",
        "description": "Lançamento fictício",
    }

    def setUp(self):
        super().setUp()
        self.pages["/transactions/create"] = samples.CREATE_TRANSACTION_FORM
        self.pages[f"/transactions/{samples.TRANSACTION_ID}/edit"] = samples.TRANSACTION_FORM
        self.answers["/transactions"] = json.dumps(
            {"url": f"transactions/{samples.TRANSACTION_ID}/edit", "message": "ok"}
        )

    def test_the_entry_is_created_and_read_back(self):
        result = self.client.create_transaction(**self.ARGS)
        ((path, body),) = self.writes()
        self.assertEqual(
            (path, body["type"], body["amount"], body["competence"]), ("/transactions", "1", "0,01", "12/2027")
        )
        self.assertNotIn("enable_ticket", body)
        self.assertEqual((result["created"], result["transaction"]["transactionId"]), (True, samples.TRANSACTION_ID))
        self.assertNotIn("pairs", result["transaction"])

    def test_a_dry_run_sends_nothing(self):
        self.assertEqual(self.client.create_transaction(**self.ARGS, dry_run=True)["amount"], "0,01")
        self.assertEqual(self.writes(), [])

    def test_a_payment_in_the_future_and_an_account_without_flags_are_refused(self):
        with self.assertRaisesRegex(ValueError, "future"):
            self.client.create_transaction(**self.ARGS, date_payment="2999-01-01", dry_run=True)
        self.pages["/transactions/create"] = samples.CREATE_TRANSACTION_FORM.replace(
            ' data-creditcard="false" data-cycle="" data-due="" data-asaas="false">DINHEIRO', ">DINHEIRO"
        )
        with self.assertRaisesRegex(
            ValueError, "issues charges"
        ):  # flags not stated: treated as an account that charges
            self.client.create_transaction(**self.ARGS, dry_run=True)

    def test_a_charging_account_is_refused_before_anything_is_sent(self):
        with self.assertRaisesRegex(ValueError, "issues charges"):
            self.client.create_transaction(**{**self.ARGS, "account_id": "60866"})
        self.assertEqual(self.writes(), [])

    def test_no_permission_is_said_plainly(self):
        self.answers["/transactions"] = RuntimeError("ADVBOX POST /transactions failed (402): {}")
        with self.assertRaisesRegex(RuntimeError, "no permission"):
            self.client.create_transaction(**self.ARGS)

    def test_an_answer_without_the_new_id_is_unconfirmed(self):
        self.answers["/transactions"] = json.dumps({"message": "ok"})
        with self.assertRaisesRegex(UnconfirmedWriteError, "did not confirm"):
            self.client.create_transaction(**self.ARGS)

    def test_reading_an_entry_the_user_cannot_open_says_it_may_be_the_permission(self):
        self.pages["/transactions/9/edit"] = RuntimeError("ADVBOX GET /transactions/9/edit failed (404)")
        with self.assertRaises(NotFound) as caught:
            self.client.get_transaction("9")
        self.assertIn("permissão financeira", caught.exception.next_step)
        self.assertEqual(self.client.get_transaction(samples.TRANSACTION_ID)["amount"], 1250.5)


class SettingsAndAgendaTest(FlowCase):
    def test_a_table_is_one_datatables_read(self):
        self.session.get_json.return_value = samples.settings_payload([samples.USER_ROW], total=75)
        result = self.client.get_settings("users", pageSize=1)
        self.assertEqual((result["total"], result["records"][0]["id"]), (75, "137077"))
        self.assertTrue(self.session.get_json.call_args.args[0].startswith("/content/users_list?"))

    def test_the_form_lists_come_from_their_forms(self):
        self.pages["/transactions/create"] = samples.CREATE_TRANSACTION_FORM
        self.assertEqual(len(self.client.get_settings("financial")["accounts"]), 3)
        self.pages["/lawsuits/create"] = samples.lawsuit_form(None)
        self.assertEqual(self.client.get_settings("courts")["records"], [{"id": "38", "name": "TRF5"}])
        self.assertEqual(self.client.get_settings("systems")["total"], 1)

    def test_task_types_have_their_ids_from_the_filter_and_their_points_from_the_table(self):
        self.client._task_filters = {
            "taskTypes": [{"id": "9", "label": "LIGAR PARA CLIENTE"}, {"id": "8", "label": "OUTRA"}]
        }
        self.session.get_json.return_value = samples.settings_payload(
            [["LIGAR PARA CLIENTE", "5", "01/12/2026", "Todas", "01/01/2020", ""]], total=1
        )
        result = self.client.get_settings("task_types", search="ligar")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["records"][0]["id"], "9")
        self.assertEqual(result["records"][0]["reward"], 5)

    def test_the_agenda_asks_for_its_window_and_counts_the_overdue(self):
        self.session.get_data.side_effect = lambda path: (
            samples.FULLCALENDAR if path.startswith("/fullcalendar") else {"count": 3}
        )
        result = self.client.list_agenda(
            "2026-12-30", "2026-12-31", user=216759, column="date_deadline", include_overdue=True
        )
        path = self.session.get_data.call_args_list[0].args[0]
        for part in ("start=2026-12-30", "end=2026-12-31", "user=216759", "column=date_deadline", "completed=0"):
            self.assertIn(part, path)
        self.assertEqual((len(result["events"]), result["overdueCount"]), (1, 3))

    def test_a_bad_window_is_refused(self):
        for start, end in (("2026-12-31", "2026-12-30"), ("2026-01-01", "2026-12-31"), ("2026-13-01", "2026-12-31")):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.client.list_agenda(start, end)
        with self.assertRaises(ValueError):
            self.client.list_agenda("2026-12-30", "2026-12-31", column="created_at")


class TaskFlagsTest(FlowCase):
    def test_the_users_own_toggles_on_the_listing_row_are_used(self):
        self.assertEqual(
            self.client.task_flags("555", [1], "30/12/2026", {"important": True, "urgent": False}),
            {"important": True, "urgent": False},
        )
        self.session.get_data.assert_not_called()

    def test_without_toggles_on_the_row_the_agenda_of_the_day_tells(self):
        self.session.get_data.return_value = samples.FULLCALENDAR
        with mock.patch.object(self.client, "account_id", return_value=216759):
            flags = self.client.task_flags("555", [216759], "30/12/2026", {"important": None, "urgent": None})
        self.assertEqual(flags, {"important": True, "urgent": False})
        self.assertIn("start=2026-12-30", self.session.get_data.call_args.args[0])

    def test_a_task_of_another_member_is_found_in_that_members_agenda(self):
        self.session.get_data.side_effect = lambda path: samples.FULLCALENDAR if "user=7" in path else []
        with mock.patch.object(self.client, "account_id", return_value=1):
            flags = self.client.task_flags("555", [1, 7], "30/12/2026", None)
        self.assertEqual(flags, {"important": True, "urgent": False})
        self.assertEqual(self.session.get_data.call_count, 2)

    def test_a_task_missing_from_the_agenda_gives_none_so_the_edit_is_refused(self):
        self.session.get_data.return_value = []
        self.assertIsNone(self.client.task_flags("555", [1], "30/12/2026", None))
        self.assertIsNone(self.client.task_flags("555", [1], "", None))


if __name__ == "__main__":
    unittest.main()
