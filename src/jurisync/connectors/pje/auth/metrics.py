"""Count HTTP attempts made while opening a filing session, including redirects and failures."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

from curl_cffi.requests import Response, Session

_active: ContextVar[tuple[Callable[[], None], ExitStack] | None] = ContextVar("pje_login_requests", default=None)


@contextmanager
def login_requests() -> Iterator[Callable[[], int]]:
    count = 0

    def increment() -> None:
        nonlocal count
        count += 1

    with ExitStack() as restore:
        token = _active.set((increment, restore))
        try:
            yield lambda: count
        finally:
            _active.reset(token)


def track_login_session(session: Session) -> Session:
    active = _active.get()
    if active is None:
        return session
    increment, restore = active
    original = session.request

    @wraps(original)
    def counted(*args: Any, **kwargs: Any) -> Response:
        increment()
        return original(*args, **kwargs)

    if "request" in vars(session):
        restore.callback(setattr, session, "request", original)
    else:
        restore.callback(delattr, session, "request")
    session.request = counted
    return session
