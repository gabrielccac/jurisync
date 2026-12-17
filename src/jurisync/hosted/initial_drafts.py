"""Preparation of initial petitions exposed by the hosted Protocolo MCP."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from functools import cache
from typing import Annotated, Any, Literal, Protocol, cast

from pydantic import Field, ValidationError

from jurisync import customers, portals
from jurisync.connectors.eproc.client import authenticate as eproc_login
from jurisync.connectors.eproc.filing import catalog as eproc_catalog
from jurisync.connectors.eproc.filing.adapter import EprocFilingAdapter
from jurisync.connectors.eproc.filing.profile import PROFILES as EPROC_PROFILES
from jurisync.connectors.eproc.server import sessions as eproc_sessions
from jurisync.connectors.pje.filing.adapter import PjeFilingAdapter, StoredArtifacts
from jurisync.connectors.pje.filing.profiles import supported_portals
from jurisync.connectors.pje.filing.projection import catalog_of
from jurisync.connectors.pje.filing.run import filing_options, new_login
from jurisync.connectors.pje.kz_filing import catalog as kz_catalog
from jurisync.connectors.pje.kz_filing.adapter import MAX_DOCUMENT_BYTES, KzFilingAdapter
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.paths import BINDINGS as KZ_BINDINGS
from jurisync.connectors.pje.kz_filing.paths import PathFields
from jurisync.connectors.pje.server import sessions
from jurisync.core import credentials, responses
from jurisync.core.artifacts import Artifact, ArtifactStore
from jurisync.core.contracts import (
    FilingGuide,
    FilingOption,
    InitialFilingAction,
    InitialFilingEvent,
    InitialFilingIssue,
    InitialFilingIssueDetail,
    InitialFilingJob,
    InitialFilingOptionsPage,
    InitialFilingPortals,
    InitialFilingProgress,
    InitialFilingStatus,
    InitialFilingSubject,
    InitialFilingSubjectsPage,
)
from jurisync.core.errors import (
    InputError,
    JurisyncError,
    NotConfigured,
    NotEnabled,
    NotFound,
    NotSupported,
    PortalError,
)
from jurisync.core.filing import (
    ArtifactRef,
    AsyncPreparationAdapter,
    FilingIssue,
    FilingRejected,
    FilingRequestSnapshot,
    FilingRunner,
    FilingStatusSnapshot,
    LocalFilingStore,
    OpaqueId,
    PreparationContext,
    RemoteDraftDeleter,
    actor_ref,
)
from jurisync.core.filing.catalog import CatalogField, PortalCatalog, render_guide
from jurisync.core.filing.juntada import JuntadaPreparation
from jurisync.core.filing.models import StoredFilingInput, thaw_json
from jurisync.core.filing.request import FilingRequest, folded, tpu_subjects
from jurisync.core.mcp import DESTRUCTIVE, READ_ONLY, WRITE_IDEMPOTENT, JurisyncServer, tool_errors
from jurisync.hosted import access
from jurisync.hosted.store import Store, Tenant
from jurisync.hosted.vault import Vault

LABEL = "Jurisync Protocolo"
Offset = Annotated[int, Field(ge=0, description="Use next.offset para ler a página seguinte.")]
Label = Annotated[str, Field(min_length=1, max_length=300)]
OpenSession = Callable[[str], AbstractContextManager[Any]]


class DraftAdapter(AsyncPreparationAdapter, RemoteDraftDeleter, Protocol):
    pass


class KzDraftAdapter:
    def __init__(self, portal: str, files: StoredArtifacts, opened: OpenSession) -> None:
        self.portal = portal
        self.files = files
        self.opened = opened
        self.capabilities = KzFilingAdapter(KzFilingApi(None, portal)).capabilities

    def phases(self, spec: StoredFilingInput) -> tuple[str, ...]:
        return KzFilingAdapter(KzFilingApi(None, self.portal)).phases(spec)

    def prepare(self, spec: StoredFilingInput, context: PreparationContext) -> None:
        with self.opened(self.portal) as session:
            KzFilingAdapter(KzFilingApi(session, self.portal, draft_only=True), self.files).prepare(spec, context)

    def delete_remote_draft(self, spec: StoredFilingInput, remote_draft_id: str) -> None:
        with ExitStack() as stack:
            try:
                session = stack.enter_context(self.opened(self.portal))
            except JurisyncError as error:
                raise FilingRejected(
                    str(error), code=error.code, next_step=error.next_step, retryable=error.retryable, actor=error.actor
                ) from None
            KzFilingAdapter(KzFilingApi(session, self.portal, draft_only=True)).delete_remote_draft(
                spec, remote_draft_id
            )


@cache
def catalogues() -> dict[str, PortalCatalog]:
    return {
        **{key: catalog_of(key) for key in sorted(supported_portals())},
        **{
            key: catalog
            for key in sorted(kz_catalog.PORTALS)
            if (catalog := kz_catalog.build_catalog(key)).write_problem() is None
        },
        **{
            key: catalog
            for key in sorted(eproc_catalog.PORTALS & EPROC_PROFILES.keys())
            if (catalog := eproc_catalog.catalog_of(key)).write_problem() is None
        },
    }


def adapters_for(
    catalogs: dict[str, PortalCatalog], files: ArtifactStore, opened: OpenSession
) -> dict[str, DraftAdapter]:
    def open_jsf(portal: portals.Portal) -> AbstractContextManager[Any]:
        return opened(portal.key)

    source = StoredArtifacts(files)
    adapters: dict[str, DraftAdapter] = {}
    for key, catalog in catalogs.items():
        if catalog.family == "pje-jt-kz":
            adapters[key] = KzDraftAdapter(key, source.bounded(MAX_DOCUMENT_BYTES), opened)
        elif catalog.family == "eproc":
            adapters[key] = EprocFilingAdapter(key, opened, files)
        else:
            adapters[key] = PjeFilingAdapter(key, open_jsf, source, fresh_sessions=open_jsf)
    return adapters


class InitialDrafts:
    def __init__(
        self,
        store: Store,
        vault: Vault,
        files: ArtifactStore,
        caller: ContextVar[tuple[Tenant, str] | None],
        offices: access.OfficeCache,
    ) -> None:
        self.store = store
        self.vault = vault
        self.files = files
        self.caller = caller
        self.offices = offices
        self.catalogs = catalogues()
        self.adapters = adapters_for(self.catalogs, files, self._opened)
        self._runtime: tuple[LocalFilingStore, FilingRunner] | None = None

    def start(self, juntadas: Mapping[str, JuntadaPreparation] | None = None) -> None:
        jobs = LocalFilingStore(self.store.path, cipher=self.vault)
        runner = FilingRunner(jobs, self.adapters, juntada_adapters=juntadas)
        try:
            runner.recover()
        except BaseException:
            jobs.close()
            raise
        self._runtime = jobs, runner

    def stop(self) -> None:
        if self._runtime is not None:
            jobs, runner = self._runtime
            self._runtime = None
            if runner.shutdown():
                jobs.close()

    @property
    def runtime(self) -> tuple[LocalFilingStore, FilingRunner]:
        if self._runtime is None:
            raise PortalError("O executor de rascunhos ainda não está disponível.")
        return self._runtime

    def identity(self) -> tuple[Tenant, str]:
        found = self.caller.get()
        if (
            found
            and found[1]
            and (office := self.store.tenant(found[0]["id"])) is not None
            and office["mode"] == "hosted"
            and customers.hosted_protocolo(office["customer"])
        ):
            return office, found[1]
        raise NotEnabled("O preparo de rascunhos exige uma conta com Protocolo habilitado no escritório.")

    def configured_portals(self) -> tuple[str, ...]:
        return tuple(
            portal
            for family in ("pje", "eproc")
            for portal in self.offices.offered(family, access.offered_portals) or ()
        )

    def _grant(self, office: Tenant, subject: str, portal: str) -> bool:
        return self.store.can_file(tenant=office["id"], user=subject, portal=portal)

    def _authorized(self, office: Tenant, subject: str, portal: str) -> PortalCatalog:
        catalog = self.catalogs.get(portal)
        if catalog is None or portal not in self.adapters:
            raise NotSupported("O preparo de iniciais ainda não está disponível neste portal.")
        if not self._grant(office, subject, portal):
            raise NotEnabled("Usuário sem permissão de Protocolo para este escritório e portal.")
        if portal not in self.configured_portals():
            raise NotConfigured("O escritório não tem login configurado no servidor para este portal.")
        return catalog

    def open_juntada(self, portal: str) -> AbstractContextManager[Any]:
        return self._opened(portal, juntada=True)

    @contextmanager
    def _opened(self, portal: str, *, juntada: bool = False) -> Iterator[Any]:
        office, subject = self.identity()
        with self.offices.scope(office):
            if juntada:
                if not self._grant(office, subject, portal):
                    raise NotEnabled("Usuário sem permissão de Protocolo para este escritório e portal.")
                if portal not in self.configured_portals():
                    raise NotConfigured("O escritório não tem login configurado no servidor para este portal.")
                eproc = portal in portals.keys("eproc")
            else:
                eproc = self._authorized(office, subject, portal).family == "eproc"

            def check(key: str) -> None:
                current, user = self.identity()
                if not self._grant(current, user, key):
                    raise NotEnabled("A permissão de Protocolo para este portal foi revogada.")
                if credentials.current_signature() != credentials.signature():
                    raise NotConfigured("As credenciais do escritório mudaram. Consulte o status antes de retomar.")

            if eproc:

                def open_eproc(key: str) -> Any:
                    check(key)
                    return eproc_login(key)

                value = eproc_sessions.fresh_login(portal, open_eproc)
                try:
                    yield value
                finally:
                    value[0].close()
                return

            def login(key: str) -> Any:
                check(key)
                return new_login(key)

            session = sessions.fresh_login(portal, login)
            try:
                yield session
            finally:
                session.close()

    def _pdf(self, tenant: str, artifact_id: str, limit: int | None) -> Artifact:
        try:
            item = self.files.stat(tenant, artifact_id)
        except FileNotFoundError:
            raise NotFound("PDF não encontrado ou expirado. Confira o ID ou faça um novo upload.") from None
        if item.pages is None:
            raise InputError("Informe apenas PDFs validados no upload.")
        if limit is not None and item.size > limit:
            raise InputError("Um PDF excede o limite de tamanho do portal.")
        return item

    def _job(self, job_id: str) -> tuple[str, PortalCatalog]:
        office, subject = self.identity()
        tenant = office["id"]
        jobs, _ = self.runtime
        job = jobs.require_job(tenant, job_id)
        if job.kind != "inicial" or job.user != actor_ref(tenant, subject):
            raise NotFound("Rascunho de inicial não encontrado.")
        with self.offices.scope(office):
            return tenant, self._authorized(office, subject, job.portal)

    def _catalog(self, portal: str) -> PortalCatalog:
        office, subject = self.identity()
        with self.offices.scope(office):
            return self._authorized(office, subject, portal)

    def register(self, server: JurisyncServer) -> None:
        @server.tool(title="Listar portais para preparo de iniciais", annotations=READ_ONLY)
        def protocolo_list_portais_inicial() -> InitialFilingPortals:
            """Liste portais com preparo de rascunho autorizado para esta conta. O advogado protocola no tribunal."""
            with tool_errors(LABEL):
                office, subject = self.identity()
                with self.offices.scope(office):
                    configured = set(self.configured_portals())
                return {
                    "portals": sorted(
                        key for key in self.adapters.keys() & configured if self._grant(office, subject, key)
                    )
                }

        @server.tool(title="Ler guia de preparo de inicial", annotations=READ_ONLY)
        def protocolo_get_guia_inicial(portal: str, offset: Offset = 0) -> FilingGuide:
            """Leia o formato do pedido e os campos do rascunho. Siga truncated.nextOffset."""
            with tool_errors(LABEL):
                catalog = self._catalog(portal)
                remote = catalog.model_copy(
                    update={
                        "options_help": (
                            "   Use protocolo_list_opcoes_inicial para consultar opções por campo e suas dependências.",
                            "   Use PDFs e confira previamente os cadastros das partes no portal.",
                        ),
                        "subject_help": catalog.subject_help
                        or (
                            (
                                "   No PJe-JT, informe jurisdição e classe. No PJe JSF, a TPU/CNJ orienta a busca e "
                                "o portal confirma a seleção durante o preparo."
                            ),
                        ),
                        "validate_command": "",
                    }
                )
                text = render_guide(remote, subject_options_command="protocolo_search_assuntos_inicial", hosted=True)
                answer: dict[str, Any] = {"text": text}
                responses.fit_texts([answer], offset=offset)
                return FilingGuide(portal=portal, **answer)

        @server.tool(title="Listar opções de campo de inicial", annotations=READ_ONLY)
        def protocolo_list_opcoes_inicial(
            portal: str,
            campo: Label,
            dependencias: Annotated[
                list[Label], Field(max_length=8, description="Rótulos na ordem das dependências do campo.")
            ]
            | None = None,
            offset: Offset = 0,
        ) -> InitialFilingOptionsPage:
            """Consulte opções para o rascunho. Copie o rótulo da opção. Siga next.offset."""
            with tool_errors(LABEL):
                catalog = self._catalog(portal)
                field = catalog.field(campo)
                if field is None:
                    raise InputError("Use o ID de um campo do guia, como processo.classe.")
                labels, source, note = self._options(catalog, field, tuple(dependencias or ()))
                items = [FilingOption(campo=campo, rotulo=label) for label in labels]
                shown, more = page_slice(items, offset)
                return InitialFilingOptionsPage(
                    campo=campo,
                    fonte=source,
                    orientacao=note,
                    items=shown,
                    returned=len(shown),
                    total=len(items),
                    next=more,
                )

        @server.tool(title="Buscar assuntos de inicial", annotations=READ_ONLY)
        def protocolo_search_assuntos_inicial(
            portal: str,
            busca: Label,
            jurisdicao: Label | None = None,
            classe: Label | None = None,
            offset: Offset = 0,
        ) -> InitialFilingSubjectsPage:
            """Busque assuntos para o rascunho. PJe-JT exige jurisdição e classe. No Eproc, consulte o guia para
            entender a cobertura dos códigos observados. Siga next.offset."""
            with tool_errors(LABEL):
                catalog = self._catalog(portal)
                items, source = self._subjects(catalog, busca, jurisdicao, classe)
                shown, more = page_slice(items, offset)
                return InitialFilingSubjectsPage(
                    fonte=source, items=shown, returned=len(shown), total=len(items), next=more
                )

        @server.tool(title="Criar preparo de rascunho de inicial", annotations=WRITE_IDEMPOTENT)
        def protocolo_create_inicial(
            pedido: FilingRequest,
            artifact_ids: Annotated[
                list[OpaqueId],
                Field(min_length=1, max_length=100, description="IDs dos PDFs na ordem de pedido.documentos."),
            ],
            idempotency_key: Annotated[
                OpaqueId, Field(description="Chave aleatória em hex. Reuse para o mesmo pedido.")
            ],
        ) -> InitialFilingJob:
            """Inicie o preparo em segundo plano e receba um jobId. Inclua um PDF por documento e um principal.
            Use protocolo_create_link_upload para receber os PDFs do advogado e protocolo_get_link_upload para ler os IDs.
            O rascunho fica em Não Protocolados no PJe ou nas iniciais pendentes de distribuição no Eproc."""
            with tool_errors(LABEL):
                return self._create(pedido, artifact_ids, idempotency_key)

        @server.tool(title="Consultar preparo e rascunho de inicial", annotations=READ_ONLY)
        def protocolo_get_inicial(
            job_id: OpaqueId,
            since_seq: Annotated[int, Field(ge=0, description="Use nextSinceSeq para ler eventos seguintes.")] = 0,
        ) -> InitialFilingStatus:
            """Leia o status salvo e o ID do rascunho sem consultar o tribunal. O advogado revisa e protocola no portal."""
            with tool_errors(LABEL):
                tenant, _ = self._job(job_id)
                _, runner = self.runtime
                return status_reply(runner.status(tenant, job_id, since_seq=since_seq))

        @server.tool(title="Retomar preparo de inicial", annotations=WRITE_IDEMPOTENT)
        def protocolo_resume_inicial(job_id: OpaqueId) -> InitialFilingJob:
            """Retome o preparo seguro pelo jobId e pelo checkpoint. Confira antes o próximo passo no status.
            O advogado protocola o rascunho no portal."""
            with tool_errors(LABEL):
                tenant, catalog = self._job(job_id)
                jobs, runner = self.runtime
                current = runner.status(tenant, job_id)
                if current.next_action.action in ("wait", "manual_protocol_in_portal"):
                    return job_reply(current)
                if current.state in ("queued", "preparing_failed"):
                    spec = jobs.spec(tenant, job_id)
                    assert isinstance(spec, FilingRequestSnapshot)
                    for ref in spec.artifacts:
                        assert ref is not None
                        self._pdf(
                            tenant, ref.artifact_id, self.adapters[catalog.portal].capabilities.max_attachment_bytes
                        )
                return job_reply(runner.start_or_resume(tenant, job_id))

        @server.tool(title="Excluir rascunho de inicial", annotations=DESTRUCTIVE)
        def protocolo_delete_inicial(job_id: OpaqueId) -> InitialFilingJob:
            """Exclua o rascunho vinculado em Não Protocolados no PJe ou nas iniciais pendentes no Eproc."""
            with tool_errors(LABEL):
                tenant, _ = self._job(job_id)
                _, runner = self.runtime
                current = runner.status(tenant, job_id)
                return job_reply(current if current.state == "deleted" else runner.delete(tenant, job_id))

    def _create(self, request: FilingRequest, artifact_ids: list[str], key: str) -> InitialFilingJob:
        office, subject = self.identity()
        with self.offices.scope(office):
            self._authorized(office, subject, request.portal)
        if len(request.documentos) != len(artifact_ids) or len(set(artifact_ids)) != len(artifact_ids):
            raise InputError("Informe um ID de PDF distinto por documento, na ordem de documentos.")
        if sum(doc.principal for doc in request.documentos) != 1:
            raise InputError("Marque exatamente um documento com principal=true.")
        if any(doc.fields().get("texto_editor") for doc in request.documentos):
            raise InputError("O preparo hospedado recebe a petição inicial em PDF.")
        tenant = office["id"]
        pedido = request.model_dump(exclude_unset=True)
        jobs, runner = self.runtime
        if existing := jobs.job_for_key(tenant, key):
            if existing.user != actor_ref(tenant, subject) or existing.portal != request.portal:
                raise InputError("A chave de idempotência já está vinculada a outro pedido.")
            spec = jobs.spec(tenant, existing.id)
            assert isinstance(spec, FilingRequestSnapshot)
            saved = thaw_json(spec.request)
            if [ref.artifact_id for ref in spec.artifacts if ref] != artifact_ids:
                raise InputError("A chave de idempotência já está vinculada a outros PDFs.")
            for doc, original in zip(pedido["documentos"], saved["documentos"], strict=True):
                doc["arquivo"] = original["arquivo"]
            if saved != pedido:
                raise InputError("A chave de idempotência já está vinculada a outro pedido.")
            return job_reply(runner.status(tenant, existing.id))
        adapter = self.adapters[request.portal]
        limit = adapter.capabilities.max_attachment_bytes
        pdfs = [self._pdf(tenant, artifact_id, limit) for artifact_id in artifact_ids]
        refs = []
        for doc, pdf in zip(pedido["documentos"], pdfs, strict=True):
            assert pdf.pages is not None
            doc["arquivo"] = pdf.name
            refs.append(ArtifactRef(artifact_id=pdf.id, sha256=pdf.sha256, size_bytes=pdf.size, pages=pdf.pages))
        try:
            spec = FilingRequestSnapshot(
                tenant=tenant,
                user=subject,
                court=portals.get(request.portal).tribunal,
                request=pedido,
                artifacts=tuple(refs),
            )
            adapter.phases(spec)
        except ValidationError:
            raise InputError("Confira os campos do pedido no guia do portal.") from None
        return job_reply(runner.enqueue(spec, idempotency_key=key))

    def _options(
        self, catalog: PortalCatalog, field: CatalogField, deps: tuple[str, ...]
    ) -> tuple[Sequence[str], Literal["catalogo", "portal"], str]:
        portal, campo = catalog.portal, field.id
        if catalog.family == "pje-jt-kz" and campo in {"processo.jurisdicao", "processo.classe"}:
            if campo == "processo.classe" and len(deps) != 1:
                raise InputError("Informe um rótulo de jurisdição em dependencias.")
            with self._opened(portal) as session:
                api = KzFilingApi(session, portal)
                choices = api.jurisdictions()
                if campo == "processo.classe":
                    choices = api.classes(pick(choices, deps[0]))
            return [row["descricao"] for row in choices], "portal", ""
        binding = KZ_BINDINGS.get(campo) if catalog.family == "pje-jt-kz" else None
        if binding and binding.domain and not binding.domain.params:
            if len(deps) != len(binding.depends_on):
                raise InputError(f"Informe em dependencias: {', '.join(binding.depends_on) or 'nenhum valor'}.")
            with self._opened(portal) as session:
                return PathFields(KzFilingApi(session, portal)).labels(campo, deps), "portal", ""

        if observed := field.observed_options:
            for selection, labels in observed.by_dependency.items():
                if tuple(map(folded, selection)) == tuple(map(folded, deps)):
                    return labels, "catalogo", "Opções observadas no portal. O preparo confirma a escolha."
        if catalog.family not in {"pje-jt-kz", "eproc"} and campo in {"processo.jurisdicao", "processo.classe"}:
            expected = 1 if campo == "processo.jurisdicao" else 2
            if len(deps) != expected:
                raise InputError("Informe matéria e, para listar classes, a jurisdição em dependencias, nessa ordem.")
            choices = filing_options(portal, deps[0], deps[1] if expected == 2 else None, sessions=self._opened)
            return choices[campo], "portal", ""

        note = "" if field.options else "O catálogo não tem os rótulos deste campo. Consulte o seletor no portal."
        return field.options, "catalogo", note

    def _subjects(
        self, catalog: PortalCatalog, search: str, jurisdiction: str | None, judicial_class: str | None
    ) -> tuple[list[InitialFilingSubject], Literal["tpu_cnj", "portal"]]:
        wanted = folded(search)
        if not wanted:
            raise InputError("Informe um código ou trecho do nome do assunto.")
        if catalog.family == "pje-jt-kz":
            if not jurisdiction or not judicial_class:
                raise InputError("Informe jurisdição e classe para buscar assuntos no PJe-JT.")
            with self._opened(catalog.portal) as session:
                api = KzFilingApi(session, catalog.portal)
                forum = pick(api.jurisdictions(), jurisdiction)
                klass = pick(api.classes(forum), judicial_class, "sigla", "codigo")
                rows = api.subjects(forum, klass)
            return [
                InitialFilingSubject(
                    codigo=str(row["codigo"]), nome=row["descricao"], caminho=row.get("assuntoCompleto") or ""
                )
                for row in rows
                if row.get("podeAdicionarAoProcesso") is True
                and (wanted in str(row["codigo"]) or wanted in folded(row["descricao"]))
            ], "portal"
        if catalog.family == "eproc":
            return [
                InitialFilingSubject(codigo=code, nome=name, caminho="")
                for code, name in EPROC_PROFILES[catalog.portal].subject_options
                if wanted in code or wanted in folded(name)
            ], "portal"

        subjects = tpu_subjects()
        return [
            InitialFilingSubject(codigo=code, nome=name, caminho=subjects.get(parent or "", ("", None))[0])
            for code, (name, parent) in subjects.items()
            if code not in catalog.subject_tree_nodes and (wanted in code or wanted in folded(name))
        ], "tpu_cnj"


def pick(rows: list[dict[str, Any]], label: str, *extra: str) -> int:
    wanted = folded(label)
    ids = {
        row["id"] for row in rows if any(wanted == folded(str(row.get(key, ""))) for key in ("id", "descricao", *extra))
    }
    if len(ids) != 1:
        raise InputError("Escolha um rótulo único retornado pelo catálogo do portal.")
    return int(ids.pop())


def page_slice[T](items: Sequence[T], offset: int) -> tuple[list[T], dict[str, object] | None]:
    shown = responses.slice_budget(items, offset=offset)
    if len(responses.compact(shown)) > responses.BUDGET - responses.MARGIN:
        raise PortalError("O portal devolveu um item acima do limite de resposta.")
    end = offset + len(shown)
    return shown, {"offset": end} if end < len(items) else None


def job_reply(status: FilingStatusSnapshot) -> InitialFilingJob:
    return {"jobId": status.job_id, "status": status.state}


def issue_reply(found: FilingIssue) -> InitialFilingIssue:
    """The issue with each detail's fixed text, resolved from its code."""
    answer = found.model_dump(mode="json")
    # Old snapshots pin the engine's next_step. Hosted has no human-resolution endpoint.
    if found.code == "filing_needs_human":
        answer["next_step"] = (
            "Confira os detalhes e peça ao advogado para revisar o pedido e eventual rascunho no portal. "
            "A retomada está bloqueada. Para corrigir o pedido, use um novo job após conferir o anterior."
        )
    answer["details"] = [
        InitialFilingIssueDetail(
            code=item.code,
            item_ref=item.item_ref,
            fields=list(item.fields),
            message=item.message,
            next_step=item.next_step,
        )
        for item in found.details
    ]
    return cast(InitialFilingIssue, answer)


def status_reply(status: FilingStatusSnapshot) -> InitialFilingStatus:
    answer: InitialFilingStatus = {
        **job_reply(status),
        "portal": status.portal,
        "remoteDraftId": status.remote_draft_id,
        "progress": cast(InitialFilingProgress, status.progress.model_dump(mode="json")),
        "events": [],
        "nextSinceSeq": status.next_since_seq,
        "issue": issue_reply(status.issue) if status.issue else None,
        "nextAction": cast(InitialFilingAction, status.next_action.model_dump(mode="json")),
    }
    events = [cast(InitialFilingEvent, event.model_dump(mode="json")) for event in status.events]
    answer["events"] = shown = responses.slice_budget(events, reserve=len(responses.compact(answer)))
    if shown:
        answer["nextSinceSeq"] = shown[-1]["seq"]
    return answer
