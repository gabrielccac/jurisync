"""Main petition and supporting documents, matched item by item against the manifest.

The draft's own list (Informativo) decides what is on the draft. Each round uploads, in the manifest's order, what the
list still lacks and reads the list again; a row that fails stops the round there, so the rows already saved keep the
manifest's order and the next round sends the rest. A conflict (another type, a copy too many, a PDF the manifest does
not have, the right files in another order) is never "fixed" by uploading: it needs a person.
"""

import ast
import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import replace
from html import escape

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.manifest import DocumentManifest, DocumentMatch, Listing, ManifestItem
from jurisync.connectors.pje.filing.names import same_stored_name
from jurisync.connectors.pje.filing.parsing import document_listing, normalized, refused
from jurisync.connectors.pje.filing.retry import DELAYS
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.errors import InputError
from jurisync.core.filing.request import label_matches
from jurisync.core.jsf import jsf_data

log = logging.getLogger(__name__)

# Passes over the draft's document list: each uploads what the list still lacks, then reads the list again.
MAX_ROUNDS = 3
UPLOAD_CONTROL = "uploadDocumentoPrincipalDecoration:uploadDocumentoPrincipal"
UPLOAD_FORM = "formularioUpload"
EDITOR_TEXTAREA = "docPrincipalEditorTextArea"
CONFIDENTIAL = "sigDPCB"


def editor_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for node in soup(["script", "style"]):
        node.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


def editor_html(text: str) -> str:
    if re.search(r"<[a-zA-Z][\w:-]*[\s/>]", text):
        return text
    return "<p>" + "<br>".join(escape(line) for line in text.splitlines()) + "</p>"


def editor_action(html: str, name: str) -> tuple[str, dict[str, str]]:
    scripts = BeautifulSoup(html, "html.parser").find_all("script")
    pattern = re.compile(rf"\b{name}\s*=\s*function\([^)]*\)\s*\{{A4J\.AJAX\.Submit\('{UPLOAD_FORM}'")
    matches = [script.get_text() for script in scripts if pattern.search(script.get_text())]
    if len(matches) != 1:
        raise Inconclusive("O PJe não mostrou uma ação única do editor.")
    return jsf.ajax_event({"onclick": matches[0]})


class DocumentsNeedReview(RuntimeError):
    """The draft holds documents a rerun cannot fix; ``match`` says which items (by reference) and how."""

    def __init__(self, match: DocumentMatch | None) -> None:
        self.match = match
        super().__init__("Documents on the draft need review in PJe")


def one_to_one(uploads: list[str], listed: list[str]) -> bool:
    """Whether each upload-area row is one listed document and each listed document one row (names as PJe stores)."""
    if len(uploads) != len(listed):
        return False
    left = list(listed)
    for name in uploads:
        found = [index for index, other in enumerate(left) if same_stored_name(other, name)]
        if len(found) != 1:
            return False
        left.pop(found[0])
    return not left


def supporting_type(select: Tag, label: str) -> tuple[str, str]:
    """Accept the singular spelling of the generic annex type when PJe only offers the plural."""
    if normalized(label) == "documento diverso":
        labels = jsf.option_labels(select)
        if "Documentos Diversos" in labels and not label_matches(labels, label):
            label = "Documentos Diversos"
    return jsf.choose_option(select, label)


