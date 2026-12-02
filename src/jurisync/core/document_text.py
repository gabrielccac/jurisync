"""Small, portal-neutral document body extractor."""

import logging
from io import BytesIO

from bs4 import BeautifulSoup

from jurisync.core import ocr
from jurisync.core.transcription import transcribe_bytes

log = logging.getLogger(__name__)

MAX_EXTRACTED_CHARACTERS = 1_000_000


def _html_status(body):
    lowered = body.decode("iso-8859-1", "ignore").casefold()
    if any(
        token in lowered
        for token in (
            "acesso negado",
            "access denied",
            "sem acesso ao documento",
            "código de segurança inválido",
            "codigo de seguranca invalido",
            "não autorizado",
            "nao autorizado",
            "documento sigiloso",
        )
    ):
        return "access_denied"
    try:
        soup = BeautifulSoup(body, "html.parser")
        title = soup.title.get_text(" ", strip=True).casefold() if soup.title else ""
        if soup.select_one("input[type=password], form[action*='login']") or any(
            token in title for token in ("login", "entrar", "sessão expirada", "sessao expirada")
        ):
            return "session_expired"
    except Exception as error:  # noqa: BLE001 - a failed probe leaves the HTML status undetermined
        log.debug("HTML login-page detection failed (%s)", type(error).__name__)
    return None


UNNUMBERED_MIN_CHARACTERS = 80
NOT_A_DOCUMENT_MARKERS = (
    "não é válido ou não existe",
    "nao e valido ou nao existe",
    "indisponível",
    "indisponivel",
    "pjeoffice",
    "sessão expirada",
    "sessao expirada",
    "acesso negado",
    "protegido por sigilo",
)


def _has_not_a_document_marker(text):
    lowered = text.casefold()
    return any(marker in lowered for marker in NOT_A_DOCUMENT_MARKERS)


def _looks_like_document(text):
    return len(text) >= UNNUMBERED_MIN_CHARACTERS and not _has_not_a_document_marker(text)


def _pdf_has_images(reader):
    for page in reader.pages:
        try:
            resources = page.get("/Resources") or {}
            xobjects = resources.get("/XObject") or {}
            for value in xobjects.values():
                if value.get_object().get("/Subtype") == "/Image":
                    return True
        except Exception as error:  # noqa: BLE001 - broken page resources need not stop scanning other pages
            log.debug("PDF page image detection failed (%s)", type(error).__name__)
            continue
    return False


def _without_lone_surrogates(text):
    """pypdf can return half of an emoji (a lone surrogate, e.g. ``\\ud83d``), which no JSON response can carry:
    rejoin split pairs and replace what is left with U+FFFD."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _ocr(content, page_count):
    """A scanned PDF (images, no text layer) read by the optional local OCR: ``extracted_ocr``, or
    ``extracted_ocr_partial`` when its page or time limit left pages unread; ``ocr_needed`` when OCR is unavailable
    or finds nothing."""
    found = ocr.ocr_pdf(content, page_count)
    if found is None:
        return "ocr_needed", ""
    text, complete = found
    text = _without_lone_surrogates(" ".join(text.split())[:MAX_EXTRACTED_CHARACTERS])
    if not text:
        return "ocr_needed", ""
    return ("extracted_ocr" if complete else "extracted_ocr_partial"), text


def extract_document_text(
    content: bytes, content_type: str | None = "", process_number: str = "", *, allow_unnumbered: bool = False
) -> tuple[str, str]:
    """Return ``(status, text)`` without treating portal/error pages as evidence.

    HTML that does not print the process number is normally rejected as an unknown page. With
    ``allow_unnumbered`` (for callers that already fetched the document by a process-bound ID), a
    substantial page without error or login markers is returned as ``extracted_unnumbered``; a short one,
    also without markers, as ``short_html`` (text included, not vouched for). A scanned PDF is read by the local
    OCR when it is installed (``extracted_ocr``/``extracted_ocr_partial``), else reported as ``ocr_needed``.
    """
    if not content or not content.strip():
        return "empty", ""
    content_type = content_type or ""
    if content_type.casefold().startswith("audio/") or content.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3")):
        return transcribe_bytes(content)
    looks_html = content.lstrip().lower().startswith((b"<html", b"<!doctype html"))
    is_pdf = content.lstrip().startswith(b"%PDF-") or ("pdf" in content_type.casefold() and not looks_html)
    if is_pdf:
        try:
            from pypdf import PdfReader
        except ImportError:
            return "pdf_extractor_unavailable", ""
        try:
            reader = PdfReader(BytesIO(content))
            if reader.is_encrypted:
                try:
                    if not reader.decrypt(""):
                        return "encrypted_pdf", ""
                except Exception:  # noqa: BLE001 - pypdf raises many types for a bad password
                    return "encrypted_pdf", ""
            pages = []
            size = 0
            for page in reader.pages:
                value = page.extract_text() or ""
                pages.append(value)
                size += len(value)
                if size >= MAX_EXTRACTED_CHARACTERS:
                    break
            text = _without_lone_surrogates(" ".join(" ".join(pages).split())[:MAX_EXTRACTED_CHARACTERS])
            if text:
                return "extracted", text
            return _ocr(content, len(reader.pages)) if _pdf_has_images(reader) else ("empty", "")
        except Exception:  # noqa: BLE001 - pypdf raises many types for a broken PDF; the status says so
            return "pdf_parse_error", ""
    if "html" not in content_type.casefold() and not looks_html:
        return "unsupported_content", ""
    status = _html_status(content)
    if status:
        return status, ""
    soup = BeautifulSoup(content, "html.parser")
    for node in soup.select("script, style, head, iframe, object, embed, [hidden], [aria-hidden='true']"):
        node.decompose()
    text = " ".join(soup.get_text(" ", strip=True).split())[:MAX_EXTRACTED_CHARACTERS]
    if not text:
        return "empty", ""
    if process_number:
        digits = "".join(ch for ch in process_number if ch.isdigit())
        haystack = "".join(ch for ch in text if ch.isdigit())
        if digits not in haystack:
            if allow_unnumbered and _looks_like_document(text):
                return "extracted_unnumbered", text
            if allow_unnumbered and not _has_not_a_document_marker(text):
                # A cover or placeholder page ("PETIÇÃO INICIAL E DOCUMENTOS ANEXADOS."): too short to vouch for,
                # but its text is what the portal served, so the reader sees it and decides.
                return "short_html", text
            return "unrecognized_html", ""
    return "extracted", text
