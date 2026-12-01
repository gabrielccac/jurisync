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
