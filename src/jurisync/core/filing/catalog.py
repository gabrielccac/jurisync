"""The filing catalog of a portal: every field its initial-filing form offers, and the agent's guide made from it.

A portal's catalog is built from what an inventory of the portal itself observed (every control of every screen of
the autuação, read-only), never from the cases an office files: a field exists in a portal's catalog when the portal
showed it. Each field says what it is (``kind``), where it belongs (``scope``), whether the portal requires it, what
it depends on, its options (a short list in full, a long one by count and where to read it) and whether the Jurisync
fills it today (``status``). Office conventions (which attorneys, which flags by default) are not here: they belong to
the office's own skill, which builds the request from this catalog.

``render_guide`` turns a catalog into the Markdown guide an agent reads before writing a request; the guide is always
generated, never edited by hand, so it cannot drift from the catalog.
"""

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

FieldKind = Literal[
    "choice",  # one of the options
    "multi_choice",  # several of the options
    "boolean",
    "text",
    "long_text",
    "date",
    "money",
    "cpf",
    "cnpj",
    "cep",
    "lookup",  # a search in the portal (a subject, a public body, an authority) whose result is chosen
    "file",
]
Scope = Literal[
    "processo",
    "parte",
    "parte.pessoa_fisica",
    "parte.pessoa_juridica",
    "parte.endereco",
    "parte.contato",
    "parte.documento_identificacao",
    "parte.outro_nome",
    "parte.filiacao",
    "representante",
    "documento",
]
# preenche: the Jurisync fills and verifies it; parcial: only some values or cases (``notes`` says which);
# pendente: the portal offers it and the Jurisync does not fill it yet (a request with it is refused, never dropped).
Status = Literal["preenche", "parcial", "pendente"]

SCOPE_TITLES: dict[str, str] = {
    "processo": "Processo",
    "parte": "Partes",
    "parte.pessoa_fisica": "Parte: pessoa física",
    "parte.pessoa_juridica": "Parte: pessoa jurídica",
    "parte.endereco": "Parte: endereços",
    "parte.contato": "Parte: meios de contato",
    "parte.documento_identificacao": "Parte: documentos de identificação",
    "parte.outro_nome": "Parte: outros nomes",
    "parte.filiacao": "Parte: filiação",
    "representante": "Representantes (advogados e outros)",
    "documento": "Documentos",
}
STATUS_TEXT = {"preenche": "preenche e confere", "parcial": "parcial", "pendente": "ainda não"}
MAX_GUIDE_OPTIONS = 40


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class CatalogField(_Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
    scope: Scope
    label: str = Field(min_length=1)
    kind: FieldKind
    required: bool = False
    repeated: bool = False  # the scope holds a list of these (several addresses, contacts...)
    depends_on: tuple[str, ...] = ()  # fields whose value changes this one's options or presence
    options: tuple[str, ...] = ()  # the portal's options, when the list is short and fixed
    option_count: int | None = None  # how many options the portal showed (also for long lists)
    options_from: str | None = None  # where a long or dependent list is read (a tool or the portal's lookup)
    status: Status
    notes: str = ""

    @model_validator(mode="after")
    def _check(self) -> "CatalogField":
        if self.kind in ("choice", "multi_choice") and not (self.options or self.options_from or self.option_count):
            raise ValueError(f"{self.id}: a choice needs its options, their count or where they are read")
        if self.status == "parcial" and not self.notes:
            raise ValueError(f"{self.id}: a partial field must say what it covers")
        return self


class PortalCatalog(_Strict):
    portal: str = Field(min_length=1)
    family: str = Field(min_length=1)
    source: str = Field(min_length=1)
    fields: tuple[CatalogField, ...]

    @model_validator(mode="after")
    def _unique(self) -> "PortalCatalog":
        ids = [field.id for field in self.fields]
        if len(set(ids)) != len(ids):
            raise ValueError("Each catalog field needs its own id")
        return self

    def field(self, field_id: str) -> CatalogField | None:
        return next((field for field in self.fields if field.id == field_id), None)

    def coverage(self) -> dict[str, int]:
        counts = {"preenche": 0, "parcial": 0, "pendente": 0}
        for field in self.fields:
            counts[field.status] += 1
        return counts


def _options(field: CatalogField) -> str:
    if field.options and len(field.options) <= MAX_GUIDE_OPTIONS:
        return "; ".join(field.options)
    parts = []
    if field.option_count:
        parts.append(f"{field.option_count} opções")
    if field.options_from:
        parts.append(f"consulte {field.options_from}")
    return ", ".join(parts)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _rows(fields: Iterable[CatalogField]) -> list[str]:
    rows = [
        "| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |",
        "|---|---|---|---|---|---|---|",
    ]
    for field in fields:
        kind = f"{field.kind} (lista)" if field.repeated else field.kind
        status = STATUS_TEXT[field.status] + (f": {field.notes}" if field.notes else "")
        rows.append(
            "| "
            + " | ".join(
                _cell(value)
                for value in (
                    f"`{field.id}`",
                    field.label,
                    kind,
                    "sim" if field.required else "",
                    ", ".join(f"`{item}`" for item in field.depends_on),
                    _options(field),
                    status,
                )
            )
            + " |"
        )
    return rows


def render_guide(catalog: PortalCatalog) -> str:
    """The agent's guide of one portal: every field by scope, with what the Jurisync fills today."""
    counts = catalog.coverage()
    lines = [
        f"# Protocolo inicial: {catalog.portal}",
        "",
        "Guia gerado do catálogo do portal; não edite à mão. Cada campo abaixo foi visto na tela de autuação do",
        f"próprio portal ({catalog.source}). A padronização do escritório (advogados, marcações usuais) fica na skill",
        "do escritório; o pedido usa os ids desta tabela.",
        "",
        (
            f"Família: `{catalog.family}`. Campos: {len(catalog.fields)} "
            f"({counts['preenche']} preenche e confere, {counts['parcial']} parcial, {counts['pendente']} ainda não)."
        ),
        "",
        'Um pedido com campo marcado como "ainda não" (ou fora do que um campo parcial cobre) é recusado antes de',
        "qualquer login, com o motivo: nada é descartado em silêncio. O rascunho nunca é protocolado; o advogado",
        "revisa e protocola.",
    ]
    for scope, title in SCOPE_TITLES.items():
        fields = [field for field in catalog.fields if field.scope == scope]
        if fields:
            lines += ["", f"## {title}", "", *_rows(fields)]
    return "\n".join(lines) + "\n"


__all__ = ["CatalogField", "FieldKind", "PortalCatalog", "Scope", "Status", "render_guide"]
