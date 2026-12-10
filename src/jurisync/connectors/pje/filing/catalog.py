"""The PJe (JSF) family's field map, and each portal's catalog built from what its inventory observed.

``observed/<portal>.json`` lists every control the autuação of that portal showed (an inventory of a test draft,
read-only: each tab, each party form for every pole and person type, the person's sub-tabs, the representative
form), without any value: screen, control, kind, label, whether it is marked required and, for a short fixed list,
its options. ``opcoes`` is a dated copy of selector labels, organized by matéria and jurisdição where applicable.
``nos_de_assunto`` records TPU branch codes seen in paths of selectable results, with examples of those results.
``FIELDS`` says which catalog field each observed control belongs to; ``IGNORED`` names the controls that
are not a field of the filing (a lookup's read-only result, a document exclusion's reason).

``build_catalog`` refuses an observed control that matches no field and is not ignored, or that matches two: a new
control in the portal must be classified before the catalog builds. A field is in a portal's catalog only when that
portal showed one of its controls (or the field is structural, ``always``), so the catalog says what *this* portal
offers. ``status`` says what the Jurisync fills today (see ``core.filing.catalog``).
"""

import json
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path
from typing import Any

from jurisync.core.filing.catalog import (
    MAX_GUIDE_OPTIONS,
    CatalogField,
    FieldKind,
    ObservedOptions,
    PortalCatalog,
    Scope,
    Status,
)

OBSERVED = Path(__file__).with_name("observed")
FAMILY = "pje-jsf"
OPTIONS_COMMAND = "python -m jurisync.connectors.pje.filing.generic"


@dataclass(frozen=True)
class Flat:
    """Where a simple field is: its tab, its form, its control (the name after the form's) and the form's save
    button; ``flat.set_flat`` fills and reads any field so placed."""

    tab: str
    form: str
    control: str
    save: str


@dataclass(frozen=True)
class FieldDef:
    id: str
    scope: Scope
    label: str
    kind: FieldKind
    status: Status
    patterns: tuple[str, ...] = ()  # "screen#control" globs of the observed controls that are this field
    notes: str = ""
    repeated: bool = False
    depends_on: tuple[str, ...] = ()
    options_from: str | None = None
    options: tuple[str, ...] = ()  # fixed options of a structural field
    required: bool = False  # required even when the portal does not mark it
    always: bool = False  # structural: in every portal of the family, with no control of its own
    flat: Flat | None = None  # a simple field the generic engine fills (``flat.set_flat``)


PF = ("parte:*:informacoesPessoais", "parte:editar:ativo")
PJ = ("parte:*:informacoesPessoaisPJ", "parte:editar:passivo", "parte:editar:outros")
ADDRESS = "parte:*:enderecoUsuario"
FROM_RECEITA = "vem do cadastro da Receita pelo CPF; o Jurisync confere, não altera"


def _on(screens: tuple[str, ...], *controls: str) -> tuple[str, ...]:
    return tuple(f"{screen}#{control}" for screen in screens for control in controls)


