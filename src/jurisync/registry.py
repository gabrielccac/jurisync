"""Every connector in one place: the module that serves it, what closes its sessions, its portals or service login,
and the tools the hosted server keeps off or grants per office.

``install.serve``, ``install.setup`` and ``hosted`` read this list instead of keeping their own, so a connector added
here is served, registered, checked and forgotten everywhere.
"""

import importlib
from dataclasses import dataclass
from functools import reduce

from jurisync import customers, portals
from jurisync.core import credentials


@dataclass(frozen=True)
class Connector:
    name: str
    label: str
    close: str | None = "sessions.close"  # attribute path called on exit
    login: tuple = ()  # account variables of a service without portals (ADVBOX, Juridiq)
    settings: tuple = ()  # other variables of that service an office may set
    device: str = ""  # the one of them the service only gives once the client passes a code (ADVBOX device id)
    local_only_tools: frozenset = frozenset()  # tools that only work on the office's computer
    # Tools offered only to an office whose Certisign cloud A3 the server signs (``core.remoteid.enabled``).
    cloud_a3_tools: frozenset = frozenset()
    write_grant: str = ""  # variable that controls whether the office sees and calls the writes
    write_tools: frozenset = frozenset()  # the tools that grant opens
    write_default: bool = False
    group: str = ""  # hosted connector it is served in ("tribunais"); empty: its own, at /<name>/mcp

    @property
    def module(self):
        return f"jurisync.connectors.{self.name}.server"

    @property
    def command(self):
        return f"jurisync-{self.name}"

    def writes_allowed(self) -> bool:
        """Resolve the grant using the current office's settings."""
        value = credentials.env(self.write_grant).strip().lower()
        return value != "false" if self.write_default else value == "true"

    def portals(self):
        """Its portal keys; empty for a service."""
        return portals.keys(self.name)

    def sessions(self):
        """The connector's session pool."""
        return importlib.import_module(self.module).sessions

    def pool(self):
        """Its ``SessionPool``; None for a service that keeps no portal session."""
        return getattr(importlib.import_module(self.module), "sessions", None)

    def load(self, **options):
        """``(MCPServer, close callback or None)``; ``options`` go to ``create_server``."""
        module = importlib.import_module(self.module)
        return module.create_server(**options), (reduce(getattr, self.close.split("."), module) if self.close else None)


