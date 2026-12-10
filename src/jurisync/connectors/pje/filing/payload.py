"""A local run's ``payload.json``: validation before any network call, and its ``DraftPlan``.

The payload keeps its historical shape (see ``docs/connectors/pje-trf5-filing.md``). Its documents are local PDF paths:
``plan_from_payload`` stores each one once in the run's artifact store (``core.artifacts``) and the plan carries the
resulting ``ArtifactRef``, so the bytes checked here are the bytes uploaded.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.filing.catalog import (
    AUTHORITY_OCCURRENCE,
    FIELDS,
    PARTY_LISTS,
    PARTY_SCALARS,
    PERSON_ENTRY,
    build_catalog,
)
from jurisync.connectors.pje.filing.names import same_description
from jurisync.connectors.pje.filing.plan import (
    Address,
    Attorney,
    Author,
    Characteristics,
    Classification,
    DocumentSpec,
    DraftPlan,
    PublicBody,
    RepresentedParty,
    Subject,
    cep_text,
    digits,
    normalized_role,
)
from jurisync.connectors.pje.filing.profiles import PjeFilingProfile, profile_for
from jurisync.connectors.pje.filing.transport import has_draft_flow
from jurisync.core.errors import InputError, NotSupported
from jurisync.core.filing import ArtifactRef
from jurisync.core.filing.request import value_problem

# The simple process fields a payload may set (``characteristics.flags``).
FLAG_FIELDS = frozenset(item.id for item in FIELDS if item.scope == "processo" and item.flat is not None)


def address_cep(address: Any) -> str:
    if not isinstance(address, dict):
        raise ValueError("author.address must be an object")
    raw = str(address.get("cep", "")).strip()
    if not re.fullmatch(r"\d{5}-?\d{3}", raw):
        raise ValueError("author.address.cep must have 8 digits")
    return cep_text(raw)


def payload_subjects(payload: dict) -> list[dict]:
    if "subject" in payload and "subjects" in payload:
        raise ValueError("Use subject or subjects, not both")
    subjects = payload.get("subjects", [payload["subject"]] if "subject" in payload else [])
    if not isinstance(subjects, list) or not subjects:
        raise ValueError("subjects must be a nonempty list")
    codes = []
    for index, subject in enumerate(subjects):
        if not isinstance(subject, dict):
            raise ValueError(f"subjects[{index}] must be an object")
        for field in ("search", "code", "name"):
            if not isinstance(subject.get(field), str) or not subject[field].strip():
                raise ValueError(f"subjects[{index}].{field} is required")
        codes.append(subject["code"])
    if len(codes) != len(set(codes)):
        raise ValueError("subjects must have unique codes")
    return subjects


def validate_characteristics(characteristics: Any) -> str:
    if not isinstance(characteristics, dict):
        raise ValueError("characteristics must be an object")
    claim_value = characteristics.get("claimValue")
    if not isinstance(claim_value, str) or not re.fullmatch(r"\d+(?:\.\d{3})*,\d{2}", claim_value):
        raise ValueError("claimValue must use Brazilian currency format, e.g. 1.000,00")
    for key in ("legalAid", "injunction"):
        if not isinstance(characteristics.get(key), bool):
            raise ValueError(f"{key} must be a boolean")
    priority = characteristics.get("priority")
    if (
        priority is not None
        and priority is not False
        and (not isinstance(priority, str) or not priority.strip() or re.fullmatch(r"N[ÃA]O", priority.strip(), re.I))
    ):
        raise ValueError("priority must be a PJe option label or false to omit it")
    if "priorities" in characteristics:
        priorities = characteristics["priorities"]
        if (
            priority
            or not isinstance(priorities, list)
            or not all(isinstance(label, str) and label.strip() for label in priorities)
        ):
            raise ValueError("Use priorities for a list of PJe option labels, without priority")
    flags = characteristics.get("flags", {})
    if not isinstance(flags, dict) or not all(
        isinstance(value, bool) or (isinstance(value, str) and value.strip()) for value in flags.values()
    ):
        raise ValueError("characteristics.flags must map simple field ids to a boolean or an option label")
    for field_id in flags:
        if field_id not in FLAG_FIELDS:
            raise ValueError(f"characteristics.flags: {field_id} is not a simple field of the PJe draft")
    return claim_value


def classification_of(payload: dict) -> Classification:
    return _classification(payload)


def payload_portal(payload: dict) -> str:
    """The payload's portal: a JSF PJe portal with a filing profile (``profiles``), checked before any request. A
    portal without a profile is ``InputError`` (a ``ValueError``), never run with another portal's values."""
    key = payload.get("portal")
    if not isinstance(key, str):
        raise ValueError("payload.portal is required")
    try:
        portal = portals.pje(key)
    except (KeyError, ValueError):
        raise ValueError("payload.portal is not a PJe portal") from None
    if not has_draft_flow(portal):
        raise ValueError("payload.portal has no PJe draft flow")
    try:
        profile_for(key)
    except NotSupported as error:
        raise InputError(f"O preparo de rascunhos exige um perfil de protocolo. {error}") from None
    return key


