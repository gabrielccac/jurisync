"""Smoke test of the real logins: one login per configured portal and service, a check that the session is logged
in, then the session closed. Nothing else is read, nothing is written and no ciência is given; with ``--read``, each
portal that logged in also answers a few tools that only read, on the same session (``install.smoke_read``).

    jurisync-smoke victor                      # every portal and service customers/victor configures
    jurisync-smoke                             # without a customer: the shared ~/.config/jurisync/.env
    jurisync-smoke victor --only trf1-1g,trf1-2g --save before.json
    jurisync-smoke victor --services           # ADVBOX and Juridiq too
    jurisync-smoke victor --read --only trf5-1g  # after the login, counters, lists and one process cover
    jurisync-smoke --compare before.json after.json

ADVBOX and Juridiq are left out unless asked for (``--services`` or by name in ``--only``): a new ADVBOX login can
make ADVBOX e-mail the lawyer a device code, and that run then stops, because only the lawyer can answer it. Their
login always starts from an empty session file in a temporary folder: a saved session or token never counts as ok, and
the file a running server uses is neither read nor overwritten.

Each portal gets one attempt. A refused password, authenticator code or certificate is never sent again in the same
run: the same one usually serves other portals, and a few refusals lock the account, so the portals that log in with
that same credential are left untried (``credential_ids``) and the others go on. A tribunal that has no registration
for the lawyer, a portal that is down and a login that waits for a person stop nothing else; an unsolved CAPTCHA
leaves out only the other portals of the same host. An A3 refused by the token (a wrong PIN, a cancelled authorisation
in the cloud A3's app) leaves out the other A3 logins: a few wrong PINs lock the token. A cloud A3 is authorised once
and that session serves every login of the run (``core.a3.held_token``). When nothing tells which credential a
refused login used, the rest of the run is not tried.

A login waits for a new authenticator window (of its account's own period) only when its account already made a code
in the current one, because a portal refuses a code already used; logins without a code, or with another account's,
go straight on, and the order interleaves the accounts so they rarely wait. With a customer, the portals its ``portals.toml`` declares and that have no credentials are listed as "credencial faltando", never
tried. The run ends with a summary by category. Results carry codes and times, never values.
"""

import argparse
import fnmatch
import hashlib
import importlib
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from jurisync import customers, portals, registry
from jurisync.core import certificate, credentials
from jurisync.core.a3 import PinError
from jurisync.core.session_pool import EXPLANATIONS, REASONS, REFUSALS, login_reason
from jurisync.install import smoke_read

log = logging.getLogger(__name__)

TOTP_PERIOD = 30
WAITS = 3  # waits for a new authenticator window before a target is skipped (a clock that keeps moving back)
# What a refusal burns: the kind of credential (``credential_ids``) that is not sent to another portal in this run.
# "not_registered" burns nothing: the tribunal lacks the lawyer's registration, the credential itself was accepted.
# "password_expired" burns nothing either: the portal accepted the password and only asks for a new one, so trying it
# elsewhere is no refused attempt and cannot lock the account; the run goes on (tjrj-eproc, 02/12/2026).
BURNS = {
    "credentials_refused": "account",
    "blocked": "account",
    "otp_refused": "otp",
    "certificate_refused": "certificate",
    "captcha": "host",
}
if set(BURNS) - {"captcha"} != set(REFUSALS) - {"not_registered", "password_expired"}:
    raise RuntimeError("Smoke credential policies must cover all login refusals (check BURNS against REFUSALS)")
# The summary's categories, in the order shown, and the reasons each one gathers.
CATEGORIES = {
    "ok": (),
    "credencial faltando": ("login_missing",),
    "credencial recusada": ("credentials_refused", "certificate_refused", "blocked"),
    "senha expirada": ("password_expired",),
    "TOTP recusado": ("otp_refused",),
    "sem cadastro": ("not_registered",),
    "CAPTCHA sem chave": ("captcha",),
    "portal fora do ar": ("portal_unavailable",),
    "requer humano": ("code_required",),
    "falha inesperada": ("unexpected",),
    "não testado": (),
}
SALT = secrets.token_bytes(16)  # fingerprints of this process only: they compare credentials and are never shown
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
DOCUMENT = re.compile(r"(?<!\d)(?:\d{11}|\d{14}|\d{3}\.\d{3}\.\d{3}-\d{2}|\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2})(?!\d)")
# Variables whose value identifies or unlocks an account: never shown, even inside a portal's error message.
SECRET_NAMES = (
    "*_PASSWORD", "*_SENHA", "*_PIN", "*_2FA_*", "*_TOTP*", "*_SECRET", "*_TOKEN", "*_KEY", "*_EMAIL", "*_USERNAME",
    "*_LOGIN", "*_CPF", "*_DEVICE_ID",
)  # fmt: skip
VARIABLE = re.compile(r"[A-Z][A-Z0-9_]*(?:\|[A-Z][A-Z0-9_]*)*")  # a variable name, or alternatives: never a value
SESSION_FILES = {"advbox": "ADVBOX_SESSION_FILE", "juridiq": "JURIDIQ_SESSION_FILE"}


