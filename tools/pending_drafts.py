"""Amostra sanitizada de Não Protocolados. Execute no escopo do cofre hospedado, como operador."""

import argparse
import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.eproc import client as eproc_client
from jurisync.connectors.eproc.filing import catalog as eproc_catalog
from jurisync.connectors.eproc.filing.client import DraftSession, Page, Pending, _persisted_party, party_columns
from jurisync.connectors.eproc.filing.profile import profile_for as eproc_profile
from jurisync.connectors.eproc.server import sessions as eproc_sessions
from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.auth.certificate import CertificateChallengeMissing
from jurisync.connectors.pje.auth.record import logged_in_holder
from jurisync.connectors.pje.filing import catalog as jsf_catalog
from jurisync.connectors.pje.filing.author import RADIO
from jurisync.connectors.pje.filing.characteristics import FORM, TAB, claim_amount
from jurisync.connectors.pje.filing.flat import flat_of, read_flat
from jurisync.connectors.pje.filing.parsing import (
    AUTHOR_ROLES,
    associated_codes,
    data_rows,
    document_listing,
    last_text,
    normalized,
    party_grid,
    party_of,
    pending_page,
    priority_labels,
    remote_classification,
    subject_rows,
)
from jurisync.connectors.pje.filing.parties import POLES
from jurisync.connectors.pje.filing.profiles import TRF5_COMBOS, has_profile, profile_for
from jurisync.connectors.pje.filing.run import new_login
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport, ReadOnlyViolation
from jurisync.connectors.pje.kz_filing import catalog as kz_catalog
from jurisync.connectors.pje.kz_filing.adapter import _rows, _tax_id
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.server import sessions as pje_sessions
from jurisync.core.errors import NotFound, PortalError, describe
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.filing.catalog import PortalCatalog
from jurisync.core.session_pool import EXPLANATIONS, LoginDeferred, SessionExpired, login_reason
from jurisync.hosted import access
from jurisync.hosted.cli import open_store, open_vault, require_existing

UNKNOWN = "desconhecido"
OTHER = "outra opção"
MAX_DRAFTS = 30
TABS = frozenset({"form", "assunto", "tabPartes", TAB, "informativo"})
PARTY_COMPONENTS = frozenset({"enderecoUsuario_shifted", *(pole[4] for pole in POLES.values())})
JSF_WRITE = re.compile(r"inclu|salv|grav|remov|exclu|assin|protocolar|alter|delet|cadast|confirm", re.I)
ID_COMPONENT = re.compile(r"[\w:-]{1,160}", re.ASCII)
FLAGS = ("justica_gratuita", "tutela_liminar", "segredo_justica", "juizo_100_digital")
REPRESENTATIVES = {
    "advogado": "advogado",
    "advogada": "advogado",
    "representante": "representante legal",
    "representante legal": "representante legal",
    "tutor": "tutor",
    "curador": "curador",
    "procurador": "procurador",
    "defensor publico": "defensor público",
}
PARTY_ROLES = frozenset(
    {
        *AUTHOR_ROLES,
        "RÉU",
        "RÉ",
        "REQUERIDO",
        "RECLAMADO",
        "RECORRENTE",
        "RECORRIDO",
        "APELANTE",
        "APELADO",
        "EXECUTADO",
        "IMPETRADO",
        "AUTORIDADE COATORA",
        "LITISCONSORTE",
        "TERCEIRO INTERESSADO",
        "INTERESSADO",
        "FISCAL DA LEI",
        "MENOR",
        "INCAPAZ",
        "TESTEMUNHA",
        "PERITO",
        "AGRAVANTE",
        "AGRAVADO",
    }
)
DOC_TYPES = frozenset(
    {
        "Petição Inicial",
        "Inicial",
        "Outros",
        "Procuração",
        "Documento de Identificação",
        "Comprovante de Residência",
        "Documento Diverso",
        "Documentos Diversos",
        "Contracheque",
        "Carteira de Trabalho e Previdência Social (CTPS)",
        "Contrato",
        "Declaração de Hipossuficiência",
        "Substabelecimento",
        "Sentença",
        "Decisão",
        "Acórdão",
        "Contestação",
        "Prova Documental",
        "Comprovante",
        "Anexo",
        "Petição",
        "Documentação",
        "Outros Documentos",
    }
)
UFS = frozenset(
    [
        "AC",
        "AL",
        "AM",
        "AP",
        "BA",
        "CE",
        "DF",
        "ES",
        "GO",
        "MA",
        "MG",
        "MS",
        "MT",
        "PA",
        "PB",
        "PE",
        "PI",
        "PR",
        "RJ",
        "RN",
        "RO",
        "RR",
        "RS",
        "SC",
        "SE",
        "SP",
        "TO",
    ]
)
UF_NAMES = {
    "bahia": "BA",
    "ceara": "CE",
    "distrito federal": "DF",
    "pernambuco": "PE",
    "rio grande do norte": "RN",
    "tocantins": "TO",
}
INITIAL = re.compile(r"(?:peticao )?inicial(?:\s*[-–(].*)?")
PRIORITIES = frozenset({"Idoso", "Pessoa com Deficiência", "Doença Grave", "Idoso acima de 80 anos"})
# Prefixes used by the local preparation experiments. Match the whole prefix at the start of document metadata.
TEST_DOCUMENT = re.compile(r"^(?:jurisync[-_ ]teste|teste[-_ ]jurisync|teste[-_ ]fict[ií]cio)(?:\b|[_-])", re.I)


