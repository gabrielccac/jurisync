"""Shared blocks of tool responses (docs/padroes.md)."""

from collections.abc import Mapping
from typing import Literal, NotRequired, TypedDict

CienciaState = Literal["nenhuma", "dada", "pendente", "desconhecida"]
Situation = Literal[
    "aguardando_ciencia",
    "aguardando_publicacao",
    "prazo_correndo",
    "prazo_vencido",
    "sem_prazo",
    "respondido",
    "desconhecida",
]
DeadlineKind = Literal["portal", "estimado"]


class Ciencia(TypedDict):
    estado: CienciaState
    aviso: NotRequired[str]
    intimacoes: NotRequired[list[Mapping[str, object]]]
    motivo: NotRequired[str]


class IntimacaoFields(TypedDict):
    situacao: Situation
    prazoFinal: str | None
    prazoFinalTipo: DeadlineKind | None


class ListingEnvelope(TypedDict):
    """Counts and continuation shared by flat and grouped listings."""

    returned: int
    total: int | None
    next: dict[str, object] | None


class Listing[T](ListingEnvelope):
    items: list[T]


class Truncated(TypedDict):
    shown: int
    total: int
    nextOffset: NotRequired[int]


class FilingGuide(TypedDict):
    portal: str
    text: str
    truncated: NotRequired[Truncated]


class FilingOption(TypedDict):
    campo: str
    rotulo: str


class FilingOptionsPage(Listing[FilingOption]):
    """One page of filing option labels."""


class FilingSubject(TypedDict):
    codigo: str
    nome: str
    caminho: str
    complementar: bool


class FilingSubjectPage(Listing[FilingSubject]):
    busca: str
    pagina: int


class InitialFilingPortals(TypedDict):
    portals: list[str]


class UploadLink(TypedDict):
    url: str
    expiresInSeconds: int
    maxFiles: int


class FilingUploadLink(UploadLink):
    linkId: str


class AgentFilingUpload(FilingUploadLink):
    method: Literal["POST"]
    contentType: Literal["multipart/form-data"]
    field: Literal["file"]
    maxBytesPerFile: int
    successStatus: Literal[201]


class PDFArtifactMetadata(TypedDict):
    id: str
    name: str
    size: int
    pages: int
    sha256: str
    expiresAt: str


class FilingUploadStatus(TypedDict):
    status: Literal["pendente", "recebido", "expirado"]
    artifacts: list[PDFArtifactMetadata]


class InitialFilingOptionsPage(FilingOptionsPage):
    campo: str
    fonte: Literal["catalogo", "portal"]
    orientacao: str


class InitialFilingSubject(TypedDict):
    codigo: str
    nome: str
    caminho: str


class InitialFilingSubjectsPage(Listing[InitialFilingSubject]):
    fonte: Literal["tpu_cnj", "portal"]


class InitialFilingJob(TypedDict):
    jobId: str
    status: str


class InitialFilingItemCount(TypedDict):
    done: int
    total: int
    failed: int
    needs_review: int


class InitialFilingProgress(TypedDict):
    current_phase: str | None
    completed_phases: list[str]
    remaining_phases: list[str]
    items: dict[str, InitialFilingItemCount]
    elapsed_seconds: float
    heartbeat_at: str | None


class InitialFilingEvent(TypedDict):
    seq: int
    at: str
    phase: str
    code: str
    item_ref: str | None
    status: str
    duration_ms: int | None
    error_code: str | None


class InitialFilingIssueDetail(TypedDict):
    code: str
    item_ref: str | None
    fields: list[str]
    message: str
    next_step: str


class InitialFilingIssue(TypedDict):
    code: str
    retryable: bool
    owner: str
    next_step: str
    ref: str | None
    details: list[InitialFilingIssueDetail]


class InitialFilingAction(TypedDict):
    action: str
    poll_after_seconds: int | None
    owner: str
    reason: str


class InitialFilingStatus(InitialFilingJob):
    portal: str
    remoteDraftId: str | None
    progress: InitialFilingProgress
    events: list[InitialFilingEvent]
    nextSinceSeq: int
    issue: InitialFilingIssue | None
    nextAction: InitialFilingAction


