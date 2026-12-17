"""Every court portal Jurisync knows, in one registry.

A portal is one deployment of a court system: tribunal + instance (``1g``/``2g``,
the "grau de jurisdição") + section when a tribunal splits its first instance
by state, as TRF4 does. Keys are unique within a system (``trf1-1g``,
``trf4-1g-sc``) and are what MCP tools, CLIs, and results use; ``Portal.id``
prefixes the system (``pje-trf1-1g``) where systems mix. Code passes ``Portal``
objects internally, so a missing portal fails loudly instead of defaulting.

PJe deployments keep their paths under ``root``: federal courts serve ``/pje/``
while some state courts (TJAP) serve ``/1g/``; every connector path derives from
it instead of assuming ``/pje/``.
"""

import functools
import re
from dataclasses import dataclass, field

from jurisync.core import certificate, cnj, credentials, login_refusals, throttle, totp
from jurisync.core.keycloak import PDPJ_SSO_HOST
from jurisync.core.throttle import Throttle

# The variables of a portal are <PREFIX>_<FIELD>, with PREFIX the key in upper case and "-" as "_" (trf1-1g ->
# TRF1_1G). Earlier prefixes stay in legacy_env_prefixes and are still read. Exceptions, each with its reason:
ENV_PREFIX_EXCEPTIONS = {
    "trf6-1g": "TRF6",  # both Eproc instances share one account
    "trf6-2g": "TRF6",
    "tjrj-1g": "TJRJ_PJE_1G",  # TJRJ_1G was the Eproc's prefix, so the PJe keeps its own
    "tjrj-2g": "TJRJ_PJE_2G",
}

# Earlier (Portuguese) secret names still accepted; the canonical names match the PJe connector's.
LEGACY_NAMES = {"USERNAME": ("USUARIO",), "PASSWORD": ("SENHA",), "2FA_DATA": ("EXPORT_DATA",)}


# Login page of each system, under the portal's root; Projudi's depends on its flavor (Portal.login_url).
LOGIN_PATHS = {
    "pje": "login.seam",
    "esaj": "sajcas/login",
    "tucujuris": "pages/login/login.html",  # a static page; the login itself is a JSON POST to /api/
    "jpe": "portaljus/intranet/principal.rupe?contexto=jpe",
    "tjnet": "portaldoadvogado/",  # public page with the CPF/CAPTCHA form; the login is a JSON POST
    # The Eproc root redirects to the SSO login. The externo_controlador.php
    # path is 403-blocked on some deployments (e.g. TJRS behind Cloudflare).
    "eproc": "",
}


# Court hosts the whole process paces (``core.throttle``), by host: the block is of the server's one address, so every
# office and every portal on the host (TRT1's 1G and 2G) share one turn, one hourly budget and one cooldown. TRT1's WAF
# blocked the server for days (HTTP 430) after one office's 1,341 requests in an hour (99 in its busiest minute, 4 at
# once), and a second block may last indefinitely.
THROTTLES = {
    "pje.trt1.jus.br": Throttle(min_interval=1.0, hourly_budget=300, cooldown_hours=72),
}


@dataclass(frozen=True)
class Portal:
    key: str  # unique within its system: "trf1-1g", "trf4-1g-sc"
    system: str  # "pje" | "eproc" | "projudi" | "esaj" | "stj" | "tucujuris" | "jpe" | "tjnet"
    tribunal: str  # TRF1, TRF4, TRF5, TJRS, TJAP, STJ
    instance: str  # "1g" | "2g"
    host: str
    root: str  # application path: "/pje/", "/eprocV2/" ("/" when not wired)
    # "password_totp" | "password_email" | "certificate_totp" | "certificate_mtls" | "certificate_challenge" |
    # "browser_totp" | "password" |
    # "none": the portal's usual login, the default for an office whose portals.toml declares no method for it
    auth: str
    env_prefix: str = ""
    legacy_env_prefixes: tuple[str, ...] = ()
    region: str = ""  # CNJ "TR" segment, e.g. "01"
    inherited: tuple[str, ...] = field(default=())  # other "TR" segments of cases moved here (TRF6: TRF1's MG cases)
    justice: str = "4"  # CNJ "J" segment: "4" federal (default), "8" state courts
    origins: tuple[str, ...] = field(default=())  # CNJ "OOOO" prefixes served by this portal
    wired: bool = True  # False: recognized, but no connector yet
    guess_by_number: bool = True  # False: never suggested from a process number alone (only a link host picks it)
    login_path: str = ""  # Projudi: the page that starts the login when the flavor's default entry is not it
    flavor: str = ""  # Projudi/e-SAJ generation (adapter), Eproc "infra-captcha" (TJTO): "tjgo-servlet" | "legacy-keycloak" | "legacy-local" | "cnj-servlet" | "kz" (PJe-JT REST) | "pje1x" (PJe 1.x)
    impersonate: str = ""  # curl_cffi profile override; "" keeps the global default (see core.http.IMPERSONATE)

    @property
    def throttle(self) -> Throttle | None:
        """How the process paces requests to this portal's host (``THROTTLES``), or None."""
        return THROTTLES.get(self.host)

    @property
    def pje1x(self):
        """PJe 1.x (TRF5's pje.trf5.jus.br): other panel (Acervo/Intimações tabs) and search form (consultarProcessoForm)."""
        return self.system == "pje" and self.flavor == "pje1x"

    @property
    def kz(self):
        """PJe-JT 2.x: the lawyer panel and process pages are the Angular app (PJe-KZ) over REST, not JSF."""
        return self.system == "pje" and self.flavor == "kz"

    def owns_number(self, parts):
        """Whether a parsed CNJ number (``parse_process_number``) can be in this portal.

        A superior court (region ``00``, e.g. TST) keeps the number of the court of origin, so any region of its
        branch of justice is accepted there; every other portal needs its own region or one it inherited cases from.
        """
        if self.region == "00":
            return parts[3] == self.justice
        return parts[4] == self.region or parts[4] in self.inherited

    @property
    def id(self):
        return f"{self.system}-{self.key}"

    @property
    def base_url(self):
        return f"https://{self.host}{self.root}"

    @property
    def login_url(self):
        if self.system == "projudi":
            entry = {"tjgo-servlet": "LogOn", "legacy-keycloak": "autenticacao.do"}  # the Keycloak entry starts the SSO
            return self.url(self.login_path or entry.get(self.flavor, "usuario/logon.do?actionType=inicio"))
        return self.url(LOGIN_PATHS.get(self.system, "externo_controlador.php"))

    @property
    def search_url(self):
        return self.url("Processo/ConsultaProcesso/listView.seam")

    def url(self, path=""):
        return self.base_url + path.lstrip("/")

    @property
    def env_prefixes(self):
        """``PREFIX_`` of the portal's variables, the current prefix first, then the earlier ones."""
        return tuple(f"{prefix}_" for prefix in (self.env_prefix, *self.legacy_env_prefixes) if prefix)

    def env(self, name, default="", source=None):
        """Read ``<PREFIX>_<name>``, falling back to legacy prefixes and legacy variable names; from ``source`` (a
        parsed env file, values taken as they are) instead of the environment when given."""
        for prefix in (self.env_prefix, *self.legacy_env_prefixes):
            for candidate in (name, *LEGACY_NAMES.get(name, ())):
                key = f"{prefix}_{candidate}"
                value = credentials.env(key).strip() if source is None else source.get(key)
                if value:
                    return value
        return default

    def uses_certificate(self):
        """Whether this customer logs in here with the A1 certificate: PJE_A1_P12 and its PIN are set and <PREFIX>_CERT
        is on."""
        return self.env("CERT").lower() in {"1", "true", "yes", "on"} and certificate.is_configured()

    def env_name(self, name):
        return f"{self.env_prefix}_{name}"

    def variable_names(self, group):
        """An ``A|B`` group of variable names with each of this portal's names also under its other prefixes, the
        current one first: a portals.toml that still names ``PJE_1G_USERNAME`` accepts ``TRF1_1G_USERNAME`` too."""
        prefixes = [prefix for prefix in (self.env_prefix, *self.legacy_env_prefixes) if prefix]
        names = []
        for name in (name.strip() for name in group.split("|")):
            prefix = next((p for p in sorted(prefixes, key=len, reverse=True) if name.startswith(f"{p}_")), None)
            names += [f"{p}_{name[len(prefix) + 1 :]}" for p in prefixes] if prefix else [name]
        return "|".join(dict.fromkeys(names))


