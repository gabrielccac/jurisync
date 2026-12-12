"""ADVBOX customer files: listing, bounded downloads, and PDF text."""

import json
import os
import re
import time
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit

from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.advbox.client import UnconfirmedWriteError, _plain, positive_integer
from jurisync.connectors.advbox.common_parsers import base_url
from jurisync.connectors.advbox.file_parsers import parse_file_tree, parse_uploaded_file
from jurisync.connectors.advbox.session import SessionExpiredError, require_writes
from jurisync.connectors.advbox.session import _origin as session_origin
from jurisync.core import credentials
from jurisync.core.documents_dir import FOLDER_FILE_PATTERN, save_folder_file
from jurisync.core.errors import InputError, NotFound
from jurisync.core.pdf import analyze_document, available_path, ocr_deadline
from jurisync.paths import STATE_DIR

MAX_FOLDERS = 100
# The screen's rename box for a folder takes at most 40 characters, the one for a file 140 (without the extension).
MAX_FOLDER_NAME = 40
MAX_FILE_NAME = 140
MAX_UPLOAD_FILES = 10
# The folder that shares its files with the partner office: nothing is moved into it, renamed or deleted from here.
PARTNER_FOLDER = "compartilhados"
# What ADVBOX's upload takes (the screen's list without the certificate types pfx and pjc); it answers 422
# ``validation.extension`` to anything else.
UPLOAD_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ods", ".odt", ".odp"}
    | {".mp3", ".mp4", ".wma", ".avi", ".csv", ".zip", ".txt", ".msg"}
)


def check_upload_names(names):
    """Refuse, before any request, a file ADVBOX's upload does not take."""
    for name in names:
        suffix = PurePosixPath(str(name)).suffix.lower()
        if suffix not in UPLOAD_EXTENSIONS:
            raise InputError(
                f"O ADVBOX não aceita arquivos {suffix or 'sem extensão'} ({name}). Aceitos: "
                f"{', '.join(sorted(extension[1:] for extension in UPLOAD_EXTENSIONS))}. Nada foi enviado."
            )


def _unsure(error):
    """True when a write may have happened although it failed: no answer, or a 5xx after the request was sent."""
    return isinstance(error, RequestException) or bool(re.search(r"failed \(5\d\d\)", str(error)))


def folder_name(name):
    """A folder name ADVBOX's screen would accept: one level (no slash), 1 to 40 characters, not a dot name."""
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name or len(name) > MAX_FOLDER_NAME:
        raise ValueError(f"ADVBOX folder names have 1 to {MAX_FOLDER_NAME} characters")
    if re.search(r"[/\\\x00-\x1f]", name) or name in (".", "..") or _traverses(name):
        raise ValueError("ADVBOX folder name must be one level: no slash, backslash, control character or '..'")
    return name


def folder_path(path):
    """A customer folder path as listed by advbox_list_files ('' is the root); parent segments are refused."""
    path = str(path or "").strip().strip("/")
    if path and (_traverses(path) or "\\" in path or re.search(r"[\x00-\x1f]", path) or "//" in path):
        raise ValueError("ADVBOX folder path must be a path listed by advbox_list_files, without '..'")
    return path


def _same_path(left, right):
    return left.casefold() == right.casefold()


def file_name(name, current=""):
    """The new name of a file as the screen's rename box takes it: no extension (ADVBOX keeps the current one, so a
    typed one is dropped), 1 to 140 characters, one level (no slash, control character or '..')."""
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    extension = PurePosixPath(current).suffix
    if extension and name.casefold().endswith(extension.casefold()):
        name = name[: -len(extension)].rstrip()
    if not name or len(name) > MAX_FILE_NAME:
        raise InputError(f"O nome do arquivo tem de 1 a {MAX_FILE_NAME} caracteres, sem a extensão.")
    if re.search(r"[/\\\x00-\x1f]", name) or ".." in name or _traverses(name):
        raise InputError("O nome do arquivo não pode ter barra, caractere de controle nem '..'.")
    return name


def _refused_in(answer, what):
    """ADVBOX answers some refusals with a 200 and ``{"error": true}`` (a folder name already in use)."""
    try:
        body = json.loads(answer)
    except (ValueError, TypeError):
        return
    if isinstance(body, dict) and body.get("error") is True:
        raise RuntimeError(f"ADVBOX refused {what}: {_plain(body.get('message') or 'the name is already in use')}.")


