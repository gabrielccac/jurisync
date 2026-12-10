"""Background preparation of a PJe-JT (KZ) petição inicial: ``AsyncPreparationAdapter`` and ``RemoteDraftDeleter``.

Phases (``plan.PHASES``): ``create_draft`` (reserved before the POST and bound right after), ``subjects``,
``parties`` (reclamante by CPF, the logged-in lawyer when PJe does not add one, reclamado by CNPJ),
``characteristics`` (valor da causa, justiça gratuita), ``documents`` (the petition as the draft's PDF, then each
attachment) and ``verify``, which only reads the draft back and is the only way to ``ready``. Each phase reads the
draft first and adds only what is missing, so a resumed run never doubles a party, a subject or a document.

It never signs and never files: the capabilities say ``draft_only`` and the lawyer reviews and files the draft in
Não Protocolados. Events carry codes and opaque references (``party-active-01``, ``doc-02``), never a name, a CPF or
a file name.
"""

import base64
import logging
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Protocol

from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.plan import PHASES, Document, KzPlan, Person, digits, plan_from_spec
from jurisync.core.errors import InputError, PortalError
from jurisync.core.filing import (
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    FilingSpec,
    PreparationContext,
)

logger = logging.getLogger(__name__)

MAX_DOCUMENT_BYTES = 10 * 2**20  # uncertain for PJe-JT: the portal refuses what is over its own limit


class ArtifactSource(Protocol):
    def resolve(self, tenant: str, ref: ArtifactRef) -> tuple[str, bytes]: ...


def folded(text: Any) -> str:
    """Case, accents and spacing folded: how two spellings of one name are compared."""
    plain = unicodedata.normalize("NFKD", str(text or ""))
    return " ".join("".join(char for char in plain if not unicodedata.combining(char)).casefold().split())


def _match(items: list[dict], wanted: int | str, keys: tuple[str, ...], what: str) -> dict:
    if isinstance(wanted, int):
        found = [item for item in items if item.get("id") == wanted]
    else:
        target = folded(wanted)
        found = [item for item in items if any(folded(item.get(key)) == target for key in keys)]
    if len(found) != 1:
        raise InputError(f"{what} não foi encontrado (ou é ambíguo) nas opções do PJe.")
    return found[0]


def _rows(parties: dict, pole: str) -> list[dict]:
    rows = parties.get(pole) if isinstance(parties, dict) else None
    return [row for row in rows or [] if isinstance(row, dict) and row.get("status", "A") == "A"]


def _tax_id(row: dict) -> str:
    for key in ("documento", "cpf", "cnpj"):
        if digits(row.get(key)):
            return digits(row.get(key))
    for nested, key in (("pessoaFisica", "cpf"), ("pessoaJuridica", "cnpj")):
        if isinstance(row.get(nested), dict) and digits(row[nested].get(key)):
            return digits(row[nested][key])
    return ""


def _party(parties: dict, pole: str, tax_id: str) -> dict | None:
    return next((row for row in _rows(parties, pole) if _tax_id(row) == tax_id), None)


def _subject_codes(rows: list[dict]) -> list[str]:
    return [str((row.get("assunto") or {}).get("codigo", "")) for row in rows if isinstance(row, dict)]


@dataclass
class Routing:
    jurisdiction: dict
    judicial_class: dict
    subjects: dict[str, dict] = field(default_factory=dict)


