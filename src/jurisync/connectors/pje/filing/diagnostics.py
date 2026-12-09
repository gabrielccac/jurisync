"""Local diagnostic mode of the draft steps: where a stopped step stopped, beyond its exception class.

By default a stopped step logs only the exception's class. An exception's text is never logged, in any mode: some are
built from what the user gave (a classification label in ``jsf.select_option``, a party's name) and some quote a URL
with the draft's ``ca`` token. For a live check on the lawyer's own machine the mode adds the call's reference and the
code locations the error went through: the code's own file, line and function, never the source line or a value. It
is off unless ``--diagnostics`` (the CLI) or ``PJE_FILING_DIAGNOSTICS=1`` turns it on, and never applies inside a
hosted office's call.
"""

import logging
import re
import traceback
from pathlib import Path

from jurisync.core import calls, credentials

ENV = "PJE_FILING_DIAGNOSTICS"
MAX_FRAMES = 30
CODE_FILE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.py$")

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


def _frame(frame: traceback.FrameSummary) -> str:
    name = Path(frame.filename).name
    # A module's file name (adapter.py), never anything else a frame could carry (a path, a template's name).
    return f"{name if CODE_FILE.match(name) else '?'}:{frame.lineno} {frame.name if frame.name.isidentifier() else '?'}"


def locations(error: BaseException) -> list[str]:
    """Where the error went through, innermost last, for it and the errors it was raised from: code locations only."""
    found: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = traceback.extract_tb(current.__traceback__)[-MAX_FRAMES:]
        found.append(type(current).__name__ + ": " + " > ".join(_frame(frame) for frame in frames))
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return found


def stopped(logger: logging.Logger, what: str, error: BaseException, level: int = logging.INFO) -> None:
    """Log that a step stopped (``what`` is a fixed text): the exception's class always; in the mode also the call's
    reference and the code locations."""
    if not enabled():
        logger.log(level, "%s (%s)", what, type(error).__name__)
        return
    logger.log(
        level, "%s (%s, ref=%s) at %s", what, type(error).__name__, calls.current() or "-", " | ".join(locations(error))
    )
