"""JPe reads: home counters, comunicações by status, the account's processes, one process and its documents.

Every page is reached the way a person would reach it: a menu entry of the home page (``client.open_menu``), then a
control on that page (``client.click``). The process window opens only from a row of "Consulta" as it first loads,
which the portal fills with the active processes the account represents (its OAB is pre-filled); the connector never
changes that filter, so it never opens a process the lawyer does not represent (that would log a third-party access
and ask for a justification, see ``client.ThirdPartyAccess``).

Ciência. Opening a comunicação's documents or its "dados da comunicação" registers its reading, so nothing in a
comunicação row is ever clicked. A document of a process with a comunicação "Pendente de Leitura" may be its act, so
the list is read before any document is opened and the ``ciencia`` block reports it (``check_ciencia``); nothing is
refused for it (JURI-31): the client's agent decides whether to read.

The lists, the process list's pager and the process window were seen live on 30/11/2026 (certificate login); a page
that does not have the expected shape fails the read with ``NotRecognized`` instead of returning a guess.
"""

import hashlib
import re
from datetime import datetime

from jurisync.connectors.jpe import client, parsers
from jurisync.core import ciencia, intimacao
from jurisync.core.document_text import extract_document_text
from jurisync.core.documents import validate_document_ids
from jurisync.core.documents_dir import save_document
from jurisync.core.errors import NotFound
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import capped_text, iso, listing

MAX_TEXT_CHARACTERS = 60_000
STATUSES = tuple(parsers.COMMUNICATION_MENU)
NOTICE_SITUATIONS: dict[str, intimacao.Situation] = {
    "pendentes_leitura": intimacao.AWAITING_CIENCIA,
    "pendentes_manifestacao": intimacao.RUNNING,
    "lidas": intimacao.UNKNOWN,
    "manifestadas": intimacao.ANSWERED,
    "sem_manifestacao": intimacao.EXPIRED,
}
MAX_PAGES = 20  # 10 rows a page: 200 processes
CIENCIA_GIVEN = (
    "Este processo tinha comunicação pendente de leitura no JPe: abrir o documento pode ter registrado a ciência e "
    "iniciado o prazo."
)
CIENCIA_UNKNOWN = (
    "Não foi possível conferir se este processo tinha comunicação pendente de leitura no JPe: abrir o documento pode "
    "ter registrado a ciência e iniciado o prazo."
)


class NotRecognized(client.JpeError):
    """A JPe page did not have the shape the parsers expect: nothing was guessed."""


class ProcessNotFound(NotFound):
    pass


class AmbiguousProcess(ValueError):
    """The number given matches more than one row of the process list; nothing was opened."""


def digits(value):
    return re.sub(r"\D", "", value or "")


def _key(number):
    """The digits that identify a process number given by the caller: CNJ (20 digits) or TJ number, 17 digits with its
    "/001" suffix (``1.0000.25.000000-0/001``, seen live 30/11/2026), 14 without it; 16 is still read."""
    value = digits(number)
    if len(value) not in (14, 16, 17, 20):
        raise ValueError(
            "process_number must be a CNJ number (0000000-00.0000.8.13.0000) or a TJ number (1.0000.00.000000-0/001)"
        )
    return value


def _matches(item, key):
    tj = digits(item.get("tjNumber"))
    return key in (digits(item.get("number")), tj) or (len(key) == 14 and tj[:14] == key)


# --- Counters ---------------------------------------------------------------------------------------------------------


def counters(session):
    """The home totals. Collapsed panels are expanded with their own toggle (a display action, nothing else)."""
    page = client.reload_home(session)
    result = parsers.counters(page.html)
    if result is None or not (result["communications"] and result["processes"]):
        for _, element in parsers.toggle_panels(page.html).items():
            answer = client.click(session, page, element, kind="panel")
            found = parsers.counters(answer.html) or {}
            result = result or {"communications": {}, "processes": {}}
            for group in ("communications", "processes"):
                result[group].update(found.get(group) or {})
    if not result or not (result["communications"] or result["processes"]):
        raise NotRecognized("JPe home page has no counters the connector recognizes")
    if len(result["communications"]) < 2 or len(result["processes"]) < 3:
        return {**result, "complete": False}
    return result


# --- Comunicações -----------------------------------------------------------------------------------------------------


