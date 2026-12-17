"""Authenticator data → TOTP codes, shared by every portal login.

Accepted inputs: ``otpauth://totp/...`` URIs, Google Authenticator exports
(``otpauth-migration://...`` or their base64 ``data``), raw base32 secrets, and
QR images of any of these. Accounts are plain dicts:
``{"secret", "name", "issuer", "algorithm", "digits", "period", "type"}``.

An office whose authenticator lives in another service, which shows the codes but never the key, sets
``otp-source://<source>?account=<name there>`` instead. Its account carries ``source`` and an empty ``secret``, and
every code is asked to that service (``external_code``) when the login needs it. A source that fails stops the login
before any code is sent: no other key is tried.

    python -m jurisync.core.totp IMAGE [--account NUMBER]   # print one secret from a QR
"""

import argparse
import base64
import hashlib
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal, Protocol, cast, overload
from urllib.parse import parse_qs, unquote, urlsplit

import pyotp

from jurisync.core.session_pool import LoginFailed, LoginRejected, MissingLogin

BASE32 = re.compile(r"[A-Za-z2-7 ]+={0,6}")
FRESH_CODE_SECONDS = 8  # a code this close to the end of its window waits for the next one
SOURCE_SCHEME = "otp-source://"

# Set by ``jurisync.portals`` (the core knows no connector): ``external_code(source, account)`` is the current code of
# the account named ``account`` in that service and the seconds it is still valid for.
external_code: Callable[[str, str], tuple[str, float]] | None = None


def _varint(data, offset):
    value = shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, offset
        shift += 7
        if shift > 63:
            break
    raise ValueError("Invalid protobuf varint")


def _proto_fields(data):
    """Yield (field_number, wire_type, value) for a protobuf message."""
    offset = 0
    while offset < len(data):
        key, offset = _varint(data, offset)
        field_number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value, offset = _varint(data, offset)
        elif wire_type == 1:
            value, offset = data[offset : offset + 8], offset + 8
        elif wire_type == 2:
            length, offset = _varint(data, offset)
            value, offset = data[offset : offset + length], offset + length
        elif wire_type == 5:
            value, offset = data[offset : offset + 4], offset + 4
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wire_type}")
        if offset > len(data):
            raise ValueError("Truncated protobuf message")
        yield field_number, wire_type, value


def migration_accounts(encoded: str) -> list[dict[str, Any]]:
    """Decode a Google Authenticator export (URI or its base64 data)."""
    if encoded.startswith("otpauth-migration://"):
        encoded = parse_qs(urlsplit(encoded).query).get("data", [""])[0]
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    accounts = []
    for field, wire, payload in _proto_fields(raw):
        if field != 1 or wire != 2:
            continue
        account = {"name": "", "issuer": "", "algorithm": "sha1", "digits": 6, "period": 30, "type": "totp"}
        for nested_field, nested_wire, value in _proto_fields(payload):
            if nested_wire == 2 and nested_field == 1:
                account["secret"] = base64.b32encode(value).decode()
            elif nested_wire == 2 and nested_field in (2, 3):
                account["name" if nested_field == 2 else "issuer"] = value.decode("utf-8", errors="replace")
            elif nested_wire == 0 and nested_field == 4:
                account["algorithm"] = {2: "sha256", 3: "sha512"}.get(int(value), "sha1")
            elif nested_wire == 0 and nested_field == 5:
                account["digits"] = 8 if value == 2 else 6
            elif nested_wire == 0 and nested_field == 6:
                account["type"] = "hotp" if value == 1 else "totp"
        if account.get("secret"):
            accounts.append(account)
    if not accounts:
        raise ValueError("No TOTP account found in migration data")
    return accounts


def source_account(value: str) -> dict[str, Any]:
    """The account of an ``otp-source://<source>?account=<name>`` value."""
    parts = urlsplit(value)
    name = parse_qs(parts.query).get("account", [""])[0].strip()
    if not parts.netloc or not name:
        raise ValueError("An external authenticator is written otp-source://<source>?account=<name>")
    return {
        "secret": "",
        "name": name,
        "issuer": name,
        "algorithm": "sha1",
        "digits": 6,
        "period": 30,
        "type": "totp",
        "source": parts.netloc.lower(),
    }


