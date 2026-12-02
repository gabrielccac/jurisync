"""Fill a created draft end to end, one phase at a time.

Each phase reads the draft once, acts only on what is missing, and is recorded in the checkpoint with a fingerprint of
the payload it worked from. A re-run skips phases whose fingerprint still matches; `verify_all` ignores the record and
re-reads everything instead.
"""

from typing import TYPE_CHECKING, Any, cast

from jurisync.connectors.pje.filing.checkpoint import now, phase_fingerprints
from jurisync.connectors.pje.filing.payload import payload_subjects
from jurisync.connectors.pje.filing.timeline import StepTimeline

if TYPE_CHECKING:
    from jurisync.connectors.pje.filing.client import DraftClient


class FillMixin:
    def fill_draft(self, checkpoint, payload, timeline=None, *, verify_all=False, save=None):
        client = cast("DraftClient", self)
        timeline = timeline or StepTimeline(None, self, None)
        draft_url, draft_id = checkpoint["draftUrl"], checkpoint["draftId"]
        author = payload["author"]
        completed = checkpoint.setdefault("completed", {})
        found = {}

        def phase(name, key, run):
            if not verify_all and completed.get(name) == key:
                timeline.skip(name, "completed in an earlier run")
                return {"skipped": True}
            value = run()
            completed[name] = key
            checkpoint["stage"], checkpoint["updatedAt"] = f"{name}_complete", now()
            if save:
                save(checkpoint)
            return value

        def draft_listing():
            if "row" not in found:
                with timeline.step("find draft in Não Protocolados"):
                    found["row"] = client._pending_row(draft_id, author["name"])
            if found["row"] is None:
                raise RuntimeError("The filled draft was not found in Não Protocolados")
            return found["row"]

        def subjects():
            with timeline.step("subjects"):
                return client.add_subjects(draft_url, payload_subjects(payload))

        def parties():
            out = {}
            panel = None
            with timeline.step("party panel"):
                panel = client.party_panel(draft_url)

            def add(step, call, **details):
                # A snapshot only answers "is it there?" until something is added; after that each item re-reads.
                nonlocal panel
                with timeline.step(step, **details):
                    result = call(panel)
                changed = result.get("alreadyAdded") is not True or (result.get("address") or {}).get("changed", False)
                if changed:
                    panel = None
                return result

            out["author"] = add(
                "author",
                lambda p: client.add_author(draft_url, payload["authorCpf"], author["name"], author.get("address"), p),
            )
            if "attorney" in payload:
                out["attorney"] = add("attorney", lambda p: client.add_attorney(draft_url, payload["attorney"], p))
            if "passive" in payload:
                out["passive"] = add(
                    "passive body", lambda p: client.add_passive_body(draft_url, payload["passive"], p)
                )
            if "otherParticipants" in payload:
                out["otherParticipants"] = [
                    add(
                        "other participant",
                        lambda p, body=body: client.add_other_participant(draft_url, body, p),
                        party=body.get("name"),
                    )
                    for body in payload["otherParticipants"]
                ]
            return out

        def characteristics():
            with timeline.step("characteristics"):
                return client.save_characteristics(draft_url, payload["characteristics"])

        def documents():
            def progress(states):
                # What each document looks like after every round, so a stopped run says where it stands.
                checkpoint["documentStates"], checkpoint["updatedAt"] = states, now()
                if save:
                    save(checkpoint)

            return client.add_documents(draft_listing()["draftUrl"], payload["documents"], timeline, progress)

        prints = phase_fingerprints(payload)
        added = phase("subjects", prints["subjects"], subjects)
        result: dict[str, Any] = {
            ("subject" if "subject" in payload else "subjects"): added[0]
            if "subject" in payload and isinstance(added, list)
            else added
        }
        filled = phase("parties", prints["parties"], parties)
        result.update({"parties": filled} if filled.get("skipped") else filled)
        if "characteristics" in payload:
            result["characteristics"] = phase("characteristics", prints["characteristics"], characteristics)
        if "documents" in payload:
            result["documents"] = phase("documents", prints["documents"], documents)
        if "documents" in payload and result["documents"].get("skipped"):
            # The ledger skipped the upload, so confirm in PJe that the documents are still on the draft.
            main = payload["documents"]["main"]
            expected = [{"path": main["path"], "type": main.get("type", "Petição inicial")}]
            expected += payload["documents"].get("supporting", [])
            with timeline.step("documents check"):
                try:
                    client._require_listed(client.review_documents(draft_listing()["draftUrl"]), expected)
                except RuntimeError:
                    completed.pop("documents", None)  # the next run uploads what is missing
                    if save:
                        save(checkpoint)
                    raise
        draft_listing()
        result["pending"] = {"draftId": draft_id, "inNaoProtocolados": True}
        return result
