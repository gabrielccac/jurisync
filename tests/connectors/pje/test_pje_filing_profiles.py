"""PR B: the PJe filing profile per portal, the explicit portal of the run-less stages, and the login holder proven
in memory for A1, A3 and password logins.

Offline: every portal answer comes from the fake (``pje_draft_fake``) or a mock, and every person, CPF, file and draft
here is invented (CPF sintético, nomes fictícios).
"""

import datetime
import hashlib
import io
import json
import re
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
from jurisync.connectors.pje.filing.adapter import is_certificate_holder
from jurisync.connectors.pje.filing.catalog import observed
from jurisync.connectors.pje.filing.classification import ClassificationStep
from jurisync.connectors.pje.filing.manifest import DocumentManifest
from jurisync.connectors.pje.filing.parsing import PartyRow, PendingRow, remote_classification
from jurisync.connectors.pje.filing.pending import GRID, FoundRow, PendingSearch, PendingStep
from jurisync.connectors.pje.filing.plan import (
    MAX_DOCUMENT_BYTES,
    Classification,
    DocumentSpec,
    plan_from_legacy_snapshot,
)
from jurisync.connectors.pje.filing.profiles import (
    TRF5_1G,
    TRF5_COMBOS,
    has_profile,
    profile_for,
    supported_portals,
)
from jurisync.connectors.pje.filing.projection import plan_from_request
from jurisync.connectors.pje.filing.transport import DraftMismatch, Inconclusive, PjeTransport
from jurisync.core import a3, certificate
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
from tests.connectors.pje.pje_draft_fake import AREAS, CLASSES, JURISDICTIONS
from tests.connectors.pje.test_pje_filing_generic import REQUEST

UNPROFILED = "trf3-2g"
HOLDER = "Sicrano Inventado Titular"
HOLDER_CPF = "22233344405"


def no_profile_transport(session=None):
    return PjeTransport(portals.pje(UNPROFILED), session if session is not None else mock.MagicMock())


# -- 1. the profile registry -----------------------------------------------------------------------------------------


def test_profile_registry_contains_the_portals_validated_live():
    assert (
        supported_portals()
        == frozenset(
            {
                "tjba-1g",
                "tjba-2g",
                "tjdft-1g",
                "tjdft-2g",
                "tjmg-pje-1g",
                "trf1-1g",
                "trf1-2g",
                "trf3-1g",
                "trf5-1g",
                "trf5-tru",
            }
        )
        == run.WRITE_PORTALS
    )
    tjba = profile_for("tjba-1g")
    assert tjba.supporting_description_mode == "filename_stem"
    assert tjba.pending_grid_only_pagination
    assert not tjba.allow_delete_confirmation_by_second_search
    assert profile_for("trf1-1g").classification_combos == TRF5_COMBOS
    assert profile_for("trf3-1g").max_document_bytes == 50_000_000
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
    tribunal = profile_for("trf5-tru")
    assert tribunal.classification_combos == TRF5_COMBOS
    assert tribunal.supporting_description_mode == "filename_stem"
    assert not has_profile("trf5-2g")


def test_tjdft_2g_projects_the_impetrante_and_optional_reference_from_the_request():
    portal = "tjdft-2g"
    matter, jurisdiction = observed(portal)["exemplo_classificacao"]
    reference = "0000001-00.2026.8.07.0001"
    plan = plan_from_request(
        {
            "portal": portal,
            "processo": {
                "materia": matter,
                "jurisdicao": jurisdiction,
                "classe": "MANDADO DE SEGURANÇA CÍVEL (120)",
                "processo_referencia": reference,
                "assuntos": [
                    {
                        "codigo": "7769",
                        "busca": "Abatimento proporcional do preço",
                        "nome": "Abatimento proporcional do preço",
                    }
                ],
                "valor_causa": "25,00",
            },
            "partes": [
                {"polo": "ativo", "papel": "IMPETRANTE", "tipo_pessoa": "Física", "nome": AUTHOR, "cpf": AUTHOR_CPF}
            ],
            "documentos": [
                {"arquivo": "peticao.pdf", "principal": True, "tipo": "Petição Inicial", "descricao": "Petição Inicial"}
            ],
        }
    )
    assert plan.classification.reference_process == reference
    assert plan.author.role == "IMPETRANTE"
    assert profile_for(portal).reference_control == "processoReferenciaInput"


@pytest.mark.parametrize("key", [UNPROFILED, "trf5-2g", "nowhere", ""])
def test_a_portal_without_a_profile_fails_closed(key):
    with pytest.raises(NotSupported):
        profile_for(key)


@pytest.mark.parametrize("portal", ["tjba-1g", "trf1-1g"])
def test_grid_only_pagination_requires_a_filtered_view_and_the_expected_ajax_update(portal):
    transport = PjeTransport(portals.pje(portal), None)
    step = PendingStep(transport)
    html = (
        '<meta name="Ajax-Response" content="true">'
        '<meta name="Ajax-Update-Ids" content="consultaProcessoNaoProtocoladoGrid">'
        f'<table id="{GRID}"></table>'
    )
    transport.answer_state = "synthetic-view-state"
    with pytest.raises(Inconclusive):
        step._check_filter(html, paginated=True)
    step._filter = ("", AUTHOR_CPF)
    step._check_filter(html, paginated=True)
    with pytest.raises(Inconclusive):
        step._check_filter(html)
    with pytest.raises(Inconclusive):
        step._check_filter(html.replace('consultaProcessoNaoProtocoladoGrid"', 'outroGrid"'), paginated=True)


def test_only_resume_can_use_an_unassigned_pole_for_the_bound_id(monkeypatch):
    transport = PjeTransport(TRF5, None)
    profile = replace(TRF5_1G, unassigned_active_label="Não encontrado")
    step = PendingStep(transport, profile=profile)
    row = PendingRow("1", "/pje/Processo/update.seam?idProcesso=1&ca=sintetico", "Não encontrado", "", "", None)
    found = FoundRow(row, 1, row.href)
    monkeypatch.setattr(step, "search", lambda **_kwargs: PendingSearch((found,), True, 1))
    assert step.find("1", cpf=AUTHOR_CPF, name=AUTHOR, allow_unassigned=True) is found
    assert step.find("2", cpf=AUTHOR_CPF, name=AUTHOR, allow_unassigned=True) is None
    with pytest.raises(DraftMismatch):
        step.find("1", cpf=AUTHOR_CPF, name=AUTHOR)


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
        {"classification_combos": TRF5_COMBOS[:2]},  # the class omitted: never filled, never checked
        {"classification_combos": TRF5_COMBOS[1:]},  # the area omitted
        {"classification_combos": (*TRF5_COMBOS, ("subject", "a", "s", "n"))},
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
    own = replace(TRF5_1G, portal=UNPROFILED, page_capacity=5)  # a profile injected for the fake portal itself
    assert PendingStep(transport, profile=own).capacity == 5
    assert PendingStep(transport, profile=own, capacity=7).capacity == 7  # the override, once the profile is its own
    with pytest.raises(ValueError):
        PendingStep(transport, profile=own, capacity=0)
    assert not session.get.called and not session.post.called and transport.requests == 0


