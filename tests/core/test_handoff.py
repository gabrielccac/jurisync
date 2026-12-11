"""The one-time codes of a draft handoff (``core.handoff``): single use, expiry, office and origin bound, a limit per
office, an audit without values, and a snippet that is valid JavaScript naming only the exchange URL and the court.

Every value here is invented."""

import re
import shutil
import subprocess

import pytest

from jurisync.core import handoff
from jurisync.core.handoff import Handoffs, TooManyHandoffs

BASE = "https://jurisync.example.invalid"
ORIGIN = "https://pje1g.trf5.jus.br"
TARGET = f"{ORIGIN}/pje/Processo/update.seam?idProcesso=9001&id=9001&tab=form&ca=ca00001&cid=1"
COOKIES = [{"name": "JSESSIONID", "value": "valor-ficticio-de-sessao", "path": "/pje", "secure": True}]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def audit():
    return []


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(audit, clock):
    return Handoffs(BASE, audit=lambda *event: audit.append(event), clock=clock, wall=lambda: 1_800_000_000.0)


def issue(store, tenant="office-a", origin=ORIGIN):
    return store.issue(tenant=tenant, portal="trf5-1g", origin=origin, subject="9001", target=TARGET, cookies=COOKIES)


def test_a_code_has_256_bits_and_is_taken_once(store):
    code, expires_at = issue(store)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", code)
    assert expires_at == "2027-01-15T08:02:00Z"
    grant = store.take(code, origin=ORIGIN)
    assert grant is not None
    assert grant.answer() == {"draftUrl": TARGET, "cookies": COOKIES}
    assert store.take(code, origin=ORIGIN) is None
    assert store.pending("office-a") == 0


def test_a_code_expires_on_the_injected_clock(store, clock, audit):
    code, _ = issue(store)
    clock.now += handoff.TTL - 1
    assert store.pending("office-a") == 1
    clock.now += 1
    assert store.take(code, origin=ORIGIN) is None
    assert [event[3] for event in audit] == [handoff.ISSUED, handoff.EXPIRED]


def test_another_origin_spends_the_code(store, audit):
    code, _ = issue(store)
    assert store.take(code, origin="https://pje1g.trf1.jus.br") is None
    assert store.take(code, origin=ORIGIN) is None
    assert audit[-1][3] == handoff.WRONG_ORIGIN


def test_a_code_of_one_office_does_not_serve_another(store, audit):
    code, _ = issue(store, tenant="office-a")
    assert store.take(code, origin=ORIGIN, accept=lambda grant: grant.tenant == "office-b") is None
    assert store.take(code, origin=ORIGIN) is None
    assert audit[-1][:1] == ("office-a",) and audit[-1][3] == handoff.REFUSED


def test_each_office_has_its_own_limit_checked_before_anything(store):
    for _ in range(handoff.PER_OFFICE):
        issue(store, tenant="office-a")
    with pytest.raises(TooManyHandoffs):
        store.require_room("office-a")
    with pytest.raises(TooManyHandoffs):
        issue(store, tenant="office-a")
    store.require_room("office-b")
    issue(store, tenant="office-b")


def test_an_expired_code_frees_its_place(store, clock):
    for _ in range(handoff.PER_OFFICE):
        issue(store)
    clock.now += handoff.TTL
    store.require_room("office-a")


def test_the_audit_carries_no_value(store, audit):
    code, _ = issue(store)
    store.take(code, origin=ORIGIN)
    blob = repr(audit) + repr(store.__dict__)
    for value in ("valor-ficticio-de-sessao", "ca00001", code, "JSESSIONID"):
        assert value not in blob
    assert audit == [
        ("office-a", "trf5-1g", "9001", handoff.ISSUED),
        ("office-a", "trf5-1g", "9001", handoff.DELIVERED),
    ]


def test_a_taken_grant_can_be_emptied(store):
    code, _ = issue(store)
    grant = store.take(code, origin=ORIGIN)
    assert grant is not None
    grant.forget()
    assert grant.cookies == [] and grant.target == ""
    assert "valor-ficticio" not in repr(grant)


def test_only_https_endpoints_and_court_pages():
    with pytest.raises(ValueError):
        Handoffs("http://jurisync.example.invalid")
    with pytest.raises(ValueError):
        issue(Handoffs(BASE), origin="http://pje1g.trf5.jus.br")
    with pytest.raises(ValueError):
        Handoffs(BASE).issue(
            tenant="t", portal="trf5-1g", origin=ORIGIN, subject="1", target="https://evil.invalid/x", cookies=[]
        )


CODE = "A" * 43


def test_the_exchange_url_carries_no_code(store):
    code, _ = issue(store)
    assert store.exchange_url == f"{BASE}{handoff.PATH}"
    assert code not in store.exchange_url


def test_the_snippet_names_only_the_exchange_url_and_the_court_and_sends_the_code_in_the_body():
    url = f"{BASE}{handoff.PATH}"
    script = handoff.snippet(url, CODE, ORIGIN)
    assert set(re.findall(r"https?://[^'\"\s]+", script)) == {url, ORIGIN}
    assert "credentials:'omit'" in script and "method:'POST'" in script
    assert f'body:"{{\\"code\\": \\"{CODE}\\"}}"' in script  # a string body: text/plain, a simple CORS request
    assert script.count(CODE) == 1 and f"/{CODE}" not in script and "headers" not in script
    assert "document.cookie" in script and "location.assign(d.draftUrl)" in script


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_snippet_is_valid_javascript(tmp_path):
    source = tmp_path / "snippet.js"
    source.write_text(handoff.snippet(f"{BASE}{handoff.PATH}", CODE, ORIGIN), encoding="utf-8")
    node = shutil.which("node")
    assert node is not None
    checked = subprocess.run([node, "--check", str(source)], capture_output=True, text=True, timeout=30, check=False)
    assert checked.returncode == 0, checked.stderr