class DocumentsStep:
    TYPE_CONTROL = "cbTDDecoration:cbTD"

    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport

    def listing(self, draft: DraftRef, *, fresh_view: bool = False) -> Listing:
        """The Informativo grid. A read."""
        return document_listing(
            self.t.open_tab(draft, "informativo", fresh_view=fresh_view), incidental=draft.incidental
        )

    def match(self, draft: DraftRef, manifest: DocumentManifest, listing: Listing | None = None) -> DocumentMatch:
        listing = self.listing(draft) if listing is None else listing
        match = manifest.match(listing)
        if self.t.portal.key == "tjmg-pje-1g":
            # Both types can differ only in case. Require the exact grid labels and
            # the same per-file digest observed in Informativo before advancing.
            if set(match.of("verified")) != set(match.proven):
                return replace(match, complete=False)
            return match
        if not match.of("wrong_type") and not (manifest.main.editor and match.rows.get(1) is not None):
            return match
        html = self.panel(draft, mode="HTML" if manifest.main.editor else "PDF")
        soup = BeautifulSoup(html, "html.parser")
        rows = list(listing.rows)
        items = []
        for item in manifest.items:
            position = match.rows.get(item.index)
            if position is not None and item.confidential is not None and rows[position].confidential is None:
                control = self._confidential_control(soup, item)
                if control is not None:
                    rows[position] = replace(rows[position], confidential=control.has_attr("checked"))
            if match.states[item.index] == "wrong_type":
                if item.role == "main":
                    controls = [jsf.select_field(soup, self.TYPE_CONTROL)]
                    choose = jsf.choose_option
                else:
                    controls = [
                        select
                        for select in soup.find_all("select")
                        if str(select.get("name") or "").endswith(":tipoDoc")
                        and same_stored_name(self._row_name(select) or "", item.upload_name)
                    ]
                    choose = supporting_type
                if len(controls) == 1:
                    try:
                        shown, _ = choose(controls[0], item.doc_type)
                    except InputError:
                        pass  # the existing row does not prove the requested type
                    else:
                        item = replace(item, doc_type=shown)
            items.append(item)
        match = DocumentManifest(tuple(items)).match(replace(listing, rows=tuple(rows)))
        if manifest.main.editor and match.states[1] == "verified":
            shown = self._editor_content(html)
            if not editor_text(shown) or editor_text(shown) != editor_text(self._content(manifest.main)):
                match.states[1] = "wrong_type"
        return match

    def panel(self, draft: DraftRef, *, mode: str = "PDF") -> str:
        """The document tab in the requested mode; the mode change only renders controls."""
        t = self.t
        html = t.open_tab(draft, "novoAnexo", fresh_view=True)
        soup = BeautifulSoup(html, "html.parser")
        radio = soup.find("input", attrs={"name": "raTipoDocPrincipal", "value": mode})
        if radio is None or radio.has_attr("disabled"):
            raise InputError("documento.formato_principal: opção indisponível no PJe.")
        if radio.has_attr("checked"):
            return html
        fields = jsf.form_fields(html, UPLOAD_FORM)
        fields["raTipoDocPrincipal"] = mode
        refreshed = t.submit(t.update_url, fields, radio, read=True)
        replacement = BeautifulSoup(refreshed, "html.parser").find(id="divArquivos")
        original = soup.find(id="divArquivos")
        if replacement is None or original is None:
            raise Inconclusive("O PJe não mostrou os controles do formato selecionado.")
        original.replace_with(replacement)
        return str(soup)

    def ensure(
        self,
        draft: DraftRef,
        manifest: DocumentManifest,
        *,
        on_round: Callable[[DocumentMatch, dict[int, int]], None],
        sleep: Callable[[float], None],
        roles: frozenset[str] = frozenset({"main", "supporting"}),
    ) -> DocumentMatch:
        """Bring the draft's ``roles`` documents to the manifest, one PDF at a time.

        Before anything is added, the documents already on the draft must be a prefix of the reviewed order (the
        first k of the manifest, in order): otherwise a person settles it, before any write. Each PDF is sent in a page
        session of its own and the draft's list is read again before the next one, so a save PJe did not keep (an
        HTTP 200 with a message, a lost answer) is seen before another PDF lands after it. ``on_round(match,
        attempts)`` after every read of the list. The whole manifest is matched, so a conflict anywhere stops the work.
        """
        wanted = [item for item in manifest.items if item.role in roles]
        attempts: dict[int, int] = {}
        retry = False
        while True:
            listing = self.listing(draft, fresh_view=retry)
            match = self.match(draft, manifest, listing)
            on_round(match, attempts)
            if match.needs_review or not match.prefix:
                raise DocumentsNeedReview(match)
            if not match.complete:
                raise Inconclusive("PJe showed only part of the draft's documents")
            missing = [item for item in wanted if match.states[item.index] == "missing"]
            if not missing:
                return match
            item = missing[0]
            if self.t.portal.key == "tjmg-pje-1g" and item.role == "main" and attempts.get(item.index):
                raise DocumentsNeedReview(match)
            if attempts.get(item.index, 0) >= MAX_ROUNDS:
                raise RuntimeError("PJe did not retain every document on the draft")
            attempts[item.index] = attempts.get(item.index, 0) + 1
            retry = False
            try:
                if item.role == "main":
                    if item.editor:
                        self._main_editor(draft, item)
                    else:
                        self._main(draft, item)
                else:
                    self._batch(draft, [item], listing, main_in_editor=manifest.main.editor)
            except (DocumentsNeedReview, InputError):
                raise
            except Exception as error:  # noqa: BLE001 - one attempt: the next read of the list decides what is there
                retry = True
                diagnostics.stopped(log, f"PJe document attempt {attempts[item.index]} stopped", error, logging.WARNING)
                sleep(DELAYS[min(attempts[item.index] - 1, len(DELAYS) - 1)])

    # -- the main petition ---------------------------------------------------------------------------------------

    @staticmethod
    def _content(item: ManifestItem) -> str:
        return editor_html(item.content.decode())

    def _editor_content(self, html: str) -> str:
        textarea = BeautifulSoup(html, "html.parser").find("textarea", attrs={"name": EDITOR_TEXTAREA})
        if textarea is not None:
            return textarea.get_text()
        container, action = editor_action(html, "carregarHtml")
        answer = self.t.ajax(self.t.update_url, jsf.form_fields(html, UPLOAD_FORM), container, action, read=True)
        values = {node.get_text().strip() for node in BeautifulSoup(answer, "html.parser").find_all(id="_ajax:data")}
        if len(values) == 1:
            raw = values.pop()
            if re.fullmatch(r"'(?:[^'\\]|\\.)*'", raw, re.S):
                try:
                    value = ast.literal_eval(raw)
                except (ValueError, SyntaxError):
                    pass
                else:
                    if isinstance(value, str):
                        return value
        raise Inconclusive("O PJe não devolveu o conteúdo salvo do editor.")

    def _main_editor(self, draft: DraftRef, item: ManifestItem) -> None:
        html = self.panel(draft, mode="HTML")
        if editor_text(self._editor_content(html)):
            raise DocumentsNeedReview(None)
        soup = BeautifulSoup(html, "html.parser")
        fields = self._main_fields(html, soup, item, mode="HTML")
        textarea = soup.find("textarea", attrs={"name": EDITOR_TEXTAREA})
        if textarea is not None and (textarea.has_attr("disabled") or textarea.has_attr("readonly")):
            raise InputError("documento.texto_editor: o editor está bloqueado no PJe.")
        action_name, field_name = ("gravarRascunho", EDITOR_TEXTAREA) if textarea else ("salvarPje", "conteudo")
        container, action = editor_action(html, action_name)
        fields[field_name] = self._content(item)
        saved = self.t.ajax(self.t.update_url, fields, container, action, read=False)
        if refused(saved):
            raise RuntimeError("PJe refused to save the editor content")

    @staticmethod
    def _confidential(fields: dict[str, str], control, value: bool | None) -> None:
        if value is None:
            return
        if control is None or control.has_attr("disabled") or control.has_attr("readonly"):
            raise InputError("documento.sigiloso: o PJe não mostrou uma marca de sigilo editável.")
        name = str(control["name"])
        if value:
            fields[name] = str(control.get("value") or "on")
        else:
            fields.pop(name, None)

    def _confidential_control(self, soup: BeautifulSoup, item: ManifestItem) -> Tag | None:
        if item.role == "main":
            return soup.select_one(f'input[type="checkbox"][name$=":{CONFIDENTIAL}"]')
        controls = []
        for select in soup.select('select[name$=":tipoDoc"]'):
            if same_stored_name(self._row_name(select) or "", item.upload_name):
                prefix = str(select["name"]).removesuffix(":tipoDoc")
                controls.extend(
                    soup.find_all(
                        "input", attrs={"type": "checkbox", "name": re.compile(rf"^{re.escape(prefix)}:[^:]*sig", re.I)}
                    )
                )
        return controls[0] if len(controls) == 1 else None

    def _main_fields(self, html: str, soup: BeautifulSoup, item: ManifestItem, *, mode: str) -> dict[str, str]:
        fields = jsf.form_fields(html, UPLOAD_FORM)
        selector, kind, _ = jsf.select_option(soup, self.TYPE_CONTROL, item.doc_type)
        fields.update(
            {
                str(selector["name"]): kind,
                str(jsf.field(soup, "ipDescDecoration:ipDesc")["name"]): item.description,
                str(jsf.field(soup, "ipNroDecoration:ipNro")["name"]): item.volume,
                "raTipoDocPrincipal": mode,
            }
        )
        self._confidential(fields, self._confidential_control(soup, item), item.confidential)
        return fields

    def _main(self, draft: DraftRef, item: ManifestItem) -> None:
        """Upload and save the main petition PDF. PJe keeps one per draft: another one already chosen is a conflict."""
        t = self.t
        html = self.panel(draft)
        soup = BeautifulSoup(html, "html.parser")
        chosen = soup.select_one("#divNomeArquivo .outNomeArquivo")
        if chosen is not None and chosen.get_text(" ", strip=True):
            if same_stored_name(chosen.get_text(" ", strip=True), item.upload_name):
                return  # saved already; the next read of the list shows it
            raise DocumentsNeedReview(None)  # uploading would replace another main petition
        if soup.find("input", attrs={"name": f"{UPLOAD_CONTROL}:file"}) is None:
            raise RuntimeError("PJe did not render the PDF upload control")
        completion = re.search(
            r"onuploadcomplete':function\(event\)\{A4J\.AJAX\.Submit\('formularioUpload',event,\{"
            r"'similarityGroupingId':'(uploadDocumentoPrincipalDecoration:j_id\d+)'",
            html,
        )
        save = re.search(r"gravarDocumentoPdf=function\(\).*?similarityGroupingId':'(j_id\d+)'", html, re.S)
        # TJMG persists the PDF on the upload completion event. Only its grid can confirm the save.
        automatic = t.portal.key == "tjmg-pje-1g" and "gravarDocumentoPdf" not in html
        if not completion or (not save and not automatic):
            raise RuntimeError("PJe did not render the main-document completion actions")
        fields = self._main_fields(html, soup, item, mode="PDF")
        type_name = str(jsf.select_field(soup, self.TYPE_CONTROL)["name"])
        kind = fields[type_name]
        description = str(jsf.field(soup, "ipDescDecoration:ipDesc")["name"])
        number = str(jsf.field(soup, "ipNroDecoration:ipNro")["name"])
        mode = soup.find("input", attrs={"name": "raTipoDocPrincipal", "value": "PDF"})
        if mode is None:
            raise RuntimeError("PJe did not render PDF mode for the main document")
        mode_name = str(mode["name"])
        fields[f"{UPLOAD_CONTROL}:file"] = ""
        t.ajax(
            t.update_url,
            fields,
            "_viewRoot",
            {"carregaProtocolarDocumentoBean": "carregaProtocolarDocumentoBean"},
            read=False,
        )
        upload_uid = str(uuid.uuid4().int / 10**39)

        def progress() -> list[tuple[str, str]]:
            # Built at send time: every postback carries the ViewState of the last answer.
            return [
                ("AJAXREQUEST", "_viewRoot"),
                ("formularioUpload", "formularioUpload"),
                (type_name, kind),
                (description, item.description),
                (number, item.volume),
                (mode_name, "PDF"),
                (f"{UPLOAD_CONTROL}:file", "C:\\fakepath\\" + item.upload_name),
                (f"{UPLOAD_CONTROL}:file", ""),
                ("javax.faces.ViewState", t.state or ""),
                ("formularioUpload_link_hidden_", UPLOAD_CONTROL),
                (UPLOAD_CONTROL, UPLOAD_CONTROL),
                ("_richfaces_file_upload_action", "progress"),
                ("_richfaces_upload_uid", upload_uid),
                ("ajaxSingle", UPLOAD_CONTROL),
                ("AJAX:EVENTS_COUNT", "1"),
            ]

        t.post(t.update_url, progress(), read=False)
        upload_url = (
            t.update_url + f"?_richfaces_upload_uid={upload_uid}&{UPLOAD_CONTROL}={UPLOAD_CONTROL}"
            "&_richfaces_upload_file_indicator=true&AJAXREQUEST=_viewRoot"
        )
        multipart = {
            "formularioUpload": "formularioUpload",
            description: item.description,
            number: item.volume,
            mode_name: "PDF",
            "javax.faces.ViewState": "",
        }
        t.multipart(upload_url, multipart, f"{UPLOAD_CONTROL}:file", item.upload_name, item.content, resource=False)
        t.post(t.update_url, progress(), read=False)
        completed = t.ajax(t.update_url, fields, "_viewRoot", {completion.group(1): completion.group(1)}, read=False)
        if automatic:
            if refused(completed):
                raise DocumentsNeedReview(None)
            return
        assert save is not None
        oncomplete = BeautifulSoup(completed, "html.parser").find(id="org.ajax4jsf.oncomplete")
        if oncomplete is None or "gravarDocumentoPdf();" not in oncomplete.get_text():
            raise RuntimeError("PJe did not confirm completion of the main PDF upload")
        saved = t.ajax(t.update_url, fields, "_viewRoot", {save.group(1): save.group(1)}, read=False)
        if refused(saved):
            raise RuntimeError("PJe answered the main petition save with a message that is not a success")

    # -- supporting documents ------------------------------------------------------------------------------------

    @staticmethod
    def _row_name(select) -> str | None:
        """Name of the file whose row holds this type select: the closest ancestor with exactly one file row."""
        node = select
        while node is not None and getattr(node, "find_all", None):
            rows = ([node] if node.has_attr("data-dz-name") else []) + node.find_all(attrs={"data-dz-name": True})
            if len(rows) == 1:
                return str(rows[0]["data-dz-name"])
            node = node.parent
        return None

    @staticmethod
    def _row_fields(html: str) -> dict[str, str]:
        """The per-row fields (order, type, description, number) a page carries, by generated name."""
        return {
            name: value
            for name, value in jsf_data(html)[1].items()
            if re.match(r".+:\d+:(ordem|tipoDoc|descDoc|numeroDoc)$", name)
        }

    def _batch(
        self, draft: DraftRef, items: list[ManifestItem], listing: Listing, *, main_in_editor: bool = False
    ) -> None:
        """Register the missing supporting files in one postback, then type, upload and save each row in order.

        Rows registered here exist only in this page session. The rows and their type lists come from the
        registration answer, which stays complete; later answers are partial. The first row that fails stops the
        batch: the rest are lost with the page session and go in the next round, after the failed one, in order.
        """
        t = self.t
        # A saved supporting PDF keeps its row in the upload area until the draft is signed or filed (TRF5, live run
        # 12/2026). So the upload area's rows must be, one for one, the supporting rows of the complete document list
        # (the main petition aside): a row the list lacks is an unfinished upload, a listed one with no row (or two) is
        # a state this client does not know. Either stops the batch before anything is sent.
        html = self.panel(draft, mode="HTML" if main_in_editor else "PDF")
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id="formularioUpload")
        cid = form.find("input", attrs={"name": "cid"}) if form is not None else None
        script = soup.find("script", id="acaoAjaxAdicionarProcessoDocumento")
        container = re.search(r"containerId':'([^']+)'", script.get_text()) if script is not None else None
        if form is None or cid is None or not cid.get("value") or not container:
            raise RuntimeError("PJe did not render the supporting-document upload controls")
        main_name = soup.select_one("#divNomeArquivo .outNomeArquivo")
        main = main_name.get_text(" ", strip=True) if main_name is not None else ""
        names = [row.name for row in listing.rows]
        mains = (
            [0]
            if main_in_editor and names
            else [index for index, name in enumerate(names) if main and same_stored_name(name, main)]
        )
        if len(mains) != 1:
            raise RuntimeError("PJe's document list does not show the main petition once")
        supporting = names[: mains[0]] + names[mains[0] + 1 :]
        uploads = [str(node["data-dz-name"]) for node in soup.select("[data-dz-name]")]
        if not one_to_one(uploads, supporting):
            raise RuntimeError("PJe's upload area does not match the draft's supporting documents")
        before = {
            str(node.get("name")) for node in form.find_all("select") if str(node.get("name")).endswith(":tipoDoc")
        }
        base = jsf.form_fields(html, "formularioUpload")
        registration = json.dumps(
            {
                "array": json.dumps(
                    [{"nome": item.upload_name, "tamanho": item.size, "mime": "application/pdf"} for item in items],
                    ensure_ascii=False,
                )
            },
            ensure_ascii=False,
        )
        html = t.ajax(
            t.update_url,
            base,
            container.group(1),
            {
                "jsonProcessoDocumento": registration,
                "acaoAjaxAdicionarProcessoDocumento": "acaoAjaxAdicionarProcessoDocumento",
                "ajaxSingle": "acaoAjaxAdicionarProcessoDocumento",
            },
            read=False,
        )
        registered = BeautifulSoup(html, "html.parser")
        registered_fields = self._row_fields(html)
        by_name = {item.upload_name: item for item in items}
        rows = {}
        for select in registered.find_all("select"):
            name = str(select.get("name") or "")
            if not name.endswith(":tipoDoc") or name in before:
                continue
            row_name = self._row_name(select)
            if row_name not in by_name or row_name in rows:
                raise RuntimeError("PJe registered a row that does not match one file to upload")
            rows[row_name] = select
        if set(rows) != set(by_name):
            raise RuntimeError("PJe did not register one row for each missing supporting document")
        cid_value = str(cid["value"])
        kinds = {item.upload_name: supporting_type(rows[item.upload_name], item.doc_type)[1] for item in items}
        for item in items:
            self._save_row(
                base, registered, registered_fields, cid_value, rows[item.upload_name], item, kinds[item.upload_name]
            )

    def _save_row(self, base, registered, registered_fields, cid: str, select, item: ManifestItem, kind: str) -> None:
        """Set one row's type, send its bytes, refresh its type and save it, each with the last answer's state."""
        t = self.t
        prefix = str(select["name"]).removesuffix(":tipoDoc")
        fields = {**base, **registered_fields}
        fields[str(select["name"])] = kind
        fields[prefix + ":descDoc"] = item.description
        fields[prefix + ":numeroDoc"] = item.volume
        self._confidential(fields, self._confidential_control(registered, item), item.confidential)
        answer = t.submit(t.update_url, fields, select, read=False)
        upload = t.upload_url + "?cid=" + cid
        confirmation = t.multipart(
            upload, {**fields, "javax.faces.ViewState": ""}, "file[]", item.upload_name, item.content, resource=True
        ).json()
        files = confirmation.get("arquivos", []) if isinstance(confirmation, dict) else []
        if not confirmation.get("requisicao") or len(files) != 1 or not files[0].get("upload"):
            raise RuntimeError("PJe did not accept the supporting PDF bytes")
        size = files[0].get("tamanho")
        if size is not None and str(size) != str(item.size):
            raise RuntimeError("PJe registered another size for the supporting PDF")
        soup = BeautifulSoup(answer, "html.parser")
        update = soup.find(id=prefix + ":commandLinkAtualizarComboTipoDocumento") or registered.find(
            id=prefix + ":commandLinkAtualizarComboTipoDocumento"
        )
        save = soup.find(id=prefix + ":commandLinkGravar") or registered.find(id=prefix + ":commandLinkGravar")
        if update is None or save is None:
            raise RuntimeError("PJe did not render the row's actions")
        t.submit(t.update_url, fields, update, read=False)
        saved = t.submit(t.update_url, fields, save, read=False)
        if refused(saved):
            # HTTP 200 with a validation message: this row may not be saved. Stop the batch here, so no later row
            # is saved ahead of it; the round reads the list again before anything else is sent.
            raise RuntimeError("PJe answered a row save with a message that is not a success")
