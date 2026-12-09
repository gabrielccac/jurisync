"""Local runs of the PJe-JT draft flow, for the live harness: ``create-fill``, ``verify``, ``delete`` and ``options``.

A run lives in a folder (``--run-dir``): ``checkpoint.json`` is the ``PreparationContext`` (the same
``CheckpointContext`` the PJe 1.x runs use), ``filing-steps.json`` the timeline, ``artifacts/`` the run's PDFs (each
pinned by its bytes) and ``report.json`` the last verification. ``create-fill`` creates the draft (once: the creation
is reserved before the POST and the ID bound right after) and runs every phase still open; run again, it resumes.
``verify`` only reads; ``delete`` removes the run's draft (or ``--draft-id``) from Não Protocolados; ``options`` lists
jurisdictions, classes and subjects, read-only, to write a payload.

    python -m jurisync.connectors.pje.kz_filing create-fill --payload payload.json --run-dir RUN [--env-file .env]
    python -m jurisync.connectors.pje.kz_filing verify --run-dir RUN
    python -m jurisync.connectors.pje.kz_filing delete --run-dir RUN        (or --draft-id N --portal trt5-1g)
    python -m jurisync.connectors.pje.kz_filing options --portal trt5-1g [--jurisdicao Salvador --classe ATOrd]

Nothing here signs or files: the protocol stays with the lawyer, in the portal.
"""

import argparse
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.adapter import StoredArtifacts
from jurisync.connectors.pje.filing.checkpoint import now, write_checkpoint
from jurisync.connectors.pje.filing.local import CheckpointContext, CreationAmbiguous, LocalArtifacts
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.connectors.pje.kz_filing.adapter import MAX_DOCUMENT_BYTES, KzFilingAdapter, folded
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.plan import PORTALS, check_payload, plan_from_spec, spec_from_payload
from jurisync.core import credentials, errors, file_lock
from jurisync.core.errors import InputError, JurisyncError
from jurisync.core.http import enable_request_logging
from jurisync.core.mcp import sanitize_diagnostics
from jurisync.customers import load_env_file

STAGES = ("create-fill", "verify", "delete", "options")
CHECKPOINT = "checkpoint.json"
MAX_ERROR = 600
MAX_OPTIONS = 200

Login = Callable[[str], Any]


def new_login(portal: str) -> Any:
    """A dedicated login of the portal by its configured method; the credentials are sent once."""
    from jurisync.connectors.pje.process import authenticate

    return authenticate(portal, retry_flow=False)[0]


@contextmanager
def _session(portal: str, login: Login) -> Iterator[Any]:
    session = login(portal)
    try:
        yield session
    finally:
        close = getattr(session, "close", None)
        if callable(close):
            close()


def _tenant() -> str:
    return credentials.tenant() or "local"


def _load_payload(path: str | None) -> dict:
    if not path:
        raise InputError("--payload é obrigatório nesta etapa.")
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise InputError("O payload não pôde ser lido como JSON.") from None
    check_payload(payload)
    return payload


def _read_checkpoint(path: Path) -> dict[str, Any] | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _context(checkpoint: dict, path: Path, stage: str) -> CheckpointContext:
    timeline = StepTimeline(path.with_name("filing-steps.json"), stage)
    return CheckpointContext(checkpoint, lambda data: write_checkpoint(path, data), timeline)


def error_line(error: BaseException) -> str:
    if not isinstance(error, JurisyncError):
        return type(error).__name__
    line = f"{type(error).__name__}: [{error.code}] {error} Próximo passo: {error.next_step}"
    return sanitize_diagnostics(line)[:MAX_ERROR]


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    try:
        with file_lock.locked(path, wait=0):
            yield
    except file_lock.LockBusy:
        raise InputError("Outra execução está usando esta pasta agora; aguarde ela terminar.") from None


