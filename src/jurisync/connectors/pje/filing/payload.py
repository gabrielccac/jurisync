"""A local run's ``payload.json``: validation before any network call, and its ``DraftPlan``.

The payload keeps its historical shape (see ``docs/connectors/pje-trf5-filing.md``). Its documents are local PDF paths:
``plan_from_payload`` stores each one once in the run's artifact store (``core.artifacts``) and the plan carries the
resulting ``ArtifactRef``, so the bytes checked here are the bytes uploaded.
"""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.filing.catalog import FIELDS
from jurisync.connectors.pje.filing.names import same_description
from jurisync.connectors.pje.filing.plan import (
    Address,
    Attorney,
    Author,
    Characteristics,
    Classification,
    DocumentSpec,
    DraftPlan,
    PublicBody,
    Subject,
    cep_text,
    digits,
)
from jurisync.connectors.pje.filing.profiles import PjeFilingProfile, has_profile, profile_for
from jurisync.connectors.pje.filing.transport import has_draft_flow
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef

# The characteristics tab's simple fields a payload may set (``characteristics.flags``).
FLAG_FIELDS = frozenset(
    item.id for item in FIELDS if item.flat is not None and item.flat.tab == "processoPrioridadeProcesso"
)


def address_cep(address: Any) -> str:
    if not isinstance(address, dict):
        raise ValueError("author.address must be an object")
    raw = str(address.get("cep", "")).strip()
    if not re.fullmatch(r"\d{5}-?\d{3}", raw):
        raise ValueError("author.address.cep must have 8 digits")
    return cep_text(raw)


def payload_subjects(payload: dict) -> list[dict]:
    if "subject" in payload and "subjects" in payload:
        raise ValueError("Use subject or subjects, not both")
    subjects = payload.get("subjects", [payload["subject"]] if "subject" in payload else [])
    if not isinstance(subjects, list) or not subjects:
        raise ValueError("subjects must be a nonempty list")
    codes = []
    for index, subject in enumerate(subjects):
        if not isinstance(subject, dict):
            raise ValueError(f"subjects[{index}] must be an object")
        for field in ("search", "code", "name"):
            if not isinstance(subject.get(field), str) or not subject[field].strip():
                raise ValueError(f"subjects[{index}].{field} is required")
        codes.append(subject["code"])
    if len(codes) != len(set(codes)):
        raise ValueError("subjects must have unique codes")
    return subjects


def validate_characteristics(characteristics: Any) -> str:
    if not isinstance(characteristics, dict):
        raise ValueError("characteristics must be an object")
    claim_value = characteristics.get("claimValue")
    if not isinstance(claim_value, str) or not re.fullmatch(r"\d+(?:\.\d{3})*,\d{2}", claim_value):
        raise ValueError("claimValue must use Brazilian currency format, e.g. 1.000,00")
    for key in ("legalAid", "injunction"):
        if not isinstance(characteristics.get(key), bool):
            raise ValueError(f"{key} must be a boolean")
    priority = characteristics.get("priority")
    if (
        priority is not None
        and priority is not False
        and (not isinstance(priority, str) or not priority.strip() or re.fullmatch(r"N[ÃA]O", priority.strip(), re.I))
    ):
        raise ValueError("priority must be a PJe option label or false to omit it")
    flags = characteristics.get("flags", {})
    if not isinstance(flags, dict) or not all(
        isinstance(value, bool) or (isinstance(value, str) and value.strip()) for value in flags.values()
    ):
        raise ValueError("characteristics.flags must map simple field ids to a boolean or an option label")
    for field_id in flags:
        if field_id not in FLAG_FIELDS:
            raise ValueError(f"characteristics.flags: {field_id} is not a simple field of the characteristics tab")
    return claim_value


def classification_of(payload: dict) -> Classification:
    return _classification(payload)


def payload_portal(payload: dict) -> str:
    """The payload's portal: a JSF PJe portal with a filing profile (``profiles``), checked before any request. A
    portal without a profile is ``InputError`` (a ``ValueError``), never run with another portal's values."""
    key = payload.get("portal")
    if not isinstance(key, str):
        raise ValueError("payload.portal is required")
    try:
        portal = portals.pje(key)
    except (KeyError, ValueError):
        raise ValueError("payload.portal is not a PJe portal") from None
    if not has_draft_flow(portal):
        raise ValueError("payload.portal has no PJe draft flow")
    if not has_profile(key):
        raise InputError(
            "O preparo de rascunhos do PJe só atende portais com perfil de protocolo (hoje, o TRF5 1º grau)."
        )
    return key


def payload_profile(payload: dict) -> PjeFilingProfile:
    return profile_for(payload_portal(payload))


def local_documents(payload: dict) -> list[dict]:
    """The payload's documents, main first, with their defaults filled in."""
    documents = payload.get("documents")
    if documents is None:
        return []
    if not isinstance(documents, dict) or not isinstance(documents.get("main"), dict):
        raise ValueError("documents.main is required")
    main = documents["main"]
    items = [
        {
            "role": "main",
            "path": main.get("path", ""),
            "type": main.get("type", "Petição inicial"),
            "description": main.get("description", "Petição inicial"),
            "number": main.get("number", ""),
        }
    ]
    for item in documents.get("supporting", []):
        if not isinstance(item, dict) or not item.get("type"):
            raise ValueError("each supporting document needs a path and a type")
        path = Path(item.get("path", "")).expanduser()
        items.append(
            {
                "role": "supporting",
                "path": item.get("path", ""),
                "type": item["type"],
                # The file name only when no description is given; a given one is checked as it is (never replaced).
                "description": item.get("description", path.stem),
                "number": item.get("number", ""),
            }
        )
    return items


