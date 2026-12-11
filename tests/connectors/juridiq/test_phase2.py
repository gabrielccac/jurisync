"""Offline evidence for the phase-two app routes and their MCP entry points."""

import json
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest

from jurisync.connectors.juridiq import files, reads, tools_records
from jurisync.core import credentials
from jurisync.core.artifacts import ArtifactStore
from tests.connectors.juridiq.test_coverage import (
    OFFICE,
    PARENT,
    RECORD,
    RECORD_ADAPTER,
    mcp_call,
)
from tests.connectors.juridiq.test_coverage import api_factory as api_factory
from tests.connectors.juridiq.test_juridiq import Response

OTHER = "00000000-0000-4000-8000-000000000004"
EXTRA = "00000000-0000-4000-8000-000000000005"
CNJ = "0000001-00.2030.8.26.0001"
DAY = "2030-01-01"
PRIVATE = "dado-ficticio-oculto"
ROW = {"id": RECORD, "name": "Pessoa fictícia", "officeId": PRIVATE}
PAGED = {"data": [ROW], "totalResults": 2, "totalPages": 2}
DEADLINE = {"date": DAY, "days": 5, "code": 1, "court": 1, "state": 1, "matter": 0, "deadline": 0, "processType": 1}
INTEREST = {"initialAmount": 100, "interestRate": 1, "monthlyContribution": 10, "months": 2}


