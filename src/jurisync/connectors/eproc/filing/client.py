"""HTTP do assistente de iniciais. A lista de leitura do conector tem sua própria guarda."""

import json
import re
from ast import literal_eval
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from curl_cffi import CurlMime
from curl_cffi.requests import Response, Session
from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.connectors.eproc import client, listas, parsers
from jurisync.connectors.eproc.filing.plan import Document, DraftPlan
from jurisync.connectors.eproc.filing.profile import FilingProfile
from jurisync.core.errors import InputError, PortalUnavailable
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.filing.request import folded
from jurisync.core.http import IMPERSONATE, TIMEOUT, log_request, require_url
from jurisync.core.session_pool import SessionExpired


def _action(url: str) -> str:
    params = parse_qs(urlsplit(url).query, keep_blank_values=True)
    action = params.get("acao", ())
    return action[0] if len(action) == 1 else ""


def _node(parent: BeautifulSoup | Tag, selector: str) -> Tag:
    node = parent.select_one(selector)
    if node is None:
        raise PortalUnavailable("O Eproc não apresentou o controle esperado do assistente de iniciais.")
    return node


def _value(parent: BeautifulSoup | Tag, selector: str) -> str:
    return str(_node(parent, selector).get("value", ""))


def _choice(parent: Tag, control: str, label: str) -> str:
    options = _node(parent, f"select#{control}").select("option[value]:not([disabled])")
    values = [str(option["value"]) for option in options if folded(option.get_text(" ", strip=True)) == folded(label)]
    if len(values) != 1 or not values[0]:
        raise InputError("Uma das opções do pedido não está disponível no formulário do Eproc.")
    return values[0]


def _query(url: str, name: str) -> str:
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get(name, ())
    return values[0] if len(values) == 1 else ""


def _script_url(page: "Page", action: str, *, ajax: bool = False, **params: str) -> str:
    route, key = ("controlador_ajax.php", "acao_ajax") if ajax else ("controlador.php", "acao")
    pattern = rf"""['"]({re.escape(route)}\?{key}={re.escape(action)}(?:&[^'"\r\n]*)?)['"]"""
    urls = {
        urljoin(page.url, match)
        for script in page.soup.find_all("script")
        for match in re.findall(pattern, script.get_text())
        if all(_query(match, key) == value for key, value in params.items())
    }
    if len(urls) != 1:
        raise PortalUnavailable("O Eproc não apresentou um endereço único para a etapa de iniciais.")
    return urls.pop()


_PARTY_COLUMNS = (
    "id_pessoa",
    "tipo_pessoa",
    "nome_pessoa",
    "cpf_cnpj",
    "polo_parte",
    "cod_tipo_parte",
    "des_tipo_parte",
    "sin_principal",
    "coluna_representacao",
    "id_representacao",
    "tipo_representacao",
    "des_representacao",
    "inf_extra",
    "sin_gera_combo_tipo_parte",
    "sin_parte_processo_originario",
    "coluna_justica_gratuita",
    "id_justica_gratuita",
    "sin_isento_custas",
    "sin_representante_atua_como_parte",
    "tipo_identificacao",
    "sin_procurador_dpu",
    "sin_procurador_entidade_representa_outras_partes",
    "cnpj_entidade_representa_outras_partes",
)


def party_columns(profile: FilingProfile) -> tuple[str, ...]:
    return (*_PARTY_COLUMNS, "coluna_adicionar_endereco_contato") if profile.contact_column else _PARTY_COLUMNS


def _party_row(profile: FilingProfile, form: Tag, kind: str, ident: str, name: str, cpf: str, exemption: str) -> str:
    columns = _value(form, "#hdnArrAtributosTabelaPartesPeticialInicialKeys")
    if json.loads(columns) != list(party_columns(profile)) or set(name) & {"±", "¥"} or not ident.isdigit():
        raise PortalUnavailable("O Eproc apresentou um formato desconhecido para a grade de partes.")
    return "±".join(
        (
            ident,
            kind,
            name,
            cpf,
            _value(form, "#hdnPoloParte"),
            _value(form, "#hdnCodTipoParte"),
            _value(form, "#hdnDesTipoParte"),
            "Sim",
            "tipoRepresentacao",
            "null",
            "null",
            "null",
            "extra" if kind == "PF" else "null",
            "null",
            "null",
            "tipoJustica",
            "3",
            exemption,
            "null",
            "null",
            "null",
            "null",
            "null",
            *(("null",) if profile.contact_column else ()),
        )
    )


def _persisted_party(page: "Page", form: Tag) -> str:
    # O HTML pode trazer a grade no script que inicializa o campo, ainda vazio no formulário.
    value = _value(form, "#hdnPartes")
    if value:
        return value
    pattern = r"""document\.getElementById\('hdnPartes'\)\.value\s*=\s*('(?:\\.|[^'\\])+');"""
    literals = {
        match
        for script in page.soup.find_all("script")
        for match in re.findall(pattern, script.get_text())
        if "±" in match
    }
    if len(literals) != 1:
        raise FilingNeedsHuman("O Eproc não apresentou uma única grade de partes da inicial pendente.")
    try:
        return str(literal_eval(literals.pop()))
    except (SyntaxError, ValueError):
        raise PortalUnavailable("O Eproc retornou a grade de partes em formato inesperado.") from None


