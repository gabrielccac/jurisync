"""One error model for every tool: a stable code, the next step, whether repeating helps and who resolves it.

Connectors raise these classes (or the login errors of ``session_pool``, which map onto the same model) and
``core.mcp.tool_errors`` renders any anticipated failure in one format, which reaches the agent as ``isError``::

    [otp_refused] PJe: the portal refused the authenticator code
    Próximo passo: não repita agora; o código do autenticador foi recusado: confira a conta escolhida no QR ...
    retryable=false · quem resolve: usuário · ref=c-7f3a9e

Anything ``describe`` does not recognize is a bug: its text stays in the server log and the agent gets the generic
``[unexpected]`` error with the same ref.
"""

import logging
import re
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict, Unpack

from jurisync.core import calls, credentials
from jurisync.core.session_pool import EXPLANATIONS, LoginFailed, SessionBusy, SessionExpired

AGENT, USER, OPERATOR = "agent", "user", "operator"
# Whoever configures the office's logins and grants: the user locally (.env, jurisync-setup), support when hosted.
SETUP = "setup"
ACTORS = {AGENT: "agente", USER: "usuário", OPERATOR: "suporte"}


def hosted() -> bool:
    """True inside a hosted office's call, where the operator, not the user, holds the configuration."""
    return bool(credentials.tenant())


def resolve_actor(actor: str) -> str:
    if actor == SETUP:
        return OPERATOR if hosted() else USER
    return actor


def setup_step(setting: str = "") -> str:
    """The next step for something only the office's configuration can fix."""
    if hosted():
        return "não repita; peça ao usuário para acionar o suporte do Jurisync, que configura o escritório no servidor."
    what = setting or "o que falta"
    return f"não repita; peça ao usuário para configurar {what} no .env do escritório ou com jurisync-setup."


def with_setting(message: str, setting: str) -> str:
    """The message naming the setting that fixes it, in both modes: the operator sets the same name in the vault."""
    return f"{message} ({setting})" if setting and setting not in message else message


class _ErrorOptions(TypedDict, total=False):
    code: str | None
    next_step: str | None
    retryable: bool | None
    actor: str | None


class JurisyncError(Exception):
    """An anticipated failure. Subclasses set the defaults; any of them can be overridden per raise."""

    code = "request_failed"
    retryable = False
    actor = AGENT
    next_step = "leia a mensagem; não repita a mesma chamada sem mudar algo."

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        next_step: str | None = None,
        retryable: bool | None = None,
        actor: str | None = None,
    ) -> None:
        super().__init__(message)
        for name, value in (("code", code), ("next_step", next_step), ("retryable", retryable), ("actor", actor)):
            if value is not None:
                setattr(self, name, value)


class InputError(JurisyncError, ValueError):
    """The arguments cannot work: the agent fixes them and calls again."""

    code = "invalid_input"
    next_step = "corrija os argumentos conforme a mensagem e chame de novo."


class NotFound(JurisyncError, LookupError):
    code = "not_found"
    next_step = "confira o número ou o id; use a tool de listagem do mesmo sistema para achar o certo."


class PortalError(JurisyncError, RuntimeError):
    """The portal answered, but refused the request or with something the connector cannot read."""

    code = "portal_error"
    next_step = "não repita a mesma chamada; relate a mensagem ao usuário."


class NotSupported(JurisyncError, NotImplementedError):
    """A portal or operation the connector does not cover yet."""

    code = "not_supported"
    next_step = "não repita; este portal ou operação ainda não é atendido pelo conector. Avise o usuário."


class PortalUnavailable(JurisyncError, RuntimeError):
    code = "portal_unavailable"
    retryable = True
    next_step = "tente de novo em alguns minutos; se continuar, avise o usuário que o portal está fora do ar."


class NotConfigured(JurisyncError, RuntimeError):
    """The office lacks a setting (login, certificate, key). ``setting`` names it for the local next step."""

    code = "not_configured"
    actor = SETUP

    def __init__(self, message: str = "", *, setting: str = "", **options: Unpack[_ErrorOptions]) -> None:
        options.setdefault("next_step", setup_step(setting))
        super().__init__(with_setting(message, setting), **options)


class NotEnabled(JurisyncError, PermissionError):
    """Something this install cannot do where it runs (an A3 login on the hosted server); only support changes it."""

    code = "not_enabled"
    actor = OPERATOR
    next_step = "não repita; peça ao usuário para acionar o suporte do Jurisync, que habilita isto."


