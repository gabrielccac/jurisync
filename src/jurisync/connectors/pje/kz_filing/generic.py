"""Converte o pedido do catálogo no payload usado pelo motor KZ."""

import json
import re
from pathlib import Path
from typing import Any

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
from jurisync.connectors.pje.kz_filing.plan import check_payload, claim_cents
from jurisync.core.errors import InputError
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


def load_request(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise InputError("O pedido não pôde ser lido como JSON.") from None
    return to_payload(data)


def _text(fields: dict[str, Any], key: str, field_id: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{field_id}: obrigatório.")
    return value.strip()


def _party(party: Party, *, active: bool) -> dict[str, Any]:
    fields = party.fields()
    wanted_type = "Física" if active else "Jurídica"
    kind = fields.get("tipo_pessoa") or wanted_type
    natural = folded(kind) == "fisica"
    key = "cpf" if natural else "cnpj"
    other = "cnpj" if natural else "cpf"
    if fields.get(other):
        raise InputError(f"parte.{other}: este documento não se aplica ao polo {party.polo}.")
    passport = natural and fields.get("brasileiro") is False
    no_tax = fields.get("sem_cpf" if natural else "sem_cnpj") is True
    authority = fields.get("autoridade")
    if (no_tax or authority) and (fields.get(key) or passport):
        raise InputError("Use uma forma de seleção: CPF/CNPJ, passaporte, autoridade ou cadastro sem CPF/CNPJ.")
    if passport:
        if fields.get("cpf"):
            raise InputError("parte.passaporte: informe passaporte ou CPF, conforme parte.brasileiro.")
        _text(fields, "pais_passaporte", "parte.pais_passaporte")
        key = "passaporte"
    elif fields.get("passaporte") or fields.get("pais_passaporte"):
        raise InputError("parte.passaporte: exige parte.brasileiro igual a false.")
    payload: dict[str, Any] = {
        "nome": _text(fields, "nome", "parte.nome"),
        "polo": party.polo,
        "papel": str(fields.get("papel") or "").strip(),
    }
    if no_tax or authority:
        payload["semDocumento"] = "PF" if natural else "PJ"
    else:
        payload[key] = _text(fields, key, f"parte.{key}")
    if party.polo == "outros" and not payload["papel"]:
        raise InputError("parte.papel_outros: indique o tipo de participação do terceiro.")
    for rep in party.representantes:
        if folded(rep.get("tipo") or "ADVOGADO") != "advogado":
            raise InputError("representante.tipo: os campos de CPF e OAB deste pedido se aplicam a ADVOGADO.")
        payload.setdefault("representantes", []).append(
            {
                "name": _text(rep, "nome", "representante.nome"),
                "cpf": _text(rep, "cpf", "representante.cpf"),
                "oab_number": _text(rep, "oab_numero", "representante.oab_numero"),
                "oab_state": _text(rep, "oab_uf", "representante.oab_uf").upper(),
            }
        )
    return payload


def _documents(request: FilingRequest) -> dict[str, Any]:
    if not request.documentos:
        raise InputError("documento.arquivo: informe a petição inicial em PDF.")
    result: dict[str, Any] = {"anexos": []}
    for doc in request.documentos:
        fields = doc.fields()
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
            result["principal"] = {"arquivo": doc.arquivo, "titulo": fields.get("descricao") or "Petição Inicial"}
            if inline:
                result["principal"]["textoEditor"] = inline.strip()
            if isinstance(fields.get("sigiloso"), bool):
                result["principal"]["sigiloso"] = fields["sigiloso"]
        else:
            result["anexos"].append(
                {
                    "arquivo": doc.arquivo,
                    "titulo": _text(fields, "descricao", "documento.descricao"),
                    "tipo": _text(fields, "tipo", "documento.tipo"),
                }
            )
            if isinstance(fields.get("sigiloso"), bool):
                result["anexos"][-1]["sigiloso"] = fields["sigiloso"]
    return result


def _convert(request: FilingRequest) -> dict[str, Any]:
    parties = {
        pole: [party for party in request.partes if party.polo == pole] for pole in ("ativo", "passivo", "outros")
    }
    if not parties["ativo"] or not parties["passivo"]:
        raise InputError("parte.polo: informe pelo menos uma parte no polo ativo e uma no passivo.")
    author, defendant = parties["ativo"][0], parties["passivo"][0]
    extras = [*parties["ativo"][1:], *parties["passivo"][1:], *parties["outros"]]
    author_item, defendant_item = _party(author, active=True), _party(defendant, active=False)
    extra_items = [_party(party, active=party.polo == "ativo") for party in extras]
    seen: set[tuple[str, str]] = set()
    for item in (author_item, defendant_item, *extra_items):
        tax_id = item.get("passaporte") or "".join(filter(str.isdigit, item.get("cpf") or item.get("cnpj") or ""))
        if not tax_id:
            tax_id = folded(item["nome"])
        identity = (item["polo"], tax_id)
        if identity in seen:
            raise InputError("parte.polo: o mesmo cadastro só pode aparecer uma vez por polo.")
        seen.add(identity)
    process = request.processo
    wanted = values(process, "processo.", (INITIAL, PROCESS, PRIORITY, DISABILITIES))
    wanted.update(values(defendant.fields(), "parte.", (PROCESS,)))
    if values(author.fields(), "parte.", (PROCESS,)):
        raise InputError("parte.atividade_economica: informe na pessoa jurídica do polo passivo.")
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
    priorities = [label.strip() for label in process.get("prioridades") or []]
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
            matches = [
                key
                for key, item in zip(keys, (author_item, defendant_item, *extra_items), strict=True)
                if folded(item["nome"]) == label
            ]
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
    payload = {
        "portal": request.portal,
        "jurisdicao": _text(process, "jurisdicao", "processo.jurisdicao"),
        "classe": _text(process, "classe", "processo.classe"),
        "assuntos": list(names),
        "assuntoNomes": names,
        "assuntoBuscas": searches,
        "autor": author_item,
        "autorJaCadastrado": True,
        "reu": defendant_item,
        "outrasPartes": extra_items,
        "valorCausa": value,
        "justicaGratuita": process.get("justica_gratuita") is True,
        "juizoDigital": process.get("juizo_100_digital") is True,
        "tutelaLiminar": process.get("tutela_liminar") is True,
        "segredoJustica": process.get("segredo_justica") is True,
        "prioridades": priorities,
        "documentos": _documents(request),
        "camposKz": {
            "processo": wanted,
            "ativo": _extra_party(
                author,
                natural="cnpj" not in author_item and author_item.get("semDocumento") != "PJ",
                disability=group == "ativo" and "processo.prioridade_deficiencias" in wanted,
            ),
            "passivo": _extra_party(
                defendant,
                natural="cnpj" not in defendant_item and defendant_item.get("semDocumento") != "PJ",
                disability=group == "passivo" and "processo.prioridade_deficiencias" in wanted,
            ),
            **{
                f"parte-{index:02d}": _extra_party(
                    party,
                    natural="cnpj" not in item and item.get("semDocumento") != "PJ",
                    disability=group == f"parte-{index:02d}" and "processo.prioridade_deficiencias" in wanted,
                )
                for index, (party, item) in enumerate(zip(extras, extra_items, strict=True), 1)
            },
        },
    }
    for key, party in (("papelAtivo", author), ("papelPassivo", defendant)):
        if role := party.fields().get("papel"):
            payload[key] = role.strip()
    return payload


def to_payload(data: Any) -> dict[str, Any]:
    portal = data.get("portal") if isinstance(data, dict) else getattr(data, "portal", None)
    catalog = build_catalog(portal if isinstance(portal, str) and portal else DEFAULT_PORTAL)
    problems = check_request(catalog, data)
    if problems:
        raise InputError(" | ".join(problems))
    payload = _convert(parse_request(data))
    check_payload(payload)
    return payload