def parse_accounts(value: str) -> list[dict[str, Any]]:
    """Return every account in an otpauth URI, migration export, raw secret, or external source."""
    value = value.strip()
    if value.startswith(SOURCE_SCHEME):
        return [source_account(value)]
    # Query parsers decode escapes themselves; decoding %2B early loses Base64 '+' characters.
    if not value.startswith(("otpauth://", "otpauth-migration://")) and "data=" not in value:
        value = unquote(value)
    if value.startswith("otpauth://totp/"):
        otp = cast(pyotp.TOTP, pyotp.parse_uri(value))
        return [
            {
                "secret": otp.secret,
                "name": otp.name or "",
                "issuer": parse_qs(urlsplit(value).query).get("issuer", [""])[0],
                "algorithm": otp.digest().name.lower(),
                "digits": otp.digits,
                "period": otp.interval,
                "type": "totp",
            }
        ]
    if "data=" in value and not value.startswith("otpauth-migration://"):
        value = parse_qs(value).get("data", [value])[0]
    if len(value) <= 64 and BASE32.fullmatch(value):
        return [
            {
                "secret": value.replace(" ", "").upper(),
                "name": "",
                "issuer": "",
                "algorithm": "sha1",
                "digits": 6,
                "period": 30,
                "type": "totp",
            }
        ]
    return migration_accounts(value)


def accounts_from_image(path: str | Path) -> list[dict[str, Any]]:
    """Read the single authenticator QR code in an image."""
    import zxingcpp
    from PIL import Image

    with Image.open(path) as image:
        barcodes = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormats(zxingcpp.BarcodeFormat.QRCode))
    if len(barcodes) != 1:
        raise ValueError(f"Expected one QR code, found {len(barcodes)}")
    value = barcodes[0].text
    if not value.startswith(("otpauth-migration://", "otpauth://totp/")):
        raise ValueError("QR code is not an authenticator TOTP export")
    return parse_accounts(value)


def select_account[A: Mapping[str, Any]](
    accounts: Sequence[A], *, match: str = "", index: int | None = None, label: str = "OTP"
) -> A:
    """Pick one TOTP account: by name/issuer substring (an exact name/issuer breaks a tie) or zero-based index when
    configured, else the only one."""
    selected = None
    if match:
        needle = match.strip().casefold()
        found = [
            account
            for account in accounts
            if needle in account.get("name", "").casefold() or needle in account.get("issuer", "").casefold()
        ]
        exact = [
            account
            for account in found
            if needle in (account.get("name", "").casefold(), account.get("issuer", "").casefold())
        ]
        if len(found) > 1 and len(exact) == 1:  # "Eproc/TRF1" is a substring of "Eproc/TRF10": the exact one wins
            found = exact
        if len(found) > 1:
            raise ValueError(f"{label} profile match is ambiguous")
        selected = found[0] if found else None
    if selected is None and index is not None:
        if not 0 <= index < len(accounts):
            raise ValueError(f"{label} profile index is outside the available profiles")
        selected = accounts[index]
    if selected is None:
        if len(accounts) != 1:
            raise ValueError(f"Set the {label} profile match or zero-based index")
        selected = accounts[0]
    if selected["type"] != "totp":
        raise ValueError(f"{label} selected authenticator profile is not TOTP")
    return selected


class _OtpPortal(Protocol):
    @property
    def env_prefix(self) -> str: ...

    def env(self, name: str, /) -> str: ...

    def env_name(self, name: str, /) -> str: ...


def portal_account[A: Mapping[str, Any]](portal: _OtpPortal, accounts: Sequence[A]) -> A:
    """This portal's account, as configured: OTP_PROFILE_MATCH (written at setup) or OTP_PROFILE_INDEX.
    Login never guesses; an export with several accounts and neither set is an error."""
    return select_account(
        accounts,
        match=portal.env("OTP_PROFILE_MATCH"),
        index=parse_index(portal.env("OTP_PROFILE_INDEX"), portal.env_name("OTP_PROFILE_INDEX")),
        label=portal.env_prefix,
    )


