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
"""

import base64
import json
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
        response = self._get(API + path, params, label=label)
        if response.status_code == 204:
            return response
        if response.status_code == 401:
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
        """Identity of the logged-in user (``id``, ``instancia``); also renews the session's token cookies."""
        if self._claims is None:
            response = self._get(TOKEN, label="PJe token")
            if response.status_code not in (200, 201):
                raise RuntimeError(f"PJe token refresh returned HTTP {response.status_code}; not logged in")
            try:
                payload = response.json()["access_token"].split(".")[1]
                self._claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            except (ValueError, KeyError, IndexError, AttributeError):
                raise RuntimeError("PJe token refresh returned no usable token") from None
        return self._claims

    @property
    def user(self):
        return self.claims["id"]

    @property
    def instance(self):
        return self.claims.get("instancia") or {"1g": 1, "2g": 2}.get(self.config.instance, 1)


def is_authenticated(session, portal):
    try:
        return bool(Api(session, portal).claims.get("id"))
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
