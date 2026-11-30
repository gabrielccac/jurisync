"""A login paused on a code that a person receives by e-mail or SMS.

Some portals stop a login after the password (and CAPTCHA) and send a code to the account holder, which the server
cannot read. The half-done login is held per office and portal (or account) until the code is handed over, and is
dropped, closing what it holds, once it has waited ``ttl`` seconds; meanwhile the password is not sent again. A
connector subclasses ``Pending`` with what finishing its login needs and keeps one ``PendingCodes`` for it.
"""

import threading
import time
from dataclasses import dataclass


@dataclass(kw_only=True)
class Pending:
    """One login waiting for its code: when it started, the code handed over and how many codes were refused."""

    started: float
    code: str | None = None
    tries: int = 0

    def close(self):
        """Release what the half-done login holds (an HTTP session, say); called when it expires."""


class PendingCodes:
    """The logins waiting for a code, at most one per key (the office and the portal or account)."""

    def __init__(self, ttl):
        self.ttl = ttl
        self.entries = {}
        self._lock = threading.Lock()

    def __contains__(self, key):
        with self._lock:
            return key in self.entries

    def hold(self, key, pending):
        with self._lock:
            self.entries[key] = pending

    def get(self, key, clock=None, expired=None):
        """The login waiting under ``key``, or None. One that waited past ``ttl`` is dropped and closed, and then
        ``expired`` is raised when given (None is returned otherwise)."""
        with self._lock:
            pending = self.entries.get(key)
            if pending is not None and (clock or time.time)() - pending.started > self.ttl:
                self.entries.pop(key).close()
                if expired is not None:
                    raise expired
                return None
            return pending

    def drop(self, key):
        with self._lock:
            return self.entries.pop(key, None)

    def drop_expired(self, clock=None):
        """Drop and close every login that waited past ``ttl``, of any key, so a long-running server never keeps the
        ones nobody came back for."""
        with self._lock:
            now = (clock or time.time)()
            for key in [key for key, pending in self.entries.items() if now - pending.started > self.ttl]:
                self.entries.pop(key).close()
