"""Customers (people) of ``AdvboxClient``: read one with its lawsuits, create and edit under the write gate."""

import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from jurisync.connectors.advbox.common_parsers import unapplied_fields
from jurisync.connectors.advbox.customer_parsers import (
    CUSTOMER_FIELDS,
    build_customer_body,
    customer_overrides,
    parse_customer_form,
    parse_customer_lawsuits,
)
from jurisync.connectors.advbox.session import AdvboxSession, require_writes
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain
from jurisync.core.errors import InputError, NotFound
from jurisync.core.redaction import mask_cpf

# The listing's search box takes at most this many characters.
SEARCH_CHARS = 40
MAX_DUPLICATE_READS = 3


if TYPE_CHECKING:
    from jurisync.connectors.advbox.reads import ReadsMixin
    from jurisync.connectors.advbox.writes import WritesMixin


def public_customer(customer):
    """The customer as the tools return it: every CPF masked (docs/padroes.md, section 5); a CNPJ stays whole."""
    representative = customer.get("representative")
    return {
        **customer,
        "identification": mask_cpf(customer.get("identification")),
        "representative": (
            {**representative, "identification": mask_cpf(representative.get("identification"))}
            if representative
            else None
        ),
    }


def _digits(value):
    return re.sub(r"\D", "", str(value or ""))


def _masked(body):
    """The body a dry run shows, with the CPF fields masked."""
    return {
        key: mask_cpf(value) if key in ("identification", "rep_identification") else value
        for key, value in body.items()
    }


