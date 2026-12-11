"""A local run of the adapter: its ``PreparationContext`` is the run's ``checkpoint.json``.

The local tools and the command line run ``PjeFilingAdapter.run`` like the filing core's runner does; only where the
job's state lives changes. The same rules hold, plus what a file needs:

- one process per run: the caller holds ``core.file_lock`` on the checkpoint for the whole operation, read included;
- the creation is reserved in the checkpoint before Incluir and the draft's ID and the portal's own link to it are
  written the moment PJe returns them. A run that stopped between the two leaves ``creating`` without a ``draftId``:
  nothing creates a second draft until a person checks Não Protocolados and starts a new run;
- the checkpoint pins the portal, the tenant and the documents (sha256, size, pages) of the run; a payload that
  changes any of them is refused before login;
- the checkpoint keeps the chosen public classification labels with the draft ID for subsequent verification;
- only allowlisted fields are kept: a checkpoint written by an older version loses its free
  text (errors, file names) the first time it is read.
"""

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.checkpoint import now, write_checkpoint
from jurisync.connectors.pje.filing.plan import DraftPlan
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef

SCHEMA = 2
# What a document event says about the item, for ``documentStates``.
DOCUMENT_STATES = {
    "already_attached": "verified",
    "document_attached": "verified",
    "mismatch": "needsReview",
}
LOCAL_ARTIFACT_TTL = 30 * 86400
LOCAL_ARTIFACT_BYTES = 2 * 2**30
CHUNK = 1 << 20
REF = re.compile(r"^doc-\d{2,4}$")
STATE_VALUES = frozenset(DOCUMENT_STATES.values())
LEGACY_ERROR = "Erro registrado por uma versão anterior; consulte o status com checkPje ou retome a execução."
FIELDS = frozenset(
    {
        "schema", "runId", "portal", "tenant", "draftId", "draftUrl", "creating", "completed", "stage", "status",
        "pid", "createdAt", "startedAt", "updatedAt", "error", "items", "documentStates", "currentPhase", "manifest",
        "classificationFingerprint", "selectedClassification", "draftCreatedAt",
    }
)  # fmt: skip


class CreationAmbiguous(InputError):
    code = "filing_creation_ambiguous"
    actor = "user"
    next_step = (
        "não retome; confira em Não Protocolados se o rascunho foi criado. Se foi, exclua-o ou anote o número; "
        "depois prepare uma nova execução."
    )


def migrate(checkpoint: dict[str, Any]) -> dict[str, Any]:
    """The checkpoint with only the fields this version writes; an older one loses its free text."""
    clean = {key: value for key, value in checkpoint.items() if key in FIELDS}
    states = clean.get("documentStates")
    if isinstance(states, dict):
        clean["documentStates"] = {
            ref: {"state": state["state"]}
            for ref, state in states.items()
            if REF.match(str(ref)) and isinstance(state, dict) and state.get("state") in STATE_VALUES
        }
    if clean.get("schema") != SCHEMA:
        if clean.get("error"):
            clean["error"] = LEGACY_ERROR
        clean["schema"] = SCHEMA
    return clean


def pinned_manifest(plan: DraftPlan) -> list[dict[str, Any]]:
    return [
        {
            "ref": f"doc-{index:02d}",
            "role": item.role,
            "artifactId": item.artifact.artifact_id if item.artifact is not None else None,
            "sha256": digest,
            "size": size,
            "pages": pages,
        }
        for index, item in enumerate(plan.documents or (), 1)
        for digest, size, pages in (item.identity,)
    ]


def pinned_refs(checkpoint: dict[str, Any]) -> list[ArtifactRef]:
    """The documents the run pinned, as references (no file is read)."""
    return [
        ArtifactRef(artifact_id=item["artifactId"], sha256=item["sha256"], size_bytes=item["size"], pages=item["pages"])
        for item in checkpoint.get("manifest") or []
        if item["artifactId"] is not None
    ]


def check_pins(checkpoint: dict[str, Any], plan: DraftPlan, tenant: str, *, check_documents: bool = True) -> None:
    """Refuse, before login, a payload whose portal, tenant or documents differ from what the run pinned."""
    # A key present must hold the plan's portal (``null`` is no portal); only a missing key is an older run's.
    portal_differs = "portal" in checkpoint and checkpoint["portal"] != plan.portal
    if portal_differs or checkpoint.get("tenant") not in (None, tenant):
        raise InputError("Esta execução pertence a outro portal ou escritório; prepare uma nova execução.")
    classification = checkpoint.get("classificationFingerprint")
    if classification is not None and classification != plan.fingerprint("create_draft"):
        raise InputError("A classificação mudou depois que esta execução começou.")
    pinned = checkpoint.get("manifest")
    if (
        check_documents
        and pinned is not None
        and [(i["role"], i["sha256"], i["size"], i["pages"]) for i in pinned]
        != [(i["role"], i["sha256"], i["size"], i["pages"]) for i in pinned_manifest(plan)]
    ):
        raise InputError("Um documento mudou depois que esta execução começou; prepare uma nova execução.")