PORTALS = {
    portal.key: portal
    for portal in (
        Portal("trf1-1g", "pje", "TRF1", "1g", "pje1g.trf1.jus.br", "/pje/", "password_totp", "TRF1_1G",
               legacy_env_prefixes=("PJE_1G",), region="01"),
        Portal("trf1-2g", "pje", "TRF1", "2g", "pje2g.trf1.jus.br", "/pje/", "password_totp", "TRF1_2G",
               legacy_env_prefixes=("PJE_2G",), region="01"),
        Portal(
            "trf5-1g", "pje", "TRF5", "1g", "pje1g.trf5.jus.br", "/pje/", "certificate_totp", "TRF5_1G",
            legacy_env_prefixes=("PJE_TRF5_1G", "PJE_TRF5"), region="05",
        ),
        # pje2g.trf5.jus.br is the "Turmas Recursais" PJe (the JEF appeals), NOT the Tribunal: the login page says so.
        # Same Keycloak SSO (client "pje-trf5-2g") and the same A1 certificate + authenticator as the 1G. Its appeals
        # keep the 1G number, so a number alone cannot tell the two apart (as in TRF1): DJEN's link host can.
        # The key stays "trf5-2g" (customers' portals.toml and PJE_TRF5_2G_* secrets use it); the Tribunal's 2nd
        # instance is "trf5-tru" (pjett) and the old PJe 1.x host is "trf5-legacy".
        Portal(
            "trf5-2g", "pje", "TRF5", "2g", "pje2g.trf5.jus.br", "/pje/", "certificate_totp", "TRF5_2G",
            legacy_env_prefixes=("PJE_TRF5_2G", "PJE_TRF5"), region="05",
        ),
        # TRF3 (SP/MS) serves the same PJe under /pje/; the password flow is the default, the A1 certificate opts in.
        Portal("trf3-1g", "pje", "TRF3", "1g", "pje1g.trf3.jus.br", "/pje/", "password_totp", "TRF3_1G",
               legacy_env_prefixes=("PJE_TRF3_1G",), region="03"),
        Portal("trf3-2g", "pje", "TRF3", "2g", "pje2g.trf3.jus.br", "/pje/", "password_totp", "TRF3_2G",
               legacy_env_prefixes=("PJE_TRF3_2G",), region="03"),
        # TRF6 (MG) keeps its older cases in PJe beside the Eproc (trf6-1g/2g). No SSO: the login page carries
        # ASSINATURA_MENSAGEM, which the A1 signs (certificate._legacy_login), and no code is asked; after it, the
        # panel is the PJe 2.x one. Cases moved from the TRF1 keep its 4.01 numbers, and region 06 is the Eproc's too,
        # so only a link host or the customer's setup picks these two.
        Portal("trf6-pje-1g", "pje", "TRF6", "1g", "pje1g.trf6.jus.br", "/pje/", "certificate_totp", "TRF6_PJE_1G",
               region="06", inherited=("01",), guess_by_number=False),
        Portal("trf6-pje-2g", "pje", "TRF6", "2g", "pje2g.trf6.jus.br", "/pje/", "certificate_totp", "TRF6_PJE_2G",
               region="06", inherited=("01",), guess_by_number=False),
        # pjett.trf5.jus.br is "2º Grau e TRU": the Tribunal's 2nd instance AND the Turma Regional de Uniformização
        # (the page header says so). Own PJe host, same SSO and A1 certificate. The key "trf5-tru" is kept for
        # compatibility (customers' portals.toml and PJE_TRF5_TRU_* secrets). Its cases keep the JEF number, so only
        # the link host (DJEN) or the panel it appears in points here.
        Portal(
            "trf5-tru", "pje", "TRF5", "2g", "pjett.trf5.jus.br", "/pje/", "certificate_totp", "TRF5_TRU",
            legacy_env_prefixes=("PJE_TRF5_TRU", "PJE_TRF5"), region="05", guess_by_number=False,
        ),
        # pje.trf5.jus.br is the old PJe 1.x of the Tribunal (PJeOffice): no SSO and no TOTP. The login page carries
        # ASSINATURA_MENSAGEM, which the A1 certificate signs (certificate._legacy_login); "certificate_totp" is only the
        # family name, no code is asked. Only the host picks it.
        Portal(
            "trf5-legacy", "pje", "TRF5", "2g", "pje.trf5.jus.br", "/pje/", "certificate_totp", "TRF5_LEGACY",
            legacy_env_prefixes=("PJE_TRF5_LEGACY", "PJE_TRF5"), region="05", guess_by_number=False, flavor="pje1x",
        ),
        # TJAP is a state court (CNJ J=8, TR=03) served by the PDPJ PJe on one host, the instances told apart by the
        # path (/1g/, /2g/); login goes through the same Keycloak SSO as the federal courts (realm "pje", clients
        # "pje-tjap-1g" and "pje-tjap-2g"). An appeal keeps its number, so only the customer's setup or a link path
        # picks the 2G.
        Portal(
            "tjap-1g", "pje", "TJAP", "1g", "pje.tjap.jus.br", "/1g/", "password_totp", "TJAP_1G",
            region="03", justice="8",
        ),
        Portal(
            "tjap-2g", "pje", "TJAP", "2g", "pje.tjap.jus.br", "/2g/", "password_totp", "TJAP_2G",
            region="03", justice="8", guess_by_number=False,
        ),
        # TJPE (CNJ J=8, TR=17) serves both instances on one cloud host, told apart by the path (/1g/, /2g/), with
        # the same Keycloak SSO (clients "pje-tjpe-1g-cloud" and "pje-tjpe-2g-cloud"). An appeal keeps its number.
        Portal(
            "tjpe-1g", "pje", "TJPE", "1g", "pje.cloud.tjpe.jus.br", "/1g/", "password_totp", "TJPE_1G",
            region="17", justice="8",
        ),
        Portal(
            "tjpe-2g", "pje", "TJPE", "2g", "pje.cloud.tjpe.jus.br", "/2g/", "password_totp", "TJPE_2G",
            region="17", justice="8",
        ),
        # TJCE (CNJ J=8, TR=06) serves PJe 1G and 2G on one host, told apart by the path
        # (/pje1grau/, /pje2grau/); Turmas Recursais share the 2G environment. Registered for Denis.
        Portal(
            "tjce-1g", "pje", "TJCE", "1g", "pje.tjce.jus.br", "/pje1grau/", "certificate_totp", "TJCE_1G",
            region="06", justice="8",
        ),
        Portal(
            "tjce-2g", "pje", "TJCE", "2g", "pje.tjce.jus.br", "/pje2grau/", "certificate_totp", "TJCE_2G",
            region="06", justice="8",
        ),
        # Labor courts (CNJ J=5): TRT7/TRT18 1G/2G share one host told apart by the path; TST is its own
        # PJe-JT host (its cases keep the TRT number, so only its host points there). Same national
        # SSO/certificate mechanics as the other PJes.
        *(Portal(f"trt{n}-{instance}", "pje", f"TRT{n}", instance, f"pje.trt{n}.jus.br",
                 "/primeirograu/" if instance == "1g" else "/segundograu/", "certificate_totp",
                 f"TRT{n}_{instance.upper()}", region=f"{n:02}", justice="5", flavor="kz")
          for n in (7, 4, 9, 2, 18, 12, 15, 1, 5, 20, 6, 10, 17, 19, 23, 24, 3, 11, 14, 21, 8)
          for instance in ("1g", "2g")),
        Portal(
            "tst", "pje", "TST", "2g", "pje.tst.jus.br", "/tst/", "certificate_totp", "TST",
            region="00", justice="5", guess_by_number=False, flavor="kz",
        ),
        # State courts from one office's map (hosts as listed there; CNJ J=8): the three Eprocs first, then the
        # PJes. Single-host PJes serve /pje/; TJRJ/TJPI split instances by path like TJCE/TJPE.
        Portal("tjmg-1g", "eproc", "TJMG", "1g", "eproc1g.tjmg.jus.br", "/eproc/", "browser_totp", "TJMG_1G",
               region="13", justice="8"),
        Portal("tjmg-2g", "eproc", "TJMG", "2g", "eproc2g.tjmg.jus.br", "/eproc/", "certificate_totp", "TJMG_2G",
               region="13", justice="8"),
        # TJBA's Eproc (being deployed beside its PJe): the classic login form with the certificate button, like TJMG. Not
        # validated yet: on 13/11/2026 the portal knew no user for the A1's CPF. Region 05 is the PJe's too.
        Portal("tjba-eproc-1g", "eproc", "TJBA", "1g", "eproc1g.tjba.jus.br", "/eproc/", "browser_totp", "TJBA_EPROC_1G",
               region="05", justice="8", guess_by_number=False),
        # TJMS also has e-SAJ; a process number alone cannot identify its eproc cases.
        Portal("tjms-eproc-1g", "eproc", "TJMS", "1g", "eproc1g.tjms.jus.br", "/eproc/", "certificate_totp", "TJMS_EPROC_1G",
               legacy_env_prefixes=("TJMS_1G",), region="12", justice="8", guess_by_number=False),
        # TJAL's Eproc (beside its e-SAJ, tjal-esaj): Keycloak at sso.tjal.jus.br (realm eproc, reached through the
        # national broker) whose certificate button is a broker link to the mutual-TLS realm on certificado-sso.tjal.
        # Both instances share the "Eproc/TJAL" authenticator profile (TJAL_EPROC_*). The 2G host answered 503 on
        # 30/11/2026 (not deployed yet), so it stays unwired.
        Portal("tjal-eproc-1g", "eproc", "TJAL", "1g", "eproc1g.tjal.jus.br", "/eproc/", "browser_totp", "TJAL_EPROC_1G",
               legacy_env_prefixes=("TJAL_EPROC",), region="02", justice="8", guess_by_number=False),
        Portal("tjal-eproc-2g", "eproc", "TJAL", "2g", "eproc2g.tjal.jus.br", "/eproc/", "browser_totp", "TJAL_EPROC_2G",
               legacy_env_prefixes=("TJAL_EPROC",), region="02", justice="8", wired=False, guess_by_number=False),
        Portal("tjrj-eproc-1g", "eproc", "TJRJ", "1g", "eproc1g.tjrj.jus.br", "/eproc/", "browser_totp", "TJRJ_EPROC_1G",
               legacy_env_prefixes=("TJRJ_1G",), region="19", justice="8"),
        Portal("tjrj-eproc-2g", "eproc", "TJRJ", "2g", "eproc2g.tjrj.jus.br", "/eproc/", "browser_totp", "TJRJ_EPROC_2G",
               legacy_env_prefixes=("TJRJ_2G",), region="19", justice="8"),
        Portal("tjpr-1g", "eproc", "TJPR", "1g", "eproc1g.tjpr.jus.br", "/eproc/", "certificate_totp", "TJPR_1G",
               region="16", justice="8"),
        Portal("tjpr-2g", "eproc", "TJPR", "2g", "eproc2g.tjpr.jus.br", "/eproc/", "certificate_totp", "TJPR_2G",
               region="16", justice="8"),
        Portal("tjrj-1g", "pje", "TJRJ", "1g", "tjrj.pje.jus.br", "/1g/", "certificate_totp", "TJRJ_PJE_1G",
               region="19", justice="8"),
        Portal("tjrj-2g", "pje", "TJRJ", "2g", "tjrj.pje.jus.br", "/2g/", "certificate_totp", "TJRJ_PJE_2G",
               region="19", justice="8"),
        Portal("tjmt-1g", "pje", "TJMT", "1g", "pje.tjmt.jus.br", "/pje/", "certificate_totp", "TJMT_1G",
               region="11", justice="8"),
        # TJMT 2G runs on its own host under /pje2/ (SSO client "pje-tjmt-2g"); an appeal keeps its number.
        Portal("tjmt-2g", "pje", "TJMT", "2g", "pje2.tjmt.jus.br", "/pje2/", "certificate_totp", "TJMT_2G",
               region="11", justice="8", guess_by_number=False),
        Portal("tjdft-1g", "pje", "TJDFT", "1g", "pje.tjdft.jus.br", "/pje/", "certificate_totp", "TJDFT_1G",
               region="07", justice="8"),
        # TJDFT 2G: own host, same PDPJ SSO (client "pje-tjdft-2g"). An appeal keeps its number, so only the customer's
        # setup or a link host picks it.
        Portal("tjdft-2g", "pje", "TJDFT", "2g", "pje2i.tjdft.jus.br", "/pje/", "certificate_totp", "TJDFT_2G",
               region="07", justice="8", guess_by_number=False),
        Portal("tjpa-1g", "pje", "TJPA", "1g", "pje.tjpa.jus.br", "/pje/", "certificate_totp", "TJPA_1G",
               region="14", justice="8"),
        # TJMG runs PJe (juizados) beside its Eproc; same SSO (client "pje-tjmg-1g"). Region 13 is Eproc's too, so
        # only a link host or the customer's setup picks this one.
        Portal("tjmg-pje-1g", "pje", "TJMG", "1g", "pje.tjmg.jus.br", "/pje/", "password_totp", "TJMG_PJE_1G",
               region="13", justice="8", guess_by_number=False),
        # The Turmas Recursais of the TJMG juizados run their own PJe (SSO client "pje-tjmg-2g"); an appeal keeps the
        # 1G number, so only a link host or the customer's setup picks it.
        Portal("tjmg-pje-tr", "pje", "TJMG", "2g", "pjerecursal.tjmg.jus.br", "/pje/", "password_totp", "TJMG_PJE_TR",
               region="13", justice="8", guess_by_number=False),
        Portal("tjma-1g", "pje", "TJMA", "1g", "pje.tjma.jus.br", "/pje/", "certificate_totp", "TJMA_1G",
               region="10", justice="8"),
        # TJES 1G sits behind an AWS WAF image CAPTCHA (HTTP 405); the login solves it (core/awswaf.py).
        Portal("tjes-1g", "pje", "TJES", "1g", "pje.tjes.jus.br", "/pje/", "certificate_totp", "TJES_1G",
               region="08", justice="8"),
        Portal("tjes-2g", "pje", "TJES", "2g", "pje.tjes.jus.br", "/pje2g/", "certificate_totp", "TJES_2G",
               region="08", justice="8"),
        Portal("tjba-1g", "pje", "TJBA", "1g", "pje.tjba.jus.br", "/pje/", "certificate_totp", "TJBA_1G",
               region="05", justice="8"),
        # TJBA 2G: own host, same PDPJ SSO and login flow as the 1G. An appeal keeps its number, so only the
        # customer's setup or a link host picks it.
        Portal("tjba-2g", "pje", "TJBA", "2g", "pje2g.tjba.jus.br", "/pje/", "certificate_totp", "TJBA_2G",
               region="05", justice="8", guess_by_number=False),
        Portal("tjpb-1g", "pje", "TJPB", "1g", "pje.tjpb.jus.br", "/pje/", "certificate_totp", "TJPB_1G",
               region="15", justice="8"),
        Portal("tjpi-1g", "pje", "TJPI", "1g", "pje.tjpi.jus.br", "/1g/", "certificate_totp", "TJPI_1G",
               region="18", justice="8"),
        Portal("tjpi-2g", "pje", "TJPI", "2g", "pje.tjpi.jus.br", "/2g/", "certificate_totp", "TJPI_2G",
               region="18", justice="8"),
        Portal("tjrn-1g", "pje", "TJRN", "1g", "pje1g.tjrn.jus.br", "/pje/", "certificate_totp", "TJRN_1G",
               region="20", justice="8"),
        Portal("tjrn-2g", "pje", "TJRN", "2g", "pje2g.tjrn.jus.br", "/pje/", "certificate_totp", "TJRN_2G",
               region="20", justice="8"),
        # TJRO: pjepg = 1º grau (SSO client pje-tjro-1g), pjesg = 2º grau (pje-tjro-2g); pje.tjro.jus.br only redirects.
        Portal("tjro-1g", "pje", "TJRO", "1g", "pjepg.tjro.jus.br", "/pje/", "certificate_totp", "TJRO_1G",
               region="22", justice="8"),
        Portal("tjro-2g", "pje", "TJRO", "2g", "pjesg.tjro.jus.br", "/pje/", "certificate_totp", "TJRO_2G",
               region="22", justice="8"),
        Portal(
            "trf4-1g-sc", "eproc", "TRF4", "1g", "eproc.jfsc.jus.br", "/eprocV2/", "browser_totp", "TRF4_1G_SC",
            legacy_env_prefixes=("JFSC",), region="04", origins=("72",),
        ),
        Portal(
            "trf4-1g-rs", "eproc", "TRF4", "1g", "eproc.jfrs.jus.br", "/eprocV2/", "browser_totp", "TRF4_1G_RS",
            legacy_env_prefixes=("JFRS", "JRFS"), region="04", origins=("71",),
        ),
        # TRF6 serves its Eproc under /eproc/ (not /eprocV2/); both instances share one account (TRF6_*),
        # so the prefix stays shared (intentional exception to prefix == key).
        Portal("trf6-1g", "eproc", "TRF6", "1g", "eproc1g.trf6.jus.br", "/eproc/", "browser_totp", "TRF6", region="06"),
        Portal("trf6-2g", "eproc", "TRF6", "2g", "eproc2g.trf6.jus.br", "/eproc/", "browser_totp", "TRF6", region="06"),
        Portal("trf4-1g-pr", "eproc", "TRF4", "1g", "eproc.jfpr.jus.br", "/eprocV2/", "browser_totp", "TRF4_1G_PR",
               legacy_env_prefixes=("JFPR",), region="04", origins=("70",)),
        # TRF4 itself (2G) serves its Eproc under /eproc2trf4/; its SSO also accepts the A1 certificate over mutual TLS.
        Portal("trf4-2g", "eproc", "TRF4", "2g", "eproc.trf4.jus.br", "/eproc2trf4/", "browser_totp", "TRF4_2G",
               region="04"),
        # TRF2 (RJ/ES) serves its Eproc under /eproc/: the tribunal (2G) plus one base
        # per section (JFRJ for RJ, JFES for ES). Browser login (OAB + password) + TOTP,
        # same shape as TRF6; the 1G and 2G environments share the password.
        Portal("trf2-1g-rj", "eproc", "TRF2", "1g", "eproc.jfrj.jus.br", "/eproc/", "browser_totp", "TRF2_1G_RJ",
               legacy_env_prefixes=("JFRJ",), region="02"),
        Portal("trf2-1g-es", "eproc", "TRF2", "1g", "eproc.jfes.jus.br", "/eproc/", "browser_totp", "TRF2_1G_ES",
               legacy_env_prefixes=("JFES",), region="02"),
        Portal("trf2-2g", "eproc", "TRF2", "2g", "eproc.trf2.jus.br", "/eproc/", "browser_totp", "TRF2_2G",
               region="02"),
        # TJRS serves its Eproc under /eproc/ (public document links use it); state justice is CNJ J=8, TR=21.
        Portal("tjrs-1g", "eproc", "TJRS", "1g", "eproc1g.tjrs.jus.br", "/eproc/", "browser_totp", "TJRS_1G",
               legacy_env_prefixes=("TJRS",), region="21", justice="8", wired=True),
        # TJRS 2G: same Keycloak (keycloak-eks.tjrs.jus.br) and account as the 1G, reached through the national broker.
        Portal("tjrs-2g", "eproc", "TJRS", "2g", "eproc2g.tjrs.jus.br", "/eproc/", "browser_totp", "TJRS_2G",
               region="21", justice="8"),
        # State-court Eprocs below are registered for Denis (authenticator profiles
        # Eproc/TJSC, Eproc/TJTO, Eproc/TNU, Eproc/TJSP); the Eproc connector serves them.
        Portal("tjsc-1g", "eproc", "TJSC", "1g", "eproc1g.tjsc.jus.br", "/eproc/", "browser_totp", "TJSC_1G",
               region="24", justice="8"),
        Portal("tjsc-2g", "eproc", "TJSC", "2g", "eproc2g.tjsc.jus.br", "/eproc/", "browser_totp", "TJSC_2G",
               region="24", justice="8"),
        # TJAC's Eproc (CNJ J=8, TR=01): Keycloak SSO (sso.tjac.jus.br, realm eproc) with the certificate on
        # certificado-sso.tjac.jus.br, then the authenticator code. The 2FA profile is the one "Eproc/TJAC",
        # shared by both instances (TJAC_EPROC_*).
        Portal("tjac-1g", "eproc", "TJAC", "1g", "eproc1g.tjac.jus.br", "/eproc/", "browser_totp", "TJAC_1G",
               legacy_env_prefixes=("TJAC_EPROC",), region="01", justice="8"),
        Portal("tjac-2g", "eproc", "TJAC", "2g", "eproc2g.tjac.jus.br", "/eproc/", "browser_totp", "TJAC_2G",
               legacy_env_prefixes=("TJAC_EPROC",), region="01", justice="8"),
        # TJSE's Eproc (CNJ J=8, TR=25): the eproc entry goes through the PDPJ broker to TJSE's own Keycloak
        # (sso-cloud.tjse.jus.br, realm eproc), whose certificate button moves to port 8443 of the same host (mutual TLS).
        # Seen live 30/11/2026: the A1 of an account without a TJSE user answers "Invalid user" there.
        Portal("tjse-1g", "eproc", "TJSE", "1g", "eproc1g.tjse.jus.br", "/eproc/", "certificate_totp", "TJSE_1G",
               region="25", justice="8"),
        Portal("tjse-2g", "eproc", "TJSE", "2g", "eproc2g.tjse.jus.br", "/eproc/", "certificate_totp", "TJSE_2G",
               region="25", justice="8"),
        # TJTO: local login form; the password is followed by an Infra image CAPTCHA (eproc.http_login answers it) and
        # the certificate button by a separate mtls.tjto.jus.br host (eproc.certificate).
        Portal("tjto-1g", "eproc", "TJTO", "1g", "eproc1.tjto.jus.br", "/eprocV2_prod_1grau/", "browser_totp", "TJTO_1G",
               region="27", justice="8", flavor="infra-captcha"),
        Portal("tjto-2g", "eproc", "TJTO", "2g", "eproc2.tjto.jus.br", "/eprocV2_prod_2grau/", "browser_totp", "TJTO_2G",
               region="27", justice="8", flavor="infra-captcha"),
        Portal("tjsp-1g", "eproc", "TJSP", "1g", "eproc1g.tjsp.jus.br", "/eproc/", "browser_totp", "TJSP_1G",
               region="26", justice="8"),
        Portal("tjsp-2g", "eproc", "TJSP", "2g", "eproc2g.tjsp.jus.br", "/eproc/", "browser_totp", "TJSP_2G",
               region="26", justice="8"),
        # TNU (Turma Nacional de Uniformização, CJF): single eproc for JEF uniformization cases,
        # which keep their origin number, so a number alone never points here.
        Portal("tnu", "eproc", "TNU", "2g", "eproctnu.cjf.jus.br", "/eproc/", "browser_totp", "TNU",
               justice="4", guess_by_number=False),
        # Projudi is one CNJ system in several generations. TJGO's servlet front end logs in with the A1 certificate over
        # mutual TLS and no authenticator. TJAM (16/11/2026), TJPR (24/11) and TJRR (30/11) were wired after a live login
        # and reads; TJBA stays unwired until one. Only TJGO comes from a process number alone, and the others' keys
        # carry "projudi" where the same tribunal already has a PJe or Eproc portal. They do not share TJGO's login or routes
        # (TJPR/TJRR use a Keycloak SSO with user and password, TJAM a local form).
        Portal("tjgo-1g", "projudi", "TJGO", "1g", "projudi.tjgo.jus.br", "/", "certificate_mtls", "TJGO_1G",
               region="09", justice="8", flavor="tjgo-servlet", impersonate="chrome120"),
        # TJPR/TJRR: Keycloak SSO (TJPR realm projudi at sso.projudi.tjpr.jus.br, TJRR realm projudi at
        # keycloak.tjrr.jus.br) with CPF + password + TOTP. TJAM: local form, certificate internal to Projudi.
        # TJPI: Projudi 1.9.8, local form, CAPTCHA. Credentials, when wired, use <PREFIX>_USERNAME/_PASSWORD/_2FA_DATA.
        Portal("tjpr-projudi-1g", "projudi", "TJPR", "1g", "projudi.tjpr.jus.br", "/projudi/", "password_totp",
               "TJPR_PROJUDI_1G", region="16", justice="8", guess_by_number=False,
               flavor="legacy-keycloak"),
        Portal("tjrr-1g", "projudi", "TJRR", "1g", "projudi.tjrr.jus.br", "/projudi/", "password_totp", "TJRR_1G",
               legacy_env_prefixes=("TJRR_PROJUDI",), region="23", justice="8", guess_by_number=False,
               flavor="legacy-keycloak", login_path="tjpr/autenticacao.do"),
        # TJAM: validated live on 2026-11-16 (login + desk + search + process + files + one PDF).
        Portal("tjam-1g", "projudi", "TJAM", "1g", "projudi.tjam.jus.br", "/projudi/", "password", "TJAM_1G",
               legacy_env_prefixes=("TJAM_PROJUDI",), region="04", justice="8", guess_by_number=False,
               flavor="legacy-local"),
        # TJBA Projudi: CNJ 1.x servlets, local form behind a Tencent CAPTCHA that the login solves
        # (core/tencent_captcha.py). Login observed live on 2026-11-23, but no account got in (expired / refused
        # passwords), so the desk is unmapped and the portal stays unwired. Not TJBA's PJe (tjba-1g).
        Portal("tjba-projudi-1g", "projudi", "TJBA", "1g", "projudi.tjba.jus.br", "/projudi/", "password",
               "TJBA_PROJUDI_1G", legacy_env_prefixes=("TJBA_PROJUDI",), region="05", justice="8", wired=False, guess_by_number=False, flavor="cnj-servlet",
               login_path="PaginaPrincipal.jsp"),
        # e-SAJ (Softplan): the CAS (/sajcas) asks the A1 certificate to sign a challenge in the login form, with no
        # mutual TLS and no authenticator. Keys carry "esaj" because TJSP already has an Eproc portal (tjsp-1g).
        Portal("tjsp-esaj", "esaj", "TJSP", "1g", "esaj.tjsp.jus.br", "/", "certificate_challenge", "TJSP_ESAJ",
               region="26", justice="8", guess_by_number=False, flavor="esaj-cas"),
        Portal("tjms-esaj", "esaj", "TJMS", "1g", "esaj.tjms.jus.br", "/", "certificate_challenge", "TJMS_ESAJ",
               region="12", justice="8", flavor="esaj-cas"),
        # TJAL's e-SAJ lives on www2.tjal.jus.br (portal at /esaj/portal.do; CAS, consultation and mailbox at the root,
        # like TJSP); same certificate-challenge login with the A1.
        Portal("tjal-esaj", "esaj", "TJAL", "1g", "www2.tjal.jus.br", "/", "certificate_challenge", "TJAL_ESAJ",
               region="02", justice="8", flavor="esaj-cas"),
        # TJAM's e-SAJ (old case stock) lives on consultasaj.tjam.jus.br; the CAS ticket redirect also goes to http://
        # on that host. Same A1 certificate-challenge login. Current cases are in Projudi/PJe, so no guessing by number.
        Portal("tjam-esaj", "esaj", "TJAM", "1g", "consultasaj.tjam.jus.br", "/", "certificate_challenge", "TJAM_ESAJ",
               region="04", justice="8", guess_by_number=False, flavor="esaj-cas"),
        # Tucujuris: TJAP's own system (CNJ J=8, TR=03), a Knockout SPA over a JSON API at /api/ behind Cloudflare.
        # Login is user + password, then the authenticator code; advogados log in with OAB number + seccional
        # ("1234AP"), other profiles with CPF digits or e-mail. TJAP also runs a PJe (tjap-1g, tjap-2g) whose numbers have the
        # same shape, so a number alone never points here; only a tucujuris.tjap.jus.br link does.
        Portal("tjap-tucujuris", "tucujuris", "TJAP", "1g", "tucujuris.tjap.jus.br", "/", "password_totp",
               "TJAP_TUCUJURIS", region="03", justice="8", guess_by_number=False),
        # JPe (Themis, "Portal do Processo Eletrônico"): the TJMG's own 2nd-instance system, JSF 1.2 + RichFaces 3.3
        # pages ending in .rupe under /rupe/. Three logins are wired, picked by configuration: the A1 certificate signing
        # the page's challenge as PJeOffice does (validated 30/11/2026), the JPe's own Login (not the CPF) + password at
        # j_security_check, or the PDPJ SSO (client "jpe-tjmg-2g", CPF + password + TOTP), which on 19/11/2026 the SSO
        # itself refused (HTTP 400 "redirect_uri"). pe.tjmg.jus.br is the https name the login page gives PJeOffice;
        # jpe.tjmg.jus.br is a DNS alias of it (HOST_ALIASES). TJMG_THEMIS_2G is the name customers' .env files used
        # first. 2nd-instance numbers keep the origin's shape (CNJ origin 0000 for appeals filed there, but TJMG's Eproc
        # 2G holds the newer ones), so only a JPe link or the setup picks this portal.
        Portal("tjmg-jpe-2g", "jpe", "TJMG", "2g", "pe.tjmg.jus.br", "/rupe/", "password_totp", "TJMG_JPE_2G",
               legacy_env_prefixes=("TJMG_THEMIS_2G",), region="13", justice="8", guess_by_number=False),
        # STJ: the lawyer's area is the CPE (cpe.web.stj.jus.br, REST under /api/). The A1 logs in over mutual TLS at
        # cpe-auth.web.stj.jus.br/api/auth/cert with no authenticator; password logins add TOTP/e-mail MFA and gov.br is
        # OAuth. The parent domain as host claims every STJ link (processo., ww2., cpe.web.). CNJ J=3, TR=00.
        # The connector (connectors/stj) calls the CPE hosts directly.
        Portal("stj", "stj", "STJ", "2g", "stj.jus.br", "/", "certificate_mtls", "STJ", region="00", justice="3"),
        # TJSE Portal da Advocacia (tjnet, "Portal do Advogado"): CPF + password (MD5 in the page) + a 6-digit image
        # CAPTCHA, then a code mailed to the lawyer. Lists of intimações and processes; petitions and the case records
        # stay in the TJSE's own systems. The host is the TJSE's public site, so a number alone never points here.
        Portal("tjse-portaladv", "tjnet", "TJSE", "1g", "www.tjse.jus.br", "/", "password_email", "TJSE_PORTALADV",
               region="25", justice="8", guess_by_number=False),
    )
}  # fmt: skip

