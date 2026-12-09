"""Which login a PJe session came from: the method used and, for an A1, the CPF of the certificate's holder.

The login functions record it on the session they return. A session restored from the cookie cache carries no record:
how it logged in is not proven, so nothing that depends on it (the certificate holder PJe adds to a draft) is assumed.
"""

from dataclasses import dataclass
from typing import Any

ATTRIBUTE = "_jurisync_login"


@dataclass(frozen=True)
class LoginRecord:
    method: str  # certificate_totp, a3_totp, password_totp
    holder_cpf: str | None = None  # the A1 holder's CPF, when the login used an e-CPF A1


def record(session: Any, method: str, holder_cpf: str | None = None) -> Any:
    """Note on ``session`` how it logged in; returns the session. An object that takes no attribute keeps no record
    (its login is then unproven)."""
    try:
        setattr(session, ATTRIBUTE, LoginRecord(method, holder_cpf))
    except (AttributeError, TypeError):
        pass
    return session


def login_record(session: Any) -> LoginRecord | None:
    found = getattr(session, ATTRIBUTE, None)
    return found if isinstance(found, LoginRecord) else None


def certificate_holder(session: Any) -> str | None:
    """The CPF of the A1 holder this session logged in with; None when it did not log in with an A1, or it is not
    known how it did."""
    found = login_record(session)
    return found.holder_cpf if found is not None and found.method == "certificate_totp" else None
