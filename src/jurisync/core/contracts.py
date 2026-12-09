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
    """A customer (pessoa) as ADVBOX's form holds it; a CPF in ``identification`` is masked."""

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
