"""Local runs of the PJe-JT draft flow, for the live harness: ``create-fill``, ``verify``, ``delete`` and ``options``.

A run lives in a folder (``--run-dir``): ``checkpoint.json`` is the ``PreparationContext`` (the same
``CheckpointContext`` the PJe 1.x runs use), ``filing-steps.json`` the timeline, ``artifacts/`` the run's PDFs (each
pinned by its bytes) and ``report.json`` the last verification. ``create-fill`` creates the draft (once: the creation
is reserved before the POST and the ID bound right after) and runs every phase still open; run again, it resumes.
``verify`` only reads; ``delete`` removes the run's draft (or ``--draft-id``) from Não Protocolados; ``options`` lists
jurisdictions, classes and subjects, read-only, to write a request.

    python -m jurisync.connectors.pje.kz_filing create-fill --request pedido.json --run-dir RUN [--env-file .env]
    python -m jurisync.connectors.pje.kz_filing verify --run-dir RUN
    python -m jurisync.connectors.pje.kz_filing delete --run-dir RUN        (or --draft-id N --portal trt5-1g)
    python -m jurisync.connectors.pje.kz_filing options --portal trt5-1g [--jurisdicao Salvador --classe ATOrd]

Nothing here signs or files: the protocol stays with the lawyer, in the portal.
"""

import argparse
import hashlib
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.adapter import StoredArtifacts
from jurisync.connectors.pje.filing.checkpoint import now, write_checkpoint
from jurisync.connectors.pje.filing.local import CheckpointContext, CreationAmbiguous, LocalArtifacts
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.connectors.pje.kz_filing.adapter import MAX_DOCUMENT_BYTES, KzFilingAdapter, folded
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.catalog import DEFAULT_PORTAL, PORTAL_REQUIRED, PORTALS, build_catalog
from jurisync.connectors.pje.kz_filing.paths import ACT_TYPES, BINDINGS, PathFields
from jurisync.connectors.pje.kz_filing.projection import plan_from_request
from jurisync.core import credentials, errors, file_lock
from jurisync.core.errors import InputError, JurisyncError, NotFound
from jurisync.core.filing import ArtifactRef
from jurisync.core.http import enable_request_logging
from jurisync.core.mcp import sanitize_diagnostics
from jurisync.core.responses import compact, slice_budget
from jurisync.customers import load_env_file

STAGES = ("validate", "create-fill", "verify", "delete", "options")
CHECKPOINT = "checkpoint.json"
MAX_ERROR = 600
MAX_OPTIONS = 200

Login = Callable[[str], Any]
HTML_NAME = "peticao.html"


def _html_bytes(text: str) -> bytes:
    return "".join(f"<p>{escape(line)}</p>" for line in text.splitlines()).encode("utf-8")


class KzArtifacts(LocalArtifacts):
    def put_html(self, text: str) -> ArtifactRef:
        content = _html_bytes(text)
        digest = hashlib.sha256(content).hexdigest()
        known = self._known()
        key = f"{digest}|{HTML_NAME}"
        if key in known:
            try:
                artifact = self.store.stat(self.tenant, known[key])
            except FileNotFoundError:
                artifact = None
            if artifact and artifact.sha256 == digest and artifact.pages is None:
                return ArtifactRef(artifact_id=artifact.id, sha256=digest, size_bytes=artifact.size, pages=1)
        artifact = self.store.put(self.tenant, HTML_NAME, BytesIO(content), pdf=False)
        known[key] = artifact.id
        write_checkpoint(self.index, known)
        # A minuta editável é um só documento e sua paginação ocorre no PJe.
        return ArtifactRef(artifact_id=artifact.id, sha256=digest, size_bytes=artifact.size, pages=1)


class KzStoredArtifacts(StoredArtifacts):
    def resolve(self, tenant: str, ref: ArtifactRef) -> tuple[str, bytes]:
        try:
            artifact = self.store.stat(tenant, ref.artifact_id)
        except FileNotFoundError:
            raise NotFound("Um documento do protocolo não foi encontrado ou expirou.") from None
        if artifact.pages is not None:
            return super().resolve(tenant, ref)
        if (artifact.name, artifact.sha256, artifact.size) != (HTML_NAME, ref.sha256, ref.size_bytes):
            raise InputError("O conteúdo do editor não confere com o documento da execução.")
        _, stream = self.store.get(tenant, ref.artifact_id)
        with stream:
            return artifact.name, stream.read(MAX_DOCUMENT_BYTES + 1)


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