def communications(session, status="pendentes_leitura"):
    """One status' comunicações as listed (first page). Listing them never opens or reads any of them."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    page = client.open_menu(session, parsers.COMMUNICATION_MENU[status])
    table = parsers.find_grid(page.html, ("processo cnj",), ("processo",))
    if table is None:
        if re.search(r"nenhum (resultado|registro)", parsers.norm(parsers.text_of(parsers.soup_of(page.html)))):
            return listing([], key="communications", total=0, status=status, count=0, complete=True)
        raise NotRecognized(f"JPe '{status}' page has no comunicações grid the connector recognizes")
    items = []
    for values, _row in parsers.grid_rows(table):
        item = parsers.keyed(values)
        if isinstance(item.get("urgent"), str):
            item["urgent"] = parsers.norm(item["urgent"]) in ("sim", "s", "true")
        # The deadline column can show a period instead of an actual date.
        deadline = iso(item.get("deadline"))
        if deadline:
            try:
                datetime.fromisoformat(deadline)
            except ValueError:
                deadline = None
        item.update(intimacao.fields(NOTICE_SITUATIONS[status], deadline, "portal"))
        item["cienciaPendente"] = status == "pendentes_leitura"
        items.append(item)
    total = parsers.result_total(table)
    complete = _last_page(parsers.pager(table)) and (total is None or total <= len(items))
    return listing(
        items,
        key="communications",
        total=len(items) if complete else total,
        status=status,
        count=len(items),
        complete=complete,
    )


def pending_reading(session):
    """``(items, unchecked reason or None)`` of the comunicações still pending reading."""
    try:
        listed = communications(session, "pendentes_leitura")
    except (client.JpeError, ValueError) as error:
        return [], f"the Pendentes de Leitura list could not be read ({str(error)[:120]})"
    if not listed["complete"]:
        return listed["communications"], (
            f"the Pendentes de Leitura list shows {listed['count']} of {listed['total']} comunicações"
        )
    return listed["communications"], None


def check_ciencia(session, number):
    """The ``ciencia`` block of a document read, from the "Pendentes de Leitura" list read before opening anything."""
    key = digits(number)
    items, unchecked = pending_reading(session)
    pending = [item for item in items if _matches(item, key)]
    if pending:
        return ciencia.report(ciencia.GIVEN, CIENCIA_GIVEN, pending)
    if unchecked:
        return {**ciencia.report(ciencia.UNKNOWN, CIENCIA_UNKNOWN), "motivo": unchecked}
    return ciencia.report(ciencia.NONE)


# --- Processes --------------------------------------------------------------------------------------------------------


def _consulta(session):
    entries = parsers.menu_entries(session.home.html)
    label = next((label for label in parsers.CONSULTA_MENU if label in entries), None)
    if label is None:
        raise NotRecognized("JPe home page has no Consulta menu entry")
    return client.open_menu(session, label)


def _grid_page(page):
    """``([(item, row)], total, pager)`` of one page of the process grid."""
    table = parsers.find_grid(page.html, ("processo cnj",), ("processo",), ("numero",))
    if table is None:
        raise NotRecognized("JPe Consulta page has no process grid the connector recognizes")
    entries = []
    for values, row in parsers.grid_rows(table):
        item = parsers.keyed(values)
        if item.get("number") or item.get("tjNumber"):
            entries.append((item, row))
    return entries, parsers.result_total(table), parsers.pager(table)


def _last_page(pager):
    return pager is None or pager[0] >= pager[1]


def process_pages(session):
    """Each page of the account's process list (Meus Processos) as ``(entries, total, page, pager)``, paged with the
    grid's own "Ir" control (display only) up to ``MAX_PAGES``. A row's controls belong to the page it was yielded
    with. Paging stops when the "Ir" answer is not the next page (a stale ViewState or session answers the same page
    again), so the last pager yielded still points past it and the list reads as incomplete."""
    page = _consulta(session)
    entries, total, pager = _grid_page(page)
    for _ in range(MAX_PAGES):
        yield entries, total, page, pager
        if pager is None or _last_page(pager):
            return
        current, _last, field, button = pager
        page = client.click(session, page, button, kind="pager", fields={field: str(current + 1)})
        entries, total, following = _grid_page(page)
        if following is None or following[0] != current + 1:
            return
        pager = following


def my_processes(session):
    """``(items, total, complete)`` of the account's active processes, every page of the list (up to ``MAX_PAGES``).
    ``complete`` is false when the pager still had pages left (it stopped advancing or ``MAX_PAGES`` was reached)."""
    pages = list(process_pages(session))
    items = [item for entries, _, _, _ in pages for item, _ in entries]
    _, total, _, pager = pages[-1]
    return items, total, _last_page(pager)


def list_processes(session, query=None):
    items, portal_total, paged = my_processes(session)
    complete = paged and (portal_total is None or portal_total <= len(items))
    if query:
        needle, wanted = parsers.norm(query), digits(query)
        items = [
            item
            for item in items
            if (wanted and (wanted in digits(item.get("number")) or wanted in digits(item.get("tjNumber"))))
            or needle in parsers.norm(" ".join(str(value) for value in item.values()))
        ]
    # A local filter cannot count matches on portal pages we did not read.
    return listing(
        items,
        key="processes",
        total=len(items) if complete else (None if query else portal_total),
        count=len(items),
        complete=complete,
        query=query or None,
        **({"portalTotal": portal_total} if query else {}),
    )


def _view_control(row):
    """The row's "view process" control: the only one whose label reads as viewing, and nothing forbidden."""
    candidates = [
        element
        for element in parsers.row_controls(row)
        if not parsers.is_forbidden(element)
        and any(word in parsers.control_label(element) for word in parsers.VIEW_PROCESS_WORDS)
    ]
    return candidates[0] if len(candidates) == 1 else None


