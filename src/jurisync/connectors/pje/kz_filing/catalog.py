"""Catálogo de autuação do TRT5 a partir do inventário sanitizado do PJe-JT."""

import json
from pathlib import Path
from typing import Any

from jurisync.core.filing.catalog import CatalogField, PortalCatalog, render_guide

PORTAL = "trt5-1g"
OBSERVED = Path(__file__).with_name("observed") / f"{PORTAL}.json"

FIELD_IDS = {
    "processo#jurisdicao": "processo.jurisdicao",
    "processo#classeJudicial": "processo.classe",
    "processo#numeroProcessoReferencia": "processo.processo_referencia",
    "processo#assunto": "processo.assuntos",
    "processo#competencia": "processo.competencia",
    "processo#distribuirNoPlantao": "processo.distribuir_plantao",
    "processo#justicaGratuita": "processo.justica_gratuita",
    "processo#liminarOuTutela": "processo.tutela_liminar",
    "processo#segredoDeJustica": "processo.segredo_justica",
    "processo#juizoDigital": "processo.juizo_100_digital",
    "processo#perspectivaDeGenero": "processo.perspectiva_de_genero",
    "processo#valorDaCausa": "processo.valor_causa",
    "processo#prioridadeProcessual": "processo.prioridades",
    "processo#prioridade.idPessoa": "processo.prioridade_parte",
    "processo#prioridade.deficiencias": "processo.prioridade_deficiencias",
    "parte#polo": "parte.polo",
    "parte#descricaoTipoPartePoloAtivo": "parte.papel_polo_ativo",
    "parte#descricaoTipoPartePoloPassivo": "parte.papel_polo_passivo",
    "parte#tipoParteTerceiro": "parte.papel_outros",
    "parte#tipoPessoa": "parte.tipo_pessoa",
    "parte#nome": "parte.nome",
    "parte#autoridade": "parte.autoridade",
    "parte#autoridadeJudicial": "parte.autoridade_judicial",
    "parte#tipoEntidade": "parte.tipo_entidade",
    "parte#esferaGovernamental": "parte.esfera_governamental",
    "parte#orgaoVinculacao": "parte.orgao_vinculacao",
    "parte#motivo": "parte.motivo_alteracao_cadastral",
    "parte.pessoa_fisica#cpf": "parte.cpf",
    "parte.pessoa_fisica#brasileiro": "parte.brasileiro",
    "parte.pessoa_fisica#naoPossuiCpf": "parte.sem_cpf",
    "parte.pessoa_fisica#situacaoCpfReceitaFederal": "parte.situacao_cpf",
    "parte.pessoa_fisica#nomeOuAlcunha": "parte.nome_no_processo",
    "parte.pessoa_fisica#nomeSocial": "parte.nome_social",
    "parte.pessoa_fisica#genitor": "parte.nome_genitor",
    "parte.pessoa_fisica#genitora": "parte.nome_genitora",
    "parte.pessoa_fisica#dataNascimento": "parte.data_nascimento",
    "parte.pessoa_fisica#dataObito": "parte.data_obito",
    "parte.pessoa_fisica#escolaridade": "parte.escolaridade",
    "parte.pessoa_fisica#estadoCivil": "parte.estado_civil",
    "parte.pessoa_fisica#sexo": "parte.sexo",
    "parte.pessoa_fisica#etnia": "parte.etnia",
    "parte.pessoa_fisica#povoComunidadeEtnia": "parte.etnia_indigena",
    "parte.pessoa_fisica#profissao": "parte.profissao",
    "parte.pessoa_fisica#nacionalidade": "parte.nacionalidade",
    "parte.pessoa_fisica#naturalidade": "parte.municipio_nascimento",
    "parte.pessoa_fisica#passaporte": "parte.passaporte",
    "parte.pessoa_fisica#pais": "parte.pais_passaporte",
    "parte.pessoa_juridica#cnpj": "parte.cnpj",
    "parte.pessoa_juridica#naoPossuiCnpj": "parte.sem_cnpj",
    "parte.pessoa_juridica#nomeFantasia": "parte.nome_fantasia",
    "parte.pessoa_juridica#nomeResponsavel": "parte.nome_responsavel",
    "parte.pessoa_juridica#numeroCpfResponsavel": "parte.cpf_responsavel",
    "parte.pessoa_juridica#dataAbertura": "parte.data_abertura",
    "parte.pessoa_juridica#dataFimAtividade": "parte.data_encerramento",
    "parte.pessoa_juridica#situacao": "parte.situacao_cadastral",
    "parte.pessoa_juridica#atividadeEconomica": "parte.atividade_economica",
    "parte.pessoa_juridica#ramoAtividade": "parte.ramo_atividade",
    "parte.endereco#pais": "parte.endereco.pais",
    "parte.endereco#nroCep": "parte.endereco.cep",
    "parte.endereco#estado": "parte.endereco.uf",
    "parte.endereco#municipio": "parte.endereco.cidade",
    "parte.endereco#bairro": "parte.endereco.bairro",
    "parte.endereco#logradouro": "parte.endereco.logradouro",
    "parte.endereco#numero": "parte.endereco.numero",
    "parte.endereco#complemento": "parte.endereco.complemento",
    "parte.endereco#correspondencia": "parte.endereco.correspondencia",
    "parte.endereco#enderecoDesconhecido": "parte.endereco.desconhecido",
    "parte.contato#email": "parte.contato.email",
    "parte.contato#dddCelular": "parte.contato.ddd_celular",
    "parte.contato#numeroCelular": "parte.contato.celular",
    "parte.contato#podeUsarCelularParaMensagem": "parte.contato.celular_mensagens",
    "parte.contato#dddResidencial": "parte.contato.ddd_residencial",
    "parte.contato#numeroResidencial": "parte.contato.telefone_residencial",
    "parte.contato#dddComercial": "parte.contato.ddd_comercial",
    "parte.contato#numeroComercial": "parte.contato.telefone_comercial",
    "parte.documento_identificacao#possuiOutroDocumento": "parte.documento_identificacao.outro",
    "parte.documento_identificacao#tipoDocumentoIdentificacao": "parte.documento_identificacao.tipo",
    "parte.documento_identificacao#numeroDocumento": "parte.documento_identificacao.numero",
    "parte.documento_identificacao#nomeNoDocumento": "parte.documento_identificacao.nome",
    "parte.documento_identificacao#orgaoExpedidorDocumento": "parte.documento_identificacao.orgao_expedidor",
    "parte.documento_identificacao#ufExpedidor": "parte.documento_identificacao.uf",
    "parte.documento_identificacao#dataExpedicaoDoc": "parte.documento_identificacao.data_expedicao",
    "parte.documento_identificacao#documentoUtilizadoFalsamente": "parte.documento_identificacao.falso",
    "parte.outro_nome#outroNome": "parte.outro_nome.nome",
    "parte.outro_nome#registroComplementar": "parte.registro_complementar",
    "representante#tipoRepresentante": "representante.tipo",
    "representante#cpf": "representante.cpf",
    "representante#nomePessoaPesquisada": "representante.nome",
    "representante#numeroOab": "representante.oab_numero",
    "representante#ufOab": "representante.oab_uf",
    "documento#conteudoBase64": "documento.arquivo",
    "documento#idTipo": "documento.tipo",
    "documento#titulo": "documento.descricao",
    "documento#tipoArquivo": "documento.formato_principal",
    "documento#conteudoHtml": "documento.texto_editor",
    "documento#sigiloso": "documento.sigiloso",
}

