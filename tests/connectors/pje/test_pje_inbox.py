from datetime import date

import pytest

from jurisync.connectors.pje import inbox

BUCKET_ROW = """<div id="formAbaExpediente:listaAgrSitExp:{n}:linhaN1"><div><a href="#" id="x"
onclick="A4J.AJAX.Submit('formAbaExpediente',event,{{'similarityGroupingId':'formAbaExpediente:listaAgrSitExp:{n}:j_id178','containerId':'conteudoAbaExpedientes','parameters':{{'formAbaExpediente:listaAgrSitExp:{n}:j_id178':'formAbaExpediente:listaAgrSitExp:{n}:j_id178','ajaxSingle':'formAbaExpediente:listaAgrSitExp:{n}:j_id178'}} }} );return false;"
title="Clique para abrir este agrupador"><span class="nomeTarefa">{label}</span> <span class="pull-right mr-10">{count}</span></a></div></div>"""

TREE = "formAbaExpediente:listaAgrSitExp:0:trPend"


def branch(key, label, count, expanded="false", children=""):
    node = f"{TREE}:{key}::j_id182"
    return f"""<table class="rich-tree-node" id="{node}"><tbody><tr id="{node}:mainRow">
<td class="rich-tree-node-handleicon"><input class="rich-tree-h" id="{node}NodeExpanded" name="{node}NodeExpanded" type="hidden" value="{expanded}"/></td>
<td class="rich-tree-node-icon" rich:onexpand="A4J.AJAX.Submit('formAbaExpediente',event,{{'similarityGroupingId':'{TREE}:{key}::j_id183','containerId':'conteudoAbaExpedientes','parameters':{{'ajaxSingle':'{node}','{TREE}:{key}::j_id183':'{TREE}:{key}::j_id183'}} }} )"><i title="Jurisdição"></i></td>
<td><a id="{TREE}:{key}::jNp" href="#"><span class="nomeTarefa">{label}</span> <span class="pull-right">{count}</span></a></td></tr></tbody></table>
<div id="{node}:childs" class="rich-tree-node-children">{children}</div>"""


def leaf(key, count):
    node = f"{TREE}:{key}:-1::j_id185"
    form = f"{TREE}:{key}:\\x2D1::j_id186"
    control = f"{form}:cxExItem"
    return f"""<table class="rich-tree-node" id="{node}"><tbody><tr id="{node}:mainRow"><td><i title="Caixa"></i></td><td>
<a id="{TREE}:{key}:-1::j_id186:cxExItem" href="#" onclick="A4J.AJAX.Submit('{form}',event,{{'similarityGroupingId':'{control}','containerId':'conteudoAbaExpedientes','parameters':{{'{control}':'{control}','ajaxSingle':'{control}'}} }} );return false;"><span class="nomeTarefa">Caixa de entrada</span> <span class="pull-right">{count}</span></a></td></tr></tbody></table>"""


def row(
    expediente,
    *,
    notice="O sistema registrou ciência em 21/09/2026 23:59",
    prazo="Prazo:15 dias",
    button="",
    limit=True,
):
    limite = "Data limite prevista para manifestação: 13/10/2026 23:59" if limit else ""
    return f"""<tr><td id="formExpedientes:tbExpedientes:{expediente}:j_id547"><span id="formExpedientes:tbExpedientes:{expediente}:btnTomarCiencia">{button}</span>
<span id="formExpedientes:tbExpedientes:{expediente}:btnResponder"><a>Responder</a></span></td>
<td><div class="col-md-4"><span title="Destinatário">PARTE TESTE</span><span title="Tipo de documento">Ato Ordinatório ({expediente})</span>
<span title="Meio de comunicação">Expedição eletrônica (<span title="Data de criação do expediente">09/09/2026 12:01</span>)</span>
<div title="Prazo para manifestação">{prazo}</div><div>{notice}</div><div>{limite}</div></div>
<div class="col-md-8"><a class="numero-processo-expediente" href="#" onclick="window.open('/pje/Processo/ConsultaProcesso/Detalhe/listProcessoCompletoAdvogado.seam?id=3413962&amp;ca=SECRET','b')">CumSenFaz 0003328-68.2026.4.05.8303</a>
Pessoa com Deficiência A X INSS /18ª Vara Federal PE Último movimento: 29/09/2026 18:43 - Juntada de Petição</div></td></tr>"""


def inbox_page(rows, total, current=1, scroller="scPendentes"):
    return f"""<div><table id="formExpedientes:tbExpedientes"><tbody id="formExpedientes:tbExpedientes:tb">{"".join(rows)}</tbody></table>
<div id="formExpedientes:tbExpedientes:{scroller}"><table id="formExpedientes:tbExpedientes:{scroller}_table"><tr><td class="rich-datascr-act">{current}</td></tr></table></div>
<span>{total} resultados encontrados</span></div>"""


def test_parse_buckets_reads_fixed_buckets_and_their_controls():
    html = BUCKET_ROW.format(n=0, label="Pendentes", count=871) + BUCKET_ROW.format(n=1, label="Sem prazo", count=0)
    assert inbox.parse_buckets(html) == [
        {"index": 0, "label": "Pendentes", "count": 871, "control": "formAbaExpediente:listaAgrSitExp:0:j_id178"},
        {
            "index": 1,
            "label": "Sem prazo",
            "count": 0,
            "control": "formAbaExpediente:listaAgrSitExp:0:j_id178".replace(":0:", ":1:"),
        },
    ]