def _max_download_bytes():
    return int(credentials.machine("ADVBOX_MAX_DOWNLOAD_BYTES") or 50 * 1024 * 1024)


def _max_text_chars():
    return int(credentials.machine("ADVBOX_MAX_PDF_TEXT_CHARS") or 500_000)


def _origin(url):
    """The session's origin of ``url`` (``https://host`` and ``https://host:443`` are one); an empty url is no origin,
    never the configured one."""
    return session_origin(url) if url else None


def _traverses(text):
    """True when a path names a parent folder, plainly or percent-encoded (once or twice)."""
    decoded = unquote(text)
    return "%2e" in text.lower() or "%2e" in decoded.lower() or ".." in decoded.replace("\\", "/").split("/")


def is_download_url(value):
    try:
        parts = urlsplit(value)
        if _origin(value) != _origin(base_url()) or _traverses(parts.path):
            return False
        if parts.path == "/file/download":
            return not any(_traverses(path) for path in parse_qs(parts.query).get("path", []))
        return re.match(r"^/(files|posts-file)/", parts.path) is not None
    except (TypeError, ValueError):
        return False


def saved_folder_name(name):
    """A file name the shared documents folder accepts, kept as close to the source name as it allows: letters
    (accents included), digits, space and ``.,()-_``, starting with a letter or digit, at most 181 characters."""
    name = download_filename("", name)
    if FOLDER_FILE_PATTERN.fullmatch(name):
        return name
    stem, dot, suffix = name.rpartition(".")
    if not dot or not re.fullmatch(r"\w{1,10}", suffix):
        stem, suffix = name, ""
    stem = re.sub(r"^[\W_]+", "", re.sub(r"[^\w .,()\-]", "_", stem))
    suffix = f".{suffix}" if suffix else ""
    safe = (stem[: 181 - len(suffix)].rstrip() or "arquivo") + suffix
    return safe if FOLDER_FILE_PATTERN.fullmatch(safe) else "arquivo" + suffix


def download_filename(content_disposition, fallback):
    match = re.search(r"""filename\*?=(?:UTF-8'')?"?([^";]+)"?""", content_disposition or "", re.I)
    name = fallback
    if match:
        name = unquote(match[1])
        if re.search(r"[\u0080-ÿ]", name):
            try:
                name = name.encode("latin-1").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.basename(name)).strip()
    return name if name and name not in (".", "..") else "advbox-download"


def folder_zip_url(customer_id, folder_path):
    return f"{base_url()}/file/download?{urlencode({'customer': customer_id, 'path': folder_path}, quote_via=lambda value, *_: quote(value, safe="!'()*"))}"


