from collections import deque
from contextlib import contextmanager
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from curl_cffi.requests import Response
from pypdf import PdfWriter

from jurisync.connectors.eproc.filing.adapter import PHASES, EprocFilingAdapter
from jurisync.connectors.eproc.filing.client import DraftSession
from jurisync.connectors.eproc.filing.profile import profile_for
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.errors import PortalUnavailable
from jurisync.core.filing import ArtifactRef, FilingNeedsHuman, FilingRequestSnapshot

PORTAL = "trf4-1g-pr"
BASE = "https://eproc.jfpr.jus.br/eprocV2/"
LIST = "peticao_inicial_preparada_listar"
LOAD = "peticao_inicial_preparada_carregar"
DELETE = "peticao_inicial_preparada_desativar"


@pytest.fixture
def request_and_files(tmp_path):
    files = ArtifactStore(tmp_path)
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    buffer = BytesIO()
    writer.write(buffer)
    buffer.seek(0)
    pdf = files.put("escritorio-teste", "inicial-teste.pdf", buffer)
    spec = FilingRequestSnapshot(
        tenant="escritorio-teste",
        user="usuario-teste",
        court="TRF4",
        request={
            "portal": PORTAL,
            "processo": {
                "jurisdicao": "Curitiba",
                "rito": "RITO ORDINÁRIO (COMUM)",
                "competencia": "Cível",
                "classe": "PROCEDIMENTO COMUM",
                "sigilo": "Sem Sigilo (Nível 0)",
                "valor_causa": "1000,00",
                "assuntos": [
                    {
                        "codigo": "01110502",
                        "nome": "Responsabilidade Civil do Servidor Público / Indenização ao Erário",
                        "busca": "Responsabilidade Civil do Servidor Público",
                    }
                ],
            },
            "partes": [
                {
                    "polo": "ativo",
                    "tipo_pessoa": "Pessoa Física",
                    "cpf": "123.456.789-09",
                    "nome": "Célia de Exemplo",
                    "principal": True,
                },
                {"polo": "passivo", "tipo_pessoa": "Entidade", "nome": "Entidade Fictícia", "principal": True},
            ],
            "documentos": [
                {"arquivo": pdf.name, "principal": True, "tipo": "Peticao Inicial", "sigilo": "Sem Sigilo (Nível 0)"},
            ],
        },
        artifacts=(ArtifactRef(artifact_id=pdf.id, sha256=pdf.sha256, size_bytes=pdf.size, pages=1),),
    )
    return spec, files


class Checkpoint:
    def __init__(self):
        self.remote_draft_id = None
        self.phases = {}
        self.reservations = 0

    def completed(self, phase):
        return self.phases.get(phase)

    def reserve_remote_creation(self):
        self.reservations += 1

    def bind_remote_draft(self, draft):
        assert self.reservations == 1
        self.remote_draft_id = draft

    def record_phase_done(self, phase, fingerprint):
        self.phases[phase] = fingerprint

    def heartbeat(self): ...

    def emit_event(self, *args, **kwargs): ...

    def update_items(self, *args, **kwargs): ...


@pytest.mark.parametrize("same_session", [False, True])
def test_resume_checks_a_bound_draft_without_saving_it_again(request_and_files, monkeypatch, same_session):
    spec, files = request_and_files
    context = Checkpoint()
    opened = []
    fail_verify = True

    class Remote:
        def __init__(self):
            opened.append(self)

        def session_identity(self):
            idx = opened.index(self)
            return "0" if same_session and idx == 1 else str(idx)

        def classification(self, plan):
            assert plan.amount == "1.000,00"
            assert plan.documents[0].kind == "PETIÇÃO INICIAL"

        def subjects(self, plan): ...

        def parties(self, plan): ...

        def documents(self, pdfs):
            assert pdfs[0][1] == "inicial-teste.pdf"

        def save(self, plan, reserve):
            assert len(opened) == 1 and not context.phases
            reserve()
            return "12345"

        def verify(self, draft, plan):
            assert len(opened) > 1 and draft == "12345"
            if fail_verify:
                raise PortalUnavailable("Sessão independente indisponível.")

    @contextmanager
    def fresh():
        yield Remote()

    adapter = EprocFilingAdapter(PORTAL, None, files)
    monkeypatch.setattr(adapter, "_session", fresh)
    assert adapter.phases(spec) == PHASES
    with pytest.raises(FilingNeedsHuman if same_session else PortalUnavailable):
        adapter.prepare(spec, context)
    assert tuple(context.phases) == PHASES[:-1]
    assert context.remote_draft_id == "12345"
    fail_verify = False
    adapter.prepare(spec, context)
    assert tuple(context.phases) == PHASES
    assert len(opened) == 3 and context.reservations == 1


