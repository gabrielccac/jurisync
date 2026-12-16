"""ADVBOX comments (atividade): the feed of a lawsuit and its task threads, and posting a comment in them.

A comment is a post of the task type COMENTÁRIO that ADVBOX creates through the answer form of a task. It is assigned
only to the logged-in user (a guest would be notified), and it joins the thread of the task it answers (``token``).
"""

import json
import re
import unicodedata
from datetime import datetime, timedelta
from html import unescape
from urllib.parse import quote

from jurisync.connectors.advbox.parsers import OFFICE_TIMEZONE, parse_activity_details, parse_create_response
from jurisync.connectors.advbox.session import require_writes
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain
from jurisync.core.errors import InputError

MAX_COMMENT_CHARS = 2000
# The body ADVBOX answers an invalid post id with (a guard of the route, not a block of the session).
ANSWERS_GUARD = "bot_user_blocking"
# The first phase: every office has it, and the task types offered for an answer do not depend on the phase.
ANY_PHASE = "1"
UNIT_SECONDS = {
    "segundo": 1,
    "minuto": 60,
    "hora": 3600,
    "dia": 86400,
    "semana": 604800,
    "mes": 2592000,
    "ano": 31536000,
}
RELATIVE = re.compile(r"(\d+)\s+(segundo|minuto|hora|dia|semana|m[eê]s|ano)(?:s|es)?\s+atr[aá]s", re.I)
ENTRY = re.compile(r"<li\b[^>]*>\s*<img\b[^>]*activity-profile")


def _fold(text):
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().casefold().strip()


def _lines(fragment):
    text = re.sub(r"<br\s*/?>|</p>|</div>", "\n", str(fragment), flags=re.I)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in unescape(re.sub(r"<[^>]*>", "", text)).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def approximate_date(when, now=None):
    """ISO date (or date and time, for a window under a day) of a relative ``when`` such as "39 segundos atrás";
    None when the text is not of that form. ADVBOX shows only the relative time, so this is an estimate."""
    found = RELATIVE.search(str(when or ""))
    if not found:
        return None
    unit = UNIT_SECONDS[_fold(found[2])]
    moment = (now or datetime.now(OFFICE_TIMEZONE)) - timedelta(seconds=int(found[1]) * unit)
    return moment.strftime("%Y-%m-%dT%H:%M:%S" if unit < 86400 else "%Y-%m-%d")


def parse_answers(html, now=None):
    """The entries of ``POST /posts/answers``: ``postId``, ``author``, ``when`` (as ADVBOX shows it), ``approxAt``,
    ``assignedTo`` (the @users of the post) and ``text``, newest first. Raises ValueError for the route's guard body."""
    source = str(html)
    if ANSWERS_GUARD in source:
        raise ValueError("ADVBOX refused the post id of the request (bot_user_blocking)")
    starts = [found.start() for found in ENTRY.finditer(source)]
    entries = []
    for start, end in zip(starts, [*starts[1:], len(source)][: len(starts)], strict=True):
        block = source[start:end]
        author = re.search(r'<p class="activity-name">([\s\S]*?)</p>', block)
        stamp = re.search(r'<p class="activity-time">([\s\S]*?)</p>', block)
        text = re.search(r'<div class="activity-comment[^"]*">([\s\S]*)', block)
        when = _lines(stamp[1]).lstrip("•").strip() if stamp else ""
        body = text[1] if text else ""
        assigned = re.findall(r"@[^\s<]+", " ".join(re.findall(r'<span class="users">([\s\S]*?)</span>', body)))
        entries.append(
            {
                "postId": (
                    re.search(r'href="posts/(\d+)/edit"', block) or re.search(r'data-id="(\d+)"', block) or [0, None]
                )[1],
                "author": _lines(author[1]) if author else "",
                "when": when,
                "approxAt": approximate_date(when, now),
                "assignedTo": assigned,
                "text": _lines(re.sub(r'<span class="users">[\s\S]*?</span>', "", body)),
            }
        )
    return entries


def parse_thread(html):
    """The thread of a task from its modal (``GET /posts/<id>/edit``): its ``token`` and its ``lawsuitId``."""
    link = re.search(r'<a\b[^>]*class="[^"]*\bload-answers\b[^"]*"[^>]*>', str(html))
    if not link:
        raise ValueError("ADVBOX returned no task modal (no thread to answer in)")

    def attribute(name):
        return (re.search(rf'data-{name}="([^"]*)"', link[0]) or [0, ""])[1]

    return {"token": attribute("token"), "lawsuitId": attribute("lawsuit")}


def parse_post_status(html):
    """The state the modal of a task shows (``p.post--status``): ``"completed"`` or ``"pending"``, and the text."""
    found = re.search(r'<p class="[^"]*\bpost--status\b[^"]*">([^<]*)</p>', str(html))
    text = _lines(found[1]) if found else ""
    if _fold(text).startswith("conclu"):
        return "completed", text
    if _fold(text).startswith("pendente"):
        return "pending", text
    raise ValueError("ADVBOX returned no task modal (no status)")


