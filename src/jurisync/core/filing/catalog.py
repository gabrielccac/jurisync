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

import json
import unicodedata
from collections.abc import Iterable
from datetime import date
from typing import Any, Literal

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
Status = Literal["preenche", "parcial", "pendente", "do portal", "bloqueado"]
READ_ONLY = frozenset({"do portal", "bloqueado"})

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
# The field of a party's ``papel`` in the request, by its pole.
ROLE_FIELDS = {"ativo": "parte.papel_polo_ativo", "passivo": "parte.papel_polo_passivo", "outros": "parte.papel_outros"}
STATUS_TEXT = {
    "preenche": "preenche e confere",
    "parcial": "parcial",
    "pendente": "ainda não",
    "do portal": "do portal, somente leitura",
    "bloqueado": "bloqueado",
}
REVIEW = "o Jurisync ainda não preenche e o pedido é recusado com o motivo"
MAX_GUIDE_OPTIONS = 40


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class ObservedOptions(_Strict):
    captured_on: date
    by_dependency: dict[tuple[str, ...], tuple[str, ...]]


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
    accepts_unique_excerpt: bool = False
    include_in_example: bool = Field(default=True, exclude=True)
    observed_options: ObservedOptions | None = None
    suggestions: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    status: Status
    notes: str = ""

    @model_validator(mode="after")
    def _check(self) -> "CatalogField":
        if self.kind in ("choice", "multi_choice") and not (self.options or self.options_from or self.option_count):
            raise ValueError(f"{self.id}: a choice needs its options, their count or where they are read")
        if self.status in (READ_ONLY | {"parcial"}) and not self.notes:
            raise ValueError(f"{self.id}: o status exige uma justificativa")
        return self


class PortalCatalog(_Strict):
    portal: str = Field(min_length=1)
    family: str = Field(min_length=1)
    source: str = Field(min_length=1)
    fields: tuple[CatalogField, ...]
    write_status: Literal["validada", "não validada"] = "validada"
    options_help: tuple[str, ...] = ()
    subject_help: tuple[str, ...] = ()
    observations: tuple[str, ...] = ()
    validate_command: str = ""
    checks_tpu_subjects: bool = False
    max_representatives: int | None = None
    party_list_scopes: tuple[str, ...] = ()
    subject_tree_nodes: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique(self) -> "PortalCatalog":
        ids = [field.id for field in self.fields]
        if len(set(ids)) != len(ids):
            raise ValueError("Each catalog field needs its own id")
        return self

    def field(self, field_id: str) -> CatalogField | None:
        return next((field for field in self.fields if field.id == field_id), None)

    def write_problem(self) -> str | None:
        if self.write_status == "não validada":
            return f"Escrita não validada para {self.portal}. O preparo exige gravar e reler um rascunho de teste."
        return None

    def coverage(self) -> dict[str, int]:
        counts = {"preenche": 0, "parcial": 0, "pendente": 0}
        for field in self.fields:
            counts[field.status] = counts.get(field.status, 0) + 1
        return counts


def _options(field: CatalogField) -> str:
    parts = []
    if field.options and len(field.options) <= MAX_GUIDE_OPTIONS:
        parts.append("; ".join(field.options))
    elif field.option_count:
        count = "até " if field.depends_on else ""
        parts.append(f"{count}{field.option_count} opções")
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
        if field.status == "parcial":
            status += f" Fora dessa cobertura, {REVIEW}."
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


KIND_FORMATS: dict[str, str] = {
    "choice": "texto com o rótulo completo de uma das opções, tal como aparece no portal",
    "multi_choice": "lista de textos, cada um uma das opções do portal",
    "boolean": "`true` ou `false`",
    "text": "texto",
    "long_text": "texto (pode ter várias linhas)",
    "date": 'texto `"AAAA-MM-DD"`',
    "money": 'texto em reais, `"1.234,56"`',
    "cpf": 'texto com 11 dígitos, pontuação opcional (`"123.456.789-09"`)',
    "cnpj": 'texto com 14 dígitos, pontuação opcional (`"11.222.333/0001-00"`)',
    "cep": 'texto com 8 dígitos, hífen opcional (`"00000-000"`)',
    "lookup": "texto da busca no portal; numa lista (assuntos), objetos com `codigo`, `busca` e `nome`",
    "file": "caminho do PDF, relativo à pasta do pedido",
}
# The fields the guide's example shows, when the portal has them and the Jurisync fills them.
EXAMPLE_FIELDS = {
    "parte": ("tipo_pessoa", "cpf"),
    "parte.endereco": ("cep", "numero"),
    "representante": ("tipo", "cpf", "oab_numero", "oab_uf"),
    "documento": ("tipo", "descricao"),
}
EXAMPLE_TEXT = {
    "processo.processo_referencia": "0000001-00.2026.8.05.0001",
    "parte.endereco.numero": "100",
    "representante.oab_numero": "00000",
    "documento.descricao": "Petição inicial",
}
EXAMPLE_SAMPLES: dict[str, Any] = {
    "boolean": False,
    "money": "1.000,00",
    "date": "2000-01-01",
    "cpf": "123.456.789-09",
    "cnpj": "11.222.333/0001-00",
    "cep": "00000-000",
    "file": "peticao.pdf",
}


