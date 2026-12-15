"""Plano tipado das etapas JSF e fingerprints que permitem retomar o mesmo rascunho."""

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from jurisync import portals
from jurisync.connectors.pje.filing.profiles import TRF5_1G, PjeFilingProfile, profile_for
from jurisync.core import cnj
from jurisync.core.errors import InputError, NotSupported
from jurisync.core.filing import ArtifactRef
from jurisync.core.filing.models import LegacyFilingSnapshot, thaw_json

PHASES = ("create_draft", "subjects", "parties", "characteristics", "documents", "verify")
FINGERPRINT_VERSION = "pje-draft-v2"
MAX_DOCUMENT_BYTES = TRF5_1G.max_document_bytes  # TRF5 1G's, kept for older callers: the portal's is its profile's

Text = Annotated[str, StringConstraints(pattern=r"\S", max_length=300)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Classification(_Strict):
    area: Text
    jurisdiction: Text
    judicial_class: Text = Field(alias="judicialClass")
    reference_process: Annotated[str, StringConstraints(pattern=rf"^{cnj.TEXT}$")] | None = Field(
        default=None, alias="referenceProcess"
    )

    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True, populate_by_name=True
    )


class Subject(_Strict):
    search: Text
    code: Annotated[str, StringConstraints(pattern=r"^\d{1,10}$")]
    name: Text


class Routing(_Strict):
    classification: Classification
    subjects: Annotated[tuple[Subject, ...], Field(min_length=1, max_length=30)]
    public_body_search: dict[Annotated[str, StringConstraints(pattern=r"^\d{14}$")], Text] = Field(
        default_factory=dict, alias="publicBodySearch"
    )

    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True, populate_by_name=True
    )

    @model_validator(mode="after")
    def _unique_subjects(self) -> "Routing":
        codes = [subject.code for subject in self.subjects]
        if len(codes) != len(set(codes)):
            raise ValueError("subjects must have unique codes")
        return self


@dataclass(frozen=True)
class Address:
    cep: str  # 00000-000
    numero: str
    complemento: str | None = None
    bairro: str | None = None
    logradouro: str | None = None
    correspondencia: bool | None = None
    uf: str | None = None
    cidade: str | None = None


@dataclass(frozen=True)
class Author:
    name: str
    tax_id: str
    address: Address | None = None
    role: str = "AUTOR"
    pole: str = "ativo"
    fields: tuple[tuple[str, bool | str], ...] = ()
    lists: tuple[tuple[str, tuple[dict[str, bool | str], ...]], ...] = ()
    person_kind: str = ""
    entry: tuple[tuple[str, bool | str], ...] = ()

    @property
    def kind(self) -> str:
        return self.person_kind or ("F" if len(self.tax_id) == 11 else "J")

    @property
    def cpf(self) -> str:
        flags = dict(self.entry)
        return (
            self.tax_id
            if self.kind == "F"
            and flags.get("parte.brasileiro") is not False
            and flags.get("parte.nao_individualizada") is not True
            else ""
        )


@dataclass(frozen=True)
class RepresentedParty:
    name: str
    role: str
    tax_id: str


@dataclass(frozen=True)
class Attorney:
    name: str
    cpf: str
    oab_number: str
    oab_state: str
    pole: str = "ativo"
    kind: str = "ADVOGADO"
    targets: tuple[RepresentedParty, ...] = ()
    social_name: bool | None = None
    source_process: str = ""

    @property
    def uses_oab(self) -> bool:
        return normalized_role(self.kind).startswith("advogad")


@dataclass(frozen=True)
class PublicBody:
    name: str
    cnpj: str  # 14 digits
    search: str
    role: str | None = None  # None: the passive pole; otherwise the participation of another participant
    passive_role: str = "RÉU"  # in the passive pole, the reviewed role its row must show
    pole: str = ""

    @property
    def shown_pole(self) -> str:
        return self.pole or ("passivo" if self.role is None else "outros")

    @property
    def shown_role(self) -> str:
        """The role the body's row must show: its participation, or its reviewed passive role."""
        return self.role if self.role is not None else self.passive_role


@dataclass(frozen=True)
class Characteristics:
    claim_value: str  # Brazilian format, 1.000,00
    legal_aid: bool
    injunction: bool
    priorities: tuple[str, ...] = ()
    # Simple fields of the characteristics tab, by catalog id (``catalog.FIELDS``' ``flat``), e.g. segredo de justiça.
    flags: tuple[tuple[str, bool | str], ...] = ()


