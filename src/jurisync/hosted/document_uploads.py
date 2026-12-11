"""Browser and multipart API for uploading one batch of shared documents per link."""

import logging
import re
import time
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import AbstractAsyncContextManager
from html import escape
from pathlib import PurePosixPath
from typing import BinaryIO, Protocol
from unicodedata import normalize
from urllib.parse import urlsplit

import anyio
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from jurisync.core import credentials, responses, upload_links
from jurisync.core.documents_dir import save_uploaded_documents
from jurisync.hosted import limits
from jurisync.hosted.store import DocumentUploadLink, Store

PATH = "/upload/documentos"
FILING_PATH = "/upload/protocolo"
MAX_FILE_BYTES = 25 * 1024 * 1024
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


def redact_access_log(record: logging.LogRecord) -> bool:
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        path, sep, _ = args[2].partition("?")
        if sep and path.rstrip("/") in (PATH, FILING_PATH):
            record.args = (*args[:2], path, *args[3:])
    return True


def issue(
    base_url: str, store: Store, tenant: str, connector: str, extensions: Collection[str], max_files: int
) -> upload_links.UploadLink:
    token, link = upload_links.new_link(base_url, PATH, max_files)
    store.save_document_upload_link(token, tenant, connector, extensions, max_files, time.time() + upload_links.TTL)
    return link


class UploadTooLarge(MultiPartException):
    pass


class DocumentMultipart(MultiPartParser):
    complete = False

    def __init__(self, request: Request, max_files: int, max_file_bytes: int) -> None:
        super().__init__(
            request.headers, bounded_body(request, max_files, max_file_bytes), max_files=max_files, max_fields=0
        )
        self.max_file_bytes = max_file_bytes

    def on_part_begin(self) -> None:
        super().on_part_begin()
        self.part_bytes = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        self.part_bytes += end - start
        if self.part_bytes > self.max_file_bytes:
            raise UploadTooLarge("File too large")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.complete = True


async def bounded_body(request: Request, max_files: int, max_file_bytes: int) -> AsyncGenerator[bytes, None]:
    remaining = max_files * max_file_bytes + 1024 * 1024  # multipart headers and boundaries
    async for chunk in request.stream():
        remaining -= len(chunk)
        if remaining < 0:
            raise UploadTooLarge("Body too large")
        yield chunk