def test_a_direct_consumer_refuses_another_portals_parameters_before_any_request():
    session = mock.MagicMock()
    transport = no_profile_transport(session)
    with pytest.raises(NotSupported):
        PendingStep(transport, capacity=7)  # an explicit capacity does not stand in for the missing profile
    with pytest.raises(ValueError, match="another portal"):
        PendingStep(transport, profile=TRF5_1G)  # TRF5's capacity on another portal
    with pytest.raises(ValueError, match="another portal"):
        PendingStep(transport, profile=TRF5_1G, capacity=7)
    with pytest.raises(ValueError, match="another portal"):
        ClassificationStep(transport, profile=TRF5_1G)  # TRF5's combos on another portal
    with pytest.raises(NotSupported):
        ClassificationStep(transport, combos=TRF5_COMBOS)
    assert not session.get.called and not session.post.called and transport.requests == 0


def test_request_and_legacy_plan_refuse_a_portal_without_a_profile(artifacts):
    from tests.connectors.pje.filing_support import legacy_snapshot

    with pytest.raises(InputError, match="perfil de protocolo"):
        run._request_portal({"portal": UNPROFILED})
    with pytest.raises(ValueError, match="fluxo de rascunho"):
        run._request_portal({"portal": "trf5-legacy"})
    assert run._request_portal({"portal": "trf5-1g"}) == "trf5-1g"
    with pytest.raises(NotSupported):
        plan_from_legacy_snapshot(legacy_snapshot(make_spec(artifacts, portal=UNPROFILED)))
    with pytest.raises(InputError, match="outro portal"):
        plan_from_legacy_snapshot(legacy_snapshot(make_spec(artifacts)), profile=replace(TRF5_1G, portal=UNPROFILED))


def test_the_classification_step_takes_its_combos_from_the_profile():
    with pytest.raises(NotSupported):
        ClassificationStep(no_profile_transport())
    reordered = tuple(reversed(TRF5_COMBOS))  # the order (and the suffixes) may vary by portal
    custom = replace(TRF5_1G, portal=UNPROFILED, classification_combos=reordered)
    assert ClassificationStep(no_profile_transport(), profile=custom).combos == reordered
    assert ClassificationStep(no_profile_transport(), profile=custom, combos=TRF5_COMBOS).combos == TRF5_COMBOS
    # An override is held to the same rule as a profile: one combo per required attribute.
    with pytest.raises(ValueError, match="judicial_class"):
        ClassificationStep(no_profile_transport(), profile=custom, combos=TRF5_COMBOS[:2])
    with pytest.raises(ValueError, match="judicial_class"):
        ClassificationStep(no_profile_transport(), profile=custom, combos=())


def test_the_runner_never_leaves_the_class_blank_nor_calls_a_changed_class_verified(artifacts, store):
    # The profile the review used (area and jurisdiction only) cannot be built: no run reaches the portal with it.
    other = replace(TRF5, key="trf9-1g", tribunal="TRF9", host="pje.trf9.example.invalid", root="/pje1g/")
    with pytest.raises(ValueError, match="judicial_class"):
        replace(TRF5_1G, portal="trf9-1g", classification_combos=TRF5_COMBOS[:2])
    # With the whole profile the runner fills the class, and the re-read catches a class changed on the portal.
    server = make_server(other)
    profile = replace(TRF5_1G, portal="trf9-1g")
    adapter = adapter_for(server, artifacts, other, profile=profile)
    runner = runner_for(store, adapter, key="trf9-1g")
    spec = make_spec(artifacts, portal="trf9-1g")
    status = run_to_end(runner, spec)
    assert status.state == "ready", status.issue
    runner.shutdown()
    draft = server.drafts[status.remote_draft_id]
    assert draft.classification["judicialClass"] == CLASSES[0]
    draft.classification["judicialClass"] = CLASSES[1]
    plan = adapter.plan(spec)
    with adapter.transport() as t:
        found = adapter.inspect(
            plan, t, PendingStep(t, profile=profile).draft(draft.id, cpf=AUTHOR_CPF, name=AUTHOR), None
        )
    assert found.classification == "needs_review" and found.status == "needs_review"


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
    bounded = StoredArtifacts(store, max_bytes=10)  # pyright: ignore[reportArgumentType]
    assert len(bounded.resolve(TENANT, store.ref())[1]) == 11  # cut one byte past: refused later
    assert bounded.bounded(20) is bounded and source.bounded(20).max_bytes == 20  # a limit of its own is kept
    with pytest.raises(ValueError):
        StoredArtifacts(store, max_bytes=0)  # pyright: ignore[reportArgumentType]


class TwoArgumentSource:
    """An ``ArtifactSource`` written before the profiles: ``resolve(tenant, ref)`` and nothing more."""

    def __init__(self, store):
        self.store, self.calls = store, []

    def resolve(self, tenant, ref):
        self.calls.append((tenant, ref.artifact_id))
        artifact, handle = self.store.get(tenant, ref.artifact_id)
        with handle:
            return artifact.name, handle.read()


@pytest.mark.parametrize(("size", "accepted"), [(64, True), (TRF5_1G.max_document_bytes + 1, False)])
def test_an_artifact_source_with_two_arguments_still_works(size, accepted):
    store = FakeStore(size)
    source = TwoArgumentSource(store)
    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), source)
    assert adapter._artifacts is source  # taken as given
    plan = SimpleNamespace(
        tenant=TENANT, documents=(DocumentSpec("main", "Petição inicial", "Petição inicial", "", store.ref()),)
    )
    if accepted:
        assert adapter.manifest(plan).main.size == size  # pyright: ignore[reportArgumentType]
    else:
        with pytest.raises(InputError, match="10 MB"):  # the manifest still holds the portal's limit
            adapter.manifest(plan)  # pyright: ignore[reportArgumentType]
    assert source.calls == [(TENANT, "a1")]


