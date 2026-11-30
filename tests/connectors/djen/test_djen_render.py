"""Agent views of DJEN results (lines, summary, checks), without network requests."""

import unittest
from datetime import date
from unittest import mock

from jurisync.connectors.djen import render
from jurisync.connectors.djen import server as djen_server


def tool(name):
    """The function behind a DJEN tool, called directly."""
    return djen_server.create_server()._tool_manager.get_tool(name).fn


def raw(n, tipo="Intimação", texto="", processo="0011664-61.2026.4.05.8303"):
    return {
        "id": n,
        "hash": f"H{n}",
        "numeroprocessocommascara": processo,
        "numero_processo": processo.replace("-", "").replace(".", ""),
        "siglaTribunal": "TRF5",
        "nomeOrgao": "38ª Vara Federal PE",
        "tipoDocumento": tipo,
        "data_disponibilizacao": "2026-10-28",
        "texto": texto,
        "link": "https://pje1g.trf5.jus.br/x",
        "destinatarios": [{"nome": f"PARTE {n}", "polo": "A"}],
        "destinatarioadvogados": [{"advogado": {"nome": "ADV", "numero_oab": "14663", "uf_oab": "PB"}}],
    }


HEADER = "PODER JUDICIÁRIO JUSTIÇA FEDERAL DA 5ª REGIÃO PROCESSO: 0011664 POLO PASSIVO: INSTITUTO NACIONAL DO SEGURO SOCIAL - INSS "
PAGE = [
    raw(
        1,
        texto=HEADER + "De ordem do(a) MM Juiz(a), ficam as partes intimadas para se manifestarem sobre o(s) laudo(s).",
    ),
    raw(
        2,
        texto=HEADER + "De ordem do(a) MM Juiz(a), ficam as partes intimadas para se manifestarem sobre o(s) laudo(s).",
    ),
    raw(3, texto="ATO ORDINATÓRIO (Intimação da perícia) Data da perícia: 27/11/2026 Horário da perícia: 14:10 laudo"),
    raw(4, "Sentença", "Relatório longo. Ante o exposto, julgo PROCEDENTE o pedido."),
    raw(5, "Sentença", "Documento protegido por sigilo - Para visualizá-lo, acesse os autos digitais."),
    raw(6, texto="Ficam as partes intimadas do cancelamento da perícia."),
    raw(7, texto="Texto sem nenhum marcador conhecido."),
]


def compact(items):
    from jurisync.connectors.djen.documents import resolve_portal
    from jurisync.connectors.djen.normalize import compact_item, normalize_item

    out = []
    for r in items:
        item = normalize_item(r)
        item["portal"] = resolve_portal(item)
        out.append(compact_item(item, 0))
    return out


class RenderChecks(unittest.TestCase):
    def setUp(self):
        self.items = compact(PAGE)

    def test_categories_follow_the_text(self):
        cats = [render.categoria(i) for i in self.items]
        self.assertEqual(cats, ["laudo", "laudo", "pericia", "sentenca", "sigilo", "pericia_cancelada", "outro"])

    def test_nucleo_skips_header_and_filler_and_finds_the_ruling(self):
        self.assertTrue(render.nucleo(self.items[0]).startswith("Ficam as partes intimadas para se manifestarem"))
        self.assertTrue(render.nucleo(self.items[2]).startswith("perícia 27/11/2026 14:10 · "))
        self.assertTrue(render.nucleo(self.items[3]).startswith("Ante o exposto, julgo PROCEDENTE"))

    def test_nucleo_puts_the_deadline_first(self):
        item = compact(
            [raw(9, texto="Fica a parte autora intimada para, no prazo de 10 (dez) dias, emendar a inicial.")]
        )[0]
        self.assertTrue(render.nucleo(item).startswith("prazo citado 10 dias · "))

    def test_cancelled_items_are_flagged(self):
        item = compact([raw(9, texto="Ficam intimadas.")])[0]
        item["ativo"], item["data_cancelamento"] = False, "2026-10-29"
        self.assertIn("[CANCELADA 2026-10-29] 0011664", render.lines([item]))

    def test_lines_print_shared_values_once(self):
        text = render.lines(self.items)
        self.assertIn("# data=2026-10-28 tribunal=TRF5", text)
        self.assertEqual(text.count("2026-10-28"), 1)

    def test_summary_groups_and_keeps_sealed_and_unknown_items(self):
        text = render.summary(self.items)
        self.assertIn("## laudo (2)", text)
        self.assertEqual(text.count("Ficam as partes intimadas para se manifestarem"), 1)  # shared núcleo once
        for name in ("## sigilo (1)", "## outro (1)", "## pericia_cancelada (1)"):
            self.assertIn(name, text)
        self.assertIn("H5", text)

    def test_checks_flag_missing_and_repeated_items(self):
        items, removed = render.dedupe(self.items + self.items[:1])
        self.assertEqual(removed, 1)
        ok = render.checks(8, items, removed, 1, True)
        self.assertEqual((ok["status"], ok["obtido"], ok["unicos"]), ("ok", 8, 7))
        short = render.checks(20, items, 0, 1, True)
        self.assertEqual(short["status"], "parcial")
        more = render.checks(20, items, 0, 1, False)
        self.assertIn("faltam 13 itens em outras páginas", more["avisos"])


class McpFormats(unittest.TestCase):
    def search(self, **extra):
        page = {"count": 7, "items": PAGE}
        with mock.patch.object(djen_server, "search_page", return_value=page):
            return tool("djen_search_comunicacoes")(
                inicio=date(2026, 10, 28), fim=date(2026, 10, 28), numeroOab="14663", ufOab="PB", **extra
            )

    def test_default_stays_json_items(self):
        result = self.search(itens=10)
        self.assertEqual(len(result["items"]), 7)
        self.assertIn("advogados", result["items"][0])

    def test_text_views_return_checks_and_text(self):
        for formato in ("linhas", "resumo"):
            result = self.search(itens=10, formato=formato)
            self.assertEqual(set(result), {"checagem", "texto"})
            self.assertEqual(result["checagem"]["status"], "ok")
        self.assertIn("## laudo (2)", self.search(itens=10, formato="resumo")["texto"])


if __name__ == "__main__":
    unittest.main()