class SurveyPje(PjeTransport):
    """The only postbacks allowed by the survey are tab switches and the pending list's own slider."""

    def check_url(self, url: str, *, upload: bool = False) -> str:
        checked = super().check_url(url, upload=upload)
        parts = urlsplit(checked)
        if upload or parts.path == urlsplit(self.register_url).path:
            raise ReadOnlyViolation("A auditoria só abre Não Protocolados e o editor do rascunho.")
        if set(parse_qs(parts.query, keep_blank_values=True)) - {"idProcesso", "id", "tab", "ca", "cid"}:
            raise ReadOnlyViolation("A auditoria recusou parâmetros fora do link do editor.")
        return checked

    def post(self, url, data, *, read, redirect=False):
        body = dict(data)
        actions = {
            key: value
            for key, value in body.items()
            if key not in {"AJAXREQUEST", "javax.faces.ViewState", "AJAX:EVENTS_COUNT"}
        }
        tab = actions.get("ajaxSingle")
        if (
            not read
            or redirect
            or url != self.update_url
            or tab not in TABS
            or actions != {tab: tab, "ajaxSingle": tab}
            or body.get("AJAXREQUEST") != "_viewRoot"
        ):
            raise ReadOnlyViolation("A auditoria recusou a ação JSF.")
        return super().post(url, body, read=True)

    def read_component(self, control, *, expected: str) -> str:
        """Open a known party modal or its address tab using only the named component."""
        form = control.find_parent("form")
        ident = str(control.get("id") or "")
        form_id = str(form.get("id") or "") if form is not None else ""
        if not (
            expected in PARTY_COMPONENTS
            and ident.endswith(f":{expected}")
            and ID_COMPONENT.fullmatch(ident)
            and ID_COMPONENT.fullmatch(form_id)
        ):
            raise ReadOnlyViolation("O PJe não identificou o controle de leitura da parte.")
        try:
            container, action = jsf.ajax_event(control)
        except RuntimeError:
            raise ReadOnlyViolation("O PJe não apresentou um postback de leitura da parte.") from None
        trigger = ident.removesuffix("_shifted")
        if (
            action not in ({ident: ident}, {trigger: trigger}, {trigger: trigger, "ajaxSingle": trigger})
            or JSF_WRITE.search(trigger)
            or not ID_COMPONENT.fullmatch(container)
        ):
            raise ReadOnlyViolation("A auditoria recusou o postback de leitura da parte.")
        return super().post(
            self.update_url,
            {
                "AJAXREQUEST": container,
                form_id: form_id,
                **action,
                "javax.faces.ViewState": self.state or "",
                "AJAX:EVENTS_COUNT": "1",
            },
            read=True,
        )

    def next_page(self, html: str, page: int) -> str:
        listing = pending_page(html, urlsplit(self.update_url).path)
        slider = listing.slider
        if (
            slider is None
            or not slider.page < page <= slider.pages
            or not all(ID_COMPONENT.fullmatch(part) for part in (slider.field, slider.form, slider.action))
            or JSF_WRITE.search(slider.action)
            or not slider.field.startswith(f"{slider.form}:")
            or not slider.action.startswith(f"{slider.form}:")
        ):
            raise ReadOnlyViolation("A auditoria recusou a paginação JSF.")
        return super().post(
            self.pending_url,
            {
                "AJAXREQUEST": "_viewRoot",
                slider.form: slider.form,
                slider.field: str(page),
                slider.action: slider.action,
                "javax.faces.ViewState": self.state or "",
                "AJAX:EVENTS_COUNT": "1",
            },
            read=True,
        )


