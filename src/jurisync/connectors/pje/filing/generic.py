"""The generic request of a PJe (JSF) portal as the local run's ``payload.json``, and its command line.

``to_payload`` checks the request against the portal's catalog (``core.filing.request.check_request``) and turns it
into the payload the engine runs (``payload.py``). It carries the party's identification, the representatives'
individual links and the main petition's chosen mode alongside the other fields. An incompatible combination raises
``InputError`` before login.

Command line (nothing is filed: the draft stops in Não Protocolados for the lawyer)::

    python -m jurisync.connectors.pje.filing.generic validate --request pedido.json
    python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --materia "DIREITO PREVIDENCIÁRIO"
    python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --run DIR --assunto "benefício"
    python -m jurisync.connectors.pje.filing.generic create-fill --request pedido.json --run DIR
    python -m jurisync.connectors.pje.filing.generic verify --request pedido.json --run DIR

``validate`` prints ``{"ok": ..., "problems": [...]}`` plus ``warnings`` when applicable and opens no session.
``create-fill`` and ``verify`` write
``DIR/pedido.json`` and run the stage of the same run (``create-fill``, ``status-check``) with ``DIR/checkpoint.json``.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing import run
from jurisync.connectors.pje.filing.catalog import PARTY_LISTS, PARTY_SCALARS, PERSON_ENTRY, PERSON_TYPES, build_catalog
from jurisync.connectors.pje.filing.checkpoint import write_checkpoint
from jurisync.connectors.pje.filing.payload import EDITOR_FORMAT, FLAG_FIELDS, validate_fill_payload
from jurisync.connectors.pje.filing.plan import digits
from jurisync.connectors.pje.filing.projection import plan_from_request
from jurisync.core import cnj
from jurisync.core.errors import InputError, JurisyncError
from jurisync.core.filing.catalog import PortalCatalog
from jurisync.core.filing.request import (
    DEFAULT_OPTION_AGE_DAYS,
    ROLE_FIELDS,
    FilingRequest,
    Party,
    check_request,
    folded,
    option_of,
    parse_request,
)
from jurisync.core.responses import BUDGET, compact, slice_budget

AUTHOR_ROLES = frozenset({"AUTOR"})
PASSIVE_ROLES = frozenset({"REU"})  # folded: RÉU
# The CLI's commands and the run stage each one runs.
COMMANDS = {"create-fill": "create-fill", "verify": "status-check"}


def catalog_of(portal: str) -> PortalCatalog:
    try:
        return build_catalog(portal)
    except KeyError:
        raise InputError(f"O portal {portal} não tem catálogo de protocolo no PJe.") from None


def request_problems(
    data: Any,
    base_dir: Path | str = ".",
    *,
    warnings: list[str] | None = None,
    max_option_age_days: int = DEFAULT_OPTION_AGE_DAYS,
) -> list[str]:
    """Every problem of the request: its shape and its fields against the portal's catalog, then what the engine does
    not cover (empty when ``to_payload`` accepts it). Opens no file and no session."""
    portal = data.get("portal") if isinstance(data, dict) else getattr(data, "portal", None)
    if not isinstance(portal, str) or not portal:
        return ["portal: informe o portal do pedido (por exemplo, trf5-1g)"]
    try:
        catalog = catalog_of(portal)
    except InputError as error:
        return [f"portal: {error}"]
    try:
        plan_from_request(
            data, Path(base_dir), warnings=warnings, max_option_age_days=max_option_age_days, catalog=catalog
        )
    except InputError as error:
        return str(error).split(" | ")
    return []


def to_payload(
    request: Any, base_dir: Path | str, *, max_option_age_days: int = DEFAULT_OPTION_AGE_DAYS
) -> dict[str, Any]:
    """The engine's payload of a generic request; ``InputError`` with every problem when the request does not fit
    the portal's catalog or what the engine covers. Document paths are resolved against ``base_dir``."""
    portal = request.get("portal") if isinstance(request, dict) else getattr(request, "portal", None)
    if not isinstance(portal, str) or not portal:
        raise InputError("Informe o portal do pedido (por exemplo, trf5-1g).")
    catalog = catalog_of(portal)
    problems = check_request(catalog, request, max_option_age_days=max_option_age_days)
    if problems:
        raise InputError("O pedido tem problemas: " + " | ".join(problems))
    return _engine_payload(parse_request(request), catalog, Path(base_dir))


