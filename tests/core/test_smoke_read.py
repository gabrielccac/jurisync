import asyncio
import json
from dataclasses import asdict
from typing import Any

import pytest

from jurisync import registry
from jurisync.core import ciencia
from jurisync.core.mcp import MAY_GIVE_CIENCIA, READ_ONLY, JurisyncServer
from jurisync.core.session_pool import LoginFailed, SessionPool
from jurisync.install import smoke, smoke_read
from jurisync.install.smoke_read import Step

NUMBER = "0800123-45.2026.4.05.8300"  # synthetic


@pytest.mark.parametrize("system", sorted(smoke_read.PLANS))
def test_every_planned_tool_exists_and_only_reads(system):
    async def listed():
        from mcp.client.client import Client

        async with Client(registry.get(system).load()[0]) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    tools = asyncio.run(listed())
    for step in smoke_read.PLANS[system]:
        assert step.tool in tools, step.tool
        assert smoke_read.only_reads(tools[step.tool]), f"{step.tool} is not READ_ONLY"
        properties = tools[step.tool].input_schema.get("properties", {})
        assert set(step.arguments) | ({step.number, step.instance} - {""}) <= set(properties), step.tool
        assert not step.arguments.get("include_documents"), step.tool


def fake_server(calls, *, process_answer=None, fail=None):
    server = JurisyncServer("fake")

    @server.tool(name="fake_counters", annotations=READ_ONLY)
    def fake_counters(portal: str) -> dict[str, Any]:
        calls.append(("fake_counters", portal))
        return {"success": True, "portal": portal, "counters": {"pendentes": 2, "prazos": 3}, "total": 5}

    @server.tool(name="fake_list", annotations=READ_ONLY)
    def fake_list(portal: str, maxPages: int = 5) -> dict[str, Any]:
        calls.append(("fake_list", maxPages))
        if fail:
            raise fail
        items = [{"processNumber": NUMBER, "parte": "Fulana de Tal"}, {"processNumber": "0000001-00.2026.8.26.0001"}]
        return {"success": True, "items": items, "idProcesso": 99}

    @server.tool(name="fake_process", annotations=READ_ONLY)
    def fake_process(processNumber: str, portal: str) -> dict[str, Any]:
        calls.append(("fake_process", processNumber))
        return process_answer or {"success": True, "processNumber": processNumber, "movements": [{"text": "x"}] * 4}

    @server.tool(name="fake_open_ato", annotations=MAY_GIVE_CIENCIA)
    def fake_open_ato(portal: str) -> dict[str, Any]:
        calls.append(("fake_open_ato", portal))
        return {"success": True}

    return server


PLAN = (
    Step("fake_counters"),
    Step("fake_list", {"maxPages": 1}),
    Step("fake_open_ato"),
    Step("fake_process", number="processNumber"),
)


def read_with(monkeypatch, server, plan=PLAN):
    monkeypatch.setitem(smoke_read.PLANS, "pje", plan)
    return smoke_read.read(server, smoke.Target("pje", "trf5-1g", "password_totp"))


def test_the_plan_reads_counters_lists_and_a_listed_process_and_keeps_no_value(monkeypatch):
    calls = []
    reads = read_with(monkeypatch, fake_server(calls))
    assert calls == [("fake_counters", "trf5-1g"), ("fake_list", 1), ("fake_process", NUMBER)]
    assert [(item.tool, item.status, item.code) for item in reads] == [
        ("fake_counters", "ok", ""),
        ("fake_list", "ok", ""),
        ("fake_open_ato", "nao_testado", "nao_e_so_leitura"),  # MAY_GIVE_CIENCIA is never called
        ("fake_process", "ok", ""),
    ]
    assert reads[0].counts == {"counters": 5, "total": 5}
    assert reads[1].counts == {"items": 2}  # an id is not a count
    assert reads[3].counts == {"movements": 4}
    saved = json.dumps([asdict(item) for item in reads])
    assert NUMBER not in saved and "0000001" not in saved and "Fulana" not in saved


