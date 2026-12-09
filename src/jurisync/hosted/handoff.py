"""``POST /handoff``: the one exchange of a draft handoff's code (``core.handoff``) for the court's cookies.

The browser calls it from the court's own page (``https://<court host>/robots.txt``), with the snippet the tool gave.
The code goes in the body, ``{"code": "..."}``, never in the URL: the path the proxy and the access logs keep is only
``/handoff``. The snippet sends that body as a string (``text/plain``), a simple CORS request with no preflight; there
is no ``OPTIONS`` route. There is no bearer token: the 256-bit code is the credential, and it is spent on the first
request that reaches the store, whatever happens.

- A request whose effective scheme is not ``https`` (``X-Forwarded-Proto`` counts only from the proxy on this host,
  ``throttle.behind_local_proxy``) gets the bare 404 before the code is read: nothing is looked up or spent.
- A wrong, used or expired code, another origin (or none) and an office no longer served all get the same bare 404.
- Only a success carries ``Access-Control-Allow-Origin``, set to that code's court origin; never ``*``, never
  credentials.
- The answer is the cookies and the draft's link, ``no-store``; the grant is emptied right after.
- The audit (``Handoffs.audit``) records the office, the portal, the draft, the time and the outcome: no value. The
  code is never logged: it is not in the URL, and this route logs nothing of the body.
"""

import json
import re
from collections.abc import Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from jurisync.core import handoff
from jurisync.hosted import limits

CODE = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32)
MAX_BODY = 256  # {"code": "<43 characters>"} with room for whitespace; a longer body is no code
HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Vary": "Origin",
}


def gone() -> Response:
    return Response(status_code=404, headers=HEADERS)


async def read_code(request: Request) -> str | None:
    """The code of the body ``{"code": "..."}``, or None for anything else (too long, not JSON, a malformed code)."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    code = data.get("code") if isinstance(data, dict) else None
    return code if isinstance(code, str) and CODE.fullmatch(code) else None


def routes(exchange: handoff.Handoffs | None, served: Callable[[handoff.Grant], bool]) -> list[Route]:
    """The exchange route. ``served(grant)``: the code's office is still served here, with that portal's system
    (checked at the exchange, after the code is spent). Without ``exchange`` (an app not on https) it answers 404."""

    async def take(request: Request) -> Response:
        store = exchange
        origin = request.headers.get("origin", "")
        if store is None or request.url.scheme != "https" or not origin:
            # Plain HTTP (the effective scheme, after the trusted proxy's headers) never reads the code; a request
            # without an origin is not the court's page. Nothing is looked up or spent.
            return gone()
        code = await read_code(request)
        if code is None:
            return gone()  # a malformed body is no code: nothing is spent
        grant = await limits.in_control(lambda: store.take(code, origin=origin, accept=served))
        if grant is None:
            return gone()
        try:
            return JSONResponse(grant.answer(), headers={**HEADERS, "Access-Control-Allow-Origin": grant.origin})
        finally:
            grant.forget()

    return [Route(handoff.PATH, endpoint=take, methods=["POST"])]
