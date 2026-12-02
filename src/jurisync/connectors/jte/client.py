"""JTe (Justiça do Trabalho Eletrônica): the public PJe-JT consulta API of each TRT, read without login.

The JTe app (``jte.csjt.jus.br``) sends its session-de-julgamento screen to the PJe consulta of the regional court
(``https://pje.trtN.jus.br/consultaprocessual/pautas``); that page reads ``/pje-consulta-api/api`` on the same host:

- ``GET orgaosjulgadores?somenteOJCs=true``: the court's órgãos julgadores (turmas and seções in the 2nd degree, varas
  in the 1st);
- ``GET audiencias?idOj=&data=AAAA-MM-DD&pagina=&tamanhoPagina=``: the pauta of one órgão on one day (sessão de
  julgamento in the 2nd degree, audiências in the 1st), paged, with ``totalRegistros`` and ``qtdPaginas``;
- ``GET processos/dadosbasicos/{20 digits}``: the public basic data of a process (class, órgão, sigilo).

Every call carries ``X-Grau-Instancia`` (1 or 2). Nothing here logs in or posts: the app's own ``/mobileservices``
endpoints (encrypted payloads behind an AWS WAF token) and the process details (behind a CAPTCHA) stay out, and so
does the oral-argument sign-up (``sustentação oral``), which is a write. See ``docs/connectors/jte.md``.
"""

import re
from typing import Any, TypeGuard

from curl_cffi import requests

from jurisync import portals
from jurisync.core import cnj
from jurisync.core.errors import InputError, NotFound, NotSupported, PortalError, PortalUnavailable
from jurisync.core.http import IMPERSONATE, TIMEOUT, log_request, require_url

LABEL = "JTe"
API = "/pje-consulta-api/api/"
INSTANCES = {"1g": "1", "2g": "2"}
PAGE_SIZE = 100  # the API accepts larger pages; 100 keeps one answer well under the response budget
LABOR_JUSTICE = "5"  # CNJ "J" segment of the Justiça do Trabalho
# Fixed allowlist, independent of the registry: a registry entry can never steer a request to another host.
HOSTS = frozenset(f"pje.trt{region}.jus.br" for region in range(1, 25))
# A process number in a path never reaches the log (docs/padroes.md, section 7).
PROCESS_IN_PATH = re.compile(r"(?<=/)\d{20}(?=/|$|\?)")
WAF_STEP = (
    "o TRT respondeu com a verificação anti-robô (AWS WAF) e não com a API pública; tente mais tarde ou consulte "
    "no portal do TRT. Não repita em sequência."
)


def tribunals() -> dict[str, str]:
    """``{"trt5": "pje.trt5.jus.br", ...}``: the TRTs registered in ``portals.py``."""
    return portals.labor_hosts()


def tribunal_key(value: str) -> str:
    """``"trt5"`` from ``"TRT5"``, ``"trt-5"``, ``"5"`` or ``"05"``; InputError/NotSupported otherwise."""
    text = "".join(value.split()).lower().replace("-", "")
    number = text.removeprefix("trt")
    if not number.isdigit() or not 1 <= int(number) <= 24:
        raise InputError(f"tribunal must be a TRT, e.g. trt5 (got {value!r})")
    key = f"trt{int(number)}"
    if key not in tribunals():
        known = ", ".join(sorted(tribunals(), key=lambda name: int(name[3:])))
        raise NotSupported(f"{key.upper()} is not registered for the JTe consulta yet; registered: {known}")
    return key


def tribunal_of(number: str) -> str:
    """The TRT key of a CNJ number of the Justiça do Trabalho (``J`` = 5, ``TR`` = the region)."""
    masked = cnj.mask(number)
    parts = cnj.parse(masked) if masked else None
    if parts is None:
        raise InputError("processNumber must be a CNJ number (NNNNNNN-DD.AAAA.5.TR.OOOO)")
    if parts[3] != LABOR_JUSTICE:
        raise InputError("processNumber is not of the Justiça do Trabalho (segment J must be 5)")
    if parts[4] == "00":
        raise NotSupported("the TST is outside the JTe consulta of this connector; use the PJe tools for the TST")
    return tribunal_key(parts[4])


def instance_code(instance: str) -> str:
    try:
        return INSTANCES[instance]
    except KeyError:
        raise InputError(f"instance must be one of {', '.join(INSTANCES)}") from None


def open_session() -> requests.Session:
    return requests.Session(impersonate=IMPERSONATE)


def url(tribunal: str, path: str) -> str:
    host = tribunals()[tribunal_key(tribunal)]
    return require_url(f"https://{host}{API}{path}", hosts=HOSTS, path_prefix=API, label=LABEL)


