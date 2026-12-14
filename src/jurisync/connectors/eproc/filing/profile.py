"""Controles do assistente e da lista de pendências observados por instalação."""

from dataclasses import dataclass

from jurisync.core.errors import NotSupported


@dataclass(frozen=True)
class FilingProfile:
    portal: str
    classification: tuple[tuple[str, str], ...]
    entry: str = "processo_cadastrar"
    subjects: str = "processo_cadastrar_2"
    authors: str = "processo_cadastrar_3_autor"
    defendants: str = "processo_cadastrar_3_reu"
    documents: str = "processo_cadastrar_4"
    pending: str = "peticao_inicial_preparada_listar"
    reopen: str = "peticao_inicial_preparada_carregar"
    delete: str = "peticao_inicial_preparada_desativar"
    draft_param: str = "id_peticao_pendente"
    process_form: str = "#frmProcessoCadastro"
    parties_form: str = "#frmPartes"
    pending_form: str = "#frmPeticaoInicial"
    submit_classification: str = "sbmProcessoEtapa1"
    submit_subjects: str = "sbmProcessoEtapa2"
    subject_info: str = "consultar_info_assunto_judicial"
    subject_areas: str = "buscar_competencias_assunto"
    future_dialog: str = "processo_confirmacao_finalizar_subfrm"
    future_validation: str = "validar_peticao_inicial_sessao"
    future_flag: str = "confirmacaoParaFinalizarProcessoAdvogado"
    upload_path: str = "controlador_upload_documento_ajax.php"
    attach: str = "cadastra_documento"
    document_types: tuple[tuple[str, str], ...] = (("PETIÇÃO INICIAL", "1"), ("OUTROS", "11"))
    max_document_bytes: int = 10_000_000
    subject_options: tuple[tuple[str, str], ...] = ()
    dependent_classes: bool = False
    contact_column: bool = False
    subject_area: str = ""


FIRST_INSTANCE = (
    ("jurisdicao", "selLocalidadeJudicial"),
    ("rito", "selRitoProcesso"),
    ("competencia", "selIdGrupoCompetencia"),
    ("classe", "selIdClasseJudicial"),
    ("sigilo", "selIdSigilo"),
)
TRIBUNAL = tuple(pair for pair in FIRST_INSTANCE if pair[0] != "rito")

PROFILES = {
    "trf4-1g-pr": FilingProfile(
        portal="trf4-1g-pr",
        subject_options=(("01110502", "Responsabilidade Civil do Servidor Público / Indenização ao Erário"),),
        classification=FIRST_INSTANCE,
    ),
    "tjsc-2g": FilingProfile(
        portal="tjsc-2g",
        classification=TRIBUNAL,
        dependent_classes=True,
        subject_area="Direito Público (Câmara)",
        subject_options=(("010306", "Inquérito / Processo / Recurso Administrativo"),),
    ),
    "tjsc-1g": FilingProfile(
        portal="tjsc-1g",
        classification=FIRST_INSTANCE,
        dependent_classes=True,
        contact_column=True,
        subject_area="Fazenda Pública - Competência Residual",
        subject_options=(("010306", "Inquérito / Processo / Recurso Administrativo"),),
    ),
    "trf4-1g-sc": FilingProfile("trf4-1g-sc", FIRST_INSTANCE, dependent_classes=True),
    "trf4-1g-rs": FilingProfile("trf4-1g-rs", FIRST_INSTANCE, dependent_classes=True),
    "trf6-1g": FilingProfile("trf6-1g", FIRST_INSTANCE, dependent_classes=True),
    "trf4-2g": FilingProfile("trf4-2g", TRIBUNAL),
    "trf6-2g": FilingProfile("trf6-2g", TRIBUNAL),
}


def profile_for(portal: str) -> FilingProfile:
    try:
        return PROFILES[portal]
    except KeyError:
        raise NotSupported("Este Eproc ainda não tem perfil para preparo de iniciais.") from None