@pytest.mark.parametrize(
    ("limit", "accepted"),
    [(TRF5_1G.max_document_bytes, False), (20_000_000, True)],
    ids=["trf5-10mb-refuses", "profile-20mb-accepts"],
)
def test_a_pdf_larger_than_10_mb_follows_the_profiles_limit_end_to_end(limit, accepted):
    store = FakeStore(10_000_050)
    profile = replace(TRF5_1G, max_document_bytes=limit)
    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), StoredArtifacts(store), profile=profile)  # pyright: ignore[reportArgumentType]
    assert isinstance(adapter._artifacts, StoredArtifacts) and adapter._artifacts.max_bytes == limit
    plan = SimpleNamespace(
        tenant=TENANT, documents=(DocumentSpec("main", "Petição inicial", "Petição inicial", "", store.ref()),)
    )
    if accepted:
        manifest = adapter.manifest(plan)  # pyright: ignore[reportArgumentType]
        assert manifest.main.size == 10_000_050 and len(manifest.main.content) == 10_000_050
    else:
        with pytest.raises(InputError, match="10 MB"):
            adapter.manifest(plan)  # pyright: ignore[reportArgumentType]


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

    (tmp_path / "laudo pericial.pdf").write_bytes(laudo)
    (tmp_path / "peticao.pdf").write_bytes(main_pdf)
    request = {
        **REQUEST,
        "documentos": [
            {"principal": True, "arquivo": "peticao.pdf"},
            {"arquivo": "laudo pericial.pdf", "tipo": "Laudo", "descricao": "Laudo do perito"},
        ],
    }
    path = tmp_path / "pedido.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(InputError, match="nome do arquivo sem"):
        run.validate_local_request(str(path))
    profiles.PROFILES["trf5-1g"] = free
    run.validate_local_request(str(path))
    profiles.PROFILES["trf5-1g"] = replace(free, max_document_bytes=100)
    with pytest.raises(InputError, match="0.0001 MB"):
        run.validate_local_request(str(path))


@pytest.mark.parametrize("mode", ["free_text", "filename_stem"])
@pytest.mark.parametrize("description", [123, 1.5, True, ["laudo"], {"a": 1}, "   "])
def test_a_description_that_is_not_a_nonempty_text_is_an_input_error_before_the_plan(tmp_path, mode, description):
    profiles.PROFILES["trf5-1g"] = replace(TRF5_1G, supporting_description_mode=mode)  # undone after the test
    request = {
        **REQUEST,
        "documentos": [
            {"principal": True, "arquivo": "peticao.pdf"},
            {"arquivo": "123.pdf", "tipo": "Laudo", "descricao": description},
        ],
    }
    path = tmp_path / "pedido.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(InputError, match="documento.descricao"):
        run.preflight("fill", str(path), None)  # the write's guard, before any login


CLASSIFICATION_HTML = """
<form><select name="f:areaDireitoCombo"><option value="0">Selecione</option><option value="1" selected>AREA X</option>
</select><select name="f:varaCombo"><option value="2" selected>VARA Y</option></select>
<select name="f:classeCombo"><option value="3" selected>CLASSE Z</option></select></form>
"""


def test_the_reread_uses_the_profiles_combos(artifacts):
    combos = (("area", "areaDireitoCombo"), ("jurisdiction", "varaCombo"), ("judicial_class", "classeCombo"))
    shown = {"area": "AREA X", "jurisdiction": "VARA Y", "judicial_class": "CLASSE Z"}
    assert remote_classification(CLASSIFICATION_HTML) is None  # TRF5's three combos are not all there
    assert remote_classification(CLASSIFICATION_HTML, combos) == shown

    custom = replace(
        TRF5_1G,
        classification_combos=(
            ("area", "areaDireitoCombo", "area", "areaOptions"),
            ("jurisdiction", "varaCombo", "jurisdiction", "jurisdictionOptions"),
            ("judicial_class", "classeCombo", "judicialClass", "classOptions"),
        ),
    )
    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), StoredArtifacts(artifacts), profile=custom)
    transport = mock.Mock()
    transport.open_tab.return_value = CLASSIFICATION_HTML
    assert adapter._shown_classification(transport, mock.Mock()) == shown
    plan = adapter.plan(make_spec(artifacts))
    assert set(adapter._classification_labels(plan)) == {"area", "jurisdiction", "judicial_class"}


@pytest.mark.parametrize(
    ("portal", "class_label", "reference", "required"),
    [
        ("trf5-1g", "Incidente", "0000001-00.2026.4.05.0001", True),
        ("trf5-tru", "AGRAVO DE INSTRUMENTO (202)", "0000001-00.2026.4.05.0001", True),
        ("trf5-tru", "MANDADO DE SEGURANÇA CÍVEL (120)", "0000001-00.2026.4.05.0001", False),
        ("tjba-1g", "Incidente", "0000001-00.2026.8.05.0001", True),
        ("tjdft-1g", "Incidente", "0000001-00.2026.8.07.0001", True),
        ("tjba-2g", "Agravo", "0000001-00.2026.8.05.0001", True),
        ("trf1-1g", "CUMPRIMENTO DE SENTENÇA CONTRA A FAZENDA PÚBLICA (12078)", "0000001-00.2026.4.01.0001", False),
    ],
)
def test_reference_is_posted_only_with_incluir_and_checked_in_dados_iniciais(portal, class_label, reference, required):
    input_name = "processoTrfForm:classeJudicial:processoReferenciaInputDecoration:processoReferenciaInput"
    if portal == "trf5-tru" and class_label.endswith("(120)"):
        input_name = "processoTrfForm:classeJudicial:IdProcessoReferenciaSemMascaraSemValidacao"
    label = "Processo referência *" if required else "Processo referência"
    reference_html = f'<label for="ref">{label}</label><input id="ref" name="{input_name}">'
    initial = f"""<form id="processoTrfForm">
      <select name="processoTrfForm:areaDireitoCombo"><option value="1">Área</option></select>
      <select name="processoTrfForm:jurisdicaoCombo"><option value="2">Tribunal</option></select>
      <select name="processoTrfForm:classeJudicialCombo"><option value="3">{class_label}</option></select>
      <input name="processoTrfForm:incluiProcessoButton"></form>"""
    transport = mock.Mock(fresh=True, touched_draft=False, born_of=None, read_only=False, portal=portals.pje(portal))
    transport.get.return_value = initial
    responses = iter([initial, initial, reference_html] * 2)
    posts = []

    def submit(_url, fields, _selector, *, read):
        posts.append((dict(fields), read))
        return next(responses)

    transport.submit.side_effect = submit
    profile = profile_for(portal)
    step = ClassificationStep(transport, profile=profile)
    classification = Classification(area="Área", jurisdiction="Tribunal", judicial_class=class_label)
    reserve, bind = mock.Mock(), mock.Mock()
    if required:
        with pytest.raises(InputError, match="exige o CNJ"):
            step.create(classification, reserve=reserve, bind=bind)
        reserve.assert_not_called()
        transport.incluir.assert_not_called()

    classification = classification.model_copy(update={"reference_process": reference})
    step.create(classification, reserve=reserve, bind=bind)
    assert all(read and input_name not in fields for fields, read in posts)
    assert transport.incluir.call_args.args[0][input_name] == reference
    assert step.selected["reference_process"] == reference

    saved = initial.replace("<option value=", "<option selected value=")
    saved_ref = f'<input name="formProcessoTrf:{input_name.split(":")[-1]}" value="{re.sub(r"\D", "", reference)}">'
    if portal == "trf5-tru":
        other = '<input name="formProcessoTrf:IdProcessoReferenciaSemMascaraSemValidacao">'
        assert remote_classification(saved + saved_ref + other, reference_control=profile.reference_control) is None
    assert remote_classification(saved + saved_ref, reference_control=profile.reference_control) == step.selected
    assert remote_classification(saved + saved_ref * 2, reference_control=profile.reference_control) is None


