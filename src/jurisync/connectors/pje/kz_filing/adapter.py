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
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Protocol

from jurisync.connectors.pje.filing.local import CheckpointContext
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.plan import PHASES, Document, KzPlan, Person, digits, plan_from_spec
from jurisync.core.errors import InputError, PortalError, PortalUnavailable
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
    for key in ("cpf", "cnpj"):
        if digits(row.get(key)):
            return digits(row.get(key))
    for nested, key in (("pessoaFisica", "cpf"), ("pessoaJuridica", "cnpj")):
        if isinstance(row.get(nested), dict) and digits(row[nested].get(key)):
            return digits(row[nested][key])
    return digits(row.get("documento"))


def _party(parties: dict, pole: str, tax_id: str) -> dict | None:
    return next((row for row in _rows(parties, pole) if _tax_id(row) == tax_id), None)


def _subject_codes(rows: list[dict]) -> list[str]:
    return [str((row.get("assunto") or {}).get("codigo", "")) for row in rows if isinstance(row, dict)]


def _priority_ids(rows: list[dict], person: int) -> set[int]:
    return {
        row["prioridadeProcessual"]["id"]
        for row in rows
        if row.get("idPessoa") == person and isinstance(row.get("prioridadeProcessual"), dict)
    }


@dataclass
class Routing:
    jurisdiction: dict
    judicial_class: dict
    subjects: dict[str, dict] = field(default_factory=dict)
    party_types: dict = field(default_factory=dict)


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

    def _measure(self, context: PreparationContext, phase: str):
        if isinstance(context, CheckpointContext):
            return context.timeline.measure(phase, lambda: self.api.requests)
        return nullcontext()

    def run(self, plan: KzPlan, context: PreparationContext) -> dict[str, Any]:
        with self._measure(context, "create_draft"):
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
            with self._measure(context, phase):
                step(plan, draft, context)
                context.record_phase_done(phase, plan.fingerprint)
        with self._measure(context, "verify"):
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
            routing.subjects = {
                str(item.get("codigo")): item
                for item in options
                if isinstance(item, dict) and item.get("podeAdicionarAoProcesso") is True
            }
        return routing.subjects

    def _check_subject_options(self, plan: KzPlan) -> dict[str, dict]:
        options = self._subject_options(plan)
        for code in plan.subjects:
            item = options.get(code)
            if item is None:
                raise InputError("processo.assuntos: um código não é selecionável nesta classe e jurisdição.")
            name = plan.subject_names.get(code)
            if name and folded(name) != folded(item.get("descricao")):
                raise InputError("processo.assuntos: o nome não confere com o código nas opções do PJe.")
            search = plan.subject_searches.get(code)
            if search and not any(
                folded(search) in folded(value) for value in (code, item.get("descricao"), item.get("assuntoCompleto"))
            ):
                raise InputError("processo.assuntos: a busca informada não retorna o assunto escolhido.")
        return options

    def _party_types(self, plan: KzPlan) -> dict:
        routing = self.routing(plan)
        if not routing.party_types:
            types = self.api.party_types(routing.judicial_class["id"]) or {}
            for pole, key in (("Ativo", "papelAtivo"), ("Passivo", "papelPassivo")):
                if not str(types.get(f"idTipoPartePolo{pole}", "")).isdigit():
                    raise PortalError("O PJe não informou os tipos de parte dos polos desta classe.")
                if key in plan.roles and folded(plan.roles[key]) != folded(types.get(f"descricaoTipoPartePolo{pole}")):
                    raise InputError(
                        f"parte.papel_polo_{pole.lower()}: o papel não é o indicado pelo PJe para esta classe."
                    )
            routing.party_types = types
        return routing.party_types

    def _priority_options(self, plan: KzPlan) -> list[dict]:
        if not plan.priorities:
            return []
        options = [row for row in self.api.priorities() if row.get("ativo", True)]
        selected = [_match(options, label, ("descricao",), "processo.prioridades") for label in plan.priorities]
        if any(row.get("tipoPessoaPermitido") not in {"F", "A"} or row.get("codigo") == "P04" for row in selected):
            raise InputError(
                "processo.prioridades: esta prioridade não se aplica ao autor pessoa física ou exige dados complementares."
            )
        return selected

    def _create(self, plan: KzPlan, context: PreparationContext) -> str:
        bound = context.remote_draft_id
        if bound is not None:
            if context.completed("create_draft") is None:
                context.record_phase_done("create_draft", plan.fingerprint)
            return bound
        routing = self.routing(plan)
        if routing.judicial_class.get("requerProcessoReferenciaCodigo") == "OB":
            raise InputError(
                "processo.processo_referencia: esta classe exige um processo de referência, ainda pendente."
            )
        self._check_subject_options(plan)
        self._party_types(plan)
        self._priority_options(plan)
        if plan.lawyer is not None:
            self._lawyer(plan)
        if not plan.register_author or plan.author.address is not None:
            author = self._person(plan.author, natural=True, register=False)
            if plan.author.address is not None:
                self._address(plan.author, author)
        if not plan.register_author:
            self._person(plan.defendant, natural=False)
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
        options = self._check_subject_options(plan)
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

    def _person(self, person: Person, natural: bool, *, register: bool = True) -> dict:
        found = (
            self.api.natural_person(person.tax_id, register=register)
            if natural
            else self.api.legal_person(person.tax_id)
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

    def _address(self, person: Person, registered: dict) -> int | None:
        rows = self.api.addresses(int(registered["id"]))
        if person.address is None:
            return max((row["id"] for row in rows if isinstance(row.get("id"), int)), default=None)
        expected = person.address
        candidates = [
            row["id"]
            for row in rows
            if isinstance(row.get("id"), int)
            and digits(row.get("nroCep")) == digits(expected.cep)
            and folded(row.get("numero")) == folded(expected.numero)
            and (expected.complemento is None or folded(row.get("complemento")) == folded(expected.complemento))
        ]
        if len(candidates) != 1:
            raise FilingNeedsHuman(
                "parte.endereco: CEP, número e complemento devem identificar um endereço já cadastrado."
            )
        return candidates[0]

    def _lawyer(self, plan: KzPlan) -> int:
        user = self.api.user
        expected = plan.lawyer
        if expected is not None:
            found = self.api.lawyer(user)
            state = (found.get("ufOab") or {}).get("sigla")
            if (
                _tax_id(found) != digits(expected.cpf)
                or folded(found.get("nome")) != folded(expected.name)
                or folded(state) != folded(expected.oab_state)
                or folded(found.get("numeroOab")) != folded(expected.oab_number)
            ):
                raise InputError("representante.cpf: CPF, nome e OAB devem corresponder ao advogado da sessão.")
        return user

    def _add_party(self, draft: str, person: dict, pole: str, type_id: int, address: int | None) -> None:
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
        types = self._party_types(plan)
        parties = self.api.parties(draft)
        done = 0
        if _party(parties, "ATIVO", plan.author.tax_id) is None:
            person = self._person(
                plan.author, natural=True, register=plan.register_author and plan.author.address is None
            )
            self._add_party(draft, person, "A", int(types["idTipoPartePoloAtivo"]), self._address(plan.author, person))
            context.emit_event("parties", "party_added", item_ref="party-active-01")
            parties = self.api.parties(draft)
        else:
            context.emit_event("parties", "item_skipped", item_ref="party-active-01", status="skipped")
        done += 1
        context.update_items("parties", done=done, total=2)
        author = _party(parties, "ATIVO", plan.author.tax_id)
        if author is None:
            raise PortalError("O PJe aceitou o reclamante, mas ele não aparece no polo ativo.")
        lawyer = self._lawyer(plan)
        if any(row.get("idPessoa") == lawyer for row in author.get("representantes") or []):
            context.emit_event("parties", "item_skipped", item_ref="rep-01", status="skipped")
        else:
            try:
                self.api.add_lawyers(draft, [int(author["id"])], [lawyer])
                context.emit_event("parties", "party_added", item_ref="rep-01")
            except PortalError:
                # The verification says so; the other phases still run so one live run shows everything.
                context.emit_event("parties", "item_failed", item_ref="rep-01", status="warning")
        context.update_items("representatives", done=1, total=1)
        if _party(parties, "PASSIVO", plan.defendant.tax_id) is None:
            person = self._person(plan.defendant, natural=False)
            self._add_party(
                draft, person, "P", int(types["idTipoPartePoloPassivo"]), self._address(plan.defendant, person)
            )
            context.emit_event("parties", "party_added", item_ref="party-passive-01")
        else:
            context.emit_event("parties", "item_skipped", item_ref="party-passive-01", status="skipped")
        context.update_items("parties", done=2, total=2)

    def _characteristics(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        process = self.api.process(draft)
        cents = plan.claim_value_cents
        value = cents // 100 if cents % 100 == 0 else cents / 100  # a number, as the pjekz app sends it
        changes = {
            "valorDaCausa": value,
            "justicaGratuita": plan.legal_aid,
            "tutelaOuLiminar": plan.injunction,
            "segredoDeJustica": plan.secrecy,
        }
        if all(process.get(key) == expected for key, expected in changes.items()):
            context.emit_event("characteristics", "item_skipped", status="skipped")
        else:
            process.update(changes)
            # The app sends processoJT with the process ID, though the read leaves it out.
            process["processoJT"] = {**(process.get("processoJT") or {}), "idProcesso": process["id"]}
            self.api.save_process(process)
            context.emit_event("characteristics", "field_set")
        if plan.priorities:
            author = _party(self.api.parties(draft), "ATIVO", plan.author.tax_id)
            if author is None:
                raise PortalError("O reclamante não apareceu na leitura do rascunho para a prioridade.")
            person = int(author["idPessoa"])
            present = _priority_ids(self.api.draft_priorities(draft), person)
            for option in self._priority_options(plan):
                if option["id"] not in present:
                    self.api.add_priority(draft, person, option["id"])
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

    def _attachment_keys(self, plan: KzPlan, types: dict[int, str]) -> dict[str, tuple[str, int, int]]:
        labels = [{"id": key, "label": label} for key, label in types.items()]
        result = {}
        for item in plan.attachments:
            assert item.kind is not None
            kind = _match(labels, item.kind, ("label",), "documento.tipo")["id"]
            key = (folded(item.title), item.artifact.size_bytes, kind)
            if key in result.values():
                raise InputError("documento.descricao: diferencie os anexos de mesmo tipo e tamanho pelo título.")
            result[item.ref] = key
        return result

    def _main_matches(self, plan: KzPlan, main: dict | None, type_id: int) -> bool:
        return bool(
            main
            and str(main.get("id", "")).isdigit()
            and main.get("tamanho") == plan.main.artifact.size_bytes
            and (main.get("idTipoDocumento") or main.get("idTipo")) == type_id
            and folded(main.get("titulo")) == folded(plan.main.title)
        )

    def _documents(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        total = 1 + len(plan.attachments)
        main = self.api.main_draft_document(draft)
        type_id = self.api.initial_petition_type()
        types = self.api.attachment_types(draft) if plan.attachments else {}
        keys = self._attachment_keys(plan, types)
        if self._main_matches(plan, main, type_id):
            context.emit_event("documents", "already_attached", item_ref=plan.main.ref)
        else:
            name, content = self._content(plan, plan.main)
            # The pjekz app's own body (captured on TRT5, 12/2026): the type as idTipo plus its name in tipo, and the
            # document structure of the autuação's parameters; idTipoDocumento alone is "Tipo de documento não
            # suportado" (PJE-011).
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
        for index, document in enumerate(plan.attachments, 2):
            key = keys[document.ref]
            kind = key[2]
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
                        "idTipoDocumento": kind,
                        "idTipo": kind,
                        "tipo": types[kind],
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
        types = self._party_types(plan)
        process = self.api.process(draft)
        parties = self.api.parties(draft)
        subject_rows = self.api.draft_subjects(draft)
        subjects = _subject_codes(subject_rows)
        principal = _subject_codes([row for row in subject_rows if row.get("principal") is True])
        main = self.api.main_draft_document(draft)
        main_id = int(main["id"]) if main and str(main.get("id", "")).isdigit() else None
        attached = self._attachments(draft, main_id, main) if main_id is not None else set()
        attachment_types = self.api.attachment_types(draft) if plan.attachments else {}
        author = _party(parties, "ATIVO", plan.author.tax_id)
        defendant = _party(parties, "PASSIVO", plan.defendant.tax_id)
        lawyer = self._lawyer(plan)
        signature = plan.lawyer
        checks = {
            "jurisdicao": (process.get("jurisdicao") or {}).get("id") == routing.jurisdiction["id"],
            "classe": (process.get("classeJudicial") or {}).get("id") == routing.judicial_class["id"],
            "juizo_100_digital": process.get("juizoDigital") is plan.digital,
            "assuntos": sorted(plan.subjects) == sorted(subjects)
            and all(
                folded((row.get("assunto") or {}).get("descricao")) == folded(plan.subject_names[code])
                for row, code in zip(subject_rows, subjects, strict=True)
                if code in plan.subject_names
            ),
            "assunto_principal": principal == [plan.subjects[0]],
            "reclamante": bool(
                author
                and folded(author.get("nome")) == folded(plan.author.name)
                and author.get("idTipoParte") == types["idTipoPartePoloAtivo"]
            ),
            "advogado": any(
                row.get("idPessoa") == lawyer
                and row.get("status", "A") == "A"
                and (
                    signature is None
                    or (
                        folded(row.get("tipo")) == "advogado"
                        and _tax_id(row) == digits(signature.cpf)
                        and folded(row.get("nome")) == folded(signature.name)
                    )
                )
                for row in (author or {}).get("representantes") or []
            ),
            "reclamado": bool(
                defendant
                and folded(defendant.get("nome")) == folded(plan.defendant.name)
                and defendant.get("idTipoParte") == types["idTipoPartePoloPassivo"]
            ),
            "valor_causa": process.get("valorDaCausa") == plan.claim_value_cents / 100,
            "justica_gratuita": process.get("justicaGratuita") is plan.legal_aid,
            "tutela_liminar": process.get("tutelaOuLiminar") is plan.injunction,
            "segredo_justica": process.get("segredoDeJustica") is plan.secrecy,
            "peticao": self._main_matches(plan, main, self.api.initial_petition_type()),
            "anexos": set(self._attachment_keys(plan, attachment_types).values()) <= attached,
        }
        if plan.priorities:
            present = _priority_ids(self.api.draft_priorities(draft), int(author["idPessoa"])) if author else set()
            checks["prioridades"] = {row["id"] for row in self._priority_options(plan)} <= present
        if plan.author.address is not None:
            checks["endereco_autor"] = bool(
                author
                and self.api.party_address(draft, int(author["id"]))
                == self._address(plan.author, {"id": author["idPessoa"]})
            )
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

    def _remove_unsigned_minute(self, draft: str) -> None:
        process = self.api.process(draft)
        if str(process.get("id")) != draft or process.get("numero") or process.get("numeroProcesso"):
            raise InputError("A remoção de documentos exige um rascunho em Não Protocolados.")
        main = self.api.main_draft_document(draft)
        if not main or not isinstance(main.get("id"), int) or main.get("assinado") is not False:
            raise InputError("O PJe recusou a exclusão e não há uma minuta sem assinatura para remover.")
        documents = self.api.documents(draft) + (main.get("anexos") or [])
        attachments = [row for row in documents if row.get("id") != main["id"] and row.get("ativo", True) is not False]
        if any(
            row.get("idDocumentoPrincipal") != main["id"]
            or not isinstance(row.get("id"), int)
            or row.get("assinado") is not False
            for row in attachments
        ):
            raise InputError("O rascunho tem documentos além dos anexos sem assinatura da minuta.")
        ids = sorted({row["id"] for row in attachments})
        if ids:
            self.api.remove_attachments(draft, ids)
        self.api.remove_main_document(draft, main["id"])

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
        try:
            self.api.remove([int(draft)])
        except PortalUnavailable as error:
            if "ARQ-028" not in str(error) or not listed or not self.api.pending(draft):
                raise
            self._remove_unsigned_minute(draft)
            self.api.remove([int(draft)])
        if self.api.pending(draft):
            raise PortalError(
                "O PJe aceitou a remoção, mas o rascunho continua em Não Protocolados.",
                code="filing_delete_uncertain",
                next_step="confira no portal se o rascunho foi excluído antes de qualquer nova ação.",
            )
        return {"draftId": draft, "deleted": True, "wasListed": listed}
