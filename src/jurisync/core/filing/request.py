"""The generic filing request ("pedido"): a portal's initial filing keyed by the ids of that portal's catalog.

The request is the same for every portal of every family; what each portal accepts comes from its catalog
(``core.filing.catalog``). A key ``k`` under ``processo`` is the catalog field ``processo.k``; under a party
(``partes[]``) it is ``parte.k`` (``endereco.k`` is ``parte.endereco.k``, a representative's ``k`` is
``representante.k``); under a document (``documentos[]``) it is ``documento.k``. A few keys are structural, not a
field of the form, and have no catalog id:

- ``parte.polo`` (``ativo``, ``passivo`` or ``outros``) and ``papel``, whose field depends on the pole
  (``parte.papel_polo_ativo``, ``parte.papel_polo_passivo``, ``parte.papel_outros``);
- a party's and a representative's ``nome``: the name the portal must show (it comes from the portal's own register
  and the Jurisync checks it, never types it);
- a public body's ``cnpj`` (``orgao_publico`` true): the CNPJ of the row the body's search must find (the catalog's
  ``parte.cnpj`` is the CNPJ typed for a legal person that is not a public body);
- a document's ``arquivo`` (its PDF, relative to the request's folder) and ``principal`` (the petition itself).

``check_request`` lists, in pt-BR, every problem of a request against a catalog, each naming the field id: a field the
portal does not have, a value of the wrong kind or format, an option the portal does not offer, a required field
missing, and a field the Jurisync does not fill yet (``pendente``). It never drops a value: a family's converter
refuses, with the reason, what a partial field does not cover.
"""

import json
import math
import re
import unicodedata
from collections.abc import Sequence, Set
from datetime import date
from difflib import SequenceMatcher
from functools import cache
from importlib.resources import files
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from jurisync.core.filing.catalog import MAX_GUIDE_OPTIONS, READ_ONLY, ROLE_FIELDS, CatalogField, PortalCatalog

PENDING_TEXT = "o Jurisync ainda não validou a gravação e a conferência deste campo"
MONEY = re.compile(r"\d+(?:\.\d{3})*,\d{2}")
TAX_ID = re.compile(r"[\d./ -]+")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
TAX_DIGITS = {"cpf": 11, "cnpj": 14, "cep": 8}
DEFAULT_OPTION_AGE_DAYS = 30