FILLED = frozenset(
    {
        "processo.jurisdicao",
        "processo.assuntos",
        "processo.valor_causa",
        "processo.justica_gratuita",
        "processo.tutela_liminar",
        "processo.segredo_justica",
        "processo.juizo_100_digital",
        "parte.nome",
        "parte.papel_polo_ativo",
        "parte.papel_polo_passivo",
        "documento.tipo",
        "documento.descricao",
    }
)
PARTIAL = {
    "processo.classe": "classes que dispensam processo de referência obrigatório",
    "processo.prioridades": "prioridades do processo por rótulo, sem beneficiário individual nem dados de deficiência",
    "parte.polo": "uma parte no polo ativo e uma no passivo",
    "parte.tipo_pessoa": "Física no polo ativo e Jurídica no passivo",
    "parte.cpf": "somente do reclamante (pessoa física já cadastrada)",
    "parte.cnpj": "somente do reclamado (pessoa jurídica já cadastrada)",
    "parte.endereco.cep": "do autor, seleciona endereço já cadastrado pelo CEP, número e complemento",
    "parte.endereco.numero": "do autor, selecione um endereço cadastrado informando o número",
    "parte.endereco.complemento": "do autor, informe para distinguir registros com mesmo CEP e número",
    "representante.tipo": "um ADVOGADO do autor, titular da sessão",
    "representante.cpf": "do ADVOGADO titular da sessão",
    "representante.nome": "do ADVOGADO titular da sessão",
    "representante.oab_numero": "do ADVOGADO titular da sessão",
    "representante.oab_uf": "do ADVOGADO titular da sessão",
    "documento.arquivo": "PDF, conferido no portal pelo tamanho, título e tipo",
    "documento.formato_principal": "Arquivo PDF apenas",
}
NOTES = {
    "processo.assuntos": "o primeiro assunto da lista é o principal",
    "processo.processo_referencia": "o portal exige para determinadas classes",
    "processo.perspectiva_de_genero": "a tela exibe em processo distribuído ou aguardando distribuição",
    "documento.tipo": "Petição Inicial para o principal; para anexos, copie o rótulo dos tipos da minuta",
}
DEPENDENCIES = {
    "processo.classe": ("processo.jurisdicao",),
    "processo.assuntos": ("processo.jurisdicao", "processo.classe"),
    "processo.processo_referencia": ("processo.classe",),
    "parte.papel_polo_ativo": ("processo.classe", "parte.polo"),
    "parte.papel_polo_passivo": ("processo.classe", "parte.polo"),
    "parte.papel_outros": ("parte.polo",),
    "parte.cpf": ("parte.tipo_pessoa",),
    "parte.cnpj": ("parte.tipo_pessoa",),
    "documento.texto_editor": ("documento.formato_principal",),
}
OPTION_SOURCES = {
    "processo.jurisdicao": "`kz_filing options --portal trt5-1g`",
    "processo.classe": "`kz_filing options --portal trt5-1g --jurisdicao J`",
    "processo.assuntos": "`kz_filing options --portal trt5-1g --jurisdicao J --classe C --assunto BUSCA`",
    "processo.prioridades": "`kz_filing options --portal trt5-1g`",
    "parte.papel_polo_ativo": "`kz_filing options --portal trt5-1g --jurisdicao J --classe C`",
    "parte.papel_polo_passivo": "`kz_filing options --portal trt5-1g --jurisdicao J --classe C`",
    "documento.tipo": "`kz_filing options --portal trt5-1g --draft-id ID` (rascunho existente)",
}