@pytest.mark.parametrize(
    ("resource", "path", "record_id", "filters", "value", "expected"),
    [
        (
            "retrospective",
            "/metrics/retrospective",
            None,
            {"year": 2030},
            {"year": 2030, "tasks": {"completed": 2, "byMonth": [2]}, "persona": PRIVATE},
            {"year": 2030, "tasks": {"completed": 2, "byMonth": [2]}},
        ),
        (
            "office_retrospective",
            "/metrics/retrospective/office",
            None,
            {"year": 2030},
            {"year": 2030, "office": {"name": PRIVATE}, "team": {"members": 2, "top": [PRIVATE]}},
            {"year": 2030, "team": {"members": 2}},
        ),
        (
            "person_field_usage",
            f"/person-custom-fields/{RECORD}/usage",
            RECORD,
            {},
            {"filledCount": 2},
            {"filledCount": 2},
        ),
        (
            "person_history",
            f"/person/{RECORD}/history",
            RECORD,
            {},
            PAGED | {"data": [ROW | {"action": "UPDATE", "changes": {"phone": {"before": PRIVATE}}}]},
            [{"id": RECORD, "action": "UPDATE", "changedFields": ["phone"]}],
        ),
        (
            "person_documents",
            "/docs",
            None,
            {"personId": PARENT},
            {"data": [ROW | {"data": [PRIVATE]}]},
            [{"id": RECORD, "name": ROW["name"]}],
        ),
        (
            "person_document",
            f"/docs/{RECORD}/findOne",
            RECORD,
            {"personId": PARENT},
            {
                "data": ROW
                | {
                    "personId": PARENT,
                    "data": [{"type": "paragraph", "content": "Fictício", "props": {"url": PRIVATE}}],
                }
            },
            {"id": RECORD, "name": ROW["name"], "data": [{"type": "paragraph", "content": "Fictício"}]},
        ),
        (
            "file_roots",
            "/file/folders",
            None,
            {},
            [{"label": "Pasta fictícia", "nodeId": RECORD, "value": PRIVATE}],
            [{"label": "Pasta fictícia", "nodeId": RECORD}],
        ),
        (
            "recent_files",
            "/file/recents",
            None,
            {},
            [ROW | {"downloadUrl": PRIVATE, "type": {"extension": "txt", "url": PRIVATE}}],
            [{"id": RECORD, "name": ROW["name"], "type": {"extension": "txt"}}],
        ),
        (
            "wiki_pages",
            "/wiki/pages/tree",
            None,
            {},
            [{"id": RECORD, "title": "Página", "createdBy": PRIVATE}],
            [{"id": RECORD, "title": "Página"}],
        ),
        (
            "wiki_pages",
            f"/wiki/pages/{RECORD}",
            RECORD,
            {},
            {"id": RECORD, "version": 2, "content": [], "updatedByName": PRIVATE},
            {"id": RECORD, "version": 2, "content": [], "attachments": []},
        ),
        (
            "wiki_page_search",
            "/wiki/search",
            None,
            {"q": "Fictício"},
            [{"id": RECORD, "snippet": "Trecho", "officeId": PRIVATE}],
            [{"id": RECORD, "snippet": "Trecho"}],
        ),
        (
            "wiki_page_comments",
            f"/wiki/pages/{RECORD}/comments",
            RECORD,
            {},
            [
                {
                    "id": PARENT,
                    "body": "Comentário",
                    "authorId": PRIVATE,
                    "replies": [{"id": OTHER, "authorName": PRIVATE}],
                }
            ],
            [{"id": PARENT, "body": "Comentário", "replies": [{"id": OTHER}]}],
        ),
        (
            "wiki_favorites",
            "/wiki/favorites",
            None,
            {},
            [{"pageId": RECORD, "position": "a0", "authorId": PRIVATE}],
            [{"pageId": RECORD, "position": "a0"}],
        ),
        (
            "wiki_trash",
            "/wiki/trash",
            None,
            {},
            [{"id": RECORD, "canDelete": True, "userId": PRIVATE}],
            [{"id": RECORD, "canDelete": True}],
        ),
        (
            "lawsuit_field_usage",
            f"/law-suit-custom-fields/{RECORD}/usage",
            RECORD,
            {},
            {"filledCount": 3},
            {"filledCount": 3},
        ),
        (
            "linked_lawsuits",
            f"/lawSuit/linked/{RECORD}",
            RECORD,
            {},
            {"data": [ROW | {"processNumber": CNJ, "persons": [PRIVATE]}]},
            [{"id": RECORD, "processNumber": CNJ}],
        ),
        (
            "lawsuit_registration_preview",
            f"/lawSuit/cnj/{CNJ}",
            None,
            {"processNumber": CNJ},
            {"processNumber": CNJ, "isCreatedLawSuit": True, "persons": [PRIVATE]},
            {"processNumber": CNJ, "isCreatedLawSuit": True},
        ),
        (
            "publication_lawsuit_prefill",
            f"/publication/read-movement/{RECORD}/law-suit-prefill",
            RECORD,
            {},
            {"publicationMovementId": RECORD, "processNumber": CNJ, "opposingParties": [PRIVATE]},
            {"publicationMovementId": RECORD, "processNumber": CNJ},
        ),
        ("publication_count", "/publication/count", None, {}, {"count": 2}, {"count": 2}),
        (
            "publication_monitors",
            "/publication/settings",
            None,
            {},
            PAGED | {"data": [ROW | {"term": PRIVATE, "provider": "fictício"}]},
            [{"id": RECORD, "provider": "fictício"}],
        ),
        (
            "publication_monitors",
            f"/publication/settings/{RECORD}",
            RECORD,
            {},
            ROW | {"term": PRIVATE},
            {"id": RECORD},
        ),
        (
            "publication_tribunal_scopes",
            "/publication/tribunal-scopes",
            None,
            {},
            {"TEST": "Tribunal Fictício"},
            {"TEST": "Tribunal Fictício"},
        ),
        (
            "publication_linked_records",
            f"/publication/{RECORD}/linked-records",
            RECORD,
            {},
            {"tasks": [ROW], "events": [], "audiences": []},
            {"tasks": [{"id": RECORD}], "events": [], "audiences": []},
        ),
        (
            "calendar_blocks",
            "/calendar-block",
            None,
            {},
            {"items": [ROW | {"reason": PRIVATE, "allDay": True}]},
            [{"id": RECORD, "allDay": True}],
        ),
        (
            "overdue_task_counts",
            "/event/overdue-count",
            None,
            {"dateType": "finalDate", "start": DAY, "end": DAY},
            {"data": {DAY: 1}},
            {"data": {DAY: 1}},
        ),
        (
            "legal_deadline_options",
            "/juridiq-calc/legal-deadlines/options",
            None,
            {},
            {"states": [{"id": 1, "name": "Estado fictício", "extra": PRIVATE}]},
            {"states": [{"id": 1, "name": "Estado fictício"}]},
        ),
        (
            "legal_deadline",
            "/juridiq-calc/legal-deadlines/calculate",
            None,
            DEADLINE,
            {"finalDate": "08/01/2030", "counting": [PRIVATE]},
            {"finalDate": "08/01/2030"},
        ),
        (
            "consulting_field_usage",
            f"/consulting-custom-fields/{RECORD}/usage",
            RECORD,
            {},
            {"filledCount": 1},
            {"filledCount": 1},
        ),
        (
            "task_workflow_releases",
            f"/task/{RECORD}/workflow-releases",
            RECORD,
            {},
            {"data": [{"instanceId": PARENT, "config": PRIVATE}]},
            [{"instanceId": PARENT}],
        ),
        (
            "task_board_templates",
            "/task-board/templates",
            None,
            {},
            {
                "categories": [
                    {"id": "g", "templates": [{"id": "t", "boards": [{"name": "Quadro", "officeId": PRIVATE}]}]}
                ]
            },
            [{"id": "g", "templates": [{"id": "t", "boards": [{"name": "Quadro"}]}]}],
        ),
        (
            "workflow_templates",
            "/workflow/templates",
            None,
            {},
            {"groups": [{"id": "g", "templates": [{"id": "t", "trigger": "MANUAL", "content": PRIVATE}]}]},
            [{"id": "g", "templates": [{"id": "t", "trigger": "MANUAL"}]}],
        ),
        (
            "workflow_step_placement_rules",
            "/workflow/step-placement-rules",
            None,
            {},
            {"rules": {"rule": {"onlyAfter": ["a"], "context": PRIVATE}}},
            {"rules": {"rule": {"onlyAfter": ["a"]}}},
        ),
        (
            "workflow_requests",
            "/workflow/requests",
            None,
            {},
            {"items": [{"stepId": PARENT, "payload": PRIVATE}]},
            [{"stepId": PARENT}],
        ),
        (
            "workflow_start_items",
            "/workflow/start-items",
            None,
            {"module": "TASK", "search": "Fictício"},
            {"items": [{"value": RECORD, "label": "Fictício", "document": PRIVATE}]},
            [{"value": RECORD, "label": "Fictício"}],
        ),
        (
            "workflow_start_responsibles",
            f"/workflow/{RECORD}/start-responsibles",
            RECORD,
            {},
            {"items": [{"stepId": PARENT, "userId": OTHER, "email": PRIVATE}]},
            [{"stepId": PARENT, "userId": OTHER}],
        ),
        (
            "workflow_jurichat_status",
            "/workflow/jurichat/devices",
            None,
            {},
            {"connected": False, "devices": [PRIVATE]},
            {"connected": False},
        ),
        (
            "dashboard_home",
            "/general/home",
            None,
            {},
            {"indicators": {"total": 3}, "unreadPublications": [PRIVATE]},
            {"indicators": {"total": 3}},
        ),
        (
            "dashboard_chart",
            "/general/chart/90",
            None,
            {"type": 90},
            {"showMetrics": False, "lawSuitChart": {"labels": [PRIVATE]}},
            {"showMetrics": False},
        ),
        (
            "dashboard_schedule",
            "/general/schedule",
            None,
            {"day": DAY},
            {"schedule": [ROW | {"date": DAY}]},
            [{"id": RECORD, "date": DAY}],
        ),
        ("general_search", "/general/search/lawsuits", None, {"module": "lawsuits"}, PAGED, [{"id": RECORD}]),
        (
            "generic_table",
            "/generic-tables",
            None,
            {"module": "task", "title": "Fictício"},
            {
                "data": [ROW | {"title": "Tarefa"}],
                "pagination": {"totalPages": 2},
                "ordernationColumns": ["title", PRIVATE],
            },
            [{"id": RECORD, "title": "Tarefa"}],
        ),
        (
            "generic_table_templates",
            "/generic-tables/templates",
            None,
            {},
            {"tasks": [ROW]},
            {"tasks": [{"id": RECORD, "name": ROW["name"]}]},
        ),
        (
            "productivity_metrics",
            "/metrics",
            None,
            {"startDate": DAY, "endDate": DAY, "periodType": "custom", "dateFilterType": "dateInitialAndFinal"},
            {"data": {"totalTasks": 1, "tasksByUser": [PRIVATE]}},
            {"data": {"totalTasks": 1}},
        ),
        (
            "report_presets",
            "/report-presets",
            None,
            {"type": "tasks"},
            [ROW | {"type": "tasks", "filters": PRIVATE}],
            [{"id": RECORD, "name": ROW["name"], "type": "tasks"}],
        ),
        (
            "audit_log",
            "/audit-log",
            None,
            {"entityId": RECORD},
            PAGED | {"data": [ROW | {"entityId": RECORD, "changes": PRIVATE}]},
            [{"id": RECORD, "entityId": RECORD}],
        ),
        (
            "notification_summary",
            "/notifications/summary",
            None,
            {},
            {"unread": 2, "unreadByLink": {"tasks": 2}},
            {"unread": 2, "unreadByLink": {"tasks": 2}},
        ),
        (
            "notifications",
            "/notifications/list",
            None,
            {},
            PAGED | {"data": [ROW | {"event": "TASK", "payload": PRIVATE}]},
            [{"id": RECORD, "event": "TASK"}],
        ),
        (
            "integration_status",
            "/integrations/status",
            None,
            {},
            {"api": True, "claudeMcp": {"state": "active", "token": PRIVATE}},
            {"api": True, "claudeMcp": {"state": "active"}},
        ),
        (
            "athena_status",
            "/juridiq-ai-assistant/settings",
            None,
            {},
            {"selectedModel": {"id": "a", "label": "Modelo", "token": PRIVATE}},
            {"selectedModel": {"id": "a", "label": "Modelo"}},
        ),
        (
            "athena_learning_status",
            "/juridiq-ai-assistant/office-learning/status",
            None,
            {},
            {"data": {"learningEnabled": True, "hasProfile": False, "profile": PRIVATE}},
            {"learningEnabled": True, "hasProfile": False},
        ),
        (
            "athena_usage_summary",
            "/juridiq-ai-assistant/usage/summary",
            None,
            {},
            {"totals": {"messages": 1, "creditsCharged": 0, "internalCostBrl": 10}, "byUser": [PRIVATE]},
            {"totals": {"messages": 1, "creditsCharged": 0}},
        ),
        (
            "office_preferences",
            f"/office/{OFFICE}",
            None,
            {},
            {"timezone": "America/Sao_Paulo", "referralToken": PRIVATE},
            {"timezone": "America/Sao_Paulo"},
        ),
        (
            "office_oabs",
            "/office-oabs",
            None,
            {},
            [{"id": RECORD, "uf": "SP", "number": PRIVATE}],
            [{"id": RECORD, "uf": "SP"}],
        ),
        (
            "alert_settings",
            "/alert-settings",
            None,
            {},
            {"receiveTasks": True, "responsibleId": PRIVATE},
            {"receiveTasks": True},
        ),
        (
            "calculation_indices",
            "/juridiq-calc/calculations/indices",
            None,
            {},
            {"indices": [{"id": 1, "name": "Índice", "token": PRIVATE}]},
            [{"id": 1, "name": "Índice"}],
        ),
        (
            "calculation_tables",
            "/juridiq-calc/calculations/tables",
            None,
            {},
            {"tables": [{"id": 1, "name": "Tabela", "legacyCatalogId": 3}]},
            [{"id": 1, "name": "Tabela"}],
        ),
        (
            "calculation_table_composition",
            "/juridiq-calc/calculations/tables/1/composition",
            None,
            {"tableId": 1},
            {"segments": [{"indexId": 2, "interest": "0", "note": PRIVATE}]},
            [{"indexId": 2, "interest": "0"}],
        ),
        (
            "calculation_history",
            "/juridiq-calc/calculations/history",
            None,
            {},
            PAGED | {"data": [ROW | {"input": PRIVATE}]},
            [{"id": RECORD, "name": ROW["name"]}],
        ),
        (
            "dre_layout",
            "/financial/dre-layout",
            None,
            {},
            {"lines": [ROW], "categories": [ROW]},
            [{"id": RECORD, "name": ROW["name"]}],
        ),
        ("dre_template", "/financial/dre-template", None, {}, {"items": [ROW]}, [{"name": ROW["name"]}]),
        (
            "partner_options",
            "/financial/partners/options",
            None,
            {"name": "Fictício"},
            [ROW | {"photoUrl": PRIVATE}],
            [{"id": RECORD, "name": ROW["name"]}],
        ),
        (
            "partner_metrics",
            "/metrics/partners",
            None,
            {"startDate": DAY, "endDate": DAY, "periodType": "custom"},
            {"totalPartners": 1, "lawsuitsByPartner": [PRIVATE]},
            {"totalPartners": 1},
        ),
        (
            "credits_summary",
            "/credits/summary",
            None,
            {},
            {"calculatorCredits": {"used": 1, "id": PRIVATE}},
            {"calculatorCredits": {"used": 1}},
        ),
        ("fiscal_status", "/invoices/fiscal-status", None, {}, {"configured": False}, {"configured": False}),
        ("interest_simple", "/juridiq-calc/interest/simple", None, INTEREST, {"total": "110"}, {"total": "110"}),
        ("interest_compound", "/juridiq-calc/interest/compound", None, INTEREST, {"total": "110"}, {"total": "110"}),
        (
            "interest_fixed_installment",
            "/juridiq-calc/interest/fixed-installment",
            None,
            {"amount": 100, "interestRate": 1, "numberOfInstallments": 2, "formula": "PRICE"},
            {"installmentValues": [{"index": 1, "value": "50", "extra": PRIVATE}]},
            {"installmentValues": [{"index": 1, "value": "50"}]},
        ),
        (
            "interest_loan",
            "/juridiq-calc/interest/loan",
            None,
            {"amount": 100, "installmentValue": 55, "numberOfInstallments": 2},
            {"annualInterestRateFormatted": "1"},
            {"annualInterestRateFormatted": "1"},
        ),
    ],
)
def test_projected_reads(api_factory, monkeypatch, resource, path, record_id, filters, value, expected):
    monkeypatch.setenv("JURIDIQ_ALLOW_WRITES", "false")
    api = api_factory({path: value, "/user/me": {"office": {"id": OFFICE}}})
    finance = resource in reads.FINANCE_READS
    tool = "read_finance" if finance else "read_records"
    args = {"resource": resource, "filters": filters}
    if record_id:
        args["id"] = record_id
    response = mcp_call(api, tool, **args)
    assert not response.is_error, response.content
    result = RECORD_ADAPTER.validate_python(response.structured_content)
    assert result["result"] == expected
    assert PRIVATE not in json.dumps(result)
    request = api._send.requests[-1]
    assert request["path"] == path
    route = (reads.FINANCE_READS if finance else reads.RECORD_READS)[resource]
    assert request["method"] == ("POST" if route.post else "GET")
    if route.pagination == "page" and not (record_id and route.detail):
        params = (
            request["body"]["pagination"]
            if route.post
            else {k: int(v[0]) for k, v in parse_qs(request["query"]).items() if k in {"page", "limit"}}
        )
        assert params == {"page": 1, "limit": 30}
    if value == PAGED:
        assert result["next"]["page"] == 2