# Earlier names, still accepted as input. Outputs always use the current key.
ALIASES = {
    "jfsc": "trf4-1g-sc",
    "jfrs": "trf4-1g-rs",
    "jfpr": "trf4-1g-pr",
    "tjrs": "tjrs-1g",
    "jfrj": "trf2-1g-rj",
    "jfes": "trf2-1g-es",
}


def pje(key):
    return get(key, "pje")


def esaj(key):
    return get(key, "esaj")


def eproc(key):
    return get(key, "eproc")


def projudi(key):
    return get(key, "projudi")


def stj(key):
    return get(key, "stj")


def tucujuris(key):
    return get(key, "tucujuris")


def jpe(key):
    return get(key, "jpe")


def tjnet(key):
    return get(key, "tjnet")


def get(key: "str | Portal | None", system: str | None = None):
    """Resolve a key (or pass through a Portal) for a wired portal of this system."""
    portal = key if isinstance(key, Portal) else PORTALS.get(ALIASES.get(key, key)) if key else None
    if portal is None or not portal.wired or (system and portal.system != system):
        choices = ", ".join(keys(system))
        raise ValueError(f"portal must be one of {choices}")
    return portal


# Names a certificate login reads whatever the portal: the shared A1 and the profile that picks the method.
SHARED_LOGIN_NAMES = ("PJE_A1_P12", "PJE_A1_PIN", "JURISYNC_CUSTOMER")
# <PREFIX>_AUTH values that send a portal's login to the A1 (the JPe's routes).
CERTIFICATE_ROUTES = ("certificado", "certificate", "a1")


