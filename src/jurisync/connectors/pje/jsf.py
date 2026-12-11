"""JSF/RichFaces mechanics shared by every PJe page interaction.

PJe pages are JSF forms: each response carries a ``javax.faces.ViewState``
that the next request must echo, and actions are RichFaces (A4J) Ajax
submissions identified by generated component ids. Everything here works on
HTML and payloads; requests go through ``post``/``get`` so every call checks
that the portal answered on the expected page with a live session.
"""

import re
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync.core.errors import InputError, PortalError
from jurisync.core.filing.request import label_matches
from jurisync.core.http import IMPERSONATE, TIMEOUT, log_request, same_endpoint
from jurisync.core.jsf import a4j_submit, jsf_data, response_html  # noqa: F401 - a4j_submit: PJe modules import it here
from jurisync.core.session_pool import SessionExpired

NO_SELECTION = "org.jboss.seam.ui.NoSelectionConverter.noSelectionValue"
LOGIN_MARKERS = ('id="loginform"', "id='loginform'", "/pje/login.seam")
LOGIN_LOCATION = re.compile(r"login|/auth/realms/", re.I)  # PJe's own login.seam or the national SSO


NO_PERMISSION = re.compile(r"sem\s+permiss[ãa]o\s+para\s+acessar\s+a\s+p[áa]gina", re.I)
TOTAL = re.compile(r"(\d+)\s+resultados?\s+encontrados?", re.I)


class Redirected(RuntimeError):
    """The portal answered a page with a redirect that is not the login; ``location`` says where to."""

    def __init__(self, message, location=""):
        super().__init__(message)
        self.location = location


def refuses_access(session, config, url, location, *, timeout=TIMEOUT):
    """Whether ``location``, a redirect answered for ``url``, is the portal's own error page (same host, under its root)
    saying "Sem permissão para acessar a página." to this account. Reads that page with one GET."""
    target = urljoin(url, location or "")
    parts = urlsplit(target)
    if (parts.hostname, parts.path) != (config.host, f"{config.root}error.seam"):
        return False
    page = session.get(target, allow_redirects=False, timeout=timeout, impersonate=IMPERSONATE)
    text = BeautifulSoup(response_html(page), "html.parser").get_text(" ")
    return page.status_code == 200 and bool(NO_PERMISSION.search(text))


# -- A4J submits ---------------------------------------------------------------


# -- page state ----------------------------------------------------------------


def page_state(html, label="PJe response"):
    """(ViewState, submittable fields) of a page; a missing ViewState means no live form."""
    state, fields = jsf_data(html)
    if not state:
        raise RuntimeError(f"{label} has no current JSF ViewState")
    return state, fields


def view_state(html, label="PJe response"):
    return page_state(html, label)[0]


def latest_state(html, current):
    """The ViewState an A4J answer carries, or ``current`` when it carries none."""
    match = re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]*)"', html) or re.search(
        r'value="([^"]*)"[^>]*name="javax\.faces\.ViewState"', html
    )
    return match.group(1) if match else current


def node_text(node):
    """A node's text with its whitespace, non-breaking spaces included, collapsed to single spaces."""
    return " ".join(node.get_text(" ", strip=True).replace("\xa0", " ").split())


def form_fields(html, form_id, *, previous=None):
    """The form's submittable fields, optionally refreshing a previous snapshot from an A4J fragment."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id=form_id)
    if form is None:
        if previous is None:
            raise RuntimeError(f"PJe form {form_id} was not rendered")
        _, shown = jsf_data(html)
        fields = {**previous, **{key: value for key, value in shown.items() if key.startswith(f"{form_id}:")}}
    else:
        _, fields = jsf_data(str(form))
    area = form if form is not None else soup
    for button in area.find_all("input", attrs={"type": re.compile(r"^(button|submit|reset|image)$", re.I)}):
        fields.pop(button.get("name"), None)
    for name in list(fields):
        if name.endswith((":j_idcl", ":_link_hidden_")):
            fields.pop(name)
    fields[form_id] = form_id
    fields["autoScroll"] = ""
    return fields


def navbar_tab_request(detail_html, control):
    """The AJAX form body that opens the process page's tab ``control``, as the browser sends it."""
    fields = form_fields(detail_html, "navbar")
    state, _ = page_state(detail_html, "PJe process page")
    return {
        "AJAXREQUEST": "_viewRoot",
        **fields,
        "javax.faces.ViewState": state,
        control: control,
        "AJAX:EVENTS_COUNT": "1",
    }


def field(soup, suffix, tag="input"):
    """The single element whose generated name or id ends with ``suffix``."""
    found = [
        element
        for element in soup.find_all(tag)
        if (element.get("name") or "").endswith(suffix) or (element.get("id") or "").endswith(suffix)
    ]
    if len(found) != 1:
        raise RuntimeError(f"Expected one PJe field for {suffix}, got {len(found)}")
    return found[0]


def select_field(soup, suffix):
    selects = [select for select in soup.find_all("select") if (select.get("name") or "").endswith(suffix)]
    if len(selects) != 1:
        raise RuntimeError(f"Expected one PJe select for {suffix}, got {len(selects)}")
    return selects[0]


def _select_options(select) -> list[tuple[str, str]]:
    return [
        (node_text(option), str(option["value"]))
        for option in select.find_all("option")
        if option.get("value") not in (None, "", NO_SELECTION) and not option.has_attr("disabled")
    ]


