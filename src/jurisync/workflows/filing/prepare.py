"""Prepare a filing request from a folder of documents already pulled, driven by a filing profile.

    python -m jurisync.workflows.filing prepare --profile NAME --source-dir DIR --facts case-facts.json --out RUN_DIR
    python -m jurisync.workflows.filing finalize --profile NAME --review RUN_DIR/review.json --facts case-facts.json [--overrides overrides.json]

Where the documents come from is not this module's business: each office keeps them somewhere else (ADVBOX, Google
Drive, another CRM), and the agent pulls them with that system's connector tools into a folder (for ADVBOX,
``advbox_save_folder``). From that folder this converts DOC/DOCX to PDF, classifies documents, splits oversized
supporting PDFs, and writes review.json (plus pedido.json once no blocker remains). The portal connector receives that
explicit request; it never runs customer policy.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.projection import plan_from_request
from jurisync.core.mcp import sanitize_diagnostics
from jurisync.core.pdf import analyze_document, available_path
from jurisync.core.word_to_pdf import convert_word_to_pdf

from .calc import digits, money
from .classify import claim_value_candidates, classify_document, cpf_candidates, document_kind, needs_review
from .profile import load_profile
from .split import split_pdf

PJE_LIMIT = 10_000_000
SUPPORTING_TYPES = {
    "Planilha",
    "Outros Documentos",
    "Documento de Identificação",
    "Processo Administrativo",
    "Documento Comprobatório",
    "Carta de Indeferimento",
    "Carta de Concessão",
    "Laudo Médico",
}


def _sha256(content):
    return hashlib.sha256(content).hexdigest()


OVERRIDE_ROLES = ("main", "supporting", "skip")
REQUEST_FILE = "pedido.json"


def write_private(path, value):
    """Write JSON readable only by the owner, whole or not at all: a reader never sees a half-written file."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # mkstemp creates it 0600
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def discard_request(directory):
    """Drop the run's request before a step that will rebuild it, so a failed step never leaves an older one to file."""
    (Path(directory) / REQUEST_FILE).unlink(missing_ok=True)


def _failure(error):
    """A reason safe to show the agent: exception text may carry a command line or local paths."""
    if isinstance(error, subprocess.TimeoutExpired):
        return "the converter timed out"
    if isinstance(error, subprocess.CalledProcessError):
        return "the converter exited with an error"
    if isinstance(error, (ValueError, RuntimeError)):
        return sanitize_diagnostics(error) or type(error).__name__
    return type(error).__name__


def _same_amount(first, second):
    try:
        return money(first) is not None and money(first) == money(second)
    except ValueError:
        return False


def active_author(facts):
    parties = facts.get("partes")
    if not isinstance(parties, list):
        return {}
    return next((party for party in parties if isinstance(party, dict) and party.get("polo") == "ativo"), {})


def petition_mismatches(facts, claim_values, cpfs):
    problems = []
    process = facts.get("processo")
    claim_value = process.get("valor_causa") if isinstance(process, dict) else None
    cpf = active_author(facts).get("cpf")
    if claim_values and claim_value and not any(_same_amount(claim_value, candidate) for candidate in claim_values):
        problems.append(("processo.valor_causa", "O valor da causa diverge do valor informado na petição."))
    if cpfs and cpf and digits(cpf) not in cpfs:
        problems.append(("parte.cpf", "O CPF do autor diverge dos CPFs encontrados na petição."))
    return problems


