"""Per-customer portal setup: which login method each portal uses and where its secrets live.

A customer is a directory under ``customers/``. Two files describe its access:

* ``portals.toml`` (committed, no values): for each portal key, the login ``method`` and
  the environment variables that must be set. Alternatives are joined with ``|``. The method decides
  the login: a PJe or Eproc portal declared with a certificate method gets ``<PREFIX>_CERT=true``
  without repeating it in ``[env].set``.
* ``.env`` (gitignored, the secrets): the values of those variables.

An optional ``settings.toml`` (committed) holds the customer's choices, e.g. ``[hosted] mode``. A leftover
``ciencia_on_read`` is ignored: no read waits for an authorization (JURI-31).

``JURISYNC_CUSTOMER`` selects the customer for a server process. Its ``.env`` is loaded
before the shared one, and variables already in the environment always win.
"""

import argparse
import functools
import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from jurisync import portals
from jurisync.core import a3, credentials, remoteid
from jurisync.paths import REPO_ROOT

# Methods a customer may declare. Connectors decide how each one logs in. "a3_totp" is the A3 (a token, or a cloud A3
# such as Certisign's desktopID through PJE_A3_MODULE) plus the portal's TOTP, on PJe and Eproc.
# "password_email" is a password whose second factor is a code mailed to the lawyer (TJSE tjnet).
# "public" is no login at all: the portal's public consultation only (process detail and searches, no documents or
# intimações), served by the systems in PUBLIC_SYSTEMS.
PUBLIC = "public"
PUBLIC_SYSTEMS = ("esaj",)
METHODS = (
    "password_totp",
    "password_email",
    "certificate_totp",
    "certificate_mtls",
    "certificate_challenge",
    "browser_totp",
    "a3_totp",
    PUBLIC,
)
# Systems whose portals switch to the A1 login with <PREFIX>_CERT (Portal.uses_certificate), and the methods that mean
# it. The switch only acts where an A1 is configured: an A3 login (PJE_AUTH/EPROC_AUTH=a3) is chosen before it.
CERTIFICATE_SYSTEMS = ("pje", "eproc")
CERTIFICATE_METHODS = ("certificate_totp", "certificate_mtls")
TRUE = ("1", "true", "yes", "on")
# The customer folder lives in core.credentials, the one place to patch it; these names stay for callers.
customers_dir = credentials.customers_dir
customer_name = credentials.customer_name
customer_dir = credentials.customer_dir
customer_env_path = credentials.customer_env_path
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PortalSetup:
    key: str
    method: str
    secrets: tuple[str, ...]

    def missing(self):
        """Secret groups with no variable set (a group is ``A|B``: any one is enough)."""
        return tuple(
            group for group in self.secrets if not any(os.environ.get(name.strip()) for name in group.split("|"))
        )