@functools.cache
def _prefix_owners():
    """Every credential prefix -> the portal keys that log in with it, plus each system's own prefix (``PJE_AUTH``,
    ``ESAJ_A1_P12``, ``PJE_A3_*``) -> the system's portal keys."""
    owners = {}
    for key, config in PORTALS.items():
        for prefix in (config.env_prefix, *config.legacy_env_prefixes, config.system.upper()):
            if prefix:
                owners.setdefault(prefix, set()).add(key)
    return owners


def login_reads(key, name):
    """Whether portal ``key``'s login reads the credential ``name``: a name belongs to the longest prefix it starts with
    (``TRF6_PJE_1G_PASSWORD`` is TRF6_PJE_1G's, not TRF6's). The shared names are ``login_names``'s."""
    owners = _prefix_owners()
    owner = max((prefix for prefix in owners if name.startswith(prefix + "_")), key=len, default=None)
    return owner is not None and key in owners[owner]


def login_names(key):
    """A predicate on the credential names portal ``key`` logs in with; None for a key the registry does not know."""
    config = PORTALS.get(key)
    if config is None:
        return None
    certificate = logs_in_with_certificate(config)
    return lambda name: certificate if name in SHARED_LOGIN_NAMES else login_reads(key, name)


def logs_in_with_certificate(config):
    """Whether this portal's login takes the A1 in the current credential scope: the method the customer declares for
    it (else the registry's) is a certificate one, or the portal opts in with ``<PREFIX>_CERT`` or
    ``<PREFIX>_AUTH=certificado``. Only then does the shared A1 count among the credentials it logs in with."""
    from jurisync import customers

    method = customers.declared_method(config) or config.auth
    route = config.env("AUTH").strip().lower()
    return method.startswith("certificate") or config.uses_certificate() or route in CERTIFICATE_ROUTES


