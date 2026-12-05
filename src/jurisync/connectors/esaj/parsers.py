"""Parse e-SAJ responses without exposing navigation URLs or session material."""

import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.esaj.common import JSESSIONID
from jurisync.core.mcp import _REDACTIONS, sanitize_diagnostics
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import dated, iso

CNJ = re.compile(r"\d{7}-\d{2}\.\d{4}\.8\.\d{2}\.\d{4}")
PRIVATE = re.compile(r"url|href|cookie|token|hash|signature|certificado|session|ticket|senha|password|csrf", re.I)


def redact_text(value):
    text = re.sub(r"https?://\S+", "[url]", str(value), flags=re.I)
    return re.sub(
        r"(?:token|ticket|signature|hash|cookie|csrf|CASTGC|JSESSIONID)\s*[=:]\s*\S+", "[redacted]", text, flags=re.I
    )


def detail_text(value):
    """Use the diagnostics redactions, leaving the length limit to the process paginator."""
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    return " ".join(value.split())


def public_json(value):
    if isinstance(value, dict):
        return {k: public_json(v) for k, v in value.items() if not PRIVATE.search(k)}
    if isinstance(value, list):
        return [public_json(v) for v in value]
    return sanitize_diagnostics(redact_text(value)) if isinstance(value, str) else value


def soup(html):
    return BeautifulSoup(html, "html.parser")


def text_attribute(tag: Tag, name: str) -> str:
    value = tag.get(name)
    return value if isinstance(value, str) else ""


def captcha(html):
    """A CAPTCHA that stands between the connector and the page.

    Every TJMS consultation page carries the hidden ``recaptcha_response_token`` input, including the pages that answer
    the search, so that input is not evidence. Only a widget the portal shows, or the word in the visible text, is.
    """
    page = soup(html)
    if page.select('.g-recaptcha, [data-sitekey], iframe[src*="recaptcha"]'):
        return True
    for tag in page(["script", "style", "noscript"]):
        tag.decompose()
    return "captcha" in page.get_text(" ", strip=True).lower()


def messages(html):
    page = soup(html)
    result = []
    for row in page.select("tr"):
        check = row.find("input", attrs={"name": "nuSeqMensagem"})
        cells = row.find_all("td", recursive=False)
        if check and len(cells) >= 3:
            message_id = text_attribute(check, "value")
            if not re.fullmatch(r"\d+", message_id):
                continue
            result.append(
                {
                    "messageId": message_id,
                    "sentAt": cells[1].get_text(" ", strip=True),
                    "subject": sanitize_diagnostics(redact_text(cells[2].get_text(" ", strip=True))),
                    # The mailbox draws an unread message's row as ``tr.msgNaoLida`` (bold).
                    "naoLida": "msgNaoLida" in (row.get("class") or []),
                }
            )
    if not page.find("input", attrs={"name": "pag"}) or "Assunto" not in page.get_text():
        from jurisync.connectors.esaj.base import EsajParseError

        raise EsajParseError("Unrecognized e-SAJ mailbox")
    return result


def mailbox_pager(html):
    """``(last_page_shown, has_next)`` of the mailbox pager (``listaPaginada.do?pag=N`` links and "Próxima"). The
    numbered links are no count: with a few messages they still go up to 20."""
    numbers, has_next = [], False
    for link in soup(html).select('a[href*="listaPaginada.do"]'):
        values = parse_qs(urlsplit(text_attribute(link, "href")).query).get("pag", [])
        if len(values) != 1 or not values[0].isdigit():
            continue
        if link.get_text(" ", strip=True).isdigit():
            numbers.append(int(values[0]))
        else:
            has_next = has_next or "Próxima" in link.get_text(" ", strip=True)
    return max(numbers, default=None), has_next


def process_links(html, prefix):
    result = []
    for link in soup(html).select("a[href]"):
        href = text_attribute(link, "href")
        parts = urlsplit(href)
        query = parse_qs(parts.query)
        if parts.path.endswith(f"/{prefix}/show.do") and query.get("processo.codigo"):
            result.append(href)
    return list(dict.fromkeys(result))


