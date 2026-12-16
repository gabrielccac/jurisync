"""Provision offices on the hosted server from ``customers/<name>/``: one plan, one sealed bundle per office.

Two steps on two machines, so no secret is typed on the server and none is printed anywhere:

    # Our machine, where customers/<name>/.env, the A1 files and the QR images are:
    jurisync-hosted provision export --out ~/rollout --passphrase-file ~/.config/jurisync/rollout.passphrase
    # Copy ~/rollout to the server (scp) and the passphrase file through another channel, then on the server:
    jurisync-hosted provision apply ~/rollout --passphrase-file /root/rollout.passphrase

``export`` reads each customer's ``portals.toml`` and own ``.env`` (never the shared root ``.env``, which holds other
offices' accounts) and decides, per portal, whether the server can log in there:

* A3 portals (``*_A3_PIN``: a physical token) are skipped: the token has to be on the machine that logs in. An office
  whose ``settings.toml`` says ``[hosted] a3 = "remoteid"`` keeps its A3 portals (Eproc and PJe): the server signs its
  Certisign cloud A3 through RemoteID-linux (``core.remoteid``), with ``PJE_A3_PIN`` and ``PJE_A3_CERT`` in its vault.
* Portals whose declared secrets are missing stay on the office (profile and connector) with what they have, but get
  no login check: a call answers ``login_missing`` naming the variables, so the office sees what to fix instead of a
  court that seems not configured. A declared portal is never dropped.
* Legacy names (``*_USUARIO``/``*_SENHA``/``*_EXPORT_DATA``, older prefixes) become the canonical ones in the bundle;
  the customer's ``.env`` is not changed.
* QR images become ``*_2FA_DATA`` text, the A1 file becomes bytes, and the office's write settings travel with it
  (ADVBOX opt-out and Juridiq opt-in). A3 switches and PJe draft writes stay local. The server reads pinned values
  (``[env].set``) from the installed profile on every call.

It writes ``plan.json`` (names, portals, connectors, reasons; no values), one ``<office>.jurisync`` bundle per office
sealed with the rollout passphrase, and ``profiles/<customer>/`` (``portals.toml``, ``settings.toml``) for the server's
``JURISYNC_CUSTOMERS_DIR``: five customer folders are not in the repository. Users listed in an earlier ``plan.json``
are kept, so the plan can be edited and exported again.

``apply`` creates or updates each tenant, replaces its vault content with its bundle (without a login:
the first login of each portal is ``jurisync-hosted portal check``, run one at a time), installs the profiles and adds
the plan's users with generated passwords written to a new 0600 file per run (never appended to). No user is forced to
replace that password: each may choose a new one on the sign-in page ("Quero trocar minha senha"). Deliver the file
through a separate channel and delete it.
"""

import json
import os
import secrets
import shutil
import tempfile
import time
import tomllib
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

from jurisync import customers, portals, registry
from jurisync.core import remoteid
from jurisync.hosted.store import Store, Tenant
from jurisync.hosted.vault import Vault, require_tenant_id
from jurisync.install import credentials_bundle

PLAN = "plan.json"
PROFILE_FILES = ("portals.toml", "settings.toml")
# Systems the hosted server serves, in the order a tenant lists them.
SYSTEM_ORDER = tuple(registry.CONNECTORS)
SERVICES = {name: registry.get(name).login for name in registry.SERVICES}
# Not a check: it would only say the same. The client's code does it, in Claude (advbox_verify_device, newDevice=true).
NO_DEVICE = "falta verificar o aparelho: pelo Claude do escritório, com o código que o ADVBOX envia ao e-mail da conta"
# Not a check either: the login mails a code to the lawyer (tjnet), so it only passes with that person at hand. Left
# out of the unattended round of check-office.sh, which stops at the first failure.
CODE_BY_EMAIL = (
    "o login envia um código ao e-mail do advogado: teste com a pessoa na linha (jurisync-admin portal check, que "
    "pede o código) ou deixe para o primeiro uso no Claude do escritório (tjnet_verify_login_code)"
)
WRITE_GRANTS = tuple(connector.write_grant for connector in registry.CONNECTORS.values() if connector.write_grant)
# Portals whose login meets a CAPTCHA the server answers with JURISYNC_CAPTCHA_API_KEY (or the captcha-ocr extra).
CAPTCHA_PORTALS = {"tjes-1g": "AWS WAF"}
# A portal declared without a login (method "public"): offered, nothing to store or to check.
PUBLIC_NOTE = (
    "sem login: só a consulta pública (capa, partes, movimentações e buscas; sem autos, documentos e intimações)"
)


