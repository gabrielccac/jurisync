"""Catálogos de autuação a partir dos inventários sanitizados do PJe-JT."""

import json
from pathlib import Path
from typing import Any

from jurisync import portals
from jurisync.connectors.pje.kz_filing.paths import (
    ACT_TYPES,
    BINDINGS,
    DISABILITIES,
    DISABILITY_OPTIONS,
    GOVERNMENT_SPHERES,
    PASSPORT,
    PF,
    PUBLIC_ENTITY_TYPES,
    PUBLIC_PERSON,
    REGISTRATION,
    REGISTRATION_REASON,
)
from jurisync.core.errors import InputError
from jurisync.core.filing.catalog import CatalogField, PortalCatalog, render_guide

DEFAULT_PORTAL = "trt5-1g"
OBSERVED = Path(__file__).with_name("observed")
PORTALS = frozenset(path.stem for path in OBSERVED.glob("*.json"))
PORTAL_REQUIRED = "Informe um portal PJe-JT com catálogo de autuação."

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
    "processo#processoJT.estado": "processo.estado",
    "processo#processoJT.municipio": "processo.municipio",
    "processo#processoJT.atividade": "processo.atividade_economica",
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
    "parte.pessoa_fisica#dataNascimentoSemCpf": "parte.data_nascimento_sem_cpf",
    "parte.pessoa_fisica#dataObito": "parte.data_obito",
    "parte.pessoa_fisica#escolaridade": "parte.escolaridade",
    "parte.pessoa_fisica#estadoCivil": "parte.estado_civil",
    "parte.pessoa_fisica#sexo": "parte.sexo",
    "parte.pessoa_fisica#etnia": "parte.etnia",
    "parte.pessoa_fisica#povoComunidadeEtnia": "parte.etnia_indigena",
    "parte.pessoa_fisica#profissao": "parte.profissao",
    "parte.pessoa_fisica#nacionalidade": "parte.nacionalidade",
    "parte.pessoa_fisica#ufNascimento": "parte.uf_nascimento",
    "parte.pessoa_fisica#naturalidade": "parte.municipio_nascimento",
    "parte.pessoa_fisica#passaporte": "parte.passaporte",
    "parte.pessoa_fisica#pais": "parte.pais_passaporte",
    "parte.pessoa_juridica#cnpj": "parte.cnpj",
    "parte.pessoa_juridica#naoPossuiCnpj": "parte.sem_cnpj",
    "parte.pessoa_juridica#nomeFantasia": "parte.nome_fantasia",
    "parte.pessoa_juridica#nomeResponsavel": "parte.nome_responsavel",
    "parte.pessoa_juridica#numeroCpfResponsavel": "parte.cpf_responsavel",
    "parte.pessoa_juridica#dataAbertura": "parte.data_abertura",
    "parte.pessoa_juridica#dataAberturaSemCnpj": "parte.data_abertura_sem_cnpj",
    "parte.pessoa_juridica#dataFimAtividade": "parte.data_encerramento",
    "parte.pessoa_juridica#situacao": "parte.situacao_cadastral",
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
        "parte.papel_outros",
        "documento.tipo",
        "documento.descricao",
        "processo.classe",
        "processo.prioridades",
        "parte.polo",
        "parte.tipo_pessoa",
        "parte.cpf",
        "parte.cnpj",
        "representante.tipo",
        "representante.cpf",
        "representante.nome",
        "representante.oab_numero",
        "representante.oab_uf",
        "documento.arquivo",
        "documento.formato_principal",
    }
)
SECOND_DEGREE_FIELDS = {
    "processo#tipoAto": "processo.tipo_ato",
    "processo#processosAssociados": "processo.processos_associados",
    "processo#orgaoJulgadorColegiado": "processo.orgao_julgador",
}
PARTIAL = {
    "documento.arquivo": "PDF, conferido no portal pelo tamanho, título e tipo",
}
READ_ONLY_FIELDS = {
    "parte.situacao_cpf": "Campo readonly no formulário de PF. GET /pessoas/fisicas/cpf/{cpf} traz "
    "situacaoCpfReceitaFederal.descricao.",
    "parte.data_abertura": "No cadastro por CNPJ, GET /pessoas/juridicas traz dataAbertura e a tela só habilita "
    "a edição para administrador. O cadastro sem CNPJ tem outra regra.",
    "parte.situacao_cadastral": "GET /pessoas/juridicas traz situacaoCnpjReceitaFederal. O resumo exibe o valor da Receita.",
    "parte.ramo_atividade": "O cadastro exibe dsRamoAtividade e codigoRamoAtividade obtidos pelo CNPJ.",
    "parte.orgao_vinculacao": "No seletor de autoridade, nomeOrgaoVinculacao vem da consulta e é readonly.",
    "parte.autoridade_judicial": "O seletor exibe o atributo judicial do cadastro com disabled=true.",
    "processo.orgao_julgador": "O portal determina o órgão na distribuição. O módulo de autuação exibe o órgão "
    "prevento em Processos Não Distribuídos e não oferece seleção de órgão julgador nos dados iniciais.",
}
BLOCKED = {
    "processo.competencia": "O seletor de competência no módulo de autuação envia a escolha no protocolo. "
    "O bundle não persiste a escolha no rascunho.",
    "processo.distribuir_plantao": "O diálogo de plantão devolve o valor à chamada salvarAlteracoesEProtocolarProcesso.",
    "processo.perspectiva_de_genero": "O componente condiciona o seletor ao estado distribuído ou aguardando distribuição.",
    "parte.sexo": "O formulário de dados da pessoa física fixa disabled=true no seletor codigoSexo.",
    "parte.data_nascimento": "Na PF já cadastrada, a tela exige perfil de administrador para editar dataNascimento.",
    "parte.nome_fantasia": "O formulário de PJ usa readonly quando ehAdministrador é falso.",
    "parte.nome_responsavel": "O formulário de PJ usa readonly quando ehAdministrador é falso.",
    "parte.cpf_responsavel": "O formulário de PJ usa readonly quando ehAdministrador é falso.",
    "parte.data_encerramento": "O formulário de PJ exige ehAdministrador para editar dataFimAtividade.",
    "processo.processos_associados": "A aba de autuação lista `GET /processos/id/{draft}/associados`. "
    "No módulo de distribuição, `perfilPodeIncluirProcessosAssociados` reserva a inclusão aos perfis do tribunal.",
}
NOTES = {
    "processo.jurisdicao": "GET /dominio/jurisdicoes e POST de autuação. Confira jurisdicao.id na releitura do processo.",
    "processo.classe": "GET de classes por jurisdição e POST de autuação. Confira classeJudicial.id na releitura.",
    "processo.assuntos": "POST e GET de assuntos do rascunho. O primeiro assunto da lista é o principal.",
    "processo.prioridades": "POST e GET de prioridades do rascunho. O padrão é a parte ativa.",
    "processo.processo_referencia": "o portal exige para determinadas classes",
    "parte.polo": "POST e GET de partes do rascunho. Informe ao menos uma parte ativa e uma passiva.",
    "parte.nome": "A seleção confere a grafia no cadastro e na parte retornada por GET de partes.",
    "parte.papel_polo_ativo": "Tipo da classe por GET tipospartedospolos e releitura de idTipoParte no polo ativo.",
    "parte.papel_polo_passivo": "Tipo da classe por GET tipospartedospolos e releitura de idTipoParte no polo passivo.",
    "parte.tipo_pessoa": "GET de partes e cadastro. Use CPF para PF e CNPJ para PJ.",
    "parte.cpf": "busca em GET /pessoas/fisicas/cpf/{cpf} e conferência no polo escolhido",
    "parte.cnpj": "busca em GET /pessoas/juridicas e conferência no polo escolhido",
    "parte.papel_outros": "Domínio GET /dominio/tiposparte?apenasTerceiros=true. Conferido em GET de partes.",
    "representante.tipo": "ADVOGADO para identificação por CPF e OAB. POST porParteAdvogados e GET de partes.",
    "representante.cpf": "Conferido no cadastro OAB e na leitura de representantes da parte.",
    "representante.nome": "Conferido no cadastro OAB e na leitura de representantes da parte.",
    "representante.oab_numero": "Conferido em GET /pessoas/fisicas/advogados/{id} pelo CPF do representante.",
    "representante.oab_uf": "Conferida em GET /pessoas/fisicas/advogados/{id} pelo CPF do representante.",
    REGISTRATION_REASON: "Obrigatório quando o pedido muda dados de cadastro, após comparar a releitura. "
    "Segue no objeto cadastral quando a operação aceita motivo. O relatório guarda somente os ids dos campos alterados.",
    "documento.tipo": "Tipo nos parâmetros da minuta e conferência de idTipoDocumento após salvar.",
    "documento.descricao": "Título gravado e conferido nos metadados da minuta e na lista de anexos.",
    "documento.formato_principal": "tipoArquivo dos metadados da minuta, PDF ou HTML",
}
LABOR_NOTE = (
    "Aba Informações da Justiça do Trabalho. O PJe não protocola com este campo vazio. Se o caso não trouxer o dado, "
    "pergunte ao advogado."
)
LABOR_NOTES = {
    "processo.estado": f"{LABOR_NOTE} Gravado junto com o município.",
    "processo.municipio": f"{LABOR_NOTE} A tela não diz qual local usar. Confirme com o advogado.",
    "processo.atividade_economica": f"{LABOR_NOTE} É a atividade da empresa ré, em lista própria do PJe. "
    "O CNAE do cadastro serve só de referência.",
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
    "processo.jurisdicao": "`{command}`",
    "processo.classe": "`{command} --jurisdicao J`",
    "processo.assuntos": "`{command} --jurisdicao J --classe C --assunto BUSCA`",
    "processo.prioridades": "`{command}`",
    "parte.papel_polo_ativo": "`{command} --jurisdicao J --classe C`",
    "parte.papel_polo_passivo": "`{command} --jurisdicao J --classe C`",
    "parte.papel_outros": "`{command} --jurisdicao J --classe C`",
    "documento.tipo": "`{command} --draft-id ID` (rascunho existente)",
}
FIXED_OPTIONS = {
    "processo.tipo_ato": tuple(ACT_TYPES.values()),
    "parte.esfera_governamental": tuple(GOVERNMENT_SPHERES),
    "parte.tipo_entidade": tuple(PUBLIC_ENTITY_TYPES),
    "processo.prioridade_deficiencias": tuple(DISABILITY_OPTIONS),
}