@dataclass(frozen=True)
class Target:
    system: str
    key: str
    method: str
    shares: tuple[str, ...] = field(default=(), repr=False)  # credential_ids: what this login has in common with others
    period: int = field(default=TOTP_PERIOD, repr=False)  # seconds of its authenticator window, when it sends a code


@dataclass(frozen=True)
class Result:
    target: str
    method: str
    status: str  # ok, falha, nao_testado
    reason: str = ""
    seconds: float = 0.0
    detail: str = ""
    category: str = ""  # one of CATEGORIES
    reads: tuple = ()  # with --read, the smoke_read.Read of each step after an ok login
    missing: tuple = ()  # the variables (names) still to set, for "credencial faltando"


def fingerprint(kind, *values):
    """``kind:<digest>`` of the values a login sends, or None when the first one is not set. Never the values."""
    if not values or not values[0]:
        return None
    hashed = hashlib.sha256(SALT)
    for value in values:
        hashed.update(len(str(value)).to_bytes(4, "big") + str(value).encode("utf-8"))
    return f"{kind}:{hashed.hexdigest()[:16]}"


def credential_ids(system, key, method):
    """What this login shares with other logins, as fingerprints: the account (user and password), the authenticator
    account, the certificate, and the portal's host. Two targets with an id in common send the same credential."""
    connector = registry.CONNECTORS[system]
    if connector.login:
        return tuple(filter(None, [fingerprint("account", *(credentials.env(name) for name in connector.login))]))
    portal = portals.get(key)
    ids: list[str | None] = [f"host:{portal.host}"]
    if method == "a3_totp":
        ids.append("certificate:a3")  # one token in the machine
    elif method.startswith("certificate"):
        ids.append(fingerprint("certificate", credentials.env(certificate.credential_names(portal.env_prefix)[0])))
    else:
        ids.append(fingerprint("account", *account_pair(system, portal)))
    if asks_code(portal, method):
        ids.append(otp_id(portal))
    return tuple(filter(None, ids))


# Systems whose certificate logins (any ``certificate_*`` method, including ``certificate_mtls``, ``certificate_a3``
# and Eproc's ``certificate_challenge``) may still ask for a TOTP code when an authenticator is configured for the
# portal. Projudi's TJGO uses mutual TLS without TOTP, and TJPR/TJRR already use ``password_totp``.
CODE_AFTER_CERTIFICATE_SYSTEMS = frozenset({"eproc", "pje"})


def asks_code(portal, method):
    """Whether this login may send an authenticator code: a ``*_totp`` method (including JPe's PDPJ/SSO route and
    Projudi TJPR/TJRR), or a certificate login on a system that may ask a code after the certificate when an
    authenticator account is configured (``<PREFIX>_2FA_DATA`` or ``_2FA_QR``). Methods that never send a TOTP code
    (such as JPe's own login with ``AUTH=jpe``, plain ``password``, or Projudi TJGO's mTLS) return False."""
    if method.endswith("_totp"):
        return True
    if portal.system in CODE_AFTER_CERTIFICATE_SYSTEMS and method.startswith("certificate"):
        return bool(portal.env("2FA_DATA") or portal.env("2FA_QR"))
    return False


def account_pair(system, portal):
    """The user and password the login sends: for the JPe, the pair of the route its connector selects
    (``AUTH=pdpj`` sends USERNAME/PASSWORD even with its own LOGIN also set); elsewhere LOGIN/LOGIN_PASSWORD, else
    USERNAME/PASSWORD."""
    if system == "jpe":
        from jurisync.connectors.jpe.client import MissingCredentials, login_pair

        try:
            return login_pair(portal)
        except MissingCredentials:
            return None, None
    if portal.env("LOGIN"):
        return portal.env("LOGIN"), portal.env("LOGIN_PASSWORD")
    return portal.env("USERNAME"), portal.env("PASSWORD")


