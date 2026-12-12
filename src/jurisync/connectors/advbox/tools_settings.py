"""ADVBOX agenda, settings and financial transactions."""

from typing import Annotated, Any, Literal

from pydantic import Field

from jurisync.connectors.advbox.toolkit import (
    Date,
    Id,
    Money,
    Offset,
    OptionalDate,
    Page,
    WriteDryRun,
    _cut_note,
    _sliced,
    call,
    write,
)
from jurisync.core import responses
from jurisync.core.mcp import (
    READ_ONLY,
    WRITE,
)


def register_reads(server, client):
    @server.tool(
        name="advbox_list_agenda",
        title="List ADVBOX agenda",
        description="Agenda: tasks and appointments between start and end (at most 62 days, whole office unless responsible), by appointment date or fatal deadline (column); completed=true lists the done ones. includeOverdue adds the logged-in user's overdue count. Cost: reads the window; offset pages it. Answer: postId, start, deadline, task, processNumber, status (pending/completed/overdue), users with important/urgent. "
        + responses.ENVELOPE
        + " "
        + responses.DATES
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_agenda(
        start: Date,
        end: Date,
        responsible: Annotated[int, Field(ge=0, description="One user id (advbox_list_members); 0 = everyone.")] = 0,
        column: Literal["start", "date_deadline"] = "start",
        completed: bool = False,
        includeOverdue: bool = False,
        offset: Offset = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
    ) -> dict[str, Any]:
        result = call(
            lambda: client.list_agenda(
                start,
                end,
                user=responsible or "",
                column=column,
                completed=completed,
                include_overdue=includeOverdue,
            )
        )
        extra = {"overdueCount": result["overdueCount"]} if "overdueCount" in result else {}
        return _sliced(result["events"], key="events", offset=offset, limit=limit, start=start, end=end, **extra)

    @server.tool(
        name="advbox_get_settings",
        title="Get ADVBOX office settings",
        description="One of the office's lists with ids, for the other tools: origins, task_types, stages (sub-stages/Etapas), lawsuit_types (with group), groups, users, partners, workflows, squads (Times), courts, systems, and financial (accounts with creditCard/asaas flags, cost centers, departments, expense and revenue categories). search filters by name; archived lists the archived (origins, stages, lawsuit_types, groups, workflows, squads). Cost: pageSize rows (financial: whole). "
        + responses.ENVELOPE
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def get_settings(
        table: Literal[
            "origins",
            "task_types",
            "stages",
            "lawsuit_types",
            "groups",
            "users",
            "partners",
            "workflows",
            "squads",
            "courts",
            "systems",
            "financial",
        ],  # fmt: skip
        search: Annotated[str, Field(max_length=60, description="Name contains; empty = all.")] = "",
        page: Page = 1,
        pageSize: Annotated[int, Field(ge=1, le=100)] = 100,
        archived: bool = False,
    ) -> dict[str, Any]:
        result = call(
            lambda: client.get_settings(table, page=page, pageSize=pageSize, search=search, archived=archived)
        )
        if table == "financial":
            return {"success": True, "table": table, **result}
        shown = responses.slice_budget(result["records"])
        more = (
            {"page": page + 1} if len(shown) == len(result["records"]) and page * pageSize < result["total"] else None
        )
        cut = _cut_note(shown, result["records"])
        return {
            "success": True,
            **responses.listing(
                shown, key="records", total=result["total"], more=more, table=table, page=page, pageSize=pageSize, **cut
            ),
        }

    @server.tool(
        name="advbox_get_transaction",
        title="Get ADVBOX financial entry",
        description="One financial entry (lançamento) by id: type, account, cost center, category, customer/lawsuit ids, description, amount, due and payment dates, competence. ADVBOX gives no general listing to this user; a 404 may also mean no financial permission. Read-only.",
        annotations=READ_ONLY,
    )
    def get_transaction(transactionId: Id) -> dict[str, Any]:
        return {"success": True, "transaction": call(lambda: client.get_transaction(transactionId))}


def register_writes(server, client):
    @server.tool(
        name="advbox_create_transaction",
        title="Create ADVBOX financial entry",
        description="Create a financial entry (lançamento): entryType expense or income, account, cost center, category of that type (ids: advbox_get_settings 'financial'), amount, dueDate. The entry belongs to the logged-in user; accounts that issue charges (boleto) and credit cards are refused. A lawsuit link needs the customer. ADVBOX does not let this connector edit or delete it afterwards. Not idempotent. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_transaction(
        entryType: Literal["expense", "income"],
        accountId: Annotated[int, Field(gt=0)],
        costCenterId: Annotated[int, Field(gt=0)],
        categoryId: Annotated[int, Field(gt=0)],
        amount: Money,
        dueDate: Date,
        description: Annotated[str, Field(max_length=1000)] = "",
        departmentId: Annotated[int, Field(ge=0, description="0 = none.")] = 0,
        customerId: Annotated[int, Field(ge=0, description="0 = none.")] = 0,
        lawsuitId: Annotated[int, Field(ge=0, description="0 = none; needs customerId.")] = 0,
        paymentDate: Annotated[OptionalDate, Field(description="Set only if already paid; not in the future.")] = "",
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        return {
            "success": True,
            **write(
                lambda: client.create_transaction(
                    entry_type=entryType,
                    account_id=accountId,
                    cost_center_id=costCenterId,
                    category_id=categoryId,
                    amount=amount,
                    date_due=dueDate,
                    department_id=departmentId or "",
                    customer_id=customerId or "",
                    lawsuit_id=lawsuitId or "",
                    description=description,
                    date_payment=paymentDate,
                    dry_run=dryRun,
                ),
                dryRun,
            ),
        }