class JuntadaFilingOption(TypedDict):
    campo: Literal["tipo", "documentos.principal", "documentos.anexo"]
    codigo: str
    rotulo: str
    aceitaSigilo: NotRequired[bool]


class JuntadaFilingOptionsPage(Listing[JuntadaFilingOption]):
    portal: str


class JuntadaFilingPortals(InitialFilingPortals):
    """Enabled portals for this lawyer's account."""


class JuntadaFilingJob(InitialFilingJob):
    """Reference for a draft-only preparation in an existing case."""


class JuntadaFilingStatus(InitialFilingStatus):
    """Checkpoints and events for a draft-only preparation in an existing case."""


class JuridiqRead(TypedDict, total=False):
    """A projected record, page, or a resumable slice of an oversized JSON answer."""

    result: object
    returned: int
    total: int | None
    next: Mapping[str, object] | None
    metadata: dict[str, object]
    text: str
    truncated: Truncated


class JuridiqArtifact(TypedDict):
    id: str
    name: str
    size: int
    pages: int | None
    sha256: str
    expiresAt: str


class Party(TypedDict):
    pole: Literal["active", "passive", "other"]
    role: str | None
    name: str
    taxId: NotRequired[str | None]


# -- ADVBOX (the office's management system): what its read tools return --------------------------------------------


class AdvboxRef(TypedDict):
    id: str
    name: str


class AdvboxRepresentative(TypedDict):
    name: str | None
    identification: str | None
    document: str | None
    birthdate: str | None


class AdvboxCustomer(TypedDict):
    """A customer (pessoa) as ADVBOX's form holds it; ``identification`` is the whole CPF or CNPJ."""

    name: str | None
    identification: str | None
    personType: Literal["fisica", "juridica"] | None
    originId: str | None
    origin: str | None
    country: str | None
    document: str | None
    birthdate: str | None
    maritalStatusId: str | None
    maritalStatus: str | None
    occupation: str | None
    gender: str | None
    nationality: str | None
    cellphone: str | None
    phone: str | None
    email: str | None
    postalCode: str | None
    state: str | None
    city: str | None
    street: str | None
    region: str | None
    pis: str | None
    ctps: str | None
    cid: str | None
    mother: str | None
    notes: str | None
    representative: AdvboxRepresentative | None
    registeredAt: str | None


class AdvboxCustomerLawsuit(TypedDict):
    lawsuitId: str
    actionType: str | None
    parties: str | None
    processNumber: str | None
    date: str | None


class AdvboxLawsuit(TypedDict):
    """A lawsuit as its edit form holds it (``feesExpec`` is the "valor da causa", ``feesMoney`` the fees)."""

    lawsuitId: str | None
    processNumber: str | None
    protocolNumber: str | None
    originatingProcess: str | None
    folder: str | None
    date: str | None
    feesExpec: float | None
    feesMoney: float | None
    feesPercentage: str | None
    contingency: str | None
    notes: str | None
    groupId: str | None
    group: str | None
    actionTypeId: str | None
    actionType: str | None
    stageId: str | None
    stage: str | None
    subStageId: str | None
    subStage: str | None
    responsibleId: str | None
    responsible: str | None
    courtId: str | None
    court: str | None
    systemId: str | None
    system: str | None
    county: str | None
    registeredOn: str | None
    closureDate: str | None
    finalJudgmentDate: str | None
    archivingDate: str | None
    result: Literal["ganho", "perdido"] | None
    customers: list[AdvboxRef]
    contraryParties: list[AdvboxRef]
    partners: list[AdvboxRef]


class AdvboxMovement(TypedDict):
    movementId: str | None
    date: str | None
    text: str
    origin: Literal["manual", "court"]


class AdvboxLastMovement(TypedDict):
    lawsuitId: str | None
    processNumber: str | None
    parties: str | None
    actionType: str | None
    date: str | None
    text: str