def test_parse_buckets_ignores_ids_that_only_end_with_a_bucket_id():
    html = '<div id="outro:formAbaExpediente:listaAgrSitExp:0:linhaN1">Falso</div>'
    assert inbox.parse_buckets(html) == []


def test_parse_tree_finds_branches_and_inboxes_with_their_parent():
    html = branch("18", "AL / Santana do Ipanema", 1, "true", leaf("18", 1)) + branch("6", "CE / Juazeiro", 4)
    nodes = {n["label"]: n for n in inbox.parse_tree(html, 0)}
    region, box, other = nodes["AL / Santana do Ipanema"], nodes["Caixa de entrada"], nodes["CE / Juazeiro"]
    assert (
        region["expanded"] and region["expand"]["params"]["ajaxSingle"] == f"{TREE}:18::j_id182" and not region["inbox"]
    )
    assert (
        box["parent"] == region["id"]
        and box["count"] == 1
        and box["inbox"]["params"]["ajaxSingle"].endswith(":cxExItem")
    )
    assert box["inbox"]["form"] == f"{TREE}:18:-1::j_id186"
    assert not other["expanded"] and other["count"] == 4 and other["kind"] == "Jurisdição"


def test_tree_state_carries_node_flags_for_the_next_request():
    state = inbox.tree_state(branch("18", "A", 1, "true") + branch("6", "B", 2), 0)
    assert state == {f"{TREE}:18::j_id182NodeExpanded": "true", f"{TREE}:6::j_id182NodeExpanded": "false"}


def test_parse_inbox_rows_total_and_page():
    page = inbox.parse_inbox(inbox_page([row("33487371"), row("33487372")], 626, current=2))
    assert (page["total"], page["page"], page["scroller"]) == (626, 2, "formExpedientes:tbExpedientes:scPendentes")
    first = page["rows"][0]
    assert first["expedienteId"] == "33487371" and first["tipo"] == "Ato Ordinatório"
    assert first["meio"] == "Expedição eletrônica" and first["expedidoEm"] == "2026-09-09"
    assert first["ciencia"] == {"por": "O sistema", "em": "2026-09-21"} and first["cienciaPendente"] is False
    assert (first["prazoDias"], first["limite"], first["limiteTipo"]) == (15, "2026-10-13", "manifestação")
    assert first["processNumber"] == "0003328-68.2026.4.05.8303" and first["classe"] == "CumSenFaz"
    assert first["processId"] == "3413962" and "SECRET" not in str(first)
    assert first["ultimoMovimento"] == {"em": "2026-09-29", "descricao": "Juntada de Petição"}


def test_parse_inbox_row_variants_person_notice_no_deadline_and_pending_notice():
    person = row("1", notice="BENEDITA DIAS tomou ciência em 05/10/2026 15:01")
    nodeadline = row("2", prazo="Prazo: sem prazo", limit=False)
    pending = row("3", notice="", button='<a class="btn">Tomar ciência</a>')
    rows = inbox.parse_inbox(inbox_page([person, nodeadline, pending], 3))["rows"]
    assert rows[0]["ciencia"] == {"por": "BENEDITA DIAS", "em": "2026-10-05"}
    assert rows[1]["semPrazo"] is True and rows[1]["prazoDias"] is None and rows[1]["limite"] is None
    assert rows[2]["ciencia"] is None and rows[2]["cienciaPendente"] is True


def test_tjmg_deadline_with_the_weekday_before_the_date_is_read():
    # TJMG, 27/11/2026: the date comes after the weekday, inside <strong>.
    tjmg = row("4", limit=False).replace(
        "<div></div></div>",
        "<div>Data limite prevista para manifestação: <em></em> <strong>Terça-feira, 01/12/2026 23:59</strong></div></div>",
        1,
    )
    found = inbox.parse_inbox(inbox_page([tjmg], 1))["rows"][0]
    assert (found["limite"], found["limiteTipo"]) == ("2026-12-01", "manifestação")


@pytest.mark.parametrize(
    "kind,control",
    [
        ("page", "formExpedientes:tbExpedientes:33547536:btnTomarCiencia"),
        ("page", "formExpedientes:tbExpedientes:scPendentes:btnResponder"),
        ("search", "formExpedientes:distribuirExpedientes"),
        ("branch", "formExpedientes:tbExpedientes:34184751:j_id629:j_id630"),
        ("inbox", "formAbaExpediente:listaAgrSitExp:0:trPend:18::j_id182"),
    ],
)
def test_check_control_refuses_everything_but_read_only_panel_controls(kind, control):
    with pytest.raises(RuntimeError, match="refused"):
        inbox.check_control(kind, control)


def test_check_control_accepts_the_read_only_shapes():
    for kind, control in [
        ("bucket", "formAbaExpediente:listaAgrSitExp:0:j_id178"),
        ("branch", f"{TREE}:18::j_id182"),
        ("inbox", f"{TREE}:18:-1::j_id186:cxExItem"),
        ("page", "formExpedientes:tbExpedientes:scPendentes"),
        ("search", "formExpedientes:btPesq"),
    ]:
        assert inbox.check_control(kind, control) == control