@dataclass
class Sample:
    patterns: set[tuple[str, str]] = field(default_factory=set)
    is_test: bool = False
    test_candidate: bool = False
    listed_date: str | None = None

    def add(self, key: str, value: str | int | None) -> None:
        self.patterns.add((key, str(value) if value is not None else UNKNOWN))


class Categories:
    def __init__(self, catalogue: PortalCatalog) -> None:
        self.fields = {item.id: item for item in catalogue.fields}

    def label(self, field_id: str, value: object, extra: Iterable[str] = ()) -> str:
        if value in (None, ""):
            return UNKNOWN
        spec = self.fields.get(field_id)
        known = set(extra)
        if spec is not None:
            known.update(spec.options)
            if spec.observed_options is not None:
                known.update(option for group in spec.observed_options.by_dependency.values() for option in group)
        return next((label for label in sorted(known) if normalized(label) == normalized(str(value))), OTHER)


def domain_code(value: object, *, maximum: int = 8) -> str | None:
    rendered = str(value)
    return rendered if re.fullmatch(rf"[0-9]{{1,{maximum}}}", rendered) else None


def bool_label(value: object) -> str:
    return {"true": "sim", "false": "não", "sim": "sim", "nao": "não", "s": "sim", "n": "não"}.get(
        normalized(str(value)), UNKNOWN
    )


def amount_band(value: object) -> str:
    if value is None:
        return UNKNOWN
    raw = claim_amount(str(value))
    if not raw:
        return "em branco"
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return UNKNOWN
    if not amount.is_finite() or amount < 0:
        return UNKNOWN
    if amount == 0:
        return "zero"
    for ceiling, band in ((1_000, "até R$ 1 mil"), (10_000, "R$ 1–10 mil"), (100_000, "R$ 10–100 mil")):
        if amount <= ceiling:
            return band
    return "acima de R$ 100 mil"


def jurisdiction_uf(value: object, *, fallback: str = UNKNOWN) -> str:
    label = str(value or "").strip()
    if label in UFS:
        return label
    suffix = re.search(r"(?:[-/(]\s*([A-Z]{2})\)?$|^([A-Z]{2})\s*/)", label)
    if suffix:
        uf = suffix[1] or suffix[2]
        if uf in UFS:
            return uf
    return UF_NAMES.get(normalized(label).removeprefix("secao judiciaria da "), fallback)


def draft_date(value: object) -> str | None:
    value = str(value or "").strip()
    try:
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}(?: \d{2}:\d{2}(?::\d{2})?)?", value):
            return datetime.fromisoformat(f"{value[6:10]}-{value[3:5]}-{value[:2]}{value[10:]}").isoformat()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T][\d:.+Z-]+)?", value):
            return datetime.fromisoformat(value).replace(tzinfo=None).isoformat()
    except ValueError:
        pass
    return None


def shown_date(node: Any) -> str | None:
    for cell in node.select("time[datetime], td[data-label], td[headers], td"):
        if found := draft_date(cell.get("datetime") or cell.get_text(strip=True)):
            return found
    return None


def jsf_characteristics(sample: Sample, html: str, categories: Categories) -> None:
    fields = jsf.form_fields(html, FORM) if BeautifulSoup(html, "html.parser").find(id=FORM) else {}
    for key, suffix in zip(FLAGS[:2], ("justicaGratuitaSelectOneRadio", "tutelaLiminarSelectOneRadio"), strict=True):
        sample.add(
            f"processo.{key}", bool_label(next((v for k, v in fields.items() if k.endswith(f":{suffix}")), None))
        )
    for key in FLAGS[2:]:
        found = read_flat(html, flat_of(f"processo.{key}"))
        sample.add(f"processo.{key}", bool_label(found[0]) if found else UNKNOWN)
    amount = next((v for k, v in fields.items() if k.endswith(":valorCausa")), None)
    sample.add("processo.valor_causa", amount_band(amount))
    priorities = priority_labels(html)
    if not priorities or not priorities[1]:
        sample.add("processo.prioridades", None)
    elif not priorities[0]:
        sample.add("processo.prioridades", "nenhuma")
    else:
        for label in priorities[0]:
            sample.add("processo.prioridades", categories.label("processo.prioridades", label, PRIORITIES))