def test_portal_can_omit_oab_for_the_proven_login_holder_only():
    row = PartyRow(HOLDER, HOLDER_CPF, "ADVOGADO", None)
    assert not is_certificate_holder(row, HOLDER_CPF)
    assert is_certificate_holder(row, HOLDER_CPF, omits_oab=True)
    assert not is_certificate_holder(row, AUTHOR_CPF, omits_oab=True)
    assert not is_certificate_holder(row, None, omits_oab=True)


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


@pytest.mark.parametrize("portal", ["tjba-1g", "trf3-1g"])
def test_classification_options_work_before_write_validation(monkeypatch, portal):
    server = make_server(portals.pje(portal))
    catalog = profiles.build_catalog(portal).model_copy(update={"write_status": "não validada"})
    monkeypatch.setattr(profiles, "build_catalog", lambda _portal: catalog)
    opened = []
    options = run.filing_options(portal, AREAS[0], JURISDICTIONS[0], sessions=opener(server, opened))
    assert options["processo.classe"] == list(CLASSES)
    assert opened == [portal]
    assert not server.drafts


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


@pytest.mark.parametrize(
    ("pinned", "error"), [(UNPROFILED, NotSupported), ("trf5-legacy", InputError), ("nowhere", InputError)]
)
@pytest.mark.parametrize("stage", ["pending", "subject-options", "status-check"])
def test_a_read_of_a_run_pinned_to_a_portal_without_a_profile_logs_in_nowhere(mcp_pool, tmp_path, pinned, error, stage):
    pje_server, logins, stage_call = mcp_pool
    run_dir = tmp_path / "run-pinned"
    run_dir.mkdir()
    (run_dir / "checkpoint.json").write_text(
        json.dumps({"schema": 2, "draftId": "9001", "portal": pinned, "tenant": "local"}), encoding="utf-8"
    )
    checkpoint = str(run_dir / "checkpoint.json")
    with pytest.raises(error):
        run.preflight(stage, None, checkpoint)
    with pytest.raises(error):
        run.run_stage(stage, checkpoint_path=checkpoint, search="x", sessions=opener(make_server(), opened := []))
    assert opened == []
    with pytest.raises(Exception, match="not_supported|invalid_input"):
        pje_server._draft_stage("PJe draft", stage, "run-pinned", search="x", page=1)
    stage_call.assert_not_called()
    assert logins == []  # the pool was never asked for a session


def test_a_deletion_refused_before_the_remover_keeps_its_cause():
    from jurisync.core.filing import FilingRejected
    from jurisync.core.session_pool import PortalNotAllowed

    @contextmanager
    def no_login(_portal):
        raise PortalNotAllowed("trf5-1g")
        yield

    adapter = PjeFilingAdapter(TRF5, no_login, None, fresh_sessions=no_login)
    with pytest.raises(FilingRejected) as refused:
        adapter.delete("12", name=AUTHOR, cpf=AUTHOR_CPF)
    assert refused.value.code == "not_configured"  # not the generic portal_error: the office lacks the login
    assert "login configurado" in str(refused.value)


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


DRAFT_TOOLS = ("pje_search_pending_drafts", "pje_delete_draft")


@pytest.mark.parametrize("keys", [[UNPROFILED], [UNPROFILED, "tjap-1g"]])
def test_an_office_without_a_draft_portal_is_not_offered_the_draft_tools(keys):
    from jurisync.connectors.pje import server as pje_server

    srv = pje_server.create_server()
    offer_portals(srv, keys)
    assert all(srv._tool_manager.get_tool(name) is None for name in DRAFT_TOOLS)  # no const nor default of trf5-1g
    process_tool = srv._tool_manager.get_tool("pje_get_process")
    assert process_tool is not None
    assert process_tool.parameters["properties"]["portal"]["enum"] == keys


def test_an_office_with_the_draft_portal_keeps_its_const_and_default():
    from jurisync.connectors.pje import server as pje_server

    srv = pje_server.create_server()
    offer_portals(srv, [UNPROFILED, "trf5-1g"])
    for name in DRAFT_TOOLS:
        tool = srv._tool_manager.get_tool(name)
        assert tool is not None
        field = tool.parameters["properties"]["portal"]
        assert field["enum"] == ["trf5-1g"] and field["default"] == "trf5-1g"


class FakeTools:
    def __init__(self, *tools):
        self.tools = {tool.name: tool for tool in tools}

    def list_tools(self):
        return list(self.tools.values())

    def remove_tool(self, name):
        del self.tools[name]


def test_two_draft_portals_none_of_them_the_offices_leave_the_tool_out():
    def tool(name, enum, default):
        portal = {"enum": enum, "default": default, "type": "string"}
        return SimpleNamespace(
            name=name, parameters={"properties": {"portal": portal}, "required": []}, description="d"
        )

    none_of_them = tool("drafts", ["trf5-1g", "tjap-1g"], "trf5-1g")
    srv = SimpleNamespace(_tool_manager=FakeTools(none_of_them))
    offer_portals(srv, ["trf3-1g"])
    assert srv._tool_manager.tools == {}  # never its whole enum, nor the office's portals


def test_a_partial_offer_requires_the_portal_in_the_schema_and_in_the_call():
    import asyncio
    from typing import Literal

    from mcp.client.client import Client

    from jurisync.core.mcp import JurisyncServer

    srv = JurisyncServer("test")

    @srv.tool(name="drafts")
    def drafts(portal: Literal["trf5-1g", "tjap-1g"] = "trf5-1g") -> dict:
        return {"portal": portal}

    offer_portals(srv, ["tjap-1g", "trf3-1g"])
    tool = srv._tool_manager.get_tool("drafts")
    assert tool is not None
    field = tool.parameters["properties"]["portal"]
    assert field["enum"] == ["tjap-1g"] and "default" not in field and tool.parameters["required"] == ["portal"]

    async def calls():
        async with Client(srv) as client:
            return [
                await client.call_tool("drafts", arguments)
                for arguments in ({}, {"portal": "trf5-1g"}, {"portal": "tjap-1g"})
            ]

    omitted, other, named = asyncio.run(calls())
    assert omitted.is_error and other.is_error  # no default the schema does not offer, no portal it does not list
    assert not named.is_error and '"tjap-1g"' in named.content[0].text  # pyright: ignore[reportAttributeAccessIssue]


# -- 6. the login holder, proven in memory -------------------------------------------------------------------------


