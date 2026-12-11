"""One-time codes that hand a court session to the client's own browser, for a person to review a draft there.

A connector logs in on its own, keeps only the court host's cookies and ``issue``s them here under a code: 256 bits
from ``secrets``, valid for ``TTL`` seconds, bound to the office (tenant) and to the court's origin. The only way out is
``take``, the hosted ``POST /handoff`` (``hosted.handoff``): the browser on the court's page sends the code in the
request's body (never in its URL, which proxies and access logs keep) and trades it for the cookies and the draft's
link, once. Taking a code removes it whatever the outcome, so a second use, an expired code,
a request from another origin or for an office no longer served all find nothing; the answer is the same in each case.

The codes live only in this process's memory (nothing on disk; a restart drops them, which a 120-second code can
afford), at most ``PER_OFFICE`` pending per office and ``TOTAL`` in all. The lookup compares the code's digest with every
pending one, so its time does not depend on which code was sent. Values never leave here except in that one answer:
the audit (``Audit``) gets the office, the portal, the draft, the time and the outcome, nothing else.

The code is a bearer credential, like an OAuth authorization code: it is given only in the issuing office's
authenticated MCP conversation, and whoever presents it first, from its court's origin and within ``TTL``, gets the
session. The exchange does not authenticate the browser, so it cannot prove which office receives it
(docs/connectors/pje-trf5-filing.md, "Quem recebe o código").

Where no exchange endpoint runs (the local stdio server), ``active()`` is None and the tool says the handoff is not
available there.
"""

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jurisync.core.errors import JurisyncError

log = logging.getLogger(__name__)

TTL = 120  # seconds a code stays valid
PER_OFFICE = 3  # pending codes per office
TOTAL = 256  # pending codes in the whole process
PATH = "/handoff"  # the exchange route of the hosted app; the code goes in the body, {"code": "..."}
CODE_BYTES = 32  # 256 bits; token_urlsafe gives 43 characters

# What the audit records as the outcome: no value, ever.
ISSUED, DELIVERED, EXPIRED, WRONG_ORIGIN, REFUSED = "emitido", "entregue", "expirado", "origem recusada", "recusado"

# (tenant, portal, draft, outcome): the hosted app writes it to the office's audit; by default a log line.
type Audit = Callable[[str, str, str, str], None]


class TooManyHandoffs(JurisyncError):
    """The office already has as many pending codes as it may; nothing was logged in."""

    code = "busy"
    retryable = True
    next_step = (
        "use um dos links já entregues ou espere ele expirar (2 minutos) e chame de novo; não peça vários ao mesmo "
        "tempo para o mesmo escritório."
    )


def _logged(tenant: str, portal: str, subject: str, outcome: str) -> None:
    log.info("draft handoff %s (office %s, portal %s, draft %s)", outcome, tenant or "local", portal, subject)


def digest(code: str) -> bytes:
    return hashlib.sha256(code.encode("utf-8", "surrogatepass")).digest()


@dataclass
class Grant:
    """What one code hands over. ``cookies`` and ``target`` are values: never in a repr, a log or an audit line."""

    tenant: str
    portal: str
    origin: str  # https://<court host>: the only origin that may take the code, and the CORS origin of its answer
    subject: str  # the draft's number, for the audit
    expires: float  # on the store's clock
    target: str = field(repr=False)  # the draft's link the browser opens after the cookies
    cookies: list[dict[str, Any]] = field(repr=False)  # [{name, value, path, secure}] of the court's host only

    def answer(self) -> dict[str, Any]:
        """The exchange's answer: the cookies and the link, nothing else."""
        return {"draftUrl": self.target, "cookies": [dict(cookie) for cookie in self.cookies]}

    def forget(self) -> None:
        """Drop the values this grant holds (Python cannot wipe a string's memory; this ends every reference here)."""
        self.cookies.clear()
        self.target = ""