def jsf_parties(sample: Sample, html: str, categories: Categories, holder: str | None) -> None:
    complete, total, own_author, representatives = True, 0, False, 0
    soup = BeautifulSoup(html, "html.parser")
    for pole, (panel, *_) in POLES.items():
        grid = party_grid(html, panel)
        if grid is None or not grid.complete:
            sample.add(f"{pole}.partes", None)
            complete = False
        if grid is None:
            continue
        parties = 0
        area = soup.find(id=panel)
        tables = area.find_all("table", id=re.compile(r"^gridPartes\w*List$")) if area else []
        raw_rows = [tr for table in tables for tr in data_rows(table)]
        representatives_in_pole = 0
        for raw in raw_rows:
            row = party_of(raw)
            if row is None:
                continue
            role = normalized(row.role)
            if role in REPRESENTATIVES:
                representatives += 1
                representatives_in_pole += 1
                sample.add(f"{pole}.representante", REPRESENTATIVES[role])
                continue
            parties += 1
            own_author |= bool(pole == "ativo" and holder and row.tax_id == holder and row.role in AUTHOR_ROLES)
            procuradoria = bool(re.search(r"\)\s+Procuradoria\b", last_text(raw), re.I))
            kind = (
                "ente/autoridade"
                if role in {"autoridade coatora", "fiscal da lei"} or procuradoria
                else "pessoa física"
                if len(row.tax_id) == 11 or row.document_kind in {"PASSAPORTE", "RG"}
                else "pessoa jurídica/ente"
                if len(row.tax_id) == 14
                else UNKNOWN
            )
            field_id = f"parte.papel_polo_{pole}" if pole != "outros" else "parte.papel_outros"
            label = categories.label(field_id, row.role, PARTY_ROLES)
            sample.add(f"{pole}.tipo e papel", f"{kind} · {label}")
            if procuradoria:
                representatives += 1
                representatives_in_pole += 1
                sample.add(f"{pole}.representante", "procuradoria")
        total += parties
        if grid.complete:
            sample.add(f"{pole}.partes", parties)
        if parties and not representatives_in_pole and grid.complete:
            sample.add(f"{pole}.representante", "nenhum na grade")
    sample.test_candidate = complete and total == 1 and own_author and representatives == 0


def jsf_addresses(t: SurveyPje, draft: DraftRef, html: str, sample: Sample) -> None:
    current = html
    for pole, (panel, _, _, _, edit) in POLES.items():
        count = next((v for k, v in sample.patterns if k == f"{pole}.partes"), UNKNOWN)
        if not count.isdigit() or count == "0":
            continue
        selector = f'#{panel} a[id$=":{edit}"][onclick]'
        links = [
            link
            for link in BeautifulSoup(html, "html.parser").select(selector)
            if (row := link.find_parent("tr")) is not None
            and (party := party_of(row)) is not None
            and normalized(party.role) not in REPRESENTATIVES
        ]
        if len(links) < int(count):
            sample.add(f"{pole}.endereço", None)
        for link in links:
            if not current:
                current = t.open_tab(draft, "tabPartes", fresh_view=True)
            control = BeautifulSoup(current, "html.parser").find(id=link["id"])
            if control is None:
                sample.add(f"{pole}.endereço", None)
                continue
            current = ""
            try:
                address = BeautifulSoup(t.read_component(control, expected=edit), "html.parser")
                tab = address.select_one('table[id$=":enderecoUsuario_shifted"][onclick]')
                if tab is not None:
                    address = BeautifulSoup(t.read_component(tab, expected="enderecoUsuario_shifted"), "html.parser")
            except ReadOnlyViolation:
                sample.add(f"{pole}.endereço", None)
                continue
            grid = address.select_one('table[id$="enderecoGridTabList"]')
            if grid is None:
                sample.add(f"{pole}.endereço", None)
                continue
            rows = data_rows(grid)
            markers = [row.find("img", src=RADIO) for row in rows]
            selected = any(img is not None and "uncheck" not in str(img.get("src")) for img in markers)
            sample.add(f"{pole}.endereço", "sim" if selected else "não" if all(markers) else None)