# The PJe portals that log in on a page of their own (PJe 1.x, PJeOffice signature), not through the PDPJ's SSO.
OWN_LOGIN = frozenset({"trf6-pje-1g", "trf6-pje-2g"})
# The realm of the PDPJ's national SSO: one account per CPF, whichever court redirects to it.
PDPJ_SSO = f"{PDPJ_SSO_HOST}/realms/pje"
CPF = re.compile(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}")


def login_sso(config):
    """The SSO (host and realm) where this portal's login spends its wrong answers when other portals share it, else
    "": every PJe but its 1.x and own-page logins, and the JPe on its PDPJ route (``jpe.client.auth_route``)."""
    if config.system == "pje":
        return "" if config.pje1x or config.key in OWN_LOGIN else PDPJ_SSO
    if config.system == "jpe":
        route = config.env("AUTH").strip().lower()
        if route:
            return PDPJ_SSO if route in {"pdpj", "sso"} else ""
        if logs_in_with_certificate(config) or config.env("LOGIN"):
            return ""
        return PDPJ_SSO if CPF.fullmatch(config.env("USERNAME").strip()) else ""
    return ""


def login_account(key):
    """The ``login_refusals.Account`` whose budget of wrong answers portal ``key``'s login spends at a shared SSO, or
    None when the portal counts on its own. The user is the CPF as its digits (``000.000.001-91`` and ``00000000191``
    are one account), else the A1 certificate when the login takes it and no user is set; the secret is what the login
    sends besides it (password, authenticator, certificate)."""
    config = PORTALS.get(key)
    sso = login_sso(config) if config is not None else ""
    if config is None or not sso:
        return None
    user = config.env("USERNAME").strip()
    user = re.sub(r"\D", "", user) if CPF.fullmatch(user) else user.lower()
    # The A1 is sent only when it is configured: a PJe registered for the certificate also takes the password.
    a1 = ""
    if certificate.is_configured() and logs_in_with_certificate(config):
        a1 = credentials.signature_of(lambda name: name in certificate.credential_names()) or "a1"
    if not user and not a1:
        return None
    # What the login sends besides the user: the certificate or the password, and the authenticator.
    sent = {"a1": a1} if a1 else {"password": config.env("PASSWORD")}
    sent |= {"2fa": config.env("2FA_DATA"), "2fa-qr": config.env("2FA_QR")}
    return login_refusals.Account(
        sso, credentials.digest({"sso": sso, "user": user or f"a1:{a1}"}, None), credentials.digest(sent, None)
    )


