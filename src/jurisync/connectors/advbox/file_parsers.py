"""ADVBOX customer file listings and upload fragments."""

import re
from html import unescape
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from jurisync.connectors.advbox.common_parsers import _group, base_url, decode_cell


def _linked_lawsuits(html):
    """The lawsuits each file is linked to (the delete option's ``data-links``), by file id."""
    links = {}
    for tag in re.findall(r"<a\b[^>]*\bdata-links=[^>]*>", html):
        file_id, count = _group(r'data-item="(\d+)"', tag), _group(r'data-links="(\d+)"', tag)
        if file_id and count:
            links[file_id] = int(count)
    return links


def parse_file_tree(html):
    folders, files = [], []
    links = _linked_lawsuits(str(html))
    for chunk in re.split(r"<li\b", str(html))[1:]:
        folder = re.search(r'class="item folder open-folder([^"]*)"[^>]*data-path="([^"]*)"', chunk)
        meta = decode_cell(_group(r'<p class="datetime">([\s\S]*?)</p>', chunk) or "")
        name = _group(r'<p class="name">\s*([^<]*?)\s*</p>', chunk)
        if folder:
            size = _group(r"itens?\s*•\s*([^•]+)$", meta)
            folders.append(
                {
                    "path": unescape(folder[2]),
                    "name": decode_cell(name if name is not None else folder[2]),
                    "itemCount": int(_group(r"(\d+)\s*itens?", meta) or 0),
                    "size": size.strip() if size else "",
                    # The screen hides the upload button inside system folders (e.g. the task files one).
                    "uploadable": "hide-upload" not in folder[1].split(),
                }
            )
            continue
        file = re.search(
            r'<a[^>]*href="((?:files|posts-file)/[^"]+|/?document\?url=files/[^"]+)"[^>]*class="item open-new-page"',
            chunk,
        )
        if file:
            parts = [part.strip() for part in meta.split("•")]
            href = unescape(file[1]).lstrip("/")
            file_id = _group(r'data-type="file"[^>]*data-item="(\d+)"', chunk)
            if href.startswith("document?"):
                # A document written in the editor (.advbox) opens the editor; its file is the one named in ``url``.
                href = quote((parse_qs(urlsplit(href).query).get("url") or [""])[0], safe="/")
                href = f"{href}?f={file_id}" if file_id else href
            url = urljoin(base_url() + "/", href)
            if file_id is None:
                file_id = (parse_qs(urlsplit(url).query).get("f") or [None])[0]
            files.append(
                {
                    "name": decode_cell(name or ""),
                    "fileId": file_id,
                    "sourcePostId": href.split("/")[1] if href.startswith("posts-file/") else None,
                    "url": url,
                    "downloadUrl": f"{url}{'&' if '?' in url else '?'}download=true",
                    "uploadedAt": parts[0] if parts else "",
                    "size": parts[1] if len(parts) > 1 else "",
                    **({"linkedLawsuits": links[file_id]} if file_id in links else {}),
                }
            )
    return {"folders": folders, "files": files}


def parse_uploaded_file(html):
    """The file entry ADVBOX answers an upload into a customer folder with (one ``<li>`` of the file manager, the
    same markup as a listing), or None when the answer does not name a stored file. ADVBOX stores the file under
    its own name (``<stem>_<number>.<ext>``), so the entry's name is not the uploaded one."""
    files = [file for file in parse_file_tree(html)["files"] if file.get("fileId")]
    return files[0] if len(files) == 1 else None
