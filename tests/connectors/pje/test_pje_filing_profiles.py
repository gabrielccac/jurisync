"""PR B: the PJe filing profile per portal, the explicit portal of the run-less stages, and the login holder proven
in memory for A1, A3 and password logins.

Offline: every portal answer comes from the fake (``pje_draft_fake``) or a mock, and every person, CPF, file and draft
here is invented (CPF sintético, nomes fictícios).
"""

import datetime
import hashlib
import io
import json
import sys
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID, ObjectIdentifier
from curl_cffi import requests

import jurisync.connectors.pje.filing.run as run
from jurisync import portals
from jurisync.connectors.pje import process
from jurisync.connectors.pje.auth import certificate as cert_login
from jurisync.connectors.pje.auth import sessions as session_cache
from jurisync.connectors.pje.auth.record import (
    certificate_holder,
    logged_in_holder,
    login_record,
    record,
    username_cpf,
)
from jurisync.connectors.pje.filing import PjeFilingAdapter, StoredArtifacts, profiles
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.manifest import DocumentManifest
from jurisync.connectors.pje.filing.parsing import remote_classification
from jurisync.connectors.pje.filing.payload import payload_portal, validate_fill_payload
from jurisync.connectors.pje.filing.pending import PendingStep
from jurisync.connectors.pje.filing.plan import MAX_DOCUMENT_BYTES, DocumentSpec, from_spec
from jurisync.connectors.pje.filing.profiles import (
    TRF5_1G,
    TRF5_COMBOS,
    has_profile,
    profile_for,
    supported_portals,
)
from jurisync.connectors.pje.filing.transport import PjeTransport
from jurisync.core import a3
from jurisync.core.errors import InputError, JurisyncError, NotSupported
from jurisync.core.filing import ArtifactRef
from jurisync.portals import offer_portals
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    TENANT,
    TRF5,
    adapter_for,
    make_server,
    make_spec,
    pdf,
    run_to_end,
    runner_for,
)

UNPROFILED = "trf1-1g"  # a JSF PJe portal with the draft flow and no filing profile (no live capture yet)
HOLDER = "Sicrano Inventado Titular"
HOLDER_CPF = "22233344405"


def no_profile_transport(session=None):
    return PjeTransport(portals.pje(UNPROFILED), session if session is not None else mock.MagicMock())


# -- 1. the profile registry -----------------------------------------------------------------------------------------


def test_only_trf5_first_instance_has_a_profile_with_its_captured_values():
    assert supported_portals() == frozenset({"trf5-1g"}) == run.WRITE_PORTALS
    assert has_profile("trf5-1g") and not has_profile(UNPROFILED)
    profile = profile_for("trf5-1g")
    assert profile is TRF5_1G
    assert (profile.max_document_bytes, profile.page_capacity, profile.supporting_description_mode) == (
        10_000_000,
        20,
        "filename_stem",
    )
    assert profile.classification_combos[0] == ("area", "areaDireitoCombo", "area", "areaOptions")
    assert profile.remote_combos == (
        ("area", "areaDireitoCombo"),
        ("jurisdiction", "jurisdicaoCombo"),
        ("judicial_class", "classeJudicialCombo"),
    )
    assert profile.max_document_bytes == MAX_DOCUMENT_BYTES and profile.size_text == "10 MB"


@pytest.mark.parametrize("key", [UNPROFILED, "trf3-1g", "nowhere", ""])
def test_a_portal_without_a_profile_fails_closed(key):
    with pytest.raises(NotSupported):
        profile_for(key)


@pytest.mark.parametrize(
    "change",
    [
        {"portal": ""},
        {"max_document_bytes": 0},
        {"page_capacity": 0},
        {"supporting_description_mode": "guess"},
        {"classification_combos": ()},
        {"classification_combos": (("area", "a", "area", "n"), ("area", "b", "area", "n"))},
        {"classification_combos": (("subject", "a", "s", "n"),)},
    ],
)
def test_a_profile_with_impossible_values_is_refused(change):
    with pytest.raises(ValueError):
        replace(TRF5_1G, **change)