def build_request(facts, documents, defaults):
    template = defaults["partes"]
    extra_fields = set(facts) - {"processo", "partes", *(item["when"] for item in template if item.get("when"))}
    if extra_fields:
        raise ValueError(f"Campos desconhecidos em facts: {', '.join(sorted(extra_fields))}")
    process, parties = facts.get("processo", {}), facts.get("partes", [])
    if (
        not isinstance(process, dict)
        or not isinstance(parties, list)
        or not all(isinstance(party, dict) for party in parties)
    ):
        raise ValueError("Informe facts.processo como objeto e facts.partes como lista de objetos.")
    author = active_author(facts)
    if not author.get("cpf"):
        raise ValueError("parte.cpf: informe o CPF do autor para conferência na petição.")
    rep = defaults["representante"]
    if not rep.get("cpf"):
        raise ValueError("representante.cpf: confira a configuração do escritório.")
    if "numero" in (address := author.get("endereco") or {}) and (
        not isinstance(address["numero"], str) or not address["numero"].strip()
    ):
        raise ValueError("parte.endereco.numero: informe um texto não vazio.")
    case_parties = [
        {**party, "representantes": [rep, *party.get("representantes", [])]}
        if party is author and isinstance(party.get("representantes", []), list)
        else party
        for party in parties
    ]
    for item in template:
        if condition := item.get("when"):
            if not isinstance(facts.get(condition), bool):
                raise ValueError(f"{condition}: informe true ou false.")
            if not facts[condition]:
                continue
        case_parties.append({key: value for key, value in item.items() if key != "when"})
    request = {
        "portal": defaults["portal"],
        "processo": {**defaults["processo"], **process},
        "partes": case_parties,
        "documentos": documents,
    }
    if "prioridades" in defaults["processo"]:
        request["processo"]["prioridades"] = defaults["processo"]["prioridades"]
    plan_from_request(request)
    return request


def apply_supporting_fallback(classification, uncertain_type="Outros Documentos"):
    """Uncertain supporting files go in as Outros Documentos, flagged, instead of blocking the draft."""
    if classification.get("role") != "supporting" or not classification.get("review"):
        return classification
    details = {key: value for key, value in classification.items() if key not in ("review", "type")}
    result = {
        **details,
        "type": uncertain_type,
        "method": "fallback",
        "fallbackReason": classification["review"],
    }
    if classification.get("type"):
        result["suggestedType"] = classification["type"]
    return result


def supporting_documents(rows):
    documents = []
    for row in rows:
        if row["role"] != "supporting":
            continue
        parts = row.get("parts")
        if not parts:
            documents.append({"arquivo": row["path"], "tipo": row["type"], "descricao": Path(row["path"]).stem})
            continue
        for index, part in enumerate(parts, 1):
            documents.append(
                {
                    "arquivo": part["path"],
                    "tipo": row["type"],
                    "descricao": Path(part["path"]).stem,
                    "numero": f"{index}/{len(parts)}",
                }
            )
    return documents


def _documents(rows):
    main = next(row for row in rows if row["role"] == "main")
    return [
        {"principal": True, "arquivo": main["path"], "tipo": "Petição inicial", "descricao": "Petição inicial"},
        *supporting_documents(rows),
    ]


def _petition_candidates(path):
    markdown = analyze_document(Path(path).read_bytes(), Path(path).name).get("markdown") or ""
    return claim_value_candidates(markdown), cpf_candidates(markdown)


def _safe_classify(name, text, jev_options=None, rules=None):
    try:
        return classify_document(name, text, rules=rules, **(jev_options or {}))
    except Exception as error:  # noqa: BLE001 - Classification problems become review items, not crashes.
        return needs_review("jev", f"Classification failed: {_failure(error)}")


def _is_pdf(content):
    return content[:5] == b"%PDF-"


def upload_filename(name):
    """Clean upload name: no accents (PJe garbles them), no ADVBOX random suffix, one space between words."""
    stem = re.sub(r"_\d{3,}(?=(-vol-\d+)?$)", "", Path(name).stem)
    folded = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    folded = re.sub(r'[\x00-\x1f<>:"/\\|?*#%&]', " ", folded)
    return f"{re.sub(r'[ _]{2,}', ' ', folded).strip() or 'documento'}.pdf"


