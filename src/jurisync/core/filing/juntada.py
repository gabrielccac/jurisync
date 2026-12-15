"""Preparation in an existing case, using the same leases and checkpoints as an initial filing."""

import hashlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import BinaryIO, Protocol

from jurisync.core.artifacts import CHUNK_SIZE, ArtifactStore
from jurisync.core.errors import InputError, JurisyncError, NotFound, PortalError
from jurisync.core.filing.models import (
    ISSUE_NEXT_STEPS,
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    FilingRejected,
    JuntadaRequest,
    JuntadaRequestSnapshot,
    PreparationContext,
    StoredFilingInput,
)


@dataclass(frozen=True)
class JuntadaDocumentType:
    label: str
    supports_secrecy: bool = False


@dataclass(frozen=True)
class JuntadaCatalog:
    """Portal-specific codes, including a separate classification for the principal PDF."""

    petition_types: Mapping[str, str]
    principal_types: Mapping[str, JuntadaDocumentType]
    attachment_types: Mapping[str, JuntadaDocumentType]

    def validate(self, request: JuntadaRequest) -> None:
        if request.tipo not in self.petition_types:
            raise InputError("Escolha um código de petição ou evento no catálogo do portal.")
        for document in request.documentos:
            options = self.principal_types if document.principal else self.attachment_types
            if (option := options.get(document.tipo)) is None:
                raise InputError("Escolha um código de documento válido para o principal ou anexo no catálogo.")
            if document.sigilo is not None and not option.supports_secrecy:
                raise InputError("O portal não oferece sigilo para este tipo de documento.")


OpenPDF = Callable[[ArtifactRef], AbstractContextManager[tuple[str, BinaryIO]]]


class JuntadaSession(Protocol):
    """Authenticated session on the exact portal and CNJ of the snapshot.

    All lookups must avoid ciência, signing, submission and expediente actions. The session must fail closed if
    the portal cannot prove the target, the draft's identity or its pending state.
    """

    def in_portfolio(self) -> bool:
        """Prove representation in the case for the authenticated lawyer."""
        ...

    def inspect_pending(self, remote_id: str | None) -> str | None:
        """Read pending drafts afresh. With no ID, find any conflicting draft for this case.

        With an ID, prove it is the same pending draft on this case and account. Return None only for confirmed
        absence of the requested draft (or any conflicting draft if no ID was supplied). Raise on uncertainty.
        """
        ...

    def create_pending(self) -> str:
        """Create only if absent, even if a foreign draft showed up since inspection.

        Return the opaque ID proven to come from this operation, unique within the portal and distinct from IDs
        for initial filings. Creation may stage documents if the portal requires it. Never link an existing draft
        or retry an uncertain write here.
        """
        ...

    def prepare_documents(self, remote_id: str, context: PreparationContext) -> None:
        """Reconcile prior writes for this ID before uploading. Keep the principal first and preserve attachment order."""
        ...

    def verify(self, remote_id: str, context: PreparationContext) -> None:
        """Recheck the case, pending status, petition type, document order, types, secrecy and PDF content.

        Raise on mismatch. Emit hash_unverifiable when the portal allows only metadata to be verified.
        """
        ...

    def delete_pending(self, remote_id: str) -> None:
        """Delete only the exact draft, still pending on this case. Raise FilingRejected for a definitive refusal."""
        ...


class JuntadaAdapter(Protocol):
    """One validated installation. Open a session for the snapshot's lawyer and use open_pdf for its uploads."""

    @property
    def capabilities(self) -> FilingCapabilities: ...

    @property
    def catalog(self) -> JuntadaCatalog: ...

    def open(self, spec: JuntadaRequestSnapshot, open_pdf: OpenPDF) -> AbstractContextManager[JuntadaSession]: ...


class FilingOutsidePortfolio(FilingNeedsHuman):
    code = "filing_process_outside_portfolio"
    next_step = ISSUE_NEXT_STEPS[code]


class FilingDeleteUncertain(PortalError):
    code = "filing_delete_uncertain"
    actor = "user"
    next_step = ISSUE_NEXT_STEPS[code]


def pin_juntada_pdf(files: ArtifactStore, tenant: str, artifact_id: str, caps: FilingCapabilities) -> ArtifactRef:
    try:
        item = files.stat(tenant, artifact_id)
    except FileNotFoundError:
        raise NotFound("PDF não encontrado ou expirado. Confira o ID ou faça um novo upload.") from None
    if item.pages is None:
        raise InputError("Informe apenas PDFs validados no upload.")
    if caps.max_attachment_bytes is not None and item.size > caps.max_attachment_bytes:
        raise InputError("Um PDF excede o limite de tamanho do portal.")
    if caps.max_attachment_pages is not None and item.pages > caps.max_attachment_pages:
        raise InputError("Um PDF excede o limite de páginas do portal.")
    return ArtifactRef(artifact_id=item.id, sha256=item.sha256, size_bytes=item.size, pages=item.pages)