def jsf_sample(t: SurveyPje, draft: DraftRef, categories: Categories, listed_date: str | None) -> Sample:
    result = Sample(listed_date=listed_date)
    t.bind(draft.id)
    t.reuse_draft_view = True
    combos = (
        profile_for(t.portal.key).remote_combos
        if has_profile(t.portal.key)
        else tuple((key, suffix) for key, suffix, _, _ in TRF5_COMBOS)
    )
    initial = t.open_tab(draft, "form")
    field_ids = {"area": "materia", "jurisdiction": "jurisdicao", "judicial_class": "classe"}
    for key, suffix in combos:
        field_id = field_ids[key]
        found = remote_classification(initial, ((key, suffix),)) or {}
        value = found.get(key)
        code = re.search(r"\(([0-9]{1,6})\)$", value or "") if field_id == "classe" else None
        if field_id == "jurisdicao":
            result.add(
                "processo.jurisdicao",
                jurisdiction_uf(value, fallback={"tjba": "BA", "tjdft": "DF"}.get(t.portal.key.split("-")[0], UNKNOWN)),
            )
        else:
            result.add(f"processo.{field_id}", code[1] if code else categories.label(f"processo.{field_id}", value))
    subjects = t.open_tab(draft, "assunto")
    if BeautifulSoup(subjects, "html.parser").find(id="l_processoAssuntoListList") is None:
        result.add("processo.assuntos", None)
    else:
        codes, complete = associated_codes(subjects)
        table = BeautifulSoup(subjects, "html.parser").find(id="l_processoAssuntoListList")
        for _, code, _, principal in subject_rows(table):
            result.add("assunto principal" if principal else "assunto adicional", domain_code(code))
        result.add("processo.assuntos", len(codes) if complete else None)
    # TRF1 can return only the lawyer after a tab switch from Assuntos.
    parties = t.open_tab(draft, "tabPartes", fresh_view=True)
    jsf_parties(result, parties, categories, logged_in_holder(t.session))
    jsf_addresses(t, draft, parties, result)
    jsf_characteristics(result, t.open_tab(draft, TAB, fresh_view=True), categories)
    documents = t.open_tab(draft, "informativo")
    if BeautifulSoup(documents, "html.parser").find(id="processoDocumentoGridList") is None:
        result.add("documentos", None)
        result.add("documento principal", None)
        return result
    listing = document_listing(documents)
    result.is_test = (
        listing.complete
        and bool(listing.rows)
        and all(TEST_DOCUMENT.match(row.name or row.description) for row in listing.rows)
    )
    result.add("documentos", len(listing.rows) if listing.complete else None)
    types = [categories.label("documento.tipo", row.doc_type, DOC_TYPES) for row in listing.rows]
    for kind, count in Counter(types).items():
        result.add("documento.tipo", f"{kind} × {count}")
    principal = any(INITIAL.fullmatch(normalized(doc.doc_type)) for doc in listing.rows)
    result.add("documento principal", "sim" if principal else "não" if listing.complete else None)
    return result


def kz_sample(api: KzFilingApi, listed: dict, categories: Categories, initial_type: int | None = None) -> Sample:
    draft = str(listed["id"])
    process = api.process(draft)
    result = Sample(listed_date=kz_date(listed) or draft_date(process.get("dataInicio")))
    area = process.get("materia") or listed.get("materia")
    result.add("processo.materia", domain_code(area.get("id") if isinstance(area, dict) else area))
    result.add("processo.classe", domain_code((process.get("classeJudicial") or {}).get("codigo")))
    result.add("processo.jurisdicao", jurisdiction_uf((process.get("jurisdicao") or {}).get("estado")))
    for field_id, key in zip(
        FLAGS, ("justicaGratuita", "tutelaOuLiminar", "segredoDeJustica", "juizoDigital"), strict=True
    ):
        result.add(f"processo.{field_id}", bool_label(process.get(key)))
    result.add("processo.valor_causa", amount_band(process.get("valorDaCausa")))
    priorities = api.draft_priorities(draft)
    for priority in priorities:
        entry = priority.get("prioridadeProcessual") or {}
        result.add("processo.prioridades", categories.label("processo.prioridades", entry.get("descricao"), PRIORITIES))
    if not priorities:
        result.add("processo.prioridades", "nenhuma")
    subjects = api.draft_subjects(draft)
    for subject in subjects:
        code = domain_code((subject.get("assunto") or {}).get("codigo"))
        principal = subject.get("principal")
        result.add(
            "assunto principal" if principal is True else "assunto adicional" if principal is False else "assunto", code
        )
    result.add("processo.assuntos", len(subjects))
    parties = api.parties(draft)
    for pole in ("ativo", "passivo", "outros"):
        rows = _rows(parties, pole.upper())
        result.add(f"{pole}.partes", len(rows))
        for row in rows:
            document = _tax_id(row)
            kind = (
                "ente/autoridade"
                if row.get("autoridade") is True or row.get("entePublico") is True
                else "pessoa física"
                if len(document) == 11 or row.get("pessoaFisica")
                else "pessoa jurídica"
                if len(document) == 14 or row.get("pessoaJuridica")
                else UNKNOWN
            )
            role = domain_code(row.get("idTipoParte"), maximum=5)
            result.add(f"{pole}.tipo e papel", f"{kind} · {role or UNKNOWN}")
            reps = row.get("representantes", [])
            active = (
                [rep for rep in reps if isinstance(rep, dict) and rep.get("status", "A") == "A"]
                if isinstance(reps, list)
                else []
            )
            for rep in active:
                result.add(f"{pole}.representante", REPRESENTATIVES.get(normalized(str(rep.get("tipo"))), OTHER))
            if not active:
                result.add(f"{pole}.representante", "nenhum" if isinstance(reps, list) else None)
            address = row.get("idEndereco") or (row.get("endereco") or {}).get("id")
            address_known = bool(address) or "idEndereco" in row or row.get("enderecoDesconhecido") is True
            if not address_known and (party_id := row.get("id")) and str(party_id).isdigit():
                address = api.party_address(draft, int(party_id))
                address_known = True
            result.add(f"{pole}.endereço", "sim" if address else "não" if address_known else None)
    main = api.main_draft_document(draft) or listed.get("peticaoInicial")
    docs = api.documents(draft)
    if isinstance(main, dict) and main:
        docs = [*docs, *(main.get("anexos") or []), main]
    else:
        main = None
    seen = set()
    unique = []
    for doc in docs:
        if not isinstance(doc, dict) or doc.get("ativo") is False:
            continue
        ident = str(doc["id"]) if doc.get("id") is not None else None
        if ident is None or ident not in seen:
            unique.append(doc)
        if ident is not None:
            seen.add(ident)
    docs = unique
    result.is_test = bool(docs) and all(TEST_DOCUMENT.match(str(doc.get("titulo") or "")) for doc in docs)
    result.add("documentos", len(docs))
    types = Counter(domain_code(doc.get("idTipoDocumento") or doc.get("idTipo")) for doc in docs)
    principal = (
        bool(main and main.get("ativo") is not False)
        or str(initial_type) in types
        or any(
            INITIAL.fullmatch(normalized(str(doc.get("tipo") or ""))) or doc.get("idDocumentoPrincipal") for doc in docs
        )
    )
    result.add("documento principal", "sim" if principal else "não" if initial_type or not docs else None)
    for kind, count in types.items():
        result.add("documento.tipo", f"{kind or UNKNOWN} × {count}")
    return result