FIELDS: tuple[FieldDef, ...] = (
    # -- processo ------------------------------------------------------------------------------------------------
    FieldDef(
        "processo.materia",
        "processo",
        "Matéria (área do direito)",
        "choice",
        "preenche",
        ("tab:form#areaDireitoCombo",),
    ),
    FieldDef(
        "processo.jurisdicao",
        "processo",
        "Jurisdição",
        "choice",
        "preenche",
        ("tab:form#jurisdicaoCombo",),
        depends_on=("processo.materia",),
        options_from="`pje_list_filing_options` ou `generic options` com `--materia`",
    ),
    FieldDef(
        "processo.classe",
        "processo",
        "Classe judicial",
        "choice",
        "preenche",
        ("tab:form#classeJudicialCombo",),
        depends_on=("processo.materia", "processo.jurisdicao"),
        options_from="`pje_list_filing_options` ou `generic options` com `--materia` e `--jurisdicao`",
    ),
    FieldDef(
        "processo.assuntos",
        "processo",
        "Assuntos (o primeiro é o principal)",
        "lookup",
        "preenche",
        ("tab:assunto#assuntoCompleto", "tab:assunto#codAssuntoTrf"),
        repeated=True,
        required=True,
        depends_on=("processo.classe",),
        options_from="`pje_search_filing_subjects` ou `generic options --run DIR --assunto`",
        notes="Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ.",
    ),
    FieldDef(
        "processo.justica_gratuita",
        "processo",
        "Justiça gratuita",
        "boolean",
        "preenche",
        ("tab:processoPrioridadeProcesso#justicaGratuitaSelectOneRadio",),
    ),
    FieldDef(
        "processo.tutela_liminar",
        "processo",
        "Pedido de tutela ou liminar",
        "boolean",
        "preenche",
        ("tab:processoPrioridadeProcesso#tutelaLiminarSelectOneRadio",),
    ),
    FieldDef(
        "processo.valor_causa",
        "processo",
        "Valor da causa (R$)",
        "money",
        "preenche",
        ("tab:processoPrioridadeProcesso#valorCausa",),
        required=True,
    ),
    FieldDef(
        "processo.segredo_justica",
        "processo",
        "Segredo de justiça (gravado à parte)",
        "boolean",
        "preenche",
        ("tab:processoPrioridadeProcesso#selectOneRadio",),
        flat=Flat("processoPrioridadeProcesso", "frmSegredoSig", "selectOneRadio", "grvSegredo"),
    ),
    # Revealed only when segredo de justiça is Sim, and then required (TRF5, live run 12/2026): not in a read-only
    # inventory of a draft without segredo, so observed by hand from that run.
    FieldDef(
        "processo.segredo_justica_motivo",
        "processo",
        "Motivo do segredo de justiça (obrigatório quando há segredo)",
        "choice",
        "preenche",
        ("tab:processoPrioridadeProcesso#observacaoSegredo",),
        depends_on=("processo.segredo_justica",),
        flat=Flat("processoPrioridadeProcesso", "frmSegredoSig", "observacaoSegredo", "grvSegredo"),
    ),
    FieldDef(
        "processo.prioridades",
        "processo",
        "Prioridades de tramitação",
        "multi_choice",
        "parcial",
        ("tab:processoPrioridadeProcesso#prioridadeProcesso",),
        repeated=True,
        options_from="`pje_list_filing_options` com `runId` ou `generic options` com `--run DIR`",
        notes="Uma prioridade por pedido.",
    ),
    FieldDef(
        "processo.juizo_100_digital",
        "processo",
        "Juízo 100% Digital",
        "boolean",
        "preenche",
        ("tab:processoPrioridadeProcesso#solicitadoJuizo100PorCentoDigitalSelectOneRadio",),
        flat=Flat(
            "processoPrioridadeProcesso",
            "formAdicionarCaracteristicasProcesso",
            "solicitadoJuizo100PorCentoDigitalSelectOneRadio",
            "salvaCaracteristicaProcessoButton",
        ),
    ),
    # -- parte ---------------------------------------------------------------------------------------------------
    FieldDef(
        "parte.polo",
        "parte",
        "Polo da parte",
        "choice",
        "parcial",
        always=True,
        required=True,
        options=("ativo", "passivo", "outros"),
        notes="Um autor pessoa física. Um órgão público no passivo e órgãos públicos em outros.",
    ),
    FieldDef(
        "parte.papel_polo_ativo",
        "parte",
        "Tipo da parte no polo ativo",
        "choice",
        "parcial",
        ("parte:ativo:open#j_id", "parte:ativo:step#j_id", "parte:busca:*#j_id", "parte:editar:ativo#tpParteAlteracao"),
        depends_on=("processo.classe", "parte.polo"),
        notes="só AUTOR (ou REQUERENTE)",
    ),
    FieldDef(
        "parte.papel_polo_passivo",
        "parte",
        "Tipo da parte no polo passivo",
        "choice",
        "parcial",
        ("parte:passivo:open#j_id", "parte:passivo:step#j_id", "parte:editar:passivo#tpParteAlteracao"),
        depends_on=("processo.classe", "parte.polo"),
        notes="só RÉU, de órgão público",
    ),
    FieldDef(
        "parte.papel_outros",
        "parte",
        "Participação (outros participantes)",
        "choice",
        "parcial",
        (
            "parte:outros:open#comboParticipacao",
            "parte:editar:outros#comboParticipacao",
            "parte:editar:outros#tpParteAlteracao",
        ),
        depends_on=("processo.classe", "parte.polo"),
        notes="só órgão público",
    ),
    FieldDef(
        "parte.tipo_pessoa",
        "parte",
        "Tipo de pessoa",
        "choice",
        "parcial",
        ("parte:*#tipoPessoa",),
        depends_on=("parte.polo",),
        notes="física no polo ativo; jurídica (órgão público) nos demais",
    ),
    FieldDef(
        "parte.cpf",
        "parte",
        "CPF",
        "cpf",
        "parcial",
        ("parte:*#preCadastroPessoaFisica_nrCPF", "parte:*#preCadastroParticipantePessoaFisica_nrCPF"),
        depends_on=("parte.tipo_pessoa",),
        notes="autor do polo ativo",
    ),
    FieldDef(
        "parte.brasileiro",
        "parte",
        "Brasileiro? (não: estrangeiro, sem CPF)",
        "boolean",
        "pendente",
        ("parte:*#isBrasileiroSelectOneRadio",),
        depends_on=("parte.tipo_pessoa",),
    ),
    FieldDef(
        "parte.nao_individualizada",
        "parte",
        "Pessoa não individualizada",
        "boolean",
        "pendente",
        ("parte:*#isPessoaNaoIndividualizada",),
        depends_on=("parte.tipo_pessoa",),
    ),
    FieldDef(
        "parte.orgao_publico",
        "parte",
        "Órgão público?",
        "boolean",
        "parcial",
        ("parte:*#isOrgaoPublico1SelectOneRadio",),
        depends_on=("parte.tipo_pessoa",),
        notes="sim, nos polos passivo e outros",
    ),
    FieldDef(
        "parte.orgao_publico_nome",
        "parte",
        "Órgão público (busca pelo nome)",
        "lookup",
        "parcial",
        ("parte:*#preCadastroPessoaFisica_nomePJ", "parte:*#preCadastroParticipantePessoaFisica_nomePJ"),
        depends_on=("parte.orgao_publico",),
        options_from="a busca de órgãos públicos do portal",
        notes="polos passivo e outros",
    ),
    FieldDef(
        "parte.cnpj",
        "parte",
        "CNPJ (pessoa jurídica que não é órgão público)",
        "cnpj",
        "pendente",
        ("parte:*#preCadastroPessoaFisica_nrCPJ",),
        depends_on=("parte.orgao_publico",),
    ),
    FieldDef(
        "parte.autoridade",
        "parte",
        "Ente ou autoridade (busca)",
        "lookup",
        "pendente",
        ("parte:*#pessoaAutoridadeSuggest",),
        depends_on=("parte.tipo_pessoa",),
        options_from="a busca de entes e autoridades do portal",
    ),
    FieldDef(
        "parte.nome_no_processo",
        "parte",
        "Nome da parte no processo (entre os nomes cadastrados)",
        "choice",
        "pendente",
        ("parte:*#nomeParte",),
        options_from="os nomes cadastrados da pessoa no portal",
    ),
    FieldDef(
        "parte.sigilosa",
        "parte",
        "Parte sigilosa",
        "boolean",
        "pendente",
        ("parte:editar:*#comboParteSigilosa", "parte:editar:*#comboParteSigilosaOutros"),
    ),
    FieldDef(
        "parte.situacao_rua",
        "parte",
        "Parte em situação de rua (Res. 425)",
        "boolean",
        "pendente",
        ("parte:editar:*#comboMoradorRua", "parte:editar:*#comboMoradorRuaOutros"),
    ),
    FieldDef(
        "parte.procuradoria_defensoria",
        "parte",
        "Procuradoria ou Defensoria",
        "choice",
        "pendente",
        ("parte:editar:*#comboRepresentante",),
    ),
    # -- parte: pessoa física ------------------------------------------------------------------------------------
    FieldDef(
        "parte.nome_civil", "parte.pessoa_fisica", "Nome civil", "text", "parcial", _on(PF, "nome"), notes=FROM_RECEITA
    ),
    FieldDef(
        "parte.nome_social",
        "parte.pessoa_fisica",
        "Nome social",
        "text",
        "pendente",
        (*_on(PF, "nomeSocial", "informarNomeSocial"), "parte:busca:*#verificarNomeSocial"),
    ),
    FieldDef(
        "parte.nome_genitora",
        "parte.pessoa_fisica",
        "Nome da mãe",
        "text",
        "parcial",
        _on(PF, "nomeGenitora"),
        notes=FROM_RECEITA,
    ),
    FieldDef("parte.nome_genitor", "parte.pessoa_fisica", "Nome do pai", "text", "pendente", _on(PF, "nomeGenitor")),
    FieldDef("parte.sexo", "parte.pessoa_fisica", "Sexo", "choice", "pendente", _on(PF, "sexo")),
    FieldDef(
        "parte.data_nascimento",
        "parte.pessoa_fisica",
        "Data de nascimento",
        "date",
        "parcial",
        _on(PF, "dataNascimentoInputDate"),
        notes=FROM_RECEITA,
    ),
    FieldDef(
        "parte.data_obito", "parte.pessoa_fisica", "Data de óbito", "date", "pendente", _on(PF, "dataObitoInputDate")
    ),
    FieldDef("parte.etnia", "parte.pessoa_fisica", "Raça ou etnia", "choice", "pendente", _on(PF, "etnia")),
    FieldDef(
        "parte.etnia_indigena",
        "parte.pessoa_fisica",
        "Etnia indígena",
        "text",
        "pendente",
        _on(PF, "etniaIndigena"),
        depends_on=("parte.etnia",),
    ),
    FieldDef("parte.estado_civil", "parte.pessoa_fisica", "Estado civil", "choice", "pendente", _on(PF, "estadoCivil")),
    FieldDef(
        "parte.escolaridade", "parte.pessoa_fisica", "Escolaridade", "choice", "pendente", _on(PF, "escolaridade")
    ),
    FieldDef(
        "parte.profissao", "parte.pessoa_fisica", "Profissão", "text", "pendente", _on(PF, "profissao", "profissaoAdv")
    ),
    FieldDef(
        "parte.pais_nascimento",
        "parte.pessoa_fisica",
        "País de nascimento",
        "choice",
        "pendente",
        _on(PF, "selectPaisNacionalidade"),
    ),
    FieldDef(
        "parte.uf_nascimento", "parte.pessoa_fisica", "Estado de nascimento", "choice", "pendente", _on(PF, "estado")
    ),
    FieldDef(
        "parte.municipio_nascimento",
        "parte.pessoa_fisica",
        "Município de nascimento",
        "text",
        "pendente",
        _on(PF, "municipio"),
        depends_on=("parte.uf_nascimento",),
    ),
    # -- parte: pessoa jurídica ----------------------------------------------------------------------------------
    FieldDef(
        "parte.nome_fantasia",
        "parte.pessoa_juridica",
        "Nome de fantasia",
        "text",
        "pendente",
        _on(PJ, "idCadastroPPJnomeFantasia", "nomeFantasia"),
    ),
    FieldDef(
        "parte.nome_responsavel",
        "parte.pessoa_juridica",
        "Nome do responsável",
        "text",
        "pendente",
        _on(PJ, "idCadastroPPJnomeResponsavel", "nomeResponsavel"),
    ),
    FieldDef(
        "parte.cpf_responsavel",
        "parte.pessoa_juridica",
        "CPF do responsável",
        "cpf",
        "pendente",
        _on(PJ, "idCadastroPPJnumeroCpfResponsavelCpf", "numeroCpfResponsavelCpf"),
    ),
    FieldDef(
        "parte.data_abertura",
        "parte.pessoa_juridica",
        "Data de abertura",
        "date",
        "pendente",
        _on(PJ, "idCadastroPPJdataAberturaInputDate", "dataAberturaInputDate"),
    ),
    FieldDef(
        "parte.data_encerramento",
        "parte.pessoa_juridica",
        "Data de encerramento de atividades",
        "date",
        "pendente",
        _on(PJ, "idCadastroPPJdataFimAtividadeInputDate", "dataFimAtividadeInputDate"),
    ),
    # -- parte: endereços ----------------------------------------------------------------------------------------
    FieldDef(
        "parte.endereco.cep",
        "parte.endereco",
        "CEP",
        "cep",
        "parcial",
        _on((ADDRESS,), "cadastroPartePessoaEnderecoCEP", "idCadastroPPJCEP"),
        repeated=True,
        notes="endereço do autor (CEP e número)",
    ),
    FieldDef(
        "parte.endereco.uf",
        "parte.endereco",
        "Estado (vem do CEP)",
        "text",
        "pendente",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeEstado", "idCadastroPPJnomeEstado"),
        repeated=True,
    ),
    FieldDef(
        "parte.endereco.cidade",
        "parte.endereco",
        "Cidade (vem do CEP)",
        "text",
        "pendente",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeCidade", "idCadastroPPJnomeCidade"),
        repeated=True,
    ),
    FieldDef(
        "parte.endereco.bairro",
        "parte.endereco",
        "Bairro",
        "text",
        "parcial",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeBairro", "idCadastroPPJnomeBairro"),
        repeated=True,
        notes="o do CEP, para o autor",
    ),
    FieldDef(
        "parte.endereco.logradouro",
        "parte.endereco",
        "Logradouro",
        "text",
        "parcial",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeLogradouro", "idCadastroPPJnomeLogradouro"),
        repeated=True,
        notes="o do CEP, para o autor",
    ),
    FieldDef(
        "parte.endereco.numero",
        "parte.endereco",
        "Número",
        "text",
        "parcial",
        _on((ADDRESS,), "cadastroPartePessoaEndereconumeroEndereco", "idCadastroPPJnumeroEndereco"),
        repeated=True,
        notes="endereço do autor",
    ),
    FieldDef(
        "parte.endereco.complemento",
        "parte.endereco",
        "Complemento",
        "text",
        "pendente",
        _on((ADDRESS,), "cadastroPartePessoaEnderecocomplemento", "idCadastroPPJcomplemento"),
        repeated=True,
    ),
    FieldDef(
        "parte.endereco.correspondencia",
        "parte.endereco",
        "Endereço de correspondência",
        "boolean",
        "pendente",
        _on((ADDRESS,), "cadastroPartePessoaEnderecoinCorrespondencia", "idCadastroPPJinCorrespondencia"),
        repeated=True,
    ),
    # -- parte: contatos, documentos de identificação, outros nomes, filiação ----------------------------------
    FieldDef(
        "parte.contato.tipo",
        "parte.contato",
        "Tipo do meio de contato",
        "choice",
        "pendente",
        ("parte:*:meioContato#tipoContato",),
        repeated=True,
    ),
    FieldDef(
        "parte.contato.identificacao",
        "parte.contato",
        "Identificação (telefone, e-mail...)",
        "text",
        "pendente",
        ("parte:*:meioContato#identificacaoMeioContatoText",),
        repeated=True,
        depends_on=("parte.contato.tipo",),
    ),
    FieldDef(
        "parte.documento_identificacao.tipo",
        "parte.documento_identificacao",
        "Tipo do documento",
        "choice",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#tipoDocumento",),
        repeated=True,
        depends_on=("parte.tipo_pessoa",),
    ),
    FieldDef(
        "parte.documento_identificacao.numero",
        "parte.documento_identificacao",
        "Número",
        "text",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#tipoDocumentonumeroDocumento",),
        repeated=True,
    ),
    FieldDef(
        "parte.documento_identificacao.uf",
        "parte.documento_identificacao",
        "Estado emissor",
        "choice",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#tipoDocumentoestado",),
        repeated=True,
    ),
    FieldDef(
        "parte.documento_identificacao.nome",
        "parte.documento_identificacao",
        "Nome registrado no documento",
        "text",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#nome",),
        repeated=True,
    ),
    FieldDef(
        "parte.documento_identificacao.principal",
        "parte.documento_identificacao",
        "Documento principal?",
        "boolean",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#documentoPrincipal",),
        repeated=True,
    ),
    FieldDef(
        "parte.documento_identificacao.ativo",
        "parte.documento_identificacao",
        "Situação (ativo ou inativo)",
        "choice",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#ativoSelectOneRadio",),
        repeated=True,
    ),
    FieldDef(
        "parte.documento_identificacao.falso",
        "parte.documento_identificacao",
        "Documento usado falsamente?",
        "boolean",
        "pendente",
        ("parte:*:pessoaDocumentoIdentificacao#usadoFalsamente",),
        repeated=True,
    ),
    FieldDef(
        "parte.outro_nome.nome",
        "parte.outro_nome",
        "Outro nome",
        "text",
        "pendente",
        ("parte:*:pessoaNomesAlternativos#nome", "parte:*:pessoaNomeAlternativo#nome"),
        repeated=True,
    ),
    FieldDef(
        "parte.outro_nome.tipo",
        "parte.outro_nome",
        "Tipo (outro nome ou alcunha)",
        "choice",
        "pendente",
        ("parte:*:pessoaNomesAlternativos#idTipoNome", "parte:*:pessoaNomeAlternativo#idTipoNome"),
        repeated=True,
    ),
    FieldDef(
        "parte.filiacao.nome",
        "parte.filiacao",
        "Nome (outra filiação)",
        "text",
        "pendente",
        ("parte:*:outrasFiliacoes#nome",),
        repeated=True,
    ),
    FieldDef(
        "parte.filiacao.tipo",
        "parte.filiacao",
        "Mãe ou pai",
        "choice",
        "pendente",
        ("parte:*:outrasFiliacoes#idTipoFiliacao",),
        repeated=True,
    ),
    # -- representantes ------------------------------------------------------------------------------------------
    FieldDef(
        "representante.tipo",
        "representante",
        "Tipo de representação",
        "choice",
        "parcial",
        ("representante:rep_open#comboRepresentacao",),
        repeated=True,
        notes="Um ADVOGADO do autor por pedido.",
    ),
    FieldDef(
        "representante.cpf",
        "representante",
        "CPF do advogado",
        "cpf",
        "preenche",
        ("representante:*#preCadastroAdvogado_nrCPF",),
        repeated=True,
    ),
    FieldDef(
        "representante.oab_numero",
        "representante",
        "Número da OAB",
        "text",
        "preenche",
        ("representante:*#preCadastroAdvogado_nrOAB",),
        repeated=True,
    ),
    FieldDef(
        "representante.oab_uf",
        "representante",
        "UF da OAB",
        "choice",
        "preenche",
        ("representante:*#preCadastroAdvogado_ufOAB",),
        repeated=True,
    ),
    FieldDef(
        "representante.nome_social",
        "representante",
        "Nome social do advogado",
        "boolean",
        "pendente",
        ("representante:*#verificarNomeSocialAdvogado",),
        repeated=True,
    ),
    FieldDef(
        "representante.aproveitar_de_processo",
        "representante",
        "Aproveitar advogados de outro processo",
        "lookup",
        "pendente",
        ("tab:tabPartes#nomeInput", "tab:tabPartes#pesquisarNomeParteSelect"),
        options_from="a busca de processos do portal, por nome da parte ou número",
    ),
    # -- documentos ----------------------------------------------------------------------------------------------
    FieldDef(
        "documento.arquivo",
        "documento",
        "Arquivo PDF",
        "file",
        "preenche",
        always=True,
        repeated=True,
        required=True,
    ),
    FieldDef(
        "documento.tipo",
        "documento",
        "Tipo de documento",
        "choice",
        "preenche",
        ("tab:novoAnexo#cbTD",),
        repeated=True,
        options_from="`pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal)",
    ),
    FieldDef(
        "documento.descricao",
        "documento",
        "Descrição",
        "text",
        "preenche",
        ("tab:novoAnexo#ipDesc",),
        repeated=True,
        notes="no TRF5 e no TRF1, use o nome do arquivo sem `.pdf` na descrição de cada anexo. O PJe guarda assim.",
    ),
    FieldDef(
        "documento.numero",
        "documento",
        "Número (opcional)",
        "text",
        "preenche",
        ("tab:novoAnexo#ipNro",),
        repeated=True,
    ),
    FieldDef(
        "documento.sigiloso",
        "documento",
        "Documento sigiloso",
        "boolean",
        "pendente",
        ("tab:novoAnexo#sigDPCB",),
        repeated=True,
    ),
    FieldDef(
        "documento.formato_principal",
        "documento",
        "Petição como arquivo PDF ou pelo editor",
        "choice",
        "parcial",
        ("tab:novoAnexo#raTipoDocPrincipal",),
        notes="arquivo PDF",
    ),
    FieldDef(
        "documento.texto_editor",
        "documento",
        "Texto da petição no editor",
        "long_text",
        "pendente",
        ("tab:novoAnexo#docPrincipalEditorTextArea",),
        depends_on=("documento.formato_principal",),
    ),
)

