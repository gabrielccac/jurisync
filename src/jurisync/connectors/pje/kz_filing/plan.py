"""Plano de execução do rascunho PJe-JT e leitura dos planos persistidos na versão inicial."""

import re
from dataclasses import dataclass
from typing import Any

from jurisync.connectors.pje.filing.plan import Address
from jurisync.connectors.pje.kz_filing.catalog import PORTAL_REQUIRED, PORTALS
from jurisync.connectors.pje.kz_filing.paths import BINDINGS, DISABILITY_OPTIONS, NO_TAX_ID, REGISTRATION_REASON
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef
from jurisync.core.filing.models import LegacyFilingSnapshot, thaw_json
from jurisync.core.filing.request import folded, tax_id_problem

PHASES = ("create_draft", "subjects", "parties", "characteristics", "documents", "verify")
MAIN_TYPE = "peticao_inicial"
CLAIM_VALUE = re.compile(r"^\d{1,3}(?:\.?\d{3})*,\d{2}$")


def digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


@dataclass(frozen=True)
class Representative:
    name: str
    cpf: str
    oab_number: str
    oab_state: str


@dataclass(frozen=True)
class Person:
    name: str
    tax_id: str
    address: Address | None = None
    natural: bool = True
    group: str = "ativo"
    pole: str = "ATIVO"
    role: str = ""
    passport: bool = False
    representatives: tuple[Representative, ...] = ()


@dataclass(frozen=True)
class Document:
    ref: str  # doc-01 (main), doc-02...
    title: str
    kind: int | str | None  # None for the petition: the portal's own type
    artifact: ArtifactRef


@dataclass(frozen=True)
class KzPlan:
    portal: str
    tenant: str
    jurisdiction: int | str
    judicial_class: int | str
    subjects: tuple[str, ...]
    digital: bool
    author: Person
    defendant: Person
    claim_value_cents: int
    legal_aid: bool
    main: Document
    attachments: tuple[Document, ...]
    fingerprint: str
    subject_names: dict[str, str]
    subject_searches: dict[str, str]
    roles: dict[str, str]
    injunction: bool
    secrecy: bool
    priorities: tuple[str, ...]
    register_author: bool
    fields: dict[str, dict[str, Any]]
    confidential: dict[str, bool]
    other_parties: tuple[Person, ...]
    html: bool
    content_hash: str = ""


def _person(party: dict, group: str, fields: dict) -> Person:
    choices = fields.get(group, {})
    passport = choices.get("parte.passaporte")
    if passport:
        if (
            party["person_type"] != "PF"
            or party["tax_id"] != passport
            or not re.fullmatch(r"[A-Za-z0-9]{3,20}", passport)
            or not fields[group].get("parte.pais_passaporte")
        ):
            raise InputError("parte.passaporte: informe o país emissor e o número do passaporte da PF.")
    elif party["tax_id"] == NO_TAX_ID:
        no_tax = choices.get("parte.sem_cpf" if party["person_type"] == "PF" else "parte.sem_cnpj")
        if no_tax is not True and not choices.get("parte.autoridade"):
            raise InputError("Uma parte sem CPF/CNPJ deve ter tipo de seleção informado no pedido.")
    elif party["person_type"] not in {"PF", "PJ"} or len(digits(party["tax_id"])) != (
        11 if party["person_type"] == "PF" else 14
    ):
        raise InputError("Cada parte do PJe-JT exige CPF ou CNPJ conforme o tipo de pessoa.")
    return Person(
        party["name"],
        party["tax_id"] if passport or party["tax_id"] == NO_TAX_ID else digits(party["tax_id"]),
        Address(**party["address"]) if party["address"] is not None else None,
        party["person_type"] == "PF",
        group,
        {"active": "ATIVO", "passive": "PASSIVO", "other": "OUTROS"}[party["pole"]],
        party["role"],
        bool(passport),
        tuple(Representative(**rep) for rep in party["representatives"]),
    )


def _route_key(value: Any, what: str) -> int | str:
    if isinstance(value, bool) or value is None:
        raise InputError(f"routing.{what} é obrigatório (ID ou nome do PJe).")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        raise InputError(f"routing.{what} é obrigatório (ID ou nome do PJe).")
    return int(text) if text.isdigit() and what == "jurisdicao" else text


