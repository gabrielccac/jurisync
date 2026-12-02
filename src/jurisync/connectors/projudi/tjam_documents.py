"""Parsers of a TJAM Projudi process (``tjam``): the ``processo.do`` page and its tabs, the 2º grau ``recurso.do``
page, each movement's intimações and the files a movement lists (with their download tokens)."""

import re
from typing import cast

from jurisync.connectors.projudi import base, legacy
from jurisync.connectors.projudi.tjam_parsers import _headers, _key, clean

FILES_SCRIPT = re.compile(
    r'"(/projudi/processo/movimentacaoArquivoDocumento\.do\?_tj=[0-9a-fA-F]+)",\s*\{\s*sourceClass:\s*"([\w-]+)"'
)
FILES_LINK = re.compile(r"^linkArquivosmovimentacoes(?:Recurso)?\d+$")
# A movement's intimações (recipient, reading date, decurso, status): the row's "Intimações" expander loads them with a
# POST of ``tipoLayout=1`` to ``movimentacao.do``. Observed live on 2026-11-27: the answer is a table with no link or
# action; reading an intimação is ``intimacao.do``, never requested.
INTIMATIONS_SCRIPT = re.compile(
    r'"(/projudi/movimentacao\.do\?_tj=[0-9a-fA-F]+)",\s*\{\s*sourceClass:\s*"(linkIntimacoesmovimentacoes(?:Recurso)?\d+)"'
)
INTIMATIONS_LINK = re.compile(r"^linkIntimacoesmovimentacoes(?:Recurso)?\d+$")
MOVEMENT_INTIMATION_COLUMNS = {
    "nome": "destinatario",
    "prazo": "prazo",
    "urgente": "urgente",
    "intimaçãopessoal": "pessoal",
    "intimaçãoonline": "online",
    "datadeleitura": "dataLeitura",
    "datadecumprimento": "dataCumprimento",
    "datadecurso": "dataDecurso",
    "dataderenúnciadeprazo": "dataRenuncia",
    "status": "status",
}
APPEAL_TABLES = {
    # The recurso's own intimações, its sessions (with the judgment result) and its DJEN publications.
    "intimacoes": {
        "datadeleitura": "dataLeitura",
        "prazo": "prazo",
        "datacumprimento": "dataCumprimento",
        "datadecurso": "dataDecurso",
        "datainterrupção": "dataInterrupcao",
        "status": "status",
        "tipo": "tipo",
    },
    "sessoes": {
        "pautadasessão": "pauta",
        "dataderealização": "dataRealizacao",
        "situação": "situacao",
        "motivo": "motivo",
        "observação": "observacao",
    },
    "publicacoes": {
        "publicação": "publicacao",
        "tipodedocumento": "tipoDocumento",
        "datadageração": "dataGeracao",
        "situação": "situacao",
    },
}
PARTY_SECTIONS = {"informações adicionais", "endereço", "e-mail", "telefones"}
DJEN_DATE = re.compile(r"veicula[çc][ãa]o no DJEN:\s*(\d{2}/\d{2}/\d{4})", re.I)
TOKEN = re.compile(r"[0-9a-fA-F]{16,512}")
FILE_LINK = re.compile(r"arquivo\.do\?_tj=([0-9a-fA-F]{16,512})$")
FILE_LABEL = re.compile(r"^(\d+)\.(\d+)\s*Arquivo:\s*(.*)$", re.S)


DOCUMENT_ID = re.compile(r"(\d{1,6})(\d{3})")


def document_id(sequence, item):
    """A numeric id for file ``<sequence>.<item>``: the sequence followed by the item in three digits."""
    if not (sequence.isdigit() and item.isdigit() and 0 < int(item) < 1000):
        raise base.ProjudiParseError("Projudi file label has an unexpected shape")
    return f"{int(sequence)}{int(item):03d}"


