"""Importable browser tasks with minimal imports for the worker's startup deadline."""

import os
import subprocess
import sys
import time
from pathlib import Path

from jurisync.connectors.esaj.bridge import BrowserBridge


class LoopbackBridge(BrowserBridge):
    def _launch(self):
        return self.endpoint


def fake_browser(marker, release=None, *, fail=False, hang=False, consume_memory=False):
    chrome = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=sys.platform == "linux"
    )
    marker = Path(marker)
    ready = marker.with_suffix(".tmp")
    ready.write_text(f"{os.getpid()} {chrome.pid}", encoding="ascii")
    ready.replace(marker)
    if fail:
        from jurisync.core.session_pool import LoginRejected

        raise LoginRejected("eproc rejected the OTP", reason="otp_refused")
    memory = bytearray(100 * 1024**2) if consume_memory else b""
    if hang:
        time.sleep(300)
    if release is not None:
        while not Path(release).exists():
            time.sleep(0.02)
    return "cookies" if not memory else len(memory)


def eproc_hangs(marker, _password, _portal, _certificate):
    return fake_browser(marker, hang=True)


def eproc_calls_certificate(marker, _password, _portal, _certificate):
    from jurisync.core import browser_worker

    Path(marker).write_text(str(os.getpid()), encoding="ascii")
    return browser_worker.call_parent("certificate", {})


def proxy_environment():
    return sorted(key for key in os.environ if key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"})


def eproc_authenticates(_name, _password, _portal, _certificate):
    from jurisync.core import browser_worker

    code = browser_worker.call_parent("fresh_otp")
    assert len(code) == 6 and code.isdigit()
    return (
        [{"name": "PHPSESSID", "value": "fixture", "domain": "eproc.example.test", "path": "/eproc"}],
        "<html>panel</html>",
        "https://eproc.example.test/eproc/controlador.php?acao=painel_adv_listar",
    )


def callback_task():
    from jurisync.core import browser_worker

    assert sys.stdin.buffer.read(1) == b""
    assert Path.cwd() == Path(os.environ["TMPDIR"])
    return browser_worker.call_parent("test"), os.getenv("JURISYNC_VAULT_KEY")
