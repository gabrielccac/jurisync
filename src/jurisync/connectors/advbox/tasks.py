"""Guarded task writes of ``AdvboxClient``: create, edit, complete, delete."""

import re
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

from jurisync.connectors.advbox.comments import parse_post_status
from jurisync.connectors.advbox.parsers import (
    build_create_body,
    build_edit_body,
    parse_activity_details,
    parse_task_form,
    strict_date,
)
from jurisync.connectors.advbox.session import AdvboxSession, require_writes
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain
from jurisync.core.errors import InputError, PortalError

DEDUPE_KEY = re.compile(r"[^\[\]\r\n]{1,80}")


MAX_DEDUPE_FORM_READS = 10
# Guests whose own agenda is read when the office's does not show a task.
MAX_AGENDA_GUESTS = 3


def _one_line(value):
    return " ".join(str(value or "").split())


def dedupe_marker(key):
    """The line that marks a task as created for ``key`` (e.g. a DJEN communication id): ``[ref:<key>]``."""
    key = str(key or "").strip()
    if not key:
        return ""
    if not DEDUPE_KEY.fullmatch(key):
        raise ValueError("dedupeKey is one line of up to 80 characters without square brackets")
    return f"[ref:{key}]"


def _with_marker(comments, marker):
    """``comments`` with ``marker`` on its own last line (once)."""
    if marker in comments:
        return comments
    return f"{comments.rstrip()}\n{marker}" if comments.strip() else marker


if TYPE_CHECKING:
    from jurisync.connectors.advbox.reads import ReadsMixin
    from jurisync.connectors.advbox.stages import StagesMixin
    from jurisync.connectors.advbox.writes import WritesMixin