def _engine_payload(request: FilingRequest, catalog: PortalCatalog, base_dir: Path) -> dict[str, Any]:
    payload = convert(request, catalog, base_dir)
    try:
        validate_fill_payload(payload, files=False)
    except ValueError as error:  # the engine's own rules (an InputError keeps its own message)
        if isinstance(error, InputError):
            raise
        raise InputError(f"O payload gerado não passou na validação do motor: {error}") from None
    return payload


def _refuse(field_id: str, reason: str) -> InputError:
    return InputError(f"{field_id}: {reason}")


def _take(fields: dict[str, Any], key: str) -> Any:
    value = fields.pop(key, None)
    return None if value in ("", None) else value


def _leftovers(fields: dict[str, Any], prefix: str, where: str) -> None:
    for key, value in fields.items():
        if value in (None, "", [], {}):
            continue
        raise _refuse(f"{prefix}{key}", f"o motor atual do PJe não preenche este campo ({where}); retire-o do pedido")


def _required_text(fields: dict[str, Any], key: str, field_id: str, where: str) -> str:
    value = _take(fields, key)
    if not isinstance(value, str) or not value.strip():
        raise _refuse(field_id, f"obrigatório ({where})")
    return value.strip()


def _role(catalog: PortalCatalog, field_id: str, value: str) -> str:
    field = catalog.field(field_id)
    return (option_of(field, value) if field is not None else None) or value.strip()


def _processo(catalog: PortalCatalog, processo: dict[str, Any]) -> dict[str, Any]:
    fields = dict(processo)
    classification = {
        "area": _required_text(fields, "materia", "processo.materia", "processo"),
        "jurisdiction": _required_text(fields, "jurisdicao", "processo.jurisdicao", "processo"),
        "judicialClass": _required_text(fields, "classe", "processo.classe", "processo"),
    }
    reference = _take(fields, "processo_referencia")
    if reference is not None:
        if not isinstance(reference, str) or not cnj.NUMBER.fullmatch(reference):
            raise _refuse("processo.processo_referencia", "informe o número CNJ no formato NNNNNNN-DD.AAAA.J.TR.OOOO")
        classification["referenceProcess"] = reference
    subjects = []
    for index, subject in enumerate(fields.pop("assuntos", None) or []):
        if not isinstance(subject, dict) or set(subject) != {"codigo", "busca", "nome"}:
            raise _refuse(
                "processo.assuntos",
                f"o assunto {index + 1} deve ter exatamente codigo, busca e nome (o código CNJ, o texto da busca e o "
                "nome que o portal mostra)",
            )
        subjects.append({"search": subject["busca"], "code": subject["codigo"], "name": subject["nome"]})
    characteristics: dict[str, Any] = {
        "claimValue": _required_text(fields, "valor_causa", "processo.valor_causa", "processo"),
        "legalAid": bool(_take(fields, "justica_gratuita")),
        "injunction": bool(_take(fields, "tutela_liminar")),
    }
    priorities = fields.pop("prioridades", None) or []
    if priorities:
        field = catalog.field("processo.prioridades")
        labels = list(dict.fromkeys((option_of(field, label) if field else None) or label for label in priorities))
        if len(labels) == 1:
            characteristics["priority"] = labels[0]
        else:
            characteristics["priorities"] = labels
    flags = {}
    for key in list(fields):
        field_id = f"processo.{key}"
        if field_id in FLAG_FIELDS:
            value = fields.pop(key)
            if value is not None:
                flags[field_id] = value
    if flags:
        characteristics["flags"] = flags
    _leftovers(fields, "processo.", "processo")
    return {"classification": classification, "subjects": subjects, "characteristics": characteristics}


def _attorney(representative: dict[str, Any], where: str, pole: str) -> dict[str, Any]:
    fields = dict(representative)
    kind = _take(fields, "tipo") or "ADVOGADO"
    attorney = {
        "cpf": _required_text(fields, "cpf", "representante.cpf", where),
        "name": _required_text(fields, "nome", "representante.nome", where),
    }
    if folded(kind).startswith("advogad"):
        attorney["oabNumber"] = _required_text(fields, "oab_numero", "representante.oab_numero", where)
        attorney["oabState"] = _required_text(fields, "oab_uf", "representante.oab_uf", where).upper()
    if folded(kind) != "advogado":
        attorney["kind"] = kind
    social = _take(fields, "nome_social")
    if social is not None:
        attorney["socialName"] = social
    source = _take(fields, "aproveitar_de_processo")
    if source is not None:
        if not isinstance(source, str):
            raise _refuse("representante.aproveitar_de_processo", f"informe o número CNJ de origem ({where})")
        attorney["sourceProcess"] = source
    _leftovers(fields, "representante.", where)
    if pole != "ativo":
        attorney["pole"] = pole
    return attorney