BRANCH = f"{TREE}:18::j_id182"
EXPANDER = f"{TREE}:18::j_id183"
INBOX = f"{TREE}:18:-1::j_id186:cxExItem"
SCROLLER = "formExpedientes:tbExpedientes:scPendentes"
CIENCIA = "formExpedientes:tbExpedientes:33547536:btnTomarCiencia"


def test_check_parameters_accepts_the_control_pairs_the_panel_posts():
    bucket = "formAbaExpediente:listaAgrSitExp:0:j_id178"
    inbox.check_parameters("bucket", bucket, {bucket: bucket, "ajaxSingle": bucket})
    inbox.check_parameters("branch", BRANCH, {"ajaxSingle": BRANCH, EXPANDER: EXPANDER})
    inbox.check_parameters("inbox", INBOX, {INBOX: INBOX, "ajaxSingle": INBOX})
    inbox.check_parameters("page", SCROLLER, {SCROLLER: "3", "ajaxSingle": SCROLLER})
    inbox.check_parameters("search", "formExpedientes:btPesq", {"formExpedientes:btPesq": "formExpedientes:btPesq"})


@pytest.mark.parametrize(
    "kind,control,parameters",
    [
        # A safe ajaxSingle with the action's own id posted beside it: the id is what JSF runs.
        ("inbox", INBOX, {INBOX: INBOX, "ajaxSingle": INBOX, CIENCIA: CIENCIA}),
        ("inbox", INBOX, {INBOX: INBOX, "ajaxSingle": INBOX, "formExpedientes:j_id700": "formExpedientes:j_id700"}),
        ("inbox", INBOX, {INBOX: INBOX, "ajaxSingle": BRANCH}),
        ("inbox", INBOX, {INBOX: "tomarCiencia", "ajaxSingle": INBOX}),
        ("inbox", INBOX, {INBOX: INBOX, "ajaxSingle": INBOX, "idProcessoParteExpediente": "33547536"}),
        ("branch", BRANCH, {"ajaxSingle": BRANCH, f"{TREE}:6::j_id183": f"{TREE}:6::j_id183"}),
        ("branch", BRANCH, {"ajaxSingle": BRANCH, EXPANDER: "true"}),
        ("page", SCROLLER, {SCROLLER: "next", "ajaxSingle": SCROLLER}),
        ("page", SCROLLER, {SCROLLER: "2", "ajaxSingle": SCROLLER, "formExpedientes:btResponder": "x"}),
        ("search", "formExpedientes:btPesq", {"formExpedientes:btPesq": "formExpedientes:btPesq", "acao": "Assinar"}),
    ],
)
def test_check_parameters_refuses_anything_beside_the_control_pair(kind, control, parameters):
    with pytest.raises(RuntimeError, match="refused"):
        inbox.check_parameters(kind, control, parameters)


def test_check_request_allows_only_tree_and_filter_state_beside_the_control():
    pair = {"ajaxSingle": BRANCH, EXPANDER: EXPANDER}
    tree = [(f"{BRANCH}NodeExpanded", "true"), (f"{TREE}:input", "")]
    inbox.check_request("branch", BRANCH, "formAbaExpediente", pair, tree)
    page = {SCROLLER: "2", "ajaxSingle": SCROLLER}
    fields = [("formExpedientes:itCL", "Mandado de Segurança"), ("javax.faces.ViewState", "j_id9")]
    inbox.check_request("page", SCROLLER, "formExpedientes", page, fields)
    for extra in (
        [(CIENCIA, CIENCIA)],
        [("formExpedientes:tomarCienciaTodos", "true")],
        [(f"{BRANCH}NodeExpanded", "responder")],
        [("idProcessoSelecionado", "1")],
    ):
        with pytest.raises(RuntimeError, match="refused"):
            inbox.check_request("page", SCROLLER, "formExpedientes", page, extra)


def test_panel_refuses_an_inbox_link_that_carries_an_action_and_posts_nothing():
    from unittest.mock import patch

    panel = inbox.Panel(object(), "trf5-1g")
    node = {
        "inbox": {"form": f"{TREE}:18:-1::j_id186", "params": {INBOX: INBOX, "ajaxSingle": INBOX, CIENCIA: CIENCIA}}
    }
    with patch.object(inbox.jsf, "post") as post:
        with pytest.raises(RuntimeError, match="refused"):
            panel.open_inbox(node)
    post.assert_not_called()


def test_tree_nodes_say_whether_their_counter_was_read():
    html = branch("18", "AL / Santana", 0) + branch("6", "CE / Juazeiro", 4)
    nodes = {n["label"]: n for n in inbox.parse_tree(html, 0)}
    assert (nodes["AL / Santana"]["count"], nodes["AL / Santana"]["counted"]) == (0, True)
    assert nodes["CE / Juazeiro"]["counted"] is True
    bare = branch("7", "Vara sem contador", 3).replace('<span class="pull-right">3</span>', "")
    assert inbox.parse_tree(bare, 0)[0]["counted"] is False


