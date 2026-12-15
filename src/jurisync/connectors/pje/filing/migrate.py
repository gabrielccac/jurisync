"""Conversão offline de uma execução local antiga para pedido.json."""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.plan import digits
from jurisync.connectors.pje.filing.projection import EDITOR_FORMAT, FLAG_FIELDS, plan_from_request
from jurisync.connectors.pje.kz_filing.catalog import PORTALS as KZ_PORTALS
from jurisync.connectors.pje.kz_filing.paths import get_path, put_path
from jurisync.connectors.pje.kz_filing.plan import check_fields
from jurisync.connectors.pje.kz_filing.projection import plan_from_request as plan_kz_request
from jurisync.core.errors import InputError
from jurisync.core.filing.request import folded

PARTY_KEYS = {"name": "nome", "role": "papel", "cpf": "cpf", "cnpj": "cnpj", "address": "endereco"}
REP_KEYS = {
    "name": "nome",
    "cpf": "cpf",
    "oabNumber": "oab_numero",
    "oabState": "oab_uf",
    "kind": "tipo",
    "socialName": "nome_social",
    "sourceProcess": "aproveitar_de_processo",
}


def _known(item: dict, allowed: set[str], where: str) -> None:
    if unknown := item.keys() - allowed:
        raise InputError(f"{where}: campos sem mapeamento: {', '.join(sorted(unknown))}.")


def _rename(item: dict, keys: dict[str, str]) -> dict[str, Any]:
    return {target: item[key] for key, target in keys.items() if key in item and item[key] is not None}


def _jsf_party(item: dict, pole: str, *, public: bool = False) -> dict[str, Any]:
    _known(item, PARTY_KEYS.keys() | {"pole", "search", "personKind", "entry", "fields", "lists"}, "parte")
    result = {"polo": pole, **_rename(item, PARTY_KEYS)}
    if public:
        result.update(tipo_pessoa="Jurídica", orgao_publico=True, orgao_publico_nome=item["search"])
    elif kind := item.get("personKind"):
        result["tipo_pessoa"] = {"F": "Física", "J": "Jurídica", "A": "Ente ou autoridade"}[kind]
    for key in ("entry", "fields"):
        result.update({name.removeprefix("parte."): value for name, value in item.get(key, {}).items()})
    result.update(item.get("lists", {}))
    return result


def _jsf_documents(data: dict) -> list[dict[str, Any]]:
    _known(data, {"main", "supporting"}, "documents")
    result = []
    for index, old in enumerate((data["main"], *data.get("supporting", ()))):
        _known(old, {"path", "type", "description", "number", "editor", "confidential"}, "documents")
        doc = _rename(old, {"path": "arquivo", "type": "tipo", "description": "descricao", "confidential": "sigiloso"})
        if "description" in old:
            doc["descricao"] = old["description"]
        if old.get("number"):
            doc["numero"] = str(old["number"])
        if old.get("editor"):
            if old.get("path"):
                raise InputError("documento.texto_editor: há texto do editor e PDF na mesma petição.")
            doc.pop("arquivo", None)
            doc.update(formato_principal=EDITOR_FORMAT, texto_editor=old["editor"])
        doc["principal"] = index == 0
        result.append(doc)
    return result