def payload_profile(payload: dict) -> PjeFilingProfile:
    return profile_for(payload_portal(payload))


EDITOR_FORMAT = "Editor de texto"


def local_documents(payload: dict) -> list[dict]:
    """The payload's documents, main first, with their defaults filled in."""
    documents = payload.get("documents")
    if documents is None:
        return []
    if not isinstance(documents, dict) or not isinstance(documents.get("main"), dict):
        raise ValueError("documents.main is required")
    main = documents["main"]
    items = [
        {
            "role": "main",
            "path": main.get("path", ""),
            "type": main.get("type", "Petição inicial"),
            "description": main.get("description", "Petição inicial"),
            "number": main.get("number", ""),
            "editor": main.get("editor", ""),
            "confidential": main.get("confidential"),
        }
    ]
    for item in documents.get("supporting", []):
        if not isinstance(item, dict) or not item.get("type"):
            raise ValueError("each supporting document needs a path and a type")
        path = Path(item.get("path", "")).expanduser()
        items.append(
            {
                "role": "supporting",
                "path": item.get("path", ""),
                "type": item["type"],
                # The file name only when no description is given; a given one is checked as it is (never replaced).
                "description": item.get("description", path.stem),
                "number": item.get("number", ""),
                "editor": item.get("editor", ""),
                "confidential": item.get("confidential"),
            }
        )
    return items


def validate_fill_payload(payload: dict, *, files: bool = True) -> None:
    """Check the payload before any request, under its portal's profile (document limit, description rule);
    ``files`` False skips the local PDFs (a read that does not open them)."""
    profile = payload_profile(payload)
    payload_subjects(payload)
    author = payload.get("author") or {}
    poles = Counter(person.pole for person in _people(payload, author))
    poles["passivo"] += bool(payload.get("passive"))
    poles.update(body.get("pole", "outros") for body in payload.get("otherParticipants") or ())
    for representative in _attorneys(payload):
        if not representative.targets and poles[representative.pole] > 1:
            raise InputError("representante.tipo: identifique a parte representada quando o polo tem várias partes.")
    if "characteristics" in payload:
        validate_characteristics(payload["characteristics"])
    for item in local_documents(payload):
        description = item["description"]
        editor, confidential = item["editor"], item["confidential"]
        if confidential is not None and type(confidential) is not bool:
            raise InputError("documento.sigiloso: informe true ou false.")
        if not isinstance(description, str) or not description.strip():
            raise InputError("A descrição de cada documento precisa ser um texto não vazio.")
        if editor != "":
            if (
                not isinstance(editor, str)
                or not editor.strip()
                or item["role"] != "main"
                or item["path"]
                or len(editor.encode()) > profile.max_document_bytes
            ):
                raise InputError("documento.texto_editor: informe o texto da petição principal sem arquivo PDF.")
            continue
        # TRF5 stores the file name without .pdf as the description, whatever the row sends (live run, 12/2026).
        if (
            item["role"] == "supporting"
            and profile.supporting_description_mode == "filename_stem"
            and not same_description(description, Path(str(item["path"])).name)
        ):
            raise ValueError("A supporting document's description must be its file name without .pdf")
        if not files:
            continue
        source = Path(item["path"]).expanduser()
        if (
            source.suffix.lower() != ".pdf"
            or not source.is_file()
            or source.stat().st_size > profile.max_document_bytes
        ):
            raise ValueError(f"Each document must be an existing PDF of at most {profile.size_text}")


def _classification(payload: dict) -> Classification:
    found = payload.get("classification")
    if not isinstance(found, dict):
        raise ValueError("classification is required")
    fields = {key: found.get(key) for key in ("area", "jurisdiction", "judicialClass")}
    if (reference := found.get("referenceProcess")) is not None:
        if payload_profile(payload).reference_control is None:
            raise InputError("processo.processo_referencia: este portal não atende o campo.")
        fields["referenceProcess"] = reference
    return Classification.model_validate(fields, strict=False)


