"""Where a local filing run stands: read from its files, optionally confirmed against PJe.

A run is only ``complete`` when its checkpoint says so. Whether the *draft* is complete is a separate question that
only PJe answers: the read-only inspection (``PjeFilingAdapter.inspect``) compares the draft with the plan.
"""

import json
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.adapter import Inspection
from jurisync.connectors.pje.filing.checkpoint import pid_alive
from jurisync.connectors.pje.filing.local import migrate
from jurisync.connectors.pje.filing.manifest import DocumentManifest
from jurisync.connectors.pje.filing.plan import DraftPlan
from jurisync.connectors.pje.filing.timeline import StepTimeline
from jurisync.core.mcp import sanitize_diagnostics

LEGACY_COMPLETE = {"documents_complete", "characteristics_complete", "parties_complete", "verify_complete"}


def run_state(checkpoint: dict) -> str:
    """running / interrupted / failed / complete, from what the run last recorded about itself."""
    status = checkpoint.get("status")
    if status == "running":
        return "running" if pid_alive(checkpoint.get("pid")) else "interrupted"
    if status in ("complete", "failed", "interrupted", "partial"):
        return status
    # Checkpoints written before runs recorded a status: only the end-of-run label tells.
    return "complete" if checkpoint.get("stage") in LEGACY_COMPLETE else "unknown"


def _steps(checkpoint_path: Path | str) -> list[dict]:
    """The run's steps, read through the timeline's allowlist (an older file may hold names)."""
    return StepTimeline(Path(checkpoint_path).with_name("filing-steps.json"), None).steps


def pje_check(found: Inspection, manifest: DocumentManifest | None, documents_expected: bool = False) -> dict[str, Any]:
    """The inspection as the status shows it: per area, and the documents by reference. Documents the payload has
    but the run never pinned (a checkpoint from before the manifest) are reported as not checked, never verified."""
    check: dict[str, Any] = {
        "inNaoProtocolados": found.listed == "verified",
        "areas": found.areas,
        "verified": found.status == "verified",
    }
    if found.origin is not None:
        check["originEvidence"] = found.origin
    if manifest is not None and found.match is not None:
        match = found.match
        refs = {item.index: item.ref for item in manifest.items}
        check["documents"] = {
            "expected": len(manifest.items),
            "listed": match.listed,
            "complete": match.complete,
            "ok": [refs[i] for i in match.of("verified")],
            "missing": [refs[i] for i in match.of("missing")],
            "wrongType": [refs[i] for i in match.of("wrong_type")],
            "duplicates": [refs[i] for i in match.of("duplicate")],
            "unexpected": len(match.extras),
            "ordered": match.ordered,
        }
    elif documents_expected:
        # Not checked is not verified: the area says so too, whatever the inspection found without a manifest.
        check["documents"] = {"checked": False}
        check["areas"] = {**found.areas, "documents": "inconclusive"}
        check["verified"] = False
    return check


def run_status(
    checkpoint_path: Path | str,
    plan: DraftPlan | None = None,
    check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Status of one run. Pass the plan to compare phases with the record, and a PJe check to judge the draft."""
    checkpoint = migrate(json.loads(Path(checkpoint_path).read_text(encoding="utf-8")))
    state = run_state(checkpoint)
    steps = _steps(checkpoint_path)
    last_run = steps[-1].get("run") if steps else None
    current = [step for step in steps if step.get("run") == last_run]
    result: dict[str, Any] = {
        "draftId": checkpoint.get("draftId"),
        "state": state,
        "stage": checkpoint.get("stage"),
        "startedAt": checkpoint.get("startedAt"),
        "updatedAt": checkpoint.get("updatedAt"),
        # Recorded from an exception: it may name local paths or portal URLs, which the calling agent must not see.
        "error": sanitize_diagnostics(checkpoint["error"]) if checkpoint.get("error") else None,
        "pid": checkpoint.get("pid"),
        **({"creationAmbiguous": True} if checkpoint.get("creating") and not checkpoint.get("draftId") else {}),
        **({"documentStates": checkpoint["documentStates"]} if checkpoint.get("documentStates") else {}),
        **({"items": checkpoint["items"]} if checkpoint.get("items") else {}),
        "recentSteps": [
            {key: step.get(key) for key in ("phase", "code", "item", "status", "at")} for step in current[-4:]
        ],
    }
    if state in ("running", "interrupted") and checkpoint.get("currentPhase"):
        result["currentStep"] = checkpoint["currentPhase"]
    if plan is not None:
        ledger = checkpoint.get("completed", {})
        result["phases"] = {
            name: "done" if ledger.get(name) == plan.fingerprint(name) else "pending" for name in plan.phases
        }
    if check is not None:
        result["pje"] = check
        phases_done = all(value == "done" for value in result.get("phases", {}).values())
        if check["verified"]:
            result["conclusion"] = "verified" if phases_done else "complete_in_pje_record_incomplete"
        else:
            result["conclusion"] = "incomplete"
    else:
        result["conclusion"] = "not_checked"
    result["next"] = next_step(state, result)
    return result


def next_step(state: str, result: dict[str, Any]) -> str | None:
    """What to do next, from the run state and the PJe check: resume, review by hand, or nothing."""
    if result.get("creationAmbiguous"):
        return "needsHuman: check Não Protocolados for a draft this run may have created before starting a new run"
    areas = (result.get("pje") or {}).get("areas", {})
    if "needs_review" in areas.values():
        return "needsHuman: fix the listed items in PJe, or delete the draft and prepare a new run"
    if result.get("conclusion") == "verified":
        return None
    if state == "running":
        return "wait: the fill is still running"
    if state in ("failed", "interrupted", "unknown", "partial") or result.get("conclusion") == "incomplete":
        return "resume: call pje_fill_draft with stage resume"
    return None
