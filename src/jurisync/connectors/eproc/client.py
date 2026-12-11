"""Read-only eproc client: the route allowlist, the guarded request, the login and the panel's links.

The browser is used only for login. All portal reads happen through the
transferred cookie jar while this module enforces the small observed route
surface. The reads themselves live in ``notices`` (intimação queues), ``counters`` (panel counters), ``hearings``
(audiência lists), ``report`` (Relação de Processos) and ``process`` (one process); ``main`` is their CLI.
"""

import argparse
import json
import re
import sys
import warnings
from contextlib import contextmanager, redirect_stdout
from typing import cast
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from curl_cffi.requests.exceptions import RequestException

from jurisync import customers, portals
from jurisync.connectors.eproc import arvore
from jurisync.connectors.eproc.auth import login, portal_totp_account
from jurisync.connectors.eproc.certificate import cert_login
from jurisync.connectors.eproc.parsers import PRAZO_FILTER
from jurisync.core import credentials
from jurisync.core.http import IMPERSONATE, TIMEOUT, enable_request_logging, log_request, require_url
from jurisync.core.redaction import drop_keys
from jurisync.core.session_pool import MissingLogin, SessionExpired
from jurisync.customers import load_env_file

# Read-only citation/intimation queues, keyed by the tool's `queue` argument.
# The panel advertises which of these a deployment exposes; the extra kinds are
# the same "process list" layout as pending/open_deadlines.
QUEUE_KINDS = {
    "open_deadlines": "citacao_intimacao_prazo_aberto_listar",
    "pending": "citacao_intimacao_pendente_listar",
    "pending_urgent": "citacao_intimacao_pendente_listar_urgente",
    "pending_agreement": "citacao_intimacao_pendente_listar_acordo",
    "art334": "citacao_art334_pendente_listar",
    "expired_deadline": "citacao_intimacao_decurso_prazo_listar",
    "hearing_notice": "intimacao_de_pauta_listar",
    # Parts of the open-deadline queue: the urgent deadlines (``urgente=true``) and those expiring today
    # (``vence_hoje=S``), each a link of its own in the panel.
    "urgent": "citacao_intimacao_prazo_aberto_listar",
    "due_today": "citacao_intimacao_prazo_aberto_listar",
}
QUEUE_ACTIONS = set(QUEUE_KINDS.values())
# The narrowed links of the open-deadline queue (``parsers.LINK_VARIANTS``).
QUEUE_VARIANTS = {"urgent": "urgente", "due_today": "vence_hoje"}
# Where the queue links sit in the panel's "citacao/intimacao" state payload (TJSP and other multi-context panels
# draw the counters through an ajax call instead of static links).
STATE_LINKS = {
    "open_deadlines": "intimacaoAberto",
    "pending": "intimacaoPendente",
    "pending_urgent": "intimacaoPendenteUrgente",
    "pending_agreement": "intimacaoPendenteAcordo",
    "art334": "citacaoArt334",
    "expired_deadline": "decursoPrazo",
    "hearing_notice": "intimacaoPauta",
    "urgent": "intimacaoAbertoUrgente",
}
PROCESS_REPORT_ACTION = "relatorio_processo_procurador_listar"
# The panel's lists of upcoming audiências: hearings, and conciliation hearings.
HEARING_LISTS = {"audiencia": "audiencia_futura_listar", "conciliacao": "audiencia_futura_conciliacao_listar"}
# The panel's audiência lists by the tool's ``situation``, each with its conciliation twin.
HEARING_SITUATIONS = {
    "upcoming": HEARING_LISTS,
    "held": {"audiencia": "audiencia_realizada_listar", "conciliacao": "audiencia_realizada_conciliacao_listar"},
    "not_held": {
        "audiencia": "audiencia_nao_realizada_listar",
        "conciliacao": "audiencia_nao_realizada_conciliacao_listar",
    },
}
HEARING_ACTIONS = {action for lists in HEARING_SITUATIONS.values() for action in lists.values()}