@dataclass
class OfficePlan:
    tenant: str
    name: str
    customer: str
    connectors: list = field(default_factory=list)
    endpoints: list = field(default_factory=list)  # paths the office adds: /tribunais/mcp, then /advbox/mcp, ...
    portals: list = field(default_factory=list)  # portal keys stored in the vault, plus advbox/juridiq
    checks: list = field(default_factory=list)  # one unattended `jurisync-hosted portal check` login each
    skipped: dict = field(default_factory=dict)  # portal -> reason
    notes: list = field(default_factory=list)
    renamed: dict = field(default_factory=dict)  # legacy name -> canonical name
    users: list = field(default_factory=list)
    mode: str = "hosted"  # "local": settings.toml [hosted] mode; remembered on the server, nothing served
    reason: str = ""


A1_SUFFIXES = ("_A1_P12", "_A1_PIN")


def required_groups(setup: customers.PortalSetup) -> tuple[str, ...]:
    """Secret groups a portal's declared method actually reads: non-certificate methods do not require legacy A1
    certificate variables (``*_A1_P12``, ``*_A1_PIN``) left in ``secrets``."""
    if setup.method == customers.PUBLIC:
        return ()
    if setup.method.startswith("certificate"):
        return setup.secrets
    groups = []
    for group in setup.secrets:
        names = [name.strip() for name in group.split("|") if name.strip() and not name.strip().endswith(A1_SUFFIXES)]
        if names:
            groups.append("|".join(names))
    return tuple(groups)


def is_a3(setup: customers.PortalSetup) -> bool:
    return setup.method == "a3_totp" or any(
        name.strip().endswith("_A3_PIN") for group in setup.secrets for name in group.split("|")
    )


def a3_switch(config: portals.Portal, values: Mapping[str, str]) -> str | None:
    """The variable that sends this portal to the A3 token in a local install, if any is on."""
    system = {"pje": "PJE_AUTH", "eproc": "EPROC_AUTH"}.get(config.system)
    for name in (*(f"{prefix}_AUTH" for prefix in (config.env_prefix, *config.legacy_env_prefixes)), system):
        if name and values.get(name, "").strip().lower() == "a3":
            return name
    return None


