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

from jurisync import portals
from jurisync.connectors.pje.kz_filing.catalog import PORTALS
from jurisync.connectors.pje.kz_filing.paths import BINDINGS, DISABILITY_OPTIONS, NO_TAX_ID, REGISTRATION_REASON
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

PHASES = ("create_draft", "subjects", "parties", "characteristics", "documents", "verify")
MAIN_TYPE = "peticao_inicial"
CLAIM_VALUE = re.compile(r"^\d{1,3}(?:\.?\d{3})*,\d{2}$")


def digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


@dataclass(frozen=True)
class Person:
    name: str
    tax_id: str
    address: FilingAddress | None = None
    natural: bool = True
    group: str = "ativo"
    pole: str = "ATIVO"
    role: str = ""
    passport: bool = False
    representatives: tuple[FilingRepresentative, ...] = ()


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


def _person(party: FilingParty, group: str, fields: dict) -> Person:
    choices = fields.get(group, {})
    passport = choices.get("parte.passaporte")
    if passport:
        if (
            party.person_type != "PF"
            or party.tax_id != passport
            or not re.fullmatch(r"[A-Za-z0-9]{3,20}", passport)
            or not fields[group].get("parte.pais_passaporte")
        ):
            raise InputError("parte.passaporte: informe o país emissor e o número do passaporte da PF.")
    elif party.tax_id == NO_TAX_ID:
        no_tax = choices.get("parte.sem_cpf" if party.person_type == "PF" else "parte.sem_cnpj")
        if no_tax is not True and not choices.get("parte.autoridade"):
            raise InputError("Uma parte sem CPF/CNPJ deve ter tipo de seleção informado no pedido.")
    elif party.person_type not in {"PF", "PJ"} or len(digits(party.tax_id)) != (
        11 if party.person_type == "PF" else 14
    ):
        raise InputError("Cada parte do PJe-JT exige CPF ou CNPJ conforme o tipo de pessoa.")
    return Person(
        party.name,
        party.tax_id if passport or party.tax_id == NO_TAX_ID else digits(party.tax_id),
        party.address,
        party.person_type == "PF",
        group,
        {"active": "ATIVO", "passive": "PASSIVO", "other": "OUTROS"}[party.pole],
        party.role,
        bool(passport),
        party.representatives,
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


def plan_from_spec(spec: FilingSpec) -> KzPlan:
    """The plan of an initial filing for a PJe-JT portal; anything this flow does not cover is ``InputError``."""
    if not isinstance(spec, InitialFilingDraft):
        raise InputError("O fluxo do PJe-JT só prepara petições iniciais.")
    if spec.portal not in PORTALS:
        raise InputError("Informe um portal PJe-JT de 1º grau com catálogo de autuação.")
    routing = thaw_json(spec.routing)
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
    actives = [party for party in spec.parties if party.pole == "active"]
    passives = [party for party in spec.parties if party.pole == "passive"]
    if not actives or not passives:
        raise InputError("O fluxo do PJe-JT espera uma parte ativa e uma passiva.")
    author, defendant = actives[0], passives[0]
    if "camposKz" not in routing:
        if len(spec.parties) != 2 or author.person_type != "PF" or defendant.person_type != "PJ":
            raise InputError("O payload original exige um autor com CPF e um réu com CNPJ.")
        if len(author.representatives) > 1 or defendant.representatives or defendant.address is not None:
            raise InputError("Use o pedido por catálogo para outros representantes ou endereço do polo passivo.")
    if author.address and tax_id_problem("cep", author.address.cep):
        raise InputError("parte.endereco.cep: informe um CEP de 8 dígitos.")
    for party in spec.parties:
        ids = [digits(rep.cpf) for rep in party.representatives]
        if any(len(cpf) != 11 for cpf in ids) or len(set(ids)) != len(ids):
            raise InputError("representante.cpf: informe CPFs distintos de 11 dígitos por parte.")
    attributes = spec.attributes
    if attributes.secrecy_level not in (0, 1):
        raise InputError("processo.segredo_justica: use público ou segredo de justiça.")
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
        author=_person(author, "ativo", routing.get("camposKz", {})),
        defendant=_person(defendant, "passivo", routing.get("camposKz", {})),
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
        register_author=routing.get("autorJaCadastrado") is not True,
        fields=routing.get("camposKz", {}),
        confidential=routing.get("documentosSigilosos", {}),
        other_parties=tuple(
            _person(party, f"parte-{index:02d}", routing.get("camposKz", {}))
            for index, party in enumerate(
                (item for item in spec.parties if item is not author and item is not defendant), 1
            )
        ),
        html=routing.get("minutaHtml") is True,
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
    if not isinstance(portal := payload.get("portal"), str) or portal not in PORTALS:
        raise InputError("Informe um portal PJe-JT de 1º grau com catálogo de autuação.")
    author, defendant = payload.get("autor"), payload.get("reu")
    if "camposKz" not in payload:
        if not isinstance(author, dict) or len(digits(author.get("cpf"))) != 11:
            raise InputError("autor.cpf (11 dígitos) é obrigatório.")
        if not isinstance(defendant, dict) or len(digits(defendant.get("cnpj"))) != 14:
            raise InputError("reu.cnpj (14 dígitos) é obrigatório.")
    extras = payload.get("outrasPartes", [])
    if not isinstance(extras, list):
        raise InputError("outrasPartes deve ser uma lista de partes.")
    for item in (author, defendant, *extras):
        if (
            not isinstance(item, dict)
            or len(keys := [key for key in ("cpf", "cnpj", "passaporte", "semDocumento") if item.get(key)]) != 1
        ):
            raise InputError("Informe CPF, CNPJ, passaporte ou um fluxo de seleção sem documento.")
        key = keys[0]
        if key == "semDocumento" and (item[key] not in {"PF", "PJ"} or "camposKz" not in payload):
            raise InputError("Indique o tipo de pessoa e o fluxo do cadastro sem documento.")
        if key == "passaporte" and not re.fullmatch(r"[A-Za-z0-9]{3,20}", _text(item[key], "parte.passaporte")):
            raise InputError("parte.passaporte: use de 3 a 20 letras ou dígitos.")
        if key in {"cpf", "cnpj"} and tax_id_problem(key, item[key]):
            raise InputError(f"parte.{key}: documento inválido.")
        _text(item.get("nome"), "parte.nome")
    if any(item.get("polo") not in {"ativo", "passivo", "outros"} for item in extras):
        raise InputError("parte.polo: polo inválido.")
    claim_cents(payload.get("valorCausa"))
    for key in ("justicaGratuita", "juizoDigital", "tutelaLiminar", "segredoJustica"):
        if key in payload and not isinstance(payload[key], bool):
            raise InputError(f"{key} deve ser true ou false.")
    documents = payload.get("documentos")
    if not isinstance(documents, dict) or not isinstance(documents.get("principal"), dict):
        raise InputError("documentos.principal é obrigatório.")
    original = documents["principal"]
    if original.get("textoEditor") is not None:
        _text(original.get("textoEditor"), "documento.texto_editor")
        if original.get("arquivo"):
            raise InputError("documento.texto_editor: use Editor HTML sem arquivo PDF.")
    else:
        _text(original.get("arquivo"), "documentos.principal.arquivo")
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
    if any(
        "sigiloso" in item and type(item["sigiloso"]) is not bool for item in (documents["principal"], *attachments)
    ):
        raise InputError("documento.sigiloso: deve ser true ou false.")
    check_fields(payload.get("camposKz", {}))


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
            belongs = field_id.startswith(prefix) or (group == "processo" and field_id == "parte.atividade_economica")
            if not belongs or field_id not in (BINDINGS.keys() | {REGISTRATION_REASON}):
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


def spec_from_payload(
    payload: dict,
    base: Path,
    store: Callable[[Path], ArtifactRef],
    *,
    tenant: str,
    user: str = "local",
    store_html: Callable[[str], ArtifactRef] | None = None,
) -> InitialFilingDraft:
    """The core's ``InitialFilingDraft`` of a payload; each PDF is stored once (``store``) and pinned by its bytes."""
    check_payload(payload)

    def stored(item: dict) -> ArtifactRef:
        if inline := item.get("textoEditor"):
            if store_html is None:
                raise InputError("A execução não disponibiliza armazenamento para o editor HTML.")
            return store_html(inline)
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
        **({"minutaHtml": True} if main.get("textoEditor") else {}),
        **({"camposKz": payload["camposKz"]} if "camposKz" in payload else {}),
        **(
            {
                "documentosSigilosos": {
                    f"doc-{index:02d}": item["sigiloso"]
                    for index, item in enumerate((main, *documents.get("anexos", [])), 1)
                    if "sigiloso" in item
                }
            }
            if any("sigiloso" in item for item in (main, *documents.get("anexos", [])))
            else {}
        ),
        **{
            key: payload[key]
            for key in ("assuntoNomes", "assuntoBuscas", "papelAtivo", "papelPassivo", "autorJaCadastrado")
            if key in payload
        },
    }
    try:

        def party(item: dict, pole: Any, role: str) -> FilingParty:
            natural = not item.get("cnpj") and item.get("semDocumento") != "PJ"
            tax_id = item.get("passaporte") or digits(item.get("cpf") or item.get("cnpj")) or NO_TAX_ID
            return FilingParty(
                pole=pole,
                role=item.get("papel") or role,
                person_type="PF" if natural else "PJ",
                name=item["nome"].strip(),
                tax_id=tax_id,
                address=FilingAddress.model_validate(item["endereco"]) if item.get("endereco") is not None else None,
                representatives=tuple(
                    FilingRepresentative.model_validate(rep) for rep in item.get("representantes", ())
                ),
            )

        poles = {"ativo": "active", "passivo": "passive", "outros": "other"}
        return InitialFilingDraft(
            tenant=tenant,
            user=user,
            portal=payload["portal"],
            court=portals.pje(payload["portal"]).tribunal,
            parties=(
                party(payload["autor"], "active", "RECLAMANTE"),
                party(payload["reu"], "passive", "RECLAMADO"),
                *(party(item, poles[item["polo"]], "PARTE") for item in payload.get("outrasPartes", ())),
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