def _read_toml(path):
    """A TOML file's tables; None when the file does not exist."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def load_setup(name):
    """Read ``portals.toml`` and validate it against the portal registry."""
    path = credentials.customer_dir(name) / "portals.toml"
    data = _read_toml(path)
    if data is None:
        raise ValueError(f"customer {name!r} has no portals.toml at {path}")
    setups, _ = validate_profile(name, data)
    return setups


def validate_profile(name, data):
    """Validate parsed portals.toml and return its portal setups and fixed variables."""
    table = data.get(RESERVED_TABLE, {})
    if not isinstance(table, dict):
        raise ValueError(f"{name}: [env] must be a table")
    pinned = table.get("set", {})
    if not isinstance(pinned, dict):
        raise ValueError(f"{name}: [env].set must be a table")
    setups = {}
    for key, entry in data.items():
        if key == RESERVED_TABLE:
            continue
        portal = portals.get(key)  # unknown or unwired portals fail loudly
        if not isinstance(entry, dict):
            raise ValueError(f"{name}/{key}: portal must be a table")
        method = entry.get("method")
        if method not in METHODS:
            raise ValueError(f"{name}/{key}: method must be one of {', '.join(METHODS)}")
        if method == "a3_totp" and portal.system not in CERTIFICATE_SYSTEMS:
            raise ValueError(f"{name}/{key}: a3_totp is a PJe or Eproc login")
        if method == PUBLIC and portal.system not in PUBLIC_SYSTEMS:
            raise ValueError(f"{name}/{key}: public (no login) is served only by {', '.join(PUBLIC_SYSTEMS)}")
        secrets = entry.get("secrets", [])
        if not isinstance(secrets, list) or not all(isinstance(item, str) and item for item in secrets):
            raise ValueError(f"{name}/{key}: secrets must be a list of variable names")
        setups[key] = PortalSetup(key, method, tuple(portal.variable_names(group) for group in secrets))
    switches = certificate_switches(setups)
    for key in setups:
        variable = portals.get(key).env_name("CERT")
        # Only the pin the portal reads first counts (the first non-blank, as Portal.env): one it shadows has no effect.
        names = portals.get(key).variable_names(variable).split("|") if variable in switches else []
        pin = next((name for name in names if str(pinned.get(name, "")).strip()), None)
        if pin and (str(pinned[pin]).strip().lower() in TRUE) != switches[variable]:
            raise ValueError(f"{name}: [env].set {pin} contradicts the method declared for its portal")
    fixed = {variable: "true" for variable, on in switches.items() if on}
    fixed.update({key: str(value) for key, value in pinned.items()})
    return setups, fixed


def certificate_switches(setups):
    """``<PREFIX>_CERT`` of each declared PJe/Eproc portal: on when its method is a certificate login."""
    switches = {}
    for key, setup in setups.items():
        portal = portals.get(key)
        if portal.system not in CERTIFICATE_SYSTEMS or not portal.env_prefix:
            continue
        variable = portal.env_name("CERT")
        switches[variable] = switches.get(variable, False) or setup.method in CERTIFICATE_METHODS
    return switches


RESERVED_TABLE = "env"  # [env] lists variables that belong to no portal (ADVBOX login, CPF, API keys)


def profile_portals(keys):
    """``keys`` narrowed to the portals the current customer's ``portals.toml`` declares (local process or hosted
    office); all of them when there is no profile. Chosen at setup: a login that also opens another portal does not
    offer it."""
    name = credentials.customer_name()
    if not name or not (credentials.customer_dir(name) / "portals.toml").is_file():
        return tuple(keys)
    declared = load_setup(name)
    return tuple(key for key in keys if key in declared)


def declared_portals(keys):
    """``keys`` the current customer's ``portals.toml`` declares; empty when there is no profile. A declared portal is
    offered even while its login is incomplete or refused: the call answers the real reason (``login_missing``, an
    expired password...), never "not configured"."""
    name = credentials.customer_name()
    if not name or not (credentials.customer_dir(name) / "portals.toml").is_file():
        return ()
    declared = load_setup(name)
    return tuple(key for key in keys if key in declared)


def declared_method(portal):
    """The login method the current customer's ``portals.toml`` declares for ``portal`` (a ``Portal``); ``None`` when
    there is no customer, no profile, or no entry for it. A declared method decides the login; connectors fall back to
    the registry's ``Portal.auth`` only without one."""
    name = credentials.customer_name()
    if not name:
        return None
    path = credentials.customer_dir(name) / "portals.toml"
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return _declared_methods(name, str(path), stat.st_mtime_ns, stat.st_size).get(portal.id)


@functools.lru_cache(maxsize=32)
def _declared_methods(name, path, mtime, size):
    return {portals.get(key).id: setup.method for key, setup in load_setup(name).items()}


def extra_variables(name):
    """Variables declared in the customer's ``[env]`` table: ``(required, optional)`` name lists."""
    table = (_read_toml(credentials.customer_dir(name) / "portals.toml") or {}).get(RESERVED_TABLE, {})
    return list(table.get("secrets", [])), list(table.get("optional", []))


def fixed_variables(name):
    """Variables the profile pins to a value: ``<PREFIX>_CERT=true`` of each portal declared with a certificate method,
    then the ``[env].set`` table (e.g. ADVBOX_ALLOW_WRITES = "false" to disable ADVBOX writes)."""
    data = _read_toml(credentials.customer_dir(name) / "portals.toml")
    if data is None:
        return {}
    _, fixed = validate_profile(name, data)
    return fixed


