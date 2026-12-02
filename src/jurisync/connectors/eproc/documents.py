"""Bounded, same-session reads of known eproc documents."""

import hashlib
import html
import logging
import re
from typing import cast
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.eproc.client import send
from jurisync.core.document_text import extract_document_text
from jurisync.core.documents import MAX_DOCUMENT_BYTES, read_limited, validate_document_ids
from jurisync.core.documents_dir import save_document
from jurisync.core.html_pdf import html_to_pdf
from jurisync.core.http import REDIRECTS, UnsafeUrlError, require_url

log = logging.getLogger(__name__)


def _read_response(response):
    if not hasattr(response, "iter_content"):
        content = getattr(response, "content", b"")
        return (content, None) if len(content) <= MAX_DOCUMENT_BYTES else (None, "too_large")
    content = read_limited(response, MAX_DOCUMENT_BYTES)
    return (content, None) if content is not None else (None, "too_large")


def _validate_url(url, action, document_id=None, *, portal):
    config = portals.eproc(portal)
    try:
        require_url(
            url, hosts={config.host}, path=f"{config.root}controlador.php", label="eproc document", allow_fragment=False
        )
    except UnsafeUrlError:
        raise ValueError("Document route is outside the supported read surface") from None
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    if query.get("acao") != [action] or (document_id is not None and query.get("doc") != [document_id]):
        raise ValueError("Document route is outside the supported read surface")
    return query


def _wrapper_implementation(wrapper, wrapper_url):
    soup = BeautifulSoup(wrapper, "html.parser")
    iframe = soup.select_one("#conteudoIframe[src]")
    if iframe:
        return urljoin(wrapper_url, html.unescape(cast(str, iframe["src"])))
    match = re.search(
        r"(?:https?://[^\"'\s]+)?controlador\.php\?acao=acessar_documento_implementacao[^\"'\s<]+",
        html.unescape(wrapper.decode("iso-8859-1", "ignore")),
    )
    return urljoin(wrapper_url, match.group(0)) if match else None


def _inventory(process):
    documents = list(process.get("documents") or process.get("documentInventory") or [])
    for event in process.get("events", []):
        documents.extend(event.get("documents", []))
    known = {}
    for document in documents:
        identifier = document.get("id")
        if identifier is None:
            continue
        if identifier in known:
            if not _same_location(known[identifier].get("url"), document.get("url")):
                raise ValueError("Conflicting document locations for an ID")
            continue  # the first link wins
        known[identifier] = document
    return known


# A document attached to one event and cited by a later one is linked from both rows; the two links differ only in
# the event that shows it and that link's hash (TJSC, 19/11/2026).
PER_EVENT_PARAMS = {"evento", "hash"}


def _same_location(first, second):
    """Whether two links open the same document: same address, differing at most in the per-event parameters."""
    if first == second:
        return True
    if not isinstance(first, str) or not isinstance(second, str):
        return False
    parts = urlsplit(first), urlsplit(second)
    if parts[0]._replace(query="") != parts[1]._replace(query=""):
        return False
    queries = [
        {
            key: value
            for key, value in parse_qs(part.query, keep_blank_values=True).items()
            if key not in PER_EVENT_PARAMS
        }
        for part in parts
    ]
    return queries[0] == queries[1]


def _item(document):
    return {
        "id": document["id"],
        "title": document.get("title") or document.get("name", ""),
        "status": None,
        "content_type": "",
        "format": "",
        "bytes": 0,
        "extractionStatus": "request_failed",
        "text": "",
    }


