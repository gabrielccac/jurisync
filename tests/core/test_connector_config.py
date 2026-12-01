"""Connectors read their configuration through ``core.credentials``, on each call, never ``os.environ`` at import."""

import os
import re
from pathlib import Path
from unittest import mock

import pytest

from jurisync.connectors.advbox import documents, parsers
from jurisync.connectors.advbox.session import AdvboxSession
from jurisync.connectors.djen import bridge
from jurisync.core import credentials

CONNECTORS = Path(__file__).resolve().parents[2] / "src" / "jurisync" / "connectors"
# Reads that stay: an OS location (not a setting), and files other open work owns (they are listed there).
ALLOWED = {
    "juridiq/api.py": 'os.environ.get("LOCALAPPDATA")',
    "eproc/client.py": None,
    "esaj/bridge.py": None,
    "pje/filing/run.py": None,
}
ENVIRON = re.compile(r"os\.environ|os\.getenv|\bgetenv\(")


def test_connectors_do_not_read_the_process_environment():
    found = []
    for path in sorted(CONNECTORS.rglob("*.py")):
        relative = path.relative_to(CONNECTORS).as_posix()
        if relative in ALLOWED and ALLOWED[relative] is None:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if ENVIRON.search(line) and not (ALLOWED.get(relative) and ALLOWED[relative] in line):
                found.append(f"{relative}:{number}")
    assert found == [], "use core.credentials (env for an office, machine for the server): " + ", ".join(found)


def test_advbox_address_is_read_per_office_on_each_call():
    with mock.patch.dict(os.environ, {"ADVBOX_BASE_URL": "https://advbox.example.invalid"}):
        assert parsers.base_url() == "https://advbox.example.invalid"
        with credentials.scope("office-a", {"ADVBOX_BASE_URL": "https://a.example.invalid"}):
            assert parsers.base_url() == "https://a.example.invalid"
        with credentials.scope("office-b", {}):
            assert parsers.base_url() == parsers.DEFAULT_BASE_URL
    with mock.patch.dict(os.environ, {"ADVBOX_BASE_URL": ""}):
        assert parsers.base_url() == parsers.DEFAULT_BASE_URL


def test_server_limits_ignore_the_office_scope():
    server = {"ADVBOX_TIMEOUT_SECONDS": "7", "ADVBOX_MAX_DOWNLOAD_BYTES": "10", "DJEN_BRIDGE_URL": "https://b.invalid/"}
    office = {"ADVBOX_TIMEOUT_SECONDS": "1", "ADVBOX_MAX_DOWNLOAD_BYTES": "1", "DJEN_BRIDGE_URL": "https://x.invalid"}
    with mock.patch.dict(os.environ, server), credentials.scope("office-a", office):
        assert AdvboxSession().timeout == 7.0
        assert documents._max_download_bytes() == 10
        assert bridge.bridge_url() == "https://b.invalid"
    with mock.patch.dict(os.environ, {"ADVBOX_MAX_PDF_TEXT_CHARS": ""}):
        assert documents._max_text_chars() == 500_000


@pytest.mark.parametrize("name", ["ADVBOX_BASE_URL", "ADVBOX_SESSION_FILE", "PJE_A1_PIN", "ADVBOX_ALLOW_WRITES"])
def test_office_settings_are_not_machine_settings(name):
    with pytest.raises(ValueError):
        credentials.machine(name)
