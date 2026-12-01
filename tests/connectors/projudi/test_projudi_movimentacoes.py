"""The Mesa do advogado's "Últimas movimentações" (projudi_list_movimentacoes, TJAM and TJPR): the parser on a page of
the observed shape and the reading page by page. Data is fictitious."""

import unittest
from unittest import mock

from jurisync.connectors.projudi import base, server, tjam
from jurisync.core.responses import BUDGET, compact
from tests.connectors.projudi.fakes import call_tool, serve


def page(rows, total, first, heading="Movimentações ocorridas nos últimos 10 dias"):
    body = "".join(
        f"""<tr class="even">
<td align="center">
\t\t\t{moment}
\t\t</td>
<td align="left" nowrap="nowrap">
<a class="link" href="/projudi/{"processo/recursal/recurso.do" if appeal else "processo.do"}?_tj=abcdef0123456789">
\t\t\t{digits}
\t\t</a>
<br/>
<strong>Parte Ficticia {index}</strong>
</td>
<td>
\t\t\tJuntada de Petição<br/>
\t\t\tPetição juntada pela parte (Ref. 12) em 05/01/2026.
\t\t</td>
</tr>"""
        for index, (moment, digits, appeal) in enumerate(rows)
    )
    last = first + len(rows) - 1
    count = f"{total} registro(s) encontrado(s), exibindo de {first} até {last}" if rows else ""
    empty = "" if rows else '<tr><td colspan="3">Nenhum registro encontrado</td></tr>'
    return f"""<html><body><form name="mesaAdvogadoForm" id="mesaAdvogadoForm" method="post"
action="/projudi/usuario/mesaAdvogado.do?actionType=listaInicio">
<input type="hidden" name="selectedIcon" value="tabUltimasMovimentacoes"/>
<div id="tabprefix4" style="display:block;">
<h4>{heading}</h4>
<div id="navigator"><div class="navLeft">{count}</div></div>
<table cellpadding="0" cellspacing="0" class="resultTable" width="100%">
<thead><tr><th>Data</th><th>Processo/Recurso<br/>Parte</th><th>Movimentação</th></tr></thead>
<tbody>{body}{empty}</tbody></table></div></form></body></html>"""


def rows(start, count):
    return [
        (f"0{n % 9 + 1}/01/2026 10:00:00", f"{n:07d}23202680400{n % 10:02d}"[:20], n % 2 == 1)
        for n in range(start, start + count)
    ]


class ParserTest(unittest.TestCase):
    def test_a_page_of_the_tab(self):
        parsed = tjam.parse_recent_movements(
            page(
                [
                    ("05/01/2026 10:00:00", "00000012320268040001", False),
                    ("04/01/2026 09:00:00", "00000023420268040000", True),
                ],
                2,
                1,
            )
        )
        self.assertEqual((parsed["total"], parsed["first"], parsed["last"]), (2, 1, 2))
        self.assertEqual(parsed["window"], "Movimentações ocorridas nos últimos 10 dias")
        first, second = parsed["rows"]
        self.assertEqual(
            first,
            {
                "dataHora": "05/01/2026 10:00:00",
                "processNumber": "0000001-23.2026.8.04.0001",
                "instance": "1",
                "parte": "Parte Ficticia 0",
                "movimentacao": "Juntada de Petição",
                "complemento": "Petição juntada pela parte (Ref. 12) em 05/01/2026.",
            },
        )
        self.assertEqual((second["processNumber"], second["instance"]), ("0000002-34.2026.8.04.0000", "2"))
        self.assertNotIn("_tj", str(parsed))

    def test_an_empty_tab_and_an_unknown_page(self):
        self.assertEqual(tjam.parse_recent_movements(page([], 0, 1))["rows"], [])
        with self.assertRaises(base.ProjudiParseError):
            tjam.parse_recent_movements("<html><body>Erro geral</body></html>")


class Response:
    def __init__(self, html):
        self.status_code, self.content = 200, html.encode("utf-8")