class CountingTreePanel:
    """A bucket with an empty region, a region with one empty and one full inbox, and a region without a counter."""

    url = "https://pje1g.trf5.jus.br/pje/Painel/painel_usuario/advogado.seam"

    def __init__(self):
        self.expanded, self.opened = [], []

    def open(self):
        return [{"index": 0, "label": "Pendentes", "count": 4, "control": "c"}]

    def open_bucket(self, bucket):
        bare = branch("7", "Sem contador", 2).replace('<span class="pull-right">2</span>', "")
        return inbox.parse_tree(branch("18", "AL / Vazia", 0) + branch("6", "CE / Juazeiro", 4) + bare, 0)

    def expand(self, bucket, node):
        self.expanded.append(node["label"])
        key = node["id"].split(":trPend:")[1].split("::")[0]
        second = leaf(key, 0).replace(f":{key}:-1::", f":{key}:-2::").replace(f":{key}:\\x2D1::", f":{key}:\\x2D2::")
        children = leaf(key, node["count"] or 2) + (second if key == "6" else "")
        return inbox.parse_tree(branch(key, node["label"], node["count"], "true", children), 0)

    def open_inbox(self, node):
        self.opened.append(node["id"])
        return {"rows": [{"expedienteId": "1"}], "total": 1, "page": 1, "scroller": None}


def test_empty_branches_and_inboxes_are_not_opened(monkeypatch):
    panel = CountingTreePanel()

    class Context:
        def __init__(self, portal, session):
            pass

        def __enter__(self):
            return panel

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(inbox, "_panel", Context)
    result = inbox.read_inbox("trf5-1g", session=object())
    # The region that reads 0 is not expanded; the one that shows no counter is (0 there would mean "unknown").
    assert sorted(panel.expanded) == ["CE / Juazeiro", "Sem contador"]
    assert len(panel.opened) == 2 and all(":-1::" in opened for opened in panel.opened)
    assert [box["path"][0] for box in result["inboxes"]] == ["CE / Juazeiro", "Sem contador"]
    counters = inbox.read_counters("trf5-1g", session=object(), tree=True)
    assert ["AL / Vazia"] in [region["path"] for region in counters["buckets"][0]["regions"]]
    assert all("counted" not in region for region in counters["buckets"][0]["regions"])


def test_counters_expand_only_the_requested_bucket(monkeypatch):
    walked = []

    class TwoBuckets(CountingTreePanel):
        def open(self):
            return [
                {"index": 0, "label": "Pendentes de ciência ou de resposta", "count": 4, "control": "c"},
                {"index": 1, "label": "Sem prazo", "count": 2, "control": "d"},
            ]

        def open_bucket(self, bucket):
            walked.append(bucket["index"])
            return super().open_bucket(bucket)

    class Context:
        def __init__(self, portal, session):
            pass

        def __enter__(self):
            return TwoBuckets()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(inbox, "_panel", Context)
    result = inbox.read_counters("trf5-1g", session=object(), bucket="sem prazo")
    assert walked == [1]
    assert "regions" in result["buckets"][1] and "regions" not in result["buckets"][0]
    assert "regions" not in inbox.read_counters("trf5-1g", session=object())["buckets"][0]
    walked.clear()
    inbox.read_counters("trf5-1g", session=object(), tree=True)
    assert walked == [0, 1]
    with pytest.raises(ValueError, match="no bucket"):
        inbox.read_counters("trf5-1g", session=object(), bucket="9")


FIELDS = [
    ("formExpedientes:numeroProcesso:numeroSequencial", ""),
    ("formExpedientes:numeroProcesso:numeroDigitoVerificador", ""),
    ("formExpedientes:numeroProcesso:Ano", ""),
    ("formExpedientes:numeroProcesso:ramoJustica", ""),
    ("formExpedientes:numeroProcesso:respectivoTribunal", ""),
    ("formExpedientes:numeroProcesso:NumeroOrgaoJustica", ""),
    ("formExpedientes:j_id517InputDate", ""),
    ("formExpedientes:j_id517InputCurrentDate", "10/2026"),
    ("formExpedientes:j_id519InputDate", ""),
    ("formExpedientes:itNE", ""),
]


def test_apply_filters_fills_cnj_parts_and_the_expedition_interval():
    filled = dict(
        inbox.apply_filters(
            FIELDS, {"processNumber": "0003231-05.2025.4.05.8303", "from": "2026-10-01", "to": "2026-10-09"}
        )
    )
    assert [filled[f"formExpedientes:numeroProcesso:{n}"] for n in inbox.CNJ_FIELDS] == [
        "0003231",
        "05",
        "2025",
        "4",
        "05",
        "8303",
    ]
    assert (filled["formExpedientes:j_id517InputDate"], filled["formExpedientes:j_id519InputDate"]) == (
        "01/10/2026",
        "09/10/2026",
    )
    assert filled["formExpedientes:j_id517InputCurrentDate"] == "10/2026"


@pytest.mark.parametrize(
    "filters",
    [{"processNumber": "123"}, {"from": "01/10/2026"}, {"bogus": "x"}],
)
def test_apply_filters_rejects_bad_input(filters):
    with pytest.raises(ValueError):
        inbox.apply_filters(FIELDS, filters)


