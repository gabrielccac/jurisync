"""What a local filing run did, step by step, saved next to its checkpoint (``filing-steps.json``).

Entries carry the phase, the event code, an opaque item reference (``doc-01``, ``party-active-01``), the status, an
issue code and the time: never a party's name, a CPF, a file name or a URL, in the file or in the log. Entries
accumulate across runs. Entries written by an older version (with a party or file name, or free error text) are kept
only by their allowlisted fields the first time the file is read.
"""

import json
import logging
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.checkpoint import now

log = logging.getLogger(__name__)
MAX_STEPS = 500
SLUG = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
ITEM = re.compile(r"^(?:doc|party|rep|subject|draft|phase)(?:-(?:active|passive|other|main|supporting))?-\d{2,4}$")
STATUSES = frozenset({"ok", "skipped", "failed", "warning", "running", "interrupted"})
RUN = re.compile(r"^[0-9a-z]{1,16}$")


def clean(entry: Any) -> dict[str, Any] | None:
    """An entry reduced to its allowlisted fields and values; an older entry keeps only that it happened."""
    if not isinstance(entry, dict):
        return None

    def kept(key: str, pattern: re.Pattern[str], default: str | None = None) -> str | None:
        value = entry.get(key)
        return value if isinstance(value, str) and pattern.match(value) else default

    status = entry.get("status")
    return {
        "run": kept("run", RUN, "legacy"),
        "stage": entry.get("stage")
        if isinstance(entry.get("stage"), str) and SLUG.match(entry["stage"].replace("-", "_"))
        else None,
        "phase": kept("phase", SLUG, "legacy"),
        "code": kept("code", SLUG, "legacy_step"),
        "item": kept("item", ITEM),
        "status": status if status in STATUSES else None,
        "at": kept("at", re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:+.Z-]+$"))
        or kept("startedAt", re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:+.Z-]+$")),
        "error": kept("error", SLUG),
    }


class StepTimeline:
    def __init__(self, path: Path | str | None, stage: str | None) -> None:
        self.path = Path(path) if path else None
        self.stage = stage
        self.run = uuid.uuid4().hex[:8]
        self.steps: list[dict[str, Any]] = []
        if self.path and self.path.exists():
            loaded = json.loads(self.path.read_text(encoding="utf-8")).get("steps", [])
            self.steps = [entry for entry in map(clean, loaded) if entry is not None]

    def record(
        self, phase: str, code: str, *, item: str | None = None, status: str = "ok", error: str | None = None
    ) -> None:
        entry = clean(
            {
                "run": self.run,
                "stage": self.stage,
                "phase": phase,
                "code": code,
                "item": item,
                "status": status,
                "at": now(),
                "error": error,
            }
        )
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