def test_the_cover_is_read_in_the_instance_the_list_gave_with_the_number(monkeypatch):
    # e-SAJ: a 2º grau item of esaj_list_processes read in 1º grau finds another process, or none.
    calls = []
    server = JurisyncServer("fake")

    @server.tool(name="fake_list", annotations=READ_ONLY)
    def fake_list(portal: str) -> dict[str, Any]:
        return {"success": True, "items": [{"processNumber": NUMBER, "instancia": "2g"}]}

    @server.tool(name="fake_process", annotations=READ_ONLY)
    def fake_process(processNumber: str, portal: str, instancia: str = "1g") -> dict[str, Any]:
        calls.append((processNumber, instancia))
        return {"success": True}

    plan = (Step("fake_list"), Step("fake_process", number="processNumber", instance="instancia"))
    reads = read_with(monkeypatch, server, plan)
    assert [item.status for item in reads] == ["ok", "ok"]
    assert calls == [(NUMBER, "2g")]
    assert "2g" not in json.dumps([smoke_read.saved(item) for item in reads])
    assert smoke_read.PLANS["esaj"][-1].instance == "instancia"


def test_a_listed_process_with_instance_replaces_an_earlier_number_without_instance(monkeypatch):
    # e-SAJ: esaj_list_intimacoes runs before esaj_list_processes and has no instancia; when esaj_list_processes
    # returns an item with a known instancia (e.g. 2g), prefer it over the earlier number without instancia.
    calls = []
    other = "0000002-00.2026.8.26.0100"
    server = JurisyncServer("fake")

    @server.tool(name="fake_intimacoes", annotations=READ_ONLY)
    def fake_intimacoes(portal: str) -> dict[str, Any]:
        return {"success": True, "items": [{"processNumber": NUMBER}]}

    @server.tool(name="fake_processes", annotations=READ_ONLY)
    def fake_processes(portal: str) -> dict[str, Any]:
        return {"success": True, "items": [{"processNumber": other, "instancia": "2g"}]}

    @server.tool(name="fake_process", annotations=READ_ONLY)
    def fake_process(processNumber: str, portal: str, instancia: str = "1g") -> dict[str, Any]:
        calls.append((processNumber, instancia))
        return {"success": True}

    plan = (
        Step("fake_intimacoes"),
        Step("fake_processes"),
        Step("fake_process", number="processNumber", instance="instancia"),
    )
    reads = read_with(monkeypatch, server, plan)
    assert [item.status for item in reads] == ["ok", "ok", "ok"]
    assert calls == [(other, "2g")]


def test_without_a_listed_process_the_cover_is_not_tried(monkeypatch):
    calls = []
    server = fake_server(calls)
    reads = read_with(monkeypatch, server, (Step("fake_counters"), Step("fake_process", number="processNumber")))
    assert [item.status for item in reads] == ["ok", "nao_testado"]
    assert reads[1].code == "sem_processo_na_lista"
    assert [name for name, _ in calls] == ["fake_counters"]


def test_a_failed_tool_keeps_only_its_code_and_the_rest_goes_on(monkeypatch):
    calls = []
    reads = read_with(monkeypatch, fake_server(calls, fail=RuntimeError(f"processo {NUMBER} quebrou")))
    assert [(item.tool, item.status) for item in reads] == [
        ("fake_counters", "ok"),
        ("fake_list", "falha"),
        ("fake_open_ato", "nao_testado"),
        ("fake_process", "nao_testado"),
    ]
    assert reads[1].code == "unexpected"
    assert NUMBER not in json.dumps([asdict(item) for item in reads])


def test_a_ciencia_given_fails_and_stops_the_portals_reads(monkeypatch):
    calls = []
    answer = {"success": True, "ciencia": ciencia.report(ciencia.GIVEN, "aviso")}
    plan = (Step("fake_list"), Step("fake_process", number="processNumber"), Step("fake_counters"))
    reads = read_with(monkeypatch, fake_server(calls, process_answer=answer), plan)
    assert [(item.tool, item.status, item.code) for item in reads] == [
        ("fake_list", "ok", ""),
        ("fake_process", "falha", "ciencia_dada"),
    ]
    assert reads[1].ciencia == ("dada",)
    assert "fake_counters" not in [name for name, _ in calls]