def create_fill(payload_path: str | None, run_dir: str, *, login: Login = new_login) -> dict[str, Any]:
    payload = _load_payload(payload_path)
    folder = Path(run_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / CHECKPOINT
    tenant = _tenant()
    with _locked(path):
        local = LocalArtifacts(folder / "artifacts", tenant)
        spec = spec_from_payload(payload, Path(payload_path or ".").resolve().parent, local.put, tenant=tenant)
        plan = plan_from_spec(spec)  # every rule of the flow, before any login
        checkpoint = _read_checkpoint(path) or {"runId": folder.name, "createdAt": now()}
        if checkpoint.get("portal", plan.portal) != plan.portal or checkpoint.get("tenant", tenant) != tenant:
            raise InputError("Esta execução pertence a outro portal ou escritório; use uma nova pasta.")
        if checkpoint.get("draftHash", spec.draft_hash) != spec.draft_hash:
            raise InputError("O payload mudou depois que esta execução começou; use uma nova pasta.")
        if checkpoint.get("creating") and not checkpoint.get("draftId"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
        checkpoint.update(portal=plan.portal, tenant=tenant, draftHash=spec.draft_hash)
        context = _context(checkpoint, path, "create-fill")
        checkpoint.update(status="running", pid=os.getpid(), startedAt=now(), error=None)
        context.save()
        try:
            with _session(plan.portal, login) as session:
                adapter = KzFilingAdapter(
                    KzFilingApi(session, plan.portal), StoredArtifacts(local.store, max_bytes=MAX_DOCUMENT_BYTES)
                )
                try:
                    report = adapter.run(plan, context)
                finally:
                    if adapter.report:
                        write_checkpoint(folder / "report.json", adapter.report)
        except BaseException as error:
            ambiguous = checkpoint.get("creating") and not checkpoint.get("draftId")
            if ambiguous and isinstance(error, Exception) and not isinstance(error, CreationAmbiguous):
                stop = CreationAmbiguous("O PJe não respondeu à criação do rascunho; ele pode ter sido criado.")
                checkpoint.update(status="failed", error=error_line(stop))
                context.save()
                raise stop from None
            checkpoint.update(
                status="failed" if isinstance(error, Exception) else "interrupted", error=error_line(error)
            )
            context.save()
            raise
        checkpoint.update(status="complete", error=None)
        context.save()
    return {"draftId": checkpoint.get("draftId"), "completed": sorted(checkpoint.get("completed", {})), **report}


def verify(payload_path: str | None, run_dir: str, *, login: Login = new_login) -> dict[str, Any]:
    payload = _load_payload(payload_path)
    folder = Path(run_dir)
    checkpoint = _read_checkpoint(folder / CHECKPOINT) or {}
    draft = checkpoint.get("draftId")
    if not draft:
        raise InputError("Esta execução não tem rascunho no PJe.")
    tenant = _tenant()
    local = LocalArtifacts(folder / "artifacts", tenant)
    spec = spec_from_payload(payload, Path(payload_path or ".").resolve().parent, local.put, tenant=tenant)
    plan = plan_from_spec(spec)
    with _session(plan.portal, login) as session:
        report = KzFilingAdapter(KzFilingApi(session, plan.portal)).verify(plan, str(draft))
    write_checkpoint(folder / "report.json", report)
    return report


def delete(run_dir: str | None, draft_id: str | None, portal: str | None, *, login: Login = new_login) -> dict:
    checkpoint: dict[str, Any] = {}
    path = Path(run_dir) / CHECKPOINT if run_dir else None
    if path is not None:
        checkpoint = _read_checkpoint(path) or {}
    draft = draft_id or checkpoint.get("draftId")
    key = portal or checkpoint.get("portal")
    if not draft:
        raise InputError("Informe --draft-id ou uma --run-dir com rascunho criado.")
    if key not in PORTALS:
        raise InputError("A exclusão de rascunhos do PJe-JT só atende o TRT5 1º grau (trt5-1g).")
    if checkpoint.get("draftId") and draft_id and str(draft_id) != str(checkpoint["draftId"]):
        raise InputError("O --draft-id não é o rascunho desta execução.")
    with _session(str(key), login) as session:
        result = KzFilingAdapter(KzFilingApi(session, str(key))).delete(str(draft))
    if path is not None and checkpoint.get("draftId"):
        checkpoint.update(status="deleted", deletedAt=now())
        write_checkpoint(path, checkpoint)
    return result


def options(
    portal: str | None, jurisdiction: str | None, judicial_class: str | None, search: str | None, *, login=None
):
    """Read-only lists to write a payload: jurisdictions; with one, its classes; with both, the subjects."""
    key = portal or "trt5-1g"
    if key not in PORTALS:
        raise InputError("O preparo de rascunho do PJe-JT só atende o TRT5 1º grau (trt5-1g).")
    with _session(key, login or new_login) as session:
        api = KzFilingApi(session, key)
        found = api.jurisdictions()
        result: dict[str, Any] = {"jurisdicoes": [{"id": i.get("id"), "descricao": i.get("descricao")} for i in found]}
        if jurisdiction is None:
            return result
        chosen = _pick(found, jurisdiction, ("descricao",))
        classes = api.classes(chosen["id"])
        result["classes"] = [{k: i.get(k) for k in ("id", "sigla", "codigo", "descricao")} for i in classes]
        if judicial_class is None:
            return result
        klass = _pick(classes, judicial_class, ("sigla", "codigo", "descricao"))
        subjects = api.subjects(chosen["id"], klass["id"])
        result["tiposParte"] = api.party_types(klass["id"])
        wanted = folded(search) if search else ""
        result["assuntos"] = [
            {k: i.get(k) for k in ("id", "codigo", "descricao", "assuntoCompleto", "podeAdicionarAoProcesso")}
            for i in subjects
            if wanted in folded(i.get("assuntoCompleto") or i.get("descricao"))
        ][:MAX_OPTIONS]
        result["tipoPeticaoInicial"] = api.initial_petition_type()
        return result


def _pick(items: list[dict], wanted: str, keys: tuple[str, ...]) -> dict:
    if wanted.isdigit():
        found = [item for item in items if str(item.get("id")) == wanted]
    else:
        found = [item for item in items if any(folded(item.get(key)) == folded(wanted) for key in keys)]
    if len(found) != 1:
        raise InputError("A opção informada não foi encontrada (ou é ambígua) no PJe.")
    return found[0]


def run_stage(stage: str, args: argparse.Namespace, *, login: Login = new_login) -> Any:
    if stage == "create-fill":
        if not args.run_dir:
            raise InputError("--run-dir é obrigatório.")
        return create_fill(args.payload, args.run_dir, login=login)
    if stage == "verify":
        if not args.run_dir:
            raise InputError("--run-dir é obrigatório.")
        return verify(args.payload, args.run_dir, login=login)
    if stage == "delete":
        return delete(args.run_dir, args.draft_id, args.portal, login=login)
    if stage == "options":
        return options(args.portal, args.jurisdicao, args.classe, args.search, login=login)
    raise InputError("Etapa desconhecida.")


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(description="Prepara um rascunho de petição inicial no PJe-JT (nunca protocola)")
    found.add_argument("stage", choices=STAGES)
    found.add_argument("--payload")
    found.add_argument("--run-dir")
    found.add_argument("--draft-id")
    found.add_argument("--portal")
    found.add_argument("--jurisdicao")
    found.add_argument("--classe")
    found.add_argument("--search")
    found.add_argument(
        "--env-file", help="Arquivo .env com o login do portal (padrão: JURISYNC_ENV_FILE ou o .env do usuário)"
    )
    return found


def main(argv: list[str] | None = None) -> None:
    cli = parser()
    args = cli.parse_args(argv)
    load_env_file(Path(args.env_file) if args.env_file else None)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    enable_request_logging()
    try:
        result = run_stage(args.stage, args)
    except JurisyncError as error:
        problem = errors.describe(error)
        assert problem is not None
        cli.exit(1, errors.render("PJe-JT draft", problem, sanitize_diagnostics) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
