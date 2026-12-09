"""Creating a TRF5 draft opens exactly one dedicated PJe login, by the configured method, under the pool's rules.

From the command line (``run_stage``) and from the MCP server (``_fill_job``, ``_draft_stage``) alike: the branch is
chosen before any session is opened, so a creation never opens the run's (or the server's pooled) session first, and
its one login goes through ``SessionPool.fresh_login`` (the portals served, the wait after a refusal, the login slots).
Every person, CPF and draft here is invented; no portal is contacted.
"""

import threading
from contextlib import ExitStack, nullcontext
from unittest import mock

import pytest

from jurisync.connectors.pje import process
from jurisync.connectors.pje import server as pje_server
from jurisync.connectors.pje.auth import certificate as pje_certificate
from jurisync.connectors.pje.auth.record import login_record, record
from jurisync.connectors.pje.filing import run as run_module
from jurisync.connectors.pje.filing.adapter import USED, PjeFilingAdapter, StoredArtifacts
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.local import CreationAmbiguous
from jurisync.connectors.pje.filing.run import new_login as real_new_login
from jurisync.connectors.pje.filing.run import run_stage
from jurisync.core import a3, login_refusals, session_pool
from jurisync.core.errors import JurisyncError, NotEnabled
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.session_pool import LoginRejected, SessionPool
from tests.connectors.pje.filing_support import AUTHOR, AUTHOR_CPF, TRF5, Context, adapter_for, make_spec

INCLUIR = "act:w_incluir"


class MemoryContext(Context):
    def bind_remote_draft(self, remote, locator=None):
        super().bind_remote_draft(remote)


@pytest.fixture(autouse=True)
def isolated_pool_state(monkeypatch):
    # Each test starts with free login slots and no refusal kept from another test.
    monkeypatch.setattr(session_pool, "_login_slots", None)
    monkeypatch.setattr(session_pool, "refusals", login_refusals.Memory())


@pytest.fixture
def dedicated(monkeypatch):
    """Every dedicated login (``run.new_login``, the conftest's fake): the sessions it made, in order."""
    made = []
    fake = run_module.new_login
    monkeypatch.setattr(run_module, "new_login", lambda key: made.append(fake(key)) or made[-1])
    return made


@pytest.fixture
def cli_pool(monkeypatch):
    """The command line's own pool, empty."""
    pool = SessionPool(
        login=lambda portal: run_module.new_login(portal),
        refresh=lambda portal, session: None,
        close=lambda session: None,
        revalidate_after=-1,
    )
    monkeypatch.setattr(run_module, "logins", pool)
    return pool


@pytest.fixture
def mcp(server, run_dir, monkeypatch):
    """The MCP server on the run, with its own pool; ``common`` lists the pooled (non-dedicated) logins."""
    common = []
    pool = SessionPool(
        login=lambda portal: common.append(server.session()) or common[-1],
        refresh=lambda portal, session: session,
        close=lambda session: session.close(),
        login_wait=0.2,
    )
    monkeypatch.setattr(pje_server, "sessions", pool)
    monkeypatch.setattr(
        pje_server, "draft_paths", lambda run_id: (run_dir / "payload.json", run_dir / "checkpoint.json")
    )
    monkeypatch.setenv("PJE_ALLOW_DRAFT_WRITES", "true")
    pje_server.fill_errors.clear()
    yield pool, common
    pje_server.fill_errors.clear()


def paths(run_dir):
    return {"payload_path": str(run_dir / "payload.json"), "checkpoint_path": str(run_dir / "checkpoint.json")}


def incluirs(server):
    return server.writes().count(INCLUIR)


# -- the configured method, outside the cookie cache ----------------------------------------------------------------


@pytest.mark.parametrize("method", ["password_totp", "certificate_totp", "a3_totp"])
def test_a_dedicated_login_is_the_configured_method_and_never_the_cookie_cache(method, monkeypatch):
    made = mock.Mock(name="session")
    logins = {
        "certificate_totp": mock.Mock(return_value=made),
        "a3_totp": mock.Mock(return_value=made),
        "password_totp": mock.Mock(return_value=(made, None)),
    }
    monkeypatch.setattr(process, "auth_method", lambda portal: method)
    monkeypatch.setattr(pje_certificate, "cert_login", logins["certificate_totp"])
    monkeypatch.setattr(pje_certificate, "a3_cert_login", logins["a3_totp"])
    monkeypatch.setattr(process, "_password_login", logins["password_totp"])
    ready = mock.Mock()
    monkeypatch.setattr(a3, "require_ready", ready)
    cache = mock.Mock(side_effect=AssertionError("the cookie cache was used"))
    monkeypatch.setattr(process, "load_session", cache)
    monkeypatch.setattr(process, "save_session", cache)
    assert real_new_login("trf5-1g") is made
    assert [name for name, login in logins.items() if login.called] == [method]
    assert ready.called == (method == "a3_totp")  # the A3 must be ready before it contacts the portal