def person_name(cpf):
    """The ICP-Brasil natural person's SAN field (2.16.76.1.3.1): birth date, CPF, NIS, RG and its issuer (DOC-ICP-04),
    every value invented."""
    text = f"01011990{cpf}{'0' * 11}{'0' * 15}".encode("ascii")  # no RG, so no issuer
    return x509.OtherName(ObjectIdentifier(certificate.ICP_BRASIL_PERSON), b"\x04" + bytes([len(text)]) + text)


FICTITIOUS_CNPJ = "11222333000100"  # sintético, DV inválido de propósito


def cert(common_name, *, company=False, person=None, issuer=None, ca=False):
    """A certificate for the tests: self-signed unless ``issuer`` is ``(name, key)``; ``person`` is the CPF of its
    ICP-Brasil natural person's field, ``company`` adds the e-CNPJ field, ``ca`` makes it a CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    issuer_name, signing_key = issuer if issuer is not None else (name, key)
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
    )
    others = []
    if company:
        others.append(x509.OtherName(ObjectIdentifier(a3.ICP_BRASIL_CNPJ), b"\x04\x0e" + FICTITIOUS_CNPJ.encode()))
    if person is not None:
        others.append(person_name(person))
    if others:
        builder = builder.add_extension(x509.SubjectAlternativeName(others), critical=False)
    if ca:
        builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    return builder.sign(signing_key, hashes.SHA256()), (name, key)


def leaf_and_ca(cpf=HOLDER_CPF):
    # A CA that even looks like an e-CPF (name and person's field): only the chain's order can tell it from the leaf.
    ca, ca_issuer = cert(f"AC FICTICIA DE TESTE:{cpf}", ca=True, person=cpf)
    leaf, _ = cert(f"{HOLDER.upper()}:{cpf}", person=cpf, issuer=ca_issuer)
    return leaf, ca


E_CPF = f"{HOLDER.upper()}:{HOLDER_CPF}"
E_CNPJ = f"EMPRESA FICTICIA LTDA:{HOLDER_CPF}"  # even with a CPF-like name, an e-CNPJ proves no person


@pytest.mark.parametrize(
    ("common_name", "options", "expected"),
    [
        (E_CPF, {"person": HOLDER_CPF}, HOLDER_CPF),
        (E_CPF, {}, None),  # a self-signed certificate without extensions: its common name proves nobody
        ("FULANO SEM CPF NO NOME", {"person": HOLDER_CPF}, HOLDER_CPF),  # the field, never the name, is the proof
        (E_CNPJ, {"company": True}, None),
        (E_CNPJ, {"company": True, "person": HOLDER_CPF}, None),
        (E_CPF, {"person": "00000000000"}, None),
        (E_CPF, {"person": HOLDER_CPF, "ca": True}, None),  # a CA is never the holder, even with a person's field
    ],
    ids=[
        "e-cpf",
        "self-signed-name-only",
        "field-not-name",
        "e-cnpj",
        "e-cnpj-with-person-field",
        "zero-cpf",
        "ca-with-person-field",
    ],
)
def test_an_a1_login_records_its_e_cpf_holder_only(common_name, options, expected):
    session = SimpleNamespace()
    certificate_, _ = cert(common_name, **options)
    with (
        mock.patch.object(cert_login, "load_configured", return_value=("key", certificate_, [])),
        mock.patch.object(cert_login, "_login", return_value=session),
    ):
        logged = cert_login.cert_login("trf5-1g", "JBSWY3DPEHPK3PXP")
    assert logged_in_holder(logged) == certificate_holder(logged) == expected
    assert login_record(logged).method == "certificate_totp"  # pyright: ignore[reportOptionalMemberAccess]


def person_cert(*values):
    """A self-signed certificate whose SAN carries ``values`` (DER) as natural person's fields (2.16.76.1.3.1)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "X")])
    now = datetime.datetime.now(datetime.UTC)
    others = [x509.OtherName(ObjectIdentifier(certificate.ICP_BRASIL_PERSON), value) for value in values]
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(others), critical=False)
        .sign(key, hashes.SHA256())
    )


def octets(text, tag=b"\x04"):
    raw = text.encode("ascii") if isinstance(text, str) else text
    return tag + bytes([len(raw)]) + raw


# HOLDER_CPF is invented with right check digits (a field is accepted only then); the RG is invented too.
RG = "000000012345678"
WHOLE = f"01011990{HOLDER_CPF}{'0' * 11}{RG}SSPPE"  # birth, CPF, NIS, RG, issuer and state (only the positions used)
NO_RG = f"01011990{HOLDER_CPF}{'0' * 11}{'0' * 15}"  # no RG: the issuer left out


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ((octets(WHOLE),), HOLDER_CPF),  # issuer SSPPE, 5 positions
        ((octets(WHOLE, b"\x0c"),), HOLDER_CPF),  # UTF8String
        ((octets(f"{WHOLE[:-5]}SSP/PE"),), HOLDER_CPF),  # with a separator
        ((octets(f"{WHOLE}     "),), HOLDER_CPF),  # padded to 10 positions
        ((octets(NO_RG),), HOLDER_CPF),  # no RG, no issuer
        ((octets(f"{NO_RG}{' ' * 10}"),), HOLDER_CPF),  # no RG, an empty issuer
        ((octets(f"{NO_RG}SSPPE"),), None),  # an issuer without an RG
        ((octets(WHOLE[:-5]),), None),  # an RG without its issuer
        ((octets(f"{WHOLE[:-5]}//////"),), None),  # six slashes: punctuation alone
        ((octets(f"{NO_RG}//////"),), None),
        ((octets(WHOLE.replace(HOLDER_CPF, "1" * 11)),), None),  # eleven equal digits
        ((octets(WHOLE.replace(HOLDER_CPF, "22233344400")),), None),  # wrong check digits
        ((octets(f"{NO_RG}{' ' * 10}".replace(HOLDER_CPF, "1" * 11)),), None),  # eleven equal digits, no RG
        ((octets(f"{NO_RG}{' ' * 10}".replace(HOLDER_CPF, "22233344400")),), None),  # wrong check digits, no RG
        ((octets(f"01011990{HOLDER_CPF}"),), None),  # birth and CPF only: not the whole field
        ((octets(WHOLE.replace("01011990", "31021990")),), None),  # 31/02: no such date
        ((octets(WHOLE.replace("01011990", "01131990")),), None),  # month 13
        ((octets(WHOLE.replace(HOLDER_CPF, "0" * 11)),), None),  # no CPF
        ((octets(WHOLE.replace(HOLDER_CPF, "2223334440X")),), None),  # a letter in the CPF
        ((octets(f"{WHOLE}ZZZZZZ"),), None),  # an issuer of 11 positions
        ((octets(bytes([0xC3, 0xA9])),), None),  # not ASCII
        ((b"\x02\x01\x00",), None),  # not a string
        ((octets(WHOLE), octets(WHOLE)), None),  # two person's fields, even equal: unknown
        ((octets(WHOLE), octets(WHOLE.replace(HOLDER_CPF, "33344455508"))), None),  # two conflicting
        ((octets(WHOLE), b"\x02\x01\x00"), None),  # one unreadable: never dropped in silence
        ((octets(f"{WHOLE}00000"),), HOLDER_CPF),  # padded with zeros after a whole issuer and state
        ((octets(f"{WHOLE[:-5]}X"),), None),  # a lone letter: no body, no state
        ((octets(f"{WHOLE[:-5]}SSP/P"),), None),  # a state of one letter
        ((octets(f"{WHOLE[:-5]}SSPXX"),), None),  # no such state
        ((octets(WHOLE.replace(RG, "-" * 15)),), None),  # an RG of punctuation alone
    ],
    ids=[
        "sspe",
        "utf8",
        "separator",
        "padded",
        "no-rg-no-issuer",
        "no-rg-empty-issuer",
        "issuer-without-rg",
        "rg-without-issuer",
        "six-slashes",
        "six-slashes-no-rg",
        "repeated-cpf",
        "wrong-check-digits",
        "repeated-cpf-no-rg",
        "wrong-check-digits-no-rg",
        "short",
        "bad-day",
        "bad-month",
        "zero-cpf",
        "letter-in-cpf",
        "issuer-too-long",
        "not-ascii",
        "not-a-string",
        "two-equal",
        "two-conflicting",
        "one-unreadable",
        "zero-padded",
        "lone-letter",
        "one-letter-state",
        "unknown-state",
        "punctuation-rg",
    ],
)
def test_the_person_field_is_read_only_when_whole_and_alone(values, expected):
    assert certificate.person_cpf(person_cert(*values)) == expected


