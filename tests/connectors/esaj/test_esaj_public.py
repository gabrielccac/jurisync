"""The e-SAJ's public consultation, for an office without a login (JURI-52).

The real fixtures are TJSP pages served without login on 2026-12-01, anonymised with tools/anonymize.py: a cumprimento de
sentença (an incident page, whose class sits in its heading), a process under seal (only the password dialog) and the
answer to a search term that matches too much. Every number, code and name in them is invented.
"""

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from jurisync import customers, portals
from jurisync.connectors.esaj import account, common, dashboard, parsers, process, public, search, server
from jurisync.core import credentials
from jurisync.core.session_pool import LoginRejected, MissingLogin
from jurisync.hosted import provision

FIXTURES = Path(__file__).parent / "fixtures"
REAL = FIXTURES / "real"
HOST = "https://esaj.tjsp.jus.br"
NUMBER = "0000001-00.2026.8.26.0001"
INCIDENT = "4043854-00.2026.8.26.0053"
SEALED = "0892303-00.2026.8.26.0007"


def page(name):
    return (REAL / name).read_bytes()


def reply(content, url=f"{HOST}/x", status=200):
    data = content if isinstance(content, bytes) else content.encode()
    return SimpleNamespace(
        status_code=status, url=url, text=data.decode("utf-8", "replace"), content=data, json=lambda: json.loads(data)
    )


def test_an_incident_page_gives_its_class_from_the_heading():
    result = parsers.process(page("tjsp_cpopg_show_cumprimento.html"), INCIDENT)
    assert result["fields"]["classeProcesso"] == "Cumprimento de Sentença contra a Fazenda Pública"
    assert "Vara de" in result["fields"]["varaProcesso"]
    assert len(result["parties"]) == 2


def test_a_page_with_its_own_class_keeps_it_and_is_not_sealed():
    html = (FIXTURES / "cpopg_show.html").read_text(encoding="utf-8")
    node = parsers.soup(html).find(id="classeProcesso")
    assert node is not None
    shown = node.get_text(" ", strip=True)
    assert parsers.process(html, NUMBER)["fields"]["classeProcesso"] == " ".join(shown.split())
    assert not parsers.secret_process(html)


def test_a_sealed_process_is_refused_as_such_not_as_an_unexpected_page():
    sealed = page("tjsp_cpopg_show_sigiloso.html")
    assert parsers.secret_process(sealed)
    assert not parsers.secret_process(page("tjsp_cpopg_show_cumprimento.html"))
    with pytest.raises(common.EsajBlocked) as raised:
        process.detail(sealed, SEALED)
    assert raised.value.reason == "password_required"
    assert "segredo de justiça" in str(raised.value)


def test_an_unexpected_page_is_still_a_parse_error():
    with pytest.raises(common.EsajParseError):
        process.detail(page("tjsp_cpopg_muitos_processos.html"), SEALED)


def test_a_public_read_asks_no_panel_and_reads_the_consultation(monkeypatch):
    monkeypatch.setattr(dashboard, "dashboard_process", lambda *a, **k: pytest.fail("no panel without a login"))
    detail = reply(page("tjsp_cpopg_show_cumprimento.html"), url=f"{HOST}/cpopg/show.do?processo.codigo=AB1&x=1")
    monkeypatch.setattr(search, "consultation_search", lambda *a: (detail, "http"))
    monkeypatch.setattr(
        process, "paged_movements", lambda *a, **k: process.MovementWindow([{"date": "2026-11-27", "text": "x"}], True)
    )
    result = process.load_process(None, "tjsp-esaj", INCIDENT, public=True)
    assert result["fields"]["classeProcesso"].startswith("Cumprimento de Sentença")
    assert result["movements"] == [{"date": "2026-11-27", "text": "x"}]
    assert result["consultationSource"] == "http"


def no_login(monkeypatch):
    def missing(portal, read):
        raise MissingLogin("Set TJSP_ESAJ_USERNAME and TJSP_ESAJ_PASSWORD in .env")

    monkeypatch.setattr(server.sessions, "run", missing)


def test_get_process_without_a_login_is_public_and_says_what_it_leaves_out(monkeypatch):
    no_login(monkeypatch)
    loaded = []

    def load(session, portal, number, instancia, code, public=False):
        loaded.append(public)
        return {"instancia": instancia, "fields": {}, "movements": []}

    monkeypatch.setattr(process, "load_process", load)
    monkeypatch.setattr(public, "run", lambda read: read(None))
    result = server.get_process("tjsp-esaj", NUMBER)
    assert loaded == [True]
    assert result["acesso"]["modo"] == "consulta_publica" and result["acesso"]["motivo"] == "login_missing"
    assert "autos e documentos (pasta digital)" in result["acesso"]["foraDoAlcance"]
    assert result["ciencia"]["estado"] == "nenhuma" and "não registra ciência" in result["ciencia"]["aviso"]


def test_a_failed_login_falls_back_to_the_public_read_and_says_why(monkeypatch):
    def refused(portal, read):
        raise LoginRejected("e-SAJ accepted the password and sent a validation code", reason="unexpected")

    monkeypatch.setattr(server.sessions, "run", refused)
    monkeypatch.setattr(public, "run", lambda read: read(None))
    monkeypatch.setattr(process, "load_process", lambda *a, **k: {"instancia": "1g", "fields": {}})
    result = server.get_process("tjsp-esaj", NUMBER)
    assert result["acesso"]["motivo"] == "unexpected"
    assert "validation code" in result["acesso"]["aviso"]


def test_with_a_login_nothing_changes(monkeypatch):
    monkeypatch.setattr(
        server.sessions, "run", lambda portal, read: {"instancia": "1g", "ciencia": {"estado": "nenhuma"}}
    )
    monkeypatch.setattr(public, "run", lambda read: pytest.fail("no public read with a working login"))
    result = server.get_process("tjsp-esaj", NUMBER)
    assert "acesso" not in result and result["success"] is True


def test_a_tool_that_needs_the_login_keeps_its_error_and_names_the_public_reads(monkeypatch):
    def missing(portal, read):
        raise MissingLogin("Set TJSP_ESAJ_USERNAME and TJSP_ESAJ_PASSWORD in .env")

    monkeypatch.setattr(server.sessions, "run", missing)
    with pytest.raises(ToolError) as raised:
        server.call("tjsp-esaj", lambda session: {})
    text = str(raised.value)
    assert text.startswith("[login_missing]") and "esaj_search_processes" in text
    with pytest.raises(ToolError) as raised:
        server.open_document("tjsp-esaj", lambda session: {})
    assert "esaj_get_process" in str(raised.value)