def safe_name(filename: str, extensions: tuple[str, ...]) -> str:
    name = PurePosixPath(filename.replace("\\", "/")).name
    stem, dot, extension = name.rpartition(".")
    suffix = dot + extension.lower()
    if suffix not in extensions:
        raise ValueError("Unsupported extension")
    ascii_stem = normalize("NFKD", stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", ascii_stem).strip("._-") or "arquivo"
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", stem.split(".", 1)[0], re.IGNORECASE):
        stem = f"arquivo_{stem}"
    return stem[: 128 - len(suffix)] + suffix


def page(title: str, body: str, status: int = 200, *, script_hash: str = "") -> HTMLResponse:
    headers = HEADERS.copy()
    if script_hash:
        headers["Content-Security-Policy"] += f"; script-src 'sha256-{script_hash}'"
    return HTMLResponse(
        '<!doctype html><html lang="pt-BR"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title} | Jurisync</title><main><h1>{title}</h1>{body}</main></html>",
        status_code=status,
        headers=headers,
    )


def upload_form(link: DocumentUploadLink) -> HTMLResponse:
    extensions = escape(", ".join(link.extensions))
    accept = escape(",".join(link.extensions))
    return page(
        "Enviar arquivos",
        f"<p>Escolha até {link.max_files} arquivo(s) de até 25 MB cada. Este link aceita um único envio.</p>"
        f"<p>Formatos aceitos: {extensions}.</p>"
        '<form method="post" enctype="multipart/form-data">'
        f'<label>Arquivos <input type="file" name="file" multiple required accept="{accept}"></label> '
        '<button type="submit">Enviar</button></form>'
        "<p>Depois do envio, copie os nomes salvos para a conversa com o agente.</p>",
    )


def error(request: Request, code: str, message: str, status: int, *, retry_after: str = "") -> Response:
    if request.method in ("GET", "HEAD") or "text/html" in request.headers.get("accept", ""):
        result = page("Envio indisponível", f"<p>{message}</p>", status)
    else:
        result = JSONResponse({"error": code}, status_code=status, headers=HEADERS)
    if retry_after:
        result.headers["Retry-After"] = retry_after
    return result


def unavailable(request: Request) -> Response:
    return error(request, "invalid_upload_link", "Link inválido, expirado ou já usado. Peça um novo link.", 404)


class BrowserUpload(Protocol):
    @property
    def tenant(self) -> str: ...

    @property
    def max_files(self) -> int: ...


def upload_route[Link: BrowserUpload](
    path: str,
    find: Callable[[str], Link | None],
    render: Callable[[Link], Response],
    save: Callable[[Request, Link, str, list[tuple[str, BinaryIO]]], Response],
    slot: Callable[[str], AbstractAsyncContextManager[None]],
    body_timeout: float,
    *,
    max_file_bytes: int = MAX_FILE_BYTES,
    base_url: str = "",
) -> Route:
    public = urlsplit(base_url)
    origin = f"{public.scheme}://{public.netloc}"

    async def post(request: Request, link: Link, token: str) -> Response:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "multipart/form-data":
            return error(request, "expected_multipart_form", "Envie os arquivos pelo formulário.", 415)
        parser = DocumentMultipart(request, link.max_files, max_file_bytes)
        with anyio.fail_after(body_timeout):
            form = await parser.parse()
        try:
            files = form.multi_items()
            if not parser.complete or not files:
                raise MultiPartException("Expected one or more files")
            to_save = []
            for field, file in files:
                if field != "file" or not isinstance(file, UploadFile) or not file.filename:
                    raise MultiPartException("Expected a named file")
                to_save.append((file.filename, file.file))
            return await anyio.to_thread.run_sync(save, request, link, token, to_save)
        finally:
            with anyio.CancelScope(shield=True):
                await form.close()

    async def dispatch(request: Request) -> Response:
        token = request.query_params.get("token", "")
        if not upload_links.TOKEN.fullmatch(token):
            return unavailable(request)
        link = await limits.in_control(find, token)
        if link is None:
            return unavailable(request)
        if request.method != "POST":
            return render(link)
        site = request.headers.get("sec-fetch-site", "")
        sent_origin = request.headers.get("origin", origin)
        # A browser may send a null Origin for this form's no-referrer policy.
        same_origin = sent_origin == origin or (sent_origin == "null" and site == "same-origin")
        if base_url and (not same_origin or site in ("cross-site", "same-site")):
            return error(request, "invalid_upload_origin", "Abra o link e envie os arquivos pelo formulário.", 403)
        try:
            async with slot(link.tenant):
                return await post(request, link, token)
        except limits.UploadBusy:
            return error(
                request, "upload_busy", "Servidor ocupado. Tente novamente em instantes.", 429, retry_after="2"
            )
        except TimeoutError:
            return error(request, "upload_timeout", "O envio demorou demais. Tente novamente.", 408)
        except UploadTooLarge:
            return error(request, "file_too_large", f"Cada arquivo pode ter até {max_file_bytes / 2**20:g} MiB.", 413)
        except (MultiPartException, ClientDisconnect):
            return error(
                request, "invalid_multipart", "Envio inválido ou incompleto. Confira o limite de arquivos.", 400
            )
        except OSError:
            return error(
                request, "document_storage_unavailable", "Falha ao salvar. Peça um novo link para tentar.", 503
            )

    return Route(path, endpoint=dispatch, methods=["GET", "POST"])


def routes(store: Store, slot: Callable[[str], AbstractAsyncContextManager[None]], body_timeout: float) -> list[Route]:
    def save(request: Request, link: DocumentUploadLink, token: str, files: list[tuple[str, BinaryIO]]) -> Response:
        try:
            to_save = [(safe_name(name, link.extensions), payload) for name, payload in files]
        except ValueError:
            return error(request, "unsupported_extension", "Escolha apenas arquivos dos formatos permitidos.", 422)
        if not store.consume_document_upload_link(token):
            return unavailable(request)
        with credentials.scope(link.tenant):
            saved = save_uploaded_documents(to_save)
        if "text/html" in request.headers.get("accept", ""):
            shown = escape(responses.compact({"savedAs": saved}))
            return page(
                "Arquivos salvos", f"<p>Copie os nomes para a conversa com o agente.</p><pre>{shown}</pre>", 201
            )
        return JSONResponse({"savedAs": saved}, status_code=201, headers=HEADERS)

    return [upload_route(PATH, store.document_upload_link, upload_form, save, slot, body_timeout)]