@pytest.mark.parametrize(
    "error",
    [
        x509.DuplicateExtension("duplicate", x509.oid.ExtensionOID.SUBJECT_ALTERNATIVE_NAME),
        x509.UnsupportedGeneralNameType("unsupported"),
        ValueError("bad DER"),
    ],
    ids=["duplicate-extension", "unsupported-name", "value-error"],
)
def test_an_unreadable_certificate_proves_no_holder_and_never_stops_a_finished_login(error):
    broken = mock.MagicMock(spec=x509.Certificate)
    type(broken).extensions = mock.PropertyMock(side_effect=error)
    assert certificate.person_cpf(broken) is None
    assert cert_login.holder_of(broken) is None
    session = SimpleNamespace()
    with (
        mock.patch.object(cert_login, "load_configured", return_value=("key", broken, [])),
        mock.patch.object(cert_login, "_login", return_value=session),
    ):
        logged = cert_login.cert_login("trf5-1g", "JBSWY3DPEHPK3PXP")
    assert logged is session and logged_in_holder(logged) is None
    token = SimpleNamespace(chain=[broken], certs=[(b"1", broken)], ident=b"1")
    assert cert_login.signing_leaf(token) is None


def test_an_a3_signer_with_two_certificates_proves_the_one_it_signs_with():
    leaf, ca = leaf_and_ca()
    other, _ = cert(f"OUTRA PESSOA FICTICIA:{HOLDER_CPF}", person=HOLDER_CPF)
    signer = SimpleNamespace(chain=[leaf, ca], certs=[(b"1", leaf), (b"2", other), (b"3", ca)], ident=b"1")
    assert cert_login.signing_leaf(signer) is leaf
    signer.ident = b"2"  # the key it signs with is the other certificate's: chain[0] is not its leaf
    assert cert_login.signing_leaf(signer) is None
    signer.ident = None
    assert cert_login.signing_leaf(signer) is None
    signer.ident, signer.certs = b"1", [(b"1", leaf), (b"1", other)]  # one key, two certificates: not proven
    assert cert_login.signing_leaf(signer) is None


def test_a_cloud_signer_proves_its_leaf_only_after_a_checked_signature():
    from jurisync.core.remoteid import RemoteIDSigner

    leaf, ca = leaf_and_ca()
    signer = RemoteIDSigner.__new__(RemoteIDSigner)
    signer.chain, signer.signatures = [leaf, ca], 0
    assert cert_login.signing_leaf(signer) is None  # nothing signed yet: no signature checked against chain[0]
    signer.signatures = 1  # ``sign_digest_info`` checked it against chain[0]
    assert cert_login.signing_leaf(signer) is leaf


E_CPF_CERT, _ = cert(E_CPF, person=HOLDER_CPF)
LEAF, CA = leaf_and_ca()


def keyed(*chain):
    """An A3 token that holds ``chain[0]`` under the key it signs with (``A3Signer.certs`` and ``ident``)."""
    return SimpleNamespace(chain=list(chain), certs=[(b"k", chain[0])], ident=b"k")


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        (keyed(E_CPF_CERT), HOLDER_CPF),
        (keyed(LEAF, CA), HOLDER_CPF),
        (SimpleNamespace(chain=[E_CPF_CERT]), None),  # only a chain: nothing ties chain[0] to the key that signed
        (SimpleNamespace(chain=[LEAF, CA]), None),
        (keyed(CA, LEAF), None),  # inverted: chain[0] is the CA, even held under the key
        (keyed(LEAF, LEAF), None),  # a "parent" that is no CA
        (keyed(cert(E_CPF)[0]), None),  # self-signed, no person's field: the name proves nobody
        (keyed(cert(E_CNPJ, company=True)[0]), None),
        (keyed(cert("FULANO SEM CPF")[0]), None),
        (SimpleNamespace(chain=["not a certificate"], certs=[], ident=b"k"), None),
        (SimpleNamespace(chain=[]), None),
        (mock.MagicMock(spec=[]), None),  # a token that shows no chain
    ],
    ids=[
        "e-cpf",
        "leaf-then-ca",
        "chain-only",
        "chain-only-leaf-then-ca",
        "inverted-chain",
        "parent-not-ca",
        "name-only",
        "e-cnpj",
        "no-cpf-in-name",
        "not-a-certificate",
        "empty-chain",
        "no-chain",
    ],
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
        ("11.222.333/0001-00", None),  # a CNPJ (sintético, DV inválido)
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


# -- 8. review round 2 ----------------------------------------------------------------------------------------------


AREA_ONLY_HTML = """
<form><select name="f:areaDireitoCombo"><option value="1" selected>AREA X</option></select>
<select name="f:jurisdicaoCombo"><option value="2" selected>VARA Y</option></select></form>
"""


