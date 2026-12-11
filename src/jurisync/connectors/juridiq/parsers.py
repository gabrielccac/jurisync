"""Project Juridiq answers and fit pages to the MCP text budget."""

from typing import Any

from jurisync.core import responses
from jurisync.core.contracts import JuridiqRead, Truncated

USER_FIELDS = frozenset(["id", "name", "email", "role", "profile"])
PROFILE_FIELDS = frozenset(["id", "name"])
USER_RELATIONS = frozenset(
    [
        "user",
        "users",
        "userDetail",
        "owner",
        "responsible",
        "responsibles",
        "participants",
        "createdBy",
        "updatedBy",
        "activatedBy",
        "lawSuitOnResponsibles",
        "validators",
        "audienceParticipants",
    ]
)
SIGNATURE_FIELDS = frozenset(
    [
        "id",
        "documentName",
        "signName",
        "name",
        "status",
        "responsibleId",
        "responsible",
        "isPrivate",
        "updatedAt",
        "createdAt",
        "observation",
        "expireVigencyDate",
        "expireDate",
        "signatories",
        "history",
    ]
)
SIGNATORY_FIELDS = frozenset(["contactType", "signed", "hasLinkedPerson", "linkedPersonId", "linkedPersonName"])
HISTORY_FIELDS = frozenset(["id", "activity", "time", "type"])
PARTNER_FIELDS = frozenset(
    [
        "id",
        "name",
        "personType",
        "oabNumber",
        "oabState",
        "oabStatus",
        "practiceType",
        "city",
        "state",
        "status",
        "observation",
        "commissionType",
        "percentage",
        "fixedValue",
        "commissionPaid",
        "commissionTotal",
        "lawSuitCount",
        "createdAt",
        "updatedAt",
    ]
)
TRANSACTION_FIELDS = frozenset(
    [
        "id",
        "transactionId",
        "description",
        "type",
        "value",
        "partialValue",
        "interestValue",
        "date",
        "competenceDate",
        "paymentDate",
        "personId",
        "billId",
        "counterBillId",
        "categoryId",
        "lawSuitId",
        "partnerId",
        "partnerName",
        "isPaid",
        "isFixed",
        "isLocked",
        "isRetroactive",
        "installmentLabel",
        "installmentNumber",
        "totalInstallments",
        "schedulingId",
        "annotations",
        "billName",
        "categoryName",
        "personName",
        "lawSuitProcessNumber",
        "thirdPartyKind",
        "excludeFromDre",
        "allocations",
    ]
)


def select(record: Any, fields: frozenset[str]) -> Any:
    return {key: item for key, item in record.items() if key in fields} if isinstance(record, dict) else record


def fields(value: Any, names: str, **children: Any) -> Any:
    """Project named scalar fields and explicitly shaped children in app responses."""
    if isinstance(value, list):
        return [fields(row, names, **children) for row in value if isinstance(row, dict)]
    if not isinstance(value, dict):
        return None
    result = {key: value[key] for key in names.split() if key in value and scalar(value[key])}
    result.update({key: parse(value[key]) for key, parse in children.items() if key in value})
    return result


def scalar(value: Any) -> bool:
    return value is None or type(value) in (str, bool, int, float)


def numbers(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: item for key, item in value.items() if type(item) in (int, float)}
    return {}


def scalars(value: Any) -> list[Any]:
    return [item for item in value if scalar(item)] if isinstance(value, list) else []


