"""ADVBOX tools: rename, move and delete files and folders in a customer's cloud."""

from typing import Annotated, Any, Literal

from pydantic import Field

from jurisync.connectors.advbox.toolkit import Id, write
from jurisync.core.errors import InputError
from jurisync.core.mcp import DESTRUCTIVE

Kind = Literal["file", "folder"]
Target = Annotated[str, Field(min_length=1, max_length=255, description="fileId, or folder name.")]
DryRun = Annotated[bool, Field(description="Send nothing. Use first.")]


def register(server, client, documents):  # noqa: ARG001 - the tools use the file service only
    """Register this module's tools on ``server``; ``client`` and ``documents`` are the tenant-local proxies."""

    @server.tool(
        name="advbox_update_file",
        title="Rename or move ADVBOX cloud item",
        description="Rename (newName) or move (moveTo) one file or folder of a customer's cloud, one per call. File names have no extension (ADVBOX keeps it and adds a number; max 140), folders max 40. moveTo: a folder name or '' = root, files only; Compartilhados and system folders are refused. Cost: finding a file reads each folder. Answer: new name or place, confirmed by listing. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def update_file(
        customerId: Id,
        kind: Kind,
        target: Target,
        newName: Annotated[str, Field(max_length=140)] = "",
        moveTo: Annotated[str, Field(max_length=255)] | None = None,
        dryRun: DryRun = False,
    ) -> dict[str, Any]:
        def run():
            if bool(newName) == (moveTo is not None):
                raise InputError("Informe só um: newName (renomear) ou moveTo (mover).")
            if kind == "folder" and moveTo is not None:
                raise InputError("Pastas não são movidas (a nuvem tem um só nível); só arquivos. Use newName.")
            if moveTo is not None:
                return documents.move_file(customerId, target, moveTo, dry_run=dryRun)
            rename = documents.rename_file if kind == "file" else documents.rename_folder
            return rename(customerId, target, newName, dry_run=dryRun)

        return {"success": True, **write(run, dryRun)}

    @server.tool(
        name="advbox_delete_file",
        title="Delete ADVBOX cloud item",
        description="Delete one file for good (no trash; linkedLawsuits counts the lawsuits it leaves too) or an EMPTY folder of a customer's cloud; a folder with files is refused. System folders and Compartilhados are refused. Destructive: confirm with the user first. Answer: confirmed by listing again. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def delete_file(customerId: Id, kind: Kind, target: Target, dryRun: DryRun = False) -> dict[str, Any]:
        delete = documents.delete_file if kind == "file" else documents.delete_folder
        return {"success": True, **write(lambda: delete(customerId, target, dry_run=dryRun), dryRun)}