class WritesDisabled(JurisyncError, PermissionError):
    """A write the office has not enabled. ``setting`` is the grant variable."""

    code = "writes_disabled"
    actor = SETUP

    def __init__(self, message: str = "", *, setting: str = "", **options: Unpack[_ErrorOptions]) -> None:
        if "next_step" not in options:
            options["next_step"] = "não repita; a escrita não está liberada para este escritório. " + setup_step(
                setting
            ).removeprefix("não repita; ")
        super().__init__(with_setting(message, setting), **options)


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    next_step: str
    retryable: bool
    actor: str


# Login reasons: who acts and whether a new attempt can pass. The next step is the operator's EXPLANATIONS line.
LOGIN = {
    "credentials_refused": (SETUP, False),
    "password_expired": (USER, False),
    "otp_refused": (SETUP, False),
    "certificate_refused": (SETUP, False),
    "not_registered": (USER, False),
    "blocked": (USER, False),
    "captcha": (AGENT, True),
    "code_required": (USER, True),
    "code_expired": (AGENT, True),
    "portal_unavailable": (AGENT, True),
    "login_missing": (SETUP, False),
    "unexpected": (OPERATOR, False),
}

NETWORK = (TimeoutError, ConnectionError, urllib.error.URLError)

# What resolves each refusal of the credentials, said after the reason. No refusal waits for a time: the next call
# tries again, and a fix made in the stored credentials counts on that call.
RESOLVES = {
    "credentials_refused": "Um usuário ou senha corrigido no cadastro do escritório vale já na próxima chamada",
    "otp_refused": (
        "O login já respondeu com o código da janela atual e com o da seguinte: confira também o relógio do servidor. "
        "Um autenticador corrigido no cadastro do escritório vale já na próxima chamada"
    ),
    "password_expired": "Depois da troca no portal, a senha nova no cadastro do escritório vale já na próxima chamada",
    "certificate_refused": "Um certificado ou PIN corrigido no cadastro do escritório vale já na próxima chamada",
    "not_registered": "Feito o cadastro no tribunal, a próxima chamada entra sozinha, sem avisar o suporte",
    "blocked": "Feito o desbloqueio no tribunal, a próxima chamada entra sozinha, sem avisar o suporte",
}
# The credentials spent the budget of wrong answers (``LoginFailed.suspended``): what was refused ("{where}": this
# portal, or the SSO account it shares with others), and what lets the server try again.
PORTAL_ACCOUNT = "este portal"
SHARED_ACCOUNT = "esta conta do SSO nacional do PDPJ, a mesma nos outros PJe que entram por ele,"
SUSPENDED = {
    "credentials_refused": (
        "a senha guardada para {where} foi recusada",
        "ela",
        "Atualizar o usuário ou a senha no cadastro do escritório libera na hora",
    ),
    "otp_refused": (
        "o código do autenticador guardado para {where} foi recusado",
        "ele",
        (
            "O login já respondeu com o código da janela atual e com o da seguinte: confira também o relógio do "
            "servidor. Atualizar o autenticador no cadastro do escritório libera na hora"
        ),
    ),
}
# A fix made outside the stored credentials (the server's clock, the court) does not lift a suspension by itself: a new
# login test does.
TEST_ENDS_IT = (
    "Corrigido fora do cadastro (relógio, portal, tribunal), o suporte libera na hora com um novo teste do login"
)


def times(count: int) -> str:
    return "1 vez" if count == 1 else f"{count} vezes"


def login_step(
    reason: str,
    retryable: bool,
    suspended: bool = False,
    refusals: int = 0,
    *,
    otp_via_email: bool = False,
    shared_account: bool = False,
) -> str:
    """The next step of a failed login: why, and what resolves it. ``suspended`` (the credentials spent the portal's
    budget of wrong answers) says that the server stopped sending them, how many times they were refused and what lets
    it try again; nothing ever says to wait for a time."""
    explained = EXPLANATIONS[reason]
    if reason == "code_expired":
        return explained + "."
    if reason == "otp_refused" and otp_via_email:
        if not suspended:
            return "confira o código no e-mail mais recente do e-SAJ e envie-o com esaj_verify_login_code."
        return (
            f"o código enviado por e-mail foi recusado {times(max(refusals, 1))} e novas tentativas de login neste "
            "portal foram suspensas para o tribunal não travar a conta. "
            "O suporte libera na hora com um novo teste do login."
        )
    if suspended and reason in SUSPENDED:
        refused, it, frees = SUSPENDED[reason]
        refused = refused.format(where=SHARED_ACCOUNT if shared_account else PORTAL_ACCOUNT)
        if shared_account:  # the count is the account's, made of every portal's wrong answers
            refused += f", e a conta já soma {max(refusals, 1)} respostas erradas;"
        else:
            refused += f" {times(max(refusals, 1))} e"
        return (
            f"{refused} novas tentativas com {it} foram suspensas para o tribunal não travar a conta; {explained}. "
            f"{frees}. {TEST_ENDS_IT}."
        )
    step = ("tente de novo em alguns minutos; " if retryable else "não repita agora; ") + explained + "."
    resolves = RESOLVES.get(reason)
    return f"{step} {resolves}." if resolves else step