def control_key(control: dict[str, Any]) -> str:
    return f"{control['screen']}#{control['control']}"


def observed(portal: str = DEFAULT_PORTAL) -> dict[str, Any]:
    if portal not in PORTALS:
        raise InputError(PORTAL_REQUIRED)
    return json.loads((OBSERVED / f"{portal}.json").read_text(encoding="utf-8"))


def _class_observations(inventory: dict[str, Any]) -> tuple[str, ...]:
    domains = inventory.get("dominios", {})
    notes = []
    for jurisdiction in domains.get("jurisdicoes", ()):
        classes = [
            f"{item['descricao']} ({item['sigla']})"
            for item in domains.get("classes", ())
            if item.get("jurisdicao") == jurisdiction["id"]
        ]
        if classes:
            notes.append(f"{jurisdiction['descricao']} oferece {', '.join(classes)}.")
    return tuple(notes)


def build_catalog(portal: str = DEFAULT_PORTAL) -> PortalCatalog:
    inventory = observed(portal)
    keys = [control_key(control) for control in inventory["controls"]]
    second_degree = portals.pje(portal).instance == "2g"
    field_ids = FIELD_IDS | SECOND_DEGREE_FIELDS if second_degree else FIELD_IDS
    if inventory["portal"] != portal or set(keys) != field_ids.keys() or len(set(keys)) != len(keys):
        raise ValueError(f"O inventário e a classificação dos controles de {portal} divergem.")
    command = f"kz_filing options --portal {portal}"
    fields = []
    for key, control in zip(keys, inventory["controls"], strict=True):
        field_id = field_ids[key]
        kind = control["kind"]
        options = FIXED_OPTIONS.get(field_id, tuple(control.get("options", ())))
        binding = BINDINGS.get(field_id)
        template = OPTION_SOURCES.get(field_id)
        source = template.format(command=command) if template else None
        if binding and binding.domain:
            source = f"`{command} --field {field_id}` (`GET {binding.domain.path}`)"
        if not source and not options and kind in ("choice", "multi_choice"):
            source = "formulário do PJe-JT"
        if field_id in READ_ONLY_FIELDS:
            status, note = "do portal", READ_ONLY_FIELDS[field_id]
        elif field_id in BLOCKED:
            status, note = "bloqueado", BLOCKED[field_id]
        elif binding:
            status = "preenche"
            resource = binding.resource
            note = (
                f"`{resource.method} {resource.write}`, releitura em `GET {resource.read}`, caminho `{binding.path}`."
            )
            if field_id in LABOR_NOTES:
                note += f" {LABOR_NOTES[field_id]}"
            if resource == PF:
                note += (
                    " A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle."
                )
            if field_id == "processo.prioridade_parte":
                note += " Informe o nome da parte beneficiária ou use ativo/passivo para a primeira parte do polo."
            if resource == DISABILITIES:
                note = (
                    "Códigos do enum do bundle, gravados e relidos em /pessoas/fisicas/{person}/deficiencias/codigos."
                )
            if resource == PASSPORT:
                note = "CPF no fluxo brasileiro. No passaporte, selecione o país emissor e confira o ID da PF no polo."
            if resource == PUBLIC_PERSON:
                choices = GOVERNMENT_SPHERES if field_id == "parte.esfera_governamental" else PUBLIC_ENTITY_TYPES
                labels = ", ".join(f"{code} ({label})" for code, label in choices.items())
                note = f"Filtro {binding.path} em GET /pessoas/juridicas. Use {labels}. Confira o ente no polo."
            if resource == REGISTRATION:
                note = "Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo."
            if field_id == "parte.documento_identificacao.outro":
                note += (
                    " Informe tipo, número, nome e data de expedição. Se o tipo exigir, inclua órgão expedidor e UF."
                )
            if field_id == "processo.valor_causa":
                note += " Máximo de R$ 9.999.999.999,99. Confira os limites da classe e a exceção para ente público no rito ordinário."
            if field_id == "processo.juizo_100_digital":
                note += " Confira o e-mail e o celular com DDD dos advogados do polo ativo e o endereço do responsável no PJe."
        elif field_id in FILLED or field_id == REGISTRATION_REASON:
            status, note = "preenche", NOTES.get(field_id, PARTIAL.get(field_id, ""))
        elif field_id in PARTIAL:
            status, note = "parcial", PARTIAL[field_id]
        else:
            raise ValueError(f"Controle sem classificação no catálogo de {portal}: {field_id}.")
        fields.append(
            CatalogField(
                id=field_id,
                scope=control["screen"],
                label=control["label"],
                kind=kind,
                status=status,
                required=control["required"] and not control.get("conditional"),
                repeated=field_id in {"processo.assuntos", "processo.prioridades"},
                depends_on=(
                    (
                        "parte.nome_social",
                        "parte.contato.email",
                        "parte.endereco.cep",
                        "parte.documento_identificacao.tipo",
                        "parte.outro_nome.nome",
                        "processo.prioridade_deficiencias",
                    )
                    if field_id == REGISTRATION_REASON
                    else binding.depends_on
                    if binding and binding.depends_on
                    else DEPENDENCIES.get(field_id, ())
                ),
                options=options,
                option_count=control.get("optionCount"),
                options_from=source,
                notes=" ".join(filter(None, (note, inventory.get("notas_controles", {}).get(field_id)))),
            )
        )
    fields.append(
        CatalogField(
            id="processo.cadastrar_autor",
            scope="processo",
            label="Cadastrar autor ausente",
            kind="boolean",
            status="preenche",
            notes="Autoriza cadastrar o autor por CPF quando não consta no PJe-JT. O cadastro é relido antes do vínculo.",
        )
    )
    return PortalCatalog(
        portal=portal,
        family="pje-jt-kz",
        source=inventory["source"],
        fields=tuple(fields),
        write_status=inventory.get("estado_da_escrita", "não validada" if second_degree else "validada"),
        observations=(*inventory.get("observacoes", ()), *_class_observations(inventory)),
        options_help=(
            "",
            "Execute `python -m jurisync.connectors.pje.kz_filing` com os comandos abaixo.",
            "Use `validate --request PEDIDO` para validar sem sessão,",
            "`create-fill --request PEDIDO --run DIR` para preparar e",
            "`verify --request PEDIDO --run DIR` para reler o rascunho.",
            "",
            "A classe define os papéis dos polos. Use `options` para consultar os papéis e copiar os rótulos.",
            f"O domínio geral de documentos retornou {inventory['documentos_dominio']} tipos.",
            (
                f"A minuta do rascunho de teste retornou {inventory['anexos_da_minuta_observados']} tipos de anexo."
                " Use `options --run DIR` e copie o rótulo de `tiposAnexo` da minuta do seu rascunho."
                if "anexos_da_minuta_observados" in inventory
                else "Os tipos de anexo aceitos vêm dos parâmetros da minuta de um rascunho já existente."
            ),
            "Informe o valor da causa como texto em reais, maior que zero.",
            inventory.get(
                "nota_recorte",
                f"Os totais de classes e assuntos referem-se ao recorte {inventory['capital']} e Rito Ordinário.",
            ),
            *inventory.get("notas_autuacao", ()),
            "A conferência de classe, assunto, papel e cadastros usa a API do PJe antes da criação do rascunho.",
            "Informe os advogados por CPF, nome, número e UF da OAB. Sem lista, o polo ativo usa o advogado da sessão.",
            "Use objetos `contato`, `documento_identificacao` e `outro_nome` dentro da parte.",
            "Para domínios de município, informe `--uf`; use `--search` para pesquisar pelo rótulo.",
            "Para Editor HTML, informe `texto_editor` na petição principal no lugar de `arquivo`.",
            "As linhas de texto viram parágrafos no editor.",
            "Alterações de pessoa, contato, endereço, identificação e outros nomes afetam o cadastro global.",
            "Envie apenas os valores a gravar ou conferir. O motor compara os existentes e dispensa gravações iguais.",
        ),
    )


LABOR_EXAMPLE = {
    "estado": "BA",
    "municipio": "Município Fictício",
    "atividade_economica": "ATIVIDADE QUE O PORTAL MOSTRA",
}


def guide(portal: str = DEFAULT_PORTAL) -> str:
    inventory = observed(portal)
    example = inventory.get(
        "exemplo",
        {
            "processo": {
                "jurisdicao": inventory["capital"],
                "classe": inventory["classe_recorte"],
                "assuntos": [{"codigo": "00000", "busca": "texto da busca", "nome": "NOME QUE O PORTAL MOSTRA"}],
                "valor_causa": "1.000,00",
                "justica_gratuita": True,
                "tutela_liminar": False,
                "segredo_justica": False,
                "juizo_100_digital": False,
                **LABOR_EXAMPLE,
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
    return render_guide(
        build_catalog(portal),
        subject_options_command=f"kz_filing options --portal {portal} --jurisdicao J --classe C --assunto BUSCA",
        example={"portal": portal, **example},
    )
