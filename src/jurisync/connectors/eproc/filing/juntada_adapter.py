"""Draft-only Eproc petition for an existing case."""

import hashlib
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from jurisync.connectors.eproc import report
from jurisync.connectors.eproc.filing import movement as m
from jurisync.core.errors import InputError
from jurisync.core.filing.juntada import JuntadaCatalog, JuntadaDocumentType, OpenPDF
from jurisync.core.filing.models import FilingCapabilities, FilingNeedsHuman, JuntadaRequestSnapshot, PreparationContext

OpenSession = Callable[[str], AbstractContextManager[tuple[Any, str, str]]]


class EprocJuntadaAdapter:
    capabilities = FilingCapabilities(
        filing_types=("52",), max_attachment_bytes=11_000_000, modes=("draft_only",), supports_draft_delete=True
    )

    def __init__(self, opener: OpenSession, portal: str = m.PORTAL):
        m.check(portal in m.ui.ATTACHMENT_LABELS)
        self.catalog = JuntadaCatalog(
            {"52": "PETIÇÃO"},
            {"13": JuntadaDocumentType("PETIÇÃO")},
            {"262": JuntadaDocumentType(m.ui.ATTACHMENT_LABELS[portal])},
        )
        self.portal = portal
        self.opener = opener

    @contextmanager
    def open(self, spec: JuntadaRequestSnapshot, open_pdf: OpenPDF) -> Iterator["MovementSession"]:
        m.check(spec.portal == self.portal)
        self.catalog.validate(spec.request)
        if not spec.request.documentos[0].principal:
            raise InputError("Coloque o PDF principal em primeiro lugar.")
        with self.opener(self.portal) as login:
            yield MovementSession(self.opener, login, spec, open_pdf)


class MovementSession:
    def __init__(
        self, opener: OpenSession, login: tuple[Any, str, str], spec: JuntadaRequestSnapshot, open_pdf: OpenPDF
    ):
        self.opener = opener
        self.login = login
        self.spec = spec
        self.open_pdf = open_pdf
        self.number = spec.request.processo
        self.owner = hashlib.sha256(f"{spec.tenant}:{spec.user}:{spec.draft_hash}".encode()).hexdigest()
        self.removed = ""
        self.files = tuple(
            m.File(
                f"Documento-{self.owner[:16]}-{i}.pdf",
                doc.tipo,
                doc.descricao or ("Peticao" if doc.principal else f"Anexo {i - 1}"),
                b"",
            )
            for i, doc in enumerate(spec.request.documentos, 1)
        )
        if any(
            not file.description.isascii() or len(file.description) > 100 or not file.description.isprintable()
            for file in self.files
        ):
            raise InputError("Use descrições de até 100 caracteres sem acentos no Eproc.")

    def in_portfolio(self) -> bool:
        session, panel, url = self.login
        result = report.list_processes(
            session=session,
            panel_html=panel,
            panel_url=url,
            portal=self.spec.portal,
            latest_first=True,
            max_pages=report.MAX_REPORT_PAGES,
        )
        rows = result.get("items") if isinstance(result, dict) and result.get("success") else None
        return isinstance(rows, list) and any(row["processNumber"] == self.number for row in rows)

    def _ref(self, process: str, key: str, ids: tuple[str, ...]) -> str:
        digest = hashlib.sha256(":".join((self.owner, *ids)).encode()).hexdigest()[:32]
        return f"ep-j-{process}-{key}-{digest}"

    def _verified(self, login: tuple[Any, str, str], remote: str) -> m.Pending:
        match = re.fullmatch(r"ep-j-([0-9]{30})-([0-9]{30})-[0-9a-f]{32}", remote)
        if not match:
            raise InputError("Referência de movimentação inválida.")
        process, key = match.groups()
        row = m.pending(*login, self.number, portal=self.spec.portal)
        if not row or row.key != key:
            raise FilingNeedsHuman("O Eproc não confirmou a movimentação vinculada.")
        ids = row.verify(login[0], self.number, process, self.files)
        m.check(self._ref(process, key, ids) == remote)
        return row

    def inspect_pending(self, remote_id: str | None) -> str | None:
        if remote_id is None:
            m.check(m.pending(*self.login, self.number, portal=self.spec.portal) is None)
            return None
        with self.opener(self.spec.portal) as login:
            if self.removed == remote_id:
                m.check(m.pending(*login, self.number, portal=self.spec.portal) is None)
                _, html = m.ui.open_editor(*login, self.spec.portal, self.number)
                m.check(
                    not m.BeautifulSoup(html, "html.parser").select("input[name=hdnDoc]")
                    and all(f.name not in html for f in self.files)
                )
                return None
            self._verified(login, remote_id)
            return remote_id

    def create_pending(self) -> str:
        prep = m.Preparation.open(*self.login, self.number, portal=self.spec.portal)
        process = prep.fields["hdnIdProcesso"]
        m.check(re.fullmatch("[0-9]{30}", process))
        uploads = []
        for file, ref in zip(self.files, self.spec.artifacts, strict=True):
            with self.open_pdf(ref) as (_, handle):
                content = handle.read(ref.size_bytes + 1)
            m.check(len(content) == ref.size_bytes and hashlib.sha256(content).hexdigest() == ref.sha256)
            uploads.append(m.File(file.name, file.kind, file.description, content))
        prep.stage(tuple(uploads))
        with self.opener(self.spec.portal) as login:
            ready = m.Preparation.open(*login, self.number, portal=self.spec.portal, staged=self.files)
            m.check(ready.fields["hdnIdProcesso"] == process and ready.owner == prep.owner)
            html = str(ready.page.soup)
            ids = m.document_ids(html, self.files)
            m.check(all(file.name in html for file in self.files))
            ready.save(html, self.files)
        with self.opener(self.spec.portal) as login:
            row = m.pending(*login, self.number, portal=self.spec.portal)
            if not row or row.verify(login[0], self.number, process, self.files) != ids:
                raise FilingNeedsHuman("Confira a lista de movimentações pendentes antes de repetir o preparo.")
            return self._ref(process, row.key, ids)

    def prepare_documents(self, remote_id: str, context: PreparationContext) -> None:
        # Eproc stages all documents before creating the pending movement.
        context.update_items("documents", done=len(self.files), total=len(self.files))

    def verify(self, remote_id: str, context: PreparationContext) -> None:
        m.check(self.inspect_pending(remote_id) == remote_id)
        context.emit_event("verify", "hash_unverifiable")

    def delete_pending(self, remote_id: str) -> None:
        with self.opener(self.spec.portal) as login:
            row = self._verified(login, remote_id)
            row.remove(login[0])
            self.removed = remote_id