@dataclass(frozen=True)
class Page:
    url: str
    soup: BeautifulSoup


@dataclass(frozen=True)
class Pending:
    link: str
    row: Tag


def upload_pdf(
    session: Session,
    portal: str,
    upload_path: str,
    page: Page,
    sequence: int,
    name: str,
    pdf: bytes,
    *,
    number: str = "",
) -> str:
    pattern = r"""incrementNome:\s*'([0-9]+)'"""
    increments = {i for script in page.soup.find_all("script") for i in re.findall(pattern, script.get_text())}
    if len(increments) != 1:
        raise PortalUnavailable("O Eproc não apresentou a configuração esperada do upload.")
    root: str = portals.eproc(portal).root
    url = require_url(
        urljoin(page.url, upload_path),
        hosts={portals.eproc(portal).host},
        path=root + upload_path,
        label="upload Eproc",
    )
    if urlsplit(url).query:
        raise PortalUnavailable("O Eproc apresentou um endereço inesperado para o upload.")
    try:
        response = session.post(
            url,
            params={
                "label": "&nbsp;Escolher arquivo",
                "listarCompletos": "nao",
                "campo": str(sequence),
                "incrementNome": increments.pop(),
                "navegador": "Netscape",
                "numProcesso": number,
                "qqfile": name,
            },
            data=pdf,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Requested-With": "XMLHttpRequest",
                "X-File-Name": quote(name),
            },
            allow_redirects=False,
            impersonate=IMPERSONATE,
            timeout=TIMEOUT,
        )
    except RequestException:
        raise PortalUnavailable("O upload de PDF no Eproc foi interrompido.") from None
    log_request("POST", url, response.status_code)
    saved = DraftSession._json(response)
    filename = saved.get("nome") if isinstance(saved, dict) and saved.get("success") is True else None
    if not isinstance(filename, str) or not re.fullmatch(r"[^/\\\x00-\x1f]+\.pdf", filename, re.I):
        raise FilingNeedsHuman("O Eproc não confirmou o armazenamento temporário do PDF.")
    return filename


