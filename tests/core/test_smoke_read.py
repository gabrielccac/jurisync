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
        assert set(step.arguments) | ({step.number} - {""}) <= set(properties), step.tool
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


def test_kept_serves_the_verified_session_and_logs_in_nowhere_else():
    logins, closed = [], []
    pool = SessionPool(
        login=lambda portal: logins.append(portal) or f"pooled-{portal}",
        refresh=lambda _portal, session: session,
        close=closed.append,
    )
    with pool.kept("trf5-1g", lambda portal: f"fresh-{portal}"):
        assert pool.run("trf5-1g", lambda session: session) == "fresh-trf5-1g"
        with pytest.raises(ValueError):
            pool.run("trf1-1g", lambda session: session)  # no other login while the reads run
    assert logins == [] and closed == ["fresh-trf5-1g"]
    assert pool.run("trf1-1g", lambda session: session) == "pooled-trf1-1g"  # the pool logs in again afterwards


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
    assert json.loads(saved.read_text(encoding="utf-8"))["results"][0]["reads"][0]["code"] == "portal_unavailable"


def test_compare_shows_a_read_that_changed():
    def saved(status, code):
        read = {"tool": "fake_list", "status": status, "code": code}
        return {"results": [{"target": "trf5-1g", "method": "m", "status": "ok", "reason": "", "reads": [read]}]}

    assert smoke.compare(saved("ok", ""), saved("falha", "portal_unavailable")) == [
        "trf5-1g fake_list: ok -> falha portal_unavailable"
    ]
