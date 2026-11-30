import pytest

from jurisync.core import login_refusals, session_pool
from jurisync.hosted import store
from jurisync.install import credentials_bundle


@pytest.fixture(autouse=True, scope="session")
def cheap_scrypt():
    """Production scrypt costs 40-80 ms per hash; tests only need the same code path, not the same cost."""
    saved = store.SCRYPT["n"], credentials_bundle.SCRYPT_N
    store.SCRYPT["n"] = credentials_bundle.SCRYPT_N = 2**4
    yield
    store.SCRYPT["n"], credentials_bundle.SCRYPT_N = saved


@pytest.fixture(autouse=True)
def no_refused_logins_left_over(monkeypatch):
    """Every pool of the process shares one record of refused logins: each test starts with none."""
    monkeypatch.setattr(session_pool, "refusals", login_refusals.Memory())
