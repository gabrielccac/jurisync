"""One shape for tool answers: a size budget per call, texts that say how to read the rest, and compact JSON.

An answer stays within ``BUDGET`` characters (about 15k tokens, well under the 25k-token cut of Claude Code), of which
document texts take at most ``TEXT_BUDGET``. A list carries ``returned``, ``total`` (when known) and
``next`` (the arguments that read more, or None); a cut text carries ``truncated`` with the offset to continue from.
Dates go out as ISO 8601 and an empty value as None (``iso``).
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence, Sized
from datetime import datetime
from typing import Any, NotRequired, TypedDict, overload

from jurisync.core.contracts import Truncated

BUDGET = 60_000
MARGIN = 5_000  # room left in BUDGET for the envelope around a cut list
TEXT_BUDGET = 50_000
# In a tool description: the short form. The full rule is said once, in the server instructions (core/guide.py).
ENVELOPE = "Paged: returned, total, next (the arguments that read more; null at the end)."
ENVELOPE_RULE = (
    "Lists: returned counts the items given, total counts all matching items (null when unknown) and next the "
    "arguments to replace in the same call, keeping every other argument as it was, to "
    "read more (null when the tool can read no more); the new call reads again from the first page."
)
DATES = "Dates are ISO."
DATES_RULE = (
    "Dates: ISO in answers and arguments (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, with fractional seconds when supplied), "
    "never DD/MM/AAAA; an empty one is null."
)
BR_DATE = re.compile(r"(\d{2})/(\d{2})/(\d{4})(?: (\d{2}):(\d{2})(?::(\d{2}))?)?")


def compact(value: object) -> str:
    """The answer's text copy: the same JSON as the structured content, without indentation."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def listing(
    items: Sized,
    *,
    key: str = "items",
    total: int | None = None,
    more: Mapping[str, object] | int | None = None,
    **extra: object,
) -> dict[str, Any]:
    """The common list envelope: ``{key: items, returned, total, next, ...extra}``.

    ``total`` counts all matching items, or None when unknown. ``more`` is the arguments to replace in
    the same call, every other argument kept, to read the rest (``{"maxPages": 10}``), or None when nothing is left.
    """
    return {key: items, "returned": len(items), "total": total, "next": more, **extra}


def more_pages(groups: Iterable[Mapping[str, Any]], max_pages: int, limit: int) -> dict[str, int] | None:
    """``{"maxPages": n}`` when a group read short of its pages has more than ``max_pages`` and a larger value, up to
    ``limit``, reaches them (``pages``: the pages the portal's count needs); None otherwise."""
    wanted = max((group.get("pages") or 0 for group in groups if not group.get("complete")), default=0)
    if wanted <= max_pages or max_pages >= limit:
        return None
    return {"maxPages": min(wanted, limit)}


def slice_budget[T](items: Sequence[T], *, offset: int = 0, reserve: int = 0, budget: int = BUDGET) -> list[T]:
    """The items of ``items[offset:]`` whose JSON fits the answer budget next to ``reserve`` characters already used
    (the rest of the answer), leaving ``MARGIN`` of ``budget`` for the envelope; at least one, so an offset in next always moves on."""
    shown, size = [], reserve
    for item in items[offset:]:
        size += len(compact(item)) + 1
        if shown and size > budget - MARGIN:
            break
        shown.append(item)
    return shown


def iso(value: object) -> str | None:
    """A portal date as ISO 8601: ``DD/MM/AAAA`` -> ``AAAA-MM-DD``, with time -> ``AAAA-MM-DDTHH:MM:SS``; empty -> None.

    Text already in ISO, in a shape this does not know, or naming a day or time that does not exist (31/02, 24:61) is
    returned as is (trimmed), so nothing the portal showed is lost.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return None
    match = BR_DATE.fullmatch(text)
    if not match:
        return text
    day, month, year, hour, minute, second = match.groups()
    try:
        moment = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
    except ValueError:
        return text
    return moment.date().isoformat() if hour is None else moment.isoformat()


def dated(item: dict[str, Any], *keys: str) -> dict[str, Any]:
    """e-SAJ's date format, with the original portal text alongside the ISO date when it changes."""
    for key in keys:
        if key not in item:
            continue
        value, converted = item[key], iso(item[key])
        if converted != value and value not in (None, ""):
            item[f"{key}Text"] = value
        item[key] = converted
    return item