class AdvboxTimelineItem(TypedDict):
    """One entry of a lawsuit's history: ``kind`` is task, stage, publication, transaction or registered."""

    kind: str
    id: str | None
    title: str
    text: str
    date: str | None
    createdAt: str | None
    users: list[str]
    completed: NotRequired[bool]
    state: NotRequired[Literal["current", "edited", "deleted"]]


class AdvboxSettingRecord(TypedDict):
    """A row of a configuration list; the other keys depend on the list (``reward``, ``group``, ``role``...)."""

    id: str | None
    name: str | None


class AdvboxAgendaUser(TypedDict):
    id: str
    name: str
    important: bool
    urgent: bool
    completedAt: str | None


class AdvboxAgendaEvent(TypedDict):
    postId: str
    start: str | None
    end: str | None
    deadline: str | None
    allDay: bool
    task: str
    processNumber: str | None
    protocolNumber: str | None
    actionType: str | None
    customers: str | None
    status: Literal["pending", "completed", "overdue"]
    users: list[AdvboxAgendaUser]


class AdvboxAccount(TypedDict):
    id: str
    name: str
    creditCard: bool
    asaas: bool


class AdvboxFinancialOptions(TypedDict):
    accounts: list[AdvboxAccount]
    costCenters: list[AdvboxRef]
    departments: list[AdvboxRef]
    expenseCategories: list[AdvboxRef]
    revenueCategories: list[AdvboxRef]


class AdvboxTransaction(TypedDict):
    """A financial entry; ``amount`` is positive, ``entryType`` says whether it is income or expense."""

    transactionId: str | None
    entryType: Literal["expense", "income", "transfer"] | None
    accountId: str | None
    account: str | None
    costCenterId: str | None
    costCenter: str | None
    departmentId: str | None
    department: str | None
    categoryId: str | None
    category: str | None
    customerId: str | None
    lawsuitId: str | None
    description: str | None
    amount: float | None
    dateDue: str | None
    datePayment: str | None
    competence: str | None
    internalOnly: bool
    chargeEnabled: bool
    registeredBy: str | None


class AdvboxFoundCustomer(TypedDict):
    """A person found by the global search; ``taxId`` is the whole CPF or CNPJ."""

    kind: Literal["customer"]
    customerId: str
    name: str | None
    taxId: str | None
    createdAt: str | None


class AdvboxFoundLawsuit(TypedDict):
    kind: Literal["lawsuit"]
    lawsuitId: str | None
    processNumber: str | None
    folder: str | None
    actionType: str | None
    parties: list[str]


class AdvboxTaxIdCheck(TypedDict):
    """Whether a CPF/CNPJ is already registered (``customerId`` is the person that holds it)."""

    success: bool
    mode: Literal["tax_id"]
    taxId: str
    exists: bool
    customerId: str | None


class AdvboxCnjCheck(TypedDict):
    """The court a CNJ number identifies; only ``valid`` is given for a number ADVBOX does not accept."""

    success: bool
    mode: Literal["cnj"]
    valid: bool
    courtId: NotRequired[str | None]
    judiciary: NotRequired[str | None]
    year: NotRequired[int | None]


class AdvboxBoardCard(TypedDict):
    lawsuitId: str
    parties: str | None
    group: str | None
    actionType: str | None
    processNumber: str | None
    fees: float | None
    stagnantDays: int | None
    responsible: str | None


class AdvboxBoardStage(TypedDict):
    """One column of the CRM board; ``next`` reads the stage's other cards (``count`` is all of them)."""

    stageId: str
    name: str
    count: int | None
    cards: list[AdvboxBoardCard]
    next: dict[str, object] | None


class AdvboxBoardTotals(TypedDict):
    """The board's counters; ``recent`` is the third one on the screen (labelled "Recebidos este mês" in the office tested)."""

    processes: int | None
    stagnant: int | None
    recent: int | None
    fees: float | None


class AdvboxBoard(TypedDict):
    success: bool
    stepId: int
    stages: list[AdvboxBoardStage]
    totals: AdvboxBoardTotals
    note: NotRequired[str]


