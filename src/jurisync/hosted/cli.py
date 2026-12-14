"""jurisync-hosted: run the hosted server and manage its offices, users and vault.

    jurisync-hosted init                                         # new data dir; prints a vault key to keep safe
    jurisync-hosted tenant add escritorio-teste --name "Escritório Teste" --customer victor
    jurisync-hosted secrets import-bundle escritorio-teste victor.jurisync --portal trf5-1g --check
    jurisync-hosted secrets list escritorio-teste                # names only, never values
    jurisync-hosted user add pessoa@escritorio.com.br --tenant escritorio-teste
    jurisync-hosted serve --base-url https://mcp.exemplo.com.br --port 8080
    jurisync-hosted calls escritorio-teste --limit 50           # tool calls: who, which tool, result; no arguments
    jurisync-hosted portal throttle status                       # paced courts: cooldown, requests in the last hour
    jurisync-hosted portal throttle set trt1-1g --until 2026-12-15T14:00:00-03:00   # nothing goes there until then
    jurisync-hosted portal throttle clear trt1-1g
    jurisync-hosted provision export --out ~/rollout --passphrase-file ~/.config/jurisync/rollout.passphrase
    jurisync-hosted provision apply ~/rollout --passphrase-file /root/rollout.passphrase   # on the server

State lives in JURISYNC_HOSTED_DIR (default ~/.local/share/jurisync/hosted): ``store.sqlite`` and ``vault/``. The vault
key is read from JURISYNC_VAULT_KEY. The rotation CLI exports a credential only to its explicit output file.
Portal credentials come in only as an encrypted bundle
(``jurisync-setup export``) or, later, from the office's own page; none is typed here or printed.
"""

import argparse
import datetime
import getpass
import io
import json
import logging
import os
import sys
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path

import pyotp
from cryptography.exceptions import InvalidTag

from jurisync import customers, portals, registry
from jurisync.core import remoteid
from jurisync.hosted import access
from jurisync.hosted import provision as provisioning
from jurisync.hosted.store import FILING_REFERENCE, Store, Tenant
from jurisync.hosted.vault import Vault, generate_key, require_tenant_id
from jurisync.install import credentials_bundle
from jurisync.install.setup import is_file_variable  # a file on the importing machine; its bytes go into the vault
from jurisync.paths import user_data


def data_dir() -> Path:
    return user_data("hosted", "JURISYNC_HOSTED_DIR")


def open_store() -> Store:
    return Store(data_dir() / "store.sqlite")


def open_vault() -> Vault:
    return Vault.from_config(data_dir() / "vault")


def user_mfa(args: argparse.Namespace, say: Callable[[str], None], ask_secret: Callable[[str], str]) -> None:
    email = args.email.strip().lower()
    try:
        with open_store() as store:
            if args.action == "mfa-reset":
                store.reset_mfa(email)
                say("MFA redefinido. Os códigos de recuperação e as conexões anteriores foram revogados.")
                return
            if say is print and (not sys.stdin.isatty() or not sys.stdout.isatty()):
                raise ValueError("Use um terminal interativo para cadastrar MFA")
            enrollment = store.mfa_enrollment(email)
            secret = pyotp.random_base32()
            say("Adicione este URI ao autenticador da pessoa. Ele será exibido uma única vez.")
            say(pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="Jurisync"))
            codes = store.enroll_mfa(email, enrollment, secret, ask_secret("Código do autenticador: "))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    say("Guarde estes oito códigos de recuperação em local seguro. Cada um pode ser usado uma vez.")
    for code in codes:
        say(code)


def _rotation_map(path, description):
    if not path:
        return {}
    mapping = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(mapping, dict) or not all(
        FILING_REFERENCE.fullmatch(job_id) and isinstance(value, str) and value for job_id, value in mapping.items()
    ):
        raise ValueError(f"O mapa deve ser um objeto JSON de IDs de job para {description}")
    return mapping


