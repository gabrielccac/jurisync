"""ADVBOX tasks, publications, members and activity details."""

# Pydantic validates these list defaults into fresh lists for each MCP call.
# ruff: noqa: B006

from typing import Annotated, Any, Literal

from pydantic import Field

from jurisync.connectors.advbox.attachments import MAX_ATTACHMENTS, Attachment, _load_attachments
from jurisync.connectors.advbox.toolkit import (
    Date,
    DryRun,
    ExpectComments,
    FilterUserIds,
    Hour,
    Id,
    MaxText,
    OptionalDate,
    Page,
    PageSize,
    Search,
    SubStageId,
    UserIds,
    advbox_date,
    call,
    write,
)
from jurisync.core.mcp import (
    DESTRUCTIVE,
    READ_ONLY,
    WRITE,
)


def register_reads(server, client):
    @server.tool(
        name="advbox_search_tasks",
        title="Search ADVBOX tasks",
        description="Search tasks (Tarefas) by text and/or filters (ids from advbox_list_task_filters). search matches title, comment, customer, process number (CNJ, NB, atoms like 'ABRIR INTIMAÇÃO'). Without responsible, a text search covers every member, a listing without text only you. Completed tasks need dateFrom and dateTo; column picks which date they bound. Filters matching thousands of tasks are refused. Returns compact tasks (important/urgent/viewed only for your own), total and hasMore. Read-only.",
        annotations=READ_ONLY,
    )
    def search_tasks(
        search: Search = "",
        completed: Annotated[
            Literal["pendentes", "concluidas"],
            Field(description="'concluidas' needs dateFrom/dateTo."),
        ] = "pendentes",
        responsible: FilterUserIds = None,
        allResponsibles: Annotated[
            bool | None,
            Field(description="true: every member; false: only you."),
        ] = None,
        dateFrom: Annotated[Date | None, Field(description="Range start, on the date chosen by column.")] = None,
        dateTo: Annotated[Date | None, Field(description="Range end, on the date chosen by column.")] = None,
        column: Annotated[
            Literal["start", "date_deadline", "created_at", "completed"],
            Field(
                description="Date the range filters: appointment, fatal deadline, creation, completion (completed only)."
            ),
        ] = "start",
        taskType: Annotated[
            str,
            Field(
                pattern=r"^(\d+|publications|schedule)?$",
                description="taskTypes id; empty = all.",
            ),
        ] = "",
        stage: Annotated[str, Field(pattern=r"^\d*$", description="Empty = all.")] = "",
        groups: list[Annotated[int, Field(gt=0)]] | None = None,
        lawsuitTypes: list[Annotated[int, Field(gt=0)]] | None = None,
        priorities: list[Literal["normal", "urgente", "importante"]] | None = None,
        page: Page = 1,
        pageSize: PageSize = 25,
        detailChars: Annotated[int, Field(ge=0, le=5000, description="Max chars of each detail; 0 removes it.")] = 400,
    ) -> dict[str, Any]:
        return call(
            lambda: client.search_tasks(
                search,
                completed=completed,
                responsible=responsible,
                allResponsibles=allResponsibles,
                dateFrom=advbox_date(dateFrom) or "",
                dateTo=advbox_date(dateTo) or "",
                taskType=taskType,
                stage=stage,
                groups=groups or (),
                lawsuitTypes=lawsuitTypes or (),
                priorities=priorities or (),
                page=page,
                pageSize=pageSize,
                detailChars=detailChars,
                column=column,
            )
        )

    @server.tool(
        name="advbox_list_task_filters",
        title="List ADVBOX task filter options",
        description="Filter options ({id, label}) for advbox_search_tasks: taskTypes, stages, groups, lawsuitTypes, situations, priorities. Read-only.",
        annotations=READ_ONLY,
    )
    def task_filters() -> dict[str, Any]:
        return call(client.task_filters)

    @server.tool(
        name="advbox_list_publicacoes",
        title="List ADVBOX publications (intimações)",
        description="Intimações received by the office, with postId and status. Give period or dateFrom+dateTo (ADVBOX lists only the last 31 days; older ones: advbox_get_lawsuit_report); page while hasMore. Text: advbox_get_activity(postId). Fails if the account lacks the Intimações module. Read-only.",
        annotations=READ_ONLY,
    )
    def list_publications(
        period: Annotated[
            Literal["today", "3d", "7d", "30d"] | None,
            Field(description="Window ending today; or use dateFrom/dateTo."),
        ] = None,
        dateFrom: Date | None = None,
        dateTo: Date | None = None,
        tribunal: Annotated[str, Field(max_length=40, description="Court acronym, e.g. 'TRF5'; empty = all.")] = "",
        processNumber: Annotated[
            str,
            Field(
                pattern=r"^(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})?$",
                description="Exact CNJ with punctuation.",
            ),
        ] = "",
        responsible: Annotated[
            int | None,
            Field(gt=0, description="One user ID from advbox_list_members (a number, not a list)."),
        ] = None,
        page: Page = 1,
        pageSize: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        return call(
            lambda: client.list_publications(
                period=period,
                dateFrom=advbox_date(dateFrom) or "",
                dateTo=advbox_date(dateTo) or "",
                tribunal=tribunal,
                processNumber=processNumber,
                responsibleId=responsible or "",
                page=page,
                pageSize=pageSize,
            )
        )

    @server.tool(
        name="advbox_list_members",
        title="List ADVBOX members",
        description="Collaborators and sector groups (with member ids) usable as task responsibles. Read-only.",
        annotations=READ_ONLY,
    )
    def list_members() -> dict[str, Any]:
        return call(client.list_members)


def register_workflow_and_activity_details(server, client):
    @server.tool(
        name="advbox_list_workflow_tasks",
        title="Get ADVBOX workflow steps",
        description="Ordered steps of a workflow template (task ids, default responsibles) for advbox_create_task. Read-only.",
        annotations=READ_ONLY,
    )
    def workflow_tasks(workflowId: Id) -> dict[str, Any]:
        return call(lambda: client.workflow_steps(workflowId))

    @server.tool(
        name="advbox_get_activity",
        title="Get ADVBOX activity details",
        description="Details of one activity (Atividade) by postId. For an intimação: title (court and organ) and description with the full text. Does not mark it viewed. Read-only.",
        annotations=READ_ONLY,
    )
    def activity_details(postId: Id, maxTextChars: MaxText = 20000) -> dict[str, Any]:
        details = call(lambda: client.activity_details(postId))
        text = details["description"]
        if maxTextChars and len(text) > maxTextChars:
            details = {
                **details,
                "description": text[:maxTextChars],
                "truncated": {"shown": maxTextChars, "total": len(text)},
            }
        return details


def register_writes(server, client):
    @server.tool(
        name="advbox_create_task",
        title="Create ADVBOX task",
        description="Create a task on a lawsuit (date, hour, deadline, local, important/urgent, agenda, end date/hour). Attachments: base64 or savedAs names (attachmentFiles), max 5 total. dedupeKey: a pending task marked [ref:<dedupeKey>] is returned (duplicate=true) instead of a new one. If creation is unconfirmed the error says it MAY exist: search the lawsuit's tasks before retrying. stageId then moves the lawsuit; if that fails, stage.error is set: use advbox_update_lawsuit_stage, never recreate the task. Attachments require ADVBOX_UPLOAD_FOLDER. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=WRITE,
    )
    def create_task(
        lawsuitId: Id,
        tasksId: Annotated[
            str,
            Field(
                pattern=r"^\d+$",
                description="Task type id (advbox_list_workflow_tasks).",
            ),
        ],
        guests: Annotated[
            UserIds, Field(description="User IDs from advbox_list_members, always a JSON list, e.g. [961].")
        ],
        date: Date,
        workflowId: Annotated[
            str,
            Field(
                pattern=r"^\d*$",
                description="Workflow template id; empty for a single task.",
            ),
        ] = "",
        workflowSequence: Annotated[str, Field(pattern=r"^\d*$", description="Position in the workflow.")] = "1",
        workflowLimit: Annotated[
            str, Field(pattern=r"^\d*$", description="Max workflow steps to create; empty = all.")
        ] = "",
        hour: Annotated[Hour, Field(description="HH:MM 24h.")] = "",
        deadline: Annotated[OptionalDate, Field(description="YYYY-MM-DD.")] = "",
        comments: Annotated[str, Field(max_length=2000, description="Plain-text task note.")] = "",
        local: Annotated[str, Field(max_length=255, description="Place of an appointment (audiência, perícia).")] = "",
        important: Annotated[bool, Field(description="Mark important (kept per user by ADVBOX).")] = False,
        urgent: Annotated[bool, Field(description="Mark urgent (kept per user by ADVBOX).")] = False,
        displaySchedule: Annotated[bool, Field(description="Show in the agenda (Mostrar na agenda).")] = False,
        endDate: Annotated[OptionalDate, Field(description="End date (Informar término), YYYY-MM-DD.")] = "",
        endHour: Annotated[Hour, Field(description="End HH:MM; needs endDate.")] = "",
        attachments: Annotated[
            list[Attachment],
            Field(
                max_length=MAX_ATTACHMENTS,
                description="Inline base64 files; max 5 with attachmentFiles.",
            ),
        ] = [],
        attachmentFiles: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=128)]],
            Field(
                max_length=5,
                description='savedAs names in the shared documents folder, e.g. ["ata.pdf"].',
            ),
        ] = [],
        dryRun: Annotated[bool, Field(description="Return the body without sending. Use first.")] = False,
        dedupeKey: Annotated[
            str,
            Field(
                max_length=80,
                pattern=r"^[^\[\]\r\n]*$",
                description="What this task answers, e.g. a DJEN communication id.",
            ),
        ] = "",
        stageId: Annotated[
            str,
            Field(
                pattern=r"^\d*$",
                description="Stage to move the lawsuit to after creation (advbox_list_task_filters stages).",
            ),
        ] = "",
        subStageId: SubStageId = "",
    ) -> dict[str, Any]:
        def run():
            files = _load_attachments(attachments, attachmentFiles, "task")
            options = {
                "lawsuitId": lawsuitId,
                "tasksId": tasksId,
                "guests": guests,
                "workflowId": workflowId,
                "workflowSequence": workflowSequence,
                "workflowLimit": workflowLimit,
                "date": advbox_date(date),
                "hour": hour,
                "deadline": advbox_date(deadline),
                "comments": comments,
                "local": local,
                "important": important,
                "urgent": urgent,
                "displaySchedule": displaySchedule,
                "endDate": advbox_date(endDate),
                "endHour": endHour,
            }
            if subStageId and not stageId:
                raise ValueError("subStageId needs stageId")
            stage = {"stage_id": stageId, "sub_stage_id": subStageId} if stageId else {}
            if dryRun:
                return client.preview_task(options, files, dedupe_key=dedupeKey, **stage)
            return client.create_task(options, files, dedupe_key=dedupeKey, **stage)

        return write(run, dryRun)

    @server.tool(
        name="advbox_update_task",
        title="Update ADVBOX task",
        description="Edit a PENDING task; omitted fields stay (important/urgent, local, end and agenda settings are kept). IMPORTANT: ADVBOX replaces the task, so the result has a NEW postId (replacedPostId no longer exists). Existing attachments stay. Use expectComments to avoid editing the wrong task. Unremoved files go to removeErrors. If unconfirmed the error says the task MAY have been replaced: search the lawsuit's tasks before retrying. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=DESTRUCTIVE,
    )
    def update_task(
        postId: Id,
        comments: Annotated[
            str | None, Field(max_length=20000, description="Replaces the whole comment; omit to keep.")
        ] = None,
        appendComments: Annotated[
            str | None,
            Field(max_length=5000, description="Paragraph added to the end of the comment."),
        ] = None,
        date: Annotated[Date | None, Field(description="Omit to keep.")] = None,
        hour: Annotated[Hour | None, Field(description="'' clears; omit to keep.")] = None,
        deadline: Annotated[OptionalDate | None, Field(description="'' clears; omit to keep.")] = None,
        guests: Annotated[
            UserIds | None,
            Field(description="User IDs, JSON list, e.g. [961]; omit to keep."),
        ] = None,
        attachments: Annotated[
            list[Attachment],
            Field(
                max_length=MAX_ATTACHMENTS,
                description="Inline base64 files; max 5 with attachmentFiles.",
            ),
        ] = [],
        attachmentFiles: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=128)]],
            Field(max_length=5, description='savedAs names, e.g. ["ata.pdf"].'),
        ] = [],
        removeFiles: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=255)]],
            Field(max_length=10, description="Attachment names to delete."),
        ] = [],
        expectComments: ExpectComments = "",
        dryRun: Annotated[bool, Field(description="Return the body without sending. Use first.")] = False,
    ) -> dict[str, Any]:
        def run():
            files = _load_attachments(attachments, attachmentFiles, "edit")
            changes = {
                "comments": comments,
                "append_comments": appendComments,
                "date": advbox_date(date),
                "hour": hour,
                "deadline": advbox_date(deadline),
                "guests": guests,
            }
            if dryRun:
                return client.preview_update(
                    postId, changes, files, expect_comments=expectComments, remove_files=removeFiles
                )
            return client.update_task(postId, changes, files, expect_comments=expectComments, remove_files=removeFiles)

        return write(run, dryRun)

    @server.tool(
        name="advbox_complete_task",
        title="Complete or reopen ADVBOX task",
        description="Mark a PENDING task completed, or with reopen=true reopen a completed one (not a retroactive task). Fails unless ADVBOX confirms. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=DESTRUCTIVE,
    )
    def complete_task(
        postId: Id,
        expectComments: ExpectComments = "",
        dryRun: DryRun = False,
        reopen: Annotated[bool, Field(description="Reopen a completed task.")] = False,
    ) -> dict[str, Any]:
        if reopen:
            return write(lambda: client.reopen_task(postId, expect_comments=expectComments, dry_run=dryRun), dryRun)
        return write(lambda: client.complete_task(postId, expect_comments=expectComments, dry_run=dryRun), dryRun)

    @server.tool(
        name="advbox_delete_task",
        title="Delete ADVBOX task",
        description="Soft-delete a task (scope for recurring tasks); it leaves listings, attachments survive. Destructive: confirm with the user first. Fails unless ADVBOX confirms. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=DESTRUCTIVE,
    )
    def delete_task(
        postId: Id,
        scope: Annotated[
            Literal["this", "future", "all"],
            Field(description="'this' only, or 'future'/'all' recurring copies."),
        ] = "this",
        comments: Annotated[str, Field(max_length=2000, description="Note recorded with the deletion.")] = "",
        expectComments: ExpectComments = "",
        dryRun: DryRun = False,
    ) -> dict[str, Any]:
        return write(
            lambda: client.delete_task(
                postId, scope=scope, comments=comments, expect_comments=expectComments, dry_run=dryRun
            ),
            dryRun,
        )