def _identity(item):
    return item.get("tjNumber") or item.get("number")


def open_process(session, process_number):
    """``(item, process window page)`` of one of the account's processes; never a process outside its list.

    A CNJ number, or a TJ number without its "/00N", can name several recursos of the same case (an appeal and its
    embargos): every page is read first, and more than one row is refused with ``AmbiguousProcess`` listing their TJ
    numbers, before anything is opened. A row found on an earlier page is opened by walking the list again, so its
    control belongs to the page currently shown."""
    key = _key(process_number)
    found, last = [], None
    for entries, _, page, _ in process_pages(session):
        last = page
        found += [(item, row, page) for item, row in entries if _matches(item, key)]
    identities = list(dict.fromkeys(_identity(item) for item, _, _ in found))
    if len(identities) > 1:
        raise AmbiguousProcess(
            "this number matches several JPe processes; call again with one of these TJ numbers: "
            + ", ".join(identities)
        )
    if found:
        item, row, page = found[0]
        if page is not last:
            wanted = _identity(item)
            item, row, page = next(
                (entry, row, page)
                for entries, _, page, _ in process_pages(session)
                for entry, row in entries
                if _identity(entry) == wanted
            )
        control = _view_control(row)
        if control is None:
            raise NotRecognized("JPe Consulta row has no view-process control the connector recognizes")
        return item, client.click(session, page, control, kind="view_process")
    raise ProcessNotFound(
        "process not in the account's active processes in JPe Consulta (only processes the account represents are "
        "opened; archived ones are not listed there)"
    )


def _tab_contents(session, window, *, documents_only=False):
    """``{tab label: fragment html}`` of the process window, opening (display-only) the tabs not yet rendered."""
    contents = {}
    found = parsers.tabs(window.html)
    for label, (header, content) in found.items():
        if documents_only and label != parsers.DOCUMENT_TAB:
            continue
        if content is not None and parsers.text_of(content):
            contents[label] = str(content)
        elif header.get("onclick") and "A4J.AJAX.Submit" in header.get("onclick"):
            answer = client.click(session, window, header, kind="tab")
            # The answer re-renders the whole window (every tab's region): keep only this tab's content.
            _, own = parsers.tabs(answer.html).get(label, (None, None))
            contents[label] = str(own) if own is not None else answer.html
    if not found:
        contents[""] = window.html  # no tab structure: the whole window
    return contents


def _movements(fragment):
    result = []
    for headers, rows in parsers.tables(fragment):
        if not any(parsers.COLUMNS.get(header) == "date" for header in headers):
            continue
        if not any(parsers.COLUMNS.get(header) == "description" for header in headers):
            continue
        result.extend(parsers.keyed(values) for values, _ in rows)
    return result


def _documents(fragment):
    """``[(public entry, control or None)]`` of a documents grid; ids come from the control, else the position."""
    entries = []
    for headers, rows in parsers.tables(fragment):
        if not any(parsers.COLUMNS.get(header) == "name" for header in headers):
            continue
        for values, row in rows:
            item = parsers.keyed(values)
            controls = [
                element
                for element in parsers.row_controls(row)
                if not parsers.is_forbidden(element, ignore_text=True)
                and any(word in parsers.control_label(element) for word in parsers.DOWNLOAD_WORDS)
            ]
            entries.append((item, controls[0] if controls else None))
    ids = [next(iter(parsers.numeric_ids(control)), None) if control is not None else None for _, control in entries]
    if None in ids or len(set(ids)) != len(ids):
        ids = [str(position) for position in range(1, len(entries) + 1)]
    result = []
    for (item, control), identifier in zip(entries, ids, strict=True):
        item = {"documentId": identifier, **item, "readable": control is not None}
        result.append((item, control))
    return result


