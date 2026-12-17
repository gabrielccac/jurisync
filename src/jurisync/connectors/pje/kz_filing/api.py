"""The PJe-JT (KZ) REST calls a draft of a petição inicial needs: domain reads, the draft's reads and its writes.

Every call goes to ``/pje-comum-api/api`` on the session the login opened (cookies ``access_token``, ``refresh_token``
and ``Xsrf-Token``), with the ``X-XSRF-TOKEN`` header carrying the cookie's value. A 401 renews the token once
(``/pje-seguranca/api/token/refresh``) and repeats the call once: the portal refused it before doing anything. Any
other failure is never repeated here, a write least of all.

The shapes below come from the read-only mapping of TRT5 1º grau and from the public bundle of the app
(``pjekz``): ``POST /processos/dadosiniciaisautuacao/`` creates, ``PUT /processos/{id}?alteracaoParcial=true`` saves
the whole process back, ``POST .../partes/porParteAdvogados`` takes ``{idParteProcessuals, idAdvogados}`` and
``PATCH /processos/naoprotocolados/remover`` takes the list of IDs. The protocol (``PUT /processos/{id}/protocolo``)
and every signature are out of this module on purpose: nothing here files.
"""

import base64
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.kz import API, TOKEN, forget_notices
from jurisync.core.errors import NotFound, PortalError, PortalUnavailable
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.http import IMPERSONATE, TIMEOUT, log_request
from jurisync.core.mcp import sanitize_diagnostics
from jurisync.core.session_pool import SessionExpired

logger = logging.getLogger(__name__)

WRITE_TIMEOUT = 120  # an upload of a PDF in base64 takes longer than a read
MAX_PORTAL_MESSAGE = 300
XSRF_COOKIE = "xsrf-token"
TRAILING_ID = re.compile(r"(\d+)\D*$")


def _cookie(session: Any, name: str) -> str | None:
    """The value of the session's cookie ``name`` (case-insensitive); None when the login set none."""
    jar = getattr(getattr(session, "cookies", None), "jar", None)
    if jar is not None:
        for cookie in jar:
            if str(cookie.name).lower() == name:
                return cookie.value
        return None
    cookies = getattr(session, "cookies", None) or {}
    for key, value in dict(cookies).items():
        if str(key).lower() == name:
            return value
    return None


def portal_message(response: Any) -> str:
    """The portal's own ``codigoErro``/``mensagem``, sanitized and bounded, for the error of a refused call."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts = [str(body.get(key) or "") for key in ("codigoErro", "mensagem")]
    text = " ".join(part for part in parts if part).strip()
    return sanitize_diagnostics(text)[:MAX_PORTAL_MESSAGE]


def created_id(response: Any) -> str:
    """The ID of a created draft: a number, an object with ``id`` or a text that ends with it."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, int) and not isinstance(body, bool):
        return str(body)
    if isinstance(body, dict) and str(body.get("id", "")).isdigit():
        return str(body["id"])
    match = TRAILING_ID.search(str(getattr(response, "text", "") or ""))
    if match is None:
        raise PortalError("O PJe criou o rascunho sem devolver o número; confira em Não Protocolados.")
    return match.group(1)


class RegistrationNeedsHuman(FilingNeedsHuman):
    """A hosted run never writes to a person's register: the lawyer does it in the portal."""


@dataclass(frozen=True)
class PendingPage:
    rows: list[dict]
    pages: int | None = None


