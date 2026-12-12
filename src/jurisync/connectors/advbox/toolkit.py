"""What every ADVBOX tool module shares: the argument types, the write gate and the answer-size helpers.

``server.py`` and the ``tools_*`` modules import from here (never from each other), so a tool module can register its
tools on the server without importing it.
"""

import datetime
from typing import Annotated

from pydantic import Field

from jurisync.connectors.advbox.session import require_writes
from jurisync.core import responses
from jurisync.core.mcp import tool_errors

Id = Annotated[str, Field(pattern=r"^[0-9]+$")]
Page = Annotated[int, Field(ge=1)]
PageSize = Annotated[int, Field(ge=1, le=100)]
Search = Annotated[str, Field(max_length=255, description="Empty = no filter.")]
OptionalDate = Annotated[
    str,
    Field(
        pattern=r"^(\d{4}-\d{2}-\d{2})?$",
    ),
]
Date = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Hour = Annotated[str, Field(pattern=r"^(\d{2}:\d{2})?$")]
UserIds = Annotated[
    list[Annotated[int, Field(gt=0)]],
    Field(
        min_length=1,
        max_length=20,
    ),
]
FilterUserIds = Annotated[
    list[Annotated[int, Field(gt=0)]] | None,
    Field(
        max_length=100,
        description="User IDs (advbox_list_members), JSON list; omit for everyone.",
    ),
]


ExpectComments = Annotated[
    str,
    Field(
        max_length=255,
        description="Text the current comment must contain, else refused.",
    ),
]
DryRun = Annotated[bool, Field(description="Change nothing; return the task. Use first.")]
WriteDryRun = Annotated[bool, Field(description="Validate and show what would be sent; send nothing. Use first.")]
Ids = Annotated[list[Annotated[int, Field(gt=0)]], Field(max_length=20)]
Offset = Annotated[int, Field(ge=0, description="Items to skip; pass the offset of `next` to read more.")]
Money = Annotated[str, Field(pattern=r"^\d{1,12}([.,]\d{1,2})?$", description="Plain number, e.g. '250.50'.")]
MaxText = Annotated[int, Field(ge=1, le=20000, description="Max chars of each text.")]
StageId = Annotated[
    str,
    Field(
        pattern=r"^\d+$",
        description="Stage id (Fase) from advbox_list_task_filters stages, e.g. '3'.",
    ),
]
SubStageId = Annotated[
    str,
    Field(
        pattern=r"^\d*$",
        description="Sub-stage (Etapa) from a dryRun's subStageOptions. Empty: first of a new stage, else current.",
    ),
]


def advbox_date(value):
    """An ISO ``YYYY-MM-DD`` parameter as ADVBOX takes it (``DD/MM/YYYY``); empty and None pass through."""
    return datetime.date.fromisoformat(value).strftime("%d/%m/%Y") if value else value


def call(handler):
    with tool_errors("ADVBOX"):
        return handler()


def write(handler, dry_run=False):
    """Check the write grant before a mutation. A dry run only reads."""
    with tool_errors("ADVBOX"):
        if not dry_run:
            require_writes()
        return handler()


def _slim(schema):
    """The tool schema of a fields model without what every optional field repeats (null variant, default, title)."""
    for field in schema.get("properties", {}).values():
        for variant in field.pop("anyOf", []):
            if variant.get("type") != "null":
                field.update(variant)
        field.pop("default", None)
        field.pop("title", None)
    schema.pop("title", None)


def _within_budget(records, *, reserve=0):
    """``records`` cut to fit the answer budget (the rows' ``links`` are dropped first); ``(shown, cut)``."""
    if reserve + len(responses.compact(records)) <= responses.BUDGET - responses.MARGIN:
        return records, False
    slim = [{key: value for key, value in record.items() if key != "links"} for record in records]
    shown = responses.slice_budget(slim, reserve=reserve)
    return shown, len(shown) < len(records)


def _sliced(items, *, key, offset, limit, **extra):
    """A list read in full and paged here (``offset``/``limit``) within the answer budget, as the list envelope."""
    window = items[offset : offset + limit]
    shown = responses.slice_budget(window)
    end = offset + len(shown)
    more = {"offset": end} if end < len(items) else None
    return {"success": True, **responses.listing(shown, key=key, total=len(items), more=more, **extra)}


def _cut_note(shown, rows):
    """What a list says when the answer budget cut it short (``next`` cannot resume a cut page)."""
    if len(shown) == len(rows):
        return {}
    return {
        "truncated": {"shown": len(shown), "total": len(rows)},
        "note": f"The answer was cut to fit: {len(shown)} of {len(rows)} rows; ask for a smaller pageSize.",
    }


def _cut(text, limit):
    """``text`` cut to ``limit`` characters (0 = whole)."""
    return text[:limit] + "…" if limit and len(text) > limit else text