def test_kept_serves_the_verified_session_and_logs_in_again_only_after_the_block():
    logins, closed = [], []
    alive = {"fresh-trf5-1g": True}
    pool = SessionPool(
        login=lambda portal: logins.append(portal) or f"pooled-{portal}",
        refresh=lambda _portal, session: session if alive.get(session, True) else None,
        close=closed.append,
        revalidate_after=-1,
    )
    with pool.kept("trf5-1g", lambda portal: f"fresh-{portal}"):
        assert pool.run("trf5-1g", lambda session: session) == "fresh-trf5-1g"
        alive["fresh-trf5-1g"] = False
        pool.only(("trf5-1g", "trf1-1g"))  # a server built inside the block does not reopen the login
        with pytest.raises(LoginFailed):
            pool.run("trf5-1g", lambda session: session)  # the kept session is gone: no second login, no code
    assert logins == [] and closed == ["fresh-trf5-1g"]
    assert pool.run("trf5-1g", lambda session: session) == "pooled-trf5-1g"  # the pool logs in again afterwards


def test_kept_holds_back_only_its_office_and_portal():
    from jurisync.core import credentials

    logins = []
    pool = SessionPool(
        login=lambda portal: logins.append((credentials.tenant(), portal)) or portal,
        refresh=lambda _portal, session: session,
        close=lambda _session: None,
    )
    with pool.kept("trf5-1g", lambda portal: f"fresh-{portal}"):
        assert pool.run("trf1-1g", lambda session: session) == "trf1-1g"  # another portal of the same office
        with credentials.scope("outro-escritorio", {}):
            assert pool.run("trf5-1g", lambda session: session) == "trf5-1g"  # the same portal, another office
    assert [portal for _tenant, portal in logins] == ["trf1-1g", "trf5-1g"]


def test_a_pool_without_kept_logs_in_as_before():
    pool = SessionPool(login=lambda portal: portal, refresh=lambda _portal, session: session, close=lambda _s: None)
    pool.only(("trf5-1g",))
    assert pool.run("trf5-1g", lambda session: session) == "trf5-1g"
    with pytest.raises(ValueError):
        pool.run("trf1-1g", lambda session: session)


def test_a_ciencia_given_in_an_error_answer_stops_the_portals_reads(monkeypatch):
    server = JurisyncServer("fake")
    calls = []

    @server.tool(name="fake_list", annotations=READ_ONLY)
    def fake_list(portal: str) -> dict[str, Any]:
        calls.append("fake_list")
        raise RuntimeError(json.dumps({"success": False, "ciencia": ciencia.report(ciencia.GIVEN, "aviso")}))

    @server.tool(name="fake_counters", annotations=READ_ONLY)
    def fake_counters(portal: str) -> dict[str, Any]:
        calls.append("fake_counters")
        return {"success": True}

    monkeypatch.setattr(smoke_read, "_answer", lambda result: {"ciencia": ciencia.report(ciencia.GIVEN, "aviso")})
    reads = read_with(monkeypatch, server, (Step("fake_list"), Step("fake_counters")))
    assert [(item.tool, item.status, item.code) for item in reads] == [("fake_list", "falha", "ciencia_dada")]
    assert calls == ["fake_list"]


def test_an_error_answer_is_read_for_its_ciencia_block():
    from types import SimpleNamespace

    block = {"success": False, "ciencia": ciencia.report(ciencia.GIVEN, "aviso")}
    error = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text=json.dumps(block))])
    assert smoke_read.ciencia_states(smoke_read._answer(error)) == {"dada"}


def test_the_saved_json_keeps_only_codes_allowed_counts_and_times(tmp_path):
    portal_text = "Alerta do CAS: Fulana de Tal, OAB 12345, sem acesso"
    answer = {
        "processNumber": 8001234520264058300,  # a number that is not a count
        "idProcesso": 99,
        "parteNome": ["Fulana de Tal"],
        "items": [{"situacao": "prazo_correndo", "parte": "Fulana"}, {"situacao": "texto livre do portal"}],
        "returned": 2,
        "total": 7,
    }
    read = smoke_read.Read("fake_list", "falha", "", 1.0, smoke_read.counts(answer), ("dada",))
    hostile = smoke_read.Read("fake_list", "falha", f"[x] {portal_text}", 1.0, {"Fulana": 3}, ("x",))
    results = [
        smoke.Result("tjsp-1g", "password", "falha", "credentials_refused", 1.0, portal_text, "credencial recusada"),
        smoke.Result("trf5-1g", "password_totp", "ok", "", 1.0, "", "ok", reads=(read, hostile)),
    ]
    saved = json.dumps([smoke.saved(result) for result in results], ensure_ascii=False)
    for text in ("Fulana", "CAS", "12345", "8001234520264058300", "99", "texto livre"):
        assert text not in saved
    assert smoke.saved(results[1])["reads"][0]["counts"] == {
        "items": 2,
        "situacao:prazo_correndo": 1,
        "returned": 2,
        "total": 7,
    }
    assert smoke.saved(results[1])["reads"][1]["code"] == "tool_error"


