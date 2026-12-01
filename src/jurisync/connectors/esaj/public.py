"""Reads through the e-SAJ's public consultation, for an office with no login on the court (or whose login failed).

The consultation pages (``cpopg``, ``cposg``, ``cposgcr``) open without an account: a process' cover, parties and
lawyers, every movement, petições diversas, incidents and audiências, and the searches by party, document, lawyer or
OAB. Nothing else does: the digital folder asks the process password or a login (``#liberarAutoPorSenha``), the panel,
mailbox and intimações send to the CAS login, and a process under seal shows only the password dialog. A public read
opens no intimação and no document, so it registers no ciência. Seen live on TJSP and TJAL on 2026-12-01; TJMS serves
the same pages behind the reCAPTCHA the consultation path already answers (``search.consultation_search``).

Each read gets its own session, closed after it: there is no login to keep, and nothing of one office's read is shared.
A read that needs the browser bridge (``search.bridge_search``/``bridge_page``) gets a Chrome of its own on a temporary
profile too (``BrowserBridge(isolated=True)``), never the operator's, which may be logged in on the court.
"""

import contextvars

from curl_cffi import requests

from jurisync.core import ciencia

LEFT_OUT = (
    "autos e documentos (pasta digital)",
    "intimações e prazos do painel do advogado",
    "caixa postal e petições",
    "processos em segredo de justiça",
)
WHY = {
    "login_missing": "o escritório não tem login neste e-SAJ",
}
CIENCIA = (
    "Leitura pela consulta pública, sem login: não abre intimação nem documento e não registra ciência. Os prazos do "
    "painel do advogado não foram conferidos."
)
# Appended to the login error of a tool that needs the login.
WITHOUT_LOGIN = (
    "Sem login, esaj_get_process e esaj_search_processes leem a consulta pública (sem autos, documentos, intimações "
    "nem processos em segredo de justiça)."
)


# Set while a public read runs, so the browser bridge it may need is an isolated one.
_ANONYMOUS = contextvars.ContextVar("esaj_public_read", default=False)


def active():
    """Whether the current call is a public read (``run``)."""
    return _ANONYMOUS.get()


def run(read):
    """``read(session)`` on a fresh session without login."""
    session = requests.Session()
    token = _ANONYMOUS.set(True)
    try:
        return read(session)
    finally:
        _ANONYMOUS.reset(token)
        session.close()


def access(reason, detail=""):
    """The ``acesso`` block of a public read: why it was public (``motivo``, a login reason code) and what it leaves out."""
    why = WHY.get(reason) or f"o login falhou ({reason})" + (f": {detail}" if detail else "")
    return {
        "modo": "consulta_publica",
        "motivo": reason,
        "aviso": f"Leitura pela consulta pública do portal, sem login: {why}.",
        "foraDoAlcance": list(LEFT_OUT),
    }


def ciencia_block():
    return ciencia.report(ciencia.NONE, CIENCIA)


# Keys of a public answer that are its envelope, never cut.
ENVELOPE_KEYS = ("success", "portal", "acesso", "ciencia", "notice", "truncated")


def fit(answer, budget=None):
    """``answer`` within ``budget`` characters of JSON (``responses.BUDGET``): a text longer than
    ``account.FIELD_LIMIT`` is cut, then the largest lists lose their last items until it fits. ``truncated`` sums up
    what was left out in counts only (``textFields``; each top-level list cut as ``{shown, total}``; ``nestedItems``,
    the items left out of lists inside others), so its size does not grow with what was cut."""
    from jurisync.connectors.esaj.account import FIELD_LIMIT
    from jurisync.core.responses import BUDGET, compact

    budget = budget or BUDGET
    if len(compact(answer)) <= budget:
        return answer
    summary = {"textFields": 0}

    def short(value):
        if isinstance(value, str) and len(value) > FIELD_LIMIT:
            summary["textFields"] += 1
            return value[:FIELD_LIMIT]
        if isinstance(value, dict):
            return {key: short(item) for key, item in value.items()}
        if isinstance(value, list):
            return [short(item) for item in value]
        return value

    result = {key: value if key in ENVELOPE_KEYS else short(value) for key, value in answer.items()}
    totals = {key: len(value) for key, value in result.items() if key not in ENVELOPE_KEYS and isinstance(value, list)}
    nested = 0
    room = budget - 400  # the summary itself, with room to spare

    def lists(value, top):
        """``(list, top-level key or None)`` of every list in ``value``, outside the envelope."""
        if isinstance(value, dict):
            for key, item in value.items():
                if top and key in ENVELOPE_KEYS:
                    continue
                if isinstance(item, list):
                    yield item, key if top else None
                yield from lists(item, False)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, list):
                    yield item, None
                yield from lists(item, False)

    excess = len(compact(result)) - room
    while excess > 0:
        candidates = [(len(compact(items)), id(items), items, key) for items, key in lists(result, True) if items]
        if not candidates:
            break
        _size, _id, largest, key = max(candidates, key=lambda candidate: candidate[0])
        while largest and excess > 0:
            excess -= len(compact(largest.pop())) + (1 if largest else 0)
            if key is None:
                nested += 1
        excess = len(compact(result)) - room
    for key, total in totals.items():
        if len(result[key]) < total:
            summary[key] = {"shown": len(result[key]), "total": total}
    if nested:
        summary["nestedItems"] = nested
    if not summary["textFields"]:
        del summary["textFields"]
    if summary:
        result["truncated"] = summary
    return result
