"""A Não Protocolados draft opened, logged in, in the user's own browser, for a person to review it.

What was proven live on TRF5 1G (12/2026): in a clean browser, even from another IP, the court host's cookies of a
login made on the server, written with ``document.cookie`` (their ``path`` and ``secure``) on a page of that host that
sets none (``/robots.txt``), followed by the draft's own Não Protocolados link (``ca`` and ``cid``), open the draft
logged in.

``review_session`` finds that link in a dedicated login (the caller's ``fresh_opener`` session: never the pool's read
session, never the cookie cache) and keeps only the cookies of the portal's own host. The central SSO's cookies
(``sso.cloud.pje.jus.br``) stay out: they would open any PJe of the account. The login is not ended (the browser goes
on with it); the server's HTTP client is closed by the caller.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.filing.adapter import carries_token, translated
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.run import DEFAULT_PORTAL, WRITE_PORTALS, flow_portal
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core.errors import InputError, NotFound, PortalError

log = logging.getLogger(__name__)

# What ``document.cookie`` can write as it came: an RFC 6265 token for the name, cookie-octets (or the same quoted)
# for the value, a path without separators. Anything else is left out, never rewritten.
NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
VALUE = re.compile(r'"?[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*"?')
COOKIE_PATH = re.compile(r"/[\x21\x23-\x2b\x2d-\x3a\x3c-\x7e]*")


@dataclass(frozen=True)
class ReviewSession:
    draft_id: str
    origin: str  # https://<portal host>
    url: str = field(repr=False)  # the row's own link, with the portal's ca token: never in a repr or a log
    cookies: tuple[dict[str, Any], ...] = field(repr=False)


def handoff_portal(portal: str | None) -> str:
    """The portal of a handoff, checked before any login: a JSF PJe portal with a filing profile (``WRITE_PORTALS``).
    The same refusals as a deletion: a key of no PJe portal, a portal without the draft flow or without a profile."""
    key = DEFAULT_PORTAL if portal is None else portal  # an empty key is refused, never taken as the default
    try:
        portals.pje(key)
    except (KeyError, ValueError):
        raise InputError("O portal informado não é um portal do PJe; nada foi enviado.") from None
    if key not in WRITE_PORTALS:
        raise InputError("O rascunho só abre no navegador nos portais com perfil de protocolo (hoje, o TRF5 1º grau).")
    return flow_portal(key)


def check_identity(draft_id: str, cpf: str) -> None:
    """The draft's number and the author's CPF, checked before any login. The errors name the field, never its value."""
    if not re.fullmatch(r"\d{1,12}", draft_id or ""):
        raise InputError("draftId é o número do rascunho no PJe (só dígitos).")
    if not re.fullmatch(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}", cpf or ""):
        raise InputError("authorCpf deve ter os 11 dígitos do CPF do autor, com ou sem pontuação.")


def host_cookies(session: Any, host: str) -> list[dict[str, Any]]:
    """The session's cookies of exactly ``host`` (host-only or ``Domain=host``) that ``document.cookie`` can write;
    a parent domain's, the SSO's or any other host's are left out."""
    jar = getattr(getattr(session, "cookies", None), "jar", None) or ()
    kept, skipped = [], 0
    for cookie in jar:
        if (cookie.domain or "").lstrip(".").lower() != host.lower():
            continue
        path = cookie.path or "/"
        value = cookie.value or ""
        if not (NAME.fullmatch(cookie.name or "") and VALUE.fullmatch(value) and COOKIE_PATH.fullmatch(path)):
            skipped += 1
            continue
        kept.append({"name": cookie.name, "value": value, "path": path, "secure": bool(cookie.secure)})
    if skipped:
        log.info("draft handoff left out %d court cookie(s) document.cookie cannot write", skipped)
    return kept


def review_session(portal_key: str, session: Any, draft_id: str, *, cpf: str, name: str | None = None) -> ReviewSession:
    """The draft's Não Protocolados link and the court host's cookies of ``session``, a dedicated login.

    The draft must be listed once in a complete search by the author's CPF (with the author's whole name in the active
    pole when ``name`` is given), its row's link naming exactly ``draft_id`` and carrying the portal's ``ca`` token.
    """
    check_identity(draft_id, cpf)
    portal = portals.pje(portal_key)
    transport = PjeTransport(portal, session)
    with translated():
        found = PendingStep(transport).find(draft_id, cpf=cpf, name=name)
    if found is None:
        raise NotFound("O rascunho não aparece em Não Protocolados pelo CPF do autor; nada foi entregue.")
    if not carries_token(transport, found.url):
        raise PortalError("O PJe listou o rascunho sem o token do próprio link; nada foi entregue.")
    cookies = host_cookies(session, portal.host)
    if not cookies:
        raise PortalError("O login novo não deixou cookies do tribunal para entregar; nada foi entregue.")
    return ReviewSession(draft_id, f"https://{portal.host}", found.url, tuple(cookies))