# Consulta Processual (eproc_search_processes): its page, and the lookups its Consultar button posts, one per search
# type (the tipoPesquisa option's data-acaoConsultaAssinada). Court-wide reads, kept out of READ_ACTIONS and
# AJAX_ACTIONS so that only the search, which names them, reaches them.
SEARCH_ACTION = "processo_consultar"
SEARCH_AJAX_ACTIONS = {
    "processos_consulta_por_nome_parte",
    "processos_consulta_por_documento_identificacao",
    "processos_consulta_por_oab",
    "processos_consulta_por_originario",
}
READ_ACTIONS = QUEUE_ACTIONS | {
    PROCESS_REPORT_ACTION,
    "painel_adv_listar",
    "painel_advogado_listar",  # TNU names its lawyer panel this way (auth.PANEL_MARKERS)
    "processo_pesquisa_rapida",
    "processo_selecionar",
    "processo_consulta_listar",
    "acessar_documento",
    "acessar_documento_implementacao",
    "processo_selecionar_pagina",  # TJRS pages the event table through the process page instead of ajax
    "processo_montar_informacoes_adicionais",  # the process page's "Informações Adicionais" (do_log=0)
    "audiencia_listar",  # the process' audiências
    "exame_listar",  # the process' perícias (JFRS)
    *HEARING_ACTIONS,
    arvore.TREE_ACTION,  # lists the documents only; "Download Completo" schedules a job and stays out
    # Lists of eproc/listas.py: the list pages only, never their row links or buttons.
    "caixa_mensagem_listar",
    "eprocsysadm_listar",
    "peticao_inicial_preparada_listar",
    "movimentacao_preparada_listar",
    "guia_pagamento_custas_gerados_listar",
    "guia_pagamento_depositos_judiciais_gerados_listar",
}
# Where the quick search sends a number the instance does not hold (TJMG 2G, TRF2 2G, 16/11/2026); fetch_process never
# follows it.
NOT_FOUND_ACTION = SEARCH_ACTION
AJAX_ACTIONS = {"montar_tabela_eventos_filtrados", "retornar_citacao_intimacao_estado", "listar_painel_advogado"}


def controller_path(config, *, ajax=False):
    """The portal's controller script under its own application root (/eprocV2/ at TRF4, /eproc/ at TRF6)."""
    return f"{config.root}{'controlador_ajax.php' if ajax else 'controlador.php'}"


def require_route(value, actions=READ_ACTIONS, *, ajax=False, portal):
    """Validate a portal URL discovered from authenticated HTML."""
    config = portals.eproc(portal)
    require_url(
        value,
        hosts={config.host},
        path=controller_path(config, ajax=ajax),
        label="eproc",
        allow_fragment=False,
    )
    action = _route_action(value, ajax=ajax)
    if action not in actions:
        raise RuntimeError(f"Unexpected eproc read action: {action or 'missing'}")
    return value


def _decode(response):
    content = getattr(response, "content", b"")
    if isinstance(content, str):
        return content
    return content.decode("iso-8859-1", errors="replace")


def classify_body(body):
    lowered = body.casefold()
    with warnings.catch_warnings():
        # The panel's counters answer XML; it is only searched for a login form here.
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(body, "html.parser")
    if soup.select_one("#username, [name='username'], [name=\"username\"]") or any(
        token in lowered
        for token in (
            "keycloak",
            "sessão expirada",
            "sessao expirada",
            "login eproc",
        )
    ):
        return "session_expired"
    # Subject options can contain "não autorizado" without indicating an access failure.
    for node in soup.select("script, style, option"):
        node.decompose()
    lowered = soup.get_text(" ", strip=True).casefold()
    if any(
        token in lowered
        for token in (
            "código de segurança inválido",
            "codigo de seguranca invalido",
            "sem acesso ao documento",
            "acesso negado",
            "access denied",
            "não autorizado",
            "nao autorizado",
        )
    ):
        return "access_denied"
    return None


def _response_error(response, body=""):
    state = classify_body(body)
    if state:
        return state
    if getattr(response, "status_code", 0) != 200:
        return f"http_{response.status_code}"
    return None


def send(
    session, method, url, *, data=None, ajax=False, portal, headers=None, stream=False, actions=None, multipart=None
):
    """The one guarded request to the portal: allowlisted route, no redirects, shared fingerprint and timeout.

    The route must be one of ``actions`` when the caller names them (the Consulta Processual search does, and only it
    reaches SEARCH_ACTION and SEARCH_AJAX_ACTIONS), else of READ_ACTIONS or AJAX_ACTIONS."""
    if actions is None:
        actions = AJAX_ACTIONS if ajax else READ_ACTIONS
    require_route(url, actions, ajax=ajax, portal=portal)
    try:
        response = session.request(
            method,
            url,
            data=data,
            headers={"Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8", **(headers or {})},
            allow_redirects=False,
            impersonate=IMPERSONATE,
            timeout=TIMEOUT,
            **({"stream": True} if stream else {}),
            **({"multipart": multipart} if multipart is not None else {}),
        )
    except RequestException:
        raise RuntimeError("eproc request failed") from None
    log_request(method, url, getattr(response, "status_code", None))
    return response


def request(session, method, url, *, data=None, ajax=False, portal, actions=None):
    response = send(session, method, url, data=data, ajax=ajax, portal=portal, actions=actions)
    return response, _decode(response)


def fetch(session, method, url, *, data=None, ajax=False, portal, actions=None):
    """``(body, error)`` of one read; a login page expires the session (nothing was opened: the read can be repeated)."""
    response, body = request(session, method, url, data=data, ajax=ajax, portal=portal, actions=actions)
    error = _response_error(response, body)
    if error == "session_expired":
        raise SessionExpired("eproc session expired")
    return body, error