@pytest.mark.parametrize(
    ("resource", "record_id", "body", "path", "method", "sent"),
    [
        (
            "person_batch_tags",
            None,
            {"ids": [RECORD, PARENT], "tags": [OTHER]},
            "/person/batch-update",
            "PATCH",
            {"ids": [RECORD, PARENT], "tags": [OTHER]},
        ),
        (
            "person_unify",
            RECORD,
            {"ids": [PARENT]},
            "/person/unify-persons",
            "POST",
            {"primaryPersonId": RECORD, "duplicatePersonIds": [PARENT]},
        ),
        (
            "lawsuit_batch_archive",
            None,
            {"ids": [RECORD, PARENT], "status": "archived"},
            "/lawSuit/batch-update",
            "PATCH",
            [{"id": RECORD, "status": "archived"}, {"id": PARENT, "status": "archived"}],
        ),
        (
            "lawsuit_unlink",
            RECORD,
            {"ids": [PARENT]},
            f"/lawSuit/linked/{RECORD}",
            "PATCH",
            {"linkedLawSuitId": [PARENT]},
        ),
        (
            "movement_handled",
            RECORD,
            {"isHandled": False},
            f"/movements/read-movement/{RECORD}",
            "PATCH",
            {"isHandled": False},
        ),
        (
            "movements_handled",
            None,
            {"ids": [RECORD, PARENT]},
            "/movements/read-movements-many",
            "PATCH",
            {"ids": [RECORD, PARENT]},
        ),
        (
            "task_batch_archive",
            None,
            {"ids": [RECORD], "isArchived": True},
            "/task/batch-update",
            "PATCH",
            [{"id": RECORD, "isArchived": True}],
        ),
        (
            "task_reorder_subtasks",
            RECORD,
            {"subtaskIds": [OTHER, PARENT]},
            "/task/subtasks/reorder",
            "PATCH",
            {"taskId": RECORD, "subtaskIds": [OTHER, PARENT]},
        ),
        (
            "timesheet_cancel",
            None,
            {"ids": [PARENT], "cancelReason": "Cancelamento fictício"},
            "/time-sheet/cancel",
            "PATCH",
            {"ids": [PARENT], "cancelReason": "Cancelamento fictício"},
        ),
        (
            "wiki_page_move",
            RECORD,
            {"parentId": PARENT, "position": "a0"},
            f"/wiki/pages/{RECORD}/move",
            "POST",
            {"parentId": PARENT, "position": "a0"},
        ),
        (
            "wiki_page_duplicate",
            RECORD,
            {"position": "a0"},
            f"/wiki/pages/{RECORD}/duplicate",
            "POST",
            {"target": "private", "position": "a0"},
        ),
        ("wiki_page_trash", RECORD, {}, f"/wiki/pages/{RECORD}/trash", "POST", {}),
        ("wiki_page_restore", RECORD, {}, f"/wiki/pages/{RECORD}/restore", "POST", {}),
        (
            "transaction_split",
            RECORD,
            {"parts": [{"amount": 0.01}, {"amount": 0.01}]},
            f"/financial/transactions/{RECORD}/split",
            "POST",
            {"parts": [{"amount": 0.01}, {"amount": 0.01}]},
        ),
        (
            "transaction_redistribute",
            PARENT,
            {"totalValue": 0.04},
            f"/financial/transactions/{PARENT}/redistribute",
            "PATCH",
            {"totalValue": 0.04},
        ),
    ],
)
def test_confirmed_updates(api_factory, resource, record_id, body, path, method, sent):
    wiki = [
        {"id": item, "title": "Página fictícia", "visibility": "private", "canDelete": True}
        for item in (RECORD, PARENT)
    ]
    installments = {
        "schedulingId": EXTRA,
        "paidCount": 0,
        "installments": [{"id": item, "value": 0.01, "isPaid": False} for item in (PARENT, OTHER)],
    }
    routes = {
        path: {"id": RECORD, "updated": 1, "officeId": PRIVATE},
        "/wiki/pages/tree": wiki,
        "/wiki/trash": wiki,
        f"/wiki/pages/{PARENT}": wiki[1],
        "/movements/": {"data": [ROW, {"id": PARENT, "isHandled": False}]},
        f"/lawSuit/linked/{RECORD}": {"data": [{"id": PARENT}]},
        f"/time-sheet/{PARENT}": {"id": PARENT, "status": "PENDING"},
        f"/task/{RECORD}": ROW | {"subtasks": [{"id": PARENT}, {"id": OTHER}]},
        f"/financial/transactions/{RECORD}": ROW | {"value": 0.02, "isPaid": False, "type": "outcoming"},
        f"/financial/transactions/{PARENT}": {"id": PARENT, "value": 0.01, "isPaid": False, "schedulingId": EXTRA},
        f"/financial/transactions/{PARENT}/installments": installments,
    }
    for item in (RECORD, PARENT):
        routes[f"/person/{item}"] = {"id": item, "personOriginId": OFFICE, "name": "Pessoa fictícia"}
        routes[f"/lawSuit/{item}"] = {"id": item, "status": "active", "processNumber": CNJ}
    api = api_factory(routes)
    args = {"resource": resource, "payload": body}
    if record_id:
        args["id"] = record_id
    preview = mcp_call(api, "update_record", **args, dryRun=True)
    assert not preview.is_error, preview.content
    assert preview.structured_content["affected"]
    assert all(request["method"] == "GET" for request in api._send.requests)
    refused = mcp_call(api, "update_record", **args, expect="stale")
    assert refused.is_error
    assert all(request["method"] == "GET" for request in api._send.requests)
    result = mcp_call(api, "update_record", **args, expect=preview.structured_content["expect"])
    assert not result.is_error, result.content
    (request,) = [request for request in api._send.requests if request["method"] != "GET"]
    assert (request["method"], request["path"], request["body"]) == (method, path, sent)
    assert PRIVATE not in json.dumps(result.structured_content)