@overload
def configured_account(
    portal: _OtpPortal, missing: type[Exception] = MissingLogin, *, data: str | None = None
) -> dict[str, Any]: ...


@overload
def configured_account(
    portal: _OtpPortal, missing: type[Exception] | None, *, data: str | None = None
) -> dict[str, Any] | None: ...


def configured_account(
    portal: _OtpPortal, missing: type[Exception] | None = MissingLogin, *, data: str | None = None
) -> dict[str, Any] | None:
    """This portal's account from ``<PREFIX>_2FA_DATA`` (or ``data``), else from the ``<PREFIX>_2FA_QR`` image.

    Neither set: ``missing`` is raised before any request, or None is returned when ``missing`` is None.
    """
    data, image = data or portal.env("2FA_DATA"), portal.env("2FA_QR")
    if data:
        return portal_account(portal, parse_accounts(data))
    if image:
        return portal_account(portal, accounts_from_image(Path(image).expanduser()))
    if missing is None:
        return None
    raise missing(
        f"The portal asks for a TOTP code: set {portal.env_name('2FA_DATA')} or {portal.env_name('2FA_QR')} "
        f"(and {portal.env_name('OTP_PROFILE_MATCH')} when the export holds several profiles)"
    )


def match_for_tribunal(accounts: Sequence[Mapping[str, Any]], tribunal: str | None) -> str | None:
    """The OTP_PROFILE_MATCH to store for a tribunal at setup time: the issuer (or name) of the single account
    whose issuer/name names the tribunal as a whole token ("Eproc/TRF4" for TRF4; TRF1 never matches TRF10).
    None when no account or more than one account names it."""
    if not tribunal:
        return None
    pattern = re.compile(rf"(?<![a-z0-9]){re.escape(tribunal)}(?![a-z0-9])", re.IGNORECASE)
    found = [
        account for account in accounts if pattern.search(f"{account.get('issuer', '')} {account.get('name', '')}")
    ]
    return unique_match(accounts, found[0]) if len(found) == 1 else None


def unique_match(accounts: Sequence[Mapping[str, Any]], account: Mapping[str, Any]) -> str | None:
    """The account's issuer, else its name, when that value (used as OTP_PROFILE_MATCH) selects only this account."""
    for value in (account.get("issuer"), account.get("name")):
        if not value:
            continue
        try:
            if select_account(accounts, match=value) is account:
                return value
        except ValueError:
            continue
    return None


def parse_index(value: str | int | None, name: str) -> int | None:
    """Parse an optional zero-based index from configuration."""
    if value in (None, ""):
        return None
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


# The ``generated_windows`` blocks open in this context (thread or task), innermost last: a code another thread makes
# for its own login is neither seen nor refused by them.
_WATCHERS: ContextVar[tuple] = ContextVar("jurisync_totp_watchers", default=())


class WindowInUse(RuntimeError):
    """A code was about to be made in a window ``generated_windows(refuse=...)`` refuses: it was not made."""


class Windows(list[int]):
    """The windows a ``generated_windows`` block saw; ``refused`` is the window a code was not made in, if any."""

    refused: int | None = None


class _Totp(pyotp.TOTP):
    def generate_otp(self, input: int) -> str:  # noqa: A002 - pyotp's name
        _watch(input)
        return super().generate_otp(input)


def _watch(window: int) -> None:
    """Tell the open ``generated_windows`` blocks that a code of ``window`` is about to be used, or refuse it."""
    watchers = _WATCHERS.get()
    for seen, refuse in watchers:
        if window in refuse:
            seen.refused = window
            raise WindowInUse(f"a code of window {window} was already used")
    for seen, _ in watchers:
        seen.append(window)