def option_labels(select) -> list[str]:
    return [label for label, _ in _select_options(select)]


def option_index(labels: list[str], label: str) -> int:
    """Index of the unique exact or delimited match in the portal's visible labels."""
    matches = label_matches(labels, label)
    if len(matches) == 1:
        return matches[0]
    if matches:
        candidates = ", ".join(repr(labels[index]) for index in matches[:10])
        raise InputError(f"Opção {label!r} ambígua no PJe. Candidatas: {candidates}.")
    shown = ", ".join(repr(option) for option in labels[:10]) or "nenhuma"
    raise InputError(f"Opção {label!r} inexistente no PJe. Opções disponíveis: {shown}.")


def choose_option(select, label: str) -> tuple[str, str]:
    """Return the visible label and value of one exact or uniquely delimited match."""
    options = _select_options(select)
    return options[option_index([shown for shown, _ in options], label)]


def select_option(soup, suffix, label: str):
    """Return the select, the chosen value and its canonical visible label."""
    select = select_field(soup, suffix)
    shown, value = choose_option(select, label)
    return select, value, shown


# -- A4J actions ---------------------------------------------------------------


def ajax_event(element):
    """(container id, request parameters) of an element's onchange/onclick A4J submit."""
    javascript = element.get("onchange", "") or element.get("onclick", "")
    control = re.search(r"'similarityGroupingId':'([^']+)'", javascript)
    if not control:
        raise RuntimeError("PJe did not render the selection's Ajax action")
    container = re.search(r"'containerId':'([^']+)'", javascript)
    parameters = re.search(r"'parameters':\{([^}]*)\}", javascript)
    values = dict(re.findall(r"'([^']+)':'([^']*)'", parameters.group(1))) if parameters else {}
    values.setdefault(control.group(1), control.group(1))
    return container.group(1) if container else "_viewRoot", values


def ajax_ids(element, form_id="fPP"):
    """Component ids an element's JSF/A4J handlers submit (used to discover controls)."""
    javascript = " ".join(element.get(name, "") for name in ("onclick", "onchange", "onsubmit"))
    prefix = re.escape(form_id)
    ids = re.findall(
        rf"(?:similarityGroupingId|ajaxSingle|control|id)['\"]?\s*[:=]\s*['\"]({prefix}:[^'\"]+)", javascript
    )
    ids += re.findall(rf"A4J\.AJAX\.Submit\(\s*['\"]{prefix}['\"]\s*,.*?['\"]({prefix}:[^'\"]+)['\"]", javascript)
    for invocation in re.findall(r"jsfcljs\([^,]+,\s*\{([^}]*)\}", javascript, re.I):
        action = re.search(rf"['\"]({prefix}:[^'\"]+)['\"]\s*:\s*['\"]\1['\"]", invocation)
        if action:
            ids.append(action.group(1))
    return list(dict.fromkeys(ids))


# -- requests ------------------------------------------------------------------


def check_page(response, expected_url, label, *, require_state=False):
    """Fail unless the portal answered 200 on the expected page with a live session.

    A session sent back to the login page raises ``SessionExpired``, which the session pool answers with one new login.
    """
    location = (getattr(response, "headers", {}) or {}).get("Location", "")
    if 300 <= response.status_code < 400 or location:
        if LOGIN_LOCATION.search(location):
            raise SessionExpired(f"{label} redirected to the login page; the session expired")
        if urlsplit(location).path.endswith("/errorUnexpected.seam"):
            # TJMG (30/11/2026): one account's Acervo, pauta and process search all went there while its panel read
            # fine and another account opened them. A new login would not change it.
            raise PortalError(
                f"{label} answered the portal's 'Erro inesperado' page (errorUnexpected.seam): a portal error for this "
                "page and account, not an expired session",
                next_step="não repita agora nem refaça o login; avise o usuário que o portal recusou esta tela para "
                "esta conta e tente mais tarde.",
            )
        raise Redirected(f"{label} redirected; session may have expired", location)
    if not same_endpoint(getattr(response, "url", expected_url) or expected_url, expected_url):
        raise RuntimeError(f"{label} returned an unexpected URL")
    body = response_html(response)
    if any(marker in body.lower() for marker in LOGIN_MARKERS):
        raise SessionExpired(f"{label} indicates an expired session")
    if response.status_code != 200:
        raise RuntimeError(f"{label} returned HTTP {response.status_code}")
    if require_state and "javax.faces.ViewState" not in body:
        raise RuntimeError(f"{label} lacks JSF ViewState; session may have expired")
    return response


def get(session, url, *, label, referer=None, timeout=TIMEOUT):
    response = session.get(
        url,
        headers={"Referer": referer} if referer else {},
        impersonate=IMPERSONATE,
        allow_redirects=False,
        timeout=timeout,
    )
    log_request("GET", url, response.status_code)
    return check_page(response, url, label)


def post(session, url, data, *, label, require_state=False, timeout=TIMEOUT):
    """Form POST back to the same page, as the browser's A4J submit does."""
    response = session.post(
        url,
        data=urlencode(data),
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", "Referer": url},
        impersonate=IMPERSONATE,
        allow_redirects=False,
        timeout=timeout,
    )
    log_request("POST", url, response.status_code)
    return check_page(response, url, label, require_state=require_state)
