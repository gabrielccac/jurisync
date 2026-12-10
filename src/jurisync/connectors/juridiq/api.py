"""Juridiq REST client: cached bearer session and named operations.

The bearer token is cached per account in a private file, kept in memory by the client that read it (until the
credentials signature changes: a token another password got is not reused), and refreshed once on a 401. Each client reuses one HTTP session. Writes are enabled by default (JURIDIQ_ALLOW_WRITES=false disables them); the
POST /generic-tables query is a read.
"""

import base64
import hashlib
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlencode, urljoin, urlsplit

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.juridiq.parsers import USER_FIELDS, project, select
from jurisync.core import credentials, file_lock
from jurisync.core.errors import WritesDisabled
from jurisync.paths import user_cache
from jurisync.registry import CONNECTORS

MAX_PAGINATION_PAGES = 10_000
# The unread listing filters on the client, so a long backlog of read items would walk the whole account.
MAX_UNREAD_PAGES = 20


class JuridiqError(RuntimeError):
    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status, self.payload = status, payload


class JuridiqLoginMissing(JuridiqError):
    reason = "login_missing"


def _cache_dir():
    """Private token cache outside the repository (LocalAppData on Windows)."""
    local = os.environ.get("LOCALAPPDATA")  # where Windows keeps app data: the OS's, not a setting
    if local:
        return Path(local) / "Juridiq"
    return user_cache("juridiq")


def config():
    email = (credentials.env("JURIDIQ_EMAIL") or "").strip().lower()
    name = f"bearer-{hashlib.sha256(email.encode()).hexdigest()[:16]}.json" if email else "bearer-session.json"
    tenant = credentials.tenant()
    session_file = (
        _cache_dir() / "tenants" / tenant / name
        if tenant
        else Path(credentials.env("JURIDIQ_SESSION_FILE") or _cache_dir() / name)
    )
    return {
        "apiBaseUrl": credentials.env("JURIDIQ_API_BASE_URL") or "https://api.juridiq.com.br",
        "loginUrl": credentials.env("JURIDIQ_LOGIN_URL") or "https://www.api.juridiq.com.br/auth/login",
        "email": email,
        "password": credentials.env("JURIDIQ_PASSWORD"),
        "sessionFile": session_file,
    }


