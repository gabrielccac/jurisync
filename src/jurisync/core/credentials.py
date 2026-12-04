"""Where a connector reads its account: the process environment locally, one tenant's vault entry when hosted.

A local install keeps one account per process, so ``env`` and ``read_file`` read ``os.environ`` as before. The hosted
server serves several offices from one process: for each request it opens a ``scope`` with that tenant's values, and
inside it every read comes from those values only. A name the tenant does not have is empty, never the server's own
environment, so one office can never log in with another's (or the operator's) credentials.

Files (the A1 certificate) travel as bytes in the scope and are read with ``read_file``; nothing is written to disk.
A connector that learns a new value of its own (ADVBOX's device id) stores it with ``save``.

Each scope carries a ``signature`` of its credentials. The operator changes a vault from another process
(``jurisync-hosted``), so what the server keeps in memory for an office (logins, clients, tokens, the wait after
rejected credentials) is kept with the signature it was made under and dropped when the office's signature changes.
"""

import contextvars
import hashlib
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from jurisync.paths import REPO_ROOT


@dataclass(frozen=True)
class Scope:
    tenant: str
    values: dict[str, str] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    saver: Callable[[str, str], None] | None = None
    signature: str = ""
    read_signature: Callable[[], str] | None = None


_current: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("jurisync_credentials", default=None)


def digest(values: Mapping[str, object] | None, files: Mapping[str, object] | None, skip: Iterable[str] = ()) -> str:
    """A short SHA-256 of credentials (``values`` and ``files``), ignoring the names in ``skip``."""
    hashed = hashlib.sha256()
    for kind, entries in ((b"v", values or {}), (b"f", files or {})):
        for name in sorted(set(entries) - set(skip)):
            value = entries[name]
            value = value if isinstance(value, bytes) else str(value).encode("utf-8")
            for part in (kind, name.encode("utf-8"), value):
                hashed.update(len(part).to_bytes(8, "big") + part)
    return hashed.hexdigest()[:16]


@contextmanager
def scope(
    tenant: str,
    values: Mapping[str, str] | None = None,
    files: Mapping[str, bytes] | None = None,
    saver: Callable[[str, str], None] | None = None,
    signature: str | None = None,
    *,
    read_signature: Callable[[], str] | None = None,
) -> Iterator[None]:
    """Read every credential from ``values`` (name -> text) and ``files`` (name -> bytes) inside the block.

    ``saver(name, value)``, when given, stores one value in the tenant's vault entry for later requests (see ``save``).
    ``signature`` defaults to the ``digest`` of the values and files.
    ``read_signature`` checks the credential source again for a pending operation.
    """
    if not tenant:
        raise ValueError("A credentials scope needs a tenant id")
    values, files = dict(values or {}), dict(files or {})
    if signature is None:
        signature = digest(values, files)
    token = _current.set(Scope(tenant, values, files, saver, signature, read_signature))
    try:
        yield
    finally:
        _current.reset(token)


def tenant() -> str:
    """The tenant of the current scope, or "" for a local single-account install."""
    current = _current.get()
    return current.tenant if current else ""


def signature() -> str:
    """The current scope's credentials signature; "" locally (a changed .env takes a restart)."""
    current = _current.get()
    return current.signature if current else ""


def current_signature() -> str:
    """The signature from the credential source now, or the scope's signature when there is no live source."""
    current = _current.get()
    return current.read_signature() if current and current.read_signature else signature()


def signature_of(keep: Callable[[str], bool]) -> str:
    """The ``digest`` of the current scope's values and files whose name ``keep(name)`` accepts; "" locally."""
    current = _current.get()
    if current is None:
        return ""
    return digest(
        {name: value for name, value in current.values.items() if keep(name)},
        {name: value for name, value in current.files.items() if keep(name)},
    )


def env(name: str, default: str = "") -> str:
    """A credential or per-account setting: the scope's value when hosted, ``os.environ`` locally."""
    current = _current.get()
    if current is None:
        return os.environ.get(name, default)
    return current.values.get(name, default)


def service_credential(name: str) -> str:
    """A secret systemd hands the service as a file (``LoadCredential``/``LoadCredentialEncrypted``), or "".

    The file in ``$CREDENTIALS_DIRECTORY`` is named like the variable, so the secret is never in the environment, on
    a command line or in the unit file.
    """
    directory = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if not directory or "/" in name:
        return ""
    try:
        return (Path(directory) / name).read_text(encoding="utf-8").strip()
    except (FileNotFoundError, NotADirectoryError):
        return ""


def machine(name: str, default: str = "") -> str:
    """A setting of the server itself (a CAPTCHA key it pays for, a model name, a size limit), never of one office.

    Always the process environment or the service's systemd credentials, also inside a tenant scope: an office's vault
    entry cannot set or override them. Read on each call, never at import. Only for ``JURISYNC_*`` and the other names
    of ``core.mcp.MACHINE_PATTERNS`` (``DJEN_BRIDGE_*``, the ADVBOX limits), never for an account or a write grant.
    """
    from jurisync.core.mcp import is_machine_name

    if not (name.startswith("JURISYNC_") or is_machine_name(name)) or name == "JURISYNC_VAULT_KEY":
        raise ValueError(f"{name} is not a machine setting")
    return os.environ.get(name) or service_credential(name) or default