def _load_request(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise InputError("O pedido não pôde ser lido como JSON.") from None
    if not isinstance(data, dict):
        raise InputError("O pedido precisa ser um objeto JSON.")
    return data


def _resolve_pdf(local: KzArtifacts, path: Path) -> ArtifactRef:
    if path.suffix.lower() != ".pdf" or not path.is_file() or path.stat().st_size > MAX_DOCUMENT_BYTES:
        raise InputError("Cada documento precisa ser um PDF existente dentro do limite de tamanho.")
    return local.put(path)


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


def create_fill(request_path: str | None, run_dir: str, *, login: Login = new_login) -> dict[str, Any]:
    path = Path(request_path).expanduser().resolve() if request_path else Path(run_dir) / "pedido.json"
    return _create_fill(_load_request(path), path.parent, run_dir, login=login)


def _create_fill(request: dict, base: Path, run_dir: str, *, login: Login) -> dict[str, Any]:
    folder = Path(run_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / CHECKPOINT
    tenant = _tenant()
    with _locked(path):
        checkpoint = _read_checkpoint(path) or {"runId": folder.name, "createdAt": now()}
        portal = request.get("portal")
        if checkpoint.get("portal", portal) != portal or checkpoint.get("tenant", tenant) != tenant:
            raise InputError("Esta execução pertence a outro portal ou escritório; use uma nova pasta.")
        if checkpoint.get("creating") and not checkpoint.get("draftId"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
        local = KzArtifacts(folder / "artifacts", tenant)
        plan = plan_from_request(
            request, base, tenant=tenant, resolve=lambda path: _resolve_pdf(local, path), resolve_html=local.put_html
        )
        assert plan is not None
        if problem := build_catalog(plan.portal).write_problem():
            raise InputError(problem)
        if checkpoint.get("draftHash", plan.content_hash) != plan.content_hash:
            raise InputError("O pedido mudou depois que esta execução começou; use uma nova pasta.")
        checkpoint.update(portal=plan.portal, tenant=tenant, draftHash=plan.content_hash)
        checkpoint["anexosFixados"] = [doc.artifact.model_dump(mode="json") for doc in (plan.main, *plan.attachments)]
        context = _context(checkpoint, path, "create-fill")
        checkpoint.update(status="running", pid=os.getpid(), startedAt=now(), error=None)
        context.save()
        try:
            with _session(plan.portal, login) as session:
                adapter = KzFilingAdapter(
                    KzFilingApi(session, plan.portal), KzStoredArtifacts(local.store, max_bytes=MAX_DOCUMENT_BYTES)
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


def verify(request_path: str | None, run_dir: str, *, login: Login = new_login) -> dict[str, Any]:
    path = Path(request_path).expanduser().resolve() if request_path else Path(run_dir) / "pedido.json"
    return _verify(_load_request(path), path.parent, run_dir, login=login)


def _verify(request: dict, base: Path, run_dir: str, *, login: Login) -> dict[str, Any]:
    folder = Path(run_dir)
    path = folder / CHECKPOINT
    if not path.is_file():
        raise InputError("Esta execução não tem rascunho no PJe.")
    with _locked(path):
        checkpoint = _read_checkpoint(path) or {}
        draft = checkpoint.get("draftId")
        if not draft:
            raise InputError("Esta execução não tem rascunho no PJe.")
        tenant = _tenant()
        if checkpoint.get("portal") != request.get("portal") or checkpoint.get("tenant") != tenant:
            raise InputError("O pedido ou o escritório não corresponde ao rascunho desta execução.")
        if "anexosFixados" in checkpoint:
            refs = iter(ArtifactRef.model_validate(data) for data in checkpoint["anexosFixados"])

            def resolve_pdf(_: Path) -> ArtifactRef:
                if (ref := next(refs, None)) is None:
                    raise InputError("Os anexos do pedido divergem dos metadados fixados.")
                return ref

            def resolve_html(text: str) -> ArtifactRef:
                ref = resolve_pdf(Path(HTML_NAME))
                if hashlib.sha256(_html_bytes(text)).hexdigest() != ref.sha256:
                    raise InputError("O texto do editor mudou depois que esta execução começou.")
                return ref

            plan = plan_from_request(request, base, tenant=tenant, resolve=resolve_pdf, resolve_html=resolve_html)
            if next(refs, None) is not None:
                raise InputError("Os anexos do pedido divergem dos metadados fixados.")
        else:
            local = KzArtifacts(folder / "artifacts", tenant)
            plan = plan_from_request(
                request,
                base,
                tenant=tenant,
                resolve=lambda path: _resolve_pdf(local, path),
                resolve_html=local.put_html,
            )
        assert plan is not None
        if checkpoint.get("draftHash") != plan.content_hash:
            raise InputError("O pedido não corresponde ao rascunho desta execução.")
        with _session(plan.portal, login) as session:
            report = KzFilingAdapter(KzFilingApi(session, plan.portal)).verify(plan, str(draft))
        report["camposCadastroAlterados"] = checkpoint.get("camposCadastroAlterados", [])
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
        raise InputError(PORTAL_REQUIRED)
    if checkpoint.get("tenant") not in (None, _tenant()):
        raise InputError("O rascunho pertence a outro escritório.")
    if portal and checkpoint.get("portal") not in (None, portal):
        raise InputError("O --portal não corresponde ao rascunho desta execução.")
    if checkpoint.get("draftId") and draft_id and str(draft_id) != str(checkpoint["draftId"]):
        raise InputError("O --draft-id não é o rascunho desta execução.")
    with _session(str(key), login) as session:
        result = KzFilingAdapter(KzFilingApi(session, str(key))).delete(str(draft))
    if path is not None and checkpoint.get("draftId"):
        checkpoint.update(status="deleted", deletedAt=now())
        write_checkpoint(path, checkpoint)
    return result


def options(
    portal: str | None,
    jurisdiction: str | None,
    judicial_class: str | None,
    search: str | None,
    *,
    login: Login = new_login,
    draft_id: str | None = None,
    offset: int = 0,
):
    """Read-only lists to write a request: jurisdictions; with one, its classes; with both, the subjects."""
    key = portal or DEFAULT_PORTAL
    if key not in PORTALS:
        raise InputError(PORTAL_REQUIRED)
    if (judicial_class and not jurisdiction) or (search is not None and not judicial_class):
        raise InputError("Informe a jurisdição para consultar classes e a classe para buscar assuntos.")
    if offset < 0:
        raise InputError("--offset deve ser maior ou igual a zero.")
    if draft_id is not None and (not draft_id.isascii() or not draft_id.isdigit()):
        raise InputError("O número do rascunho é só dígitos.")
    with _session(key, login) as session:
        api = KzFilingApi(session, key)
        found = api.jurisdictions()
        result: dict[str, Any] = {"jurisdicoes": [{"id": i.get("id"), "descricao": i.get("descricao")} for i in found]}
        result["prioridades"] = [row["descricao"] for row in api.priorities() if row.get("ativo", True)]
        if draft_id is not None:
            if not api.pending(draft_id):
                raise InputError("O rascunho indicado não está em Não Protocolados.")
            result["tiposAnexo"] = [{"id": n, "nome": label} for n, label in api.attachment_types(draft_id).items()]
        if jurisdiction is None:
            return result
        chosen = _pick(found, jurisdiction, ("descricao",))
        classes = api.classes(chosen["id"])
        class_keys = ("id", "sigla", "codigo", "descricao", "requerProcessoReferenciaCodigo")
        if api.config.instance == "2g":
            class_keys += ("podeIncluirAutoridade",)
        result["classes"] = [{k: i.get(k) for k in class_keys} for i in classes]
        if judicial_class is None:
            return result
        klass = _pick(classes, judicial_class, ("sigla", "codigo", "descricao"))
        if api.config.instance == "2g" and api.is_mandamus(str(klass["codigo"])):
            result["tiposAto"] = list(ACT_TYPES.values())
        subjects = api.subjects(chosen["id"], klass["id"])
        result["tiposParte"] = api.party_types(klass["id"])
        result["tiposTerceiro"] = (
            api.json("/dominio/tiposparte", params={"apenasTerceiros": "true"}, label="PJe tipos de terceiros") or []
        )
        wanted = folded(search) if search else ""
        result["tipoPeticaoInicial"] = api.initial_petition_type()
        rows = [
            {
                **{
                    key: i.get(key)
                    for key in ("id", "codigo", "descricao", "assuntoCompleto", "podeAdicionarAoProcesso")
                },
                "nome": i["descricao"],
            }
            for i in subjects
            if i.get("podeAdicionarAoProcesso") is True
            and any(wanted in folded(i.get(key)) for key in ("codigo", "descricao", "assuntoCompleto"))
        ]
        result["assuntos"] = []
        result["totalAssuntos"] = len(rows)
        page = slice_budget(rows[: offset + MAX_OPTIONS], offset=offset, reserve=len(compact(result)) + 128)
        result["assuntos"] = page
        if offset + len(page) < len(rows):
            result["proximoOffset"] = offset + len(page)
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
    if args.request and stage not in {"validate", "create-fill", "verify"}:
        raise InputError("--request só se aplica a validate, create-fill e verify.")
    if stage == "validate":
        if not args.request:
            raise InputError("validate exige --request.")
        plan_from_request(_load_request(Path(args.request).expanduser()))
        return {"ok": True, "problems": []}
    if stage in {"create-fill", "verify"}:
        if not args.run_dir:
            raise InputError("--run é obrigatório.")
        operation = create_fill if stage == "create-fill" else verify
        return operation(args.request, args.run_dir, login=login)
    if stage == "delete":
        return delete(args.run_dir, args.draft_id, args.portal, login=login)
    if stage == "options":
        if args.field:
            bind = BINDINGS.get(args.field)
            if bind is None or bind.domain is None:
                raise InputError("O campo informado não tem um domínio consultável por --field.")
            key = args.portal or DEFAULT_PORTAL
            if key not in PORTALS:
                raise InputError(PORTAL_REQUIRED)
            with _session(key, login) as session:
                engine = PathFields(KzFilingApi(session, key))
                row: dict[str, Any] = {}
                if args.uf:
                    row["estado"] = row["ufNascimento"] = engine.expected("parte.endereco.uf", args.uf, {})
                    row["processoJT"] = {"municipio": {"idEstado": row["estado"]["id"]}}
                rows = engine.options(bind.domain, args.search or "", row)
            choices = [{key: item[key] for key in bind.domain.keys if key in item} for item in rows]
            if args.search:
                choices = [
                    item for item in choices if any(folded(args.search) in folded(str(v)) for v in item.values())
                ]
            if args.offset < 0:
                raise InputError("--offset deve ser maior ou igual a zero.")
            page = slice_budget(choices[: args.offset + MAX_OPTIONS], offset=args.offset, reserve=512)
            result = {"campo": args.field, "opcoes": page, "total": len(choices)}
            if args.offset + len(page) < len(choices):
                result["proximoOffset"] = args.offset + len(page)
            return result
        draft_id = args.draft_id
        portal = args.portal
        if args.run_dir:
            checkpoint = _read_checkpoint(Path(args.run_dir) / CHECKPOINT) or {}
            portal = portal or checkpoint.get("portal")
            if (
                not checkpoint.get("draftId")
                or not isinstance(portal, str)
                or portal not in PORTALS
                or checkpoint.get("tenant") != _tenant()
                or checkpoint.get("portal") != portal
                or draft_id
                and str(checkpoint["draftId"]) != draft_id
            ):
                raise InputError("A execução informada não tem um rascunho deste portal e escritório.")
            draft_id = str(checkpoint["draftId"])
        return options(
            portal,
            args.jurisdicao,
            args.classe,
            args.search,
            login=login,
            draft_id=draft_id,
            offset=args.offset,
        )
    raise InputError("Etapa desconhecida.")


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(description="Prepara um rascunho de petição inicial no PJe-JT (nunca protocola)")
    found.add_argument("stage", choices=STAGES)
    found.add_argument("--request")
    found.add_argument("--run-dir", "--run")
    found.add_argument("--draft-id")
    found.add_argument("--portal")
    found.add_argument("--jurisdicao")
    found.add_argument("--classe")
    found.add_argument("--search", "--assunto")
    found.add_argument("--offset", type=int, default=0)
    found.add_argument("--field", help="ID do campo de domínio a consultar")
    found.add_argument("--uf", help="UF para consultar os municípios de um domínio")
    found.add_argument(
        "--env-file", help="Arquivo .env com o login do portal (padrão: JURISYNC_ENV_FILE ou o .env do usuário)"
    )
    return found


def main(argv: list[str] | None = None) -> None:
    cli = parser()
    args = cli.parse_args(argv)
    if args.stage != "validate":
        load_env_file(Path(args.env_file) if args.env_file else None)
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
        enable_request_logging()
    try:
        result = run_stage(args.stage, args)
    except InputError as error:
        if args.stage == "validate":
            print(json.dumps({"ok": False, "problems": str(error).split(" | ")}, ensure_ascii=False))
            cli.exit(1)
        raise_cli_error(cli, error)
        return
    except JurisyncError as error:
        raise_cli_error(cli, error)
        return
    if args.stage == "options":
        print(compact(result))
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.stage == "verify" and args.request and result["problems"]:
        cli.exit(1)


def raise_cli_error(cli: argparse.ArgumentParser, error: JurisyncError) -> None:
    problem = errors.describe(error)
    assert problem is not None
    cli.exit(1, errors.render("PJe-JT draft", problem, sanitize_diagnostics) + "\n")
