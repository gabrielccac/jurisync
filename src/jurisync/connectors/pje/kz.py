"""PJe-JT 2.x (PJe-KZ): the lawyer panel and process pages as REST, for portals with ``flavor="kz"``.

TRT/TST portals no longer serve the JSF lawyer panel (``advogado.seam`` redirects to the Angular app under
``/pjekz/``) nor the ``fPP`` process search. The app reads everything from ``/pje-comum-api/api`` with the cookies
the login set (``access_token`` renewed by ``/pje-seguranca/api/token/refresh``). This module speaks that API and
returns the same result shapes as the JSF connector (counters, inbox rows, process dict, document reads).
This module holds the API client and the shared helpers; the reads are in ``kz_inbox`` (Push, panel counters, inbox,
acervo), ``kz_search`` (pauta, process, ``search_process``) and ``kz_documents`` (acts and documents).

Everything here is GET: the only ciência endpoint of the API is a PUT that this module never calls. A document that
belongs to an expediente without ciência is read, not refused (JURI-31): the callers' ``pending_notice`` check finds it
and the ``ciencia`` block reports it. That check needs every expediente of the process, so ``read_expedientes`` reads
all pages and says when it could not.

Requests are spared per logged-in session (the pool serializes a session's calls): the token's claims are kept until
shortly before the token expires (``TOKEN_MARGIN``), so each operation does not renew it again, and a process'
expedientes and audiências are kept ``NOTICE_SECONDS`` for the ciência check of the next read. Only a list read in
full is kept, and opening any document of the process (``kz_documents``), a failed read or a write drops it at once.
"""

import base64
import copy
import json
import threading
import time
import weakref
from datetime import datetime

from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.core.http import IMPERSONATE, TIMEOUT, log_request
from jurisync.core.session_pool import SessionExpired

API = "/pje-comum-api/api"
TOKEN = "/pje-seguranca/api/token/refresh"
MEUS_EXPEDIENTES = 2
PAGE_SIZE = 40
MAX_EXPEDIENTE_PAGES = 50
MAX_TIMELINE = 1000
FIRST_PAGE_EVENTS = 50
MONTHS = ("jan.", "fev.", "mar.", "abr.", "mai.", "jun.", "jul.", "ago.", "set.", "out.", "nov.", "dez.")
FILTERS = {"processNumber", "from", "to", "expedienteId", "classe"}
TOKEN_MARGIN = 60  # seconds before the token's ``exp`` when it is renewed again
NOTICE_SECONDS = 120  # how long a process' expedientes and audiências serve the next read on the same session
NOTICE_PROCESSES = 20  # per session


class SessionStore:
    """A dict per session object, dropped with it; a session that takes no weak reference keeps nothing."""

    def __init__(self):
        self.entries = weakref.WeakKeyDictionary()
        self.guard = threading.Lock()

    def read(self, session, look):
        """``look(the session's dict)`` under the lock; ``look({})`` when the session keeps nothing."""
        with self.guard:
            try:
                kept = self.entries.get(session)
            except TypeError:
                kept = None
            return look(kept if kept is not None else {})

    def change(self, session, apply):
        """``apply(the session's dict)`` under the lock, the dict created when missing."""
        with self.guard:
            try:
                kept = self.entries.setdefault(session, {})
            except TypeError:
                return  # not weakly referable: nothing is kept
            apply(kept)


_tokens = SessionStore()  # session -> {"claims": the token's claims, "until": wall time they are reused until}
_notices = SessionStore()  # session -> {process id: {kind: (monotonic time, value)}}


def kept_claims(session):
    """The claims of the session's current token while it is valid ``TOKEN_MARGIN`` seconds more, else None."""
    kept = _tokens.read(session, dict.copy)
    return kept["claims"] if kept and time.time() < kept["until"] else None


def token_due(session):
    """Whether this session renewed a token that is now within ``TOKEN_MARGIN`` of its expiry."""
    return _tokens.read(session, lambda kept: bool(kept) and time.time() >= kept["until"])