def settings(name=None):
    """The customer's committed ``settings.toml`` (empty when it has none)."""
    name = name or credentials.customer_name()
    if not name:
        return {}
    return _read_toml(credentials.customer_dir(name) / "settings.toml") or {}


HOSTED_MODES = ("hosted", "local")


def hosted_protocolo(name):
    """Filing is opt-in in the office's hosted profile."""
    return bool(name and settings(name).get("hosted", {}).get("protocolo") is True)


def hosted_mode(name):
    """``(mode, reason)`` from the customer's ``settings.toml`` ``[hosted]`` table.

    ``mode = "local"`` keeps the office on its own computer (an A3 token, say): the hosted server only remembers it,
    with no credentials, no users and no tools. Default ``hosted``.
    """
    table = settings(name).get("hosted", {})
    mode = table.get("mode", "hosted")
    if mode not in HOSTED_MODES:
        raise ValueError(f"settings.toml [hosted] mode must be one of {', '.join(HOSTED_MODES)}")
    return mode, str(table.get("reason", "")).strip()


# settings.toml [hosted] a3: the one A3 the hosted server may sign for an office, Certisign's cloud A3 through
# RemoteID-linux on the server (core.remoteid). Absent: every A3 portal stays on the office's computer.
HOSTED_A3 = ("remoteid",)


def hosted_cloud_a3(name):
    """Whether the office opts in to the server signing its Certisign cloud A3 (``[hosted] a3 = "remoteid"``)."""
    value = settings(name).get("hosted", {}).get("a3") if name else None
    if value is None:
        return False
    if value not in HOSTED_A3:
        raise ValueError(f"settings.toml [hosted] a3 must be one of {', '.join(HOSTED_A3)}")
    return True


def load_env_file(path=None):
    """Load KEY=VALUE lines like `node --env-file`: existing variables win.

    The path comes from JURISYNC_ENV_FILE (set per server in .mcp.json); without it the
    user's ``~/.config/jurisync/.env`` is used when it exists. When JURISYNC_CUSTOMER names a customer, its
    gitignored ``customers/<name>/.env`` is loaded first, so a customer's values
    take precedence over the shared file. The values its portals.toml ``[env].set`` pins (e.g. ``TRF1_1G_CERT=true``)
    come next, so a checkout behaves like an installed bundle, which writes them into the customer's file.
    With a customer selected the shared file then provides machine settings only (``core.mcp.MACHINE_PATTERNS``);
    without one it is the single account's file and loads whole. The one exception is an installed office, whose
    user file is its own (``credentials.is_office_file``): a file outside any repository checkout that names the same
    customer with a ``JURISYNC_CUSTOMER=<name>`` line, for an office that keeps no ``customers/<name>/.env``. A
    checkout's ``.env`` never counts as one office's, even when it names the office: there it only selects the
    office, and without its own ``customers/<name>/.env`` the office's portals have no credentials.
    """
    from jurisync.core.mcp import env_file_pairs, load_env_lines
    from jurisync.paths import USER_ENV_FILE

    shared = path or os.environ.get("JURISYNC_ENV_FILE") or (USER_ENV_FILE if USER_ENV_FILE.exists() else None)
    if shared and not credentials.customer_name():
        # A client that registers the server without JURISYNC_CUSTOMER (Claude Desktop) can name it in the shared file.
        load_env_lines(shared, only={"JURISYNC_CUSTOMER"})
    customer = credentials.customer_name()
    own = credentials.customer_env_path()
    if own:
        load_env_lines(own)
    if customer:
        for key, value in fixed_variables(customer).items():
            os.environ.setdefault(key, value)
    if shared:
        # The shared file is this office's own only for an installed bundle (credentials.is_office_file) without a
        # customers/<name>/.env. Otherwise it may hold another person's logins (a checkout serving several offices, a
        # file left by another account): the office gets machine settings from it and nothing else.
        has_own = bool(own and own.exists())
        theirs = not has_own and credentials.is_office_file(shared, customer)
        skipped = load_env_lines(shared, machine_only=bool(customer) and not theirs)
        valued = {key for key, value in env_file_pairs(shared) if value}
        ignored = tuple(sorted(set(skipped) & valued & declared_names(customer))) if skipped else ()
        credentials.ignored_shared = (customer, ignored)
        if ignored:
            log.warning(
                "%s: the shared env file sets %s, declared by its portals.toml, and they are ignored: an office's "
                "credentials live in customers/%s/.env. If they are this office's, move them with: jurisync-setup "
                "mover-credenciais %s",
                customer, ", ".join(ignored), customer, customer,
            )  # fmt: skip
        elif skipped and not has_own:
            log.warning(
                "%s has no customers/%s/.env and the shared env file is not its own: no login was read from it. Put "
                "the office's credentials in customers/%s/.env",
                customer, customer, customer,
            )  # fmt: skip


