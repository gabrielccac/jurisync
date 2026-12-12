"""ADVBOX customer forms and linked lawsuits."""

import re
from datetime import date

from jurisync.connectors.advbox.common_parsers import br_to_iso, decode_cell, iso_to_br
from jurisync.connectors.advbox.form_parsers import _selected, _values, build_form_body, parse_form

# -- customers ----------------------------------------------------------------------------------------------------

# The tool's field name -> the customer form's field.
CUSTOMER_FIELDS = {
    "name": "name",
    "identification": "identification",
    "personType": "type",
    "originId": "customers_origins_id",
    "country": "country",
    "document": "document",
    "birthdate": "birthdate",
    "maritalStatusId": "maritalstatus_id",
    "occupation": "occupation",
    "gender": "gender",
    "nationality": "nationality",
    "cellphone": "cellphone",
    "phone": "phone",
    "email": "email",
    "postalCode": "postalcode",
    "state": "state",
    "city": "city",
    "street": "street",
    "region": "region",
    "pis": "number_pis",
    "ctps": "number_ctps",
    "cid": "number_cid",
    "mother": "mother",
    "notes": "notes",
}
CUSTOMER_LIMITS = {
    "name": 120,
    "document": 40,
    "occupation": 100,
    "nationality": 100,
    "email": 80,
    "state": 60,
    "city": 60,
    "street": 255,
    "region": 60,
    "pis": 14,
    "ctps": 40,
    "cid": 20,
    "mother": 120,
    "country": 60,
}
PERSON_TYPES = {"1": "fisica", "2": "juridica"}


def parse_customer_form(html):
    """The customer form (``GET /customers/<id>/edit`` or ``/customers/create``, class ``customer-data``): the
    fields the screen would save and the customer as plain values."""
    form = parse_form(html, "customer-data")
    values = _values(form)
    found = re.search(r"/customers/(\d+)$", form["action"])
    origin_id, origin = _selected(form, "customers_origins_id")
    marital_id, marital = _selected(form, "maritalstatus_id")
    registered = re.search(r"Cadastrado em\s+(\d{2}/\d{2}/\d{4})(?:\s+(\d{2}:\d{2}))?", str(html))
    country = values.get("country") or (form["selects"].get("country") or {}).get("default") or ""
    registered_at = None
    if registered:
        registered_at = br_to_iso(f"{registered[1]} {registered[2]}" if registered[2] else registered[1])

    def text(name):
        return values.get(name) or None

    representative = {
        "name": text("rep_name"),
        "identification": text("rep_identification"),
        "document": text("rep_document"),
        "birthdate": br_to_iso(values.get("rep_birthdate")),
    }
    return {
        "customerId": found[1] if found else None,
        "pairs": form["pairs"],
        "country": country,
        "origins": [
            {"id": str(option["value"]), "name": option["text"]}
            for option in (form["selects"].get("customers_origins_id") or {}).get("options", [])
            if option["value"]
        ],
        "customer": {
            "name": text("name"),
            "identification": text("identification"),
            "personType": PERSON_TYPES.get(values.get("type", "")),
            "originId": origin_id or None,
            "origin": origin or None,
            "country": country or None,
            "document": text("document"),
            "birthdate": br_to_iso(values.get("birthdate")),
            "maritalStatusId": marital_id or None,
            "maritalStatus": marital or None,
            "occupation": text("occupation"),
            "gender": text("gender"),
            "nationality": text("nationality"),
            "cellphone": text("cellphone"),
            "phone": text("phone"),
            "email": text("email"),
            "postalCode": text("postalcode"),
            "state": text("state"),
            "city": text("city"),
            "street": text("street"),
            "region": text("region"),
            "pis": text("number_pis"),
            "ctps": text("number_ctps"),
            "cid": text("number_cid"),
            "mother": text("mother"),
            "notes": text("notes"),
            "representative": representative if representative["name"] else None,
            "registeredAt": registered_at,
        },
    }