def iso_dates(item: dict[str, Any], *keys: str) -> dict[str, Any]:
    """Convert the dates already present in the item to ISO."""
    for key in keys:
        if key in item:
            item[key] = iso(item[key])
    return item


SNAKE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")


@overload
def camel(value: dict[str, Any]) -> dict[str, Any]: ...


@overload
def camel(value: list[Any]) -> list[Any]: ...


@overload
def camel(value: object) -> Any: ...


def camel(value: Any) -> Any:
    """Rename snake_case keys recursively. An existing camelCase key wins."""
    if isinstance(value, list):
        for item in value:
            camel(item)
        return value
    if not isinstance(value, dict):
        return value
    renamed = {}
    for key, item in value.items():
        camel(item)
        if SNAKE.fullmatch(key):
            renamed.setdefault(re.sub(r"_([a-z0-9])", lambda found: found[1].upper(), key), item)
        else:
            renamed[key] = item
    value.clear()
    value.update(renamed)
    return value


def _shares(wanted, budget):
    """Split ``budget`` among texts wanting ``wanted`` characters: short ones keep all, long ones share the rest."""
    shares, left = [0] * len(wanted), budget
    order = sorted(range(len(wanted)), key=wanted.__getitem__)
    for position, index in enumerate(order):
        shares[index] = min(wanted[index], left // (len(order) - position))
        left -= shares[index]
    return shares


def document_response(
    number: str, documents: list[dict[str, Any]], ciencia: Mapping[str, Any], *, notice: str
) -> dict[str, Any]:
    return {
        "success": True,
        "number": number,
        "documents": documents,
        **fitted(documents),
        "ciencia": ciencia,
        "notice": notice,
    }


def fitted(documents: Sequence[dict[str, Any]]) -> dict[str, str]:
    """fit_texts for a tool without an offset. A document read by itself keeps the connector's own cap, so the note's
    advice (fewer documents per call) reaches the whole text; several share TEXT_BUDGET."""
    if len(documents) == 1:
        return {}
    if fit_texts(documents, resumable=False):
        return {"note": "Texts were cut to fit the answer: read fewer documents per call to see more of each one."}
    return {}


class _CappedText(TypedDict):
    text: str
    truncated: NotRequired[Truncated]


def capped_text(text: str, limit: int) -> _CappedText:
    """Text capped by a connector without an offset."""
    result: _CappedText = {"text": text[:limit]}
    if len(text) > limit:
        result["truncated"] = {"shown": limit, "total": len(text)}
    return result


def fit_texts(
    reads: Sequence[dict[str, Any]],
    *,
    offset: int = 0,
    limit: int | None = None,
    budget: int = TEXT_BUDGET,
    resumable: bool = True,
) -> bool:
    """Cut the ``text`` of each read (dict) from ``offset`` so all fit ``budget`` together, each at most ``limit``.

    A cut text gets ``truncated: {shown, total, nextOffset}`` (``nextOffset`` only when the tool takes an offset)
    and keeps the original total if a connector already capped it. Returns whether this call cut any text.
    """
    texts = [read.get("text") or "" for read in reads]
    wanted = [len(text[offset:]) if limit is None else min(len(text[offset:]), limit) for text in texts]
    cut_any = False
    for read, text, share in zip(reads, texts, _shares(wanted, budget), strict=True):
        if "text" not in read:
            continue
        read["text"] = text[offset : offset + share]
        cut = offset + share < len(text)
        if cut:
            total = read.get("truncated", {}).get("total", len(text))
            read["truncated"] = {"shown": share, "total": total}
            if resumable:
                read["truncated"]["nextOffset"] = offset + share
        cut_any = cut_any or cut
    return cut_any
