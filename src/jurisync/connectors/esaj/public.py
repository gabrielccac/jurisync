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
    "code_expired": "o código por e-mail expirou. Repita a leitura para iniciar outro login e receber um novo código",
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


def access(reason, detail="", *, emails=(), owned=True):
    """The ``acesso`` block of a public read: why it was public (``motivo``, a login reason code) and what it leaves out."""
    why = WHY.get(reason) or f"o login falhou ({reason})" + (f": {detail}" if detail else "")
    if reason == "code_required":
        if owned:
            where = ", ".join(emails) if emails else "o e-mail da conta"
            why = (
                f"o portal aguarda o código de 6 dígitos enviado para {where}. "
                "Envie-o com esaj_verify_login_code e repita a leitura"
            )
        else:
            why = "o portal aguarda o código. Peça ao usuário que iniciou o login para confirmá-lo"
    elif reason == "otp_refused":
        why = f"o código recebido por e-mail foi recusado. {detail}".rstrip(".")
    return {
        "modo": "consulta_publica",
        "motivo": reason,
        "aviso": f"Leitura pela consulta pública do portal, sem login: {why}.",
        "foraDoAlcance": list(LEFT_OUT),
        **({"destinatarios": list(emails)} if emails else {}),
    }


def ciencia_block():
    return ciencia.report(ciencia.NONE, CIENCIA)