def plan_from_legacy_snapshot(spec: LegacyFilingSnapshot) -> KzPlan:
    """The plan of an initial filing for a PJe-JT portal; anything this flow does not cover is ``InputError``."""
    data = thaw_json(spec.data)
    if spec.portal not in PORTALS:
        raise InputError(PORTAL_REQUIRED)
    routing = data["routing"]
    check_fields(routing.get("camposKz", {}))
    subjects = routing.get("assuntos")
    if (
        not isinstance(subjects, list)
        or not subjects
        or not all(str(code).isascii() and str(code).isdigit() for code in subjects)
    ):
        raise InputError("routing.assuntos deve ser uma lista de códigos de assunto (só dígitos).")
    if len(set(subjects)) != len(subjects):
        raise InputError("routing.assuntos não pode repetir códigos.")
    actives = [party for party in data["parties"] if party["pole"] == "active"]
    passives = [party for party in data["parties"] if party["pole"] == "passive"]
    if not actives or not passives:
        raise InputError("O fluxo do PJe-JT espera uma parte ativa e uma passiva.")
    author, defendant = actives[0], passives[0]
    if "camposKz" not in routing:
        if len(data["parties"]) != 2 or author["person_type"] != "PF" or defendant["person_type"] != "PJ":
            raise InputError("O payload original exige um autor com CPF e um réu com CNPJ.")
        if len(author["representatives"]) > 1 or defendant["representatives"] or defendant["address"] is not None:
            raise InputError("Use o pedido por catálogo para outros representantes ou endereço do polo passivo.")
    if author["address"] and tax_id_problem("cep", author["address"]["cep"]):
        raise InputError("parte.endereco.cep: informe um CEP de 8 dígitos.")
    for party in data["parties"]:
        ids = [digits(rep["cpf"]) for rep in party["representatives"]]
        if any(len(cpf) != 11 for cpf in ids) or len(set(ids)) != len(ids):
            raise InputError("representante.cpf: informe CPFs distintos de 11 dígitos por parte.")
    attributes = data["attributes"]
    if attributes["secrecy_level"] not in (0, 1):
        raise InputError("processo.segredo_justica: use público ou segredo de justiça.")
    if len(set(map(folded, attributes["priorities"]))) != len(attributes["priorities"]):
        raise InputError("processo.prioridades: não repita prioridades.")
    if attributes["claim_value_cents"] is None or attributes["claim_value_cents"] <= 0:
        raise InputError("O valor da causa é obrigatório no PJe-JT.")
    documents = list(data["documents"])
    main = next(item for item in documents if item["role"] == "main")
    if main["doc_type"] != MAIN_TYPE:
        raise InputError("O documento principal do PJe-JT é a petição inicial (doc_type peticao_inicial).")
    supporting = [item for item in documents if item["role"] == "supporting"]
    roles = {key: routing[key] for key in ("papelAtivo", "papelPassivo") if key in routing}
    names, searches = routing.get("assuntoNomes", {}), routing.get("assuntoBuscas", {})
    for values in (names, searches):
        if not isinstance(values, dict) or any(
            code not in subjects or not isinstance(value, str) or not value.strip() for code, value in values.items()
        ):
            raise InputError("processo.assuntos: nome, busca ou código de assunto inválido.")
    return KzPlan(
        portal=spec.portal,
        tenant=spec.tenant,
        jurisdiction=_route_key(routing.get("jurisdicao"), "jurisdicao"),
        judicial_class=_route_key(routing.get("classe"), "classe"),
        subjects=tuple(str(code) for code in subjects),
        digital=bool(routing.get("juizoDigital", False)),
        author=_person(author, "ativo", routing.get("camposKz", {})),
        defendant=_person(defendant, "passivo", routing.get("camposKz", {})),
        claim_value_cents=attributes["claim_value_cents"],
        legal_aid=attributes["legal_aid"],
        main=Document("doc-01", main["description"], None, ArtifactRef.model_validate(main["artifact"])),
        attachments=tuple(
            Document(
                f"doc-{index:02d}",
                item["description"],
                int(item["doc_type"])
                if item["doc_type"].isascii() and item["doc_type"].isdigit()
                else item["doc_type"],
                ArtifactRef.model_validate(item["artifact"]),
            )
            for index, item in enumerate(supporting, 2)
        ),
        fingerprint=f"kz1:{spec.draft_hash[:24]}",
        subject_names=names,
        subject_searches=searches,
        roles=roles,
        injunction=attributes["injunction"],
        secrecy=bool(attributes["secrecy_level"]),
        priorities=tuple(attributes["priorities"]),
        register_author=routing.get("autorJaCadastrado") is not True,
        fields=routing.get("camposKz", {}),
        confidential=routing.get("documentosSigilosos", {}),
        other_parties=tuple(
            _person(party, f"parte-{index:02d}", routing.get("camposKz", {}))
            for index, party in enumerate(
                (item for item in data["parties"] if item is not author and item is not defendant), 1
            )
        ),
        html=routing.get("minutaHtml") is True,
        content_hash=spec.draft_hash,
    )


def claim_cents(value: Any) -> int:
    """``"10.000,00"`` in cents; a JSON number is refused (a float cannot carry cents exactly)."""
    if not isinstance(value, str) or not CLAIM_VALUE.match(value.strip()):
        raise InputError('valorCausa deve estar no formato brasileiro, por exemplo "10.000,00".')
    amount = digits(value).lstrip("0") or "0"
    if len(amount) > 12:
        raise InputError("processo.valor_causa: o máximo no PJe-JT é R$ 9.999.999.999,99.")
    return int(amount)


def check_fields(groups: Any) -> None:
    if not isinstance(groups, dict) or any(
        key not in {"processo", "ativo", "passivo"} and not re.fullmatch(r"parte-[0-9]{2,}", key) for key in groups
    ):
        raise InputError("camposKz: grupo de campos desconhecido.")
    for group, fields in groups.items():
        prefix = "processo." if group == "processo" else "parte."
        if not isinstance(fields, dict):
            raise InputError("camposKz: cada grupo deve ser um objeto.")
        for field_id, value in fields.items():
            if not field_id.startswith(prefix) or field_id not in (BINDINGS.keys() | {REGISTRATION_REASON}):
                raise InputError("camposKz: vínculo desconhecido para o grupo.")
            binding = BINDINGS.get(field_id)
            if binding and binding.kind == "multi_choice":
                if (
                    not isinstance(value, list)
                    or not value
                    or any(not isinstance(code, str) or code not in DISABILITY_OPTIONS for code in value)
                ):
                    raise InputError(f"{field_id}: use códigos do domínio de deficiências.")
                continue
            expected = bool if binding and binding.kind == "boolean" else str
            if type(value) is not expected or (isinstance(value, str) and not value.strip()):
                raise InputError(f"{field_id}: valor inválido no vínculo do PJe.")