@contextmanager
def generated_windows(refuse: Iterable[int] = ()) -> Iterator[Windows]:
    """The windows (``timecode``: time // period) of every code generated during the block by its own thread (or
    task), in the order generated: when a code was really made, not when the login that sent it began or ended.
    Codes other threads make meanwhile are not seen nor refused.

    A code about to be made in a window of ``refuse`` is not made: ``WindowInUse`` is raised before anything is sent
    and the window is kept in ``refused`` (a clock that moved back after the caller checked it)."""
    seen = Windows()
    token = _WATCHERS.set((*_WATCHERS.get(), (seen, frozenset(refuse))))
    try:
        yield seen
    finally:
        _WATCHERS.reset(token)


def key_of(account: Mapping[str, Any]) -> tuple[bytes, str, int, int]:
    """What makes an account's codes: the key bytes (however the secret was written: Base32 in any case, with or
    without padding, from a URI or an export), the algorithm, the digits and the period."""
    otp = totp(account)
    return otp.byte_secret(), otp.digest().name.lower(), otp.digits, otp.interval


def totp(account: object) -> pyotp.TOTP:
    account = cast(Mapping[str, Any], account)
    if account.get("source"):
        raise ValueError("This authenticator account gives codes, not its key")
    return _Totp(
        account["secret"],
        digits=account.get("digits", 6),
        interval=account.get("period", 30),
        digest=getattr(hashlib, account.get("algorithm", "sha1")),
    )