def _address(data: dict[str, Any], where: str) -> dict[str, Any]:
    address = dict(data)
    result = {
        "cep": _required_text(address, "cep", "parte.endereco.cep", where),
        "numero": str(_take(address, "numero") or ""),
    }
    for key in ("complemento", "bairro", "logradouro", "correspondencia", "uf", "cidade"):
        value = _take(address, key)
        if value is not None:
            result[key] = value
    _leftovers(address, "parte.endereco.", where)
    return result


def _party(catalog: PortalCatalog, party: Party, where: str) -> tuple[dict[str, Any], bool]:
    fields = party.fields()
    approved_name = _required_text(fields, "nome", "parte.nome", where)
    type_label = folded(_take(fields, "tipo_pessoa") or ("Jurídica" if fields.get("cnpj") else "Física"))
    public = _take(fields, "orgao_publico") is True
    role = _take(fields, "papel")
    field_id = ROLE_FIELDS[party.polo]
    if role is None:
        role = {"ativo": "AUTOR", "passivo": "RÉU"}.get(party.polo)
    if role is None:
        raise _refuse(field_id, f"obrigatório ({where})")
    role = _role(catalog, field_id, role)
    if public:
        if type_label != "juridica" or party.polo == "ativo" or party.endereco:
            raise _refuse(
                "parte.orgao_publico", f"a associação direta do órgão requer polo passivo ou outros ({where})"
            )
        body = {
            "search": _required_text(fields, "orgao_publico_nome", "parte.orgao_publico_nome", where),
            "cnpj": _required_text(fields, "cnpj", "parte.cnpj", where),
            "name": approved_name,
        }
        if party.polo == "outros" or folded(role) != "reu":
            body["role"] = role
        _leftovers(fields, "parte.", where)
        return body, True
    person_kind = PERSON_TYPES.get(type_label)
    if person_kind is None:
        raise _refuse("parte.tipo_pessoa", f"informe um tipo oferecido pelo portal ({where})")
    item: dict[str, Any] = {
        "name": approved_name,
        "role": role,
        "pole": party.polo,
    }
    entry = {field_id: value for field_id in PERSON_ENTRY if (value := _take(fields, field_id[6:])) is not None}
    if entry:
        item.update({"entry": entry, "personKind": person_kind})
    special = (
        person_kind == "A" or entry.get("parte.nao_individualizada") is True or entry.get("parte.brasileiro") is False
    )
    if not special:
        identity = "cpf" if person_kind == "F" else "cnpj"
        item[identity] = _required_text(fields, identity, f"parte.{identity}", where)
    if party.endereco is not None:
        item["address"] = _address(party.endereco, f"{where}.endereco")
    scalars = {}
    for field_id, (form, _) in PARTY_SCALARS.items():
        value = _take(fields, field_id.removeprefix("parte."))
        if value is not None:
            person_type = {"F": "PF", "J": "PJ"}.get(person_kind)
            if form.person_type and form.person_type != person_type:
                raise _refuse(field_id, f"não se aplica a este tipo de pessoa ({where})")
            scalars[field_id] = value
    lists = {}
    for key in PARTY_LISTS:
        rows = fields.pop(key, None)
        if rows:
            lists[key] = rows if isinstance(rows, list) else [rows]
    if scalars:
        item["fields"] = scalars
    if lists:
        item["lists"] = lists
    _leftovers(fields, "parte.", where)
    return item, False