def declared_groups(name):
    """The variable groups the customer's ``portals.toml`` declares, each as the set of names that stand for one
    value (``A|B`` alternatives with every prefix of the portal, current and legacy): portal secrets and
    ``optional``, ``[env]`` secrets and optional. Empty without a profile."""
    data = _read_toml(credentials.customer_dir(name) / "portals.toml") or {}
    groups = []
    for key, entry in data.items():
        for group in [*entry.get("secrets", []), *entry.get("optional", [])]:
            names = group if key == RESERVED_TABLE else portals.get(key).variable_names(group)
            groups.append({item.strip() for item in names.split("|") if item.strip()})
    return groups


def declared_names(name):
    """Every variable name the customer's ``portals.toml`` declares (``declared_groups``), as a set."""
    return set().union(*declared_groups(name))


def shared_files():
    """The shared env files a local office may still keep logins in: the checkout's ``.env`` and the file the servers
    read (``JURISYNC_ENV_FILE``, else ``~/.config/jurisync/.env``), each once and only when it exists."""
    from jurisync.paths import USER_ENV_FILE

    candidates = [REPO_ROOT / ".env", os.environ.get("JURISYNC_ENV_FILE"), USER_ENV_FILE]
    found = {}
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            found.setdefault(Path(candidate).expanduser().resolve(), Path(candidate).expanduser())
    return list(found.values())


def ignored_credentials(name, shared):
    """Names the customer declares that ``shared`` sets and its own ``.env`` does not, when ``shared`` is not the
    office's own file: the loader skips them, so the portals that need them show as missing. Names only."""
    from jurisync.core.mcp import env_file_pairs, is_machine_name

    own_file = credentials.customer_env_path(name)
    if credentials.is_office_file(shared, name) and not (own_file and own_file.exists()):
        return []
    own = {key for key, value in env_file_pairs(credentials.customer_env_path(name)) if value}
    there = {key for key, value in env_file_pairs(shared) if value and not is_machine_name(key)}
    return sorted((there & declared_names(name)) - own)


def migration_notes(name, *, only_marked=False):
    """One line per shared env file holding credentials this customer declares that the loader now ignores (since
    JURI-42 an office reads its logins only from customers/<name>/.env): names only, with the command that moves them.
    ``only_marked``: only files that name this customer (``JURISYNC_CUSTOMER=<name>``)."""
    from jurisync.core.mcp import env_file_customer

    notes = []
    for shared in shared_files():
        if only_marked and env_file_customer(shared) != name:
            continue
        names = ignored_credentials(name, shared)
        if names:
            notes.append(
                f"{name}: {shared} define {', '.join(names)}, que o portals.toml declara, mas esse arquivo não é do "
                f"escritório e essas variáveis são ignoradas. Se forem de {name}, mova-as para "
                f"customers/{name}/.env com: jurisync-setup mover-credenciais {name} --arquivo {shared}"
            )
    return notes


def names():
    """Every customer folder (``_template`` and other ``_``/``.`` folders are not customers)."""
    root = credentials.customers_dir()
    if not root.is_dir():
        return []
    return sorted(path.name for path in root.iterdir() if path.is_dir() and not path.name.startswith(("_", ".")))