def has(name: str) -> bool:
    """Whether the account has this credential, as a value or (hosted) as file bytes."""
    current = _current.get()
    if current is None:
        return bool(os.environ.get(name, "").strip())
    return bool(current.values.get(name, "").strip()) or name in current.files


def read_file(name: str) -> bytes:
    """The bytes of a file credential: the scope's bytes when hosted, the file ``os.environ[name]`` points to locally."""
    current = _current.get()
    if current is not None:
        if name not in current.files:
            raise RuntimeError(f"{name} is not set for this account")
        return current.files[name]
    path = os.environ.get(name, "").strip().strip('"')
    if not path:
        raise RuntimeError(f"Set {name}")
    return Path(path).expanduser().read_bytes()


def customers_dir() -> Path:
    return Path(os.environ.get("JURISYNC_CUSTOMERS_DIR") or REPO_ROOT / "customers")


def customer_name() -> str:
    return env("JURISYNC_CUSTOMER").strip()


def customer_dir(name: str) -> Path:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ValueError(f"invalid customer name: {name!r}")
    return customers_dir() / name


def customer_env_path(name: str | None = None) -> Path | None:
    name = name or customer_name()
    return customer_dir(name) / ".env" if name else None


def save(name: str, value: str) -> None:
    """Store a new value of one credential and use it from now on in this process.

    Hosted: calls the scope's ``saver(name, value)``, which must persist it in the tenant's vault entry (or raise), then
    updates the scope so the rest of the request reads it. A scope without a saver cannot store anything. Locally:
    rewrites that one line of the env file the process loaded (the customer's own file, created when the shared file
    is not marked as this customer's; the shared file for an installed office or without a customer), keeping it
    private (0600), and sets ``os.environ``. The value is never printed.
    """
    current = _current.get()
    if current is not None:
        if current.saver is None:
            raise RuntimeError("This office cannot store credentials")
        current.saver(name, value)
        current.values[name] = value
        return
    _rewrite_env_line(_loaded_env_file(), name, value)
    os.environ[name] = value


# Credentials of the selected office that the local loader found in the shared env file and left out (names only,
# never values), so a missing login can say where its values are: ``(customer, names)``. Set by
# ``customers.load_env_file``; empty when nothing was left out, and never set by the hosted server.
ignored_shared = ("", ())


def ignored_note() -> str:
    """One sentence for a missing login: the office's credentials the shared env file holds and the loader ignores, and
    the command that moves them; "" when there are none (or inside a hosted scope). Names only."""
    customer, names = ignored_shared
    if _current.get() is not None or not names:
        return ""
    return (
        f"o .env compartilhado tem {len(names)} credencial(is) que o portals.toml de {customer} declara "
        f"({', '.join(names)}), ignoradas porque as credenciais de um escritório ficam em customers/{customer}/.env; "
        f"se forem deste escritório, mova-as com: jurisync-setup mover-credenciais {customer}"
    )


def is_office_file(path: str | Path | None, customer: str) -> bool:
    """Whether the env file at ``path`` is the installed office ``customer``'s own: the file names it
    (``JURISYNC_CUSTOMER=<customer>``) and is not inside a repository checkout. A checkout's ``.env`` serves every
    office of that checkout, whatever line it carries: there each office's logins live in ``customers/<name>/.env``."""
    from jurisync.core.mcp import env_file_customer
    from jurisync.paths import REPO_ROOT

    if not customer or not path or env_file_customer(path) != customer:
        return False
    if not (REPO_ROOT / "pyproject.toml").exists():
        return True
    return not Path(path).expanduser().resolve().is_relative_to(REPO_ROOT.resolve())


def _loaded_env_file():
    from jurisync.paths import USER_ENV_FILE

    own = customer_env_path()
    if own and own.exists():
        return own
    shared = os.environ.get("JURISYNC_ENV_FILE") or (USER_ENV_FILE if USER_ENV_FILE.exists() else None)
    if own and not is_office_file(shared, customer_name()):
        return own  # the shared file is another account's (customers.load_env_file): this office's value stays out
    if not shared:
        raise RuntimeError("No env file to store the credential in; set JURISYNC_ENV_FILE")
    return Path(shared).expanduser()


def _rewrite_env_line(path, name, value):
    if "\r" in value or "\n" in value:
        # A line break would end the assignment and start another one in the env file.
        raise ValueError(f"{name} must be a single line")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    quote = "'" if '"' in value else '"'
    quoted = f"{quote}{value}{quote}" if any(character in value for character in " #'\"") else value
    replaced = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.removeprefix("export ").split("=", 1)[0].strip() == name and "=" in stripped:
            lines[index] = f"{'export ' if stripped.startswith('export ') else ''}{name}={quoted}"
            replaced = True
    if not replaced:
        lines.append(f"{name}={quoted}")
    path.parent.mkdir(parents=True, exist_ok=True)
    # A unique private file next to the target, so two writers never share it and the swap stays on one filesystem.
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