class FakePanel:
    def __init__(self, pages, search_pages=None):
        self.pages, self.search_pages, self.calls = pages, search_pages, []

    def open_inbox(self, node):
        self.calls.append("open")
        return self.pages[0]

    def search(self, filters):
        self.calls.append(("search", filters))
        return self.search_pages[0]

    def turn_page(self, number, scroller):
        self.calls.append(number)
        return self.pages[number - 1]


def page(number, ids, total=5):
    return {"rows": [{"expedienteId": i} for i in ids], "total": total, "page": number, "scroller": "sc"}


def test_read_pages_walks_every_page_and_checks_the_total():
    panel = FakePanel([page(1, "ab"), page(2, "cd"), page(3, "e")])
    box = inbox._read_pages(panel, {}, ["PE", "Caixa de entrada"], 25)
    assert panel.calls == ["open", 2, 3]
    assert (box["pages"], box["returned"], box["complete"]) == (3, 5, True)


def test_read_pages_reports_incomplete_when_capped_or_short():
    panel = FakePanel([page(1, "ab"), page(2, "cd"), page(3, "e")])
    assert inbox._read_pages(panel, {}, [], 2)["complete"] is False
    repeated = FakePanel([page(1, "ab"), page(2, "ab"), page(3, "ab")])
    box = inbox._read_pages(repeated, {}, [], 25)
    assert (box["returned"], box["complete"]) == (2, False)


def test_read_pages_keeps_rows_that_arrive_while_reading():
    panel = FakePanel([page(1, "ab", 3), page(2, "bc", 3)])
    box = inbox._read_pages(panel, {}, [], 25)
    assert (box["returned"], box["complete"], box["changedWhileReading"]) == (3, True, False)
    grown = FakePanel([page(1, "ab", 3), page(2, "bcd", 3)])
    box = inbox._read_pages(grown, {}, [], 25)
    assert (box["returned"], box["complete"], box["changedWhileReading"]) == (4, True, True)


def test_read_pages_rejects_a_page_that_is_not_the_requested_one():
    panel = FakePanel([page(1, "ab"), page(1, "ab")])
    with pytest.raises(RuntimeError, match="page 1 instead of 2"):
        inbox._read_pages(panel, {}, [], 25)


def test_read_pages_searches_inside_the_inbox_when_filtered():
    panel = FakePanel([page(1, "ab")], search_pages=[page(1, "a", total=1)])
    box = inbox._read_pages(panel, {}, [], 25, {"processNumber": "x"})
    assert panel.calls == ["open", ("search", {"processNumber": "x"})] and box["total"] == 1 and box["complete"]


class FakeTreePanel:
    def __init__(self):
        self.expanded = []

    def open_bucket(self, bucket):
        return inbox.parse_tree(branch("18", "AL / Santana", 1) + branch("6", "CE / Juazeiro", 4), 0)

    def expand(self, bucket, node):
        self.expanded.append(node["label"])
        key = node["id"].split(":")[-3] if False else node["id"].split(":trPend:")[1].split("::")[0]
        return inbox.parse_tree(branch(key, node["label"], node["count"], "true", leaf(key, node["count"])), 0)


def test_walk_expands_only_regions_that_match_and_finds_their_inboxes():
    panel = FakeTreePanel()
    nodes = inbox.walk(panel, {"index": 0}, regions=["juazeiro"])
    assert panel.expanded == ["CE / Juazeiro"]
    inboxes = [n for n in nodes.values() if n["inbox"]]
    assert [inbox._paths(nodes)[n["id"]] for n in inboxes] == [["CE / Juazeiro", "Caixa de entrada"]]


def test_walk_without_regions_expands_every_branch():
    panel = FakeTreePanel()
    nodes = inbox.walk(panel, {"index": 0})
    assert sorted(panel.expanded) == ["AL / Santana", "CE / Juazeiro"]
    assert sum(1 for n in nodes.values() if n["inbox"]) == 2


def tab_header(name, active, pend="true"):
    state = "active" if active else "inactive"
    return (
        f'<td id="{name}_cell" class="rich-tabhdr-cell-{state}"><table id="{name}_shifted" onclick="if '
        f"(RichFaces.isTabActive('{name}_lbl')) return false;A4J.AJAX.Submit(null,event,{{'similarityGroupingId':"
        f"'{name}','actionUrl':'/pje/Painel/painel_usuario/advogado.seam','parameters':{{'{name}':'{name}',"
        f"'selectedTab':'{name}','pend':'{pend}'}} }} ); return false;\"></table></td>"
    )


def test_expedientes_tab_is_selected_only_when_inactive_and_plain():
    inactive = tab_header("tabPeticionar", True) + tab_header("tabExpedientes", False)
    assert inbox.expedientes_tab(inactive) == {
        "tabExpedientes": "tabExpedientes",
        "selectedTab": "tabExpedientes",
        "pend": "true",
    }
    assert inbox.expedientes_tab(tab_header("tabExpedientes", True)) is None
    assert inbox.expedientes_tab("<html></html>") is None
    odd = tab_header("tabExpedientes", False).replace("'pend':'true'", "'pend':'true','darCiencia':'1'")
    assert inbox.expedientes_tab(odd) is None


