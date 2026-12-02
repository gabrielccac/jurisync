"""The hosted filing workflow. Portal adapters are installed here as they become available."""

import json
from collections.abc import Mapping
from typing import Annotated, Literal

from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver import Context
from pydantic import BaseModel, Field, SecretStr

from jurisync import portals, registry
from jurisync.core import cnj
from jurisync.core.errors import InputError, NotEnabled, NotFound, NotSupported
from jurisync.core.filing import FilingAdapter, FilingAttachment, FilingDraft, FilingService, OpaqueId
from jurisync.core.mcp import DESTRUCTIVE, READ_ONLY, WRITE_IDEMPOTENT, JurisyncServer, tool_errors
from jurisync.hosted import limits

LABEL = "Jurisync Protocolo"
INSTRUCTIONS = (
    "Protocolos e juntadas em processos existentes. Prepare com os IDs dos PDFs enviados a /artifacts. "
    "Antes de enviar, obtenha a confirmação, mostre o resumo completo ao advogado e aguarde a aprovação explícita. "
    "Use o token somente no envio do rascunho confirmado. Se houver incerteza, consulte o recibo e peça ao advogado "
    "que confira o portal antes de preparar outro envio."
)
ADAPTERS: Mapping[str, FilingAdapter] = {}


class PortalCheck(BaseModel):
    portal_checked: Literal["confirmo"] = Field(
        description="Digite confirmo se você verificou no portal que o protocolo deste rascunho não aconteceu."
    )


def user_ref(vault, tenant, subject):
    return vault.seal(f"filing-user:{tenant}:{subject}") if subject else ""