def _network_errors():
    """Network failures of the HTTP and browser libraries, looked up only once loaded (nothing raised them before)."""
    import sys

    found = list(NETWORK)
    for module, name in (
        ("curl_cffi.requests.exceptions", "RequestException"),
        ("selenium.common.exceptions", "WebDriverException"),
    ):
        loaded = sys.modules.get(module)
        if loaded is not None:
            found.append(getattr(loaded, name))
    return tuple(found)


def describe(error: BaseException, *, otp_via_email: bool = False) -> Problem | None:
    """The ``Problem`` of an anticipated failure, or None for a bug (which must not reach the agent as text)."""
    text = str(error)
    if isinstance(error, JurisyncError):
        return Problem(error.code, text, error.next_step, error.retryable, resolve_actor(error.actor))
    if isinstance(error, LoginFailed):
        reason = error.reason if error.reason in LOGIN else "unexpected"
        actor, retryable = LOGIN[reason]
        if reason == "otp_refused" and otp_via_email:
            actor, retryable = USER, not error.suspended
        step = login_step(
            reason,
            retryable,
            error.suspended,
            error.refusals,
            otp_via_email=otp_via_email,
            shared_account=error.shared_account,
        )
        if actor == SETUP and hosted():
            step = step.replace("confira", "peça ao suporte para conferir", 1)
        if reason == "login_missing" and (note := credentials.ignored_note()):
            step += f" Atenção: {note}."
        return Problem(reason, text, step, retryable, resolve_actor(actor))
    if isinstance(error, SessionBusy):
        return Problem(
            "busy", text, "outra chamada do escritório usa este portal; tente de novo em um minuto.", True, AGENT
        )
    if isinstance(error, (SessionExpired, *_network_errors())):
        return Problem("portal_unavailable", text, PortalUnavailable.next_step, True, AGENT)
    if isinstance(error, PermissionError):
        return Problem("refused", text, "não repita; esta operação não é permitida por este conector.", False, AGENT)
    if isinstance(error, OSError):
        return Problem("local_error", text, setup_step(), False, resolve_actor(SETUP))
    if isinstance(error, ValueError):
        return Problem(
            "invalid_request", text, "confira os argumentos e a mensagem; só repita mudando algo.", False, AGENT
        )
    if isinstance(error, RuntimeError) and not isinstance(error, (NotImplementedError, RecursionError)):
        return Problem(PortalError.code, text, PortalError.next_step, False, AGENT)
    return None


def render(label: str, problem: Problem, clean: Callable[[str], str]) -> str:
    """The agent's text: code and message, the next step, then retry, actor and the call's ref."""
    message = clean(problem.message) or "sem detalhes"
    step = clean(problem.next_step) or "tente novamente."
    meta = f"retryable={'true' if problem.retryable else 'false'} · quem resolve: {ACTORS.get(problem.actor, problem.actor)}"
    if calls.current():
        meta += f" · ref={calls.current()}"
    return f"[{problem.code}] {label}: {message}\nPróximo passo: {step}\n{meta}"


def code_of(text: str | None) -> str:
    """The code a rendered error starts with (``[portal_unavailable] ...``, also after the SDK prefix
    "Error executing tool x: "), or "" for any other text."""
    found = re.match(r"(?:Error executing tool \S+: )?\[([a-z0-9_]+)\]", text or "")
    return found.group(1) if found else ""


UNEXPECTED = Problem(
    "unexpected",
    "falha inesperada no servidor",
    "não repita; informe ao usuário o ref abaixo para o suporte localizar o erro no log.",
    False,
    OPERATOR,
)

log = logging.getLogger(__name__)


def summary(error: BaseException) -> str:
    """One line for a failure a batch records and moves past: ``[code] message`` (sanitized, as a tool error) when
    anticipated. A bug becomes ``[unexpected]`` with a ref, the call's or a new one outside a call (a script); its text and
    trace go only to the log, under the same ref."""
    from jurisync.core.mcp import sanitize_diagnostics

    problem = describe(error)
    if problem is not None:
        return f"[{problem.code}] {sanitize_diagnostics(problem.message) or 'sem detalhes'}"
    ref = calls.current() or calls.new_id()
    log.error("unexpected failure in a batch item (ref=%s)", ref, exc_info=error)
    return f"[{UNEXPECTED.code}] {UNEXPECTED.message} (ref={ref})"