def parse_process_page(html, number):
    """Case fields and movements of a TJAM ``processo.do`` page, with each movement's file-list address."""
    page = legacy.soup(html)
    if number not in clean(page):
        raise ValueError("Process not found or not accessible to this account")
    fields = {}
    for label in page.select("td.label"):
        value = label.find_next_sibling("td")
        name = clean(label).rstrip(":")
        if value is not None and name and name not in fields and len(fields) < 20:
            fields[name] = clean(value)
        if name == "Nível de Sigilo":
            break
    scripts = {source: path for path, source in FILES_SCRIPT.findall(html)}
    movements, files = [], {}
    for row in page.select('tr[id^="mov"]'):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 5:
            continue
        sequence = clean(cells[1])
        moment = clean(cells[2]).split()
        anchor = row.find("a", class_=FILES_LINK)
        source = next(
            (c for c in (anchor.get_attribute_list("class") if anchor else []) if c.startswith("linkArquivos")), None
        )
        if sequence.isdigit() and source in scripts:
            files[sequence] = scripts[source]
        movements.append(
            {
                "sequence": sequence,
                "movementId": sequence if sequence.isdigit() else "",
                "description": clean(cells[3]),
                "date": moment[0] if moment else "",
                "time": moment[1] if len(moment) > 1 else "",
                "user": clean(cells[4]),
                "hasFiles": sequence in files,
            }
        )
    if not movements and "registro(s) encontrado(s)" not in clean(page):
        raise base.ProjudiParseError("TJAM process page has no movements table")
    return {"number": number, "fields": fields, "movements": movements}, files


def intimation_sources(html):
    """``{sequence: path}`` of the movements whose row has the "Intimações" expander (``movimentacao.do``)."""
    scripts = {source: path for path, source in INTIMATIONS_SCRIPT.findall(html)}
    sources = {}
    for row in legacy.soup(html).select('tr[id^="mov"]'):
        cells = row.find_all("td", recursive=False)
        anchor = row.find("a", class_=INTIMATIONS_LINK)
        source = next(
            (c for c in (anchor.get_attribute_list("class") if anchor else []) if INTIMATIONS_LINK.match(c)), None
        )
        sequence = clean(cells[1]) if len(cells) > 1 else ""
        if sequence.isdigit() and source in scripts:
            sources[sequence] = scripts[source]
    return sources


def table_rows(table, columns):
    """``[(tr, item)]`` of a ``resultTable``: each row as a dict of the ``columns`` (normalized header -> key), "-"
    read as empty; rows with another cell count (details, "Nenhum registro encontrado") are skipped."""
    headers = [_key(clean(cell)) for cell in _headers(table)]
    rows = []
    for row in (table.find("tbody") or table).find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(headers):
            continue
        item = {
            columns[header]: "" if clean(cell) == "-" else clean(cell)
            for header, cell in zip(headers, cells, strict=True)
            if header in columns
        }
        if any(item.values()):
            rows.append((row, item))
    return rows


def parse_movement_intimations(html):
    """A movement's intimações: recipient, deadline, how it was sent, reading date (``leituraAutomatica`` when the
    system read it), decurso, status and the DJEN date. The reader's name is left out."""
    table = legacy.soup(html).find("table", class_="resultTable")
    if table is None:
        raise base.ProjudiParseError("Projudi movement intimações have no result table")
    items = []
    for row, item in table_rows(table, MOVEMENT_INTIMATION_COLUMNS):
        djen = next((DJEN_DATE.search(img["title"]) for img in row.find_all("img", title=DJEN_DATE)), None)
        item["djen"] = djen.group(1) if djen else ""
        item["leituraAutomatica"] = "leitura automática" in clean(row).casefold()
        items.append(item)
    return items


def tab_fields(html):
    """``{label: value}`` of the one process tab a tab POST answers (``div#tabprefixN``)."""
    tab = legacy.soup(html).find(id=re.compile(r"^tabprefix\d+$"))
    return _labels(tab) if tab is not None else {}