def test_a_read_code_is_never_a_portal_text():
    assert smoke_read.code("[portal_unavailable] TJSP fora do ar", "tool_error") == "portal_unavailable"
    assert smoke_read.code("Alerta do CAS: Fulana de Tal", "tool_error") == "tool_error"


def test_kept_closes_a_session_the_portal_does_not_show_as_logged_in():
    closed = []
    pool = SessionPool(login=lambda _portal: "s", refresh=lambda _portal, _session: None, close=closed.append)
    with pytest.raises(LoginFailed):
        with pool.kept("trf5-1g"):
            raise AssertionError("the block ran without a logged-in session")
    assert closed == ["s"]


def test_run_keeps_the_reads_of_an_ok_login_and_main_fails_on_a_failed_read(monkeypatch, tmp_path):
    failed = smoke_read.Read("fake_list", "falha", "portal_unavailable", 1.0)
    found = [smoke.Target("pje", "trf5-1g", "password_totp", ("otp:a",))]
    results = smoke.run(found, say=lambda _line: None, attempt=lambda _target: (failed,), clock=lambda: 0.0)
    assert results[0].status == "ok" and results[0].reads == (failed,)

    attempts = []
    monkeypatch.setattr(smoke, "load_env", lambda _customer: None)
    monkeypatch.setattr(smoke, "targets", lambda only, services=False: found)
    monkeypatch.setattr(smoke, "missing", lambda customer, found, only: [])

    def fake_run(found, say, attempt):
        attempts.append(attempt)
        return results

    monkeypatch.setattr(smoke, "run", fake_run)
    lines = []
    saved = tmp_path / "leitura.json"
    assert smoke.main(["victor", "--read", "--save", str(saved)], say=lines.append) == 1
    assert attempts == [smoke.read_login]
    assert any(line.startswith("Leitura: 0 ok, 1 falha") for line in lines)
    payload = json.loads(saved.read_text(encoding="utf-8"))
    assert payload["results"][0]["reads"][0]["code"] == "portal_unavailable"
    assert "customer" not in payload and "victor" not in saved.read_text(encoding="utf-8")


def test_compare_shows_a_read_that_changed():
    def saved(status, code):
        read = {"tool": "fake_list", "status": status, "code": code}
        return {"results": [{"target": "trf5-1g", "method": "m", "status": "ok", "reason": "", "reads": [read]}]}

    assert smoke.compare(saved("ok", ""), saved("falha", "portal_unavailable")) == [
        "trf5-1g fake_list: ok -> falha portal_unavailable"
    ]


def test_a_code_shaped_text_that_is_not_a_known_code_becomes_the_fallback():
    # "[x] y" from a portal or an exception: the bracket may carry a name or a number, never a Jurisync code.
    for text in ("[fulana_de_tal] sem acesso", "[p1] x", "[oab12345] recusado", "Error executing tool t: [silva] y"):
        assert smoke_read.code(text, "tool_error") == "tool_error"
    hostile = smoke_read.Read("fake_list", "falha", "fulana_de_tal")
    assert smoke_read.saved(hostile)["code"] == "tool_error"
    assert smoke_read.saved(smoke_read.Read("fake_list", "falha", "otp_refused"))["code"] == "otp_refused"


def test_every_fixed_code_is_known():
    from jurisync.core import errors
    from jurisync.core.session_pool import REASONS

    classes, pending = set(), [errors.JurisyncError]
    while pending:
        current = pending.pop()
        classes.add(current)
        pending += current.__subclasses__()
    assert {cls.code for cls in classes} | set(REASONS) <= smoke_read.KNOWN_CODES
    assert smoke_read.code("[busy] outra chamada", "tool_error") == "busy"


# Calls whose ``reason`` keyword is free text for the reader, never a code.
TEXT_REASONS = frozenset({"NextAction"})