def not_found(html):
    """The consultation's own answer that no process matches ("Não existem informações disponíveis ...")."""
    text = " ".join(soup(html).get_text(" ", strip=True).split())
    return "Não existem informações disponíveis para os parâmetros informados" in text


def process(html, number):
    page = soup(html)
    displayed = page.select_one("#numeroProcesso, #nuProcessoUnificadoFormatado")
    numbers = CNJ.findall(displayed.get_text() if displayed else page.get_text(" ", strip=True))
    if number not in numbers:
        from jurisync.connectors.esaj.base import EsajParseError

        raise EsajParseError("e-SAJ did not return the requested process detail")
    fields = {}
    for name in FIELDS:
        node = page.find(id=name)
        if node:
            fields[name] = detail_text(node.get_text(" ", strip=True))
    for label, name in LABELLED_FIELDS.items():
        value = labelled(page, label)
        if value:
            fields[name] = value
    if "classeProcesso" not in fields and (heading := incident_class(page, number)):
        fields["classeProcesso"] = heading
    parties = []
    for row in page.select("#tablePartesPrincipais tr, #tablePartesSecundarias tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) >= 2:
            parties.append(party_cell(cells[0].get_text(" ", strip=True), cells[1]))
    distributed = DISTRIBUTION.search(fields.get("dataHoraDistribuicaoProcesso") or "")
    result = {
        "processNumber": number,
        "filedAt": iso(" ".join(part for part in distributed.groups() if part)) if distributed else None,
        "fields": fields,
        "parties": parties,
        "movements": movements(html),
    }
    tags = header_tags(displayed)
    if tags:
        result["tags"] = tags
    for title, rows in sections(page).items():
        key = next((key for prefix, key in SECTIONS.items() if title.startswith(prefix)), None)
        if key:
            result[key] = rows
    return result


def incident_class(page, number):
    """The class of an incident's page (a cumprimento de sentença), which has no ``#classeProcesso``: its heading reads
    "Cumprimento de Sentença contra a Fazenda Pública (<number>)" under a label such as "Execução de Sentença"."""
    for node in page.select(".unj-larger"):
        text = " ".join(node.get_text(" ", strip=True).replace("\xa0", " ").split())
        if text.endswith(f"({number})"):
            return detail_text(text[: -len(number) - 2]) or None
    return None


SECRET = re.compile(rb"popupSenha\s*:\s*\{\s*mostrar\s*:\s*'true'")


def secret_process(html):
    """A process under seal (segredo de justiça): the page opens only the process-password dialog
    (``popupSenha: { mostrar: 'true' == 'true'``) and shows no cover, parties or movements."""
    return SECRET.search(html if isinstance(html, bytes) else html.encode("utf-8")) is not None


def too_many(html):
    """The consultation's answer to a term that matches too much ("Foram encontrados muitos processos ... refine sua
    busca"), instead of a list."""
    text = " ".join(soup(html).get_text(" ", strip=True).split()).lower()
    return "muitos processos para os parâmetros informados" in text


def party_text(text, sanitize=sanitize_diagnostics):
    """A party's or lawyer's name as shown, CPF masked (docs/padroes.md, section 5); None when empty."""
    return sanitize(mask_cpf(" ".join(str(text or "").replace("\xa0", " ").split()))) or None


def party_role(text):
    """The role as the page prints it, without the trailing colon (``"Apelante:"`` -> ``"Apelante"``)."""
    return " ".join(str(text or "").replace("\xa0", " ").split()).rstrip(":").strip() or None


def party(role, name, sanitize=sanitize_diagnostics):
    """One party in the common shape: ``{pole, role, name}``; the consultation shows no CPF/CNPJ, so no taxId."""
    role = party_role(role)
    return {"pole": party_pole(role), "role": role, "name": party_text(name, sanitize)}


def party_cell(role, cell):
    """A detail page's party row: the name, then each "Advogado:"/"Advogada:" label (``span.mensagemExibindo``)
    followed by a lawyer's name."""
    texts, current = [], []
    for node in cell.children:
        if getattr(node, "name", None) == "span" and "mensagemExibindo" in (node.get("class") or []):
            texts.append(current)
            current = []
        elif getattr(node, "name", None) is None:
            current.append(str(node))
        elif node.name not in ("br", "input"):
            current.append(node.get_text(" ", strip=True))
    texts.append(current)
    lawyers = [name for name in (party_text(" ".join(text), detail_text) for text in texts[1:]) if name]
    return {**party(detail_text(role), " ".join(texts[0]), detail_text), "advogados": lawyers}


# Roles by pole, as e-SAJ prints them, in full or abbreviated ("Reqte", "Exectdo", "Apelada:"), lowercase without
# accents. Exact names first, then prefixes; passive before active, because "autoridade coatora" starts with "autor".
PASSIVE_ROLES = frozenset({"reu", "re", "rea"})
PASSIVE_PREFIXES = (
    "reqd", "requerid", "execut", "exectd", "apelad", "apdo", "apda", "agravad", "agravd", "embargad", "embargd",
    "impetrad", "recorrid", "recdo", "recda", "reclamad", "reclamd", "demandad", "querelad", "promovid", "suscitad",
    "denunciad", "devedor", "autoridade", "coator",
)  # fmt: skip
ACTIVE_PREFIXES = (
    "reqte", "requerent", "autor", "exeq", "apelant", "apte", "agravant", "agravte", "embargant", "embargte",
    "impetrant", "impette", "recorrent", "recte", "reclamant", "reclamte", "demandant", "querelant", "promovent",
    "suscitant", "denunciant", "credor",
)  # fmt: skip


def party_pole(role):
    """``active``, ``passive`` or ``other`` (lawyers, interested parties, experts) for a role as e-SAJ prints it."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", role or "").encode("ascii", "ignore").decode("ascii").lower().strip()
    if plain in PASSIVE_ROLES or plain.startswith(PASSIVE_PREFIXES):
        return "passive"
    if plain.startswith(ACTIVE_PREFIXES):
        return "active"
    return "other"


# The detail page's fields by element id: first instance (distribution, control number, area, value) and second
# (section, judging body, rapporteur, situation, volume/appendix). A field the page lacks is left out.
FIELDS = (
    "classeProcesso",
    "assuntoProcesso",
    "foroProcesso",
    "varaProcesso",
    "juizProcesso",
    "dataHoraDistribuicaoProcesso",
    "numeroControleProcesso",
    "areaProcesso",
    "valorAcaoProcesso",
    "situacaoProcesso",
    "secaoProcesso",
    "orgaoJulgadorProcesso",
    "relatorProcesso",
    "volumeApensoProcesso",
)


# "DD/MM/AAAA às HH:MM - Livre": the date and time of dataHoraDistribuicaoProcesso, the answer's filedAt.
DISTRIBUTION = re.compile(r"(\d{2}/\d{2}/\d{4})(?:\s+às\s+(\d{2}:\d{2}))?")


# Fields the page shows only under a label, without an id of their own.
LABELLED_FIELDS = {"Outros assuntos": "outrosAssuntos", "Origem": "origemProcesso"}


def labelled(page, label):
    for node in page.select(".unj-label"):
        if " ".join(node.get_text(" ", strip=True).split()) == label:
            value = node.find_next_sibling()
            if value is not None:
                return detail_text(value.get_text(" ", strip=True)) or None
    return None


def header_tags(displayed):
    """The tags next to the process number ("Tramitação prioritária", "Julgado", "Em grau de recurso"...)."""
    if displayed is None or displayed.parent is None:
        return []
    tags = (" ".join(tag.get_text(" ", strip=True).split()) for tag in displayed.parent.select(".unj-tag"))
    return list(dict.fromkeys(detail_text(tag) for tag in tags if tag))


# Section titles of the detail page (first and second instance) and the key each one gets in the result.
SECTIONS = {
    "Petições diversas": "peticoesDiversas",
    "Incidentes, ações incidentais": "incidentes",
    "Subprocessos e Recursos": "incidentes",
    "Apensos": "apensos",
    "Audiências": "audiencias",
    "Números de 1ª Instância": "numerosPrimeiraInstancia",
    "Composição do Julgamento": "composicaoJulgamento",
    "Julgamentos": "julgamentos",
}


def slug(text):
    """A header as a lowerCamel key: "Situação do julgamento" -> "situacaoDoJulgamento"."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    words = re.findall(r"[A-Za-z0-9]+", plain)
    return "".join(word.lower() if i == 0 else word.capitalize() for i, word in enumerate(words)) or "valor"


def section_rows(tables):
    """The rows of one section's tables as dicts keyed by its header row (``tr.label``); a section without one has no
    rows. A row linking a process carries its ``processNumber`` and ``codigo``."""
    headers, rows = [], []
    for table in tables:
        for tr in table.find_all("tr"):
            if tr.find_parent("table") is not table:
                continue
            nodes = tr.find_all(["th", "td"], recursive=False)
            cells = [" ".join(node.get_text(" ", strip=True).split()) for node in nodes]
            heading = "label" in (tr.get("class") or []) or (nodes and all(node.name == "th" for node in nodes))
            if heading and not headers and any(cells):
                headers = [slug(cell) for cell in cells]
                continue
            # A row that does not fit the header is not data: "Não há ..." or the notes printed under a block.
            if not any(cells) or len(cells) != len(headers):
                continue
            row = {key: detail_text(value) or None for key, value in zip(headers, cells, strict=True)}
            number = CNJ.search(" ".join(cells))
            if number:
                row["processNumber"] = number.group(0)
            link = tr.select_one('a[href*="show.do"]')
            code = parse_qs(urlsplit(link["href"]).query).get("processo.codigo", [None])[0] if link else None
            if code:
                row["codigo"] = code
            rows.append(dated(row, "data", "recebidoEm"))
    return rows


def sections(page):
    """``{title: rows}`` of the detail page's titled blocks (``h2`` headings): the plain tables between one heading and
    the next. Tables with an id or a class (parties, CDAs, layout, messages) belong to other readers."""
    result, title, tables = {}, None, []
    for node in page.find_all(["h2", "table"]):
        if node.name == "h2":
            if title and tables:
                result[title] = section_rows(tables)
            title, tables = " ".join(node.get_text(" ", strip=True).split()), []
        elif title and not node.get("id") and not node.get("class"):
            tables.append(node)
    if title and tables:
        result[title] = section_rows(tables)
    return result


def movements(html):
    """Movements of the full table; the "last movements" table repeats its first rows, so it is read only alone."""
    page = soup(html)
    table = page.find(id="tabelaTodasMovimentacoes") or page.find(id="tabelaUltimasMovimentacoes")
    # The second instance names its rows movimentacaoProcesso.
    selector = "tr.containerMovimentacao, tr.movimentacaoProcesso"
    rows = table.select("tr") if table is not None else page.select(selector)
    result = []
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if len(cells) < 2:
            continue
        movement = {
            "date": cells[0].get_text(" ", strip=True),
            "text": detail_text(cells[-1].get_text(" ", strip=True)),
            "documents": movement_documents(row),
        }
        result.append(dated(movement, "date"))
    return result


# The movement's document link: ``validarAberturaIntimacaoNaoRecebida(event, this, '<process code>', <movement
# sequence>, '<document URL>' | '#liberarAutoPorSenha')``. The number is the movement's sequence, not a document.
RECEIPT_CHECK = re.compile(
    r"validarAberturaIntimacaoNaoRecebida\([^,]+,[^,]+,\s*['\"]?\w+['\"]?,\s*['\"]?(\d+)['\"]?\s*(?:,\s*['\"]([^'\"]*))?"
)


def link_document_id(target):
    """``cdDocumento`` of a movement's document URL (``abrirDocumentoVinculadoMovimentacao.do``), or None.

    Only that URL names the document: the second instance's ``#?cdDocumento=N`` links repeat the movement sequence.
    """
    parts = urlsplit(target or "")
    if not parts.path.endswith("/abrirDocumentoVinculadoMovimentacao.do"):
        return None
    values = parse_qs(parts.query).get("cdDocumento", [])
    return values[0] if len(values) == 1 and re.fullmatch(r"\d+", values[0]) else None


def movement_documents(row):
    """The documents a movement links, once each: ``documentId`` is the document code of the link's URL
    (``cdDocumento``), ``sequence`` the movement's sequence from the receipt check, when the row carries it.

    The portal draws each document twice (icon and title) with the same URL. A link that opens only the
    process-password dialog names no document: it is kept with ``documentId`` None so its presence is not lost.
    The document viewer numbers the same documents differently (live on TJSP, 2026-11-27: none of 8 movement codes
    was in a 70-document inventory), so these codes identify a movement's document, not a viewer entry.
    """
    found = {}
    for link in row.select("a[href], a[onclick]"):
        check = RECEIPT_CHECK.search(link.get("onclick", ""))
        document_id = link_document_id(link.get("href")) or link_document_id(check[2] if check else None)
        if document_id:
            key = document_id
        elif check:
            key = f"sequence:{check[1]}"
        else:
            continue
        entry = found.setdefault(
            key,
            {
                "documentId": document_id,
                "sequence": check[1] if check else None,
                "title": "",
                "accessStatus": "flow_required",
            },
        )
        title = detail_text(link.get_text(" ", strip=True))
        if len(title) > len(entry["title"]):
            entry["title"] = title
        if entry["sequence"] is None and check:
            entry["sequence"] = check[1]
    return list(found.values())


def movements_on_demand(html):
    """The detail page loads its movements on demand ("Exibir movimentações"), instead of listing them."""
    return soup(html).find(id="btnExibirMovimentacoes") is not None


def movement_page(html):
    """``(movements, next_cursor)`` of one ``carregarMovimentacoesAjax.do`` answer.

    The first page carries the cursor of the second in ``#cursorMovimentacoesPaginado``; every later page carries the
    cursor of the next one in the hidden row ``#trCursorMovimentacoes``. The second instance puts it on its "Mais" link
    (``#linkMaisRecolherMovimentacoes``, first page) and on ``#metaPaginaMovimentacoes`` when
    ``data-tem-mais-paginas`` is true. No cursor: this was the last page.
    """
    page = soup(html)
    if page.select_one(".mensagemErroMovimentacoes"):
        from jurisync.connectors.esaj.base import EsajParseError

        raise EsajParseError("e-SAJ could not load this page of movements")
    cursor = page.find(id="cursorMovimentacoesPaginado")
    cursor = cursor.get("value") if cursor is not None else None
    if not cursor:
        row = page.find(id="trCursorMovimentacoes")
        cursor = row.get("data-cursor") if row is not None else None
    if not cursor:
        link = page.find(id="linkMaisRecolherMovimentacoes")
        cursor = link.get("data-cursor") if link is not None else None
    meta = page.find(id="metaPaginaMovimentacoes")
    if meta is not None and meta.get("data-tem-mais-paginas") == "true":
        cursor = cursor or meta.get("data-cursor")
        if not cursor:
            from jurisync.connectors.esaj.base import EsajParseError

            raise EsajParseError("e-SAJ did not return the next movements page cursor")
    for node in (page.find(id="trCursorMovimentacoes"), meta):
        if node is not None:
            node.decompose()
    rows = movements(str(page))
    if not rows and (cursor or (meta is None and not page.find(id="tabelaPrimeiraPaginaMovimentacoes"))):
        from jurisync.connectors.esaj.base import EsajParseError

        raise EsajParseError("e-SAJ did not return a movements page")
    return rows, cursor or None


def records_need_password(html):
    """The detail page's "Visualizar autos" opens only the process-password dialog: the account is not linked."""
    links = soup(html).select("a.linkPasta[href]")
    return bool(links) and all(text_attribute(link, "href").startswith("#liberarAutoPorSenha") for link in links)


def records_link(html, prefix):
    """The detail page's "Visualizar autos" target (``abrirPastaDigital.do?processo.codigo=``), not its accessible twin."""
    for link in soup(html).select("a.linkPasta[href]"):
        href = text_attribute(link, "href")
        parts = urlsplit(href)
        query = parse_qs(parts.query)
        if (
            parts.path.endswith(f"/{prefix}/abrirPastaDigital.do")
            and query.get("processo.codigo")
            and query.get("acessibilidade", ["false"]) != ["true"]
        ):
            return href
    return None


def second_instance_link(html, prefix, number):
    """The first-instance page's "Consultar em 2ª instância" (``abrirConsultaProcessoSG.do``) for this process number."""
    digits = re.sub(r"\D", "", number)
    for link in soup(html).select("a[href]"):
        href = text_attribute(link, "href")
        parts = urlsplit(href)
        query = parse_qs(parts.query)
        if parts.path.endswith(f"/{prefix}/abrirConsultaProcessoSG.do") and [
            re.sub(r"\D", "", value) for value in query.get("nuProcesso", [])
        ] == [digits]:
            return href
    return None


def hidden_process_code(html):
    """The process code the second-instance page keeps for its own scripts (``input[name=cdProcesso]``)."""
    node = soup(html).select_one('input[type="hidden"][name="cdProcesso"]')
    return text_attribute(node, "value") if node is not None else ""


def simultaneous_queries(html):
    """TJSP's throttle answer: "Foram identificadas multiplas consultas simultâneas" instead of the page asked for."""
    import unicodedata

    text = " ".join(soup(html).get_text(" ", strip=True).split()).lower()
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return "multiplas consultas simultaneas" in text


def viewer_documents(html, number):
    """Process-bound PDF parameters from the viewer's JSON, never from a caller URL."""
    import json

    from jurisync.connectors.esaj.base import EsajBlocked, EsajParseError

    match = re.search(r"var requestScope\s*=\s*(\[.*?\]);", html, re.S)
    if not match:
        raise EsajBlocked("The document viewer requires a password or another access flow")
    try:
        nodes = json.loads(match[1])
    except ValueError:
        raise EsajParseError("Invalid document viewer inventory") from None
    if not isinstance(nodes, list):
        raise EsajParseError("Unexpected document viewer inventory")
    result = []
    digits = re.sub(r"\D", "", number)
    for node in nodes:
        data = node.get("data", {})
        children = node.get("children", [])
        doc_id = str(data.get("cdDocumento", ""))
        if not re.fullmatch(r"\d+", doc_id):
            continue
        entry = {
            "documentId": doc_id,
            "title": sanitize_diagnostics(data.get("title", "")),
            "accessStatus": "flow_required",
        }
        if children and not data.get("sigiloAbsoluto"):
            page = children[0].get("data", {})
            params = page.get("parametros", "")
            values = parse_qs(params)
            if [re.sub(r"\D", "", value) for value in values.get("nuProcesso", [])] != [digits] or values.get(
                "cdDocumento"
            ) != [doc_id]:
                raise EsajParseError("Document inventory does not match this process")
            if not page.get("urlMidiaDigital") and not page.get("documentoSigiloso"):
                entry.update(
                    parameters=params, pageCount=page.get("nuPaginas"), accessStatus="permission_check_required"
                )
        result.append(entry)
    if nodes and not result:
        # Folders or nodes in a shape this parser does not know: the folder was not listed, it is not empty.
        raise EsajParseError("The document viewer listed no document this connector recognizes")
    return result


FOUND = re.compile(r"(\d+)\s+Processos?\s+encontrados?", re.I)
DATE = re.compile(r"\d{2}/\d{2}/\d{4}")


def listing_row(row, prefix, class_text=sanitize_diagnostics):
    """One result row of a consultation list (first or second instance), or None when it links another application."""
    link = row.select_one("a.linkProcesso[href]")
    parts = urlsplit(link["href"]) if link else None
    # TJAM rewrites result links until the consultation has its own session cookie.
    if parts is None or not JSESSIONID.sub("", parts.path).endswith(f"/{prefix}/show.do"):
        return None
    query = parse_qs(parts.query)
    number = CNJ.search(link.get_text(" ", strip=True))

    def text(selector, sanitize=sanitize_diagnostics):
        found = row.select_one(selector)
        return sanitize(" ".join(found.get_text(" ", strip=True).split())) if found else None

    # The second instance names the same blocks differently (nomeParticipante, assuntoProcesso, dataLocalDistribuicao).
    received = text(".dataLocalDistribuicaoProcesso, .dataLocalDistribuicao") or ""
    shown = row.select_one(".nomeParte, .nomeParticipante")
    role, name = text(".tipoDeParticipacao"), shown.get_text(" ", strip=True) if shown else None
    date = DATE.search(received)
    place = received[date.end() :] if date else received
    return dated(
        {
            "processNumber": number.group(0) if number else None,
            "codigo": query.get("processo.codigo", [None])[0],
            "foro": query.get("processo.foro", [None])[0],
            "partes": [party(role, name)] if party_text(name) else [],
            "parte": {"papel": party_role(role), "nome": party_text(name)},
            "classe": text(".classeProcesso", class_text),
            "assunto": text(".assuntoPrincipalProcesso, .assuntoProcesso"),
            "recebidoEm": date.group(0) if date else None,
            "local": place.strip(" -") or None,
        },
        "recebidoEm",
    )


def process_listing(html, prefix, *, full_class=False) -> tuple[list[dict[str, Any]], int | None]:
    """``(items, total)`` of a consultation result list (``#listagemDeProcessos``, one ``divProcesso...`` per case).

    Each item carries what the row shows: number, code and foro of its detail link, the party the search matched with
    its role, class, main subject, the date it was received and where. ``total`` is the portal's own count
    ("N Processos encontrados"; ``#contadorDeProcessos`` in the first instance, an unnamed ``.resultadoPaginacao`` in
    the second), None when the page shows none. A page that is neither the list nor the consultation's
    "no information" answer is an error, so an unexpected page is never read as an empty list.
    """
    page = soup(html)
    listing = page.find(id="listagemDeProcessos")
    if listing is None:
        if not_found(html):
            return [], 0
        from jurisync.connectors.esaj.base import EsajParseError

        raise EsajParseError("e-SAJ did not return a process list")
    counter = page.find(id="contadorDeProcessos") or page.select_one(".resultadoPaginacao")
    found = FOUND.search(counter.get_text(" ", strip=True)) if counter else None
    class_text = detail_text if full_class else sanitize_diagnostics
    rows = (listing_row(row, prefix, class_text) for row in listing.find_all("div", id=re.compile(r"^divProcesso")))
    return [item for item in rows if item], int(found.group(1)) if found else None


def incident_parents(html):
    """``[(cdProcesso, cdForoProcesso)]`` of the rows with an "Incidentes e recursos" link: the children the list
    loads on demand (``obterProcessosFilhos.do``)."""
    result = []
    for link in soup(html).select("a[id^=incidentesRecursos]"):
        code, foro = text_attribute(link, "cdprocesso"), text_attribute(link, "cdforoprocesso")
        if re.fullmatch(r"[A-Za-z0-9]{1,40}", code) and re.fullmatch(r"\d{1,6}", foro):
            result.append((code, foro))
    return list(dict.fromkeys(result))


def incident_children(html, prefix):
    """The rows ``obterProcessosFilhos.do`` answers: the same row shape, without the list around it."""
    rows = (listing_row(row, prefix) for row in soup(html).select(".home__lista-de-processos"))
    return [item for item in rows if item]


def csrf_token(html):
    """The page's ``_csrf`` value, which its own scripts send as ``X-CSRF-Token``; "" when absent."""
    node = soup(html).select_one('input[name="_csrf"]')
    value = text_attribute(node, "value") if node is not None else ""
    return value if re.fullmatch(r"[A-Za-z0-9-]{1,80}", value) else ""