def jsf_request(payload: dict) -> dict[str, Any]:
    _known(
        payload,
        {
            "portal",
            "classification",
            "subject",
            "subjects",
            "characteristics",
            "author",
            "authorCpf",
            "authorCnpj",
            "people",
            "passive",
            "otherParticipants",
            "attorney",
            "attorneys",
            "documents",
        },
        "payload.json",
    )
    classification_keys = {
        "area": "materia",
        "jurisdiction": "jurisdicao",
        "judicialClass": "classe",
        "referenceProcess": "processo_referencia",
    }
    _known(payload["classification"], set(classification_keys), "classification")
    process = _rename(payload["classification"], classification_keys)
    if "subject" in payload and "subjects" in payload:
        raise InputError("Use subject ou subjects.")
    names = {"search": "busca", "code": "codigo", "name": "nome"}
    subjects = payload["subjects"] if "subjects" in payload else [payload["subject"]]
    process["assuntos"] = []
    for item in subjects:
        _known(item, set(names), "subject")
        process["assuntos"].append(_rename(item, names))
    characteristics = payload.get("characteristics") or {}
    _known(
        characteristics, {"claimValue", "legalAid", "injunction", "priority", "priorities", "flags"}, "characteristics"
    )
    process.update(
        _rename(
            characteristics,
            {"claimValue": "valor_causa", "legalAid": "justica_gratuita", "injunction": "tutela_liminar"},
        )
    )
    if priorities := characteristics.get("priorities") or (
        [characteristics["priority"]] if characteristics.get("priority") else []
    ):
        process["prioridades"] = priorities
    flags = characteristics.get("flags", {})
    _known(flags, set(FLAG_FIELDS), "characteristics.flags")
    process.update({key.removeprefix("processo."): value for key, value in flags.items()})
    author = {**payload["author"], "cpf": payload.get("authorCpf"), "cnpj": payload.get("authorCnpj")}
    parties = [
        _jsf_party(author, "ativo"),
        *(_jsf_party(item, item.get("pole", "ativo")) for item in payload.get("people", [])),
    ]
    if passive := payload.get("passive"):
        parties.append(_jsf_party(passive, "passivo", public=True))
    parties.extend(
        _jsf_party(item, item.get("pole", "outros"), public=True) for item in payload.get("otherParticipants", [])
    )
    if "attorney" in payload and "attorneys" in payload:
        raise InputError("Use attorney ou attorneys.")
    for item in payload.get("attorneys", [payload["attorney"]] if payload.get("attorney") else []):
        _known(item, REP_KEYS.keys() | {"pole", "target"}, "representante")
        candidates = [party for party in parties if party["polo"] == item.get("pole", "ativo")]
        if target := item.get("target"):
            candidates = [
                party
                for party in candidates
                if digits(party.get("cpf") or party.get("cnpj") or "") == digits(target["taxId"])
                and folded(party["nome"]) == folded(target["name"])
                and folded(party.get("papel", {"ativo": "AUTOR", "passivo": "RÉU"}.get(party["polo"], "")))
                == folded(target["role"])
            ]
        if len(candidates) != 1:
            raise InputError("representante: o vínculo legado não identifica uma única parte.")
        candidates[0].setdefault("representantes", []).append(_rename(item, REP_KEYS))
    documents = _jsf_documents(payload["documents"]) if payload.get("documents") is not None else []
    return {"portal": payload["portal"], "processo": process, "partes": parties, "documentos": documents}