def keep_token(session, claims):
    """Keep the claims until ``TOKEN_MARGIN`` before their ``exp``; claims without one are not kept.

    The lifetime is counted on this machine's clock from the renewal (``exp - iat``), so a clock that is behind the
    portal's never keeps a token past its expiry."""

    def number(key):
        value = claims.get(key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    now, expires, issued = time.time(), number("exp"), number("iat")
    until = None if expires is None else now + (expires - (issued if issued is not None else now)) - TOKEN_MARGIN
    if until is None or until <= now:
        forget_token(session)  # without an expiry, or too short-lived: the claims serve one Api only, as before
        return
    _tokens.change(session, lambda kept: kept.update(claims=claims, until=until))


def forget_token(session):
    _tokens.change(session, dict.clear)


def recall_notice(session, process_id, kind):
    """A copy of the ``kind`` ("expedientes", "audiencias") kept for the process within ``NOTICE_SECONDS``, or None."""
    entry = _notices.read(session, lambda kept: (kept.get(str(process_id)) or {}).get(kind))
    if entry is None or time.monotonic() - entry[0] > NOTICE_SECONDS:
        return None
    return copy.deepcopy(entry[1])


def keep_notice(session, process_id, kind, value):
    """Keep a read of the process for ``NOTICE_SECONDS`` (the caller keeps only complete reads)."""
    value = copy.deepcopy(value)

    def apply(kept):
        entry = kept.pop(str(process_id), {})
        entry[kind] = (time.monotonic(), value)
        kept[str(process_id)] = entry
        while len(kept) > NOTICE_PROCESSES:
            del kept[next(iter(kept))]

    _notices.change(session, apply)


def forget_notices(session, process_id=None):
    """Drop what is kept for the process (for every process when None): its ciência state may have changed."""
    _notices.change(session, dict.clear if process_id is None else lambda kept: kept.pop(str(process_id), None))


class Api:
    """GET-only client of one portal's REST API on an authenticated session."""

    def __init__(self, session, portal):
        self.session = session
        self.config = portals.pje(portal)
        self.origin = f"https://{self.config.host}"
        self._claims = None

    def _get(self, path, params=None, *, label, headers=None, stream=False, timeout=TIMEOUT):
        url = self.origin + path
        response = self.session.get(
            url,
            params=params,
            headers=headers or {},
            impersonate=IMPERSONATE,
            allow_redirects=False,
            timeout=timeout,
            stream=stream,
        )
        log_request("GET", url, response.status_code)
        if 300 <= response.status_code < 400:
            raise RuntimeError(f"{label} redirected; session may have expired")
        return response

    def get(self, path, params=None, *, label):
        if token_due(self.session):
            # The token this session renewed is about to expire: renew it before a request is refused. A renewal
            # that fails leaves the request to find out (a 401 is the expired session the pool logs in again for).
            try:
                self.renew()
            except (RuntimeError, RequestException):
                forget_token(self.session)
        response = self._get(API + path, params, label=label)
        if response.status_code == 204:
            return response
        if response.status_code == 401:
            forget_token(self.session)
            raise SessionExpired(f"{label} refused (HTTP 401); the session expired")
        if response.status_code == 403:
            raise RuntimeError(f"{label} refused (HTTP 403); session may have expired")
        if response.status_code != 200:
            code = ""
            try:
                code = f" ({response.json().get('codigoErro', '')})"
            except (ValueError, AttributeError):
                pass
            raise RuntimeError(f"{label} returned HTTP {response.status_code}{code}")
        return response

    def json(self, path, params=None, *, label):
        try:
            return self.get(path, params, label=label).json()
        except ValueError:
            raise RuntimeError(f"{label} did not return JSON") from None

    def buckets(self):
        return parse_buckets(
            self.json(f"/paineladvogado/{self.user}/totalizadores", {"tipoPainelAdvogado": 0}, label="PJe panel")
        )

    @property
    def claims(self):
        """Identity of the logged-in user (``id``, ``instancia``). The session's token is renewed (with its cookies)
        only when no earlier renewal on this session is still valid for ``TOKEN_MARGIN`` seconds."""
        if self._claims is None:
            self._claims = kept_claims(self.session) or self.renew()
        return self._claims

    def renew(self):
        """Renew the session's token cookies with one request; returns the new token's claims and keeps them."""
        forget_token(self.session)
        response = self._get(TOKEN, label="PJe token")
        if response.status_code not in (200, 201):
            raise RuntimeError(f"PJe token refresh returned HTTP {response.status_code}; not logged in")
        try:
            payload = response.json()["access_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if not isinstance(claims, dict):
                raise ValueError("claims are not an object")
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            raise RuntimeError("PJe token refresh returned no usable token") from None
        keep_token(self.session, claims)
        self._claims = claims
        return claims

    @property
    def user(self):
        return self.claims["id"]

    @property
    def instance(self):
        return self.claims.get("instancia") or {"1g": 1, "2g": 2}.get(self.config.instance, 1)


def is_authenticated(session, portal):
    """Whether the session still renews its token: always one request (the pool and the logins rely on it), whose
    claims the next reads on the session reuse."""
    try:
        return bool(Api(session, portal).renew().get("id"))
    except (RuntimeError, RequestException):
        return False


# -- helpers -------------------------------------------------------------------


def _date(value):
    return value[:10] if value else None


def _br_date(value):
    try:
        moment = datetime.fromisoformat(value[:19])
    except (TypeError, ValueError):
        return value or None
    return f"{moment:%d} {MONTHS[moment.month - 1]} {moment:%Y}"


def _time(value):
    return value[11:16] if value and len(value) >= 16 else None


def _text(value):
    return " ".join(str(value or "").split())


# -- panel ---------------------------------------------------------------------


def parse_buckets(items):
    return [
        {
            "index": item["idAgrupamentoProcessoTarefa"],
            "label": _text(item["nomeAgrupamentoTarefa"]),
            "count": item["quantidadeProcessos"],
        }
        for item in sorted(items, key=lambda item: item.get("ordem", 0))
    ]
