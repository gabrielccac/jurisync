"""Run one browser task in a disposable process, with machine-wide settings for this server."""

import ctypes
import math
import os
import pickle
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, wait
from contextlib import contextmanager, suppress
from contextvars import ContextVar, copy_context
from ctypes import wintypes
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from anyio import NoEventLoopError, from_thread

from jurisync.core import credentials
from jurisync.core.errors import PortalUnavailable
from jurisync.core.session_pool import SessionBusy

_READY = threading.Condition()
_WAITING: deque[object] = deque()
_ACTIVE = 0
_MIB = 1024**2
_CALLBACK_DRAIN_SECONDS = 60
_CANCEL_POLL_SECONDS = 0.2
_CALLBACK: ContextVar[Callable[..., Any] | None] = ContextVar("browser_callback", default=None)

# Browser/OS settings only. Proxy URLs can contain credentials, so inherit only the bypass list.
_BROWSER_ENV = frozenset(
    [
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "ALLUSERSPROFILE",
        "LANG",
        "LANGUAGE",
        "TZ",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "LD_LIBRARY_PATH",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NO_PROXY",
        "PYTHONPATH",
    ]
)


def enabled() -> bool:
    return credentials.machine("JURISYNC_BROWSER_MODE", "worker").strip().lower() != "in-process"