def _plain(text: str) -> str:
    """The text without accents or case."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").casefold()


def _example_value(field: CatalogField) -> Any:
    """A fictitious value of the field's kind (the first option of a choice)."""
    if field.kind == "lookup":
        if field.repeated:
            return [{"codigo": "00000", "busca": "texto da busca", "nome": "NOME QUE O PORTAL MOSTRA"}]
        return "texto da busca"
    if field.kind in ("choice", "multi_choice"):
        if field.kind == "multi_choice" and not field.required:
            return []
        # A partial field's notes say what the Jurisync covers: the example takes an option they name.
        notes = _plain(field.notes)
        covered = [option for option in field.options if field.status == "parcial" and _plain(option) in notes]
        option = (covered or list(field.options) or ["<uma das opções do portal>"])[0]
        return [option] if field.kind == "multi_choice" else option
    return EXAMPLE_SAMPLES.get(field.kind, EXAMPLE_TEXT.get(field.id, "texto"))


def _usable(catalog: PortalCatalog, field_id: str) -> CatalogField | None:
    field = catalog.field(field_id)
    return (
        field
        if field is not None and field.include_in_example and field.status not in (READ_ONLY | {"pendente"})
        else None
    )


def _example_fields(catalog: PortalCatalog, prefix: str, keys: Iterable[str]) -> dict[str, Any]:
    found = {}
    for key in keys:
        field = _usable(catalog, f"{prefix}.{key}")
        if field is not None:
            found[key] = _example_value(field)
    return found


def example_request(catalog: PortalCatalog) -> dict[str, Any]:
    """A short fictitious request of the portal, made of its own fields the Jurisync fills."""
    processo = {
        field.id.split(".", 1)[1]: _example_value(field)
        for field in catalog.fields
        if field.scope == "processo" and _usable(catalog, field.id)
    }
    for field in catalog.fields:
        if field.scope == "processo" and any(
            processo.get(parent.removeprefix("processo.")) is False for parent in field.depends_on
        ):
            processo.pop(field.id.split(".", 1)[1], None)
    polo = catalog.field("parte.polo")
    party: dict[str, Any] = {"polo": polo.options[0] if polo is not None and polo.options else "ativo"}
    role = _usable(catalog, ROLE_FIELDS.get(party["polo"], ""))
    if role is not None:
        party["papel"] = _example_value(role)
    party.update(_example_fields(catalog, "parte", EXAMPLE_FIELDS["parte"]))
    party["nome"] = "NOME FICTÍCIO DA PARTE"
    address = _example_fields(catalog, "parte.endereco", EXAMPLE_FIELDS["parte.endereco"])
    if address:
        party["endereco"] = address
    representative = _example_fields(catalog, "representante", EXAMPLE_FIELDS["representante"])
    if representative:
        if representative.get("tipo") in {"REPRESENTANTE", "TUTOR", "CURADOR"}:
            representative.update(cpf="333.444.555-00", nome="NOME FICTÍCIO DO REPRESENTANTE")
        else:
            representative["nome"] = "NOME FICTÍCIO DO ADVOGADO"
        party["representantes"] = [representative]
    request: dict[str, Any] = {"portal": catalog.portal, "processo": processo, "partes": [party]}
    if catalog.field("documento.arquivo") is not None:
        document = _example_fields(catalog, "documento", EXAMPLE_FIELDS["documento"])
        request["documentos"] = [{"arquivo": "peticao.pdf", "principal": True, **document}]
    return request


def _request_format(
    catalog: PortalCatalog, example: dict[str, Any], subject_options_command: str, *, hosted: bool
) -> list[str]:
    order = list(KIND_FORMATS)
    kinds = sorted({field.kind for field in catalog.fields}, key=order.index)
    roles = ", ".join(f"`{polo}`: `{field_id}`" for polo, field_id in ROLE_FIELDS.items() if catalog.field(field_id))
    return [
        "",
        "## Formato do pedido",
        "",
        "O pedido é um JSON com `portal`, `processo` (objeto), `partes` (lista) e `documentos` (lista). Cada chave usa",
        "o id da tabela sem o prefixo:",
        "",
        "- `processo.k` é a chave `k` de `processo`;",
        *(
            [
                f"- Em `processo.assuntos`, use `{subject_options_command}` para obter `codigo` e `nome`",
                "  da linha selecionável. Copie o texto consultado em `busca`. Nunca presuma o código CNJ.",
            ]
            if catalog.field("processo.assuntos")
            else []
        ),
        "- `parte.k` é a chave `k` de uma parte; `parte.endereco.k` fica em `endereco` (objeto) e `representante.k`",
        "  em cada item de `representantes` (lista) da parte;",
        *(
            [
                "- Use listas de objetos para "
                + ", ".join(f"`{scope.removeprefix('parte.')}`" for scope in catalog.party_list_scopes)
                + ". Cada objeto é um item da grade de cadastro da parte.",
            ]
            if catalog.party_list_scopes
            else []
        ),
        "- `documento.k` é a chave `k` de cada item de `documentos`.",
        "",
        "Chaves estruturais, sem id próprio na tabela:",
        "",
        "- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo"
        + (f" ({roles})." if roles else "."),
        "- Informe em `nome` a grafia do cadastro do portal. O Jurisync confere o nome do autor e do representante.",
        *(
            [
                "- Para um órgão público (`orgao_publico: true`), informe o `cnpj` da linha da busca. O Jurisync",
                "  confere o CNPJ e o papel associados no polo correspondente.",
            ]
            if catalog.field("parte.orgao_publico_nome")
            else []
        ),
        (
            "- Marque `principal: true` na petição. Passe um ID de PDF em `artifact_ids` por documento, na mesma ordem."
            if hosted
            else "- `arquivo` (o PDF, relativo à pasta do pedido) e `principal` (`true` na petição; um só) de cada documento."
        ),
        "",
        'Um valor vazio (`null`, `""` ou `[]`) conta como ausente. Formato de cada tipo:',
        "",
        "| Tipo | Valor |",
        "|---|---|",
        *(f"| {kind} | {KIND_FORMATS[kind]} |" for kind in kinds),
        "",
        "Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.",
        "",
        "```json",
        json.dumps(example, ensure_ascii=False, indent=2),
        "```",
    ]


