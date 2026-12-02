"""An exclusive lock between processes on a state file, for read-modify-write cycles (polls, pipelines)."""

import math
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


class LockBusy(TimeoutError):
    """Another process kept the lock for longer than the caller waits."""


if sys.platform == "win32":
    import msvcrt

    def _try_lock(handle, block):
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle):
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(handle, block):
        fcntl.flock(handle, fcntl.LOCK_EX if block else fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle):
        fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def locked(
    path: str | os.PathLike[str],
    *,
    wait: float = 0.0,
    poll: float = 0.2,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[None]:
    """Hold ``<path>.lock`` exclusively; wait up to ``wait`` seconds for another holder, then raise ``LockBusy``."""
    lock = Path(f"{path}.lock")
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = clock() + wait
    with open(lock, "a+b") as handle:
        while True:
            try:
                _try_lock(handle, wait == math.inf)
                break
            except OSError:
                if clock() >= deadline:
                    raise LockBusy(f"another process is using {os.path.basename(path)}") from None
                sleep(poll)
        try:
            yield
        finally:
            _unlock(handle)