def fixed_codes_in_the_code():
    """Every code the connectors of the planned systems (and ``core``) raise with, read from their source: a
    ``code=``/``reason=`` keyword, a ``code`` class attribute, the ``reason``/``code`` default of an ``__init__``, the reason given to
    ``EsajBlocked`` and a ``"[code] text"`` literal."""
    import ast
    import re
    from pathlib import Path

    import jurisync

    root = Path(jurisync.__file__).parent
    found = set()
    folders = [root / "core", *(root / "connectors" / system for system in smoke_read.PLANS)]
    for path in (path for folder in folders for path in folder.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            values = []
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                # ``NextAction(reason=...)`` (core.filing) is text for the agent, not an error code.
                keys = ("code",) if name in TEXT_REASONS else ("code", "reason")
                values += [item.value for item in node.keywords if item.arg in keys]
                if name == "EsajBlocked" and len(node.args) > 1:
                    values.append(node.args[1])
            elif isinstance(node, ast.Assign) and any(getattr(item, "id", "") == "code" for item in node.targets):
                values.append(node.value)
            elif isinstance(node, ast.FunctionDef) and node.name == "__init__":  # an error's default reason
                spec = node.args
                positional = [*spec.posonlyargs, *spec.args][
                    len(spec.posonlyargs) + len(spec.args) - len(spec.defaults) :
                ]
                pairs = [
                    *zip(positional, spec.defaults, strict=True),
                    *zip(spec.kwonlyargs, spec.kw_defaults, strict=True),
                ]
                values += [value for item, value in pairs if value is not None and item.arg in ("code", "reason")]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if match := re.match(r"\[([a-z0-9_]+)\] \S", node.value):
                    found.add(match.group(1))
            found |= {item.value for item in values if isinstance(item, ast.Constant) and isinstance(item.value, str)}
    return found - {""}


def test_every_code_the_planned_connectors_raise_with_is_known():
    found = fixed_codes_in_the_code()
    assert {"captcha_required", "flow_required", "otp_refused", "not_available"} <= found  # the scan reads them
    assert found - smoke_read.KNOWN_CODES == set()


def test_esaj_captcha_and_flow_refusals_keep_their_own_codes():
    from jurisync.connectors.esaj import common, server

    for reason in ("captcha_required", "flow_required"):
        text = str(server.refusal(common.EsajBlocked("Fulana de Tal, OAB 12345", reason)))
        assert smoke_read.code(text, "tool_error") == reason
        assert (
            smoke_read.saved(smoke_read.Read("esaj_list_processes", "falha", smoke_read.code(text, "x")))["code"]
            == reason
        )


def test_the_pje_counters_keep_the_bucket_counts_by_fixed_keys_only():
    answer = {
        "success": True,
        "portal": "trf1-1g",
        "panel_url": "https://pje1g.trf1.jus.br/painel?Fulana",
        "buckets": [
            {"index": "0", "label": "Pendentes de ciência ou de resposta", "count": 5, "situacao": None},
            {"index": "1", "label": "Apenas pendentes de ciência", "count": 3, "situacao": "aguardando_ciencia"},
            {"index": "2", "label": "Prazo vencido Fulana", "count": 2, "situacao": "prazo_vencido"},
            {"index": "3", "label": "Sem prazo", "count": 0, "situacao": "sem_prazo"},
            {"index": "4", "label": "Rótulo livre", "count": "12"},
        ],
        "notifications": [],
    }
    read = smoke_read.Read("pje_get_counters", "ok", "", 1.0, smoke_read.counts(answer))
    saved = smoke_read.saved(read)
    assert saved["counts"] == {
        "buckets": 5,
        "bucket:total": 10,
        "bucket:sem_situacao": 5,
        "bucket:aguardando_ciencia": 3,
        "bucket:prazo_vencido": 2,
        "bucket:sem_prazo": 0,
    }
    text = json.dumps(saved, ensure_ascii=False)
    for portal_text in ("Pendentes", "Fulana", "Rótulo", "pje1g", "label"):
        assert portal_text not in text
    hostile = smoke_read.Read("pje_get_counters", "ok", "", 1.0, {"bucket:Fulana": 3, "bucket:total": "x"})
    assert smoke_read.saved(hostile)["counts"] == {}
