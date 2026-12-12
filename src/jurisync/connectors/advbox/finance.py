"""Financial entries (lançamentos) of ``AdvboxClient``: read one, create one under the write gate.

ADVBOX gives this user the entry form (``/transactions/create``, ``/transactions/<id>/edit``) but not the financial
menu: there is no general listing, and editing or archiving an entry answers 402 or 404 without the full financial
access. So this module reads one entry and creates one; it never edits, pays, archives or charges (boleto, card)."""

import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from jurisync.connectors.advbox.common_parsers import parse_created_url
from jurisync.connectors.advbox.finance_parsers import (
    build_transaction_body,
    parse_financial_options,
    parse_transaction_form,
)
from jurisync.connectors.advbox.form_parsers import parse_form
from jurisync.connectors.advbox.session import AdvboxSession, require_writes
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain
from jurisync.core.errors import NotFound

if TYPE_CHECKING:
    from jurisync.connectors.advbox.writes import WritesMixin


class FinanceMixin:
    """One financial entry and the guarded creation of a new one."""

    session: AdvboxSession
    if TYPE_CHECKING:
        _exclusive = WritesMixin._exclusive
        _post_once = WritesMixin._post_once

    def get_transaction(self, transaction_id):
        """The entry as plain values (from its edit form). A 404 is either a missing entry or a user without the
        financial permission: ADVBOX answers the same."""
        path = f"/transactions/{quote(str(transaction_id), safe='')}/edit"
        try:
            html = self.session.using(lambda s: s.get_html(path))
        except RuntimeError as error:
            if re.search(r"failed \((402|403|404)\)", str(error)):
                raise NotFound(
                    f"ADVBOX has no entry {transaction_id} that this user can open",
                    next_step="o lançamento não existe ou este usuário do ADVBOX não tem permissão financeira.",
                ) from None
            raise
        entry = parse_transaction_form(html)
        if entry["transactionId"] != str(transaction_id):
            raise ValueError(f"ADVBOX returned entry {entry['transactionId']}, not {transaction_id}")
        entry.pop("pairs")
        return entry

    def create_transaction(
        self,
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
        dry_run=False,
    ):
        """Create a financial entry (expense or income) from the "Novo lançamento" form. The entry belongs to the
        logged-in user; no charge is issued (accounts that do, and credit cards, are refused). Confirmed by reading the
        new entry back. ADVBOX has no idempotency key: after an unconfirmed answer, look for the entry first."""
        if not dry_run:
            require_writes()
        with self._exclusive():
            html = self.session.using(lambda s: s.get_html("/transactions/create"))
            body = build_transaction_body(
                parse_form(html, "transaction-data"),
                parse_financial_options(html),
                entry_type=entry_type,
                account_id=account_id,
                cost_center_id=cost_center_id,
                category_id=category_id,
                amount=amount,
                date_due=date_due,
                department_id=department_id,
                customer_id=customer_id,
                lawsuit_id=lawsuit_id,
                description=description,
                date_payment=date_payment,
            )
            if dry_run:
                return {"dryRun": True, "fieldCount": len(body), "amount": body["amount"], "dateDue": body["date_due"]}
            response, cause = self._post_once("/transactions", body, "the financial entry")
            try:
                created = parse_created_url(response, r"transactions/(\d+)/edit") if response is not None else None
            except ValueError:
                created = None
            if created is None:
                raise UnconfirmedWriteError(
                    "ADVBOX did not confirm the financial entry"
                    + (f" ({_plain(cause) or type(cause).__name__})" if cause else "")
                    + ". Look for it in ADVBOX (Financeiro, same due date and description) before retrying; do not "
                    "repeat the call without checking."
                )
            try:
                entry = self.get_transaction(created)
            except (RuntimeError, ValueError, NotFound) as error:
                raise UnconfirmedWriteError(
                    f"ADVBOX created entry {created}, but it could not be read back ({_plain(error)}); check it."
                ) from error
        return {"created": True, "transaction": entry}
