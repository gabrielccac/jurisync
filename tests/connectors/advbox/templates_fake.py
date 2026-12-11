"""A fictitious ADVBOX document-template backend for the offline tests of templates and document generation.

It answers the routes the connector uses with the markup of the real screens reduced to the structure the parsers
read (class names, field names, attributes): the library list, the template form, the editor page that generates a
document, the merge data, the ``.advbox`` list and the document renderer. Names, ids and values are invented.
"""

import contextlib
import html
import json
import re
from urllib.parse import parse_qsl

from jurisync.core.errors import InputError  # noqa: F401 - re-exported for the tests

CUSTOMER_ID, LAWSUIT_ID, USER_ID = "10000001", "20000002", "30000003"
PDF = b"%PDF-1.7\nfictitious\n%%EOF\n"
AREAS = {"4": "Cível", "20": "Previdenciário"}
KINDS = {"1": "Petição", "2": "Contrato", "3": "Recurso", "4": "Documento"}
LEVELS = {"1": "Simples", "2": "Média", "3": "Alta"}
CUSTOMER_DATA = {
    "Nome completo do cliente": "<strong>Maria Ficticia</strong>",
    "CPF/CNPJ do cliente": "000.000.000-00",
    "Cidade do cliente": "",
}
LAWSUIT_DATA = {"Número CNJ": "0000000-00.2026.8.00.0000", "Vara": ""}
USER_DATA = {"Nome do usuário": "Advogada Ficticia"}
BUSINESS_DATA = {"Razão Social": "Escritorio Ficticio", "Dia atual": "09"}


def _options(choices, selected, blank=True):
    rows = ['<option value=""></option>'] if blank else []
    for value, label in choices.items():
        mark = ' selected="selected"' if value == selected else ""
        rows.append(f'<option value="{value}"{mark}>{label}</option>')
    return "".join(rows)


def library_item(template_id, name, when="Atualizado 3 jan 2023"):
    title = html.escape(name)
    return (
        f'<li class="item"> <a href="document?documents[]={template_id}" title="{title}" class="item-preview" '
        f'data-id="{template_id}" target="_blank"> <p class="filename">{title}</p> <div class="preview"> '
        '<div class="preview-thumb" style="x">x</div> </div> '
        f'<p class="datetime">{when}</p> <a href="javascript: void(0);" class="main material-icons toggle-options">'
        f'more_vert</a> <ul class="options"> <li><a href="document?documents[]={template_id}" target="_blank">Gerar</a>'
        "</li> </ul> </a> </li>"
    )


def template_page(template_id, template, *, copy=False, create=False):
    """The template form (``/documents/<id>/edit``, ``/documents/create``, ``/documents/create?copy=<id>``)."""
    action = "documents" if create or copy else f"documents/{template_id}"
    method = "" if create or copy else '<input name="_method" type="hidden" value="PUT">'
    name = ("Cópia de " + template["name"]) if copy else ("" if create else template["name"])
    side = lambda key: f'<input name="{key}" type="hidden" value="{template["margins"][key]}">'  # noqa: E731
    return f"""<html><body><form method="POST" action="https://app.advbox.com.br/{action}" class="document">
{method}<input name="_token" type="hidden" value="TOKEN">
<input class="input-text" maxlength="50" name="name" type="text" value="{html.escape(name)}">
{side("top")}{side("right")}{side("bottom")}{side("left")}
<div class="editor-container header"><div id="header" class="editor" tabindex="-1">{template["header"]}</div>
<p class="editor-toolbar">Cabeçalho</p><div class="block-edition">&nbsp;</div></div>
<div class="editor-container content"><div id="content" class="editor" tabindex="-1">{template["content"]}</div></div>
<div class="editor-container footer"><div id="footer" class="editor" tabindex="-1">{template["footer"]}</div>
<p class="editor-toolbar">Rodapé</p><div class="block-edition">&nbsp;</div></div>
<textarea name="document" style="display: none;"></textarea>
<select name="source"><option value="1" selected="selected">Inédita</option></select>
<select name="documents_type_id">{_options(KINDS, template["type"])}</select>
<select name="areas_expertise_id">{_options(AREAS, template["area"])}</select>
<select name="level">{_options(LEVELS, template["level"])}</select>
<select name="groups_id"><option value="" selected="selected">Selecione</option><option value="7">CIVEL</option></select>
<input name="is_public" type="hidden" value="{"1" if copy else template["public"]}">
<input name="slide" type="range" value="50"><input name="watermark_image" type="hidden">
<input name="letterhead" type="hidden" value="{template["letterhead"]}">
</form>
<form method="POST" action="https://app.advbox.com.br/document/pdf" id="convert-pdf" class="hidden">
<input name="_token" type="hidden" value="TOKEN"><input name="letterhead" type="hidden" value="0"></form></body></html>"""


