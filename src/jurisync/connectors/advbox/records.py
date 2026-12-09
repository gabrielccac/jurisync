"""ADVBOX global search and existence checks, and the archive / restore of people, lawsuits, workflows and templates.

The search routes only read. The archive route is ADVBOX's own "excluir": a move to the trash that takes one of two fixed
``action`` values (``session.delete`` enforces them; any other value would restore the record). Nothing is deleted for real.
"""

import json
import re
from urllib.parse import quote, urlencode

from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.advbox.customers import SEARCH_CHARS
from jurisync.connectors.advbox.parsers import (
    CNJ_PATTERN,
    decode_cell,
    parse_form,
    parse_lawsuit_detail,
)
from jurisync.connectors.advbox.queries import _columns
from jurisync.connectors.advbox.session import require_writes
from jurisync.connectors.advbox.toolkit import _sliced
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain, refusal
from jurisync.core.errors import InputError, NotFound, PortalError
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import iso

MIN_TERM_CHARS = 3  # a shorter term makes ADVBOX answer every person and lawsuit it has (no cap, no paging)
SEARCH_PAGE = 50
LIST_PAGES = 5  # pages (of 100 rows) read to find one record in a list
LIBRARY_PAGE = 48  # templates the library answers per call
LIBRARY_PAGES = 20
ROUTES = {"customer": "customers", "lawsuit": "lawsuits", "workflow": "workflows", "template": "documents"}
ACTIONS = {True: "arquivar", False: "desarquivar"}
STATES = {True: "archived", False: "active"}
NOTES = {
    "customer": "Arquivar a pessoa não arquiva os processos dela; ela sai das buscas e das listas ativas.",
    "lawsuit": "Arquivar o processo o tira do quadro CRM e das listas ativas.",
    "workflow": "Um workflow arquivado deixa de ser oferecido ao criar tarefas.",
    "template": "Um modelo arquivado sai da biblioteca ativa.",
}


def _json(raw, what):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise PortalError(
            f"ADVBOX answered {what} with something other than JSON (the session may have expired)"
        ) from None


def _text(value):
    """A search cell as plain text: the highlight of the matched term (``<span class="mark">``) sits inside words, so
    inline tags go without leaving a space."""
    return decode_cell(re.sub(r"</?(?:span|b|strong|em|mark)\b[^>]*>", "", str(value or "")))


def _found_id(link, kind):
    found = re.search(rf"{kind}/(\d+)/edit", str(link or ""))
    return found[1] if found else None


def _customer_row(row):
    return {
        "kind": "customer",
        "customerId": str(row["id"]) if row.get("id") else _found_id(row.get("link"), "customers"),
        "name": _text(row.get("name")) or None,
        "taxId": mask_cpf(_text(row.get("identification")) or None),
        "createdAt": iso(row.get("created_at")),
    }


def _lawsuit_row(row):
    return {
        "kind": "lawsuit",
        "lawsuitId": _found_id(row.get("link"), "lawsuits"),
        "processNumber": _text(row.get("number")) or None,
        "folder": _text(row.get("folder")) or None,
        "actionType": _text(row.get("title")) or None,
        "parties": [_text(name) for name in row.get("customers") or [] if _text(name)],
    }


def _list_state(client, name, customer_id, *, archived):
    """Whether the customers list (active or archived) holds ``customer_id``; the list is searched by ``name``."""
    for page in range(1, LIST_PAGES + 1):
        filters = {"archive": 1} if archived else {}
        found = client.list_customers(search=name[:SEARCH_CHARS], page=page, pageSize=100, filters=filters)
        if any(row.get("customerId") == customer_id for row in found["records"]):
            return True
        if page * 100 >= found["total"]:
            break
    return False


def customer_state(client, customer_id):
    """``(state, name)`` of a person, ``state`` being ``active`` or ``archived`` (the form opens either way, so the
    lists tell). A missing person is NotFound."""
    customer_id = str(customer_id)
    name = client.customer_form(customer_id)["customer"]["name"] or ""
    for archived in (True, False):
        if _list_state(client, name, customer_id, archived=archived):
            return STATES[archived], name
    raise PortalError(
        f"ADVBOX opens customer {customer_id} but lists it neither among the active nor the archived people",
        next_step="confira o cadastro no ADVBOX; não dá para dizer o estado da pessoa.",
    )


def _button(html, page, name):
    """The classes of the lawsuit popup's ``toggle`` button of that kind: ``active`` restores and ``delete`` archives;
    ADVBOX hides the one that does not apply (the trash button once the lawsuit is archived)."""
    for tag in re.findall(r"<button\b[^>]*>", html):
        found = re.search(r'class="([^"]*)"', tag)
        classes = found[1].split() if found else []
        if {"toggle", name} <= set(classes) and f'data-page="{page}"' in tag:
            return classes
    return None


