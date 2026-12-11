"""Local diagnostic mode of the draft steps: where a stopped step stopped, beyond its exception class.

By default a stopped step logs only the exception's class. An exception's text is never logged, in any mode: some are
built from what the user gave (a classification label in ``jsf.select_option``, a party's name) and some quote a URL
with the draft's ``ca`` token. For a live check on the lawyer's own machine the mode adds the call's reference and the
code locations the error went through: the code's own file, line and function, never the source line or a value. It
is off unless ``--diagnostics`` (the CLI) or ``PJE_FILING_DIAGNOSTICS=1`` turns it on, and never applies inside a
hosted office's call.

In the mode, an answer that left a step inconclusive is also kept for inspection, sanitized (``sanitize_html``: every
letter of the page's text and of the values it carries becomes "x", every run of five or more digits becomes zeros,
the ViewState and the links' query strings are removed), in ``PJE_FILING_DIAGNOSTICS_DIR`` (default
``~/.cache/jurisync/pje-diagnostics``). Only the file's name is logged.
"""

import logging
import os
import re
import time
import traceback
from contextvars import ContextVar
from pathlib import Path

from bs4 import BeautifulSoup, Comment

from jurisync.core import calls, credentials
from jurisync.paths import user_cache

ENV = "PJE_FILING_DIAGNOSTICS"
MAX_FRAMES = 30
CODE_FILE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.py$")

_requested = False
_last_answer: ContextVar[str | None] = ContextVar("pje_filing_last_answer", default=None)
LETTER = re.compile(r"[^\W\d_]")
LONG_NUMBER = re.compile(r"\d{5,}")
QUOTED = re.compile(r"(['\"])([^'\"\n]*\s[^'\"\n]*)\1")
TEXT_ATTRIBUTES = ("value", "title", "alt", "placeholder", "data-dz-name", "label")
LINK_ATTRIBUTES = ("href", "src", "action", "content")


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


def remember(html: str) -> None:
    """Keep the last answer of this call, only in the mode (nothing is kept otherwise)."""
    if enabled():
        _last_answer.set(html)


def sanitize_html(html: str) -> str:
    """The answer with no personal data left: text letters as "x", long numbers as zeros, no ViewState, no query."""
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.find_all("input", attrs={"name": "javax.faces.ViewState"}) + soup.find_all(id="ajax-view-state"):
        node.decompose()
    for text in soup.find_all(string=True):
        if isinstance(text, Comment):
            text.replace_with(Comment(""))
        elif text.parent is not None and text.parent.name in ("script", "style"):
            # Code stays readable; a quoted string with a space in it (a sentence, a name) does not.
            text.replace_with(QUOTED.sub(lambda m: m[1] + LETTER.sub("x", m[2]) + m[1], str(text)))
        else:
            text.replace_with(LETTER.sub("x", str(text)))
    for tag in soup.find_all(True):
        for attribute in TEXT_ATTRIBUTES:
            if isinstance(tag.get(attribute), str):
                tag[attribute] = LETTER.sub("x", str(tag[attribute]))
        for attribute in LINK_ATTRIBUTES:
            value = tag.get(attribute)
            if isinstance(value, str) and "?" in value:
                tag[attribute] = value.split("?", 1)[0] + "?x"
    return LONG_NUMBER.sub(lambda m: "0" * len(m[0]), str(soup))


def keep_answer(reason: str, logger: logging.Logger) -> Path | None:
    """In the mode, write the last answer, sanitized, for inspection; log only the file's name."""
    html = _last_answer.get()
    if not enabled() or not html:
        return None
    directory = user_cache("pje-diagnostics", ENV + "_DIR")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{re.sub(r'[^a-z0-9-]', '-', reason)}.html"
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(sanitize_html(html))
    logger.info("PJe answer kept for diagnosis as %s", target.name)
    return target
