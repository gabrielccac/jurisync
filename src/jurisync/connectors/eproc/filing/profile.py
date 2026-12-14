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
    federal_location: str = ""
    federal_class: str = ""

    @property
    def federal_entity(self) -> str:
        return "INSTITUTO NACIONAL DO SEGURO SOCIAL" if self.portal.startswith("trf6-") else INSS

    def federal_request(self, code: str) -> bool:
        return bool(self.federal_location) and (self.portal != "trf4-1g-pr" or code == URBAN_RETIREMENT[0])


FIRST_INSTANCE = (
    ("jurisdicao", "selLocalidadeJudicial"),
    ("rito", "selRitoProcesso"),
    ("competencia", "selIdGrupoCompetencia"),
    ("classe", "selIdClasseJudicial"),
    ("sigilo", "selIdSigilo"),
)
TRIBUNAL = tuple(pair for pair in FIRST_INSTANCE if pair[0] != "rito")

URBAN_RETIREMENT = ("04010201", "APOSENTADORIA POR IDADE - URBANA (ART. 48/51)")
JEF_CLASS = "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL"
INSS = "INSTITUTO NACIONAL DO SEGURO SOCIAL - INSS"


def federal(
    portal: str,
    location: str,
    *,
    court: bool = False,
    contact: bool = False,
    area: str = "JEF Previdenciária",
    judicial_class: str = JEF_CLASS,
) -> FilingProfile:
    return FilingProfile(
        portal,
        TRIBUNAL if court else FIRST_INSTANCE,
        dependent_classes=not court,
        contact_column=contact,
        subject_area=area,
        subject_options=(URBAN_RETIREMENT,),
        federal_location=location,
        federal_class=judicial_class,
    )


PROFILES = {
    "trf4-1g-pr": FilingProfile(
        portal="trf4-1g-pr",
        subject_options=(
            ("01110502", "Responsabilidade Civil do Servidor Público / Indenização ao Erário"),
            URBAN_RETIREMENT,
        ),
        federal_location="Curitiba",
        federal_class=JEF_CLASS,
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
    "trf4-1g-sc": federal("trf4-1g-sc", "FLORIANÓPOLIS"),
    "trf4-1g-rs": FilingProfile("trf4-1g-rs", FIRST_INSTANCE, dependent_classes=True),
    "trf6-1g": federal("trf6-1g", "Belo Horizonte", contact=True, judicial_class=JEF_CLASS + " (JEF CÍVEL)"),
    "trf4-2g": federal(
        "trf4-2g",
        "Tribunal Regional Federal 4ª Região",
        court=True,
        area="Previdenciário (Seção)",
        judicial_class="PETIÇÃO (SEÇÃO)",
    ),
    "trf6-2g": federal(
        "trf6-2g",
        "Tribunal Regional Federal 6ª Região",
        court=True,
        area="Previdenciário/Serv. Público (Seção)",
        judicial_class="PETIÇÃO (SEÇÃO)",
    ),
}


def profile_for(portal: str) -> FilingProfile:
    try:
        return PROFILES[portal]
    except KeyError:
        raise NotSupported("Este Eproc ainda não tem perfil para preparo de iniciais.") from None
