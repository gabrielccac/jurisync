"""Valida pedidos JSF, consulta opções e prepara ou relê o rascunho pelo terminal."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing import run
from jurisync.connectors.pje.filing.checkpoint import write_checkpoint
from jurisync.connectors.pje.filing.projection import catalog_of, plan_from_request
from jurisync.core.errors import InputError, JurisyncError
from jurisync.core.filing.request import (
    DEFAULT_OPTION_AGE_DAYS,
)
from jurisync.core.responses import BUDGET, compact, slice_budget

# The CLI's commands and the run stage each one runs.
COMMANDS = {"create-fill": "create-fill", "verify": "status-check"}


def request_problems(
    data: Any,
    base_dir: Path | str = ".",
    *,
    warnings: list[str] | None = None,
    max_option_age_days: int = DEFAULT_OPTION_AGE_DAYS,
) -> list[str]:
    """Every problem of the request: its shape and its fields against the portal's catalog, then what the engine does
    not cover. Opens no file and no session."""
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
        checkpoint = run_dir / "checkpoint.json"
        saved = run._read_checkpoint(str(checkpoint)) if args.command == "create-fill" else None
        if saved and (saved.get("draftId") or saved.get("creating")):
            raise InputError("A execução já tem checkpoint. Use a etapa fill para retomar o rascunho.")
        if args.command == "create-fill":
            write_checkpoint(run_request, data)
        else:
            # A releitura não substitui o pedido associado ao checkpoint.
            run_request = request_path
        run.prepare_cli()
        result = run.run_stage(
            COMMANDS[args.command],
            request_path=str(run_request),
            checkpoint_path=str(checkpoint),
        )
    except (ValueError, JurisyncError) as error:
        run.cli_error(parser, error)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))  # noqa: T201 - command-line output
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["main", "request_problems"]