def _phone(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11:
        return f"({digits[:2]}) {digits[2:7]}-{digits[7:]}"
    if len(digits) == 10:
        return f"({digits[:2]}) {digits[2:6]}-{digits[6:]}"
    return value


def _tax_id(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11:
        return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
    if len(digits) == 14:
        return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"
    raise ValueError("identification must be a CPF (11 digits) or a CNPJ (14 digits)")


def customer_overrides(changes):
    """The tool's customer fields (``CUSTOMER_FIELDS``; ``None`` = leave) as the form's, validated and formatted the
    way the screen's masks do."""
    unknown = sorted(set(changes) - set(CUSTOMER_FIELDS))
    if unknown:
        raise ValueError(f"unknown customer field(s): {', '.join(unknown)}")
    overrides = {}
    for key, value in changes.items():
        if value is None:
            continue
        value = str(value).strip()
        if len(value) > CUSTOMER_LIMITS.get(key, 10_000):
            raise ValueError(f"{key} has at most {CUSTOMER_LIMITS[key]} characters")
        if key == "personType":
            if value not in ("fisica", "juridica"):
                raise ValueError("personType must be fisica or juridica")
            value = "1" if value == "fisica" else "2"
        elif key == "gender" and value not in ("", "F", "M"):
            raise ValueError("gender must be F or M")
        elif key in ("originId", "maritalStatusId") and not re.fullmatch(r"\d*", value):
            raise ValueError(f"{key} must be a numeric id")
        elif key == "birthdate":
            value = iso_to_br(value, "birthdate")
        elif key == "identification" and value:
            value = _tax_id(value)
        elif key in ("cellphone", "phone") and value:
            value = _phone(value)
        elif key == "postalCode" and value:
            digits = re.sub(r"\D", "", value)
            if len(digits) != 8:
                raise ValueError("postalCode must have 8 digits")
            value = f"{digits[:5]}-{digits[5:]}"
        elif key == "name" and not value:
            raise ValueError("name cannot be empty")
        overrides[CUSTOMER_FIELDS[key]] = value
    return overrides


def build_customer_body(form, changes):
    """The customer save: every field of the parsed form as the screen holds it (the UI-only ``*-fake`` selects left
    out) with ``changes`` applied. ADVBOX's country select is filled by script, so the country goes along explicitly."""
    overrides = customer_overrides(changes)
    if "country" not in overrides and not any(name == "country" for name, _ in form["pairs"]):
        overrides["country"] = form["country"] or "BRASIL"
    drop = {name for name, _ in form["pairs"] if name.endswith("-fake")}
    return build_form_body(form["pairs"], overrides, drop=drop)


MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"), 1
    )
}


def short_date(text):
    """The app's short date (``9 dez 2026``) as ISO; None when it is not one."""
    found = re.match(r"(\d{1,2}) (\w{3})\.? (\d{4})", str(text or "").strip().lower())
    if not found or found[2] not in MONTHS:
        return None
    try:
        return date(int(found[3]), MONTHS[found[2]], int(found[1])).isoformat()
    except ValueError:
        return None


def parse_customer_lawsuits(html):
    """The lawsuits of a customer (``GET /search/lawsuits/<customerId>``, rows of the app's own table)."""
    lawsuits = []
    for row in re.finditer(r'<tr class="search-lawsuits">([\s\S]*?)</tr>', str(html)):
        link = re.search(r'href="lawsuits/(\d+)/edit', row[1])
        if not link:
            continue
        cells = [decode_cell(cell[1]) for cell in re.finditer(r"<td[^>]*>([\s\S]*?)</td>", row[1])]
        cells += [""] * (5 - len(cells))
        lawsuits.append(
            {
                "lawsuitId": link[1],
                "actionType": cells[1] or None,
                "parties": cells[2] or None,
                "processNumber": cells[3] or None,
                "date": short_date(cells[4]),
            }
        )
    return lawsuits