class CustomersMixin:
    """One customer's form, its lawsuits, and the guarded create and edit."""

    session: AdvboxSession
    if TYPE_CHECKING:
        list_customers = ReadsMixin.list_customers
        _exclusive = WritesMixin._exclusive
        _post_once = WritesMixin._post_once

    def customer_form(self, customer_id):
        """The customer's form (``GET /customers/<id>/edit``), parsed (read-only)."""
        path = f"/customers/{quote(str(customer_id), safe='')}/edit"
        try:
            html = self.session.using(lambda s: s.get_html(path))
        except RuntimeError as error:
            if re.search(r"failed \((403|404)\)", str(error)):
                raise NotFound(f"ADVBOX has no customer {customer_id} that this user can open") from None
            raise
        form = parse_customer_form(html)
        if form["customerId"] != str(customer_id):
            raise ValueError(f"ADVBOX returned the form of customer {form['customerId']}, not {customer_id}")
        return form

    def get_customer(self, customer_id, *, with_lawsuits=True):
        """The customer's fields (CPF masked) and its lawsuits ``[{lawsuitId, actionType, parties, processNumber,
        date}]``."""
        form = self.customer_form(customer_id)
        lawsuits = None
        if with_lawsuits:
            html = self.session.using(lambda s: s.get_html(f"/search/lawsuits/{quote(str(customer_id), safe='')}"))
            lawsuits = parse_customer_lawsuits(html)
        return {"customerId": str(customer_id), "customer": public_customer(form["customer"]), "lawsuits": lawsuits}

    def _same_identification(self, identification, exclude=""):
        """Customers that already hold ``identification`` (CPF/CNPJ, any punctuation): the listing's search finds the
        candidates and each one's form confirms the number. ADVBOX only complains at the POST, after the fact."""
        wanted = _digits(identification)
        if not wanted:
            return []
        found = []
        for row in self.list_customers(search=wanted, pageSize=MAX_DUPLICATE_READS + 1)["records"]:
            customer_id = row.get("customerId")
            if not customer_id or customer_id == str(exclude):
                continue
            if _digits(self.customer_form(customer_id)["customer"]["identification"]) == wanted:
                found.append(customer_id)
        return found

    def create_customer(self, fields, *, dry_run=False):
        """Create a customer from the screen's "Nova pessoa" form. ``fields`` are the keys of ``CUSTOMER_FIELDS``;
        ``name`` and ``originId`` are required. A customer with the same CPF/CNPJ is refused before anything is sent.
        ADVBOX does not return the new id, so it is found by listing the customers of that name before and after."""
        if not dry_run:
            require_writes()
        if not str(fields.get("name") or "").strip() or not str(fields.get("originId") or "").strip():
            raise ValueError("name and originId are required")
        with self._exclusive():
            blank = parse_customer_form(self.session.using(lambda s: s.get_html("/customers/create")))
            if str(fields["originId"]) not in {origin["id"] for origin in blank["origins"]}:
                raise InputError(
                    f"unknown customer origin id {fields['originId']}",
                    next_step="use um id de origem de advbox_get_settings(table='origins').",
                )
            body = build_customer_body(blank, fields)
            duplicates = self._same_identification(fields.get("identification"))
            if duplicates:
                raise InputError(
                    f"a customer with this CPF/CNPJ already exists (customerId {', '.join(duplicates)})",
                    code="duplicate",
                    next_step="use o cliente existente (advbox_get_customer) ou edite-o com advbox_update_customer.",
                )
            if dry_run:
                return {
                    "dryRun": True,
                    "fields": sorted(k for k, v in fields.items() if v is not None),
                    "body": _masked(body),
                }
            name = str(fields["name"]).strip()[:SEARCH_CHARS]
            before = {row.get("customerId") for row in self.list_customers(search=name, pageSize=100)["records"]}
            _, cause = self._post_once("/customers", body, "the new customer")
            created = self._new_customer(name, before, fields.get("identification"))
        if created is None:
            raise UnconfirmedWriteError(
                "ADVBOX did not confirm the new customer: it was not found by name afterwards"
                + (f" ({_plain(cause) or type(cause).__name__})" if cause else "")
                + ". List the customers (advbox_list_customers) before retrying; do not repeat the call without "
                "checking."
            )
        return {"created": True, **self.get_customer(created, with_lawsuits=False)}

    def _new_customer(self, name, before, identification):
        after = self.list_customers(search=name, pageSize=100)["records"]
        fresh = [row["customerId"] for row in after if row.get("customerId") and row["customerId"] not in before]
        if len(fresh) == 1:
            return fresh[0]
        wanted = _digits(identification)
        same = [
            cid for cid in fresh if wanted and _digits(self.customer_form(cid)["customer"]["identification"]) == wanted
        ]
        return same[0] if len(same) == 1 else None

    def update_customer(self, customer_id, changes, *, dry_run=False):
        """Change fields of a customer: the form is read, ``changes`` (keys of ``CUSTOMER_FIELDS``; ``None`` keeps,
        ``""`` clears) are applied and the whole form is saved, like the screen. Confirmed by reading it again."""
        if not dry_run:
            require_writes()
        overrides = customer_overrides(changes)  # validates before anything is read
        if not overrides:
            raise ValueError("nothing to change: pass at least one field")
        with self._exclusive():
            form = self.customer_form(customer_id)
            body = build_customer_body(form, changes)
            clash = (
                self._same_identification(changes["identification"], exclude=customer_id)
                if changes.get("identification")
                else []
            )
            if clash:
                raise InputError(
                    f"another customer already has this CPF/CNPJ (customerId {', '.join(clash)})",
                    code="duplicate",
                    next_step="confira os dois cadastros antes de mudar o CPF/CNPJ.",
                )
            if dry_run:
                fields = sorted(key for key, value in changes.items() if value is not None)
                return {"dryRun": True, "customerId": str(customer_id), "fields": fields, "body": _masked(body)}
            _, cause = self._post_once(f"/customers/{quote(str(customer_id), safe='')}", body, "the customer's data")
            after = self._read_after(customer_id, cause)
        missing = unapplied_fields(overrides, after["pairs"])
        if missing:
            raise UnconfirmedWriteError(
                f"The customer form read back without the change of {', '.join(missing)}: the edit is NOT confirmed. "
                "Read the customer (advbox_get_customer) before retrying."
            )
        changed = sorted(key for key in CUSTOMER_FIELDS if form["customer"].get(key) != after["customer"].get(key))
        return {"customerId": str(customer_id), "changed": changed, "customer": public_customer(after["customer"])}

    def _read_after(self, customer_id, cause):
        try:
            return self.customer_form(customer_id)
        except Exception as error:  # noqa: BLE001 - the outcome is unknown: say so
            raise UnconfirmedWriteError(
                f"ADVBOX {'did not answer' if cause else 'answered'}, but the customer form could not be read again "
                f"({_plain(error)}): the change of customer {customer_id} is NOT confirmed. Read it before retrying."
            ) from error
