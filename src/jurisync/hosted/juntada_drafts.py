"""Hosted MCP tools for draft-only preparation of documents in an existing case."""

from collections.abc import Mapping
from typing import Annotated

from pydantic import Field

from jurisync import portals
from jurisync.connectors.eproc.filing.juntada_adapter import EprocJuntadaAdapter
from jurisync.connectors.pje.filing.juntada_adapter import JsfJuntadaAdapter
from jurisync.connectors.pje.kz_filing.juntada import VALIDATED_PORTALS, KzJuntadaAdapter
from jurisync.core import credentials
from jurisync.core.contracts import (
    JuntadaFilingJob,
    JuntadaFilingOption,
    JuntadaFilingOptionsPage,
    JuntadaFilingPortals,
    JuntadaFilingStatus,
)
from jurisync.core.errors import InputError, NotConfigured, NotEnabled, NotFound, NotSupported
from jurisync.core.filing import OpaqueId, actor_ref
from jurisync.core.filing.juntada import JuntadaAdapter, JuntadaPreparation, pin_juntada_pdf
from jurisync.core.filing.models import JuntadaRequest, JuntadaRequestSnapshot
from jurisync.core.mcp import DESTRUCTIVE, READ_ONLY, WRITE_IDEMPOTENT, JurisyncServer, tool_errors
from jurisync.hosted.initial_drafts import LABEL, InitialDrafts, Offset, job_reply, page_slice, status_reply
from jurisync.hosted.store import Tenant

DRAFT_NOTICE = (
    "O rascunho fica visível no processo do cliente até o advogado assinar ou excluir. "
    "O Jurisync não assina nem envia a juntada."
)


