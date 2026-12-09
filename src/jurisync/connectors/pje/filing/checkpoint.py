"""The checkpoint file of a local run: which draft it works on and which phases are already done for this payload."""

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5
STILL_ACTIVE = 259


def pid_alive(pid):
    try:
        pid = int(pid)
    except (ValueError, TypeError):
        return False
    if os.name == "nt":
        # os.kill on Windows terminates the process whatever the signal: ask the kernel whether it is still running.
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def write_checkpoint(path, data):
    """Replace the checkpoint atomically (owner-only), so an interrupted write never leaves a broken file."""
    destination = Path(path)
    descriptor, temp = tempfile.mkstemp(dir=destination.parent, prefix=".checkpoint-")
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False, indent=2)
    os.chmod(temp, 0o600)
    os.replace(temp, destination)