class AdvboxDocuments:
    def __init__(self, client):
        self._client = client

    @property
    def session(self):
        """The client's session, resolved on every call: after an office's credentials change its client is
        replaced, and the file tools must follow it instead of keeping the previous account's cookies."""
        return self._client.session

    def list_customer_files(self, customer_id, folder="", search=""):
        """Folders and files of a customer; ``search`` is the screen's "Buscar em todas as pastas" text."""

        def search_once(session):
            return session.with_csrf(
                lambda token: session.post_form(
                    "/file/search",
                    urlencode(
                        {
                            "root": "customer",
                            "folder": str(customer_id),
                            "search": search,
                            "path_filter": folder,
                            "order": "name,asc",
                            "_token": token,
                        }
                    ),
                    retry_429=True,
                )
            )

        def search_html(session):
            for wait in (3, 6):  # a burst of searches gets 413 "wait a few seconds" (live 2026-12-09)
                try:
                    return search_once(session)
                except RuntimeError as error:
                    if "(413)" not in str(error):
                        raise
                    time.sleep(wait)
            return search_once(session)

        def read(session):
            tree = parse_file_tree(search_html(session))
            for entry in tree["folders"]:
                entry["zipUrl"] = folder_zip_url(customer_id, entry["path"])
            return {"customerId": str(customer_id), "folder": folder, **({"search": search} if search else {}), **tree}

        return self.session.using(read)

    # -- folder writes (under the office's write policy) --------------------

    def find_folder(self, customer_id, path):
        """The listed entry of the customer folder ``path`` (read from its parent's listing), or None. A nested
        listing may name its folders by full path or by name; both are accepted. The match ignores case."""
        path = folder_path(path)
        if not path:
            return {"path": "", "name": "", "uploadable": True}
        parent = path.rpartition("/")[0]
        for entry in self.list_customer_files(customer_id, parent)["folders"]:
            listed = entry["path"].strip("/")
            full = f"{parent}/{listed}" if parent and not listed.startswith(f"{parent}/") else listed
            if _same_path(full, path):
                return {**entry, "path": full}
        return None

    def create_folder(self, customer_id, name, *, dry_run=False):
        """Create the folder ``name`` in the customer's files.

        ADVBOX folders are flat: a ``parent/name`` path is created as one root folder with a slash in its name
        (checked live 2026-11-09), so there are no subfolders. Idempotent: a folder of the same name (ignoring case)
        is returned with ``existing: true`` and nothing is sent. The check and the creation run under the office lock.
        """
        target = folder_name(name)
        form = {"path": target, "customer": str(customer_id)}
        base = {"customerId": str(customer_id), "name": target, "path": target}

        def existing():
            return self.find_folder(customer_id, target)

        if dry_run:
            found = existing()
            return {
                **base,
                "dryRun": True,
                "existing": bool(found),
                "folder": found,
                "request": None if found else {"method": "POST", "path": "/file/create-folder", "form": form},
            }
        require_writes()
        with self._client._exclusive():
            found = existing()
            if found:
                return {**base, "created": False, "existing": True, "folder": found}
            try:
                answer = self.session.post("/file/create-folder", form)
            except (RuntimeError, ValueError, OSError, RequestException) as error:
                if not _unsure(error):
                    raise RuntimeError(f"ADVBOX did not create the folder {target}: {_plain(error)}") from error
                # A read, not a replay: the folder may exist although the answer was lost.
                try:
                    found = self.find_folder(customer_id, target)
                except (RuntimeError, ValueError, OSError, RequestException):
                    found = None
                if found:
                    return {**base, "created": True, "existing": False, "folder": found}
                raise UnconfirmedWriteError(
                    f"ADVBOX did not confirm the request: the folder {target} MAY have been created. List the "
                    "customer's files (advbox_list_files) before retrying; a new advbox_create_folder call reuses a "
                    f"folder of the same name instead of creating a second one. Cause: "
                    f"{_plain(error) or type(error).__name__}."
                ) from error
            if str(answer).strip() != "success":
                raise RuntimeError(f"ADVBOX did not create the folder {target}: {_plain(answer) or 'empty answer'}")
            found = self.find_folder(customer_id, target)
        result = {**base, "created": True, "existing": False, "folder": found or {"path": target, "name": target}}
        if not found:
            result["warnings"] = [
                "ADVBOX answered success but the folder is not listed yet; list the customer's files before uploading."
            ]
        return result

    def _upload_target(self, customer_id, folder):
        if folder_path(folder).casefold() == PARTNER_FOLDER:
            raise ValueError(
                "ADVBOX folder Compartilhados is visible to the partner office; files are not uploaded there"
            )
        found = self.find_folder(customer_id, folder)
        if found is None:
            raise ValueError(
                f"ADVBOX folder not found for customer {customer_id}: {folder} (create it with advbox_create_folder)"
            )
        if not found.get("uploadable", True):
            raise ValueError(f"ADVBOX folder {found['path']} is a system folder; files cannot be uploaded into it")
        return found

    def upload_files(self, customer_id, folder, files, *, dry_run=False):
        """Upload ``files`` (dicts with filename, bytes, contentType) into an existing customer folder, or into the
        root of the cloud (``folder`` empty; what the mobile app does).

        ADVBOX stores each file in one request (``POST /s3`` with root=customer, folder=<customer id>,
        path_filter=<folder path>) and answers with the stored entry. All-or-nothing on a clear refusal: the files
        this call already stored are deleted again (the same ``/s3`` DELETE the task attachments use). On a failure
        that leaves the outcome unknown (no answer, a 5xx, an answer without the stored file) nothing is replayed or
        deleted, and the error says which file MAY have been uploaded.
        """
        folder = folder_path(folder)
        if not files or len(files) > MAX_UPLOAD_FILES:
            raise ValueError(f"Upload 1 to {MAX_UPLOAD_FILES} files per call")
        check_upload_names(file["filename"] for file in files)
        plan = [
            {"filename": file["filename"], "bytes": len(file["bytes"]), "contentType": file.get("contentType")}
            for file in files
        ]
        base = {"customerId": str(customer_id), "folder": folder}
        if dry_run:
            target = self._upload_target(customer_id, folder)
            return {
                **base,
                "dryRun": True,
                "target": target,
                "files": plan,
                "request": {
                    "method": "POST",
                    "path": "/s3",
                    "multipart": {
                        "file[]": "<one file per request>",
                        "root": "customer",
                        "folder": str(customer_id),
                        "path_filter": target["path"],
                    },
                },
            }
        require_writes()
        uploaded = []
        with self._client._exclusive():
            folder = self._upload_target(customer_id, folder)["path"]
            for index, file in enumerate(files):
                try:
                    answer = self.session.post_multipart(
                        "/s3",
                        {
                            "file[]": {
                                "bytes": file["bytes"],
                                "filename": file["filename"],
                                "contentType": file.get("contentType") or "application/octet-stream",
                            },
                            "root": "customer",
                            "folder": str(customer_id),
                            "path_filter": folder,
                        },
                    )
                except (RuntimeError, ValueError, OSError, RequestException) as error:
                    cause = _plain(error) or type(error).__name__
                    if _unsure(error):
                        raise UnconfirmedWriteError(
                            self._unconfirmed(folder, file, uploaded, files[index + 1 :], cause)
                        ) from error
                    raise RuntimeError(
                        f"ADVBOX upload of {file['filename']} into {folder or 'the root'} failed ({cause})."
                        f"{self._rollback(uploaded)}"
                    ) from error
                entry = parse_uploaded_file(answer)
                if entry is None:
                    raise UnconfirmedWriteError(
                        self._unconfirmed(
                            folder, file, uploaded, files[index + 1 :], "ADVBOX's answer did not name the stored file"
                        )
                    )
                uploaded.append(
                    {
                        "filename": file["filename"],
                        "storedName": entry["name"],
                        "fileId": entry["fileId"],
                        "bytes": len(file["bytes"]),
                        "url": entry["url"],
                    }
                )
        warnings = []
        try:
            listed = {item.get("fileId") for item in self.list_customer_files(customer_id, folder)["files"]}
            for item in uploaded:
                item["listed"] = item["fileId"] in listed
            missing = [item["filename"] for item in uploaded if not item["listed"]]
            if missing:
                warnings.append(f"Uploaded but not listed in {folder or 'the root'} yet: {', '.join(missing)}.")
        except (RuntimeError, ValueError, OSError, RequestException) as error:
            warnings.append(f"The upload succeeded but the folder could not be listed to confirm it ({_plain(error)}).")
        return {
            **base,
            "folder": folder,
            "uploaded": len(uploaded),
            "files": uploaded,
            "totals": {"files": len(uploaded), "bytes": sum(item["bytes"] for item in uploaded)},
            "warnings": warnings,
        }

    def _rollback(self, uploaded):
        """Delete the files this call stored before a later file was refused; describe the outcome."""
        if not uploaded:
            return " Nothing was uploaded."
        left = set(self._client.discard_staged([{"code": item["fileId"]} for item in uploaded]))
        if left:
            names = ", ".join(
                f"{item['filename']} (fileId {item['fileId']})" for item in uploaded if item["fileId"] in left
            )
            return f" Files uploaded earlier in this call could not be removed and are still in the folder: {names}."
        return f" The {len(uploaded)} file(s) uploaded earlier in this call were removed; the folder is as before."

    @staticmethod
    def _unconfirmed(folder, file, uploaded, rest, cause):
        done = ", ".join(f"{item['filename']} (fileId {item['fileId']})" for item in uploaded) or "none"
        pending = ", ".join(item["filename"] for item in rest) or "none"
        return (
            f"ADVBOX did not confirm the upload of {file['filename']}: it MAY have been uploaded to {folder or 'the root'}. "
            "List the folder (advbox_list_files) before retrying and send only the files missing there; do not repeat "
            f"the call without checking. Uploaded and confirmed: {done}. Not sent: {pending}. Cause: {cause}."
        )

    # -- file and folder changes: rename, move, delete (under the office's write policy) -------------------------

    def find_file(self, customer_id, file_id):
        """The listed file ``file_id`` of the customer's cloud with its ``folder`` ('' = root), or None. Folders are
        flat, so the root and each folder are read in turn (a file is only listed in its own folder). ``system`` marks
        a file ADVBOX keeps itself (a task attachment): it is changed from its task, not here."""
        root = self.list_customer_files(customer_id)
        for entry in [{"path": "", "uploadable": True}, *root["folders"][:MAX_FOLDERS]]:
            files = (
                root["files"] if not entry["path"] else self.list_customer_files(customer_id, entry["path"])["files"]
            )
            for file in files:
                if file["fileId"] == file_id:
                    system = not entry["uploadable"] or file["sourcePostId"] is not None
                    return {**file, "folder": entry["path"], "system": system}
        return None

    def _editable_file(self, customer_id, file_id):
        if not re.fullmatch(r"\d+", str(file_id)):
            raise InputError("O fileId é o número que advbox_list_files mostra em cada arquivo.")
        found = self.find_file(customer_id, str(file_id))
        if found is None:
            raise NotFound(
                f"Arquivo {file_id} não está na nuvem do cliente {customer_id}.",
                next_step="liste os arquivos (advbox_list_files) e use o fileId de lá.",
            )
        if str(found.get("folder") or "").strip().casefold() == PARTNER_FOLDER:
            raise InputError(
                f"O arquivo {file_id} está na pasta Compartilhados, visível ao escritório parceiro: não é renomeado, "
                "movido nem apagado por aqui."
            )
        if found["system"]:
            raise InputError(
                f"O arquivo {file_id} é um anexo de tarefa (pasta do sistema): não pode ser renomeado, movido nem "
                "apagado por aqui. Altere o anexo pela tarefa (advbox_update_task)."
            )
        return found

    def _editable_folder(self, customer_id, name):
        path = folder_path(name)
        if not path or path.casefold() == PARTNER_FOLDER:
            raise InputError("Informe o nome de uma pasta da nuvem; a pasta Compartilhados não é alterada por aqui.")
        found = self.find_folder(customer_id, path)
        if found is None:
            raise NotFound(
                f"Pasta {path} não existe na nuvem do cliente {customer_id}.",
                next_step="liste os arquivos (advbox_list_files) e use o nome de uma pasta de lá.",
            )
        if not found.get("uploadable", True):
            raise InputError(f"A pasta {found['path']} é do sistema (anexos de tarefa): não é alterada por aqui.")
        return found

    def _destination(self, customer_id, move_to):
        """The folder path files are moved into ('' = root). Never the partner's shared folder, nor a system one."""
        path = folder_path(move_to)
        if path.casefold() == PARTNER_FOLDER:
            raise InputError(
                "Mover para Compartilhados expõe o arquivo a outro escritório; isso não é feito por aqui. "
                "Use uma pasta do próprio cliente ou a raiz ('')."
            )
        found = self.find_folder(customer_id, path)
        if found is None:
            raise NotFound(
                f"Pasta {path} não existe na nuvem do cliente {customer_id}.",
                next_step="crie a pasta (advbox_create_folder) ou use o nome de uma pasta listada.",
            )
        if not found.get("uploadable", True):
            raise InputError(f"A pasta {found['path']} é do sistema (anexos de tarefa): não recebe arquivos.")
        return found["path"]

    def _file_in(self, customer_id, folder, file_id):
        """The file ``file_id`` as the listing of ``folder`` shows it now, or None."""
        files = self.list_customer_files(customer_id, folder)["files"]
        return next((file for file in files if file["fileId"] == file_id), None)

    @staticmethod
    def _brief(file):
        keys = ("fileId", "name", "folder", "linkedLawsuits")
        return {key: file[key] for key in keys if key in file}

    def _settle(self, path, form, what, verify):
        """Send one write, never replayed, and settle it by reading the cloud again: ``verify()`` gives the result once
        the listing shows the change, else the change is NOT confirmed (also when ADVBOX did not answer)."""
        answer, cause = self._client._post_once(path, form, what)
        if cause is None:
            _refused_in(answer, what)
        heard = "did not answer" if cause else "answered"
        try:
            result = verify()
        except (RuntimeError, ValueError, OSError, RequestException) as error:
            raise UnconfirmedWriteError(
                f"ADVBOX {heard}, but the cloud could not be listed again ({_plain(error)}): {what} is NOT confirmed. "
                "List the customer's files (advbox_list_files) before retrying."
            ) from error
        if result is None:
            raise UnconfirmedWriteError(
                f"ADVBOX {heard}, but the listing does not show the change: {what} is NOT confirmed. List the "
                f"customer's files (advbox_list_files) before retrying.{f' Cause: {_plain(cause)}.' if cause else ''}"
            )
        return result

    def rename_file(self, customer_id, file_id, new_name, *, dry_run=False):
        """Rename a file: ``name`` without extension; ADVBOX keeps the extension and adds a new ``_nnnn`` suffix."""

        def plan():
            target = self._editable_file(customer_id, file_id)
            name = file_name(new_name, target["name"])
            return target, name, {"name": name, "id": target["fileId"], "type": "file", "customer": ""}

        base = {"customerId": str(customer_id), "kind": "file"}
        if dry_run:
            target, name, form = plan()
            request = {"method": "POST", "path": "/file/rename", "form": form}
            return {**base, "dryRun": True, "file": self._brief(target), "newName": name, "request": request}
        require_writes()
        with self._client._exclusive():
            target, name, form = plan()
            folder = target["folder"]

            def verify():
                now = self._file_in(customer_id, folder, target["fileId"])
                return now if now and now["name"] != target["name"] else None

            now = self._settle("/file/rename", form, f"the rename of file {file_id}", verify)
        return {**base, "renamed": True, "previousName": target["name"], "file": self._brief({**now, "folder": folder})}

    def move_file(self, customer_id, file_id, move_to, *, dry_run=False):
        """Move a file into another folder of the customer's cloud (``move_to`` '' = root)."""
        destination = self._destination(customer_id, move_to)
        base = {"customerId": str(customer_id), "kind": "file", "moveTo": destination}
        form = {"id": str(file_id), "path": destination}
        if dry_run:
            target = self._editable_file(customer_id, file_id)
            self._not_there(target, destination)
            request = {"method": "POST", "path": "/file/move", "form": form}
            return {**base, "dryRun": True, "file": self._brief(target), "request": request}
        require_writes()
        with self._client._exclusive():
            target = self._editable_file(customer_id, file_id)
            self._not_there(target, destination)
            now = self._settle(
                "/file/move",
                form,
                f"the move of file {file_id}",
                lambda: self._file_in(customer_id, destination, target["fileId"]),
            )
        return {**base, "moved": True, "from": target["folder"], "file": self._brief({**now, "folder": destination})}

    @staticmethod
    def _not_there(target, destination):
        if _same_path(target["folder"], destination):
            raise InputError(f"O arquivo {target['fileId']} já está em {destination or 'a raiz da nuvem'}.")

    def _deletable_file(self, customer_id, file_id):
        """The file to delete: one that is not linked to a lawsuit (deleting it would take it out of the lawsuit too)."""
        target = self._editable_file(customer_id, file_id)
        if linked := target.get("linkedLawsuits") or 0:
            raise InputError(
                f"O arquivo {file_id} está vinculado a {linked} processo(s): apagá-lo o tiraria de lá também.",
                next_step="desvincule o arquivo do processo no ADVBOX e apague depois; ou deixe o arquivo onde está.",
            )
        return target

    def delete_file(self, customer_id, file_id, *, dry_run=False):
        """Delete a file for good (ADVBOX has no trash). A file linked to lawsuits leaves them too."""
        base = {"customerId": str(customer_id), "kind": "file"}
        if dry_run:
            target = self._deletable_file(customer_id, file_id)
            result = {**base, "dryRun": True, "file": self._brief(target)}
            return {**result, "request": {"method": "POST", "path": "/s3", "form": self._delete_form(file_id, "file")}}
        require_writes()
        with self._client._exclusive():
            target = self._deletable_file(customer_id, file_id)
            self._settle(
                "/s3",
                self._delete_form(target["fileId"], "file"),
                f"the deletion of file {file_id}",
                lambda: {} if self._file_in(customer_id, target["folder"], target["fileId"]) is None else None,
            )
        return {**base, "deleted": True, "file": self._brief(target)}

    @staticmethod
    def _delete_form(item, kind, customer_id=""):
        return {"id": str(item), "type": kind, "customer": str(customer_id), "_method": "DELETE"}

    def rename_folder(self, customer_id, name, new_name, *, dry_run=False):
        """Rename a folder of the customer's cloud (its files go along). Refused when the name is already in use."""

        def plan():
            folder = self._editable_folder(customer_id, name)
            new = folder_name(new_name)
            clash = self.find_folder(customer_id, new)
            if new.casefold() == PARTNER_FOLDER or (clash and not _same_path(clash["path"], folder["path"])):
                raise InputError(f"Já existe uma pasta chamada {new}: escolha outro nome.")
            if new == folder["path"]:
                raise InputError(f"A pasta já se chama {new}.")
            return folder, new, {"name": new, "id": folder["path"], "type": "folder", "customer": str(customer_id)}

        base = {"customerId": str(customer_id), "kind": "folder"}
        if dry_run:
            folder, new, form = plan()
            request = {"method": "POST", "path": "/file/rename", "form": form}
            return {**base, "dryRun": True, "folder": folder, "newName": new, "request": request}
        require_writes()
        with self._client._exclusive():
            folder, new, form = plan()
            now = self._settle(
                "/file/rename",
                form,
                f"the rename of folder {folder['path']}",
                lambda: next((f for f in self.list_customer_files(customer_id)["folders"] if f["path"] == new), None),
            )
        return {**base, "renamed": True, "previousName": folder["path"], "folder": now}

    def delete_folder(self, customer_id, name, *, dry_run=False):
        """Delete an empty folder. ADVBOX answers 404 to a folder with files and deletes nothing, so it is refused here."""

        def plan():
            folder = self._editable_folder(customer_id, name)
            # The listing's item counter can lag behind the files (live 2026-12-09): read the folder itself.
            count = max(folder["itemCount"], len(self.list_customer_files(customer_id, folder["path"])["files"]))
            if count:
                raise InputError(
                    f"A pasta {folder['path']} tem {count} item(ns): esvazie a pasta (apague ou mova os arquivos) "
                    "antes de apagá-la."
                )
            return folder

        base = {"customerId": str(customer_id), "kind": "folder"}
        if dry_run:
            folder = plan()
            form = self._delete_form(folder["path"], "folder", customer_id)
            return {
                **base,
                "dryRun": True,
                "folder": folder,
                "request": {"method": "POST", "path": "/s3", "form": form},
            }
        require_writes()
        with self._client._exclusive():
            folder = plan()
            self._settle(
                "/s3",
                self._delete_form(folder["path"], "folder", customer_id),
                f"the deletion of folder {folder['path']}",
                lambda: {} if self.find_folder(customer_id, folder["path"]) is None else None,
            )
        return {**base, "deleted": True, "folder": folder}

    def _fetch_bytes(self, url, label, max_bytes):
        if not is_download_url(url):
            raise ValueError(f"ADVBOX {label} url must be an app.advbox.com.br files, posts-file, or file/download URL")
        positive_integer(max_bytes, "maxBytes", 2**53 - 1)
        current, use_cookies = url, True
        for _ in range(6):
            with self.session.stream(current, use_cookies=use_cookies) as response:
                if 300 <= response.status_code < 400:
                    location = response.headers.get("location") or ""
                    if not location:
                        raise SessionExpiredError(f"ADVBOX session expired while downloading {label}")
                    current = urljoin(current, location)
                    # Signed S3 targets carry their own auth; drop session cookies off-origin.
                    use_cookies = _origin(current) == _origin(base_url())
                    continue
                if response.status_code == 401:
                    raise SessionExpiredError(f"ADVBOX session expired while downloading {label}")
                if not 200 <= response.status_code < 300:
                    raise RuntimeError(f"ADVBOX download failed ({response.status_code})")
                return read_bounded(response, label, max_bytes)
        raise RuntimeError(f"ADVBOX download exceeded redirect limit for {label}")

    def download_file(self, url, *, filename=None, directory=None, ocr=True, inspect=True):
        if not is_download_url(url):
            raise ValueError("ADVBOX download url must be an app.advbox.com.br files, posts-file, or file/download URL")

        def download(session):
            max_bytes = _max_download_bytes()
            content = self._fetch_bytes(url, "a file", max_bytes)
            if not content:
                raise RuntimeError("ADVBOX download response was empty")
            fallback = unquote(urlsplit(url).path.split("/")[-1]) or "advbox-download"
            output_name = download_filename("", filename or fallback)
            tenant = credentials.tenant()
            default = STATE_DIR / "downloaded_files" / "advbox"
            folder = Path(directory or (default / "tenants" / tenant if tenant else default))
            folder.mkdir(parents=True, exist_ok=True)
            output = available_path(folder, output_name)
            with open(output, "xb") as handle:
                handle.write(content)
            analysis = (
                analyze_document(content, output_name, max_text_chars=_max_text_chars(), ocr=ocr) if inspect else {}
            )
            return {"path": str(output), "filename": output.name, "bytes": len(content), **analysis}

        return self.session.using(download)

    def _walk_folder(self, customer_id, folder, max_files, max_total_bytes, handle):
        """Download the files of a customer folder (and nested ones) within the limits, calling
        ``handle(path_in_advbox, name, content)`` for each. Returns True when a limit cut the walk short."""
        listing = self.list_customer_files(customer_id)
        if not any(item["path"] == folder for item in listing.get("folders") or []):
            raise ValueError(f"ADVBOX folder not found for customer {customer_id}: {folder or '(root)'}")
        max_file_bytes = _max_download_bytes()
        count, total, truncated, queue, visited = 0, 0, False, [folder], set()
        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            if len(visited) >= MAX_FOLDERS:
                return True
            visited.add(current)
            tree = self.list_customer_files(customer_id, current)
            for item in tree["files"]:
                if count >= max_files or total >= max_total_bytes:
                    return True
                limit = min(max_file_bytes, max_total_bytes - total)
                try:
                    content = self._fetch_bytes(item.get("downloadUrl") or item["url"], "file", limit)
                except RuntimeError as error:
                    if not re.search(r"ADVBOX file exceeds the .*download limit", str(error)):
                        raise
                    return True
                total += len(content)
                count += 1
                handle(str(PurePosixPath(current) / item["name"]), item["name"], content)
            queue += [child["path"] for child in tree["folders"] if child["path"] not in visited]
        return truncated

    def download_folder(self, customer_id, folder, *, max_files=50, max_total_bytes=200 * 1024 * 1024, ocr=True):
        positive_integer(max_files, "maxFiles", 100)
        positive_integer(max_total_bytes, "maxTotalBytes", 2**53 - 1)
        max_chars = _max_text_chars()

        def download(session):
            files = []
            deadline = ocr_deadline()

            def parse(name, _file_name, content):
                files.append(
                    {
                        "name": name,
                        "bytes": len(content),
                        **analyze_document(content, name, max_text_chars=max_chars, ocr=ocr, ocr_deadline=deadline),
                    }
                )

            truncated = self._walk_folder(customer_id, folder, max_files, max_total_bytes, parse)
            with_text = [file for file in files if file.get("textCharacters") is not None]
            return {
                "customerId": str(customer_id),
                "folder": folder,
                "source": "files",
                "truncated": truncated,
                "files": files,
                "totals": {
                    "files": len(files),
                    "bytes": sum(file["bytes"] for file in files),
                    "pages": sum(file.get("pageCount") or 0 for file in files),
                    "textCharacters": sum(file.get("textCharacters") or 0 for file in with_text),
                    "filesNeedingOcr": sum(
                        1 for file in files if file.get("pagesRecommendedForOcr") or file.get("pagesNeedingOcr")
                    ),
                    "filesOcred": sum(1 for file in files if file.get("pagesRoutedToOcr")),
                },
            }

        return self.session.using(download)

    def save_folder(self, customer_id, folder, into, *, max_files=50, max_total_bytes=200 * 1024 * 1024):
        """Save the files of a customer folder, unparsed, into the shared documents folder ``into``.

        Any workflow that needs a set of documents (a filing, a review) reads them from there, whichever system
        they came from.
        """
        positive_integer(max_files, "maxFiles", 100)
        positive_integer(max_total_bytes, "maxTotalBytes", 2**53 - 1)

        def download(session):
            saved = []

            def save(_path, name, content):
                safe = saved_folder_name(name)
                entry = {"name": save_folder_file(into, safe, content), "bytes": len(content)}
                if safe != name:
                    entry["renamedFrom"] = name
                saved.append(entry)

            truncated = self._walk_folder(customer_id, folder, max_files, max_total_bytes, save)
            return {
                "customerId": str(customer_id),
                "folder": folder,
                "savedInto": into,
                "truncated": truncated,
                "files": saved,
                "totals": {"files": len(saved), "bytes": sum(file["bytes"] for file in saved)},
            }

        return self.session.using(download)


def read_bounded(response, label, max_bytes):
    length = response.headers.get("content-length")
    if length and int(length) > max_bytes:
        raise RuntimeError(f"ADVBOX {label} exceeds the {max_bytes}-byte download limit")
    chunks, size = [], 0
    for chunk in response.iter_content():
        size += len(chunk)
        if size > max_bytes:
            raise RuntimeError(f"ADVBOX {label} exceeds the {max_bytes}-byte download limit")
        chunks.append(chunk)
    return b"".join(chunks)
