"""Connector API for a one-time link into the office's shared documents folder."""

from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypedDict

from jurisync.core import credentials
from jurisync.core.errors import NotEnabled


class UploadLink(TypedDict):
    url: str
    expiresInSeconds: int
    maxFiles: int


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