class AdvboxComments:
    """Comments of a lawsuit; reads the tenant's current client on every call (see ``AdvboxDocuments``)."""

    def __init__(self, client):
        self._client = client

    def _modal(self, post_id):
        return self._client.session.using(
            lambda s: s.get_html(f"/posts/{quote(str(post_id), safe='')}/edit?autoread=0")
        )

    def _thread(self, lawsuit_id, post_id):
        """The thread token of task ``post_id``, which must belong to ``lawsuit_id``."""
        thread = parse_thread(self._modal(post_id))
        if thread["lawsuitId"] != str(lawsuit_id):
            raise InputError(
                f"task {post_id} belongs to lawsuit {thread['lawsuitId'] or '(none)'}, not {lawsuit_id}",
                next_step="confira o postId e o lawsuitId; leia o histórico do processo para achar a tarefa.",
            )
        return thread["token"]

    def list(self, lawsuit_id, post_id=""):
        """The feed of a lawsuit, newest first; with ``post_id`` only the replies in that task's thread."""
        token, anchor = (self._thread(lawsuit_id, post_id), post_id) if post_id else ("", lawsuit_id)
        # Any numeric id works as the anchor and the feed leaves out the post with that id: the lawsuit's own id is no post.
        html = self._client.session.post(
            "/posts/answers", {"id": anchor, "token": token, "lawsuits_id": str(lawsuit_id)}
        )
        try:
            return parse_answers(html)
        except ValueError as error:
            raise InputError(str(error), next_step="confira o lawsuitId e o postId.") from None

    def comment_type_id(self):
        """The id of the COMENTÁRIO task type, from the task types ADVBOX offers for an answer (never a fixed id)."""
        answer = self._client.session.post("/tasks/autocomplete", {"steps_id": ANY_PHASE, "elite": "true"})
        try:
            types = json.loads(answer)
        except ValueError:
            types = []
        found = [
            str(item["id"]) for item in types if isinstance(item, dict) and _fold(item.get("task")) == "comentario"
        ]
        if len(found) != 1:
            raise InputError(
                "this ADVBOX office has no (or more than one) task type named COMENTÁRIO, so a comment cannot be posted",
                next_step="não repita; avise o usuário: o ADVBOX do escritório precisa ter o tipo de tarefa COMENTÁRIO.",
            )
        return found[0]

    def create(self, lawsuit_id, comments, post_id="", *, dry_run=False):
        """Post a comment on a lawsuit (in the thread of task ``post_id`` when given) and read it back."""
        if not dry_run:
            require_writes()
        text = str(comments or "").strip()
        if not text or len(text) > MAX_COMMENT_CHARS:
            raise InputError(f"comments must have 1 to {MAX_COMMENT_CHARS} characters")
        with self._client._exclusive():
            account = self._client.account_id()
            if not account:
                raise InputError(
                    "the logged-in ADVBOX user could not be identified",
                    next_step="não repita; avise o usuário: o ADVBOX_UPLOAD_FOLDER do escritório não está definido.",
                )
            token = self._thread(lawsuit_id, post_id) if post_id else ""
            body = {
                "user": "",
                "guests[]": [str(account)],
                "unknown_task": "",
                "tasks_id": self.comment_type_id(),
                "comments": text,
                "date": datetime.now(OFFICE_TIMEZONE).strftime("%d/%m/%Y"),
                "hour": "",
                "date_deadline": "",
                "steps_id": "",
                "stages_id": "",
                "ai_suggestion": "",
                "token": token,
                "lawsuits_id": str(lawsuit_id),
                "v2": "1",
            }
            if dry_run:
                return {"dryRun": True, "inThread": bool(token), "body": {**body, "token": "<thread>" if token else ""}}
            return self._send(body, text)

    def _send(self, body, text):
        unconfirmed = (
            "ADVBOX did not confirm the request: the comment MAY have been posted. Read the lawsuit's comments "
            "(advbox_list_comments) before retrying; do not repeat the call without checking."
        )
        answer, cause = self._client._post_once("/posts", body, "the comment")
        if cause is not None:
            raise UnconfirmedWriteError(f"{unconfirmed} Cause: {_plain(cause)}.") from cause
        try:
            created = parse_create_response(answer)
        except (ValueError, TypeError, AttributeError) as error:
            raise UnconfirmedWriteError(f"{unconfirmed} Cause: {_plain(error)}.") from error
        if not created["postId"]:
            raise UnconfirmedWriteError(f"{unconfirmed} Cause: ADVBOX saved it without giving its ID.")
        result = {"postId": created["postId"], "lawsuitId": body["lawsuits_id"], "inThread": bool(body["token"])}
        try:
            modal = self._modal(created["postId"])
            state, _ = parse_post_status(modal)
            confirmed = text[:40] in parse_activity_details(modal)["description"]
        except (RuntimeError, ValueError):
            state, confirmed = None, False
        result.update(confirmed=confirmed, state=state)
        if not confirmed:
            result["warnings"] = [
                (
                    f"The comment was created (postId {created['postId']}) but could not be read back; "
                    "do not post it again, check advbox_list_comments."
                )
            ]
        return result