def load_process(session, process_number, *, documents_only=False):
    """``(data, documents with their controls, window page)`` of one of the account's processes."""
    item, window = open_process(session, process_number)
    contents = _tab_contents(session, window, documents_only=documents_only)
    details, parties, movements, documents = {}, [], [], []
    for label, fragment in contents.items():
        details.update(parsers.labelled_values(fragment))
        if label in (parsers.MOVEMENT_TAB, ""):
            movements.extend(_movements(fragment))
        if label in (parsers.DOCUMENT_TAB, ""):
            documents.extend(_documents(fragment))
        if label == parsers.PARTIES_TAB:
            for _, rows in parsers.tables(fragment):
                parties.extend(
                    {key: mask_cpf(value) for key, value in parsers.keyed(values).items()} for values, _ in rows
                )
    if not details and not movements and not documents:
        raise NotRecognized("JPe process window has no content the connector recognizes")
    data = {
        "number": item.get("number") or parsers.process_title(window.html) or item.get("tjNumber"),
        "tjNumber": item.get("tjNumber"),
        "summary": item,
        "details": details,
        "parties": parties,
        "movements": movements,
        "tabs": sorted(label for label in contents if label),
    }
    return data, documents, window


def get_process(session, process_number, include_documents=True):
    data, documents, _ = load_process(session, process_number)
    result = {key: value for key, value in data.items() if value not in (None, "", [], {})}
    result["movementCount"] = len(data["movements"])
    if include_documents:
        result["documentCount"] = len(documents)
        result["documents"] = [entry for entry, _ in documents]
    return result


# --- Documents --------------------------------------------------------------------------------------------------------


def file_format(content, content_type):
    if content.lstrip().startswith(b"%PDF-") or "pdf" in (content_type or "").lower():
        return "pdf"
    if "html" in (content_type or "").lower() or content.lstrip()[:15].lower().startswith((b"<html", b"<!doc")):
        return "html"
    return "other"


def _selected(documents, document_ids):
    by_id = {entry["documentId"]: (entry, control) for entry, control in documents}
    missing = [value for value in document_ids if value not in by_id]
    if missing:
        raise ValueError(f"unknown document id(s) for this process: {', '.join(missing)}")
    chosen = [by_id[value] for value in document_ids]
    unreadable = [entry["documentId"] for entry, control in chosen if control is None]
    if unreadable:
        raise NotRecognized(f"JPe shows no download control for document(s) {', '.join(unreadable)}")
    return chosen


def read_documents(session, process_number, document_ids):
    """``(number, documents, ciencia block)``: text of 1-5 documents of one of the account's processes."""
    validate_document_ids(document_ids)
    read = check_ciencia(session, process_number)
    data, documents, window = load_process(session, process_number, documents_only=True)
    results = []
    for entry, control in _selected(documents, document_ids):
        result = {"documentId": entry["documentId"], "name": entry.get("name")}
        results.append(result)
        content, content_type = client.fetch_file(session, window, control)
        if content is None:
            result["extractionStatus"] = content_type
            continue
        status, text = extract_document_text(content, content_type, data["number"] or "", allow_unnumbered=True)
        if status == "session_expired":
            raise client.JpeSessionExpired("JPe answered its login page instead of a document")
        result.update(
            {
                "extractionStatus": status,
                "format": file_format(content, content_type),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                **capped_text(text, MAX_TEXT_CHARACTERS),
            }
        )
    return data["number"], results, read


def download_document(session, process_number, document_id):
    validate_document_ids([document_id])
    read = check_ciencia(session, process_number)
    data, documents, window = load_process(session, process_number, documents_only=True)
    ((entry, control),) = _selected(documents, [document_id])
    result = {"documentId": entry["documentId"], "name": entry.get("name"), "ciencia": read}
    content, content_type = client.fetch_file(session, window, control)
    if content is None:
        return {**result, "saved": False, "reason": content_type}
    kind = file_format(content, content_type)
    status, _ = extract_document_text(content, content_type, data["number"] or "", allow_unnumbered=True)
    if status == "session_expired":
        raise client.JpeSessionExpired("JPe answered its login page instead of a document")
    result.update(
        {
            "format": kind,
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "extractionStatus": status,
        }
    )
    if status == "access_denied":
        return {**result, "saved": False}
    extension = {"pdf": "pdf", "html": "html"}.get(kind, "bin")
    result["savedAs"] = save_document(f"{digits(data['number'])}_{entry['documentId']}.{extension}", content)
    result["saved"] = True
    return result