# -- 2. every consumer refuses a portal without a profile, before any request ----------------------------------------


def test_the_adapter_refuses_a_portal_without_a_profile_before_any_session():
    opener = mock.MagicMock()
    with pytest.raises(NotSupported):
        PjeFilingAdapter(UNPROFILED, opener, None, fresh_sessions=opener)
    opener.assert_not_called()
    with pytest.raises(ValueError, match="another portal"):
        PjeFilingAdapter(TRF5, opener, None, profile=replace(TRF5_1G, portal="trf9-1g"))


def test_pending_without_an_explicit_capacity_refuses_a_portal_without_a_profile():
    session = mock.MagicMock()
    transport = no_profile_transport(session)
    with pytest.raises(NotSupported):
        PendingStep(transport)
    assert not session.get.called and not session.post.called and transport.requests == 0
    assert PendingStep(transport, capacity=7).capacity == 7  # an explicit capacity is the caller's own
    assert PendingStep(transport, profile=replace(TRF5_1G, portal=UNPROFILED, page_capacity=5)).capacity == 5
    with pytest.raises(ValueError):
        PendingStep(transport, capacity=0)


def test_the_payload_and_the_plan_refuse_a_portal_without_a_profile(artifacts):
    with pytest.raises(InputError, match="perfil de protocolo"):
        payload_portal({"portal": UNPROFILED})
    with pytest.raises(ValueError, match="draft flow"):
        payload_portal({"portal": "trf5-legacy"})
    assert payload_portal({"portal": "trf5-1g"}) == "trf5-1g"
    with pytest.raises(NotSupported):
        from_spec(make_spec(artifacts, portal=UNPROFILED))
    with pytest.raises(InputError, match="outro portal"):
        from_spec(make_spec(artifacts), profile=replace(TRF5_1G, portal=UNPROFILED))


def test_the_classification_step_takes_its_combos_from_the_profile():
    with pytest.raises(NotSupported):
        ClassificationStep(no_profile_transport())
    two = TRF5_COMBOS[:2]
    custom = replace(TRF5_1G, portal=UNPROFILED, classification_combos=two)
    assert ClassificationStep(no_profile_transport(), profile=custom).combos == two
    assert ClassificationStep(no_profile_transport(), combos=two[:1]).combos == two[:1]


# -- 3. a profile injected for another portal changes each value it holds -------------------------------------------


def test_the_capabilities_and_the_plan_use_the_profiles_document_limit(artifacts):
    small = replace(TRF5_1G, max_document_bytes=100)
    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), StoredArtifacts(artifacts), profile=small)
    assert adapter.capabilities.max_attachment_bytes == 100
    with pytest.raises(InputError, match="0.0001 MB"):
        adapter.plan(make_spec(artifacts))  # the stored PDFs are larger than 100 bytes


class FakeStore:
    """``ArtifactStore.get`` for one artifact of ``size`` bytes (a PDF header and padding)."""

    def __init__(self, size):
        self.content = b"%PDF-" + b"0" * (size - 5)
        self.artifact = SimpleNamespace(
            name="peticao.pdf", sha256=hashlib.sha256(self.content).hexdigest(), size=size, pages=1
        )

    def get(self, tenant, artifact_id):
        return self.artifact, io.BytesIO(self.content)

    def ref(self):
        return ArtifactRef(artifact_id="a1", sha256=self.artifact.sha256, size_bytes=self.artifact.size, pages=1)


def test_stored_artifacts_read_one_byte_past_the_limit_they_are_given():
    store = FakeStore(64)
    source = StoredArtifacts(store)  # pyright: ignore[reportArgumentType] - a fake store
    assert len(source.resolve(TENANT, store.ref())[1]) == 64  # the default limit (TRF5's 10 MB)
    assert len(source.resolve(TENANT, store.ref(), max_bytes=10)[1]) == 11  # cut one byte past: refused later


