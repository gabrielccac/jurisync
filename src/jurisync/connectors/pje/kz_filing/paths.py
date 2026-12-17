"""Vínculos do formulário KZ e operações comuns sobre seus objetos JSON."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.core.errors import InputError
from jurisync.core.filing.request import empty, folded


@dataclass(frozen=True)
class Resource:
    read: str
    write: str
    method: str
    params: tuple[tuple[str, str], ...] = ()
    update_path: str | None = None


PROCESS = Resource("/processos/id/{draft}", "/processos/{draft}", "PUT", (("alteracaoParcial", "true"),))
INITIAL = Resource(PROCESS.read, "/processos/dadosiniciaisautuacao/", "POST")
PF = Resource("/pessoas/fisicas/{person}", "/pessoas/fisicas/{person}", "PUT")
ADDRESS = Resource("/pessoas/{person}/enderecos", "/enderecos", "POST", update_path="/enderecos/{id}")
IDENTIFICATION = Resource(
    "/pessoas/{person}/documentosidentificacao",
    "/pessoas/{person}/documentosidentificacao/",
    "POST",
    update_path="/pessoas/{person}/documentosidentificacao/{id}",
)
OTHER_NAME = Resource("/pessoas/{person}/nomesalternativos", "/pessoas/{person}/nomesalternativos", "POST")
PARTY = Resource("/processos/id/{draft}/partes", "/processos/id/{draft}/partes/", "POST")
PASSPORT = Resource("/pessoas/fisicas/pais/{country}/passaporte/{passport}", PARTY.write, PARTY.method)
PUBLIC_PERSON = Resource("/pessoas/juridicas", PARTY.write, PARTY.method)
AUTHORITY = Resource("/pessoas/autoridades", PARTY.write, PARTY.method)
REGISTRATION = Resource("/pessoas/{category}/{person}", "/pessoas/{category}", "POST")
NO_TAX_ID = "sem-documento-pje"
ACT_TYPES = {"J": "Judicial", "A": "Administrativo"}
GOVERNMENT_SPHERES = {"F": "Federal", "E": "Estadual", "M": "Municipal"}
PUBLIC_ENTITY_TYPES = {"O": "Órgãos", "A": "Autarquias e Fundações"}
MINUTE = Resource(
    "/processos/id/{draft}/documentos/minuta/U/metadados",
    "/processos/id/{draft}/documentos/minuta/U/metadados",
    "POST",
)
HTML = Resource(
    "/processos/id/{draft}/documentos/minuta/{document}", "/processos/id/{draft}/documentos/minuta/{document}", "PUT"
)
PRIORITY = Resource("/processos/id/{draft}/prioridades", "/processos/id/{draft}/prioridades/", "POST")
DISABILITIES = Resource(
    "/pessoas/fisicas/{person}/deficiencias/codigos", "/pessoas/fisicas/{person}/deficiencias/codigos", "PUT"
)
DISABILITY_OPTIONS = {
    "F": "Física",
    "V": "Visual",
    "O": "Auditiva Oralizada",
    "L": "Auditiva - Intérprete Libras",
    "I": "Intelectual ou Psicossocial",
    "A": "Pessoa com deficiência auditiva - precisa de intérprete",
    "B": "Pessoa com deficiência auditiva - não precisa de intérprete",
    "C": "Pessoa surdocega - precisa de intérprete",
    "D": "Pessoa surdocega - não precisa de intérprete",
}


@dataclass(frozen=True)
class Domain:
    path: str
    keys: tuple[str, ...] = ("id", "descricao", "nome", "codigo", "sigla")
    params: tuple[tuple[str, str], ...] = ()
    leaves: bool = False  # the screen only offers the rows that group no other row


@dataclass(frozen=True)
class Binding:
    resource: Resource
    path: str
    kind: str = "text"
    domain: Domain | None = None
    person_type: str | None = None
    depends_on: tuple[str, ...] = ()


COUNTRIES = Domain("/paises")
STATES = Domain("/estados")
DOCUMENT_TYPES = Domain("/tiposdocumentosidentificacao", ("codTipo", "tipoDocumento", "descTipo"))
ETHNICITIES = Domain("/etnias")
REGISTRATION_REASON = "parte.motivo_alteracao_cadastral"

BINDINGS = {
    "processo.processo_referencia": Binding(INITIAL, "numeroProcessoReferencia", depends_on=("processo.classe",)),
    "processo.tipo_ato": Binding(INITIAL, "mandadoSeguranca.tipoAto", "act_type", depends_on=("processo.classe",)),
    "processo.justica_gratuita": Binding(PROCESS, "justicaGratuita", "boolean"),
    "processo.tutela_liminar": Binding(PROCESS, "tutelaOuLiminar", "boolean"),
    "processo.segredo_justica": Binding(PROCESS, "segredoDeJustica", "boolean"),
    "processo.juizo_100_digital": Binding(INITIAL, "juizoDigital", "boolean"),
    "processo.valor_causa": Binding(PROCESS, "valorDaCausa", "money"),
    "processo.prioridade_parte": Binding(PRIORITY, "idPessoa", depends_on=("processo.prioridades",)),
    "processo.prioridade_deficiencias": Binding(
        DISABILITIES, "codigos", "multi_choice", person_type="PF", depends_on=("processo.prioridades",)
    ),
    # A aba "Informações da Justiça do Trabalho". O município guarda o estado: a tela não grava outro campo para ele.
    "processo.estado": Binding(PROCESS, "processoJT.municipio.idEstado", "option_id", STATES),
    "processo.municipio": Binding(
        PROCESS,
        "processoJT.municipio",
        "choice",
        Domain("/estados/{processoJT.municipio.idEstado}/municipios"),
        depends_on=("processo.estado",),
    ),
    "processo.atividade_economica": Binding(
        PROCESS, "processoJT.atividade", "choice", Domain("/dominio/atividadeseconomicas", leaves=True)
    ),
    "parte.nome_social": Binding(PF, "nomeSocial", person_type="PF"),
    "parte.nome_genitor": Binding(PF, "nomeGenitor", person_type="PF"),
    "parte.nome_genitora": Binding(PF, "nomeGenitora", person_type="PF"),
    "parte.data_obito": Binding(PF, "dataObito", "date", person_type="PF"),
    "parte.escolaridade": Binding(PF, "escolaridade", "choice", Domain("/escolaridades"), "PF"),
    "parte.estado_civil": Binding(PF, "estadoCivil", "choice", Domain("/estadoscivis"), "PF"),
    "parte.etnia": Binding(PF, "etnia", "choice", ETHNICITIES, "PF"),
    "parte.etnia_indigena": Binding(PF, "povoComunidadeEtnia", person_type="PF", depends_on=("parte.etnia",)),
    "parte.profissao": Binding(PF, "profissao", "choice", Domain("/profissoes", params=(("trecho", "{value}"),)), "PF"),
    "parte.nacionalidade": Binding(PF, "paisNascimento", "choice", COUNTRIES, "PF"),
    "parte.uf_nascimento": Binding(PF, "ufNascimento", "choice", STATES, "PF"),
    "parte.municipio_nascimento": Binding(
        PF,
        "naturalidade",
        "choice",
        Domain("/estados/{ufNascimento.id}/municipios", params=(("nomeMunicipio", "{value}"),)),
        "PF",
        ("parte.uf_nascimento",),
    ),
    "parte.registro_complementar": Binding(
        PF, "registroComplementar", "choice", Domain("/pessoasfisicasregistroscomplementares"), "PF"
    ),
    "parte.contato.email": Binding(PF, "email", person_type="PF"),
    "parte.contato.ddd_celular": Binding(PF, "dddCelular", "digits", person_type="PF"),
    "parte.contato.celular": Binding(PF, "numeroCelular", "digits", person_type="PF"),
    "parte.contato.celular_mensagens": Binding(PF, "podeUsarCelularParaMensagem", "boolean", person_type="PF"),
    "parte.contato.ddd_residencial": Binding(PF, "dddResidencial", "digits", person_type="PF"),
    "parte.contato.telefone_residencial": Binding(PF, "numeroResidencial", "digits", person_type="PF"),
    "parte.contato.ddd_comercial": Binding(PF, "dddComercial", "digits", person_type="PF"),
    "parte.contato.telefone_comercial": Binding(PF, "numeroComercial", "digits", person_type="PF"),
    "parte.endereco.pais": Binding(ADDRESS, "pais", "choice", COUNTRIES),
    "parte.endereco.cep": Binding(ADDRESS, "nroCep", "digits"),
    "parte.endereco.uf": Binding(ADDRESS, "estado", "choice", STATES, depends_on=("parte.endereco.pais",)),
    "parte.endereco.cidade": Binding(
        ADDRESS,
        "municipio",
        "choice",
        Domain("/estados/{estado.id}/municipios", params=(("nomeMunicipio", "{value}"),)),
        depends_on=("parte.endereco.uf",),
    ),
    "parte.endereco.bairro": Binding(ADDRESS, "bairro"),
    "parte.endereco.logradouro": Binding(ADDRESS, "logradouro"),
    "parte.endereco.numero": Binding(ADDRESS, "numero"),
    "parte.endereco.complemento": Binding(ADDRESS, "complemento"),
    "parte.endereco.correspondencia": Binding(ADDRESS, "correspondencia", "boolean"),
    "parte.endereco.desconhecido": Binding(PARTY, "enderecoDesconhecido", "boolean"),
    "parte.brasileiro": Binding(PASSPORT, "brasileiro", "boolean", person_type="PF"),
    "parte.autoridade": Binding(AUTHORITY, "idPessoa"),
    "parte.sem_cpf": Binding(REGISTRATION, "cpf", "boolean", person_type="PF"),
    "parte.sem_cnpj": Binding(REGISTRATION, "cnpj", "boolean", person_type="PJ"),
    "parte.nome_no_processo": Binding(REGISTRATION, "nome", person_type="PF", depends_on=("parte.sem_cpf",)),
    "parte.data_nascimento_sem_cpf": Binding(
        REGISTRATION, "dataNascimento", "date", person_type="PF", depends_on=("parte.sem_cpf",)
    ),
    "parte.data_abertura_sem_cnpj": Binding(
        REGISTRATION, "dataAbertura", "date", person_type="PJ", depends_on=("parte.sem_cnpj",)
    ),
    "parte.passaporte": Binding(PASSPORT, "passaporte", person_type="PF", depends_on=("parte.brasileiro",)),
    "parte.pais_passaporte": Binding(PASSPORT, "pais", "choice", COUNTRIES, "PF", ("parte.passaporte",)),
    "parte.esfera_governamental": Binding(
        PUBLIC_PERSON, "esfera", "choice", person_type="PJ", depends_on=("parte.tipo_entidade",)
    ),
    "parte.tipo_entidade": Binding(
        PUBLIC_PERSON, "tipoEntidade", "choice", person_type="PJ", depends_on=("parte.esfera_governamental",)
    ),
    "parte.documento_identificacao.tipo": Binding(IDENTIFICATION, "tipo", "choice", DOCUMENT_TYPES),
    "parte.documento_identificacao.outro": Binding(REGISTRATION, "documentoIdentificacao", "boolean"),
    "parte.documento_identificacao.nome": Binding(
        REGISTRATION, "nome", depends_on=("parte.documento_identificacao.outro",)
    ),
    "parte.documento_identificacao.numero": Binding(IDENTIFICATION, "numero"),
    "parte.documento_identificacao.orgao_expedidor": Binding(IDENTIFICATION, "orgaoExpedidor"),
    "parte.documento_identificacao.uf": Binding(IDENTIFICATION, "ufExpedidor", "choice", STATES),
    "parte.documento_identificacao.data_expedicao": Binding(IDENTIFICATION, "dataDeExpedicao", "date"),
    "parte.documento_identificacao.falso": Binding(IDENTIFICATION, "usadoFalsamente", "boolean"),
    "parte.outro_nome.nome": Binding(OTHER_NAME, "nomeAlternativo"),
    "documento.sigiloso": Binding(MINUTE, "sigiloso", "boolean"),
    "documento.texto_editor": Binding(HTML, "topicos.0.conteudo", depends_on=("documento.formato_principal",)),
}

LABOR_FIELDS = ("processo.estado", "processo.municipio", "processo.atividade_economica")
PARENT_KEYS = ("ufNascimento.id", "estado.id", "processoJT.municipio.idEstado")


def get_path(row: dict, path: str) -> Any:
    value: Any = row
    for key in path.split("."):
        if isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        elif isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return value


def put_path(row: dict, path: str, value: Any) -> None:
    keys = path.split(".")
    node: Any = row
    for index, key in enumerate(keys[:-1]):
        if isinstance(node, list):
            node = node[int(key)]
        else:
            if not isinstance(node.get(key), (dict, list)):
                node[key] = [{}] if keys[index + 1] == "0" else {}
            node = node[key]
    node[int(keys[-1]) if isinstance(node, list) else keys[-1]] = value


def same(binding: Binding, actual: Any, expected: Any) -> bool:
    if binding.kind == "boolean":
        return actual is expected
    if binding.kind == "digits":
        return "".join(filter(str.isdigit, str(actual or ""))) == "".join(filter(str.isdigit, str(expected)))
    if binding.kind == "date":
        return str(actual or "")[:10] == expected
    if binding.domain and isinstance(actual, dict) and isinstance(expected, dict):
        key = binding.domain.keys[0]
        return actual.get(key) is not None and actual[key] == expected.get(key)
    return actual == expected


def values(fields: dict, prefix: str, resources: tuple[Resource, ...]) -> dict[str, Any]:
    return {
        field_id: value
        for field_id, binding in BINDINGS.items()
        if binding.resource in resources
        and field_id.startswith(prefix)
        and not empty(value := get_path(fields, field_id.removeprefix(prefix)))
    }


def _label(item: dict) -> str:
    return str(item.get("nome") or item.get("descricao") or item.get("sigla") or "").strip()


def _qualified(item: dict) -> str:
    """The label with its group, for names that repeat across groups."""
    parent = item.get("pai")
    return f"{_label(parent)} > {_label(item)}" if isinstance(parent, dict) and _label(parent) else _label(item)


class PathFields:
    def __init__(self, api: KzFilingApi) -> None:
        self.api = api
        self._domains: dict[tuple[str, tuple[tuple[str, str], ...]], list[dict]] = {}

    def options(self, domain: Domain, value: str, row: dict) -> list[dict]:
        path = domain.path
        for key in PARENT_KEYS:
            if "{" + key + "}" in path:
                parent = get_path(row, key)
                if parent is None:
                    raise InputError("Informe a UF para consultar os municípios do PJe.")
                path = path.replace("{" + key + "}", str(parent))
        params = tuple((key, template.format(value=value)) for key, template in domain.params)
        cache = (path, params)
        if cache not in self._domains:
            rows = self.api.json(path, label="PJe opções do campo", params=dict(params) or None)
            if isinstance(rows, dict):
                rows = rows.get("resultado")
            found = [item for item in rows or [] if isinstance(item, dict) and item.get("ativo", True)]
            if domain.leaves:
                parents = {get_path(item, "pai.id") for item in found}
                found = [
                    {key: part for key, part in item.items() if key != "filhos"}
                    for item in found
                    if item.get("id") not in parents
                ]
            self._domains[cache] = found
        return self._domains[cache]

    def labels(self, field_id: str, parents: tuple[str, ...] = ()) -> list[str]:
        """The labels a request may copy for ``field_id``; ``parents`` are the values of its ``depends_on``."""
        binding = BINDINGS[field_id]
        if binding.domain is None or len(parents) != len(binding.depends_on):
            raise InputError(f"{field_id}: informe em dependencias {', '.join(binding.depends_on) or 'nenhum valor'}.")
        row, _ = self.patch({}, dict(zip(binding.depends_on, parents, strict=True)))
        rows = self.options(binding.domain, "", row)
        names = [_label(item) for item in rows]
        return [
            _qualified(item) if names.count(name) > 1 else name for item, name in zip(rows, names, strict=True) if name
        ]

    def expected(self, field_id: str, value: Any, row: dict) -> Any:
        binding = BINDINGS[field_id]
        if binding.kind == "act_type":
            for code, label in ACT_TYPES.items():
                if folded(value) in {folded(code), folded(label)}:
                    return code
            raise InputError(f"{field_id}: use Judicial ou Administrativo.")
        if binding.domain is None:
            return value.strip() if isinstance(value, str) else value
        label = folded(str(value))
        candidates = [
            item
            for item in self.options(binding.domain, str(value), row)
            if any(key in item and folded(str(item[key])) == label for key in binding.domain.keys)
            or folded(_qualified(item)) == label
        ]
        if len(candidates) != 1:
            raise InputError(f"{field_id}: opção ausente ou ambígua no domínio do PJe.")
        if binding.kind == "option_id":
            return candidates[0]["id"]
        if field_id == "processo.municipio":
            return {**candidates[0], "idEstado": get_path(row, "processoJT.municipio.idEstado")}
        return candidates[0]

    def patch(self, row: dict, wanted: dict[str, Any]) -> tuple[dict, list[str]]:
        shaped = deepcopy(row)
        changed = []
        for field_id, binding in BINDINGS.items():
            if field_id not in wanted:
                continue
            actual = get_path(row, binding.path)
            expected = self.expected(field_id, wanted[field_id], shaped)
            if not same(binding, actual, expected):
                put_path(shaped, binding.path, expected)
                changed.append(field_id)
        return shaped, changed

    def read(self, resource: Resource, **keys: Any) -> Any:
        return self.api.json(resource.read.format(**keys), label="PJe releitura de campos")

    def write(self, resource: Resource, row: Any, **keys: Any) -> Any:
        target = row.get("id") if isinstance(row, dict) else None
        update = resource.update_path if target else None
        return self.api.call(
            "PUT" if update else resource.method,
            (update or resource.write).format(**keys, id=target),
            body=row,
            params=dict(resource.params) or None,
            label="PJe gravar campos",
        )

    def update(
        self,
        resource: Resource,
        row: dict,
        wanted: dict[str, Any],
        *,
        prepare: Callable[[dict, list[str]], None] | None = None,
        **keys: Any,
    ) -> list[str]:
        body, changed = self.patch(row, wanted)
        if changed:
            if prepare:
                prepare(body, changed)
            self.write(resource, body, **keys)
        return changed
