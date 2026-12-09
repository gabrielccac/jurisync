"""A local run of the adapter: its ``PreparationContext`` is the run's ``checkpoint.json``.

The local tools and the command line run ``PjeFilingAdapter.run`` like the filing core's runner does; only where the
job's state lives changes. The same rules hold: the creation is reserved in the checkpoint before Incluir and the
draft's ID is written the moment PJe returns it. A run that stopped between the two leaves ``creating`` set without a
``draftId``: nothing creates a second draft until a person checks Não Protocolados and starts a new run.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.checkpoint import now, write_checkpoint
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef

# What a document event says about the item, for ``documentStates``.
DOCUMENT_STATES = {
    "already_attached": "verified",
    "document_attached": "verified",
    "mismatch": "needsReview",
}
LOCAL_ARTIFACT_TTL = 6 * 3600
LOCAL_ARTIFACT_BYTES = 2 * 2**30


class CreationAmbiguous(InputError):
    code = "filing_creation_ambiguous"
    actor = "user"
    next_step = (
        "não retome; confira em Não Protocolados se o rascunho foi criado. Se foi, exclua-o ou anote o número; "
        "depois prepare uma nova execução."
    )


class CheckpointContext:
    def __init__(self, checkpoint: dict[str, Any], save: Callable[[dict[str, Any]], None], timeline: StepTimeline):
        self.checkpoint = checkpoint
        self._save = save
        self.timeline = timeline
        self.requests = lambda: 0  # set by the caller to the transport's request count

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

    def completed(self, phase: str) -> str | None:
        return self.checkpoint.get("completed", {}).get(phase)

    def reserve_remote_creation(self) -> None:
        if self.remote_draft_id is not None:
            raise InputError("Esta execução já tem um rascunho no PJe.")
        if self.checkpoint.get("creating"):
            raise CreationAmbiguous("Uma criação anterior desta execução ficou sem resposta do PJe.")
        self.checkpoint["creating"] = True
        self.save()

    def bind_remote_draft(self, remote_draft_id: str) -> None:
        self.checkpoint.update(draftId=remote_draft_id, creating=False, stage="created")
        self.save()
        self.timeline.record("create_draft", "remote_bound", item="draft-01")

    def record_phase_done(self, phase: str, fingerprint: str) -> None:
        self.checkpoint.setdefault("completed", {})[phase] = fingerprint
        self.checkpoint["stage"] = f"{phase}_complete"
        self.checkpoint.pop("currentPhase", None)
        self.save()
        self.timeline.record(phase, "phase_done", requests=self.requests())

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
        if item_ref and item_ref.startswith("doc-") and code in DOCUMENT_STATES:
            states = self.checkpoint.setdefault("documentStates", {})
            states[item_ref] = {"state": DOCUMENT_STATES[code]}
        self.timeline.record(phase, code, item=item_ref, status=status, requests=self.requests(), error=error_code)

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


class LocalArtifacts:
    """The run's own artifact store: each local PDF is copied in once and referenced by its bytes.

    A file already stored (same path, size and modification time, still live in the store) is not copied again, so
    a status or a resume does not re-read every PDF.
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
        info = path.stat()
        key = f"{path.resolve()}|{info.st_size}|{info.st_mtime_ns}"
        known = self._known()
        if key in known:
            try:
                artifact = self.store.stat(self.tenant, known[key])
            except FileNotFoundError:
                artifact = None
            if artifact is not None and artifact.pages is not None and artifact.size == info.st_size:
                return ArtifactRef(
                    artifact_id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size, pages=artifact.pages
                )
        with path.open("rb") as source:
            artifact = self.store.put(self.tenant, path.name, source)
        if artifact.pages is None:
            raise InputError("Um documento local não é um PDF válido.")
        known[key] = artifact.id
        write_checkpoint(self.index, known)
        return ArtifactRef(
            artifact_id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size, pages=artifact.pages
        )