def editor_page(template, *, lawsuit=None, customer=None, parts=()):
    """The editor page that opens a template for a customer and lawsuit: fields as ``placeholder__input`` spans."""

    def field(match):
        return f'<span class="placeholder__input" placeholder="{match[1]}">____________</span>'

    def box(key, text):
        text = re.sub(r'<span class="placeholder">\[\[([^\]]+)\]\]</span>', field, text)
        return f'<div id="{key}" class="editor" tabindex="-1">{text}</div><p class="editor-toolbar">x</p>'

    chosen = lambda select, ids: f'<select name="{select}">' + "".join(f'<option value="{i}">x</option>' for i in ids)  # noqa: E731
    return f"""<html><body>
{box("header", template["header"])}{box("content", template["content"])}{box("footer", template["footer"])}
{chosen("customer", [customer] if customer and not lawsuit else [])}</select>
{chosen("lawsuit", [lawsuit] if lawsuit else [])}</select>
{chosen("parts", list(parts))}</select>
<select name="user"><option value=""></option><option value="9">x</option><option value="{USER_ID}" selected="selected">x</option></select>
<input name="top" type="hidden" value="{template["margins"]["top"]}"><input name="right" type="hidden" value="2.00">
<input name="bottom" type="hidden" value="2.00"><input name="left" type="hidden" value="2.00">
<input name="letterhead" type="hidden" value="{template["letterhead"]}">
<form id="convert-pdf" class="hidden"><input name="document_name" type="hidden" value="S/N - {template["name"]}"></form>
</body></html>"""


def placeholder_data(values):
    return "".join(f'<span class="placeholder__data" data-tag="{tag}">{value}</span>' for tag, value in values.items())