class Handoffs:
    """The pending codes of this process. ``clock`` (monotonic seconds) and ``wall`` (epoch seconds) are injectable."""

    def __init__(
        self,
        base_url: str,
        *,
        audit: Audit | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        ttl: int = TTL,
        per_office: int = PER_OFFICE,
        total: int = TOTAL,
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("The exchange endpoint must be https: the court's https page cannot call anything else")
        self.base_url = base_url.rstrip("/")
        self.audit = audit or _logged
        self.clock, self.wall, self.ttl = clock, wall, ttl
        self.per_office, self.total = per_office, total
        self._lock = threading.Lock()
        self._pending: dict[bytes, Grant] = {}

    @property
    def exchange_url(self) -> str:
        """The exchange URL of this process; it never carries a code."""
        return f"{self.base_url}{PATH}"

    def pending(self, tenant: str) -> int:
        with self._lock:
            self._sweep()
            return sum(1 for grant in self._pending.values() if grant.tenant == tenant)

    def require_room(self, tenant: str) -> None:
        """Refuse before any login when the office (or the process) has no room for one more code."""
        with self._lock:
            self._sweep()
            self._check_room(tenant)

    def issue(
        self,
        *,
        tenant: str,
        portal: str,
        origin: str,
        subject: str,
        target: str,
        cookies: Sequence[Mapping[str, Any]],
    ) -> tuple[str, str]:
        """A new code for these cookies and link; returns ``(code, expiresAt ISO)``."""
        if not origin.startswith("https://") or not target.startswith(origin + "/"):
            raise ValueError("A handoff opens a page of the court's own https origin")
        code = secrets.token_urlsafe(CODE_BYTES)
        with self._lock:
            self._sweep()
            self._check_room(tenant)
            self._pending[digest(code)] = Grant(
                tenant=tenant,
                portal=portal,
                origin=origin,
                subject=subject,
                expires=self.clock() + self.ttl,
                target=target,
                cookies=[dict(cookie) for cookie in cookies],
            )
        self.audit(tenant, portal, subject, ISSUED)
        expires_at = datetime.fromtimestamp(self.wall() + self.ttl, UTC).replace(microsecond=0)
        return code, expires_at.isoformat().replace("+00:00", "Z")

    def take(self, code: str, *, origin: str, accept: Callable[[Grant], bool] | None = None) -> Grant | None:
        """The grant of ``code``, removed from the pending ones, if it is still valid, ``origin`` is its court's and
        ``accept`` (the office is still served, say) agrees; otherwise None. The code is gone in every case."""
        key = digest(code)
        with self._lock:
            self._sweep()
            grant = self._find(key)
            if grant is not None:
                del self._pending[key]
        if grant is None:
            return None
        if not hmac.compare_digest(origin.encode(), grant.origin.encode()):
            outcome = WRONG_ORIGIN
        elif accept is not None and not accept(grant):
            outcome = REFUSED
        else:
            self.audit(grant.tenant, grant.portal, grant.subject, DELIVERED)
            return grant
        grant.forget()
        self.audit(grant.tenant, grant.portal, grant.subject, outcome)
        return None

    def discard(self, tenant: str) -> None:
        """Drop every pending code of an office."""
        with self._lock:
            for key in [key for key, grant in self._pending.items() if grant.tenant == tenant]:
                self._pending.pop(key).forget()

    # -- under the lock -------------------------------------------------------------------------------------------

    def _find(self, key: bytes) -> Grant | None:
        """Compares with every pending digest, never stopping at the first match."""
        found = None
        for pending, grant in self._pending.items():
            if hmac.compare_digest(pending, key):
                found = grant
        return found

    def _check_room(self, tenant: str) -> None:
        mine = sum(1 for grant in self._pending.values() if grant.tenant == tenant)
        if mine >= self.per_office or len(self._pending) >= self.total:
            raise TooManyHandoffs(
                f"Este escritório já tem {mine} link(s) de revisão pendente(s); o limite é {self.per_office}."
            )

    def _sweep(self) -> None:
        now = self.clock()
        for key in [key for key, grant in self._pending.items() if grant.expires <= now]:
            grant = self._pending.pop(key)
            grant.forget()
            self.audit(grant.tenant, grant.portal, grant.subject, EXPIRED)


_active: Handoffs | None = None


def activate(handoffs: Handoffs | None) -> None:
    """The exchange endpoint this process serves (the hosted app sets it at build); None turns the handoff off."""
    global _active
    _active = handoffs


def active() -> Handoffs | None:
    return _active


def snippet(exchange_url: str, code: str, origin: str) -> str:
    """A short script for the court's neutral page: it trades the code for the cookies, writes them on that origin and
    opens the draft. It names only the exchange URL and the court's origin; the values exist only in the browser.

    The code goes in the POST's body, ``{"code": "..."}``, never in the URL. The body is a string, so ``fetch`` sends it
    as ``text/plain``: a simple CORS request, with no preflight."""
    url, site, body = json.dumps(exchange_url), json.dumps(origin), json.dumps(json.dumps({"code": code}))
    return (
        "(async()=>{"
        f"if(location.origin!=={site})throw new Error('Abra '+{site}+'/robots.txt antes de rodar este código.');"
        f"const r=await fetch({url},{{method:'POST',body:{body},credentials:'omit',cache:'no-store'}});"
        "if(!r.ok)throw new Error('Código de revisão inválido, usado ou expirado ('+r.status+').');"
        "const d=await r.json();"
        f"if(typeof d.draftUrl!=='string'||!d.draftUrl.startsWith({site}+'/'))"
        "throw new Error('O link do rascunho não é deste tribunal.');"
        "for(const c of d.cookies){document.cookie=c.name+'='+c.value+'; path='+c.path+(c.secure?'; secure':'');}"
        "location.assign(d.draftUrl);"
        "})();"
    )