def _stage_upload(path, directory):
    """Copy a ready-to-upload PDF under its clean name; the content (and hash) is unchanged."""
    source = Path(path)
    target = directory / "upload" / _sha256(source.read_bytes())[:12] / upload_filename(source.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return str(target)


def _copy_into_run(entry, directory):
    """Work on a copy of the pulled file inside the run folder, so the source folder is never changed."""
    files = directory / "files"
    files.mkdir(parents=True, exist_ok=True)
    target = available_path(files, entry["name"])
    shutil.copyfile(entry["path"], target)
    return {"path": str(target)}


def _prepare_row(entry, index, directory, unlabeled_petition, seen_hashes, profile, jev_options=None):
    file = _copy_into_run(entry, directory)
    content = Path(file["path"]).read_bytes()
    sha256 = _sha256(content)
    ambiguous = document_kind(entry["name"], profile.document_rules) in ("decision", "medical", "unknown")
    analysis: dict[str, Any] = (
        analyze_document(content, entry["name"]) if ambiguous and len(content) <= PJE_LIMIT and _is_pdf(content) else {}
    )
    if entry is unlabeled_petition:
        classification = {
            "role": "main",
            "type": "Petição inicial",
            "method": "folder-context",
            "review": "Confirm this unlabeled editable file is the main petition",
        }
    else:
        classification = _safe_classify(
            entry["name"], analysis.get("markdown") or "", jev_options, profile.document_rules
        )
    if (
        classification.get("review")
        and ambiguous
        and len(content) <= 2_000_000
        and _is_pdf(content)
        and (analysis.get("textCharacters") or 0) < 80
    ):
        analysis = analyze_document(content, entry["name"], ocr=True)
        classification = _safe_classify(
            entry["name"], analysis.get("markdown") or "", jev_options, profile.document_rules
        )
    row = {
        "id": f"{sha256[:12]}:{index}",
        "name": entry["name"],
        "path": file["path"],
        "sha256": sha256,
        "pages": analysis.get("pageCount"),
        "textCharacters": analysis.get("textCharacters") or 0,
        **apply_supporting_fallback(classification, profile.uncertain_type),
    }
    if sha256 in seen_hashes:
        row["review"] = "Duplicate file contents in folder"
    seen_hashes.add(sha256)
    path = Path(row["path"])
    if path.suffix.lower() != ".pdf":
        if path.suffix.lower() in (".doc", ".docx"):
            try:
                row["path"] = str(convert_word_to_pdf(path, directory / "converted" / sha256 / f"{path.stem}.pdf"))
            except Exception as error:  # noqa: BLE001 - becomes a review item (_failure keeps it safe)
                row["review"] = f"PDF conversion failed: {_failure(error)}"
        else:
            row["review"] = "Document is not a PDF or convertible Word file"
    if Path(row["path"]).suffix.lower() == ".pdf":
        upload = Path(row["path"]).read_bytes()
        row["uploadSha256"] = _sha256(upload)
        if not _is_pdf(upload):
            row["review"] = "Converted document is not a PDF"
        elif len(upload) > PJE_LIMIT:
            if row["role"] != "supporting":
                row["review"] = "Main petition exceeds PJe's 10 MB limit"
            else:
                try:
                    row["parts"] = split_pdf(row["path"], directory / "split" / sha256)
                    for part in row["parts"]:
                        part["uploadSha256"] = _sha256(Path(part["path"]).read_bytes())
                    row["review"] = "; ".join(
                        filter(None, [row.get("review"), "Confirm split PDF page ranges before upload"])
                    )
                except Exception as error:  # noqa: BLE001 - becomes a review item (_failure keeps it safe)
                    row["review"] = f"PDF splitting needs review: {_failure(error)}"
        row["path"] = _stage_upload(row["path"], directory)
        for part in row.get("parts") or []:
            part["path"] = _stage_upload(part["path"], directory)
    return row


def prepare_folder(files, facts, out_dir, *, profile, source="", jev=False):
    """Convert, split and classify the pulled documents. Document text stays off the network unless ``jev`` is true.

    ``files`` are paths of the documents to prepare (a folder the agent filled from the office's own system);
    ``source`` is a label for the review (the folder name). The review and request of an earlier prepare in the same
    folder are removed first: whatever this call leaves behind is its own result.
    """
    jev_options = {} if jev else {"jev": False}
    directory = Path(out_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    discard_request(directory)
    (directory / "review.json").unlink(missing_ok=True)
    entries = [{"name": Path(path).name, "path": str(path)} for path in files]
    if not entries:
        raise ValueError(f"The source folder has no files: {source or '(unnamed)'}")
    editable = [entry for entry in entries if re.search(r"\.docx?$", entry["name"], re.I)]
    unlabeled = (
        editable[0]
        if len(editable) == 1
        and not any(document_kind(entry["name"], profile.document_rules) == "petition" for entry in entries)
        else None
    )
    seen = set()
    rows = [
        _prepare_row(entry, index, directory, unlabeled, seen, profile, jev_options)
        for index, entry in enumerate(entries)
    ]

    mains = [row for row in rows if row["role"] == "main"]
    review = [{"id": row["id"], "name": row["name"], "reason": row["review"]} for row in rows if row.get("review")]
    if len(mains) != 1:
        review.append({"name": "petition", "reason": f"Expected one main petition, found {len(mains)}"})
    candidates = {"claimValues": [], "cpfs": []}
    if len(mains) == 1 and mains[0].get("uploadSha256"):
        candidates["claimValues"], candidates["cpfs"] = _petition_candidates(mains[0]["path"])
        review += [
            {"name": name, "reason": reason}
            for name, reason in petition_mismatches(facts, candidates["claimValues"], candidates["cpfs"])
        ]
    request_path = None
    try:
        request = build_request(facts, [] if review else _documents(rows), profile.defaults())
        if not review:
            destination = directory / REQUEST_FILE
            write_private(destination, request)
            request_path = destination
    except ValueError as error:
        review.append({"name": "case facts", "reason": str(error)})
    fallbacks = [
        {
            "id": row["id"],
            "name": row["name"],
            "type": row["type"],
            "reason": row["fallbackReason"],
            **({"suggestedType": row["suggestedType"]} if row.get("suggestedType") else {}),
        }
        for row in rows
        if row.get("fallbackReason")
    ]
    report = {
        "source": source,
        "files": rows,
        "candidates": candidates,
        "review": review,
        "ready": not review,
        "fallbacks": fallbacks,
    }
    write_private(directory / "review.json", report)
    return {
        "ready": report["ready"],
        "review": review,
        "source": source,
        "fileCount": len(rows),
        "fallbackCount": len(fallbacks),
        "reviewPath": str(directory / "review.json"),
        "pedidoPath": str(request_path) if request_path else None,
    }


def _verify_row(row):
    if row["role"] not in ("main", "supporting"):
        raise ValueError(f"Invalid role for {row['name']}")
    if row["role"] == "main" and row.get("type") != "Petição inicial":
        raise ValueError(f"Invalid main type for {row['name']}")
    parts = row.get("parts")
    if parts is not None and (not isinstance(parts, list) or not parts):
        raise ValueError(f"Invalid PDF volumes: {row['name']}")
    if row["role"] == "main" and parts:
        raise ValueError(f"Main petition must be one PDF: {row['name']}")
    if row["role"] == "supporting" and row.get("type") not in SUPPORTING_TYPES:
        raise ValueError(f"Invalid PJe type for {row['name']}")
    if row.get("review") or not row.get("type") or not row.get("uploadSha256"):
        raise ValueError(f"Document needs review: {row['name']}")
    content = Path(row["path"]).read_bytes()
    if _sha256(content) != row["uploadSha256"]:
        raise ValueError(f"Document changed: {row['name']}")
    if (not parts and len(content) > PJE_LIMIT) or not _is_pdf(content):
        raise ValueError(f"Invalid PDF: {row['name']}")
    for part in parts or []:
        part_content = Path(part["path"]).read_bytes()
        if len(part_content) > PJE_LIMIT or not _is_pdf(part_content) or _sha256(part_content) != part["uploadSha256"]:
            raise ValueError(f"Split PDF changed or is invalid: {part['path']}")


def validate_overrides(overrides, known_ids):
    """An override is the reviewer's choice of role and PJe type for one file of the review, nothing else."""
    if not isinstance(overrides, dict):
        raise ValueError("Overrides must be an object keyed by file id")
    unknown = sorted(set(overrides) - set(known_ids))
    if unknown:
        raise ValueError(f"Overrides name files that are not in the review: {', '.join(map(str, unknown))}")
    for identifier, choice in overrides.items():
        if not isinstance(choice, dict) or not choice:
            raise ValueError(f"Override for {identifier} must be an object with role and/or type")
        extra = sorted(set(choice) - {"role", "type"})
        if extra:
            raise ValueError(f"Override for {identifier} may only set role and type, not: {', '.join(map(str, extra))}")
        if "role" in choice and choice["role"] not in OVERRIDE_ROLES:
            raise ValueError(f"Override role for {identifier} must be one of: {', '.join(OVERRIDE_ROLES)}")
        if "type" in choice and (not isinstance(choice["type"], str) or not choice["type"].strip()):
            raise ValueError(f"Override type for {identifier} must be a PJe document type")


def finalize_review(review_path, facts, overrides=None, *, profile):
    """Apply the reviewer's explicit choices and write pedido.json next to review.json.

    The request of an earlier step is removed first, so a refusal here never leaves an older request to be filed.
    """
    overrides = overrides or {}
    destination = Path(review_path).resolve().parent / REQUEST_FILE
    discard_request(destination.parent)
    report = json.loads(Path(review_path).read_text(encoding="utf-8"))
    validate_overrides(overrides, [row["id"] for row in report["files"]])
    rows = []
    for original in report["files"]:
        choice = overrides.get(original["id"])
        row = {**original, **(choice or {})}
        if choice:
            row.pop("review", None)
        if row["role"] == "skip":
            continue
        _verify_row(row)
        rows.append(row)
    mains = [row for row in rows if row["role"] == "main"]
    if len(mains) != 1:
        raise ValueError(f"Expected one main petition, found {len(mains)}")
    request = build_request(facts, _documents(rows), profile.defaults())
    mismatches = petition_mismatches(facts, *_petition_candidates(mains[0]["path"]))
    if mismatches:
        raise ValueError("; ".join(reason for _, reason in mismatches))
    write_private(destination, request)
    return {"ready": True, "pedidoPath": str(destination), "documentCount": len(rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepare a filing request from a folder of pulled documents")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--source-dir", required=True, type=Path, help="Folder with the documents to file")
    prepare.add_argument("--facts", required=True, type=Path)
    prepare.add_argument("--out", required=True, type=Path)
    prepare.add_argument("--no-jev", action="store_true", help="Keep document text off the network")
    finalize = commands.add_parser("finalize")
    finalize.add_argument("--review", required=True, type=Path)
    finalize.add_argument("--facts", required=True, type=Path)
    finalize.add_argument("--overrides", type=Path)
    for command in (prepare, finalize):
        command.add_argument("--profile", required=True, help="Filing profile name, e.g. victor")
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    facts = json.loads(args.facts.read_text(encoding="utf-8"))
    if args.command == "prepare":
        files = sorted(path for path in args.source_dir.iterdir() if path.is_file() and not path.is_symlink())
        result = prepare_folder(
            files, facts, args.out, profile=profile, source=args.source_dir.name, jev=not args.no_jev
        )
    else:
        overrides = json.loads(args.overrides.read_text(encoding="utf-8")) if args.overrides else {}
        result = finalize_review(args.review, facts, overrides, profile=profile)
    print(json.dumps(result, ensure_ascii=False, indent=2))