class JuntadaDrafts:
    def __init__(self, initial: InitialDrafts, adapters: Mapping[str, JuntadaAdapter] | None = None) -> None:
        self.initial = initial
        # An installation registers its adapter only after validating the catalog and the draft lifecycle.
        if adapters is None:
            adapters = {
                **{portal: KzJuntadaAdapter(portal, initial.open_juntada) for portal in VALIDATED_PORTALS},
                **{
                    portal: JsfJuntadaAdapter(portal, initial.open_juntada)
                    for portal in ("tjba-1g", "tjba-2g", "trf1-1g", "trf1-2g")
                },
                **{portal: EprocJuntadaAdapter(initial.open_juntada, portal) for portal in ("tjsc-1g", "tjsc-2g")},
            }
        self.preparations = {
            portal: JuntadaPreparation(adapter, initial.files, self._authorize_snapshot)
            for portal, adapter in adapters.items()
            if adapter.catalog.petition_types and adapter.catalog.principal_types
        }

    def _allowed(self, office: Tenant, subject: str, portal: str) -> bool:
        return self.initial.store.can_file(tenant=office["id"], user=subject, portal=portal)

    def _authorized(self, office: Tenant, subject: str, portal: str) -> JuntadaPreparation:
        if (preparation := self.preparations.get(portal)) is None:
            raise NotSupported("O preparo de juntadas ainda não está disponível neste portal.")
        if not self._allowed(office, subject, portal):
            raise NotEnabled("Usuário sem permissão de Protocolo para este escritório e portal.")
        with self.initial.offices.scope(office):
            if portal not in self.initial.configured_portals():
                raise NotConfigured("O escritório não tem login configurado no servidor para este portal.")
        return preparation

    def _authorize_snapshot(self, spec: JuntadaRequestSnapshot) -> None:
        office, subject = self.initial.identity()
        if (office["id"], subject) != (spec.tenant, spec.user) or credentials.tenant() != spec.tenant:
            raise NotEnabled("A sessão não corresponde à conta que criou o rascunho.")
        self._authorized(office, subject, spec.portal)
        if credentials.current_signature() != credentials.signature():
            raise NotConfigured("As credenciais do escritório mudaram. Consulte o status antes de retomar.")

    def _job_tenant(self, job_id: str) -> str:
        office, subject = self.initial.identity()
        tenant = office["id"]
        jobs, _ = self.initial.runtime
        job = jobs.require_job(tenant, job_id)
        if (
            job.kind != "intermediaria"
            or job.user != actor_ref(tenant, subject)
            or not isinstance(jobs.spec(tenant, job_id), JuntadaRequestSnapshot)
        ):
            raise NotFound("Rascunho de juntada não encontrado.")
        self._authorized(office, subject, job.portal)
        return tenant

    def _create(self, request: JuntadaRequest, key: str) -> JuntadaFilingJob:
        office, subject = self.initial.identity()
        preparation = self._authorized(office, subject, request.portal)
        tenant = office["id"]
        jobs, runner = self.initial.runtime
        if existing := jobs.job_for_key(tenant, key):
            if existing.user != actor_ref(tenant, subject) or existing.portal != request.portal:
                raise InputError("A chave de idempotência já está vinculada a outro pedido.")
            saved = jobs.spec(tenant, existing.id)
            if not isinstance(saved, JuntadaRequestSnapshot) or saved.request != request:
                raise InputError("A chave de idempotência já está vinculada a outro pedido.")
            return job_reply(runner.status(tenant, existing.id))
        preparation.adapter.catalog.validate(request)
        refs = tuple(
            pin_juntada_pdf(self.initial.files, tenant, doc.arquivo, preparation.capabilities)
            for doc in request.documentos
        )
        spec = JuntadaRequestSnapshot(
            tenant=tenant, user=subject, court=portals.get(request.portal).tribunal, request=request, artifacts=refs
        )
        return job_reply(runner.enqueue(spec, idempotency_key=key))

    def register(self, server: JurisyncServer) -> None:
        @server.tool(
            title="Listar portais para preparo de juntada",
            description=f"Liste os portais com preparo de juntada autorizado para esta conta. {DRAFT_NOTICE}",
            annotations=READ_ONLY,
        )
        def protocolo_list_portais_juntada() -> JuntadaFilingPortals:
            with tool_errors(LABEL):
                office, subject = self.initial.identity()
                with self.initial.offices.scope(office):
                    configured = set(self.initial.configured_portals())
                return {
                    "portals": sorted(
                        key for key in self.preparations.keys() & configured if self._allowed(office, subject, key)
                    )
                }

        @server.tool(
            title="Listar tipos de petição e documento para juntada",
            description=(
                "Use os códigos dos tipos de petição ou evento e de documento no pedido. "
                f"Siga next.offset para a página seguinte. {DRAFT_NOTICE}"
            ),
            annotations=READ_ONLY,
        )
        def protocolo_list_opcoes_juntada(portal: str, offset: Offset = 0) -> JuntadaFilingOptionsPage:
            with tool_errors(LABEL):
                office, subject = self.initial.identity()
                catalog = self._authorized(office, subject, portal).adapter.catalog
                items = [
                    JuntadaFilingOption(campo="tipo", codigo=code, rotulo=label)
                    for code, label in sorted(catalog.petition_types.items())
                ]
                items.extend(
                    JuntadaFilingOption(
                        campo="documentos.principal",
                        codigo=code,
                        rotulo=option.label,
                        aceitaSigilo=option.supports_secrecy,
                    )
                    for code, option in sorted(catalog.principal_types.items())
                )
                items.extend(
                    JuntadaFilingOption(
                        campo="documentos.anexo", codigo=code, rotulo=option.label, aceitaSigilo=option.supports_secrecy
                    )
                    for code, option in sorted(catalog.attachment_types.items())
                )
                shown, follow = page_slice(items, offset)
                return {"portal": portal, "items": shown, "returned": len(shown), "total": len(items), "next": follow}

        @server.tool(
            title="Preparar rascunho de juntada",
            description=(
                "Inicie o preparo em segundo plano para um processo da carteira do advogado "
                "e receba um jobId. Informe um principal e os IDs dos PDFs recebidos de "
                f"protocolo_get_link_upload em pedido.documentos. {DRAFT_NOTICE}"
            ),
            annotations=WRITE_IDEMPOTENT,
        )
        def protocolo_create_juntada(
            pedido: JuntadaRequest,
            idempotency_key: Annotated[
                OpaqueId, Field(description="Chave aleatória em hex. Reuse para o mesmo pedido.")
            ],
        ) -> JuntadaFilingJob:
            with tool_errors(LABEL):
                return self._create(pedido, idempotency_key)

        @server.tool(
            title="Consultar preparo de juntada",
            description=f"Leia o status salvo, os eventos e o ID do rascunho. {DRAFT_NOTICE}",
            annotations=READ_ONLY,
        )
        def protocolo_get_juntada(
            job_id: OpaqueId,
            since_seq: Annotated[int, Field(ge=0, description="Use nextSinceSeq para ler eventos seguintes.")] = 0,
        ) -> JuntadaFilingStatus:
            with tool_errors(LABEL):
                tenant = self._job_tenant(job_id)
                _, runner = self.initial.runtime
                return status_reply(runner.status(tenant, job_id, since_seq=since_seq))

        @server.tool(
            title="Retomar preparo de juntada",
            description=f"Retome pelo jobId e pelo checkpoint. Confira o próximo passo no status. {DRAFT_NOTICE}",
            annotations=WRITE_IDEMPOTENT,
        )
        def protocolo_resume_juntada(job_id: OpaqueId) -> JuntadaFilingJob:
            with tool_errors(LABEL):
                tenant = self._job_tenant(job_id)
                _, runner = self.initial.runtime
                current = runner.status(tenant, job_id)
                if current.next_action.action in ("wait", "manual_protocol_in_portal"):
                    return job_reply(current)
                if current.state in ("needs_human", "creation_ambiguous") and current.issue is not None:
                    raise InputError(
                        "O preparo aguarda conferência do advogado.",
                        code=current.issue.code,
                        next_step=current.issue.next_step,
                        actor="user",
                    )
                return job_reply(runner.start_or_resume(tenant, job_id))

        @server.tool(
            title="Excluir rascunho de juntada",
            description=(
                "Exclua a minuta pendente vinculada ao jobId, após confirmar o processo e o vínculo. "
                f"Se a exclusão ficar incerta, o advogado deve conferir no portal. {DRAFT_NOTICE}"
            ),
            annotations=DESTRUCTIVE,
        )
        def protocolo_delete_juntada(job_id: OpaqueId) -> JuntadaFilingJob:
            with tool_errors(LABEL):
                tenant = self._job_tenant(job_id)
                _, runner = self.initial.runtime
                current = runner.status(tenant, job_id)
                return job_reply(current if current.state == "deleted" else runner.delete(tenant, job_id))