def test_a_sealed_process_is_a_refusal_in_the_public_read(monkeypatch):
    no_login(monkeypatch)
    sealed = reply(page("tjsp_cpopg_show_sigiloso.html"), url=f"{HOST}/cpopg/show.do?processo.codigo=AB1")
    monkeypatch.setattr(search, "consultation_search", lambda *a: (sealed, "http"))
    monkeypatch.setattr(public, "run", lambda read: read(None))
    with pytest.raises(ToolError) as raised:
        server.get_process("tjsp-esaj", SEALED)
    assert str(raised.value).startswith("[password_required]")


def test_search_by_party_sends_its_key_and_reads_every_page_asked(monkeypatch):
    rows = (REAL / "tjal_cpopg_lista.html").read_bytes()
    sent = []

    def consult(session, portal, path, params=None, **kwargs):
        sent.append((path, params))
        return reply(rows, url=f"{HOST}/cpopg/search.do")

    monkeypatch.setattr(search, "consult", consult)
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    result = account.search_processes(None, "tjsp-esaj", "parte", "  Pessoa   Exemplo ", "1g", 1)
    path, params = sent[0]
    assert path == "cpopg/search.do"
    assert (params["cbPesquisa"], params["dadosConsulta.valorConsulta"]) == ("NMPARTE", "Pessoa Exemplo")
    assert result["returned"] == len(result["items"]) > 0 and result["instancia"] == "1g"


def test_search_in_the_second_instance_uses_its_form(monkeypatch):
    sent = []

    def consult(session, portal, path, params=None, **kwargs):
        sent.append((path, params))
        return reply((FIXTURES / "cposg_lista.html").read_bytes(), url=f"{HOST}/cposg/search.do")

    monkeypatch.setattr(search, "consult", consult)
    result = account.search_processes(None, "tjsp-esaj", "oab", "123.456/SP", "2g")
    assert sent[0][0] == "cposg/search.do"
    assert (sent[0][1]["cbPesquisa"], sent[0][1]["dePesquisa"]) == ("NUMOAB", "123456SP")
    assert result["consultation"] == "cposg"


def test_a_too_broad_term_asks_to_refine_and_keys_of_the_first_instance_stay_there(monkeypatch):
    monkeypatch.setattr(search, "consult", lambda *a, **k: reply(page("tjsp_cpopg_muitos_processos.html")))
    monkeypatch.setattr(common, "request", lambda *a, **k: pytest.fail("no CAPTCHA path for a too broad term"))
    with pytest.raises(ValueError, match="too many"):
        account.search_processes(None, "tjsp-esaj", "parte", "Instituto Exemplo", "1g")
    monkeypatch.setattr(search, "consult", lambda *a, **k: pytest.fail("refused before any request"))
    for by, term, instancia in (("cda", "123456", "2g"), ("parte", "ab", "1g"), ("nome", "Pessoa", "1g")):
        with pytest.raises(ValueError):
            account.search_processes(None, "tjsp-esaj", by, term, instancia)


def test_the_logged_in_list_keeps_its_old_answer_to_a_too_broad_page(monkeypatch):
    # esaj_list_processes (by OAB, logged in) never refused the term: it asks again with the page's token and ends in
    # captcha_required, as before the public search existed.
    sent = []

    def consult(session, portal, path, params=None, **kwargs):
        sent.append(path)
        return reply(page("tjsp_cpopg_muitos_processos.html"))

    monkeypatch.setattr(search, "consult", consult)
    monkeypatch.setattr(common, "request", lambda *a, **k: reply(b"<html></html>"))
    monkeypatch.setattr(search, "token_fields", lambda *a, **k: {})
    adapter = common.adapter_for("tjsp-esaj")
    with pytest.raises(common.EsajBlocked) as raised:
        account.oab_answer(None, "tjsp-esaj", adapter, "123456SP", 1)
    assert raised.value.reason == "captcha_required" and len(sent) == 2


@pytest.fixture
def office(tmp_path):
    folder = tmp_path / "acme"
    folder.mkdir()
    (folder / "portals.toml").write_text('[tjsp-esaj]\nmethod = "public"\n', encoding="utf-8")
    with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(tmp_path), "JURISYNC_CUSTOMER": "acme"}):
        yield tmp_path


def test_an_office_may_declare_the_e_saj_without_a_login(office):
    config = portals.esaj("tjsp-esaj")
    assert customers.declared_method(config) == customers.PUBLIC
    assert server.configured_portals() == ("tjsp-esaj",)
    with pytest.raises(MissingLogin, match="without a login"):
        server.cas.login("tjsp-esaj")


