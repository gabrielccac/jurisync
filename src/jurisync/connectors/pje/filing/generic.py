"""The generic request of a PJe (JSF) portal as the local run's ``payload.json``, and its command line.

``to_payload`` checks the request against the portal's catalog (``core.filing.request.check_request``) and turns it
into the payload the current engine runs (``payload.py``). The engine covers part of what some fields allow (the
catalog's ``parcial``): one author, a natural person, as AUTOR; public bodies in the passive pole (as RÉU) and among
the other participants; one attorney (ADVOGADO) of the author; the author's CEP and number. Anything outside that is
refused with the reason (``InputError``), never dropped: every key of the request is either carried into the payload
or refused.

Command line (nothing is filed: the draft stops in Não Protocolados for the lawyer)::

    python -m jurisync.connectors.pje.filing.generic validate --request pedido.json
    python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --materia "DIREITO PREVIDENCIÁRIO"
    python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --run DIR --assunto "benefício"
    python -m jurisync.connectors.pje.filing.generic create-fill --request pedido.json --run DIR
    python -m jurisync.connectors.pje.filing.generic verify --request pedido.json --run DIR

``validate`` prints ``{"ok": ..., "problems": [...]}`` plus ``warnings`` when applicable and opens no session.
``create-fill`` and ``verify`` write
``DIR/payload.json`` and run the stage of the same run (``create-fill``, ``status-check``) with ``DIR/checkpoint.json``.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing import run
from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.connectors.pje.filing.payload import FLAG_FIELDS, validate_fill_payload
from jurisync.core.errors import InputError, JurisyncError
from jurisync.core.filing.catalog import PortalCatalog
from jurisync.core.filing.request import (
    DEFAULT_OPTION_AGE_DAYS,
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
    problems = check_request(catalog, data, warnings=warnings, max_option_age_days=max_option_age_days)
    if problems:
        return problems
    try:
        _engine_payload(parse_request(data), catalog, Path(base_dir))
    except InputError as error:
        return [str(error)]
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
    if len(priorities) > 1:
        raise _refuse("processo.prioridades", "o motor atual marca uma prioridade por pedido; informe só uma")
    if priorities:
        field = catalog.field("processo.prioridades")
        characteristics["priority"] = (option_of(field, priorities[0]) if field else None) or priorities[0]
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


def _person_type(party: Party, fields: dict[str, Any], expected: str, where: str) -> None:
    value = _take(fields, "tipo_pessoa")
    if value is not None and folded(value) != folded(expected):
        raise _refuse("parte.tipo_pessoa", f"o motor atual só prepara pessoa {expected.lower()} no polo {party.polo}")


def _attorney(representantes: list[dict[str, Any]], where: str) -> dict[str, str] | None:
    if not representantes:
        return None
    if len(representantes) > 1:
        raise _refuse(
            "representante.tipo",
            f"informe até um advogado por pedido ({where}). "
            "O Jurisync ainda não preenche os demais: deixe para o advogado na revisão.",
        )
    fields = dict(representantes[0])
    rep_where = f"{where}.representantes[0]"
    kind = _take(fields, "tipo")
    if kind is not None and folded(kind) != "advogado":
        raise _refuse("representante.tipo", f"o motor atual só associa ADVOGADO ({rep_where})")
    attorney = {
        "cpf": _required_text(fields, "cpf", "representante.cpf", rep_where),
        "name": _required_text(fields, "nome", "representante.nome", rep_where),
        "oabNumber": _required_text(fields, "oab_numero", "representante.oab_numero", rep_where),
        "oabState": _required_text(fields, "oab_uf", "representante.oab_uf", rep_where).upper(),
    }
    _leftovers(fields, "representante.", rep_where)
    return attorney


def _author(catalog: PortalCatalog, party: Party, where: str) -> dict[str, Any]:
    fields = party.fields()
    _person_type(party, fields, "Física", where)
    if _take(fields, "orgao_publico"):
        raise _refuse("parte.orgao_publico", f"o polo ativo só aceita o autor pessoa física ({where})")
    role = _take(fields, "papel")
    if role is not None and folded(_role(catalog, "parte.papel_polo_ativo", role)).upper() not in AUTHOR_ROLES:
        raise _refuse("parte.papel_polo_ativo", f"o motor atual só prepara o autor no papel AUTOR ({where})")
    cpf = _required_text(fields, "cpf", "parte.cpf", where)
    author: dict[str, Any] = {"name": _required_text(fields, "nome", "parte.nome", where)}
    _leftovers(fields, "parte.", where)
    if party.endereco is not None:
        address = dict(party.endereco)
        address_where = f"{where}.endereco"
        if _take(address, "complemento") is not None:
            raise _refuse("parte.endereco.complemento", f"o complemento ainda não é conferido no PJe ({address_where})")
        author["address"] = {
            "cep": _required_text(address, "cep", "parte.endereco.cep", address_where),
            "numero": str(_take(address, "numero") or ""),
        }
        _leftovers(address, "parte.endereco.", address_where)
    result: dict[str, Any] = {"authorCpf": cpf, "author": author}
    attorney = _attorney(party.representantes, where)
    if attorney is not None:
        result["attorney"] = attorney
    return result


def _public_body(catalog: PortalCatalog, party: Party, where: str) -> dict[str, Any]:
    fields = party.fields()
    _person_type(party, fields, "Jurídica", where)
    if _take(fields, "orgao_publico") is not True:
        raise _refuse(
            "parte.orgao_publico", f"o polo {party.polo} só aceita órgão público (orgao_publico: true) ({where})"
        )
    if party.endereco or party.representantes:
        raise _refuse(
            "parte.endereco", f"o motor atual não associa endereço nem representante de órgão público ({where})"
        )
    body = {
        "search": _required_text(fields, "orgao_publico_nome", "parte.orgao_publico_nome", where),
        "cnpj": _required_text(fields, "cnpj", "parte.cnpj", where),
        "name": _required_text(fields, "nome", "parte.nome", where),
    }
    role = _take(fields, "papel")
    if party.polo == "passivo":
        if role is not None and folded(role).upper() not in PASSIVE_ROLES:
            raise _refuse("parte.papel_polo_passivo", f"o motor atual só associa órgão público como RÉU ({where})")
    else:
        if role is None:
            raise _refuse("parte.papel_outros", f"informe a participação do órgão ({where})")
        body = {"role": _role(catalog, "parte.papel_outros", role), **body}
    _leftovers(fields, "parte.", where)
    return body


def _parties(catalog: PortalCatalog, parties: list[Party]) -> dict[str, Any]:
    active = [(index, party) for index, party in enumerate(parties) if party.polo == "ativo"]
    if len(active) != 1:
        raise _refuse("parte.polo", f"o motor atual prepara exatamente um autor no polo ativo (há {len(active)})")
    passive = [(index, party) for index, party in enumerate(parties) if party.polo == "passivo"]
    if len(passive) > 1:
        raise _refuse("parte.polo", f"o motor atual associa um órgão público no polo passivo (há {len(passive)})")
    index, author = active[0]
    result = _author(catalog, author, f"partes[{index}]")
    if passive:
        index, party = passive[0]
        result["passive"] = _public_body(catalog, party, f"partes[{index}]")
    others = [
        _public_body(catalog, party, f"partes[{index}]")
        for index, party in enumerate(parties)
        if party.polo == "outros"
    ]
    if others:
        result["otherParticipants"] = others
    return result


def _documents(request: FilingRequest, base_dir: Path) -> dict[str, Any] | None:
    if not request.documentos:
        return None
    main: dict[str, Any] | None = None
    supporting = []
    for index, document in enumerate(request.documentos):
        where = f"documentos[{index}]"
        fields = document.fields()
        path = Path(document.arquivo).expanduser()
        item: dict[str, Any] = {"path": str(path if path.is_absolute() else (base_dir / path).resolve())}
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
        if layout is not None and (not document.principal or folded(layout) != "arquivo pdf"):
            raise _refuse(
                "documento.formato_principal", f"o motor atual só junta a petição principal como Arquivo PDF ({where})"
            )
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
            name, parents=[age_policy], help=f"Grava DIR/payload.json e roda a etapa {COMMANDS[name]}"
        )
        command.add_argument("--request", required=True)
        command.add_argument("--run", required=True, help="Pasta do run (payload.json e checkpoint.json)")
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
        payload = to_payload(data, request_path.parent, max_option_age_days=max_age)
        run_dir.mkdir(parents=True, exist_ok=True)
        payload_path = run_dir / "payload.json"
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        payload_path.write_text(text, encoding="utf-8", newline="\n")
        run.prepare_cli()
        result = run.run_stage(
            COMMANDS[args.command],
            payload_path=str(payload_path),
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
