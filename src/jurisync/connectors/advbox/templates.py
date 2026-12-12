"""ADVBOX document templates ("Modelos e IA"): list, read, create and edit.

A template is a text (header, body, footer) with merge fields ``[[Name]]``. The library lists them; the template form
(``/documents/<id>/edit``) holds the stored text; saving sends the whole form, like the screen. A template is never
made public from here (``is_public`` is always 0) and ADVBOX has no way to delete one, only to archive it.
"""

import re
from urllib.parse import quote, urlencode

from jurisync.connectors.advbox.client import UnconfirmedWriteError, _plain
from jurisync.connectors.advbox.common_parsers import parse_created_url
from jurisync.connectors.advbox.form_parsers import build_form_body
from jurisync.connectors.advbox.session import require_writes
from jurisync.connectors.advbox.templates_fields import GROUPS, KNOWN, closest
from jurisync.connectors.advbox.templates_parsers import (
    REGIONS,
    build_document,
    field_names,
    html_to_text,
    parse_library,
    parse_template_form,
    text_to_html,
)
from jurisync.core import responses
from jurisync.core.errors import InputError, NotFound

PAGE = 48  # templates ADVBOX's library answers per request
MAX_NAME = 50
MAX_HEADER_CHARS = 2000
KINDS = {"petition": "1", "contract": "2", "appeal": "3", "document": "4"}
LEVELS = {"simple": "1", "medium": "2", "high": "3"}
SIDES = ("top", "right", "bottom", "left")
# What ``update_template`` calls each form field it changed.
CHANGES = {
    "name": "name",
    "documents_type_id": "kind",
    "areas_expertise_id": "area",
    "level": "level",
    "letterhead": "letterhead",
}


def template_name(name):
    """A template name as the screen's box takes it: 1 to 50 characters, white space collapsed."""
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name or len(name) > MAX_NAME:
        raise InputError(f"The template name has 1 to {MAX_NAME} characters.")
    return name


def margins_pairs(margins):
    """``"top,right,bottom,left"`` in centimetres as the form's four fields."""
    values = str(margins).split(",")
    try:
        numbers = [float(value) for value in values]
    except ValueError:
        numbers = []
    if len(numbers) != 4 or not all(0 <= number <= 10 for number in numbers):
        raise InputError("Margins are four numbers 'top,right,bottom,left' in cm, each from 0 to 10, e.g. '2,2,2,2'.")
    return {side: f"{number:.2f}" for side, number in zip(SIDES, numbers, strict=True)}


def unknown_fields(names):
    """A warning per ``[[Name]]`` that is not a field ADVBOX's editor fills (it would stay as text), with the
    nearest known names."""
    warnings = []
    for name in names:
        if name not in KNOWN:
            near = closest(name)
            hint = (
                f" Did you mean {' or '.join(near)}?"
                if near
                else " List them with advbox_list_templates(scope='fields')."
            )
            warnings.append(f"[[{name}]] is not an ADVBOX merge field and will not be filled.{hint}")
    return warnings


def _summary(template_id, parsed, *, copy=False):
    values = parsed["values"]
    name = values.get("name", "")
    return {
        "templateId": str(template_id),
        "name": name.strip().removeprefix("Cópia de ").strip() if copy else name,
        "type": parsed["type"][1] or None,
        "area": parsed["area"][1] or None,
        "level": parsed["level"][1] or None,
        "group": parsed["group"][1] or None,
        "margins": ",".join(values.get(side, "2.00") for side in SIDES),
        "letterhead": values.get("letterhead") == "1",
        "public": values.get("is_public") == "1",
    }


def _texts(parsed):
    return {region: html_to_text(parsed["regions"][region]) for region in REGIONS}


def _applied(values, overrides):
    """The overrides a form read back does not show (margins compare as numbers)."""
    missing = []
    for key, wanted in overrides.items():
        if key in ("_method", "document"):
            continue
        shown = values.get(key, "")
        same = shown == wanted
        if key in SIDES and not same:
            try:
                same = float(shown) == float(wanted)
            except ValueError:
                pass
        if not same:
            missing.append(key)
    return missing