def keys(system):
    return tuple(key for key, portal in PORTALS.items() if portal.wired and portal.system == system)


# Other DNS names of a portal's host (links carry either).
HOST_ALIASES = {"jpe.tjmg.jus.br": "pe.tjmg.jus.br"}


def hosts(system):
    return {PORTALS[key].host for key in keys(system)}


def labor_hosts():
    """PJe-JT host of each registered TRT (``{"trt5": "pje.trt5.jus.br"}``).

    The JTe connector (``connectors/jte``) reads the public consulta of these hosts without login, so it keeps no
    portal of its own: a TRT registered here for the PJe is reachable there too.
    """
    return {
        portal.tribunal.lower(): portal.host
        for key in keys("pje")
        if (portal := PORTALS[key]).tribunal.startswith("TRT")
    }


def for_host(host: str, path: str = ""):
    """The portal serving this host (or a subdomain of it), if any.

    Portals that share a host (TJPE's 1G and 2G) are told apart by the application path of the link.
    """
    host = HOST_ALIASES.get(host, host)
    matches = [portal for portal in PORTALS.values() if host == portal.host or host.endswith("." + portal.host)]
    if len(matches) > 1:
        path = path or ""
        for portal in matches:
            if portal.root != "/" and path.startswith(portal.root):
                return portal
    return matches[0] if matches else None