FIELD_BY_ID: dict[str, FieldDef] = {item.id: item for item in FIELDS}

# Controls the autuação shows that are not a field of the filing.
IGNORED: dict[str, str] = {
    "parte:*#dsNomeCivil": "resultado da busca por CPF (somente leitura)",
    "parte:*#dsNomePJ": "resultado da busca por CNPJ (somente leitura)",
    "parte:*#dsNomeFantasia": "resultado da busca por CNPJ (somente leitura)",
    "representante:*#dsNomeAdvogadoCivil": "resultado da busca do advogado (somente leitura)",
    "tab:informativo#idDescrMotivoExclu": "motivo de exclusão de um documento já juntado",
    "tab:informativo#idDescricaoMotivoDoc": "motivo de exclusão de um documento já juntado",
}


def observed(portal: str) -> dict[str, Any]:
    path = OBSERVED / f"{portal}.json"
    if not path.is_file():
        raise KeyError(portal)
    return json.loads(path.read_text(encoding="utf-8"))


def _key(control: dict[str, Any]) -> str:
    return f"{control['screen']}#{control['control']}"


def classify(controls: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], list[str], list[str]]:
    """(field id -> its observed controls, unclassified keys, keys matched by two fields)."""
    found: dict[str, list[dict[str, Any]]] = {}
    unclassified, ambiguous = [], []
    for control in controls:
        key = _key(control)
        owners = [item.id for item in FIELDS if any(fnmatchcase(key, pattern) for pattern in item.patterns)]
        if len(owners) > 1:
            ambiguous.append(key)
        elif owners:
            found.setdefault(owners[0], []).append(control)
        elif not any(fnmatchcase(key, pattern) for pattern in IGNORED):
            unclassified.append(key)
    return found, unclassified, ambiguous