@pytest.mark.parametrize(
    "combos",
    [
        (
            ("area", "areaDireitoCombo", "area", "areaOptions"),
            ("jurisdiction", "jurisdicaoCombo", "jurisdiction", "jurisdictionOptions"),
            ("judicial_class", "areaDireitoCombo", "judicialClass", "classOptions"),  # the area's own control
        ),
        (
            ("area", "areaDireitoCombo", "area", "areaOptions"),
            ("jurisdiction", "jurisdicaoCombo", "jurisdiction", "jurisdictionOptions"),
            ("judicial_class", "DireitoCombo", "judicialClass", "classOptions"),  # ends the area's suffix
        ),
        (
            ("area", "areaDireitoCombo", "area", "areaOptions"),
            ("jurisdiction", "jurisdicaoCombo", "jurisdiction", "jurisdictionOptions"),
            ("judicial_class", "classeJudicialCombo", "area", "classOptions"),  # the area's answer key
        ),
    ],
    ids=["same-suffix", "suffix-of-another", "same-answer-key"],
)
def test_a_profile_never_points_two_attributes_at_one_control(combos):
    with pytest.raises(ValueError):
        replace(TRF5_1G, classification_combos=combos)
    with pytest.raises(ValueError):
        ClassificationStep(no_profile_transport(), profile=replace(TRF5_1G, portal=UNPROFILED), combos=combos)


def test_the_reread_of_one_control_for_two_attributes_is_inconclusive():
    two_on_one = (("area", "areaDireitoCombo"), ("jurisdiction", "jurisdicaoCombo"), ("judicial_class", "DireitoCombo"))
    assert remote_classification(AREA_ONLY_HTML, two_on_one) is None  # never the area's value as the class
    same = (("area", "areaDireitoCombo"), ("jurisdiction", "jurisdicaoCombo"), ("judicial_class", "areaDireitoCombo"))
    assert remote_classification(AREA_ONLY_HTML, same) is None


def test_tjmg_uses_its_verified_classification():
    from jurisync.connectors.pje.filing.plan import normalized_role

    assert normalized_role("RÉU/RÉ") in profile_for("tjmg-pje-1g").additional_passive_roles
    transport = PjeTransport(portals.pje("tjmg-pje-1g"), None)
    with transport.reading():
        assert ClassificationStep(transport).combos == TRF5_COMBOS
    assert ClassificationStep(transport).combos == TRF5_COMBOS


def test_the_fill_refuses_one_control_for_two_attributes():
    register = (
        '<form id="processoTrfForm"><select name="processoTrfForm:areaDireitoCombo">'
        '<option value="v0">AREA X</option></select><select name="processoTrfForm:jurisdicaoCombo">'
        '<option value="v0">VARA Y</option></select>'
        '<input type="submit" name="processoTrfForm:incluiProcessoButton" value="Incluir"/></form>'
    )
    transport = mock.Mock()
    transport.portal = portals.pje("trf5-1g")
    transport.get.return_value = register
    transport.submit.return_value = register
    step = ClassificationStep(transport)
    # Past the profile's own check (a step built by hand): the fill itself still refuses a second use of a control.
    step.combos = (
        ("area", "areaDireitoCombo", "area", "areaOptions"),
        ("jurisdiction", "jurisdicaoCombo", "jurisdiction", "jurisdictionOptions"),
        ("judicial_class", "DireitoCombo", "judicialClass", "classOptions"),
    )
    labels = SimpleNamespace(area="AREA X", jurisdiction="VARA Y", judicial_class="AREA X")
    with pytest.raises(RuntimeError, match="same PJe control"):
        step.options(labels)  # pyright: ignore[reportArgumentType]


def mcp_tool(srv, name, *, default):
    from typing import Literal

    if default:

        @srv.tool(name=name)
        def with_default(portal: Literal["trf5-1g", "tjap-1g"] = "trf5-1g") -> dict:
            return {"portal": portal}

    else:

        @srv.tool(name=name)
        def required(portal: Literal["trf5-1g", "tjap-1g"]) -> dict:
            return {"portal": portal}


def mcp_calls(srv, name, *arguments):
    import asyncio

    from mcp.client.client import Client

    async def calls():
        async with Client(srv) as client:
            return [await client.call_tool(name, given) for given in arguments]

    return asyncio.run(calls())


@pytest.mark.parametrize("default", [True, False], ids=["default-kept", "required"])
def test_a_narrowed_schema_is_what_the_call_accepts(default):
    from jurisync.core.mcp import JurisyncServer

    srv = JurisyncServer("test")
    mcp_tool(srv, "drafts", default=default)
    offer_portals(srv, ["trf5-1g", "trf3-1g"])
    tool = srv._tool_manager.get_tool("drafts")
    assert tool is not None
    field = tool.parameters["properties"]["portal"]
    assert field["enum"] == ["trf5-1g"] and ("default" in field) == default
    other, named, omitted = mcp_calls(srv, "drafts", {"portal": "tjap-1g"}, {"portal": "trf5-1g"}, {})
    assert other.is_error  # the schema lists only trf5-1g: tjap-1g is refused by the call too
    assert not named.is_error and '"trf5-1g"' in named.content[0].text  # pyright: ignore[reportAttributeAccessIssue]
    assert omitted.is_error != default  # the default the schema kept still fills an omitted portal


@pytest.mark.parametrize("pinned", ["", False, 0, [], {}, None], ids=["empty", "false", "zero", "list", "dict", "null"])
@pytest.mark.parametrize("stage", ["pending", "subject-options", "status-check"])
def test_a_checkpoint_with_an_invalid_portal_is_refused_before_the_pool(mcp_pool, tmp_path, pinned, stage):
    pje_server, logins, stage_call = mcp_pool
    run_dir = tmp_path / "run-invalid"
    run_dir.mkdir()
    checkpoint = run_dir / "checkpoint.json"
    checkpoint.write_text(
        json.dumps({"schema": 2, "draftId": "9001", "portal": pinned, "tenant": "local"}), encoding="utf-8"
    )
    with pytest.raises(InputError, match="portal inválido"):
        run.preflight(stage, None, str(checkpoint))
    opened = []
    with pytest.raises(InputError, match="portal inválido"):
        run.run_stage(stage, checkpoint_path=str(checkpoint), search="x", sessions=opener(make_server(), opened))
    assert opened == []
    with pytest.raises(Exception, match="invalid_input"):
        pje_server._draft_stage("PJe draft", stage, "run-invalid", search="x", page=1)
    stage_call.assert_not_called()
    assert logins == []  # never the default portal's login


def test_a_legacy_checkpoint_without_the_portal_key_keeps_the_fallback(tmp_path):
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"schema": 2, "draftId": "9001", "tenant": "local"}), encoding="utf-8")
    with pytest.raises(InputError, match="pedido válido"):
        run.preflight("pending", None, str(checkpoint))  # a consulta exige identificar o autor
    assert run.run_portal({"draftId": "9001"}, None) is None
    assert run.run_portal({"draftId": "9001"}, {"portal": "trf5-1g"}) == "trf5-1g"


