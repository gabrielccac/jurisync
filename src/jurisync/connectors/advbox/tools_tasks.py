"""ADVBOX tools: task comments, and the workflow templates."""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from jurisync.connectors.advbox.comments import AdvboxComments
from jurisync.connectors.advbox.toolkit import Id, WriteDryRun, _cut, _sliced, _slim, call, write
from jurisync.connectors.advbox.workflows import AdvboxWorkflows
from jurisync.core import responses
from jurisync.core.mcp import DESTRUCTIVE, READ_ONLY, WRITE

WORKFLOW_LIMIT = 200
OptionalId = Annotated[str, Field(pattern=r"^\d*$")]
WorkflowName = Annotated[str, Field(max_length=40)]


class WorkflowTask(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_slim)

    taskTypeId: Annotated[int, Field(gt=0)]
    userId: Annotated[int, Field(gt=0)]
    days: Annotated[int, Field(ge=0, le=999)]


WorkflowTasks = Annotated[
    list[WorkflowTask],
    Field(min_length=1, max_length=20, description="In order; one per task type; days = deadline after the start."),
]


def register(server, client, documents):  # noqa: ARG001 - this module's tools use only the client
    """Register this module's tools on ``server``; ``client`` and ``documents`` are the tenant-local proxies."""
    feed = AdvboxComments(client)
    workflows = AdvboxWorkflows(client)

    @server.tool(
        name="advbox_list_comments",
        title="List ADVBOX comments",
        description="Activity feed of a lawsuit, newest first: comments, task replies, system events. postId: only that task's thread. Cost: reads the whole feed; offset pages it. Answer: postId, author, when (relative), approxAt, assignedTo, text. "
        + responses.ENVELOPE
        + " "
        + responses.DATES
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_comments(
        lawsuitId: Id,
        postId: OptionalId = "",
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        maxTextChars: Annotated[int, Field(ge=1, le=20000)] = 1500,
    ) -> dict[str, Any]:
        entries = call(lambda: feed.list(lawsuitId, postId))
        items = [{**item, "text": _cut(item["text"], maxTextChars)} for item in entries]
        return _sliced(items, key="comments", offset=offset, limit=limit, lawsuitId=lawsuitId)

    @server.tool(
        name="advbox_create_comment",
        title="Create ADVBOX comment",
        description="Post a comment in a lawsuit's activity, or a reply in a task's thread (postId). A new COMENTÁRIO post assigned only to the logged-in user: nobody else is notified. Cost: a few reads (comment type, thread). Answer: postId, read back. Not idempotent: repeating posts again. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_comment(
        lawsuitId: Id,
        comments: Annotated[str, Field(min_length=1, max_length=2000)],
        postId: OptionalId = "",
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        return {"success": True, **write(lambda: feed.create(lawsuitId, comments, postId, dry_run=dryRun), dryRun)}

    @server.tool(
        name="advbox_list_workflows",
        title="List ADVBOX task templates",
        description="Workflow templates (named task sequences); steps via advbox_list_workflow_tasks. archived lists the archived ones. Cost: reads the table; offset pages it. Answer: id, name, tasks (count), stage that triggers it, createdAt. "
        + responses.ENVELOPE
        + " "
        + responses.DATES
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_workflows(archived: bool = False, offset: Annotated[int, Field(ge=0)] = 0) -> dict[str, Any]:
        items = call(lambda: workflows.list(archived))
        return _sliced(items, key="result", offset=offset, limit=WORKFLOW_LIMIT, archived=archived)

    @server.tool(
        name="advbox_create_workflow",
        title="Create ADVBOX workflow",
        description="Create a workflow: a named template of tasks (type, responsible, deadline in days) for advbox_create_task. ADVBOX stores the name in capitals and one task per type; a name in use is refused; stage links are made elsewhere. Cost: reads the form to check ids. Answer: workflowId, read back. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_workflow(
        name: Annotated[str, Field(min_length=1, max_length=40)], tasks: WorkflowTasks, dryRun: WriteDryRun = False
    ) -> dict[str, Any]:
        steps = [task.model_dump() for task in tasks]
        return {"success": True, **write(lambda: workflows.create(name, steps, dry_run=dryRun), dryRun)}

    @server.tool(
        name="advbox_update_workflow",
        title="Update ADVBOX workflow",
        description="Rename a workflow and/or replace its whole task list (pass every task to keep). Affects tasks created from it later, not existing ones. Cost: reads the workflow and form; an identical request sends nothing. Answer: workflowId, name, tasks, read back. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def update_workflow(
        workflowId: Id,
        name: Annotated[WorkflowName, Field(description="Empty = keep.")] = "",
        tasks: Annotated[WorkflowTasks | None, Field(description="Omit to keep.")] = None,
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        steps = None if tasks is None else [task.model_dump() for task in tasks]
        keep = name or None
        return {"success": True, **write(lambda: workflows.update(workflowId, keep, steps, dry_run=dryRun), dryRun)}