def pin(checkpoint: dict[str, Any], plan: DraftPlan, tenant: str) -> None:
    checkpoint.setdefault("portal", plan.portal)
    checkpoint.setdefault("tenant", tenant)
    if plan.documents is not None and checkpoint.get("manifest") is None:
        checkpoint["manifest"] = pinned_manifest(plan)


class CheckpointContext:
    def __init__(self, checkpoint: dict[str, Any], save: Callable[[dict[str, Any]], None], timeline: StepTimeline):
        self.checkpoint = checkpoint
        self._save = save
        self.timeline = timeline

    def save(self) -> None:
        self.checkpoint["updatedAt"] = now()
        self._save(self.checkpoint)

    @property
    def job_id(self) -> str:
        return str(self.checkpoint.get("runId") or "local")

    @property
    def remote_draft_id(self) -> str | None:
        found = self.checkpoint.get("draftId")
        return str(found) if found else None

    @property
    def remote_draft_locator(self) -> str | None:
        """The portal's own link to the draft (from Incluir); the adapter checks it before using it."""
        found = self.checkpoint.get("draftUrl")
        return str(found) if found else None

    def completed(self, phase: str) -> str | None:
        return self.checkpoint.get("completed", {}).get(phase)

    def reserve_remote_creation(self) -> None:
        if self.remote_draft_id is not None:
            raise InputError("Esta execução já tem um rascunho no PJe.")
        if self.checkpoint.get("creating"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
        self.checkpoint["creating"] = True
        self.save()

    def bind_remote_draft(
        self,
        remote_draft_id: str,
        locator: str | None = None,
        *,
        classification: tuple[str, dict[str, str]] | None = None,
    ) -> None:
        self.checkpoint.pop("incidentalPriorIds", None)
        self.checkpoint.update(
            draftId=remote_draft_id, draftUrl=locator, creating=False, stage="created", draftCreatedAt=now()
        )
        if classification is not None:
            self.checkpoint["classificationFingerprint"], self.checkpoint["selectedClassification"] = classification
        self.save()
        self.timeline.record("create_draft", "remote_bound", item="draft-01")

    def record_phase_done(self, phase: str, fingerprint: str) -> None:
        self.checkpoint.setdefault("completed", {})[phase] = fingerprint
        self.checkpoint["stage"] = f"{phase}_complete"
        self.checkpoint.pop("currentPhase", None)
        self.save()
        self.timeline.record(phase, "phase_done")

    def emit_event(
        self,
        phase: str,
        code: str,
        *,
        item_ref: str | None = None,
        status: str = "ok",
        duration_ms: int | None = None,
        error_code: str | None = None,
    ) -> None:
        self.checkpoint["currentPhase"] = phase
        if item_ref and REF.match(item_ref) and code in DOCUMENT_STATES:
            states = self.checkpoint.setdefault("documentStates", {})
            states[item_ref] = {"state": DOCUMENT_STATES[code]}
        self.timeline.record(phase, code, item=item_ref, status=status, error=error_code)

    def update_items(self, kind: str, *, done: int, total: int, failed: int = 0, needs_review: int = 0) -> None:
        self.checkpoint.setdefault("items", {})[kind] = {
            "done": done,
            "total": total,
            "failed": failed,
            "needsReview": needs_review,
        }
        self.save()

    def heartbeat(self) -> None:
        self.save()


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class LocalArtifacts:
    """The run's own artifact store: each local PDF is stored once and referenced by its bytes.

    The file is hashed every time a plan is built: a stored copy is reused only for the same sha256, so a PDF replaced
    in place (same size, same modification time) is never mistaken for the old one.
    """

    def __init__(self, root: Path, tenant: str) -> None:
        self.store = ArtifactStore(root, ttl=LOCAL_ARTIFACT_TTL, tenant_bytes=LOCAL_ARTIFACT_BYTES)
        self.tenant = tenant
        self.index = root / "index.json"

    def _known(self) -> dict[str, str]:
        try:
            found = json.loads(self.index.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def put(self, path: Path) -> ArtifactRef:
        digest = sha256_of(path)
        known = self._known()
        key = f"{digest}|{path.name}"  # the bytes and the reviewed name: a renamed file is stored under its new name
        if key in known:
            try:
                artifact = self.store.stat(self.tenant, known[key])
            except FileNotFoundError:
                artifact = None
            if artifact is not None and artifact.pages is not None and artifact.sha256 == digest:
                return ArtifactRef(
                    artifact_id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size, pages=artifact.pages
                )
        with path.open("rb") as source:
            artifact = self.store.put(self.tenant, path.name, source)
        if artifact.pages is None or artifact.sha256 != digest:
            raise InputError("Um documento local não é um PDF válido ou mudou durante a leitura.")
        known[key] = artifact.id
        write_checkpoint(self.index, known)
        return ArtifactRef(
            artifact_id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size, pages=artifact.pages
        )
