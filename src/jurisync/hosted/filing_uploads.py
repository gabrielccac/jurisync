"""Browser uploads for the OAuth user preparing a petition."""

import base64
import hashlib
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import BinaryIO, cast
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from jurisync import customers
from jurisync.core import artifacts, file_lock, responses, upload_links
from jurisync.core.contracts import FilingUploadLink, FilingUploadStatus, PDFArtifactMetadata
from jurisync.core.errors import JurisyncError, NotEnabled, NotFound
from jurisync.hosted import document_uploads as browser
from jurisync.hosted.store import FILING_UPLOAD_MAX_FILES, FilingUpload, Store

ORDER_FILES = """
const form = document.querySelector('form');
const input = form.querySelector('input');
const list = form.querySelector('ol');
const files = [];
function render() {
  const ordered = new DataTransfer();
  list.replaceChildren();
  files.forEach((file, index) => {
    ordered.items.add(file);
    const row = document.createElement('li');
    row.textContent = file.name + ' ';
    function button(label, disabled, action) {
      const control = document.createElement('button');
      control.type = 'button';
      control.textContent = label;
      control.disabled = disabled;
      control.addEventListener('click', () => { action(); render(); });
      row.append(control, ' ');
    }
    function move(to) { files.splice(to, 0, files.splice(index, 1)[0]); }
    button('Subir', index === 0, () => move(index - 1));
    button('Descer', index === files.length - 1, () => move(index + 1));
    button('Remover', false, () => files.splice(index, 1));
    list.append(row);
  });
  input.files = ordered.files;
}
input.addEventListener('change', () => { files.push(...input.files); render(); });
form.addEventListener('dragover', event => event.preventDefault());
form.addEventListener('drop', event => {
  event.preventDefault();
  files.push(...event.dataTransfer.files);
  render();
});
"""
SCRIPT_HASH = base64.b64encode(hashlib.sha256(ORDER_FILES.encode()).digest()).decode("ascii")


class UnavailableLink(Exception):
    pass


class FilingUploads:
    def __init__(self, base_url: str, store: Store, files: artifacts.ArtifactStore) -> None:
        self.base_url = base_url
        self.store = store
        self.files = files

    def _enabled(self, tenant: str) -> bool:
        office = self.store.tenant(tenant)
        return office is not None and office["mode"] == "hosted" and customers.hosted_protocolo(office["customer"])

    def _authorize(self, tenant: str, user: str) -> None:
        if not self._enabled(tenant) or not self.store.can_file_any(tenant, user):
            raise NotEnabled("O upload exige Protocolo habilitado no escritório e permissão para pelo menos um portal.")

    def issue(self, tenant: str, user: str) -> FilingUploadLink:
        self._authorize(tenant, user)
        token, info = upload_links.new_link(self.base_url, browser.FILING_PATH, FILING_UPLOAD_MAX_FILES)
        link_id = uuid4().hex
        self.store.save_filing_upload_link(link_id, token, tenant, user, time.time() + upload_links.TTL)
        return {**info, "linkId": link_id}

    def status(self, tenant: str, user: str, link_id: str) -> FilingUploadStatus:
        self._authorize(tenant, user)
        link = self.store.filing_upload_status(link_id, tenant, user)
        if link is None:
            raise NotFound("Link de upload não encontrado.", next_step="confira linkId ou crie um novo link de upload.")
        if link.expires <= time.time():
            return {"status": "expirado", "artifacts": []}
        if link.artifact_ids is None:
            return {"status": "pendente", "artifacts": []}
        try:
            items = [self.files.stat(tenant, artifact_id) for artifact_id in link.artifact_ids]
        except FileNotFoundError:
            return {"status": "expirado", "artifacts": []}
        except (file_lock.LockBusy, OSError):
            raise JurisyncError(
                "Armazenamento de PDFs indisponível no momento.",
                code="artifact_storage_unavailable",
                retryable=True,
                next_step="consulte o link novamente em instantes.",
            ) from None
        metadata = [cast(PDFArtifactMetadata, item.metadata()) for item in items if item.pages is not None]
        answer: FilingUploadStatus = {"status": "recebido", "artifacts": metadata}
        # The order and the complete list are required for the next tool call.
        if len(metadata) != len(items) or len(responses.compact(answer)) > responses.BUDGET:
            raise JurisyncError("Não foi possível recuperar a lista completa de PDFs do link.")
        return answer

    def _find(self, token: str) -> FilingUpload | None:
        link = self.store.filing_upload_for_token(token)
        return link if link and self._enabled(link.tenant) else None

    def _form(self, link: FilingUpload) -> Response:
        return browser.page(
            "Enviar PDFs para protocolo",
            f"<p>Escolha ou arraste até {link.max_files} PDFs, com até {self.files.max_bytes / 2**20:g} MiB cada. "
            "Organize os arquivos na ordem do pedido. O link aceita um único envio.</p>"
            '<form method="post" enctype="multipart/form-data">'
            '<label>PDFs <input type="file" name="file" multiple required accept=".pdf,application/pdf"></label>'
            '<ol aria-label="Ordem dos PDFs"></ol><button type="submit">Enviar PDFs</button></form>'
            f"<script>{ORDER_FILES}</script>",
            script_hash=SCRIPT_HASH,
        )

    def _save(self, request: Request, link: FilingUpload, token: str, sources: list[tuple[str, BinaryIO]]) -> Response:
        if self._find(token) is None:
            return browser.unavailable(request)

        def record(items: list[artifacts.Artifact]) -> None:
            if not self._enabled(link.tenant) or not self.store.finish_filing_upload(
                token, [item.id for item in items], items[0].expires_at
            ):
                raise UnavailableLink

        try:
            self.files.put_pdfs(link.tenant, sources, record=record)
        except UnavailableLink:
            return browser.unavailable(request)
        except artifacts.PDFValidationFailed:
            return browser.error(request, "pdf_validation_failed", "A validação falhou. Tente novamente.", 422)
        except artifacts.InvalidPDF:
            return browser.error(request, "invalid_pdf", "Envie apenas PDFs válidos e sem senha.", 400)
        except artifacts.FileTooLarge:
            return browser.error(request, "file_too_large", "Um PDF excede o limite de tamanho do servidor.", 413)
        except artifacts.QuotaExceeded:
            if self._find(token) is None:
                return browser.unavailable(request)
            return browser.error(request, "storage_quota_exceeded", "A cota de PDFs do escritório foi atingida.", 507)
        except (file_lock.LockBusy, sqlite3.OperationalError, OSError):
            return browser.error(request, "artifact_storage_unavailable", "Falha ao salvar. Tente novamente.", 503)
        if "text/html" in request.headers.get("accept", ""):
            return browser.page("PDFs recebidos", "<p>Volte à conversa para continuar o preparo da petição.</p>", 201)
        return JSONResponse({"status": "recebido"}, status_code=201, headers=browser.HEADERS)

    def route(self, slot: Callable[[str], AbstractAsyncContextManager[None]], body_timeout: float) -> Route:
        return browser.upload_route(
            browser.FILING_PATH,
            self._find,
            self._form,
            self._save,
            slot,
            body_timeout,
            max_file_bytes=self.files.max_bytes,
            base_url=self.base_url,
        )