def kz_request(payload: dict) -> dict[str, Any]:
    keys = {
        "jurisdicao": "jurisdicao",
        "classe": "classe",
        "valorCausa": "valor_causa",
        "justicaGratuita": "justica_gratuita",
        "tutelaLiminar": "tutela_liminar",
        "segredoJustica": "segredo_justica",
        "juizoDigital": "juizo_100_digital",
        "prioridades": "prioridades",
    }
    _known(
        payload,
        keys.keys()
        | {
            "portal",
            "autor",
            "reu",
            "outrasPartes",
            "autorJaCadastrado",
            "papelAtivo",
            "papelPassivo",
            "assuntos",
            "assuntoNomes",
            "assuntoBuscas",
            "camposKz",
            "documentos",
        },
        "payload.json",
    )
    if "camposKz" not in payload:
        raise InputError("O payload do PJe-JT não registra os vínculos e as escolhas do catálogo.")
    groups = payload["camposKz"]
    if isinstance(groups, dict) and isinstance(process_fields := groups.get("processo"), dict):
        # The old payload kept the activity under the defendant's name.
        renamed = {"parte.atividade_economica": "processo.atividade_economica"}
        groups = {**groups, "processo": {renamed.get(key, key): value for key, value in process_fields.items()}}
    check_fields(groups)
    process = _rename(payload, keys)
    process["jurisdicao"] = str(process["jurisdicao"])
    process["classe"] = str(process["classe"])
    known_author = payload["autorJaCadastrado"]
    if type(known_author) is not bool:
        raise InputError("autorJaCadastrado precisa ser booleano.")
    if not known_author:
        process["cadastrar_autor"] = True
    process["assuntos"] = [
        {"codigo": str(code), "nome": payload["assuntoNomes"][str(code)], "busca": payload["assuntoBuscas"][str(code)]}
        for code in payload["assuntos"]
    ]
    parties = []
    sources = [payload["autor"], payload["reu"], *payload.get("outrasPartes", ())]
    groups_used = {"processo"}
    for index, item in enumerate(sources):
        _known(item, {"polo", "nome", "papel", "cpf", "cnpj", "passaporte", "semDocumento", "representantes"}, "parte")
        prefix = ("ativo", "passivo")[index] if index < 2 else f"parte-{index - 1:02d}"
        pole = prefix if index < 2 else item["polo"]
        party = {"polo": pole, **_rename(item, {key: key for key in ("nome", "cpf", "cnpj", "passaporte")})}
        pj = "cnpj" in party or item.get("semDocumento") == "PJ"
        party["tipo_pessoa"] = "Jurídica" if pj else "Física"
        if index < 2:
            role = payload.get(("papelAtivo", "papelPassivo")[index])
            if item.get("papel") and role != item["papel"]:
                raise InputError("O papel legado difere do tipo de parte escolhido na classe.")
        else:
            role = item["papel"]
        if role:
            party["papel"] = role
        reps = item.get("representantes", [])
        if reps:
            rep_keys = {"name": "nome", "cpf": "cpf", "oab_number": "oab_numero", "oab_state": "oab_uf"}
            for representative in reps:
                _known(representative, set(rep_keys), "representantes")
            party["representantes"] = [_rename(rep, rep_keys) for rep in reps]
        for field, value in groups.get(prefix, {}).items():
            put_path(party, field.removeprefix("parte."), value)
        groups_used.add(prefix)
        parties.append(party)
    _known(groups, groups_used, "camposKz")
    for field, value in groups.get("processo", {}).items():
        if field == "processo.prioridade_parte" and value in groups_used - {"processo", "ativo", "passivo"}:
            index = int(value.removeprefix("parte-")) + 1
            process["prioridade_parte"] = parties[index]["nome"]
        elif field.startswith("processo."):
            key = field.removeprefix("processo.")
            if get_path(process, key) not in (None, value):
                raise InputError(f"{field}: valor legado conflitante.")
            put_path(process, key, value)
        else:
            raise InputError(f"{field}: vínculo de processo sem mapeamento.")
    documents = payload["documentos"]
    _known(documents, {"principal", "anexos"}, "documentos")
    docs = []
    for index, item in enumerate((documents["principal"], *documents.get("anexos", ()))):
        _known(item, {"arquivo", "tipo", "titulo", "sigiloso", "textoEditor"}, "documento")
        doc = _rename(item, {"arquivo": "arquivo", "titulo": "descricao", "sigiloso": "sigiloso"})
        doc["principal"] = index == 0
        if index:
            doc["tipo"] = str(item["tipo"])
        if html := item.get("textoEditor"):
            if item.get("arquivo"):
                raise InputError("documento.texto_editor: há texto do editor e PDF na mesma petição.")
            doc.pop("arquivo", None)
            doc.update(formato_principal="Editor HTML", texto_editor=html)
        docs.append(doc)
    return {"portal": payload["portal"], "processo": process, "partes": parties, "documentos": docs}


def migrate(run: Path) -> Path:
    path = run / "payload.json"
    destination = run / "pedido.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise InputError("O payload legado precisa ser um objeto.")
        if payload.get("portal") in KZ_PORTALS:
            data = kz_request(payload)
            plan_kz_request(data, run)
        else:
            data = jsf_request(payload)
            plan_from_request(data, run)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        detail = str(error) if isinstance(error, InputError) else "confira a estrutura e as escolhas do payload"
        raise InputError(f"Não há conversão equivalente do payload legado. {detail}") from None
    try:
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise InputError("A execução já tem pedido.json.") from None
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        output.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description="Converte um payload de protocolo inicial em pedido.json sem login")
    parser.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    try:
        destination = migrate(args.run)
    except InputError as error:
        parser.exit(1, f"{error}\n")
    else:
        sys.stdout.write(f"{destination}\n")


if __name__ == "__main__":
    main()