def _credentials(portal):
    config = portals.eproc(portal)
    username, password = config.env("USERNAME"), config.env("PASSWORD")
    if not username or not password:
        raise MissingLogin(f"Set {config.env_name('USERNAME')} and {config.env_name('PASSWORD')} in .env")
    return username, password


def uses_a3(portal):
    """<PREFIX>_AUTH=a3 for one portal, EPROC_AUTH=a3 for all, or ``a3_totp`` declared in the customer's
    portals.toml: log in with the A3 token instead of the password."""
    config = portals.eproc(portal)
    if (config.env("AUTH") or credentials.env("EPROC_AUTH")).strip().lower() == "a3":
        return True
    return customers.declared_method(config) == "a3_totp"


def auth_method(portal):
    """How this install logs in to the portal: the A3 token (``uses_a3``); else the method the customer's
    ``portals.toml`` declares (a ``certificate_*`` method logs in with the A1, any other with the password); without a
    declaration, the A1 where the portal opts in with ``<PREFIX>_CERT=true`` and the password otherwise."""
    config = portals.eproc(portal)
    if uses_a3(portal):
        return "a3_totp"
    declared = customers.declared_method(config)
    if declared:
        return declared
    return "certificate_totp" if config.uses_certificate() else "browser_totp"


def authenticate(portal):
    config = portals.eproc(portal)
    certificate = uses_a3(portal)
    if certificate:
        from jurisync.core import a3 as token

        token.require_ready()
    if certificate and not (config.env("USERNAME") and config.env("PASSWORD")):
        from jurisync.connectors.eproc import a3

        return a3.login(portal)
    if auth_method(portal).startswith("certificate"):
        return cert_login(portal)
    username, password = _credentials(portal)
    account = portal_totp_account(portal)
    # The classic form takes the password alone ("Entrar") or the password plus the certificate ("Certificado
    # Digital"); the certificate route is taken only with <PREFIX>_AUTH=a3. Log in over HTTP when the portal shows the
    # classic form (nothing sent otherwise); a headless browser hangs on the certificate picker.
    from jurisync.connectors.eproc import http_login

    try:
        return http_login.login(username, password, account, portal=portal, certificate=certificate)
    except http_login.NotClassicLogin:
        pass
    if certificate:
        from jurisync.connectors.eproc import a3

        try:
            return a3.login(portal, classic=False)  # the password goes with the certificate: never without it
        except a3.NoKeycloakCertificate:
            pass  # classic form behind a bot challenge (TRF6): the browser posts the password, then the token
    return login(username, password, account, portal=portal, certificate=certificate)


@contextmanager
def session_context(session, panel_html, panel_url, *, portal):
    """``(session, panel_html, panel_url)``: the caller's, or a login of its own closed when the block ends."""
    if session is not None:
        yield session, panel_html, panel_url
        return
    session, panel_html, panel_url = authenticate(portal)
    try:
        yield session, panel_html, panel_url
    finally:
        session.close()


def _panel_endpoint(panel, queue):
    action = QUEUE_KINDS.get(queue)
    if action is None:
        raise ValueError(f"queue must be one of {', '.join(QUEUE_KINDS)}")
    endpoint = (panel.get("queues") or {}).get(queue) or (panel.get("actions") or {}).get(action)
    if not endpoint:
        raise RuntimeError(f"Authenticated panel did not expose the {queue} queue")
    return endpoint


def _state_endpoint(session, panel, queue, *, panel_url, portal):
    """The queue link the panel's own state payload advertises for the logged-in user, or None.

    Some panels (TJSP) show the queue counters through ``retornar_citacao_intimacao_estado`` (JSON) and keep only a
    "deadlines expiring today" link in the page. The first state tab is the user's own context.
    """
    return _state_link(_state_links(session, panel, panel_url=panel_url, portal=portal), queue, portal)


def _state_links(session, panel, *, panel_url, portal):
    """The queue links of the user's own context in the panel's state payload, or None when it has none."""
    endpoint = panel.get("stateEndpoint") if isinstance(panel, dict) else None
    if not endpoint:
        return None
    target = urljoin(panel_url or portals.eproc(portal).base_url, endpoint)
    response, body = request(session, "GET", target, ajax=True, portal=portal)
    if _response_error(response, body):
        return None
    try:
        users = json.loads(body).get("usuarios") or []
        links = (users[0] if users else {}).get("links")
    except (ValueError, AttributeError):
        return None
    return links if isinstance(links, dict) else None