def project(value: Any, *, user: bool = False) -> Any:
    """Protect sensitive fields in nested records as well as direct reads."""
    if isinstance(value, list):
        return [project(item, user=user) for item in value]
    if not isinstance(value, dict):
        return value
    user = user or any(key in value for key in ("ctpsNumber", "profile", "salary", "oabNumber", "firstLogin"))
    projected = {}
    for key, item in value.items():
        normalized = key.replace("_", "").casefold()
        if normalized in {"govpassword", "salary", "ctps", "ctpsnumber", "referraltoken", "forsharewhatsapp"}:
            continue
        if user and normalized in {"document", "cpf", "rg"}:
            continue
        if key == "profile":
            projected[key] = select(item, PROFILE_FIELDS)
        elif key == "annotation" and isinstance(item, dict) and isinstance(item.get("text"), str):
            projected[key] = item["text"]
        elif key == "signatories" and isinstance(item, list):
            projected[key] = [select(row, SIGNATORY_FIELDS) for row in item if isinstance(row, dict)]
        else:
            projected[key] = project(item, user=key in USER_RELATIONS)
    return projected


def signature(value: Any) -> Any:
    record = select(value, SIGNATURE_FIELDS)
    if isinstance(record, dict) and isinstance(record.get("history"), list):
        record["history"] = [select(row, HISTORY_FIELDS) for row in record["history"]]
    return project(record)


def text_window(value: object, offset: int) -> JuridiqRead:
    raw = responses.compact(value)
    if offset > len(raw):
        raise ValueError("textOffset is beyond the answer. Refresh the first slice.")
    # JSON string escaping occupies at most six characters per character.
    limit = (responses.BUDGET - responses.MARGIN) // 6
    end = min(len(raw), offset + limit)
    more = {"textOffset": end} if end < len(raw) else None
    truncated: Truncated = {"shown": end - offset, "total": len(raw)}
    if more:
        truncated["nextOffset"] = end
    return {
        "text": raw[offset:end],
        "next": more,
        "truncated": truncated,
    }


def bounded(value: dict[str, Any]) -> dict[str, Any]:
    """Keep the existing tool shapes for small answers and mark cuts explicitly."""
    value = project(value)
    if len(responses.compact(value)) <= responses.BUDGET:
        return value
    chunk = text_window(value, 0)
    if "truncated" in chunk:
        chunk["truncated"].pop("nextOffset", None)
    return {
        **chunk,
        "next": None,
        "note": "Partial JSON. Use a narrower filter, a smaller page, or read the individual record.",
    }


def read_result(
    value: Any,
    *,
    list_key: str | None,
    page: int,
    limit: int,
    offset: int,
    text_offset: int,
    pagination: str,
) -> JuridiqRead:
    if isinstance(value, list):
        rows, metadata = value, {}
    elif list_key and isinstance(value, dict) and isinstance(value.get(list_key), list):
        rows = value[list_key]
        metadata = {key: item for key, item in value.items() if key != list_key}
    else:
        detail: JuridiqRead = {"result": value, "next": None}
        return (
            text_window(value, text_offset)
            if text_offset or len(responses.compact(detail)) > responses.BUDGET
            else detail
        )

    total = metadata.get("totalResults")
    if type(total) is not int:
        total = len(rows) if pagination == "local" else None
    next_page: dict[str, object] | None = None
    if pagination == "page":
        pages = metadata.get("totalPages")
        if page < pages if type(pages) is int else len(rows) >= limit:
            next_page = {"page": page + 1, "offset": 0, "textOffset": 0}
    elif pagination == "cursor" and metadata.get("nextCursor"):
        next_page = {"cursor": metadata["nextCursor"], "offset": 0, "textOffset": 0}

    window = rows[offset:]
    if pagination == "local":
        window = window[:limit]
    shown = responses.slice_budget(window, reserve=len(responses.compact(metadata)))
    end = offset + len(shown)
    more = {"offset": end, "textOffset": 0} if end < len(rows) else next_page
    result: JuridiqRead = {
        "result": shown,
        "returned": len(shown),
        "total": total,
        "next": more,
        "metadata": metadata,
    }
    if text_offset or len(responses.compact(result)) > responses.BUDGET:
        # A single row or its metadata can exceed the budget. Finish that slice before advancing.
        chunk = text_window(result, text_offset)
        if chunk.get("next") is None:
            chunk["next"] = more
        return chunk
    return result
