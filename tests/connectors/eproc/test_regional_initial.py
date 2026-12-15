import json
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from curl_cffi.requests import Response

from jurisync import portals
from jurisync.connectors.eproc.filing.adapter import EprocFilingAdapter
from jurisync.connectors.eproc.filing.catalog import catalog_of
from jurisync.connectors.eproc.filing.client import DraftSession, Page
from jurisync.connectors.eproc.filing.profile import profile_for
from jurisync.core.errors import InputError, NotSupported, PortalUnavailable

FIRST = ("trf4-1g-sc", "trf4-1g-rs", "trf6-1g")
SECOND = ("trf4-2g", "trf6-2g")


@pytest.mark.parametrize("key", FIRST + SECOND)
def test_survey_profiles_require_independent_validation(key):
    catalog = catalog_of(key)
    fields = {f.id for f in catalog.fields}
    assert ("processo.rito" in fields) == (key in FIRST)
    assert ("rito" in dict(profile_for(key).classification)) == (key in FIRST)
    assert all(set(f.depends_on) <= fields for f in catalog.fields)
    if key == "trf4-1g-sc":
        assert EprocFilingAdapter(key, Mock(), Mock()).profile.portal == key
    else:
        with pytest.raises(NotSupported):
            EprocFilingAdapter(key, Mock(), Mock())


def choice_form(key):
    html = """<form id="frmProcessoCadastro">
    <select id="selLocalidadeJudicial"><option value="20">Localidade</option></select>
    <select id="selRitoProcesso"><option value="1">Juizado</option></select>
    <select id="selIdSigilo"><option value="0">Sem sigilo</option></select>
    <select id="selIdClasseJudicial"><option value="99">Inicial</option></select>
    <input id="hdnSinClasseInternaExterna" value="">
    <input id="hdnLinkAjaxBuscarGruposCompetenciaPorRito" value="controlador_ajax.php?acao_ajax=buscar_grupos_competencia_por_rito">
    <input id="hdnLinkAjaxClasseJudicial" value="controlador_ajax.php?acao_ajax=montar_select_classe_judicial">
    </form>"""
    return Page(portals.eproc(key).base_url, BeautifulSoup(html, "html.parser"))


LABELS = {
    "jurisdicao": "Localidade",
    "rito": "Juizado",
    "competencia": "Previdenciária",
    "sigilo": "Sem sigilo",
    "classe": "Inicial",
}


def response(content):
    result = Response()
    result.status_code = 200
    result.content = content
    return result


@pytest.mark.parametrize("key", FIRST)
def test_local_class_wins_over_initial_select(key):
    area = response(json.dumps([{"id": 3, "descricao": "Previdenciária"}]).encode())
    classes = response(b'<select><option value="32">Inicial</option></select>')
    http = Mock()
    http.request.side_effect = [area, classes, area, response(b"<select></select>")]
    session = DraftSession(profile_for(key), http, "", "", read_only=True)
    page = choice_form(key)
    fields = session.classification_values(page, LABELS)
    assert fields["selIdClasseJudicial"] == "32"
    assert fields["selIdGrupoCompetencia"] == "3"
    assert http.request.call_args_list[0].kwargs["data"] == {"codigo_localidade": "20", "codigo_rito": "1"}
    assert http.request.call_args_list[1].kwargs["data"]["numIdGrupoCompetencia"] == "3"
    with pytest.raises(InputError):
        session.classification_values(page, LABELS)


def test_invalid_lookup_never_posts():
    page = choice_form(FIRST[0])
    page.soup.select("#hdnLinkAjaxBuscarGruposCompetenciaPorRito")[0]["value"] = (
        "controlador_ajax.php?acao_ajax=distribuir"
    )
    http = Mock()
    session = DraftSession(profile_for(FIRST[0]), http, "", "", read_only=True)
    with pytest.raises(PortalUnavailable):
        session.classification_values(page, LABELS)
    http.request.assert_not_called()