def otp_account(portal):
    """The authenticator account the export selects for the portal; None when it is not set or cannot be read here
    (the login will say what is wrong with it)."""
    from jurisync.core.totp import configured_account, key_of

    try:
        account = configured_account(portal, None)
        if account and account.get("secret"):
            key_of(account)  # a secret that is not Base32 is the login's error too
            return account
    except Exception as error:  # noqa: BLE001 - fall back to a fingerprint of the export and let login report errors
        log.debug("Could not read the authenticator account: %s", type(error).__name__)
    return None


def otp_id(portal):
    """The authenticator account the portal's code comes from: the key, algorithm, digits and period of the account
    the export selects for it, however the secret is written; when the export cannot be read here, the export itself
    with the profile choice."""
    from jurisync.core.totp import key_of

    account = otp_account(portal)
    if account:
        return fingerprint("otp", *key_of(account))
    return fingerprint(
        "otp",
        portal.env("2FA_DATA") or portal.env("2FA_QR"),
        portal.env("OTP_PROFILE_INDEX"),
        portal.env("OTP_PROFILE_MATCH"),
    )


def method_of(system, key):
    """The login method this install uses for the portal, as its connector decides it."""
    if system == "pje":
        from jurisync.connectors.pje.auth.sessions import auth_method

        return auth_method(key)
    if system == "eproc":
        from jurisync.connectors.eproc.client import auth_method

        return auth_method(key)
    if system == "jpe":
        from jurisync.connectors.jpe.client import MissingCredentials, auth_method

        try:
            return auth_method(key)  # AUTH decides before a declared method, as the login does
        except MissingCredentials:
            pass
    portal = portals.get(key)
    return customers.declared_method(portal) or portal.auth


def targets(only=(), services=False):
    """Every portal whose login is configured, in registry order; then, with ``services`` or named in ``only``, every
    service whose account is."""
    found = []
    for connector in registry.CONNECTORS.values():
        if connector.login:
            if (services or connector.name in only) and all(credentials.env(name) for name in connector.login):
                found.append((connector.name, connector.name, "password"))
            continue
        module = importlib.import_module(connector.module)
        if getattr(module, "sessions", None) is None or not hasattr(module, "configured_portals"):
            continue
        found += [(connector.name, key, method_of(connector.name, key)) for key in module.configured_portals()]
    return [
        Target(system, key, method, credential_ids(system, key, method), period_of(system, key, method))
        for system, key, method in found
        if not only or key in only
    ]


def period_of(system, key, method):
    """The seconds of the authenticator window this login's code belongs to (the account's own period)."""
    if registry.CONNECTORS[system].login or not asks_code(portals.get(key), method):
        return TOTP_PERIOD
    account = otp_account(portals.get(key))
    return int(account.get("period") or TOTP_PERIOD) if account else TOTP_PERIOD


def missing(customer, found, only=()):
    """A result for each portal the customer's ``portals.toml`` declares that has no login configured (not in
    ``found``): the variables still to set, by name. Such a portal is never tried."""
    if not customer:
        return []
    ready = {target.key for target in found}
    results = []
    for key, setup in customers.load_setup(customer).items():
        if key in ready or (only and key not in only):
            continue
        names = ", ".join(setup.missing())
        detail = f"falta {names}" if names else "as variáveis declaradas existem, mas o conector não vê o login"
        lacking = {variable.strip() for group in setup.missing() for variable in group.split("|")}
        if lacking & set(credentials.ignored_shared[1]):
            detail += f"; estão no .env compartilhado, ignorado: jurisync-setup mover-credenciais {customer}"
        results.append(
            Result(
                key, setup.method, "nao_testado", "login_missing", 0.0, detail, "credencial faltando",
                missing=tuple(setup.missing()),
            )
        )  # fmt: skip
    return results


def category(reason, human=False):
    """The summary category of a failed login."""
    if human:
        return "requer humano"
    return next((name for name, reasons in CATEGORIES.items() if reason in reasons), "falha inesperada")


@contextmanager
def scratch_session_file(system):
    """The service's session file pointed at an empty temporary folder for the block, then restored."""
    name = SESSION_FILES[system]
    saved = os.environ.get(name)
    with tempfile.TemporaryDirectory(prefix="jurisync-smoke-") as folder:
        path = Path(folder) / f"{system}-session.json"
        os.environ[name] = str(path)
        try:
            yield path
        finally:
            if saved is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = saved