def canonical_names(values: Mapping[str, str], keys: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
    """``(values, renamed)``: each portal's legacy field names (``_USUARIO``, ``_SENHA``, ``_EXPORT_DATA``) as the
    standard ones under the same prefix. A standard name already set wins; the legacy one is dropped either way.

    Prefixes are left alone: an older prefix (``PJE_TRF5``, ``JFSC``) can be shared by several portals, and the
    connectors still read it.
    """
    values, renamed = dict(values), {}
    for key in keys:
        config = portals.get(key)
        for prefix in (config.env_prefix, *config.legacy_env_prefixes):
            if not prefix:
                continue
            for good, olds in portals.LEGACY_NAMES.items():
                for old in olds:
                    name = f"{prefix}_{old}"
                    if name in values:
                        value = values.pop(name)
                        values.setdefault(f"{prefix}_{good}", value)
                        renamed[name] = f"{prefix}_{good}"
    return values, renamed


def group_present(group: str, values: Mapping[str, str]) -> bool:
    """Whether any name of an ``A|B`` group has a value (a QR image counts for its ``_2FA_DATA`` text)."""
    names = [name.strip() for name in group.split("|")]
    return any(
        values.get(name, "").strip() or values.get(name.removesuffix("_DATA") + "_QR", "").strip() for name in names
    )


def resolve_files(values: Mapping[str, str], directory: Path) -> dict[str, str]:
    """File variables and QR images as absolute paths (a relative one is relative to the customer folder)."""
    from jurisync.install.setup import is_file_variable

    out = dict(values)
    for name, value in values.items():
        if not (is_file_variable(name) or name.endswith("_2FA_QR")):
            continue
        text = value.strip().strip("\"'")
        if not text:
            out.pop(name)
            continue
        path = Path(text).expanduser()
        if not path.is_absolute() and (directory / path).is_file():
            path = directory / path
        if not path.is_file():
            raise SystemExit(f"{directory.name}: o arquivo de {name} não existe")
        out[name] = str(path)
    return out


def plan_office(customer: str, values: Mapping[str, str], *, name: str | None = None) -> OfficePlan:
    """The office's plan from its profile and the names in its own .env (values are only checked for presence)."""
    setups = customers.load_setup(customer)
    mode, reason = customers.hosted_mode(customer)
    if mode == "local":
        # The office keeps its own install: no portal, credential, connector or user on the server.
        reason = reason or "instalação local"
        plan = OfficePlan(tenant=customer, name=name or customer.title(), customer=customer, mode=mode, reason=reason)
        plan.skipped = dict.fromkeys(setups, reason)
        return plan
    # The profile's pinned values ([env].set, e.g. TJSP_1G_CERT=true) count as set, as they do on every call.
    values = {**values, **customers.fixed_variables(customer)}
    values, renamed = canonical_names(values, list(setups))
    plan = OfficePlan(tenant=customer, name=name or customer.title(), customer=customer, renamed=renamed)
    browsers, switched, cloud_portals = 0, [], []
    cloud_a3 = customers.hosted_cloud_a3(customer)
    for key, setup in setups.items():
        config = portals.get(key)
        if setup.method == customers.PUBLIC:
            plan.portals.append(key)
            plan.notes.append(f"{key}: {PUBLIC_NOTE}")
            continue
        if is_a3(setup) and not cloud_a3:
            plan.skipped[key] = "A3: o login precisa do token físico na máquina que entra (decidir A1, ponte ou local)"
            continue
        groups = required_groups(setup)
        if is_a3(setup):
            groups = (*groups, remoteid.PIN, remoteid.CHOSEN_CERTIFICATE)
        missing = [group for group in groups if not group_present(group, values)]
        plan.portals.append(key)
        if missing:
            plan.notes.append(f"{key}: faltam {', '.join(missing)} (fica listado; o login responde login_missing)")
            continue
        if is_a3(setup):
            cloud_portals.append(key)
        elif "password_email" in (setup.method, config.auth):
            plan.notes.append(f"{key}: {CODE_BY_EMAIL}")
        else:
            plan.checks.append(key)
        if setup.method == "browser_totp":
            browsers += 1
        switch = a3_switch(config, values)
        if switch:
            switched.append(f"{key} ({switch}=a3)")
        if key in CAPTCHA_PORTALS or config.flavor == "infra-captcha":
            kind = CAPTCHA_PORTALS.get(key, "imagem")
            plan.notes.append(f"{key}: CAPTCHA ({kind}) resolvido com JURISYNC_CAPTCHA_API_KEY no servidor")
    for service, required in SERVICES.items():
        if all(values.get(name, "").strip() for name in required):
            plan.portals.append(service)
            device = registry.get(service).device
            if device and not values.get(device, "").strip():
                plan.notes.append(f"{service}: {NO_DEVICE}")
            else:
                plan.checks.append(service)
    if cloud_portals:
        plan.notes.append(
            "A3 em nuvem da Certisign assinado no servidor (RemoteID-linux): cada login pede uma sessão aberta com o "
            "código do e-Token (eproc_verify_a3_code ou python -m jurisync.core.remoteid); fora do teste automático: "
            + ", ".join(cloud_portals)
        )
    if switched:
        plan.notes.append(
            "no computador do escritório estes portais entram pelo A3; no servidor usam o login declarado "
            "(senha + TOTP), a provar com portal check: " + ", ".join(switched)
        )
    if browsers:
        plan.notes.append(f"{browsers} portal(is) Eproc entram por Chrome headless (browser_totp)")
    # Every declared portal's system, an A3 one kept local included: its calls answer why the server does not log in.
    served = {portals.get(key).system for key in (*plan.portals, *plan.skipped) if key not in SERVICES}
    served |= {key for key in plan.portals if key in SERVICES} | {"djen"}
    plan.connectors = [system for system in SYSTEM_ORDER if system in served]
    plan.endpoints = registry.endpoints(plan.connectors, protocolo=customers.hosted_protocolo(customer))
    known = {name for setup in setups.values() for group in setup.secrets for name in group.split("|")}
    known |= set(customers.extra_variables(customer)[0]) | set(customers.extra_variables(customer)[1])
    unserved = sorted(
        name
        for name in values
        if name.endswith("_API_KEY") and name not in known and not name.startswith(("JURISYNC_", "OPENROUTER_"))
    )
    if unserved:
        plan.notes.append("não servidos pelo servidor (ficam fora do cofre): " + ", ".join(unserved))
    return plan


def vault_content(plan: OfficePlan, values: Mapping[str, str]) -> tuple[dict[str, str], dict[str, bytes]]:
    """``(values, files)`` for the office's vault: only what its planned portals and services read."""
    from jurisync.hosted import cli

    values, _ = canonical_names(values, [key for key in plan.portals if key not in SERVICES] + list(plan.skipped))
    fixed = customers.fixed_variables(plan.customer)
    # A portal declared without a login (method "public") reads nothing from the vault: a user, password or
    # certificate left in the .env for it from an earlier login stays out.
    setups = customers.load_setup(plan.customer) if plan.customer else {}
    logins = [key for key in plan.portals if getattr(setups.get(key), "method", None) != customers.PUBLIC]
    wanted = cli.wanted_names(logins, plan.customer) if logins else set()
    wanted |= {name for name in WRITE_GRANTS if values.get(name)}
    if plan.portals or fixed:
        optional = customers.extra_variables(plan.customer)[1]
        wanted |= {name for name in optional if values.get(name)}
        wanted |= {"DJEN_SEARCHES"} & set(values)
    # Not even through [env].optional.
    public = cli.public_portal_name(plan.customer)
    wanted = {name for name in wanted if not public(name)}
    prefixes = tuple(prefix for key in logins if key not in SERVICES for prefix in portals.get(key).env_prefixes)
    # Settings of a planned portal (method, TOTP profile, cache identity) or a service; nothing of a skipped portal,
    # nothing the profile pins (it wins on the server, so a copy would only go stale).
    picked = {
        name: value
        for name, value in values.items()
        if value
        and name not in fixed
        and not public(name)
        and (name in wanted or (name.startswith(prefixes) and name.endswith(cli.SETTING_SUFFIXES)))
    }
    # Files are looked for only now: a file (an old QR) of a name that does not go cannot stop the provisioning.
    picked = resolve_files(picked, customers.customer_dir(plan.customer))
    cloud_a3 = customers.hosted_cloud_a3(plan.customer) if plan.customer else False
    return cli.normalize(picked, {}, wanted | set(picked), public, cloud_a3=cloud_a3)


def read_customer_env(customer: str) -> dict[str, str]:
    from jurisync.install.setup import read_env

    return read_env(customers.customer_env_path(customer))


def all_customers() -> list[str]:
    return [name for name in customers.names() if (customers.customer_dir(name) / "portals.toml").is_file()]


def write_private(path: str | Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(text)


def rollout_passphrase(path: str | Path, *, create: bool) -> str:
    """The passphrase that seals every bundle of a rollout, from a 0600 file; created on export, never printed."""
    path = Path(path).expanduser()
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if len(text) < credentials_bundle.MIN_PASSPHRASE:
            raise SystemExit(
                f"{path}: a senha do pacote precisa ter ao menos {credentials_bundle.MIN_PASSPHRASE} caracteres"
            )
        return text
    if not create:
        raise SystemExit(f"{path} não existe: copie para o servidor o arquivo de senha usado no export")
    text = credentials_bundle.generate_passphrase()
    write_private(path, text + "\n")
    return text


def export(
    out: str | Path,
    passphrase_file: str | Path,
    *,
    only: Collection[str] | None = None,
    names: Mapping[str, str] | None = None,
    say: Callable[[str], None] = print,
) -> list[OfficePlan]:
    out = Path(out).expanduser()
    if out.resolve() in Path(passphrase_file).expanduser().resolve().parents:
        raise SystemExit(
            "O arquivo de senha não pode ficar dentro da pasta do pacote: eles viajam por canais diferentes"
        )
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    passphrase = rollout_passphrase(passphrase_file, create=True)
    previous = {}
    if (out / PLAN).is_file():
        previous = {
            office["tenant"]: office for office in json.loads((out / PLAN).read_text(encoding="utf-8"))["offices"]
        }
    offices = []
    for customer in only or all_customers():
        values = read_customer_env(customer)
        try:
            plan = plan_office(customer, values, name=(names or {}).get(customer))
        except ValueError as error:
            if only:
                raise SystemExit(f"{customer}: {error}") from None
            say(f"{customer}: perfil inválido, fora do plano ({error})")
            continue
        if customer in previous:
            plan.users = list(previous[customer].get("users", [])) if plan.mode == "hosted" else []
            plan.name = (names or {}).get(customer) or previous[customer].get("name", plan.name)
        (out / "profiles").mkdir(mode=0o700, exist_ok=True)
        profile = out / "profiles" / customer
        profile.mkdir(mode=0o700, exist_ok=True)
        for file_name in PROFILE_FILES:
            source = customers.customer_dir(customer) / file_name
            if source.is_file():
                shutil.copyfile(source, profile / file_name)
                (profile / file_name).chmod(0o600)
        offices.append(plan)
        if plan.mode == "local":
            (out / f"{plan.tenant}.jurisync").unlink(missing_ok=True)  # a bundle from before the switch
            say(summary(plan))
            continue
        content_values, content_files = vault_content(plan, values)
        bundle = credentials_bundle.seal(
            content_values,
            passphrase,
            customer=customer,
            files=dict(content_files),
            file_vars={name: name for name in content_files},
            checks=plan.checks,
            servers=plan.connectors,
        )
        write_private(out / f"{plan.tenant}.jurisync", bundle + "\n")
        say(summary(plan, len(content_values), len(content_files)))
    # Offices not exported this time stay in the plan as they were.
    merged = {**previous, **{plan.tenant: asdict(plan) for plan in offices}}
    plan_text = json.dumps({"created": int(time.time()), "offices": [merged[key] for key in sorted(merged)]}, indent=2)
    write_private(out / PLAN, plan_text + "\n")
    say(f"Plano: {out / PLAN} ({len(merged)} escritório(s)); senha dos pacotes em {passphrase_file} (não impressa)")
    return offices


def summary(plan: OfficePlan, values: int | None = None, files: int | None = None) -> str:
    if plan.mode == "local":
        return (
            f"{plan.tenant}: só local ({plan.reason}): {len(plan.skipped)} portal(is) ficam na instalação do escritório"
        )
    pieces = [f"{plan.tenant}: {len([key for key in plan.portals if key not in SERVICES])} portal(is)"]
    services = [key for key in plan.portals if key in SERVICES]
    if services:
        pieces.append("+ " + ", ".join(services))
    pieces.append(f"| conectores {','.join(plan.connectors)} ({' '.join(plan.endpoints)})")
    if values is not None:
        pieces.append(f"| cofre: {values} nome(s), {files} arquivo(s)")
    lines = [" ".join(pieces)]
    for key, reason in plan.skipped.items():
        lines.append(f"    pulado {key}: {reason}")
    for note in plan.notes:
        lines.append(f"    nota: {note}")
    if plan.renamed:
        lines.append(f"    renomeados: {len(plan.renamed)} nome(s) antigo(s) -> padrão")
    return "\n".join(lines)


class ProvisionStore(Store):
    @contextmanager
    def transaction(self) -> Iterator[None]:
        # add_user uses its own transaction elsewhere and joins the office transaction here.
        with self._lock:
            if self._db.in_transaction:
                yield
            else:
                with super().transaction():
                    yield


def prepare_profile(directory: Path, office: Mapping[str, Any], local: bool) -> dict[Path, bytes]:
    customer = office["customer"]
    target = customers.customer_dir(customer)
    source = directory / "profiles" / customer
    managed = bool(os.environ.get("JURISYNC_CUSTOMERS_DIR"))
    files, tables = {}, {}
    for name in PROFILE_FILES:
        if managed:
            try:
                files[target / name] = (source / name).read_bytes()
            except FileNotFoundError:
                pass
        data = files.get(target / name)
        if data is None:
            try:
                data = (target / name).read_bytes()
            except FileNotFoundError:
                if name == "settings.toml":
                    continue
                if managed:
                    raise
                raise SystemExit(
                    f"Perfil customers/{customer} não existe aqui: defina JURISYNC_CUSTOMERS_DIR (os perfis vão para lá)"
                ) from None
        tables[name] = tomllib.loads(data.decode("utf-8"))
    settings = tables.get("settings.toml", {}).get("hosted", {})
    if settings.get("mode", "hosted") not in customers.HOSTED_MODES:
        raise ValueError(f"{customer}: modo inválido em settings.toml [hosted]")

    setups, _ = customers.validate_profile(customer, tables["portals.toml"])
    if not local and (unknown := set(office["portals"]) - SERVICES.keys() - setups.keys()):
        raise ValueError(f"{customer}: portais do plano ausentes do perfil ({', '.join(sorted(unknown))})")
    return files


def read_bundle(
    directory: Path, tenant: str, customer: str, passphrase: str
) -> tuple[dict[str, str], dict[str, bytes]]:
    opened = credentials_bundle.unseal((directory / f"{tenant}.jurisync").read_text(encoding="utf-8"), passphrase)
    if opened["customer"] != customer:
        raise SystemExit(f"{tenant}.jurisync é de {opened['customer']}, não de {customer}")
    values = dict(opened["env"])
    files = {}
    for variable, name in opened["file_vars"].items():
        values.pop(variable, None)
        files[variable] = opened["files"][name]
    return values, files


def write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _restore_file(backup, path):
    os.replace(backup, path)
    # The rename can be a no-op when the failed write left the original link in place.
    backup.unlink(missing_ok=True)


def remember_file(undo: ExitStack, backups: list[Path], path: Path) -> None:
    backup = path.with_name(f".{path.name}.{secrets.token_hex(8)}.bak")
    try:
        os.link(path, backup)
    except FileNotFoundError:
        undo.callback(path.unlink, missing_ok=True)
    else:
        undo.callback(_restore_file, backup, path)
        backups.append(backup)


def apply(
    directory: str | Path,
    passphrase_file: str | Path,
    *,
    only: Collection[str] | None = None,
    user_passwords: str | Path | None = None,
    replace_renewed: bool = False,
    say: Callable[[str], None] = print,
) -> None:
    from jurisync.hosted import cli

    directory = Path(directory).expanduser()
    plan = json.loads((directory / PLAN).read_text(encoding="utf-8"))
    passphrase = rollout_passphrase(passphrase_file, create=False)
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    user_passwords = Path(user_passwords or cli.data_dir() / f"new-user-passwords-{stamp}.txt").expanduser()
    if user_passwords.exists():
        raise SystemExit(f"{user_passwords} já existe: entregue e apague as senhas anteriores ou escolha outro arquivo")

    offices = [office for office in plan["offices"] if not only or office["tenant"] in only]
    for office in offices:
        require_tenant_id(office["tenant"])
    prepared = []
    for office in offices:
        tenant, customer = office["tenant"], office["customer"]
        mode = office.get("mode", "hosted")
        if mode not in customers.HOSTED_MODES:
            raise ValueError(f"{tenant}: modo inválido no plano")
        local = mode == "local"
        if not isinstance(office["name"], str) or (
            not local and any(connector not in SYSTEM_ORDER for connector in office["connectors"])
        ):
            raise ValueError(f"{tenant}: nome ou conectores inválidos no plano")
        users = [] if local else [email.strip().lower() for email in office.get("users", [])]
        bundle = None if local else read_bundle(directory, tenant, customer, passphrase)
        prepared.append((office, prepare_profile(directory, office, local), bundle, users))

    with ProvisionStore(cli.data_dir() / "store.sqlite") as store:
        vault = cli.open_vault()
        for office in offices:
            store.require_available_tenant_id(office["tenant"])
        created_users = []
        try:
            for office, profile, bundle, users in prepared:
                tenant = office["tenant"]
                notes, new_users, backups, changed = [], [], [], None
                with vault.locked(tenant), ExitStack() as undo:
                    with store.transaction():
                        store.require_available_tenant_id(tenant)
                        for path, data in profile.items():
                            if not path.parent.exists():
                                path.parent.mkdir(parents=True)
                                undo.callback(path.parent.rmdir)
                            remember_file(undo, backups, path)
                            write_atomic(path, data)
                        if profile:
                            notes.append(f"{tenant}: perfil instalado em {customers.customer_dir(office['customer'])}")
                        install_office(store, office, bundle is None, notes.append)
                        remember_file(undo, backups, vault._path(tenant))
                        if bundle is None:
                            clear_local_access(store, vault, office, notes.append)
                        else:
                            values, files = bundle
                            changed = replace_vault(
                                store,
                                vault,
                                tenant,
                                values,
                                files,
                                office["portals"],
                                office["customer"],
                                notes.append,
                                replace_renewed,
                                locked=True,
                            )
                            for email in users:
                                if store.user_tenant(email) is not None:
                                    continue
                                password = secrets.token_urlsafe(15)
                                store.add_user(email, tenant, password)
                                store.log(tenant, "operador", "usuário criado", email)
                                new_users.append(f"{email}\t{tenant}\t{password}")
                                notes.append(f"{tenant}: usuário {email} criado")
                            for key, reason in office.get("skipped", {}).items():
                                notes.append(f"{tenant}: {key} fora do servidor ({reason})")
                        if new_users:
                            if user_passwords.exists() and not created_users:
                                raise SystemExit(f"{user_passwords} já existe")
                            remember_file(undo, backups, user_passwords)
                            write_atomic(user_passwords, ("\n".join(created_users + new_users) + "\n").encode("utf-8"))
                    undo.pop_all()
                    created_users.extend(new_users)
                    for backup in backups:
                        backup.unlink(missing_ok=True)
                if changed is not None:
                    cli.forget_changed_sessions(cast(Tenant, store.tenant(tenant)), *changed)
                for note in notes:
                    say(note)
        finally:
            if created_users:
                say(
                    f"Senhas iniciais dos {len(created_users)} usuário(s) novos em {user_passwords} (0600, não impressas)"
                )
                say("Entregue as senhas por outro canal e apague o arquivo em seguida.")
        say(
            "Próximo passo, um login por portal: jurisync-hosted portal check <escritório> <portal> (lista em plan.json)"
        )


def install_office(store: Store, office: Mapping[str, Any], local: bool, say: Callable[[str], None]) -> None:
    tenant, customer = office["tenant"], office["customer"]
    connectors = () if local else office["connectors"]
    mode, reason = ("local", office.get("reason", "")) if local else ("hosted", "")
    exists = store.tenant(tenant) is not None
    if exists:
        store.update_tenant(tenant, name=office["name"], connectors=connectors, mode=mode, reason=reason)
    else:
        store.add_tenant(tenant, office["name"], customer=customer, connectors=connectors, mode=mode, reason=reason)
    if local and exists:
        say(f"{tenant}: agora só local ({reason}); conectores removidos")
    elif local:
        say(f"{tenant}: registrado como só local ({reason}); nada é servido")
    else:
        action = "conectores atualizados" if exists else "escritório criado"
        say(f"{tenant}: {action} ({', '.join(connectors)})")


def replace_vault(
    store: Store,
    vault: Vault,
    tenant: str,
    values: Mapping[str, str],
    files: dict[str, bytes],
    portal_keys: Collection[str],
    customer: str,
    say: Callable[[str], None],
    replace_renewed: bool = False,
    *,
    locked: bool = False,
) -> tuple[tuple[dict[str, str], dict[str, bytes]], tuple[dict[str, str], dict[str, bytes]]]:
    """The office's vault becomes the bundle: names the plan dropped go, the values the server renews stay (the
    bundle's copy is the office machine's, older; ``replace_renewed`` takes it anyway)."""
    from jurisync.hosted import cli

    with nullcontext() if locked else vault.locked(tenant):
        current_values, current_files = vault.get(tenant)
        values = cli.keep_renewed(current_values, values, replace_renewed)
        removed = sorted((set(current_values) - set(values)) | (set(current_files) - set(files)))
        vault.put(tenant, values, files)
    changed = (current_values, current_files), (values, files)
    if not locked:
        cli.forget_changed_sessions(cast(Tenant, store.tenant(tenant)), *changed)
    store.log(tenant, "operador", "credenciais importadas", ", ".join(sorted(values) + sorted(files)))
    say(f"{tenant}: {len(values)} valor(es) e {len(files)} arquivo(s) gravados no cofre.")
    if removed:
        store.log(tenant, "operador", "credenciais removidas", ", ".join(removed))
        say(f"{tenant}: removidos do cofre: {', '.join(removed)}")
    for portal in sorted(set(store.checks(tenant)) - set(portal_keys)):
        store.forget_check(tenant, portal)
        say(f"{tenant}: teste de login de {portal} apagado (portal fora do plano)")
    for portal, groups in cli.missing_groups(portal_keys, customer, values, files).items():
        say(f"Atenção: {portal} ainda precisa de {', '.join(groups)}")
    return changed


def clear_local_access(store: Store, vault: Vault, office: Mapping[str, Any], say: Callable[[str], None]) -> None:
    tenant, reason = office["tenant"], office.get("reason", "")
    if vault.names(tenant) != ([], []):
        vault.delete(tenant)
        say(f"{tenant}: credenciais apagadas do cofre")
    for portal in sorted(store.checks(tenant)):
        store.forget_check(tenant, portal)
    for row in store.users(tenant):
        store.remove_user(row["email"])
        say(f"{tenant}: usuário {row['email']} removido")
    store.log(tenant, "operador", "escritório só local", reason)
