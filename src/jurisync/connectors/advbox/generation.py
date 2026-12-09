"""Generating a document from a template for a customer and lawsuit.

ADVBOX has no "generate" endpoint: its editor page merges the template's fields with the customer, lawsuit, user and
office data in the browser and then posts the finished HTML to ``POST /document/pdf``. This does the same: it reads the
editor page for the template, fetches the merge data of the records the fields need, fills each field (a blank where
there is no value) and posts the result. The answer counts and names fields; it never carries the merged values.
"""

import re
import unicodedata
import uuid

from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.advbox.client import UnconfirmedWriteError, _plain
from jurisync.connectors.advbox.session import require_writes
from jurisync.connectors.advbox.templates import MAX_NAME, read_post
from jurisync.connectors.advbox.templates_fields import KNOWN, closest, source_of
from jurisync.connectors.advbox.templates_parsers import (
    build_document,
    has_value,
    input_fields,
    merge_fields,
    parse_document_files,
    parse_generate_page,
    parse_placeholder_data,
)
from jurisync.core import errors
from jurisync.core.documents_dir import save_document
from jurisync.core.errors import InputError, NotFound

OUTPUTS = ("advbox", "pdf", "pdf_cloud")
MAX_PDF_BYTES = 25 * 1024 * 1024  # what ADVBOX's upload takes
# The editor's own sheet (its ``makePdf``), so the PDF is rendered as the "Baixar PDF" button would.
SHEET = (
    "body {{ margin: {top}cm 0cm {bottom}cm 0cm; padding:0; font-family: Arial, sans-serif; font-size: 14px; "
    "color: #000; background-color: #fff; position: relative; }} hr {{ border: 0; border-top: 1px solid #333;}} "
    "h1,h2,h3,h4,h5,h6 {{ font-weight: normal; }} header, footer {{ left: 0; right: 0; position: fixed;}} "
    ".container {{ position: relative; z-index: 2;}} header {{top:0;}} footer {{bottom: 0;}} "
    ".table {{display: table;margin: 0.9em auto;position: relative;}} "
    ".table table {{display: table;width: 100%;border-collapse: collapse; border-spacing: 0;}}"
)
CM_PER_LINE = 0.56


def _height_cm(html):
    """The room a header or footer takes (the editor measures it in the browser; here it is estimated by lines)."""
    return round(CM_PER_LINE * max(1, len(re.findall(r"</p>|<br|</h\d>|</li>", html))), 2) if html else 0


def pdf_html(regions, margins, letterhead):
    """The sheet ``POST /document/pdf`` renders: margins, header and footer fixed to the page, the text in the middle."""
    top, right, bottom, left = margins
    page = f"@page {{ margin: {top}cm {right}cm {bottom}cm {left}cm }}"
    if letterhead:
        page = (
            f"@page {{ margin: 0 0 -4px 0 }} .container {{ margin: {top}cm {right}cm {bottom}cm {left}cm }} "
            "header p { margin-top: 0; } footer p { margin-bottom: 0; }"
        )
    header = f"<header>{regions['header']}</header>" if regions["header"] else ""
    footer = f"<footer>{regions['footer']}</footer>" if regions["footer"] else ""
    sheet = SHEET.format(top=_height_cm(regions["header"]), bottom=_height_cm(regions["footer"]))
    return (
        f'<html><head><title>Documento</title><meta charset="UTF-8" /><style>{page} {sheet}</style></head>'
        f'<body>{header}{footer}<div class="container">{regions["content"]}</div></body></html>'
    )


def document_name(name, proposed):
    """The name of the generated document: the caller's (1 to 50 characters, no slash), else ADVBOX's proposal
    without its "S/N - " or process-number prefix."""
    if name:
        name = re.sub(r"\s+", " ", name).strip()
        if not name or len(name) > MAX_NAME or re.search(r"[/\\\x00-\x1f]", name) or ".." in name:
            raise InputError(f"The document name has 1 to {MAX_NAME} characters, no slash and no '..'.")
        return name
    name = re.sub(r"^(?:S/N|[\d.\-/]+)\s+-\s+", "", re.sub(r"\s+", " ", proposed or "")).strip()
    name = re.sub(r"[/\\\x00-\x1f]", " ", name).replace("..", ".")
    return re.sub(r"\s+", " ", name)[:MAX_NAME].strip() or "Documento"