@pytest.mark.parametrize(
    ("limit", "accepted"),
    [(TRF5_1G.max_document_bytes, False), (20_000_000, True)],
    ids=["trf5-10mb-refuses", "profile-20mb-accepts"],
)
def test_a_pdf_larger_than_10_mb_follows_the_profiles_limit_end_to_end(limit, accepted):
    store = FakeStore(10_000_050)
    profile = replace(TRF5_1G, max_document_bytes=limit)
    seen = []

    class Source(StoredArtifacts):
        def resolve(self, tenant, ref, *, max_bytes=MAX_DOCUMENT_BYTES):
            seen.append(max_bytes)
            return super().resolve(tenant, ref, max_bytes=max_bytes)

    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), Source(store), profile=profile)  # pyright: ignore[reportArgumentType]
    plan = SimpleNamespace(
        tenant=TENANT, documents=(DocumentSpec("main", "Petição inicial", "Petição inicial", "", store.ref()),)
    )
    if accepted:
        manifest = adapter.manifest(plan)  # pyright: ignore[reportArgumentType]
        assert manifest.main.size == 10_000_050 and len(manifest.main.content) == 10_000_050
    else:
        with pytest.raises(InputError, match="10 MB"):
            adapter.manifest(plan)  # pyright: ignore[reportArgumentType]
    assert seen == [limit]


def supporting(description, content):
    ref = ArtifactRef(artifact_id="s1", sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content), pages=1)
    return DocumentSpec("supporting", "Documento Comprobatório", description, "", ref)


def test_the_description_rule_is_the_profiles(tmp_path):
    main_pdf, laudo = pdf("main"), pdf("laudo")
    main = DocumentSpec(
        "main",
        "Petição inicial",
        "Petição inicial",
        "",
        ArtifactRef(artifact_id="m1", sha256=hashlib.sha256(main_pdf).hexdigest(), size_bytes=len(main_pdf), pages=1),
    )
    names = {"m1": ("peticao.pdf", main_pdf), "s1": ("laudo pericial.pdf", laudo)}

    def resolve(ref):
        return names[ref.artifact_id]

    free = replace(TRF5_1G, supporting_description_mode="free_text")
    with pytest.raises(InputError, match="nome do arquivo sem .pdf"):
        DocumentManifest.build([main, supporting("Laudo do perito", laudo)], resolve)  # TRF5 by default
    stem = DocumentManifest.build([main, supporting("laudo pericial", laudo)], resolve, profile=TRF5_1G)
    assert stem.supporting[0].description == "laudo pericial"
    built = DocumentManifest.build([main, supporting("Laudo do perito", laudo)], resolve, profile=free)
    assert built.supporting[0].description == "Laudo do perito"
    with pytest.raises(InputError, match="descrição"):
        DocumentManifest.build([main, supporting("   ", laudo)], resolve, profile=free)

    # The local payload follows the same rule, and the same limit, before any request.
    (tmp_path / "laudo pericial.pdf").write_bytes(laudo)
    (tmp_path / "peticao.pdf").write_bytes(main_pdf)
    payload = {
        "portal": "trf5-1g",
        "classification": {"area": "A", "jurisdiction": "J", "judicialClass": "C"},
        "subject": {"search": "s", "code": "1", "name": "S"},
        "authorCpf": AUTHOR_CPF,
        "author": {"name": AUTHOR},
        "documents": {
            "main": {"path": str(tmp_path / "peticao.pdf")},
            "supporting": [
                {"path": str(tmp_path / "laudo pericial.pdf"), "type": "Laudo", "description": "Laudo do perito"}
            ],
        },
    }
    with pytest.raises(ValueError, match="file name without .pdf"):
        validate_fill_payload(payload)
    profiles.PROFILES["trf5-1g"] = free  # undone after the test (conftest)
    validate_fill_payload(payload)
    profiles.PROFILES["trf5-1g"] = replace(free, max_document_bytes=100)
    with pytest.raises(ValueError, match="0.0001 MB"):
        validate_fill_payload(payload)