def test_public_is_refused_where_no_connector_serves_it(office):
    (office / "acme" / "portals.toml").write_text('[trf1-1g]\nmethod = "public"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="public"):
        customers.load_setup("acme")


def test_the_hosted_plan_offers_a_public_portal_with_nothing_to_store_or_check(office):
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", {})
    assert plan.portals == ["tjsp-esaj"] and plan.checks == [] and plan.skipped == {}
    assert "esaj" in plan.connectors
    assert f"tjsp-esaj: {provision.PUBLIC_NOTE}" in plan.notes


def test_a_portal_declared_public_never_gets_a_session_kept_from_an_earlier_login(office, monkeypatch):
    # The pool still holds the login made before the profile changed to "public": no tool may be handed it.
    monkeypatch.setattr(server.sessions, "run", lambda portal, read: read("sessao-autenticada-anterior"))
    with pytest.raises(ToolError) as raised:
        server.call("tjsp-esaj", lambda session: {"session": session})
    assert str(raised.value).startswith("[login_missing]") and "without a login" in str(raised.value)
    with pytest.raises(ToolError) as raised:
        server.open_document("tjsp-esaj", lambda session: {"session": session})
    assert str(raised.value).startswith("[login_missing]")
    sessions = []

    def load(session, portal, number, instancia, code, public=False):
        sessions.append(session)
        return {"instancia": instancia}

    monkeypatch.setattr(process, "load_process", load)
    monkeypatch.setattr(public, "run", lambda read: read("sessao-sem-login"))
    result = server.get_process("tjsp-esaj", NUMBER)
    assert sessions == ["sessao-sem-login"] and result["acesso"]["motivo"] == "login_missing"


def test_the_vault_of_a_public_portal_keeps_no_old_login(office):
    env = {
        "TJSP_ESAJ_USERNAME": "12345678909",
        "TJSP_ESAJ_PASSWORD": "senha-ficticia",
        "TJSP_ESAJ_CERT": "true",
        "DJEN_SEARCHES": "[]",
    }
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", env)
        values, files = provision.vault_content(plan, env)
    assert not any(name.startswith("TJSP_ESAJ_") for name in values)
    assert values == {"DJEN_SEARCHES": "[]"} and files == {}


PUBLIC_WITH_OPTIONAL = """
[tjsp-esaj]
method = "public"

[trf1-1g]
method = "password_totp"
secrets = ["PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA"]

[env]
optional = ["TJSP_ESAJ_PASSWORD", "TJSP_ESAJ_USERNAME", "TJSP_ESAJ_A1_PIN", "PJE_1G_USERNAME", "ESCRITORIO_CPF"]
"""
OLD_LOGIN = {
    "TJSP_ESAJ_USERNAME": "12345678909",
    "TJSP_ESAJ_PASSWORD": "senha-ficticia",
    "TJSP_ESAJ_A1_PIN": "pin-ficticio",
    "PJE_1G_USERNAME": "P1",
    "PJE_1G_PASSWORD": "senha-p1",
    "PJE_1G_2FA_DATA": "JBSWY3DPEHPK3PXP",
    "ESCRITORIO_CPF": "00000000000",
}


def test_the_vault_of_a_public_portal_keeps_no_old_login_even_if_env_lists_it(office):
    (office / "acme" / "portals.toml").write_text(PUBLIC_WITH_OPTIONAL, encoding="utf-8")
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", OLD_LOGIN)
        values, _ = provision.vault_content(plan, OLD_LOGIN)
    assert not any(name.startswith("TJSP_ESAJ_") for name in values)
    # The login portal and the office-wide names it reads stay.
    assert {"PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA", "ESCRITORIO_CPF"} <= set(values)


def test_import_bundle_of_a_public_portal_takes_none_of_its_credentials(office):
    from jurisync.hosted import cli

    (office / "acme" / "portals.toml").write_text(PUBLIC_WITH_OPTIONAL, encoding="utf-8")
    alone = cli.wanted_names(["tjsp-esaj"], "acme")
    both = cli.wanted_names(["tjsp-esaj", "trf1-1g"], "acme")
    assert not any(name.startswith("TJSP_ESAJ_") for name in alone | both)
    assert {"PJE_1G_USERNAME", "PJE_1G_PASSWORD", "ESCRITORIO_CPF"} <= both
    values, _ = cli.normalize(OLD_LOGIN, {}, alone)
    assert not any(name.startswith("TJSP_ESAJ_") for name in values)


def rows(page, count=25, padding=120):
    """``count`` consultation rows of ``page``, each about as long as a real one (~430 characters with the default
    ``padding``)."""
    return [
        {
            "processNumber": f"{page:07d}-00.2026.8.26.{index:04d}",
            "codigo": f"P{page}X{index}",
            "foro": "1",
            "partes": [{"pole": "active", "role": "Reqte", "name": f"Pessoa Exemplo {index}"}],
            "parte": {"papel": "Reqte", "nome": f"Pessoa Exemplo {index}"},
            "classe": "Procedimento Comum Cível " + "x" * padding,
            "assunto": "Indenização por Dano Moral " + "y" * padding,
            "recebidoEm": "2026-11-27",
            "local": "Foro Central Cível - 1ª Vara Cível",
        }
        for index in range(count)
    ]


def test_a_long_search_stops_within_the_answer_budget_and_says_where_to_go_on(monkeypatch):
    from jurisync.core.responses import BUDGET, compact

    asked = []

    def answer(session, portal, adapter, term, page, application, kind, **options):
        asked.append(page)
        return rows(page), 500, None

    monkeypatch.setattr(account, "oab_answer", answer)
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    result = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 20)
    assert len(compact(result)) <= BUDGET
    assert 1 < len(asked) < 20 and result["returned"] == 25 * len(asked)
    assert result["next"] == {"page": asked[-1] + 1, "offset": 0, "check": printed(range(1, asked[-1] + 1))}
    assert result["total"] == 500
    item = result["items"][0]
    assert item["parties"] == [{"pole": "active", "role": "Reqte", "name": "Pessoa Exemplo 0"}]
    assert "partes" not in item and "parte" not in item
    # next.page goes on from there; the last page ends the search.
    asked.clear()
    check = printed(range(1, 19))
    result = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 20, page=19, check=check)
    # The pages before are read again only to know the processes they already gave.
    assert asked == list(range(1, 21)) and result["next"] is None and result["returned"] == 50


def printed(numbers, *extra):
    """next.check of a search that listed every row of the pages ``numbers`` (``rows``) and then ``extra``."""
    keys = [account.row_key(row) for number in numbers for row in rows(number)] + [
        account.row_key(row) for row in extra
    ]
    return account.walked_check("parte", "Pessoa Exemplo", "1g", keys)


def walk(monkeypatch, pages, max_pages):
    """Every answer of a search followed through next until it ends, over ``pages`` (page -> rows)."""
    from jurisync.core.responses import BUDGET, compact

    def answer(session, portal, adapter, term, page, application, kind, **options):
        return pages[page], sum(len(page_rows) for page_rows in pages.values()), None

    monkeypatch.setattr(account, "oab_answer", answer)
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    arguments, answers = {"page": 1, "offset": 0}, []
    while arguments:
        result = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", max_pages, **arguments)
        assert len(compact(result)) <= BUDGET, len(compact(result))
        answers.append(result)
        arguments = result["next"]
    return answers


def given(answers):
    return [item["codigo"] for result in answers for item in result["items"]]


def expected(pages):
    return [row["codigo"] for page_rows in pages.values() for row in page_rows]


def test_a_second_page_larger_than_the_first_is_cut_by_rows_and_next_gives_exactly_the_rest(monkeypatch):
    # Seen in review: two pages of 25, the second about twice as long, gave 74.674 characters for a 60.000 budget.
    pages = {1: rows(1, padding=330), 2: rows(2, padding=900)}
    answers = walk(monkeypatch, pages, 2)
    assert len(answers) > 1
    assert answers[0]["next"]["page"] == 2 and 0 < answers[0]["next"]["offset"] < 25
    assert given(answers) == expected(pages)  # none lost, none repeated, in the portal's order


def test_a_first_page_too_large_for_one_answer_is_cut_too(monkeypatch):
    pages = {1: rows(1, padding=1500), 2: rows(2)}
    answers = walk(monkeypatch, pages, 1)
    shown = answers[0]["returned"]
    assert answers[0]["next"] == {"page": 1, "offset": shown, "check": printed((), *pages[1][:shown])} and shown < 25
    assert given(answers) == expected(pages)


def test_a_row_the_next_page_repeats_is_given_once_when_next_is_followed(monkeypatch):
    # Seen in review: the portal repeats the last process of a page at the top of the next; with maxPages=1 it was
    # given twice, since each call forgot the rows of the one before.
    first, second = rows(1), rows(2)
    second.insert(0, dict(first[-1]))
    pages = {1: first, 2: second[:25], 3: second[25:] + rows(3, count=5)}
    for max_pages in (1, 3):
        answers = walk(monkeypatch, pages, max_pages)
        assert given(answers) == [row["codigo"] for row in first + second[1:] + rows(3, count=5)], max_pages


