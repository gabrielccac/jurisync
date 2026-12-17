"""The PJe (JSF) family's field map, and each portal's catalog built from what its inventory observed.

``observed/<portal>.json`` lists every control the autuação of that portal showed (an inventory of a test draft,
read-only: each tab, each party form for every pole and person type, the person's sub-tabs, the representative
form), without any value: screen, control, kind, label, whether it is marked required and, for a short fixed list,
its options. ``opcoes`` is a dated copy of selector labels, organized by matéria and jurisdição where applicable.
``nos_de_assunto`` records TPU branch codes seen in paths of selectable results, with examples of those results.
``tipos_representacao_verificados`` records the types written and reread live. The control inventory can show
additional types, but only these verified types are accepted in a filing request.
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
    """Onde está o campo. Formulários gerados pelo PJe são identificados pela ação do próprio controle.

    Sem botão de gravação, a mudança no controle é a ação que salva o campo.
    """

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


@dataclass(frozen=True)
class PartyForm:
    tab: str
    save: str
    grid: str = ""
    columns: tuple[str, ...] = ()
    empty_region: str = ""
    person_type: str = ""
    global_record: bool = True


PARTY_FORM = "formInserirParteProcesso"
AUTHORITY_OCCURRENCE = "parte.autoridade_ocorrencia"
PERSON_TYPES = {"fisica": "F", "juridica": "J", "ente ou autoridade": "A"}
PERSON_ENTRY: dict[str, tuple[str, FieldKind]] = {
    "parte.brasileiro": ("isBrasileiroSelectOneRadio", "boolean"),
    "parte.passaporte": ("nrPAS", "text"),
    "parte.pais_passaporte": ("comboPaises", "choice"),
    "parte.nao_individualizada": ("isPessoaNaoIndividualizada", "boolean"),
    "parte.tem_documento_alternativo": ("hasDocumentoAlternativo", "boolean"),
    "parte.alcunha": ("dsNomeAlcunha", "text"),
    "parte.tipo_documento_alternativo": ("comboTipoDocumentoAlternativo", "choice"),
    "parte.numero_documento_alternativo": ("nrDocumentoAlternativo", "text"),
    "parte.nome_documento_alternativo": ("dsNomeDocAlternativo", "text"),
    "parte.uf_documento_alternativo": ("preCadastroPessoaFisica_estado", "choice"),
    "parte.nascimento_documento_alternativo": ("dtNascimentoDocAlternativoInputDate", "date"),
    "parte.expedicao_documento_alternativo": ("dtExpedicaoDocAlternativoInputDate", "date"),
    "parte.orgao_documento_alternativo": ("dsOrgaoExpedidorDocAlternativo", "text"),
    "parte.documento_alternativo_usado_falsamente": ("inUsadoFalsamenteDocAlternativo", "boolean"),
    "parte.autoridade": ("pessoaAutoridadeSuggest", "lookup"),
}
PF_FORM = PartyForm("informacoesPessoaisRichTab", "btnComplementarDadosParte", person_type="PF")
PJ_FORM = PartyForm(
    "idCadastroPPJinformacoesPessoaisPJRichTab", "idCadastroPPJbtnComplementarDadosPJ", person_type="PJ"
)
CASE_FORM = PartyForm("", "btnAtualizarParte", global_record=False)
CASE_ADDRESS = PartyForm("enderecoUsuario", "btnAtualizarParte", global_record=False)
PARTY_SCALARS: dict[str, tuple[PartyForm, tuple[str, ...]]] = {
    "parte.nome_no_processo": (CASE_FORM, ("nomeParte",)),
    "parte.sigilosa": (CASE_FORM, ("comboParteSigilosaOutros", "comboParteSigilosa")),
    "parte.situacao_rua": (CASE_FORM, ("comboMoradorRuaOutros", "comboMoradorRua")),
    "parte.procuradoria_defensoria": (CASE_FORM, ("comboRepresentante",)),
    "parte.endereco_desconhecido": (
        CASE_ADDRESS,
        ("cadastroPartePessoaEnderecochbkxIsEnderecoDesconhecido", "idCadastroPPJchbkxIsEnderecoDesconhecido"),
    ),
    "parte.nome_civil": (PF_FORM, ("nome",)),
    "parte.nome_social": (PF_FORM, ("nomeSocial",)),
    "parte.nome_genitora": (PF_FORM, ("nomeGenitora",)),
    "parte.nome_genitor": (PF_FORM, ("nomeGenitor",)),
    "parte.sexo": (PF_FORM, ("sexo",)),
    "parte.data_nascimento": (PF_FORM, ("dataNascimentoInputDate",)),
    "parte.data_obito": (PF_FORM, ("dataObitoInputDate",)),
    "parte.etnia": (PF_FORM, ("etnia",)),
    "parte.etnia_indigena": (PF_FORM, ("etniaIndigena",)),
    "parte.estado_civil": (PF_FORM, ("estadoCivil",)),
    "parte.escolaridade": (PF_FORM, ("escolaridade",)),
    "parte.profissao": (PF_FORM, ("profissaoAdv", "profissao")),
    "parte.pais_nascimento": (PF_FORM, ("selectPaisNacionalidade",)),
    "parte.uf_nascimento": (PF_FORM, ("estado",)),
    "parte.municipio_nascimento": (PF_FORM, ("municipio",)),
    "parte.nome_fantasia": (PJ_FORM, ("idCadastroPPJnomeFantasia", "nomeFantasia")),
    "parte.nome_responsavel": (PJ_FORM, ("idCadastroPPJnomeResponsavel", "nomeResponsavel")),
    "parte.cpf_responsavel": (PJ_FORM, ("idCadastroPPJnumeroCpfResponsavelCpf", "numeroCpfResponsavelCpf")),
    "parte.data_abertura": (PJ_FORM, ("idCadastroPPJdataAberturaInputDate", "dataAberturaInputDate")),
    "parte.data_encerramento": (PJ_FORM, ("idCadastroPPJdataFimAtividadeInputDate", "dataFimAtividadeInputDate")),
}
PARTY_LISTS: dict[str, tuple[PartyForm, PartyForm | None, dict[str, tuple[str, ...]]]] = {
    "contato": (
        PartyForm(
            "meioContatoRichTab",
            "@Incluir",
            "idCPPMCgridProcessoParteVinculoPessoaMeioContatoList",
            (
                "",
                "",
                "tipo",
                "identificacao",
            ),
        ),
        PartyForm(
            "idCadastroPPJmeioContatoRichTab",
            "@Incluir",
            "idCPPMCgridProcessoParteVinculoPessoaMeioContatoList",
            (
                "",
                "",
                "tipo",
                "identificacao",
            ),
        ),
        {"tipo": ("tipoContato",), "identificacao": ("identificacaoMeioContatoText",)},
    ),
    "documento_identificacao": (
        PartyForm(
            "pessoaDocumentoIdentificacaoRichTab",
            "@Incluir",
            "pessoaDocumentoIdentificacaoTabList",
            (
                "",
                "nome",
                "tipo",
                "numero",
                "ativo",
            ),
        ),
        PartyForm(
            "idCadastroPPJpessoaDocumentoIdentificacaoRichTab",
            "@Incluir",
            "idCadastroPPJpessoaJuridicaDocumentoIdentificacaoGridList",
            (
                "",
                "nome",
                "tipo",
                "numero",
                "ativo",
            ),
        ),
        {
            "tipo": ("tipoDocumento",),
            "numero": ("tipoDocumentonumeroDocumento",),
            "uf": ("tipoDocumentoestado",),
            "nome": ("nome",),
            "principal": ("documentoPrincipal",),
            "ativo": ("ativoSelectOneRadio",),
            "falso": ("usadoFalsamente",),
        },
    ),
    "outro_nome": (
        PartyForm(
            "pessoaNomesAlternativos", "incluirNome", "nomesTable", ("", "nome", "tipo"), "formNomesAlternativos"
        ),
        PartyForm(
            "idCadastroPPJpessoaNomeAlternativo",
            "incluirNome",
            "nomesTable",
            ("", "nome", "tipo"),
            "formNomesAlternativos",
        ),
        {"nome": ("nome",), "tipo": ("idTipoNome",)},
    ),
    "filiacao": (
        PartyForm("outrasFiliacoes", "incluirFiliacao", "filiacoesTable", ("", "nome", "tipo"), "filiacoesDatatable"),
        None,
        {"nome": ("nome",), "tipo": ("idTipoFiliacao",)},
    ),
}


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
        required=True,
    ),
    FieldDef(
        "processo.jurisdicao",
        "processo",
        "Jurisdição",
        "choice",
        "preenche",
        ("tab:form#jurisdicaoCombo",),
        required=True,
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
        required=True,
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
        "processo.processo_referencia",
        "processo",
        "Processo referência (CNJ)",
        "text",
        "preenche",
        ("tab:form#processoReferenciaInput", "tab:form#IdProcessoReferenciaSemMascaraSemValidacao"),
        depends_on=("processo.classe",),
        notes="Informe o número no formato NNNNNNN-DD.AAAA.J.TR.OOOO quando a classe exibir o campo. "
        "O Jurisync envia o número com Incluir e confere em Dados iniciais.",
    ),
    FieldDef(
        "processo.pedido_medicamento",
        "processo",
        "Pedido de medicamento",
        "boolean",
        "pendente",
        ("tab:form#pedidoMedicamento",),
    ),
    FieldDef(
        "processo.doenca_grave",
        "processo",
        "Doença grave",
        "boolean",
        "pendente",
        ("tab:form#doencasGraves",),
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
        "processo.recurso_interno_processo_principal",
        "processo",
        "Recurso interno no processo principal",
        "boolean",
        "preenche",
        ("tab:processoPrioridadeProcesso#recursoInternoProcessoPrincipalSelectOneRadio",),
        flat=Flat(
            "processoPrioridadeProcesso",
            "formAdicionarCaracteristicasProcesso",
            "recursoInternoProcessoPrincipalSelectOneRadio",
            "salvaCaracteristicaProcessoButton",
        ),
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
        "preenche",
        ("tab:processoPrioridadeProcesso#prioridadeProcesso",),
        repeated=True,
        options_from="`pje_list_filing_options` com `runId` ou `generic options` com `--run DIR`",
        notes="A grade é relida após cada inclusão.",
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
    FieldDef(
        "processo.conflito_competencia",
        "processo",
        "Conflito de competência",
        "choice",
        "preenche",
        ("tab:informativo#comboConflitoCompetencia",),
        notes="Consulte a lista após incluir os assuntos. O seletor grava ao alterar e o valor é conferido ao reabrir o Informativo.",
        depends_on=("processo.classe", "processo.assuntos"),
        options_from="o seletor Conflito de competência da aba Informativo",
        flat=Flat("informativo", "", "comboConflitoCompetencia", ""),
    ),
    # -- parte ---------------------------------------------------------------------------------------------------
    FieldDef(
        "parte.polo",
        "parte",
        "Polo da parte",
        "choice",
        "preenche",
        always=True,
        required=True,
        options=("ativo", "passivo", "outros"),
        notes="Indique o polo de cada parte. A conferência usa a grade daquele polo.",
    ),
    FieldDef(
        "parte.papel_polo_ativo",
        "parte",
        "Tipo da parte no polo ativo",
        "choice",
        "preenche",
        ("parte:ativo:open#j_id", "parte:ativo:step#j_id", "parte:busca:*#j_id", "parte:editar:ativo#tpParteAlteracao"),
        depends_on=("processo.classe", "parte.polo"),
        notes="Escolha o rótulo oferecido para a classe do processo.",
    ),
    FieldDef(
        "parte.papel_polo_passivo",
        "parte",
        "Tipo da parte no polo passivo",
        "choice",
        "preenche",
        ("parte:passivo:open#j_id", "parte:passivo:step#j_id", "parte:editar:passivo#tpParteAlteracao"),
        depends_on=("processo.classe", "parte.polo"),
        notes="Escolha o rótulo oferecido para a classe do processo.",
    ),
    FieldDef(
        "parte.papel_outros",
        "parte",
        "Participação (outros participantes)",
        "choice",
        "preenche",
        (
            "parte:outros:open#comboParticipacao",
            "parte:editar:outros#comboParticipacao",
            "parte:editar:outros#tpParteAlteracao",
        ),
        depends_on=("processo.classe", "parte.polo"),
        notes="Escolha a participação oferecida para a classe. Ela define os tipos de pessoa disponíveis.",
    ),
    FieldDef(
        "parte.tipo_pessoa",
        "parte",
        "Tipo de pessoa",
        "choice",
        "preenche",
        ("parte:*#tipoPessoa",),
        depends_on=("parte.polo",),
        notes="O papel define as opções do seletor. Os campos de identificação são revelados após escolher o tipo.",
    ),
    FieldDef(
        "parte.cpf",
        "parte",
        "CPF",
        "cpf",
        "preenche",
        ("parte:*#preCadastroPessoaFisica_nrCPF", "parte:*#preCadastroParticipantePessoaFisica_nrCPF"),
        depends_on=("parte.tipo_pessoa",),
        notes="CPF consultado e conferido na grade do polo escolhido.",
    ),
    FieldDef(
        "parte.brasileiro",
        "parte",
        "Brasileiro? (não: estrangeiro, sem CPF)",
        "boolean",
        "preenche",
        ("parte:*#isBrasileiroSelectOneRadio",),
        depends_on=("parte.tipo_pessoa",),
    ),
    FieldDef(
        "parte.passaporte",
        "parte",
        "Número do passaporte",
        "text",
        "preenche",
        ("parte:*#nrPAS",),
        depends_on=("parte.brasileiro",),
        always=True,
    ),
    FieldDef(
        "parte.pais_passaporte",
        "parte",
        "País do passaporte",
        "choice",
        "preenche",
        ("parte:*#comboPaises",),
        depends_on=("parte.brasileiro",),
        options_from="o seletor de países após marcar Brasileiro? como Não",
        always=True,
    ),
    FieldDef(
        "parte.nao_individualizada",
        "parte",
        "Pessoa não individualizada",
        "boolean",
        "preenche",
        ("parte:*#isPessoaNaoIndividualizada",),
        depends_on=("parte.tipo_pessoa",),
    ),
    FieldDef(
        "parte.tem_documento_alternativo",
        "parte",
        "Pessoa não individualizada tem documento alternativo?",
        "boolean",
        "preenche",
        ("parte:*#hasDocumentoAlternativo",),
        depends_on=("parte.nao_individualizada",),
        always=True,
    ),
    *(
        FieldDef(
            field_id,
            "parte",
            label,
            PERSON_ENTRY[field_id][1],
            "preenche",
            (f"parte:*#{PERSON_ENTRY[field_id][0]}",),
            depends_on=("parte.nao_individualizada", "parte.tem_documento_alternativo"),
            options_from="o seletor revelado na identificação da pessoa não individualizada"
            if PERSON_ENTRY[field_id][1] == "choice"
            else None,
            always=True,
        )
        for field_id, label in (
            ("parte.alcunha", "Alcunha da pessoa sem documento"),
            ("parte.tipo_documento_alternativo", "Tipo de documento alternativo"),
            ("parte.numero_documento_alternativo", "Número de documento alternativo"),
            ("parte.nome_documento_alternativo", "Nome no documento alternativo"),
            ("parte.uf_documento_alternativo", "UF do documento alternativo"),
            ("parte.nascimento_documento_alternativo", "Nascimento no documento alternativo"),
            ("parte.expedicao_documento_alternativo", "Expedição do documento alternativo"),
            ("parte.orgao_documento_alternativo", "Órgão expedidor do documento alternativo"),
            ("parte.documento_alternativo_usado_falsamente", "Documento alternativo usado falsamente?"),
        )
    ),
    FieldDef(
        "parte.orgao_publico",
        "parte",
        "Órgão público?",
        "boolean",
        "preenche",
        ("parte:*#isOrgaoPublico1SelectOneRadio",),
        depends_on=("parte.tipo_pessoa",),
        notes="True busca um órgão público no passivo ou em outros. False usa o formulário de CNPJ.",
    ),
    FieldDef(
        "parte.orgao_publico_nome",
        "parte",
        "Órgão público (busca pelo nome)",
        "lookup",
        "preenche",
        ("parte:*#preCadastroPessoaFisica_nomePJ", "parte:*#preCadastroParticipantePessoaFisica_nomePJ"),
        depends_on=("parte.orgao_publico",),
        options_from="a busca de órgãos públicos do portal",
        notes="O CNPJ identifica uma linha da busca. O polo e o papel são conferidos na grade.",
    ),
    FieldDef(
        "parte.cnpj",
        "parte",
        "CNPJ (pessoa jurídica que não é órgão público)",
        "cnpj",
        "preenche",
        ("parte:*#preCadastroPessoaFisica_nrCPJ", "parte:*#preCadastroParticipantePessoaFisica_nrCPJ"),
        depends_on=("parte.orgao_publico",),
        notes="Busca pelo documento principal e conferência de CNPJ, nome e papel na grade.",
    ),
    FieldDef(
        "parte.autoridade",
        "parte",
        "Ente ou autoridade (busca)",
        "lookup",
        "preenche",
        ("parte:*#pessoaAutoridadeSuggest",),
        depends_on=("parte.tipo_pessoa",),
        options_from="a busca de entes e autoridades do portal",
        notes=(
            "Informe o nome completo. Se o PJe mostrar o mesmo nome em várias linhas, indique a posição entre "
            'essas linhas com {"nome": "...", "ocorrencia": "1"}. A grade confirma o nome e o papel no polo escolhido.'
        ),
        always=True,
    ),
    FieldDef(
        "parte.nome_no_processo",
        "parte",
        "Nome da parte no processo (entre os nomes cadastrados)",
        "choice",
        "preenche",
        ("parte:*#nomeParte",),
        options_from="os nomes cadastrados da pessoa no portal",
        notes="Grava na edição da parte e confere ao reabrir.",
    ),
    FieldDef(
        "parte.sigilosa",
        "parte",
        "Parte sigilosa",
        "boolean",
        "preenche",
        ("parte:editar:*#comboParteSigilosa", "parte:editar:*#comboParteSigilosaOutros"),
        notes="Grava na edição da parte e confere ao reabrir.",
    ),
    FieldDef(
        "parte.situacao_rua",
        "parte",
        "Parte em situação de rua (Res. 425)",
        "boolean",
        "preenche",
        ("parte:editar:*#comboMoradorRua", "parte:editar:*#comboMoradorRuaOutros"),
        notes="Grava na edição da parte e confere ao reabrir.",
    ),
    FieldDef(
        "parte.procuradoria_defensoria",
        "parte",
        "Procuradoria ou Defensoria",
        "choice",
        "preenche",
        ("parte:editar:*#comboRepresentante",),
        notes="Grava na edição da parte e confere ao reabrir.",
    ),
    FieldDef(
        "parte.endereco_desconhecido",
        "parte",
        "Endereço desconhecido",
        "boolean",
        "preenche",
        _on((ADDRESS,), *PARTY_SCALARS["parte.endereco_desconhecido"][1]),
        notes="Informe quando o endereço da parte for desconhecido. A marca pertence ao processo.",
    ),
    # -- parte: pessoa física ------------------------------------------------------------------------------------
    FieldDef(
        "parte.nome_civil",
        "parte.pessoa_fisica",
        "Nome civil",
        "text",
        "do portal",
        _on(PF, "nome"),
        notes="O campo nome é readonly na aba de informações pessoais do cadastro consultado por CPF. Use nome para conferir a identidade.",
    ),
    FieldDef(
        "parte.nome_social",
        "parte.pessoa_fisica",
        "Nome social",
        "text",
        "preenche",
        (*_on(PF, "nomeSocial", "informarNomeSocial"), "parte:busca:*#verificarNomeSocial"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.nome_genitora",
        "parte.pessoa_fisica",
        "Nome da mãe",
        "text",
        "preenche",
        _on(PF, "nomeGenitora"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.nome_genitor",
        "parte.pessoa_fisica",
        "Nome do pai",
        "text",
        "preenche",
        _on(PF, "nomeGenitor"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.sexo",
        "parte.pessoa_fisica",
        "Sexo",
        "choice",
        "preenche",
        _on(PF, "sexo"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.data_nascimento",
        "parte.pessoa_fisica",
        "Data de nascimento",
        "date",
        "preenche",
        _on(PF, "dataNascimentoInputDate"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.data_obito",
        "parte.pessoa_fisica",
        "Data de óbito",
        "date",
        "preenche",
        _on(PF, "dataObitoInputDate"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.etnia",
        "parte.pessoa_fisica",
        "Raça ou etnia",
        "choice",
        "preenche",
        _on(PF, "etnia"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.etnia_indigena",
        "parte.pessoa_fisica",
        "Etnia indígena",
        "text",
        "preenche",
        _on(PF, "etniaIndigena"),
        depends_on=("parte.etnia",),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.estado_civil",
        "parte.pessoa_fisica",
        "Estado civil",
        "choice",
        "preenche",
        _on(PF, "estadoCivil"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.escolaridade",
        "parte.pessoa_fisica",
        "Escolaridade",
        "choice",
        "preenche",
        _on(PF, "escolaridade"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.profissao",
        "parte.pessoa_fisica",
        "Profissão",
        "text",
        "preenche",
        _on(PF, "profissao", "profissaoAdv"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.pais_nascimento",
        "parte.pessoa_fisica",
        "País de nascimento",
        "choice",
        "preenche",
        _on(PF, "selectPaisNacionalidade"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.uf_nascimento",
        "parte.pessoa_fisica",
        "Estado de nascimento",
        "choice",
        "preenche",
        _on(PF, "estado"),
        depends_on=("parte.pais_nascimento",),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.municipio_nascimento",
        "parte.pessoa_fisica",
        "Município de nascimento",
        "text",
        "preenche",
        _on(PF, "municipio"),
        depends_on=("parte.uf_nascimento",),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    # -- parte: pessoa jurídica ----------------------------------------------------------------------------------
    FieldDef(
        "parte.nome_fantasia",
        "parte.pessoa_juridica",
        "Nome de fantasia",
        "text",
        "do portal",
        _on(PJ, "idCadastroPPJnomeFantasia", "nomeFantasia"),
        notes="idCadastroPPJnomeFantasia aparece readonly na aba de informações da PJ. O CNPJ consulta o cadastro já existente.",
    ),
    FieldDef(
        "parte.nome_responsavel",
        "parte.pessoa_juridica",
        "Nome do responsável",
        "text",
        "preenche",
        _on(PJ, "idCadastroPPJnomeResponsavel", "nomeResponsavel"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.cpf_responsavel",
        "parte.pessoa_juridica",
        "CPF do responsável",
        "cpf",
        "preenche",
        _on(PJ, "idCadastroPPJnumeroCpfResponsavelCpf", "numeroCpfResponsavelCpf"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.data_abertura",
        "parte.pessoa_juridica",
        "Data de abertura",
        "date",
        "preenche",
        _on(PJ, "idCadastroPPJdataAberturaInputDate", "dataAberturaInputDate"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.data_encerramento",
        "parte.pessoa_juridica",
        "Data de encerramento de atividades",
        "date",
        "preenche",
        _on(PJ, "idCadastroPPJdataFimAtividadeInputDate", "dataFimAtividadeInputDate"),
        notes="Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    # -- parte: endereços ----------------------------------------------------------------------------------------
    FieldDef(
        "parte.endereco.cep",
        "parte.endereco",
        "CEP",
        "cep",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEnderecoCEP", "idCadastroPPJCEP"),
        repeated=True,
        notes="Consulta a sugestão do CEP e confere a grade do cadastro.",
    ),
    FieldDef(
        "parte.endereco.uf",
        "parte.endereco",
        "Estado (vem do CEP)",
        "text",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeEstado", "idCadastroPPJnomeEstado"),
        repeated=True,
        notes="A consulta de CEP preenche o estado. Se o controle continuar desabilitado, apenas confira o valor cadastrado.",
    ),
    FieldDef(
        "parte.endereco.cidade",
        "parte.endereco",
        "Cidade (vem do CEP)",
        "text",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeCidade", "idCadastroPPJnomeCidade"),
        repeated=True,
        notes="A consulta de CEP preenche a cidade. Se o controle continuar desabilitado, apenas confira o valor cadastrado.",
    ),
    FieldDef(
        "parte.endereco.bairro",
        "parte.endereco",
        "Bairro",
        "text",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeBairro", "idCadastroPPJnomeBairro"),
        repeated=True,
        notes="O PJe preenche pelo CEP. Quando o formulário permitir, grave o valor pedido e confira a grade.",
    ),
    FieldDef(
        "parte.endereco.logradouro",
        "parte.endereco",
        "Logradouro",
        "text",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEndereconomeLogradouro", "idCadastroPPJnomeLogradouro"),
        repeated=True,
        notes="O PJe preenche pelo CEP. Quando o formulário permitir, grave o valor pedido e confira a grade.",
    ),
    FieldDef(
        "parte.endereco.numero",
        "parte.endereco",
        "Número",
        "text",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEndereconumeroEndereco", "idCadastroPPJnumeroEndereco"),
        repeated=True,
        notes="Conferido na coluna Número da grade de endereços.",
    ),
    FieldDef(
        "parte.endereco.complemento",
        "parte.endereco",
        "Complemento",
        "text",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEnderecocomplemento", "idCadastroPPJcomplemento"),
        repeated=True,
        notes="Conferido na coluna Complemento da grade de endereços.",
    ),
    FieldDef(
        "parte.endereco.correspondencia",
        "parte.endereco",
        "Endereço de correspondência",
        "boolean",
        "preenche",
        _on((ADDRESS,), "cadastroPartePessoaEnderecoinCorrespondencia", "idCadastroPPJinCorrespondencia"),
        repeated=True,
        notes="Grava no endereço novo ou atualiza a marca na ficha do endereço existente. Confere ao reabrir a ficha.",
    ),
    # -- parte: contatos, documentos de identificação, outros nomes, filiação ----------------------------------
    FieldDef(
        "parte.contato.tipo",
        "parte.contato",
        "Tipo do meio de contato",
        "choice",
        "preenche",
        ("parte:*:meioContato#tipoContato",),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.contato.identificacao",
        "parte.contato",
        "Identificação (telefone, e-mail...)",
        "text",
        "preenche",
        ("parte:*:meioContato#identificacaoMeioContatoText",),
        repeated=True,
        depends_on=("parte.contato.tipo",),
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.tipo",
        "parte.documento_identificacao",
        "Tipo do documento",
        "choice",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#tipoDocumento",),
        repeated=True,
        depends_on=("parte.tipo_pessoa",),
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.numero",
        "parte.documento_identificacao",
        "Número",
        "text",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#tipoDocumentonumeroDocumento",),
        repeated=True,
        depends_on=("parte.documento_identificacao.tipo",),
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.uf",
        "parte.documento_identificacao",
        "Estado emissor",
        "choice",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#tipoDocumentoestado",),
        repeated=True,
        depends_on=("parte.documento_identificacao.tipo",),
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.nome",
        "parte.documento_identificacao",
        "Nome registrado no documento",
        "text",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#nome",),
        repeated=True,
        depends_on=("parte.documento_identificacao.tipo",),
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.principal",
        "parte.documento_identificacao",
        "Documento principal?",
        "boolean",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#documentoPrincipal",),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.ativo",
        "parte.documento_identificacao",
        "Situação (ativo ou inativo)",
        "choice",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#ativoSelectOneRadio",),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.documento_identificacao.falso",
        "parte.documento_identificacao",
        "Documento usado falsamente?",
        "boolean",
        "preenche",
        ("parte:*:pessoaDocumentoIdentificacao#usadoFalsamente",),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.outro_nome.nome",
        "parte.outro_nome",
        "Outro nome",
        "text",
        "preenche",
        ("parte:*:pessoaNomesAlternativos#nome", "parte:*:pessoaNomeAlternativo#nome"),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.outro_nome.tipo",
        "parte.outro_nome",
        "Tipo (outro nome ou alcunha)",
        "choice",
        "preenche",
        ("parte:*:pessoaNomesAlternativos#idTipoNome", "parte:*:pessoaNomeAlternativo#idTipoNome"),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.filiacao.nome",
        "parte.filiacao",
        "Nome (outra filiação)",
        "text",
        "preenche",
        ("parte:*:outrasFiliacoes#nome",),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    FieldDef(
        "parte.filiacao.tipo",
        "parte.filiacao",
        "Mãe ou pai",
        "choice",
        "preenche",
        ("parte:*:outrasFiliacoes#idTipoFiliacao",),
        repeated=True,
        notes="Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa.",
    ),
    # -- representantes ------------------------------------------------------------------------------------------
    FieldDef(
        "representante.tipo",
        "representante",
        "Tipo de representação",
        "choice",
        "pendente",
        ("representante:rep_open#comboRepresentacao", "parte:editar:*#comboRepresentacao"),
        repeated=True,
        depends_on=("processo.classe", "parte.polo"),
        always=True,
    ),
    FieldDef(
        "representante.cpf",
        "representante",
        "CPF do representante",
        "cpf",
        "preenche",
        ("representante:*#preCadastroAdvogado_nrCPF", "representante:*#preCadastroPessoaFisicaRepresentante_nrCPF"),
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
        depends_on=("representante.tipo",),
    ),
    FieldDef(
        "representante.oab_uf",
        "representante",
        "UF da OAB",
        "choice",
        "preenche",
        ("representante:*#preCadastroAdvogado_ufOAB",),
        repeated=True,
        depends_on=("representante.tipo",),
    ),
    FieldDef(
        "representante.nome_social",
        "representante",
        "Nome social do advogado",
        "boolean",
        "preenche",
        ("representante:*#verificarNomeSocialAdvogado",),
        repeated=True,
        depends_on=("representante.tipo",),
        always=True,
        notes="Escolha o nome social já apresentado pelo PJe e forneça esse nome para conferir na grade.",
    ),
    FieldDef(
        "representante.aproveitar_de_processo",
        "representante",
        "Aproveitar advogados de outro processo",
        "lookup",
        "preenche",
        ("tab:tabPartes#nomeInput", "tab:tabPartes#pesquisarNomeParteSelect"),
        options_from="o número CNJ do processo de origem",
        notes="A busca deve identificar o advogado solicitado. A ficha confirma o vínculo com a parte.",
    ),
    # -- documentos ----------------------------------------------------------------------------------------------
    FieldDef(
        "documento.arquivo",
        "documento",
        "Arquivo PDF",
        "file",
        "preenche",
        ("tab:novoAnexo#file",),
        always=True,
        repeated=True,
        notes="Obrigatório para o formato Arquivo PDF e para anexos.",
    ),
    FieldDef(
        "documento.tipo",
        "documento",
        "Tipo de documento",
        "choice",
        "preenche",
        ("tab:novoAnexo#cbTD", "tab:novoAnexo#tipoDoc"),
        repeated=True,
        options_from="`pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal)",
    ),
    FieldDef(
        "documento.descricao",
        "documento",
        "Descrição",
        "text",
        "preenche",
        ("tab:novoAnexo#ipDesc", "tab:novoAnexo#descDoc"),
        repeated=True,
        notes="no TRF5 e no TRF1, use o nome do arquivo sem `.pdf` na descrição de cada anexo. O PJe guarda assim.",
    ),
    FieldDef(
        "documento.numero",
        "documento",
        "Número (opcional)",
        "text",
        "preenche",
        ("tab:novoAnexo#ipNro", "tab:novoAnexo#numeroDoc"),
        repeated=True,
    ),
    FieldDef(
        "documento.sigiloso",
        "documento",
        "Documento sigiloso",
        "boolean",
        "preenche",
        ("tab:novoAnexo#sigDPCB", "tab:novoAnexo#sigCB"),
        repeated=True,
    ),
    FieldDef(
        "documento.formato_principal",
        "documento",
        "Petição como arquivo PDF ou pelo editor",
        "choice",
        "preenche",
        ("tab:novoAnexo#raTipoDocPrincipal",),
        notes="Escolha Arquivo PDF com arquivo ou Editor de texto com texto_editor na petição principal.",
    ),
    FieldDef(
        "documento.texto_editor",
        "documento",
        "Texto da petição no editor",
        "long_text",
        "preenche",
        ("tab:novoAnexo#docPrincipalEditorTextArea", "tab:novoAnexo#docPrincipalEditor"),
        depends_on=("documento.formato_principal",),
    ),
)

FIELD_BY_ID: dict[str, FieldDef] = {item.id: item for item in FIELDS}
TRF1_BLOCKED = {
    "representante.nome_social": "No TRF1 a busca do advogado por CPF devolve a tabela preCadastroAdvogadoForm:table, sem o controle verificarNomeSocialAdvogado.",
}

# Controls the autuação shows that are not a field of the filing.
IGNORED: dict[str, str] = {
    "parte:*#dsNomeCivil": "resultado da busca por CPF (somente leitura)",
    "parte:*#dsNomePJ": "resultado da busca por CNPJ (somente leitura)",
    "parte:*#dsNomeFantasia": "resultado da busca por CNPJ (somente leitura)",
    "representante:*#dsNomeAdvogadoCivil": "resultado da busca do advogado (somente leitura)",
    "tab:informativo#idDescrMotivoExclu": "motivo de exclusão de um documento já juntado",
    "tab:informativo#idDescricaoMotivoDoc": "motivo de exclusão de um documento já juntado",
    "tab:novoAnexo#tipoDocLote*": "atalho para aplicar a todos os anexos o tipo preenchido em cada linha",
    "tab:novoAnexo#marcarDesmarcarTodosCB": "atalho de seleção de todos os anexos",
    "tab:novoAnexo#ordem": "posição definida pela ordem dos documentos no pedido",
    "tab:novoAnexo#tipoArquivoLoteCB": "seleção da linha para aplicar o tipo em lote",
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


def _options_help(portal: str, example: tuple[str, str] | None, *, write_validated: bool) -> tuple[str, ...]:
    jurisdiction = "PE / Recife/Jaboatão dos Guararapes" if portal == "trf5-1g" else "Seção Judiciária da Bahia"
    matter, jurisdiction = example or ("DIREITO PREVIDENCIÁRIO", jurisdiction)
    command = f'{OPTIONS_COMMAND} options --portal {portal} --materia "{matter}"'
    if not write_validated:
        return (
            "",
            "Consulte as jurisdições da matéria e as classes da jurisdição no terminal.",
            "",
            "```sh",
            f"   {command}",
            f'   {command} --jurisdicao "{jurisdiction}"',
            "```",
        )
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


# Shared JSF controls that are conditional on the selected class, pole or person.
# Never infer local options or promote these to observed controls. The adapter must
# find the control on the current form and confirm the value on the saved draft.
CONDITIONAL_REFERENCE_PORTALS = frozenset({"tjba-1g", "tjdft-1g", "trf5-1g"})
_CONDITIONAL_PROCESS = {
    "processo.processo_referencia": CONDITIONAL_REFERENCE_PORTALS,
    "processo.segredo_justica_motivo": {"tjba-1g", "tjdft-1g"},
    "processo.juizo_100_digital": {"tjdft-1g"},
}
_CONDITIONAL_PARTY = {
    "parte.papel_polo_passivo",
    "parte.papel_outros",
    "parte.cnpj",
    "parte.orgao_publico",
    "parte.orgao_publico_nome",
    "parte.autoridade",
    "parte.endereco_desconhecido",
    "parte.endereco.cep",
    "parte.endereco.numero",
    "parte.endereco.complemento",
    "parte.endereco.bairro",
    "parte.endereco.logradouro",
    "parte.endereco.correspondencia",
    "parte.contato.tipo",
    "parte.contato.identificacao",
}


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
    blocked = TRF1_BLOCKED if portal == "trf1-1g" else data.get("campos_bloqueados", {})
    field_notes = data.get("notas_dos_campos", {})
    fields = []
    for item in FIELDS:
        controls = found.get(item.id, [])
        conditional = not controls and (
            portal in _CONDITIONAL_PROCESS.get(item.id, set())
            or (portal == "trf1-2g" and item.id == "parte.orgao_publico_nome")
            or (portal in {"tjdft-1g", "tjdft-2g"} and item.id in _CONDITIONAL_PARTY)
        )
        if not controls and not item.always and not conditional:
            continue
        evidence = blocked.get(item.id)
        if (
            not controls
            and not conditional
            and item.patterns
            and item.status != "pendente"
            and data.get("somente_evidenciados")
        ):
            evidence = evidence or "O controle não apareceu nas telas consultadas deste portal."
        # A field seen on several screens (the pole's form, the edit form) offers every option any of them showed.
        options = item.options or tuple(dict.fromkeys(option for c in controls for option in c.get("options") or ()))
        counts = [c["optionCount"] for c in controls if c.get("optionCount")]
        status = item.status
        if item.id == "representante.tipo" and (verified := data.get("tipos_representacao_verificados")):
            options, counts, status = tuple(verified), [], "parcial"
        snapshot = snapshots.get(item.id)
        if snapshot is not None:
            counts = [len(labels) for labels in snapshot.by_dependency.values()] or counts
        options_from = item.options_from
        if not options_from and counts and max(counts) > MAX_GUIDE_OPTIONS:
            options_from = "o seletor correspondente na autuação do PJe"
        if not options_from and not options and not counts and item.kind in ("choice", "multi_choice"):
            options_from = "o seletor correspondente na autuação do PJe"
        if item.id == "parte.papel_outros" and options_from is not None:
            options_from = "`pje_list_filing_options` com `runId` ou `generic options` com `--run DIR`"
        notes = evidence or field_notes.get(item.id, item.notes)
        if conditional and not evidence:
            status = "parcial"
            notes = ("Somente se a tela oferecer o campo. A captura local não confirma esta opção. " + notes).strip()
        if item.id == "documento.tipo":
            notes = "Obrigatório para anexos. Na principal, o padrão é Petição inicial."
        if portal == "tjba-1g" and item.id == "documento.descricao":
            notes = "O TJBA mantém a descrição da petição principal e guarda o nome do arquivo sem `.pdf` no anexo."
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
                include_in_example=not conditional,
                accepts_unique_excerpt=item.id in {"processo.materia", "processo.prioridades"},
                observed_options=snapshot,
                suggestions=(
                    {"secao judiciaria de pernambuco": ("PE / Recife/Jaboatão dos Guararapes",)}
                    if portal == "trf5-1g" and item.id == "processo.jurisdicao"
                    else {}
                ),
                status="bloqueado" if evidence else status,
                notes=notes,
            )
        )
    write_status = data.get("estado_da_escrita", "validada")
    subject_example = "Recurso Administrativo" if portal == "tjmg-pje-1g" else "Aposentadoria por Idade"
    return PortalCatalog(
        portal=portal,
        family=FAMILY,
        source=data["source"],
        fields=tuple(fields),
        write_status=write_status,
        observations=tuple(data.get("observacoes", ())),
        options_help=(
            (
                "",
                "   A cópia local de classes cobre 229 de 5.088 combinações. A captura completa exigiria",
                "   milhares de consultas sequenciais. Use a consulta ao vivo com a matéria e a jurisdição do pedido.",
                "",
                "   ```sh",
                f'   {OPTIONS_COMMAND} options --portal {portal} --materia "DIREITO DO CONSUMIDOR" --jurisdicao "SALVADOR"',
                "   ```",
            )
            if portal == "tjba-1g"
            else _options_help(portal, data.get("exemplo_classificacao"), write_validated=write_status == "validada")
        ),
        subject_help=(
            "   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com",
            f'   `portal: "{portal}"`, `runId` e `search: "{subject_example}"`. O terminal oferece a mesma consulta.',
            "",
            "   ```sh",
            f'   {OPTIONS_COMMAND} options --portal {portal} --run DIR --assunto "{subject_example}"',
            "   ```",
            "",
            "   Confira o `caminho` e siga `next` no MCP ou avance com `--page 2` no terminal. O portal omite os",
            "   assuntos já associados ao rascunho consultado.",
        ),
        validate_command=f"{OPTIONS_COMMAND} validate --request pedido.json",
        checks_tpu_subjects=True,
        party_list_scopes=tuple(
            f"parte.{key}" for key in PARTY_LISTS if any(field.scope == f"parte.{key}" for field in fields)
        ),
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
