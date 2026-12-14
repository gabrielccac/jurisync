"""Eproc pending movement. No signature, deadlines or submission to the case."""

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.eproc import client, listas, parsers
from jurisync.connectors.eproc.filing import juntada as ui
from jurisync.connectors.eproc.filing.client import Page, upload_pdf
from jurisync.core import cnj
from jurisync.core.filing.models import FilingNeedsHuman

PORTAL = "tjsc-1g"
ATTACH = "cadastra_documento"
EVENT = "evento_judicial_retorna_dados"
FORM = "frmProcessoLista"


def check(value: object) -> None:
    if not value:
        raise FilingNeedsHuman("O Eproc não confirmou a preparação da movimentação pendente.")


@dataclass(frozen=True, repr=False)
class File:
    name: str
    kind: str
    description: str
    content: bytes


def ajax_url(page: Page, action: str, portal: str) -> str:
    check(action in (ATTACH, EVENT))
    matches = {
        urljoin(page.url, url)
        for el in page.soup.select("script:not([src])")
        for url in re.findall(
            r"""['"](controlador_ajax\.php\?acao_ajax=""" + action + r"""&hash=[0-9a-fA-F]{32})['"]""", el.get_text()
        )
    }
    check(len(matches) == 1)
    return client.require_route(matches.pop(), {action}, ajax=True, portal=portal)