def test_a_page_of_repeats_only_does_not_end_the_search(monkeypatch):
    # Seen in review: a page whose rows were all given before ended the search before the pages after it.
    first = rows(1)
    pages = {1: first, 2: [dict(row) for row in reversed(first)], 3: rows(3)}
    for max_pages in (1, 3):
        answers = walk(monkeypatch, pages, max_pages)
        assert given(answers) == expected({1: first, 3: pages[3]}), max_pages


def test_a_page_the_portal_answers_again_past_the_end_ends_the_search(monkeypatch):
    def answer(session, portal, adapter, term, page, application, kind, **options):
        return (rows(1) if page == 1 else rows(2, count=5)), 30, None

    monkeypatch.setattr(account, "oab_answer", answer)
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    check = printed((1,), *rows(2, count=5))
    result = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 5, page=3, check=check)
    assert result["returned"] == 0 and result["next"] is None


def test_a_page_the_portal_repeats_does_not_hide_the_pages_after_it(monkeypatch):
    # Seen in review: pages A, A, B ended at the second page and lost B.
    first, third = rows(1), rows(3)
    pages = {1: first, 2: [dict(row) for row in first], 3: third}
    for max_pages in (1, 2, 3):
        answers = walk(monkeypatch, pages, max_pages)
        assert given(answers) == expected({1: first, 3: third}), max_pages


def test_a_process_given_two_pages_before_is_not_given_again(monkeypatch):
    # Seen in review: pages A, B, A gave the processes of A twice (only the page before was looked at).
    first, second = rows(1), rows(2)
    pages = {1: first, 2: second, 3: [dict(row) for row in first]}
    for max_pages in (1, 2, 3):
        answers = walk(monkeypatch, pages, max_pages)
        assert given(answers) == expected({1: first, 2: second}), max_pages


def test_no_single_row_outgrows_the_answer(monkeypatch):
    from jurisync.core.responses import BUDGET, compact

    # Seen in review: a synthetic 65.000-character subject gave a 65.135-character answer.
    huge = rows(1, count=2)
    huge[0]["assunto"] = "z" * 65_000
    huge[1]["partes"] = [
        {"pole": "passive", "role": "Reqdo", "name": f"Pessoa {index} " + "n" * 1_900} for index in range(80)
    ]
    huge[1]["classe"] = "c" * 70_000
    answers = walk(monkeypatch, {1: huge}, 1)
    for result in answers:
        assert len(compact(result)) <= BUDGET
    items = [item for result in answers for item in result["items"]]
    assert [item["codigo"] for item in items] == ["P1X0", "P1X1"]
    assert items[0]["truncated"]["assunto"] == {"shown": account.FIELD_LIMIT, "total": 65_000}
    assert len(items[0]["assunto"]) == account.FIELD_LIMIT
    assert items[1]["truncated"]["classe"]["total"] == 70_000
    assert 0 < items[1]["truncated"]["parties"]["shown"] < 80 == items[1]["truncated"]["parties"]["total"]


def test_the_truncated_summary_does_not_grow_with_the_parties_cut(monkeypatch):
    from jurisync.core.responses import BUDGET, compact

    # Seen in review: a row of parties with long names gave 73.108 characters with no party shown, the cuts of the
    # parties left out still listed one by one in truncated.
    huge = rows(1, count=1)
    huge[0]["partes"] = [
        {"pole": "passive", "role": "R" * 2_500, "name": f"Pessoa {index} " + "n" * 2_500} for index in range(3_000)
    ]
    for field in ("classe", "assunto", "local", "recebidoEm", "foro"):
        huge[0][field] = field[0] * 70_000
    answers = walk(monkeypatch, {1: huge}, 1)
    assert len(answers) == 1 and len(compact(answers[0])) <= BUDGET
    truncated = answers[0]["items"][0]["truncated"]
    assert len(compact(truncated)) < 500
    assert truncated["parties"]["total"] == 3_000 and truncated["parties"]["textFields"] == 6_000
    assert 0 < truncated["parties"]["shown"] < 3_000 and truncated["assunto"]["total"] == 70_000


def worst_case():
    """A process far over the answer budget: long texts everywhere, thousands of movements, many parties and lawyers."""
    lawyer = "Advogado Exemplo " + "a" * 300
    return {
        "instancia": "1g",
        "processNumber": NUMBER,
        "fields": {"classeProcesso": "c" * 90_000, "assuntoProcesso": "Assunto"},
        "parties": [
            {"pole": "passive", "role": "Reqdo", "name": f"Pessoa {index} " + "n" * 600, "advogados": [lawyer] * 50}
            for index in range(100)
        ]
        + [{"pole": "active", "role": "Reqte", "name": "Pessoa Longa", "advogados": ["b" * 5_000] * 3_000}],
        "movements": [
            {"date": "2026-11-27", "text": f"Movimento {index} " + "m" * (30_000 if index % 500 == 0 else 400)}
            for index in range(5_000)
        ],
        "incidentes": [{"numero": NUMBER, "classe": f"Incidente {index} " + "i" * 300} for index in range(500)],
        "audiencias": [{"data": "2027-01-10", "tipo": "Conciliação"}],
    }


def logged_in(monkeypatch, detail):
    def run(portal, read):
        return {**detail, "ciencia": {"estado": "nenhuma"}}

    monkeypatch.setattr(server.sessions, "run", run)
    monkeypatch.setattr(public, "run", lambda read: pytest.fail("no public read with a working login"))


def anonymous(monkeypatch, detail):
    no_login(monkeypatch)
    monkeypatch.setattr(process, "load_process", lambda *a, **k: detail)
    monkeypatch.setattr(public, "run", lambda read: read(None))


def follow(number=NUMBER):
    """Every answer of esaj_get_process followed through next until it ends."""
    from jurisync.core.responses import BUDGET, compact

    answers, arguments = [], {}
    while arguments is not None:
        result = server.get_process("tjsp-esaj", number, **arguments)
        assert len(compact(result)) <= BUDGET, len(compact(result))
        answers.append(result)
        assert len(answers) < 1_000
        arguments = result["next"]
    return answers