def jwt_expiry(token):
    try:
        segment = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            return datetime.fromtimestamp(exp, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (IndexError, ValueError, TypeError):
        pass
    return None


def is_fresh(session, skew_seconds=60):
    if not (session or {}).get("token"):
        return False
    if not session.get("expiresAt"):
        return True
    try:
        expires = datetime.fromisoformat(session["expiresAt"].replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    return (expires - datetime.now(UTC)).total_seconds() > skew_seconds


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port


def _value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(_value(item) for item in value)
    return str(value)


def _query(base, **values):
    """Build a query string like URLSearchParams, skipping empty values."""
    pairs = [(name, _value(value)) for name, value in base]
    pairs += [(name, _value(value)) for name, value in values.items() if value not in (None, "")]
    return urlencode(pairs)


def _segment(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} is required")
    return quote(value, safe="!'()*-._~")


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def payload_data(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "items", "results"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


TEMPLATE_DEFAULTS = {
    "points": 0,
    "priority": "Baixa",
    "daysForDue": 1,
    "daysForStart": 0,
    "isBusinessDay": False,
    "createSheet": False,
    "estimatedTimeMinutes": 0,
}

SUBTASK_DEFAULTS = {
    "description": "",
    "status": "Pendente",
    "priority": "Baixa",
    "isBusinessDay": False,
    "daysForDue": 1,
    "daysForStart": 0,
    "points": 0,
}


def _subtask_body(subtask):
    body = dict(_object(subtask, "subtask"))
    for name, value in SUBTASK_DEFAULTS.items():
        body.setdefault(name, value)
    body.setdefault("tags", [])
    body.setdefault("responsiblesId", [])
    return body


def _template_body(payload):
    """Fill the fields the dashboard always sends, so a minimal payload is accepted."""
    body = dict(_object(payload, "task template payload"))
    for name, value in TEMPLATE_DEFAULTS.items():
        body.setdefault(name, value)
    body["subtasks"] = [_subtask_body(item) for item in (body.get("subtasks") or [])]
    return body


def _digits(value):
    return "".join(character for character in str(value) if character.isdigit())


def _record(payload):
    """The record inside a single-item answer, with or without a ``data`` envelope."""
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload if isinstance(payload, dict) else {}


class JuridiqApi:
    def __init__(self, send=None):
        self._http = None
        self._lock = threading.Lock()
        # (session file, API base) -> {"token", "expiresAt", "signature"}: one entry per account and office
        self._tokens = {}
        self._send = send or self._session_send

    def _session_send(self, method, url, headers, body):
        """One HTTP session per client, opened on first use. Authentication is the bearer header only: cookies
        are discarded, so nothing an answer sets is carried into another office's request."""
        with self._lock:
            if self._http is None:
                self._http = requests.Session()
        return self._http.request(
            method, url, headers=headers, data=body, allow_redirects=False, timeout=60, discard_cookies=True
        )

    def close(self):
        with self._lock:
            http, self._http = self._http, None
        if http is not None:
            http.close()

    # -- session -------------------------------------------------------------

    def _login(self, settings):
        if not settings["email"] or not settings["password"]:
            raise JuridiqLoginMissing("Set JURIDIQ_EMAIL/JURIDIQ_PASSWORD.")
        response = self._send(
            "POST",
            settings["loginUrl"],
            {"accept": "application/json", "content-type": "application/json"},
            json.dumps({"email": settings["email"], "password": settings["password"]}),
        )
        if response.status_code == 429:
            raise JuridiqError("Juridiq login rate limit reached. Wait before retrying.", 429)
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        token = payload.get("token") if isinstance(payload, dict) else None
        if not 200 <= response.status_code < 300 or not isinstance(token, str):
            raise JuridiqError(f"Juridiq login failed ({response.status_code}).", response.status_code)
        path = settings["sessionFile"]
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(
                json.dumps(
                    {
                        "token": token,
                        "baseUrl": settings["apiBaseUrl"],
                        "expiresAt": jwt_expiry(token),
                        "signature": credentials.signature(),
                        "updatedAt": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    },
                    indent=2,
                )
                + "\n"
            )
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return token

    def token(self, force_refresh: bool = False, *, rejected: str | None = None):
        """Reuse a signed session, checking the disk for a newer token after a 401."""
        settings = config()
        key = (str(settings["sessionFile"]), settings["apiBaseUrl"])
        signature = credentials.signature()
        held = self._tokens.get(key)
        if (
            not force_refresh
            and rejected is None
            and held
            and held["signature"] == signature
            and is_fresh(held)
            and settings["sessionFile"].exists()
        ):
            return held["token"]
        with file_lock.locked(settings["sessionFile"], wait=65):
            try:
                cached = json.loads(settings["sessionFile"].read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                cached = None
            if (
                not force_refresh
                and isinstance(cached, dict)
                and cached.get("baseUrl") == settings["apiBaseUrl"]
                and cached.get("signature", "") == signature
                and is_fresh(cached)
                and cached["token"] != rejected
            ):
                self._tokens[key] = {
                    "token": cached["token"],
                    "expiresAt": cached.get("expiresAt"),
                    "signature": signature,
                }
                return cached["token"]
            self._tokens.pop(key, None)
            if rejected is not None:
                settings["sessionFile"].unlink(missing_ok=True)
            token = self._login(settings)
            self._tokens[key] = {"token": token, "expiresAt": jwt_expiry(token), "signature": signature}
            return token

    @staticmethod
    def require_writes() -> None:
        if not CONNECTORS["juridiq"].writes_allowed():
            raise WritesDisabled("Juridiq writes are disabled for this office.", setting="JURIDIQ_ALLOW_WRITES=true")

    def request(self, path, method="GET", body=None, *, accept="application/json", multipart=None):
        settings = config()
        url = urljoin(settings["apiBaseUrl"], path)
        parts = urlsplit(url)
        if _origin(url) != _origin(settings["apiBaseUrl"]) or parts.username or parts.password:
            raise JuridiqError("Juridiq requests must use the configured API origin.")
        method = method.upper()
        read_query = method == "POST" and parts.path in {
            "/generic-tables",
            "/task-board/list-column-with-tasks-by-board",
            "/file/zip",
            "/document-template/letterhead/convert",
            "/juridiq-calc/legal-deadlines/calculate",
            "/juridiq-calc/interest/compound",
            "/juridiq-calc/interest/fixed-installment",
            "/juridiq-calc/interest/loan",
            "/juridiq-calc/interest/simple",
            "/financial/transactions/import/preview",
            "/reports/audiences",
            "/reports/lawsuits",
            "/reports/partners",
            "/reports/partners-metrics",
            "/reports/people",
            "/reports/tasks",
        }
        if method not in ("GET", "HEAD") and not read_query:
            self.require_writes()
        if body is None and method in {"POST", "PATCH"}:
            body = {}
        if parts.path == "/time-sheet/report":
            accept = "*/*"
        token = self.token()
        for attempt in range(2):
            headers = {"accept": accept, "authorization": f"Bearer {token}"}
            if multipart is not None:
                headers["content-type"], content = multipart
            elif body is not None:
                headers["content-type"] = "application/json"
                content = json.dumps(body)
            else:
                content = None
            response = self._send(method, url, headers, content)
            if 300 <= response.status_code < 400:
                raise JuridiqError(f"Juridiq {method} redirected unexpectedly.", response.status_code)
            if response.status_code != 401 or attempt == 1:
                return response
            token = self.token(rejected=token)
        raise AssertionError("unreachable: the second attempt always returns")

    def json(self, path, method="GET", body=None):
        response = self.request(path, method, body)
        text = response.text
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            if 200 <= response.status_code < 300:
                return text
            payload = None
        if not 200 <= response.status_code < 300:
            message = f"Juridiq {method} failed (HTTP {response.status_code})."
            if (
                response.status_code == 409
                and isinstance(payload, dict)
                and payload.get("code") == "WIKI_VERSION_CONFLICT"
            ):
                message += " Read the latest wiki note before editing it again."
            raise JuridiqError(message, response.status_code, payload)
        return payload

    def signed_file(self, method: str, url: str, *, content: bytes | None = None, mime: str = ""):
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme != "https"
            or parts.port not in {None, 443}
            or parts.username
            or parts.password
            or not any(
                host == domain or host.endswith("." + domain)
                for domain in (
                    "juridiq.com.br",
                    "r2.cloudflarestorage.com",
                    "amazonaws.com",
                    "storage.googleapis.com",
                    "digitaloceanspaces.com",
                )
            )
        ):
            raise JuridiqError("Juridiq returned an unsupported file storage URL.")
        headers = {"content-type": mime} if content is not None else {"accept": "*/*"}
        try:
            response = self._send(method, url, headers, content)
        except RequestException:
            raise JuridiqError("Juridiq file storage request failed.") from None
        if not 200 <= response.status_code < 300:
            raise JuridiqError(f"Juridiq file storage returned HTTP {response.status_code}.", response.status_code)
        return response

    # -- publications --------------------------------------------------------

    def publication_page(
        self,
        *,
        page=1,
        limit=50,
        unreadOnly=True,
        isHandled=None,
        orderBy=None,
        keySearch=None,
        courtOrDiary=None,
        monitoredTermId=None,
        start=None,
        end=None,
    ):
        handled = isHandled if isHandled is not None else (False if unreadOnly else None)
        query = _query(
            [("page", page), ("limit", limit)],
            orderBy=orderBy,
            keySearch=keySearch,
            courtOrDiary=courtOrDiary,
            isHandled=handled,
            monitoredTermId=monitoredTermId,
            start=start,
            end=end,
        )
        return self.json(f"/publication?{query}")

    def _walk_pages(self, fetch_page, *, limit=100, maxResults=None, maxPages=None, resource, select=lambda item: True):
        """Walk a listing page by page. Returns (results, truncated, pages read); ``truncated`` means ``maxPages``
        stopped the walk while the listing still had pages."""
        size = min(100, int(limit)) if limit and limit >= 1 else None
        if size is None:
            raise ValueError("limit must be a positive number")
        maximum = float("inf") if maxResults is None else int(maxResults)
        results, ids, page = [], set(), 1
        while len(results) < maximum:
            if maxPages is not None and page > maxPages:
                return results, True, page - 1
            if page > MAX_PAGINATION_PAGES:
                raise JuridiqError(f"Juridiq {resource} pagination exceeded {MAX_PAGINATION_PAGES} pages.")
            batch = fetch_page(page, size)
            for item in batch:
                if not isinstance(item, dict) or not item.get("id") or item["id"] in ids:
                    raise JuridiqError(f"Juridiq {resource} pagination returned duplicate/invalid IDs.")
                ids.add(item["id"])
                if not select(item):
                    continue
                results.append(item)
                if len(results) == maximum:
                    break
            if len(batch) < size:
                break
            page += 1
        return results, False, page

    @staticmethod
    def _unread(item):
        return item.get("readAt") is None and item.get("isHandled") is not True

    def all_unread_publications(self, *, limit=100, maxResults=None):
        return self.unread_publications(limit=limit, maxResults=maxResults, maxPages=None)["result"]

    def unread_publications(self, *, limit=100, maxResults=None, maxPages: int | None = MAX_UNREAD_PAGES):
        """Unread publications from at most ``maxPages`` pages, saying when the cap cut the listing short."""
        results, truncated, pages = self._walk_pages(
            lambda page, size: payload_data(self.publication_page(page=page, limit=size)),
            limit=limit,
            maxResults=maxResults,
            maxPages=maxPages,
            resource="publication",
            select=self._unread,
        )
        return {"result": results, "truncated": truncated, "pagesRead": pages}

    def get_publication(self, publication_id):
        return self.json(f"/publication/{_segment(publication_id, 'publicationId')}")

    def mark_publications_read(self, ids):
        if not isinstance(ids, list) or not ids or any(not isinstance(item, str) or not item for item in ids):
            raise ValueError("publication IDs must be a nonempty array of strings")
        return self.json("/publication/read-movements-many", "PATCH", {"ids": ids})

    # -- lawsuits ------------------------------------------------------------

    def find_lawsuits(self, process_number, *, page=1, limit=50):
        if not isinstance(process_number, str) or not process_number.strip():
            raise ValueError("processNumber is required")
        return payload_data(
            self.json(
                f"/lawSuit?{_query([('page', page), ('limit', limit), ('processNumber', process_number.strip())])}"
            )
        )

    def find_exact_lawsuit(self, process_number, **options):
        exact = [
            item
            for item in self.find_lawsuits(process_number, **options)
            if isinstance(item, dict) and item.get("processNumber") == process_number
        ]
        if len(exact) > 1:
            raise JuridiqError(f"Juridiq returned multiple exact lawSuit matches for {process_number}.")
        return exact[0] if exact else None

    def all_lawsuits(self, *, limit=100, maxResults=None):
        return self._walk_pages(
            lambda page, size: payload_data(self.json(f"/lawSuit?{_query([('page', page), ('limit', size)])}")),
            limit=limit,
            maxResults=maxResults,
            resource="lawsuit",
        )[0]

    def get_lawsuit(self, lawsuit_id):
        return self.json(f"/lawSuit/{_segment(lawsuit_id, 'lawSuitId')}?fullQuery=true")

    def lawsuit_movements(self, lawsuit_id, *, tagId=None, content=None, instance=None):
        query = _query([], tagId=tagId, content=content, instance=instance)
        return self.json(f"/lawSuit/movements/{_segment(lawsuit_id, 'lawSuitId')}{'?' + query if query else ''}")

    def _create(self, path, payload, what):
        """POST a new record once. When the outcome is unknown (no answer, or a 5xx) the error says so: the record
        may exist, and a blind retry would duplicate it."""
        unconfirmed = (
            f"Juridiq did not confirm the request: the {what} MAY have been created. Search for it before retrying; "
            "do not repeat the call without checking."
        )
        try:
            return self.json(path, "POST", payload)
        except RequestException as error:
            raise JuridiqError(f"{unconfirmed} Cause: {type(error).__name__}.") from error
        except JuridiqError as error:
            if error.status is None or not 500 <= error.status <= 599:
                raise
            raise JuridiqError(f"{unconfirmed} Cause: HTTP {error.status}.", error.status, error.payload) from error

    def create_lawsuit(self, payload):
        return self._create("/lawSuit/", _object(payload, "lawSuit payload"), "lawsuit")

    def update_lawsuit(self, lawsuit_id, patch):
        return self.json(f"/lawSuit/{_segment(lawsuit_id, 'lawSuitId')}", "PATCH", _object(patch, "lawSuit patch"))

    def delete_lawsuit(self, lawsuit_id, *, expect_process_number="", dry_run=False):
        """Delete one lawsuit. ``expect_process_number`` refuses the call unless the lawsuit has that number
        (punctuation ignored); ``dry_run`` returns the lawsuit that would be deleted and deletes nothing."""
        _segment(lawsuit_id, "lawSuitId")
        if expect_process_number or dry_run:
            record = _record(self.get_lawsuit(lawsuit_id))
            number = str(record.get("processNumber") or "")
            if expect_process_number and _digits(expect_process_number) != _digits(number):
                raise ValueError(
                    f"Lawsuit {lawsuit_id} has process number {number or '(none)'}, not the expected one; "
                    "refusing to delete"
                )
            if dry_run:
                return {"dryRun": True, "action": "delete", "lawSuitId": lawsuit_id, "wouldDelete": record}
        return self.json("/lawSuit/", "DELETE", {"id": [lawsuit_id]})

    # -- office --------------------------------------------------------------

    def task_templates(self, *, page=1, limit=100):
        return payload_data(self.json(f"/task/task-templates?page={page}&limit={limit}"))

    def users(self, *, page=1, limit=100):
        return [
            project(select(user, USER_FIELDS), user=True)
            for user in payload_data(self.json(f"/user/?page={page}&limit={limit}"))
        ]

    def tags(self, *, page=1, limit=100):
        return self.tag_page(page=page, limit=limit)

    def tag_page(self, *, page=1, limit=100, name=None, module=None):
        query = _query([("page", page), ("limit", limit)], name=name, module=module)
        return payload_data(self.json(f"/tag/?{query}"))

    def task_columns(self, *, page=1, limit=100):
        payload = self.json(f"/tasks-columns/?page={page}&limit={limit}&isSettings=true")
        if isinstance(payload, dict):
            if isinstance(payload.get("data"), list):
                return payload["data"]
            columns = payload.get("columns")
            if isinstance(columns, list):
                return columns
            if isinstance(columns, dict):
                return list(columns.values())
        return []

    # -- tag and task template writes ---------------------------------------

    def create_tag(self, payload):
        body = dict(_object(payload, "tag payload"))
        body.setdefault("modules", ["tarefas"])
        body.setdefault("color", "#0296F9")
        return self.json("/tag", "POST", body)

    def update_tag(self, tag_id, patch):
        return self.json(f"/tag/{_segment(tag_id, 'tagId')}", "PATCH", _object(patch, "tag patch"))

    def delete_tag(self, tag_id):
        _segment(tag_id, "tagId")
        # The API takes the ids in a DELETE body; an empty body answers 400.
        return self.json("/tag", "DELETE", {"id": [tag_id]})

    def create_task_template(self, payload):
        return self.json("/task/task-templates", "POST", _template_body(payload))

    def update_task_template(self, template_id, patch):
        body = dict(_object(patch, "task template patch"))
        if "subtasks" in body:
            body["subtasks"] = [_subtask_body(item) for item in (body.get("subtasks") or [])]
        return self.json(f"/task/task-templates/{_segment(template_id, 'templateId')}", "PATCH", body)

    def delete_task_template(self, template_id):
        return self.json(f"/task/task-templates/{_segment(template_id, 'templateId')}", "DELETE")

    # -- tasks and events ----------------------------------------------------

    @staticmethod
    def _task_query(page=1, limit=30, lawSuitId=None, **filters):
        order = (
            "title",
            "responsible",
            "priority",
            "isHome",
            "orderBy",
            "orderByField",
            "isUniqueResponsible",
            "isArchived",
            "isPrivate",
            "start",
            "end",
            "tag",
            "dateMethod",
            "personId",
            "points",
            "parentTaskId",
            "taskColumnId",
            "folderId",
            "boardId",
            "taskKanbanColumnIds",
            "status",
        )
        unknown = set(filters) - set(order)
        if unknown:
            raise ValueError(f"Unknown task filters: {sorted(unknown)}")
        return _query(
            [("page", page), ("limit", limit)], **{name: filters.get(name) for name in order}, lawSuit=lawSuitId
        )

    def tasks(self, **options):
        for name, alternative in (
            ("parentTaskId", "juridiq_get_task (subtasks)"),
            ("taskColumnId", "taskKanbanColumnIds"),
        ):
            if options.get(name) is not None:
                raise ValueError(f"{name} is unavailable on the task list. Use {alternative}.")
        if options.get("isUniqueResponsible") and options.get("responsible"):
            raise ValueError("Use responsible on its own. Combining it with isUniqueResponsible stalls Juridiq.")
        return payload_data(self.json(f"/task/?{self._task_query(**options)}"))

    def kanban_tasks(self, **options):
        return self.json(f"/task/kanban?{self._task_query(**options)}")

    def get_task(self, task_id):
        return self.json(f"/task/{_segment(task_id, 'taskId')}")

    def task_history(self, task_id):
        return self.json(f"/history/{_segment(task_id, 'taskId')}")

    def task_comments(self, task_id):
        return self.json(f"/comment/?taskId={_segment(task_id, 'taskId')}")

    def create_task(self, payload):
        return self._create("/task/", _object(payload, "task payload"), "task")

    def update_task(self, task_id, patch):
        return self.json(f"/task/{_segment(task_id, 'taskId')}", "PATCH", _object(patch, "task patch"))

    def delete_task(self, task_id, *, expect_title="", dry_run=False):
        """Delete one task. ``expect_title`` refuses the call unless the task's title contains it (case ignored);
        ``dry_run`` returns the task that would be deleted and deletes nothing."""
        _segment(task_id, "taskId")
        if expect_title or dry_run:
            record = _record(self.get_task(task_id))
            title = str(record.get("title") or "")
            if expect_title and expect_title.casefold() not in title.casefold():
                raise ValueError(
                    f"Task {task_id} is titled {title!r}, which lacks the expected text; refusing to delete"
                )
            if dry_run:
                return {"dryRun": True, "action": "delete", "taskId": task_id, "wouldDelete": record}
        return self.json("/task/", "DELETE", {"id": [task_id]})

    def events(self, *, page=1, limit=50, **filters):
        order = (
            "responsible",
            "responsiblesMetrics",
            "personId",
            "lawSuitId",
            "dateType",
            "start",
            "end",
            "statusFilter",
            "fullQuery",
            "includeFutureCount",
            "tag",
            "itemType",
            "taskPriority",
            "taskTag",
            "orderBy",
            "orderByField",
        )
        unknown = set(filters) - set(order)
        if unknown:
            raise ValueError(f"Unknown event filters: {sorted(unknown)}")
        return self.json(
            f"/event/?{_query([('page', page), ('limit', limit)], **{name: filters.get(name) for name in order})}"
        )

    def get_event(self, event_id):
        return self.json(f"/event/{_segment(event_id, 'eventId')}")

    def create_event(self, payload):
        body = _object(payload, "event payload") | {
            "remindClient": False,
            "syncJurichat": False,
            "skipWorkflowTrigger": True,
            "createMeet": False,
            "sendUpdates": "none",
        }
        return self._create("/event/", body, "event")