def post(session: Any, url: str, action: str, fields: dict[str, str], *, portal: str = PORTAL) -> Any:
    ajax = action == ATTACH
    check(ajax or (action == ui.MOVEMENT and fields.get("acao") == ui.PREPARE))
    check(not any(re.search(r"(?i)^sbm|^chk|assinar|peticionar|^btn", key) for key in fields))
    response = client.send(
        session,
        "POST",
        url,
        portal=portal,
        actions={action},
        ajax=ajax,
        data=urlencode(fields, encoding="utf-8" if ajax else "latin-1"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    check(response.status_code == 200 if ajax else response.status_code in (200, 302, 303))
    return response


def document_ids(html: str, files: tuple[File, ...]) -> tuple[str, ...]:
    page = BeautifulSoup(html, "html.parser")
    nodes = page.select('#tbDocumentosCadastradas input[name="hdnDoc"]')
    check(len(nodes) == len(files) > 0)
    ids = []
    for node, file in zip(nodes, files, strict=True):
        ident = str(node.get("value", ""))
        row = node.find_parent("tr")
        check(ident.isascii() and ident.isdecimal() and ident not in ids and row is not None)
        if row is None:
            raise FilingNeedsHuman("Documento sem linha no Eproc.")
        for tag, value in (
            ("hdnTipoArquivo", file.kind),
            ("hdnSigiloArquivo", "0"),
            ("hdnObsArquivo", file.description),
        ):
            matches = row.select(f"#{tag}_{ident}")
            check(len(matches) == 1 and matches[0].get("value") == value)
        ids.append(ident)
    return tuple(ids)


@dataclass(repr=False)
class Preparation:
    session: Any
    number: str
    page: Page
    destination: str
    owner: str
    fields: dict[str, str]
    attach: str
    portal: str

    @classmethod
    def open(
        cls, session: Any, panel: str, url: str, number: str, *, portal: str = PORTAL, staged: tuple[File, ...] = ()
    ) -> "Preparation":
        target, html = ui.open_editor(session, panel, url, portal, number, staged=len(staged))
        if staged:
            document_ids(html, staged)
        destination, owner = ui.preparation_target(session, portal, target, html, number, staged=len(staged))
        catalog = ui.petition_catalog(session, portal, target, html)
        check(
            all(
                key in catalog.principal_types and catalog.principal_types[key].label == label
                for key, label in (("13", "PETIÇÃO"), ("262", ui.ATTACHMENT_LABELS[portal]))
            )
        )
        page = Page(target, BeautifulSoup(html, "html.parser"))
        form = page.soup.select_one("#frmProcessoLista")
        fields = dict(parsers.form_fields(form))
        check(
            fields.get("hdnNumDocumentos") == str(len(staged))
            and not fields.get("hdnEvento")
            and not fields.get("hdnFechamentoPrazoSecretaria")
        )
        check(not any(re.search(r"(?i)^sbm|^chk|assinar|peticionar|^btn", key) for key in fields))
        check(fields.get("selIdSigilo_Padrao") == "0" and fields.get("selEventoComplementar[]") in (None, "null", ""))
        check(re.findall(r"""var numProcesso\s*=\s*['"]([^'"]+)""", html) == [cnj.digits(number)])
        check("acaoAnexar('frmProcessoLista','1','300','')" in html and "controlador_upload_documento_ajax.php" in html)
        response, body = client.request(
            session,
            "POST",
            ajax_url(page, EVENT, portal),
            actions={EVENT},
            portal=portal,
            ajax=True,
            data={"idEvento": "52"},
        )
        check(
            response.status_code == 200
            and [el.get_text(strip=True) for el in BeautifulSoup(body, "html.parser").select("complemento")]
            == ["N-S-N-X-N"]
        )
        fields.update(
            hdnEvento="52",
            txtEvento="PETIÇÃO",
            hdnExigeLocalizador="N",
            hdnExigeDocumento="S",
            hdnDocumentoProibido="N",
            hdnGrupoEvento="X",
            hdnEventoPrazoObrigatorio="N",
        )
        return cls(session, number, page, destination, owner, fields, ajax_url(page, ATTACH, portal), portal)

    def stage(self, files: tuple[File, ...]) -> None:
        check(self.fields.get("hdnNumDocumentos") == "0" and not self.page.soup.select("input[name=hdnDoc]"))
        check(0 < len(files) <= 300 and files[0].kind == "13" and all(file.kind == "262" for file in files[1:]))
        check(len({file.name.casefold() for file in files}) == len(files))
        check(
            all(
                re.fullmatch(r"[\w.-]{1,180}\.pdf", file.name, re.I)
                and file.content.startswith(b"%PDF-")
                and len(file.content) <= 11_000_000
                and file.description
                and len(file.description) <= 100
                and file.description.isascii()
                for file in files
            )
        )
        fields = dict(
            self.fields,
            id_form=FORM,
            bolNaoVincular="",
            hdnCountArquivos=str(len(files)),
            hdnArrSeqArquivos=",".join(str(i + 1) for i in range(len(files))),
            hdnArquivosEnviados="".join(f"_{i + 1};" for i in range(len(files))),
        )
        for i, file in enumerate(files, 1):
            name = upload_pdf(
                self.session,
                self.portal,
                "controlador_upload_documento_ajax.php",
                self.page,
                i,
                file.name,
                file.content,
                number=cnj.digits(self.number),
            )
            fields.update(
                {
                    f"fleArquivo_{i}": name,
                    f"txtTipo_{i}": "PETIÇÃO" if i == 1 else ui.ATTACHMENT_LABELS[self.portal],
                    f"selTipoArquivo_{i}": file.kind,
                    f"txtObservacao_{i}": file.description,
                    f"selIdSigilo_{i}": "0",
                    f"hided_{i}": "1",
                }
            )
        # The response is not proof of persistence. Reopen in a separate session before saving.
        result = post(self.session, self.attach, ATTACH, fields, portal=self.portal).json()
        if isinstance(result, dict):
            check(not result.get("erro") and not result.get("obrigaPdfPesquisavel"))

    def save(self, fragment: str, files: tuple[File, ...]) -> Any:
        ids = document_ids(fragment, files)
        fields = dict(self.fields)
        for key, value in parsers.form_fields(BeautifulSoup(fragment, "html.parser")):
            if key in ("hdnNumDocumentos", "hdnIdDocumento", "hdnSeqDocumentos") or re.fullmatch(
                r"hdn(?:TipoArquivo|SigiloArquivo|ObsArquivo)_[0-9]+", key
            ):
                fields[key] = value
        fields.update(
            acao=ui.PREPARE,
            hdnIdUsuarioPrepararMovimentacao=self.owner,
            hdnSinJaSolicitadoUsuarioPrepararMovimentacao="S",
            hdnNumDocumentos=str(len(ids)),
            hdnArquivosEnviados="",
        )
        check(fields.get("hdnEvento") == "52" and fields.get("hdnEventoPrazoObrigatorio") == "N")
        return post(self.session, self.destination, ui.MOVEMENT, fields, portal=self.portal)


LIST = "movimentacao_preparada_listar"
VIEW = "preparar_processo_futura_movimentacao_consultar"
REMOVE = "movimentacao_preparada_desativar"


@dataclass(frozen=True, repr=False)
class Pending:
    portal: str
    key: str
    link: str
    body: str
    url: str

    def verify(self, session: Any, number: str, process: str, files: tuple[File, ...]) -> tuple[str, ...]:
        detail, error = client.fetch(session, "GET", self.link, actions={VIEW}, portal=self.portal)
        check(not error)
        page = BeautifulSoup(detail, "html.parser")
        forms = page.select("form#frmProcessoLista")
        check(len(forms) == 1)
        form = forms[0]
        query = parse_qs(urlsplit(str(form.get("action", ""))).query)
        check(
            query.get("idProcessoPendenteMovimentacao") == [self.key]
            and query.get("txtNumProcesso") == [cnj.digits(number)]
        )
        for name, value in (
            ("hdnIdProcesso", process),
            ("txtEvento", "PETIÇÃO"),
            ("hdnNumDocumentos", str(len(files))),
        ):
            controls = form.select(f'input[name="{name}"]')
            check(len(controls) == 1 and controls[0].get("value") == value)
        check(all(file.name in detail for file in files))
        return document_ids(detail, files)

    def remove(self, session: Any) -> None:
        target, fields = removal(self.body, self.url, self.key, portal=self.portal)
        response = client.send(
            session,
            "POST",
            target,
            portal=self.portal,
            actions={REMOVE},
            data=urlencode(fields, encoding="latin-1"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        check(response.status_code in (200, 302, 303))


def removal(body: str, url: str, key: str, *, portal: str = PORTAL) -> tuple[str, dict[str, str]]:
    page = BeautifulSoup(body, "html.parser")
    forms = page.select("form#frmMovimentacaoFutura")
    check(len(forms) == 1 and str(forms[0].get("method")).lower() == "post")
    fields = dict(parsers.form_fields(forms[0]))
    check(
        set(fields)
        == {
            "hdnInfraTipoPagina",
            "hdnInfraNroItens",
            "hdnInfraItemId",
            "hdnInfraItens",
            "hdnInfraItensHash",
            "hdnInfraItensSelecionados",
            "hdnInfraSelecoes",
        }
    )
    check(
        fields["hdnInfraItemId"] == fields["hdnInfraItensSelecionados"] == ""
        and fields["hdnInfraItens"] == key
        and fields["hdnInfraNroItens"] == "1"
    )
    scripts = "\n".join(node.get_text() for node in page.select("script:not([src])"))
    targets = re.findall(
        r"""document\.getElementById\('hdnInfraItemId'\)\.value\s*=\s*id;\s*document\.getElementById\('frmMovimentacaoFutura'\)\.action\s*=\s*'(controlador\.php\?acao=movimentacao_preparada_desativar&[^']+)';\s*document\.getElementById\('frmMovimentacaoFutura'\)\.submit\(\)""",
        scripts,
    )
    check(len(targets) == 1)
    target = ui._route(url, targets[0], portal, {"acao": REMOVE, "acao_origem": LIST})
    return target, dict(fields, hdnInfraItemId=key)


def pending_row(body: str, url: str, number: str, *, portal: str = PORTAL) -> Pending | None:
    page = BeautifulSoup(body, "html.parser")
    form = page.select("form#frmMovimentacaoFutura")
    check(len(form) == 1)
    tables = page.select("table.infraTable")
    if not tables:
        check(
            listas._says_empty(page, form[0])
            and not form[0].select("input[type=checkbox]")
            and VIEW not in str(form[0])
        )
        return None
    check(len(tables) == 1)
    rows = [row for row in tables[0].select("tr") if row.find_all("td", recursive=False)]
    check(len(rows) == 1 and len(form[0].select("input[type=checkbox]")) == 1)
    row = rows[0]
    cells = row.find_all("td", recursive=False)
    check(len(cells) == 9 and cells[1].get_text(strip=True) == number and cells[2].get_text(strip=True) == "PETIÇÃO")
    boxes = row.select('input[type=checkbox][name="chkInfraItem0"]')
    check(len(boxes) == 1 and not boxes[0].has_attr("checked"))
    key = str(boxes[0].get("value", ""))
    check(re.fullmatch("[0-9]{30}", key))
    links = row.select(f'a[href*="acao={VIEW}&"]')
    controls = row.select('a[onclick*="acaoDesativar("]')
    check(
        len(links) == len(controls) == 1
        and re.search(r"""acaoDesativar\(\s*['"]""" + key + r"""['"]\s*,""", str(controls[0].get("onclick", "")))
    )
    link = ui._route(
        url,
        str(links[0]["href"]),
        portal,
        {
            "acao": VIEW,
            "acao_retorno": "principal",
            "acao_origem": LIST,
            "idProcessoPendenteMovimentacao": key,
            "txtNumProcesso": cnj.digits(number),
        },
    )
    return Pending(portal, key, link, body, url)


def pending(session: Any, panel: str, url: str, number: str, *, portal: str = PORTAL) -> Pending | None:
    action, _, label = listas.PREPARED["movimentacoes"]
    target = listas._link(action, panel_html=panel, panel_url=url, portal=portal, label=label)
    return pending_row(listas._read(session, "GET", target, action, portal=portal), target, number, portal=portal)