class DraftSession:
    def __init__(
        self, profile: FilingProfile, session: Session, panel_html: str, panel_url: str, *, read_only: bool = False
    ) -> None:
        self.profile = profile
        self.session = session
        self.panel_url = panel_url
        self.host: str = portals.eproc(profile.portal).host
        self.panel = BeautifulSoup(panel_html, "html.parser")
        self.read_only = read_only
        self.page: Page | None = None
        self._staged: tuple[str, ...] = ()

    def session_identity(self) -> str:
        cookies = {
            cookie.value
            for cookie in self.session.cookies.jar
            if cookie.name == "PHPSESSID" and cookie.domain.lstrip(".") == self.host and cookie.value
        }
        if len(cookies) != 1:
            raise SessionExpired("O Eproc não abriu uma sessão identificável.")
        return next(iter(cookies))

    def _request(
        self,
        method: str,
        url: str,
        action: str,
        data: dict[str, str] | list[tuple[str, str]] | None = None,
        *,
        ajax: bool = False,
        multipart: CurlMime | None = None,
        encoding: str = "latin-1",
    ) -> Response:
        paging = (
            method == "POST"
            and action == self.profile.pending
            and isinstance(data, dict)
            and set(data) == {"hdnInfraPaginaAtual"}
            and data["hdnInfraPaginaAtual"].isdigit()
            and not ajax
            and multipart is None
        )
        if (
            self.read_only
            and not paging
            and (
                method != "GET"
                or action
                not in {
                    self.profile.pending,
                    self.profile.reopen,
                    self.profile.entry,
                    self.profile.subjects,
                    self.profile.authors,
                    self.profile.defendants,
                    self.profile.documents,
                }
                or data is not None
                or multipart is not None
            )
        ):
            raise ValueError("A leitura no Eproc só aceita GET de consulta e o POST do paginador de iniciais.")
        try:
            return client.send(
                self.session,
                method,
                url,
                portal=self.profile.portal,
                actions={action},
                ajax=ajax,
                data=urlencode(data, encoding=encoding) if data is not None else None,
                headers={"Content-Type": "application/x-www-form-urlencoded"} if data is not None else None,
                multipart=multipart,
            )
        except (RuntimeError, UnicodeError):
            raise PortalUnavailable("O Eproc não aceitou a requisição do assistente de iniciais.") from None

    def _read_page(self, response: Response, url: str) -> Page:
        body: str = client._decode(response)
        if client.classify_body(body) == "session_expired":
            raise SessionExpired("A sessão do Eproc expirou.")
        if response.status_code != 200:
            raise PortalUnavailable("O Eproc não apresentou a página esperada de iniciais.")
        soup = BeautifulSoup(body, "html.parser")
        if soup.select_one("#divInfraExcecao"):
            raise FilingNeedsHuman("O Eproc interrompeu o assistente. Confira os dados da inicial no portal.")
        return Page(url, soup)

    def _get(self, url: str, action: str) -> Page:
        return self._read_page(self._request("GET", url, action), url)

    def _post(
        self, page: Page, form: Tag, action: str, values: dict[str, str], *, following: str | None = None
    ) -> Page:
        url = urljoin(page.url, str(form.get("action", "")))
        fields: list[tuple[str, str]] = parsers.form_fields(form)
        response = self._request(
            "POST", url, action, [(k, v) for k, v in fields if k not in values] + list(values.items())
        )
        if following and response.status_code in (302, 303) and (location := response.headers.get("Location")):
            return self._get(urljoin(url, location), following)
        return self._read_page(response, url)

    def _ajax(self, page: Page, control: str, action: str, values: dict[str, str]) -> object:
        url = urljoin(page.url, _value(page.soup, f"#{control}"))
        response = self._request("POST", url, action, values, ajax=True)
        if response.status_code != 200:
            raise PortalUnavailable("O Eproc não retornou a consulta do assistente de iniciais.")
        try:
            return json.loads(response.content)
        except ValueError:
            raise PortalUnavailable("O Eproc não retornou uma consulta válida do assistente.") from None

    def _menu(self, action: str) -> str:
        urls = {
            urljoin(self.panel_url, str(anchor["href"]))
            for anchor in self.panel.select("a[href]")
            if _action(str(anchor["href"])) == action
        }
        if len(urls) != 1:
            raise PortalUnavailable("O painel do Eproc não apresentou um único link para a operação.")
        return urls.pop()

    def _current(self, expected: str) -> Page:
        if self.page is None or _action(self.page.url) != expected:
            raise PortalUnavailable("O Eproc não abriu a etapa esperada do assistente.")
        return self.page

    def _dependent_classes(self, page: Page, values: dict[str, str], area: str) -> tuple[str, Tag]:
        """Resolve the two dependent selectors without advancing the wizard."""

        def lookup(control: str, action: str, fields: dict[str, str]) -> Response:
            url = urljoin(page.url, _value(page.soup, "#" + control))
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("acao_ajax") != [action] or any(len(v) != 1 for v in query.values()):
                raise PortalUnavailable("O Eproc não confirmou a consulta de opções de autuação.")
            response = client.send(
                self.session, "POST", url, portal=self.profile.portal, actions={action}, ajax=True, data=fields
            )
            if response.status_code != 200:
                raise PortalUnavailable("O Eproc não retornou as opções de autuação.")
            return response

        location = values["selLocalidadeJudicial"]
        rite = values["selRitoProcesso"]
        response = lookup(
            "hdnLinkAjaxBuscarGruposCompetenciaPorRito",
            "buscar_grupos_competencia_por_rito",
            {"codigo_rito": rite, "codigo_localidade": location},
        )
        groups = self._json(response)
        if not isinstance(groups, list):
            raise PortalUnavailable("O Eproc não apresentou as áreas do rito.")
        matches = [
            str(row.get("id", ""))
            for row in groups
            if isinstance(row, dict) and folded(str(row.get("descricao", ""))) == folded(area)
        ]
        if len(matches) != 1 or not matches[0].isdigit():
            raise InputError("Escolha uma área disponível para a localidade e o rito.")
        result = lookup(
            "hdnLinkAjaxClasseJudicial",
            "montar_select_classe_judicial",
            {
                "strSinClasseInternaExterna": _value(page.soup, "#hdnSinClasseInternaExterna") or "null",
                "strSinPf": "false",
                "numIdLocalidadeJudicial": location,
                "codRito": rite,
                "numIdGrupoCompetencia": matches[0],
            },
        )
        selectors = BeautifulSoup(client._decode(result), "html.parser").select("select")
        if len(selectors) != 1:
            raise PortalUnavailable("O Eproc não apresentou uma única lista de classes.")
        return matches[0], selectors[0]

    def classification_values(self, page: Page, labels: dict[str, str]) -> dict[str, str]:
        form = _node(page.soup, self.profile.process_form)
        if not self.profile.dependent_classes and not (
            self.profile.portal == "trf4-1g-pr" and folded(labels.get("rito", "")) == "juizado especial federal"
        ):
            return {field: _choice(form, field, labels[key]) for key, field in self.profile.classification}
        values = {
            field: _choice(form, field, labels[key])
            for key, field in self.profile.classification
            if key not in ("competencia", "classe")
        }
        group, selector = self._dependent_classes(page, values, labels["competencia"])
        ids = [
            str(option["value"])
            for option in selector.select("option[value]:not([disabled])")
            if folded(option.get_text(" ", strip=True)) == folded(labels["classe"])
        ]
        if len(ids) != 1 or not ids[0].isdigit():
            raise InputError("A classe não está disponível para a localidade, o rito e a área escolhidos.")
        return {**values, "selIdGrupoCompetencia": group, "selIdClasseJudicial": ids[0]}

    def classification(self, plan: DraftPlan) -> None:
        p = self.profile
        page = self._get(self._menu(p.entry), p.entry)
        form = _node(page.soup, p.process_form)
        values = self.classification_values(page, plan.classification)
        values["txtValorCausa"] = plan.amount
        values[p.submit_classification] = _value(form, f'[name="{p.submit_classification}"]')
        self.page = self._post(page, form, p.entry, values, following=p.subjects)

    def subjects(self, plan: DraftPlan) -> None:
        p = self.profile
        page = self._current(p.subjects)
        subject = self._ajax(page, "hdnLinkAjaxMaisInfoAssunto", p.subject_info, {"codAssunto": plan.subject})
        if not isinstance(subject, dict) or (
            subject.get("sinLancavel"),
            subject.get("podeSerPrincipal"),
            subject.get("tipoAssunto"),
            subject.get("sinExibeMedicamentos"),
        ) != ("S", "S", "P", "N"):
            raise InputError("O Eproc não aceita o assunto principal neste contexto de autuação.")
        ident, label = str(subject.get("idAssunto", "")), subject.get("txtAssunto")
        if not ident.isdigit() or not isinstance(label, str) or set(label) & {"±", "¥"}:
            raise PortalUnavailable("O Eproc retornou um assunto em formato inesperado.")
        label_norm, expected_name = folded(label), folded(plan.subject_name)
        if label_norm != expected_name and not label_norm.startswith(expected_name + ","):
            raise InputError("O nome do assunto não corresponde ao código que o Eproc apresentou.")
        areas = self._ajax(page, "hdnLinkAjaxBuscarCompetenciasAssunto", p.subject_areas, {"idAssuntoPrincipal": ident})
        selected = {}
        area = p.subject_area
        if p.portal == "trf4-1g-pr" and p.federal_request(plan.subject):
            area = "JEF Previdenciária"
        if area:
            if not isinstance(areas, list) or _node(page.soup, "#hdnCodCompetencia").get("name") != "selCodCompetencia":
                raise FilingNeedsHuman("O Eproc não confirmou o seletor de competência.")
            matches = [
                str(item.get("id", "")) for item in areas if isinstance(item, dict) and item.get("descricao") == area
            ]
            if len(matches) != 1 or not matches[0].isdigit():
                raise FilingNeedsHuman("A competência validada não está disponível de forma inequívoca.")
            selected["selCodCompetencia"] = matches[0]
        elif (
            not isinstance(areas, list)
            or len(areas) != 1
            or not isinstance(areas[0], dict)
            or folded(str(areas[0].get("descricao", ""))) != folded(plan.classification["competencia"])
        ):
            raise InputError("A competência do assunto principal exige seleção no Eproc.")
        form = _node(page.soup, p.process_form)
        values = {
            **selected,
            p.submit_subjects: _value(form, f'[name="{p.submit_subjects}"]'),
            "hdnListaAssuntos": "±".join(
                (ident, "Sim", f"{plan.subject} - {label}", "PROCEDIMENTO", "", plan.subject, "", "null")
            ),
            "hdnIdAssuntoPrincipal": ident,
            "hdnStrIdsAssuntos": ident,
        }
        self.page = self._post(page, form, p.subjects, values, following=p.authors)

    def _advance_party(self, page: Page, row: str, action: str, following: str, **controls: str) -> Page:
        form = _node(page.soup, self.profile.parties_form)
        if (
            _value(form, "#hdnPartes")
            or form.select_one('input[id^="hdnProcuradorParte"][value=""]')
            or form.select_one("#btnProxima[data-acao-validar-enderecos]")
        ):
            raise FilingNeedsHuman("A etapa de partes exige conferência antes de avançar.")
        party = row.split("±")
        counts = [entry.split("±") for entry in _value(form, "#hdnContador").split("¥")]
        matches = [entry for entry in counts if len(entry) == 6 and entry[0] == party[5] and entry[2] == party[4]]
        if len(matches) != 1:
            raise PortalUnavailable("O Eproc apresentou um contador de partes em formato inesperado.")
        matches[0][3:] = ["1", "1", "1" if party[1] == "ENT" else "0"]
        return self._post(
            page,
            form,
            action,
            {
                "hdnPartes": row,
                "hdnPartePrincipal": "N",
                "hdnPartesFlag": "S",
                "hdnInfraPaginaAtual": "0",
                "hdnContador": "¥".join("±".join(entry) for entry in counts),
                "acao_retorno": following,
                **controls,
            },
            following=following,
        )

    def parties(self, plan: DraftPlan) -> None:
        p = self.profile
        page = self._current(p.authors)
        form = _node(page.soup, p.parties_form)
        searched = self._post(page, form, p.authors, {"selTipoPessoa": "PF", "txtCpfCnpj": plan.author_cpf})
        form = _node(searched.soup, p.parties_form)
        found: list[tuple[str, str, str]] = []
        for result in form.select("#tblResultadosBusca tr[id]"):
            cells = result.find_all("td", recursive=False)
            button = result.select_one("button[id^=btnIncluir_]")
            if len(cells) < 3 or button is None:
                continue
            match = re.search(r"incluirParte\(\s*'PF',\s*'([0-9]+)',\s*'[0-9]+'", str(button.get("onclick", "")))
            cpf = cells[1].get_text(" ", strip=True)
            name = cells[2].get_text(" ", strip=True)
            if match and re.sub(r"\D", "", cpf) == plan.author_cpf and folded(name) == folded(plan.author_name):
                found.append((match[1], name, cpf))
        if len(found) != 1:
            raise FilingNeedsHuman("O Eproc precisa encontrar um único autor cadastrado com o nome e CPF do pedido.")
        ident, name, cpf = found[0]
        author = _party_row(p, form, "PF", ident, name, cpf, "N")
        page = self._advance_party(searched, author, p.authors, p.defendants, selTipoPessoa="PF", txtCpfCnpj="")
        form = _node(page.soup, p.parties_form)
        if ident not in _value(form, "#hdnPessoasExistentes").split(","):
            raise FilingNeedsHuman("O Eproc não confirmou a inclusão do autor principal.")
        entity = _choice(form, "selEntidade", plan.defendant_name)
        exemption = self._ajax(
            page, "hdnStrLinkAjaxEntidadeIsentaCustas", "verifica_se_entidade_eh_isenta_custas", {"numIdPessoa": entity}
        )
        if not isinstance(exemption, dict) or exemption.get("strSinIsentaCustas") not in ("S", "N"):
            raise PortalUnavailable("O Eproc não confirmou os dados da entidade ré.")
        row = _party_row(p, form, "ENT", entity, plan.defendant_name, "", str(exemption["strSinIsentaCustas"]))
        self.page = self._advance_party(
            page,
            row,
            p.defendants,
            p.documents,
            selTipoPessoa="ENT",
            hdnIdEntidade=entity,
            txtEntidade=plan.defendant_name,
        )

    def _upload(self, page: Page, sequence: int, name: str, pdf: bytes) -> str:
        return upload_pdf(self.session, self.profile.portal, self.profile.upload_path, page, sequence, name, pdf)

    @staticmethod
    def _json(response: Response) -> object:
        if response.status_code != 200:
            raise PortalUnavailable("O Eproc não retornou uma resposta válida da etapa de documentos.")
        try:
            return json.loads(response.content)
        except ValueError:
            raise PortalUnavailable("O Eproc não retornou uma resposta válida da etapa de documentos.") from None

    def documents(self, pdfs: tuple[tuple[Document, str, bytes], ...]) -> None:
        p = self.profile
        page = self._current(p.documents)
        form = _node(page.soup, p.process_form)
        if _value(form, "#hdnNumDocumentos") != "0" or form.select_one('input[name="hdnDoc"]') or not pdfs:
            raise FilingNeedsHuman("A etapa de documentos já contém anexos ou o pedido chegou sem PDFs.")
        fields: dict[str, str] = dict(parsers.form_fields(form))
        fields.update(
            acao=p.documents,
            id_form=str(form["id"]),
            bolNaoVincular="",
            frmName=str(form["id"]),
            hdnAcao="",
            hdnAcaoFutura="",
            hdnCountArquivos=str(len(pdfs)),
            hdnArrSeqArquivos=",".join(str(i) for i in range(1, len(pdfs) + 1)),
            hdnArquivosEnviados="".join(f"_{i};" for i in range(1, len(pdfs) + 1)),
        )
        types = dict(p.document_types)
        if p.portal == "tjsc-1g":
            action = "buscar_tipos_docs_possiveis"
            response = self._request("POST", _script_url(page, action, ajax=True), action, {}, ajax=True)
            available = self._json(response)
            if (
                response.status_code != 200
                or not isinstance(available, dict)
                or any(available.get(code) != name for name, code in types.items())
            ):
                raise FilingNeedsHuman("O TJSC não confirmou os tipos de documento da inicial.")
        for i, (document, name, data) in enumerate(pdfs, 1):
            kind = types.get(document.kind.upper())
            if kind is None:
                raise InputError("O tipo de documento não está coberto pelo perfil do Eproc.")
            secrecy = _choice(form, "selIdSigilo_Padrao", document.secrecy)
            fields.update(
                {
                    f"fleArquivo_{i}": self._upload(page, i, name, data),
                    f"txtTipo_{i}": document.kind,
                    f"selTipoArquivo_{i}": kind,
                    f"txtObservacao_{i}": document.description,
                    f"selIdSigilo_{i}": secrecy,
                    f"hided_{i}": "1",
                }
            )
        attached = self._request(
            "POST", _script_url(page, p.attach, ajax=True), p.attach, fields, ajax=True, encoding="utf-8"
        )
        if attached.status_code != 200:
            raise FilingNeedsHuman("O Eproc não aceitou a seleção de documentos da inicial.")
        self.page = self._get(page.url, p.documents)
        self._staged = self._verify_documents(self.page, tuple(doc for doc, _, _ in pdfs))

    @staticmethod
    def _document_ids(page: Page) -> tuple[str, ...]:
        rows = page.soup.select("#tbDocumentosCadastradas input[name=hdnDoc]")
        ids = tuple(str(row.get("value", "")) for row in rows)
        if len(set(ids)) != len(ids) or any(not ident.isdigit() for ident in ids):
            raise PortalUnavailable("O Eproc apresentou anexos sem identificação única.")
        return ids

    def _pending_page(self) -> tuple[Page, list[Tag], bool]:
        p = self.profile
        page = self._get(self._menu(p.pending), p.pending)
        _, rows, pages, total = self._pending_rows(page)
        return page, rows, len(pages) <= 1 and total == len(rows)

    def _pending_rows(self, page: Page) -> tuple[Tag, list[Tag], list[Tag], int]:
        selector = self.profile.pending_form
        form = _node(page.soup, selector)
        parsed = listas.parse_header_table(str(page.soup), selector)
        if parsed is None or parsed["mismatched"]:
            raise PortalUnavailable("O Eproc não apresentou uma lista legível de iniciais pendentes.")
        rows = form.select("table.infraTable tr.infraTrClara, table.infraTable tr.infraTrEscura")
        pager = form.select_one("#selInfraPaginacaoSuperior, #selInfraPaginacaoInferior")
        pages = pager.select("option") if pager is not None else []
        return form, rows, pages, parsed["total"]

    def _pending_links(self, page: Page, rows: list[Tag]) -> dict[str, Pending]:
        p = self.profile
        drafts = {}
        for row in rows:
            links = [str(a["href"]) for a in row.select("a[href]") if _action(str(a["href"])) == p.reopen]
            if len(links) != 1:
                raise PortalUnavailable("O Eproc não identificou uma inicial da lista de pendências.")
            link = urljoin(page.url, links[0])
            ident = _query(link, p.draft_param)
            if not ident.isdigit() or ident in drafts:
                raise PortalUnavailable("O Eproc retornou uma identificação ambígua na lista de pendências.")
            client.require_route(link, {p.reopen}, portal=p.portal)
            drafts[ident] = Pending(link, row)
        return drafts

    def _pending(self) -> tuple[Page, dict[str, Pending]]:
        page, rows, complete = self._pending_page()
        if not complete:
            raise PortalUnavailable("O Eproc não apresentou a lista completa de iniciais pendentes.")
        return page, self._pending_links(page, rows)

    def pending_sample(self, limit: int | None) -> tuple[tuple[Pending, ...], bool]:
        p = self.profile
        page = self._get(self._menu(p.pending), p.pending)
        form, rows, pages, total = self._pending_rows(page)
        drafts = self._pending_links(page, rows)
        for index in range(1, len(pages)):
            if limit is not None and len(drafts) >= limit:
                return tuple(drafts.values())[:limit], False
            url = urljoin(page.url, str(form.get("action", "")))
            if _action(url) != p.pending:
                raise PortalUnavailable("O Eproc não apresentou o paginador da lista de iniciais pendentes.")
            response = self._request("POST", url, p.pending, {"hdnInfraPaginaAtual": str(index)})
            page = self._read_page(response, url)
            form, rows, _, current_total = self._pending_rows(page)
            current = _value(form, 'input[name="hdnInfraPaginaAtual"]')
            found = self._pending_links(page, rows)
            if current != str(index) or current_total != total or not found or drafts.keys() & found.keys():
                raise PortalUnavailable("A página de iniciais pendentes no Eproc divergiu da solicitada.")
            drafts.update(found)
        return tuple(drafts.values())[:limit], len(drafts) == total and (limit is None or len(drafts) <= limit)

    def save(self, plan: DraftPlan, reserve: Callable[[], None]) -> str:
        p = self.profile
        page = self._current(p.documents)
        form = _node(page.soup, p.process_form)
        button = _node(form, "#btnSalvarDistribuicao")
        if (
            folded(button.get_text()) != "salvar para distribuicao futura"
            or button.get("onclick") != "confirmacaoFinalizarProcessoAdvogado();"
            or len(self._staged) != len(plan.documents)
        ):
            raise FilingNeedsHuman("O Eproc não confirmou a operação de salvar para distribuição futura.")
        dialog = self._get(_script_url(page, p.future_dialog, acao_futura="1"), p.future_dialog)
        if _node(dialog.soup, "#sbmConfirmar").get(
            "onclick"
        ) != "confirmaAjuizamento();" or "confirmar a preparacao do ajuizamento do processo?" not in folded(
            dialog.soup.get_text(" ")
        ):
            raise FilingNeedsHuman("A confirmação do Eproc não corresponde à preparação para distribuição futura.")
        validation = self._request(
            "POST",
            _script_url(page, p.future_validation, ajax=True),
            p.future_validation,
            {"acao_futura": "false", "preparando_distrib": "true"},
            ajax=True,
        )
        if validation.status_code != 200 or validation.content.strip():
            raise FilingNeedsHuman("O Eproc apresentou restrições ao salvar esta inicial pendente.")
        _, before = self._pending()

        values: list[tuple[str, str]] = parsers.form_fields(form)
        overrides = {
            "hdnAcao": "finalizarProcesso",
            "hdnAcaoFutura": p.future_flag,
            "frmName": str(form["id"]),
            "hdnNumDocumentos": str(len(self._staged)),
            "hdnArquivosEnviados": "",
            "hdnArquivosSendoEnviados": "",
            "upload_documentos_acao": "",
        }
        if any(name.startswith(("sbmProcessoEtapa4", "btnAssinar", "btnDistribuir")) for name, _ in values):
            raise FilingNeedsHuman("A página de preparação retornou controles de envio inesperados.")
        target = urljoin(page.url, str(form["action"]))
        client.require_route(target, {p.documents}, portal=p.portal)
        mime = CurlMime()
        try:
            for field, value in values:
                if field not in overrides:
                    mime.addpart(field, data=value.encode("latin-1"))
            for field, value in overrides.items():
                mime.addpart(field, data=value.encode("latin-1"))
            reserve()
            response = self._request("POST", target, p.documents, multipart=mime)
        finally:
            mime.close()
        if response.status_code not in (200, 302, 303):
            raise FilingNeedsHuman("O Eproc não confirmou a gravação da inicial. Confira a lista de pendências.")
        _, after = self._pending()
        created = after.keys() - before.keys()
        if len(created) != 1:
            raise FilingNeedsHuman("A inicial gravada não foi identificada com segurança na lista de pendências.")
        ident = created.pop()
        # A lista não retorna o ID no POST de gravação. Os IDs dos PDFs vinculam a nova linha a esta tentativa.
        reopened = self._inspect(after[ident], plan)
        if self._document_ids(reopened) != self._staged:
            raise FilingNeedsHuman("Os anexos não identificam a inicial gravada nesta tentativa.")
        return ident

    def open_pending(self, pending: Pending) -> Page:
        p = self.profile
        response = self._request("GET", pending.link, p.reopen)
        location = response.headers.get("Location")
        if response.status_code not in (302, 303) or not location:
            raise PortalUnavailable("O Eproc não abriu a inicial pendente pelo link da lista.")
        return self._get(urljoin(pending.link, location), p.entry)

    def pending_section(self, page: Page, action: str) -> Page | None:
        """Follow a rendered wizard link by GET. Some installs expose the next step only in a form."""
        p = self.profile
        if action not in {p.subjects, p.authors, p.defendants, p.documents}:
            raise ValueError("A etapa solicitada não é uma leitura da inicial pendente.")
        links = {
            urljoin(page.url, str(a["href"])) for a in page.soup.select("a[href]") if _action(str(a["href"])) == action
        }
        return self._get(links.pop(), action) if len(links) == 1 else None

    def _inspect(self, pending: Pending, plan: DraftPlan) -> Page:
        p = self.profile
        page = self.open_pending(pending)
        form = _node(page.soup, p.process_form)
        for key, field in p.classification:
            option = _node(form, f"#{field} option[selected]")
            if folded(option.get_text(" ", strip=True)) != folded(plan.classification[key]):
                raise FilingNeedsHuman("A classificação da inicial pendente diverge do pedido.")
        if _value(form, "#txtValorCausa") != plan.amount:
            raise FilingNeedsHuman("O valor da causa da inicial pendente diverge do pedido.")
        page = self._post(
            page,
            form,
            p.entry,
            {p.submit_classification: _value(form, f'[name="{p.submit_classification}"]')},
            following=p.subjects,
        )
        form = _node(page.soup, p.process_form)
        subject = _value(form, "#hdnListaAssuntos").split("±")
        if (
            len(subject) != 8
            or not subject[0].isdigit()
            or subject[1] != "Sim"
            or subject[5] != plan.subject
            or not folded(subject[2]).startswith(folded(f"{plan.subject} - {plan.subject_name}"))
        ):
            raise FilingNeedsHuman("O assunto principal da inicial pendente diverge do pedido.")
        # A página restaura a grade. O JS deriva seus campos de navegação a partir dela.
        page = self._post(
            page,
            form,
            p.subjects,
            {
                p.submit_subjects: _value(form, f'[name="{p.submit_subjects}"]'),
                "hdnIdAssuntoPrincipal": subject[0],
                "hdnStrIdsAssuntos": subject[0],
            },
            following=p.authors,
        )
        form = _node(page.soup, p.parties_form)
        if p.contact_column and json.loads(_value(form, "#hdnArrAtributosTabelaPartesPeticialInicialKeys")) != list(
            party_columns(p)
        ):
            raise FilingNeedsHuman("O Eproc alterou a grade de partes da inicial.")
        author_row = _persisted_party(page, form)
        author = author_row.split("±")
        if (
            len(author) != len(party_columns(p))
            or (author[1], author[4], author[7]) != ("PF", "A", "Sim")
            or folded(author[2]) != folded(plan.author_name)
            or re.sub(r"\D", "", author[3]) != plan.author_cpf
        ):
            raise FilingNeedsHuman("O autor principal da inicial pendente diverge do pedido.")
        page = self._post(
            page, form, p.authors, {"hdnPartes": author_row, "acao_retorno": p.defendants}, following=p.defendants
        )
        form = _node(page.soup, p.parties_form)
        if p.contact_column and json.loads(_value(form, "#hdnArrAtributosTabelaPartesPeticialInicialKeys")) != list(
            party_columns(p)
        ):
            raise FilingNeedsHuman("O Eproc alterou a grade de partes da inicial.")
        defendant_row = _persisted_party(page, form)
        defendant = defendant_row.split("±")
        if (
            len(defendant) != len(party_columns(p))
            or (defendant[1], defendant[4], defendant[7]) != ("ENT", "R", "Sim")
            or folded(defendant[2]) != folded(plan.defendant_name)
        ):
            raise FilingNeedsHuman("A entidade ré da inicial pendente diverge do pedido.")
        return self._post(
            page, form, p.defendants, {"hdnPartes": defendant_row, "acao_retorno": p.documents}, following=p.documents
        )

    def verify(self, draft: str, plan: DraftPlan) -> None:
        _, drafts = self._pending()
        if draft not in drafts:
            raise FilingNeedsHuman("A inicial vinculada não aparece na lista de pendências do Eproc.")
        page = self._inspect(drafts[draft], plan)
        self._verify_documents(page, plan.documents)

    def _verify_documents(self, page: Page, documents: tuple[Document, ...]) -> tuple[str, ...]:
        ids = self._document_ids(page)
        if len(ids) != len(documents):
            raise FilingNeedsHuman("A quantidade de PDFs da inicial pendente diverge do pedido.")
        form = _node(page.soup, self.profile.process_form)
        types = dict(self.profile.document_types)
        for ident, document in zip(ids, documents, strict=True):
            loc = _node(page.soup, f'#tbDocumentosCadastradas input[name="hdnDoc"][value="{ident}"]')
            row = loc.find_parent("tr")
            if row is None:
                raise PortalUnavailable("O Eproc apresentou um PDF fora da lista de anexos da inicial.")
            kind = _value(row, f"#hdnTipoArquivo_{ident}")
            secrecy = _value(row, f"#hdnSigiloArquivo_{ident}")
            description = _value(row, f"#hdnObsArquivo_{ident}")
            if (kind, secrecy, description) != (
                types[document.kind.upper()],
                _choice(form, "selIdSigilo_Padrao", document.secrecy),
                document.description,
            ):
                raise FilingNeedsHuman("O tipo, o sigilo ou a descrição de um PDF diverge do pedido.")
            link = _node(row, 'a[href*="acao=acessar_documento"]')
            wrapper_url = urljoin(page.url, str(link["href"]))
            wrapper = self._get(wrapper_url, "acessar_documento")
            iframe = _node(wrapper.soup, 'iframe[src*="acao=acessar_documento_implementacao"]')
            response = self._request("GET", urljoin(wrapper_url, str(iframe["src"])), "acessar_documento_implementacao")
            if (
                response.status_code != 200
                or not response.content.startswith(b"%PDF-")
                or sha256(response.content).hexdigest() != document.ref.sha256
            ):
                raise FilingNeedsHuman("Um PDF da inicial pendente não confere com o arquivo validado.")
        return ids

    def delete(self, draft: str) -> None:
        p = self.profile
        page, drafts = self._pending()
        pending = drafts.get(draft)
        if pending is None:
            return  # ausência confirmada na lista inteira
        buttons = [
            button
            for button in pending.row.select("[onclick]")
            if re.match(rf"""^acaoDesativar\(\s*['"]?{re.escape(draft)}['"]?\s*,""", str(button["onclick"]))
        ]
        if len(buttons) != 1:
            raise FilingNeedsHuman("A inicial vinculada não tem uma opção de exclusão inequívoca.")
        form = _node(page.soup, p.pending_form)
        _node(form, "#hdnInfraItemId")
        data: dict[str, str] = {
            name: value
            for name, value in parsers.form_fields(form)
            if not name.startswith("chkInfraItem") and name not in ("hdnInfraItensSelecionados", "hdnInfraSelecoes")
        }
        target = _script_url(page, p.delete, acao_origem=p.pending)
        response = self._request("POST", target, p.delete, data | {"hdnInfraItemId": draft, "acao": p.delete})
        if response.status_code not in (200, 302, 303) or draft in self._pending()[1]:
            raise FilingNeedsHuman("A exclusão da inicial não foi confirmada na lista de pendências.")