def logged_url(address: str) -> str:
    """The URL as it may be logged: a process number in the path becomes ``{process}``."""
    return PROCESS_IN_PATH.sub("{process}", address)


def _non_neg_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _message(payload: object) -> str:
    if isinstance(payload, dict):
        code, text = payload.get("codigoErro"), payload.get("mensagem")
        return " ".join(str(part) for part in (code, text) if part is not None and part != "")
    return ""


def get(
    http: requests.Session,
    tribunal: str,
    instance: str,
    path: str,
    params: dict[str, str] | None = None,
    *,
    missing_ok: bool = False,
) -> Any:
    """The JSON answer of one GET on the consulta API; None for a 204 (no content) and, with ``missing_ok``, a 404.

    A 200 that carries the API's error shape (``codigoErro``) is a portal error, never an empty answer.
    """
    address = url(tribunal, path)
    headers = {"Accept": "application/json", "X-Grau-Instancia": instance_code(instance)}
    response = http.get(address, params=params, headers=headers, timeout=TIMEOUT, allow_redirects=False)
    log_request("GET", logged_url(address), response.status_code)
    status = response.status_code
    if status == 204:
        return None
    if "json" not in (response.headers.get("content-type") or "").lower():
        raise PortalUnavailable(f"{tribunal.upper()} answered {status} without JSON", next_step=WAF_STEP)
    try:
        payload = response.json()
    except ValueError:
        raise PortalError(f"{tribunal.upper()} answered {status} with JSON that does not parse") from None
    if status == 200:
        if isinstance(payload, dict) and payload.get("codigoErro") is not None:
            raise PortalError(f"{tribunal.upper()} answered an error: {_message(payload)}")
        return payload
    if status == 404 and missing_ok:
        return None
    message = _message(payload) or f"HTTP {status}"
    if status >= 500 or status == 429:
        raise PortalUnavailable(f"{tribunal.upper()} consulta failed: {message}")
    if status == 400:
        raise InputError(f"{tribunal.upper()} refused the request: {message}")
    if status == 404:
        raise NotFound(f"{tribunal.upper()}: {message}")
    raise PortalError(f"{tribunal.upper()} answered {status}: {message}")


def orgaos_julgadores(http: requests.Session, tribunal: str, instance: str) -> list[dict[str, Any]]:
    payload = get(http, tribunal, instance, "orgaosjulgadores", {"somenteOJCs": "true"})
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise PortalError(f"{tribunal.upper()} órgãos julgadores: unexpected answer")
    return [row for row in payload if isinstance(row, dict)]


def pauta_page(
    http: requests.Session, tribunal: str, instance: str, orgao_id: int, day: str, page: int
) -> dict[str, Any]:
    """One page of the pauta of ``orgao_id`` on ``day`` (ISO date), checked: ``totalRegistros`` and ``qtdPaginas``
    are integers and a page of a non-empty pauta carries its ``resultado`` list. A 204 is an empty day."""
    params = {"pagina": str(page), "tamanhoPagina": str(PAGE_SIZE), "idOj": str(orgao_id), "data": day}
    payload = get(http, tribunal, instance, "audiencias", params)
    if payload is None:
        return {"pagina": page, "qtdPaginas": 0, "totalRegistros": 0, "resultado": []}
    if not isinstance(payload, dict):
        raise PortalError(f"{tribunal.upper()} pauta: unexpected answer")
    total, pages, rows = payload.get("totalRegistros"), payload.get("qtdPaginas"), payload.get("resultado")
    if not _non_neg_int(total) or not _non_neg_int(pages):
        raise PortalError(f"{tribunal.upper()} pauta: the answer has no page counts")
    if total > 0 and pages == 0:
        raise PortalError(f"{tribunal.upper()} pauta: inconsistent page counts ({total} rows, 0 pages)")
    if rows is None:
        if total != 0 or pages != 0:
            raise PortalError(f"{tribunal.upper()} pauta: page {page} of {pages} came without its rows")
        return payload
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise PortalError(f"{tribunal.upper()} pauta: resultado is not a list of hearings")
    if total and page <= pages and not rows:
        raise PortalError(f"{tribunal.upper()} pauta: page {page} of {pages} came without its rows")
    return payload


def basic_data(http: requests.Session, tribunal: str, instance: str, number: str) -> list[dict[str, Any]]:
    """The public basic data of a process in one instance; [] when that instance does not know it."""
    payload = get(http, tribunal, instance, f"processos/dadosbasicos/{cnj.digits(number)}", missing_ok=True)
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise PortalError(f"{tribunal.upper()} dados básicos: unexpected answer")
    return [row for row in payload if isinstance(row, dict)]