@pytest.mark.parametrize("route", [logged_in, anonymous])
def test_get_process_stays_within_the_budget_and_next_gives_every_row_once_in_order(monkeypatch, route):
    # Seen in review: 100 synthetic parties gave a 72.066-character public answer; with a login, a process with many
    # movements had no ceiling at all.
    detail = worst_case()
    route(monkeypatch, detail)
    answers = follow()
    assert len(answers) > 2
    keys = list(process.ROWS)
    given = [(key, row) for result in answers for key in keys for row in result.get(key) or []]
    wanted = [(key, row) for key in keys for row in detail.get(key) or []]
    assert len(given) == len(wanted) == answers[0]["total"] == sum(result["returned"] for result in answers)
    # The same rows once each, in reading order: parties, then movements, then the sections.
    assert [
        (key, (row.get("name") or row.get("text") or row.get("classe") or row.get("tipo"))[:30]) for key, row in given
    ] == [
        (key, (row.get("name") or row.get("text") or row.get("classe") or row.get("tipo"))[:30]) for key, row in wanted
    ]
    for result in answers:
        assert result["ciencia"]["estado"] == "nenhuma"
        assert len(result["fields"]["classeProcesso"]) == account.FIELD_LIMIT
        assert result["truncated"]["fields"] == {"classeProcesso": {"shown": account.FIELD_LIMIT, "total": 90_000}}
        assert ("acesso" in result) == (route is anonymous)
    movements = [row for _key, row in given if _key == "movements"]
    assert movements[0]["truncated"] == {
        "text": {"shown": account.FIELD_LIMIT, "total": len(detail["movements"][0]["text"])}
    }
    assert len(movements[0]["text"]) == account.FIELD_LIMIT and "truncated" not in movements[1]
    assert movements[1] == detail["movements"][1]
    # A party whose lawyers alone outgrow the answer keeps those that fit and says how many it had.
    long = next(row for key, row in given if key == "parties" and row["name"] == "Pessoa Longa")
    assert long["truncated"]["advogados"]["total"] == 3_000
    assert 0 < long["truncated"]["advogados"]["shown"] == len(long["advogados"]) < 3_000
    assert long["truncated"]["advogados"]["textFields"] == 3_000
    assert "truncated" not in given[0][1]  # a name under FIELD_LIMIT stays whole


@pytest.mark.parametrize("route", [logged_in, anonymous])
def test_a_small_process_comes_whole_in_one_answer(monkeypatch, route):
    detail = {
        "instancia": "1g",
        "processNumber": NUMBER,
        "fields": {"classeProcesso": "Procedimento Comum Cível"},
        "parties": [{"pole": "active", "role": "Reqte", "name": "Pessoa Exemplo", "advogados": []}],
        "movements": [{"date": "2026-11-27", "text": "Conclusos para decisão", "documents": []}],
    }
    route(monkeypatch, detail)
    result = server.get_process("tjsp-esaj", NUMBER)
    assert result["returned"] == result["total"] == 2 and result["next"] is None and "truncated" not in result
    assert result["parties"] == detail["parties"] and result["movements"] == detail["movements"]


def test_movements_cut_by_the_portal_paging_leave_the_total_unknown(monkeypatch):
    detail = {"instancia": "1g", "processNumber": NUMBER, "fields": {}, "parties": [], "movementsTruncated": True}
    detail["movements"] = [{"date": "2026-11-27", "text": "Movimento"}]
    logged_in(monkeypatch, detail)
    result = server.get_process("tjsp-esaj", NUMBER)
    assert result["total"] is None and result["returned"] == 1 and result["movementsTruncated"] is True


def changing(monkeypatch, pages):
    """The portal answering ``pages`` (page -> rows), which the test changes between calls."""

    def answer(session, portal, adapter, term, page, application, kind, **options):
        return pages.get(page, []), sum(len(page_rows) for page_rows in pages.values()), None

    monkeypatch.setattr(account, "oab_answer", answer)
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    return lambda **arguments: account.search_processes(
        None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1, **arguments
    )


@pytest.mark.parametrize("change", ["in_at_the_top", "out_of_the_top", "out_of_the_cut_page"])
def test_a_list_that_changed_between_calls_fails_instead_of_skipping_or_repeating_a_process(monkeypatch, change):
    # Seen in review: next {page, offset} re-reads the pages before to dedupe, but a process leaving or coming in at
    # the top between the calls shifted every row, and the next call skipped or repeated one.
    from jurisync.core.errors import InputError

    for padding in (120, 1500):  # next on a new page, and next inside a page cut by rows
        pages = {1: rows(1, padding=padding), 2: rows(2, padding=padding), 3: rows(3, count=3)}
        search = changing(monkeypatch, pages)
        cursor = search()["next"]
        assert cursor["check"] and len(cursor["check"]) == 12
        if change == "in_at_the_top":
            pages[1] = rows(9, count=1) + pages[1][:-1]
        elif change == "out_of_the_top":
            pages[1] = pages[1][1:] + pages[2][:1]
        elif cursor["offset"]:  # the last row given, on the page next goes on
            del pages[cursor["page"]][cursor["offset"] - 1]
        else:  # the last row given, at the end of the page before
            del pages[cursor["page"] - 1][-1]
        with pytest.raises(InputError) as raised:
            search(**cursor)
        assert raised.value.code == "results_changed" and "do início" in raised.value.next_step, (change, padding)


def test_a_list_that_did_not_change_goes_on_and_a_cursor_without_its_check_is_refused(monkeypatch):
    from jurisync.core.errors import InputError

    search = changing(monkeypatch, {1: rows(1, padding=1500), 2: rows(2)})
    cursor = search()["next"]
    assert search(**cursor)["items"][0]["codigo"] == f"P1X{cursor['offset']}"
    for check in (None, "0" * 12, cursor["check"][:-1]):
        with pytest.raises(InputError) as raised:
            search(**{**cursor, "check": check})
        assert raised.value.code == ("results_changed" if check == "0" * 12 else "invalid_input"), check
    # Another term with the same cursor: the print covers the search too.
    with pytest.raises(InputError, match="results changed"):
        account.search_processes(None, "tjsp-esaj", "parte", "Outra Pessoa", "1g", 1, **cursor)


def test_a_process_leaving_between_reread_and_next_page_fails_with_results_changed(monkeypatch):
    # Seen in review: in a 26-process search, re-reading page 1 saw 25 and total 26; a process leaving before page 2
    # shifted the 26th onto page 1 and page 2 came back empty (or clamped), ending silently with returned=0, next=None.
    from jurisync.core.errors import InputError

    page1, page2 = rows(1), rows(2, count=1)
    for page2_reply in (
        ([], 25),
        ([], 26),
        ([], None),
        (list(page1), 26),
        (list(page1), None),
        (page1[1:] + page2, 25),
        (page1[1:] + page2, 26),
        (page1[1:] + page2, None),
    ):
        calls = []

        def answer(session, portal, adapter, term, page, application, kind, _reply=page2_reply, _calls=calls, **kw):
            _calls.append(page)
            if page == 1:
                return page1, 26, None
            if len(_calls) == 2:  # first call only reads page 1; second call reads page 1 then page 2
                return _reply[0], _reply[1], None
            return page2, 26, None

        monkeypatch.setattr(account, "oab_answer", answer)
        monkeypatch.setattr(account, "LIST_PAUSE", 0)
        first = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1)
        assert first["returned"] == 25 and first["total"] == 26 and first["next"]["page"] == 2
        calls.clear()
        with pytest.raises(InputError) as raised:
            account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1, **first["next"])
        assert raised.value.code == "results_changed" and "do início" in raised.value.next_step, page2_reply

    # A stable last page (1 item left on page 2, with or without count) finishes cleanly.
    for count in (26, None):
        monkeypatch.setattr(
            account,
            "oab_answer",
            lambda session, portal, adapter, term, page, application, kind, _c=count, **kw: (
                (page1, 26, None) if page == 1 else (page2, _c, None)
            ),
        )
        first = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1)
        second = account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1, **first["next"])
        assert second["returned"] == 1 and second["total"] == 26 and second["next"] is None, count


