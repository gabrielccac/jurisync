"""The local read-only filing tools return the guide, option labels and selectable assunto rows."""

import asyncio

from mcp.client.client import Client
from pydantic import TypeAdapter

from jurisync.connectors.pje import server as mcp_server
from jurisync.connectors.pje.filing import run
from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.core.contracts import FilingGuide, FilingOptionsPage, FilingSubjectPage
from jurisync.core.filing.catalog import render_guide
from tests.connectors.pje.pje_draft_fake import CLASSES, JURISDICTIONS, PRIORITIES, TYPES


def test_filing_mcp_reads_guide_options_and_selectable_subjects(server, run_dir, monkeypatch):
    run.run_stage(
        "create-fill", payload_path=str(run_dir / "payload.json"), checkpoint_path=str(run_dir / "checkpoint.json")
    )
    server.subjects.update(
        {
            "90000": "Tema Fictício (90000)",
            "90001": "Tema Fictício (90000) | Subtema (90001)",
            "90002": "Tema Fictício (90000) | Subtema (90001) | Primeiro (90002)",
        }
    )
    server.subject_nodes.update(("90000", "90001"))
    server.subject_page_size = 2
    writes = server.writes()
    monkeypatch.setenv("JURISYNC_FILING_DIR", str(run_dir.parent))
    monkeypatch.setattr(mcp_server, "sessions", run.logins)
    portal = {"portal": "trf5-1g"}
    bound = {**portal, "runId": run_dir.name}
    query = {**bound, "search": "Tema Fictício"}

    expected_guide = render_guide(build_catalog("trf5-1g"))

    async def calls():
        async with Client(mcp_server.create_server()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            for name in ("pje_get_filing_guide", "pje_list_filing_options", "pje_search_filing_subjects"):
                assert tools[name].annotations.read_only_hint
            chunks = []
            offset = 0
            while offset < len(expected_guide):
                guide = await client.call_tool("pje_get_filing_guide", {**portal, "offset": offset})
                assert not guide.is_error
                guide_page = TypeAdapter(FilingGuide).validate_python(guide.structured_content)
                chunks.append(guide_page["text"])
                truncated = guide_page.get("truncated")
                next_offset = truncated.get("nextOffset") if truncated else None
                if next_offset is None:
                    break
                assert next_offset == offset + len(guide_page["text"]) and next_offset > offset
                offset = next_offset
            options = await client.call_tool(
                "pje_list_filing_options", {**bound, "materia": "Previdenciário", "jurisdicao": JURISDICTIONS[0]}
            )
            first = await client.call_tool("pje_search_filing_subjects", query)
            assert not first.is_error
            page = TypeAdapter(FilingSubjectPage).validate_python(first.structured_content)
            assert page["items"] == [] and page["next"] == {"page": 2, "offset": 0, "rowsBeforePage": 2}
            subject = await client.call_tool("pje_search_filing_subjects", {**query, **page["next"]})
            wrong = await client.call_tool("pje_search_filing_subjects", {**query, "portal": "trf1-1g"})
            return "".join(chunks), options, subject, wrong

    guide, options, subject, wrong = asyncio.run(calls())
    assert not options.is_error and not subject.is_error
    assert guide == expected_guide
    option_page = TypeAdapter(FilingOptionsPage).validate_python(options.structured_content)
    grouped = {
        field: [row["rotulo"] for row in option_page["items"] if row["campo"] == field]
        for field in (
            "processo.jurisdicao",
            "processo.classe",
            "documento.tipo",
            "processo.prioridades",
        )
    }
    assert grouped == {
        "processo.jurisdicao": list(JURISDICTIONS),
        "processo.classe": list(CLASSES),
        "documento.tipo": list(TYPES),
        "processo.prioridades": list(PRIORITIES),
    }
    subject_page = TypeAdapter(FilingSubjectPage).validate_python(subject.structured_content)
    assert subject_page["items"] == [
        {"codigo": "90002", "nome": "Primeiro", "caminho": server.subjects["90002"], "complementar": False}
    ]
    assert subject_page["next"] is None
    assert wrong.is_error and "[invalid_input]" in wrong.content[0].text
    assert server.writes() == writes