def read_post(session, path, form):
    """A form POST that only reads (the library list, the merge data): CSRF token, one retry after a 429."""
    return session.using(
        lambda s: s.with_csrf(lambda token: s.post_form(path, urlencode({**form, "_token": token}), retry_429=True))
    )


class AdvboxTemplates:
    def __init__(self, client):
        self._client = client

    @property
    def session(self):
        """The client's session, resolved on every call (it is replaced when an office's credentials change)."""
        return self._client.session

    def _library(self, form):
        return read_post(self.session, "/library", form)

    def _page(self, path):
        return self.session.using(lambda s: s.get_html(path))

    def _form(self, path, template_id=None):
        try:
            return parse_template_form(self._page(path))
        except (ValueError, RuntimeError) as error:
            if isinstance(error, RuntimeError) and "(404)" not in str(error):
                raise
            raise NotFound(
                f"ADVBOX did not open template {template_id or ''} ({_plain(error)}).",
                next_step="confira o id em advbox_list_templates; os modelos da biblioteca pública só podem ser lidos.",
            ) from error

    # -- reading ---------------------------------------------------------------------------------------------

    def list_templates(self, scope="own", search="", kind="", offset=0):
        """A page of the library (48 templates per request). ``scope``: ``own`` (the office's), ``public`` (the shared
        library) or ``archived`` (the trash). ``kind`` filters the first two."""
        if scope == "archived" and kind:
            raise InputError(
                "ADVBOX filters the trash by one value, so kind cannot be combined with scope 'archived'.",
                next_step="liste o arquivo sem kind e procure pelo nome (search).",
            )
        form = {
            "search": search,
            "type": "deleted" if scope == "archived" else KINDS.get(kind, ""),
            "start": offset,
            "is_public": int(scope == "public"),
            "version": "v3",
        }
        rows = parse_library(self._library(form))
        shown = responses.slice_budget(rows)
        more = {"offset": offset + len(shown)} if len(rows) >= PAGE or len(shown) < len(rows) else None
        return {"success": True, **responses.listing(shown, key="templates", total=None, more=more, scope=scope)}

    def merge_fields(self):
        return {"success": True, "fields": {source: list(names) for source, names in GROUPS.items()}}

    def get_template(self, template_id, scope="own", offset=0, max_chars=20000):
        """One template: its data, and its text as plain text with the fields as ``[[Name]]`` (``offset`` and
        ``max_chars`` page the body). A public template is read from its "copy" form (``scope='public'``)."""
        copy = scope == "public"
        path = (
            f"/documents/create?copy={quote(str(template_id), safe='')}"
            if copy
            else f"/documents/{quote(str(template_id), safe='')}/edit"
        )
        parsed = self._form(path, template_id)
        texts = _texts(parsed)
        body = {"text": texts["content"]}
        responses.fit_texts([body], offset=offset, limit=max_chars)
        return {
            "success": True,
            **_summary(template_id, parsed, copy=copy),
            "fields": field_names("\n".join(texts.values())),
            "header": texts["header"][:MAX_HEADER_CHARS],
            **body,
            "footer": texts["footer"][:MAX_HEADER_CHARS],
        }

    def _named(self, name):
        """The office's active templates called exactly ``name`` (ignoring case)."""
        found = parse_library(self._library({"search": name, "type": "", "start": 0, "is_public": 0, "version": "v3"}))
        return [row for row in found if row["name"].casefold() == name.casefold()]

    # -- writing ---------------------------------------------------------------------------------------------

    def _choice(self, parsed, field, value, what):
        options = {option["value"] for option in parsed["form"]["selects"].get(field, {}).get("options", [])}
        if str(value) not in options or not value:
            raise InputError(f"Unknown {what} {value}.", next_step=f"use um {what} que o formulário do ADVBOX oferece.")
        return str(value)

    def _overrides(self, parsed, *, name, kind, area_id, level, letterhead, margins):
        """The form fields a call changes (``None`` keeps): validated against the options the form offers."""
        overrides = {}
        if name is not None:
            overrides["name"] = template_name(name)
        if kind is not None:
            overrides["documents_type_id"] = self._choice(parsed, "documents_type_id", KINDS[kind], "kind")
        if area_id is not None:
            overrides["areas_expertise_id"] = self._choice(parsed, "areas_expertise_id", area_id, "area")
        if level is not None:
            overrides["level"] = self._choice(parsed, "level", LEVELS[level], "level")
        if letterhead is not None:
            overrides["letterhead"] = "1" if letterhead else "0"
        if margins is not None:
            overrides.update(margins_pairs(margins))
        return overrides

    def _texts_html(self, parsed, *, header, body, footer):
        """The three text boxes after the call: what was passed (as editor HTML), else what the template holds."""
        regions = dict(parsed["regions"])
        for region, text in (("header", header), ("content", body), ("footer", footer)):
            if text is not None:
                regions[region] = text_to_html(text)
        return regions

    def create_template(
        self,
        name,
        body,
        *,
        header="",
        footer="",
        kind="document",
        area_id=None,
        level=None,
        letterhead=None,
        margins=None,
        dry_run=False,
    ):
        """Create a template in the office's library (private: ``is_public`` is 0) from plain text. Refused when an
        active template has the same name. Confirmed by reading the new template back."""
        if not dry_run:
            require_writes()
        if not str(body or "").strip():
            raise InputError("The template needs a body text.")
        with self._client._exclusive():
            parsed = self._form("/documents/create")
            if not area_id:
                areas = ", ".join(
                    f"{option['value']} {option['text']}"
                    for option in parsed["form"]["selects"]["areas_expertise_id"]["options"]
                    if option["value"]
                )
                raise InputError(
                    "The area of law (areaId) is required to create a template.",
                    next_step=f"passe areaId: {areas}.",
                )
            overrides = self._overrides(
                parsed,
                name=name,
                kind=kind,
                area_id=area_id,
                level=level or "simple",
                letterhead=letterhead,
                margins=margins,
            )
            regions = self._texts_html(parsed, header=header or "", body=body, footer=footer or "")
            names = field_names("\n".join([header or "", body, footer or ""]))
            if self._named(overrides["name"]):
                raise InputError(
                    f"An active template named {overrides['name']} already exists.",
                    code="duplicate",
                    next_step="use advbox_update_template nesse modelo, ou escolha outro nome.",
                )
            overrides.update(document=build_document(**regions), is_public="0")
            plan = {"name": overrides["name"], "fields": names, "warnings": unknown_fields(names)}
            form = build_form_body(parsed["form"]["pairs"], overrides)
            if dry_run:
                return {
                    "dryRun": True,
                    **plan,
                    "request": {"method": "POST", "path": "/documents", "fields": len(form)},
                }
            response, cause = self._client._post_once("/documents", form, "the template")
            created = self._created_id(response, overrides["name"])
        if created is None:
            raise UnconfirmedWriteError(
                "ADVBOX did not confirm the new template"
                + (f" ({_plain(cause) or type(cause).__name__})" if cause else "")
                + f". List the office's templates (advbox_list_templates search='{overrides['name']}') before "
                "retrying; do not repeat the call without checking."
            )
        template = self._confirmed(created, overrides["name"], names)
        return {"created": True, "template": template, **plan}

    def _created_id(self, response, name):
        """The id of the template just created: named in ADVBOX's answer, else the one template of that name."""
        if response is not None:
            try:
                return parse_created_url(response, r"documents/(\d+)/edit")
            except ValueError:
                pass
        found = self._named(name)
        return found[0]["templateId"] if len(found) == 1 else None

    def _confirmed(self, template_id, name, names):
        """The template as ADVBOX holds it now (without its text), checked against what was sent."""
        try:
            parsed = self._form(f"/documents/{template_id}/edit", template_id)
        except Exception as error:  # noqa: BLE001 - the outcome is unknown: say so
            raise UnconfirmedWriteError(
                f"ADVBOX created template {template_id} but it could not be read back ({_plain(error)}): the text is "
                "NOT confirmed. Read it (advbox_list_templates templateId) before changing it."
            ) from error
        shown = field_names("\n".join(_texts(parsed).values()))
        if parsed["values"].get("name") != name or shown != names:
            raise UnconfirmedWriteError(
                f"Template {template_id} reads back with another name or fields than the ones sent: the save is NOT "
                "confirmed. Read it (advbox_list_templates templateId) and fix it with advbox_update_template."
            )
        return _summary(template_id, parsed) | {"fields": shown}

    def update_template(
        self,
        template_id,
        *,
        name=None,
        body=None,
        header=None,
        footer=None,
        kind=None,
        area_id=None,
        level=None,
        letterhead=None,
        margins=None,
        dry_run=False,
    ):
        """Change a template of the office: the form is read, only what is passed changes (``None`` keeps; ``""``
        clears the header or footer) and the whole form is saved like the screen, then read back. Archiving is
        ``advbox_update_archive``."""
        if not dry_run:
            require_writes()
        if body is not None and not body.strip():
            raise InputError("The body text cannot be empty.")
        path = f"/documents/{quote(str(template_id), safe='')}"
        with self._client._exclusive():
            before = self._form(f"{path}/edit", template_id)
            if before["values"].get("is_public") == "1":
                raise InputError(
                    f"The template {template_id} is published in ADVBOX's public library: editing it changes what other "
                    "offices see.",
                    next_step="edite-o pelo ADVBOX, ou crie uma cópia privada com advbox_create_template.",
                )
            overrides = self._overrides(
                before, name=name, kind=kind, area_id=area_id, level=level, letterhead=letterhead, margins=margins
            )
            overrides = {key: value for key, value in overrides.items() if before["values"].get(key) != value}
            regions = self._texts_html(before, header=header, body=body, footer=footer)
            changed = [CHANGES[key] for key in overrides if key in CHANGES] + (
                ["margins"] if set(SIDES) & set(overrides) else []
            )
            edited = [
                region for region in REGIONS if html_to_text(regions[region]) != html_to_text(before["regions"][region])
            ]
            changed += ["text" if region == "content" else region for region in edited]
            names = field_names("\n".join(html_to_text(html) for html in regions.values()))
            warnings = unknown_fields(names)
            if edited and re.search(r"<table|<img|style=", "".join(before["regions"][region] for region in edited)):
                warnings.append(
                    "The replaced text is rebuilt as paragraphs, titles, lists and bold: its alignment, fonts, tables "
                    "and images are not kept."
                )
            plan = {"templateId": str(template_id), "changed": changed, "fields": names, "warnings": warnings}
            if not changed:
                return {**plan, "confirmedBy": "nothing differs from the stored template; nothing was sent"}
            form = build_form_body(before["form"]["pairs"], {**overrides, "document": build_document(**regions)})
            if dry_run:
                return {
                    "dryRun": True,
                    **plan,
                    "request": {"method": "POST", "path": path, "_method": "PUT", "fields": len(form)},
                }
            _, cause = self._client._post_once(path, form, "the template")
            try:
                after = self._form(f"{path}/edit", template_id)
            except Exception as error:  # noqa: BLE001 - the outcome is unknown: say so
                raise UnconfirmedWriteError(
                    f"ADVBOX {'did not answer' if cause else 'answered'}, but template {template_id} could not be "
                    f"read again ({_plain(error)}): the change is NOT confirmed. Read it before retrying."
                ) from error
        missing = _applied(after["values"], overrides)
        missing += [
            region for region in edited if html_to_text(after["regions"][region]) != html_to_text(regions[region])
        ]
        if missing:
            raise UnconfirmedWriteError(
                f"Template {template_id} reads back without the change of {', '.join(missing)}: the edit is NOT "
                "confirmed. Read it (advbox_list_templates templateId) before retrying."
            )
        return {**plan, "template": _summary(template_id, after)}
