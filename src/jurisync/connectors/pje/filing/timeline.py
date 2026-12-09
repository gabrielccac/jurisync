"""What a local filing run did, step by step, saved next to its checkpoint (``filing-steps.json``).

Entries carry the phase, the event code, an opaque item reference (``doc-01``, ``party-active-01``), the status and the
PJe requests made since the previous entry: never a party's name, a CPF, a file name or a URL, in the file or in the log.
Entries accumulate across runs, so a re-run appends instead of replacing the history.
"""

import json
import logging
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.checkpoint import now

log = logging.getLogger(__name__)
MAX_STEPS = 500


class StepTimeline:
    def __init__(self, path: Path | str | None, stage: str | None) -> None:
        self.path = Path(path) if path else None
        self.stage = stage
        self.run = uuid.uuid4().hex[:8]
        self.steps: list[dict[str, Any]] = []
        self.requests = 0
        if self.path and self.path.exists():
            self.steps = json.loads(self.path.read_text(encoding="utf-8")).get("steps", [])

    def record(
        self,
        phase: str,
        code: str,
        *,
        item: str | None = None,
        status: str = "ok",
        requests: int = 0,
        error: str | None = None,
    ) -> None:
        entry = {
            "run": self.run,
            "stage": self.stage,
            "phase": phase,
            "code": code,
            "item": item,
            "status": status,
            "requests": max(0, requests - self.requests),
            "at": now(),
            "error": error,
        }
        self.requests = max(self.requests, requests)
        self.steps = [*self.steps, entry][-MAX_STEPS:]
        log.info("%s %s %s %s", phase, code, item or "-", status)
        self._save()

    def current(self) -> list[dict[str, Any]]:
        return [step for step in self.steps if step.get("run") == self.run]

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp = tempfile.mkstemp(dir=self.path.parent, prefix=".timeline-")
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump({"steps": self.steps}, output, ensure_ascii=False, indent=2)
        os.chmod(temp, 0o600)
        os.replace(temp, self.path)