CLASSIFICATION_HTML = """
<form><select name="f:areaDireitoCombo"><option value="0">Selecione</option><option value="1" selected>AREA X</option>
</select><select name="f:varaCombo"><option value="2" selected>VARA Y</option></select></form>
"""


def test_the_reread_uses_the_profiles_combos(artifacts):
    combos = (("area", "areaDireitoCombo"), ("jurisdiction", "varaCombo"))
    assert remote_classification(CLASSIFICATION_HTML) is None  # TRF5's three combos are not all there
    assert remote_classification(CLASSIFICATION_HTML, combos) == {"area": "AREA X", "jurisdiction": "VARA Y"}

    custom = replace(
        TRF5_1G,
        classification_combos=(
            ("area", "areaDireitoCombo", "area", "areaOptions"),
            ("jurisdiction", "varaCombo", "jurisdiction", "jurisdictionOptions"),
        ),
    )
    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), StoredArtifacts(artifacts), profile=custom)
    transport = mock.Mock()
    transport.open_tab.return_value = CLASSIFICATION_HTML
    assert adapter._shown_classification(transport, mock.Mock()) == {"area": "AREA X", "jurisdiction": "VARA Y"}
    plan = adapter.plan(make_spec(artifacts))
    assert set(adapter._classification_labels(plan)) == {"area", "jurisdiction"}


def test_a_profile_given_for_another_portal_runs_the_whole_flow_with_its_page_capacity(artifacts, store):
    other = replace(TRF5, key="trf9-1g", tribunal="TRF9", host="pje.trf9.example.invalid", root="/pje1g/")
    server = make_server(other)
    server.pending_page_size = 3  # no registered profile to change: the injected one must say the same
    profile = replace(TRF5_1G, portal="trf9-1g", page_capacity=3)
    adapter = adapter_for(server, artifacts, other, profile=profile)
    runner = runner_for(store, adapter, key="trf9-1g")
    status = run_to_end(runner, make_spec(artifacts, portal="trf9-1g"))
    assert status.state == "ready", status.issue
    runner.shutdown()
    # With TRF5's capacity (20) a page of 3 rows would end the listing: the profile's value is the one used.
    with adapter.transport() as t:
        assert PendingStep(t, profile=adapter.profile).capacity == 3


# -- 4. the run-less stages name their portal, checked before any login ---------------------------------------------


@pytest.fixture
def no_login(monkeypatch):
    logins = mock.MagicMock()
    monkeypatch.setattr(run, "logins", logins)
    return logins


def opener(server, opened):
    @contextmanager
    def sessions(key):
        opened.append(key)
        yield server.session()

    return sessions


def test_pending_search_uses_the_default_portal_or_the_one_named(server, no_login):
    opened = []
    first = run.run_stage("pending-search", cpf=AUTHOR_CPF, sessions=opener(server, opened))
    second = run.run_stage("pending-search", cpf=AUTHOR_CPF, sessions=opener(server, opened), portal="trf5-1g")
    assert opened == ["trf5-1g", "trf5-1g"] and first == second and first["complete"] is True
    assert run.preflight("pending-search") == run.preflight("pending-search", portal="trf5-1g") == "trf5-1g"
    no_login.session.assert_not_called()


@pytest.mark.parametrize(
    ("key", "error"),
    [
        (UNPROFILED, NotSupported),
        ("trf5-legacy", InputError),
        ("nowhere", InputError),
        ("tjmg-1g", InputError),
        ("", InputError),
    ],
)
def test_pending_search_refuses_a_portal_without_a_profile_before_any_login(server, no_login, key, error):
    opened = []
    with pytest.raises(error):
        run.preflight("pending-search", portal=key)
    with pytest.raises(error):
        run.run_stage("pending-search", cpf=AUTHOR_CPF, sessions=opener(server, opened), portal=key)
    with pytest.raises(error):
        run.run_stage("pending-search", cpf=AUTHOR_CPF, portal=key)  # the module's own pool
    assert opened == [] and server.requests == []
    no_login.session.assert_not_called()


