"""ADVBOX tools: global search, lawsuit board (CRM), archive and restore."""

from typing import Annotated, Any, Literal

from pydantic import Field

from jurisync.connectors.advbox.board import AdvboxBoard
from jurisync.connectors.advbox.records import AdvboxRecords
from jurisync.connectors.advbox.toolkit import Id, Offset, WriteDryRun, call, write
from jurisync.core.mcp import READ_ONLY, REPLACE


def register(server, client, documents):  # noqa: ARG001 - the tools here need only the client
    """Register this module's tools on ``server``; ``client`` is the tenant-local proxy."""
    records = AdvboxRecords(client)
    board = AdvboxBoard(client)

    @server.tool(
        name="advbox_search_records",
        title="Search ADVBOX records",
        description="Find people and lawsuits. mode=all (default): global search by name, CPF/CNPJ, CNJ number or folder (3+ characters; be specific, page with offset). mode=tax_id: is this CPF/CNPJ already registered? mode=cnj: which court a CNJ number belongs to. Read-only; no third-party lookup. Answer: records with customerId/lawsuitId (CPF masked); or exists + customerId; or valid + courtId.",
        annotations=READ_ONLY,
    )
    def search_records(
        term: Annotated[str, Field(min_length=3, max_length=100, description="Text, CPF/CNPJ or CNJ number.")],
        mode: Literal["all", "tax_id", "cnj"] = "all",
        offset: Offset = 0,
    ) -> dict[str, Any]:
        if mode == "tax_id":
            return call(lambda: records.tax_id(term))
        if mode == "cnj":
            return call(lambda: records.cnj(term))
        return call(lambda: records.search(term, offset=offset))

    @server.tool(
        name="advbox_get_board",
        title="Get ADVBOX lawsuit board",
        description="The CRM board of lawsuits in one phase (Fase): per stage (Etapa) its count and first cards (parties, group, type, CNJ, fees, days stagnant), plus totals (of the whole phase). With stageId, read that stage's cards from offset (see each stage's next). Move a card with advbox_update_lawsuit_stage. archived=true lists archived lawsuits.",
        annotations=READ_ONLY,
    )
    def get_board(
        stepId: Annotated[int, Field(ge=1, le=99, description="Fase id (advbox_list_task_filters).")],
        stageId: Annotated[int, Field(gt=0)] | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        perStage: Annotated[int, Field(ge=1, le=20)] = 5,
        stagnant: Literal["all", "only", "none"] = "all",
        search: Annotated[str, Field(max_length=100)] = "",
        customerId: Annotated[int, Field(gt=0)] | None = None,
        archived: bool = False,
    ) -> dict[str, Any]:
        filters = {"stagnant": stagnant, "search": search, "customer_id": customerId or "", "archived": archived}
        if stageId:
            return call(lambda: board.column(stepId, stageId, offset, **filters))
        return call(lambda: board.overview(stepId, per_stage=perStage, **filters))

    @server.tool(
        name="advbox_update_archive",
        title="Archive or restore ADVBOX record",
        description="Archive (archived=true, ADVBOX's trash) or restore (false) a customer, lawsuit, workflow or template; nothing is deleted for good. The state is read before (already so = nothing sent) and after to confirm. Archiving a lawsuit removes its card from the CRM board; archiving a customer does not archive their lawsuits. Use dryRun first. Answer: changed, state. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=REPLACE,
    )
    def update_archive(
        kind: Literal["customer", "lawsuit", "workflow", "template"],
        id: Id,
        archived: bool,
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        return write(lambda: {"success": True, **records.archive(kind, id, archived, dry_run=dryRun)}, dryRun)