class TasksMixin:
    """Guarded task writes: each checks the task first and never replays an unconfirmed write."""

    session: AdvboxSession
    if TYPE_CHECKING:
        workflow_steps = ReadsMixin.workflow_steps
        search_tasks = ReadsMixin.search_tasks
        list_activities = ReadsMixin.list_activities
        update_lawsuit_stage = StagesMixin.update_lawsuit_stage
        require_upload_folder = WritesMixin.require_upload_folder
        stage_files = WritesMixin.stage_files
        account_id = WritesMixin.account_id
        _exclusive = WritesMixin._exclusive
        _send_task = WritesMixin._send_task
        _post_once = WritesMixin._post_once
        _delete_s3_file = WritesMixin._delete_s3_file

    def _task_body(self, options):
        body = build_create_body(**options)
        # Optional template guard: when a workflow is named, the task type must be one of its steps.
        if options.get("workflowId"):
            workflow = self.workflow_steps(options["workflowId"])
            sequence = int(options.get("workflowSequence") or 1)
            step = workflow["steps"][sequence - 1] if 0 < sequence <= len(workflow["steps"]) else None
            if not step or step["taskId"] != int(options["tasksId"]):
                raise ValueError(
                    f"ADVBOX task {options['tasksId']} is not step {options.get('workflowSequence') or 1} "
                    f"of workflow {options['workflowId']}"
                )
            body["workflow"] = str(options["workflowId"])
            body["workflow_limit"] = str(workflow["totalSteps"])
        return body

    def find_by_marker(self, lawsuit_id, dedupe_key):
        """The pending task of ``lawsuit_id`` whose comment carries ``[ref:<dedupe_key>]``, or None.

        The listing is searched by the key. A row that names this lawsuit and shows the marker is the task; a row
        that lacks either (rows of other users carry no lawsuit ID, and the listing may shorten the comment) is
        confirmed on the task's own form, for at most ``MAX_DEDUPE_FORM_READS`` rows."""
        marker = dedupe_marker(dedupe_key)
        unsure = []
        for page in range(1, 4):
            result = self.search_tasks(str(dedupe_key).strip(), page=page, pageSize=100, detailChars=5000)
            for task in result["tasks"]:
                listed = str(task.get("lawsuitId") or "")
                if listed and listed != str(lawsuit_id):
                    continue
                if listed and marker in (task.get("detail") or ""):
                    return task
                unsure.append(task)
            if not result["hasMore"]:
                break
        for task in unsure[:MAX_DEDUPE_FORM_READS]:
            form = self.read_task_form(task["postId"])
            if marker in form["comments"] and str(form.get("lawsuitId") or "") == str(lawsuit_id):
                return task
        return None

    def preview_task(self, options, attachments=(), dedupe_key="", stage_id="", sub_stage_id=""):
        """Validate a task and its files like ``create_task`` does, but send nothing."""
        marker = dedupe_marker(dedupe_key)
        if marker:
            options = {**options, "comments": _with_marker(options.get("comments") or "", marker)}
        body = self._task_body(options)
        folder = self.require_upload_folder(attachments)
        preview = {
            "dryRun": True,
            "uploadFolder": folder,
            "body": body,
            "attachments": [
                {"filename": file["filename"], "bytes": len(file["bytes"]), "contentType": file.get("contentType")}
                for file in attachments
            ],
        }
        if marker:
            existing = self.find_by_marker(options["lawsuitId"], dedupe_key)
            preview.update(dedupeMarker=marker, duplicate=bool(existing), existingTask=existing)
        if stage_id:
            preview["stage"] = self.update_lawsuit_stage(options["lawsuitId"], stage_id, sub_stage_id, dry_run=True)
        return preview

    def create_task(self, options, attachments=(), dedupe_key="", stage_id="", sub_stage_id=""):
        """Create one task. With ``dedupe_key`` a pending task of the lawsuit already marked with it is returned
        instead (``duplicate: true``), and a new task gets the marker as the last line of its comment.

        With ``stage_id`` the lawsuit is then moved to that stage (``update_lawsuit_stage``); the stage is checked
        before the task is written, and a failed move after the task exists is reported in ``stage.error`` and
        ``warnings`` instead of raising, so the caller still learns the new post ID."""
        require_writes()
        marker = dedupe_marker(dedupe_key)
        with self._exclusive():
            if stage_id:
                # Refuse an unknown stage or sub-stage before anything is written.
                self.update_lawsuit_stage(options["lawsuitId"], stage_id, sub_stage_id, dry_run=True)
            created = self._create_task(options, attachments, dedupe_key, marker)
            if stage_id:
                created.setdefault("warnings", [])
                try:
                    created["stage"] = self.update_lawsuit_stage(options["lawsuitId"], stage_id, sub_stage_id)
                except Exception as error:  # noqa: BLE001 - the task exists: report, never raise
                    created["stage"] = {"changed": False, "error": _plain(error) or type(error).__name__}
                    created["warnings"].append(
                        f"The task was created (postId {created['postId']}), but the lawsuit stage was not changed "
                        "as asked; see stage.error. Do not create the task again: call advbox_update_lawsuit_stage."
                    )
            return created

    def _create_task(self, options, attachments, dedupe_key, marker):
        """The task write itself; the caller holds the office lock."""
        if marker:
            existing = self.find_by_marker(options["lawsuitId"], dedupe_key)
            if existing:
                return {
                    "postId": existing["postId"],
                    "created": False,
                    "duplicate": True,
                    "dedupeMarker": marker,
                    "task": existing,
                    "staged": [],
                }
            options = {**options, "comments": _with_marker(options.get("comments") or "", marker)}
        body = self._task_body(options)
        before = None if marker else self._candidate_ids(body)
        staged = self.stage_files(list(attachments))
        if staged:
            body["file[]"] = [item["code"] for item in staged]
        created = self._send_and_find(body, staged, "created", before, dedupe_key if marker else "")
        if marker:
            created.update(duplicate=False, dedupeMarker=marker)
        return created

    def _send_and_find(self, body, staged, action, before, key=""):
        """Send the task once. When ADVBOX gives no ID, find the task by reading; the POST is never repeated."""
        try:
            created = self._send_task(body, staged, action)
        except UnconfirmedWriteError:
            found = self._recover_creation(body, before, key)
            if not found:
                raise
            created = {"created": True}
        else:
            if created["postId"]:
                return {**created, "staged": staged}
            found = self._recover_creation(body, before, key)
        result = {**created, "postId": found, "staged": staged, "confirmedByRead": bool(found)}
        if found:
            result["warnings"] = ["Task found by reading it back. Do not send it again. Check any attachments."]
        else:
            note = (
                f"ADVBOX saved the request but did not give the task's ID: the task was {action}. Do NOT send it "
                "again or create another; find its new postId with advbox_search_tasks or advbox_get_lawsuit_history."
            )
            result["warnings"] = [note]
        return result

    def _candidate_ids(self, body):
        """One complete, narrowly filtered page. A failed or partial read proves nothing."""
        if not body.get("date"):
            return None
        try:
            result = self.search_tasks(
                responsible=[int(user) for user in body["guests[]"]],
                dateFrom=body["date"],
                dateTo=body["date"],
                taskType=body["tasks_id"],
                pageSize=100,
            )
            ids = {str(task["postId"]) for task in result["tasks"]}
            if result["hasMore"] or len(ids) != result["total"] or not all(i.isdecimal() for i in ids):
                return None
            return ids
        except Exception:  # noqa: BLE001 - optional read must not hide the write outcome
            return None

    def _recover_creation(self, body, before, key):
        """Never attribute an old, merely similar task to this POST."""
        try:
            if key:
                found = self.find_by_marker(body["lawsuits_id"], key)
                return str(found["postId"]) if found else None
            if before is None:
                return None
            after = self._candidate_ids(body)
            if after is None or len(after - before) != 1:
                return None
            (post_id,) = after - before
            form = self.read_task_form(post_id)
            expected = {
                "editing": post_id,
                "lawsuitId": body["lawsuits_id"],
                "tasksId": body["tasks_id"],
                "date": body["date"],
                "hour": body["hour"],
                "deadline": body["date_deadline"],
                "local": body["local"],
                "comments": body["comments"],
                "dateEnd": body["date_end"],
                "hourEnd": body["hour_end"],
            }
            same = all(_one_line(form[key]) == _one_line(value) for key, value in expected.items())
            if same and set(map(str, form["guests"])) >= set(map(str, body["guests[]"])):
                return post_id
        except Exception:  # noqa: BLE001 - preserve the original unconfirmed write error
            return None
        return None

    def pending_record(self, post_id, guests, *, max_pages=6):
        """The listing row of ``post_id`` when it is among the pending tasks of ``guests``, else None.

        An edit replaces a task, but the old post stays readable; this stops an edit of a stale, completed or
        deleted post from creating a second copy.
        """
        for page in range(1, max_pages + 1):
            result = self.list_activities(
                page=page,
                pageSize=100,
                search="",
                completed="pendentes",
                responsibleIds=list(guests),
                dateFrom="",
                dateTo="",
            )
            for record in result["records"]:
                if record["postId"] == str(post_id):
                    return record
            if len(result["records"]) < 100:
                return None
        return None

    def is_pending(self, post_id, guests, *, max_pages=6):
        """True when ``post_id`` is listed among the pending tasks of ``guests``."""
        return self.pending_record(post_id, guests, max_pages=max_pages) is not None

    def task_flags(self, post_id, guests, date, record=None):
        """The task's ``important`` and ``urgent`` as ADVBOX keeps them for the logged-in user.

        The edit form does not show them checked, so an edit that does not send them back clears both. The task's
        listing row carries the user's own toggles; when the row has none (the user is not a guest of the task) the
        agenda of the task's day tells, by the ``pivot`` of its users."""
        if record and record.get("important") is not None and record.get("urgent") is not None:
            return {"important": bool(record["important"]), "urgent": bool(record["urgent"])}
        day = strict_date(date, "date")
        if day is None:
            return None
        account = self.account_id()
        # The office's agenda may leave out a task of another member, whose own agenda has it.
        others = [user for user in guests if str(user) != str(account)][:MAX_AGENDA_GUESTS]
        for user in ("", *others):
            query = urlencode(
                {"start": day.isoformat(), "end": day.isoformat(), "user": user, "column": "start", "completed": "0"}
            )
            events = self.session.using(lambda s, query=query: s.get_data(f"/fullcalendar?{query}"))
            for event in events if isinstance(events, list) else []:
                if str(event.get("id")) != str(post_id):
                    continue
                users = [member.get("pivot") or {} for member in event.get("users") or []]
                own = [pivot for pivot in users if account and str(pivot.get("user_id")) == str(account)] or users
                return {
                    "important": any(pivot.get("important") for pivot in own),
                    "urgent": any(pivot.get("urgent") for pivot in own),
                }
        return None

    def read_task_form(self, post_id):
        """The task's pre-filled edit form as plain values (read-only)."""
        return self.session.using(
            lambda s: parse_task_form(s.get_html(f"/posts/create?id={quote(str(post_id), safe='')}&edit=true"))
        )

    def _edit_body(self, post_id, changes, expect_comments="", remove_files=()):
        form = self.read_task_form(post_id)
        if form["editing"] != str(post_id):
            raise ValueError(f"ADVBOX returned the form of task {form['editing']}, not {post_id}")
        record = self.pending_record(post_id, form["guests"])
        if record is None:
            raise ValueError(
                f"ADVBOX task {post_id} is not among the pending tasks of its guests "
                "(already replaced by an edit, completed or deleted); refusing to edit"
            )
        if expect_comments and expect_comments not in form["comments"]:
            raise ValueError("The task's current comment does not contain the expected text; refusing to edit")
        missing = [name for name in remove_files if name not in {item["name"] for item in form["files"]}]
        if missing:
            raise ValueError(f"The task has no attachment named {', '.join(missing)}")
        changes = dict(changes)
        confirmed = changes.pop("confirmed_flags", None)
        flags = self.task_flags(post_id, form["guests"], form["date"], record)
        if flags is None:
            if confirmed is None:
                raise InputError(
                    f"ADVBOX does not show whether task {post_id} is marked important or urgent, and the edit would "
                    "clear both. Nothing was sent",
                    next_step="pergunte ao usuário se a tarefa está marcada como Importante e como Urgente no ADVBOX e "
                    "repita com confirmedImportant e confirmedUrgent. Não crie outra tarefa no lugar.",
                )
            flags = confirmed
        body = build_edit_body(form, account_id=self.account_id(), flags=flags, **changes)
        return form, body

    def preview_update(self, post_id, changes, attachments=(), expect_comments="", remove_files=()):
        """Validate an edit and show the body that would be sent, changing nothing."""
        form, body = self._edit_body(post_id, changes, expect_comments=expect_comments, remove_files=remove_files)
        return {
            "dryRun": True,
            "postId": str(post_id),
            "current": {key: form[key] for key in ("tasksId", "guests", "date", "hour", "deadline", "comments")},
            "files": [item["name"] for item in form["files"]],
            "newFiles": [file["filename"] for file in attachments],
            "removeFiles": list(remove_files),
            "body": {key: ("<token>" if key == "create_token" else value) for key, value in body.items()},
        }

    def update_task(self, post_id, changes, attachments=(), expect_comments="", remove_files=()):
        """Edit a task the way the browser does: ADVBOX replaces it, so the task gets a NEW post ID.

        Existing attachments are kept. New files are staged first; files named in ``remove_files`` are deleted
        from the replacement afterwards, using its own file codes. The check, the staging and the POST run under
        the office lock. Once the replacement exists nothing raises: the caller must learn the new post ID, so a
        failed removal is reported in ``removeErrors`` and ``warnings``.
        """
        require_writes()
        with self._exclusive():
            _, body = self._edit_body(post_id, changes, expect_comments=expect_comments, remove_files=remove_files)
            before = self._candidate_ids(body)
            staged = self.stage_files(list(attachments))
            if staged:
                body["file[]"] = [str(item["code"]) for item in staged]
            created = self._send_and_find(body, staged, f"replaced (task {post_id} would then no longer exist)", before)
            removed, errors = [], []
            if remove_files and not created["postId"]:
                errors = [{"name": name, "error": "the replacement's ID is unknown"} for name in remove_files]
            elif remove_files:
                try:
                    codes = {item["name"]: item["code"] for item in self.read_task_form(created["postId"])["files"]}
                except Exception as error:  # noqa: BLE001 - the replacement exists: report, never raise
                    errors = [
                        {"name": name, "error": f"replacement form not read: {_plain(error)}"} for name in remove_files
                    ]
                else:
                    for name in remove_files:
                        if name not in codes:
                            errors.append({"name": name, "error": "not found among the replacement's attachments"})
                            continue
                        try:
                            self._delete_s3_file(codes[name])
                            removed.append(name)
                        except Exception as error:  # noqa: BLE001 - same: the new post ID must reach the caller
                            errors.append({"name": name, "error": _plain(error) or type(error).__name__})
        raw = created["raw"] if isinstance(created.get("raw"), dict) else {}
        warnings = list(created.get("warnings") or [])
        if errors:
            warnings.append(
                f"The task was replaced (new postId {created['postId']}), but {len(errors)} attachment(s) were not "
                "removed; see removeErrors. Do not repeat the edit with the old postId."
            )
        return {
            "postId": created["postId"],
            "replacedPostId": str((raw.get("kanban") or {}).get("remove") or post_id),
            "message": re.sub(r"<[^>]+>", "", str(raw.get("message") or "")).strip(),
            "staged": staged,
            "confirmedByRead": bool(created.get("confirmedByRead")),
            "removedFiles": removed,
            "removeErrors": errors,
            "warnings": warnings,
        }

    def _guarded_task(self, post_id, expect_comments, action):
        """The task's current form, after the same guards as an edit: the form is this task's and its comment
        contains ``expect_comments``."""
        try:
            form = self.read_task_form(post_id)
        except RuntimeError as error:
            if "(403)" not in str(error):
                raise
            # ADVBOX does not open a completed task's form, and refuses to delete a completed task.
            raise ValueError(
                f"ADVBOX refused to open task {post_id} (403): it is probably completed, and ADVBOX neither opens nor "
                f"deletes a completed task. Nothing was sent; reopen the task in ADVBOX first if it must be {action}d."
            ) from None
        if form["editing"] != str(post_id):
            raise ValueError(f"ADVBOX returned the form of task {form['editing']}, not {post_id}")
        if expect_comments and expect_comments not in form["comments"]:
            raise ValueError(f"The task's current comment does not contain the expected text; refusing to {action}")
        return form

    @staticmethod
    def _affected(post_id, form, pending):
        return {
            "postId": str(post_id),
            "pending": pending,
            "current": {key: form[key] for key in ("tasksId", "guests", "date", "hour", "deadline", "comments")},
            "files": [item["name"] for item in form["files"]],
        }

    def complete_task(self, post_id, *, expect_comments="", dry_run=False):
        """Mark a pending task completed and confirm it left the pending list; ``dry_run`` only shows the task."""
        if not dry_run:
            require_writes()
        with self._exclusive():
            form = self._guarded_task(post_id, expect_comments, "complete")
            pending = self.is_pending(post_id, form["guests"])
            if dry_run:
                return {"dryRun": True, "action": "complete", **self._affected(post_id, form, pending)}
            if not pending:
                raise ValueError(
                    f"ADVBOX task {post_id} is not among the pending tasks of its guests "
                    "(already completed, replaced by an edit or deleted); refusing to complete"
                )
            response = self.session.post(
                f"/posts/status/{quote(str(post_id), safe='')}", {"field": "completed", "value": "1"}
            )
            if self.is_pending(post_id, form["guests"]):
                raise UnconfirmedWriteError(
                    f"ADVBOX answered, but task {post_id} is still listed as pending: the completion is not "
                    f"confirmed. Check the task before retrying. Response: {_plain(response)[:200] or '(empty)'}"
                )
        return {"postId": str(post_id), "completed": True, "confirmedBy": "no longer among the pending tasks"}

    def _task_state(self, post_id):
        """``(state, modal)`` of a task as its modal shows it: ``completed`` or ``pending`` (the modal opens a completed
        task; its edit form does not)."""
        modal = self.session.using(lambda s: s.get_html(f"/posts/{quote(str(post_id), safe='')}/edit?autoread=0"))
        return parse_post_status(modal)[0], modal

    def reopen_task(self, post_id, *, expect_comments="", dry_run=False):
        """Reopen a completed task (the modal's own button) and confirm it from the modal; ``dry_run`` only shows it."""
        if not dry_run:
            require_writes()
        with self._exclusive():
            state, modal = self._task_state(post_id)
            details = parse_activity_details(modal)
            if state != "completed":
                raise ValueError(f"ADVBOX task {post_id} is not completed (it is pending); nothing to reopen")
            if expect_comments and expect_comments not in details["description"]:
                raise ValueError("The task's current comment does not contain the expected text; refusing to reopen")
            if dry_run:
                return {
                    "dryRun": True,
                    "action": "reopen",
                    "postId": str(post_id),
                    "title": details["title"],
                    "comments": details["description"],
                }
            try:
                answer, cause = self._post_once(
                    f"/posts/done/{quote(str(post_id), safe='')}", {"id": str(post_id), "done": "0"}, "the reopening"
                )
            except (RuntimeError, ValueError) as refused:
                raise PortalError(
                    f"O ADVBOX recusou reabrir a tarefa {post_id}: {_plain(refused)}",
                    next_step="não repita; o ADVBOX não desfaz tarefa retroativa e só reabre para quem pode editá-la. "
                    "Avise o usuário.",
                ) from refused
            if self._task_state(post_id)[0] == "pending":
                return {"postId": str(post_id), "reopened": True, "confirmedBy": "the task modal shows it pending"}
        raise UnconfirmedWriteError(
            f"ADVBOX {'did not answer' if cause else 'answered'}, but task {post_id} still shows as completed: the "
            f"reopening is not confirmed. Check the task before retrying. "
            f"Response: {_plain(answer or cause)[:200] or '(empty)'}"
        )

    def delete_task(self, post_id, *, scope="this", comments="", expect_comments="", dry_run=False):
        """Soft-delete a task and confirm it from ADVBOX's answer; ``dry_run`` only shows the task."""
        if not dry_run:
            require_writes()
        with self._exclusive():
            form = self._guarded_task(post_id, expect_comments, "delete")
            if dry_run:
                pending = self.is_pending(post_id, form["guests"])
                return {"dryRun": True, "action": "delete", "scope": scope, **self._affected(post_id, form, pending)}
            response = self.session.post(
                f"/posts/{quote(str(post_id), safe='')}", {"_method": "PUT", "type": scope, "comments": comments}
            )
        marker = re.search(r'<span class="deleted">([^<]*)</span>', str(response))
        if not marker:
            raise UnconfirmedWriteError(
                f"ADVBOX answered without its deletion marker: the deletion of task {post_id} is not confirmed. "
                f"Check the task before retrying. Response: {_plain(response)[:200] or '(empty)'}"
            )
        return {"postId": str(post_id), "deleted": True, "scope": scope, "marker": marker[1]}