def validate_fill_payload(payload: dict, *, files: bool = True) -> None:
    """Check the payload before any request, under its portal's profile (document limit, description rule);
    ``files`` False skips the local PDFs (a read that does not open them)."""
    profile = payload_profile(payload)
    payload_subjects(payload)
    author = payload.get("author") or {}
    required = (("authorCpf", payload.get("authorCpf")), ("author.name", author.get("name")))
    missing = [name for name, value in required if not value]
    if missing:
        raise ValueError(f"Missing draft payload fields: {', '.join(missing)}")
    if not isinstance(payload["authorCpf"], str) or len(digits(payload["authorCpf"])) != 11:
        raise ValueError("authorCpf must be a CPF string with 11 digits")
    if author.get("address") is not None:
        address_cep(author["address"])
    if "characteristics" in payload:
        validate_characteristics(payload["characteristics"])
    for item in local_documents(payload):
        description = item["description"]
        if not isinstance(description, str) or not description.strip():
            # Checked as given, never as ``str(...)``: a number would pass here and break the manifest later.
            raise InputError("A descrição de cada documento precisa ser um texto não vazio.")
        # TRF5 stores the file name without .pdf as the description, whatever the row sends (live run, 12/2026).
        if (
            item["role"] == "supporting"
            and profile.supporting_description_mode == "filename_stem"
            and not same_description(description, Path(str(item["path"])).name)
        ):
            raise ValueError("A supporting document's description must be its file name without .pdf")
        if not files:
            continue
        source = Path(item["path"]).expanduser()
        if (
            source.suffix.lower() != ".pdf"
            or not source.is_file()
            or source.stat().st_size > profile.max_document_bytes
        ):
            raise ValueError(f"Each document must be an existing PDF of at most {profile.size_text}")


def _classification(payload: dict) -> Classification:
    found = payload.get("classification")
    if not isinstance(found, dict):
        raise ValueError("classification is required")
    return Classification.model_validate(
        {key: found.get(key) for key in ("area", "jurisdiction", "judicialClass")}, strict=False
    )


def plan_from_payload(
    payload: dict,
    *,
    tenant: str,
    store: Callable[[Path], ArtifactRef] | None = None,
    pinned: list[ArtifactRef] | None = None,
) -> DraftPlan:
    """The plan of a local payload. ``store`` keeps each document once and returns its reference; ``pinned`` gives
    the references a run already pinned instead (no file is opened)."""
    validate_fill_payload(payload, files=pinned is None)
    author = payload["author"]
    address = author.get("address")
    plan_address = None
    if address is not None:
        numero = address.get("numero")
        if str(address.get("complemento") or "").strip():
            raise ValueError("author.address.complemento cannot be checked in PJe yet; leave it out")
        plan_address = Address(address_cep(address), numero.strip() if isinstance(numero, str) else "")
    attorney = payload.get("attorney")
    attorneys = ()
    if attorney is not None:
        if not all(attorney.get(key) for key in ("cpf", "name", "oabNumber", "oabState")):
            raise ValueError("Attorney CPF, name, OAB number and state are required")
        attorneys = (
            Attorney(attorney["name"], digits(attorney["cpf"]), digits(attorney["oabNumber"]), attorney["oabState"]),
        )
    bodies = []
    for body, role in [(payload["passive"], None)] if payload.get("passive") else []:
        bodies.append(PublicBody(body["name"], digits(body["cnpj"]), body["search"], role))
    for body in payload.get("otherParticipants") or []:
        bodies.append(PublicBody(body["name"], digits(body["cnpj"]), body["search"], body["role"]))
    characteristics = None
    if "characteristics" in payload:
        found = payload["characteristics"]
        priority = found.get("priority")
        characteristics = Characteristics(
            validate_characteristics(found),
            found["legalAid"],
            found["injunction"],
            (priority.strip(),) if isinstance(priority, str) else (),
            tuple(sorted((found.get("flags") or {}).items())),
        )
    documents = None
    items = local_documents(payload)
    if items and pinned is not None:
        if len(pinned) != len(items):
            raise ValueError("The payload's documents are not the ones the run pinned")
        refs = iter(pinned)
        store = lambda path: next(refs)  # noqa: E731 - the pinned references, in the payload's order
    if items:
        if store is None:
            raise ValueError("A document store is required for a payload with documents")
        documents = tuple(
            DocumentSpec(
                item["role"],
                item["type"],
                item["description"],
                str(item["number"] or ""),
                store(Path(item["path"]).expanduser()),
            )
            for item in items
        )
    return DraftPlan(
        portal=payload_portal(payload),
        classification=_classification(payload),
        subjects=tuple(
            Subject.model_validate({key: subject[key] for key in ("search", "code", "name")}, strict=False)
            for subject in payload_subjects(payload)
        ),
        author=Author(author["name"], digits(payload["authorCpf"]), plan_address),
        attorneys=attorneys,
        bodies=tuple(bodies),
        characteristics=characteristics,
        documents=documents,
        tenant=tenant,
    )