@pytest.mark.parametrize(
    ("resource", "path", "body", "expected"),
    [
        (
            "person_document",
            "/docs/create",
            {"personId": PARENT, "name": "Documento"},
            {"personId": PARENT, "name": "Documento"},
        ),
        (
            "calendar_block",
            "/calendar-block",
            {"kind": "date", "allDay": True, "startDate": DAY},
            {"kind": "date", "allDay": True, "startDate": DAY, "scope": "me"},
        ),
        (
            "wiki_page",
            "/wiki/pages",
            {"title": "Página fictícia", "position": "a0"},
            {"title": "Página fictícia", "position": "a0", "visibility": "private", "content": []},
        ),
        (
            "wiki_favorite",
            "/wiki/favorites",
            {"pageId": PARENT, "position": "a0"},
            {"pageId": PARENT, "position": "a0"},
        ),
    ],
)
def test_projected_creates(api_factory, resource, path, body, expected):
    api = api_factory({path: ROW, f"/person/{PARENT}": {"id": PARENT}, f"/wiki/pages/{PARENT}": {"id": PARENT}})
    result = mcp_call(api, "create_record", resource=resource, payload=body)
    assert not result.is_error, result.content
    assert api._send.requests[-1]["body"] == expected
    assert PRIVATE not in json.dumps(result.structured_content)


