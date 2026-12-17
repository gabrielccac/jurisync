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
import hashlib
import logging
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from jurisync.connectors.pje.filing.local import CheckpointContext
from jurisync.connectors.pje.kz_filing.api import KzFilingApi, RegistrationNeedsHuman
from jurisync.connectors.pje.kz_filing.catalog import build_catalog
from jurisync.connectors.pje.kz_filing.paths import (
    ADDRESS,
    AUTHORITY,
    BINDINGS,
    DISABILITIES,
    GOVERNMENT_SPHERES,
    HTML,
    IDENTIFICATION,
    INITIAL,
    LABOR_FIELDS,
    NO_TAX_ID,
    OTHER_NAME,
    PARTY,
    PASSPORT,
    PF,
    PRIORITY,
    PROCESS,
    PUBLIC_ENTITY_TYPES,
    PUBLIC_PERSON,
    REGISTRATION,
    REGISTRATION_REASON,
    PathFields,
    Resource,
    get_path,
)
from jurisync.connectors.pje.kz_filing.plan import (
    PHASES,
    Document,
    KzPlan,
    Person,
    Representative,
    digits,
    plan_from_legacy_snapshot,
)
from jurisync.connectors.pje.kz_filing.projection import plan_from_request
from jurisync.core.errors import InputError, NotFound, PortalError, PortalUnavailable
from jurisync.core.filing import (
    ArtifactRef,
    FilingCapabilities,
    FilingNeedsHuman,
    FilingRequestSnapshot,
    PreparationContext,
)
from jurisync.core.filing.diagnostics import PartyNeedsHuman, PartyPole, party_detail, party_ref
from jurisync.core.filing.models import (
    FilingIssueDetail,
    LegacyFilingSnapshot,
    ReviewField,
    StoredFilingInput,
    thaw_json,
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


def _location(plan: KzPlan, person: Person) -> tuple[PartyPole, int]:
    """The party's pole and its position there, in the order of the request."""
    people = (plan.author, plan.defendant, *plan.other_parties)
    groups = [item.group for item in people if item.pole == person.pole]
    poles: dict[str, PartyPole] = {"ATIVO": "ativo", "PASSIVO": "passivo", "OUTROS": "outros"}
    return poles[person.pole], groups.index(person.group) + 1


def _party_ref(plan: KzPlan, person: Person) -> str:
    return party_ref(*_location(plan, person))


def _party_problem(plan: KzPlan, person: Person, field_id: ReviewField, reason: str) -> PartyNeedsHuman:
    pole, position = _location(plan, person)
    return PartyNeedsHuman(pole, position, field_id, reason)


@contextmanager
def _about_party(plan: KzPlan, person: Person, context: PreparationContext) -> Iterator[None]:
    """Every stop that needs a person while handling ``person`` says which party it is, in the event and the error."""
    try:
        yield
    except FilingNeedsHuman as error:
        found = error
        if not isinstance(error, PartyNeedsHuman):
            update = isinstance(error, RegistrationNeedsHuman)
            reason = "cadastro_exige_atualizacao" if update else "cadastro_exige_conferencia"
            found = _party_problem(plan, person, "parte", reason)
        context.emit_event(
            "parties",
            "mismatch",
            item_ref=_party_ref(plan, person),
            status="failed",
            error_code="filing_needs_human",
        )
        if found is error:
            raise
        raise found from error


def _check_claim(plan: KzPlan, judicial_class: dict, *, public_entity: bool | None = None) -> None:
    if plan.claim_value_cents > 999_999_999_999:
        raise InputError("processo.valor_causa: o máximo no PJe-JT é R$ 9.999.999.999,99.")
    if judicial_class.get("controlaValorCausa") is not True:
        return
    # ATOrd excludes public entities. Check again once PJe can identify the parties on the draft.
    if folded(judicial_class.get("sigla")) == "atord" and public_entity is not False:
        return
    for key, label in (("pisoValorCausa", "mínimo"), ("tetoValorCausa", "máximo")):
        value = judicial_class.get(key)
        if value is None:
            continue
        try:
            limit = Decimal(str(value))
        except InvalidOperation:
            raise FilingNeedsHuman("O PJe não informou um limite válido para o valor da causa.") from None
        if not limit.is_finite() or limit < 0:
            raise FilingNeedsHuman("O PJe não informou um limite válido para o valor da causa.")
        amount = Decimal(plan.claim_value_cents) / 100
        outside = amount < limit if key == "pisoValorCausa" else amount > limit
        if outside:
            raise InputError(f"processo.valor_causa: o {label} desta classe no PJe é R$ {limit:.2f}.")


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
    third_types: list[dict] | None = None
    mandamus: bool | None = None


class KzFilingAdapter:
    """Prepares one PJe-JT draft on ``api`` (an authenticated ``KzFilingApi``); ``artifacts`` gives the PDFs' bytes."""

    def __init__(self, api: KzFilingApi, artifacts: ArtifactSource | None = None) -> None:
        self.api = api
        self.paths = PathFields(api)
        self.artifacts = artifacts
        self.capabilities = FilingCapabilities(
            filing_types=("peticao_inicial",),
            max_attachment_bytes=MAX_DOCUMENT_BYTES,
            kinds=("inicial",),
            modes=("draft_only",),
            supports_draft_delete=True,
        )
        self.report: dict[str, Any] = {}
        self._audit: set[str] = set()
        self._routing: Routing | None = None
        self._lawyer_cache: dict[str, dict[int, Representative | None]] = {}

    # -- core protocols ------------------------------------------------------------------------------------------

    def plan(self, spec: StoredFilingInput) -> KzPlan:
        if isinstance(spec, FilingRequestSnapshot):
            if spec.portal != self.api.config.key:
                raise InputError("O protocolo é de outro portal.")
            refs = iter(spec.ordered_refs)

            def resolve(_):
                ref = next(refs)
                if ref is None:
                    raise InputError("Falta fixar um documento do PJe-JT.")
                return ref

            plan = plan_from_request(thaw_json(spec.request), tenant=spec.tenant, resolve=resolve, resolve_html=resolve)
            assert plan is not None
            return replace(plan, fingerprint=f"kz2:{spec.draft_hash[:24]}", content_hash=spec.draft_hash)
        if not isinstance(spec, LegacyFilingSnapshot):
            raise InputError("O fluxo do PJe-JT só prepara petições iniciais.")
        plan = plan_from_legacy_snapshot(spec)
        if plan.portal != self.api.config.key:
            raise InputError("O protocolo é de outro portal.")
        return plan

    def phases(self, spec: StoredFilingInput) -> tuple[str, ...]:
        self.plan(spec)
        return PHASES

    def prepare(self, spec: StoredFilingInput, context: PreparationContext) -> None:
        self.run(self.plan(spec), context)

    def delete_remote_draft(self, spec: StoredFilingInput, remote_draft_id: str) -> None:
        # Not ``plan``: a draft prepared before a field became required must still be deletable.
        if spec.portal != self.api.config.key:
            raise InputError("O protocolo é de outro portal.")
        self.delete(remote_draft_id)

    # -- the work ------------------------------------------------------------------------------------------------

    def _measure(self, context: PreparationContext, phase: str):
        if isinstance(context, CheckpointContext):
            return context.timeline.measure(phase, lambda: self.api.requests)
        return nullcontext()

    def run(self, plan: KzPlan, context: PreparationContext) -> dict[str, Any]:
        if problem := build_catalog(plan.portal).write_problem():
            raise InputError(problem)
        if isinstance(context, CheckpointContext):
            self._audit.update(context.checkpoint.get("camposCadastroAlterados", ()))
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
                people = {item.group: item for item in (plan.author, plan.defendant, *plan.other_parties)}
                people |= {"reclamante": plan.author, "reclamado": plan.defendant}
                details: dict[str, FilingIssueDetail] = {}
                for problem in report["problems"]:
                    person = people.get(problem.split(".")[0])
                    if person:
                        ref = _party_ref(plan, person)
                        if problem.endswith(".parte.nome"):
                            details[ref] = party_detail(ref, "parte.nome", "nome_divergente")
                        elif ref not in details:
                            details[ref] = party_detail(
                                ref,
                                "parte.endereco" if ".parte.endereco" in problem else "parte",
                                "cadastro_exige_conferencia",
                            )
                    context.emit_event(
                        "verify",
                        "mismatch",
                        item_ref=_party_ref(plan, person) if person else None,
                        status="failed",
                        error_code="filing_needs_human",
                    )
                raise FilingNeedsHuman(
                    "A conferência do rascunho no PJe encontrou diferenças: " + ", ".join(report["problems"]),
                    details=details.values(),
                )
            context.emit_event("verify", "verified")
            context.record_phase_done("verify", plan.fingerprint)
        return report

    def _audit_registration(self, context: PreparationContext, changed: list[str]) -> None:
        self._audit.update(changed)
        self.report["camposCadastroAlterados"] = sorted(self._audit)
        if isinstance(context, CheckpointContext):
            context.checkpoint["camposCadastroAlterados"] = sorted(self._audit)
            context.save()
            # Only the local timeline takes field ids: the hosted job's events accept opaque references alone.
            for field_id in changed:
                context.emit_event("parties", "field_set", item_ref=field_id)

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
        selected = [
            _match(options, label, ("descricao", "codigo"), "processo.prioridades") for label in plan.priorities
        ]
        beneficiary = self._priority_beneficiary(plan)
        kind = "F" if beneficiary.natural else "J"
        if any(row.get("tipoPessoaPermitido") not in {kind, "A"} for row in selected):
            raise InputError("processo.prioridades: a prioridade não se aplica ao tipo de pessoa do beneficiário.")
        if any(row.get("codigo") == "P04" for row in selected) and not self._fields(plan, "processo", DISABILITIES):
            raise InputError("processo.prioridade_deficiencias: obrigatória para Pessoa com Deficiência.")
        return selected

    def _priority_group(self, plan: KzPlan) -> str:
        return self._fields(plan, "processo", PRIORITY).get("processo.prioridade_parte", "ativo")

    def _priority_beneficiary(self, plan: KzPlan) -> Person:
        group = self._priority_group(plan)
        for person in (plan.author, plan.defendant, *plan.other_parties):
            if person.group == group:
                return person
        raise InputError("processo.prioridade_parte: o beneficiário não está no pedido.")

    def _initial_fields(self, plan: KzPlan) -> dict[str, Any]:
        values = self._fields(plan, "processo", INITIAL)
        routing = self.routing(plan)
        if routing.mandamus is None:
            routing.mandamus = self.api.config.instance == "2g" and self.api.is_mandamus(
                str(routing.judicial_class["codigo"])
            )
        if routing.mandamus:
            values.setdefault("processo.tipo_ato", "Judicial")
        elif "processo.tipo_ato" in values:
            raise InputError("processo.tipo_ato: a classe não oferece o tipo de ato do mandado de segurança.")
        return values

    def _create(self, plan: KzPlan, context: PreparationContext) -> str:
        bound = context.remote_draft_id
        if bound is not None:
            if context.completed("create_draft") is None:
                context.record_phase_done("create_draft", plan.fingerprint)
            return bound
        routing = self.routing(plan)
        _check_claim(plan, routing.judicial_class)
        initial = self._initial_fields(plan)
        reference_rule = routing.judicial_class.get("requerProcessoReferenciaCodigo")
        if reference_rule == "OB" and "processo.processo_referencia" not in initial:
            raise InputError("processo.processo_referencia: esta classe exige um processo de referência.")
        if reference_rule == "NE" and "processo.processo_referencia" in initial:
            raise InputError("processo.processo_referencia: esta classe não aceita referência.")
        self._check_subject_options(plan)
        self._party_types(plan)
        self._priority_options(plan)
        for person in (plan.author, plan.defendant, *plan.other_parties):
            self._role_id(plan, person)
            if person.representatives:
                self._lawyers(person)
            if person.tax_id == NO_TAX_ID and not self._fields(plan, person.group, AUTHORITY):
                self._without_tax_id(plan, person)
                if self._fields(plan, person.group, PF):
                    raise InputError("Use os campos de inclusão ao selecionar uma parte sem CPF ou CNPJ.")
                continue
            # Only the local flow can register a missing first author. A hosted job can check
            # every existing registration before creating a remote draft, even with cadastrar_autor.
            if self.api.draft_only or not plan.register_author or person.address is not None:
                with _about_party(plan, person, context):
                    registered = self._person(plan, person, register=False)
                    self._preflight_party(plan, person.group, person, registered)
                if person.group == self._priority_group(plan) and self._fields(plan, "processo", DISABILITIES):
                    self._disability_change(plan, int(registered["id"]))
        body = {
            "jurisdicao": routing.jurisdiction,
            "classeJudicial": routing.judicial_class,
            "juizoDigital": plan.digital,
            "numeroProcessoReferencia": None,
        }
        body, _ = self.paths.patch(body, initial)
        self.paths.patch({}, self._labor_fields(plan))  # an unknown option stops here, before the draft exists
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

    def _person(self, plan: KzPlan, person: Person, *, register: bool = True) -> dict:
        public = self._fields(plan, person.group, PUBLIC_PERSON)
        if authority := self._fields(plan, person.group, AUTHORITY).get("parte.autoridade"):
            if self.routing(plan).judicial_class.get("podeIncluirAutoridade") is False:
                raise InputError("parte.autoridade: a classe não oferece o seletor de autoridade.")
            act_type = self._initial_fields(plan).get("processo.tipo_ato")
            judicial = act_type is not None and self.paths.expected("processo.tipo_ato", act_type, {}) == "J"
            if authority.isascii() and authority.isdigit():
                found = self.api.json(f"{AUTHORITY.read}/{authority}", label="PJe autoridade")
            else:
                rows = self.api.json(
                    AUTHORITY.read,
                    label="PJe autoridades",
                    params={"nome": authority, "judicial": str(judicial).lower()},
                )
                found = _match(rows or [], authority, ("nome",), "parte.autoridade")
            if found and (found.get("disponivelAutuacao") is False or (judicial and found.get("judicial") is not True)):
                raise InputError("parte.autoridade: o cadastro não é elegível para o tipo de ato na autuação.")
        elif person.passport:
            label = self._fields(plan, person.group, PASSPORT)["parte.pais_passaporte"]
            country = self.paths.expected("parte.pais_passaporte", label, {})
            found = self.paths.read(PASSPORT, country=int(country["id"]), passport=person.tax_id)
        elif public:
            if person.natural:
                raise InputError("parte.tipo_entidade: aplica-se a pessoa jurídica de direito público.")
            params = {"cnpj": person.tax_id, "idJurisdicao": self.routing(plan).jurisdiction["id"]}
            for field_id, options in (
                ("parte.esfera_governamental", GOVERNMENT_SPHERES),
                ("parte.tipo_entidade", PUBLIC_ENTITY_TYPES),
            ):
                option = folded(public.get(field_id))
                code = next((code for code, label in options.items() if option in {folded(code), folded(label)}), None)
                if code is None:
                    raise InputError(f"{field_id}: use uma das opções de pessoa jurídica de direito público.")
                params[BINDINGS[field_id].path] = code
            rows = self.api.json(PUBLIC_PERSON.read, label="PJe ente público", params=params)
            if isinstance(rows, dict):
                rows = rows.get("resultado", [])
            matches = [row for row in rows or [] if _tax_id(row) == person.tax_id]
            found = matches[0] if len(matches) == 1 else None
        elif person.natural:
            found = self.api.natural_person(person.tax_id, register=register)
            if not found and self.api.draft_only and plan.register_author and person is plan.author:
                raise _party_problem(plan, person, "parte.cpf", "cadastro_exige_atualizacao")
        else:
            found = self.api.legal_person(person.tax_id)
        if not found or not str(found.get("id", "")).isdigit():
            selector: ReviewField = "parte.cpf" if person.natural else "parte.cnpj"
            if person.passport:
                selector = "parte.passaporte"
            elif self._fields(plan, person.group, AUTHORITY):
                selector = "parte.autoridade"
            raise _party_problem(plan, person, selector, "cadastro_nao_identificado")
        if folded(found.get("nome")) != folded(person.name):
            raise _party_problem(plan, person, "parte.nome", "nome_divergente")
        return found

    def _without_tax_id(self, plan: KzPlan, person: Person, context: PreparationContext | None = None) -> dict | None:
        category = "fisicas" if person.natural else "juridicas"
        if isinstance(context, CheckpointContext):
            saved = context.checkpoint.get("pessoasSemDocumento", {}).get(person.group)
            if saved:
                return self.paths.read(REGISTRATION, category=category, person=int(saved))
            if person.group in context.checkpoint.get("inclusoesSemDocumento", ()):
                raise FilingNeedsHuman("A inclusão da parte sem documento ficou sem resposta verificável do PJe.")
        rows = self.api.json("/pessoas/nomes", label="PJe consulta de cadastro", params={"nome": person.name})
        possible = [row for row in rows or [] if folded(row.get("nome")) == folded(person.name)]
        wanted = self._fields(plan, person.group, IDENTIFICATION)
        document = self.paths.patch({}, wanted)[0] if wanted else None
        if document and (document.get("tipo") or {}).get("mostrarExpedidor") is True:
            for key in ("orgao_expedidor", "uf"):
                if not wanted.get(f"parte.documento_identificacao.{key}"):
                    raise InputError(f"parte.documento_identificacao.{key}: obrigatório para o tipo de documento.")
        matches = []
        for possible_person in possible:
            if not str(possible_person.get("id", "")).isdigit():
                continue
            try:
                current = self.paths.read(REGISTRATION, category=category, person=int(possible_person["id"]))
            except NotFound:
                continue
            if not isinstance(current, dict) or _tax_id(current) or folded(current.get("nome")) != folded(person.name):
                continue
            if wanted and self._records(plan, person.group, current, IDENTIFICATION, compare_only=True)[1]:
                continue
            matches.append(current)
        if len(matches) == 1:
            return matches[0]
        if possible:
            raise InputError("O PJe encontrou homônimos sem uma identificação única para a parte.")
        if context is None:
            return None
        if not isinstance(context, CheckpointContext):
            raise InputError("A inclusão de pessoa sem documento exige uma execução com checkpoint local.")
        body: dict[str, Any] = {"nome": person.name}
        dates = {
            key: value
            for key, value in self._fields(plan, person.group, REGISTRATION).items()
            if BINDINGS[key].kind == "date"
        }
        body, _ = self.paths.patch(body, dates)
        if document:
            body["documentoIdentificacao"] = document
        context.checkpoint.setdefault("inclusoesSemDocumento", []).append(person.group)
        context.save()
        response = self.paths.write(REGISTRATION, body, category=category)
        found = response.json()
        if not isinstance(found, dict) or not str(found.get("id", "")).isdigit():
            raise FilingNeedsHuman("O PJe não devolveu um identificador verificável para o cadastro.")
        context.checkpoint.setdefault("pessoasSemDocumento", {})[person.group] = int(found["id"])
        context.checkpoint["inclusoesSemDocumento"].remove(person.group)
        self._audit_registration(context, [*self._fields(plan, person.group, REGISTRATION), *wanted])
        return self.paths.read(REGISTRATION, category=category, person=int(found["id"]))

    def _remote_party(self, plan: KzPlan, parties: dict, person: Person) -> dict | None:
        if (
            person.passport
            or self._fields(plan, person.group, PUBLIC_PERSON)
            or self._fields(plan, person.group, AUTHORITY)
        ):
            key = self._person(plan, person, register=False)["id"]
            return next((row for row in _rows(parties, person.pole) if row.get("idPessoa") == key), None)
        if person.tax_id == NO_TAX_ID:
            matches = [
                row
                for row in _rows(parties, person.pole)
                if not _tax_id(row) and folded(row.get("nome")) == folded(person.name)
            ]
            return matches[0] if len(matches) == 1 else None
        return _party(parties, person.pole, person.tax_id)

    def _address(self, plan: KzPlan, person: Person, registered: dict) -> int | None:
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
            reason = "endereco_ambiguo" if candidates else "endereco_nao_encontrado"
            raise _party_problem(plan, person, "parte.endereco", reason)
        return candidates[0]

    @staticmethod
    def _fields(plan: KzPlan, group: str, resource: Resource) -> dict[str, Any]:
        return {
            key: value
            for key, value in plan.fields.get(group, {}).items()
            if key in BINDINGS and BINDINGS[key].resource == resource
        }

    def _labor_fields(self, plan: KzPlan) -> dict[str, Any]:
        fields = self._fields(plan, "processo", PROCESS)
        return {field_id: fields[field_id] for field_id in LABOR_FIELDS if field_id in fields}

    def _registration_change(self, plan: KzPlan, group: str, body: dict, changed: list[str]) -> None:
        reason = plan.fields.get(group, {}).get(REGISTRATION_REASON)
        if not reason:
            raise InputError(
                f"{REGISTRATION_REASON}: obrigatório para alterar {', '.join(changed)} no cadastro do PJe."
            )
        body["motivo"] = reason

    def _disability_change(self, plan: KzPlan, person: int) -> list[str]:
        wanted = self._fields(plan, "processo", DISABILITIES).get("processo.prioridade_deficiencias")
        if not wanted:
            return []
        actual = self.paths.read(DISABILITIES, person=person) or []
        if set(actual) == set(wanted):
            return []
        self._registration_change(plan, self._priority_group(plan), {}, ["processo.prioridade_deficiencias"])
        return wanted

    def _physical(self, plan: KzPlan, group: str, registered: dict) -> tuple[dict, dict, list[str]]:
        wanted = self._fields(plan, group, PF)
        if not wanted:
            return registered, {}, []
        current = self.paths.read(PF, person=registered["id"])
        if not isinstance(current, dict) or current.get("id") != registered["id"]:
            raise PortalError("O PJe não devolveu o cadastro da pessoa física selecionada.")
        body, changed = self.paths.patch(current, wanted)
        if changed:
            if current["id"] != self.api.user:
                raise InputError(f"{', '.join(changed)}: o PJe só permite editar o próprio cadastro de pessoa física.")
            etnia = body.get("etnia") or {}
            if "parte.etnia_indigena" in changed and not etnia.get("habilitaNomePovoComunidade"):
                raise InputError("parte.etnia_indigena: a etnia do cadastro deve habilitar povo ou comunidade.")
            self._registration_change(plan, group, body, changed)
        return body, wanted, changed

    def _address_selection(
        self, plan: KzPlan, group: str, person: Person, registered: dict
    ) -> tuple[int | None, dict | None, list[str]]:
        if self._fields(plan, group, PARTY).get("parte.endereco.desconhecido") is True:
            return None, None, []
        wanted = self._fields(plan, group, ADDRESS)
        if not wanted:
            return self._address(plan, person, registered), None, []
        rows = self.api.addresses(int(registered["id"]))
        matches = [row["id"] for row in rows if isinstance(row.get("id"), int) and not self.paths.patch(row, wanted)[1]]
        if len(matches) == 1:
            return matches[0], None, []
        if self.api.draft_only:
            if matches:
                raise _party_problem(plan, person, "parte.endereco", "endereco_ambiguo")
            raise _party_problem(plan, person, self._address_field(rows, wanted), "endereco_nao_encontrado")
        identity = {key: wanted[key] for key in ("parte.endereco.cep", "parte.endereco.numero") if key in wanted}
        if "parte.endereco.complemento" in wanted:
            identity["parte.endereco.complemento"] = wanted["parte.endereco.complemento"]
        existing = [row for row in rows if len(identity) >= 2 and not self.paths.patch(row, identity)[1]]
        if not matches and len(existing) == 1:
            if self.api.user not in (registered["id"], existing[0].get("idUsuarioCadastrador")):
                raise InputError("parte.endereco: o portal limita a edição ao titular ou ao cadastrador do endereço.")
            body, fields = self.paths.patch(existing[0], wanted)
            body["idPessoa"] = registered["id"]
            self._registration_change(plan, group, body, fields)
            return int(body["id"]), body, fields
        required = {"pais", "cep", "uf", "cidade", "bairro", "logradouro"}
        if not matches and not existing and {f"parte.endereco.{key}" for key in required} <= wanted.keys():
            body, fields = self.paths.patch({"idPessoa": registered["id"], "situacao": "P"}, wanted)
            self._registration_change(plan, group, body, fields)
            return None, body, fields
        if len(matches) > 1 or len(existing) > 1:
            raise _party_problem(plan, person, "parte.endereco", "endereco_ambiguo")
        raise _party_problem(plan, person, self._address_field(rows, wanted), "endereco_nao_encontrado")

    def _address_field(self, rows: list[dict], wanted: dict[str, Any]) -> ReviewField:
        """The first of CEP, number and complement that leaves no registered address; the whole address otherwise."""
        keys: tuple[ReviewField, ...] = (
            "parte.endereco.cep",
            "parte.endereco.numero",
            "parte.endereco.complemento",
        )
        for key in keys:
            if key in wanted:
                rows = [row for row in rows if not self.paths.patch(row, {key: wanted[key]})[1]]
                if not rows:
                    return key
        return "parte.endereco"

    def _records(
        self, plan: KzPlan, group: str, registered: dict, resource: Resource, *, compare_only: bool = False
    ) -> tuple[dict | None, list[str]]:
        wanted = self._fields(plan, group, resource)
        if not wanted:
            return None, []
        rows = self.paths.read(resource, person=registered["id"])
        if isinstance(rows, dict):
            rows = rows.get("resultado")
        if any(not self.paths.patch(row, wanted)[1] for row in rows or []):
            return None, []
        if compare_only:
            return None, list(wanted)
        current = {}
        if resource == IDENTIFICATION:
            identity = {
                key: wanted[key]
                for key in ("parte.documento_identificacao.tipo", "parte.documento_identificacao.numero")
            }
            existing = [row for row in rows or [] if not self.paths.patch(row, identity)[1]]
            if len(existing) > 1:
                raise InputError("parte.documento_identificacao: mais de um registro tem o mesmo tipo e número.")
            if existing:
                current = existing[0]
                if (current.get("tipo") or {}).get("editavel") is False:
                    raise InputError("parte.documento_identificacao: o PJe marca este tipo como não editável.")
        body, changed = self.paths.patch(current, wanted)
        self._registration_change(plan, group, body, changed)
        return body, changed

    def _preflight_party(self, plan: KzPlan, group: str, person: Person, registered: dict) -> None:
        if not person.natural and self._fields(plan, group, PF):
            raise InputError("Dados de pessoa física não se aplicam ao cadastro de pessoa jurídica.")
        self._physical(plan, group, registered)
        self._address_selection(plan, group, person, registered)
        for resource in (IDENTIFICATION, OTHER_NAME):
            self._records(plan, group, registered, resource)

    def _fill_party_fields(
        self, plan: KzPlan, group: str, person: Person, registered: dict, context: PreparationContext
    ) -> int | None:
        physical, _, changed = self._physical(plan, group, registered)
        if changed:
            self.paths.write(PF, physical, person=registered["id"])
            self._audit_registration(context, changed)
        for resource in (IDENTIFICATION, OTHER_NAME):
            body, changed = self._records(plan, group, registered, resource)
            if body is not None:
                self.paths.write(resource, body, person=registered["id"])
                self._audit_registration(context, changed)
        address, body, changed = self._address_selection(plan, group, person, registered)
        if body is not None:
            self.paths.write(ADDRESS, body)
            self._audit_registration(context, changed)
            address, _, _ = self._address_selection(plan, group, person, registered)
            if address is None:
                raise FilingNeedsHuman("parte.endereco: o endereço salvo não apareceu na releitura.")
        if address is None and self._fields(plan, group, PARTY).get("parte.endereco.desconhecido") is False:
            raise InputError("parte.endereco.desconhecido: false exige um endereço cadastrado ou informado.")
        return address

    def _lawyers(self, person: Person) -> dict[int, Representative | None]:
        if person.group in self._lawyer_cache:
            return self._lawyer_cache[person.group]
        selected: dict[int, Representative | None] = {}
        if not person.representatives:
            return {self.api.user: None} if person.pole == "ATIVO" else {}
        logged = self.api.lawyer(self.api.user)
        for expected in person.representatives:
            cpf = digits(expected.cpf)
            if _tax_id(logged) == cpf:
                identifier, found = self.api.user, logged
            else:
                registered = self.api.natural_person(cpf)
                if not registered or not str(registered.get("id", "")).isdigit():
                    raise InputError("representante.cpf: advogado não encontrado.")
                identifier = int(registered["id"])
                found = self.api.lawyer(identifier)
            state = (found.get("ufOab") or {}).get("sigla")
            if (
                _tax_id(found) != cpf
                or folded(found.get("nome")) != folded(expected.name)
                or folded(state) != folded(expected.oab_state)
                or folded(found.get("numeroOab")) != folded(expected.oab_number)
            ):
                raise InputError("representante.cpf: CPF, nome e OAB devem corresponder ao mesmo advogado no PJe.")
            selected[identifier] = expected
        self._lawyer_cache[person.group] = selected
        return selected

    def _lawyers_match(self, person: Person, party: dict | None) -> bool:
        rows = (party or {}).get("representantes") or []
        return all(
            any(
                row.get("idPessoa") == identifier
                and row.get("status", "A") == "A"
                and (
                    expected is None
                    or (
                        folded(row.get("tipo")) == "advogado"
                        and _tax_id(row) == digits(expected.cpf)
                        and folded(row.get("nome")) == folded(expected.name)
                    )
                )
                for row in rows
            )
            for identifier, expected in self._lawyers(person).items()
        )

    def _add_party(
        self, draft: str, person: dict, pole: str, type_id: int, address: int | None, *, authority: bool = False
    ) -> None:
        body = {
            "polo": pole,
            "principal": True,
            "idProcesso": int(draft),
            "idTipoParte": type_id,
            "idPessoa": int(person["id"]),
            "enderecoDesconhecido": address is None,
            "representados": [],
        }
        # O seletor de autoridade omite idEndereco. O portal determina o tipo pela pessoa cadastrada.
        if not authority:
            body["idEndereco"] = address
        self.api.add_party(draft, body)

    def _role_id(self, plan: KzPlan, person: Person) -> int:
        if person.pole == "OUTROS":
            routing = self.routing(plan)
            if routing.third_types is None:
                routing.third_types = (
                    self.api.json(
                        "/dominio/tiposparte", params={"apenasTerceiros": "true"}, label="PJe tipos de terceiros"
                    )
                    or []
                )
            return int(_match(routing.third_types or [], person.role, ("descricao",), "parte.papel_outros")["id"])
        pole = person.pole.title()
        types = self._party_types(plan)
        if (
            person.group.startswith("parte-")
            and person.role != "PARTE"
            and folded(person.role) != folded(types.get(f"descricaoTipoPartePolo{pole}"))
        ):
            raise InputError("parte.papel: informe o papel indicado pelo PJe para o polo e a classe.")
        return int(types[f"idTipoPartePolo{pole}"])

    def _parties(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        parties = self.api.parties(draft)
        people = (plan.author, plan.defendant, *plan.other_parties)
        for index, person in enumerate(people, 1):
            ref = _party_ref(plan, person)
            with _about_party(plan, person, context):
                row = self._remote_party(plan, parties, person)
                if row is None:
                    authority = bool(self._fields(plan, person.group, AUTHORITY))
                    if person.tax_id == NO_TAX_ID and not authority:
                        registered = self._without_tax_id(plan, person, context)
                    else:
                        registered = self._person(plan, person, register=person is plan.author and plan.register_author)
                    if not registered:
                        raise FilingNeedsHuman("O cadastro da parte não apareceu na releitura.")
                    address = (
                        None if authority else self._fill_party_fields(plan, person.group, person, registered, context)
                    )
                    pole = {"ATIVO": "A", "PASSIVO": "P", "OUTROS": "T"}[person.pole]
                    self._add_party(draft, registered, pole, self._role_id(plan, person), address, authority=authority)
                    context.emit_event("parties", "party_added", item_ref=ref)
                    if person.pole == "ATIVO" or person.representatives:
                        parties = self.api.parties(draft)
                        row = self._remote_party(plan, parties, person)
                        if row is None:
                            raise PortalError("O PJe aceitou a parte, mas ela não apareceu no polo.")
                else:
                    context.emit_event("parties", "item_skipped", item_ref=ref, status="skipped")
            if row and (person.pole == "ATIVO" or person.representatives):
                present = {item.get("idPessoa") for item in row.get("representantes") or []}
                missing = sorted(self._lawyers(person).keys() - present)
                rep = f"rep-{index:02d}"
                if not missing:
                    context.emit_event("parties", "item_skipped", item_ref=rep, status="skipped")
                else:
                    try:
                        self.api.add_lawyers(draft, [int(row["id"])], missing)
                        context.emit_event("parties", "party_added", item_ref=rep)
                    except PortalError:
                        context.emit_event("parties", "item_failed", item_ref=rep, status="warning")
                context.update_items("representatives", done=1, total=1)
            context.update_items("parties", done=index, total=len(people))

    def _characteristics(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        process = self.api.process(draft)
        judicial_class = self.routing(plan).judicial_class
        public_entity = None
        if judicial_class.get("controlaValorCausa") is True and folded(judicial_class.get("sigla")) == "atord":
            public_entity = self.api.has_public_entity(draft)
        _check_claim(plan, judicial_class, public_entity=public_entity)
        cents = plan.claim_value_cents
        value = cents // 100 if cents % 100 == 0 else cents / 100  # a number, as the pjekz app sends it
        changes = self._fields(plan, "processo", PROCESS)
        changes["processo.valor_causa"] = value
        if not plan.fields:
            changes.update(
                {
                    "processo.justica_gratuita": plan.legal_aid,
                    "processo.tutela_liminar": plan.injunction,
                    "processo.segredo_justica": plan.secrecy,
                }
            )

        def process_body(body: dict, _changed: list[str]) -> None:
            # O GET pode omitir processoJT, mas o PUT exige o ID nessa estrutura.
            body["processoJT"] = {**(body.get("processoJT") or {}), "idProcesso": body["id"]}

        changed = self.paths.update(PROCESS, process, changes, prepare=process_body, draft=draft)
        context.emit_event("characteristics", "field_set" if changed else "item_skipped")
        if plan.priorities:
            party = self._priority_beneficiary(plan)
            beneficiary = self._remote_party(plan, self.api.parties(draft), party)
            if beneficiary is None:
                raise PortalError("O beneficiário não apareceu na leitura do rascunho para a prioridade.")
            person = int(beneficiary["idPessoa"])
            if disabilities := self._disability_change(plan, person):
                self.paths.write(DISABILITIES, disabilities, person=person)
                self._audit_registration(context, ["processo.prioridade_deficiencias"])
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

    def _main_metadata_matches(self, plan: KzPlan, main: dict | None, type_id: int) -> bool:
        return bool(
            main
            and str(main.get("id", "")).isdigit()
            and (
                main.get("tipoArquivo") == "HTML" if plan.html else main.get("tamanho") == plan.main.artifact.size_bytes
            )
            and (main.get("idTipoDocumento") or main.get("idTipo")) == type_id
            and folded(main.get("titulo")) == folded(plan.main.title)
            and (
                plan.main.ref not in plan.confidential
                or main.get("sigiloso", False) is plan.confidential[plan.main.ref]
            )
        )

    def _html(self, draft: str, main: dict) -> dict:
        try:
            content = self.paths.read(HTML, draft=draft, document=int(main["id"]))
        except NotFound:
            content = None
        return content if isinstance(content, dict) else {}

    def _html_matches(self, plan: KzPlan, row: dict) -> bool:
        content = get_path(row, BINDINGS["documento.texto_editor"].path)
        return isinstance(content, str) and hashlib.sha256(content.encode("utf-8")).hexdigest() == (
            plan.main.artifact.sha256
        )

    def _fill_html(self, plan: KzPlan, draft: str, main: dict) -> None:
        found = self._html(draft, main)
        if self._html_matches(plan, found):
            return
        if not found.get("topicos"):
            structure = self.api.document_structure(draft)
            found = self.api.call(
                "POST",
                f"/processos/id/{draft}/documentos/minuta/U/template",
                body={},
                params={"idEstruturaDocumento": str(structure["id"])},
                label="PJe modelo do editor",
            ).json()
        if not isinstance(found, dict) or not found.get("topicos"):
            raise PortalError("O PJe não devolveu a estrutura de tópicos do editor.")
        _, content = self._content(plan, plan.main)
        body, _ = self.paths.patch(found, {"documento.texto_editor": content.decode("utf-8")})
        body.update(id=main["id"], version=main.get("version", body.get("version")))
        body.pop("conteudoCabecalho", None)
        self.paths.write(HTML, body, draft=draft, document=int(main["id"]))

    def _documents(self, plan: KzPlan, draft: str, context: PreparationContext) -> None:
        total = 1 + len(plan.attachments)
        main = self.api.main_draft_document(draft)
        type_id = self.api.initial_petition_type()
        types = self.api.attachment_types(draft) if plan.attachments else {}
        keys = self._attachment_keys(plan, types)
        if self._main_metadata_matches(plan, main, type_id):
            context.emit_event("documents", "already_attached", item_ref=plan.main.ref)
        else:
            name, content = ("", b"") if plan.html else self._content(plan, plan.main)
            # The pjekz app's own body (captured on TRT5, 12/2026): the type as idTipo plus its name in tipo, and the
            # document structure of the autuação's parameters; idTipoDocumento alone is "Tipo de documento não
            # suportado" (PJE-011).
            body = {
                **(main or {}),
                "responder": True,
                "estruturaDocumento": self.api.document_structure(draft),
                "tipoArquivo": "HTML" if plan.html else "PDF",
                "tipo": "Petição Inicial",
                "idTipo": type_id,
                "anexos": (main or {}).get("anexos") or [],
                "titulo": plan.main.title,
                "persistirPDF": not plan.html,
            }
            if not plan.html:
                body.update(
                    conteudoBase64=base64.b64encode(content).decode("ascii"),
                    nomeArquivo=name,
                    tamanho=len(content),
                    mimeType="application/pdf",
                )
            if plan.main.ref in plan.confidential:
                body["sigiloso"] = plan.confidential[plan.main.ref]
            saved = self.api.save_main_document(draft, body)
            main = saved if saved.get("id") else self.api.main_draft_document(draft)
            context.emit_event("documents", "document_attached", item_ref=plan.main.ref)
        if not main or not main.get("id"):
            raise PortalError("O PJe salvou a petição, mas ela não aparece no rascunho.")
        if plan.html:
            self._fill_html(plan, draft, main)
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
                        "sigiloso": plan.confidential.get(document.ref, False),
                        "numeroOrdem": index - 1,
                    },
                )
                attached.add(key)
                context.emit_event("documents", "document_attached", item_ref=document.ref)
            context.update_items("documents", done=index, total=total)
            context.update_items("attachments", done=index - 1, total=len(plan.attachments))

    def _attachments(self, draft: str, main_id: int, main: dict | None = None) -> set[tuple[str, Any, Any]]:
        """(title, size, type ID) of each attachment of the petition: from the draft's documents and the minuta's own list."""
        return {
            (folded(row.get("titulo")), row.get("tamanho"), row.get("idTipoDocumento"))
            for row in self._attachment_rows(draft, main_id, main)
        }

    def _attachment_rows(self, draft: str, main_id: int, main: dict | None) -> list[dict]:
        rows = [row for row in self.api.documents(draft) if row.get("idDocumentoPrincipal") == main_id]
        rows += [row for row in (main or {}).get("anexos") or [] if isinstance(row, dict)]
        return [row for row in rows if row.get("ativo", True) is not False]

    def _verify_party_fields(self, plan: KzPlan, group: str, draft: str, party: dict | None) -> dict[str, bool]:
        checks = {key: False for key in plan.fields.get(group, {}) if key in BINDINGS}
        if not checks or not party:
            return checks
        person = int(party["idPessoa"])
        for resource in (PF, ADDRESS, IDENTIFICATION, OTHER_NAME, PARTY):
            wanted = self._fields(plan, group, resource)
            if not wanted:
                continue
            if resource == PARTY:
                address = self.api.party_address(draft, int(party["id"]))
                row = {**party, "enderecoDesconhecido": party.get("enderecoDesconhecido", address is None)}
                rows = [row]
            else:
                found = self.paths.read(resource, person=person)
                if resource == PF:
                    rows = [found] if isinstance(found, dict) else []
                else:
                    rows = found.get("resultado") if isinstance(found, dict) else found
                if resource == ADDRESS:
                    address = self.api.party_address(draft, int(party["id"]))
                    rows = [row for row in rows or [] if row.get("id") == address]
            rows = rows or []
            for row in rows:
                _, changed = self.paths.patch(row, wanted)
                if len(rows) == 1 or not changed:
                    checks.update({key: key not in changed for key in wanted})
        for resource in (PASSPORT, PUBLIC_PERSON):
            checks.update(dict.fromkeys(self._fields(plan, group, resource), True))
        if self._fields(plan, group, AUTHORITY):
            checks["parte.autoridade"] = party.get("autoridade") is True
        for key, value in self._fields(plan, group, REGISTRATION).items():
            if key in {"parte.sem_cpf", "parte.sem_cnpj"}:
                checks[key] = (not _tax_id(party)) is value
            elif key == "parte.documento_identificacao.outro":
                related = self._fields(plan, group, IDENTIFICATION)
                checks[key] = (bool(related) and all(checks.get(item, False) for item in related)) is value
            elif BINDINGS[key].kind == "date":
                category = "fisicas" if key == "parte.data_nascimento_sem_cpf" else "juridicas"
                current = self.paths.read(REGISTRATION, category=category, person=person)
                checks[key] = isinstance(current, dict) and not self.paths.patch(current, {key: value})[1]
            else:
                checks[key] = folded(party.get("nome")) == folded(value)
        return checks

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
        attachment_rows = self._attachment_rows(draft, main_id, main) if main_id is not None else []
        attached = {
            (folded(row.get("titulo")), row.get("tamanho"), row.get("idTipoDocumento")) for row in attachment_rows
        }
        attachment_types = self.api.attachment_types(draft) if plan.attachments else {}
        author = self._remote_party(plan, parties, plan.author)
        defendant = self._remote_party(plan, parties, plan.defendant)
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
            "advogado": self._lawyers_match(plan.author, author),
            "reclamado": bool(
                defendant
                and folded(defendant.get("nome")) == folded(plan.defendant.name)
                and defendant.get("idTipoParte") == types["idTipoPartePoloPassivo"]
            ),
            "valor_causa": process.get("valorDaCausa") == plan.claim_value_cents / 100,
            "justica_gratuita": process.get("justicaGratuita") is plan.legal_aid,
            "tutela_liminar": process.get("tutelaOuLiminar") is plan.injunction,
            "segredo_justica": process.get("segredoDeJustica") is plan.secrecy,
            "peticao": self._main_metadata_matches(plan, main, self.api.initial_petition_type()),
            "anexos": set(self._attachment_keys(plan, attachment_types).values()) <= attached,
        }
        if plan.html:
            checks["documento.texto_editor"] = bool(main and self._html_matches(plan, self._html(draft, main)))
        if plan.defendant.representatives:
            checks["passivo.advogado"] = self._lawyers_match(plan.defendant, defendant)
        if plan.fields:
            for field_id in ("processo.justica_gratuita", "processo.tutela_liminar", "processo.segredo_justica"):
                if field_id not in plan.fields.get("processo", {}):
                    checks.pop(field_id.split(".")[1])
        for field_id, value in self._initial_fields(plan).items():
            if field_id != "processo.juizo_100_digital":
                checks[field_id] = not self.paths.patch(process, {field_id: value})[1]
        lawyers = [
            lawyer
            for party in _rows(parties, "ATIVO")
            for lawyer in party.get("representantes") or []
            if lawyer.get("status", "A") == "A" and folded(lawyer.get("tipo")) == "advogado"
        ]
        if plan.digital and lawyers:
            checks["advogado.email_e_celular"] = all(
                lawyer.get("emails") and lawyer.get("dddCelular") and lawyer.get("numeroCelular") for lawyer in lawyers
            )
        if any(row.get("idPessoa") == self.api.user for row in lawyers):
            checks["advogado.endereco"] = self.api.has_responsible_address()
        checks["processo.competencia"] = self.api.has_competence(draft)
        if labor := self._labor_fields(plan):
            different = self.paths.patch(process, labor)[1]
            checks.update({field_id: field_id not in different for field_id in labor})
        for group, party in (("ativo", author), ("passivo", defendant)):
            expected = plan.author if group == "ativo" else plan.defendant
            if party and folded(party.get("nome")) != folded(expected.name):
                checks[f"{group}.parte.nome"] = False
            verified = self._verify_party_fields(plan, group, draft, party)
            checks.update({f"{group}.{key}": value for key, value in verified.items()})
        for person in plan.other_parties:
            party = self._remote_party(plan, parties, person)
            if party and folded(party.get("nome")) != folded(person.name):
                checks[f"{person.group}.parte.nome"] = False
            checks[f"{person.group}.parte"] = bool(
                party
                and folded(party.get("nome")) == folded(person.name)
                and party.get("idTipoParte") == self._role_id(plan, person)
            )
            verified = self._verify_party_fields(plan, person.group, draft, party)
            checks.update({f"{person.group}.{key}": value for key, value in verified.items()})
            if person.pole == "ATIVO" or person.representatives:
                checks[f"{person.group}.advogado"] = self._lawyers_match(person, party)
        for item_ref, key in self._attachment_keys(plan, attachment_types).items():
            if item_ref in plan.confidential:
                checks[f"{item_ref}.documento.sigiloso"] = any(
                    (folded(row.get("titulo")), row.get("tamanho"), row.get("idTipoDocumento")) == key
                    and row.get("sigiloso", False) is plan.confidential[item_ref]
                    for row in attachment_rows
                )
        if plan.priorities:
            beneficiary = self._remote_party(plan, parties, self._priority_beneficiary(plan))
            present = (
                _priority_ids(self.api.draft_priorities(draft), int(beneficiary["idPessoa"])) if beneficiary else set()
            )
            checks["prioridades"] = {row["id"] for row in self._priority_options(plan)} <= present
            if self._fields(plan, "processo", PRIORITY):
                checks["processo.prioridade_parte"] = checks["prioridades"]
            if disabilities := self._fields(plan, "processo", DISABILITIES).get("processo.prioridade_deficiencias"):
                actual = self.paths.read(DISABILITIES, person=int(beneficiary["idPessoa"])) if beneficiary else []
                checks["processo.prioridade_deficiencias"] = set(actual or []) == set(disabilities)
        if plan.author.address is not None or self._fields(plan, "ativo", ADDRESS):
            checks["endereco_autor"] = bool(
                author
                and (
                    all(checks[f"ativo.{key}"] for key in self._fields(plan, "ativo", ADDRESS))
                    if plan.fields
                    else self.api.party_address(draft, int(author["id"]))
                    == self._address(plan, plan.author, {"id": author["idPessoa"]})
                )
            )
        return {
            "draftId": draft,
            "checks": checks,
            "problems": [name for name, ok in checks.items() if not ok],
            "camposCadastroAlterados": sorted(self._audit),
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
