"""Local diagnostic mode of the draft steps: what a stopped step says, beyond its exception class.

By default a stopped step logs only the exception's class: the messages are the code's own fixed strings, but an error
from a library (a connection error, say) may quote a URL with the draft's ``ca`` token. For a live check on the
lawyer's own machine the mode also logs the message and the traceback, both through ``sanitize_diagnostics`` (no URL,
path, token or CPF), and the traceback as code locations only (file name, line, function), never the source or the
values. It is off unless ``--diagnostics`` (the CLI) or ``PJE_FILING_DIAGNOSTICS=1`` turns it on, and never applies
inside a hosted office's call.
"""

import logging
import traceback
from pathlib import Path

from jurisync.core import credentials
from jurisync.core.mcp import sanitize_diagnostics

ENV = "PJE_FILING_DIAGNOSTICS"
MAX_FRAMES = 30

_requested = False


def enable(on: bool = True) -> None:
    """Turn the mode on (the CLI's ``--diagnostics``) or off for this process."""
    global _requested
    _requested = on


def enabled() -> bool:
    """On only locally (no tenant in scope), and only when asked for."""
    if credentials.tenant():
        return False
    return _requested or credentials.env(ENV).strip().lower() in ("1", "true", "yes", "on")


def locations(error: BaseException) -> list[str]:
    """Where the error went through, innermost last, for it and the errors it was raised from: code locations only."""
    found: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = traceback.extract_tb(current.__traceback__)[-MAX_FRAMES:]
        found.append(
            type(current).__name__ + ": " + " > ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames)
        )
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return found


def stopped(logger: logging.Logger, what: str, error: BaseException, level: int = logging.INFO) -> None:
    """Log that a step stopped: the exception's class always; its sanitized message and locations in the mode."""
    if not enabled():
        logger.log(level, "%s (%s)", what, type(error).__name__)
        return
    logger.log(
        level,
        "%s (%s: %s) at %s",
        what,
        type(error).__name__,
        sanitize_diagnostics(str(error)),
        " | ".join(sanitize_diagnostics(line) for line in locations(error)),
    )