def login_service(target):
    """A new ADVBOX or Juridiq login from an empty session file: ok only when the login wrote a new session."""
    with scratch_session_file(target.system) as path:
        if target.system == "advbox":
            from jurisync.connectors.advbox.client import AdvboxClient

            client = AdvboxClient()
            try:
                client.ensure_session()
            finally:
                client.close()
        else:
            from jurisync.connectors.juridiq.api import JuridiqApi

            JuridiqApi().token(force_refresh=True)
        if not path.is_file():
            raise RuntimeError(f"{target.system}: no new session was written, so no login was proven")


def login(target, read=False):
    """One fresh login, the liveness check of its connector, then the session closed. Raises on failure. With
    ``read``, the reads of ``smoke_read`` on that session before it closes, returned (their failures are not the
    login's)."""
    if target.system in SESSION_FILES:
        login_service(target)
        return ()
    fresh = None
    if target.system == "pje":
        from jurisync.connectors.pje.process import authenticate

        def pje_fresh(key):
            return authenticate(key)[0]  # the saved session would prove nothing about the login

        fresh = pje_fresh
    pool = registry.get(target.system).pool()
    if pool is None:  # targets() lists only portals of a connector with a pool, and services go above
        raise RuntimeError(f"{target.system}: no session pool to log in with")
    if not read or target.system not in smoke_read.PLANS:
        pool.verify(target.key, fresh)
        return ()
    built = smoke_read.server(target.system)
    with pool.kept(target.key, fresh):
        return tuple(smoke_read.read(built, target))


def read_login(target):
    return login(target, read=True)


def otp_accounts(target):
    """The authenticator accounts whose code this login sends: its ``otp:`` ids, one unknown account when the login
    asks a code but which account gives it is not known, none when it asks no code."""
    ids = tuple(item for item in target.shares if item.startswith("otp:"))
    return ids or (("otp:?",) if target.method.endswith("_totp") else ())


def spread(found):
    """``found`` reordered so two logins of the same authenticator account (the logins without a code count as one
    more account) are never next to each other when another order allows it: each step takes, among the accounts
    other than the previous one, the one with most logins left. Ties and each account's own logins keep the registry
    order."""
    groups = {}
    for target in found:
        groups.setdefault(otp_accounts(target)[:1], []).append(target)
    queues = list(groups.values())
    order, previous = [], None
    while any(queues):
        ready = [queue for queue in queues if queue and queue is not previous] or [previous]
        previous = max(ready, key=len)  # max keeps the first of equals: the registry order
        order.append(previous.pop(0))
    return order


def wait_for_new_code(say, period=TOTP_PERIOD, sleep=time.sleep, clock=time.time):
    """Until the next window starts: always between 1 and ``period`` + 1 seconds, whichever way the clock moved."""
    pause = period - clock() % period + 1
    say(f"  aguardando {int(pause)} s por um código novo do autenticador...")
    sleep(pause)


def masked(text):
    """``text`` without e-mails, CPFs/CNPJs or the value of any secret variable set in this process."""
    for name, value in os.environ.items():
        if len(value.strip()) >= 4 and any(fnmatch.fnmatchcase(name.upper(), pattern) for pattern in SECRET_NAMES):
            text = text.replace(value.strip(), "[…]")
    return DOCUMENT.sub("[…]", EMAIL.sub("<e-mail>", text))


def needs_person(error):
    """A login that waits for something only a person gives: a CAPTCHA, or the code ADVBOX e-mails for a new device."""
    from jurisync.connectors.advbox.session import AdvboxDeviceVerification

    return isinstance(error, AdvboxDeviceVerification) or login_reason(error) == "captcha"


