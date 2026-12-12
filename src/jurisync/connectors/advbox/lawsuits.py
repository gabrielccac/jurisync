"""Lawsuits of ``AdvboxClient``: one lawsuit's data, movements and history, and the guarded create and edit."""

import json
import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.advbox.common_parsers import iso_to_br, parse_created_url, unapplied_fields
from jurisync.connectors.advbox.customer_parsers import parse_customer_lawsuits
from jurisync.connectors.advbox.form_parsers import parse_form
from jurisync.connectors.advbox.lawsuit_parsers import (
    build_lawsuit_body,
    lawsuit_overrides,
    parse_last_movement_rows,
    parse_lawsuit_detail,
    parse_lawsuit_form,
    parse_lawsuit_history,
    parse_movements,
)
from jurisync.connectors.advbox.records import customer_state
from jurisync.connectors.advbox.session import AdvboxSession, require_writes
from jurisync.connectors.advbox.writes import UnconfirmedWriteError, _plain
from jurisync.core.errors import InputError, NotFound

MIN_MOVEMENT_CHARS = 10  # the public API's minimum for a manual movement
MAX_MOVEMENT_CHARS = 2000
# The form's party lists and where the lawsuit detail names them.
PARTY_KEYS = {"customer_list[]": "customers", "contrary_list[]": "contraryParties"}


if TYPE_CHECKING:
    from jurisync.connectors.advbox.customers import CustomersMixin
    from jurisync.connectors.advbox.reads import ReadsMixin
    from jurisync.connectors.advbox.stages import StagesMixin
    from jurisync.connectors.advbox.writes import WritesMixin


