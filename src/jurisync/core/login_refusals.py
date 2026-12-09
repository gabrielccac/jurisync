"""What follows a login a portal refused, for one office, portal and set of credentials.

No refusal makes a call wait for a time: every call tries the login for real again. The one thing kept back is the
account at the court. A wrong password or authenticator code is a step towards the portal locking the account, so each
one spends the portal's ``Budget`` (``SPENDS``), sized to stay below the lock limit that is known for it (``BUDGETS``)
or, where nothing is known, a default that assumes the usual one. Once the budget is spent, the server sends those same
credentials no more, with no time limit, until

* the credentials that portal logs in with change (another ``signature(portal)``): at once. A change of another
  portal's password leaves it as it is;
* a login gets in (the operator's ``portal check --no-wait`` drops the state and tries): the count starts again.

There is no time window. A window would send the same wrong password again on its own a few hours later, and no portal
says when it forgets a wrong answer; a login that gets in is what resets the count at the portal too.

The budget belongs to the account that counts the wrong answers, which is not always the portal: most PJe portals (and
the JPe's PDPJ route) log in through the one national SSO of the PDPJ, where a CPF is one account however many courts
redirect to it. For a portal like that (``account(portal)``, from ``jurisync.portals.login_account``) the state is the
account's, keyed by the office, the SSO and the user, not by the portal: every wrong answer of any of its portals
spends the one budget, and it remembers which secrets (a digest of the password, authenticator and certificate sent)
were refused. Once the budget is spent no portal of the account sends a refused secret again; a portal holding another
one (updated in the office's credentials) is sent at once, and a login that gets in ends the account's state.

The other refusals (an expired password, a missing registration, a blocked account, a refused certificate, anything
unexpected) spend nothing and hold nothing back: they are kept only so that the count of wrong answers survives them and
the operator sees them. A CAPTCHA that was not solved, a portal that did not answer, a code sent by e-mail and a login
that is not configured are not refusals of the credentials: they leave no state.
"""

import dataclasses
import threading
from dataclasses import dataclass
from typing import NamedTuple

from jurisync.core import credentials

# The refusals kept (``session_pool.REFUSALS`` and ``unexpected``) and the wrong answers each one spends.
SPENDS = {
    "credentials_refused": 1,
    # The login itself already answers with the current code and, when it comes back, with the next window's
    # (``totp.answer_code``): a refusal here is two codes refused.
    "otp_refused": 2,
    "password_expired": 0,
    "certificate_refused": 0,
    "not_registered": 0,
    "blocked": 0,
    "unexpected": 0,
}
# A manually entered e-mail code posts once: one wrong answer.
EMAIL_CODE = 1


@dataclass(frozen=True)
class Budget:
    """Once ``answers`` wrong answers of the same credentials were counted, those credentials are not sent again."""

    answers: int


# Known lock limits, by portal key. The budget stays two wrong answers below the limit (those are the lawyer's own
# typing); a refused code spends two, so the worst case is one below it.
BUDGETS = {
    # Projudi TJRR (Keycloak): locked after 5 wrong passwords or 5 wrong codes (docs/connectors/projudi-tjrr.md).
    "tjrr-1g": Budget(3),
}
# No limit is known for the portal: the same as the one documented so far, which is also the usual one (5).
DEFAULT_BUDGET = Budget(3)


@dataclass(frozen=True)
class Refusal:
    reason: str
    count: int  # refusals in a row for this reason
    refused_at: float  # the last one (wall time, like the rest)
    counted: tuple[float, ...] = ()  # when each wrong answer that spends the budget was counted, oldest first
    sso: str = ""  # an account's state: the SSO (host and realm) whose account it is
    secrets: tuple[str, ...] = ()  # an account's state: the secrets refused in it, as the ledger keeps them


class Account(NamedTuple):
    """The account at a shared SSO a portal's login spends its wrong answers on: ``sso`` (host and realm, for the
    operator), ``key`` (a digest of the SSO and the user) and ``secret`` (a digest of what the login sends besides the
    user)."""

    sso: str
    key: str
    secret: str


def budget(portal: str) -> Budget:
    return BUDGETS.get(portal, DEFAULT_BUDGET)