def for_process(number):
    """Wired-or-not portals that may hold a CNJ process number, most specific first."""
    parts = cnj.parse((number or "").removesuffix("\n"))
    if not parts:
        return []
    justice, region, origin = parts[3:]
    candidates = [
        portal
        for portal in PORTALS.values()
        if portal.guess_by_number and portal.justice == justice and portal.region == region
    ]
    by_origin = [portal for portal in candidates if any(origin.startswith(prefix) for prefix in portal.origins)]
    if by_origin:
        return by_origin
    return [portal for portal in candidates if not portal.origins]


# The ``portal`` field of every tool: the enum holds the keys, and one tool of the server lists them with their hosts.
PORTAL_HELP = "Portal key; see the enum."
PORTAL_NOTE = "\nPortals: "


def portal_note(keys):
    """The portals once, with their hosts: the line ``offer_portals`` (local) and ``Office`` (hosted) add to one tool."""
    return PORTAL_NOTE + ", ".join(f"{key} ({get(key).host})" for key in keys) + "."


def with_portal_note(description, keys):
    return (description or "").partition(PORTAL_NOTE)[0] + portal_note(keys)


def offer_portals(server, keys):
    """List only ``keys`` as the ``portal`` choices of the server's tools, and the portals once, in its first tool.

    An agent shown every wired portal tries the ones the account has no login for. A tool's own choices (a ``const``,
    or an enum such as the PJe draft tools' portals with a filing profile) are never widened: it offers the ones the
    account has, and a tool none of whose own choices the account has is left out of the server. A default the account
    cannot use is dropped, so the caller names the portal. Whenever the choices shrink, the call itself is validated as
    the schema says (``_narrow``): the SDK validates with the function's own argument model, not with the schema.
    """
    keys, noted = list(keys), False
    for tool in server._tool_manager.list_tools():
        field = tool.parameters.get("properties", {}).get("portal")
        if field is None:
            continue
        own = [field["const"]] if "const" in field else field.get("enum")
        choices = [key for key in own if key in keys] if own else keys
        if not choices:
            server._tool_manager.remove_tool(tool.name)
            continue
        if "default" in field and field["default"] not in choices:
            del field["default"]
            required = tool.parameters.setdefault("required", [])
            if "portal" not in required:
                required.append("portal")
        _narrow(tool, "portal", choices, field)
        if "const" in field:
            continue  # its one portal is the account's: kept as it is
        field["enum"] = choices
        field["description"] = PORTAL_HELP
        if not noted:
            tool.description, noted = with_portal_note(tool.description, keys), True


