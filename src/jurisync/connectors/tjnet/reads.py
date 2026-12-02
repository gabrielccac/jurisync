"""tjnet reads of the panel: its menu.

Seen logged in on 01/12/2026: ``index.wsp`` is a frameset (``cabecalho.wsp`` over ``index2.wsp``, itself ``menu.wsp``
beside ``main.wsp``), so the menu is read from ``menu.wsp``. The menu has no intimações list: the TJSE publishes them
in the DJEN, and the panel's notices link there. Processes are read by number through ``process``.

Ciência. Under Lei 11.419/2006, art. 5º, an electronic intimação is given when the lawyer opens it in the portal, so
no menu entry that opens or acknowledges an act is listed (``client.ACTS``).
"""

import unicodedata
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.tjnet import client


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
        href = anchor["href"]
        if not isinstance(href, str):
            continue
        href = href.strip()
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


def menu_page(session):
    """The panel's menu frame; the panel itself when it is not a frameset (an older layout)."""
    if "<frameset" not in session.home.html.lower():
        return session.home
    try:
        page = client.get(session.http, session.portal, session.portal.url(client.MENU), referer=session.home.url)
        if client.is_expired_page(page.html):
            raise client.TjnetSessionExpired("tjnet sent the session back to the login or expired-session page")
    except client.TjnetSessionExpired:
        client.forget_session(session.portal.key)
        raise
    return page


def home(session):
    """The panel: its title and menu entries (labels and paths), as the connector sees them. A link's query string
    can carry the lawyer's ids, so only its path is shown."""
    title = soup_of(session.home.html).title
    return {
        "title": text_of(title) if title else "",
        "menu": [
            {"label": entry["label"], "path": urlsplit(entry["url"]).path}
            for entry in menu(menu_page(session), session.portal)
        ],
    }