@pytest.mark.parametrize("key", [UNPROFILED, "trf5-legacy", "nowhere", ""])
def test_delete_draft_refuses_a_portal_not_open_to_writes_before_any_login(server, no_login, key):
    opened, fresh = [], mock.MagicMock()
    with pytest.raises(JurisyncError):
        run.preflight("delete-draft", portal=key)
    with pytest.raises(JurisyncError):
        run.run_stage(
            "delete-draft",
            draft_id="1",
            name=AUTHOR,
            cpf=AUTHOR_CPF,
            sessions=opener(server, opened),
            fresh_sessions=fresh,
            portal=key,
        )
    assert opened == [] and server.requests == []
    fresh.assert_not_called()
    no_login.session.assert_not_called()


@pytest.mark.parametrize("portal", [None, "trf5-1g"])
def test_delete_draft_runs_on_the_named_portal(monkeypatch, portal):
    made = mock.MagicMock()
    monkeypatch.setattr(run, "_adapter", made)
    answer = run.run_stage("delete-draft", draft_id="7", name=AUTHOR, cpf=AUTHOR_CPF, portal=portal)
    assert answer == {"draftId": "7", "deleted": True}
    assert made.call_args.args[0] == "trf5-1g"
    made.return_value.delete.assert_called_once_with("7", name=AUTHOR, cpf=AUTHOR_CPF)


def test_portal_is_refused_for_a_stage_that_has_a_run():
    with pytest.raises(ValueError, match="only for pending-search and delete-draft"):
        run.run_stage("status", checkpoint_path="x", portal="trf5-1g")
    with pytest.raises(ValueError, match="only for pending-search and delete-draft"):
        run.preflight("fill", portal="trf5-1g")


def cli(monkeypatch, *arguments):
    monkeypatch.setattr(run, "load_env_file", lambda *_: None)
    monkeypatch.setattr(run, "enable_request_logging", lambda: None)
    monkeypatch.setattr(sys, "argv", ["filing", *arguments])
    run.main()


@pytest.mark.parametrize(("given", "expected"), [((), None), (("--portal", "trf5-1g"), "trf5-1g")])
def test_the_command_line_passes_its_portal(monkeypatch, capsys, given, expected):
    stage = mock.MagicMock(return_value={"drafts": []})
    monkeypatch.setattr(run, "run_stage", stage)
    cli(monkeypatch, "--stage", "pending-search", "--cpf", AUTHOR_CPF, *given)
    assert stage.call_args.kwargs["portal"] == expected
    assert json.loads(capsys.readouterr().out) == {"drafts": []}


@pytest.mark.parametrize(
    "arguments",
    [
        ("--stage", "pending-search", "--cpf", AUTHOR_CPF, "--portal", UNPROFILED),
        ("--stage", "delete-draft", "--draft-id", "1", "--name", AUTHOR, "--cpf", AUTHOR_CPF, "--portal", UNPROFILED),
    ],
    ids=["pending-search", "delete-draft"],
)
def test_the_command_line_refuses_a_portal_without_a_profile_before_any_login(monkeypatch, capsys, no_login, arguments):
    with pytest.raises(SystemExit) as stopped:
        cli(monkeypatch, *arguments)
    assert stopped.value.code == 1
    assert "PJe draft" in capsys.readouterr().err  # the typed error's rendering, nothing sent
    no_login.session.assert_not_called()


# -- 5. the MCP tools ----------------------------------------------------------------------------------------------