class AdvboxArchiveResult(TypedDict):
    """Archive or restore of a person, lawsuit, workflow or template; ``changed`` is false when it was already so."""

    success: bool
    kind: Literal["customer", "lawsuit", "workflow", "template"]
    id: str
    archived: bool
    label: str | None
    changed: bool
    state: Literal["active", "archived"]
    confirmedBy: NotRequired[str]
    dryRun: NotRequired[bool]
    action: NotRequired[Literal["arquivar", "desarquivar"]]
    note: NotRequired[str]


class AdvboxComment(TypedDict):
    """An entry of a lawsuit's activity feed. ``when`` is ADVBOX's relative time, ``approxAt`` an ISO estimate of it."""

    postId: str | None
    author: str
    when: str
    approxAt: str | None
    assignedTo: list[str]
    text: str


class AdvboxWorkflow(TypedDict):
    """A workflow template of the office; ``tasks`` is how many tasks it creates, ``stage`` the stage that triggers it."""

    id: int
    name: str
    tasks: int | None
    stage: str | None
    createdAt: str | None


class AdvboxPanel(TypedDict):
    """The logged-in user's panel counters (``advbox_get_report`` my_panel)."""

    pending: int
    completed: int
    points: int


class AdvboxProductivityUser(TypedDict):
    """A user of the productivity ranking; ``involvementPct`` is a percentage."""

    id: str | None
    name: str | None
    occupation: str | None
    points: NotRequired[int]
    resolved: NotRequired[int]
    late: NotRequired[int]
    involvementPct: NotRequired[int]


class AdvboxOverdueType(TypedDict):
    """How many tasks of a task type are overdue."""

    task: str
    overdue: int


class AdvboxBiFigure(TypedDict):
    """A headline figure of a lifetime or expense report: money and counts as numbers, anything else as printed."""

    label: str
    value: str | int | float
    unit: NotRequired[str]


class AdvboxBiLine(TypedDict):
    """The bars of a lifetime or expense report: average time of each phase (``3 meses e 12 dias``), the whole cycle
    and the labelled figures (average fees, cost per process...)."""

    prospection: str | None
    production: str | None
    execution: str | None
    cycle: str | None
    figures: dict[str, str | int | float]


class AdvboxBiGroup(AdvboxBiLine):
    group: str


class AdvboxAutomation(TypedDict):
    """A Flowter automation as the list shows it: ``trigger`` is the kind (Concluir tarefa, Alterar etapa)."""

    id: str | None
    name: str | None
    trigger: str | None
    active: bool
    fires: str | None
    createdAt: str | None


class AdvboxAutomationTrigger(TypedDict):
    type: str | None
    when: NotRequired[str | None]
    target: NotRequired[str | None]


class AdvboxAutomationEvent(TypedDict):
    """An event of an automation: ``kind`` is task, interval, condition, http...; only task events carry the delay."""

    id: str | None
    kind: str
    title: str | None
    text: str | None
    detail: str | None
    delayDays: NotRequired[int | None]
    calendar: NotRequired[str | None]


class AdvboxAutomationDetail(TypedDict):
    id: str | None
    name: str | None
    active: bool
    fires: str | None
    createdAt: str | None
    trigger: AdvboxAutomationTrigger
    events: list[AdvboxAutomationEvent]


class AdvboxTemplateRow(TypedDict):
    """A document template of the library; ``updatedAt`` is a date, or a date and time for a recent change."""

    templateId: str
    name: str
    updatedAt: str | None


class AdvboxTemplate(TypedDict):
    """A document template read by ``advbox_list_templates``: its data and its text as plain text, with the merge
    fields as ``[[Name]]``. ``text`` is the body, cut to ``maxChars`` (``truncated`` says where to continue)."""

    templateId: str
    name: str
    type: str | None
    area: str | None
    level: str | None
    group: str | None
    margins: str
    letterhead: bool
    public: bool
    fields: list[str]
    header: str
    text: str
    footer: str
    truncated: NotRequired[Truncated]