def pending_html(*, draft=None, delete_id="12345", total=1):
    if draft is None:
        return '<form id="frmPeticaoInicial"><div id="divInfraAreaTabela"></div></form>'
    return f"""
        <form id="frmPeticaoInicial"><input type="hidden" name="hdnInfraItemId" id="hdnInfraItemId">
          <table class="infraTable"><caption>Iniciais ({total} registros)</caption><tr><th>Ações</th></tr>
            <tr class="infraTrClara"><td>
              <a href="controlador.php?acao={LOAD}&amp;id_peticao_pendente={draft}">Carregar</a>
              <a onclick="acaoDesativar('{delete_id}','Petição Inicial')">Excluir</a>
            </td></tr>
          </table>
        </form>
        <script>
          document.getElementById('frmPeticaoInicial').action='controlador.php?acao={DELETE}&acao_origem={LIST}';
        </script>
    """


class Transport:
    def __init__(self, *pages):
        self.pages = deque(pages)
        self.calls = []

    def request(self, method, url, **options):
        self.calls.append((method, parse_qs(urlsplit(url).query)["acao"][0], options.get("data")))
        status, html = self.pages.popleft()
        response = Response()
        response.status_code = status
        response.content = html.encode("latin-1")
        return response


def connect(http):
    panel = f'<a href="controlador.php?acao={LIST}">Pendentes</a>'
    return DraftSession(profile_for(PORTAL), http, panel, BASE)


def test_delete_posts_only_the_linked_row_and_confirms_absence():
    http = Transport((200, pending_html(draft="12345")), (302, ""), (200, pending_html()))
    connect(http).delete("12345")
    assert [(method, action) for method, action, _ in http.calls] == [
        ("GET", LIST),
        ("POST", DELETE),
        ("GET", LIST),
    ]
    assert parse_qs(http.calls[1][2]) == {"acao": [DELETE], "hdnInfraItemId": ["12345"]}


@pytest.mark.parametrize(
    ("html", "error"),
    [
        (pending_html(draft="12345", delete_id="22222"), FilingNeedsHuman),
        (pending_html(draft="12345", total=2), PortalUnavailable),
    ],
)
def test_delete_refuses_mismatched_or_partial_listing(html, error):
    http = Transport((200, html))
    with pytest.raises(error):
        connect(http).delete("12345")
    assert http.calls == [("GET", LIST, None)]


def test_read_only_pending_pager_posts_only_the_page_to_the_list():
    def paged(draft, page, action=LIST):
        return pending_html(draft=draft, total=2).replace(
            '<form id="frmPeticaoInicial">',
            f'<form id="frmPeticaoInicial" action="controlador.php?acao={action}">'
            f'<input name="hdnInfraPaginaAtual" value="{page}">'
            '<select id="selInfraPaginacaoSuperior"><option value="0">1</option><option value="1">2</option></select>',
        )

    http = Transport((200, paged("11", 0)), (200, paged("22", 1)))
    panel = f'<a href="controlador.php?acao={LIST}">Pendentes</a>'
    session = DraftSession(profile_for(PORTAL), http, panel, BASE, read_only=True)
    rows, complete = session.pending_sample(None)
    assert complete and len(rows) == 2
    assert http.calls == [("GET", LIST, None), ("POST", LIST, "hdnInfraPaginaAtual=1")]

    http = Transport((200, paged("11", 0, action=DELETE)))
    session = DraftSession(profile_for(PORTAL), http, panel, BASE, read_only=True)
    with pytest.raises(PortalUnavailable, match="paginador"):
        session.pending_sample(None)
    assert http.calls == [("GET", LIST, None)]


@pytest.fixture
def sc_request(request_and_files):
    from jurisync.core.filing.models import thaw_json

    spec, files = request_and_files
    request = thaw_json(spec.request)
    request["portal"] = "tjsc-1g"
    request["processo"].update(
        jurisdicao="Florianópolis",
        competencia="Fazenda Pública",
        classe="PROCEDIMENTO COMUM CÍVEL",
        assuntos=[
            {
                "codigo": "010306",
                "nome": "Inquérito / Processo / Recurso Administrativo",
                "busca": "processo administrativo",
            }
        ],
    )
    request["partes"][1]["nome"] = "ESTADO DE SANTA CATARINA"
    request["documentos"][0]["descricao"] = "Inicial de teste"
    return request, spec, files


def sc_spec(request, spec):
    return FilingRequestSnapshot(
        tenant=spec.tenant, user=spec.user, court="TJSC", request=request, artifacts=spec.artifacts
    )