@pytest.fixture
def mcp_pool(monkeypatch, tmp_path):
    from jurisync.connectors.pje import server as pje_server
    from jurisync.core.session_pool import SessionPool

    logins = []
    pool = SessionPool(
        login=lambda key: logins.append(key) or mock.MagicMock(),
        refresh=lambda _key, session: session,
        close=lambda _session: None,
    )
    monkeypatch.setattr(pje_server, "sessions", pool)
    monkeypatch.setenv("JURISYNC_FILING_DIR", str(tmp_path))
    stage = mock.MagicMock(return_value={"ok": True})
    monkeypatch.setattr(pje_server.filing, "run_stage", stage)
    return pje_server, logins, stage


def test_the_tools_keep_trf5_as_their_default_portal(mcp_pool, monkeypatch):
    from tests.connectors.pje.test_pje_server_gates import call

    pje_server, logins, stage = mcp_pool
    _, error = call("pje_search_pending_drafts", {"name": "FULANA"})
    assert not error and stage.call_args.kwargs["portal"] == "trf5-1g" and logins == ["trf5-1g"]
    _, error = call("pje_search_pending_drafts", {"name": "FULANA", "portal": "trf5-1g"})
    assert not error and stage.call_args.kwargs["portal"] == "trf5-1g"

    monkeypatch.setenv("PJE_ALLOW_DRAFT_WRITES", "true")
    _, error = call("pje_delete_draft", {"draftId": "12", "authorName": AUTHOR, "authorCpf": AUTHOR_CPF})
    assert not error and stage.call_args.args[0] == "delete-draft"
    assert stage.call_args.kwargs["portal"] == "trf5-1g" and stage.call_args.kwargs["draft_id"] == "12"


def test_the_tools_refuse_a_portal_without_a_profile_before_any_login(mcp_pool, monkeypatch):
    from tests.connectors.pje.test_pje_server_gates import call

    pje_server, logins, stage = mcp_pool
    monkeypatch.setenv("PJE_ALLOW_DRAFT_WRITES", "true")
    text, error = call("pje_search_pending_drafts", {"name": "FULANA", "portal": UNPROFILED})
    assert error, text  # the schema takes only the portals with a profile
    text, error = call(
        "pje_delete_draft", {"draftId": "12", "authorName": AUTHOR, "authorCpf": AUTHOR_CPF, "portal": UNPROFILED}
    )
    assert error, text
    # Past the schema (a caller of the function itself), the stage's own guard stops it before the pool.
    with pytest.raises(Exception, match="not_supported"):
        pje_server._draft_stage("PJe pending search", "pending-search", name="FULANA", portal=UNPROFILED)
    with pytest.raises(Exception, match="invalid_input"):
        pje_server._draft_stage(
            "PJe draft delete", "delete-draft", name=AUTHOR, cpf=AUTHOR_CPF, draft_id="12", portal=UNPROFILED
        )
    stage.assert_not_called()
    assert logins == []


def test_offering_an_office_without_trf5_never_widens_the_draft_portal():
    from jurisync.connectors.pje import server as pje_server

    srv = pje_server.create_server()
    offer_portals(srv, ["trf1-1g", "tjap-1g"])
    for name in ("pje_search_pending_drafts", "pje_delete_draft"):
        tool = srv._tool_manager.get_tool(name)
        assert tool is not None
        field = tool.parameters["properties"]["portal"]
        assert field["const"] == field["default"] == "trf5-1g" and "enum" not in field
    process_tool = srv._tool_manager.get_tool("pje_get_process")
    assert process_tool is not None
    assert process_tool.parameters["properties"]["portal"]["enum"] == ["trf1-1g", "tjap-1g"]