def run(found, *, say=print, attempt=login, wait=wait_for_new_code, clock=time.time, codes=None):
    """Log in to each target once, in order. After a refusal the targets that share the refused credential are not
    tried (``BURNS``); the rest of the run is not tried only when the refused login's credentials are unknown.

    A login whose authenticator account already made a code in the current window waits for the next one; the
    windows are the ones its codes were generated in (``core.totp.generated_windows``, or ``codes``). The window is
    checked again when the code is made (``codes(spent)`` refuses the used ones): a clock that moved back between the
    wait and the code skips the target with nothing sent, as does a clock still in a used window after ``WAITS``."""
    from jurisync.core.mcp import sanitize_diagnostics
    from jurisync.core.totp import generated_windows

    codes = codes or generated_windows
    results, stopped = [], None
    used = {}  # authenticator account -> the windows its codes were generated in
    burned = {}  # credential id -> the target and reason that burned it
    if any(target.method.startswith("a3") for target in found):
        say("A3: responda a janela do certificado quando abrir (desktopID: PIN e e-token); uma vale para toda a rodada")

    def skip(target, detail):
        results.append(Result(target.key, target.method, "nao_testado", detail=detail, category="não testado"))
        say(f"{target.key}: não testado ({detail})")

    for target in found:
        blocker = stopped or next((burned[item] for item in target.shares if item in burned), None)
        if blocker:
            skip(target, f"parado após {blocker}" if stopped else f"mesma credencial de {blocker}")
            continue
        accounts = otp_accounts(target)
        spent = set().union(*(used.get(account, ()) for account in accounts))
        for _ in range(WAITS):  # a clock that keeps moving back is not waited on forever
            if int(clock() // target.period) not in spent:
                break
            wait(say, target.period)
        if int(clock() // target.period) in spent:
            skip(target, "o relógio não saiu da janela do autenticador já usada")
            continue
        say(f"{target.key}: login ({target.method})...")
        began = time.monotonic()
        windows = []
        try:
            with codes(spent) as windows:
                reads = tuple(attempt(target) or ())
        except Exception as error:  # noqa: BLE001 - every failure is a result of the smoke test
            if getattr(windows, "refused", None) is not None:
                # The code was about to be made in a window already used (the clock moved back): nothing was sent.
                skip(target, "o código seria gerado numa janela do autenticador já usada; não foi enviado")
                continue
            reason = login_reason(error)
            detail = masked(sanitize_diagnostics(f"{type(error).__name__}: {str(error)[:200]}"))
            human = (isinstance(error, PinError) and not error.reason) or (needs_person(error) and reason != "captcha")
            seconds = round(time.monotonic() - began, 1)
            results.append(Result(target.key, target.method, "falha", reason, seconds, detail, category(reason, human)))
            say(f"  falha [{reason}] {EXPLANATIONS[reason]}")
            kind = "certificate" if isinstance(error, PinError) else BURNS.get(reason)
            if not kind:
                continue
            hit = [item for item in target.shares if item.startswith(f"{kind}:")]
            burned.update(dict.fromkeys(hit, f"{target.key} [{reason}]"))
            if hit:
                say("  os outros logins com a mesma credencial não serão tentados: outra recusa pode bloquear a conta")
            elif kind != "host":
                stopped = f"{target.key} [{reason}]"
                say("  parando: não sei quais logins usam a mesma credencial, e outra recusa pode bloquear a conta")
            continue
        finally:
            for account in accounts:
                used.setdefault(account, set()).update(windows)
        seconds = round(time.monotonic() - began - sum(item.seconds for item in reads), 1)  # the login's own time
        results.append(Result(target.key, target.method, "ok", seconds=seconds, category="ok", reads=reads))
        say(f"  ok ({results[-1].seconds} s)")
        for item in reads:
            say(f"  leitura {item.tool}: {item.status}{f' [{item.code}]' if item.code else ''} ({item.seconds} s)")
    return results


def saved(result):
    """What ``--save`` writes of a result: fixed codes, counts and times, never a text. ``detail`` (which may quote a
    portal's message) is only shown on the terminal; a reason outside ``REASONS`` is saved as ``unexpected``."""
    reason = result.reason if not result.reason or result.reason in REASONS else "unexpected"
    return {
        "target": result.target,
        "method": result.method,
        "status": result.status,
        "reason": reason,
        "seconds": result.seconds,
        "category": result.category if result.category in CATEGORIES else "falha inesperada",
        "reads": [smoke_read.saved(item) for item in result.reads],
        "missing": [name for name in result.missing if VARIABLE.fullmatch(name)],
    }


def by_category(results):
    """``{category: [targets]}`` in the order of ``CATEGORIES``, without the empty ones."""
    groups = {name: [result.target for result in results if result.category == name] for name in CATEGORIES}
    return {name: keys for name, keys in groups.items() if keys}


def summary(results):
    lines = [f"Resumo: {len(results)} portal(is) ou serviço(s)"]
    lines += [f"  {name:20} {len(keys):3}  {', '.join(keys)}" for name, keys in by_category(results).items()]
    return "\n".join(lines)


def table(results):
    lines = [f"{'alvo':22} {'método':17} {'resultado':12} {'tempo':>7}  motivo"]
    for result in results:
        reason = f"[{result.reason}] {result.detail}" if result.reason else result.detail
        lines.append(f"{result.target:22} {result.method:17} {result.status:12} {result.seconds:6.1f}s  {reason}")
    return "\n".join(lines)


def read_table(results):
    """One line per read step: the tool, its result, time, error code, counts and ciência states."""
    lines = [f"{'alvo':22} {'tool':28} {'resultado':12} {'tempo':>7}  código / contagens / ciência"]
    for result in results:
        for item in result.reads:
            counted = " ".join(f"{key}={value}" for key, value in item.counts.items())
            states = f"ciência={','.join(item.ciencia)}" if item.ciencia else ""
            notes = "  ".join(filter(None, [f"[{item.code}]" if item.code else "", counted, states]))
            lines.append(f"{result.target:22} {item.tool:28} {item.status:12} {item.seconds:6.1f}s  {notes}")
    return "\n".join(lines)


def read_summary(results):
    reads = [item.status for result in results for item in result.reads]
    return f"Leitura: {reads.count('ok')} ok, {reads.count('falha')} falha, {reads.count('nao_testado')} não testada"


def compare(before, after):
    """Lines for the targets whose method, status or reason changed between two saved runs."""
    old = {item["target"]: item for item in before["results"]}
    new = {item["target"]: item for item in after["results"]}
    lines = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        if a is None or b is None:
            lines.append(f"{key}: {'só depois' if a is None else 'só antes'}")
        elif (a["method"], a["status"], a["reason"]) != (b["method"], b["status"], b["reason"]):
            lines.append(
                f"{key}: {a['method']} {a['status']} {a['reason']} -> {b['method']} {b['status']} {b['reason']}"
            )
        else:
            steps = [{item["tool"]: (item["status"], item["code"]) for item in run.get("reads", ())} for run in (a, b)]
            for tool in sorted(steps[0].keys() | steps[1].keys()):
                old_step, new_step = (" ".join(run.get(tool, ("-", ""))).strip() for run in steps)
                if old_step != new_step:
                    lines.append(f"{key} {tool}: {old_step} -> {new_step}")
    return lines or ["sem diferenças de método ou resultado"]


def load_env(customer):
    from jurisync.customers import load_env_file

    if customer:
        customers.load_setup(customer)  # an invalid name or a broken portals.toml fails before any login
        os.environ["JURISYNC_CUSTOMER"] = customer
    load_env_file()


def main(argv=None, *, say=print):
    parser = argparse.ArgumentParser(
        prog="jurisync-smoke",
        description="Faz um login por portal configurado, confirma a sessão e sai. Não lê nem grava nada no portal.",
    )
    parser.add_argument("customer", nargs="?", default="", help="escritório (customers/<nome>); vazio: o .env comum")
    parser.add_argument("--only", default="", help="só estes portais ou serviços, separados por vírgula")
    parser.add_argument(
        "--services", action="store_true", help="inclui ADVBOX e Juridiq (o ADVBOX pode mandar um código por e-mail)"
    )
    parser.add_argument(
        "--read",
        action="store_true",
        help="depois do login, chama tools que só leem (contadores, listas, capa de um processo); nunca dão ciência",
    )
    parser.add_argument("--save", type=Path, help="grava o resultado em JSON (sem valores de credenciais)")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("ANTES", "DEPOIS"), help="compara dois --save")
    args = parser.parse_args(argv)
    if args.compare:
        before, after = (json.loads(path.read_text(encoding="utf-8")) for path in args.compare)
        say("\n".join(compare(before, after)))
        return 0
    try:
        load_env(args.customer.strip())
    except ValueError as error:
        say(f"Erro: {error}")
        return 2
    only = {item.strip() for item in args.only.split(",") if item.strip()}
    found = spread(targets(only, services=args.services))
    lacking = missing(args.customer.strip(), found, only)
    if not found and not lacking:
        say("Nenhum portal ou serviço com login configurado.")
        return 2
    say(f"{len(found)} login(s): {', '.join(target.key for target in found)}")
    if lacking:
        say(f"{len(lacking)} sem credencial (não serão tentados): {', '.join(result.target for result in lacking)}")
    results = [*run(found, say=say, attempt=read_login if args.read else login), *lacking]
    say("")
    say(table(results))
    if args.read:
        say("")
        say(read_table(results))
    say("")
    say(summary(results))
    if args.read:
        say(read_summary(results))
    if args.save:
        payload = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "results": [saved(result) for result in results],
            "summary": by_category(results),
        }
        args.save.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        say(f"Resultado gravado em {args.save}")
    reads_ok = all(item.status != "falha" for result in results for item in result.reads)
    return 0 if reads_ok and all(result.status == "ok" for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