def _people(payload: dict, author: dict) -> tuple[Author, ...]:
    portal = payload["portal"]
    return (
        _person({**author, "cpf": payload.get("authorCpf"), "cnpj": payload.get("authorCnpj")}, portal),
        *(_person(item, portal) for item in payload.get("people", ())),
    )


def _person(item: dict, portal: str) -> Author:
    cpf, cnpj = item.get("cpf"), item.get("cnpj")
    catalog = build_catalog(portal)
    entry = item.get("entry", {})
    if not isinstance(entry, dict) or set(entry) - PERSON_ENTRY.keys():
        raise ValueError("parte.tipo_pessoa: controles de identificação inválidos")
    for field_id, value in entry.items():
        field = catalog.field(field_id)
        if field is None or field.status != "preenche" or value_problem(field, value):
            raise InputError(f"{field_id}: valor ou campo incompatível com o catálogo.")
    person_kind = item.get("personKind", "F" if cpf else "J")
    if person_kind not in ("F", "J", "A"):
        raise InputError("parte.tipo_pessoa: tipo inválido.")
    authority = entry.get("parte.autoridade")
    occurrence = None
    if isinstance(authority, dict):
        occurrence = authority.get("ocorrencia")
        if (
            set(authority) != {"nome", "ocorrencia"}
            or not isinstance(occurrence, str)
            or not re.fullmatch(r"[1-9]\d?", occurrence)
        ):
            raise InputError('parte.autoridade: informe o nome da lista e a ocorrência a partir de "1".')
        entry = {**entry, "parte.autoridade": authority["nome"]}
    tax_id = _entry_identity(person_kind, entry, cpf, cnpj)
    name = item.get("name")
    pole = item.get("pole", "ativo")
    role = item.get("role", "AUTOR")
    if not isinstance(name, str) or not name.strip() or not isinstance(role, str) or not role.strip():
        raise ValueError("Informe o nome e o papel da parte")
    displayed_name = (
        entry.get("parte.autoridade") or entry.get("parte.alcunha") or entry.get("parte.nome_documento_alternativo")
    )
    if displayed_name and normalized_role(displayed_name) != normalized_role(name):
        raise InputError("parte.nome: informe o mesmo nome do campo de identificação.")
    if pole not in ("ativo", "passivo", "outros"):
        raise ValueError("Informe um polo válido para a parte")
    address = item.get("address")
    plan_address = None
    if address is not None:
        cep = address_cep(address)
        numero, complemento = address.get("numero", ""), address.get("complemento")
        if not isinstance(numero, str) or (complemento is not None and not isinstance(complemento, str)):
            raise ValueError("O número e o complemento do endereço devem ser textos")
        bairro, logradouro, correspondencia = (address.get(key) for key in ("bairro", "logradouro", "correspondencia"))
        uf, cidade = address.get("uf"), address.get("cidade")
        if any(value is not None and not isinstance(value, str) for value in (bairro, logradouro, uf, cidade)) or (
            correspondencia is not None and type(correspondencia) is not bool
        ):
            raise ValueError("O bairro e o logradouro devem ser textos e correspondencia deve ser booleano")
        plan_address = Address(cep, numero.strip(), complemento, bairro, logradouro, correspondencia, uf, cidade)
    fields = item.get("fields", {})
    lists = item.get("lists", {})
    if not isinstance(fields, dict) or not isinstance(lists, dict):
        raise ValueError("Campos e listas da parte devem ser objetos")
    if address is not None and fields.get("parte.endereco_desconhecido") is True:
        raise InputError("parte.endereco_desconhecido: já foi informado um endereço para esta parte.")
    if "parte.endereco_desconhecido" in fields and person_kind not in ("A", "J"):
        raise InputError("parte.endereco_desconhecido: use com autoridade ou pessoa jurídica.")
    for field_id, value in fields.items():
        binding = PARTY_SCALARS.get(field_id)
        if binding is None or binding[0].person_type not in ("", {"F": "PF", "J": "PJ"}.get(person_kind)):
            raise ValueError(f"{field_id}: campo incompatível com a parte")
        found = catalog.field(field_id)
        if found is None or found.status != "preenche" or value_problem(found, value):
            raise ValueError(f"{field_id}: valor ou campo incompatível com o catálogo")
    for key, rows in lists.items():
        group = PARTY_LISTS.get(key)
        if (
            group is None
            or person_kind == "A"
            or (person_kind == "J" and group[1] is None)
            or not isinstance(rows, list)
        ):
            raise ValueError(f"parte.{key}: lista incompatível com a parte")
        required = set(group[0].columns) - {"", "ativo"}
        for row in rows:
            if not isinstance(row, dict) or not required <= set(row) or not set(row) <= set(group[2]):
                raise ValueError(f"parte.{key}: informe os campos que identificam cada item na grade")
            for field, value in row.items():
                found = catalog.field(f"parte.{key}.{field}")
                if found is None or found.status != "preenche" or value_problem(found, value):
                    raise ValueError(f"parte.{key}.{field}: valor ou campo incompatível com o catálogo")
    identification = tuple((key, entry[key]) for key in PERSON_ENTRY if key in entry)
    if occurrence is not None:
        identification += ((AUTHORITY_OCCURRENCE, occurrence),)
    return Author(
        name,
        tax_id,
        plan_address,
        role,
        pole,
        tuple(sorted(fields.items())),
        tuple((key, tuple(rows)) for key, rows in sorted(lists.items())),
        person_kind if entry else "",
        identification,
    )