def test_wiki_optimistic_updates_and_delete(api_factory):
    item = {"id": RECORD, "version": 2, "visibility": "private", "canDelete": True, "title": "Fictícia"}
    api = api_factory({f"/wiki/pages/{RECORD}": item, "/wiki/trash": [item]})
    stale = mcp_call(api, "update_record", resource="wiki_page", id=RECORD, payload={"version": 1, "title": "Fictícia"})
    assert stale.is_error
    changed = mcp_call(
        api, "update_record", resource="wiki_page", id=RECORD, payload={"version": 2, "title": "Fictícia"}
    )
    assert not changed.is_error, changed.content
    preview = mcp_call(api, "delete_record", resource="wiki_page", id=RECORD, dryRun=True)
    assert not preview.is_error, preview.content
    assert preview.structured_content["affected"]["id"] == RECORD
    deleted = mcp_call(
        api, "delete_record", resource="wiki_page", id=RECORD, expect=preview.structured_content["expect"]
    )
    assert not deleted.is_error, deleted.content
    assert [r["method"] for r in api._send.requests if r["method"] != "GET"] == ["PATCH", "DELETE"]


def test_favorite_and_calendar_confirmations(api_factory):
    api = api_factory(
        {
            "/wiki/favorites": [{"pageId": RECORD, "position": "a0"}],
            f"/wiki/favorites/{RECORD}": {"pageId": RECORD, "position": "a1"},
            "/calendar-block": {"items": [{"id": RECORD, "canDelete": True, "reason": PRIVATE}]},
            f"/calendar-block/{RECORD}": {},
        }
    )
    favorite = mcp_call(api, "update_record", resource="wiki_favorite", id=RECORD, payload={"position": "a1"})
    assert favorite.structured_content["position"] == "a1"
    for resource in ("wiki_favorite", "calendar_block"):
        preview = mcp_call(api, "delete_record", resource=resource, id=RECORD, dryRun=True)
        assert not preview.is_error, preview.content
        assert PRIVATE not in json.dumps(preview.structured_content)
        result = mcp_call(api, "delete_record", resource=resource, id=RECORD, expect=RECORD)
        assert not result.is_error, result.content


