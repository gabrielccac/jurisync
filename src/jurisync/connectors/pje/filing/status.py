"""Where a filing run stands: read from its files, optionally confirmed against PJe.

A run is only `complete` when its checkpoint says so. Whether the *draft* is complete is a separate question that only
PJe can answer, so `check_pje` reads the draft's documents and compares them with the payload.
"""

import json
from pathlib import Path
from typing import Any

from jurisync.connectors.pje.filing.checkpoint import phase_fingerprints, pid_alive
from jurisync.connectors.pje.filing.documents import documents_diff
from jurisync.core.mcp import sanitize_diagnostics

LEGACY_COMPLETE = {"documents_complete", "characteristics_complete", "parties_complete"}


def run_state(checkpoint):
    """running / interrupted / failed / complete, from what the run last recorded about itself."""
    status = checkpoint.get("status")
    if status == "running":
        return "running" if pid_alive(checkpoint.get("pid")) else "interrupted"
    if status in ("complete", "failed", "interrupted"):
        return status
    # Checkpoints written before runs recorded a status: only the end-of-run label tells.
    return "complete" if checkpoint.get("stage") in LEGACY_COMPLETE else "unknown"


def _steps(checkpoint_path):
    path = Path(checkpoint_path).with_name("filing-steps.json")
    return json.loads(path.read_text(encoding="utf-8")).get("steps", []) if path.exists() else []


def run_status(checkpoint_path, payload=None, client=None):
    """Status of one run. Pass a payload to compare phases with the ledger, and a client to check PJe live."""
    checkpoint = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
    state = run_state(checkpoint)
    steps = _steps(checkpoint_path)
    last_run = steps[-1]["run"] if steps else None
    current = [step for step in steps if step["run"] == last_run]
    result = {
        "draftId": checkpoint.get("draftId"),
        "state": state,
        "stage": checkpoint.get("stage"),
        "startedAt": checkpoint.get("startedAt"),
        "updatedAt": checkpoint.get("updatedAt"),
        # Recorded from an exception: it may name local paths or portal URLs, which the calling agent must not see.
        "error": sanitize_diagnostics(checkpoint["error"]) if checkpoint.get("error") else None,
        "pid": checkpoint.get("pid"),
        **({"documentStates": checkpoint["documentStates"]} if checkpoint.get("documentStates") else {}),
        "recentSteps": [
            {key: step.get(key) for key in ("step", "document", "status", "seconds", "requests", "startedAt")}
            for step in current[-4:]
        ],
    }
    running = [step for step in current if step["status"] in ("running", "interrupted")]
    if running:
        result["currentStep"] = running[-1]["step"]
    if payload is not None:
        ledger = checkpoint.get("completed", {})
        result["phases"] = {
            name: "done" if ledger.get(name) == key else "pending" for name, key in phase_fingerprints(payload).items()
        }
    if client is not None and payload is not None:
        result["pje"] = _check_pje(client, checkpoint, payload)
        phases_done = all(value == "done" for value in result["phases"].values())
        if result["pje"]["verified"]:
            result["conclusion"] = "verified" if phases_done else "complete_in_pje_record_incomplete"
        else:
            result["conclusion"] = "incomplete"
    else:
        result["conclusion"] = "not_checked"
    result["next"] = next_step(state, result)
    return result


def next_step(state, result):
    """What to do next, from the run state and the PJe check: resume, review by hand, or nothing."""
    problems = (result.get("pje") or {}).get("documents", {})
    if problems.get("wrongType") or problems.get("duplicates"):
        return "needsHuman: fix the listed documents in PJe, or delete the draft and prepare a new run"
    if result.get("conclusion") == "verified":
        return None
    if state == "running":
        return "wait: the fill is still running"
    if state in ("failed", "interrupted", "unknown") or result.get("conclusion") == "incomplete":
        return "resume: call pje_fill_draft with stage resume"
    return None


def _check_pje(client, checkpoint, payload):
    row = client._pending_row(checkpoint["draftId"], payload["author"]["name"])
    check: dict[str, Any] = {"inNaoProtocolados": row is not None}
    expected = []
    if "documents" in payload:
        main = payload["documents"]["main"]
        expected = [{"path": main["path"], "type": main.get("type", "Petição inicial")}]
        expected += payload["documents"].get("supporting", [])
    if row is None:
        check.update(documents={"expected": len(expected), "missing": [Path(i["path"]).name for i in expected]})
        check["verified"] = False
        return check
    listed = client.review_documents(row["draftUrl"]) if expected else []
    diff = documents_diff(listed, expected)
    check["documents"] = {
        "expected": len(expected),
        "listed": len(listed),
        "missing": diff["missing"],
        "wrongType": diff["wrongType"],
        "duplicates": diff["duplicates"],
        "unexpected": diff["unexpected"],
        "ok": diff["ok"],
        "onDraft": [{"name": item["name"], "type": item["type"]} for item in listed],
    }
    check["verified"] = diff["verified"]
    return check