def _entry_identity(kind: str, entry: dict[str, Any], cpf: Any, cnpj: Any) -> str:
    unassigned = entry.get("parte.nao_individualizada") is True
    foreign = entry.get("parte.brasileiro") is False
    if kind == "A" or unassigned or foreign:
        if cpf or cnpj:
            raise InputError("parte.tipo_pessoa: não informe CPF ou CNPJ neste fluxo de identificação.")
        if kind == "A":
            allowed = {"parte.autoridade"}
            required = allowed
        elif unassigned:
            alternate = entry.get("parte.tem_documento_alternativo")
            required = {"parte.nao_individualizada", "parte.tem_documento_alternativo"}
            if alternate is True:
                required |= {
                    "parte.tipo_documento_alternativo",
                    "parte.numero_documento_alternativo",
                    "parte.nome_documento_alternativo",
                }
                allowed = set(PERSON_ENTRY) - {
                    "parte.brasileiro",
                    "parte.passaporte",
                    "parte.pais_passaporte",
                    "parte.alcunha",
                    "parte.autoridade",
                }
            else:
                required.add("parte.alcunha")
                allowed = required
        elif kind == "F":
            required = {"parte.brasileiro", "parte.passaporte", "parte.pais_passaporte"}
            allowed = required | {"parte.nao_individualizada"}
        else:
            raise InputError("parte.brasileiro: identificação por passaporte exige pessoa física.")
        for field_id in sorted(required - entry.keys()):
            raise InputError(f"{field_id}: obrigatório neste fluxo de identificação.")
        for field_id in sorted(entry.keys() - allowed):
            raise InputError(f"{field_id}: incompatível com o fluxo de identificação.")
        if kind == "A" and not isinstance(entry["parte.autoridade"], str):
            raise InputError("parte.autoridade: informe o nome completo exibido na busca.")
        return str(entry.get("parte.passaporte") or entry.get("parte.numero_documento_alternativo") or "")
    if entry.keys() - {"parte.nao_individualizada", *(("parte.brasileiro",) if kind == "F" else ())}:
        raise InputError("parte.tipo_pessoa: controles incompatíveis com a identificação por CPF ou CNPJ.")
    tax_id = cpf if kind == "F" else cnpj
    if (cpf and cnpj) or not isinstance(tax_id, str) or len(digits(tax_id)) != (11 if kind == "F" else 14):
        raise ValueError("CPF deve ter 11 dígitos e CNPJ deve ter 14 dígitos")
    return digits(tax_id)