def test_the_profiles_limit_keeps_a_subclass_its_resolve_and_its_state():
    store = FakeStore(10_000_050)

    class Audited(StoredArtifacts):
        def __init__(self, store, label):
            super().__init__(store)
            self.label, self.calls = label, []

        def resolve(self, tenant, ref):
            self.calls.append(ref.artifact_id)
            return super().resolve(tenant, ref)

    given = Audited(store, "auditoria")
    adapter = PjeFilingAdapter(TRF5, mock.MagicMock(), given, profile=replace(TRF5_1G, max_document_bytes=20_000_000))
    used = adapter._artifacts
    assert type(used) is Audited and used.label == "auditoria" and used.max_bytes == 20_000_000  # pyright: ignore[reportAttributeAccessIssue]
    assert given.max_bytes is None  # the caller's object is left as it was
    plan = SimpleNamespace(
        tenant=TENANT, documents=(DocumentSpec("main", "Petição inicial", "Petição inicial", "", store.ref()),)
    )
    assert adapter.manifest(plan).main.size == 10_000_050  # pyright: ignore[reportArgumentType]
    assert used.calls == ["a1"]  # pyright: ignore[reportAttributeAccessIssue] - its own resolve ran


@pytest.mark.parametrize("mode", ["free_text", "filename_stem"])
@pytest.mark.parametrize("given", [None, False, 0, "", [], {}], ids=["null", "false", "zero", "empty", "list", "dict"])
def test_an_explicit_falsy_description_is_never_the_file_name(tmp_path, mode, given):
    profiles.PROFILES["trf5-1g"] = replace(TRF5_1G, supporting_description_mode=mode)  # undone after the test
    supporting = {"arquivo": str(tmp_path / "laudo.pdf"), "tipo": "Laudo"}
    request = {**REQUEST, "documentos": [{"principal": True, "arquivo": "peticao.pdf"}, supporting]}
    plan = plan_from_request(request)
    assert plan.documents and plan.documents[1].description == "laudo"
    supporting["descricao"] = given
    with pytest.raises(InputError, match="documento.descricao"):
        plan_from_request(request)


# -- 9. review round 3 ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["fill", "create-fill", "subject"])
def test_a_write_on_a_checkpoint_whose_portal_is_null_opens_no_session(run_dir, stage):
    payload, checkpoint = run_dir / "pedido.json", run_dir / "checkpoint.json"
    checkpoint.write_text(
        json.dumps({"schema": 2, "draftId": "9001", "portal": None, "tenant": "local"}), encoding="utf-8"
    )
    with pytest.raises(InputError):
        run.preflight(stage, str(payload), str(checkpoint))
    opened, fresh = [], []

    @contextmanager
    def sessions(key):
        opened.append(key)
        yield mock.MagicMock()

    @contextmanager
    def fresh_sessions(portal):
        fresh.append(portal)
        yield mock.MagicMock()

    with pytest.raises(InputError):
        run.run_stage(
            stage,
            request_path=str(payload),
            checkpoint_path=str(checkpoint),
            sessions=sessions,
            fresh_sessions=fresh_sessions,
        )
    assert opened == [] and fresh == []  # never the default portal's session
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["portal"] is None  # nothing pinned over it


@pytest.mark.parametrize("draft", [None, "9001"], ids=["no-draft", "draft"])
def test_a_write_refuses_a_null_portal_first_under_the_lock(run_dir, draft):
    """Under the lock the checkpoint's portal is checked before the draft, the plan or any document is stored."""
    checkpoint = run_dir / "checkpoint.json"
    state = {"schema": 2, "portal": None, "tenant": "local"}
    if draft:
        state["draftId"] = draft
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    opened = []

    @contextmanager
    def sessions(key):
        opened.append(key)
        yield mock.MagicMock()

    with mock.patch.object(run, "preflight", return_value="trf5-1g"), pytest.raises(InputError):
        run.run_stage(
            "fill",
            request_path=str(run_dir / "pedido.json"),
            checkpoint_path=str(checkpoint),
            sessions=sessions,
            fresh_sessions=sessions,
        )
    assert opened == []
    artifacts = run_dir / "artifacts"
    assert not artifacts.exists() or not any(path.is_file() for path in artifacts.rglob("*"))


def test_a_write_keeps_the_fallback_only_for_a_checkpoint_without_the_key(run_dir):
    from jurisync.connectors.pje.filing.local import check_pins

    payload = json.loads((run_dir / "pedido.json").read_text(encoding="utf-8"))
    checkpoint = run_dir / "checkpoint.json"
    checkpoint.write_text(json.dumps({"schema": 2, "draftId": "9001", "tenant": "local"}), encoding="utf-8")
    assert run.preflight("fill", str(run_dir / "pedido.json"), str(checkpoint)) == "trf5-1g"
    plan = SimpleNamespace(portal="trf5-1g", documents=None)
    check_pins({"tenant": "local"}, plan, "local")  # pyright: ignore[reportArgumentType] - no key: an older run
    with pytest.raises(InputError):
        check_pins({"portal": None, "tenant": "local"}, plan, "local")  # pyright: ignore[reportArgumentType]
    assert payload["portal"] == "trf5-1g"


def counters_call(server_module, keys, tool, portal):
    import asyncio

    from mcp.client.client import Client

    srv = server_module.create_server()
    offer_portals(srv, keys)

    async def call():
        async with Client(srv) as client:
            return await client.call_tool(tool, {"portal": portal})

    return asyncio.run(call())


@pytest.mark.parametrize(
    ("system", "keys", "tool", "asked"),
    [
        ("pje", ["trf5-1g", "tjap-1g"], "pje_get_counters", "trf3-1g"),
        ("eproc", ["tjmg-1g", "trf4-1g-sc"], "eproc_get_counters", "tjsp-1g"),
    ],
)
def test_a_portal_outside_the_offer_is_the_cores_invalid_input(system, keys, tool, asked):
    import importlib

    server_module = importlib.import_module(f"jurisync.connectors.{system}.server")
    result = counters_call(server_module, keys, tool, asked)
    text = result.content[0].text  # pyright: ignore[reportAttributeAccessIssue]
    assert result.is_error
    assert "[invalid_input]" in text and "Próximo passo:" in text and "ref=" in text
    assert all(key in text.split("Próximo passo:")[1] for key in keys)  # the portals it takes
    assert asked not in text and "literal_error" not in text and "input_value" not in text  # no raw validation


def test_the_portal_check_leaves_every_offered_or_absent_portal_to_the_tool():
    from mcp.server.mcpserver.exceptions import ToolError

    from jurisync.core.mcp import check_portal

    parameters = {"properties": {"portal": {"enum": ["trf5-1g", "tjap-1g"]}}}
    check_portal("t", parameters, {"portal": "tjap-1g"})
    check_portal("t", parameters, {})
    check_portal("t", {"properties": {}}, {"portal": "x"})
    check_portal("t", {"properties": {"portal": {"const": "trf5-1g"}}}, {"portal": "trf5-1g"})
    for given in ("trf3-1g", ["trf5-1g"], None, 0):
        with pytest.raises(ToolError, match=r"\[invalid_input\]"):
            check_portal("t", parameters, {"portal": given})