def control_key(control: dict[str, Any]) -> str:
    return f"{control['screen']}#{control['control']}"


def observed() -> dict[str, Any]:
    return json.loads(OBSERVED.read_text(encoding="utf-8"))


def build_catalog() -> PortalCatalog:
    inventory = observed()
    keys = [control_key(control) for control in inventory["controls"]]
    if set(keys) != FIELD_IDS.keys() or len(set(keys)) != len(keys):
        raise ValueError("O inventário e a classificação dos controles do TRT5 divergem.")
    fields = []
    for key, control in zip(keys, inventory["controls"], strict=True):
        field_id = FIELD_IDS[key]
        kind = control["kind"]
        options = tuple(control.get("options", ()))
        source = OPTION_SOURCES.get(field_id)
        if not source and not options and kind in ("choice", "multi_choice"):
            source = "formulário do PJe-JT"
        status = "preenche" if field_id in FILLED else "parcial" if field_id in PARTIAL else "pendente"
        fields.append(
            CatalogField(
                id=field_id,
                scope=control["screen"],
                label=control["label"],
                kind=kind,
                status=status,
                required=control["required"] and not control.get("conditional"),
                repeated=field_id in {"processo.assuntos", "processo.prioridades"},
                depends_on=DEPENDENCIES.get(field_id, ()),
                options=options,
                option_count=control.get("optionCount"),
                options_from=source,
                notes=PARTIAL.get(field_id, NOTES.get(field_id, "")),
            )
        )
    return PortalCatalog(
        portal=PORTAL,
        family="pje-jt-kz",
        source=inventory["source"],
        fields=tuple(fields),
        options_help=(
            "",
            "Execute `python -m jurisync.connectors.pje.kz_filing` com os comandos abaixo.",
            "Use `validate --request PEDIDO` para validar sem sessão,",
            "`create-fill --request PEDIDO --run DIR` para preparar e",
            "`verify --request PEDIDO --run DIR` para reler o rascunho.",
            "",
            "A classe define os papéis dos polos. Use `options` para consultar os papéis e copiar os rótulos.",
            "Os tipos de anexo vêm da minuta de um rascunho já existente. A consulta apenas lê esse rascunho.",
            "Informe o valor da causa como texto em reais, maior que zero.",
            "Os totais de classes e assuntos referem-se ao recorte Salvador e Rito Ordinário, respectivamente.",
            "A conferência de classe, assunto, papel e cadastros usa a API do PJe antes da criação do rascunho.",
        ),
    )


def guide() -> str:
    return render_guide(
        build_catalog(),
        subject_options_command="kz_filing options --portal trt5-1g --jurisdicao J --classe C --assunto BUSCA",
        example={
            "portal": PORTAL,
            "processo": {
                "jurisdicao": "Salvador",
                "classe": "Ação Trabalhista - Rito Ordinário",
                "assuntos": [{"codigo": "00000", "busca": "texto da busca", "nome": "NOME QUE O PORTAL MOSTRA"}],
                "valor_causa": "1.000,00",
                "justica_gratuita": True,
                "tutela_liminar": False,
                "segredo_justica": False,
                "juizo_100_digital": False,
            },
            "partes": [
                {
                    "polo": "ativo",
                    "papel": "RECLAMANTE",
                    "tipo_pessoa": "Física",
                    "cpf": "123.456.789-09",
                    "nome": "PESSOA FICTÍCIA",
                },
                {
                    "polo": "passivo",
                    "papel": "RECLAMADO",
                    "tipo_pessoa": "Jurídica",
                    "cnpj": "11.222.333/0001-00",
                    "nome": "EMPRESA FICTÍCIA LTDA",
                },
            ],
            "documentos": [{"arquivo": "peticao.pdf", "principal": True, "tipo": "Petição Inicial"}],
        },
    )