def validate(name):
    """What keeps a customer folder from working, one line each; empty when it is ready. Reads no secret values."""
    folder = credentials.customer_dir(name)
    try:
        setups = load_setup(name)
        required, optional = extra_variables(name)
    except (ValueError, tomllib.TOMLDecodeError) as error:
        return [str(error)]
    problems = []
    if not setups and not required:
        problems.append(f"{name}: portals.toml declares no portal and no [env] secrets")
    cloud_a3 = False
    try:
        hosted_mode(name)
        cloud_a3 = hosted_cloud_a3(name)
    except (ValueError, tomllib.TOMLDecodeError) as error:
        problems.append(f"{name}: {error}")
    example = folder / ".env.example"
    if example.is_file():
        listed = {
            line.lstrip("# ").split("=", 1)[0].strip()
            for line in example.read_text(encoding="utf-8").splitlines()
            if "=" in line
        }
        groups = [group for setup in setups.values() for group in setup.secrets] + list(required)
        for group in dict.fromkeys(groups):
            if not any(variable.strip() in listed for variable in group.split("|")):
                problems.append(f"{name}: .env.example lacks {group}")
    module = fixed_variables(name).get("PJE_A3_MODULE", "").strip()
    if module and module.lower() not in a3.CLOUD_MODULES and not module_resolves(module):
        problems.append(
            f"{name}: [env].set PJE_A3_MODULE must be {', '.join(a3.CLOUD_MODULES)}, a full path or a library found "
            "in System32 or the PATH"
        )
    secrets = {
        variable.strip() for setup in setups.values() for group in setup.secrets for variable in group.split("|")
    }
    if module.lower() in a3.CLOUD_MODULES and "PJE_A3_PIN" in secrets | set(required) and not cloud_a3:
        problems.append(
            f"{name}: PJE_A3_PIN is never read with PJE_A3_MODULE={module}: the login is authorised in the "
            "certificate's app; drop it from secrets"
        )
    if cloud_a3 and module.lower() != remoteid.CERTISIGN:
        problems.append(
            f'{name}: settings.toml [hosted] a3 = "remoteid" needs [env].set PJE_A3_MODULE = "{remoteid.CERTISIGN}"'
        )
    return problems


def module_resolves(module):
    """Whether a PKCS#11 module setting can load: a full path (Windows or POSIX, wherever the check runs) or a bare
    library name found where Windows looks for it (System32, then the PATH)."""
    if PureWindowsPath(module).is_absolute() or PurePosixPath(module).is_absolute():
        return True
    if PureWindowsPath(module).name != module:
        return False
    folders = [
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32",
        *os.environ.get("PATH", "").split(os.pathsep),
    ]
    return any((Path(folder) / module).is_file() for folder in folders if folder)


def env_example(name):
    """The customer's ``.env.example``, made from its portals.toml: one line per declared variable, the alternatives of
    an ``A|B`` group and the optional ones commented out, each variable once. No values."""
    data = tomllib.loads((credentials.customer_dir(name) / "portals.toml").read_text(encoding="utf-8"))
    lines, seen = (
        [f"# Gerado de portals.toml por: jurisync-setup env-example {name}. Copie para customers/{name}/.env."],
        set(),
    )
    for key, entry in data.items():
        lines.append(f"# {key}" + (f" ({entry['method']})" if "method" in entry else ""))
        for group in entry.get("secrets", []):
            first, *others = (variable.strip() for variable in group.split("|"))
            lines += [
                f"{first}=" if first not in seen else "",
                *(f"# {other}=" for other in others if other not in seen),
            ]
            seen.update((first, *others))
        lines += [f"# {variable}=" for variable in entry.get("optional", []) if variable not in seen]
        seen.update(entry.get("optional", []))
    return "\n".join(line for line in lines if line) + "\n"


def check(name):
    """Report, per portal, the method and which secrets are still missing. Never prints values."""
    return {key: {"method": setup.method, "missing": list(setup.missing())} for key, setup in load_setup(name).items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check a customer's portal credentials without printing them.")
    parser.add_argument("name", nargs="?", default=credentials.customer_name())
    args = parser.parse_args(argv)
    if not args.name:
        parser.error("pass a customer name or set JURISYNC_CUSTOMER")
    os.environ["JURISYNC_CUSTOMER"] = args.name
    load_env_file(os.environ.get("JURISYNC_ENV_FILE") or REPO_ROOT / ".env")
    for key, status in check(args.name).items():
        state = "ready" if not status["missing"] else "missing " + ", ".join(status["missing"])
        print(f"{key:12} {status['method']:17} {state}")
    for note in migration_notes(args.name):
        print(note)


if __name__ == "__main__":
    main()