class KzFilingAdapter:
    """Prepares one PJe-JT draft on ``api`` (an authenticated ``KzFilingApi``); ``artifacts`` gives the PDFs' bytes."""

    def __init__(self, api: KzFilingApi, artifacts: ArtifactSource | None = None) -> None:
        self.api = api
        self.artifacts = artifacts
        self.capabilities = FilingCapabilities(
            filing_types=("peticao_inicial",),
            max_attachment_bytes=MAX_DOCUMENT_BYTES,
            kinds=("inicial",),
            modes=("draft_only",),
            supports_draft_delete=True,
        )
        self.report: dict[str, Any] = {}
        self._routing: Routing | None = None

    # -- core protocols ------------------------------------------------------------------------------------------

    def plan(self, spec: FilingSpec) -> KzPlan:
        plan = plan_from_spec(spec)
        if plan.portal != self.api.config.key:
            raise InputError("O protocolo é de outro portal.")
        return plan

    def phases(self, spec: FilingSpec) -> tuple[str, ...]:
        self.plan(spec)
        return PHASES

    def prepare(self, spec: FilingSpec, context: PreparationContext) -> None:
        self.run(self.plan(spec), context)

    def delete_remote_draft(self, spec: FilingSpec, remote_draft_id: str) -> None:
        self.plan(spec)
        self.delete(remote_draft_id)

    # -- the work ------------------------------------------------------------------------------------------------

    def run(self, plan: KzPlan, context: PreparationContext) -> dict[str, Any]:
        draft = self._create(plan, context)
        steps = (
            ("subjects", self._subjects),
            ("parties", self._parties),
            ("characteristics", self._characteristics),
            ("documents", self._documents),
        )
        for phase, step in steps:
            if context.completed(phase) == plan.fingerprint:
                context.emit_event(phase, "item_skipped", status="skipped")
                continue
            context.heartbeat()
            step(plan, draft, context)
            context.record_phase_done(phase, plan.fingerprint)
        report = self.verify(plan, draft)
        self.report = report
        if report["problems"]:
            for _problem in report["problems"]:
                context.emit_event("verify", "mismatch", status="failed", error_code="filing_needs_human")
            raise FilingNeedsHuman(
                "A conferência do rascunho no PJe encontrou diferenças: " + ", ".join(report["problems"])
            )
        context.emit_event("verify", "verified")
        context.record_phase_done("verify", plan.fingerprint)
        return report

    def routing(self, plan: KzPlan) -> Routing:
        if self._routing is None:
            jurisdiction = _match(self.api.jurisdictions(), plan.jurisdiction, ("descricao",), "A jurisdição")
            judicial_class = _match(
                self.api.classes(jurisdiction["id"]),
                plan.judicial_class,
                ("sigla", "codigo", "descricao"),
                "A classe judicial",
            )
            self._routing = Routing(jurisdiction, judicial_class)
        return self._routing

    def _subject_options(self, plan: KzPlan) -> dict[str, dict]:
        routing = self.routing(plan)
        if not routing.subjects:
            options = self.api.subjects(routing.jurisdiction["id"], routing.judicial_class["id"])
            routing.subjects = {str(item.get("codigo")): item for item in options if isinstance(item, dict)}
        return routing.subjects

    def _create(self, plan: KzPlan, context: PreparationContext) -> str:
        bound = context.remote_draft_id
        if bound is not None:
            if context.completed("create_draft") is None:
                context.record_phase_done("create_draft", plan.fingerprint)
            return bound
        routing = self.routing(plan)
        body = {
            "jurisdicao": routing.jurisdiction,
            "classeJudicial": routing.judicial_class,
            "juizoDigital": plan.digital,
            "numeroProcessoReferencia": None,
        }
        context.emit_event("create_draft", "creating")
        context.reserve_remote_creation()
        draft = self.api.create(body)
        context.bind_remote_draft(draft)
        context.record_phase_done("create_draft", plan.fingerprint)
        return draft

    def _subjects(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        options = self._subject_options(plan)
        missing = [code for code in plan.subjects if code not in options]
        if missing:
            raise InputError("Um assunto do protocolo não está entre os assuntos da classe e jurisdição no PJe.")
        rows = self.api.draft_subjects(draft)
        present = _subject_codes(rows)
        has_principal = any(row.get("principal") for row in rows if isinstance(row, dict))
        for index, code in enumerate(plan.subjects, 1):
            ref = f"subject-{index:02d}"
            if code in present:
                context.emit_event("subjects", "item_skipped", item_ref=ref, status="skipped")
            else:
                principal = index == 1 and not has_principal
                self.api.add_subject(draft, options[code], principal)
                context.emit_event("subjects", "item_done", item_ref=ref)
            context.update_items("subjects", done=index, total=len(plan.subjects))

    def _person(self, person: Person, natural: bool) -> dict:
        found = (
            self.api.natural_person(person.tax_id, register=True) if natural else self.api.legal_person(person.tax_id)
        )
        if not found or not str(found.get("id", "")).isdigit():
            raise FilingNeedsHuman(
                "A parte não está cadastrada no PJe por este "
                + ("CPF" if natural else "CNPJ")
                + "; cadastre-a no portal e retome."
            )
        if folded(found.get("nome")) != folded(person.name):
            raise FilingNeedsHuman("O nome da parte não confere com o cadastro do documento no PJe; confira o payload.")
        return found

    def _add_party(self, draft: str, person: dict, pole: str, type_id: int) -> None:
        addresses = self.api.addresses(int(person["id"]))
        address = max((item["id"] for item in addresses if isinstance(item.get("id"), int)), default=None)
        self.api.add_party(
            draft,
            {
                "polo": pole,
                "principal": True,
                "idProcesso": int(draft),
                "idTipoParte": type_id,
                "idPessoa": int(person["id"]),
                "idEndereco": address,
                "enderecoDesconhecido": address is None,
                "representados": [],
            },
        )

    def _parties(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        types = self.api.party_types(self.routing(plan).judicial_class["id"]) or {}
        if not all(str(types.get(key, "")).isdigit() for key in ("idTipoPartePoloAtivo", "idTipoPartePoloPassivo")):
            raise PortalError("O PJe não informou os tipos de parte dos polos desta classe.")
        parties = self.api.parties(draft)
        done = 0
        if _party(parties, "ATIVO", plan.author.tax_id) is None:
            person = self._person(plan.author, natural=True)
            self._add_party(draft, person, "A", int(types["idTipoPartePoloAtivo"]))
            context.emit_event("parties", "party_added", item_ref="party-active-01")
            parties = self.api.parties(draft)
        else:
            context.emit_event("parties", "item_skipped", item_ref="party-active-01", status="skipped")
        done += 1
        context.update_items("parties", done=done, total=2)
        author = _party(parties, "ATIVO", plan.author.tax_id)
        if author is None:
            raise PortalError("O PJe aceitou o reclamante, mas ele não aparece no polo ativo.")
        if author.get("representantes"):
            context.emit_event("parties", "item_skipped", item_ref="rep-01", status="skipped")
        else:
            try:
                self.api.add_lawyers(draft, [int(author["id"])], [self.api.user])
                context.emit_event("parties", "party_added", item_ref="rep-01")
            except PortalError:
                # The verification says so; the other phases still run so one live run shows everything.
                context.emit_event("parties", "item_failed", item_ref="rep-01", status="warning")
        context.update_items("representatives", done=1, total=1)
        if _party(parties, "PASSIVO", plan.defendant.tax_id) is None:
            person = self._person(plan.defendant, natural=False)
            self._add_party(draft, person, "P", int(types["idTipoPartePoloPassivo"]))
            context.emit_event("parties", "party_added", item_ref="party-passive-01")
        else:
            context.emit_event("parties", "item_skipped", item_ref="party-passive-01", status="skipped")
        context.update_items("parties", done=2, total=2)

    def _characteristics(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        process = self.api.process(draft)
        cents = plan.claim_value_cents
        value = cents // 100 if cents % 100 == 0 else cents / 100  # a number, as the pjekz app sends it
        if process.get("valorDaCausa") == value and bool(process.get("justicaGratuita")) == plan.legal_aid:
            context.emit_event("characteristics", "item_skipped", status="skipped")
            return
        process.update(valorDaCausa=value, justicaGratuita=plan.legal_aid)
        # The app always sends processoJT with the process ID, though the read leaves it out; TRT5 refuses the PUT
        # without it as a permission error (ARQ-516, live run 12/2026).
        process["processoJT"] = {**(process.get("processoJT") or {}), "idProcesso": process["id"]}
        self.api.save_process(process)
        context.emit_event("characteristics", "field_set")

    def _content(self, plan: KzPlan, document: Document) -> tuple[str, bytes]:
        if self.artifacts is None:
            raise InputError("Os documentos do protocolo não estão disponíveis para esta execução.")
        name, content = self.artifacts.resolve(plan.tenant, document.artifact)
        if len(content) > MAX_DOCUMENT_BYTES:
            raise InputError("Um documento passa do limite de tamanho do PJe-JT.")
        if len(content) != document.artifact.size_bytes:
            raise InputError("Um documento não confere com o conteúdo revisado.")
        return name, content

    def _documents(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        total = 1 + len(plan.attachments)
        main = self.api.main_draft_document(draft)
        if main and main.get("id") and main.get("tamanho") == plan.main.artifact.size_bytes:
            context.emit_event("documents", "already_attached", item_ref=plan.main.ref)
        else:
            name, content = self._content(plan, plan.main)
            # The pjekz app's own body (captured on TRT5, 12/2026): the type as idTipo plus its name in tipo, and the
            # document structure of the autuação's parameters; idTipoDocumento alone is "Tipo de documento não
            # suportado" (PJE-011).
            type_id = self.api.initial_petition_type()
            body = {
                **(main or {}),
                "responder": True,
                "estruturaDocumento": self.api.document_structure(draft),
                "tipoArquivo": "PDF",
                "tipo": "Petição Inicial",
                "idTipo": type_id,
                "anexos": (main or {}).get("anexos") or [],
                "titulo": plan.main.title,
                "conteudoBase64": base64.b64encode(content).decode("ascii"),
                "nomeArquivo": name,
                "persistirPDF": True,
                "tamanho": len(content),
                "mimeType": "application/pdf",
            }
            saved = self.api.save_main_document(draft, body)
            main = saved if saved.get("id") else self.api.main_draft_document(draft)
            context.emit_event("documents", "document_attached", item_ref=plan.main.ref)
        if not main or not main.get("id"):
            raise PortalError("O PJe salvou a petição, mas ela não aparece no rascunho.")
        context.update_items("documents", done=1, total=total)
        attached = self._attachments(draft, int(main["id"]), main)
        types = self.api.attachment_types(draft) if plan.attachments else {}
        unknown = [document.type_id for document in plan.attachments if document.type_id not in types]
        if unknown:
            raise InputError(
                "Um anexo usa um tipo de documento que esta autuação do PJe-JT não aceita; confira o tipo numérico.",
            )
        for index, document in enumerate(plan.attachments, 2):
            key = (folded(document.title), document.artifact.size_bytes, document.type_id)
            if key in attached:
                context.emit_event("documents", "already_attached", item_ref=document.ref)
            else:
                name, content = self._content(plan, document)
                self.api.save_attachment(
                    draft,
                    {
                        "idProcesso": int(draft),
                        "idDocumentoPrincipal": int(main["id"]),
                        # As the petition's body: the type as idTipo plus its name in tipo (PJE-011 otherwise).
                        "idTipoDocumento": document.type_id,
                        "idTipo": document.type_id,
                        "tipo": types.get(document.type_id or 0, ""),
                        "titulo": document.title,
                        "tipoArquivo": "PDF",
                        "persistirPDF": True,
                        "nomeArquivo": name,
                        "mimeType": "application/pdf",
                        "tamanho": len(content),
                        "conteudoBase64": base64.b64encode(content).decode("ascii"),
                        "sigiloso": False,
                        "numeroOrdem": index - 1,
                    },
                )
                attached.add(key)
                context.emit_event("documents", "document_attached", item_ref=document.ref)
            context.update_items("documents", done=index, total=total)
            context.update_items("attachments", done=index - 1, total=len(plan.attachments))

    def _attachments(self, draft: str, main_id: int, main: dict | None = None) -> set[tuple[str, Any, Any]]:
        """(title, size, type ID) of each attachment of the petition: from the draft's documents and the minuta's own list."""
        rows = [row for row in self.api.documents(draft) if row.get("idDocumentoPrincipal") == main_id]
        rows += [row for row in (main or {}).get("anexos") or [] if isinstance(row, dict)]
        return {
            (folded(row.get("titulo")), row.get("tamanho"), row.get("idTipoDocumento"))
            for row in rows
            if row.get("ativo", True) is not False
        }

    # -- read-only verification ----------------------------------------------------------------------------------

    def verify(self, plan: KzPlan, draft: str) -> dict[str, Any]:
        """Read the draft back and list what differs from the plan (codes only, never a value)."""
        routing = self.routing(plan)
        process = self.api.process(draft)
        parties = self.api.parties(draft)
        subjects = _subject_codes(self.api.draft_subjects(draft))
        main = self.api.main_draft_document(draft)
        main_id = int(main["id"]) if main and str(main.get("id", "")).isdigit() else None
        attached = self._attachments(draft, main_id, main) if main_id is not None else set()
        author = _party(parties, "ATIVO", plan.author.tax_id)
        checks = {
            "jurisdicao": (process.get("jurisdicao") or {}).get("id") == routing.jurisdiction["id"],
            "classe": (process.get("classeJudicial") or {}).get("id") == routing.judicial_class["id"],
            "assuntos": set(plan.subjects) <= set(subjects),
            "assunto_principal": bool(subjects) and plan.subjects[0] in subjects,
            "reclamante": author is not None,
            "advogado": bool(author and author.get("representantes")),
            "reclamado": _party(parties, "PASSIVO", plan.defendant.tax_id) is not None,
            "valor_causa": process.get("valorDaCausa") == plan.claim_value_cents / 100,
            "justica_gratuita": bool(process.get("justicaGratuita")) == plan.legal_aid,
            "peticao": main_id is not None,
            "anexos": all(
                (folded(item.title), item.artifact.size_bytes, item.type_id) in attached for item in plan.attachments
            ),
        }
        return {
            "draftId": draft,
            "checks": checks,
            "problems": [name for name, ok in checks.items() if not ok],
            "counts": {
                "assuntos": len(subjects),
                "poloAtivo": len(_rows(parties, "ATIVO")),
                "poloPassivo": len(_rows(parties, "PASSIVO")),
                "anexos": len(attached),
            },
        }

    # -- deletion ------------------------------------------------------------------------------------------------

    def delete(self, draft: str) -> dict[str, Any]:
        """Remove a draft from Não Protocolados and confirm it is no longer listed. A process with a number (filed) is
        refused before anything is sent."""
        if not str(draft).isdigit():
            raise InputError("O número do rascunho do PJe-JT é só dígitos.")
        listed = bool(self.api.pending(draft))
        if not listed:
            process = self.api.process(draft)  # NotFound when there is no such draft
            if not isinstance(process, dict) or process.get("numero") or process.get("numeroProcesso"):
                raise InputError("Este processo não é um rascunho não protocolado; nada foi removido.")
        self.api.remove([int(draft)])
        if self.api.pending(draft):
            raise PortalError(
                "O PJe aceitou a remoção, mas o rascunho continua em Não Protocolados.",
                code="filing_delete_uncertain",
                next_step="confira no portal se o rascunho foi excluído antes de qualquer nova ação.",
            )
        return {"draftId": draft, "deleted": True, "wasListed": listed}