def vault_rotation(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    vault = open_vault()
    if args.action != "prepare" and not vault.has_old_keys:
        raise ValueError("Instale a credencial gerada por 'vault prepare' antes de rotacionar")
    with open_store() as store:
        if args.action == "rotate":
            process_map = _rotation_map(args.process_map, "números originais")
            author_map = _rotation_map(args.author_map, "identificadores originais dos autores")
            pending = []
            for tenant in sorted(store.vault_tenants() | vault.entries()):
                try:
                    store.rotate_vault_tenant(vault, tenant, process_map, author_map=author_map)
                except ValueError as error:
                    pending.append(tenant)
                    say(f"{tenant}: {error}")
                except InvalidTag:
                    pending.append(tenant)
                    say(f"{tenant}: um segredo no banco não abre com as chaves configuradas")
                else:
                    say(f"{tenant}: rotação concluída.")
            if pending:
                raise ValueError("Rotação pendente para: " + ", ".join(pending))
            return
        retire = args.action == "retire"
        if retire and store.vault_confirmations_pending(vault):
            raise ValueError(
                "Há confirmações de protocolo válidas com a chave anterior. Aguarde o vencimento (até 5 min)."
            )
        if retire and (
            store.vault_rotation_pending(vault) or any(vault.entry_needs_rotation(tenant) for tenant in vault.entries())
        ):
            raise ValueError("Há segredos com a chave anterior. Execute 'vault rotate' novamente.")
        if retire:
            ledger = access.StoredRefusals(store, vault)
            for tenant in store.vault_tenants():
                ledger.reseal_tenant(tenant)
        config = vault.rotation_config(retire=retire)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(config + "\n")
        output.flush()
        os.fsync(output.fileno())
    say("Credencial gravada no arquivo indicado.")


def qr_text(raw: bytes) -> str:
    from jurisync.install.setup import qr_text as decode

    return decode(io.BytesIO(raw))


# Services outside the portal registry and the names their connectors read.
SERVICE_NAMES = {
    name: {*registry.get(name).login, *registry.get(name).settings, registry.get(name).write_grant} - {""}
    for name in registry.SERVICES
}
# Never stored for an office: PJe draft writes stay off on the server, and an A3 token (its PIN, the switch that sends
# a portal to it) only works on the machine where it is plugged in. The one exception is an office whose Certisign cloud
# A3 the server signs (settings.toml [hosted] a3 = "remoteid"): its certificate's PIN goes to its vault.
NEVER_HOSTED = ("PJE_ALLOW_DRAFT_WRITES",)
NEVER_HOSTED_SUFFIXES = ("_A3_PIN",)
# PJE_AUTH, EPROC_AUTH and <PREFIX>_AUTH: "a3" is that switch; any other value picks a login the server can do
# (TJMG_JPE_2G_AUTH=certificado) and is stored like the other per-portal settings.
AUTH_SUFFIX = "_AUTH"


def never_hosted(name: str, value: str = "", *, cloud_a3: bool = False) -> bool:
    """Whether ``name`` stays out of the vault. ``cloud_a3``: the office opted in to the server's cloud A3."""
    if name.endswith(AUTH_SUFFIX):
        return value.strip().lower() == "a3"
    if cloud_a3 and name == remoteid.PIN:
        return False
    return name in NEVER_HOSTED or name.endswith(NEVER_HOSTED_SUFFIXES)


def wanted_names(portal_keys: Collection[str], customer: str) -> set[str]:
    """The secret names the given portals read, from the customer's portals.toml, plus pinned settings."""
    names = set()
    for key in [key for key in portal_keys if key in SERVICE_NAMES]:
        names |= SERVICE_NAMES[key]
    portal_keys = [key for key in portal_keys if key not in SERVICE_NAMES]
    if not customer:
        # No customer profile: every variable the portal registry gives this portal, plus the office's A1.
        for key in portal_keys:
            names |= access.portal_names(portals.get(key)) | {access.A1_FILE, access.A1_PIN}
        return names
    setups = customers.load_setup(customer)
    for key in portal_keys:
        setup = setups.get(key)
        if setup is None:
            raise ValueError(f"{key} is not declared in customers/{customer}/portals.toml")
        if setup.method == customers.PUBLIC:
            continue  # no login: nothing of it is stored
        for group in provisioning.required_groups(setup):
            names.update(name.strip() for name in group.split("|"))
        # Fields a profile may leave undeclared but the login reads (wesley's TRF1 takes PJE_1G_2FA_DATA).
        config = portals.get(key)
        names |= access.portal_names(config)
        if setup.method.startswith("certificate"):
            # A certificate login may use the system's own A1 or fall back to the shared A1/PIN
            # (core.certificate.credential_names), even when [env] or secrets omits PJE_A1_*.
            system = config.system.upper()
            names |= {f"{system}_A1_P12", f"{system}_A1_PIN", access.A1_FILE, access.A1_PIN}
        if provisioning.is_a3(setup) and customers.hosted_cloud_a3(customer):
            # The server signs this office's cloud A3: its certificate (serial) and PIN (core.remoteid).
            names |= {remoteid.PIN, remoteid.CHOSEN_CERTIFICATE}
    if portal_keys:
        # The office-wide names of [env] (the A1 certificate, a CPF): a service's own names only with that service.
        required, optional = customers.extra_variables(customer)
        names |= {
            name
            for name in [*required, *optional]
            if not any(name in service_names for service_names in SERVICE_NAMES.values())
        }
    public = public_portal_name(customer)
    return {name for name in names if not public(name)}


def public_portals(customer: str) -> set[str]:
    """The portals ``customer`` declares without a login (method "public")."""
    setups = customers.load_setup(customer) if customer else {}
    return {key for key, setup in setups.items() if setup.method == customers.PUBLIC}


def public_portal_name(customer: str) -> Callable[[str], bool]:
    """A test of whether a variable configures only portals the customer declares without a login (method
    "public"): their user, password, certificate, PIN or TOTP, under the portal's prefix or its system's
    (``ESAJ_A1_P12``), even when [env] lists it or it is a per-portal setting (``TJSP_ESAJ_CERT``), never goes to the
    vault. With no portal logging in with a certificate, the shared A1 (``PJE_A1_P12`` and its PIN) has no reader
    either. The A1 a system has for itself (``ESAJ_A1_P12`` and its PIN) stays only while a portal of that system logs
    in with a certificate (the connector's rule, ``esaj.cas.uses_password``: a declared ``certificate_*`` method), even
    if a password portal still lists it in ``secrets``. Any portal logging in with a certificate also keeps the shared
    A1 (``PJE_A1_P12`` and ``PJE_A1_PIN``), which ``core.certificate.credential_names`` falls back to. A name a portal
    with a login also reads stays."""
    public, logins, public_prefixes, login_prefixes = set(), set(), set(), set()
    public_systems, certificate_systems = set(), set()
    setups = customers.load_setup(customer) if customer else {}
    for key, setup in setups.items():
        config = portals.get(key)
        system = config.system.upper()
        names = access.portal_names(config) | {name.strip() for group in setup.secrets for name in group.split("|")}
        prefixes = {*config.env_prefixes, f"{system}_"}
        if setup.method == customers.PUBLIC:
            public, public_prefixes = public | names, public_prefixes | prefixes
            public_systems.add(system)
        else:
            logins, login_prefixes = logins | names, login_prefixes | prefixes
            if setup.method.startswith("certificate"):
                certificate_systems.add(system)
                logins |= {f"{system}_A1_P12", f"{system}_A1_PIN", access.A1_FILE, access.A1_PIN}
    unused_a1 = {
        name
        for system in public_systems - certificate_systems
        if system != "PJE" or not certificate_systems
        for name in (f"{system}_A1_P12", f"{system}_A1_PIN")
    }
    if public and not certificate_systems:
        unused_a1 |= {access.A1_FILE, access.A1_PIN}
    logins -= unused_a1
    public = (public - logins) | unused_a1
    public_prefixes = tuple(public_prefixes - login_prefixes)
    login_prefixes = tuple(login_prefixes)

    def test(name):
        if name in logins:
            return False
        return name in public or (name.startswith(public_prefixes) and not name.startswith(login_prefixes))

    return test


# Per-portal settings that go with the secrets: login method and route, the TOTP profile chosen at setup, the cache
# identity, the eproc user profile (OAB registration) picked after login.
SETTING_SUFFIXES = (
    "_CERT",
    AUTH_SUFFIX,
    "_OTP_PROFILE_MATCH",
    "_OTP_PROFILE_INDEX",
    "_SESSION_ACCOUNT",
    "_USER_PROFILE",
)


def normalize(
    values: Mapping[str, str],
    files: Mapping[str, bytes],
    wanted: Collection[str] | None = None,
    refused: Callable[[str], bool] | None = None,
    *,
    cloud_a3: bool = False,
) -> tuple[dict[str, str], dict[str, bytes]]:
    """Turn a local env (values + files) into vault content: QR images become TOTP text, file paths become bytes.
    ``refused`` (a test on the name) drops a name before anything is read, the per-portal settings too. ``cloud_a3``:
    the office opted in to the server's cloud A3, whose PIN is kept (``never_hosted``)."""
    out_values, out_files = {}, {}
    for name, value in values.items():
        if never_hosted(name, value, cloud_a3=cloud_a3) or (refused is not None and refused(name)):
            continue
        if wanted is not None and name not in wanted and not name.endswith(SETTING_SUFFIXES):
            continue
        if name.endswith("_2FA_QR"):
            raw = files.get(name)
            if raw is None:
                raw = Path(value).expanduser().read_bytes()
            out_values[name.removesuffix("_QR") + "_DATA"] = qr_text(raw)
        elif is_file_variable(name):
            out_files[name] = files[name] if name in files else Path(value.strip('"')).expanduser().read_bytes()
        else:
            out_values[name] = value
    return out_values, out_files


def missing_groups(
    portal_keys: Iterable[str] | None, customer: str, values: Iterable[str], files: Iterable[str]
) -> dict[str, list[str]]:
    """Per portal, the secret groups (``A|B``) with no member stored; QR names count as their _DATA form."""
    if not portal_keys or not customer:
        return {}
    present = set(values) | set(files)
    setups = customers.load_setup(customer)
    missing = {}
    for key in [key for key in portal_keys if key not in SERVICE_NAMES]:
        for group in provisioning.required_groups(setups[key]):
            names = [name.strip() for name in group.split("|")]
            if not any(name in present or name.removesuffix("_QR") + "_DATA" in present for name in names):
                missing.setdefault(key, []).append(group)
    return missing


def import_bundle(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    with open_store() as store:
        vault = open_vault()
        tenant = require_existing(store, args.tenant)
        if tenant["mode"] == "local":
            raise SystemExit(f"{tenant['id']} usa a instalação local ({tenant['reason']}): nada vai para o cofre")
        if args.passphrase_file:
            passphrase = Path(args.passphrase_file).expanduser().read_text(encoding="utf-8").strip()
        else:
            passphrase = getpass.getpass("Senha do pacote: ")
        opened = credentials_bundle.unseal(Path(args.bundle).read_text(encoding="utf-8"), passphrase)
        values = dict(opened["env"])
        files = {}
        for variable, name in opened["file_vars"].items():
            values[variable] = name
            files[variable] = opened["files"][name]
        wanted = wanted_names(args.portal, tenant["customer"]) if args.portal else None
        # Nothing of a portal declared without a login, with or without --portal: not from the bundle, and what the
        # vault kept of it from an earlier login goes.
        public = public_portal_name(tenant["customer"])
        merge(
            vault,
            tenant,
            *normalize(values, files, wanted, public, cloud_a3=customers.hosted_cloud_a3(tenant["customer"])),
            say,
            dropped=public,
            portal_keys=args.portal,
            check=args.check,
            store=store,
            replace_renewed=args.replace_renewed,
        )


def keep_renewed(current: Mapping[str, str], values: Mapping[str, str], replace: bool = False) -> dict[str, str]:
    """``values`` with the vault's ``current`` value of each name the server renews (ADVBOX device id): a bundle
    carries the one the office's machine had, older than the server's. ``replace`` keeps the bundle's."""
    if replace:
        return dict(values)
    return {**values, **{name: current[name] for name in access.SERVER_RENEWED if current.get(name)}}


def forget_changed_sessions(
    office: Tenant,
    before: tuple[Mapping[str, str], Mapping[str, bytes]],
    after: tuple[Mapping[str, str], Mapping[str, bytes]],
) -> None:
    """Drop the session a login keeps on disk (tjnet) when the import changed that portal's credentials. Both
    accounts' files go, the one before the change and the one after: a new CPF must not leave the old one's session
    behind, nor open an old session of its own. ``before``/``after`` are ``(values, files)`` of the vault."""
    for key in portals.keys("tjnet"):
        names = access.portal_names(portals.get(key))
        if any(before[0].get(name) != after[0].get(name) for name in names):
            for values, files in (before, after):
                with access.tenant_scope(office, values, files):
                    access.forget(key)


def merge(
    vault: Vault,
    office: Tenant,
    values: Mapping[str, str],
    files: Mapping[str, bytes],
    say: Callable[[str], None],
    *,
    portal_keys: Collection[str] | None = None,
    check: bool = False,
    store: Store | None = None,
    replace_renewed: bool = False,
    dropped: Callable[[str], bool] | None = None,
) -> None:
    """Add ``values``/``files`` to the office's vault (a store row); with ``check``, only after each login gets in.
    ``dropped`` (a test on the name, ``public_portal_name``) removes from the vault what an earlier import stored for
    a portal now declared without a login: an office that moved to the public consultation keeps no old password."""
    tenant, customer = office["id"], office["customer"]
    current_values, current_files = vault.get(tenant)
    values = keep_renewed(current_values, values, replace_renewed)
    current_values.update(values)
    current_files.update(files)
    if check:
        public = public_portals(customer)
        for key in [key for key in portal_keys or () if key in public]:
            say(f"{key}: sem login (só a consulta pública), nada a validar")
        targets = [key for key in portal_keys or () if key in access.check_targets() and key not in public]
        if not targets and any(key in public for key in portal_keys or ()):
            check = False
    if check:
        if not targets:
            raise SystemExit(
                f"--check precisa de --portal com ao menos um portal ou serviço ({', '.join(SERVICE_NAMES)})"
            )
        # Not yet the office's credentials: the check stays out of the server's refused logins (no vault given).
        failed = [key for key in targets if not run_check(store, office, key, current_values, current_files, say)]
        if failed:
            raise SystemExit(f"Nada foi gravado: o login falhou em {', '.join(failed)}")
    with vault.locked(tenant):
        # Read again under the lock: the logins above take minutes, and the server may have renewed a value meanwhile.
        current_values, current_files = vault.get(tenant)
        before = (dict(current_values), dict(current_files))
        values = keep_renewed(current_values, values, replace_renewed)
        current_values.update(values)
        current_files.update(files)
        removed = sorted(name for name in [*current_values, *current_files] if dropped is not None and dropped(name))
        for name in removed:
            current_values.pop(name, None)
            current_files.pop(name, None)
        vault.put(tenant, current_values, current_files)
    forget_changed_sessions(office, before, (current_values, current_files))
    if store is not None:
        store.log(tenant, "operador", "credenciais importadas", ", ".join(sorted(values) + sorted(files)))
        if removed:
            store.log(tenant, "operador", "credenciais removidas", ", ".join(removed))
    if removed:
        say(f"{tenant}: removidos do cofre (portal sem login): {', '.join(removed)}")
    say(f"{tenant}: {len(values)} valor(es) e {len(files)} arquivo(s) gravados no cofre.")
    say("Nomes no cofre: " + ", ".join(sorted(current_values) + sorted(current_files)))
    for portal, groups in missing_groups(portal_keys, customer, current_values, current_files).items():
        say(f"Atenção: {portal} ainda precisa de {', '.join(groups)}")


def run_check(
    store: Store | None,
    office: Tenant,
    portal: str,
    values: Mapping[str, str],
    files: Mapping[str, bytes],
    say: Callable[[str], None],
    ask_code: Callable[[tuple[str, ...]], str | None] | None = None,
    vault: Vault | None = None,
    no_wait: bool = False,
) -> bool:
    """Log in to one portal or service with these vault credentials, read as the server reads them; record and print
    the result. ``office`` is the store row; ``ask_code`` answers a code the login mails (``access.check``). With the
    ``vault`` (the credentials are the ones stored in it) the check shares the server's state of refused logins: it
    is not sent when those credentials spent the portal's budget of wrong answers, a refusal counts for the server
    too, and a login that gets in starts the server's count again. ``no_wait`` is the operator's own decision to try
    now: the count of refused logins of this portal is dropped first."""
    from jurisync.core import session_pool
    from jurisync.core.mcp import sanitize_diagnostics
    from jurisync.core.session_pool import EXPLANATIONS, login_reason

    tenant = office["id"]
    say(f"Testando o login em {portal}...")
    shared = access.stored_refusals(store, vault) if store is not None and vault is not None else nullcontext()
    # The test goes out by the server's address: it spends the paced courts' budget and respects their cooldown.
    paced = access.stored_throttle(store) if store is not None else nullcontext()
    try:
        with access.tenant_scope(office, values, files), shared, paced:
            if no_wait:
                session_pool.forget_refusals(portal)
            access.check(portal, **({"ask_code": ask_code} if ask_code else {}))
    except Exception as error:  # noqa: BLE001 - any portal failure is reported, never raised to the operator
        reason = login_reason(error)
        message = f"[{reason}] {sanitize_diagnostics(error) or type(error).__name__}"
        later = (
            "; novas tentativas com esta credencial estão suspensas para o tribunal não travar a conta: uma credencial "
            "nova libera na hora (ou --no-wait, por sua conta)"
            if getattr(error, "suspended", False)
            else ""
        )
        say(f"{portal}: o login falhou: {EXPLANATIONS[reason]} ({message}){later}")
        if store is not None:
            store.save_check(tenant, portal, False, message)
            store.log(tenant, "operador", "teste de login falhou", f"{portal}: {message}")
        return False
    say(f"{portal}: login OK")
    if store is not None:
        store.save_check(tenant, portal, True, "login OK")
        store.log(tenant, "operador", "teste de login OK", portal)
    return True


def forget(office: Tenant, values: Mapping[str, str], files: Mapping[str, bytes], portal_keys: Iterable[str]) -> None:
    with access.tenant_scope(office, values, files):
        for key in portal_keys:
            access.forget(key)


def certificate_remove(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    with open_store() as store:
        vault = open_vault()
        office = require_existing(store, args.tenant)
        tenant = office["id"]
        with vault.locked(tenant):
            values, files = vault.get(tenant)
            # The A1 also logs in to Eproc, e-SAJ, Projudi, STJ: every portal's login and cookie cache goes.
            forget(office, values, files, access.served_portals())
            # Every A1 goes, also one a system has for itself (ESAJ_A1_P12), with every A1 PIN.
            removed = access.certificate_names(files)
            for name in removed:
                del files[name]
            for name in [name for name in values if name.endswith("_A1_PIN")]:
                del values[name]
            vault.put(tenant, values, files)
        store.log(tenant, "operador", "certificado A1 removido", ", ".join(removed))
        say(f"Certificado removido do cofre de {tenant}" + (f" ({', '.join(removed)})." if removed else "."))


def portal_list(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    with open_store() as store:
        vault = open_vault()
        office = require_existing(store, args.tenant)
        tenant = office["id"]
        if office["mode"] == "local":
            say(f"{tenant}: só local ({office['reason'] or 'instalação local'}); nenhum portal no servidor")
            return
        stored, files = vault.get(tenant)
        values = access.tenant_values(office, stored)  # the state the server logs in with
        found = access.certificates(values, files)
        for name, info in found:
            label = "Certificado A1" + ("" if name == access.A1_FILE else f" ({name})")
            say(f"{label}: " + (f"{info.holder}, válido até {info.expires}" if info else "não abre com o PIN do cofre"))
        if not found:
            say("Certificado A1: não cadastrado")
        checks = store.checks(tenant)
        methods = {
            access.PASSWORD: "login com senha",
            access.CERTIFICATE: "certificado A1",
            access.A3: "certificado A3",
            customers.PUBLIC: "consulta pública",
            None: "-",
        }

        def result(key):
            check = checks.get(key)
            return "não testado" if check is None else ("OK" if check["ok"] else f"falhou: {check['message']}")

        listed = office_portals(office, values, checks)
        offered = served_now(office, stored, files, listed)
        with access.tenant_scope(office, stored, files):
            for key in listed:
                config = portals.get(key)
                state = access.scoped_portal_state(config)
                authenticator = "sim" if state.has_authenticator else "não"
                status = result(key)
                if key not in offered:
                    status = "não oferecido: falta login no cofre" + (
                        "" if key not in checks else f" (último teste: {status})"
                    )
                say(
                    f"{key:<16} {registry.label(config.system):<9} {methods[state.method]:<16} 2FA={authenticator:<4} "
                    + status
                )
        for service in registry.SERVICES:
            if all(values.get(name) for name in registry.get(service).login):
                device = registry.get(service).device
                status = result(service)
                if device and not values.get(device):
                    status = provisioning.NO_DEVICE + ("" if service not in checks else f" (último teste: {status})")
                say(f"{service:<16} {registry.label(service):<9} {methods[access.PASSWORD]:<16} {'':<9}{status}")


def served_now(
    office: Tenant, values: Mapping[str, str], files: Mapping[str, bytes], keys: Collection[str]
) -> set[str]:
    """Which of ``keys`` the server offers this office right now (its profile and the login in its vault)."""
    with access.tenant_scope(office, values, files):
        offered = {name: access.offered_portals(name) for name in {portals.get(key).system for key in keys}}
    return {key for key in keys if key in (offered[portals.get(key).system] or ())}


def office_portals(office: Tenant, values: Mapping[str, str], checks: Collection[str] = ()) -> list[str]:
    """The office's portals: its customer profile's, else those with a value in its vault or a login check."""
    served = access.served_portals()
    if office["customer"] and (customers.customer_dir(office["customer"]) / "portals.toml").is_file():
        return [key for key in customers.load_setup(office["customer"]) if key in served]
    present = {name for name, value in values.items() if value}
    return [key for key in served if key in checks or access.portal_names(portals.get(key)) & present]


def portal_check(args: argparse.Namespace, say: Callable[[str], None], ask: Callable[[str], str] | None = None) -> None:
    """``ask`` (a terminal's ``input``) reads the code a login mails to the lawyer; the code is never recorded."""

    def ask_code(emails):
        assert ask is not None  # handed on only when there is someone to ask
        return ask(f"Código enviado para {', '.join(emails)} (vazio para desistir): ").strip()

    with open_store() as store:
        vault = open_vault()
        office = require_existing(store, args.tenant)
        values, files = vault.get(office["id"])
        if not run_check(
            store, office, args.portal, values, files, say, ask_code if ask else None, vault, args.no_wait
        ):
            raise SystemExit(1)


def cloud_a3(args: argparse.Namespace, say: Callable[[str], None], ask_secret: Callable[[str], str]) -> None:
    """The office's Certisign cloud A3 on this server (``core.remoteid``): its session (``estado``), a new one with the
    e-Token code typed here (``autorizar``, never echoed or recorded), or the end of the block a refusal left
    (``liberar``, once the PIN in the vault was checked)."""
    from jurisync.core import errors
    from jurisync.core.mcp import sanitize_diagnostics

    tenant = require_tenant_id(args.tenant)
    if args.action == "liberar":
        with open_store() as store:
            require_existing(store, tenant)
            released = remoteid.release(tenant)
            if released:
                store.log(tenant, "operador", "A3 em nuvem liberado após recusa")
        say(
            "Liberado: a próxima autorização volta a enviar o PIN." if released else "Nada a liberar: não havia recusa."
        )
        return
    with open_store() as store:
        vault = open_vault()
        office = require_existing(store, tenant)
        values, files = vault.get(tenant)
        try:
            with access.tenant_scope(office, values, files):
                if args.action == "estado":
                    result = remoteid.status()
                else:
                    result = remoteid.authorize(ask_secret("Código do e-Token (app da Certisign): "))
                    store.log(tenant, "operador", "A3 em nuvem autorizado", f"sessão até {result['until']}")
        except Exception as error:  # noqa: BLE001 - reported to the operator in the errors format, never raised
            problem = errors.describe(error) or errors.UNEXPECTED
            raise SystemExit(
                f"[{problem.code}] {sanitize_diagnostics(problem.message)}\nPróximo passo: {problem.next_step}"
            ) from None
    say(json.dumps(result, ensure_ascii=False))


def portal_remove(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    with open_store() as store:
        vault = open_vault()
        office = require_existing(store, args.tenant)
        tenant = office["id"]
        config = portals.get(args.portal)
        with vault.locked(tenant):
            values, files = vault.get(tenant)
            forget(office, values, files, [config.key])
            vault.put(tenant, access.without_portal(values, config), files)
        store.forget_check(tenant, config.key)
        store.log(tenant, "operador", "acesso ao portal removido", config.key)
        say(f"{config.key}: acesso removido do cofre de {tenant}.")


def throttled_host(target: str) -> str:
    """The paced host a portal key (``trt1-1g``) or a host (``pje.trt1.jus.br``) names."""
    from jurisync.core import throttle

    hosts = throttle.pacer.hosts()
    target = target.strip().lower()
    if target in hosts:
        return target
    try:
        host = portals.get(target).host
    except ValueError:
        host = ""
    if host in hosts:
        return host
    raise SystemExit(f"{target}: não é um tribunal com acesso dosado; dosados: {', '.join(sorted(hosts)) or 'nenhum'}")


def portal_throttle(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    """The paced court hosts (``portals.THROTTLES``): the state the server sees, a cooldown set by hand or cleared."""
    from jurisync.core import throttle

    with open_store() as store, access.stored_throttle(store):
        pacer = throttle.pacer
        if args.throttle_action == "set":
            host = throttled_host(args.target)
            try:
                until = throttle.parse_when(args.until)
            except ValueError:
                raise SystemExit(f"--until inválido: {args.until} (use ISO, ex. 2026-12-15T14:00:00-03:00)") from None
            if until <= pacer.clock():
                raise SystemExit(f"--until já passou: {throttle.when(until)}")
            pacer.set_cooldown(host, throttle.Cooldown(until, pacer.clock(), 0))
            say(f"{host}: nenhuma requisição sai deste servidor até {throttle.when(until)}.")
            return
        if args.throttle_action == "clear":
            host = throttled_host(args.target)
            pacer.set_cooldown(host, None)
            say(f"{host}: pausa removida; o acesso volta a seguir só o ritmo e o limite por hora.")
            return
        hosts = [throttled_host(args.target)] if args.target else sorted(pacer.hosts())
        for host in hosts:
            state = pacer.status(host)
            settings = state["settings"]
            say(
                f"{host} ({state['label']}): uma requisição por vez, {settings.min_interval:g}s entre elas, "
                f"{state['last_hour']}/{settings.hourly_budget} na última hora; pausa de {settings.cooldown_hours:g}h "
                f"após HTTP {'/'.join(map(str, settings.block_statuses))}"
            )
            cooldown = state["cooldown"]
            if cooldown is None:
                say("  sem pausa")
                continue
            cause = f"bloqueio HTTP {cooldown.status}" if cooldown.status else "definida pelo suporte"
            verb = "pausado até" if state["active"] else "pausa encerrada em"
            say(f"  {verb} {throttle.when(cooldown.until)} ({cause} em {throttle.when(cooldown.since)})")


def history(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    with open_store() as store:
        tenant = require_existing(store, args.tenant)["id"]
        for row in store.history(tenant, args.limit):
            moment = datetime.datetime.fromtimestamp(row["at"]).strftime("%d/%m/%Y %H:%M")
            say(f"{moment}  {row['actor']:<10} {row['action']}" + (f": {row['detail']}" if row["detail"] else ""))


def calls(args: argparse.Namespace, say: Callable[[str], None]) -> None:
    with open_store() as store:
        tenant = require_existing(store, args.tenant)["id"]
        for row in store.calls(tenant, args.limit):
            moment = datetime.datetime.fromtimestamp(row["at"]).strftime("%d/%m/%Y %H:%M:%S")
            result = (
                "ok" if row["ok"] else f"erro {row['error']}" + (f" [{row['error_code']}]" if row["error_code"] else "")
            )
            say(f"{moment}  {row['user'] or '-'}  {row['tool']}  {result}  {row['duration_ms']} ms")


def require_existing(store: Store, tenant_id: str) -> Tenant:
    tenant = store.tenant(tenant_id)
    if tenant is None:
        raise SystemExit(f"Escritório {tenant_id} não existe; crie com: jurisync-hosted tenant add {tenant_id}")
    return tenant


def missing_profiles(store: Store) -> list[str]:
    """Offices whose customer profile is not on this machine (JURISYNC_CUSTOMERS_DIR)."""
    return [
        row["id"]
        for row in store.tenants()
        if row["customer"]
        and row["mode"] == "hosted"
        and not (customers.customer_dir(row["customer"]) / "portals.toml").is_file()
    ]


# On SIGTERM (systemctl stop/restart, a deploy) the server stops taking connections and gives the calls in progress
# this long to end before it cancels them; the unit's TimeoutStopSec must be longer.
SHUTDOWN_SECONDS = 90


def shutdown_seconds() -> int:
    try:
        return max(1, int(os.environ.get("JURISYNC_SHUTDOWN_SECONDS") or SHUTDOWN_SECONDS))
    except ValueError:
        return SHUTDOWN_SECONDS


def serve(args: argparse.Namespace) -> None:
    import uvicorn

    from jurisync.core.http import enable_request_logging
    from jurisync.hosted.app import build_app
    from jurisync.hosted.document_uploads import redact_access_log
    from jurisync.hosted.throttle import behind_local_proxy

    with open_store() as store:
        vault = open_vault()
        enable_request_logging(structured=True)
        lacking = missing_profiles(store)
        if lacking:
            # The profile pins per-portal methods (A1 on a password portal) and the office's settings: without it the
            # server would try another login. Install it (provision apply, JURISYNC_CUSTOMERS_DIR) before serving.
            raise SystemExit(f"Perfil customers/<nome>/portals.toml ausente para: {', '.join(lacking)}")
        if args.open_tenant:
            print(
                f"ATENÇÃO: modo de teste sem login. Quem tiver o endereço usa as credenciais de {args.open_tenant}.",
                file=sys.stderr,
            )
        app, closers = build_app(
            args.base_url, store, vault, args.connectors or tuple(registry.CONNECTORS), open_tenant=args.open_tenant
        )
        access_logger = logging.getLogger("uvicorn.access")
        access_logger.addFilter(redact_access_log)
        try:
            # The proxy headers are applied here (behind_local_proxy), keeping the connection's own peer for the
            # sign-in throttle; uvicorn's own copy of that middleware stays off.
            uvicorn.run(
                behind_local_proxy(app),
                host=args.host,
                port=args.port,
                proxy_headers=False,
                timeout_graceful_shutdown=shutdown_seconds(),
            )
        finally:
            access_logger.removeFilter(redact_access_log)
            for close in closers:
                close()


REPLACE_RENEWED_HELP = "grava o ADVBOX_DEVICE_ID do pacote mesmo quando o servidor já renovou o seu"


def main(
    argv: Sequence[str] | None = None,
    *,
    say: Callable[[str], None] = print,
    ask_secret: Callable[[str], str] = getpass.getpass,
    ask: Callable[[str], str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="jurisync-hosted", description="Servidor remoto do Jurisync.")
    commands = parser.add_subparsers(dest="command", required=True)
    metrics = commands.add_parser("metrics", help="resume eventos JSON de chamadas MCP recebidos pela entrada padrão")
    metrics.add_argument("--tenant")
    alerts = commands.add_parser("alerts", help="certificados e recusas registradas, sem tentar login")
    alerts.add_argument("tenant")
    commands.add_parser("init", help="cria a pasta de dados e mostra uma chave nova para o cofre")
    vault = commands.add_parser("vault", help="rotação da chave-mestra").add_subparsers(dest="action", required=True)
    vault.add_parser("prepare", help="gera a chave nova e conserva a anterior para leitura").add_argument(
        "--out", required=True, help="arquivo novo para a credencial (0600)"
    )
    rotate = vault.add_parser("rotate", help="recifra os segredos e atualiza os HMACs por escritório")
    rotate.add_argument("--process-map", help="JSON privado de IDs de jobs legados para os números originais")
    rotate.add_argument("--author-map", help="JSON privado de IDs de jobs legados para os identificadores dos autores")
    vault.add_parser("retire", help="prepara a credencial só com a chave atual após verificar a rotação").add_argument(
        "--out", required=True, help="arquivo novo para a credencial (0600)"
    )

    tenant = commands.add_parser("tenant", help="escritórios").add_subparsers(dest="action", required=True)
    add = tenant.add_parser("add")
    add.add_argument("tenant")
    add.add_argument("--name", required=True)
    add.add_argument("--customer", default="", help="perfil em customers/ (portals.toml, settings.toml)")
    add.add_argument("--connectors", nargs="+", default=["pje"], choices=list(registry.CONNECTORS))
    add.add_argument("--local", metavar="MOTIVO", help="escritório só local (ex. A3): registrado, sem nada servido")
    tenant.add_parser("list")
    set_connectors = tenant.add_parser("connectors", help="troca os conectores do escritório")
    set_connectors.add_argument("tenant")
    set_connectors.add_argument("connectors", nargs="+", choices=list(registry.CONNECTORS))
    remove = tenant.add_parser("remove")
    remove.add_argument("tenant")
    tenant_mfa = tenant.add_parser("mfa", help="define se MFA é obrigatório para todos no escritório")
    tenant_mfa.add_argument("tenant")
    tenant_mfa.add_argument("policy", choices=("required", "optional"))

    secrets = commands.add_parser("secrets", help="credenciais no cofre").add_subparsers(dest="action", required=True)
    from_bundle = secrets.add_parser("import-bundle", help="lê um pacote .jurisync (jurisync-setup export)")
    from_bundle.add_argument("tenant")
    from_bundle.add_argument("bundle")
    from_bundle.add_argument("--portal", nargs="*", choices=access.check_targets())
    from_bundle.add_argument("--check", action="store_true", help="só grava se o login nos portais e serviços entrar")
    from_bundle.add_argument("--passphrase-file", help="arquivo (0600) com a senha do pacote, em vez de digitá-la")
    from_bundle.add_argument("--replace-renewed", action="store_true", help=REPLACE_RENEWED_HELP)
    listing = secrets.add_parser("list")
    listing.add_argument("tenant")

    cert = commands.add_parser("certificate", help="certificado A1 do escritório").add_subparsers(
        dest="action", required=True
    )
    cert.add_parser("remove").add_argument("tenant")

    portal = commands.add_parser("portal", help="acesso do escritório a cada portal").add_subparsers(
        dest="action", required=True
    )
    portal.add_parser("list").add_argument("tenant")
    portal_check_parser = portal.add_parser(
        "check",
        help="testa o login de um portal, advbox ou juridiq; no terminal, pede o código que o portal envia por e-mail",
    )
    portal_check_parser.add_argument("tenant")
    portal_check_parser.add_argument("portal", choices=access.check_targets())
    portal_check_parser.add_argument(
        "--no-wait",
        action="store_true",
        help="tenta agora, mesmo com a credencial suspensa por recusas anteriores (zera a contagem)",
    )
    portal_remove_parser = portal.add_parser("remove")
    portal_remove_parser.add_argument("tenant")
    portal_remove_parser.add_argument("portal", choices=access.served_portals())
    paced = portal.add_parser(
        "throttle", help="tribunais com acesso dosado para todo o servidor: estado, pausa manual e liberação"
    ).add_subparsers(dest="throttle_action", required=True)
    paced.add_parser("status", help="pausa e requisições da última hora").add_argument(
        "target", nargs="?", help="portal (trt1-1g) ou host (pje.trt1.jus.br); padrão: todos os dosados"
    )
    paced_set = paced.add_parser("set", help="nenhuma requisição ao tribunal até --until")
    paced_set.add_argument("target", help="portal (trt1-1g) ou host (pje.trt1.jus.br)")
    paced_set.add_argument("--until", required=True, help="ISO, ex. 2026-12-15T14:00:00-03:00 (sem fuso: Brasília)")
    paced.add_parser("clear", help="remove a pausa do tribunal").add_argument(
        "target", help="portal (trt1-1g) ou host (pje.trt1.jus.br)"
    )

    cloud = commands.add_parser("a3", help="A3 em nuvem da Certisign assinado no servidor (RemoteID-linux)")
    cloud.add_argument("action", choices=("estado", "autorizar", "liberar"))
    cloud.add_argument("tenant")

    log = commands.add_parser("history", help="histórico de alterações do escritório")
    log.add_argument("tenant")
    log.add_argument("--limit", type=int, default=30)

    calls_parser = commands.add_parser("calls", help="chamadas de ferramentas do escritório, sem argumentos")
    calls_parser.add_argument("tenant")
    calls_parser.add_argument("--limit", type=int, default=30)

    user = commands.add_parser("user", help="usuários que entram pelo OAuth").add_subparsers(
        dest="action", required=True
    )
    user_add = user.add_parser("add")
    user_add.add_argument("email")
    user_add.add_argument("--tenant", required=True)
    user_add.add_argument("--admin", action="store_true", help="cadastra como administrador com MFA obrigatório")
    user.add_parser("password", help="troca a senha de um usuário").add_argument("email")
    user_role = user.add_parser("role", help="define o papel do usuário no escritório")
    user_role.add_argument("email")
    user_role.add_argument("role", choices=("admin", "member"))
    user.add_parser("mfa-enroll", help="cadastra o autenticador de um usuário").add_argument("email")
    user.add_parser("mfa-reset", help="redefine o MFA e revoga os acessos de um usuário").add_argument("email")
    user_list = user.add_parser("list")
    user_list.add_argument("--tenant")
    user_remove = user.add_parser("remove")
    user_remove.add_argument("email")

    provision = commands.add_parser("provision", help="escritórios a partir de customers/").add_subparsers(
        dest="action", required=True
    )
    export_parser = provision.add_parser("export", help="na nossa máquina: plano + um pacote cifrado por escritório")
    export_parser.add_argument("--out", required=True, help="pasta do plano e dos pacotes")
    export_parser.add_argument("--passphrase-file", required=True, help="senha dos pacotes (criada se não existir)")
    export_parser.add_argument("--customers-dir", help="pasta customers/ (padrão: JURISYNC_CUSTOMERS_DIR ou a do repo)")
    export_parser.add_argument("--customer", nargs="+", help="só estes clientes (padrão: todos com portals.toml)")
    apply_parser = provision.add_parser("apply", help="no servidor: cria escritórios, cofre e usuários do plano")
    apply_parser.add_argument("plan", help="pasta gerada pelo export")
    apply_parser.add_argument("--passphrase-file", required=True)
    apply_parser.add_argument("--office", nargs="+", help="só estes escritórios")
    apply_parser.add_argument("--user-passwords", help="arquivo 0600 das senhas iniciais (padrão: na pasta de dados)")
    apply_parser.add_argument("--replace-renewed", action="store_true", help=REPLACE_RENEWED_HELP)

    run = commands.add_parser("serve")
    run.add_argument("--base-url", required=True, help="endereço público, ex. https://mcp.exemplo.com.br")
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8080)
    run.add_argument("--connectors", nargs="+", help="default: every connector of the registry")
    run.add_argument(
        "--open-tenant", help="SÓ PARA TESTE: dispensa o login e atende como este escritório quem tiver o endereço"
    )

    protocolo = commands.add_parser("protocolo", help="permissão de protocolo por usuário e portal")
    protocolo.add_argument("action", choices=("grant", "revoke"))
    protocolo.add_argument("tenant")
    protocolo.add_argument("email")
    protocolo.add_argument("portal")

    args = parser.parse_args(argv)
    if args.command == "metrics":
        from jurisync.hosted.operations import report

        say(json.dumps(report(sys.stdin, args.tenant), ensure_ascii=False))
    elif args.command == "alerts":
        from jurisync.hosted.operations import office_alerts

        with open_store() as store:
            office = require_existing(store, args.tenant)
            values, files = open_vault().get(args.tenant)
            found = access.certificates(access.tenant_values(office, values), files)
            say(json.dumps(office_alerts(found, store.refusals(args.tenant)), ensure_ascii=False))
    elif args.command == "init":
        data_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        open_store().close()
        say(f"Pasta de dados: {data_dir()}")
        say("Guarde esta chave fora do servidor e exporte-a como JURISYNC_VAULT_KEY antes de usar o cofre:")
        say(generate_key())
    elif args.command == "vault":
        try:
            vault_rotation(args, say)
        except (ValueError, RuntimeError, OSError) as error:
            raise SystemExit(str(error)) from None
    elif args.command == "tenant" and args.action == "add":
        if args.customer and not customers.customer_dir(args.customer).is_dir():
            raise SystemExit(f"Perfil customers/{args.customer} não existe")
        with open_store() as store, store.transaction():
            store.add_tenant(
                require_tenant_id(args.tenant),
                args.name,
                customer=args.customer,
                connectors=args.connectors,
                mode="local" if args.local else "hosted",
                reason=args.local or "",
            )
            store.log(args.tenant, "operador", "escritório criado")
        served = f"só local: {args.local}" if args.local else ", ".join(args.connectors)
        say(f"Escritório {args.tenant} criado ({served}).")
    elif args.command == "tenant" and args.action == "connectors":
        with open_store() as store:
            if require_existing(store, args.tenant)["mode"] == "local":
                raise SystemExit(f"{args.tenant} usa a instalação local: não recebe conectores")
            store.update_tenant(args.tenant, connectors=args.connectors)
        say(f"Escritório {args.tenant}: {', '.join(args.connectors)}.")
    elif args.command == "tenant" and args.action == "list":
        with open_store() as store:
            rows = store.tenants()
        for row in rows:
            served = ",".join(row["connectors"]) if row["mode"] == "hosted" else f"só local: {row['reason'] or '-'}"
            say(f"{row['id']}\t{row['name']}\tperfil={row['customer'] or '-'}\t{served}")
    elif args.command == "tenant" and args.action == "remove":
        entry = open_vault()
        with entry.locked(args.tenant), open_store() as store:
            store.remove_tenant(args.tenant)
            entry.delete(args.tenant)
        say(f"Escritório {args.tenant}, usuários, tokens e cofre removidos.")
    elif args.command == "tenant" and args.action == "mfa":
        with open_store() as store:
            try:
                store.set_mfa_policy(args.tenant, args.policy == "required")
            except ValueError as error:
                raise SystemExit(str(error)) from None
        say(f"Política de MFA de {args.tenant}: {args.policy}.")
    elif args.command == "secrets" and args.action == "import-bundle":
        import_bundle(args, say)
    elif args.command == "secrets" and args.action == "list":
        values, files = open_vault().names(args.tenant)
        say("Valores: " + (", ".join(values) or "-"))
        say("Arquivos: " + (", ".join(files) or "-"))
    elif args.command == "user" and args.action == "add":
        password = ask_secret("Senha do usuário (mín. 12 caracteres): ")
        if password != ask_secret("Repita a senha: "):
            raise SystemExit("As senhas não conferem")
        try:
            with open_store() as store:
                store.add_user(args.email, args.tenant, password, admin=args.admin)
        except ValueError as error:
            raise SystemExit(str(error)) from None
        say(f"Usuário {args.email.strip().lower()} pode entrar em {args.tenant}.")
    elif args.command == "user" and args.action == "password":
        password = ask_secret("Nova senha (mín. 12 caracteres): ")
        if password != ask_secret("Repita a senha: "):
            raise SystemExit("As senhas não conferem")
        with open_store() as store:
            store.set_password(args.email, password)
        say(f"Senha de {args.email.strip().lower()} trocada; sessões e tokens antigos foram encerrados.")
    elif args.command == "user" and args.action == "list":
        with open_store() as store:
            rows = store.users(args.tenant)
        for row in rows:
            role = "admin" if row["admin"] else "member"
            say(f"{row['email']}\t{row['tenant']}\t{role}")
    elif args.command == "user" and args.action == "role":
        with open_store() as store:
            try:
                store.set_user_role(args.email.strip().lower(), args.role == "admin")
            except ValueError as error:
                raise SystemExit(str(error)) from None
        say(f"Papel de {args.email.strip().lower()}: {args.role}.")
    elif args.command == "user" and args.action in ("mfa-enroll", "mfa-reset"):
        user_mfa(args, say, ask_secret)
    elif args.command == "user" and args.action == "remove":
        with open_store() as store:
            store.remove_user(args.email)
        say(f"Usuário {args.email} removido e tokens revogados.")
    elif args.command == "certificate" and args.action == "remove":
        certificate_remove(args, say)
    elif args.command == "portal" and args.action == "list":
        portal_list(args, say)
    elif args.command == "portal" and args.action == "check":
        portal_check(args, say, ask or (input if sys.stdin.isatty() else None))
    elif args.command == "portal" and args.action == "remove":
        portal_remove(args, say)
    elif args.command == "portal" and args.action == "throttle":
        portal_throttle(args, say)
    elif args.command == "a3":
        cloud_a3(args, say, ask_secret)
    elif args.command == "history":
        history(args, say)
    elif args.command == "calls":
        calls(args, say)
    elif args.command == "provision" and args.action == "export":
        if args.customers_dir:
            os.environ["JURISYNC_CUSTOMERS_DIR"] = str(Path(args.customers_dir).expanduser().resolve())
        provisioning.export(args.out, args.passphrase_file, only=args.customer, say=say)
    elif args.command == "provision" and args.action == "apply":
        provisioning.apply(
            args.plan,
            args.passphrase_file,
            only=args.office,
            user_passwords=args.user_passwords,
            replace_renewed=args.replace_renewed,
            say=say,
        )
    elif args.command == "serve":
        serve(args)
    elif args.command == "protocolo":
        from jurisync.hosted.protocolo import user_ref

        try:
            portal = portals.get(args.portal).key
            with open_store() as store:
                store.set_filing_permission(
                    args.tenant,
                    args.email,
                    portal,
                    allow=args.action == "grant",
                    user_ref=user_ref(open_vault(), args.tenant, args.email.strip().lower()),
                )
        except ValueError as error:
            raise SystemExit(str(error)) from None
        say("Permissão de protocolo concedida." if args.action == "grant" else "Permissão de protocolo revogada.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