def test_offering_a_narrower_enum_keeps_its_own_choices_and_drops_a_default_the_office_lacks():
    def tool(enum, default):
        portal = {"enum": enum, "default": default, "type": "string"}
        return SimpleNamespace(parameters={"properties": {"portal": portal}, "required": []}, description="d")

    shared, none_of_them = tool(["trf5-1g", "tjap-1g"], "trf5-1g"), tool(["trf5-1g", "tjap-1g"], "trf5-1g")
    for tools, keys in (([shared], ["tjap-1g", "trf1-1g"]), ([none_of_them], ["trf1-1g"])):
        srv = SimpleNamespace(_tool_manager=SimpleNamespace(list_tools=lambda tools=tools: tools))
        offer_portals(srv, keys)
    assert shared.parameters["properties"]["portal"]["enum"] == ["tjap-1g"]
    assert "default" not in shared.parameters["properties"]["portal"] and shared.parameters["required"] == ["portal"]
    # None of its portals is the office's: its own choices stay (never every portal of the office).
    assert none_of_them.parameters["properties"]["portal"]["enum"] == ["trf5-1g", "tjap-1g"]


# -- 6. the login holder, proven in memory -------------------------------------------------------------------------


def cert(common_name, *, company=False):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
    )
    if company:
        other = x509.OtherName(ObjectIdentifier(a3.ICP_BRASIL_CNPJ), b"\x04\x0e00000000000191")
        builder = builder.add_extension(x509.SubjectAlternativeName([other]), critical=False)
    return builder.sign(key, hashes.SHA256())


E_CPF = f"{HOLDER.upper()}:{HOLDER_CPF}"
E_CNPJ = f"EMPRESA FICTICIA LTDA:{HOLDER_CPF}"  # even with a CPF-like name, an e-CNPJ proves no person


@pytest.mark.parametrize(("common_name", "company", "expected"), [(E_CPF, False, HOLDER_CPF), (E_CNPJ, True, None)])
def test_an_a1_login_records_its_e_cpf_holder_only(common_name, company, expected):
    session = SimpleNamespace()
    with (
        mock.patch.object(cert_login, "load_configured", return_value=("key", cert(common_name, company=company), [])),
        mock.patch.object(cert_login, "_login", return_value=session),
    ):
        logged = cert_login.cert_login("trf5-1g", "JBSWY3DPEHPK3PXP")
    assert logged_in_holder(logged) == certificate_holder(logged) == expected
    assert login_record(logged).method == "certificate_totp"  # pyright: ignore[reportOptionalMemberAccess]


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        (SimpleNamespace(chain=[cert(E_CPF)]), HOLDER_CPF),
        (SimpleNamespace(chain=[cert(E_CNPJ, company=True)]), None),
        (SimpleNamespace(chain=[cert("FULANO SEM CPF")]), None),
        (SimpleNamespace(chain=[]), None),
        (mock.MagicMock(spec=[]), None),  # a token that shows no chain
    ],
    ids=["e-cpf", "e-cnpj", "no-cpf-in-name", "empty-chain", "no-chain"],
)
def test_an_a3_login_records_the_e_cpf_of_the_token_that_signed_it(monkeypatch, token, expected):
    monkeypatch.setattr(a3, "require_local", lambda: None)
    session = SimpleNamespace()
    with mock.patch.object(cert_login, "_login", return_value=session) as login:
        logged = cert_login.a3_cert_login("trf5-1g", signer=token)
    assert login.call_args.args[3] is token  # the token that signed is the one read
    assert login_record(logged).method == "a3_totp"  # pyright: ignore[reportOptionalMemberAccess]
    assert logged_in_holder(logged) == expected
    assert certificate_holder(logged) is None  # the older helper stays A1 only


@pytest.mark.parametrize(
    ("username", "expected"),
    [
        (HOLDER_CPF, HOLDER_CPF),
        ("222.333.444-05", HOLDER_CPF),
        ("  222.333.444-05 ", HOLDER_CPF),
        ("sicrano@example.invalid", None),
        ("sicrano.titular", None),
        ("2223334440", None),  # 10 digits
        ("222333444051", None),  # 12 digits
        ("222.333.44405", None),  # half punctuated
        ("00.000.000/0001-91", None),  # a CNPJ
    ],
)
def test_a_password_login_records_a_holder_only_for_a_cpf_username(monkeypatch, username, expected):
    session, sent = SimpleNamespace(), []
    monkeypatch.setattr(process, "credentials", lambda portal: (username, "senha-ficticia", "totp"))

    def login_session(*arguments, **options):
        sent.append(arguments[0])
        return session, None

    monkeypatch.setattr(process, "login_session", login_session)
    logged = process.password_login("trf5-1g")
    assert sent == [username]  # the username is sent as configured; only the record normalizes it
    assert login_record(logged).method == "password_totp"  # pyright: ignore[reportOptionalMemberAccess]
    assert logged_in_holder(logged) == username_cpf(username) == expected


