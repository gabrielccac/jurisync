import asyncio
import json
from io import BytesIO
from urllib.parse import parse_qs

import pytest
from mcp.client.client import Client
from pydantic import TypeAdapter

from jurisync.connectors.juridiq import files, reads, writes
from jurisync.connectors.juridiq.api import JuridiqApi, JuridiqError
from jurisync.connectors.juridiq.server import create_server
from jurisync.core import credentials, responses
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.contracts import JuridiqArtifact, JuridiqRead
from tests.connectors.juridiq.test_juridiq import UUID as RECORD
from tests.connectors.juridiq.test_juridiq import FakeJuridiq, Response

PARENT = "00000000-0000-4000-8000-000000000002"
OFFICE = "00000000-0000-4000-8000-000000000003"
TODAY = "2030-01-01"
NAME = "Registro ficticio"
RECORD_ADAPTER = TypeAdapter(JuridiqRead)


@pytest.fixture
def api_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("JURIDIQ_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.setenv("JURIDIQ_EMAIL", "offline@example.invalid")
    monkeypatch.setenv("JURIDIQ_PASSWORD", "offline-only")
    monkeypatch.setenv("JURIDIQ_API_BASE_URL", "https://api.example.invalid")
    monkeypatch.setenv("JURIDIQ_LOGIN_URL", "https://api.example.invalid/auth/login")
    monkeypatch.setenv("JURIDIQ_ALLOW_WRITES", "true")
    return lambda routes: JuridiqApi(send=FakeJuridiq(routes=routes))


def test_refresh_uses_new_token_from_disk_before_login(api_factory, tmp_path):
    api = api_factory({})
    fake = api._send
    old = api.token()
    path = tmp_path / "session.json"
    cached = json.loads(path.read_text(encoding="utf-8"))
    cached["token"] = "renewed-elsewhere"
    path.write_text(json.dumps(cached), encoding="utf-8")
    fake.statuses += [401, 200]

    assert api.request("/user/").status_code == 200
    assert fake.logins == 1
    assert [row["auth"] for row in fake.requests] == [f"Bearer {old}", "Bearer renewed-elsewhere"]


def test_login_429_and_second_401_do_not_loop(api_factory):
    api = api_factory({})
    fake = api._send
    fake.statuses += [401, 401]
    assert api.request("/user/").status_code == 401
    assert (fake.logins, len(fake.requests)) == (2, 2)

    def send(method, url, headers, body):
        if url.endswith("/auth/login"):
            raise_assertion["logins"] += 1
            return Response({}, 429)
        return Response({}, 401)

    raise_assertion = {"logins": 0}
    api._send = send
    with pytest.raises(JuridiqError, match="login rate limit reached") as error:
        api.request("/user/")
    assert (error.value.status, raise_assertion["logins"]) == (429, 1)


def test_empty_post_and_patch_are_json(api_factory):
    api = api_factory({})
    for method in ("POST", "PATCH"):
        api.request("/fictitious", method)
    assert [(r["body"], r["headers"]["content-type"]) for r in api._send.requests] == [
        ({}, "application/json"),
        ({}, "application/json"),
    ]


@pytest.mark.parametrize(
    ("filters", "suggestion"),
    [
        ({"parentTaskId": RECORD}, "juridiq_get_task"),
        ({"taskColumnId": RECORD}, "taskKanbanColumnIds"),
        ({"responsible": RECORD, "isUniqueResponsible": True}, "stalls"),
    ],
)
def test_broken_task_filters_are_rejected_before_sending(api_factory, filters, suggestion):
    api = api_factory({})
    with pytest.raises(ValueError, match=suggestion):
        api.tasks(**filters)
    assert api._send.requests == []


def mcp_call(api, name, **arguments):
    async def run():
        async with Client(create_server(api=api)) as client:
            return await client.call_tool("juridiq_" + name, arguments)

    return asyncio.run(run())


def test_full_lawsuit_and_user_projection(api_factory):
    api = api_factory(
        {
            f"/lawSuit/{RECORD}": {
                "persons": [{"name": NAME, "govPassword": "fictional-secret"}],
                "actionGroup": {"name": "Civel"},
            },
            "/user/": {
                "data": [
                    {
                        "id": RECORD,
                        "name": NAME,
                        "salary": 12.34,
                        "document": "synthetic",
                        "ctpsNumber": "fake",
                        "profile": {"id": PARENT, "name": "Equipe", "permissions": {"internal": True}},
                    }
                ]
            },
        }
    )
    lawsuit = mcp_call(api, "get_lawsuit", lawSuitId=RECORD)
    users = mcp_call(api, "list_users")
    assert lawsuit.structured_content == {"persons": [{"name": NAME}], "actionGroup": {"name": "Civel"}}
    assert users.structured_content == {
        "result": [{"id": RECORD, "name": NAME, "profile": {"id": PARENT, "name": "Equipe"}}]
    }
    assert api._send.requests[0]["query"] == "fullQuery=true"


def test_tags_follow_full_pages_without_using_totals(api_factory):
    def tags(parts):
        page = int(parse_qs(parts.query)["page"][0])
        return {"data": [{"id": str(page)}] if page <= 2 else [], "totalResults": 1, "totalPages": 1}

    api = api_factory({"/tag/": tags})
    first = mcp_call(api, "list_tags", limit=1, module="eventos").structured_content
    second = mcp_call(api, "list_tags", limit=1, module="eventos", **first["next"]).structured_content
    third = mcp_call(api, "list_tags", limit=1, module="eventos", **second["next"]).structured_content
    assert [first["result"], second["result"], third["result"]] == [[{"id": "1"}], [{"id": "2"}], []]
    assert third["next"] is None
    assert not mcp_call(api, "create_tag", payload={"name": NAME, "modules": ["eventos"]}).is_error
    assert api._send.requests[-1]["body"]["modules"] == ["eventos"]


READ_CASES = [
    ("people", "/person/", None, {"document": "000.000.000-00"}, "data"),
    ("people", "/person/{id}", RECORD, {}, None),
    ("person_origins", "/person-origin/", None, {}, "data"),
    ("person_fields", "/person-custom-fields/", None, {}, "data"),
    ("lawsuit_fields", "/law-suit-custom-fields/", None, {}, "data"),
    ("task_fields", "/task-custom-fields/", None, {}, "data"),
    ("consulting_fields", "/consulting-custom-fields/", None, {}, "data"),
    ("action_types", "/typeAction/", None, {"name": NAME}, "data"),
    ("action_types", "/typeAction/{id}", RECORD, {}, None),
    ("action_groups", "/actionGroup/", None, {}, "data"),
    ("action_groups", "/actionGroup/{id}", RECORD, {}, None),
    ("risk_levels", "/degree-of-risk/", None, {}, "data"),
    ("risk_levels", "/degree-of-risk/{id}", RECORD, {}, None),
    ("wiki_notes", "/wiki/notes/", None, {"section": "private"}, "data"),
    ("wiki_notes", "/wiki/notes/{id}", RECORD, {}, None),
    ("wiki_search", "/wiki/notes/search", None, {"q": "nota"}, "data"),
    ("wiki_comments", "/wiki/notes/{id}/comments", RECORD, {}, "data"),
    ("audiences", "/audience/", None, {"start": TODAY}, "data"),
    ("audiences", "/audience/{id}", RECORD, {}, None),
    ("movements", "/movements/", None, {"sources": ["MANUAL", "SECRET"], "isHandled": False}, "data"),
    ("movement_count", "/movements/count", None, {}, None),
    ("monitoring_queue", "/lawSuit/v2/monitoring/queue", None, {"status": "ERRO"}, "array"),
    ("monitoring_issues", "/lawSuit/v2/monitoring/issues", None, {}, "response"),
    ("board_folders", "/task-board/list-folders", None, {}, "folders"),
    ("board_tree", "/task-board/show-folder-board-column", None, {}, "data"),
    ("archived_board_tree", "/task-board/show-archived-folder-board-column", None, {}, None),
    ("task_board", "/task-board/list-column-with-tasks-by-board", RECORD, {"title": NAME}, "columns"),
    ("subtasks", "/task/{id}", RECORD, {}, "subtasks"),
    ("timesheets", "/time-sheet/", None, {"taskId": RECORD}, "data"),
    ("timesheets", "/time-sheet/{id}", RECORD, {}, None),
    ("workflows", "/workflow/", None, {"variant": "FULL"}, "workflows"),
    ("workflows", "/workflow/{id}", RECORD, {}, "workflow"),
    ("workflow_catalog", "/workflow/catalog", None, {}, None),
    ("workflow_states", "/workflow/states", None, {}, None),
    ("workflow_state_options", "/workflow/states/options", None, {"entityType": "TASK", "state": "coluna"}, "items"),
    ("workflow_pending", "/workflow/pending", None, {}, "items"),
    ("workflow_instances", "/workflow/instances", None, {"status": "COMPLETED"}, "items"),
    ("workflow_instances", "/workflow/instances/{id}", RECORD, {}, "instance"),
    ("signatures", "/signature/", None, {"status": "signed"}, "data"),
    ("signatures", "/signature/{id}", RECORD, {}, None),
    ("signature_history", "/signature/history/{id}", RECORD, {}, "data"),
    ("signature_batches", "/signature/batch", None, {"status": "signed"}, "data"),
    ("signature_count", "/signature/count", None, {"context": "total"}, None),
    ("consulting", "/consulting/", None, {"isArchived": True}, "data"),
    ("consulting", "/consulting/{id}", RECORD, {}, None),
    ("funnels", "/funnels/", None, {}, "array"),
    ("funnels", "/funnels/{id}", RECORD, {}, None),
    ("consulting_columns", "/consulting-columns/", None, {"funnelId": PARENT}, "columns"),
    ("consulting_columns", "/consulting-columns/{id}", RECORD, {}, None),
    (
        "transactions",
        "/financial/transactions",
        None,
        {"periodType": "custom", "startDate": TODAY, "endDate": TODAY},
        "data",
    ),
    ("transactions", "/financial/transactions/{id}", RECORD, {}, None),
    ("accounts_payable", "/financial/transactions", None, {}, "data"),
    ("balance", "/financial/transactions/balance", None, {}, None),
    ("payments", "/financial/transactions/{id}/payments", RECORD, {}, "data"),
    ("installments", "/financial/transactions/{id}/installments", RECORD, {}, "installments"),
    ("bills", "/financial/bills", None, {}, "data"),
    ("bills", "/financial/bills/{id}", RECORD, {}, None),
    ("categories", "/financial/categories", None, {}, "data"),
    ("categories", "/financial/categories/{id}", RECORD, {}, None),
    ("cost_centers", "/financial/cost-centers", None, {}, "array"),
    ("partners", "/financial/partners", None, {}, "data"),
    ("partners", "/financial/partners/{id}", RECORD, {}, None),
    ("bank_accounts", "/financial/bank-accounts", None, {}, "array"),
    ("bank_statement", "/financial/bank-accounts/{id}/statements", RECORD, {}, "lines"),
    ("bill_statement", "/financial/bills/{id}/statement", RECORD, {}, "movements"),
    ("cash_flow", "/financial/reports/cash-flow", None, {"from": TODAY, "to": TODAY}, None),
    ("cash_flow_statement", "/financial/reports/cash-flow/statement", None, {"from": TODAY, "to": TODAY}, None),
    (
        "cash_flow_entries",
        "/financial/reports/cash-flow/statement/entries",
        None,
        {"from": TODAY, "to": TODAY, "section": "operating", "lineKey": "fake-key"},
        "entries",
    ),
    ("dre", "/financial/reports/dre", None, {"year": 2030, "month": 1}, "lines"),
    ("aging", "/financial/aging", None, {"side": "payable"}, "buckets"),
]


@pytest.mark.parametrize(("resource", "path", "record_id", "filters", "key"), READ_CASES)
def test_mapped_read(api_factory, resource, path, record_id, filters, key):
    path = path.format(id=RECORD)
    row = {"id": RECORD, "name": NAME, "activity": "Assinou", "govPassword": "fictional-secret"}
    if key in {"workflow", "instance"}:
        raw = {key: row}
    elif resource == "consulting_columns" and not record_id:
        raw = {"columns": {RECORD: row}}
    elif key == "array":
        raw = [row]
    elif key:
        raw = {key: [row]}
    else:
        raw = row
    api = api_factory({path: raw})
    args = {
        "record_id": record_id,
        "filters": filters,
        "page": 1,
        "limit": 10,
        "cursor": None,
        "offset": 0,
        "text_offset": 0,
    }
    result = reads.read(api, resource, (reads.RECORD_READS | reads.FINANCE_READS)[resource], **args)
    RECORD_ADAPTER.validate_python(result)
    assert RECORD in responses.compact(result)
    assert "fictional-secret" not in responses.compact(result)
    (request,) = api._send.requests
    assert request["path"] == path
    params = parse_qs(request["query"])
    if resource == "task_board":
        assert request["method"] == "POST"
        assert request["body"] == {"boardId": RECORD, "page": 1, "filters": filters}
    else:
        assert request["method"] == "GET"
        for key, value in filters.items():
            if key == "document":
                assert params[key] == ["00000000000"]
            elif type(value) is bool:
                assert params[key] == [str(value).lower()]
            else:
                assert params[key] == (value if isinstance(value, list) else [str(value)])
    if resource == "accounts_payable":
        assert (params["type"], params["isPaid"]) == (["outcoming"], ["false"])


def test_monitoring_and_text_pagination_never_skip_or_exceed_budget(api_factory):
    rows = [{"id": f"synthetic-{i}", "errorMessage": "x" * 500} for i in range(2000)]
    api = api_factory({"/lawSuit/v2/monitoring/queue": rows})
    route = reads.RECORD_READS["monitoring_queue"]
    arguments = {
        "record_id": None,
        "filters": {},
        "page": 1,
        "limit": 100,
        "cursor": None,
        "offset": 0,
        "text_offset": 0,
    }
    seen = []
    while True:
        result = reads.read(api, "monitoring_queue", route, **arguments)
        assert len(responses.compact(result)) <= responses.BUDGET
        seen.extend(result["result"])
        assert result["total"] == 2000
        if not result["next"]:
            break
        arguments["offset"] = result["next"]["offset"]
    assert seen == rows

    large_note = {"id": RECORD, "markdown": '\\"\n' * 35000}
    api = api_factory({f"/wiki/notes/{RECORD}": large_note})
    first = mcp_call(api, "read_records", resource="wiki_notes", id=RECORD)
    assert not first.is_error
    result = first.structured_content
    text = result["text"]
    while result["next"]:
        result = mcp_call(api, "read_records", resource="wiki_notes", id=RECORD, **result["next"]).structured_content
        assert len(responses.compact(result)) <= responses.BUDGET
        text += result["text"]
    assert json.loads(text) == large_note


def test_cursor_and_signature_projection(api_factory):
    api = api_factory(
        {
            "/workflow/instances": {
                "items": [{"id": RECORD, "status": "WAITING", "context": {"secret": True}}],
                "nextCursor": PARENT,
            },
            f"/signature/{RECORD}": {
                "id": RECORD,
                "status": "signed",
                "signingKey": "fake-token",
                "signatories": [{"url": "https://example.invalid/secret", "signed": True, "contact": "fake"}],
                "history": [{"id": 1, "user": {"document": "fake"}, "activity": "assinou"}],
            },
        }
    )
    result = mcp_call(api, "read_records", resource="workflow_instances")
    assert result.structured_content["next"]["cursor"] == PARENT
    assert "context" not in result.structured_content["result"][0]
    mcp_call(api, "read_records", resource="workflow_instances", **result.structured_content["next"])
    assert parse_qs(api._send.requests[-1]["query"])["cursor"] == [PARENT]
    result = mcp_call(api, "read_records", resource="signatures", id=RECORD)
    assert not result.is_error
    assert result.structured_content["result"] == {
        "id": RECORD,
        "status": "signed",
        "signatories": [{"signed": True}],
        "history": [{"id": 1, "activity": "assinou"}],
    }


def test_grouped_movements_follow_page_and_board_read_works_with_writes_off(api_factory, monkeypatch):
    monkeypatch.setenv("JURIDIQ_ALLOW_WRITES", "false")
    api = api_factory(
        {
            "/movements/": {"groups": [{"lawSuitId": RECORD, "items": []}], "data": [], "totalPages": 2},
            "/task-board/list-column-with-tasks-by-board": {
                "columns": [{"id": RECORD, "pagination": {"hasMore": True}, "tasks": []}],
            },
        }
    )
    grouped = mcp_call(api, "read_records", resource="movements", filters={"grouped": True})
    assert grouped.structured_content["result"][0]["lawSuitId"] == RECORD
    assert grouped.structured_content["next"]["page"] == 2
    assert parse_qs(api._send.requests[-1]["query"])["grouped"] == ["true"]
    board = mcp_call(api, "read_records", resource="task_board", id=RECORD)
    assert board.structured_content["result"][0]["id"] == RECORD
    assert board.structured_content["next"]["page"] == 2


def mutation_cases():
    """Each row fixes independent API routes and the smallest useful write payload."""
    event = {"title": NAME, "date": TODAY, "initialHour": "09:00", "finalHour": "10:00"}
    category = {"name": NAME, "color": "#999999", "icon": "tag", "type": "outcoming"}
    return [
        ("person", "/person/", "/person/{id}", "/person/{id}", {"name": NAME}, {"annotation": "Nota"}),
        (
            "person_origin",
            "/person-origin/",
            "/person-origin/{id}",
            "/person-origin/{id}",
            {"name": NAME},
            {"name": NAME},
        ),
        (
            "person_field",
            "/person-custom-fields/",
            "/person-custom-fields/{id}",
            "/person-custom-fields/{id}",
            {"name": NAME, "type": "text"},
            {"name": NAME},
        ),
        (
            "lawsuit_field",
            "/law-suit-custom-fields/",
            "/law-suit-custom-fields/{id}",
            "/law-suit-custom-fields/{id}",
            {"name": NAME, "type": "text"},
            {"isRequired": True},
        ),
        (
            "action_type",
            "/typeAction/",
            "/typeAction/{id}",
            "/typeAction/",
            {"name": NAME, "actionGroupId": PARENT},
            {"name": NAME},
        ),
        ("action_group", "/actionGroup/", "/actionGroup/{id}", "/actionGroup/", {"name": NAME}, {"name": NAME}),
        ("risk_level", "/degree-of-risk/", "/degree-of-risk/{id}", "/degree-of-risk/", {"name": NAME}, {"name": NAME}),
        (
            "wiki_note",
            "/wiki/notes/",
            "/wiki/notes/{id}",
            "/wiki/notes/{id}",
            {"title": NAME, "markdown": "Nota ficticia"},
            {"title": NAME, "version": 1},
        ),
        ("wiki_comment", "/wiki/notes/{parent}/comments", None, None, {"body": "Comentario"}, {}),
        ("event", None, "/event/{id}", "/event/", {}, {"date": TODAY}),
        (
            "audience",
            "/audience/",
            "/audience/{id}",
            "/audience/{id}",
            event | {"type": "online", "audienceParticipants": [PARENT]},
            {"location": "Local ficticio"},
        ),
        (
            "manual_movement",
            "/lawSuit/movements",
            "/lawSuit/movements",
            "/lawSuit/movements",
            {"content": NAME},
            {"content": "Andamento atualizado"},
        ),
        (
            "subtask",
            "/task/subtasks",
            "/task/subtasks/{id}",
            "/task/subtasks",
            {"title": NAME, "status": "Pendente", "priority": "Baixa", "initialDate": TODAY},
            {"status": "Em progresso"},
        ),
        ("task_comment", "/comment/", "/comment/{id}", "/comment/{id}", {"content": NAME}, {"content": NAME}),
        ("task_card", None, "/task/kanban/{id}", None, {}, {"columnId": PARENT, "currentIndex": 0}),
        (
            "board_folder",
            "/task-board/create-folder",
            "/task-board/update-folder/{id}",
            "/task-board/delete-folder/{id}",
            {"name": NAME},
            {"name": NAME},
        ),
        (
            "board",
            "/task-board/create-board",
            "/task-board/update-board/{id}",
            "/task-board/delete-board/{id}",
            {"name": NAME, "folderBoardId": PARENT, "responsiblesId": [OFFICE]},
            {"name": NAME},
        ),
        (
            "board_column",
            "/task-board/create-column",
            "/task-board/update-column/{id}",
            "/task-board/delete-column/{id}",
            {"name": NAME, "boardId": PARENT},
            {"typeSheetStatus": "IN_PROGRESS"},
        ),
        (
            "timesheet",
            "/time-sheet/",
            "/time-sheet/{id}",
            "/time-sheet/{id}",
            {"module": "GENERAL", "title": NAME},
            {"status": "PAUSED"},
        ),
        (
            "workflow",
            "/workflow/",
            "/workflow/{id}",
            "/workflow/{id}",
            {"name": NAME, "trigger": "MANUAL_START", "content": {"steps": [], "initialStepId": None}},
            {"name": NAME},
        ),
        (
            "consulting",
            "/consulting/",
            "/consulting/{id}",
            "/consulting/",
            {"subject": NAME, "personId": PARENT, "registers": [{"content": NAME}]},
            {"subject": NAME},
        ),
        (
            "consulting_register",
            "/consulting/register",
            "/consulting/register/{id}",
            "/consulting/register",
            {"content": NAME},
            {"content": NAME},
        ),
        (
            "funnel",
            "/funnels/",
            "/funnels/{id}",
            "/funnels/{id}",
            {"name": NAME, "columns": [{"name": "Entrada"}]},
            {"name": NAME},
        ),
        (
            "consulting_column",
            "/consulting-columns/",
            "/consulting-columns/{id}",
            "/consulting-columns/{id}",
            {"name": NAME, "funnelId": PARENT},
            {"name": NAME},
        ),
        (
            "transaction",
            "/financial/transactions",
            "/financial/transactions/{id}",
            "/financial/transactions",
            {"description": NAME, "type": "outcoming", "value": 0.01, "date": TODAY},
            {"description": NAME},
        ),
        ("transaction_settlement", None, "/financial/launchs/{id}", None, {}, {"isPaid": True, "paymentDate": TODAY}),
        (
            "payment",
            "/financial/transactions/{parent}/payments",
            "/financial/transactions/{parent}/payments/{id}",
            "/financial/transactions/{parent}/payments/{id}",
            {"value": 0.01, "paymentDate": TODAY, "paymentMethod": "OTHER"},
            {"observation": NAME},
        ),
        (
            "category",
            "/financial/categories",
            "/financial/categories/{id}",
            "/financial/categories/{id}",
            category,
            category,
        ),
        (
            "cost_center",
            "/financial/cost-centers",
            "/financial/cost-centers/{id}",
            "/financial/cost-centers/{id}",
            {"name": NAME},
            {"name": NAME},
        ),
        (
            "partner",
            "/financial/partners",
            "/financial/partners/{id}",
            "/financial/partners/{id}",
            {"name": NAME, "commissionType": "FIXED", "fixedValue": 0.01},
            {"status": "active"},
        ),
        (
            "bill",
            "/financial/bills",
            "/financial/bills/{id}",
            "/financial/bills/{id}",
            {"name": NAME, "icon": "wallet"},
            {"name": NAME},
        ),
    ]


def mutation_fake(api_factory, resource):
    row = {
        "id": RECORD,
        "name": NAME,
        "title": NAME,
        "subject": NAME,
        "description": NAME,
        "content": NAME,
        "value": 0.01,
        "isActive": False,
    }
    route = writes.MUTATIONS[resource]
    preview = route.preview.format(id=RECORD, parent=PARENT)
    response = row
    if resource == "manual_movement":
        response = [{"id": 1, "movementUid": RECORD, "origin": "manual", "conteudo": NAME, "tags": [], "instance": 1}]
    elif resource in {"person_origin", "person_field", "lawsuit_field", "cost_center", "payment"}:
        response = {"data": [row]}
    elif resource == "subtask":
        response = {"subtasks": [row]}
    elif resource == "task_comment":
        response = {"data": [{"id": PARENT, "replies": [row]}]}
    elif resource == "consulting_register":
        response = {"registers": [row]}
    elif resource == "workflow":
        response = {"workflow": row}
    elif resource.startswith("board"):
        response = {"data": [{"id": PARENT, "taskKanbanBoards": [{"id": OFFICE, "columns": [row]}]}]}
    return api_factory(
        {preview: response, "/user/me": {"user": {"id": OFFICE}}, f"/task/{RECORD}": {"officeId": OFFICE}}
    )


@pytest.mark.parametrize(("resource", "create", "update", "delete", "body", "patch"), mutation_cases())
def test_mapped_write_and_delete_confirmation(api_factory, resource, create, update, delete, body, patch):
    api = mutation_fake(api_factory, resource)
    route = writes.MUTATIONS[resource]
    for action, path, payload in [("create", create, body), ("update", update, patch)]:
        if not path:
            continue
        record = RECORD if action == "update" else None
        child = resource in {"manual_movement", "subtask", "task_comment", "consulting_register"}
        parent = (
            PARENT if "{parent}" in path or child and (action == "create" or resource == "manual_movement") else None
        )
        writes.mutate(api, action, resource, record, parent, payload)
        req = api._send.requests[-1]
        assert req["path"] == path.format(id=RECORD, parent=PARENT)
        assert req["method"] == ("POST" if action == "create" else "PATCH")
        assert all(req["body"][key] == value for key, value in payload.items())
        if resource == "transaction_settlement" or resource == "transaction" and action == "update":
            assert req["body"]["updateType"] == "only"
        if resource == "workflow":
            assert req["body"]["isActive"] is False
        if resource in {"event", "audience"}:
            assert req["body"]["remindClient"] is False
            assert req["body"]["skipWorkflowTrigger"] is True
        if resource == "manual_movement":
            assert req["body"]["sharedWithJurichat"] is False
            assert req["body"]["lawSuitId"] == PARENT
        if resource == "task_card":
            assert req["body"]["officeId"] == OFFICE
    if delete:
        parent = (
            PARENT
            if "{parent}" in delete or resource in {"manual_movement", "subtask", "task_comment", "consulting_register"}
            else None
        )
        expect = "0.01" if resource == "payment" else NAME
        prior = len(api._send.requests)
        with pytest.raises(ValueError, match="dryRun"):
            writes.delete(api, resource, RECORD, parent, None, False, None)
        assert len(api._send.requests) == prior
        preview = writes.delete(api, resource, RECORD, parent, None, True, None)
        assert preview["expectField"] == route.expect_field
        assert str(preview["wouldDelete"][route.expect_field]) == expect
        with pytest.raises(ValueError, match="differs from expect"):
            writes.delete(api, resource, RECORD, parent, "outro valor", False, None)
        assert all(req["method"] == "GET" for req in api._send.requests[prior:])
        writes.delete(api, resource, RECORD, parent, expect, False, None)
        req = api._send.requests[-1]
        assert (req["method"], req["path"], req["query"]) == ("DELETE", delete.format(id=RECORD, parent=PARENT), "")
        if resource == "transaction":
            assert req["body"] == {"ids": [RECORD], "deleteAll": False}
        elif route.delete_key and resource != "event":
            assert req["body"] == {route.delete_key: [RECORD] if route.delete_as_list else RECORD}


def test_protected_mutations(api_factory):
    api = api_factory({f"/workflow/{RECORD}": {"workflow": {"id": RECORD, "isActive": True}}})
    with pytest.raises(ValueError, match="Pause this workflow"):
        writes.mutate(api, "update", "workflow", RECORD, None, {"name": NAME})
    assert not mcp_call(
        api, "update_record", resource="workflow", id=RECORD, payload={"isActive": True}
    ).structured_content
    assert not mcp_call(api, "create_record", resource="signature", payload={"name": NAME}).structured_content
    assert not mcp_call(
        api,
        "create_record",
        resource="task_comment",
        parentId=RECORD,
        payload={"content": NAME, "mentionedUserIds": [PARENT]},
    ).structured_content
    assert all(req["method"] == "GET" for req in api._send.requests)


@pytest.mark.parametrize(
    ("entity", "segment", "public"), [("person", "people", "people"), ("lawsuit", "lawSuits", "law-suits")]
)
def test_file_versions_and_deletion(api_factory, entity, segment, public):
    root = f"offices/{OFFICE}/documents/{segment}/{RECORD}"
    api = api_factory(
        {
            "/user/me": {"office": {"id": OFFICE}},
            f"/file/{public}/{RECORD}": {"data": {"files": [{"id": PARENT, "name": NAME, "downloadUrl": "secret"}]}},
            f"/file/nodes/{PARENT}": {"id": PARENT, "name": NAME, "path": root + "/" + NAME},
            f"/file/nodes/{OFFICE}": {"id": OFFICE, "name": NAME, "path": root},
            "/file": {
                "data": {
                    "files": [{"id": RECORD, "nodeId": PARENT, "name": NAME}],
                    "folders": [{"id": PARENT, "name": NAME}],
                    "folderNodeId": OFFICE,
                }
            },
        }
    )
    result = mcp_call(api, "list_files", entity=entity, id=RECORD, folderId=PARENT, depth="all")
    assert result.structured_content["result"] == [{"id": PARENT, "name": NAME}]
    assert parse_qs(api._send.requests[-1]["query"])["folderId"] == [PARENT]
    result = mcp_call(api, "list_files", entity=entity, id=RECORD, nodes=True)
    assert result.structured_content["result"][0]["nodeId"] == PARENT
    assert parse_qs(api._send.requests[-1]["query"])["folder"] == [root]
    files.create_folder(api, entity, RECORD, NAME, None)
    assert api._send.requests[-1]["body"] == {"parentFolderPath": root, "subfolderName": NAME}
    files.create_folder(api, entity, RECORD, NAME, OFFICE)
    assert api._send.requests[-1]["body"] == {"parentNodeId": OFFICE, "subfolderName": NAME}
    for kind, route in [("file", "/file"), ("folder", "/file/folder")]:
        preview = mcp_call(api, "delete_file", entity=entity, id=RECORD, nodeId=PARENT, kind=kind, dryRun=True)
        assert preview.structured_content["wouldDelete"]["name"] == NAME
        result = mcp_call(api, "delete_file", entity=entity, id=RECORD, nodeId=PARENT, kind=kind, expect=NAME)
        assert not result.is_error
        assert api._send.requests[-1]["path"] == route
        assert parse_qs(api._send.requests[-1]["query"]) == {"nodeId": [PARENT]}
    with pytest.raises(ValueError, match="outside"):
        files.delete_node(api, entity, RECORD, OFFICE, True, NAME, False)


def test_upload_reads_artifact_for_current_account_and_uses_folder_id(api_factory, tmp_path):
    api = api_factory({})
    store = ArtifactStore(tmp_path / "artifacts")
    artifact = store.put(files.artifact_tenant(), "nota.txt", BytesIO(b"exemplo"), pdf=False)
    files.upload(api, RECORD, artifact.id, PARENT, store)
    request = api._send.requests[-1]
    assert request["path"] == f"/file/people/{RECORD}/json"
    assert request["body"] == {
        "file": {"name": "nota.txt", "mime_type": "text/plain", "content_base64": "ZXhlbXBsbw=="},
        "folderId": PARENT,
    }
    with credentials.scope("fictional-other-office"), pytest.raises(FileNotFoundError):
        files.upload(api, RECORD, artifact.id, PARENT, store)


def test_report_accept_and_signed_pdf_use_artifact_store(api_factory, tmp_path, monkeypatch):
    api = api_factory({f"/signature/{RECORD}": {"status": "signed", "documentKey": "offline-key"}})
    original_send = api._send
    requested = []

    def send(method, url, headers, body):
        if "/time-sheet/report" in url or "/signature/download/" in url:
            requested.append((method, url, headers["accept"]))
            answer = Response({})
            answer.content = b"%PDF-1.7\n%%EOF\n" if "/signature/download/" in url else b"PK\x03\x04test"
            return answer
        return original_send(method, url, headers, body)

    api._send = send
    store = ArtifactStore(tmp_path / "artifacts")
    monkeypatch.setattr("jurisync.core.artifacts._pdf_pages", lambda stream: 1)
    sheet = files.download(api, store, "timesheet_report", "excel", None, {"startDate": TODAY})
    signed = files.download(api, store, "signed_document", "pdf", RECORD, {})
    for artifact in (sheet, signed):
        TypeAdapter(JuridiqArtifact).validate_python(artifact)
        assert store.stat(files.artifact_tenant(), artifact["id"]).name == artifact["name"]
    assert requested == [
        ("GET", f"https://api.example.invalid/time-sheet/report?startDate={TODAY}&format=excel", "*/*"),
        ("GET", "https://api.example.invalid/signature/download/offline-key", "*/*"),
    ]