def _narrow(tool, name, choices, field):
    """The tool's argument model takes ``name`` as its schema ``field`` now says: one of ``choices``, with the
    schema's default if it kept one, else required."""
    from typing import Any, Literal, get_args

    from pydantic import Field, create_model
    from pydantic_core import PydanticUndefined

    model = tool.fn_metadata.arg_model
    info = model.model_fields[name]
    if set(get_args(info.annotation)) == set(choices) and ("default" in field) == (not info.is_required()):
        return  # already what the schema says
    default = field.get("default", PydanticUndefined)
    typed = Field(default, description=info.description, alias=info.alias)
    fields: dict[str, Any] = {name: (Literal[tuple(choices)], typed)}
    tool.fn_metadata.arg_model = create_model(model.__name__, __base__=model, **fields)


# The count of refused logins belongs to the credentials that portal logs in with, not to all of the office's, and its
# budget to the account at the SSO when portals share one.
login_refusals.credential_names = login_names
login_refusals.account_of = login_account


def _external_code(source: str, account: str) -> tuple[str, float]:
    from jurisync import registry  # the registry imports this module

    return registry.external_code(source, account)


totp.external_code = _external_code


def _configure_throttles():
    """Every request of the process to a host in ``THROTTLES`` is paced, named by the court that host serves."""
    for host, settings in THROTTLES.items():
        names = dict.fromkeys(portal.tribunal for portal in PORTALS.values() if portal.host == host)
        throttle.configure(host, settings, "/".join(names) or host)


_configure_throttles()