def test_only_a_known_login_with_an_11_digit_holder_counts():
    assert logged_in_holder(record(SimpleNamespace(), "kerberos", HOLDER_CPF)) is None
    assert logged_in_holder(record(SimpleNamespace(), "a3_totp", "123")) is None
    assert logged_in_holder(SimpleNamespace()) is None
    assert username_cpf(None) is None


def test_the_cookie_cache_never_keeps_the_holder_and_a_restored_session_proves_none(monkeypatch, tmp_path):
    monkeypatch.setenv("PJE_SESSION_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("PJE_TRF5_1G_SESSION_ACCOUNT", "conta-ficticia")
    session = requests.Session()
    session.cookies.set("JSESSIONID", "fake-cookie", domain="pje1g.trf5.jus.br", secure=True)
    record(session, "password_totp", HOLDER_CPF)
    assert logged_in_holder(session) == HOLDER_CPF
    session_cache.save_session("trf5-1g", session)
    path = session_cache.cache_path("trf5-1g")
    assert path is not None and path.is_file()
    saved = path.read_text(encoding="utf-8")
    assert HOLDER_CPF not in saved and "holder" not in saved and "_jurisync_login" not in saved
    assert set(json.loads(saved)) == {"portal", "identity", "cookies"}
    session.close()

    def valid_page(_session, url, **_kwargs):
        return SimpleNamespace(
            status_code=200, url=url, text='<form id="fPP"><input name="javax.faces.ViewState"></form>'
        )

    with mock.patch.object(requests.Session, "get", valid_page):
        restored = session_cache.load_session("trf5-1g")
    assert restored is not None
    assert login_record(restored) is None and logged_in_holder(restored) is None
    restored.close()


# -- 7. the lawyer PJe adds to the active pole: one row, only for a proven holder ----------------------------------


def holder_run(server, artifacts, store, method, holder):
    server.certificate_holder = (HOLDER, HOLDER_CPF, "OAB PE54321")
    server.login_method, server.login_holder = method, holder
    runner = runner_for(store, adapter_for(server, artifacts))
    return runner, run_to_end(runner, make_spec(artifacts))


@pytest.mark.parametrize("method", ["certificate_totp", "a3_totp", "password_totp"])
def test_one_row_of_the_proven_holder_is_accepted_and_a_second_needs_a_person(server, artifacts, store, method):
    runner, status = holder_run(server, artifacts, store, method, HOLDER_CPF)
    assert status.state == "ready", status.issue
    draft = server.drafts[status.remote_draft_id]
    draft.active.append({"kind": "attorney", "name": HOLDER, "cpf": HOLDER_CPF, "oab": "OAB PE54321"})
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(make_spec(artifacts))
    with adapter.transport() as t:
        found = adapter.inspect(plan, t, PendingStep(t).draft(draft.id, cpf=AUTHOR_CPF, name=AUTHOR), None)
    assert found.parties == "needs_review"
    runner.shutdown()


@pytest.mark.parametrize("method", ["certificate_totp", "a3_totp", "password_totp", None])
def test_an_unproven_holder_leaves_the_extra_row_to_a_person(server, artifacts, store, method):
    runner, status = holder_run(server, artifacts, store, method, None)  # e-CNPJ, other username, cookie cache
    assert status.state == "needs_human", status.issue
    runner.shutdown()
