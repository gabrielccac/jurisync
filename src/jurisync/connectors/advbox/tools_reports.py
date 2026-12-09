"""ADVBOX tools: BI reports, the user panel and Flowter automations (read-only)."""

from typing import Annotated, Any, Literal

from pydantic import Field

from jurisync.connectors.advbox.automations import PAGE_SIZE, AdvboxAutomations
from jurisync.connectors.advbox.reports import AdvboxReports
from jurisync.connectors.advbox.toolkit import Id, Page, _sliced, call
from jurisync.core import responses
from jurisync.core.mcp import READ_ONLY


def _fit_groups(answer):
    """The answer with its action-type groups cut to the answer budget (they grow with the office's groups)."""
    groups = answer.get("groups")
    if not groups:
        return answer
    rest = {key: value for key, value in answer.items() if key != "groups"}
    shown = responses.slice_budget(groups, reserve=len(responses.compact(rest)))
    if len(shown) == len(groups):
        return answer
    note = (
        f"The groups were cut to fit the answer: {len(shown)} of {len(groups)}; narrow the period or pass actionTypeId."
    )
    return {**rest, "groups": shown, "truncated": {"shown": len(shown), "total": len(groups)}, "note": note}


Rows = Annotated[int, Field(ge=1, le=100)]
Skip = Annotated[int, Field(ge=0)]


def register(server, client, documents):  # noqa: ARG001 - every tool module takes the same arguments
    """Register this module's tools on ``server``; ``client`` and ``documents`` are the tenant-local proxies."""
    reports = AdvboxReports(client)
    automations = AdvboxAutomations(client)

    @server.tool(
        name="advbox_get_report",
        title="Get ADVBOX report",
        description="Read-only BI. report: my_panel (your pending/completed/points), productivity (user ranking; period alltime or YYYY-MM), overdue (overdue tasks per task type), lifetime (time per phase and fees; period YYYY or YYYY-YYYY; actionTypeId = one type), expense (costs, max 2 years, slow). source: all, win or lost cases. Answer: figures. "
        + responses.ENVELOPE,
        annotations=READ_ONLY,
    )
    def get_report(
        report: Literal["my_panel", "productivity", "overdue", "lifetime", "expense"],
        period: str = "",
        source: Literal["all", "win", "lost"] = "all",
        actionTypeId: Annotated[str, Field(pattern=r"^[0-9]*$")] = "",
        limit: Rows = 20,
        offset: Skip = 0,
    ) -> dict[str, Any]:
        head = {"success": True, "report": report}
        if report == "my_panel":
            return {**head, **call(reports.my_panel)}
        if report == "productivity":
            result = call(lambda: reports.productivity(period))
            users = result["users"]
            return {
                **head,
                **_sliced(users, key="users", offset=offset, limit=limit, period=result["period"]),
            }
        if report == "overdue":
            rows, more = call(lambda: reports.overdue(offset, limit))
            shown = responses.slice_budget(rows)
            end = offset + len(shown)
            more = {"offset": end} if more is not None or len(shown) < len(rows) else None
            return {**head, **responses.listing(shown, key="tasks", more=more)}
        answer = call(
            (lambda: reports.lifetime(period, source, actionTypeId))
            if report == "lifetime"
            else lambda: reports.expense(period, source)
        )
        return {**head, **_fit_groups(answer)}

    @server.tool(
        name="advbox_list_automations",
        title="List ADVBOX automations (Flowter)",
        description="Read-only Flowter automations. List: name, trigger kind, on/off, what fires it. With automationId: the trigger and the events in order (task with delayDays, interval, condition, http, sms); http/sms are listed, never run or shown. archived=true: the archived ones. "
        + responses.ENVELOPE,
        annotations=READ_ONLY,
    )
    def list_automations(automationId: Id | None = None, archived: bool = False, page: Page = 1) -> dict[str, Any]:
        if automationId:
            return {"success": True, "automation": call(lambda: automations.detail(automationId, archived))}
        total, rows = call(lambda: automations.rows(page, archived))
        more = {"page": page + 1} if page * PAGE_SIZE < total else None
        return {
            "success": True,
            **responses.listing(rows, key="automations", total=total, more=more, archived=archived, page=page),
        }
