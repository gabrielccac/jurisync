"""Authenticator codes an office keeps in Juridiq ("Autenticador"), for the court logins that ask for one.

Juridiq shows the six digits and how long they last, never the key. ``core.totp`` asks here for a code when the
office's ``<PREFIX>_2FA_DATA`` is ``otp-source://juridiq?account=<name in Juridiq>``. Read-only: ``GET
/authenticator/accounts`` and ``GET /authenticator/accounts/<id>/code``. A failure here is never a refusal of the
court's credentials, so it spends none of the account's wrong answers (``core.login_refusals``).
"""

from typing import Any
from urllib.parse import quote

from curl_cffi.requests.exceptions import RequestException

from jurisync.connectors.juridiq.api import JuridiqApi, JuridiqError, JuridiqLoginMissing
from jurisync.core.session_pool import LoginFailed


def _find(accounts: Any, name: str) -> str:
    """The id of the one account with this name; names repeat only by the office's mistake, and none is guessed."""
    wanted = name.strip().casefold()
    found = [
        item
        for item in (accounts if isinstance(accounts, list) else [])
        if isinstance(item, dict)
        and wanted in {str(item.get(field) or "").strip().casefold() for field in ("issuer", "label")}
    ]
    if len(found) != 1 or not found[0].get("id"):
        raise LoginFailed(
            f"Juridiq has {len(found) or 'no'} authenticator account{'s' if len(found) > 1 else ''} named "
            f'"{name}"; no code was sent to the court',
            reason="login_missing",
        )
    return str(found[0]["id"])


def current_code(name: str) -> tuple[str, float]:
    """``(code, seconds left)`` of the account ``name`` in the office's Juridiq."""
    api = JuridiqApi()
    try:
        account = _find(api.json("/authenticator/accounts"), name)
        answer: Any = api.json(f"/authenticator/accounts/{quote(account, safe='')}/code")
        return str(answer["code"]), float(answer["secondsRemaining"])
    except JuridiqLoginMissing as error:
        raise LoginFailed(
            f"The authenticator code comes from Juridiq, which has no login here: {error}", reason="login_missing"
        ) from None
    except JuridiqError as error:
        refused = error.status in (400, 401, 403)
        raise LoginFailed(
            "The authenticator code comes from Juridiq, which "
            + ("refused this office's login" if refused else "did not give it")
            + f" (HTTP {error.status}); no code was sent to the court",
            reason="login_missing" if refused else "portal_unavailable",
        ) from None
    except (RequestException, KeyError, TypeError, ValueError) as error:
        raise LoginFailed(
            f"The authenticator code comes from Juridiq, which did not give it ({type(error).__name__}); no code was "
            "sent to the court",
            reason="portal_unavailable",
        ) from None
    finally:
        api.close()