def _snapshots(data: dict[str, Any]) -> dict[str, ObservedOptions]:
    snapshot = data.get("opcoes")
    if not snapshot:
        return {}
    captured_on = date.fromisoformat(snapshot["capturadas_em"])
    classification = snapshot["jurisdicoes_por_materia"]
    groups = snapshot["listas_de_classes"]
    by_field = {
        "processo.jurisdicao": {(matter,): tuple(jurisdictions) for matter, jurisdictions in classification.items()},
        "processo.classe": {
            (matter, jurisdiction): tuple(groups[index])
            for matter, jurisdictions in classification.items()
            for jurisdiction, index in jurisdictions.items()
            if index is not None
        },
        "documento.tipo": {(): tuple(snapshot["tipos_de_documento"])},
        "processo.prioridades": {(): tuple(snapshot["prioridades"])},
    }
    return {key: ObservedOptions(captured_on=captured_on, by_dependency=lists) for key, lists in by_field.items()}


def _options_help(portal: str) -> tuple[str, ...]:
    jurisdiction = "PE / Recife/Jaboatão dos Guararapes" if portal == "trf5-1g" else "Seção Judiciária da Bahia"
    command = f'{OPTIONS_COMMAND} options --portal {portal} --materia "DIREITO PREVIDENCIÁRIO"'
    return (
        "   No MCP, use `pje_list_filing_options` com `portal` e `materia`. Passe `jurisdicao` para listar suas",
        "   classes e `runId` de um rascunho vinculado para ler também as prioridades, os tipos da petição principal",
        "   e as opções de participação. No terminal, execute o comando correspondente.",
        "",
        "   ```sh",
        f"   {command}",
        f'   {command} --jurisdicao "{jurisdiction}"',
        f'   {command} --jurisdicao "{jurisdiction}" --run DIR',
        "   ```",
        "",
        "   Nos seletores, o Jurisync aceita um trecho delimitado quando ele identifica uma única opção. A escolha",
        "   ignora acentos, maiúsculas e espaços repetidos e dá preferência ao rótulo completo.",
    )