def spent(counted: tuple[float, ...], portal: str) -> bool:
    """Whether the wrong answers ``counted`` spent the budget of ``portal`` (a portal key, or an account's SSO): the
    server does not send those credentials again."""
    return len(counted) >= budget(portal).answers


def login_spends(reason: str, override: int | None = None) -> int:
    """The wrong answers a refusal for ``reason`` spends (``override`` when given)."""
    return SPENDS.get(reason, 0) if override is None else override


# Set by ``jurisync.portals`` (the core knows no portal): ``credential_names(portal)`` is a predicate on the credential
# names that portal's login reads, or None for a key it does not know; ``account_of(portal)`` is the ``Account`` at a
# shared SSO that portal's login spends its wrong answers on, or None when the portal counts on its own.
credential_names = None
account_of = None


def account(portal: str) -> Account | None:
    """The account at a shared SSO whose budget the portal's wrong answers spend; None: the portal's own."""
    return account_of(portal) if account_of is not None else None


def signature(portal: str) -> str:
    """The signature of the credentials ``portal`` logs in with, so that changing another portal's leaves its state as
    it is. Every credential of the office when the portal's names are not known."""
    names = credential_names(portal) if credential_names is not None else None
    return credentials.signature() if names is None else credentials.signature_of(names)


def after(previous: Refusal | None, reason: str, now: float, *, spends: int | None = None) -> Refusal | None:
    """The state after a refusal for ``reason`` at ``now``, given the ``previous`` one of the same credentials (or None);
    None when this reason leaves no state. ``spends`` overrides the wrong answers the reason spends."""
    if reason not in SPENDS:
        return None
    count = previous.count + 1 if previous is not None and previous.reason == reason else 1
    added = (now,) * login_spends(reason, spends)
    if previous is None:
        return Refusal(reason, count, now, added)
    return dataclasses.replace(previous, reason=reason, count=count, refused_at=now, counted=previous.counted + added)


class Memory:
    """The refusals of a process (a local install, tests). The hosted server keeps them in its store instead, so a
    restart does not forget the wrong answers already counted (``hosted.access.StoredRefusals``).

    A state belongs to the credentials it was made under: ``get`` with another signature forgets it.
    """

    def __init__(self) -> None:
        self._kept: dict[tuple[str, str], tuple[str, Refusal]] = {}
        self._accounts: dict[tuple[str, str], Refusal] = {}
        self._lock = threading.Lock()

    def get(self, tenant: str, portal: str, signature: str) -> Refusal | None:
        with self._lock:
            kept = self._kept.get((tenant, portal))
            if kept is None:
                return None
            if kept[0] != signature:
                del self._kept[(tenant, portal)]
                return None
            return kept[1]

    def put(self, tenant: str, portal: str, signature: str, refusal: Refusal) -> None:
        with self._lock:
            self._kept[(tenant, portal)] = (signature, refusal)

    def clear(self, tenant: str, portal: str) -> None:
        with self._lock:
            self._kept.pop((tenant, portal), None)

    def account(self, tenant: str, key: str) -> Refusal | None:
        with self._lock:
            return self._accounts.get((tenant, key))

    def put_account(self, tenant: str, key: str, refusal: Refusal, secret: str | None) -> None:
        """Keep an account's state; ``secret``: the one refused now, added to those it remembers."""
        if secret is not None and secret not in refusal.secrets:
            refusal = dataclasses.replace(refusal, secrets=(*refusal.secrets, secret))
        with self._lock:
            self._accounts[(tenant, key)] = refusal

    def refused_secret(self, refusal: Refusal, secret: str) -> bool:
        return secret in refusal.secrets

    def clear_account(self, tenant: str, key: str) -> None:
        with self._lock:
            self._accounts.pop((tenant, key), None)

    def all(self) -> list[tuple[str, str, Refusal]]:
        """``(tenant, portal, Refusal)`` of every state kept, for the operator; an account's under its SSO."""
        with self._lock:
            return [(tenant, portal, refusal) for (tenant, portal), (_signature, refusal) in self._kept.items()] + [
                (tenant, refusal.sso, refusal) for (tenant, _key), refusal in self._accounts.items()
            ]