def test_an_a3_that_is_not_ready_here_sends_nothing(monkeypatch):
    monkeypatch.setattr(process, "auth_method", lambda portal: "a3_totp")
    token = mock.Mock()
    monkeypatch.setattr(pje_certificate, "a3_cert_login", token)
    monkeypatch.setattr(a3, "require_ready", mock.Mock(side_effect=NotEnabled("A3 only on the office's computer")))
    with pytest.raises(NotEnabled):
        real_new_login("trf5-1g")
    token.assert_not_called()


# -- the command line: one dedicated login, one Incluir --------------------------------------------------------------


@pytest.mark.parametrize("stage", ["create", "create-fill"])
def test_a_cli_creation_from_an_empty_pool_logs_in_once_and_presses_incluir_once(
    server, run_dir, cli_pool, dedicated, stage
):
    result = run_stage(stage, **paths(run_dir))
    assert result["draftId"] and incluirs(server) == 1
    assert len(dedicated) == 1 and server.sessions == dedicated  # no other session was ever opened
    assert dedicated[0].closed
    assert cli_pool.snapshot() == []  # the pool kept nothing
    if stage == "create-fill":
        assert "verify" in result["completed"]  # the whole run went on in the same dedicated login


def test_a_cli_creation_that_fails_after_incluir_still_closes_its_only_login(server, run_dir, cli_pool, dedicated):
    server.fault("act:r_subject_search", "drop_before")
    with pytest.raises(JurisyncError):
        run_stage("create-fill", **paths(run_dir))
    assert incluirs(server) == 1 and len(dedicated) == 1 and server.sessions == dedicated
    assert dedicated[0].closed


def test_a_lost_answer_to_incluir_is_ambiguous_and_the_resume_never_presses_it_again(
    server, run_dir, cli_pool, dedicated
):
    server.fault(INCLUIR, "lose_after")
    with pytest.raises(JurisyncError):
        run_stage("create", **paths(run_dir))
    assert incluirs(server) == 1 and dedicated[0].closed
    with pytest.raises(CreationAmbiguous):
        run_stage("fill", **paths(run_dir))
    assert incluirs(server) == 1 and len(dedicated) == 1  # refused before any login


# -- the MCP server: the pooled session is never opened for a creation ----------------------------------------------


@pytest.mark.parametrize("warm", [False, True], ids=["empty-pool", "warm-pool"])
@pytest.mark.parametrize("entry", ["fill-job", "draft-stage"])
def test_an_mcp_creation_opens_one_clean_dedicated_login_and_not_the_pooled_one(server, mcp, dedicated, warm, entry):
    pool, common = mcp
    if warm:
        with pool.session("trf5-1g"):
            pass
    if entry == "fill-job":
        pje_server._fill_job("run1", "create-fill")
        assert ("", "run1") not in pje_server.fill_errors
    else:
        answer = pje_server._draft_stage("PJe draft", "create", "run1")
        assert answer["result"]["draftId"]
    assert incluirs(server) == 1 and len(dedicated) == 1 and dedicated[0].closed
    assert len(common) == int(warm)  # no pooled login for the creation, warm or not
    for pooled in common:
        assert pooled.counter == 0 and not getattr(pooled, USED, False) and not pooled.closed
    assert dedicated[0] not in common
    assert len(pool.snapshot()) == int(warm)  # the dedicated login was never kept


def test_an_mcp_creation_that_fails_closes_its_dedicated_login(server, mcp, dedicated):
    pool, common = mcp
    with pool.session("trf5-1g"):
        pass
    server.fault("act:r_subject_search", "drop_before")
    pje_server._fill_job("run1", "create-fill")
    assert ("", "run1") in pje_server.fill_errors
    assert incluirs(server) == 1 and len(dedicated) == 1 and dedicated[0].closed
    assert len(common) == 1 and common[0].counter == 0


def test_an_mcp_fill_of_a_bound_draft_runs_on_the_pooled_session(server, mcp, dedicated):
    pool, common = mcp
    pje_server._fill_job("run1", "create")
    [draft] = server.drafts.values()
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})  # now listed
    pje_server._fill_job("run1", "fill")
    assert ("", "run1") not in pje_server.fill_errors
    assert incluirs(server) == 1 and len(dedicated) == 1  # the fill found its draft by the author: no new login
    assert len(common) == 1 and common[0].counter > 0


