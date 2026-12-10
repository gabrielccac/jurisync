"""What a PJe-JT draft holds, read from the core's ``InitialFilingDraft``, and the local ``payload.json`` that builds one.

The spec's ``routing`` is this system's block: ``jurisdicao`` (ID or the name the portal lists), ``classe`` (ID,
sigla, código or name), ``assuntos`` (CNJ codes, the first one principal) and ``juizoDigital``. The parties are one
reclamante (PF, by CPF) on the active pole and one reclamado (PJ, by CNPJ) on the passive one; the documents are the
petition (``main``) and its attachments (``supporting``, ``doc_type`` the portal's numeric document type).

Payload (paths relative to the payload's folder)::

    {"portal": "trt5-1g", "jurisdicao": "Salvador", "classe": "ATOrd", "assuntos": ["14010"],
     "autor": {"nome": "...", "cpf": "..."}, "reu": {"nome": "...", "cnpj": "..."},
     "valorCausa": "10.000,00", "justicaGratuita": true, "juizoDigital": false,
     "documentos": {"principal": {"arquivo": "peticao.pdf", "titulo": "Petição Inicial"},
                    "anexos": [{"arquivo": "procuracao.pdf", "titulo": "Procuração", "tipo": 52}]}}
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jurisync.core.errors import InputError
from jurisync.core.filing import (
    ArtifactRef,
    FilingAttributes,
    FilingDocument,
    FilingParty,
    FilingSpec,
    InitialFilingDraft,
)
from jurisync.core.filing.models import FilingAddress, FilingRepresentative, thaw_json
from jurisync.core.filing.request import folded, tax_id_problem

PORTALS = frozenset({"trt5-1g"})  # the PJe-JT portals whose drafts this flow writes
PHASES = ("create_draft", "subjects", "parties", "characteristics", "documents", "verify")
MAIN_TYPE = "peticao_inicial"
CLAIM_VALUE = re.compile(r"^\d{1,3}(?:\.?\d{3})*,\d{2}$")


def digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


@dataclass(frozen=True)
class Person:
    name: str
    tax_id: str  # digits only
    address: FilingAddress | None = None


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
    lawyer: FilingRepresentative | None
    register_author: bool


def _route_key(value: Any, what: str) -> int | str:
    if isinstance(value, bool) or value is None:
        raise InputError(f"routing.{what} é obrigatório (ID ou nome do PJe).")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        raise InputError(f"routing.{what} é obrigatório (ID ou nome do PJe).")
    return int(text) if text.isdigit() and what == "jurisdicao" else text


def plan_from_spec(spec: FilingSpec) -> KzPlan:
    """The plan of an initial filing for a PJe-JT portal; anything this flow does not cover is ``InputError``."""
    if not isinstance(spec, InitialFilingDraft):
        raise InputError("O fluxo do PJe-JT só prepara petições iniciais.")
    if spec.portal not in PORTALS:
        raise InputError("O preparo de rascunho do PJe-JT só atende o TRT5 1º grau por enquanto.")
    routing = thaw_json(spec.routing)
    subjects = routing.get("assuntos")
    if (
        not isinstance(subjects, list)
        or not subjects
        or not all(str(code).isascii() and str(code).isdigit() for code in subjects)
    ):
        raise InputError("routing.assuntos deve ser uma lista de códigos de assunto (só dígitos).")
    if len(set(subjects)) != len(subjects):
        raise InputError("routing.assuntos não pode repetir códigos.")
    actives = [party for party in spec.parties if party.pole == "active"]
    passives = [party for party in spec.parties if party.pole == "passive"]
    if len(actives) != 1 or actives[0].person_type != "PF" or len(digits(actives[0].tax_id)) != 11:
        raise InputError("O fluxo do PJe-JT espera um reclamante pessoa física, com CPF de 11 dígitos.")
    if len(passives) != 1 or passives[0].person_type != "PJ" or len(digits(passives[0].tax_id)) != 14:
        raise InputError("O fluxo do PJe-JT espera um reclamado pessoa jurídica, com CNPJ de 14 dígitos.")
    if len(spec.parties) != 2:
        raise InputError("O fluxo do PJe-JT ainda não inclui terceiros nem mais de uma parte por polo.")
    author, defendant = actives[0], passives[0]
    if defendant.address is not None or defendant.representatives:
        raise InputError("O fluxo do PJe-JT ainda não seleciona endereço nem representante do polo passivo.")
    if author.address and tax_id_problem("cep", author.address.cep):
        raise InputError("parte.endereco.cep: informe um CEP de 8 dígitos.")
    if len(author.representatives) > 1:
        raise InputError("representante.tipo: informe até um advogado do reclamante.")
    lawyer = next(iter(author.representatives), None)
    if lawyer and tax_id_problem("cpf", lawyer.cpf):
        raise InputError("representante.cpf: informe um CPF de 11 dígitos.")
    attributes = spec.attributes
    if attributes.secrecy_level not in (0, 1):
        raise InputError("processo.segredo_justica: o TRT5 aceita apenas público ou segredo de justiça.")
    if len(set(map(folded, attributes.priorities))) != len(attributes.priorities):
        raise InputError("processo.prioridades: não repita prioridades.")
    if spec.attributes.claim_value_cents is None or spec.attributes.claim_value_cents <= 0:
        raise InputError("O valor da causa é obrigatório no PJe-JT.")
    documents = list(spec.documents)
    main = next(item for item in documents if item.role == "main")
    if main.doc_type != MAIN_TYPE:
        raise InputError("O documento principal do PJe-JT é a petição inicial (doc_type peticao_inicial).")
    supporting = [item for item in documents if item.role == "supporting"]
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
        author=Person(author.name, digits(author.tax_id), author.address),
        defendant=Person(defendant.name, digits(defendant.tax_id)),
        claim_value_cents=spec.attributes.claim_value_cents,
        legal_aid=spec.attributes.legal_aid,
        main=Document("doc-01", main.description, None, main.artifact),
        attachments=tuple(
            Document(
                f"doc-{index:02d}",
                item.description,
                int(item.doc_type) if item.doc_type.isascii() and item.doc_type.isdigit() else item.doc_type,
                item.artifact,
            )
            for index, item in enumerate(supporting, 2)
        ),
        fingerprint=f"kz1:{spec.draft_hash[:24]}",
        subject_names=names,
        subject_searches=searches,
        roles=roles,
        injunction=attributes.injunction,
        secrecy=bool(attributes.secrecy_level),
        priorities=attributes.priorities,
        lawyer=lawyer,
        register_author=routing.get("autorJaCadastrado") is not True,
    )


# -- the local payload ---------------------------------------------------------------------------------------------


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{what} é obrigatório.")
    return value.strip()


def claim_cents(value: Any) -> int:
    """``"10.000,00"`` in cents; a JSON number is refused (a float cannot carry cents exactly)."""
    if not isinstance(value, str) or not CLAIM_VALUE.match(value.strip()):
        raise InputError('valorCausa deve estar no formato brasileiro, por exemplo "10.000,00".')
    return int(digits(value))


def check_payload(payload: Any) -> None:
    """Every rule that needs no file and no network, before any login."""
    if not isinstance(payload, dict):
        raise InputError("O payload deve ser um objeto JSON.")
    if payload.get("portal") not in PORTALS:
        raise InputError("O preparo de rascunho do PJe-JT só atende o TRT5 1º grau (trt5-1g) por enquanto.")
    author, defendant = payload.get("autor"), payload.get("reu")
    if not isinstance(author, dict) or len(digits(author.get("cpf"))) != 11:
        raise InputError("autor.cpf (11 dígitos) é obrigatório.")
    if not isinstance(defendant, dict) or len(digits(defendant.get("cnpj"))) != 14:
        raise InputError("reu.cnpj (14 dígitos) é obrigatório.")
    _text(author.get("nome"), "autor.nome")
    _text(defendant.get("nome"), "reu.nome")
    claim_cents(payload.get("valorCausa"))
    for key in ("justicaGratuita", "juizoDigital", "tutelaLiminar", "segredoJustica"):
        if key in payload and not isinstance(payload[key], bool):
            raise InputError(f"{key} deve ser true ou false.")
    documents = payload.get("documentos")
    if not isinstance(documents, dict) or not isinstance(documents.get("principal"), dict):
        raise InputError("documentos.principal é obrigatório.")
    _text(documents["principal"].get("arquivo"), "documentos.principal.arquivo")
    attachments = documents.get("anexos", [])
    if not isinstance(attachments, list):
        raise InputError("documentos.anexos deve ser uma lista.")
    for index, item in enumerate(attachments):
        if not isinstance(item, dict):
            raise InputError(f"documentos.anexos[{index}] deve ser um objeto.")
        _text(item.get("arquivo"), f"documentos.anexos[{index}].arquivo")
        _text(item.get("titulo"), f"documentos.anexos[{index}].titulo")
        kind = item.get("tipo")
        if type(kind) is not int and (not isinstance(kind, str) or not kind.strip()):
            raise InputError(f"documentos.anexos[{index}].tipo deve ser o nome ou o ID do tipo de documento.")


def spec_from_payload(
    payload: dict, base: Path, store: Callable[[Path], ArtifactRef], *, tenant: str, user: str = "local"
) -> InitialFilingDraft:
    """The core's ``InitialFilingDraft`` of a payload; each PDF is stored once (``store``) and pinned by its bytes."""
    check_payload(payload)

    def stored(item: dict) -> ArtifactRef:
        path = (base / item["arquivo"]).resolve()
        if not path.is_file():
            raise InputError("Um documento do payload não foi encontrado.")
        return store(path)

    documents = payload["documentos"]
    main = documents["principal"]
    items = [
        FilingDocument(
            role="main",
            doc_type=MAIN_TYPE,
            description=str(main.get("titulo") or "Petição Inicial").strip(),
            artifact=stored(main),
        )
    ]
    items += [
        FilingDocument(
            role="supporting",
            doc_type=str(item["tipo"]).strip(),
            description=item["titulo"].strip(),
            artifact=stored(item),
        )
        for item in documents.get("anexos", [])
    ]
    routing = {
        "jurisdicao": payload.get("jurisdicao"),
        "classe": payload.get("classe"),
        "assuntos": [digits(code) for code in payload.get("assuntos") or []],
        "juizoDigital": bool(payload.get("juizoDigital", False)),
        **{
            key: payload[key]
            for key in ("assuntoNomes", "assuntoBuscas", "papelAtivo", "papelPassivo", "autorJaCadastrado")
            if key in payload
        },
    }
    try:
        return InitialFilingDraft(
            tenant=tenant,
            user=user,
            portal=payload["portal"],
            court="TRT5",
            parties=(
                FilingParty(
                    pole="active",
                    role="RECLAMANTE",
                    person_type="PF",
                    name=payload["autor"]["nome"].strip(),
                    tax_id=digits(payload["autor"]["cpf"]),
                    address=FilingAddress.model_validate(payload["autor"]["endereco"])
                    if payload["autor"].get("endereco") is not None
                    else None,
                    representatives=tuple(
                        FilingRepresentative.model_validate(item) for item in payload["autor"].get("representantes", ())
                    ),
                ),
                FilingParty(
                    pole="passive",
                    role="RECLAMADO",
                    person_type="PJ",
                    name=payload["reu"]["nome"].strip(),
                    tax_id=digits(payload["reu"]["cnpj"]),
                ),
            ),
            attributes=FilingAttributes(
                claim_value_cents=claim_cents(payload["valorCausa"]),
                legal_aid=bool(payload.get("justicaGratuita", False)),
                injunction=payload.get("tutelaLiminar", False),
                secrecy_level=int(payload.get("segredoJustica", False)),
                priorities=tuple(payload.get("prioridades", ())),
            ),
            documents=tuple(items),
            routing=routing,
        )
    except ValueError as error:
        raise InputError("O payload não forma um protocolo válido; confira os campos.") from error