def _attorneys(payload: dict) -> tuple[Attorney, ...]:
    if "attorney" in payload and "attorneys" in payload:
        raise ValueError("Use attorney or attorneys, not both")
    attorneys: dict[tuple[str, str, str], Attorney] = {}
    catalog = build_catalog(payload_portal(payload))
    for item in payload.get("attorneys", [payload["attorney"]] if payload.get("attorney") else []):
        name, cpf = (item.get(key) for key in ("name", "cpf"))
        oab, state = item.get("oabNumber", ""), item.get("oabState", "")
        pole = item.get("pole", "ativo")
        kind, social = item.get("kind", "ADVOGADO"), item.get("socialName")
        if (
            not all(isinstance(value, str) and value.strip() for value in (name, cpf, kind))
            or len(digits(cpf)) != 11
            or pole not in ("ativo", "passivo", "outros")
            or (social is not None and type(social) is not bool)
        ):
            raise ValueError("Informe o nome, CPF, tipo e polo do representante")
        field = catalog.field("representante.tipo")
        if field is not None and value_problem(field, kind):
            raise ValueError("representante.tipo: opção incompatível com o catálogo")
        source = item.get("sourceProcess", "")
        if (
            not isinstance(source, str)
            or source
            and (len(digits(source)) != 20 or normalized_role(kind) != "advogado" or social is not None)
        ):
            raise InputError("representante.aproveitar_de_processo: informe o número CNJ de origem para ADVOGADO.")
        lookup = Attorney(
            name, digits(cpf), "", "", pole, kind.upper(), social_name=social, source_process=digits(source)
        )
        if lookup.uses_oab:
            if not isinstance(oab, str) or not digits(oab) or not isinstance(state, str) or not state.strip():
                raise ValueError("Informe o número e a UF da OAB do advogado")
            lookup = replace(lookup, oab_number=digits(oab), oab_state=state.upper())
        elif oab or state or social is not None:
            raise ValueError("OAB e o seletor de nome social do advogado exigem representação por advogado")
        target = item.get("target")
        targets: tuple[RepresentedParty, ...] = ()
        if target is not None:
            if not isinstance(target, dict) or not all(
                isinstance(target.get(k), str) and target[k].strip() for k in ("name", "role", "taxId")
            ):
                raise ValueError("Informe a parte representada com nome, papel e documento")
            targets = (RepresentedParty(target["name"], target["role"], digits(target["taxId"])),)
        if source and not targets:
            raise InputError("representante.aproveitar_de_processo: informe a parte representada.")
        link = (pole, lookup.cpf, normalized_role(kind))
        previous = attorneys.get(link)
        if previous is not None:
            if (
                replace(previous, targets=()) != lookup
                or not targets
                or previous.targets == ()
                or targets[0] in previous.targets
            ):
                raise ValueError(
                    "O CPF do advogado aparece duas vezes no mesmo polo e vínculo ou a identificação diverge"
                )
            targets = (*previous.targets, *targets)
        attorneys[link] = replace(lookup, targets=targets)
    return tuple(attorneys.values())


def plan_from_payload(
    payload: dict,
    *,
    tenant: str,
    store: Callable[[Path], ArtifactRef] | None = None,
    pinned: list[ArtifactRef] | None = None,
) -> DraftPlan:
    """The plan of a local payload. ``store`` keeps each document once and returns its reference; ``pinned`` gives
    the references a run already pinned instead (no file is opened)."""
    validate_fill_payload(payload, files=pinned is None)
    author, *people = _people(payload, payload["author"])
    bodies = []
    for body, role in [(payload["passive"], None)] if payload.get("passive") else []:
        bodies.append(PublicBody(body["name"], digits(body["cnpj"]), body["search"], role, body.get("role", "RÉU")))
    for body in payload.get("otherParticipants") or []:
        pole = body.get("pole", "outros")
        bodies.append(
            PublicBody(
                body["name"],
                digits(body["cnpj"]),
                body["search"],
                body["role"] if pole == "outros" else None,
                body.get("role", "RÉU"),
            )
        )
    characteristics = None
    if "characteristics" in payload:
        found = payload["characteristics"]
        priority = found.get("priority")
        characteristics = Characteristics(
            validate_characteristics(found),
            found["legalAid"],
            found["injunction"],
            tuple(dict.fromkeys(label.strip() for label in found.get("priorities", [])))
            or ((priority.strip(),) if isinstance(priority, str) else ()),
            tuple(sorted((found.get("flags") or {}).items())),
        )
    documents = None
    items = local_documents(payload)
    file_count = sum(not item["editor"] for item in items)
    if items and pinned is not None:
        if len(pinned) != file_count:
            raise ValueError("The payload's documents are not the ones the run pinned")
        refs = iter(pinned)
        store = lambda path: next(refs)  # noqa: E731 - the pinned references, in the payload's order
    if items:
        if file_count and store is None:
            raise ValueError("A document store is required for a payload with documents")
        documents = tuple(
            DocumentSpec(
                item["role"],
                item["type"],
                item["description"],
                str(item["number"] or ""),
                store(Path(item["path"]).expanduser()) if store is not None and not item["editor"] else None,
                item["editor"],
                item["confidential"],
            )
            for item in items
        )
    return DraftPlan(
        portal=payload_portal(payload),
        classification=_classification(payload),
        subjects=tuple(
            Subject.model_validate({key: subject[key] for key in ("search", "code", "name")}, strict=False)
            for subject in payload_subjects(payload)
        ),
        author=author,
        attorneys=_attorneys(payload),
        bodies=tuple(bodies),
        characteristics=characteristics,
        documents=documents,
        tenant=tenant,
        people=tuple(people),
    )