def test_panel_opened_on_another_tab_selects_expedientes_first(monkeypatch):
    page = '<input name="javax.faces.ViewState" value="v0">' + tab_header("tabPeticionar", True)
    page += tab_header("tabExpedientes", False)
    tab = '<input name="javax.faces.ViewState" value="v1">' + BUCKET_ROW.format(n=0, label="Pendentes", count=3)
    posts = []
    monkeypatch.setattr(inbox.jsf, "get", lambda *a, **k: _response(page))
    monkeypatch.setattr(inbox.jsf, "post", lambda session, url, body, **k: posts.append(body) or _response(tab))
    panel = inbox.Panel(object(), "tjba-1g")
    buckets = panel.open()
    assert [b["count"] for b in buckets] == [3]
    assert dict(posts[0])["selectedTab"] == "tabExpedientes"
    assert panel.state == "v1"


def _response(html):
    from types import SimpleNamespace

    return SimpleNamespace(status_code=200, headers={"Content-Type": "text/html"}, content=html.encode(), text=html)


def test_a_bucket_whose_tree_leads_to_fewer_rows_than_it_counts_is_not_complete(monkeypatch):
    class EmptyTreePanel:
        def open(self):
            return [{"index": 0, "label": "Pendentes de ciência ou de resposta", "count": 15}]

    class Context:
        def __init__(self, portal, session):
            pass

        def __enter__(self):
            return EmptyTreePanel()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(inbox, "_panel", Context)
    monkeypatch.setattr(inbox, "walk", lambda panel, bucket, regions=None: {})
    result = inbox.read_inbox("tjmg-pje-1g", session=object())
    assert result["inboxes"] == [] and result["complete"] is False
    assert result["bucketShortfall"] == {"bucketCount": 15, "foundInInboxes": 0}
    # A region filter reads part of the bucket on purpose: no shortfall is reported.
    assert inbox.read_inbox("tjmg-pje-1g", regions=["Belo Horizonte"], session=object())["complete"] is True


def jurisdiction_link(key):
    control = f"{TREE}:{key}::jNp"
    return (
        f"gravarValorPesquisaJurisdicao();;A4J.AJAX.Submit('formAbaExpediente',event,{{'similarityGroupingId':"
        f"'{control}','containerId':'conteudoAbaExpedientes','oncomplete':function(request,event,data)"
        f"{{filtrarJurisdicoes();}},'parameters':{{'{control}':'{control}','ajaxSingle':'{control}'}} }} );return false;"
    )


def test_a_branch_whose_expander_answers_empty_is_opened_by_its_jurisdiction_link():
    """TJMG: the expander's answer only updates messages; the jurisdiction link renders the branch's inboxes."""
    region = branch("210", "Turma Recursal", 2).replace(
        f'id="{TREE}:210::jNp" href="#"', f'id="{TREE}:210::jNp" href="#" onclick="{jurisdiction_link("210")}"'
    )
    panel = inbox.Panel(session=None, portal="tjmg-pje-tr")
    panel.tree, posted = {}, []

    def post(kind, control, form, container, parameters, extra=()):
        inbox.check_request(kind, control, form, parameters, extra)
        posted.append((kind, control))
        return "<html></html>" if kind == "branch" else branch("210", "Turma Recursal", 2, "true", leaf("210", 2))

    panel._post = post
    node = inbox.parse_tree(region, 0)[0]
    assert node["select"]["params"]["ajaxSingle"] == f"{TREE}:210::jNp"
    children = panel.expand({"index": 0}, node)
    assert [kind for kind, _ in posted] == ["branch", "jurisdiction"]
    assert [(n["label"], n["count"], bool(n["inbox"])) for n in children] == [("Caixa de entrada", 2, True)]
    # Only the node's own link is accepted as a jurisdiction control.
    with pytest.raises(RuntimeError):
        inbox.check_control("jurisdiction", f"{TREE}:210::j_id99:cxExItem")


# TRF5, 27/11/2026: a Despacho sent through the Diário, in "Apenas pendentes de ciência", with no button and no date.
DIARIO_PENDING = (
    row("5", notice="", limit=False)
    .replace("Expedição eletrônica", "Diário Eletrônico")
    .replace("<div></div></div>", "<div>Data limite prevista para ciência: (cálculo em processamento)</div></div>", 1)
)
TODAY = date(2026, 11, 27)


def _situation(html, label):
    found = inbox.parse_inbox(inbox_page([html], 1))["rows"][0]
    return inbox.with_situation(found, label, TODAY)


def test_a_diario_row_in_the_pending_bucket_awaits_its_publication_without_a_button():
    found = _situation(DIARIO_PENDING, "Apenas pendentes de ciência")
    assert found["cienciaPendente"] is True and found["ciencia"] is None and found["limite"] is None
    assert (found["situacao"], found["prazoFinal"], found["prazoFinalTipo"]) == ("aguardando_publicacao", None, None)
    # In the default bucket (the union) the row says the same: no notice yet.
    assert _situation(DIARIO_PENDING, "Pendentes de ciência ou de resposta")["situacao"] == "aguardando_publicacao"
    electronic = row("6", notice="", button='<a class="btn">Tomar ciência</a>')
    assert _situation(electronic, "Apenas pendentes de ciência")["situacao"] == "aguardando_ciencia"


