"""Converte o pedido do catálogo no payload usado pelo motor KZ."""

import json
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.kz_filing.catalog import build_catalog
from jurisync.connectors.pje.kz_filing.plan import check_payload, claim_cents
from jurisync.core.errors import InputError
from jurisync.core.filing.request import FilingRequest, Party, check_request, folded, parse_request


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
    if folded(kind) != folded(wanted_type):
        raise InputError(f"parte.tipo_pessoa: o polo {party.polo} exige pessoa {wanted_type.lower()}.")
    key = "cpf" if active else "cnpj"
    other = "cnpj" if active else "cpf"
    if fields.get(other):
        raise InputError(f"parte.{other}: este documento não se aplica ao polo {party.polo}.")
    payload: dict[str, Any] = {key: _text(fields, key, f"parte.{key}"), "nome": _text(fields, "nome", "parte.nome")}
    if party.endereco:
        if not active:
            raise InputError("parte.endereco: o motor seleciona endereço apenas do autor.")
        address = party.endereco
        payload["endereco"] = {
            "cep": _text(address, "cep", "parte.endereco.cep"),
            "numero": _text(address, "numero", "parte.endereco.numero"),
        }
        if address.get("complemento"):
            payload["endereco"]["complemento"] = _text(address, "complemento", "parte.endereco.complemento")
    if party.representantes:
        if not active or len(party.representantes) != 1:
            raise InputError("representante.tipo: informe até um advogado no polo ativo.")
        rep = party.representantes[0]
        if folded(rep.get("tipo") or "ADVOGADO") != "advogado":
            raise InputError("representante.tipo: apenas ADVOGADO é aceito.")
        payload["representantes"] = [
            {
                "name": _text(rep, "nome", "representante.nome"),
                "cpf": _text(rep, "cpf", "representante.cpf"),
                "oab_number": _text(rep, "oab_numero", "representante.oab_numero"),
                "oab_state": _text(rep, "oab_uf", "representante.oab_uf").upper(),
            }
        ]
    return payload


def _documents(request: FilingRequest) -> dict[str, Any]:
    if not request.documentos:
        raise InputError("documento.arquivo: informe a petição inicial em PDF.")
    result: dict[str, Any] = {"anexos": []}
    for doc in request.documentos:
        fields = doc.fields()
        kind = fields.get("tipo")
        layout = fields.get("formato_principal")
        if layout and (not doc.principal or folded(layout) != "arquivo pdf"):
            raise InputError("documento.formato_principal: use Arquivo PDF na petição principal.")
        if doc.principal:
            if kind and folded(kind) != "peticao inicial":
                raise InputError("documento.tipo: o documento principal é do tipo Petição Inicial.")
            result["principal"] = {"arquivo": doc.arquivo, "titulo": fields.get("descricao") or "Petição Inicial"}
        else:
            result["anexos"].append(
                {
                    "arquivo": doc.arquivo,
                    "titulo": _text(fields, "descricao", "documento.descricao"),
                    "tipo": _text(fields, "tipo", "documento.tipo"),
                }
            )
    return result


def _convert(request: FilingRequest) -> dict[str, Any]:
    parties = {
        pole: [party for party in request.partes if party.polo == pole] for pole in ("ativo", "passivo", "outros")
    }
    if len(parties["ativo"]) != 1 or len(parties["passivo"]) != 1 or parties["outros"]:
        raise InputError("parte.polo: informe uma parte no polo ativo e uma no passivo.")
    author, defendant = parties["ativo"][0], parties["passivo"][0]
    process = request.processo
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
    payload = {
        "portal": request.portal,
        "jurisdicao": _text(process, "jurisdicao", "processo.jurisdicao"),
        "classe": _text(process, "classe", "processo.classe"),
        "assuntos": list(names),
        "assuntoNomes": names,
        "assuntoBuscas": searches,
        "autor": _party(author, active=True),
        "autorJaCadastrado": True,
        "reu": _party(defendant, active=False),
        "valorCausa": value,
        "justicaGratuita": process.get("justica_gratuita") is True,
        "juizoDigital": process.get("juizo_100_digital") is True,
        "tutelaLiminar": process.get("tutela_liminar") is True,
        "segredoJustica": process.get("segredo_justica") is True,
        "prioridades": priorities,
        "documentos": _documents(request),
    }
    for key, party in (("papelAtivo", author), ("papelPassivo", defendant)):
        if role := party.fields().get("papel"):
            payload[key] = role.strip()
    return payload


def to_payload(data: Any) -> dict[str, Any]:
    problems = check_request(build_catalog(), data)
    if problems:
        raise InputError(" | ".join(problems))
    payload = _convert(parse_request(data))
    check_payload(payload)
    return payload