def eproc_sample(session: DraftSession, pending: Pending, categories: Categories) -> Sample:
    result = Sample(listed_date=shown_date(pending.row) if pending else None)
    page = session.open_pending(pending)
    for field_id, control in session.profile.classification:
        node = page.soup.select_one(f"#{control} option[selected]")
        picked = node.get_text(" ", strip=True) if node else None
        key = f"processo.{field_id}"
        if field_id == "jurisdicao":
            result.add(key, jurisdiction_uf(picked, fallback=session.profile.portal.rsplit("-", 1)[-1].upper()))
        else:
            result.add(key, categories.label(key, picked))
        if field_id == "sigilo":
            level = normalized(picked or "")
            result.add(
                "processo.segredo_justica", "não" if level.startswith("sem sigilo") else "sim" if level else None
            )
    amount = page.soup.select_one("#txtValorCausa")
    result.add("processo.valor_causa", amount_band(amount.get("value") if amount else None))
    for key in (
        *(f"processo.{key}" for key in FLAGS if key != "segredo_justica"),
        "processo.prioridades",
        "outros.partes",
    ):
        result.add(key, None)
    profile = session.profile
    sections = {}
    current = page
    for stage in (profile.subjects, profile.authors, profile.defendants, profile.documents):
        opened = session.pending_section(current, stage)
        if opened is None and current is not page:
            opened = session.pending_section(page, stage)
        if opened is not None:
            sections[stage] = current = opened
    fields = sections.get(profile.subjects, page).soup.select_one("#hdnListaAssuntos")
    subjects = str(fields.get("value") or "").split("±") if fields else []
    if subjects and len(subjects) % 8 == 0:
        for index in range(0, len(subjects), 8):
            _, principal, _, _, _, code, _, _ = subjects[index : index + 8]
            result.add("assunto principal" if principal == "Sim" else "assunto adicional", domain_code(code))
        result.add("processo.assuntos", len(subjects) // 8)
    else:
        result.add("processo.assuntos", None)
    for pole, stage in (("ativo", profile.authors), ("passivo", profile.defendants)):
        eproc_parties(result, sections.get(stage), session, pole, categories)
    grid = sections.get(profile.documents, page).soup.select_one("#tbDocumentosCadastradas")
    docs = grid.select('input[id^="hdnTipoArquivo_"]') if grid else []
    types = {value: name for name, value in profile.document_types}
    kinds = Counter(types.get(str(doc.get("value")), OTHER) for doc in docs)
    for kind, count in kinds.items():
        result.add("documento.tipo", f"{kind} × {count}")
    result.add("documentos", len(docs) if grid else None)
    result.add("documento principal", "sim" if "PETIÇÃO INICIAL" in kinds else "não" if grid else None)
    return result


def eproc_parties(sample: Sample, page: Page | None, session: DraftSession, pole: str, categories: Categories) -> None:
    form = page.soup.select_one(session.profile.parties_form) if page else None
    try:
        records = _persisted_party(page, form).split("±") if page is not None and form is not None else []
    except FilingNeedsHuman:
        records = []
    if not records or len(records) % len(party_columns(session.profile)):
        sample.add(f"{pole}.partes", None)
        return
    sample.add(f"{pole}.partes", len(records) // len(party_columns(session.profile)))
    for start in range(0, len(records), len(party_columns(session.profile))):
        row = records[start : start + len(party_columns(session.profile))]
        kind = {"PF": "pessoa física", "PJ": "pessoa jurídica", "ENT": "ente/autoridade"}.get(row[1], UNKNOWN)
        role = categories.label(f"parte.papel_polo_{pole}", row[6], PARTY_ROLES)
        sample.add(f"{pole}.tipo e papel", f"{kind} · {role}")
        representative = REPRESENTATIVES.get(normalized(row[11]), UNKNOWN)
        sample.add(f"{pole}.representante", representative)
        sample.add(f"{pole}.endereço", None)
        if pole == "ativo":
            sample.add("ativo.gratuidade", bool_label(row[16]))


def jsf_list(t: SurveyPje, limit: int | None) -> tuple[list[tuple[DraftRef, str | None]], int, bool]:
    rows, seen, skipped = [], set(), 0
    html = t.get(t.pending_url)
    page = 1
    while True:
        parsed = pending_page(html, urlsplit(t.update_url).path)
        slider = parsed.slider
        if slider is not None and slider.page != page:
            raise Inconclusive("A página de Não Protocolados divergiu da solicitada.")
        skipped += parsed.unreadable + parsed.incident_rows
        for row in parsed.rows:
            if row.draft_id not in seen:
                seen.add(row.draft_id)
                rows.append((t.draft_ref(row.href, row.draft_id, issued=True), shown_date(row.row)))
        complete = slider is None or page == slider.pages
        if complete or limit is not None and len(rows) >= limit:
            rows.sort(key=lambda row: row[1] or "", reverse=True)
            return rows[:limit], skipped, complete and (limit is None or len(rows) <= limit)
        page += 1
        html = t.next_page(html, page)


def kz_date(row: dict) -> str | None:
    return draft_date(row.get("dataInicio") or row.get("dataCriacao") or row.get("criadoEm"))


def kz_list(api: KzFilingApi, limit: int | None) -> tuple[list[dict], int, bool]:
    rows: dict[str, dict] = {}
    skipped = 0
    size = limit or MAX_DRAFTS
    page = 1
    while True:
        listing = api.pending_page(page, size)
        before = len(rows)
        for row in listing.rows:
            ident = str(row.get("id"))
            if ident.isdigit():
                rows.setdefault(ident, row)
            else:
                skipped += 1
        complete = page >= listing.pages if listing.pages is not None else len(listing.rows) < size
        # Some installations may ignore pagina. Do not loop or mark a repeated page as complete.
        if listing.rows and len(rows) == before:
            complete = False
            break
        if complete or limit is not None and len(rows) >= limit:
            break
        page += 1
    found = sorted(rows.values(), key=lambda row: kz_date(row) or "", reverse=True)
    return found[:limit], skipped, complete and (limit is None or len(found) <= limit)


def aggregate(rows: Iterable[Callable[[], Sample]], *, complete: bool, skipped: int = 0, special: bool = False) -> dict:
    patterns: Counter[tuple[str, str]] = Counter()
    errors: Counter[str] = Counter()
    test, read = 0, 0
    dates, confirmed = [], []
    for read_row in rows:
        try:
            sample = read_row()
        except SessionExpired:
            errors["sessão expirada"] += 1
            complete = False
            break
        except Exception as error:  # noqa: BLE001 - diagnosticar sem imprimir resposta, URL ou traceback do portal
            errors[type(error).__name__] += 1
            continue
        read += 1
        if special and sample.test_candidate:
            when = sample.listed_date[:10] if sample.listed_date else None
            dates.append(when)
            if sample.is_test:
                confirmed.append(when)
        if sample.is_test:
            test += 1
        else:
            patterns.update(sample.patterns)
    return {
        "lidos": read,
        "teste_ou_candidato": test,
        "ignorados_na_lista": skipped,
        "lista_exaurida": complete,
        "falhas_leitura": dict(errors),
        "padrões": [[field, value, count] for (field, value), count in sorted(patterns.items())],
        **({"datas_candidatos_pr_190": dates, "datas_teste_pr_190": confirmed} if special else {}),
    }


def read_portal(tenant: str, key: str, session: Any, limit: int | None, opened_eproc=None) -> dict:
    config = portals.get(key)
    if opened_eproc is not None:
        categories = Categories(eproc_catalog.catalog_of(key))
        transport = DraftSession(eproc_profile(key), *opened_eproc, read_only=True)
        rows, complete = transport.pending_sample(limit)
        rows = sorted(rows, key=lambda row: shown_date(row.row) or "", reverse=True)
        return aggregate(
            (lambda row=row: eproc_sample(transport, row, categories) for row in rows),
            complete=complete,
        )
    if config.kz:
        categories = Categories(kz_catalog.build_catalog(key))
        api = KzFilingApi(session, key, read_only=True)
        rows, skipped, complete = kz_list(api, limit)
        initial_type = None
        if rows:
            try:
                initial_type = api.initial_petition_type()
            except (NotFound, PortalError):
                pass  # The saved document metadata can confirm the principal independently.
        return aggregate(
            (lambda row=row: kz_sample(api, row, categories, initial_type) for row in rows),
            complete=complete,
            skipped=skipped,
        )
    categories = Categories(jsf_catalog.build_catalog(key))
    t = SurveyPje(config, session)
    rows, skipped, complete = jsf_list(t, limit)
    return aggregate(
        (lambda ref=ref, when=when: jsf_sample(t, ref, categories, when) for ref, when in rows),
        complete=complete,
        skipped=skipped,
        special=(tenant, key) == ("wesley", "trf1-1g"),
    )


def portal_report(tenant: str, key: str, limit: int | None, *, source: Any) -> dict:
    config = portals.get(key)
    try:
        opened_eproc = eproc_sessions.fresh_login(key, eproc_client.authenticate) if config.system == "eproc" else None
        session = opened_eproc[0] if opened_eproc is not None else pje_sessions.fresh_login(key, new_login)
    except LoginDeferred as error:
        return {"login": "cota de recusas", "codigo": login_reason(error)}
    except Exception as error:  # noqa: BLE001 - classificar a falha sem registrar dados do login
        problem = describe(error)
        reason = login_reason(error)
        return {
            "login": reason,
            "codigo": problem.code if problem else "unexpected",
            "mensagem": str(error) if isinstance(error, CertificateChallengeMissing) else EXPLANATIONS[reason],
            **({"proximo_passo": problem.next_step} if problem else {}),
        }
    try:
        with redirect_stdout(source), redirect_stderr(source):
            summary = read_portal(tenant, key, session, limit, opened_eproc)
        return {"login": "ok", **summary}
    except Exception as error:  # noqa: BLE001 - erro sanitizado e isolado por portal
        problem = describe(error)
        return {"login": "ok", "erro_leitura": problem.code if problem else "unexpected"}
    finally:
        session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("portais", nargs="+")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--limite", type=int, choices=range(1, MAX_DRAFTS + 1), default=MAX_DRAFTS)
    selection.add_argument("--todos", action="store_true", help="Percorre toda a lista de Não Protocolados.")
    options = parser.parse_args()
    logging.disable(sys.maxsize)
    for key in options.portais:
        portals.get(key)
    store, vault = open_store(), open_vault()
    office = require_existing(store, options.tenant)
    values, files = vault.get(options.tenant)
    with open("/dev/null", "w", encoding="utf-8") as sink, access.stored_refusals(store, vault):
        with access.tenant_scope(office, values, files):
            for key in dict.fromkeys(options.portais):
                with redirect_stdout(sink), redirect_stderr(sink):
                    try:
                        result = portal_report(
                            options.tenant, key, None if options.todos else options.limite, source=sink
                        )
                    except Exception as error:  # noqa: BLE001 - falha na configuração ou no fechamento da sessão
                        result = {"erro_operador": type(error).__name__}
                sys.stdout.write(
                    json.dumps({"tenant": options.tenant, "portal": key, **result}, ensure_ascii=True) + "\n"
                )
                sys.stdout.flush()


if __name__ == "__main__":
    main()