@pytest.mark.parametrize(
    "label,situation",
    [
        ("Ciência dada pelo destinatário direto ou indireto - pendente de resposta", "prazo_correndo"),
        ("Ciência dada pelo Judiciário - pendente de resposta", "prazo_correndo"),
        ("Cujo prazo findou nos últimos 10 dias - sem resposta", "prazo_vencido"),
        ("Prazo findo nos últimos 10 dias", "prazo_vencido"),
        ("Sem prazo", "sem_prazo"),
        ("Respondidos nos últimos 10 dias", "respondido"),
    ],
)
def test_the_bucket_gives_the_situation(label, situation):
    found = _situation(row("7"), label)
    assert found["situacao"] == situation
    assert (found["prazoFinal"], found["prazoFinalTipo"]) == ("2026-10-13", "portal")


def test_rows_of_the_default_bucket_are_told_apart_one_by_one():
    label = "Pendentes de ciência ou de resposta"
    running = row("8").replace("13/10/2026", "03/12/2026")
    assert _situation(running, label)["situacao"] == "prazo_correndo"
    assert _situation(row("9", prazo="Prazo: sem prazo", limit=False), label)["situacao"] == "sem_prazo"
    legacy_row = {"expedienteId": "1", "pending": False}
    assert inbox.with_situation(legacy_row, "Intimações / Outros")["situacao"] == "desconhecida"
    kz_row = {
        "expedienteId": "2",
        "ciencia": {"em": "2026-11-01"},
        "limite": "2026-11-10",
        "limiteTipo": "manifestação",
    }
    assert inbox.with_situation({**kz_row, "prazoVencido": True}, "Meus Expedientes", TODAY)["situacao"] == (
        "prazo_vencido"
    )


def test_read_inbox_adds_the_situation_to_every_row(monkeypatch):
    def read(portal, bucket, regions, filters, max_pages, session):
        parsed = inbox.parse_inbox(inbox_page([DIARIO_PENDING], 1))["rows"]
        bucket = {"index": 1, "label": "Apenas pendentes de ciência", "count": 1}
        return {"bucket": bucket, "inboxes": [{"rows": parsed}]}

    monkeypatch.setattr(inbox, "_read_inbox", read)
    rows = inbox.read_inbox("trf5-1g", bucket="1", session=object())["inboxes"][0]["rows"]
    assert rows[0]["situacao"] == "aguardando_publicacao" and rows[0]["cienciaPendente"] is True


# TJBA 1G/2G (30/11/2026): an eighth bucket at index 3 lists the pending rows by who gives the ciência. Its rows have
# no notice, so they are pending, never a deadline running.
def test_the_tjba_bucket_pending_ciencia_by_the_judiciary_awaits_the_ciencia():
    label = "Pendente de ciência pelo judiciário"
    found = _situation(row("11", notice="", limit=False), label)
    assert found["situacao"] == "aguardando_ciencia" and found["cienciaPendente"] is True
    assert _situation(DIARIO_PENDING, label)["situacao"] == "aguardando_publicacao"
    assert inbox.bucket_situation(label) == "aguardando_ciencia"


# TJMT 1G/2G (30/11/2026): "Apenas pendentes de resposta" lists rows whose ciência is registered; they are not pending.
def test_the_tjmt_bucket_pending_answer_only_is_read_row_by_row():
    label = "Apenas pendentes de resposta"
    assert inbox.bucket_situation(label) is None
    running = _situation(row("12").replace("13/10/2026", "03/12/2026"), label)
    assert running["situacao"] == "prazo_correndo" and running["cienciaPendente"] is False
    assert _situation(row("13", prazo="Prazo: sem prazo", limit=False), label)["situacao"] == "sem_prazo"
    assert inbox.bucket_situation("Ciência vencida - aguardando cálculo do prazo pa...") is None


def test_a_row_with_its_ciencia_registered_is_not_pending_in_a_pending_bucket():
    found = _situation(row("14").replace("13/10/2026", "03/12/2026"), "Apenas pendentes de ciência")
    assert found["situacao"] == "prazo_correndo" and found["cienciaPendente"] is False
    # The pending icon and the ciência date together (review of #51): the date wins, in every bucket.
    contradictory = {"expedienteId": "3", "ciencia": {"por": None, "em": "2026-11-01"}, "cienciaPendente": True,
                     "limite": "2026-12-03", "limiteTipo": "manifestação"}  # fmt: skip
    labels = (
        "Apenas pendentes de ciência",
        "Pendente de ciência pelo judiciário",
        "Pendentes de ciência ou de resposta",
        "Apenas pendentes de resposta",
        "Meus Expedientes",
    )
    for label in labels:
        found = inbox.with_situation(contradictory, label, TODAY)
        assert (found["situacao"], found["cienciaPendente"]) == ("prazo_correndo", False), label
    html = row("15", button='<a class="btn">Tomar ciência</a>').replace("13/10/2026", "03/12/2026")
    found = _situation(html, "Apenas pendentes de ciência")
    assert found["ciencia"] and (found["situacao"], found["cienciaPendente"]) == ("prazo_correndo", False)