def saved_name(name):
    """A shared-documents file name for the PDF: ASCII letters, digits, dot, dash and underscore."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_name).strip("-")[:60] or "documento"
    return f"advbox-{slug}-{uuid.uuid4().hex[:8]}.pdf"


class AdvboxGenerator:
    def __init__(self, client, documents):
        self._client = client
        self._documents = documents

    @property
    def session(self):
        """The client's session, resolved on every call (it is replaced when an office's credentials change)."""
        return self._client.session

    # -- reading ---------------------------------------------------------------------------------------------

    def _page(self, template_id, customer_id, lawsuit_id):
        if not all(re.fullmatch(r"\d*", str(value)) for value in (template_id, customer_id, lawsuit_id)):
            raise InputError("templateId, customerId and lawsuitId are the numbers ADVBOX shows.")
        query = f"documents[]={template_id}&customer={customer_id}" + (f"&lawsuit={lawsuit_id}" if lawsuit_id else "")
        try:
            page = parse_generate_page(self.session.using(lambda s: s.get_html(f"/document?{query}")))
        except RuntimeError as error:
            if "(404)" not in str(error):
                raise
            raise NotFound(
                f"ADVBOX did not open template {template_id} for customer {customer_id}.",
                next_step="confira o modelo (advbox_list_templates) e o cliente (advbox_list_customers).",
            ) from error
        if not page["regions"]["content"].strip():
            raise NotFound(
                f"ADVBOX opened no text for template {template_id}.",
                next_step="confira o id em advbox_list_templates (scope own); modelos da biblioteca pública não geram.",
            )
        if lawsuit_id and lawsuit_id not in page["lawsuitIds"]:
            raise NotFound(
                f"Lawsuit {lawsuit_id} was not found.", next_step="confira o processo (advbox_list_lawsuits)."
            )
        if lawsuit_id and customer_id not in page["partIds"]:
            raise InputError(
                f"Customer {customer_id} is not a party of lawsuit {lawsuit_id}.",
                next_step="use um cliente do processo (advbox_get_lawsuit) ou gere sem lawsuitId.",
            )
        if not lawsuit_id and customer_id not in page["customerIds"]:
            raise NotFound(
                f"Customer {customer_id} was not found.", next_step="confira o cliente (advbox_list_customers)."
            )
        return page

    def _values(self, names, ids):
        """The value (inner HTML) of each field ADVBOX knows and has data for. Only the records the fields need
        are asked for; ``ids`` maps a record to its id (``None`` = not available)."""
        wanted = {}
        for name in names:
            if source := source_of(name):
                wanted.setdefault(source, []).append(name)
        values = {}
        for source, group in wanted.items():
            if source != "business" and not ids.get(source):
                continue
            form = {"data": source, **({"id": ids[source]} if source != "business" else {})}
            data = parse_placeholder_data(read_post(self.session, "/document/placeholders", form))
            values.update({name: data[name] for name in group if name in data and has_value(data[name])})
        return values

    def _advbox_files(self, customer_id):
        return parse_document_files(self.session.post("/document/files", {"customer": customer_id}))

    # -- outputs ---------------------------------------------------------------------------------------------

    def _render_pdf(self, html, page, template_id, name):
        content, _ = self.session.post_download(
            "/document/pdf", self._form(html, page, "", "download", template_id, name)
        )
        if not content.startswith(b"%PDF"):
            raise RuntimeError("ADVBOX did not return a PDF for the document; nothing was saved.")
        if len(content) > MAX_PDF_BYTES:
            raise RuntimeError(f"The PDF is larger than {MAX_PDF_BYTES // (1024 * 1024)} MB; nothing was saved.")
        return content

    @staticmethod
    def _form(html, page, customer_id, kind, template_id, name):
        return {
            "pdf": html,
            "autosave": "false",
            "letterhead": "1" if page["letterhead"] else "0",
            "margin": ",".join(page["margins"]),
            "watermark": "",
            "customer": customer_id,
            "type": kind,
            "documents": template_id,
            "document_name": name,
        }

    def _save_advbox(self, document, page, customer_id, template_id, name):
        """Save the document in the customer's cloud as ``<name>_<date time>.advbox`` (what the editor's "Salvar na
        nuvem" does) and find its file."""
        before = {item["fileId"] for item in self._advbox_files(customer_id)}
        form = self._form(document, page, customer_id, "print", template_id, name)
        answer, cause = self._client._post_once("/document/pdf", form, "the document")
        try:
            after = self._advbox_files(customer_id)
        except (RuntimeError, ValueError, OSError, RequestException) as error:
            raise UnconfirmedWriteError(
                f"ADVBOX {'did not answer' if cause else 'answered'}, but the customer's documents could not be read "
                f"again ({_plain(error)}): the .advbox file MAY have been saved. List the customer's files "
                "(advbox_list_files search='.advbox') before retrying."
            ) from error
        fresh = [item for item in after if item["fileId"] not in before]
        mine = [item for item in fresh if item["name"].startswith(f"{name}_")] or fresh
        if not fresh and (cause is not None or str(answer).strip() != "manual"):
            raise UnconfirmedWriteError(
                f"ADVBOX did not confirm the request ({_plain(cause) if cause else _plain(answer) or 'empty answer'}): "
                "the .advbox file MAY have been saved. List the customer's files (advbox_list_files "
                "search='.advbox') before retrying."
            )
        if len(mine) != 1:
            return {
                "fileId": None,
                "warning": f"The .advbox was saved but its file could not be told apart ({len(fresh)} new): list the "
                f"customer's files (advbox_list_files search='{name}').",
            }
        return {"fileId": mine[0]["fileId"], "name": f"{mine[0]['name']}.advbox"}

    def _run_outputs(self, outputs, document, html, page, customer_id, template_id, name):
        """Every requested output, one after the other: ``({output: result}, {output: error})``. The PDF is rendered
        once before anything is written; one output failing does not undo or hide the others."""
        results, failed = {}, {}
        pdf = b""
        if {"pdf", "pdf_cloud"} & set(outputs):
            pdf = self._render_pdf(html, page, template_id, name)
        for output in outputs:
            try:
                if output == "advbox":
                    results[output] = self._save_advbox(document, page, customer_id, template_id, name)
                elif output == "pdf":
                    results[output] = {"savedAs": save_document(saved_name(name), pdf), "bytes": len(pdf)}
                else:
                    stored = self._documents.upload_files(
                        customer_id, "", [{"filename": f"{name}.pdf", "bytes": pdf, "contentType": "application/pdf"}]
                    )["files"][0]
                    results[output] = {
                        "fileId": stored["fileId"],
                        "storedName": stored["storedName"],
                        "bytes": len(pdf),
                    }
            except Exception as error:  # noqa: BLE001 - one output failing must not hide the ones already written
                failed[output] = error
        return results, failed

    # -- the tool --------------------------------------------------------------------------------------------

    def create_document(self, template_id, customer_id, lawsuit_id="", name="", outputs=("advbox",), dry_run=False):
        """Generate the document of a template for a customer (and lawsuit) and deliver it as each of ``outputs``:
        ``advbox`` (a .advbox document in the customer's cloud), ``pdf`` (saved in the shared documents folder) and
        ``pdf_cloud`` (the PDF in the customer's cloud). ``dry_run`` reads and counts the fields; it saves nothing."""
        outputs = tuple(dict.fromkeys(outputs))
        if not outputs or not set(outputs) <= set(OUTPUTS):
            raise InputError(f"outputs is a list of {', '.join(OUTPUTS)}.")
        if not dry_run:
            require_writes()
        page = self._page(template_id, customer_id, lawsuit_id)
        name = document_name(name, page["proposedName"])
        regions = page["regions"]
        names = list(dict.fromkeys(field for html in regions.values() for field in input_fields(html)))
        ids = {"customer": customer_id, "lawsuit": lawsuit_id, "user": page["userId"]}
        values = self._values(names, ids)
        blank = [field for field in names if field not in values]
        unknown = [field for field in names if field not in KNOWN]
        warnings = []
        if unknown:
            hints = [f"[[{field}]] -> {' or '.join(closest(field)) or 'no near field'}" for field in unknown]
            warnings.append(
                f"Fields ADVBOX does not know stay blank: {'; '.join(hints)}. Fix the template (advbox_update_template)."
            )
        if not lawsuit_id and (needs := [field for field in blank if source_of(field) == "lawsuit"]):
            warnings.append(f"{len(needs)} lawsuit field(s) stay blank because no lawsuitId was passed.")
        plan = {
            "templateId": str(template_id),
            "customerId": str(customer_id),
            "lawsuitId": str(lawsuit_id) if lawsuit_id else None,
            "name": name,
            "fields": {"merged": len(names) - len(blank), "blank": blank, "unknown": unknown},
            "warnings": warnings,
        }
        if dry_run:
            return {"dryRun": True, **plan, "outputs": list(outputs)}
        merged = {region: merge_fields(html, values) for region, html in regions.items()}
        document = build_document(**merged)
        with self._client._exclusive():
            results, failed = self._run_outputs(
                outputs,
                document,
                pdf_html(merged, page["margins"], page["letterhead"]),
                page,
                str(customer_id),
                str(template_id),
                name,
            )
        if not results:
            if len(failed) == 1:
                raise next(iter(failed.values()))
            raise RuntimeError(
                "No output was delivered: "
                + "; ".join(f"{key}: {errors.summary(error)}" for key, error in failed.items())
            )
        warnings += [f"{key} failed: {errors.summary(error)}" for key, error in failed.items()]
        warnings += [result.pop("warning") for result in results.values() if "warning" in result]
        partial = {"partial": True, "failed": sorted(failed)} if failed else {}
        return {**plan, "outputs": results, "warnings": warnings, **partial}