def _state_link(links, queue, portal):
    link = (links or {}).get(STATE_LINKS.get(queue))
    if not isinstance(link, str) or _route_action(urljoin(portals.eproc(portal).base_url, link)) != QUEUE_KINDS[queue]:
        return None
    if _variant(link) != QUEUE_VARIANTS.get(queue):
        return None
    return link


def _variant(link):
    """The narrowing parameter of a queue link (``urgente``, ``vence_hoje``), or None for the full list."""
    query = parse_qs(urlsplit(link).query)
    return next((name for name in QUEUE_VARIANTS.values() if name in query), None)


def _queue_endpoint(session, panel, queue, *, panel_url, portal):
    """The link of ``queue``: the panel's own link, else the one its state payload advertises; None without one."""
    if queue not in QUEUE_KINDS:
        raise ValueError(f"queue must be one of {', '.join(QUEUE_KINDS)}")
    variant = QUEUE_VARIANTS.get(queue)
    if variant:
        endpoint = ((panel.get("variants") or {}).get(QUEUE_KINDS[queue]) or {}).get(variant)
    else:
        try:
            endpoint = _panel_endpoint(panel, queue)
        except RuntimeError:
            endpoint = None
    # A narrowed link ("vence_hoje=S") lists only part of the queue; prefer the full link of the state payload.
    if (endpoint is None or _variant(endpoint) != variant) and queue in STATE_LINKS:
        endpoint = _state_endpoint(session, panel, queue, panel_url=panel_url, portal=portal) or endpoint
    if endpoint is None or _variant(endpoint) != variant:
        return None
    return endpoint


def _route_action(url, *, ajax=False):
    query = parse_qs(urlsplit(url).query)
    return query.get("acao_ajax" if ajax else "acao", [""])[0]


def _search_endpoint(panel_html, panel):
    if isinstance(panel, dict):
        value = panel.get("quickSearch")
        if isinstance(value, dict):
            action = value.get("action")
            method = str(value.get("method", "")).lower()
            fields = (value.get("numberField"), value.get("submitField"), value.get("returnField"))
            if (
                action
                and method == "post"
                and all(isinstance(field, str) and field for field in fields)
                and isinstance(value.get("returnValue"), str)
            ):
                return value
    raise RuntimeError("Authenticated panel did not expose a complete quick process search form")


REDACTED_KEYS = {"url", "href", "hash", "action", "requesturl", "request_url", "key", "event", "sameinstance"}


def _redact(value):
    """Remove adapter URLs and hashes from outward JSON."""
    return drop_keys(value, REDACTED_KEYS)


def _iso_date(value):
    """``dd/mm/aaaa[ hh:mm[:ss]]`` -> ``aaaa-mm-dd``; None when the text holds no date."""
    found = re.search(r"(\d{2})/(\d{2})/(\d{4})", value or "")
    return f"{found[3]}-{found[2]}-{found[1]}" if found else None


def main():
    # The reads import this module: load them only when the CLI runs.
    from jurisync.connectors.eproc.notices import list_notices
    from jurisync.connectors.eproc.process import fetch_process
    from jurisync.connectors.eproc.report import list_processes

    parser = argparse.ArgumentParser(description="Read eproc process data")
    subparsers = parser.add_subparsers(dest="command", required=True)
    queue = subparsers.add_parser("queue")
    queue.add_argument("--portal", choices=portals.keys("eproc"), required=True)
    queue.add_argument("--queue", choices=tuple(QUEUE_KINDS), help="omit for what needs attention")
    processes = subparsers.add_parser("processes", help="List Relação de Processos with default filters")
    processes.add_argument("--portal", choices=portals.keys("eproc"), required=True)
    processes.add_argument("--max-pages", type=int, default=1)
    processes.add_argument("--include-archived", action="store_true", default=None)
    processes.add_argument("--prazo", choices=tuple(PRAZO_FILTER))
    processes.add_argument("--latest-first", action="store_true")
    process = subparsers.add_parser("process")
    process.add_argument("--portal", choices=portals.keys("eproc"), required=True)
    process.add_argument("--process-number", required=True)
    process.add_argument("--scope", choices=("latest", "page"), default="page")
    process.add_argument("--document-id", action="append")
    process.add_argument("--inventory", choices=arvore.INVENTORY_MODES, default="auto")
    args = parser.parse_args()
    enable_request_logging()
    load_env_file(".env")
    with redirect_stdout(sys.stderr):
        if args.command == "queue":
            result = list_notices(args.queue, portal=args.portal)
        elif args.command == "processes":
            result = list_processes(
                portal=args.portal,
                max_pages=args.max_pages,
                include_archived=args.include_archived,
                prazo=args.prazo,
                latest_first=args.latest_first,
            )
        else:
            result = fetch_process(
                args.process_number,
                args.scope,
                args.document_id,
                portal=args.portal,
                inventory=args.inventory,
            )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not cast(dict[str, object], result).get("success"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