class ReadingTest(unittest.TestCase):
    def read(self, pages, **options):
        adapter = tjam.TjamAdapter()
        with mock.patch.object(tjam.TjamAdapter, "request", side_effect=[Response(html) for html in pages]) as request:
            result = adapter.list_recent_movements(object(), "tjam-1g", **options)
        return result, request

    def test_pages_are_read_until_the_count(self):
        result, request = self.read([page(rows(1, 20), 25, 1), page(rows(21, 5), 25, 21)])
        self.assertEqual(
            (result["total"], len(result["items"]), result["complete"], result["pages"]), (25, 25, True, 2)
        )
        sent = [call.kwargs["data"] for call in request.call_args_list]
        self.assertEqual([data["pageNumber"] for data in sent], ["1", "2"])
        self.assertEqual({data["selectedIcon"] for data in sent}, {"tabUltimasMovimentacoes"})
        self.assertEqual(request.call_args.args[2:4], ("POST", tjam.RECENT_MOVEMENTS))

    def test_a_page_that_does_not_follow_stops_the_reading(self):
        result, _ = self.read([page(rows(1, 20), 162, 1), page(rows(101, 20), 162, 101)])
        self.assertEqual((len(result["items"]), result["complete"]), (20, False))

    def test_max_pages_leaves_the_rest_for_next(self):
        result, request = self.read([page(rows(1, 20), 162, 1)], max_pages=1)
        self.assertEqual(
            (len(result["items"]), result["complete"], result["pages"], request.call_count), (20, False, 9, 1)
        )
        answer = server.movements_answer(result, 1)
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (20, 162, {"maxPages": 9}))
        self.assertEqual(answer["items"][0]["dataHora"], "2026-01-02T10:00:00")


class ToolTest(unittest.TestCase):
    def setUp(self):
        serve(self)

    def call(self, arguments):
        return call_tool("projudi_list_movimentacoes", arguments)

    def test_the_tool_reads_the_desk_and_fits_the_budget(self):
        desk = mock.Mock(flavor="legacy-keycloak")
        items = [
            {
                "dataHora": "05/01/2026 10:00:00",
                "processNumber": f"{n:07d}-23.2026.8.16.0001",
                "instance": "1",
                "parte": "Parte",
                "movimentacao": "Juntada",
                "complemento": "x" * 800,
            }
            for n in range(150)
        ]
        desk.list_recent_movements.side_effect = lambda *a, **k: {
            "window": "10 dias",
            "total": 150,
            "complete": True,
            "pages": 8,
            "items": list(items),
        }
        with mock.patch.dict(server.ADAPTERS, {"legacy-keycloak": desk}):
            answer = self.call({"portal": "tjpr-projudi-1g", "maxPages": 8}).structured_content
        self.assertLess(len(compact(answer)), BUDGET)
        self.assertEqual((answer["total"], answer["next"]), (150, {"offset": answer["returned"]}))
        self.assertEqual(desk.list_recent_movements.call_args.kwargs, {"max_pages": 8})

    def test_tjgo_has_no_desk(self):
        answer = self.call({"portal": "tjgo-1g"})
        self.assertTrue(answer.is_error)
        self.assertIn("[invalid_input] Projudi: tjgo-1g has no Mesa do advogado", answer.content[0].text)


class DeskArgumentsTest(unittest.TestCase):
    """A desk-list argument on TJGO (no Mesa do advogado) is the agent's input error, named as the tool takes it, and
    nothing is read from the portal."""

    def setUp(self):
        serve(self)

    def test_max_pages_on_tjgo_is_an_input_error(self):
        adapter = mock.Mock()
        with mock.patch.dict(server.ADAPTERS, {"tjgo": adapter}):
            for tool in ("projudi_list_processes", "projudi_list_intimacoes", "projudi_list_audiencias"):
                with self.subTest(tool=tool):
                    answer = call_tool(tool, {"portal": "tjgo-1g", "maxPages": 2})
                    self.assertTrue(answer.is_error)
                    text = answer.content[0].text
                    self.assertIn("[invalid_input] Projudi: maxPages do not apply to tjgo-1g", text)
                    self.assertIn("quem resolve: agente", text)
        adapter.assert_not_called()
        self.assertEqual(adapter.method_calls, [])


if __name__ == "__main__":
    unittest.main()