@dataclass(frozen=True)
class DocumentSpec:
    role: Literal["main", "supporting"]
    doc_type: str
    description: str
    volume: str
    artifact: ArtifactRef | None
    editor: str = ""
    confidential: bool | None = None

    @property
    def identity(self) -> tuple[str, int, int]:
        if self.artifact is not None:
            return self.artifact.sha256, self.artifact.size_bytes, self.artifact.pages
        content = self.editor.encode()
        return hashlib.sha256(content).hexdigest(), len(content), 0


@dataclass(frozen=True)
class DraftPlan:
    portal: str
    classification: Classification
    subjects: tuple[Subject, ...]
    author: Author
    attorneys: tuple[Attorney, ...] = ()
    bodies: tuple[PublicBody, ...] = ()
    characteristics: Characteristics | None = None
    documents: tuple[DocumentSpec, ...] | None = None  # main first, then the supporting ones in order
    tenant: str = ""
    seal: str = ""  # the reviewed snapshot's hash: the verification's fingerprint
    people: tuple[Author, ...] = ()

    def check_tjmg(self) -> None:
        address = self.author.address
        if (
            not self.author.cpf
            or self.author.role != "AUTOR"
            or address is None
            or not address.numero
            or address.correspondencia is not None
            or address.uf
            or address.cidade
            or self.people
            or self.attorneys
            or len(self.bodies) != 1
            or self.bodies[0].shown_role != "RÉU/RÉ"
            or self.bodies[0].shown_pole != "passivo"
        ):
            raise InputError(
                "TJMG: informe um AUTOR com CPF, CEP e número já cadastrados e um órgão público como RÉU/RÉ."
            )
        if (
            self.classification.judicial_class != "[CÍVEL] PROCEDIMENTO COMUM CÍVEL (7)"
            or self.classification.jurisdiction != "Belo Horizonte"
            or self.classification.area != "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO"
            or self.classification.reference_process is not None
            or not self.documents
            or self.documents[0].doc_type != "Petição Inicial"
            or any(doc.editor or doc.doc_type != "Documento de Comprovação" for doc in self.documents[1:])
            or self.documents[0].editor
        ):
            raise InputError("TJMG: confira a classificação de Belo Horizonte e os tipos de PDF no guia de iniciais.")

    @property
    def phases(self) -> tuple[str, ...]:
        skipped = {"characteristics"} if self.characteristics is None else set()
        if self.documents is None:
            skipped.add("documents")
        return tuple(phase for phase in PHASES if phase not in skipped)

    def fingerprint(self, phase: str) -> str:
        """A digest of the slice of the plan ``phase`` works from."""
        slices: dict[str, Callable[[], Any]] = {
            "create_draft": lambda: self.classification.model_dump(mode="json", exclude_none=True),
            "subjects": lambda: [
                self.classification.model_dump(mode="json", exclude_none=True),
                [s.model_dump() for s in self.subjects],
            ],
            "parties": lambda: [
                repr(self.author),
                [repr(item) for item in self.attorneys],
                [repr(b) for b in self.bodies],
                *([repr(item) for item in self.people] if self.people else []),
            ],
            "characteristics": lambda: repr(self.characteristics),
            "documents": lambda: [
                [item.role, item.doc_type, item.description, item.volume, *item.identity]
                + ([item.confidential] if item.confidential is not None else [])
                for item in self.documents or ()
            ],
            "verify": lambda: [self.seal, [self.fingerprint(name) for name in self.phases if name != "verify"]],
        }
        content = json.dumps([FINGERPRINT_VERSION, phase, slices[phase]()], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(content.encode()).hexdigest()[:32]


# The roles the adapter prepares and verifies; any other is refused before the draft exists.
AUTHOR_ROLES = frozenset({"autor", "autora", "requerente"})
PASSIVE_ROLES = frozenset({"reu", "re"})


def normalized_role(value: str) -> str:
    plain = "".join(char for char in unicodedata.normalize("NFD", value) if unicodedata.category(char) != "Mn")
    return " ".join(plain.casefold().split())


def digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def cep_text(value: str) -> str:
    raw = digits(value)
    if len(raw) != 8:
        raise InputError("O CEP do endereço precisa de 8 dígitos.")
    return f"{raw[:5]}-{raw[5:]}"


def claim_text(cents: int) -> str:
    """1234567 -> "12.345,67", the format of PJe's claim value field."""
    reais, centavos = divmod(cents, 100)
    return f"{reais:,}".replace(",", ".") + f",{centavos:02d}"


def _cpf(value: str) -> str:
    found = digits(value)
    if len(found) != 11:
        raise InputError("O CPF precisa de 11 dígitos.")
    return found


def _profile(portal_key: str, profile: PjeFilingProfile | None) -> PjeFilingProfile:
    """The spec portal's profile: ``profile`` when the caller holds one (an adapter, for its own portal), else the
    registered one of a wired JSF PJe portal; anything else is refused before login."""
    if profile is not None:
        if profile.portal != portal_key:
            raise InputError("O protocolo é de outro portal.")
        return profile
    from jurisync.connectors.pje.filing.transport import has_draft_flow  # transport imports this module's users

    try:
        portal = portals.pje(portal_key)
    except (KeyError, ValueError):
        raise NotSupported("O rascunho só é preparado em portais do PJe.") from None
    if not has_draft_flow(portal):
        raise NotSupported("Este portal do PJe não tem o fluxo de rascunho do Jurisync.")
    return profile_for(portal_key)


def plan_from_legacy_snapshot(spec: LegacyFilingSnapshot, *, profile: PjeFilingProfile | None = None) -> DraftPlan:
    """Mantém a distribuição e os fingerprints de um job persistido antes da troca de formato."""
    data = thaw_json(spec.data)
    profile = _profile(spec.portal, profile)
    try:
        routing = Routing.model_validate(data["routing"], strict=False)
    except ValidationError:
        raise InputError("O bloco de distribuição salvo do PJe é inválido.") from None
    if routing.classification.reference_process is not None and profile.reference_control is None:
        raise InputError("processo.processo_referencia: este portal não atende o campo.")
    active = [party for party in data["parties"] if party["pole"] == "active"]
    if len(active) != 1 or active[0]["person_type"] != "PF":
        raise NotSupported("O rascunho do PJe aceita um único autor pessoa física por enquanto.")
    first = active[0]
    if normalized_role(first["role"]) not in AUTHOR_ROLES | profile.additional_active_roles:
        raise NotSupported("O papel da parte ativa não é atendido pelo perfil de rascunho do PJe.")
    address = first["address"]
    author = Author(
        name=first["name"],
        tax_id=_cpf(first["tax_id"]),
        address=Address(cep_text(address["cep"]), address["numero"].strip(), address["complemento"])
        if address is not None
        else None,
        role=first["role"].strip().upper(),
    )
    attorneys = tuple(
        Attorney(rep["name"], _cpf(rep["cpf"]), digits(rep["oab_number"]), rep["oab_state"].strip().upper())
        for rep in first["representatives"]
    )
    bodies = []
    for party in data["parties"]:
        if party["pole"] == "active":
            continue
        cnpj = digits(party["tax_id"])
        if party["person_type"] != "public_body" or len(cnpj) != 14:
            raise NotSupported("O rascunho do PJe só associa órgãos públicos aos outros polos por enquanto.")
        if party["representatives"] or party["address"] is not None:
            raise NotSupported("O rascunho do PJe ainda não associa representantes nem endereço de órgão público.")
        passive = party["pole"] == "passive"
        role = party["role"]
        if passive and normalized_role(role) not in PASSIVE_ROLES | profile.additional_passive_roles:
            raise NotSupported("O papel do órgão público não é atendido pelo perfil de rascunho do PJe.")
        search = routing.public_body_search.get(cnpj)
        if search is None:
            raise InputError("O snapshot salvo precisa ter o texto de busca de cada órgão público.")
        bodies.append(
            PublicBody(party["name"], cnpj, search, None, role.strip().upper())
            if passive
            else PublicBody(party["name"], cnpj, search, role)
        )
    attrs = data["attributes"]
    if attrs["claim_value_cents"] is None:
        raise InputError("O valor da causa é obrigatório no rascunho do PJe.")
    characteristics = Characteristics(
        claim_text(attrs["claim_value_cents"]),
        attrs["legal_aid"],
        attrs["injunction"],
        tuple(dict.fromkeys(attrs["priorities"])),
        (("processo.segredo_justica", True),) if attrs["secrecy_level"] else (),
    )
    documents = []
    for item in sorted(data["documents"], key=lambda doc: doc["role"] != "main"):
        artifact = ArtifactRef.model_validate(item["artifact"])
        if artifact.size_bytes > profile.max_document_bytes:
            raise InputError(f"Cada PDF do PJe pode ter até {profile.size_text}.")
        documents.append(
            DocumentSpec(item["role"], item["doc_type"], item["description"], item["volume"] or "", artifact)
        )
    return DraftPlan(
        portal=spec.portal,
        classification=routing.classification,
        subjects=routing.subjects,
        author=author,
        attorneys=attorneys,
        bodies=tuple(bodies),
        characteristics=characteristics,
        documents=tuple(documents),
        tenant=spec.tenant,
        seal=spec.draft_hash,
    )