class LawsuitsMixin:
    """Lawsuit reads, manual movements and the lawsuit's own form."""

    session: AdvboxSession
    if TYPE_CHECKING:
        _table_payload = ReadsMixin._table_payload
        customer_form = CustomersMixin.customer_form
        list_customers = ReadsMixin.list_customers
        lawsuit_page = StagesMixin.lawsuit_page
        lawsuit_form = StagesMixin.lawsuit_form
        sub_stages = StagesMixin.sub_stages
        _exclusive = WritesMixin._exclusive
        _post_once = WritesMixin._post_once

    # -- reads -----------------------------------------------------------------------------------------------------

    def _lawsuit_html(self, lawsuit_id):
        try:
            return self.lawsuit_page(lawsuit_id)
        except RuntimeError as error:
            if re.search(r"failed \((403|404)\)", str(error)):
                raise NotFound(f"ADVBOX has no lawsuit {lawsuit_id} that this user can open") from None
            raise

    def get_lawsuit(self, lawsuit_id):
        """The lawsuit's data as plain values (from its edit form). A lawsuit this user may only view comes with fewer
        fields (no stage, group or responsible): those are ``None``."""
        detail = parse_lawsuit_detail(self._lawsuit_html(lawsuit_id))
        if detail["lawsuitId"] != str(lawsuit_id):
            raise ValueError(f"ADVBOX returned lawsuit {detail['lawsuitId']}, not {lawsuit_id}")
        return detail

    def _snapshot(self, lawsuit_id):
        """``(form, detail)`` of one read of the lawsuit's edit page: the fields as the screen would save them, and
        the lawsuit as plain values. A form without the group, stage and responsible fields is the view-only one: it
        is refused, because saving it would send those fields blank."""
        html = self._lawsuit_html(lawsuit_id)
        try:
            form = parse_lawsuit_form(html)
        except ValueError:
            raise InputError(
                f"the form ADVBOX gives this user for lawsuit {lawsuit_id} has no stage field: it is read-only for them",
                next_step="este usuário do ADVBOX só consulta o processo; peça a quem pode editá-lo.",
            ) from None
        names = {name for name, _ in form["pairs"]}
        if not {"groups_id", "type_lawsuits_id", "users_id"} <= names:
            raise InputError(
                f"the form ADVBOX gives this user for lawsuit {lawsuit_id} lacks the group, type or responsible field",
                next_step="este usuário do ADVBOX não pode editar este processo; peça a quem pode.",
            )
        detail = parse_lawsuit_detail(html)
        if form["lawsuitId"] != str(lawsuit_id):
            raise ValueError(f"ADVBOX returned the form of lawsuit {form['lawsuitId']}, not {lawsuit_id}")
        return form, detail

    def list_movements(self, lawsuit_id, *, origin=None):
        """The lawsuit's movements, court and manual (``origin`` keeps one kind). ADVBOX ignores the screen's
        "do tribunal" filter, so the kind is told by each movement's own markup."""
        html = self.session.post("/filter-movements", {"id": str(lawsuit_id), "type": "all"})
        movements = parse_movements(html)
        return [item for item in movements if origin in (None, item["origin"])]

    def lawsuit_history(self, lawsuit_id, *, full=False):
        """The history tab: tasks, stage changes, intimações, entries and registration. ``full`` asks for all of it
        (the screen first shows about 50 tasks). Returns ``(items, more)``: ``more`` is True when the screen offers
        "mostrar todas" (the page was cut and ``full`` would read the rest)."""
        html = self.session.post(
            f"/lawsuits/history/{quote(str(lawsuit_id), safe='')}", {"limit": "unlimit" if full else "limit"}
        )
        return parse_lawsuit_history(html), bool(re.search(r'<li\b[^>]*class="[^"]*\bmore\b', html))

    def last_movements(self, *, captured="all", dateFrom="", dateTo="", page=1, pageSize=50, search="", filters=None):
        """The latest movement of each lawsuit, most recent first (the listing's own sort). ``captured`` is the
        screen's preset (``today``, ``weekly``, ``month``, ``no_update_30``...). ADVBOX has no movement date range:
        ``dateFrom``/``dateTo`` (ISO) cut the page that came back."""
        payload = self._table_payload(
            "lawsuits",
            page=page,
            pageSize=pageSize,
            search=search,
            sortColumn=5,
            sortDir="desc",
            filters={**(filters or {}), "captured": captured},
        )
        result = parse_last_movement_rows(payload)
        records = [
            record
            for record in result["records"]
            if (not dateFrom or record["date"] >= dateFrom) and (not dateTo or record["date"] <= dateTo)
        ]
        return {**result, "records": records}

    # -- manual movements --------------------------------------------------------------------------------------------

    def create_movement(self, lawsuit_id, date, text, *, dry_run=False):
        """Register a manual movement (andamento) on a lawsuit. The same text on the same day is returned instead
        (``duplicate``); a new one is confirmed by listing the movements again (ADVBOX does not return its id)."""
        if not dry_run:
            require_writes()
        text = str(text or "").strip()
        if not MIN_MOVEMENT_CHARS <= len(text) <= MAX_MOVEMENT_CHARS:
            raise ValueError(f"text must have {MIN_MOVEMENT_CHARS} to {MAX_MOVEMENT_CHARS} characters")
        day = iso_to_br(date, "date")
        if not day:
            raise ValueError("date is required")
        with self._exclusive():
            before = [item for item in self.list_movements(lawsuit_id) if item["origin"] == "manual"]
            # ADVBOX's listing collapses white space, so the text is compared the same way.
            listed = " ".join(text.split())
            same = next((item for item in before if item["date"] == date and item["text"] == listed), None)
            if same:
                return {"lawsuitId": str(lawsuit_id), "created": False, "duplicate": True, "movement": same}
            if dry_run:
                return {
                    "dryRun": True,
                    "lawsuitId": str(lawsuit_id),
                    "date": date,
                    "text": text,
                    "manualMovements": len(before),
                }
            _, cause = self._post_once(
                "/movements", {"date": day, "movement": text, "lawsuit_id": str(lawsuit_id)}, "the movement"
            )
            known = {item["movementId"] for item in before}
            fresh = [
                item
                for item in self.list_movements(lawsuit_id, origin="manual")
                if item["movementId"] not in known and item["date"] == date and item["text"] == listed
            ]
        if len(fresh) != 1:
            raise UnconfirmedWriteError(
                "ADVBOX did not confirm the movement: it is not listed in the lawsuit afterwards"
                + (f" ({_plain(cause) or type(cause).__name__})" if cause else "")
                + ". List the movements (advbox_list_movements) before retrying; do not repeat the call without checking."
            )
        return {"lawsuitId": str(lawsuit_id), "created": True, "duplicate": False, "movement": fresh[0]}

    def delete_movement(self, lawsuit_id, movement_id, *, dry_run=False):
        """Delete a manual movement of the lawsuit (court movements have no delete). Confirmed by listing again."""
        if not dry_run:
            require_writes()
        with self._exclusive():
            manual = [item for item in self.list_movements(lawsuit_id) if item["origin"] == "manual"]
            target = next((item for item in manual if item["movementId"] == str(movement_id)), None)
            if target is None:
                raise NotFound(f"lawsuit {lawsuit_id} has no manual movement {movement_id}")
            if dry_run:
                return {"dryRun": True, "lawsuitId": str(lawsuit_id), "movement": target}
            cause = None
            try:
                self.session.delete(f"/movements/{quote(str(movement_id), safe='')}")
            except (RuntimeError, RequestException) as error:
                cause = error
            still = [item["movementId"] for item in self.list_movements(lawsuit_id, origin="manual")]
        if str(movement_id) in still:
            if cause:
                raise RuntimeError(f"{_plain(cause)}. The movement was not deleted.") from cause
            raise UnconfirmedWriteError(
                f"ADVBOX answered, but movement {movement_id} is still listed: the deletion is NOT confirmed."
            )
        return {"lawsuitId": str(lawsuit_id), "deleted": True, "movement": target, "confirmedBy": "listed again"}

    # -- lawsuit form ------------------------------------------------------------------------------------------------

    def _action_types(self, group_id):
        """The action types of a group, as the screen loads them when the group changes."""
        payload = self.session.post(f"/typesLawsuits/{quote(str(group_id), safe='')}", {})
        data = json.loads(payload) if isinstance(payload, str) else payload
        return {
            str(item["id"]): str(item.get("type") or "")
            for item in data
            if isinstance(item, dict) and item.get("is_active", 1) in (1, "1", True)
        }

    def _check_classification(self, group_id, type_id):
        if str(type_id) not in self._action_types(group_id):
            raise InputError(
                f"action type {type_id} does not belong to group {group_id}",
                next_step="use os ids de advbox_get_settings(table='lawsuit_types'): cada tipo pertence a um grupo.",
            )

    def _check_stage(self, form, stage_id, sub_stage_id):
        """The stage (Fase) and sub-stage (Etapa) must exist, and the sub-stage must not start a workflow: entering
        it would make ADVBOX create the workflow's tasks."""
        known = {str(option["value"]) for option in form["selects"]["steps_id"]["options"] if option["value"]}
        if str(stage_id) not in known:
            raise InputError(
                f"unknown stage id {stage_id}", next_step="use os ids de advbox_list_task_filters (stages)."
            )
        options = {option["id"]: option for option in self.sub_stages(stage_id)}
        if str(sub_stage_id) not in options:
            listed = ", ".join(f"{key} ({option['label']})" for key, option in options.items()) or "none"
            raise InputError(f"unknown sub-stage id {sub_stage_id} for stage {stage_id}; options: {listed}")
        if options[str(sub_stage_id)]["workflowId"]:
            raise InputError(
                f"sub-stage {sub_stage_id} starts an ADVBOX workflow (it would create tasks)",
                next_step="escolha uma etapa sem fluxo de trabalho; o conector não dispara fluxos ao criar processo.",
            )

    def _exists(self, process_number):
        """Whether a lawsuit with this CNJ already exists (the screen's own check)."""
        answer = self.session.post(f"/lawsuits/exists/{quote(process_number.replace('/', '|'), safe='')}", {})
        return bool(str(answer or "").strip())

    def create_lawsuit(self, fields, customer_ids, *, stage_id, sub_stage_id, contrary_ids=(), dry_run=False):
        """Create a lawsuit like the "Novo processo" screen. ``fields`` are the keys of ``LAWSUIT_FIELDS`` (group and
        action type are required); the parties, the stage (Fase) and sub-stage (Etapa) are explicit. A CNJ number that
        already exists is refused; the new lawsuit is read back to confirm it."""
        if not dry_run:
            require_writes()
        if not customer_ids:
            raise ValueError("at least one customer (party) is required")
        if not (fields.get("groupId") and fields.get("actionTypeId")):
            raise ValueError("groupId and actionTypeId are required")
        lawsuit_overrides(fields)  # validated before anything is read
        with self._exclusive():
            html = self.session.using(
                lambda s: s.get_html(f"/lawsuits/create?id={quote(str(customer_ids[0]), safe='')}")
            )
            form = parse_form(html, "lawsuit-data")
            self._check_group(form, fields["groupId"])
            self._check_classification(fields["groupId"], fields["actionTypeId"])
            self._check_stage(form, stage_id, sub_stage_id)
            number = fields.get("processNumber")
            if number and self._exists(number):
                raise InputError(
                    f"a lawsuit with CNJ {number} already exists",
                    code="duplicate",
                    next_step="use o processo existente (advbox_list_lawsuits com search) em vez de criar outro.",
                )
            extra = {
                "customer_list[]": [str(item) for item in customer_ids],
                "contrary_list[]": [str(item) for item in contrary_ids],
                "steps_id": str(stage_id),
                "stages_id": str(sub_stage_id),
            }
            body = build_lawsuit_body(form, fields, extra)
            if dry_run:
                return {
                    "dryRun": True,
                    "fields": sorted(k for k, v in fields.items() if v is not None),
                    "fieldCount": len(body),
                }
            known = self._customer_lawsuits(customer_ids[0])
            response, cause = self._post_once("/lawsuits", body, "the new lawsuit")
            created = self._created_lawsuit(response, customer_ids[0], known)
        if created is None:
            raise UnconfirmedWriteError(
                "ADVBOX did not confirm the new lawsuit"
                + (f" ({_plain(cause) or type(cause).__name__})" if cause else "")
                + ". List the customer's lawsuits (advbox_get_customer) before retrying; do not repeat the call without "
                "checking."
            )
        return {"created": True, "lawsuit": self.get_lawsuit(created)}

    def _check_group(self, form, group_id):
        known = {str(option["value"]) for option in form["selects"]["groups_id"]["options"] if option["value"]}
        if str(group_id) not in known:
            raise InputError(
                f"unknown action group id {group_id}", next_step="use os ids de advbox_get_settings(table='groups')."
            )

    def _customer_lawsuits(self, customer_id):
        html = self.session.using(lambda s: s.get_html(f"/search/lawsuits/{quote(str(customer_id), safe='')}"))
        return {item["lawsuitId"] for item in parse_customer_lawsuits(html)}

    def _created_lawsuit(self, response, customer_id, known):
        """The id of the lawsuit just created: named in ADVBOX's answer, else the one new lawsuit of the customer."""
        if response is not None:
            try:
                return parse_created_url(response, r"lawsuits/(\d+)/edit")
            except ValueError:
                pass
        fresh = self._customer_lawsuits(customer_id) - known
        return fresh.pop() if len(fresh) == 1 else None

    def _party_plan(self, before, customer_ids, contrary_ids):
        """``(send, names)`` for the parties of a lawsuit edit: ``send`` maps the form's party list (``customer_list[]``,
        ``contrary_list[]``) to the ids to save, only for the lists that differ from the lawsuit's own; ``names``
        maps every id of the final lists to a name. The people asked for must exist and be active."""
        if customer_ids is not None and not customer_ids:
            raise ValueError("customerIds cannot be empty: a lawsuit keeps at least one client")
        current = {"customer_list[]": before["customers"], "contrary_list[]": before["contraryParties"]}
        asked = {"customer_list[]": customer_ids, "contrary_list[]": contrary_ids}
        names = {party["id"]: party["name"] for parties in current.values() for party in parties}
        final = {
            key: [str(item) for item in dict.fromkeys(ids)]
            if ids is not None
            else [party["id"] for party in current[key]]
            for key, ids in asked.items()
        }
        both = set(final["customer_list[]"]) & set(final["contrary_list[]"])
        if both:
            raise InputError(
                f"person {', '.join(sorted(both))} cannot be both client and opposing party",
                next_step="tire a pessoa de uma das duas listas.",
            )
        for person in sorted({item for ids in final.values() for item in ids} - names.keys()):
            state, names[person] = customer_state(self, person)
            if state != "active":
                raise InputError(
                    f"person {person} is archived",
                    next_step="restaure a pessoa (advbox_update_archive) ou escolha outra.",
                )
        send = {
            key: final[key]
            for key in final
            if asked[key] is not None and set(final[key]) != {p["id"] for p in current[key]}
        }
        return send, {key: [{"id": item, "name": names[item]} for item in final[key]] for key in final}

    def update_lawsuit(self, lawsuit_id, changes, *, customer_ids=None, contrary_ids=None, dry_run=False):
        """Change fields of a lawsuit (``LAWSUIT_FIELDS``; ``None`` keeps, ``""`` clears a date or the CNJ) and/or its
        parties (``customer_ids``: the clients; ``contrary_ids``: the opposing parties; ``None`` keeps, a list replaces
        the whole list): the form is read, the changes are applied and the whole form is saved, like the screen. The
        sharing with partner offices (``account_list[]``) is never touched. Stage and sub-stage are changed by
        ``update_lawsuit_stage``. Confirmed by reading the form again."""
        if not dry_run:
            require_writes()
        changes = changes or {}
        overrides = lawsuit_overrides(changes)
        if not overrides and customer_ids is None and contrary_ids is None:
            raise ValueError("nothing to change: pass at least one field or party list")
        with self._exclusive():
            form, before = self._snapshot(lawsuit_id)
            parties, final = self._party_plan(before, customer_ids, contrary_ids)
            if not overrides and not parties:
                return {"lawsuitId": str(lawsuit_id), "unchanged": True, "changed": [], "lawsuit": before} | (
                    {"dryRun": True} if dry_run else {}
                )
            if "groups_id" in overrides:
                self._check_classification(overrides["groups_id"], overrides["type_lawsuits_id"])
            number = overrides.get("process_number")
            if number and number != before["processNumber"] and self._exists(number):
                raise InputError(f"a lawsuit with CNJ {number} already exists", code="duplicate")
            body = build_lawsuit_body(form, changes, parties)
            wanted = sorted(key for key, value in changes.items() if value is not None)
            wanted += sorted(PARTY_KEYS[key] for key in parties)
            if dry_run:
                shown = {PARTY_KEYS[key]: final[key] for key in parties}
                return {
                    "dryRun": True,
                    "lawsuitId": str(lawsuit_id),
                    "fields": wanted,
                    "fieldCount": len(body),
                    **({"parties": shown} if shown else {}),
                }
            _, cause = self._post_once(f"/lawsuits/{quote(str(lawsuit_id), safe='')}", body, "the lawsuit's data")
            try:
                after_form, after = self._snapshot(lawsuit_id)
            except Exception as error:  # noqa: BLE001 - the outcome is unknown: say so
                raise UnconfirmedWriteError(
                    f"ADVBOX {'did not answer' if cause else 'answered'}, but the lawsuit could not be read again "
                    f"({_plain(error)}): the change of lawsuit {lawsuit_id} is NOT confirmed. Read it before retrying."
                ) from error
        missing = unapplied_fields(overrides, after_form["pairs"])
        missing += [
            PARTY_KEYS[key]
            for key, ids in parties.items()
            if {party["id"] for party in after[PARTY_KEYS[key]]} != set(ids)
        ]
        if missing:
            raise UnconfirmedWriteError(
                f"The lawsuit form read back without the change of {', '.join(missing)}: the edit is NOT confirmed. "
                "Read the lawsuit (advbox_get_lawsuit) before retrying."
            )
        changed = sorted(key for key in before if key != "lawsuitId" and before[key] != after[key])
        return {"lawsuitId": str(lawsuit_id), "changed": changed, "lawsuit": after}