# Court systems and DJEN: one hosted connector, so an office adds one URL for every court it has. A future court write
# can declare write_grant/write_tools and use the default opt-in policy.
COURTS = "tribunais"
CONNECTORS = {
    connector.name: connector
    for connector in (
        Connector(
            "pje",
            "PJe",
            group=COURTS,
            # The filing run folders these read are on the computer that wrote the drafts; writes stay local too, and
            # so does the draft search of the same TRF5 filing workflow.
            local_only_tools=frozenset(
                {
                    "pje_fill_draft",
                    "pje_delete_draft",
                    "pje_get_draft_status",
                    "pje_get_draft",
                    "pje_search_pending_drafts",
                    "pje_get_filing_guide",
                    "pje_list_filing_options",
                    "pje_search_filing_subjects",
                }
            ),
            cloud_a3_tools=frozenset({"pje_verify_a3_code"}),
            # Hands a logged-in PJe session to the user's browser (core.handoff): the same grant as the draft writes.
            # Its exchange endpoint runs only in the hosted app; locally the tool answers not_supported.
            write_grant="PJE_ALLOW_DRAFT_WRITES",
            write_tools=frozenset({"pje_create_draft_handoff"}),
        ),
        Connector("eproc", "Eproc", group=COURTS, cloud_a3_tools=frozenset({"eproc_verify_a3_code"})),
        Connector("esaj", "e-SAJ", group=COURTS),
        Connector("projudi", "Projudi", group=COURTS),
        Connector("stj", "STJ", group=COURTS),
        Connector("tucujuris", "Tucujuris", group=COURTS),
        Connector("jpe", "JPe", group=COURTS),
        Connector("tjnet", "Portal do Advogado TJSE", group=COURTS),
        Connector("djen", "DJEN", close=None, group=COURTS),
        # Public PJe-JT consulta of the TRTs (pauta de sessões/audiências): no login, no portal of its own.
        Connector("jte", "JTe", close=None, group=COURTS),
        Connector(
            "advbox",
            "ADVBOX",
            close="client.close",
            login=("ADVBOX_EMAIL", "ADVBOX_PASSWORD"),
            settings=("ADVBOX_BASE_URL", "ADVBOX_DEVICE_ID", "ADVBOX_UPLOAD_FOLDER"),
            device="ADVBOX_DEVICE_ID",
            write_grant="ADVBOX_ALLOW_WRITES",
            write_default=True,
            write_tools=frozenset(
                {
                    "advbox_create_folder",
                    "advbox_upload_files",
                    "advbox_upload_link",
                    "advbox_create_task",
                    "advbox_update_task",
                    "advbox_complete_task",
                    "advbox_delete_task",
                    "advbox_update_lawsuit_stage",
                    "advbox_create_customer",
                    "advbox_update_customer",
                    "advbox_create_lawsuit",
                    "advbox_update_lawsuit",
                    "advbox_create_movement",
                    "advbox_delete_movement",
                    "advbox_create_transaction",
                    "advbox_update_file",
                    "advbox_delete_file",
                    "advbox_create_template",
                    "advbox_update_template",
                    "advbox_create_document",
                    "advbox_update_archive",
                    "advbox_create_comment",
                    "advbox_create_workflow",
                    "advbox_update_workflow",
                }
            ),
        ),
        Connector(
            "juridiq",
            "Juridiq",
            close=None,
            login=("JURIDIQ_EMAIL", "JURIDIQ_PASSWORD"),
            write_grant="JURIDIQ_ALLOW_WRITES",
            write_default=True,
            # Registered only with allow_writes=True; a test compares both builds with this list.
            write_tools=frozenset(
                {
                    "juridiq_create_event",
                    "juridiq_create_file_folder",
                    "juridiq_create_lawsuit",
                    "juridiq_create_record",
                    "juridiq_create_tag",
                    "juridiq_create_task",
                    "juridiq_create_task_template",
                    "juridiq_delete_lawsuit",
                    "juridiq_delete_file",
                    "juridiq_delete_record",
                    "juridiq_delete_tag",
                    "juridiq_delete_task",
                    "juridiq_delete_task_template",
                    "juridiq_mark_publicacoes_read",
                    "juridiq_update_lawsuit",
                    "juridiq_update_record",
                    "juridiq_update_tag",
                    "juridiq_update_task",
                    "juridiq_update_task_template",
                    "juridiq_upload_person_file",
                }
            ),
        ),
    )
}
SERVICES = tuple(name for name, connector in CONNECTORS.items() if connector.login)
GROUPS = {COURTS: tuple(name for name, connector in CONNECTORS.items() if connector.group == COURTS)}
PROTOCOLO = "protocolo"  # hosted workflow, outside the connector registry and the combined MCP server


def endpoints(names, *, protocolo=False):
    """The hosted paths an office with these connectors adds: its group once, then each ungrouped one."""
    paths = []
    for name in names:
        group = CONNECTORS[name].group if name in CONNECTORS else ""
        path = f"/{group or name}/mcp"
        if path not in paths:
            paths.append(path)
    return [*paths, f"/{PROTOCOLO}/mcp"] if protocolo else paths


def get(name):
    try:
        return CONNECTORS[name]
    except KeyError:
        raise ValueError(f"Unknown connector {name}; known: {', '.join(CONNECTORS)}") from None


def of_portal(key):
    """The connector that serves a portal key."""
    return get(portals.get(key).system)


def portal_auth_method(config: portals.Portal) -> str | None:
    """The connector's login route under the current credential scope."""
    match config.system:
        case "eproc":
            from jurisync.connectors.eproc.client import auth_method

            return auth_method(config.key)
        case "pje":
            from jurisync.connectors.pje.auth.sessions import auth_method

            return auth_method(config.key)
        case "esaj":
            from jurisync.connectors.esaj.cas import uses_password

            if customers.declared_method(config) == customers.PUBLIC:
                return customers.PUBLIC
            return "password" if uses_password(config) else config.auth
        case "jpe":
            from jurisync.connectors.jpe import client

            try:
                return client.auth_method(config.key)
            except client.MissingCredentials:
                return None
        case _:
            return config.auth


def label(name):
    return CONNECTORS[name].label if name in CONNECTORS else name