@pytest.mark.parametrize("change", ["classe", "jurisdicao", "competencia", "rito", "sigilo", "assunto", "entidade"])
def test_tjsc_limits_before_login(sc_request, change):
    from jurisync.core.errors import InputError

    request, spec, files = sc_request
    adapter = EprocFilingAdapter("tjsc-1g", lambda _: pytest.fail("login"), files)
    assert adapter.phases(sc_spec(request, spec)) == PHASES
    if change == "assunto":
        request["processo"]["assuntos"][0]["codigo"] = "0000"
    elif change == "entidade":
        request["partes"][1]["nome"] = "Outra Entidade"
    else:
        request["processo"][change] = "Outra opção"
    with pytest.raises(InputError):
        adapter.phases(sc_spec(request, spec))


def test_tjsc_party_contact_column_is_installation_specific():
    import json

    from bs4 import BeautifulSoup

    from jurisync.connectors.eproc.filing.client import _party_row, party_columns

    profile = profile_for("tjsc-1g")
    columns = party_columns(profile)
    assert len(columns) == 24 and columns[-1] == "coluna_adicionar_endereco_contato"
    form = BeautifulSoup(
        f"""<form><input id="hdnArrAtributosTabelaPartesPeticialInicialKeys" value='{json.dumps(columns)}'>
      <input id="hdnPoloParte" value="A"><input id="hdnCodTipoParte" value="1">
      <input id="hdnDesTipoParte" value="Autor"></form>""",
        "html.parser",
    ).form
    row = _party_row(profile, form, "PF", "7", "Nome Fictício", "12345678909", "N")
    assert len(row.split("±")) == 24 and row.endswith("±null")
    with pytest.raises(PortalUnavailable):
        _party_row(profile_for(PORTAL), form, "PF", "7", "Nome Fictício", "12345678909", "N")


@pytest.mark.parametrize("matches", [0, 1, 2])
def test_tjsc_selects_exact_residual_competence(sc_request, monkeypatch, matches):
    from unittest.mock import Mock

    from bs4 import BeautifulSoup

    from jurisync.connectors.eproc.filing.client import Page
    from jurisync.connectors.eproc.filing.plan import plan_for
    from jurisync.core.errors import InputError

    request, spec, _ = sc_request
    profile = profile_for("tjsc-1g")
    plan = plan_for(sc_spec(request, spec), profile)
    t = DraftSession(profile, Mock(), "", "")
    t.page = Page(
        "https://example.invalid/?acao=" + profile.subjects,
        BeautifulSoup(
            '<form id="frmProcessoCadastro"><input name="sbmProcessoEtapa2" value="Avançar"><input id="hdnCodCompetencia" name="selCodCompetencia"></form>',
            "html.parser",
        ),
    )
    info = {
        "sinLancavel": "S",
        "podeSerPrincipal": "S",
        "tipoAssunto": "P",
        "sinExibeMedicamentos": "N",
        "idAssunto": "37",
        "txtAssunto": plan.subject_name,
    }
    choices = [{"descricao": "Execuções", "id": "1"}] + [
        {"descricao": profile.subject_area, "id": str(i + 2)} for i in range(matches)
    ]
    monkeypatch.setattr(t, "_ajax", Mock(side_effect=[info, choices]))
    post = Mock()
    monkeypatch.setattr(t, "_post", post)
    if matches == 1:
        t.subjects(plan)
        assert post.call_args.args[3]["selCodCompetencia"] == "2"
    else:
        with pytest.raises((InputError, FilingNeedsHuman)):
            t.subjects(plan)
        post.assert_not_called()


@pytest.mark.parametrize(
    "state", ["edited", "same_session", "still_present", "removed", "already_absent", "reappeared"]
)
def test_tjsc_confirms_deletion_independently(sc_request, monkeypatch, state):
    from contextlib import nullcontext
    from unittest.mock import Mock

    request, spec, files = sc_request
    adapter = EprocFilingAdapter("tjsc-1g", Mock(), files)
    first, second = Mock(), Mock()
    first.session_identity.return_value = "one"
    second.session_identity.return_value = "one" if state == "same_session" else "two"
    first._pending.return_value = (None, {} if state in ("already_absent", "reappeared") else {"7": object()})
    second._pending.return_value = (None, {"7": object()} if state in ("still_present", "reappeared") else {})
    if state == "edited":
        first.verify.side_effect = FilingNeedsHuman("alterada")
    monkeypatch.setattr(adapter, "_session", Mock(side_effect=[nullcontext(first), nullcontext(second)]))
    if state == "already_absent":
        adapter.delete_remote_draft(sc_spec(request, spec), "7")
        first.delete.assert_not_called()
        second._pending.assert_called_once()
    elif state == "removed":
        adapter.delete_remote_draft(sc_spec(request, spec), "7")
        first.delete.assert_called_once_with("7")
        second._pending.assert_called_once()
    else:
        with pytest.raises(FilingNeedsHuman):
            adapter.delete_remote_draft(sc_spec(request, spec), "7")
        if state in ("edited", "reappeared"):
            first.delete.assert_not_called()