def _labels(node):
    fields = {}
    for label in node.select("td.label"):
        value = label.find_next_sibling("td")
        name = clean(label).rstrip(":").strip()
        if value is not None and name and clean(value) and name not in fields and len(fields) < 40:
            fields[name] = clean(value)
    return fields


def parse_appeal_page(html):
    """What a 2º grau ``recurso.do`` page holds besides its header and movements (every tab is on the page): the
    general data (dates, origin, value), the parties by role (names and lawyers only), the recurso's own intimações,
    its sessions (with the judgment result) and its DJEN publications."""
    page = legacy.soup(html)
    general = page.find(id="tabprefix0")
    result = {"fields": _labels(general) if general is not None else {}, "parties": []}
    tables = [
        (table, {_key(clean(h)) for h in _headers(table)}) for table in page.find_all("table", class_="resultTable")
    ]
    for key, columns in APPEAL_TABLES.items():
        table = next((table for table, headers in tables if set(columns) <= headers), None)
        result[key] = [item for _row, item in table_rows(table, columns)] if table is not None else []
    parties = page.find(id="tabprefix1")
    for table in parties.find_all("table", class_="resultTable") if parties is not None else []:
        headers = [clean(cell) for cell in _headers(table)]
        if "Nome" not in headers or "Advogados" not in headers:
            continue
        role = next(
            (
                clean(heading)
                for heading in table.find_all_previous(["legend", "h4"])
                if clean(heading).casefold() not in PARTY_SECTIONS
            ),
            "",
        )
        for row in (table.find("tbody") or table).find_all("tr", recursive=False):
            cells = row.find_all("td", recursive=False)
            if len(cells) != len(headers) or not clean(cells[headers.index("Nome")]):
                continue
            lawyers = clean(cells[headers.index("Advogados")])
            result["parties"].append(
                {
                    "role": role,
                    "name": clean(cells[headers.index("Nome")]),
                    "lawyers": "" if lawyers == "Parte sem advogado" else lawyers,
                }
            )
    return result


def parse_parties(html):
    """``[{role, name, lawyers}]`` of the ``tabPartes`` tab. Documents, RG and addresses are left out."""
    tab = legacy.soup(html).find(id="tabprefix2")
    parties = []
    for heading in tab.find_all("h4") if tab is not None else []:
        table = heading.find_next_sibling("table")
        if table is None or "resultTable" not in (table.get("class") or []):
            continue
        for row in table.select("tbody > tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) >= 6 and row.find("img", id=re.compile(r"^icon")):
                lawyers = clean(cells[5])
                parties.append(
                    {
                        "role": clean(heading),
                        "name": clean(cells[1]),
                        "lawyers": "" if lawyers == "Parte sem advogado" else lawyers,
                    }
                )
    return parties


def parse_movement_files(html, sequence):
    """Files of one movement: ``[{id, label, description, signer, name, hash}]`` (``hash`` is the download token)."""
    files = []
    for row in legacy.soup(html).find_all("tr"):
        cells = row.find_all("td", recursive=False)
        link = row.find("a", href=re.compile(r"arquivo\.do\?_tj="))
        if not cells or link is None:
            continue
        label = FILE_LABEL.match(clean(cells[0]))
        token = FILE_LINK.search(legacy.strip_path_params(cast(str, link["href"])))
        if label is None or token is None or label.group(1) != sequence:
            raise base.ProjudiParseError("TJAM movement file row has an unexpected shape")
        signer = next((clean(c).removeprefix("Ass.:").strip() for c in cells if clean(c).startswith("Ass.:")), "")
        files.append(
            {
                "id": document_id(label.group(1), label.group(2)),
                "label": f"{label.group(1)}.{label.group(2)}",
                "description": label.group(3).strip(),
                "signer": signer,
                "name": clean(link),
                "hash": token.group(1),
            }
        )
    return files