def test_validation_and_compact_legacy_discovery(api_factory):
    api = api_factory({})
    fields = mcp_call(api, "get_record_fields", resource="lawsuit").structured_content
    assert "serviceStep" in fields["create"]["required"]
    assert fields["update"]["schema"]["additionalProperties"] is False
    missing = mcp_call(api, "create_lawsuit", payload={"invalid": True})
    assert missing.is_error
    duplicate = mcp_call(
        api, "update_record", resource="person_batch_tags", payload={"ids": [RECORD] * 2, "tags": [OTHER]}, dryRun=True
    )
    assert duplicate.is_error
    assert api._send.requests == []


class BinaryResponse(Response):
    def __init__(self, payload, content, code=200):
        super().__init__(payload, code)
        self.content = content


def binary_send(api, handlers):
    fake = api._send
    requests = []

    def send(method, url, headers, body):
        parts = urlsplit(url)
        handler = handlers.get((method, parts.path))
        if handler is None:
            return fake(method, url, headers, body)
        requests.append((method, parts, headers, body))
        return handler

    api._send = send
    return requests


def drive_routes():
    root = f"offices/{OFFICE}/documents"
    return root, {
        "/user/me": {"office": {"id": OFFICE}},
        "/file/folders": [{"label": "Pasta fictícia", "value": root, "nodeId": OTHER}],
        f"/file/nodes/{OTHER}": {"path": root, "name": "Pasta fictícia"},
        f"/file/nodes/{RECORD}": {"path": f"{root}/nota.txt", "name": "nota.txt", "nodeId": RECORD},
        f"/file/nodes/{PARENT}": {"path": f"{root}/destino", "name": "destino", "nodeId": PARENT},
        "/file": {
            "files": [{"nodeId": RECORD, "name": "nota.txt"}],
            "folders": [{"nodeId": PARENT, "name": "destino"}],
        },
    }


