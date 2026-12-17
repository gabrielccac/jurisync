"""Projeta o pedido do catálogo diretamente no plano do PJe-JT."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.kz_filing.catalog import DEFAULT_PORTAL, build_catalog
from jurisync.connectors.pje.kz_filing.paths import (
    ADDRESS,
    AUTHORITY,
    BINDINGS,
    DISABILITIES,
    DISABILITY_OPTIONS,
    IDENTIFICATION,
    INITIAL,
    OTHER_NAME,
    PARTY,
    PASSPORT,
    PF,
    PRIORITY,
    PROCESS,
    PUBLIC_PERSON,
    REGISTRATION,
    REGISTRATION_REASON,
    values,
)
from jurisync.connectors.pje.kz_filing.plan import (
    MAIN_TYPE,
    NO_TAX_ID,
    Document,
    KzPlan,
    Person,
    Representative,
    check_fields,
    claim_cents,
    digits,
)
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef
from jurisync.core.filing.models import canonical_json
from jurisync.core.filing.request import FilingRequest, Party, check_request, folded, parse_request

PROCESS_NUMBER = re.compile(r"[0-9]{7}-[0-9]{2}\.[0-9]{4}\.[0-9]\.[0-9]{2}\.[0-9]{4}")


def _extra_party(party: Party, *, natural: bool, disability: bool = False) -> dict[str, Any]:
    fields = {**party.fields(), "endereco": party.endereco or {}}
    wanted = values(
        fields,
        "parte.",
        (PF, ADDRESS, IDENTIFICATION, OTHER_NAME, PARTY, PASSPORT, PUBLIC_PERSON, AUTHORITY, REGISTRATION),
    )
    if not natural and (pf_only := values(fields, "parte.", (PF, PASSPORT))):
        raise InputError(f"{', '.join(pf_only)}: aplica-se a pessoa física.")
    public = values(fields, "parte.", (PUBLIC_PERSON,))
    if public and (natural or len(public) != 2):
        raise InputError("parte.tipo_entidade e parte.esfera_governamental: informe os dois campos para uma PJ.")
    if wanted.get("parte.endereco.desconhecido") and values(fields, "parte.", (ADDRESS,)):
        raise InputError("parte.endereco.desconhecido: escolha endereço desconhecido ou informe o endereço.")
    identification = values(fields, "parte.", (IDENTIFICATION,))
    if identification and not {"parte.documento_identificacao.tipo", "parte.documento_identificacao.numero"} <= set(
        identification
    ):
        raise InputError("parte.documento_identificacao: tipo e número são obrigatórios juntos.")
    no_tax = fields.get("sem_cpf") is True or fields.get("sem_cnpj") is True
    uses_id = wanted.get("parte.documento_identificacao.outro")
    alternate_name = wanted.get("parte.documento_identificacao.nome")
    alias = wanted.get("parte.nome_no_processo")
    if (uses_id is not None or alternate_name or alias) and not no_tax:
        raise InputError("parte.documento_identificacao.outro e nome ou alcunha se aplicam à inclusão sem CPF/CNPJ.")
    if no_tax and (bool(identification) != bool(uses_id) or (alternate_name and not uses_id) or (alias and uses_id)):
        raise InputError("Informe outro documento com tipo e número ou use nome ou alcunha para inclusão sem CPF/CNPJ.")
    if any(folded(item) != folded(fields.get("nome", "")) for item in (alternate_name, alias) if item):
        raise InputError("parte.nome deve ser igual ao nome informado na identificação do cadastro.")
    registration = values(fields, "parte.", (REGISTRATION,))
    for field_id in registration:
        kind = BINDINGS[field_id].person_type
        if kind and kind != ("PF" if natural else "PJ"):
            raise InputError(f"{field_id}: não se aplica a este tipo de pessoa.")
    date_key = "parte.data_nascimento_sem_cpf" if natural else "parte.data_abertura_sem_cnpj"
    if date_key in registration and not no_tax:
        raise InputError(f"{date_key}: só se aplica ao cadastro sem documento fiscal.")
    if uses_id and not alternate_name:
        raise InputError("parte.documento_identificacao.nome: informe o nome no documento.")
    if uses_id and not identification.get("parte.documento_identificacao.data_expedicao"):
        raise InputError("parte.documento_identificacao.data_expedicao: informe a data de expedição.")
    if uses_id and date_key not in registration:
        raise InputError(f"{date_key}: obrigatória ao cadastrar com outro documento de identificação.")
    if (authority := wanted.get("parte.autoridade")) and (
        not isinstance(authority, str) or set(wanted) != {"parte.autoridade"}
    ):
        raise InputError("parte.autoridade: use o nome ou ID de autoridade sem outros campos cadastrais.")
    for field_id in ("parte.municipio_nascimento", "parte.endereco.cidade"):
        if field_id in wanted and any(parent not in wanted for parent in BINDINGS[field_id].depends_on):
            raise InputError(f"{field_id}: informe a UF correspondente.")
    reason = fields.get("motivo_alteracao_cadastral")
    if isinstance(reason, str) and reason.strip():
        if not disability and not values(fields, "parte.", (PF, ADDRESS, IDENTIFICATION, OTHER_NAME)):
            raise InputError(f"{REGISTRATION_REASON}: informe junto com os campos da alteração cadastral.")
        wanted[REGISTRATION_REASON] = reason.strip()
    return wanted


def _text(fields: dict[str, Any], key: str, field_id: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{field_id}: obrigatório.")
    return value.strip()


def _person(party: Party, group: str, default_role: str) -> Person:
    fields = party.fields()
    natural = folded(fields.get("tipo_pessoa") or ("Física" if party.polo == "ativo" else "Jurídica")) == "fisica"
    key, other = ("cpf", "cnpj") if natural else ("cnpj", "cpf")
    if fields.get(other):
        raise InputError(f"parte.{other}: este documento não se aplica ao polo {party.polo}.")
    passport = natural and fields.get("brasileiro") is False
    no_tax = fields.get(f"sem_{key}") is True or bool(fields.get("autoridade"))
    if sum((bool(fields.get(key)), passport, no_tax)) > 1:
        raise InputError("Use uma forma de seleção: CPF/CNPJ, passaporte, autoridade ou cadastro sem CPF/CNPJ.")
    if passport:
        _text(fields, "pais_passaporte", "parte.pais_passaporte")
        tax_id = _text(fields, "passaporte", "parte.passaporte")
        if not re.fullmatch(r"[A-Za-z0-9]{3,20}", tax_id):
            raise InputError("parte.passaporte: use de 3 a 20 letras ou dígitos.")
    else:
        if fields.get("passaporte") or fields.get("pais_passaporte"):
            raise InputError("parte.passaporte: exige parte.brasileiro igual a false.")
        tax_id = NO_TAX_ID if no_tax else digits(_text(fields, key, f"parte.{key}"))
    role = str(fields.get("papel") or "").strip()
    if party.polo == "outros" and not role:
        raise InputError("parte.papel_outros: indique o tipo de participação do terceiro.")
    representatives = []
    for rep in party.representantes:
        if folded(rep.get("tipo") or "ADVOGADO") != "advogado":
            raise InputError("representante.tipo: os campos de CPF e OAB deste pedido se aplicam a ADVOGADO.")
        representatives.append(
            Representative(
                name=_text(rep, "nome", "representante.nome"),
                cpf=_text(rep, "cpf", "representante.cpf"),
                oab_number=_text(rep, "oab_numero", "representante.oab_numero"),
                oab_state=_text(rep, "oab_uf", "representante.oab_uf").upper(),
            )
        )
    ids = [digits(rep.cpf) for rep in representatives]
    if any(len(cpf) != 11 for cpf in ids) or len(set(ids)) != len(ids):
        raise InputError("representante.cpf: informe CPFs distintos de 11 dígitos por parte.")
    name = _text(fields, "nome", "parte.nome")
    return Person(
        name, tax_id, None, natural, group, party.polo.upper(), role or default_role, passport, tuple(representatives)
    )


def _documents(
    request: FilingRequest,
    base: Path,
    resolve: Callable[[Path], ArtifactRef] | None,
    resolve_html: Callable[[str], ArtifactRef] | None,
) -> tuple[tuple[Document, ...], dict[str, bool], bool]:
    if not request.documentos:
        raise InputError("documento.arquivo: informe a petição inicial em PDF.")
    documents = []
    confidential = {}
    html = False
    for index, doc in enumerate(sorted(request.documentos, key=lambda item: not item.principal), 1):
        fields = doc.fields()
        ref = f"doc-{index:02d}"
        kind = fields.get("tipo")
        layout = fields.get("formato_principal")
        inline = fields.get("texto_editor")
        if inline and (not doc.principal or doc.arquivo or (layout and folded(layout) != "editor html")):
            raise InputError("documento.texto_editor: use Editor HTML na peça principal, sem arquivo PDF.")
        if not inline and layout and (not doc.principal or folded(layout) != "arquivo pdf"):
            raise InputError("documento.formato_principal: informe o conteúdo correspondente ao formato da petição.")
        if doc.principal:
            if kind and folded(kind) != "peticao inicial":
                raise InputError("documento.tipo: o documento principal é do tipo Petição Inicial.")
            title = str(fields.get("descricao") or "Petição Inicial").strip()
            kind = None
            html = bool(inline)
        else:
            title = _text(fields, "descricao", "documento.descricao")
            kind = _text(fields, "tipo", "documento.tipo")
            if kind.isascii() and kind.isdigit():
                kind = int(kind)
        if not title:
            raise InputError("documento.descricao: informe um texto não vazio.")
        if isinstance(fields.get("sigiloso"), bool):
            confidential[ref] = fields["sigiloso"]
        if resolve is not None:
            if inline and resolve_html is None:
                raise InputError("A execução não disponibiliza armazenamento para o editor HTML.")
            artifact = (
                resolve_html(inline.strip())
                if inline and resolve_html is not None
                else resolve((base / Path(doc.arquivo).expanduser()).resolve())
            )
            documents.append(Document(ref, title, kind, artifact))
    return tuple(documents), confidential, html


def plan_from_request(
    data: Any,
    base: Path = Path("."),
    *,
    tenant: str = "",
    resolve: Callable[[Path], ArtifactRef] | None = None,
    resolve_html: Callable[[str], ArtifactRef] | None = None,
) -> KzPlan | None:
    """Valida sem abrir PDFs na ausência de resolvedor. Com resolvedor, retorna o plano com os anexos fixados."""
    portal = data.get("portal") if isinstance(data, dict) else getattr(data, "portal", None)
    catalog = build_catalog(portal if isinstance(portal, str) and portal else DEFAULT_PORTAL)
    if problems := check_request(catalog, data):
        raise InputError(" | ".join(problems))
    request = parse_request(data)
    parties = {
        pole: [party for party in request.partes if party.polo == pole] for pole in ("ativo", "passivo", "outros")
    }
    if not parties["ativo"] or not parties["passivo"]:
        raise InputError("parte.polo: informe pelo menos uma parte no polo ativo e uma no passivo.")
    author, defendant = parties["ativo"][0], parties["passivo"][0]
    extras = [*parties["ativo"][1:], *parties["passivo"][1:], *parties["outros"]]
    ordered = (author, defendant, *extras)
    keys = ("ativo", "passivo", *(f"parte-{index:02d}" for index in range(1, len(extras) + 1)))
    default_roles = ("RECLAMANTE", "RECLAMADO", *("PARTE" for _ in extras))
    people = tuple(_person(party, key, role) for party, key, role in zip(ordered, keys, default_roles, strict=True))
    identities = {
        (person.pole, person.tax_id if person.tax_id != NO_TAX_ID else folded(person.name)) for person in people
    }
    if len(identities) != len(people):
        raise InputError("parte.polo: o mesmo cadastro só pode aparecer uma vez por polo.")
    process = request.processo
    wanted = values(process, "processo.", (INITIAL, PROCESS, PRIORITY, DISABILITIES))
    if (reference := wanted.get("processo.processo_referencia")) and not PROCESS_NUMBER.fullmatch(reference):
        raise InputError("processo.processo_referencia: informe o número CNJ com a pontuação.")
    names: dict[str, str] = {}
    searches: dict[str, str] = {}
    for subject in process["assuntos"]:
        if not isinstance(subject, dict) or set(subject) != {"codigo", "busca", "nome"}:
            raise InputError("processo.assuntos: cada assunto exige codigo, busca e nome.")
        code = subject["codigo"].strip()
        if not code.isascii() or not code.isdigit() or code in names:
            raise InputError("processo.assuntos: use códigos numéricos distintos.")
        names[code] = subject["nome"].strip()
        searches[code] = subject["busca"].strip()
    value = _text(process, "valor_causa", "processo.valor_causa")
    if claim_cents(value) <= 0:
        raise InputError("processo.valor_causa: o valor deve ser maior que zero.")
    priorities = tuple(label.strip() for label in process.get("prioridades") or [])
    if len(set(map(folded, priorities))) != len(priorities):
        raise InputError("processo.prioridades: não repita prioridades.")
    group = "ativo"
    if (beneficiary := wanted.get("processo.prioridade_parte")) is not None:
        if not isinstance(beneficiary, str) or not priorities:
            raise InputError("processo.prioridade_parte: indique o beneficiário junto com processo.prioridades.")
        label = folded(beneficiary)
        if label in {"ativo", "passivo"}:
            group = label
        else:
            keys = ("ativo", "passivo", *(f"parte-{index:02d}" for index in range(1, len(extras) + 1)))
            matches = [key for key, item in zip(keys, people, strict=True) if folded(item.name) == label]
            if len(matches) != 1:
                raise InputError("processo.prioridade_parte: o nome deve identificar uma única parte do pedido.")
            group = matches[0]
        wanted["processo.prioridade_parte"] = group
    if codes := wanted.get("processo.prioridade_deficiencias"):
        expected = {folded(v): k for k, v in DISABILITY_OPTIONS.items()}
        normalized = [expected.get(folded(code), code.upper()) for code in codes]
        if set(normalized) - DISABILITY_OPTIONS.keys() or len(set(normalized)) != len(normalized):
            raise InputError("processo.prioridade_deficiencias: use códigos distintos do domínio de deficiências.")
        if not any(folded(label) == "pessoa com deficiencia" or label == "P04" for label in priorities):
            raise InputError("processo.prioridade_deficiencias: exige a prioridade Pessoa com Deficiência.")
        wanted["processo.prioridade_deficiencias"] = normalized
    fields = {
        "processo": wanted,
        **{
            key: _extra_party(
                party, natural=person.natural, disability=key == group and "processo.prioridade_deficiencias" in wanted
            )
            for key, party, person in zip(keys, ordered, people, strict=True)
        },
    }
    check_fields(fields)
    jurisdiction = _text(process, "jurisdicao", "processo.jurisdicao")
    judicial_class = _text(process, "classe", "processo.classe")
    roles = {
        key: value.strip()
        for key, party in (("papelAtivo", author), ("papelPassivo", defendant))
        if (value := party.fields().get("papel"))
    }
    documents, confidential, html = _documents(request, base, resolve, resolve_html)
    if resolve is None:
        return None
    if len({doc.artifact.artifact_id for doc in documents}) != len(documents):
        raise InputError("Cada documento exige um anexo distinto.")
    dig = process.get("juizo_100_digital") is True
    aid = process.get("justica_gratuita") is True
    injunction = process.get("tutela_liminar") is True
    secrecy = process.get("segredo_justica") is True
    cents = claim_cents(_text(process, "valor_causa", "processo.valor_causa"))
    plan = KzPlan(
        portal=request.portal,
        tenant=tenant,
        jurisdiction=int(jurisdiction) if jurisdiction.isdigit() else jurisdiction,
        judicial_class=judicial_class,
        subjects=tuple(names),
        digital=dig,
        author=people[0],
        defendant=people[1],
        claim_value_cents=cents,
        legal_aid=aid,
        main=documents[0],
        attachments=documents[1:],
        fingerprint="",
        subject_names=names,
        subject_searches=searches,
        roles=roles,
        injunction=injunction,
        secrecy=secrecy,
        priorities=priorities,
        register_author=process.get("cadastrar_autor") is True,
        fields=fields,
        confidential=confidential,
        other_parties=people[2:],
        html=html,
    )
    digest = legacy_plan_hash(plan, jurisdiction, judicial_class)
    return replace(plan, fingerprint=f"kz1:{digest[:24]}", content_hash=digest)


def legacy_plan_hash(plan: KzPlan, jurisdiction: str, judicial_class: str) -> str:
    """Mantém os fingerprints de fases já gravados para pedidos processados antes do corte."""
    routing = {
        "jurisdicao": jurisdiction,
        "classe": judicial_class,
        "assuntos": list(plan.subjects),
        "juizoDigital": plan.digital,
        "camposKz": plan.fields,
        "assuntoNomes": plan.subject_names,
        "assuntoBuscas": plan.subject_searches,
        "autorJaCadastrado": not plan.register_author,
        **plan.roles,
        **({"minutaHtml": True} if plan.html else {}),
        **({"documentosSigilosos": plan.confidential} if plan.confidential else {}),
    }
    attributes = {
        "claim_value_cents": plan.claim_value_cents,
        "legal_aid": plan.legal_aid,
        "injunction": plan.injunction,
        "secrecy_level": int(plan.secrecy),
        "priorities": plan.priorities,
    }
    poles = {"ATIVO": "active", "PASSIVO": "passive", "OUTROS": "other"}
    people = [
        {
            "pole": poles[person.pole],
            "name": person.name,
            "role": person.role,
            "person_type": "PF" if person.natural else "PJ",
            "tax_id": person.tax_id,
            "address": None,
            "representatives": [asdict(rep) for rep in person.representatives],
        }
        for person in (plan.author, plan.defendant, *plan.other_parties)
    ]
    docs = [
        [
            "main" if index == 0 else "supporting",
            MAIN_TYPE if index == 0 else str(doc.kind),
            doc.title,
            None,
            doc.artifact.sha256,
            doc.artifact.size_bytes,
            doc.artifact.pages,
        ]
        for index, doc in enumerate((plan.main, *plan.attachments))
    ]
    content = ["inicial-v1", portals.pje(plan.portal).tribunal, plan.portal, routing, people, attributes, docs]
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()
