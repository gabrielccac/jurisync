"""``POST /handoff/{code}``: the one exchange of a draft handoff's code (``core.handoff``) for the court's cookies.

The browser calls it from the court's own page (``https://<court host>/robots.txt``), with the snippet the tool gave:
a simple CORS request (a POST without a body or custom headers), so no preflight is needed; an ``OPTIONS`` is answered
anyway, for the same origin only, without spending the code. There is no bearer token: the 256-bit code is the
credential, and it is spent on the first request whatever happens.

- A wrong, used or expired code, another origin (or none) and an office no longer served all get the same bare 404.
- Only a success carries ``Access-Control-Allow-Origin``, set to that code's court origin; never ``*``, never
  credentials.
- The answer is the cookies and the draft's link, ``no-store``; the grant is emptied right after.
- The audit (``Handoffs.audit``) records the office, the portal, the draft, the time and the outcome: no value.
"""

import re
from collections.abc import Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from jurisync.core import handoff
from jurisync.hosted import limits

CODE = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32)
HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Vary": "Origin",
}


def gone() -> Response:
    return Response(status_code=404, headers=HEADERS)


def routes(exchange: handoff.Handoffs | None, served: Callable[[handoff.Grant], bool]) -> list[Route]:
    """The exchange route. ``served(grant)``: the code's office is still served here, with that portal's system
    (checked at the exchange, after the code is spent). Without ``exchange`` (an app not on https) it answers 404."""

    async def take(request: Request) -> Response:
        code = request.path_params["code"]
        origin = request.headers.get("origin", "")
        store = exchange
        if store is None or not CODE.fullmatch(code) or not origin:
            # A request without an origin is not the court's page; a malformed code is no code. Nothing is spent.
            return gone()
        if request.method == "OPTIONS":
            if await limits.in_control(store.origin_of, code) != origin:
                return gone()
            return Response(
                status_code=204,
                headers={
                    **HEADERS,
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": "POST",
                    "Access-Control-Max-Age": "60",
                },
            )
        grant = await limits.in_control(lambda: store.take(code, origin=origin, accept=served))
        if grant is None:
            return gone()
        try:
            return JSONResponse(grant.answer(), headers={**HEADERS, "Access-Control-Allow-Origin": grant.origin})
        finally:
            grant.forget()

    return [Route(f"{handoff.PATH}/{{code}}", endpoint=take, methods=["POST", "OPTIONS"])]