class Party(BaseModel):
    """A party: ``polo``, its ``endereco`` and ``representantes``; any other key is a ``parte.*`` field."""

    model_config = ConfigDict(extra="allow", strict=True, frozen=True, hide_input_in_errors=True)

    polo: Literal["ativo", "passivo", "outros"]
    endereco: dict[str, Any] | None = None
    representantes: list[dict[str, Any]] = Field(default_factory=list)

    def fields(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class Document(BaseModel):
    """A document: its PDF (``arquivo``) and whether it is the petition (``principal``); any other key is a
    ``documento.*`` field."""

    model_config = ConfigDict(extra="allow", strict=True, frozen=True, hide_input_in_errors=True)

    arquivo: str = Field(default="", min_length=1)
    principal: bool = False

    def fields(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class FilingRequest(BaseModel):
    """The generic request of an initial filing; its fields are checked against the portal's catalog
    (``check_request``), never against a fixed list here."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    portal: str = Field(min_length=1)
    processo: dict[str, Any] = Field(default_factory=dict)
    partes: list[Party] = Field(min_length=1)
    documentos: list[Document] = Field(default_factory=list)

    @model_validator(mode="after")
    def _json_values(self) -> "FilingRequest":
        _check_json(self.processo)
        for party in self.partes:
            _check_json(party.fields())
            _check_json(party.endereco)
            _check_json(party.representantes)
        for document in self.documentos:
            _check_json(document.fields())
        return self


def _check_json(value: Any) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _check_json(item)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _check_json(item)
        return
    raise ValueError("os campos do pedido aceitam somente valores JSON finitos")


def parse_request(data: Any) -> FilingRequest:
    """The request from its JSON; ``ValueError`` (pydantic's) when its shape is wrong."""
    if isinstance(data, FilingRequest):
        return data
    return FilingRequest.model_validate(data)


def folded(text: str) -> str:
    """The text without accents, case or repeated spaces: how options are compared."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return " ".join(plain.casefold().split())


def _fold_label(label: str) -> str:
    plain = "".join(char for char in unicodedata.normalize("NFD", label) if not unicodedata.combining(char))
    return " ".join(plain.casefold().split())


def label_matches(options: Sequence[str], label: str) -> list[int]:
    """Indexes of exact matches, or of delimited excerpts when no exact match exists.

    If several labels normalize to the same text, use the spelling the caller copied from the portal.
    """
    target = _fold_label(label)
    if not target:
        return []
    normalized = [_fold_label(option) for option in options]
    exact = [index for index, option in enumerate(normalized) if option == target]
    if exact:
        literal = [index for index in exact if options[index] == label]
        return literal if len(literal) == 1 else exact
    pattern = re.compile(rf"(?<!\w){re.escape(target)}(?!\w)")
    return [index for index, option in enumerate(normalized) if pattern.search(option)]


def option_of(field: CatalogField, value: str) -> str | None:
    """The catalog's spelling of ``value`` among the field's options, or None."""
    target = folded(value)
    return next((option for option in field.options if folded(option) == target), None)


def empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def checks_options(field: CatalogField) -> bool:
    """Whether the field lists every accepted choice: a short fixed list or the validated subset of a partial field."""
    complete = field.option_count is None or field.option_count <= len(field.options)
    return (
        bool(field.options)
        and field.observed_options is None
        and len(field.options) <= MAX_GUIDE_OPTIONS
        and complete
        and (field.status == "parcial" or not any(item.startswith("processo.") for item in field.depends_on))
    )


def tax_id_problem(kind: str, value: Any) -> str | None:
    """What is wrong with a CPF, CNPJ or CEP (``kind``): its digit count, punctuation optional."""
    size = TAX_DIGITS[kind]
    if isinstance(value, str) and TAX_ID.fullmatch(value) and len(re.sub(r"\D", "", value)) == size:
        return None
    return f"deve ser um texto com {size} dígitos (pontuação opcional)"


def _text_problem(value: Any) -> str | None:
    return None if isinstance(value, str) else "deve ser um texto"


def _scalar_problem(field: CatalogField, value: Any) -> str | None:
    kind = field.kind
    if kind == "boolean":
        return None if isinstance(value, bool) else "deve ser true ou false"
    if kind == "money":
        if isinstance(value, str) and MONEY.fullmatch(value.strip()):
            return None
        return 'deve ser um valor em reais como texto, no formato "1.234,56"'
    if kind in TAX_DIGITS:
        return tax_id_problem(kind, value)
    if kind == "date":
        if isinstance(value, str) and ISO_DATE.fullmatch(value):
            try:
                date.fromisoformat(value)
                return None
            except ValueError:
                pass
        return "deve ser uma data no formato AAAA-MM-DD"
    if kind in ("choice", "multi_choice"):
        if not isinstance(value, str) or not value.strip():
            return "deve ser um texto com uma das opções do portal"
        if checks_options(field):
            if field.accepts_unique_excerpt:
                matches = label_matches(field.options, value)
                if len(matches) == 1:
                    return None
                if matches:
                    candidates = "; ".join(field.options[index] for index in matches[:10])
                    return f'"{value}" é ambígua neste portal (candidatas: {candidates})'
                return f'"{value}" não é uma opção deste portal (opções: {"; ".join(field.options[:10])})'
            if option_of(field, value) is None:
                if field.status == "parcial":
                    return f'"{value}" não tem preenchimento validado (opções validadas: {"; ".join(field.options)})'
                return f'"{value}" não é uma opção deste portal (opções: {"; ".join(field.options)})'
        return None
    if kind == "lookup":
        if isinstance(value, str) and value.strip():
            return None
        if isinstance(value, dict) and value and all(isinstance(item, str) and item.strip() for item in value.values()):
            return None
        return "deve ser o texto da busca (ou um objeto de textos, como num assunto)"
    if kind in ("text", "long_text", "file"):
        return _text_problem(value)
    return None


def value_problem(field: CatalogField, value: Any) -> str | None:
    """What is wrong with ``value`` for ``field`` (its kind, its format, its options), or None."""
    if field.kind == "multi_choice" or (field.repeated and field.scope == "processo"):
        if not isinstance(value, list):
            return "deve ser uma lista"
        for index, item in enumerate(value):
            problem = _scalar_problem(field, item)
            if problem:
                return f"item {index + 1}: {problem}"
        return None
    return _scalar_problem(field, value)


def _check_field(catalog: PortalCatalog, field_id: str, where: str, value: Any, problems: list[str]) -> None:
    field = catalog.field(field_id)
    if field is not None and field.status in READ_ONLY:
        problems.append(f"{field_id} ({where}): {field.status}. {field.notes}")
        return
    if empty(value):
        return
    if field is None:
        problems.append(f"{field_id} ({where}): campo desconhecido no portal {catalog.portal}")
        return
    if field.status == "pendente":
        problems.append(f"{field_id} ({where}): {PENDING_TEXT}")
        return
    problem = value_problem(field, value)
    if problem:
        problems.append(f"{field_id} ({where}): {problem}")


def _is_public_body(fields: dict[str, Any]) -> bool:
    return fields.get("orgao_publico") is True


def _check_party(catalog: PortalCatalog, index: int, party: Party, problems: list[str]) -> None:
    where = f"partes[{index}]"
    fields = party.fields()
    _check_field(catalog, "parte.polo", where, party.polo, problems)
    public = _is_public_body(fields)
    for key, value in fields.items():
        scope = f"parte.{key}"
        if (isinstance(value, dict) or isinstance(value, list) and scope in catalog.party_list_scopes) and any(
            field.scope == scope for field in catalog.fields
        ):
            for at, item in enumerate(value if isinstance(value, list) else [value]):
                place = f"{where}.{key}[{at}]" if isinstance(value, list) else f"{where}.{key}"
                if not isinstance(item, dict) or not item:
                    problems.append(f"{scope} ({place}): informe um objeto com os campos do item")
                    continue
                for nested_key, nested_value in item.items():
                    _check_field(catalog, f"{scope}.{nested_key}", f"{place}.{nested_key}", nested_value, problems)
            continue
        if key == "nome":
            if not isinstance(value, str) or not value.strip():
                problems.append(f"parte.nome ({where}): deve ser o nome que o portal mostra, como texto")
            continue
        if key == "cnpj" and public:
            if tax_id_problem("cnpj", value):
                problems.append(f"parte.cnpj ({where}): o CNPJ do órgão público deve ter 14 dígitos")
            continue
        field_id = ROLE_FIELDS[party.polo] if key == "papel" else f"parte.{key}"
        _check_field(catalog, field_id, f"{where}.{key}", value, problems)
    for key, value in (party.endereco or {}).items():
        _check_field(catalog, f"parte.endereco.{key}", f"{where}.endereco.{key}", value, problems)
    limit = catalog.max_representatives
    if limit is not None and len(party.representantes) > limit:
        quantity = "um advogado" if limit == 1 else f"{limit} advogados"
        problems.append(f"representante.tipo ({where}): informe até {quantity} por pedido.")
    for rep_index, representative in enumerate(party.representantes):
        rep_where = f"{where}.representantes[{rep_index}]"
        for key, value in representative.items():
            if key == "nome":
                if not isinstance(value, str) or not value.strip():
                    problems.append(f"representante.nome ({rep_where}): deve ser o nome que o portal mostra")
                continue
            _check_field(catalog, f"representante.{key}", f"{rep_where}.{key}", value, problems)


def _check_documents(catalog: PortalCatalog, documents: list[Document], problems: list[str]) -> None:
    main = [item for item in documents if item.principal]
    if documents and len(main) != 1:
        problems.append(
            f"documento.arquivo (documentos): marque exatamente um documento como principal (há {len(main)})"
        )
    if catalog.field("documento.arquivo") is None and documents:
        problems.append(f"documento.arquivo (documentos): campo desconhecido no portal {catalog.portal}")
    for index, document in enumerate(documents):
        editor = catalog.field("documento.texto_editor")
        inline = editor is not None and editor.status == "preenche" and document.fields().get("texto_editor")
        if not inline and not document.arquivo.lower().endswith(".pdf"):
            problems.append(f"documento.arquivo (documentos[{index}].arquivo): deve ser um arquivo .pdf")
        for key, value in document.fields().items():
            _check_field(catalog, f"documento.{key}", f"documentos[{index}].{key}", value, problems)


def _shape_problems(error: ValidationError) -> list[str]:
    problems = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"]) or "pedido"
        problems.append(f"{where}: formato do pedido inválido ({item['msg']})")
    return problems


def _choice_diagnostic(field: CatalogField, value: str, options: tuple[str, ...], matches: list[int]) -> str:
    if matches:
        reason = "é ambíguo na lista observada"
        candidates = [options[index] for index in matches[:10]]
    else:
        reason = "não consta da lista observada"
        target = _fold_label(value)
        hints = [label for label in field.suggestions.get(target, ()) if label in options]
        nearest = sorted(options, key=lambda label: -SequenceMatcher(None, target, _fold_label(label)).ratio())
        candidates = list(dict.fromkeys([*hints, *nearest]))[:10]
    choices = f" Candidatas: {'; '.join(candidates)}." if candidates else ""
    return f'{field.id}: "{value}" {reason}.{choices} Consulte ao vivo em {field.options_from}.'


def _check_observed_options(
    catalog: PortalCatalog,
    request: FilingRequest,
    max_age: int,
    problems: list[str],
    warnings: list[str],
    advisory_options: Set[str],
) -> None:
    """Resolve process dependencies with the same exact-first rule the portal's selectors use."""
    labels: dict[str, str] = {}
    today = date.today()
    for field in catalog.fields:
        snapshot = field.observed_options
        if field.scope == "processo":
            value = request.processo.get(field.id.removeprefix("processo."))
            if snapshot is None:
                if field.kind == "choice" and isinstance(value, str):
                    matches = label_matches(field.options, value)
                    if len(matches) == 1:
                        labels[field.id] = field.options[matches[0]]
                continue
            values = value if isinstance(value, list) else [value]
        elif field.scope == "documento" and snapshot is not None:
            values = [document.fields().get(field.id.removeprefix("documento.")) for document in request.documentos]
        else:
            continue
        values = [value for value in values if isinstance(value, str) and value.strip()]
        if not values or any(parent not in labels for parent in field.depends_on):
            continue
        dependency = tuple(labels[parent] for parent in field.depends_on)
        options = snapshot.by_dependency.get(dependency)
        if options is None:
            warnings.append(
                f"{field.id}: lista sem captura para esta combinação. Consulte ao vivo em {field.options_from}."
            )
            continue
        stale = (today - snapshot.captured_on).days > max_age
        if stale:
            warnings.append(
                f"{field.id}: cópia de {snapshot.captured_on} com mais de {max_age} dias. "
                f"Consulte ao vivo em {field.options_from}."
            )
        for value in values:
            matches = label_matches(options, value)
            if len(matches) == 1:
                labels[field.id] = options[matches[0]]
            else:
                (warnings if stale or field.id in advisory_options else problems).append(
                    _choice_diagnostic(field, value, options, matches)
                )


@cache
def tpu_subjects() -> dict[str, tuple[str, str | None]]:
    data = json.loads(files(__package__).joinpath("assuntos_tpu.json").read_text(encoding="utf-8"))
    return {code: (name, parent) for code, name, parent in data["assuntos"]}


def _check_subjects(catalog: PortalCatalog, value: Any, problems: list[str]) -> None:
    if not catalog.checks_tpu_subjects or not isinstance(value, list):
        return
    subjects = tpu_subjects()
    for index, item in enumerate(value, 1):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("codigo"), str)
            or not isinstance(item.get("nome"), str)
        ):
            continue
        code, name = item["codigo"], item["nome"]
        where = f"processo.assuntos (item {index})"
        retry = "Consulte as linhas selecionáveis do PJe e copie `codigo` e `nome` da linha."
        if code not in subjects:
            problems.append(f"{where}: código {code} ausente da tabela TPU/CNJ. {retry}")
            continue
        official, parent = subjects[code]
        if not label_matches((official,), name):
            siblings = [(key, label) for key, (label, owner) in subjects.items() if owner == parent]
            candidates = label_matches([label for _, label in siblings], name)
            hints = "; ".join(f"{siblings[i][0]} — {siblings[i][1]}" for i in candidates[:10])
            suggestion = f" Candidatas na TPU: {hints}." if hints else ""
            problems.append(f'{where}: código {code} é "{official}" na TPU/CNJ.{suggestion} {retry}')
        elif children := catalog.subject_tree_nodes.get(code):
            examples = "; ".join(f"{child} — {subjects[child][0]}" for child in children)
            problems.append(f"{where}: {code} — {official} é um nó da árvore. Subtipos observados: {examples}. {retry}")


def check_request(
    catalog: PortalCatalog,
    request: Any,
    *,
    warnings: list[str] | None = None,
    max_option_age_days: int = DEFAULT_OPTION_AGE_DAYS,
    advisory_options: Set[str] = frozenset(),
) -> list[str]:
    """Every problem of ``request`` (a ``FilingRequest`` or its JSON) against ``catalog``, in pt-BR; empty when the
    request only uses fields this portal has, in their format, and the Jurisync fills each of them. A supplied
    ``warnings`` list collects advisory diagnostics when the observed options are too old or missing."""
    if problem := catalog.write_problem():
        return [f"portal: {problem}"]
    try:
        parsed = parse_request(request)
    except ValidationError as error:
        return _shape_problems(error)
    problems: list[str] = []
    warnings = [] if warnings is None else warnings
    if parsed.portal != catalog.portal:
        problems.append(f"portal: o pedido é de {parsed.portal}, mas o catálogo é de {catalog.portal}")
    for key, value in parsed.processo.items():
        _check_field(catalog, f"processo.{key}", f"processo.{key}", value, problems)
    for field in catalog.fields:
        if (
            field.scope != "processo"
            or field.status in READ_ONLY
            or not field.required
            or not empty(parsed.processo.get(field.id.split(".", 1)[1]))
        ):
            continue
        # A field another one reveals (the segredo's motivo) is required only when that one is set.
        parents = [parent for parent in field.depends_on if parent.startswith("processo.")]
        if parents and not any(parsed.processo.get(parent.split(".", 1)[1]) for parent in parents):
            continue
        problems.append(f"{field.id} (processo): campo obrigatório neste portal")
    for index, party in enumerate(parsed.partes):
        _check_party(catalog, index, party, problems)
    _check_documents(catalog, parsed.documentos, problems)
    _check_observed_options(catalog, parsed, max_option_age_days, problems, warnings, advisory_options)
    _check_subjects(catalog, parsed.processo.get("assuntos"), problems)
    return problems


__all__ = [
    "PENDING_TEXT",
    "DEFAULT_OPTION_AGE_DAYS",
    "ROLE_FIELDS",
    "Document",
    "FilingRequest",
    "Party",
    "check_request",
    "checks_options",
    "folded",
    "option_of",
    "parse_request",
    "value_problem",
]
