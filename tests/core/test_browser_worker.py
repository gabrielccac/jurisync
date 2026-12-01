"""Use real child processes and fake browsers, without Selenium or a portal."""

import ctypes
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from jurisync.core import browser_worker, credentials
from jurisync.core.session_pool import LoginRejected
from tests.core.browser_worker_fakes import callback_task, eproc_authenticates, eproc_hangs, fake_browser


def _failure():
    return RuntimeError("Timed out waiting for the next eproc login step")


def _alive(pid):
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(check):
    deadline = time.monotonic() + 8
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def _assert_reaped(marker):
    pids = [int(pid) for pid in marker.read_text(encoding="ascii").split()]
    assert pids[0] != os.getpid()
    _wait_for(lambda: not any(_alive(pid) for pid in pids))


@pytest.fixture(autouse=True)
def _isolation(monkeypatch):
    monkeypatch.setenv("JURISYNC_BROWSER_MODE", "worker")
    monkeypatch.delenv("JURISYNC_BROWSER_TIMEOUT_SECONDS", raising=False)


@pytest.mark.parametrize("fail", [False, True])
def test_worker_returns_result_or_same_exception_and_reaps_chrome(tmp_path, fail):
    marker = tmp_path / "pids"
    if fail:
        with pytest.raises(LoginRejected, match="^eproc rejected the OTP$") as raised:
            browser_worker.run(fake_browser, marker, fail=True, timeout=30, failure=_failure())
        assert raised.value.reason == "otp_refused"
    else:
        assert browser_worker.run(fake_browser, marker, timeout=30, failure=_failure()) == "cookies"
    _assert_reaped(marker)


def test_hard_timeout_keeps_eproc_error_and_reaps_chrome(tmp_path, monkeypatch):
    from jurisync.connectors.eproc import auth

    marker = tmp_path / "pids"
    monkeypatch.setattr(auth, "_browser_login", eproc_hangs)
    monkeypatch.setenv("JURISYNC_BROWSER_TIMEOUT_SECONDS", "10")
    with pytest.raises(RuntimeError, match="^Timed out waiting for the next eproc login step$"):
        auth.login(str(marker), "synthetic", {"type": "totp"}, portal="tjto-1g")
    _assert_reaped(marker)


def test_eproc_restores_http_session_and_records_otp_window_in_caller(monkeypatch):
    from jurisync.connectors.eproc import auth
    from jurisync.core.totp import generated_windows

    monkeypatch.setattr(auth, "_browser_login", eproc_authenticates)
    account = {"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}
    with generated_windows() as windows:
        session, page, url = auth.login("synthetic", "synthetic", account, portal="tjto-1g")
    try:
        (cookie,) = session.cookies.jar
        assert (cookie.name, cookie.domain, cookie.path) == ("PHPSESSID", "eproc.example.test", "/eproc")
        assert page == "<html>panel</html>" and auth.is_panel(url)
        assert len(windows) == 1
    finally:
        session.close()


def test_bounded_fifo_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("JURISYNC_BROWSER_MAX_WORKERS", "1")
    markers = [tmp_path / f"pids-{index}" for index in range(3)]
    releases = [tmp_path / f"release-{index}" for index in range(3)]
    with ThreadPoolExecutor(max_workers=3) as executor:
        jobs = []
        for index in range(3):
            jobs.append(
                executor.submit(
                    browser_worker.run, fake_browser, markers[index], releases[index], timeout=45, failure=_failure()
                )
            )
            if index == 0:
                _wait_for(markers[0].exists)
            else:
                _wait_for(lambda expected=index: len(browser_worker._WAITING) == expected)
        with pytest.raises(RuntimeError, match="^Timed out waiting for the next eproc login step$"):
            browser_worker.run(fake_browser, tmp_path / "extra", timeout=10, failure=_failure())
        assert not (tmp_path / "extra").exists()
        for index in range(3):
            _wait_for(markers[index].exists)
            assert not any(marker.exists() for marker in markers[index + 1 :])
            releases[index].touch()
            assert jobs[index].result(timeout=10) == "cookies"
            _assert_reaped(markers[index])


def test_retains_callback_scope_without_inheriting_credentials(monkeypatch):
    monkeypatch.setenv("JURISYNC_VAULT_KEY", "synthetic-machine-secret")
    with credentials.scope("office-fixture", {"TEST_ACCOUNT": "synthetic-tenant-secret"}):
        result = browser_worker.run(
            callback_task,
            timeout=30,
            failure=_failure(),
            callback=lambda _: (credentials.tenant(), credentials.env("TEST_ACCOUNT")),
        )
    assert result == (("office-fixture", "synthetic-tenant-secret"), None)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux supervisor enforces resident memory per tree")
def test_memory_limit_reaps_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("JURISYNC_BROWSER_MEMORY_MB", "96")
    marker = tmp_path / "pids"
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="^Timed out waiting for the next eproc login step$"):
        browser_worker.run(fake_browser, marker, hang=True, consume_memory=True, timeout=20, failure=_failure())
    assert time.monotonic() - started < 10
    _assert_reaped(marker)