@cache
def build_catalog(portal: str) -> PortalCatalog:
    """The portal's catalog from its observed controls; ``ValueError`` when one is unclassified or ambiguous."""
    data = observed(portal)
    found, unclassified, ambiguous = classify(data["controls"])
    if unclassified or ambiguous:
        raise ValueError(
            f"{portal}: observed controls without a catalog field {sorted(set(unclassified))[:10]} "
            f"or with two {sorted(set(ambiguous))[:10]}"
        )
    snapshots = _snapshots(data)
    fields = []
    for item in FIELDS:
        controls = found.get(item.id, [])
        if not controls and not item.always:
            continue
        # A field seen on several screens (the pole's form, the edit form) offers every option any of them showed.
        options = item.options or tuple(dict.fromkeys(option for c in controls for option in c.get("options") or ()))
        counts = [c["optionCount"] for c in controls if c.get("optionCount")]
        snapshot = snapshots.get(item.id)
        if snapshot is not None:
            counts = [len(labels) for labels in snapshot.by_dependency.values()] or counts
        options_from = item.options_from
        if not options_from and counts and max(counts) > MAX_GUIDE_OPTIONS:
            options_from = "o seletor correspondente na autuação do PJe"
        if item.id == "parte.papel_outros" and options_from is not None:
            options_from = "`pje_list_filing_options` com `runId` ou `generic options` com `--run DIR`"
        fields.append(
            CatalogField(
                id=item.id,
                scope=item.scope,
                label=item.label,
                kind=item.kind,
                required=item.required or any(c.get("required") for c in controls),
                repeated=item.repeated,
                depends_on=item.depends_on,
                options=() if item.kind in ("boolean", "lookup") else options,
                option_count=max(counts) if counts and item.kind not in ("boolean", "lookup") else None,
                options_from=options_from,
                accepts_unique_excerpt=item.id in {"processo.materia", "processo.prioridades"},
                observed_options=snapshot,
                suggestions=(
                    {"secao judiciaria de pernambuco": ("PE / Recife/Jaboatão dos Guararapes",)}
                    if portal == "trf5-1g" and item.id == "processo.jurisdicao"
                    else {}
                ),
                status=item.status,
                notes=item.notes,
            )
        )
    return PortalCatalog(
        portal=portal,
        family=FAMILY,
        source=data["source"],
        fields=tuple(fields),
        options_help=_options_help(portal),
        subject_help=(
            "   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com",
            f'   `portal: "{portal}"`, `runId` e `search: "Aposentadoria por Idade"`. O terminal oferece a mesma consulta.',
            "",
            "   ```sh",
            f'   {OPTIONS_COMMAND} options --portal {portal} --run DIR --assunto "Aposentadoria por Idade"',
            "   ```",
            "",
            "   Confira o `caminho` e siga `next` no MCP ou avance com `--page 2` no terminal. O portal omite os",
            "   assuntos já associados ao rascunho consultado.",
        ),
        validate_command=f"{OPTIONS_COMMAND} validate --request pedido.json",
        checks_tpu_subjects=True,
        max_representatives=1,
        subject_tree_nodes={code: tuple(children) for code, children in data.get("nos_de_assunto", {}).items()},
    )


def catalog_portals() -> tuple[str, ...]:
    return tuple(sorted(path.stem for path in OBSERVED.glob("*.json")))


__all__ = [
    "FIELDS",
    "FIELD_BY_ID",
    "Flat",
    "FieldDef",
    "IGNORED",
    "build_catalog",
    "catalog_portals",
    "classify",
    "observed",
]
