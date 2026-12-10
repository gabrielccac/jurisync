"""Conversão offline de uma execução local antiga para pedido.json."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.payload import local_documents, payload_subjects
from jurisync.connectors.pje.filing.plan import digits
from jurisync.connectors.pje.filing.projection import EDITOR_FORMAT, plan_from_request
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
    process = _rename(
        payload["classification"],
        {
            "area": "materia",
            "jurisdiction": "jurisdicao",
            "judicialClass": "classe",
            "referenceProcess": "processo_referencia",
        },
    )
    process["assuntos"] = [
        _rename(item, {"search": "busca", "code": "codigo", "name": "nome"}) for item in payload_subjects(payload)
    ]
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
    process.update({key.removeprefix("processo."): value for key, value in characteristics.get("flags", {}).items()})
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
    documents = []
    for item in local_documents(payload):
        doc = _rename(item, {"path": "arquivo", "type": "tipo", "description": "descricao", "confidential": "sigiloso"})
        doc["principal"] = item["role"] == "main"
        if item["number"]:
            doc["numero"] = str(item["number"])
        if item["editor"]:
            doc.pop("arquivo", None)
            doc.update(formato_principal=EDITOR_FORMAT, texto_editor=item["editor"])
        documents.append(doc)
    return {"portal": payload["portal"], "processo": process, "partes": parties, "documentos": documents}


def migrate(run: Path) -> Path:
    path = run / "payload.json"
    destination = run / "pedido.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise InputError("O payload legado precisa ser um objeto.")
        data = jsf_request(payload)
        plan_from_request(data, run)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise InputError(
            f"Não há conversão equivalente do payload legado. Confira os campos do pedido. ({error})"
        ) from None
    try:
        with destination.open("x", encoding="utf-8", newline="\n") as output:
            output.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except FileExistsError:
        raise InputError("A execução já tem pedido.json.") from None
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