def _positive_setting(name, default):
    try:
        value = type(default)(credentials.machine(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 and math.isfinite(value) else default


def _remaining(deadline):
    with suppress(NoEventLoopError):
        from_thread.check_cancelled()
    return deadline - time.monotonic()


@contextmanager
def _slot(limit, deadline, failure, exchange_done):
    # Bound both running jobs and waiting callers. Admission is FIFO within this process.
    global _ACTIVE
    with _READY:
        if len(_WAITING) >= limit * 2:
            raise SessionBusy("A fila de tarefas de navegador está cheia. Tente de novo em um minuto.")
        ticket = object()
        _WAITING.append(ticket)
        try:
            while True:
                remaining = _remaining(deadline)
                if remaining <= 0:
                    raise failure
                if limit > _ACTIVE and _WAITING[0] is ticket:
                    break
                _READY.wait(min(remaining, _CANCEL_POLL_SECONDS))
            _ACTIVE += 1
        finally:
            _WAITING.remove(ticket)
            _READY.notify_all()
    try:
        yield
    finally:
        # A native callback may outlive the killed browser. Hold its slot even after the caller stops waiting.
        try:
            if not exchange_done.cancel():
                wait((exchange_done,), timeout=_CALLBACK_DRAIN_SECONDS)
        finally:
            exchange_done.add_done_callback(_release_slot)


def _release_slot(_done):
    global _ACTIVE
    with _READY:
        _ACTIVE -= 1
        _READY.notify_all()


def run[T](
    task: Callable[..., T],
    *args: Any,
    timeout: float,
    failure: Exception,
    callback: Callable[..., Any] | None = None,
    **kwargs: Any,
) -> T:
    """Run an importable function on private pipes. Use the caller's failure only when the deadline expires."""
    if not enabled():
        token = _CALLBACK.set(callback)
        try:
            return task(*args, **kwargs)
        finally:
            _CALLBACK.reset(token)
    timeout = _positive_setting("JURISYNC_BROWSER_TIMEOUT_SECONDS", float(timeout))
    deadline = time.monotonic() + timeout
    limit = _positive_setting("JURISYNC_BROWSER_MAX_WORKERS", 2)
    memory = _positive_setting("JURISYNC_BROWSER_MEMORY_MB", 2048) * _MIB
    exchange_done: Future[None] = Future()
    with _slot(limit, deadline, failure, exchange_done):
        with tempfile.TemporaryDirectory(prefix="jurisync-browser-", ignore_cleanup_errors=True) as temporary:
            try:
                result = _run(task, args, kwargs, callback, deadline, memory, temporary, exchange_done)
            except subprocess.TimeoutExpired:
                raise failure from None
            except EOFError:
                raise PortalUnavailable("The browser worker exited without returning a result") from None
    return _unwrap(result)


def call_parent(*args: object) -> Any:
    callback = _CALLBACK.get()
    if callback is None:
        raise RuntimeError("No browser callback was configured")
    return callback(*args)


def _run(task, args, kwargs, callback, deadline, memory, temporary, exchange_done):
    # None of the payload is written until the platform's process containment is in place.
    payload = pickle.dumps((task, args, kwargs))
    env = {key: value for key, value in os.environ.items() if key.upper() in _BROWSER_ENV or key.startswith("LC_")}
    env.update(TEMP=temporary, TMP=temporary, TMPDIR=temporary)
    remaining = _remaining(deadline)
    command = [sys.executable, "-m", "jurisync.core.browser_worker", str(os.getpid()), str(memory)]
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, remaining)
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=os.name == "posix",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        job = None
        stopping = threading.Event()
        try:
            if os.name == "nt":
                job = _WindowsJob(memory)
            assert process.stdin is not None and process.stdout is not None
            future = Future()
            context = copy_context()
            request, reply = process.stdin, process.stdout

            def exchange():
                if not exchange_done.set_running_or_notify_cancel():
                    return
                try:
                    future.set_result(context.run(_exchange, request, reply, payload, callback, job, stopping))
                except BaseException as error:  # noqa: BLE001 - forward interruptions from the exchange thread too
                    future.set_exception(error)
                finally:
                    exchange_done.set_result(None)

            threading.Thread(target=exchange, daemon=True).start()
            while not future.done():
                remaining = _remaining(deadline)
                if remaining <= 0:
                    if process.poll() is not None:
                        raise EOFError
                    raise subprocess.TimeoutExpired(command, remaining)
                wait((future,), timeout=min(remaining, _CANCEL_POLL_SECONDS))
            result = future.result()
            if process.wait(timeout=max(0, _remaining(deadline))) != 0:
                raise EOFError
            return result
        finally:
            stopping.set()
            if job is not None:
                job.close()
            if process.poll() is None:
                _stop(process)
            if os.name == "posix" and sys.platform != "linux":
                # Cover POSIX systems without Linux's subreaper.
                _signal_group(process.pid, signal.SIGKILL)


def _exchange(request, reply, payload, callback, job, stopping):
    kind, pid = pickle.load(reply)
    if kind != "ready":
        raise EOFError
    if job is not None:
        job.assign(pid)
    request.write(payload)
    request.flush()
    while True:
        kind, value = pickle.load(reply)
        if kind == "result":
            return value
        if kind != "callback" or callback is None or stopping.is_set():
            raise EOFError
        pickle.dump(_outcome(callback, *value), request)
        request.flush()


def _outcome(task, *args, **kwargs):
    try:
        return "value", task(*args, **kwargs)
    except HTTPError as error:
        # HTTPError owns a live response stream and its constructor cannot be called with Exception.args.
        return "http_error", (error.url, error.code, error.msg, error.headers)
    except Exception as error:  # noqa: BLE001 - transfer the original exception across the boundary
        name = f"{type(error).__module__}.{type(error).__qualname__}"
        try:
            encoded = pickle.dumps(error)
        except Exception:  # noqa: BLE001 - native exceptions can carry state that pickle cannot serialize
            encoded = None
        return "error", (name, str(error), encoded)


def _unwrap(outcome):
    kind, value = outcome
    if kind == "value":
        return value
    if kind == "http_error":
        raise HTTPError(*value, fp=None)
    name, message, encoded = value
    if encoded is not None:
        try:
            error = pickle.loads(encoded)
        except Exception:  # noqa: BLE001 - some exception constructors cannot round-trip through pickle
            pass
        else:
            raise error
    raise RuntimeError(f"{name}: {message}")


def _signal_group(pid, sig):
    try:
        os.killpg(pid, sig)  # pyright: ignore[reportAttributeAccessIssue]
    except ProcessLookupError:
        pass


def _stop(process):
    if sys.platform == "linux":
        # Let the supervisor reap Chrome descendants that started their own sessions.
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _signal_group(process.pid, signal.SIGKILL)
    else:
        process.kill()
    process.wait()


def _worker():
    # Keep both IPC channels private from native code and Chrome subprocesses.
    with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as request, os.fdopen(os.dup(sys.stdout.fileno()), "wb") as reply:
        with open(os.devnull, "r+b") as quiet:
            os.dup2(quiet.fileno(), sys.stdin.fileno())
            os.dup2(quiet.fileno(), sys.stdout.fileno())
            if os.name == "nt":
                # Native libraries and subprocesses use the Win32 standard handles.
                import msvcrt

                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.SetStdHandle.argtypes = (wintypes.DWORD, wintypes.HANDLE)
                for stream, handle in ((sys.stdin, -10), (sys.stdout, -11)):
                    if not kernel.SetStdHandle(handle, msvcrt.get_osfhandle(stream.fileno())):
                        raise ctypes.WinError()
        pickle.dump(("ready", os.getpid()), reply)
        reply.flush()
        task, args, kwargs = pickle.load(request)
        # SeleniumBase also writes auxiliary files in its working directory.
        os.chdir(os.environ["TMPDIR"])

        def callback(*values):
            pickle.dump(("callback", values), reply)
            reply.flush()
            return _unwrap(pickle.load(request))

        token = _CALLBACK.set(callback)
        try:
            pickle.dump(("result", _outcome(task, *args, **kwargs)), reply)
        finally:
            _CALLBACK.reset(token)


def _linux_children(pid):
    for path in Path(f"/proc/{pid}/task").glob("*/children"):
        try:
            yield from map(int, path.read_text(encoding="ascii").split())
        except (ProcessLookupError, FileNotFoundError):
            continue


def _linux_memory():
    pages = 0
    pending = list(_linux_children(os.getpid()))
    while pending:
        pid = pending.pop()
        try:
            # Private plus shared resident pages conservatively bound the tree's total usage.
            pages += int(Path(f"/proc/{pid}/statm").read_text(encoding="ascii").split()[1])
        except (FileNotFoundError, ProcessLookupError, IndexError):
            continue
        pending.extend(_linux_children(pid))
    return pages * os.sysconf("SC_PAGE_SIZE")  # pyright: ignore[reportAttributeAccessIssue]


def _linux_supervise(parent, memory):
    def interrupted(_sig, _frame):
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, interrupted)
    libc = ctypes.CDLL(None, use_errno=True)
    # Reparent detached Chrome processes here, and clean up if the MCP server itself dies.
    if libc.prctl(36, 1, 0, 0, 0) or libc.prctl(1, signal.SIGTERM, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Browser process supervision is unavailable")
    if os.getppid() != parent:
        return
    is_task = False
    try:
        pid = os.fork()  # pyright: ignore[reportAttributeAccessIssue]
        if pid == 0:
            is_task = True
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            return _worker()
        while True:
            finished, status = os.waitpid(pid, os.WNOHANG)  # pyright: ignore[reportAttributeAccessIssue]
            if finished:
                raise SystemExit(os.waitstatus_to_exitcode(status))
            if _linux_memory() > memory:
                raise SystemExit(1)
            time.sleep(0.2)
    finally:
        if not is_task:
            _linux_reap()


def _linux_reap():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0]:  # pyright: ignore[reportAttributeAccessIssue]
                continue
        except ChildProcessError:
            return
        for child in _linux_children(os.getpid()):
            try:
                os.kill(child, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue]
            except ProcessLookupError:
                pass
        time.sleep(0.01)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_time", ctypes.c_longlong),
        ("per_job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io_counters", ctypes.c_ulonglong * 6),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _WindowsJob:
    """The kernel closes the whole browser tree when this noninherited handle is closed."""

    def __init__(self, memory: int) -> None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
        handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
        kernel.CreateJobObjectW.argtypes, kernel.CreateJobObjectW.restype = (pointer, wintypes.LPCWSTR), handle
        kernel.SetInformationJobObject.argtypes = (handle, ctypes.c_int, pointer, dword)
        kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = (dword, wintypes.BOOL, dword), handle
        kernel.AssignProcessToJobObject.argtypes = (handle, handle)
        kernel.CloseHandle.argtypes = (handle,)
        self._kernel = kernel
        self._lock = threading.Lock()
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError()  # pyright: ignore[reportAttributeAccessIssue]
        try:
            limits = _JobLimits()
            limits.basic.flags = 0x2000 | 0x200  # KILL_ON_JOB_CLOSE | JOB_MEMORY
            limits.job_memory = memory
            if not kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError()  # pyright: ignore[reportAttributeAccessIssue]
        except BaseException:
            self.close()
            raise

    def assign(self, pid: int) -> None:
        # The PID reported by the real interpreter can differ from the virtualenv launcher PID.
        with self._lock:
            if not self._handle:
                raise EOFError
            process = self._kernel.OpenProcess(0x101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not process:
                raise ctypes.WinError()  # pyright: ignore[reportAttributeAccessIssue]
            try:
                if not self._kernel.AssignProcessToJobObject(self._handle, process):
                    raise ctypes.WinError()  # pyright: ignore[reportAttributeAccessIssue]
            finally:
                self._kernel.CloseHandle(process)

    def close(self) -> None:
        with self._lock:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


if __name__ == "__main__":
    # Functions loaded by pickle import this module by its package name.
    sys.modules["jurisync.core.browser_worker"] = sys.modules[__name__]
    if sys.platform == "linux":
        _linux_supervise(int(sys.argv[1]), int(sys.argv[2]))
    else:
        _worker()