def test_cursor_reread_has_a_page_cap_refused_before_any_request(monkeypatch):
    monkeypatch.setattr(account, "oab_answer", lambda *a, **k: pytest.fail("refused before any request"))
    for bad_page in (0, -1, True, account.MAX_LIST_PAGES + 1, 500):
        with pytest.raises(ValueError, match="page"):
            account.search_processes(
                None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1, page=bad_page, check="0" * 12
            )

    # Reaching the last allowed page stops cleanly without emitting an unreachable next.page.
    monkeypatch.setattr(account, "oab_answer", lambda *a, **k: (rows(a[4]), (account.MAX_LIST_PAGES + 5) * 25, None))
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    check = printed(range(1, account.MAX_LIST_PAGES))
    result = account.search_processes(
        None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1, page=account.MAX_LIST_PAGES, check=check
    )
    assert result["returned"] == 25 and result["next"] is None


def test_an_offset_out_of_a_page_is_refused():
    for offset in (-1, 25, True):
        with pytest.raises(ValueError, match="offset"):
            account.search_processes(None, "tjsp-esaj", "parte", "Pessoa Exemplo", "1g", 1, 1, offset)


def test_the_public_fixtures_carry_no_valid_process_number():
    pattern = re.compile(r"\d{7}-(\d{2})\.\d{4}\.\d\.\d{2}\.\d{4}")
    for name in (
        "tjsp_cpopg_show_cumprimento.html",
        "tjsp_cpopg_show_sigiloso.html",
        "tjsp_cpopg_muitos_processos.html",
    ):
        found = pattern.findall(page(name).decode("utf-8"))
        assert all(digits == "00" for digits in found), name


ONLY_PUBLIC = """
[tjsp-esaj]
method = "public"

[env]
optional = ["ESAJ_A1_P12", "ESAJ_A1_PIN", "TJSP_ESAJ_A1_PIN", "PJE_A1_P12", "PJE_A1_PIN", "ESCRITORIO_CPF"]
"""


def test_a_profile_with_only_the_public_e_saj_stores_no_certificate_pin_or_setting(office):
    # Seen in review: ESAJ_A1_P12/ESAJ_A1_PIN listed in [env].optional went to the vault, and an old QR whose file
    # was removed stopped the provisioning before the filter.
    folder = office / "acme"
    (folder / "portals.toml").write_text(ONLY_PUBLIC, encoding="utf-8")
    (folder / "a1.p12").write_bytes(b"certificado-ficticio")
    env = {
        "ESAJ_A1_P12": "a1.p12",
        "ESAJ_A1_PIN": "pin-ficticio",
        "TJSP_ESAJ_A1_PIN": "pin-ficticio",
        "PJE_A1_P12": "a1.p12",
        "PJE_A1_PIN": "pin-ficticio",
        "TJSP_ESAJ_CERT": "true",
        "TJSP_ESAJ_2FA_QR": "qr-removido.png",
        "ESCRITORIO_CPF": "00000000000",
    }
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", env)
        values, files = provision.vault_content(plan, env)
    assert values == {"ESCRITORIO_CPF": "00000000000"} and files == {}