def test_an_mcp_deletion_keeps_its_second_independent_proof(server, mcp, dedicated):
    pool, common = mcp
    answer = pje_server._draft_stage("PJe draft", "create", "run1")
    draft = server.drafts[answer["result"]["draftId"]]
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})
    pje_server._draft_stage("PJe draft delete", "delete-draft", draft_id=draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [draft.id]
    # The Remover on the pooled session; the proof on the draft's own link in a second dedicated login.
    assert len(common) == 1 and len(dedicated) == 2 and all(session.closed for session in dedicated)


# -- the pool's rules stop the dedicated login before anything is sent ----------------------------------------------


def refused_once(pool):
    def refusing(portal):
        raise LoginRejected("refused", reason="credentials_refused")

    with pytest.raises(LoginRejected):
        pool.fresh_login("trf5-1g", refusing)


def test_a_portal_the_office_has_no_login_for_stops_the_creation(server, mcp, dedicated):
    pool, _ = mcp
    pool.only(["trf1-1g"])
    with pytest.raises(Exception, match=r"\[not_configured\]"):
        pje_server._draft_stage("PJe draft", "create", "run1")
    assert dedicated == [] and server.requests == []


@pytest.mark.parametrize("entry", ["mcp", "cli"])
def test_a_refusal_waiting_stops_the_creation_with_its_reason(server, run_dir, mcp, cli_pool, dedicated, entry):
    pool = mcp[0] if entry == "mcp" else cli_pool
    refused_once(pool)
    if entry == "mcp":
        with pytest.raises(Exception, match=r"\[credentials_refused\][\s\S]*aguarde"):
            pje_server._draft_stage("PJe draft", "create", "run1")
    else:
        with pytest.raises(JurisyncError) as raised:
            run_stage("create", **paths(run_dir))
        assert raised.value.code == "credentials_refused" and "aguarde" in raised.value.next_step
    assert dedicated == [] and server.requests == []


@pytest.mark.parametrize("entry", ["mcp", "cli"])
def test_busy_login_slots_stop_the_creation(server, run_dir, mcp, cli_pool, dedicated, entry, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    slots.acquire()  # every login slot of the server is busy
    monkeypatch.setattr(session_pool, "_login_slots", slots)
    monkeypatch.setenv("JURISYNC_LOGIN_WAIT_SECONDS", "0.1")
    if entry == "mcp":
        with pytest.raises(Exception, match=r"\[busy\]"):
            pje_server._draft_stage("PJe draft", "create", "run1")
    else:
        with pytest.raises(JurisyncError) as raised:
            run_stage("create", **paths(run_dir))
        assert raised.value.code == "busy" and raised.value.retryable
    assert dedicated == [] and server.requests == []


# -- Incluir's guards ------------------------------------------------------------------------------------------------


def test_the_dedicated_session_may_open_the_form_and_select_the_classification_before_incluir(server, artifacts):
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(make_spec(artifacts))
    reserve, bind = mock.Mock(), mock.Mock()
    with ExitStack() as stack:
        t = adapter._fresh_transport(stack, "refused")
        step = ClassificationStep(t)
        assert step.options(plan.classification)  # a GET and the classification's selections
        draft = step.create(plan.classification, reserve=reserve, bind=bind)
    reserve.assert_called_once()
    bind.assert_called_once()
    assert draft.id and incluirs(server) == 1


def adapter_offering(server, artifacts, offered):
    return PjeFilingAdapter(
        TRF5,
        lambda _: nullcontext(offered),
        StoredArtifacts(artifacts),
        sleep=lambda seconds: None,
        fresh_sessions=lambda _: nullcontext(offered),
    )


@pytest.mark.parametrize("offered", ["borrowed", "restored-from-cache", "used-by-a-draft-conversation"])
def test_a_session_that_is_not_a_new_login_is_never_promoted_and_nothing_is_reserved(server, artifacts, offered):
    session = server.session()
    if offered == "restored-from-cache":
        delattr(session, "_jurisync_login")  # the cookie cache restores no login record
        assert login_record(session) is None
    adapter = adapter_offering(server, artifacts, session)
    if offered == "borrowed":
        with adapter.transport() as t:  # the run's own (or a pooled) session
            t.get(t.register_url)
    elif offered == "used-by-a-draft-conversation":
        with ExitStack() as stack:
            adapter._fresh_transport(stack, "refused").get(adapter.portal.url("Processo/cadastrar.seam"))
        record(session, "certificate_totp")
    sent = len(server.requests)
    context = MemoryContext()
    with pytest.raises(FilingNeedsHuman):
        adapter.run(adapter.plan(make_spec(artifacts)), context)
    assert ("reserve",) not in context.events and len(server.requests) == sent and incluirs(server) == 0
