"""Preparo de iniciais Eproc com checkpoint após a gravação e conferência independente."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from hashlib import sha256
from time import monotonic

from curl_cffi.requests import Session
from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.eproc.filing.catalog import catalog_of
from jurisync.connectors.eproc.filing.client import DraftSession
from jurisync.connectors.eproc.filing.plan import Document, DraftPlan, plan_for
from jurisync.connectors.eproc.filing.profile import profile_for
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.errors import (
    InputError,
    JurisyncError,
    NotFound,
    NotSupported,
    PortalError,
    PortalUnavailable,
    login_step,
)
from jurisync.core.filing import FilingCapabilities, FilingNeedsHuman, FilingRejected, PreparationContext
from jurisync.core.filing.models import StoredFilingInput
from jurisync.core.session_pool import LoginFailed, SessionBusy, SessionExpired, login_reason

PHASES = ("classification", "subjects", "parties", "documents", "save_draft", "verify")
FreshSession = Callable[[str], AbstractContextManager[tuple[Session, str, str]]]


@contextmanager
def _translated() -> Iterator[None]:
    try:
        yield
    except JurisyncError:
        raise
    except LoginFailed as error:
        reason = login_reason(error)
        raise FilingRejected(
            "O Eproc interrompeu a abertura da sessão.",
            code=reason,
            next_step=login_step(reason, False, error.suspended, error.refusals, shared_account=error.shared_account),
        ) from None
    except (RequestException, SessionBusy, SessionExpired):
        raise PortalUnavailable("A sessão do Eproc está indisponível. Consulte o estado do preparo.") from None
    except (RuntimeError, ValueError, TypeError):
        raise PortalError("O Eproc respondeu de forma inesperada durante o preparo da inicial.") from None


class EprocFilingAdapter:
    def __init__(self, portal: str, fresh_sessions: FreshSession, files: ArtifactStore) -> None:
        self.profile = profile_for(portal)
        if problem := catalog_of(portal).write_problem():
            raise NotSupported(problem)
        self._fresh_sessions = fresh_sessions
        self._files = files
        self.capabilities = FilingCapabilities(
            filing_types=("peticao_inicial",),
            max_attachment_bytes=self.profile.max_document_bytes,
            kinds=("inicial",),
            modes=("draft_only",),
            supports_draft_delete=True,
        )

    def phases(self, spec: StoredFilingInput) -> tuple[str, ...]:
        plan_for(spec, self.profile)
        return PHASES

    @contextmanager
    def _session(self) -> Iterator[DraftSession]:
        with self._fresh_sessions(self.profile.portal) as (session, panel, url):
            yield DraftSession(self.profile, session, panel, url)

    def _pdf(self, plan: DraftPlan, document: Document) -> tuple[str, bytes]:
        ref = document.ref
        try:
            artifact, handle = self._files.get(plan.tenant, ref.artifact_id)
        except FileNotFoundError:
            raise NotFound("Um PDF da inicial não foi encontrado ou expirou.") from None
        with handle:
            data = handle.read(self.profile.max_document_bytes + 1)
        if len(data) > self.profile.max_document_bytes:
            raise InputError("Um PDF excede o limite de tamanho do Eproc.")
        if (sha256(data).hexdigest(), len(data), artifact.pages) != (ref.sha256, ref.size_bytes, ref.pages):
            raise InputError("Um PDF da inicial não confere com o arquivo validado.")
        return artifact.name, data

    def prepare(self, spec: StoredFilingInput, context: PreparationContext) -> None:
        with _translated():
            plan = plan_for(spec, self.profile)
            draft = context.remote_draft_id
            written_session = None
            if draft is None:
                if any(context.completed(phase) is not None for phase in PHASES):
                    raise FilingNeedsHuman("Há um checkpoint sem identificação da inicial pendente no Eproc.")
                pdfs = tuple(self._pdf(plan, document) for document in plan.documents)
                with self._session() as transport:
                    written_session = transport.session_identity()
                    self._fill(transport, plan, pdfs, context)
                    draft = transport.save(plan, context.reserve_remote_creation)
                    context.bind_remote_draft(draft)
                for phase in PHASES[:-1]:
                    context.record_phase_done(phase, plan.fingerprint)

            if context.completed("verify") == plan.fingerprint:
                return
            context.heartbeat()
            start = monotonic()
            with self._session() as transport:
                if transport.session_identity() == written_session:
                    raise FilingNeedsHuman("A conferência da inicial exige uma nova sessão do Eproc.")
                transport.verify(draft, plan)
            # A conciliação manual e uma interrupção após o vínculo também precisam desta leitura.
            for phase in PHASES[:-1]:
                if context.completed(phase) != plan.fingerprint:
                    context.record_phase_done(phase, plan.fingerprint)
            context.emit_event("verify", "verified", duration_ms=int((monotonic() - start) * 1000))
            context.record_phase_done("verify", plan.fingerprint)

    def _fill(
        self,
        transport: DraftSession,
        plan: DraftPlan,
        pdfs: tuple[tuple[str, bytes], ...],
        context: PreparationContext,
    ) -> None:
        def documents() -> None:
            transport.documents(tuple((document, *pdf) for document, pdf in zip(plan.documents, pdfs, strict=True)))
            context.update_items("documents", done=len(pdfs), total=len(pdfs))

        for phase, fill in (
            ("classification", lambda: transport.classification(plan)),
            ("subjects", lambda: transport.subjects(plan)),
            ("parties", lambda: transport.parties(plan)),
            ("documents", documents),
        ):
            context.heartbeat()
            began = monotonic()
            fill()
            context.emit_event(phase, "item_done", duration_ms=int((monotonic() - began) * 1000))

    def delete_remote_draft(self, spec: StoredFilingInput, remote_draft_id: str) -> None:
        with _translated():
            plan = plan_for(spec, self.profile)
            deleting_session = None
            with self._session() as transport:
                if self.profile.portal == "tjsc-1g" or self.profile.federal_request(plan.subject):
                    deleting_session = transport.session_identity()
                    if remote_draft_id in transport._pending()[1]:
                        transport.verify(remote_draft_id, plan)
                        transport.delete(remote_draft_id)
                else:
                    transport.delete(remote_draft_id)
            if self.profile.portal == "tjsc-1g" or self.profile.federal_request(plan.subject):
                with self._session() as independent:
                    if (
                        independent.session_identity() == deleting_session
                        or remote_draft_id in independent._pending()[1]
                    ):
                        raise FilingNeedsHuman("O Eproc não confirmou a exclusão em nova sessão.")