def test_import_bundle_of_a_public_portal_keeps_none_of_its_settings_or_certificates(office, monkeypatch, tmp_path):
    # Seen in review: import-bundle --portal kept TJSP_ESAJ_CERT through normalize's exception for settings.
    import contextlib

    from jurisync.hosted import cli

    (office / "acme" / "portals.toml").write_text(ONLY_PUBLIC, encoding="utf-8")
    env = {
        "TJSP_ESAJ_CERT": "true",
        "TJSP_ESAJ_OTP_PROFILE_INDEX": "1",
        "ESAJ_A1_PIN": "pin-ficticio",
        "PJE_A1_PIN": "pin-ficticio",
        "ESCRITORIO_CPF": "00000000000",
    }
    opened = {"env": env, "file_vars": {"ESAJ_A1_P12": "a1.p12"}, "files": {"a1.p12": b"certificado-ficticio"}}
    merged = []
    monkeypatch.setattr(cli, "open_store", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(cli, "open_vault", lambda: None)
    monkeypatch.setattr(
        cli, "require_existing", lambda store, tenant: {"id": "acme", "customer": "acme", "mode": "vault"}
    )
    monkeypatch.setattr(cli.credentials_bundle, "unseal", lambda text, passphrase: opened)
    monkeypatch.setattr(
        cli, "merge", lambda vault, tenant, values, files, say, **options: merged.append((values, files))
    )
    bundle, secret = tmp_path / "pacote.txt", tmp_path / "senha.txt"
    bundle.write_text("selado", encoding="utf-8")
    secret.write_text("senha-ficticia", encoding="utf-8")
    for portal in (["tjsp-esaj"], None):
        merged.clear()
        args = mock.Mock(tenant="acme", passphrase_file=str(secret), bundle=str(bundle), portal=portal)
        cli.import_bundle(args, print)
        values, files = merged[0]
        assert not any(name.startswith(("TJSP_ESAJ_", "ESAJ_", "PJE_A1_")) for name in values | files), portal


class FakeVault:
    def __init__(self, values, files):
        self.values, self.files = dict(values), dict(files)

    def get(self, tenant):
        return dict(self.values), dict(self.files)

    def put(self, tenant, values, files=None):
        self.values, self.files = dict(values), dict(files or {})

    def locked(self, tenant):
        import contextlib

        return contextlib.nullcontext()


def import_into(monkeypatch, tmp_path, vault, env, portal=None, check=False):
    import contextlib

    from jurisync.hosted import cli

    monkeypatch.setattr(cli, "open_store", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(cli, "open_vault", lambda: vault)
    monkeypatch.setattr(
        cli, "require_existing", lambda store, tenant: {"id": "acme", "customer": "acme", "mode": "vault"}
    )
    monkeypatch.setattr(cli.credentials_bundle, "unseal", lambda text, passphrase: {"env": env, "file_vars": {}})
    monkeypatch.setattr(cli, "run_check", lambda *a, **k: pytest.fail("a portal without a login has no login to check"))
    bundle, secret = tmp_path / "pacote.txt", tmp_path / "senha.txt"
    bundle.write_text("selado", encoding="utf-8")
    secret.write_text("senha-ficticia", encoding="utf-8")
    said = []
    args = mock.Mock(
        tenant="acme",
        passphrase_file=str(secret),
        bundle=str(bundle),
        portal=portal,
        check=check,
        replace_renewed=False,
    )
    cli.import_bundle(args, said.append)
    return said


def test_import_bundle_drops_what_the_vault_kept_of_a_portal_now_public(office, monkeypatch, tmp_path):
    # Seen in review: an office moving from the login to "public" kept its old e-SAJ password in the vault.
    (office / "acme" / "portals.toml").write_text(ONLY_PUBLIC, encoding="utf-8")
    vault = FakeVault(
        {
            "TJSP_ESAJ_USERNAME": "usuario-ficticio",
            "TJSP_ESAJ_PASSWORD": "senha-ficticia",
            "TJSP_ESAJ_CERT": "true",
            "ESAJ_A1_PIN": "pin-ficticio",
            "ESCRITORIO_CPF": "00000000000",
        },
        {"ESAJ_A1_P12": b"certificado-ficticio"},
    )
    for portal in (["tjsp-esaj"], None):
        said = import_into(monkeypatch, tmp_path, vault, {"ESCRITORIO_CPF": "00000000000"}, portal)
        assert vault.values == {"ESCRITORIO_CPF": "00000000000"} and vault.files == {}, portal
    assert not any("removidos" in line for line in said)  # the second import has nothing left to remove


def test_import_bundle_check_of_a_public_portal_writes_without_a_login_to_check(office, monkeypatch, tmp_path):
    # Seen in review: --check --portal tjsp-esaj tried to validate a login on the public portal and stopped.
    (office / "acme" / "portals.toml").write_text(ONLY_PUBLIC, encoding="utf-8")
    vault = FakeVault({"TJSP_ESAJ_PASSWORD": "senha-ficticia"}, {})
    said = import_into(monkeypatch, tmp_path, vault, {"ESCRITORIO_CPF": "00000000000"}, ["tjsp-esaj"], check=True)
    assert vault.values == {"ESCRITORIO_CPF": "00000000000"}
    assert any("tjsp-esaj: sem login" in line for line in said)
    assert any("removidos do cofre (portal sem login): TJSP_ESAJ_PASSWORD" in line for line in said)


MIXED = """
[tjsp-esaj]
method = "public"

[tjal-esaj]
method = "{method}"
secrets = {secrets}

[env]
optional = ["ESAJ_A1_P12", "ESAJ_A1_PIN"]
"""
PASSWORD = MIXED.format(method="password_totp", secrets='["TJAL_ESAJ_USERNAME", "TJAL_ESAJ_PASSWORD"]')
CERTIFICATE = MIXED.format(
    method="certificate_challenge", secrets='["ESAJ_A1_P12|PJE_A1_P12", "ESAJ_A1_PIN|PJE_A1_PIN"]'
)


def test_import_bundle_drops_the_e_saj_a1_when_the_e_saj_left_logs_in_with_a_password(office, monkeypatch, tmp_path):
    # Seen in review: TJSP moved to "public" with TJAL on a password kept ESAJ_A1_P12/ESAJ_A1_PIN in the vault, the
    # ESAJ_ prefix counting as shared with TJAL, which reads no certificate.
    (office / "acme" / "portals.toml").write_text(PASSWORD, encoding="utf-8")
    account = {"TJAL_ESAJ_USERNAME": "usuario-ficticio", "TJAL_ESAJ_PASSWORD": "senha-ficticia"}
    vault = FakeVault({**account, "ESAJ_A1_PIN": "pin-ficticio"}, {"ESAJ_A1_P12": b"certificado-ficticio"})
    said = import_into(monkeypatch, tmp_path, vault, {}, ["tjsp-esaj"], check=True)
    assert vault.values == account and vault.files == {}
    assert any("ESAJ_A1_P12" in line and "ESAJ_A1_PIN" in line for line in said if "removidos" in line)


def test_import_bundle_keeps_the_e_saj_a1_while_an_e_saj_left_logs_in_with_the_certificate(
    office, monkeypatch, tmp_path
):
    (office / "acme" / "portals.toml").write_text(CERTIFICATE, encoding="utf-8")
    vault = FakeVault({"ESAJ_A1_PIN": "pin-ficticio"}, {"ESAJ_A1_P12": b"certificado-ficticio"})
    import_into(monkeypatch, tmp_path, vault, {}, ["tjsp-esaj"], check=True)
    assert vault.values == {"ESAJ_A1_PIN": "pin-ficticio"} and vault.files == {"ESAJ_A1_P12": b"certificado-ficticio"}


@pytest.mark.parametrize(("profile", "kept"), [(PASSWORD, False), (CERTIFICATE, True)])
def test_provisioning_stores_the_e_saj_a1_only_for_an_e_saj_on_the_certificate(office, profile, kept):
    folder = office / "acme"
    (folder / "portals.toml").write_text(profile, encoding="utf-8")
    (folder / "a1.p12").write_bytes(b"certificado-ficticio")
    env = {
        "ESAJ_A1_P12": "a1.p12",
        "ESAJ_A1_PIN": "pin-ficticio",
        "TJAL_ESAJ_USERNAME": "usuario-ficticio",
        "TJAL_ESAJ_PASSWORD": "senha-ficticia",
    }
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", env)
        values, files = provision.vault_content(plan, env)
    assert ("ESAJ_A1_PIN" in values, "ESAJ_A1_P12" in files) == (kept, kept)


PASSWORD_WITH_OLD_A1_SECRETS = MIXED.format(
    method="password_totp",
    secrets='["TJAL_ESAJ_USERNAME", "TJAL_ESAJ_PASSWORD", "ESAJ_A1_P12|PJE_A1_P12", "ESAJ_A1_PIN|PJE_A1_PIN"]',
)


def test_password_portal_with_old_a1_secrets_still_drops_unused_a1(office, monkeypatch, tmp_path):
    # Seen in review: TJSP public + TJAL on password still listing ESAJ_A1_P12/ESAJ_A1_PIN in secrets kept the A1.
    folder = office / "acme"
    (folder / "portals.toml").write_text(PASSWORD_WITH_OLD_A1_SECRETS, encoding="utf-8")
    (folder / "a1.p12").write_bytes(b"certificado-ficticio")
    account_vars = {"TJAL_ESAJ_USERNAME": "usuario-ficticio", "TJAL_ESAJ_PASSWORD": "senha-ficticia"}
    vault = FakeVault(
        {**account_vars, "ESAJ_A1_PIN": "pin-ficticio", "PJE_A1_PIN": "pin-compartilhado"},
        {"ESAJ_A1_P12": b"certificado-ficticio", "PJE_A1_P12": b"certificado-compartilhado"},
    )
    import_into(monkeypatch, tmp_path, vault, {}, ["tjsp-esaj"], check=True)
    assert vault.values == account_vars and vault.files == {}

    env = {**account_vars, "ESAJ_A1_P12": "a1.p12", "ESAJ_A1_PIN": "pin-ficticio"}
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", env)
        values, files = provision.vault_content(plan, env)
    assert values == account_vars and files == {}


PUBLIC_OLD_SECRETS_WITH_CERT_SHARED_PIN = """
[tjsp-esaj]
method = "public"
secrets = ["ESAJ_A1_P12|PJE_A1_P12", "ESAJ_A1_PIN|PJE_A1_PIN"]

[tjal-esaj]
method = "certificate_challenge"
secrets = ["ESAJ_A1_P12"]

[env]
optional = ["PJE_A1_PIN"]
"""


def test_certificate_portal_keeps_shared_pin_even_when_public_portal_keeps_old_secrets(office, monkeypatch, tmp_path):
    # Seen in review: TJSP public (keeping old A1 groups in secrets) + TJAL on certificate using ESAJ_A1_P12 with
    # shared PJE_A1_PIN dropped PJE_A1_PIN, leaving TJAL without a configured certificate.
    from jurisync.core import certificate

    folder = office / "acme"
    (folder / "portals.toml").write_text(PUBLIC_OLD_SECRETS_WITH_CERT_SHARED_PIN, encoding="utf-8")
    (folder / "a1.p12").write_bytes(b"certificado-ficticio")
    vault = FakeVault(
        {"TJSP_ESAJ_USERNAME": "usuario-antigo", "PJE_A1_PIN": "pin-compartilhado"},
        {"ESAJ_A1_P12": b"certificado-ficticio"},
    )
    import_into(monkeypatch, tmp_path, vault, {}, ["tjsp-esaj"], check=True)
    assert vault.values == {"PJE_A1_PIN": "pin-compartilhado"}
    assert vault.files == {"ESAJ_A1_P12": b"certificado-ficticio"}
    with credentials.scope("acme", vault.values, vault.files):
        assert certificate.credential_names("ESAJ") == ("ESAJ_A1_P12", "PJE_A1_PIN")
        assert certificate.is_configured("ESAJ")

    env = {"TJSP_ESAJ_USERNAME": "usuario-antigo", "ESAJ_A1_P12": "a1.p12", "PJE_A1_PIN": "pin-compartilhado"}
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", env)
        values, files = provision.vault_content(plan, env)
    assert values == {"PJE_A1_PIN": "pin-compartilhado"} and files == {"ESAJ_A1_P12": b"certificado-ficticio"}


PUBLIC_WITH_CERT_UNDECLARED_SHARED_PIN = """
[tjsp-esaj]
method = "public"
secrets = ["ESAJ_A1_P12|PJE_A1_P12", "ESAJ_A1_PIN|PJE_A1_PIN"]

[tjal-esaj]
method = "certificate_challenge"
secrets = ["ESAJ_A1_P12"]
"""


def test_first_vault_load_keeps_shared_pin_for_certificate_portal_even_without_env_declaration(
    office, monkeypatch, tmp_path
):
    # Seen in review: with TJSP public and TJAL on certificate_* omitting PJE_A1_PIN from secrets and [env],
    # provisioning and import-bundle --portal tjal-esaj wrote ESAJ_A1_P12 without PJE_A1_PIN.
    import contextlib

    from jurisync.core import certificate
    from jurisync.hosted import cli

    folder = office / "acme"
    (folder / "portals.toml").write_text(PUBLIC_WITH_CERT_UNDECLARED_SHARED_PIN, encoding="utf-8")
    (folder / "a1.p12").write_bytes(b"certificado-ficticio")

    assert {"PJE_A1_P12", "PJE_A1_PIN", "ESAJ_A1_P12", "ESAJ_A1_PIN"} <= cli.wanted_names(["tjal-esaj"], "acme")

    env = {"ESAJ_A1_P12": "a1.p12", "PJE_A1_PIN": "pin-compartilhado"}
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", env)
        values, files = provision.vault_content(plan, env)
    assert values == {"PJE_A1_PIN": "pin-compartilhado"}
    assert files == {"ESAJ_A1_P12": b"certificado-ficticio"}
    with credentials.scope("acme", values, files):
        assert certificate.credential_names("ESAJ") == ("ESAJ_A1_P12", "PJE_A1_PIN")
        assert certificate.is_configured("ESAJ")

    vault = FakeVault({}, {})
    opened = {
        "env": {"PJE_A1_PIN": "pin-compartilhado"},
        "file_vars": {"ESAJ_A1_P12": "a1.p12"},
        "files": {"a1.p12": b"certificado-ficticio"},
    }
    monkeypatch.setattr(cli, "open_store", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(cli, "open_vault", lambda: vault)
    monkeypatch.setattr(
        cli, "require_existing", lambda store, tenant: {"id": "acme", "customer": "acme", "mode": "vault"}
    )
    monkeypatch.setattr(cli.credentials_bundle, "unseal", lambda text, passphrase: opened)
    bundle, secret = tmp_path / "pacote.txt", tmp_path / "senha.txt"
    bundle.write_text("selado", encoding="utf-8")
    secret.write_text("senha-ficticia", encoding="utf-8")
    args = mock.Mock(
        tenant="acme",
        passphrase_file=str(secret),
        bundle=str(bundle),
        portal=["tjal-esaj"],
        check=False,
        replace_renewed=False,
    )
    cli.import_bundle(args, lambda *a: None)
    assert vault.values == {"PJE_A1_PIN": "pin-compartilhado"}
    assert vault.files == {"ESAJ_A1_P12": b"certificado-ficticio"}
    with credentials.scope("acme", vault.values, vault.files):
        assert certificate.is_configured("ESAJ")


def test_plan_does_not_require_legacy_a1_secrets_for_password_portal(office):
    # Seen in review: with TJSP public and TJAL on password_totp still listing old A1 groups in secrets,
    # removing the unused A1 values from .env caused plan_office to skip TJAL even with username and password set.
    from jurisync.hosted import cli

    (office / "acme" / "portals.toml").write_text(PASSWORD_WITH_OLD_A1_SECRETS, encoding="utf-8")
    account_vars = {"TJAL_ESAJ_USERNAME": "usuario-ficticio", "TJAL_ESAJ_PASSWORD": "senha-ficticia"}
    with credentials.scope("acme", {"JURISYNC_CUSTOMER": "acme"}):
        plan = provision.plan_office("acme", account_vars)
        values, files = provision.vault_content(plan, account_vars)
    assert plan.portals == ["tjsp-esaj", "tjal-esaj"]
    assert plan.skipped == {}
    assert plan.checks == ["tjal-esaj"]
    assert values == account_vars and files == {}
    assert cli.missing_groups(plan.portals, "acme", values, files) == {}
    assert not ({"ESAJ_A1_P12", "ESAJ_A1_PIN", "PJE_A1_P12", "PJE_A1_PIN"} & cli.wanted_names(["tjal-esaj"], "acme"))
