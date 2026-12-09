"""Which login a PJe session came from: the method used and, when that login proved it, the CPF of its holder.

The login functions record it on the session they return, in memory only: the cookie cache (``auth.sessions``) never
keeps it. A session restored from that cache carries no record: how it logged in is not proven, so nothing that depends
on it (the lawyer PJe adds to a draft's active pole) is assumed.

The holder's CPF is recorded only from proof of that very login: the e-CPF A1 or A3 certificate that signed it (never
an e-CNPJ), or the username a password login sent when it is exactly a CPF. Anything else records no holder.
"""

import re
from dataclasses import dataclass
from typing import Any

ATTRIBUTE = "_jurisync_login"
METHODS = frozenset({"certificate_totp", "a3_totp", "password_totp"})
CPF_USERNAME = re.compile(r"\d{11}|\d{3}\.\d{3}\.\d{3}-\d{2}")


@dataclass(frozen=True)
class LoginRecord:
    method: str  # certificate_totp, a3_totp, password_totp
    holder_cpf: str | None = None  # 11 digits, only when the login proved its holder (see the module's text)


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


def username_cpf(username: Any) -> str | None:
    """The CPF a password login's username is, as 11 digits: only a username that is exactly a CPF (11 digits, or
    ``000.000.000-00``) once trimmed; None for any other username (an e-mail, a login name, a CNPJ)."""
    if not isinstance(username, str):
        return None
    plain = username.strip()
    return re.sub(r"\D", "", plain) if CPF_USERNAME.fullmatch(plain) else None


def logged_in_holder(session: Any) -> str | None:
    """The CPF (11 digits) of the person this session's own login proved it to be: the e-CPF A1 or A3 holder, or the
    CPF a password login used as its username. None when the session records no login (restored from the cache), or
    its login proved no CPF."""
    found = login_record(session)
    if found is None or found.method not in METHODS or not isinstance(found.holder_cpf, str):
        return None
    return found.holder_cpf if re.fullmatch(r"\d{11}", found.holder_cpf) else None


def certificate_holder(session: Any) -> str | None:
    """The CPF of the A1 holder this session logged in with; None when it did not log in with an A1, or it is not
    known how it did. Kept for older callers: the draft checks use ``logged_in_holder``, which also takes an e-CPF A3
    and a password login whose username is a CPF."""
    found = login_record(session)
    return logged_in_holder(session) if found is not None and found.method == "certificate_totp" else None