def _source_code(account: Mapping[str, Any], now: float) -> tuple[str, float]:
    """The current code of an external account and the seconds left of it. Nothing it cannot give is guessed."""
    if external_code is None:
        raise LoginFailed("No external authenticator source is available here", reason="login_missing")
    code, left = external_code(account["source"], account["name"])
    if not re.fullmatch(r"[0-9]{6,8}", code):
        raise LoginFailed(f"{account['source']} did not answer with an authenticator code", reason="portal_unavailable")
    period = account.get("period", 30)
    _watch(int((now + left - period / 2) // period))
    return code, left


def current_code(account: object, *, clock: Callable[[], float] = time.time) -> str:
    """The code of the current window, however close to its end."""
    account = cast(Mapping[str, Any], account)
    return _source_code(account, clock())[0] if account.get("source") else totp(account).now()


def next_code(
    account: Mapping[str, Any], *, sleep: Callable[[float], None] | None = None, now: float | None = None
) -> str:
    """Wait for the next TOTP window and return its code.

    Portals reject a code that was already used in the current window, for
    example by a login a few seconds earlier; the next window's code is fresh.
    """
    sleep = sleep or time.sleep
    period = account.get("period", 30)
    current = time.time() if now is None else now
    sleep(period - current % period + 1)
    return current_code(account)


def fresh_code(
    account: Mapping[str, Any], *, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep
) -> str:
    """The current code, or the next window's when the current one is about to expire."""
    period = account.get("period", 30)
    now = clock()
    if account.get("source") and period - now % period >= FRESH_CODE_SECONDS:
        code, left = _source_code(account, now)
        if left >= FRESH_CODE_SECONDS:
            return code
        sleep(left + 1)  # the service's clock is a little ahead of this one
        return _source_code(account, clock())[0]
    if period - now % period < FRESH_CODE_SECONDS:
        return next_code(account, sleep=sleep, now=now)
    return totp(account).at(cast(int, now))


@overload
def answer_code[P, F](
    page: P,
    account: Mapping[str, Any] | Callable[[], Mapping[str, Any] | None] | None,
    form_of: Callable[[P], F | None],
    submit: Callable[[P, F, str], P],
    *,
    label: str,
    pause: float | None = 0,
    attempts: int = 2,
    first: Callable[[Mapping[str, Any]], str] | None = None,
    then: Callable[[Mapping[str, Any]], str] | None = None,
    refused: Callable[[P, P], BaseException] | None = None,
    on_retry: Callable[[P], object] | None = None,
    target: None = None,
    final: Callable[[P], object] | Literal[False] | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> P: ...


@overload
def answer_code[P, F, T](
    page: P,
    account: Mapping[str, Any] | Callable[[], Mapping[str, Any] | None] | None,
    form_of: Callable[[P], F | None],
    submit: Callable[[P, T, str], P],
    *,
    label: str,
    pause: float | None = 0,
    attempts: int = 2,
    first: Callable[[Mapping[str, Any]], str] | None = None,
    then: Callable[[Mapping[str, Any]], str] | None = None,
    refused: Callable[[P, P], BaseException] | None = None,
    on_retry: Callable[[P], object] | None = None,
    target: Callable[[P, F], T],
    final: Callable[[P], object] | Literal[False] | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> P: ...


def answer_code[P, F, T](
    page: P,
    account: Mapping[str, Any] | Callable[[], Mapping[str, Any] | None] | None,
    form_of: Callable[[P], F | None],
    submit: Callable[[P, Any, str], P],
    *,
    label: str,
    pause: float | None = 0,
    attempts: int = 2,
    first: Callable[[Mapping[str, Any]], str] | None = None,
    then: Callable[[Mapping[str, Any]], str] | None = None,
    refused: Callable[[P, P], BaseException] | None = None,
    on_retry: Callable[[P], object] | None = None,
    target: Callable[[P, F], T] | None = None,
    final: Callable[[P], object] | Literal[False] | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> P:
    """Answer a code form with the current code (``fresh_code``: the next window's when the current one is about to
    end) and, when the form comes back, once with the next window's (a recent login may have spent the current one).
    Still asked after both: ``LoginRejected`` (``otp_refused``).

    ``form_of(page)`` is the code form, None when no code is asked (``page`` is then returned as is);
    ``submit(page, form, code)`` sends it and returns the next page. ``account`` may be a callable, read only
    when a code is asked.

    ``pause`` is slept before the second code (``None``: not even a zero sleep).
    ``attempts=1`` sends one code only (portals where a second code risks the account). ``first(account)`` gives the
    first code instead of ``fresh_code``, ``then(account)`` the second instead of ``next_code``; ``on_retry(page)``
    runs before the second code; ``refused(page, previous)`` is the exception raised when the form is still asked
    (``previous`` is the page the last code answered).

    ``target(page, form)`` runs once the account is read and before anything else of the attempt (the retry hook, the
    pause, the code): it validates where the form posts and its result is what ``submit`` receives as ``form``.
    ``final(page)`` is how the form is looked for after the last code (default ``form_of``); ``final=False`` returns
    that page as is, for flows whose ``submit`` already decided on the answer.
    """
    previous = page
    for attempt in range(attempts):
        form = form_of(page)
        if form is None:
            return page
        account = cast(Mapping[str, Any], account() if callable(account) else account)
        if target is not None:
            form = target(page, form)
        if attempt:
            if on_retry is not None:
                on_retry(page)
            if pause is not None:
                sleep(pause)
            code = then(account) if then is not None else next_code(account, sleep=sleep, now=clock())
        else:
            code = first(account) if first is not None else fresh_code(account, clock=clock, sleep=sleep)
        previous, page = page, submit(page, cast(T, form), code)
    if final is False:
        return page
    if (final or form_of)(page) is not None:
        if refused is not None:
            raise refused(page, previous)
        raise LoginRejected(f"{label} rejected the OTP", reason="otp_refused")
    return page


def main() -> None:
    parser = argparse.ArgumentParser(description="Print a TOTP secret from an authenticator QR image")
    parser.add_argument("image")
    parser.add_argument("--account", type=int, help="1-based account number when the QR holds several")
    args = parser.parse_args()
    try:
        accounts = accounts_from_image(args.image)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.account is None and len(accounts) > 1:
        for number, account in enumerate(accounts, 1):
            print(f"{number}: {account['issuer'] or '-'} | {account['name'] or '-'} | {account['type'].upper()}")
        parser.error(f"QR contains {len(accounts)} accounts; run again with --account NUMBER")
    number = args.account or 1
    if not 1 <= number <= len(accounts):
        parser.error(f"--account must be between 1 and {len(accounts)}")
    if accounts[number - 1]["type"] != "totp":
        parser.error("selected account is HOTP, not TOTP")
    print(accounts[number - 1]["secret"])


if __name__ == "__main__":
    main()