def render_guide(
    catalog: PortalCatalog,
    *,
    example: dict[str, Any] | None = None,
    subject_options_command: str = "generic options --run DIR --assunto",
    hosted: bool = False,
) -> str:
    """The agent's guide of one portal: every field by scope, with what the Jurisync fills today."""
    counts = catalog.coverage()
    classified = any(counts.get(status, 0) for status in READ_ONLY)
    summary = (
        ", ".join(f"{counts[status]} {label}" for status, label in STATUS_TEXT.items() if counts.get(status, 0))
        if classified
        else f"{counts['preenche']} preenche e confere, {counts['parcial']} parcial, {counts['pendente']} ainda não"
    )
    if problem := catalog.write_problem():
        lines = [
            f"# Catálogo de protocolo inicial do {catalog.portal}",
            "",
            f"**{problem}**",
            "Os estados dos campos descrevem a implementação da família do portal.",
            "",
            f"{catalog.source.rstrip('.')}.",
            "",
            f"Família `{catalog.family}`. {len(catalog.fields)} campos ({summary}).",
            *catalog.options_help,
        ]
        return _guide_fields(catalog, lines)
    lines = [
        f"# Protocolo inicial: {catalog.portal}",
        "",
        "## Como montar o pedido",
        "",
        "1. Consulte cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável."
        if hosted
        else "1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.",
        *(() if hosted else ("   Use a fonte indicada na coluna Opções de cada campo.",)),
        *catalog.options_help,
        "2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável",
        "   e registre em `busca` o texto consultado. Nunca presuma o código.",
        *catalog.subject_help,
        "3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.",
        "4. Envie os PDFs a /artifacts e chame `protocolo_create_inicial`. Acompanhe com `protocolo_get_inicial`."
        if hosted
        else "4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.",
        *(("", f"   `{catalog.validate_command}`", "") if catalog.validate_command else ()),
        "",
        "## Campos do portal",
        "",
        "O catálogo gera este guia com os campos observados na tela de autuação do portal.",
        f"O catálogo usa esta fonte do portal ({catalog.source}). A skill do escritório orienta sobre advogados e marcações usuais.",
        "Use os ids das tabelas para montar o pedido.",
        "",
        f"Família: `{catalog.family}`. Campos: {len(catalog.fields)} ({summary}).",
        "",
        *(
            [
                'Campos "do portal" podem ser conferidos na tela. O pedido recusa esses campos e os bloqueados',
                "antes do login, com o motivo. A execução prepara um rascunho para revisão do advogado.",
            ]
            if classified
            else [
                'Um pedido com campo marcado como "ainda não" (ou fora do que um campo parcial cobre) é recusado antes de',
                "qualquer login, com o motivo: nada é descartado em silêncio. O rascunho nunca é protocolado; o advogado",
                "revisa e protocola.",
            ]
        ),
        *_request_format(
            catalog,
            example if example is not None else example_request(catalog),
            subject_options_command,
            hosted=hosted,
        ),
    ]
    return _guide_fields(catalog, lines)


def _guide_fields(catalog: PortalCatalog, lines: list[str]) -> str:
    if catalog.observations:
        lines += ["", "## Observações da autuação", "", *(f"- {note}" for note in catalog.observations)]
    for scope, title in SCOPE_TITLES.items():
        fields = [field for field in catalog.fields if field.scope == scope]
        if fields:
            lines += ["", f"## {title}", "", *_rows(fields)]
    return "\n".join(lines) + "\n"


__all__ = [
    "KIND_FORMATS",
    "ROLE_FIELDS",
    "CatalogField",
    "FieldKind",
    "ObservedOptions",
    "PortalCatalog",
    "Scope",
    "Status",
    "example_request",
    "render_guide",
]
