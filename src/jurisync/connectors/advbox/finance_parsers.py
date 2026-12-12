"""ADVBOX finance options and transaction forms."""

import re
from datetime import date, datetime

from jurisync.connectors.advbox.common_parsers import (
    OFFICE_TIMEZONE,
    _attribute,
    _group,
    br_to_iso,
    decode_cell,
    iso_to_br,
    money_text,
    money_value,
)
from jurisync.connectors.advbox.form_parsers import _selected, _values, build_form_body, parse_form
from jurisync.connectors.advbox.settings_parsers import parse_select_options


def parse_financial_options(html):
    """The financial lists of the new-entry form (``GET /transactions/create``): accounts (with ``creditCard`` and
    ``asaas`` flags), cost centers, departments and the expense and revenue categories."""
    source = str(html)
    select = re.search(r'<select\b[^>]*\bname="debit_account"[^>]*>([\s\S]*?)</select>', source)
    accounts = [
        {
            "id": found[1],
            "name": decode_cell(found[2]),
            # An account whose flags the page does not state counts as one that charges: the tool then refuses it.
            "creditCard": _attribute(found[0], "data-creditcard") != "false",
            "asaas": _attribute(found[0], "data-asaas") != "false",
        }
        for found in re.finditer(r'<option\b[^>]*\bvalue="(\d+)"[^>]*>([^<]*)</option>', select[1] if select else "")
    ]
    return {
        "accounts": accounts,
        "costCenters": parse_select_options(source, "cost_centers_id"),
        "departments": parse_select_options(source, "sectors_id"),
        "expenseCategories": parse_select_options(source, "categories_expense"),
        "revenueCategories": parse_select_options(source, "categories_revenue"),
    }


# -- transactions -------------------------------------------------------------------------------------------------

ENTRY_TYPES = {"expense": "1", "income": "2"}
ENTRY_NAMES = {"1": "expense", "2": "income", "3": "transfer"}


def parse_transaction_form(html):
    """A financial entry (``GET /transactions/<id>/edit``, class ``transaction-data``) as plain values."""
    source = str(html)
    form = parse_form(source, "transaction-data")
    values = _values(form)
    found = re.search(r"/transactions/(\d+)$", form["action"])
    entry = ENTRY_NAMES.get(values.get("type", ""))
    account_id, account = _selected(form, "debit_account")
    cost_id, cost = _selected(form, "cost_centers_id")
    department_id, department = _selected(form, "sectors_id")
    category_id, category = _selected(form, "categories_expense" if entry == "expense" else "categories_revenue")
    customer_id, _ = _selected(form, "customers_id")
    lawsuit_id, _ = _selected(form, "lawsuits_id")
    competence = re.fullmatch(r"(\d{2})/(\d{4})", values.get("competence", ""))
    return {
        "transactionId": found[1] if found else None,
        "entryType": entry,
        "accountId": account_id or None,
        "account": account or None,
        "costCenterId": cost_id or None,
        "costCenter": cost or None,
        "departmentId": department_id or None,
        "department": department or None,
        "categoryId": category_id or None,
        "category": category or None,
        "customerId": customer_id or None,
        "lawsuitId": lawsuit_id or None,
        "description": values.get("description") or None,
        "amount": money_value(values.get("amount")),
        "dateDue": br_to_iso(values.get("date_due")),
        "datePayment": br_to_iso(values.get("date_payment")),
        "competence": f"{competence[2]}-{competence[1]}" if competence else None,
        "internalOnly": values.get("is_internal") == "1",
        "chargeEnabled": values.get("enable_ticket") == "1",
        "registeredBy": _group(r"Registrado por\s+([^<]+?)\s*<", source),
        "pairs": form["pairs"],
    }


def build_transaction_body(
    form,
    options,
    *,
    entry_type,
    account_id,
    cost_center_id,
    category_id,
    amount,
    date_due,
    department_id="",
    customer_id="",
    lawsuit_id="",
    description="",
    date_payment="",
):
    """The new-entry save: the parsed ``/transactions/create`` form with the entry filled in. The charge (boleto or
    card, ``enable_ticket``) is never sent, nor is a transfer, an installment plan or a recurrence."""
    if entry_type not in ENTRY_TYPES:
        raise ValueError("entryType must be expense or income")
    account = next((item for item in options["accounts"] if item["id"] == str(account_id)), None)
    if account is None:
        raise ValueError(f"unknown account id {account_id}; the options are in advbox_get_settings(table='financial')")
    if account["asaas"] or account["creditCard"]:
        raise ValueError(
            f"account {account['name']!r} issues charges or is a credit card; entries on it are not created by this tool"
        )
    categories = options["expenseCategories" if entry_type == "expense" else "revenueCategories"]
    if str(category_id) not in {item["id"] for item in categories}:
        raise ValueError(f"category {category_id} is not an {entry_type} category; see advbox_get_settings")
    if str(cost_center_id) not in {item["id"] for item in options["costCenters"]}:
        raise ValueError(f"unknown cost center id {cost_center_id}; see advbox_get_settings")
    department = str(department_id or "")
    if department and department not in {item["id"] for item in options["departments"]}:
        raise ValueError(f"unknown department id {department}; see advbox_get_settings")
    customer, lawsuit = str(customer_id or ""), str(lawsuit_id or "")
    if lawsuit and not customer:
        raise ValueError("an entry linked to a lawsuit needs the customer (customerId) too")
    due = date.fromisoformat(date_due)
    description = str(description or "").strip()
    if len(description) > 1000:
        raise ValueError("description has at most 1000 characters")
    overrides = {
        "type": ENTRY_TYPES[entry_type],
        "debit_account": str(account_id),
        "cost_centers_id": str(cost_center_id),
        "sectors_id": department,
        "categories_expense": str(category_id) if entry_type == "expense" else "",
        "categories_revenue": str(category_id) if entry_type == "income" else "",
        "customers_id": customer,
        "lawsuits_id": lawsuit,
        "description": description,
        "amount": money_text(amount),
        "date_due": due.strftime("%d/%m/%Y"),
        "competence": due.strftime("%m/%Y"),
        "date_payment": iso_to_br(date_payment or "", "datePayment"),
    }
    if date_payment and date.fromisoformat(date_payment) > datetime.now(OFFICE_TIMEZONE).date():
        raise ValueError("datePayment cannot be in the future")
    if overrides["amount"] == "0,00":
        raise ValueError("amount must be greater than zero")
    return build_form_body(form["pairs"], overrides, drop={"enable_ticket", "billing_type", "is_internal"})