class FakeAdvbox:
    """The session protocol the template and generation services use, backed by in-memory templates."""

    def __init__(self):
        self.templates = {
            "100": self.template(
                "Modelo teste", '<p>Cliente: <span class="placeholder">[[Nome completo do cliente]]</span></p>'
            ),
            "101": self.template("Outro modelo", "<p>Texto</p>"),
        }
        self.archived = {}
        self.public = {"900": self.template("Modelo publico", "<p>Texto publico</p>")}
        self.documents = []  # saved .advbox documents: {"id", "name"}
        self.calls = []
        self.next_template = 500
        self.next_file = 7000
        self.held = 0
        self.create_error = None  # raised by POST /documents
        self.create_stores = True
        self.update_error = None
        self.update_stores = True
        self.document_pdf_error = None
        self.document_pdf_stores = True
        self.document_answer = "manual"
        self.pdf = PDF

    @staticmethod
    def template(name, content, *, header="", footer="", kind="4", area="4", level="1", letterhead="0"):
        return {
            "name": name,
            "content": content,
            "header": header,
            "footer": footer,
            "type": kind,
            "area": area,
            "level": level,
            "letterhead": letterhead,
            "public": "0",
            "margins": {"top": "2.00", "right": "2.00", "bottom": "2.00", "left": "2.00"},
        }

    # -- session protocol -------------------------------------------------------------------------------------

    def using(self, handler):
        return handler(self)

    @contextlib.contextmanager
    def exclusive(self):
        self.held += 1
        try:
            yield self
        finally:
            self.held -= 1

    def with_csrf(self, build):
        return build("csrf-placeholder")

    def get_html(self, path):
        self.calls.append(("GET", path, self.held))
        if path == "/documents/create":
            return template_page("", self.template("", ""), create=True)
        if found := re.fullmatch(r"/documents/create\?copy=(\d+)", path):
            if found[1] not in self.public:
                raise RuntimeError("ADVBOX GET /documents/create failed (404)")
            return template_page(found[1], self.public[found[1]], copy=True)
        if found := re.fullmatch(r"/documents/(\d+)/edit", path):
            template = self.templates.get(found[1]) or self.archived.get(found[1])
            if template is None:
                if found[1] in self.public:
                    return ""
                raise RuntimeError("ADVBOX GET /documents/x/edit failed (404)")
            return template_page(found[1], template)
        if found := re.fullmatch(r"/document\?documents\[\]=(\d+)&customer=(\d+)(?:&lawsuit=(\d+))?", path):
            return self._editor(*found.groups())
        raise AssertionError(path)

    def _editor(self, template_id, customer, lawsuit):
        template = self.templates.get(template_id)
        if template is None or customer not in (CUSTOMER_ID, "10000009"):
            raise RuntimeError("ADVBOX GET /document failed (404)")
        if lawsuit and lawsuit != LAWSUIT_ID:
            lawsuit = None
        parts = [CUSTOMER_ID] if lawsuit else []
        return editor_page(template, lawsuit=lawsuit, customer=customer, parts=parts)

    def post_form(self, path, body, retry_429=False):
        form = dict(parse_qsl(body, keep_blank_values=True))
        self.calls.append(("POST", path, form, self.held))
        if path == "/library":
            return self._library(form)
        if path == "/document/placeholders":
            data = {"customer": CUSTOMER_DATA, "lawsuit": LAWSUIT_DATA, "user": USER_DATA, "business": BUSINESS_DATA}
            return placeholder_data(data[form["data"]])
        raise AssertionError(path)

    def _library(self, form):
        source = (
            self.archived if form["type"] == "deleted" else self.public if form["is_public"] == "1" else self.templates
        )
        rows = [
            library_item(template_id, template["name"])
            for template_id, template in source.items()
            if form["search"].casefold() in template["name"].casefold()
            and (form["type"] in ("", "deleted") or form["type"] == template["type"])
        ]
        start = int(form["start"])
        return "\n".join(rows[start : start + 48])

    def post(self, path, params):
        self.calls.append(("POST", path, dict(params), self.held))
        if path == "/documents":
            return self._create(params)
        if found := re.fullmatch(r"/documents/(\d+)", path):
            return self._update(found[1], params)
        if path == "/document/files":
            return json.dumps([{"id": item["id"], "name": item["name"]} for item in self.documents])
        if path == "/document/pdf":
            return self._save_document(params)
        raise AssertionError(path)

    def _store(self, params, template):
        document = params["document"]
        header = re.match(r'<div class="page-header">(.*?)</div>', document)
        footer = re.search(r'<div class="page-footer">(.*?)</div>$', document)
        content = re.sub(r'^<div class="page-header">.*?</div>|<div class="page-footer">.*?</div>$', "", document)
        template.update(
            name=params["name"],
            content=content,
            header=header[1] if header else "",
            footer=footer[1] if footer else "",
            type=params["documents_type_id"],
            area=params["areas_expertise_id"],
            level=params["level"],
            letterhead=params["letterhead"],
            public=params["is_public"],
            margins={side: params[side] for side in ("top", "right", "bottom", "left")},
        )

    def _create(self, params):
        errors = {}
        if not params["areas_expertise_id"]:
            errors["areas_expertise_id"] = ["Informe a área de atuação"]
        if not params["level"]:
            errors["level"] = ["Informe a complexidade do documento"]
        if errors:
            raise RuntimeError(f"ADVBOX POST /documents failed (422): {json.dumps({'errors': errors})}")
        template_id = str(self.next_template)
        self.next_template += 1
        if self.create_stores:
            template = self.template("", "")
            self._store(params, template)
            self.templates[template_id] = template
        if self.create_error:
            raise self.create_error
        return json.dumps({"message": "ok", "url": f"/documents/{template_id}/edit?success=true"})

    def _update(self, template_id, params):
        assert params["_method"] == "PUT"
        if self.update_stores:
            self._store(params, self.templates[template_id])
        if self.update_error:
            raise self.update_error
        return json.dumps({"message": "Documento atualizado com sucesso."})

    def _save_document(self, params):
        assert params["autosave"] == "false" and params["type"] == "print"
        if self.document_pdf_stores:
            self.next_file += 1
            self.documents.append({"id": self.next_file, "name": f"{params['document_name']}_2026-12-09 120000"})
        if self.document_pdf_error:
            raise self.document_pdf_error
        return self.document_answer

    def post_download(self, path, params):
        self.calls.append(("DOWNLOAD", path, dict(params), self.held))
        assert path == "/document/pdf" and params["type"] == "download" and params["customer"] == ""
        return self.pdf, "application/pdf"


class FakeFiles:
    """The ``AdvboxDocuments.upload_files`` the generation uses for ``pdf_cloud`` (the cloud's root)."""

    def __init__(self):
        self.uploads = []
        self.error = None

    def upload_files(self, customer_id, folder, files, dry_run=False):
        assert folder == ""
        if self.error:
            raise self.error
        self.uploads.append((customer_id, files))
        return {
            "files": [
                {"filename": f["filename"], "storedName": "stored_1234.pdf", "fileId": "8001", "bytes": len(f["bytes"])}
                for f in files
            ]
        }