def _parties(catalog: PortalCatalog, parties: list[Party]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    extra_people = []
    bodies = []
    attorneys = []
    seen = set()
    for index, party in enumerate(parties):
        where = f"partes[{index}]"
        item, public = _party(catalog, party, where)
        tax_id = item.get("cpf") or item.get("cnpj") or ""
        role = item.get("role", "RÉU")
        identity = (party.polo, digits(tax_id) or folded(item["name"]), folded(role))
        if identity in seen:
            raise _refuse("parte.polo", f"parte repetida no mesmo polo e papel ({where})")
        seen.add(identity)
        if public:
            if party.polo == "passivo" and not result.get("passive"):
                result["passive"] = item
            else:
                bodies.append({**item, "pole": party.polo})
        elif party.polo == "ativo" and "author" not in result:
            if "cpf" in item:
                result["authorCpf"] = item.pop("cpf")
            elif "cnpj" in item:
                result["authorCnpj"] = item.pop("cnpj")
            item.pop("pole")
            if folded(item["role"]) == "autor":
                item.pop("role")
            result["author"] = item
        else:
            extra_people.append(item)
        for rep_index, representative in enumerate(party.representantes):
            rep = _attorney(representative, f"{where}.representantes[{rep_index}]", party.polo)
            if (
                rep.keys() & {"kind", "socialName", "sourceProcess"}
                or sum(other.polo == party.polo for other in parties) > 1
            ):
                if not tax_id:
                    raise _refuse(
                        "representante.cpf", f"a ficha exige identificar a parte vinculada por CPF ou CNPJ ({where})"
                    )
                rep["target"] = {"name": item["name"], "role": role, "taxId": tax_id}
            attorneys.append(rep)
    if "author" not in result:
        raise _refuse("parte.polo", "informe uma parte no polo ativo")
    if extra_people:
        result["people"] = extra_people
    if bodies:
        result["otherParticipants"] = [
            {k: v for k, v in body.items() if k != "pole" or v != "outros"} for body in bodies
        ]
    if len(attorneys) == 1:
        result["attorney"] = attorneys[0]
    elif attorneys:
        result["attorneys"] = attorneys
    return result


def _documents(request: FilingRequest, base_dir: Path) -> dict[str, Any] | None:
    if not request.documentos:
        return None
    main: dict[str, Any] | None = None
    supporting = []
    for index, document in enumerate(request.documentos):
        where = f"documentos[{index}]"
        fields = document.fields()
        item: dict[str, Any] = {}
        if document.arquivo:
            path = Path(document.arquivo).expanduser()
            item["path"] = str(path if path.is_absolute() else (base_dir / path).resolve())
        kind = _take(fields, "tipo")
        if kind is not None:
            item["type"] = kind
        elif not document.principal:
            raise _refuse("documento.tipo", f"obrigatório ({where})")
        description = _take(fields, "descricao")
        if description is not None:
            item["description"] = description
        number = _take(fields, "numero")
        if number is not None:
            item["number"] = number
        layout = _take(fields, "formato_principal")
        editor = _take(fields, "texto_editor")
        if layout is not None and not document.principal:
            raise _refuse("documento.formato_principal", f"aplica-se só à petição principal ({where})")
        if layout is not None and folded(layout) == folded(EDITOR_FORMAT):
            if not isinstance(editor, str) or not editor.strip() or document.arquivo:
                raise _refuse("documento.texto_editor", f"informe o texto do editor sem arquivo PDF ({where})")
            item["editor"] = editor
        elif editor is not None:
            raise _refuse("documento.texto_editor", f"escolha {EDITOR_FORMAT} na petição principal ({where})")
        confidential = _take(fields, "sigiloso")
        if confidential is not None:
            item["confidential"] = confidential
        _leftovers(fields, "documento.", where)
        if document.principal:
            main = item
        else:
            supporting.append(item)
    if main is None:
        raise _refuse("documento.arquivo", "marque um documento como principal")
    return {"main": main, "supporting": supporting}


def convert(request: FilingRequest, catalog: PortalCatalog, base_dir: Path) -> dict[str, Any]:
    """The payload of a request already checked against ``catalog``; ``InputError`` for what the engine does not
    cover."""
    payload: dict[str, Any] = {"portal": request.portal, **_processo(catalog, request.processo)}
    payload.update(_parties(catalog, request.partes))
    documents = _documents(request, base_dir)
    if documents is not None:
        payload["documents"] = documents
    return payload


def _print_options(options: dict[str, list[str]], offset: int) -> None:
    pairs = [(field, label) for field, labels in options.items() for label in labels]
    page: dict[str, list[str]] = {field: [] for field in options}
    shown = slice_budget(pairs, offset=offset, reserve=len(compact(page)))
    for field, label in shown:
        page[field].append(label)
    output = compact(page)
    if len(output) + 1 > BUDGET:
        raise InputError("O PJe retornou um rótulo que excede o limite de saída.")
    sys.stdout.write(output + "\n")
    if offset + len(shown) < len(pairs):
        sys.stderr.write(f"Há mais rótulos. Repita a consulta com --offset {offset + len(shown)}.\n")


def _print_subjects(result: dict[str, Any], offset: int) -> None:
    rows = [{"codigo": row["code"], "nome": row["name"], "caminho": row["path"]} for row in result["results"]]
    page = {"busca": result["search"], "pagina": result["page"], "total": result["total"], "resultados": []}
    shown = slice_budget(rows, offset=offset, reserve=len(compact(page)))
    output = compact({**page, "resultados": shown})
    if len(output) + 1 > BUDGET:
        raise InputError("O PJe retornou um assunto que excede o limite de saída.")
    sys.stdout.write(output + "\n")
    if offset + len(shown) < len(rows):
        sys.stderr.write(f"Há mais assuntos nesta página. Repita a consulta com --offset {offset + len(shown)}.\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pedido genérico de protocolo do PJe: valida, ou prepara o rascunho (nunca protocola)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    age_policy = argparse.ArgumentParser(add_help=False)
    age_policy.add_argument(
        "--max-option-age-days",
        type=int,
        default=DEFAULT_OPTION_AGE_DAYS,
        help="Dias até a cópia das opções passar a gerar avisos em vez de recusar valores (padrão: %(default)s).",
    )
    validate = commands.add_parser(
        "validate", parents=[age_policy], help="Confere o pedido contra o catálogo do portal (sem login)"
    )
    validate.add_argument("--request", required=True)
    options = commands.add_parser("options", help="Consulta opções de classificação e assuntos no PJe")
    options.add_argument("--portal", required=True)
    query = options.add_mutually_exclusive_group(required=True)
    query.add_argument("--materia")
    query.add_argument("--assunto", help="Busca por texto as linhas de assunto selecionáveis no rascunho indicado")
    options.add_argument("--jurisdicao", help="Inclui as classes disponíveis nessa jurisdição")
    options.add_argument("--run", type=Path, help="Rascunho vinculado para consultar opções das abas ou assuntos")
    options.add_argument("--page", type=int, help="Página de resultados de --assunto (padrão: 1)")
    options.add_argument("--offset", type=int, default=0, help="Continua uma lista cortada")
    for name in COMMANDS:
        command = commands.add_parser(
            name, parents=[age_policy], help=f"Grava DIR/pedido.json e roda a etapa {COMMANDS[name]}"
        )
        command.add_argument("--request", required=True)
        command.add_argument("--run", required=True, help="Pasta do run (pedido.json e checkpoint.json)")
    args = parser.parse_args(argv)
    if args.command == "options":
        if args.offset < 0:
            options.error("--offset deve ser maior ou igual a zero")
        if args.assunto is not None:
            if args.run is None:
                options.error("--assunto exige --run de um rascunho vinculado")
            if args.jurisdicao is not None:
                options.error("--jurisdicao exige --materia")
        elif args.page is not None:
            options.error("--page exige --assunto")
        try:
            catalog = catalog_of(args.portal)
            run.prepare_cli()
            if args.assunto is not None:
                result = run.filing_subject_options(
                    args.portal, args.run, args.assunto, args.page if args.page is not None else 1
                )
                _print_subjects(result, args.offset)
                return 0
            labels = run.filing_options(args.portal, args.materia, args.jurisdicao, args.run)
            priorities = catalog.field("processo.prioridades")
            if args.run is None and priorities is not None and priorities.options:
                labels[priorities.id] = list(priorities.options)
            _print_options(labels, args.offset)
        except (ValueError, JurisyncError) as error:
            run.cli_error(options, error)
        return 0
    request_path = Path(args.request).expanduser().resolve()
    try:
        data = json.loads(request_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"não foi possível ler o pedido: {error}")
    max_age = args.max_option_age_days
    if max_age < 0:
        parser.error("--max-option-age-days deve ser maior ou igual a zero")
    warnings: list[str] = []
    problems = request_problems(data, request_path.parent, warnings=warnings, max_option_age_days=max_age)
    if args.command == "validate" or problems:
        result: dict[str, Any] = {"ok": not problems, "problems": problems}
        if warnings:
            result["warnings"] = warnings
        print(json.dumps(result, ensure_ascii=False, indent=2))  # noqa: T201 - command-line output
        return 0 if not problems else 1
    run_dir = Path(args.run).expanduser().resolve()
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        run_request = run_dir / "pedido.json"
        for document in data.get("documentos", ()):
            if document.get("arquivo"):
                document["arquivo"] = str((request_path.parent / Path(document["arquivo"]).expanduser()).resolve())
        write_checkpoint(run_request, data)
        run.prepare_cli()
        result = run.run_stage(
            COMMANDS[args.command],
            request_path=str(run_request),
            checkpoint_path=str(run_dir / "checkpoint.json"),
        )
    except (ValueError, JurisyncError) as error:
        run.cli_error(parser, error)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))  # noqa: T201 - command-line output
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["COMMANDS", "convert", "main", "request_problems", "to_payload"]
