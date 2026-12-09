"""ADVBOX tools: document templates (read, create, edit) and document generation from a template."""

from typing import Annotated, Any, Literal

from pydantic import Field

from jurisync.connectors.advbox.generation import AdvboxGenerator
from jurisync.connectors.advbox.templates import AdvboxTemplates
from jurisync.connectors.advbox.toolkit import Id, call, write
from jurisync.core.mcp import DESTRUCTIVE, READ_ONLY, WRITE

Kind = Literal["", "contract", "petition", "appeal", "document"]
AreaId = Annotated[str, Field(pattern=r"^\d{0,2}$")]


def register(server, client, documents):
    """Register this module's tools on ``server``; ``client`` and ``documents`` are the tenant-local proxies."""
    templates = AdvboxTemplates(client)
    generator = AdvboxGenerator(client, documents)

    @server.tool(
        name="advbox_list_templates",
        title="List or read ADVBOX templates",
        description="List document templates (modelos): scope own (the office's), public (shared library), archived (trash) or fields (merge fields); 48 per call, next.offset continues. With templateId: its text in plain text with [[Field]]s; offset/maxChars page it (scope public for a library model). Read-only.",
        annotations=READ_ONLY,
    )
    def list_templates(
        templateId: Annotated[str, Field(pattern=r"^\d*$")] = "",
        scope: Literal["own", "public", "archived", "fields"] = "own",
        search: Annotated[str, Field(max_length=255)] = "",
        kind: Kind = "",
        offset: Annotated[int, Field(ge=0)] = 0,
        maxChars: Annotated[int, Field(ge=1, le=20000)] = 20000,
    ) -> dict[str, Any]:
        def run():
            if templateId:
                return templates.get_template(templateId, scope, offset, maxChars)
            if scope == "fields":
                return templates.merge_fields()
            return templates.list_templates(scope, search, kind, offset)

        return call(run)

    @server.tool(
        name="advbox_create_template",
        title="Create ADVBOX template",
        description="Create a private document template from plain text: blank lines split paragraphs; '- ', '1. ' lists, '# ' title, **bold**, [[Field]] merge (unknown ones warned; scope fields of advbox_list_templates). An active template of the same name is refused. Read back. dryRun first. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_template(
        name: Annotated[str, Field(min_length=1, max_length=50)],
        body: Annotated[str, Field(min_length=1, max_length=100000)],
        header: Annotated[str, Field(max_length=5000)] = "",
        footer: Annotated[str, Field(max_length=5000)] = "",
        kind: Kind = "",
        areaId: AreaId = "",
        dryRun: bool = False,
    ) -> dict[str, Any]:
        return {
            "success": True,
            **write(
                lambda: templates.create_template(
                    name,
                    body,
                    header=header,
                    footer=footer,
                    kind=kind or "document",
                    area_id=areaId or None,
                    dry_run=dryRun,
                ),
                dryRun,
            ),
        }

    @server.tool(
        name="advbox_update_template",
        title="Update ADVBOX template",
        description="Edit an office template; '' keeps a field. body replaces the text (rebuilt as paragraphs, titles, lists, bold: alignment, tables and images are lost); header/footer '-' clears. Read back. Archive: advbox_update_archive. dryRun first. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def update_template(
        templateId: Id,
        name: Annotated[str, Field(max_length=50)] = "",
        body: Annotated[str, Field(max_length=100000)] = "",
        header: Annotated[str, Field(max_length=5000)] = "",
        footer: Annotated[str, Field(max_length=5000)] = "",
        kind: Kind = "",
        areaId: AreaId = "",
        dryRun: bool = False,
    ) -> dict[str, Any]:
        def edge(text):
            return None if not text else ("" if text == "-" else text)

        return {
            "success": True,
            **write(
                lambda: templates.update_template(
                    templateId,
                    name=name or None,
                    body=body or None,
                    header=edge(header),
                    footer=edge(footer),
                    kind=kind or None,
                    area_id=areaId or None,
                    dry_run=dryRun,
                ),
                dryRun,
            ),
        }

    @server.tool(
        name="advbox_create_document",
        title="Generate ADVBOX document",
        description="Generate a document from a template for a customer (and lawsuit), merging their data. outputs: advbox (.advbox in the customer's cloud), pdf (shared documents folder, savedAs), pdf_cloud (PDF in the cloud). Each call saves new files. dryRun lists the fields that stay blank. Answer: field names and counts, never values. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_document(
        templateId: Id,
        customerId: Id,
        outputs: Annotated[list[Literal["advbox", "pdf", "pdf_cloud"]], Field(min_length=1, max_length=3)],
        lawsuitId: Annotated[str, Field(pattern=r"^\d*$")] = "",
        name: Annotated[str, Field(max_length=50)] = "",
        dryRun: bool = False,
    ) -> dict[str, Any]:
        return {
            "success": True,
            **write(
                lambda: generator.create_document(
                    templateId, customerId, lawsuitId, name, tuple(outputs), dry_run=dryRun
                ),
                dryRun,
            ),
        }
