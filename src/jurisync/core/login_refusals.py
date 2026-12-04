"""What follows a login a portal refused: when the next attempt may go, for one office, portal and set of credentials.

Nothing here blocks a portal for good and nothing waits for someone to tell the server: every refusal sets a moment
after which the next attempt is allowed, and that attempt is a real login. The state ends by itself when

* the credentials that portal logs in with change (another ``signature(portal)``): the wait is over at once. A change
  of another portal's password leaves it as it is;
* a login gets in: the count starts again;
* the time passes: the next call tries again.

Each kind of refusal has its own ``Treatment``. The waits grow and stay short; a refusal the portal counts towards
locking the account (a wrong password or authenticator code) also spends the portal's ``Budget``, sized to stay below
the lock limit that is known for it (``BUDGETS``) or, where nothing is known, a default that assumes the usual one.
Once the budget is spent, the next attempt waits for the oldest refusal to leave the window: hours, never for good.

A CAPTCHA that was not solved, a portal that did not answer, a code sent by e-mail and a login that is not configured
are not refusals of the credentials: they leave no state and the next call simply tries again.
"""

import math
import threading
from dataclasses import dataclass

from jurisync.core import credentials

MINUTE, HOUR = 60, 3600


@dataclass(frozen=True)
class Treatment:
    """``waits``: seconds before the next attempt after the first, second, ... refusal in a row for the same reason; the
    last one repeats. ``spends``: how many wrong answers the portal counted towards locking the account."""

    waits: tuple[int, ...]
    spends: int = 0


TREATMENTS = {
    # The same password again fails the same way, and each try is one step towards a locked account.
    "credentials_refused": Treatment((2 * MINUTE, 15 * MINUTE, HOUR), spends=1),
    # The login itself already answers with the current code and, when it comes back, with the next window's
    # (``totp.answer_code``): a refusal here is two codes refused, so it is not the window any more. The clock of the
    # server or the authenticator stored for the office is.
    "otp_refused": Treatment((5 * MINUTE, 30 * MINUTE, HOUR), spends=2),
    # The password was right and the portal wants a new one: no lock at stake, and only the lawyer ends it.
    "password_expired": Treatment((15 * MINUTE, HOUR, 6 * HOUR)),
    "certificate_refused": Treatment((5 * MINUTE, 30 * MINUTE, 2 * HOUR)),
    # Ended at the court (a registration, an unblocked account), with no change here: tried again a few times a day.
    "not_registered": Treatment((30 * MINUTE, 2 * HOUR, 6 * HOUR)),
    "blocked": Treatment((30 * MINUTE, 2 * HOUR, 6 * HOUR)),
    # The portal stopped the login for something else (a profile to choose, a code mailed to the lawyer).
    "unexpected": Treatment((15 * MINUTE, HOUR, 6 * HOUR)),
}
# A manually entered e-mail code posts once. The budget still limits consecutive wrong answers.
EMAIL_CODE = Treatment((0,), spends=1)


@dataclass(frozen=True)
class Budget:
    """Once ``answers`` wrong answers of the same credentials were counted within ``window`` seconds, the next attempt
    waits for the oldest to leave the window."""

    answers: int
    window: float


# Known lock limits, by portal key. The budget stays two wrong answers below the limit (those are the lawyer's own
# typing); a refused code spends two, so the worst case is one below it. The window is long because no portal says when
# it forgets a wrong answer (Keycloak's default is 12 hours).
BUDGETS = {
    # Projudi TJRR (Keycloak): locked after 5 wrong passwords or 5 wrong codes, unlocked by itself 5 minutes later
    # (docs/connectors/projudi-tjrr.md).
    "tjrr-1g": Budget(3, 12 * HOUR),
}
# No limit is known for the portal: the same as the one documented so far, which is also the usual one (5).
DEFAULT_BUDGET = Budget(3, 12 * HOUR)


@dataclass(frozen=True)
class Refusal:
    reason: str
    count: int  # refusals in a row for this reason
    refused_at: float  # the last one (wall time, like the rest)
    next_at: float  # the next attempt is allowed from here on
    counted: tuple[float, ...] = ()  # when each wrong answer that spends the budget was counted, oldest first


# Set by ``jurisync.portals`` (the core knows no portal): ``credential_names(portal)`` is a predicate on the credential
# names that portal's login reads, or None for a key it does not know.
credential_names = None


def signature(portal: str) -> str:
    """The signature of the credentials ``portal`` logs in with, so that changing another portal's leaves its wait as
    it is. Every credential of the office when the portal's names are not known."""
    names = credential_names(portal) if credential_names is not None else None
    return credentials.signature() if names is None else credentials.signature_of(names)


def after(
    previous: Refusal | None, reason: str, portal: str, now: float, *, treatment: Treatment | None = None
) -> Refusal | None:
    """The state after a refusal for ``reason`` at ``now``, given the ``previous`` one of the same credentials (or None);
    None when this reason leaves no state."""
    treatment = treatment or TREATMENTS.get(reason)
    if treatment is None:
        return None
    count = previous.count + 1 if previous is not None and previous.reason == reason else 1
    next_at = now + treatment.waits[min(count, len(treatment.waits)) - 1]
    counted = previous.counted if previous is not None else ()
    if treatment.spends:
        budget = BUDGETS.get(portal, DEFAULT_BUDGET)
        counted = (*(moment for moment in counted if now - moment < budget.window), *([now] * treatment.spends))
        if len(counted) >= budget.answers:
            # The budget is spent: the next attempt waits until fewer than that are left in the window.
            next_at = max(next_at, counted[-budget.answers] + budget.window)
    return Refusal(reason, count, now, next_at, counted)


class Memory:
    """The refusals of a process (a local install, tests). The hosted server keeps them in its store instead, so a
    restart does not send again what a portal has just refused (``hosted.access.StoredRefusals``).

    A state belongs to the credentials it was made under: ``get`` with another signature forgets it.
    """

    def __init__(self) -> None:
        self._kept: dict[tuple[str, str], tuple[str, Refusal]] = {}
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

    def all(self) -> list[tuple[str, str, Refusal]]:
        """``(tenant, portal, Refusal)`` of every state kept, for the operator."""
        with self._lock:
            return [(tenant, portal, refusal) for (tenant, portal), (_signature, refusal) in self._kept.items()]


def duration(seconds: float) -> str:
    """A wait in Portuguese: "20 s", "5 min", "1 h 30 min"."""
    seconds = max(1, math.ceil(seconds))
    if seconds < 90:
        return f"{seconds} s"
    minutes = math.ceil(seconds / 60)
    if minutes < 90:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"
