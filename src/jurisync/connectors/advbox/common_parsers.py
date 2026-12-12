"""Shared parsing primitives for ADVBOX payloads."""

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from zoneinfo import ZoneInfo

from jurisync.core import credentials
from jurisync.core.errors import PortalError
from jurisync.core.responses import iso

DEFAULT_BASE_URL = "https://app.advbox.com.br"


def parse_json(raw, what):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise PortalError(
            f"ADVBOX answered {what} with something other than JSON (the session may have expired)"
        ) from None


def base_url():
    """The ADVBOX address for this account: ADVBOX_BASE_URL (the office's own setting when hosted), else the default.

    Read on every call, not at import, so a hosted office never inherits another's (or the server's) address.
    """
    return credentials.env("ADVBOX_BASE_URL").strip() or DEFAULT_BASE_URL


def _group(pattern, text, index=1, flags=0):
    match = re.search(pattern, str(text or ""), flags)
    return match.group(index) if match else None


def decode_cell(value):
    text = re.sub(r"<br\s*/?>", "\n", str(value if value is not None else ""), flags=re.I)
    text = re.sub(r"<i\b[^>]*material-icons[^>]*>[\s\S]*?</i>", " ", text, flags=re.I)  # icon names, not text
    text = re.sub(r"<[^>]*>", " ", text)
    text = unescape(text)  # once: "&amp;lt;" is the text "&lt;", not "<"
    return re.sub(r"\s+", " ", text).strip()


OFFICE_TIMEZONE = ZoneInfo("America/Sao_Paulo")


def _brazilian_date(value):
    match = re.search(r"(\d{2})/(\d{2})/(\d{4})", str(value or ""))
    if not match:
        return None
    try:
        return date(int(match[3]), int(match[2]), int(match[1]))
    except ValueError:
        return None


def _cell(row, index):
    return row[index] if index < len(row) and row[index] is not None else ""


def _rows(payload, label):
    data = (payload or {}).get("data") or []
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, list):
        raise ValueError(f"ADVBOX {label} response did not contain an array")
    return data


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0


def normalize_table(payload, names):
    data = _rows(payload, "table")
    records = []
    for row in data:
        record: dict[str, str | list[str]] = {name: decode_cell(_cell(row, index)) for index, name in enumerate(names)}
        links = list(
            dict.fromkeys(
                match[1] for cell in row for match in re.finditer(r"""href=["']([^"']+)["']""", str(cell or ""), re.I)
            )
        )
        if links:
            record["links"] = links
            for key, pattern in (("customerId", r"customers/(\d+)/edit"), ("lawsuitId", r"lawsuits/(\d+)/edit")):
                found = next((m[1] for link in links if (m := re.search(pattern, link))), None)
                if found:
                    record[key] = found
        records.append(record)
    # The listing reports the page's row count as iTotalRecords, the page size as iTotalPage and the number of
    # matching rows as iTotalDisplayRecords.
    total = _number(payload.get("iTotalDisplayRecords", 0))
    size = _number(payload.get("iTotalPage", 0)) or len(records) or 1
    return {"total": total, "filteredTotal": total, "totalPages": -(-total // size) or 1, "records": records}


def decode_lines(html):
    """The text of an HTML fragment keeping its line breaks (``<br>`` and block ends), blank lines collapsed."""
    text = re.sub(r"\s+", " ", str(html or ""))  # the source's own line breaks are only white space in HTML
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", text, flags=re.I)
    text = re.sub(r"</t[dh]>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]*>", "", text)
    text = unescape(text)  # once: "&amp;lt;" is the text "&lt;", not "<"
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_create_response(response):
    payload = json.loads(response) if isinstance(response, str) else response
    post_id = ((payload or {}).get("kanban") or {}).get("add")
    if not post_id:
        raise ValueError("ADVBOX task creation returned no post ID")
    return {"postId": str(post_id), "created": payload.get("create") is True, "raw": payload}


def strict_date(value, label="date"):
    """``DD/MM/YYYY`` as a date; None for an empty value, ValueError for anything else."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%d/%m/%Y").date()
    except ValueError:
        raise ValueError(f"{label} must be a valid DD/MM/YYYY date") from None


def _attribute(tag, name):
    found = re.search(rf"""\b{re.escape(name)}=["']([^"']*)["']""", tag, re.I)
    return unescape(found[1]) if found else ""


def br_to_iso(value):
    """``DD/MM/YYYY`` (the app's date) as ISO; None when empty."""
    return iso(value) if str(value or "").strip() else None


def iso_to_br(value, label="date"):
    """An ISO ``YYYY-MM-DD`` argument as the app's ``DD/MM/YYYY``; an empty value stays empty."""
    if not value:
        return ""
    try:
        return date.fromisoformat(value).strftime("%d/%m/%Y")
    except ValueError:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date") from None


def money_value(text):
    """A money field of the app (``1.234,56``) as a number; None when empty or unreadable."""
    cleaned = str(text or "").strip().replace(".", "").replace(",", ".")
    try:
        return float(Decimal(cleaned)) if cleaned else None
    except InvalidOperation:
        return None


def money_text(value, label="amount"):
    """A positive amount (``250.5``, ``250,50``) as the app's text (``250,50``, thousands dot kept: ``1.250,50``)."""
    text = str(value if value is not None else "").strip()
    if not re.fullmatch(r"\d{1,12}(?:[.,]\d{1,2})?", text):
        raise ValueError(f"{label} must be a plain number with at most two decimals, e.g. 250.50")
    amount = Decimal(text.replace(",", "."))
    whole, cents = f"{amount:.2f}".split(".")
    return f"{int(whole):,}".replace(",", ".") + "," + cents


def unapplied_fields(overrides, pairs):
    """The form fields of ``overrides`` that a form read back (``pairs``) does not hold, compared ignoring case (ADVBOX
    stores customer text in capitals); fields the form does not echo (the script-filled country) are not judged."""
    values = {}
    for name, value in pairs:
        values[name] = value

    def same(found, wanted):
        found, wanted = str(found).strip(), str(wanted).strip()
        digits = re.sub(r"\D", "", wanted)
        return found.casefold() == wanted.casefold() or (
            bool(digits) and not re.search(r"[A-Za-z]", found + wanted) and re.sub(r"\D", "", found) == digits
        )

    return sorted(name for name, value in overrides.items() if name in values and not same(values[name], value))


def parse_created_url(response, pattern):
    """The id ADVBOX names in the ``url`` of a create answer (``lawsuits/<id>/edit``); ValueError when absent."""
    payload = json.loads(response) if isinstance(response, str) else response
    found = re.search(pattern, str((payload or {}).get("url") or "")) if isinstance(payload, dict) else None
    if not found:
        raise ValueError("ADVBOX did not name the created record in its answer")
    return found[1]