def _workflow_path(report, page):
    pairs = [
        ("sEcho", "1"),
        ("iColumns", "4"),
        ("sColumns", "name,,stage,created_at"),
        ("iDisplayStart", str((page - 1) * 100)),
        ("iDisplayLength", "100"),
        ("sSearch", ""),
        ("bRegex", "false"),
        ("iSortCol_0", "0"),
        ("sSortDir_0", "asc"),
        ("iSortingCols", "1"),
        ("search", ""),
        ("report", report),
        *_columns([True, False, True, True]),
    ]
    return f"/content/workflow?{urlencode(pairs)}"


class AdvboxRecords:
    """Global search, existence checks and archive / restore, over the tenant's current client."""

    def __init__(self, client):
        self._client = client

    @property
    def session(self):
        return self._client.session

    # -- search (reads only) -----------------------------------------------------------------------------------------

    def search(self, term, *, offset=0):
        """The global search box: people and lawsuits by name, CPF/CNPJ, CNJ number or folder, as a paged list."""
        term = re.sub(r"\s+", " ", str(term or "")).strip()
        if len(term) < MIN_TERM_CHARS:
            raise InputError(
                f"the search term needs at least {MIN_TERM_CHARS} characters",
                next_step="use um nome, CPF/CNPJ, número do processo ou pasta com 3 ou mais caracteres.",
            )
        answer = _json(self.session.post("/search", {"search": term[:100]}), "the search")
        if not isinstance(answer, dict):
            raise PortalError("ADVBOX answered the search in a shape this connector does not read")
        rows = [row for row in map(_customer_row, answer.get("customers") or []) if row["customerId"]]
        rows += [row for row in map(_lawsuit_row, answer.get("lawsuits") or []) if row["lawsuitId"]]
        return _sliced(rows, key="records", offset=offset, limit=SEARCH_PAGE, mode="all")

    def tax_id(self, value):
        """Whether a CPF or CNPJ is already registered, and for whom. Only ADVBOX's own registry is asked."""
        digits = re.sub(r"\D", "", str(value or ""))
        if len(digits) == 11:
            shown = f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
        elif len(digits) == 14:
            shown = f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"
        else:
            raise InputError("a CPF has 11 digits and a CNPJ 14", next_step="confira o número informado.")
        answer = self.session.post(f"/customers/exists/{quote(shown.replace('/', '|'), safe='')}", {})
        found = str(answer or "").strip()
        customer_id = _found_id(found, "customers")
        if found and not customer_id:
            raise PortalError("ADVBOX answered the CPF/CNPJ check in a shape this connector does not read")
        return {
            "success": True,
            "mode": "tax_id",
            "taxId": mask_cpf(shown),
            "exists": bool(customer_id),
            "customerId": customer_id,
        }

    def cnj(self, number):
        """The court and branch a CNJ number identifies (ADVBOX checks the check digits); no lawsuit is read."""
        number = str(number or "").strip()
        if not CNJ_PATTERN.fullmatch(number):
            raise InputError(
                "a CNJ number looks like 0000001-00.2026.8.17.0001", next_step="use o número com pontuação."
            )
        answer = str(self.session.post("/autocomplete-process", {"cnj": number}) or "").strip()
        if answer == "invalid":
            return {"success": True, "mode": "cnj", "valid": False}
        found = _json(answer, "the CNJ check")
        if not isinstance(found, dict):
            raise PortalError("ADVBOX answered the CNJ check in a shape this connector does not read")
        court = found.get("courts_id")
        return {
            "success": True,
            "mode": "cnj",
            "valid": True,
            "courtId": str(court) if court is not None else None,
            "judiciary": found.get("judiciary"),
            "year": found.get("year"),
        }

    # -- archive and restore -----------------------------------------------------------------------------------------

    def _lawsuit_read(self, lawsuit_id):
        html = self._client._lawsuit_html(lawsuit_id)
        trash, restore = (
            _button(html, f"lawsuits/{lawsuit_id}", "delete"),
            _button(html, f"lawsuits/{lawsuit_id}", "active"),
        )
        if trash is None or restore is None:
            raise PortalError(
                f"the page of lawsuit {lawsuit_id} has no trash/restore button for this user",
                next_step="este usuário do ADVBOX não pode arquivar o processo; peça a quem pode.",
            )
        if ("hidden" in trash) == ("hidden" in restore):
            raise PortalError(f"the trash and restore buttons of lawsuit {lawsuit_id} are not clear about its state")
        detail = parse_lawsuit_detail(html)
        return {"state": STATES["hidden" in trash], "label": detail["folder"] or detail["processNumber"]}

    def _workflow_read(self, workflow_id):
        for archived in (True, False):
            report = "inactive" if archived else "active"
            for page in range(1, LIST_PAGES + 1):
                payload = self.session.using(
                    lambda s, page=page, report=report: s.get_json(_workflow_path(report, page))
                )
                for row in payload.get("data") or []:
                    if _found_id(row[0], "workflows") == str(workflow_id):
                        return {"state": STATES[archived], "label": decode_cell(row[0]) or None}
                if page * 100 >= int(payload.get("iTotalDisplayRecords") or 0):
                    break
        raise NotFound(f"ADVBOX has no workflow {workflow_id} that this user can list")

    def _template_read(self, template_id):
        try:
            html = self.session.using(lambda s: s.get_html(f"/documents/{quote(str(template_id), safe='')}/edit"))
        except RuntimeError as error:
            if re.search(r"failed \((403|404)\)", str(error)):
                raise NotFound(f"ADVBOX has no template {template_id} that this user can open") from None
            raise
        try:
            label = dict(map(tuple, parse_form(html, "document")["pairs"])).get("name") or None
        except ValueError:
            label = None
        archived = any(f'data-id="{template_id}"' in page for page in self._deleted_templates())
        return {"state": STATES[archived], "label": label}

    def _deleted_templates(self):
        """The trash of the office's templates, one HTML page of up to 48 per call."""
        for number in range(LIBRARY_PAGES):
            body = {"search": "", "type": "deleted", "start": number * LIBRARY_PAGE, "is_public": 0, "version": "v3"}
            page = str(self.session.post("/library", body) or "")
            yield page
            if len(re.findall(r'class="[^"]*\bitem-preview\b', page)) < LIBRARY_PAGE:
                return

    def _read(self, kind, record_id):
        """``{"state": active|archived, "label"}`` of the record, read from the screens that show it."""
        if kind == "lawsuit":
            return self._lawsuit_read(record_id)
        if kind == "customer":
            state, name = customer_state(self._client, record_id)
            return {"state": state, "label": name or None}
        if kind == "workflow":
            return self._workflow_read(record_id)
        return self._template_read(record_id)

    def _send(self, kind, record_id, action):
        """The one DELETE. ``(answer, None)``, or ``(None, cause)`` when the outcome is unknown (no answer or a 5xx)."""
        path = f"/{ROUTES[kind]}/{quote(str(record_id), safe='')}"
        try:
            return self.session.delete(path, {"action": action}), None
        except RequestException as error:
            return None, error
        except RuntimeError as error:
            if re.search(r"failed \(5\d\d\)", str(error)):
                return None, error
            raise refusal(error, f"the {kind}'s {action}") from error

    def archive(self, kind, record_id, archived, *, dry_run=False):
        """Archive (``archived`` True) or restore a person, lawsuit, workflow or template; idempotent. The state is read
        before (nothing is sent when it is already the asked one) and after (the confirmation)."""
        if kind not in ROUTES:
            raise InputError(f"kind must be one of {', '.join(ROUTES)}")
        if not dry_run:
            require_writes()
        record_id = str(record_id)
        with self._client._exclusive():
            before = self._read(kind, record_id)
            result = {"kind": kind, "id": record_id, "archived": archived, "label": before["label"]}
            if before["state"] == STATES[archived]:
                return {**result, "changed": False, "state": before["state"], **({"dryRun": True} if dry_run else {})}
            if dry_run:
                note = {"note": NOTES[kind]} if archived else {}
                return {
                    **result,
                    "dryRun": True,
                    "changed": True,
                    "state": before["state"],
                    "action": ACTIONS[archived],
                    **note,
                }
            answer, cause = self._send(kind, record_id, ACTIONS[archived])
            self._check_answer(kind, record_id, answer)
            try:
                after = self._read(kind, record_id)
            except Exception as error:  # noqa: BLE001 - the outcome is unknown: say so
                raise UnconfirmedWriteError(
                    f"ADVBOX {'did not answer' if cause else 'answered'}, but the {kind} {record_id} could not be read "
                    f"again ({_plain(error)}): the change is NOT confirmed. Read it before retrying."
                ) from error
        if after["state"] != STATES[archived]:
            raise UnconfirmedWriteError(
                f"ADVBOX {'did not answer' if cause else 'answered'}, but {kind} {record_id} is still {after['state']}: "
                "the change is NOT confirmed. Do not repeat the call without checking."
            )
        return {**result, "changed": True, "state": after["state"], "confirmedBy": "read again"}

    @staticmethod
    def _check_answer(kind, record_id, answer):
        """ADVBOX refuses to archive a lawsuit that still has linked items with ``status: has_items`` and a message."""
        try:
            status = json.loads(answer or "null")
        except ValueError:
            return
        if isinstance(status, dict) and status.get("status") == "has_items":
            raise PortalError(
                f"ADVBOX did not archive {kind} {record_id}: {decode_cell(status.get('message')) or 'it has linked items'}",
                next_step="resolva os itens vinculados no ADVBOX ou avise o usuário; não repita a chamada.",
            )