TJBA_BUCKETS = [
    {"index": n, "label": label, "count": 1}
    for n, label in enumerate(
        (
            "Pendentes de ciência ou de resposta",
            "Apenas pendentes de ciência",
            "Ciência dada pelo destinatário direto ou indireto - pendente de resposta",
            "Pendente de ciência pelo judiciário",
            "Ciência dada pelo Judiciário - pendente de resposta",
            "Cujo prazo findou nos últimos 10 dias - sem resposta",
            "Sem prazo",
            "Respondidos nos últimos 10 dias",
        )
    )
]


def test_a_bucket_is_asked_by_its_situation_whatever_its_index():
    assert inbox._select_bucket(TJBA_BUCKETS, "prazo_vencido")["index"] == 5
    assert inbox._select_bucket(TJBA_BUCKETS, "aguardando_ciencia")["index"] == 1
    assert inbox._select_bucket(TJBA_BUCKETS, "respondido")["index"] == 7
    assert inbox._select_bucket(TJBA_BUCKETS, None)["index"] == 0
    with pytest.raises(ValueError):
        inbox._select_bucket(TJBA_BUCKETS[:1], "prazo_vencido")


def test_the_counters_tool_gives_each_bucket_its_situation(monkeypatch):
    import asyncio
    from unittest import mock

    from jurisync.connectors.pje import server

    result = {"success": True, "portal": "tjba-1g", "buckets": [dict(b) for b in TJBA_BUCKETS], "notifications": []}
    with mock.patch.object(server.sessions, "run", return_value=result):
        answer = asyncio.run(server.create_server().call_tool("pje_get_counters", {"portal": "trf5-1g"}))
    situations = [bucket["situacao"] for bucket in answer.structured_content["buckets"]]
    assert situations == [
        None,
        "aguardando_ciencia",
        "prazo_correndo",
        "aguardando_ciencia",
        "prazo_correndo",
        "prazo_vencido",
        "sem_prazo",
        "respondido",
    ]


# TRF3's inbox form holds a RichFaces modal ("documento vazio ao assinar") whose open state is a hidden field of the
# form: posting it back tripped the action guard on every search and page turn (production, 2026-12-09).
TRF3_SEARCH_FORM = """<form id="formExpedientes" name="formExpedientes">
<input name="formExpedientes:numeroProcesso:numeroSequencial" value=""/>
<input name="formExpedientes:numeroProcesso:numeroDigitoVerificador" value=""/>
<input name="formExpedientes:numeroProcesso:Ano" value=""/>
<input name="formExpedientes:numeroProcesso:ramoJustica" value=""/>
<input name="formExpedientes:numeroProcesso:respectivoTribunal" value=""/>
<input name="formExpedientes:numeroProcesso:NumeroOrgaoJustica" value=""/>
<input name="formExpedientes:itNE" value=""/>
<input name="formExpedientes:j_id550InputDate" value=""/><input name="formExpedientes:j_id550InputCurrentDate" value="12/2026"/>
<input name="formExpedientes:j_id552InputDate" value=""/><input name="formExpedientes:j_id552InputCurrentDate" value="12/2026"/>
<div id="formExpedientes:modalErroAssinarDocumentoVazio" style="display: none;"><input autocomplete="off"
 id="formExpedientes:modalErroAssinarDocumentoVazioOpenedState" name="formExpedientes:modalErroAssinarDocumentoVazioOpenedState" type="hidden"/></div>
<input type="submit" id="formExpedientes:btPesq" name="formExpedientes:btPesq" value="Pesquisar"
 onclick="A4J.AJAX.Submit('formExpedientes',event,{'similarityGroupingId':'formExpedientes:btPesq','containerId':'conteudoAbaExpedientes','parameters':{'formExpedientes:btPesq':'formExpedientes:btPesq'} } );return false;"/>
<input type="hidden" name="formExpedientes" value="formExpedientes"/>
</form>"""


def test_list_fields_leaves_out_the_open_state_of_a_modal_dialog():
    names = [name for name, _ in inbox.list_fields(TRF3_SEARCH_FORM)]
    assert "formExpedientes:j_id550InputDate" in names and "formExpedientes:itNE" in names
    assert not [name for name in names if name.endswith("OpenedState")]


def test_a_search_in_an_inbox_form_with_a_modal_dialog_is_posted(monkeypatch):
    from types import SimpleNamespace

    posted = []
    answer = inbox_page([row("41")], 1) + TRF3_SEARCH_FORM

    def post(session, url, data, *, label):
        posted.append(dict(data))
        return SimpleNamespace(text=answer, content=None)

    monkeypatch.setattr(inbox.jsf, "post", post)
    panel = inbox.Panel(object(), "trf3-1g")
    panel.state = "j_id3"
    panel._page(answer)
    page = panel.search({"from": "2026-12-01", "to": "2026-12-09"})
    page = panel.turn_page(2, "formExpedientes:tbExpedientes:scPendentes")
    assert len(posted) == 2 and page["rows"][0]["expedienteId"] == "41"
    assert posted[0]["formExpedientes:j_id550InputDate"] == "01/12/2026"
    assert posted[0]["formExpedientes:j_id552InputDate"] == "09/12/2026"
    assert not [name for body in posted for name in body if name.endswith("OpenedState")]