def create_server(store, vault, files, caller, *, adapters: Mapping[str, FilingAdapter] | None = None):
    available = dict(ADAPTERS if adapters is None else adapters)
    filing = FilingService(store, vault, available, can_file=store.can_file)
    server = JurisyncServer(f"jurisync-{registry.PROTOCOLO}", instructions=INSTRUCTIONS)

    def identity():
        found = caller.get()
        if found is None or not found[1]:
            raise NotEnabled("Entre com a sua conta do escritório para protocolar.")
        return found[0]["id"], found[1]

    def adapter_for(tenant, subject, portal):
        adapter = available.get(portal)
        if adapter is None:
            raise NotSupported("O protocolo ainda não está disponível neste portal.")
        require_permission(tenant, subject, portal)
        return adapter

    def require_permission(tenant, subject, portal):
        if not store.can_file(tenant=tenant, user=subject, portal=portal):
            raise NotEnabled("Usuário sem permissão para protocolar neste escritório e portal.")

    def snapshot_context(tenant, draft_id):
        return f"jurisync-filing-snapshot:{tenant}:{draft_id}"

    def remember(draft_id, draft):
        context = snapshot_context(draft.tenant, draft_id)
        payload = draft.model_dump_json(exclude={"tenant", "user"})
        stored = store.remember_filing_snapshot(draft.tenant, draft_id, vault.encrypt_secret(context, payload))
        if vault.decrypt_secret(context, stored) != payload:
            raise InputError("A chave de idempotência já está vinculada a outro rascunho.")

    def load_draft(draft_id):
        tenant, subject = identity()
        job = store.filing_job(tenant, draft_id)
        if job is None or job["user"] != user_ref(vault, tenant, subject):
            raise NotFound("Rascunho de protocolo não encontrado.")
        require_permission(tenant, subject, job["portal"])
        stored = store.filing_snapshot(tenant, draft_id)
        if stored is None:
            raise NotFound("Conteúdo do rascunho de protocolo não encontrado.")
        data = json.loads(vault.decrypt_secret(snapshot_context(tenant, draft_id), stored))
        draft = FilingDraft.model_validate_json(json.dumps({"tenant": tenant, "user": subject, **data}))
        return job, draft

    def pdf(tenant, artifact_id, max_bytes):
        try:
            item = files.stat(tenant, artifact_id)
        except FileNotFoundError:
            raise NotFound("PDF do rascunho não encontrado. Confira o ID ou faça um novo upload.") from None
        if item.pages is None:
            raise InputError("O protocolo aceita apenas PDFs validados no upload.")
        if max_bytes is not None and item.size > max_bytes:
            raise InputError("Um PDF excede o limite de tamanho do portal.")
        return item

    @server.tool(title="Preparar rascunho de protocolo", annotations=WRITE_IDEMPOTENT)
    def protocolo_create_rascunho(
        process_number: Annotated[str, Field(description="CNJ process number, with or without punctuation.")],
        portal: Annotated[str, Field(description="Court portal key.")],
        filing_type: Annotated[str, Field(description="One of the portal's supported petição or juntada types.")],
        artifact_ids: Annotated[list[OpaqueId], Field(min_length=1, max_length=100, description="Ordered PDF IDs.")],
        idempotency_key: Annotated[OpaqueId, Field(description="Random 32-digit lowercase hex ID. Reuse for retries.")],
    ) -> dict:
        """Prepare a rascunho for an existing process using uploaded PDFs. Does not submit.

        Cost: Prepares the portal draft and attaches the PDFs in order.
        Answer: Draft ID to inspect and confirm."""
        with tool_errors(LABEL):
            tenant, subject = identity()
            caps = adapter_for(tenant, subject, portal).capabilities
            process = cnj.mask(process_number)
            if process is None or (process_number != process and process_number != cnj.digits(process)):
                raise InputError("Informe um número CNJ completo, com ou sem pontuação.")
            if len(set(artifact_ids)) != len(artifact_ids):
                raise InputError("Cada PDF deve aparecer uma vez na lista de anexos.")
            attachments = []
            for artifact_id in artifact_ids:
                item = pdf(tenant, artifact_id, caps.max_attachment_bytes)
                assert item.pages is not None
                attachments.append(FilingAttachment(artifact_id=item.id, pages=item.pages, sha256=item.sha256))
            draft = FilingDraft(
                tenant=tenant,
                user=subject,
                portal=portal,
                court=portals.get(portal).tribunal,
                process_number=process,
                filing_type=filing_type,
                attachments=tuple(attachments),
            )
            return {
                "draftId": filing.prepare(draft, subject=subject, idempotency_key=idempotency_key, remember=remember)
            }

    @server.tool(title="Consultar capacidades de protocolo", annotations=READ_ONLY)
    def protocolo_get_capacidades(portal: str) -> dict:
        """Read-only. Check whether the portal can receive petições and juntadas before preparing.

        Cost: Local lookup.
        Answer: Supported types, PDF limits and required signatures."""
        with tool_errors(LABEL):
            tenant, subject = identity()
            caps = adapter_for(tenant, subject, portal).capabilities
            return {
                "portal": portal,
                "filingTypes": caps.filing_types,
                "maxAttachmentBytes": caps.max_attachment_bytes,
                "maxAttachmentPages": caps.max_attachment_pages,
                "requiredSignatures": caps.required_signatures,
            }

    def summary(draft, *, with_names=False):
        attachments = []
        for item in draft.attachments:
            entry = {"artifactId": item.artifact_id, "pages": item.pages, "sha256Short": item.sha256[:12]}
            if with_names:
                artifact = pdf(draft.tenant, item.artifact_id, None)
                if artifact.sha256 != item.sha256 or artifact.pages != item.pages:
                    raise InputError("O PDF já não corresponde ao rascunho revisado.")
                entry["name"] = artifact.name
            attachments.append(entry)
        return {
            "processNumber": draft.process_number,
            "court": draft.court,
            "portal": draft.portal,
            "filingType": draft.filing_type,
            "files": attachments,
        }

    @server.tool(title="Consultar rascunho e status", annotations=READ_ONLY)
    def protocolo_get_rascunho(draft_id: OpaqueId) -> dict:
        """Read-only. Inspect a rascunho and its recorded status.

        Cost: Local lookup.
        Answer: Draft summary, status and opaque receipt reference if recorded."""
        with tool_errors(LABEL):
            job, draft = load_draft(draft_id)
            return {
                "draftId": draft_id,
                "status": job["state"],
                "receiptRef": job["receipt_ref"],
                "summary": summary(draft),
            }

    def confirm(draft_id, *, replace_confirmation=False):
        job, draft = load_draft(draft_id)
        if replace_confirmation and job["state"] != "confirmed":
            raise InputError("A renovação exige um rascunho já confirmado e ainda pendente de envio.")
        review = summary(draft, with_names=True)
        confirmation = filing.confirm(draft_id, draft, subject=draft.user, replace_confirmation=replace_confirmation)
        return {
            "draftId": draft_id,
            "confirmationToken": confirmation.confirmation_token.get_secret_value(),
            "expiresAt": confirmation.expires_at,
            "summary": review,
            "nextStep": "Mostre este resumo ao advogado e aguarde a aprovação explícita antes do envio.",
        }

    @server.tool(title="Confirmar rascunho de protocolo", annotations=DESTRUCTIVE)
    def protocolo_create_confirmacao(draft_id: OpaqueId) -> dict:
        """Issue a one-time token. Show the complete summary to the lawyer and wait for explicit approval to submit.

        Cost: Verifies the portal draft.
        Answer: Process, court, type, files with names, pages and short SHA-256, token and expiry (Unix seconds)."""
        with tool_errors(LABEL):
            return confirm(draft_id)

    @server.tool(title="Renovar confirmação de protocolo", annotations=DESTRUCTIVE)
    def protocolo_update_confirmacao(draft_id: OpaqueId) -> dict:
        """Renew a lost or expired token. Show the complete summary and wait for the lawyer's explicit approval.

        Cost: Verifies the portal draft and invalidates the previous token.
        Answer: Complete review summary, new one-time token and expiry (Unix seconds)."""
        with tool_errors(LABEL):
            return confirm(draft_id, replace_confirmation=True)

    @server.tool(title="Enviar protocolo confirmado", annotations=DESTRUCTIVE)
    def protocolo_complete_envio(
        draft_id: OpaqueId,
        confirmation_token: Annotated[SecretStr, Field(description="One-time token issued for this draft.")],
    ) -> dict:
        """Submit the confirmed rascunho only after the lawyer explicitly approves the displayed summary.

        Cost: Consumes the token and attempts submission once; check the receipt if uncertain.
        Answer: Submitted status, protocol number and opaque receipt reference."""
        with tool_errors(LABEL):
            _, draft = load_draft(draft_id)
            receipt = filing.submit(
                draft_id, draft, subject=draft.user, confirmation_token=confirmation_token.get_secret_value()
            )
            return {
                "draftId": draft_id,
                "status": "submitted",
                "receiptRef": receipt.receipt_ref,
                "protocolNumber": receipt.protocol_number,
            }

    @server.tool(title="Conferir recibo de protocolo", annotations=DESTRUCTIVE)
    def protocolo_verify_recibo(draft_id: OpaqueId) -> dict:
        """Look for a receipt in the portal after an attempted submission.

        Cost: Portal lookup; definitive evidence of no submission can clear an ambiguous draft as failed.
        Answer: Recorded status and receipt if found."""
        with tool_errors(LABEL):
            job, draft = load_draft(draft_id)
            receipt = filing.check_receipt(draft_id, draft, subject=draft.user)
            result = {"draftId": draft_id, "status": job["state"]}
            if receipt == "not_submitted":
                return {**result, "status": "failed"}
            if receipt is None:
                return {**result, "receiptRef": job["receipt_ref"]}
            return {**result, "receiptRef": receipt.receipt_ref, "protocolNumber": receipt.protocol_number}

    @server.tool(title="Liberar novo protocolo após envio incerto", annotations=DESTRUCTIVE)
    async def protocolo_update_envio_incerto(draft_id: OpaqueId, ctx: Context) -> dict:
        """Resolve an ambiguous submission only when the lawyer directly attests they checked the portal.

        Cost: Requires a client with MCP form elicitation and records the signed-in user's attestation.
        Answer: Failed status, which permits a new draft after the attestation."""
        with tool_errors(LABEL):
            job, draft = await limits.in_control(load_draft, draft_id)
            if job["state"] != "ambiguous":
                raise InputError("Somente um envio incerto pode ser liberado.")
            capabilities = ctx.session.client_capabilities
            if not capabilities or not capabilities.elicitation:
                raise NotEnabled("Use um cliente MCP que ofereça confirmação humana por formulário.")
            answer = await ctx.elicit(
                f"Confira no portal {draft.portal} o processo {draft.process_number}. Confirme somente se "
                "o protocolo deste rascunho não ocorreu. A liberação permite preparar um novo envio.",
                PortalCheck,
            )
            if not isinstance(answer, AcceptedElicitation):
                raise InputError("A liberação depende da confirmação explícita do advogado.")
            await limits.in_control(
                lambda: filing.resolve_ambiguous(
                    draft_id,
                    draft,
                    subject=draft.user,
                    confirmed_not_submitted=answer.data.portal_checked == "confirmo",
                )
            )
            return {"draftId": draft_id, "status": "failed"}

    return server
