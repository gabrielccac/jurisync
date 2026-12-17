"""Projeta o pedido do catálogo nos tipos usados pelas etapas JSF do PJe."""

import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.catalog import (
    AUTHORITY_OCCURRENCE,
    FIELDS,
    PARTY_LISTS,
    PARTY_SCALARS,
    PERSON_ENTRY,
    PERSON_TYPES,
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
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef
from jurisync.core.filing.catalog import PortalCatalog
from jurisync.core.filing.request import (
    DEFAULT_OPTION_AGE_DAYS,
    ROLE_FIELDS,
    FilingRequest,
    Party,
    check_request,
    label_matches,
    option_of,
    parse_request,
)

FLAG_FIELDS = frozenset(item.id for item in FIELDS if item.scope == "processo" and item.flat is not None)
EDITOR_FORMAT = "Editor de texto"


def catalog_of(portal: str) -> PortalCatalog:
    try:
        return build_catalog(portal)
    except KeyError:
        raise InputError(f"O portal {portal} não tem catálogo de protocolo no PJe.") from None


def _take(fields: dict[str, Any], key: str) -> Any:
    value = fields.pop(key, None)
    return None if value in ("", None) else value


def _leftovers(fields: dict[str, Any], prefix: str, where: str) -> None:
    for key, value in fields.items():
        if value not in (None, "", [], {}):
            raise InputError(
                f"{prefix}{key}: o motor atual do PJe não preenche este campo ({where}); retire-o do pedido"
            )


def _text(fields: dict[str, Any], key: str, field_id: str, where: str) -> str:
    value = _take(fields, key)
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{field_id}: obrigatório ({where})")
    return value.strip()


def classification_from_request(processo: dict[str, Any]) -> Classification:
    try:
        return Classification(
            area=_text(dict(processo), "materia", "processo.materia", "processo"),
            jurisdiction=_text(dict(processo), "jurisdicao", "processo.jurisdicao", "processo"),
            judicialClass=_text(dict(processo), "classe", "processo.classe", "processo"),
            referenceProcess=processo.get("processo_referencia") or None,
        )
    except ValueError as error:
        if isinstance(error, InputError):
            raise
        raise InputError("processo: confira matéria, jurisdição, classe e número CNJ de referência.") from None


def _process(
    catalog: PortalCatalog, processo: dict[str, Any]
) -> tuple[Classification, tuple[Subject, ...], Characteristics]:
    classification = classification_from_request(processo)
    fields = {
        key: value
        for key, value in processo.items()
        if key not in {"materia", "jurisdicao", "classe", "processo_referencia"}
    }
    subjects = []
    for item in fields.pop("assuntos", None) or []:
        if not isinstance(item, dict) or set(item) != {"codigo", "busca", "nome"}:
            raise InputError("processo.assuntos: cada assunto precisa de codigo, busca e nome.")
        try:
            subjects.append(Subject(code=item["codigo"], search=item["busca"], name=item["nome"]))
        except ValueError:
            raise InputError("processo.assuntos: informe código numérico, busca e nome.") from None
    if not subjects or len({item.code for item in subjects}) != len(subjects):
        raise InputError("processo.assuntos: informe assuntos com códigos distintos.")
    field = catalog.field("processo.prioridades")
    priorities = tuple(
        dict.fromkeys(
            ((option_of(field, label) if field else None) or label).strip()
            for label in fields.pop("prioridades", None) or []
        )
    )
    if len(priorities) == 1 and normalized_role(priorities[0]) == "nao":
        raise InputError("processo.prioridades: informe uma prioridade do PJe.")
    if fields.get("segredo_justica_motivo") and fields.get("segredo_justica") is not True:
        raise InputError("processo.segredo_justica_motivo: só se aplica com segredo de justiça marcado.")
    flags = []
    for key in sorted(set(fields) & {field_id.removeprefix("processo.") for field_id in FLAG_FIELDS}):
        value = fields.pop(key)
        if value is None:
            continue
        if not isinstance(value, bool) and not (isinstance(value, str) and value.strip()):
            raise InputError(f"processo.{key}: informe um booleano ou o rótulo da opção.")
        flags.append((f"processo.{key}", value))
    characteristics = Characteristics(
        _text(fields, "valor_causa", "processo.valor_causa", "processo"),
        bool(_take(fields, "justica_gratuita")),
        bool(_take(fields, "tutela_liminar")),
        priorities,
        tuple(flags),
    )
    _leftovers(fields, "processo.", "processo")
    return classification, tuple(subjects), characteristics


def _address(data: dict[str, Any], where: str) -> Address:
    fields = dict(data)
    cep = _text(fields, "cep", "parte.endereco.cep", where)
    if not re.fullmatch(r"\d{5}-?\d{3}", cep):
        raise InputError("parte.endereco.cep: informe o CEP com 8 dígitos.")
    address = Address(
        cep_text(cep),
        str(_take(fields, "numero") or "").strip(),
        *(_take(fields, key) for key in ("complemento", "bairro", "logradouro", "correspondencia", "uf", "cidade")),
    )
    _leftovers(fields, "parte.endereco.", where)
    return address


def _person(fields: dict[str, Any], party: Party, where: str, name: str, role: str, kind: str) -> Author:
    entry = {field_id: value for field_id in PERSON_ENTRY if (value := _take(fields, field_id[6:])) is not None}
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
        entry["parte.autoridade"] = authority["nome"]
    tax_id = entry_identity(kind, entry, _take(fields, "cpf"), _take(fields, "cnpj"))
    shown = entry.get("parte.autoridade") or entry.get("parte.alcunha") or entry.get("parte.nome_documento_alternativo")
    if shown and normalized_role(shown) != normalized_role(name):
        raise InputError("parte.nome: informe o mesmo nome do campo de identificação.")
    address = _address(party.endereco, where) if party.endereco is not None else None
    scalars = []
    for field_id, (form, _) in sorted(PARTY_SCALARS.items()):
        value = _take(fields, field_id.removeprefix("parte."))
        if value is None:
            continue
        if form.person_type and form.person_type != {"F": "PF", "J": "PJ"}.get(kind):
            raise InputError(f"{field_id}: não se aplica a este tipo de pessoa ({where})")
        if field_id == "parte.endereco_desconhecido" and (
            kind not in ("A", "J") or (address is not None and value is True)
        ):
            raise InputError(f"{field_id}: use com autoridade ou pessoa jurídica sem endereço informado.")
        scalars.append((field_id, value))
    lists = []
    for key, (binding, company_binding, supported) in sorted(PARTY_LISTS.items()):
        value = fields.pop(key, None)
        if not value:
            continue
        rows = value if isinstance(value, list) else [value]
        required = set(binding.columns) - {"", "ativo"}
        for at, row in enumerate(rows):
            if isinstance(row, dict):
                for column in sorted(required):
                    if not str(row.get(column) or "").strip():
                        raise InputError(f"parte.{key}.{column}: obrigatório em {where}.{key}[{at}].")
        if (
            kind == "A"
            or (kind == "J" and company_binding is None)
            or any(
                not isinstance(row, dict) or not required <= row.keys() or not row.keys() <= set(supported)
                for row in rows
            )
        ):
            raise InputError(f"parte.{key}: informe os campos que identificam cada item na grade.")
        lists.append((key, tuple(rows)))
    _leftovers(fields, "parte.", where)
    identification = tuple(entry.items())
    if occurrence is not None:
        identification += ((AUTHORITY_OCCURRENCE, occurrence),)
    return Author(
        name, tax_id, address, role, party.polo, tuple(scalars), tuple(lists), kind if entry else "", identification
    )


def _representative(data: dict[str, Any], where: str, pole: str, target: RepresentedParty, multiple: bool) -> Attorney:
    fields = dict(data)
    kind = _take(fields, "tipo") or "ADVOGADO"
    if normalized_role(kind) == "advogado":
        kind = "ADVOGADO"
    cpf = digits(_text(fields, "cpf", "representante.cpf", where))
    name = _text(fields, "nome", "representante.nome", where)
    oab, state = "", ""
    if normalized_role(kind).startswith("advogad"):
        oab = digits(_text(fields, "oab_numero", "representante.oab_numero", where))
        state = _text(fields, "oab_uf", "representante.oab_uf", where).upper()
        if not oab:
            raise InputError("representante.oab_numero: informe o número da OAB.")
    social = _take(fields, "nome_social")
    source = _take(fields, "aproveitar_de_processo") or ""
    if source and (
        not isinstance(source, str)
        or len(digits(source)) != 20
        or normalized_role(kind) != "advogado"
        or social is not None
    ):
        raise InputError("representante.aproveitar_de_processo: informe o número CNJ de origem para ADVOGADO.")
    if social is not None and not oab:
        raise InputError("representante.nome_social: use para representação por advogado.")
    _leftovers(fields, "representante.", where)
    targets = ()
    if multiple or kind != "ADVOGADO" or social is not None or source:
        if len(target.tax_id) not in (11, 14):
            raise InputError(f"representante.cpf: a ficha exige CPF ou CNPJ da parte vinculada ({where})")
        targets = (target,)
    return Attorney(name, cpf, oab, state, pole, kind.upper(), targets, social, digits(source))


def _parties(
    catalog: PortalCatalog, parties: list[Party], judicial_class: str
) -> tuple[Author, tuple[Author, ...], tuple[PublicBody, ...], tuple[Attorney, ...]]:
    author = None
    people = []
    first_passive = None
    bodies = []
    attorneys: dict[tuple[str, str, str], Attorney] = {}
    seen = set()
    for index, party in enumerate(parties):
        where = f"partes[{index}]"
        fields = party.fields()
        name = _text(fields, "nome", "parte.nome", where)
        kind = PERSON_TYPES.get(
            normalized_role(_take(fields, "tipo_pessoa") or ("Jurídica" if fields.get("cnpj") else "Física"))
        )
        public = _take(fields, "orgao_publico") is True
        field = catalog.field(ROLE_FIELDS[party.polo])
        role = _take(fields, "papel") or {"ativo": "AUTOR", "passivo": "RÉU"}.get(party.polo)
        if role is None:
            raise InputError(f"{ROLE_FIELDS[party.polo]}: obrigatório ({where})")
        role = ((option_of(field, role) if field is not None else None) or role).strip()
        if (
            catalog.portal == "trf1-1g"
            and kind == "A"
            and not (
                party.polo == "passivo"
                and normalized_role(role) == "impetrado"
                and label_matches(("MANDADO DE SEGURANÇA CÍVEL (120)",), judicial_class)
            )
        ):
            raise InputError("parte.autoridade: no TRF1 1G, use IMPETRADO no polo passivo da classe 120.")
        if public:
            if kind != "J" or party.polo == "ativo" or party.endereco:
                raise InputError("parte.orgao_publico: a associação direta exige polo passivo ou outros.")
            tax_id = digits(_text(fields, "cnpj", "parte.cnpj", where))
            search = _text(fields, "orgao_publico_nome", "parte.orgao_publico_nome", where)
            body = PublicBody(
                name,
                tax_id,
                search,
                role if party.polo == "outros" else None,
                "RÉU" if party.polo == "passivo" and normalized_role(role) == "reu" else role,
            )
            if party.polo == "passivo" and first_passive is None:
                first_passive = body
            else:
                bodies.append(body)
            _leftovers(fields, "parte.", where)
        else:
            if kind is None:
                raise InputError(f"parte.tipo_pessoa: informe um tipo oferecido pelo portal ({where})")
            tax_id = digits(fields.get("cpf") or fields.get("cnpj") or "")
            person = _person(fields, party, where, name, role, kind)
            if party.polo == "ativo" and author is None:
                author = replace(person, role="AUTOR") if normalized_role(role) == "autor" else person
            else:
                people.append(person)
        identity = (party.polo, tax_id or normalized_role(name), normalized_role(role))
        if identity in seen:
            raise InputError(f"parte.polo: parte repetida no mesmo polo e papel ({where})")
        seen.add(identity)
        multiple = sum(other.polo == party.polo for other in parties) > 1
        for representative in party.representantes:
            rep = _representative(representative, where, party.polo, RepresentedParty(name, role, tax_id), multiple)
            if rep.kind in {"REPRESENTANTE", "TUTOR", "CURADOR"} and (
                party.polo != "ativo" or kind != "F" or len(tax_id) != 11
            ):
                raise InputError(
                    f"representante.tipo: a representação legal exige uma parte pessoa física com CPF no polo ativo ({where})."
                )
            key = (rep.pole, rep.cpf, normalized_role(rep.kind))
            if previous := attorneys.get(key):
                if (
                    replace(previous, targets=()) != replace(rep, targets=())
                    or not rep.targets
                    or not previous.targets
                    or rep.targets[0] in previous.targets
                ):
                    raise InputError("representante.cpf: vínculo repetido ou identificação divergente.")
                rep = replace(rep, targets=(*previous.targets, *rep.targets))
            attorneys[key] = rep
    if author is None:
        raise InputError("parte.polo: informe uma parte no polo ativo.")
    ordered = ([first_passive] if first_passive is not None else []) + bodies
    return author, tuple(people), tuple(ordered), tuple(attorneys.values())


def _documents(
    request: FilingRequest,
    profile: PjeFilingProfile,
    base: Path,
    resolve: Callable[[Path], ArtifactRef | None],
) -> tuple[DocumentSpec, ...] | None:
    documents = []
    for document in sorted(request.documentos, key=lambda doc: not doc.principal):
        fields = document.fields()
        path = Path(document.arquivo).expanduser()
        role = "main" if document.principal else "supporting"
        kind = _take(fields, "tipo")
        if kind is None and not document.principal:
            raise InputError("documento.tipo: obrigatório para anexos.")
        description = fields.pop("descricao", "Petição inicial" if document.principal else path.stem)
        if not isinstance(description, str) or not description.strip():
            raise InputError("documento.descricao: informe um texto não vazio.")
        number = str(_take(fields, "numero") or "")
        layout = _take(fields, "formato_principal")
        editor = _take(fields, "texto_editor")
        if layout is not None and not document.principal:
            raise InputError("documento.formato_principal: aplica-se só à petição principal.")
        if layout is not None and normalized_role(layout) == normalized_role(EDITOR_FORMAT):
            if (
                not isinstance(editor, str)
                or not editor.strip()
                or document.arquivo
                or len(editor.encode()) > profile.max_document_bytes
            ):
                raise InputError("documento.texto_editor: informe o texto da petição principal sem arquivo PDF.")
        elif editor is not None:
            raise InputError(f"documento.texto_editor: escolha {EDITOR_FORMAT} na petição principal.")
        confidential = _take(fields, "sigiloso")
        _leftovers(fields, "documento.", "documento")
        if (
            not document.principal
            and profile.supporting_description_mode == "filename_stem"
            and not same_description(description, path.name)
        ):
            raise InputError("documento.descricao: a descrição do anexo deve ser o nome do arquivo sem .pdf.")
        artifact = resolve((base / path).resolve()) if editor is None else None
        if artifact is not None and artifact.size_bytes > profile.max_document_bytes:
            raise InputError(f"Cada PDF do PJe pode ter até {profile.size_text}.")
        documents.append(
            DocumentSpec(role, kind or "Petição inicial", description, number, artifact, editor or "", confidential)
        )
    return tuple(documents) or None


def plan_from_request(
    data: Any,
    base: Path = Path("."),
    *,
    tenant: str = "",
    resolve: Callable[[Path], ArtifactRef | None] | None = None,
    warnings: list[str] | None = None,
    max_option_age_days: int = DEFAULT_OPTION_AGE_DAYS,
    catalog: PortalCatalog | None = None,
    profile: PjeFilingProfile | None = None,
) -> DraftPlan:
    """Valida sem abrir PDFs quando o chamador não fornece o resolvedor de anexos."""
    portal = data.get("portal") if isinstance(data, dict) else getattr(data, "portal", None)
    if not isinstance(portal, str) or not portal:
        raise InputError("portal: informe o portal do pedido (por exemplo, trf5-1g).")
    catalog = catalog if catalog is not None else catalog_of(portal)
    if problems := check_request(
        catalog,
        data,
        warnings=warnings,
        max_option_age_days=max_option_age_days,
        advisory_options={"processo.prioridades", "documento.tipo"},
    ):
        raise InputError(" | ".join(problems))
    request = parse_request(data)
    classification, subjects, characteristics = _process(catalog, request.processo)
    profile = profile or profile_for(portal)
    if profile.requires_reference(classification.judicial_class) and classification.reference_process is None:
        raise InputError("processo.processo_referencia: informe o CNJ do processo de origem para esta classe.")
    author, people, bodies, attorneys = _parties(catalog, request.partes, classification.judicial_class)
    documents = _documents(request, profile, base, resolve or (lambda path: None))
    plan = DraftPlan(
        portal, classification, subjects, author, attorneys, bodies, characteristics, documents, tenant, people=people
    )
    if portal == "tjmg-pje-1g":
        plan.check_tjmg()
    return plan


def entry_identity(kind: str, entry: dict[str, Any], cpf: Any, cnpj: Any) -> str:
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
        field = "cpf" if kind == "F" else "cnpj"
        count = 11 if kind == "F" else 14
        raise InputError(f"parte.{field}: informe o documento com {count} dígitos.")
    return digits(tax_id)