class KzFilingApi:
    """One portal's REST API on an authenticated session, for the draft flow only."""

    def __init__(
        self, session: Any, portal: str, *, timeout: float = TIMEOUT, draft_only: bool = False, read_only: bool = False
    ) -> None:
        self.session = session
        self.config = portals.pje(portal)
        if not self.config.kz:
            raise ValueError("This portal is not a PJe-JT (KZ) portal")
        self.origin = f"https://{self.config.host}"
        self.timeout = timeout
        self.draft_only = draft_only
        self.read_only = read_only
        self._user: int | None = None
        self.requests = 0

    # -- transport -----------------------------------------------------------------------------------------------

    def _headers(self, body: bool) -> dict[str, str]:
        # The pjekz app's own headers: TRT5 refused a PUT without Origin as a CORS/permission error (ARQ-516, 12/2026).
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": self.origin,
            "Referer": f"{self.origin}/pjekz/",
        }
        if body:
            headers["Content-Type"] = "application/json"
        token = _cookie(self.session, XSRF_COOKIE)
        if token:
            headers["X-XSRF-TOKEN"] = token
        return headers

    def _send(self, method: str, url: str, params: dict | None, data: str | None, timeout: float) -> Any:
        if self.read_only and (method != "GET" or data is not None):
            raise ValueError("A leitura de Não Protocolados no KZ aceita apenas GET sem corpo.")
        call: Callable[..., Any] = getattr(self.session, method.lower())
        if method != "GET":
            forget_notices(self.session)  # a write may change the expedientes the reads keep for a while
        self.requests += 1
        response = call(
            url,
            params=params,
            data=data,
            headers=self._headers(data is not None),
            impersonate=IMPERSONATE,
            allow_redirects=False,
            timeout=timeout,
        )
        log_request(method, self._log_url(url), response.status_code)
        return response

    def _log_url(self, url: str) -> str:
        return re.sub(r"(/passaporte/)[^/]+", r"\1<documento>", url)

    def _error_message(self, path: str, response: Any) -> str:
        return (
            "" if path.startswith(("/pessoas/", "/enderecos", "/escritoriosadvocacia/")) else portal_message(response)
        )

    def refresh(self) -> dict[str, Any]:
        """Renew the token cookies; the claims of the new token (``id`` is the logged-in user's person)."""
        response = self._send("GET", self.origin + TOKEN, None, None, self.timeout)
        if response.status_code not in (200, 201):
            raise SessionExpired(f"PJe token refresh returned HTTP {response.status_code}")
        try:
            token = response.json()["access_token"]
        except (ValueError, KeyError, TypeError):
            raise SessionExpired("PJe token refresh returned no token") from None
        return _claims(token)

    def call(
        self,
        method: str,
        path: str,
        *,
        label: str,
        params: dict | None = None,
        body: Any = None,
        allow: tuple[int, ...] = (),
        timeout: float | None = None,
    ) -> Any:
        """One call; a 401 renews the token and repeats it once. ``allow`` lists statuses returned, not raised."""
        if self.draft_only and method != "GET" and not path.startswith("/processos/"):
            raise RegistrationNeedsHuman(
                "O preparo hospedado exige que o advogado atualize o cadastro da parte no PJe."
            )
        url = self.origin + API + path
        data = None if body is None else json.dumps(body, ensure_ascii=False)
        wait = timeout or self.timeout
        response = self._send(method, url, params, data, wait)
        if response.status_code == 401:
            self.refresh()
            response = self._send(method, url, params, data, wait)
        status = response.status_code
        if 200 <= status < 300 or status in allow:
            return response
        if status == 401:
            raise SessionExpired(f"{label}: HTTP 401; a sessão expirou")
        if 300 <= status < 400 or status == 403:
            raise SessionExpired(f"{label}: HTTP {status}; a sessão foi recusada")
        message = self._error_message(path, response)
        if status == 404:
            raise NotFound(f"{label}: HTTP 404 {message}".strip())
        if status >= 500:
            raise PortalUnavailable(f"{label}: HTTP {status} {message}".strip())
        raise PortalError(f"{label}: HTTP {status} {message}".strip())

    def json(self, path: str, *, label: str, params: dict | None = None, allow: tuple[int, ...] = ()) -> Any:
        response = self.call("GET", path, label=label, params=params, allow=allow)
        if response.status_code in allow or response.status_code == 204 or not (response.text or "").strip():
            return None
        try:
            return response.json()
        except ValueError:
            raise PortalError(f"{label}: o PJe não devolveu JSON") from None

    # -- identity ------------------------------------------------------------------------------------------------

    @property
    def user(self) -> int:
        """The person ID of the logged-in lawyer (the token's ``id``)."""
        if self._user is None:
            claims = self.refresh()
            if not str(claims.get("id", "")).isdigit():
                raise PortalError("O token do PJe não traz o usuário.")
            self._user = int(claims["id"])
        return self._user

    # -- domain reads --------------------------------------------------------------------------------------------

    def jurisdictions(self) -> list[dict]:
        return self.json("/dominio/jurisdicoes", label="PJe jurisdições") or []

    def classes(self, jurisdiction: int) -> list[dict]:
        return (
            self.json(
                f"/dominio/classesjudiciais/jurisdicao/{jurisdiction}",
                params={"classeInicial": "true"},
                label="PJe classes",
            )
            or []
        )

    def has_public_entity(self, draft: str) -> bool:
        found = self.json(f"/processos/id/{draft}/partes/possuientespublicos", label="PJe ente público")
        if not isinstance(found, bool):
            raise PortalError("O PJe não confirmou se há ente público no processo.")
        return found

    def has_responsible_address(self) -> bool:
        addresses = self.json("/escritoriosadvocacia/responsaveis/enderecos", label="PJe endereço do advogado")
        return isinstance(addresses, list) and bool(addresses)

    def has_competence(self, draft: str) -> bool:
        # The lawyer chooses among multiple options when submitting in the portal.
        options = self.json(
            "/dominio/competencias",
            label="PJe competências",
            params={"idProcesso": draft, "conflitoCompetencia": "true"},
        )
        return isinstance(options, list) and bool(options)

    def party_types(self, judicial_class: int) -> dict:
        return self.json(f"/dominio/classesjudiciais/{judicial_class}/tipospartedospolos", label="PJe tipos de parte")

    def is_mandamus(self, class_code: str) -> bool:
        return (
            self.json(
                "/dominio/classesjudiciais/mandadoseguranca",
                label="PJe classe de mandado de segurança",
                params={"codigoClasseJudicial": class_code},
            )
            is True
        )

    def subjects(self, jurisdiction: int, judicial_class: int) -> list[dict]:
        params = {"idJurisdicao": str(jurisdiction), "idClasseJudicial": str(judicial_class)}
        return self.json("/dominio/assuntos", params=params, label="PJe assuntos") or []

    def initial_petition_type(self) -> int:
        found = self.json(
            "/parametros/PARAMETRO_ID_TIPO_PETICAO_INICIAL", params={"opcional": "false"}, label="PJe parâmetro"
        )
        value = str((found or {}).get("valorVariavel", ""))
        if not value.isdigit():
            raise PortalError("O PJe não informou o tipo de documento da petição inicial.")
        return int(value)

    def natural_person(self, cpf: str, *, register: bool = False) -> dict | None:
        """The registered person of ``cpf`` (``/pessoas/fisicas/cpf/{cpf}``).

        TRT5 (live run, 12/2026) answers a CPF it has not registered with HTTP 500 "Pessoa física não encontrada".
        With ``register``, such a person is registered from the Receita Federal's data, as the autuação screen does
        (``POST /pessoas/fisicas`` with ``{cpf, consulente}``), and read again."""
        label = "PJe pessoa física"
        response = self.call("GET", f"/pessoas/fisicas/cpf/{cpf}", label=label, allow=(204, 404, 500))
        text = (response.text or "").strip()
        if response.status_code == 200 and text:
            return _first(response.json())
        missing = response.status_code in (204, 404) or "nao encontrada" in _folded(text)
        if not missing:
            raise PortalUnavailable(f"{label}: HTTP {response.status_code}")
        if not register:
            return None
        self.call("POST", "/pessoas/fisicas", label="PJe cadastro pela Receita", body={"cpf": cpf, "consulente": {}})
        return self.natural_person(cpf)

    def legal_person(self, cnpj: str) -> dict | None:
        found = self.json("/pessoas/juridicas", params={"cnpj": cnpj}, label="PJe pessoa jurídica", allow=(404,))
        return _first(found)

    def addresses(self, person: int) -> list[dict]:
        found = self.json(f"/pessoas/{person}/enderecos", label="PJe endereços", allow=(404,))
        if isinstance(found, dict):
            found = found.get("resultado")
        return found if isinstance(found, list) else []

    def lawyer(self, person: int) -> dict:
        return self.json(f"/pessoas/fisicas/advogados/{person}", label="PJe cadastro OAB") or {}

    def priorities(self) -> list[dict]:
        return (
            self.json(
                "/dominio/prioridadesprocessuais/listar", params={"ativo": "true"}, label="PJe prioridades disponíveis"
            )
            or []
        )

    # -- the draft's reads ---------------------------------------------------------------------------------------

    def process(self, draft: str) -> dict:
        return self.json(f"/processos/id/{draft}", label="PJe rascunho")

    def parties(self, draft: str) -> dict:
        return self.json(f"/processos/id/{draft}/partes", label="PJe partes") or {}

    def draft_subjects(self, draft: str) -> list[dict]:
        return self.json(f"/processos/id/{draft}/assuntos", label="PJe assuntos do rascunho") or []

    def party_address(self, draft: str, party: int) -> int | None:
        return self.json(f"/processos/id/{draft}/partes/{party}/enderecos", label="PJe endereço do processo")

    def draft_priorities(self, draft: str) -> list[dict]:
        return self.json(f"/processos/id/{draft}/prioridades", label="PJe prioridades do rascunho") or []

    def documents(self, draft: str) -> list[dict]:
        found = self.json(f"/processos/id/{draft}/documentos", label="PJe documentos", allow=(404,))
        if isinstance(found, dict):
            found = found.get("resultado")
        return found if isinstance(found, list) else []

    def document_structure(self, draft: str) -> dict:
        """The autuação's document structure (``estruturasDocumento`` of the minuta's parameters), sent with the
        petition as the app does."""
        found = self.json(f"/processos/id/{draft}/documentos/minuta/U/parametros", label="PJe parâmetros da minuta")
        structures = (found or {}).get("estruturasDocumento") or []
        if len(structures) != 1 or not isinstance(structures[0], dict) or not structures[0].get("id"):
            raise PortalError("O PJe não informou uma única estrutura para a petição inicial.")
        return structures[0]

    def attachment_types(self, draft: str) -> dict[int, str]:
        """{type ID: name} of the document types an attachment of this autuação takes (``tiposDocumentoProcessoRecurso``
        of the minuta's parameters, ``documentoAnexo``); the ID is the ``tipo.id`` the app sends as ``idTipo``."""
        found = self.json(f"/processos/id/{draft}/documentos/minuta/U/parametros", label="PJe parâmetros da minuta")
        types: dict[int, str] = {}
        for row in (found or {}).get("tiposDocumentoProcessoRecurso") or []:
            kind = row.get("tipo") if isinstance(row, dict) else None
            if isinstance(kind, dict) and row.get("documentoAnexo") and str(kind.get("id", "")).isdigit():
                types[int(kind["id"])] = str(kind.get("nomeTipoProcessoDocumento") or "").strip()
        return types

    def main_draft_document(self, draft: str) -> dict | None:
        """The petition being drafted (``minuta/U/metadados``); None when there is none yet."""
        found = self.json(f"/processos/id/{draft}/documentos/minuta/U/metadados", label="PJe minuta", allow=(404,))
        return found if isinstance(found, dict) else None

    def pending(self, draft: str) -> list[dict]:
        """Não Protocolados rows of this draft (empty once it is removed)."""
        page = self.pending_page(1, 10, draft=draft)
        return [row for row in page.rows if str(row.get("id")) == str(draft)]

    def pending_page(self, page: int, size: int, *, draft: str | None = None) -> PendingPage:
        params = {"pagina": str(page), "tamanhoPagina": str(size)}
        if draft is not None:
            params["idProcesso"] = draft
        found = self.json("/processos/naoprotocolados", params=params, label="PJe não protocolados")
        if found is None:
            return PendingPage([], 0)
        pages = None
        rows = found
        if isinstance(found, dict):
            count = found.get("qtdPaginas")
            pages = count if type(count) is int and count >= 0 else None
            rows = found.get("resultado")
            # KZ omits resultado on empty and out-of-range pages. The filtered filing read also accepts
            # older envelopes without pagination metadata, as it did before the survey shared this parser.
            if rows is None and (found.get("totalRegistros") == 0 or pages is not None and page > pages):
                return PendingPage([], pages)
        if draft is not None and not rows:
            return PendingPage([], pages)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise PortalError("O PJe não apresentou a lista de Não Protocolados.")
        return PendingPage(rows, pages)

    # -- writes (never repeated here) ----------------------------------------------------------------------------

    def create(self, body: dict) -> str:
        response = self.call("POST", "/processos/dadosiniciaisautuacao/", body=body, label="PJe criar rascunho")
        return created_id(response)

    def add_subject(self, draft: str, subject: dict, principal: bool) -> None:
        body = {"idProcesso": int(draft), "assunto": subject, "principal": principal}
        self.call("POST", f"/processos/id/{draft}/assuntos/", body=body, label="PJe incluir assunto")

    def add_party(self, draft: str, body: dict) -> None:
        self.call("POST", f"/processos/id/{draft}/partes/", body=body, label="PJe incluir parte")

    def add_lawyers(self, draft: str, parties: list[int], lawyers: list[int]) -> None:
        body = {"idParteProcessuals": parties, "idAdvogados": lawyers}
        self.call("POST", f"/processos/id/{draft}/partes/porParteAdvogados", body=body, label="PJe incluir advogado")

    def add_priority(self, draft: str, person: int, priority: int) -> None:
        body = {"idProcesso": int(draft), "idPessoa": person, "prioridadeProcessual": {"id": priority}}
        self.call("POST", f"/processos/id/{draft}/prioridades/", body=body, label="PJe incluir prioridade")

    def save_process(self, process: dict) -> None:
        self.call(
            "PUT",
            f"/processos/{process['id']}",
            params={"alteracaoParcial": "true"},
            body=process,
            label="PJe alterar rascunho",
        )

    def save_main_document(self, draft: str, document: dict) -> dict:
        response = self.call(
            "POST",
            f"/processos/id/{draft}/documentos/minuta/U/metadados",
            body=document,
            label="PJe salvar petição",
            timeout=WRITE_TIMEOUT,
        )
        return _object(response)

    def save_attachment(self, draft: str, document: dict) -> dict:
        response = self.call(
            "POST", f"/processos/id/{draft}/documentos/", body=document, label="PJe salvar anexo", timeout=WRITE_TIMEOUT
        )
        return _object(response)

    def remove(self, drafts: list[int]) -> None:
        self.call("PATCH", "/processos/naoprotocolados/remover", body=drafts, label="PJe remover rascunho")

    def remove_attachments(self, draft: str, documents: list[int]) -> None:
        self.call("PATCH", f"/processos/id/{draft}/documentos", body=documents, label="PJe remover anexos da minuta")

    def remove_main_document(self, draft: str, document: int) -> None:
        self.call("DELETE", f"/processos/id/{draft}/documentos/id/{document}", label="PJe remover minuta")


def _claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, IndexError, AttributeError):
        raise SessionExpired("PJe token refresh returned an unreadable token") from None


def _first(found: Any) -> dict | None:
    if isinstance(found, dict) and isinstance(found.get("resultado"), list):
        found = found["resultado"]
    if isinstance(found, list):
        return found[0] if found and isinstance(found[0], dict) else None
    return found if isinstance(found, dict) and found else None


def _object(response: Any) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _folded(value: str) -> str:
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFKD", value.lower()) if not unicodedata.combining(c))