@pytest.fixture
def artifact_store(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts")
    monkeypatch.setattr(tools_records, "ArtifactStore", lambda: store)
    return store


def test_drive_folder_resolves_nodes_without_exposing_storage_paths(api_factory):
    root, routes = drive_routes()
    routes["/file"]["folders"][0]["path"] = root
    api = api_factory(routes)
    result = mcp_call(
        api, "read_records", resource="drive_folder", id=OTHER, filters={"rootNodeId": OTHER, "kind": "folders"}
    )
    assert not result.is_error, result.content
    assert result.structured_content["result"] == [{"nodeId": PARENT, "name": "destino"}]
    assert parse_qs(api._send.requests[-1]["query"]) == {"folder": [root], "page": ["1"], "limit": ["30"]}


def test_drive_upload_only_sends_bytes_to_signed_storage(api_factory, artifact_store):
    root, routes = drive_routes()
    signed = "https://storage.googleapis.com/test-upload?signature=synthetic"
    routes |= {
        "/file/uploads": {"key": "tenant-file-test", "uploadUrl": signed, "headers": {"Content-Type": "text/plain"}},
        "/file/uploads/complete": ROW | {"nodeId": RECORD, "downloadUrl": PRIVATE},
    }
    api = api_factory(routes)
    fake = api._send
    external = binary_send(api, {("PUT", "/test-upload"): BinaryResponse({}, b"")})
    source = artifact_store.put(files.artifact_tenant(), "novo.txt", BytesIO(b"ficticio"), pdf=False)
    result = mcp_call(
        api,
        "create_record",
        resource="drive_file",
        payload={"artifactId": source.id, "rootNodeId": OTHER, "folderNodeId": PARENT},
    )
    assert not result.is_error, result.content
    assert result.structured_content["nodeId"] == RECORD
    assert PRIVATE not in json.dumps(result.structured_content)
    (put,) = external
    assert put[1].geturl() == signed
    assert put[2:] == ({"content-type": "text/plain"}, b"ficticio")
    assert [r["body"] for r in fake.requests if r["path"] == "/file/uploads"] == [
        {"path": f"{root}/destino/novo.txt", "contentType": "text/plain", "size": 8}
    ]
    assert fake.requests[-1]["body"] == {"key": "tenant-file-test", "name": "novo.txt"}


@pytest.mark.parametrize(
    ("resource", "id", "payload", "path", "method", "sent"),
    [
        (
            "drive_rename",
            RECORD,
            {"rootNodeId": OTHER, "newName": "renomeado.txt"},
            "/file",
            "PATCH",
            {"nodeId": RECORD, "type": "file", "newName": "renomeado.txt"},
        ),
        (
            "drive_move",
            RECORD,
            {"rootNodeId": OTHER, "destinationNodeId": PARENT},
            "/file/move",
            "POST",
            {"nodeId": RECORD, "type": "file", "destinationNodeId": PARENT},
        ),
        (
            "drive_reorder",
            OTHER,
            {"rootNodeId": OTHER, "nodeIds": [PARENT, RECORD]},
            "/file/reorder",
            "POST",
            {"parentNodeId": OTHER, "nodeIds": [PARENT, RECORD]},
        ),
    ],
)
def test_drive_confirmed_changes(api_factory, resource, id, payload, path, method, sent):
    _, routes = drive_routes()
    api = api_factory(routes)
    fake = api._send
    args = {"resource": resource, "id": id, "payload": payload}
    preview = mcp_call(api, "update_record", **args, dryRun=True)
    assert not preview.is_error, preview.content
    assert all(request["method"] == "GET" for request in fake.requests)
    result = mcp_call(api, "update_record", **args, expect=preview.structured_content["expect"])
    assert not result.is_error, result.content
    (actual,) = [r for r in fake.requests if r["method"] != "GET"]
    assert (actual["method"], actual["path"], actual["body"]) == (method, path, sent)


def test_drive_zip_without_write_grant(api_factory, artifact_store, monkeypatch):
    monkeypatch.setenv("JURIDIQ_ALLOW_WRITES", "false")
    _, routes = drive_routes()
    api = api_factory(routes)
    content = b"PK\x03\x04fake"
    external = binary_send(api, {("POST", "/file/zip"): BinaryResponse({}, content)})
    result = mcp_call(
        api, "download_artifact", resource="drive_zip", filters={"rootNodeId": OTHER, "nodeIds": [RECORD]}
    )
    assert not result.is_error, result.content
    assert json.loads(external[0][3]) == {"items": [{"nodeId": RECORD, "type": "file"}]}
    artifact, stream = artifact_store.get(files.artifact_tenant(), result.structured_content["id"])
    with stream:
        assert stream.read() == content
    assert artifact.name == "arquivos.zip"


def test_wiki_attachment_upload_download_and_tenant_isolation(api_factory, artifact_store, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = f"offices/{OFFICE}/wiki/{EXTRA}/nota.txt"
    signed = "https://storage.googleapis.com/test-download?signature=synthetic"
    api = api_factory(
        {
            f"/wiki/pages/{RECORD}": {"id": RECORD, "visibility": "private", "content": [{"props": {"url": path}}]},
            "/wiki/attachments/url": {"url": signed},
            "/user/me": {"office": {"id": OFFICE}},
        }
    )
    external = binary_send(
        api,
        {
            ("POST", f"/wiki/pages/{RECORD}/attachments"): BinaryResponse(
                {"path": path, "name": "nota.txt", "size": 4}, b""
            ),
            ("GET", "/test-download"): BinaryResponse({}, b"nota", 206),
        },
    )
    values = {
        "JURIDIQ_ALLOW_WRITES": "true",
        "JURIDIQ_EMAIL": "offline@example.invalid",
        "JURIDIQ_PASSWORD": "offline-only",
        "JURIDIQ_API_BASE_URL": "https://api.example.invalid",
        "JURIDIQ_LOGIN_URL": "https://api.example.invalid/auth/login",
    }
    with credentials.scope("teste-a", values):
        source = artifact_store.put(files.artifact_tenant(), "nota.txt", BytesIO(b"nota"), pdf=False)
        uploaded = mcp_call(
            api, "create_record", resource="wiki_attachment", payload={"artifactId": source.id, "pageId": RECORD}
        )
        assert not uploaded.is_error, uploaded.content
        assert b"nota" in external[0][3]
        assert path not in json.dumps(uploaded.structured_content)
        reference = uploaded.structured_content["attachmentId"]
        for attachment_id in (reference, EXTRA):
            downloaded = mcp_call(
                api, "download_artifact", resource="wiki_attachment", id=RECORD, filters={"attachmentId": attachment_id}
            )
            assert not downloaded.is_error, downloaded.content
            _, stream = artifact_store.get(files.artifact_tenant(), downloaded.structured_content["id"])
            with stream:
                assert stream.read() == b"nota"
    assert external[-1][2] == {"accept": "*/*"}
    with credentials.scope("teste-b", values):
        refused = mcp_call(
            api, "download_artifact", resource="wiki_attachment", id=RECORD, filters={"attachmentId": reference}
        )
        assert refused.is_error


def test_letterhead_multipart(api_factory, artifact_store, monkeypatch):
    api = api_factory({})
    source = artifact_store.put(files.artifact_tenant(), "modelo.docx", BytesIO(b"PK\x03\x04arquivo"), pdf=False)
    external = binary_send(
        api, {("POST", "/document-template/letterhead/convert"): BinaryResponse({}, b"%PDF-ficticio")}
    )
    monkeypatch.setattr(
        files,
        "save_artifact",
        lambda store, name, content, pdf: {
            "id": source.id,
            "name": name,
            "size": len(content),
            "pages": 1 if pdf else None,
            "sha256": source.sha256,
            "expiresAt": "2030-01-01T00:00:00Z",
        },
    )
    result = mcp_call(api, "download_artifact", resource="letterhead_pdf", filters={"artifactId": source.id})
    assert not result.is_error, result.content
    assert result.structured_content["name"] == "papel-timbrado.pdf"
    assert external[0][2]["content-type"].startswith("multipart/form-data; boundary=")
    assert b'filename="modelo.docx"' in external[0][3]


@pytest.mark.parametrize(
    ("kind", "filters"),
    [
        ("audiences", {"initialDate": DAY, "finalDate": DAY}),
        ("tasks", {"title": "Fictício", "initialDate": DAY, "finalDate": DAY}),
        ("people", {"name": "Fictícia"}),
        ("lawsuits", {"processNumber": CNJ}),
        ("partners", {"partnerId": OTHER}),
        ("partners-metrics", {"startDate": DAY, "endDate": DAY, "partnerId": OTHER}),
    ],
)
def test_report_export_status_and_download(api_factory, artifact_store, kind, filters, monkeypatch):
    monkeypatch.setenv("JURIDIQ_ALLOW_WRITES", "false")
    api = api_factory(
        {
            f"/reports/{kind}": {"jobId": RECORD, "status": "queued", "downloadUrl": PRIVATE},
            f"/reports/status/{RECORD}": {
                "jobId": RECORD,
                "status": "completed",
                "progress": 100,
                "downloadUrl": PRIVATE,
            },
        }
    )
    fake = api._send
    binary_send(api, {("GET", f"/reports/download/{RECORD}"): BinaryResponse({}, b"PK\x03\x04planilha")})
    created = mcp_call(api, "read_records", resource="report_export", filters={"type": kind, **filters})
    assert not created.is_error, created.content
    job = created.structured_content["result"]["job"]
    assert PRIVATE not in json.dumps(created.structured_content)
    assert fake.requests[0]["body"]["format"] == "excel"
    status = mcp_call(api, "read_records", resource="report_status", filters={"job": job})
    assert status.structured_content["result"] == {"status": "completed", "progress": 100}
    direct = mcp_call(api, "read_records", resource="report_status", filters={"job": RECORD})
    assert direct.is_error
    downloaded = mcp_call(api, "download_artifact", resource="report", filters={"job": job})
    assert not downloaded.is_error, downloaded.content
    _, stream = artifact_store.get(files.artifact_tenant(), downloaded.structured_content["id"])
    with stream:
        assert stream.read() == b"PK\x03\x04planilha"


def test_transaction_import_confirms_one_new_row(api_factory):
    row = {
        "key": "linha-1",
        "status": "new",
        "date": DAY,
        "amount": 0.01,
        "description": "Fictício",
        "match": None,
        "suggestion": None,
    }
    routes = {
        f"/financial/bills/{RECORD}": {"id": RECORD, "bankAccount": None},
        "/financial/transactions/import/preview": {"rows": [row], "statement": None},
        "/financial/transactions/import": {"created": 1, "reconciled": 0, "officeId": PRIVATE},
    }
    api = api_factory(routes)
    filters = {"billId": RECORD, "content": "date,description,value\n2030-01-01,Ficticio,0.01"}
    listed = mcp_call(api, "read_finance", resource="transaction_import_preview", filters=filters)
    assert not listed.is_error, listed.content
    assert listed.structured_content["result"] == [{"key": "linha-1", "status": "new", "date": DAY, "amount": 0.01}]
    args = {"resource": "transaction_import", "payload": filters | {"rowKey": "linha-1"}}
    preview = mcp_call(api, "create_record", **args, dryRun=True)
    assert not preview.is_error, preview.content
    assert len([r for r in api._send.requests if r["path"] == "/financial/transactions/import"]) == 0
    created = mcp_call(api, "create_record", **args, expect=preview.structured_content["expect"])
    assert created.structured_content == {"created": 1, "reconciled": 0}
    assert api._send.requests[-1]["body"]["rows"][0]["markAsPaid"] is False