def test_tjsc_uses_class_from_the_selected_area(sc_request):
    from unittest.mock import Mock

    from bs4 import BeautifulSoup

    from jurisync import portals
    from jurisync.connectors.eproc.filing.client import Page
    from jurisync.connectors.eproc.filing.plan import plan_for

    request, spec, _ = sc_request
    profile = profile_for("tjsc-1g")
    plan = plan_for(sc_spec(request, spec), profile)
    form = """<form id="frmProcessoCadastro">
    <select id="selLocalidadeJudicial"><option value="20">Florianópolis</option></select>
    <select id="selRitoProcesso"><option value="2">RITO ORDINÁRIO (COMUM)</option></select>
    <select id="selIdSigilo"><option value="0">Sem Sigilo (Nível 0)</option></select>
    <input id="hdnSinClasseInternaExterna" value="">
    <input id="hdnLinkAjaxBuscarGruposCompetenciaPorRito" value="controlador_ajax.php?acao_ajax=buscar_grupos_competencia_por_rito">
    <input id="hdnLinkAjaxClasseJudicial" value="controlador_ajax.php?acao_ajax=montar_select_classe_judicial">
    </form>"""
    page = Page(portals.eproc(profile.portal).base_url, BeautifulSoup(form, "html.parser"))
    group, classes = Response(), Response()
    group.status_code = classes.status_code = 200
    group.content = '[{"id":7,"descricao":"Fazenda Pública"}]'.encode()
    classes.content = '<select><option value="12">PROCEDIMENTO COMUM CÍVEL</option></select>'.encode("latin-1")
    http = Mock()
    http.request.side_effect = [group, classes]
    session = DraftSession(profile, http, "", "")
    values = session.classification_values(page, plan.classification)
    assert values["selIdClasseJudicial"] == "12"
    assert http.request.call_args_list[1].kwargs["data"]["numIdGrupoCompetencia"] == "7"
    page.soup.select("#hdnLinkAjaxClasseJudicial")[0]["value"] = "controlador_ajax.php?acao_ajax=distribuir"
    http.request.side_effect = [group]
    with pytest.raises(PortalUnavailable):
        session.classification_values(page, plan.classification)
    assert http.request.call_count == 3


@pytest.mark.parametrize("key", ["trf4-1g-pr", "trf4-1g-sc"])
def test_federal_jef_before_login(request_and_files, key):
    from jurisync.connectors.eproc.filing.profile import URBAN_RETIREMENT
    from jurisync.core.errors import InputError
    from jurisync.core.filing.models import thaw_json

    spec, files = request_and_files
    profile = profile_for(key)
    request = thaw_json(spec.request)
    request["portal"] = key
    request["processo"].update(
        jurisdicao=profile.federal_location,
        rito="JUIZADO ESPECIAL FEDERAL",
        competencia="Previdenciária",
        classe=profile.federal_class,
        assuntos=[{"codigo": URBAN_RETIREMENT[0], "nome": URBAN_RETIREMENT[1], "busca": "Aposentadoria por idade"}],
    )
    request["partes"][1]["nome"] = profile.federal_entity
    adapter = EprocFilingAdapter(key, lambda _: pytest.fail("login"), files)

    def phases():
        return adapter.phases(
            FilingRequestSnapshot(
                tenant=spec.tenant, user=spec.user, court="TRF4", request=request, artifacts=spec.artifacts
            )
        )

    assert phases() == PHASES
    for field, key_name, value in [
        (request["processo"], "classe", "PROCEDIMENTO COMUM"),
        (request["partes"][1], "nome", "OUTRA ENTIDADE"),
        (request["documentos"][0], "sigilo", "Segredo de Justiça (Nível 1)"),
        (request["processo"]["assuntos"][0], "nome", "Outra classe"),
    ]:
        old = field[key_name]
        field[key_name] = value
        with pytest.raises(InputError):
            phases()
        field[key_name] = old


def test_existing_document_blocks_even_when_counter_is_zero(monkeypatch):
    from types import SimpleNamespace

    from bs4 import BeautifulSoup

    session = DraftSession(profile_for("trf4-1g-rs"), None, "", "")
    page = SimpleNamespace(
        soup=BeautifulSoup(
            '<form id="frmProcessoCadastro"><input id="hdnNumDocumentos" value="0"><input name="hdnDoc" value="17"></form>',
            "html.parser",
        )
    )
    monkeypatch.setattr(session, "_current", lambda _: page)
    with pytest.raises(FilingNeedsHuman, match="já contém anexos"):
        session.documents(((None, "teste.pdf", b"%PDF-test"),))
