"""Prepare a filing payload from a folder of documents already pulled, driven by a filing profile.

    python -m jurisync.workflows.filing prepare --profile NAME --source-dir DIR --facts case-facts.json --out RUN_DIR
    python -m jurisync.workflows.filing finalize --profile NAME --review RUN_DIR/review.json --facts case-facts.json [--overrides overrides.json]

Where the documents come from is not this module's business: each office keeps them somewhere else (ADVBOX, Google
Drive, another CRM), and the agent pulls them with that system's connector tools into a folder (for ADVBOX,
``advbox_save_folder``). From that folder this converts DOC/DOCX to PDF, classifies documents, splits oversized
supporting PDFs, and writes review.json (plus payload.json once no blocker remains). The portal connector receives that
explicit payload; it never runs customer policy.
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
PAYLOAD_FILE = "payload.json"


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


def discard_payload(directory):
    """Drop the run's payload before a step that will rebuild it, so a failed step never leaves an older one to file."""
    (Path(directory) / PAYLOAD_FILE).unlink(missing_ok=True)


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


def petition_mismatches(facts, claim_values, cpfs):
    """What stops a filing: a claim value or CPF the petition states that differs from the case facts.

    Petitions do not always state them, so finding none is not a problem.
    """
    problems = []
    claim_value = (facts.get("characteristics") or {}).get("claimValue")
    if claim_values and claim_value and not any(_same_amount(claim_value, candidate) for candidate in claim_values):
        problems.append(("claimValue", "Case claimValue differs from the petition's stated claim value"))
    if cpfs and facts.get("authorCpf") and digits(facts["authorCpf"]) not in cpfs:
        problems.append(("authorCpf", "Author CPF was not found among the petition's formatted CPFs"))
    return problems


def require_facts(facts, defaults):
    if facts.get("subject") and facts.get("subjects"):
        raise ValueError("Use subject or subjects, not both")
    subjects = facts.get("subjects") or ([facts["subject"]] if facts.get("subject") else [])
    if not isinstance(subjects, list) or not subjects:
        raise ValueError("subjects must be a nonempty list")
    for index, subject in enumerate(subjects):
        for field in ("search", "code", "name"):
            if not isinstance((subject or {}).get(field), str) or not subject[field].strip():
                raise ValueError(f"subjects[{index}].{field} is required")
    if len({subject["code"] for subject in subjects}) != len(subjects):
        raise ValueError("subjects must have unique codes")
    author = facts.get("author") or {}
    classification = facts.get("classification") or {}
    characteristics = facts.get("characteristics") or {}
    required = {
        "authorCpf": facts.get("authorCpf"),
        "author.name": author.get("name"),
        "classification.jurisdiction": classification.get("jurisdiction"),
        "classification.judicialClass": classification.get("judicialClass"),
        "characteristics.claimValue": characteristics.get("claimValue"),
        "attorney.cpf (office setting)": defaults["attorney"]["cpf"],
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise ValueError(f"Missing case facts or office setting: {', '.join(missing)}")
    if not re.fullmatch(r"\d{11}", digits(facts["authorCpf"])):
        raise ValueError("authorCpf must have 11 digits")
    if "address" in author:
        address = author["address"]
        if not address or not re.fullmatch(r"\d{5}-?\d{3}", str(address.get("cep") or "")):
            raise ValueError("author.address.cep must have 8 digits")
        if "numero" in address and (not isinstance(address["numero"], str) or not address["numero"].strip()):
            raise ValueError("author.address.numero must be a nonempty string")
    if not re.fullmatch(r"\d+(?:\.\d{3})*,\d{2}", str(characteristics["claimValue"])):
        raise ValueError("claimValue must be Brazilian currency, e.g. 5.000,00")
    for key in ("legalAid", "injunction"):
        if key in characteristics and not isinstance(characteristics[key], bool):
            raise ValueError(f"characteristics.{key} must be a boolean")


def select_other_participants(participants, facts):
    """Keep fixed bodies; keep a conditional body only when its case fact is true (e.g. fiscalDaLei)."""
    selected = []
    for participant in participants:
        body = {key: value for key, value in participant.items() if key != "when"}
        condition = participant.get("when")
        if not condition:
            selected.append(body)
            continue
        if not isinstance(facts.get(condition), bool):
            raise ValueError(f"{condition} (true or false) is required to decide {participant['name']}")
        if facts[condition]:
            selected.append(body)
    return selected


def build_payload(facts, documents, defaults):
    require_facts(facts, defaults)
    author = facts["author"]
    payload = {
        **defaults,
        "classification": {"area": "DIREITO PREVIDENCIÁRIO", **facts["classification"]},
        "subjects": facts.get("subjects") or [facts["subject"]],
        "authorCpf": digits(facts["authorCpf"]),
        "author": {"name": author["name"], **({"address": author["address"]} if author.get("address") else {})},
        "characteristics": {
            **defaults["characteristics"],
            **facts["characteristics"],
            "priority": defaults["characteristics"]["priority"],
        },
        "documents": documents,
    }
    if "otherParticipants" in defaults:
        payload["otherParticipants"] = select_other_participants(defaults["otherParticipants"], facts)
    return payload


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
        # PJe TRF5 stores a supporting document's description as its uploaded file's name without .pdf, whatever is
        # sent; the consumer refuses any other. So the description is the final file's stem (a volume's included) and
        # a volume's fraction goes in ``number``.
        parts = row.get("parts")
        if not parts:
            documents.append({"path": row["path"], "type": row["type"], "description": Path(row["path"]).stem})
            continue
        for index, part in enumerate(parts, 1):
            documents.append(
                {
                    "path": part["path"],
                    "type": row["type"],
                    "description": Path(part["path"]).stem,
                    "number": f"{index}/{len(parts)}",
                }
            )
    return documents


def _main_document(rows):
    main = next(row for row in rows if row["role"] == "main")
    return {
        "main": {"path": main["path"], "type": "Petição inicial", "description": "Petição inicial"},
        "supporting": supporting_documents(rows),
    }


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
    ``source`` is a label for the review (the folder name). The review and payload of an earlier prepare in the same
    folder are removed first: whatever this call leaves behind is its own result.
    """
    jev_options = {} if jev else {"jev": False}
    directory = Path(out_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    discard_payload(directory)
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
    try:
        require_facts(facts, profile.defaults())
    except ValueError as error:
        review.append({"name": "case facts", "reason": str(error)})
    payload_path = None
    if not review:
        try:
            payload = build_payload(facts, _main_document(rows), profile.defaults())
            payload_path = directory / PAYLOAD_FILE
            write_private(payload_path, payload)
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
        "payloadPath": str(payload_path) if payload_path else None,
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
    """Apply the reviewer's explicit choices and write payload.json next to review.json.

    The payload of an earlier step is removed first, so a refusal here never leaves an older payload to be filed.
    """
    overrides = overrides or {}
    destination = Path(review_path).resolve().parent / PAYLOAD_FILE
    discard_payload(destination.parent)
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
    payload = build_payload(facts, _main_document(rows), profile.defaults())
    mismatches = petition_mismatches(facts, *_petition_candidates(mains[0]["path"]))
    if mismatches:
        raise ValueError("; ".join(reason for _, reason in mismatches))
    write_private(destination, payload)
    return {"ready": True, "payloadPath": str(destination), "documentCount": len(rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepare a filing payload from a folder of pulled documents")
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
