"""Issue short-lived browser upload links and expose document uploads to connectors."""

import re
import secrets
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

from jurisync.core import credentials
from jurisync.core.contracts import UploadLink as UploadLink
from jurisync.core.errors import NotEnabled

TTL = 30 * 60
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def new_link(base_url: str, path: str, max_files: int) -> tuple[str, UploadLink]:
    if urlsplit(base_url).scheme != "https":
        raise NotEnabled("O link de upload exige um endereço HTTPS no servidor hospedado.")
    token = secrets.token_urlsafe(32)
    return token, {"url": f"{base_url}{path}?token={token}", "expiresInSeconds": TTL, "maxFiles": max_files}


type Issuer = Callable[[str, str, Collection[str], int], UploadLink]
_issuer: ContextVar[Issuer | None] = ContextVar("jurisync_upload_link_issuer", default=None)


@contextmanager
def using(issuer: Issuer | None) -> Iterator[None]:
    marker = _issuer.set(issuer)
    try:
        yield
    finally:
        _issuer.reset(marker)


def issue(connector: str, extensions: Collection[str], max_files: int) -> UploadLink:
    tenant, issuer = credentials.tenant(), _issuer.get()
    if not tenant or issuer is None:
        raise NotEnabled("O link de upload só está disponível no servidor hospedado.")
    return issuer(tenant, connector, extensions, max_files)