class JuntadaPreparation:
    """Carry the common portfolio and draft-ownership guards across the runner's phases."""

    def __init__(
        self, adapter: JuntadaAdapter, files: ArtifactStore, authorize: Callable[[JuntadaRequestSnapshot], None]
    ) -> None:
        self.adapter = adapter
        self.files = files
        self.authorize = authorize
        self.capabilities = adapter.capabilities
        if (
            self.capabilities.modes != ("draft_only",)
            or "intermediaria" not in self.capabilities.kinds
            or not self.capabilities.supports_draft_delete
        ):
            raise ValueError("O adapter de juntada deve preparar e excluir rascunhos de intermediária.")

    def phases(self, spec: StoredFilingInput) -> tuple[str, ...]:
        snapshot = self._snapshot(spec)
        self.adapter.catalog.validate(snapshot.request)
        return ("create_draft", "documents", "verify")

    @staticmethod
    def _snapshot(spec: StoredFilingInput) -> JuntadaRequestSnapshot:
        if not isinstance(spec, JuntadaRequestSnapshot):
            raise InputError("Informe um snapshot de pedido de juntada.")
        return spec

    @contextmanager
    def _open_pdf(self, spec: JuntadaRequestSnapshot, ref: ArtifactRef) -> Iterator[tuple[str, BinaryIO]]:
        if ref not in spec.artifacts:
            raise InputError("O PDF precisa constar no snapshot da juntada.")
        try:
            item, handle = self.files.get(spec.tenant, ref.artifact_id)
        except FileNotFoundError:
            raise NotFound("Um PDF do rascunho não foi encontrado ou expirou.") from None
        with handle:
            size = handle.seek(0, 2)
            if (item.sha256, item.size, item.pages, size) != (ref.sha256, ref.size_bytes, ref.pages, ref.size_bytes):
                raise InputError("Um PDF não confere com o snapshot da juntada.")
            handle.seek(0)
            digest = hashlib.sha256()
            while chunk := handle.read(CHUNK_SIZE):
                digest.update(chunk)
            if digest.hexdigest() != ref.sha256:
                raise InputError("Um PDF não confere com o snapshot da juntada.")
            handle.seek(0)
            yield item.name, handle

    @contextmanager
    def _open(self, spec: JuntadaRequestSnapshot) -> Iterator[JuntadaSession]:
        self.authorize(spec)
        with self.adapter.open(spec, lambda ref: self._open_pdf(spec, ref)) as session:
            if not session.in_portfolio():
                raise FilingOutsidePortfolio("O processo não está na carteira do advogado autenticado.")
            yield session

    def prepare(self, spec: StoredFilingInput, context: PreparationContext) -> None:
        snapshot = self._snapshot(spec)
        if context.completed("documents") is None:
            for ref in snapshot.artifacts:
                if pin_juntada_pdf(self.files, snapshot.tenant, ref.artifact_id, self.capabilities) != ref:
                    raise InputError("Um PDF não confere com o snapshot da juntada.")
        with self._open(snapshot) as session:
            context.emit_event("create_draft", "process_in_portfolio")
            remote = context.remote_draft_id
            if remote is None:
                if session.inspect_pending(None) is not None:
                    raise FilingNeedsHuman("Já existe um rascunho neste processo. Peça ao advogado para conferi-lo.")
                self.authorize(snapshot)
                context.reserve_remote_creation()
                remote = session.create_pending()
                context.bind_remote_draft(remote)
            if session.inspect_pending(remote) != remote:
                raise FilingNeedsHuman("O rascunho vinculado não foi confirmado no processo.")
            if context.completed("create_draft") is None:
                context.record_phase_done("create_draft", snapshot.draft_hash)
            if context.completed("documents") is None:
                self.authorize(snapshot)
                context.heartbeat()
                session.prepare_documents(remote, context)
                context.record_phase_done("documents", snapshot.draft_hash)
            if context.completed("verify") is None:
                session.verify(remote, context)
                context.record_phase_done("verify", snapshot.draft_hash)

    def delete_remote_draft(self, spec: StoredFilingInput, remote_draft_id: str) -> None:
        snapshot = self._snapshot(spec)
        with self._open(snapshot) as session:
            if session.inspect_pending(remote_draft_id) != remote_draft_id:
                raise FilingNeedsHuman("O rascunho vinculado não foi confirmado no processo.")
            self.authorize(snapshot)
            try:
                session.delete_pending(remote_draft_id)
            except FilingRejected:
                raise
            except JurisyncError:
                raise FilingDeleteUncertain("O portal não confirmou a exclusão do rascunho.") from None
            try:
                if session.inspect_pending(remote_draft_id) is None:
                    return
            except JurisyncError:
                pass
            raise FilingDeleteUncertain("O portal não confirmou a exclusão do rascunho.")