def read_selected_documents(process, document_ids, *, session, portal, save=False, ciencia_checked=False):
    """Read 1-5 IDs already present in the freshly parsed process inventory.

    Opening the document of a pending intimação may register its ciência, so the caller must have read the pending
    queues to tell the user (``process.fetch_process`` does) and say so with ``ciencia_checked``; without it nothing is
    opened.
    """
    if ciencia_checked is not True:
        raise ValueError("eproc documents are opened only after the ciência check; read them through fetch_process")
    portal = portals.eproc(portal).key
    if process.get("success") is False:
        raise ValueError("A successful eproc process result is required")
    base_url = portals.eproc(portal).base_url
    number = process.get("number") or process.get("processNumber") or ""
    if not isinstance(number, str):
        raise ValueError("The process number is required")
    validate_document_ids(document_ids)
    known = _inventory(process)
    selected = []
    for identifier in document_ids:
        document = known.get(identifier)
        if not document:
            raise ValueError("Selected document ID is not in this process")
        url = document.get("url") or document.get("download_url")
        if not isinstance(url, str):
            raise ValueError("Selected document has no download location")
        _validate_url(urljoin(base_url, url), "acessar_documento", identifier, portal=portal)
        selected.append((document, urljoin(base_url, url)))

    def read(url, headers, result, replies):
        """``(reply, body)`` of one document page; body is None once ``result`` says why the read stopped."""
        reply = send(session, "GET", url, portal=portal, headers=headers, stream=True)
        replies.insert(0, reply)  # closed by the caller, the latest first
        result["status"] = reply.status_code
        if reply.status_code in REDIRECTS:
            result["extractionStatus"] = "redirected"
            return reply, None
        if reply.status_code != 200:
            result["extractionStatus"] = "http_error"
            return reply, None
        body, limit_status = _read_response(reply)
        if limit_status:
            result["extractionStatus"] = limit_status
        return reply, body

    results = []
    for document, wrapper_url in selected:
        result = _item(document)
        replies = []
        try:
            _, wrapper = read(wrapper_url, {"Accept": "text/html,*/*"}, result, replies)
            if wrapper is None:
                results.append(result)
                continue
            denial, _ = extract_document_text(wrapper, "text/html")
            if denial not in ("extracted", "empty", "unrecognized_html"):
                result["extractionStatus"] = denial
                results.append(result)
                continue
            implementation_url = _wrapper_implementation(wrapper, wrapper_url)
            if not implementation_url:
                result["extractionStatus"] = "wrapper_invalid"
                results.append(result)
                continue
            _validate_url(implementation_url, "acessar_documento_implementacao", document["id"], portal=portal)
            headers = {"Accept": "application/pdf,text/html,*/*", "Referer": wrapper_url}
            implementation_response, body = read(implementation_url, headers, result, replies)
            if body is None:
                results.append(result)
                continue
            result["content_type"] = implementation_response.headers.get("Content-Type", "")
            result["format"] = (
                "pdf" if body.lstrip().startswith(b"%PDF-") or "pdf" in result["content_type"].lower() else "html"
            )
            result["bytes"] = len(body)
            result["sha256"] = hashlib.sha256(body).hexdigest()
            result["extractionStatus"], result["text"] = extract_document_text(body, result["content_type"], number)
            # A scanned PDF has no text layer but is still the original the user asked to keep.
            scanned = result["format"] == "pdf" and result["extractionStatus"] in ("ocr_needed", "empty")
            if save and (result["extractionStatus"].startswith("extracted") or scanned):
                result["savedAs"] = _save(number, document["id"], body, result)
        except ValueError:
            raise
        except Exception:  # noqa: BLE001 - one unreadable document must not hide the others
            result["extractionStatus"] = "request_failed"
        finally:
            for reply in replies:
                try:
                    reply.close()
                except Exception as error:  # noqa: BLE001 - closing a reply must not lose the result
                    log.debug("Eproc document response could not be closed (%s)", type(error).__name__)
        results.append(result)
    return results


def _save(number, doc_id, body, result):
    """Store the original in the shared documents folder; HTML acts become PDFs so they attach."""
    digits = "".join(ch for ch in str(number) if ch.isdigit())
    if result["format"] == "pdf":
        return save_document(f"{digits}_{doc_id}.pdf", body)
    pdf = html_to_pdf(body, result.get("content_type", ""))
    if pdf is not None:
        result["savedFormat"] = "pdf (rendered from html)"
        return save_document(f"{digits}_{doc_id}.pdf", pdf)
    result["savedFormat"] = "html"
    return save_document(f"{digits}_{doc_id}.html", body)
