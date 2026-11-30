"""tjnet reads: the panel's menu, and the intimações and processes lists, each from the menu entry a person clicks.

The panel's pages had not been seen logged in when this was written (30/11/2026): an entry is chosen by its label
(``INTIMACOES``/``PROCESSOS``), only by a GET link under ``/tjnet/portaladv/`` that ``client.guard`` accepts, and the
page's tables are read by their header row. A page without a table answers ``NotRecognized`` with what it has instead
of a guess.

Ciência. Under Lei 11.419/2006, art. 5º, an electronic intimação is given when the lawyer opens it in the portal; the
manual says the same of clicking the process in an intimações report. So no link of a list row is ever followed: the
rows are read as listed, and the ``ciencia`` block reports the pending ones.
"""

import re
import unicodedata
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.tjnet import client
from jurisync.core import ciencia
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import listing

CNJ = re.compile(r"\b\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}\b")
INTIMACOES = ("intimac", "citac", "comunicac")
PROCESSOS = ("meus processos", "processos")
SKIP = ("consulta de processo", "consultas de processo", "consulta protocolo", "consulta de protocolo")
CIENCIA_PENDING = (
    "Intimações listadas e não abertas: no Portal do Advogado, abrir a intimação ou o processo a partir da lista "
    "registra a intimação (Lei 11.419/2006, art. 5º) e inicia o prazo. O conector não abriu nenhuma."
)


class NotRecognized(client.TjnetError):
    """The page did not have the shape the reads expect: nothing was guessed."""


def norm(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return " ".join(text.lower().split())


def soup_of(html):
    return BeautifulSoup(html or "", "html.parser")


def text_of(element):
    return " ".join(element.get_text(" ").split())


def menu(page, portal):
    """``[{label, url}]`` of the page's links the guard accepts, in page order, each URL once."""
    entries, seen = [], set()
    for anchor in soup_of(page.html).find_all("a", href=True):
        href = anchor["href"].strip()
        label = text_of(anchor)
        if not label or href.startswith(("javascript:", "#", "mailto:")):
            continue
        url = urljoin(page.url, href)
        if client.ACTS.search(norm(label)):
            continue
        try:
            client.guard(portal, "GET", url)
        except client.UnsafeRequest:
            continue
        if url not in seen:
            seen.add(url)
            entries.append({"label": label, "url": url})
    return entries


def pick(entries, words):
    """The first menu entry whose label holds one of ``words`` (and is not a search form)."""
    for word in words:
        for entry in entries:
            label = norm(entry["label"])
            if word in label and not any(skip in label for skip in SKIP):
                return entry
    return None


def tables(html):
    """``[(headers, [row dict])]`` of the page's data tables: a header row (``th``, or the first row) and its rows."""
    found = []
    for table in soup_of(html).find_all("table"):
        if table.find("table"):
            continue  # a layout table; its inner tables are read on their own
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue
        header_row = next((row for row in rows if row.find("th")), rows[0])
        headers = [text_of(cell) or f"col{index}" for index, cell in enumerate(header_row.find_all(["th", "td"]))]
        if len(headers) < 2:
            continue
        items = []
        for row in rows[rows.index(header_row) + 1 :]:
            cells = row.find_all("td")
            if len(cells) != len(headers):
                continue
            values = [mask_cpf(text_of(cell)) for cell in cells]
            if any(values):
                items.append(dict(zip(headers, values, strict=True)))
        found.append((headers, items))
    return found


def _item(row):
    numbers = CNJ.findall(" ".join(row.values()))
    return {"processNumber": numbers[0] if numbers else None, "columns": row}


def _list_page(session, words, what):
    entries = menu(session.home, session.portal)
    entry = pick(entries, words)
    if entry is None:
        labels = ", ".join(item["label"] for item in entries[:40]) or "none"
        raise NotRecognized(f"tjnet panel has no {what} menu entry; its links are: {labels}")
    page = client.get(session.http, session.portal, entry["url"], referer=session.home.url)
    if client.is_login_page(page.html):
        raise client.TjnetSessionExpired("tjnet sent the session back to the login page")
    found = [items for _, items in tables(page.html) if items]
    title = soup_of(page.html).title
    return entry, page, (found[0] if found else []), bool(found), text_of(title) if title else ""


def home(session):
    """The panel: its title and menu entries (labels and paths), as the connector sees them. A link's query string
    can carry the lawyer's ids, so only its path is shown."""
    title = soup_of(session.home.html).title
    return {
        "title": text_of(title) if title else "",
        "menu": [
            {"label": entry["label"], "path": urlsplit(entry["url"]).path}
            for entry in menu(session.home, session.portal)
        ],
    }


def list_intimacoes(session):
    """The intimações list as the portal shows it, never opened."""
    entry, _, rows, has_table, title = _list_page(session, INTIMACOES, "intimações")
    items = [_item(row) for row in rows]
    numbers = list(dict.fromkeys(item["processNumber"] for item in items if item["processNumber"]))
    block = ciencia.report(ciencia.PENDING, CIENCIA_PENDING, numbers) if items else ciencia.report(ciencia.NONE)
    return {
        "menu": entry["label"],
        "page": title,
        "recognized": has_table,
        **listing(items, key="intimacoes"),
        "ciencia": block,
    }


def list_processes(session, query=None):
    """The account's processes list; ``query`` keeps the rows holding those digits or words."""
    entry, _, rows, has_table, title = _list_page(session, PROCESSOS, "processes")
    items = [_item(row) for row in rows]
    if query:
        needle, digits = norm(query), re.sub(r"\D", "", query)
        items = [
            item
            for item in items
            if (digits and digits in re.sub(r"\D", "", " ".join(item["columns"].values())))
            or needle in norm(" ".join(item["columns"].values()))
        ]
    return {
        "menu": entry["label"],
        "page": title,
        "recognized": has_table,
        "query": query or None,
        **listing(items, key="processes"),
    }
