"""Valida o pedido Eproc antes de abrir uma sessão do tribunal."""

import re
from dataclasses import dataclass

from jurisync.connectors.eproc.filing.catalog import catalog_of
from jurisync.connectors.eproc.filing.profile import URBAN_RETIREMENT, FilingProfile
from jurisync.core.errors import InputError, NotSupported
from jurisync.core.filing import ArtifactRef, FilingRequestSnapshot
from jurisync.core.filing.models import StoredFilingInput, thaw_json
from jurisync.core.filing.request import MONEY, check_request, folded, parse_request


@dataclass(frozen=True)
class Document:
    ref: ArtifactRef
    kind: str
    secrecy: str
    description: str


@dataclass(frozen=True)
class DraftPlan:
    tenant: str
    fingerprint: str
    classification: dict[str, str]
    amount: str
    subject: str
    subject_name: str
    author_name: str
    author_cpf: str
    defendant_name: str
    documents: tuple[Document, ...]


def plan_for(spec: StoredFilingInput, profile: FilingProfile) -> DraftPlan:
    if not isinstance(spec, FilingRequestSnapshot) or spec.portal != profile.portal:
        raise NotSupported("O Eproc exige um pedido inicial do catálogo deste portal.")
    pedido = parse_request(thaw_json(spec.request))
    if check_request(catalog_of(spec.portal), pedido):
        raise InputError("Confira os campos preenchíveis e seus valores no guia de iniciais do Eproc.")
    routing = pedido.processo
    classification: dict[str, str] = {}
    for key, _ in profile.classification:
        value = routing.get(key)
        if not isinstance(value, str):
            raise InputError("Informe as opções de autuação do Eproc.")
        classification[key] = value
    amount = routing.get("valor_causa")
    subjects = routing.get("assuntos")
    subject = subjects[0] if isinstance(subjects, list) and len(subjects) == 1 else None
    if (
        set(routing) != {*classification, "valor_causa", "assuntos"}
        or not isinstance(amount, str)
        or not MONEY.fullmatch(amount.strip())
        or not isinstance(subject, dict)
        or set(subject) != {"codigo", "nome", "busca"}
        or not all(isinstance(value, str) and value.strip() for value in subject.values())
        or not re.fullmatch(r"[0-9]{2,10}", subject["codigo"])
    ):
        raise InputError("Informe o valor da causa e um código de assunto principal.")
    whole, cents = amount.strip().split(",")
    canonical_amount = f"{int(whole.replace('.', '')):,}".replace(",", ".") + f",{cents}"
    parties = {party.polo: party for party in pedido.partes}
    if len(pedido.partes) != 2 or set(parties) != {"ativo", "passivo"}:
        raise InputError("Informe um autor e um réu, ambos principais.")
    if any(party.endereco or party.representantes for party in parties.values()):
        raise InputError("O preparo de iniciais do Eproc requer partes já cadastradas e sem complementos de cadastro.")
    author, defendant = (parties[pole].fields() for pole in ("ativo", "passivo"))
    name, cpf = author.get("nome"), author.get("cpf")
    body = defendant.get("nome")
    if (
        not isinstance(name, str)
        or not isinstance(cpf, str)
        or not isinstance(body, str)
        or folded(str(author.get("tipo_pessoa"))) != "pessoa fisica"
        or folded(str(defendant.get("tipo_pessoa"))) != "entidade"
        or author.get("principal") is not True
        or defendant.get("principal") is not True
        or set(author) != {"nome", "cpf", "tipo_pessoa", "principal"}
        or set(defendant) != {"nome", "tipo_pessoa", "principal"}
    ):
        raise InputError("Informe CPF e nome do autor pessoa física e o nome exato da entidade ré cadastrada.")
    if profile.portal == "tjsc-1g" and (
        (subject["codigo"], folded(subject["nome"]))
        not in {(code, folded(label)) for code, label in profile.subject_options}
        or folded(body) != "estado de santa catarina"
    ):
        raise InputError("No TJSC, use o assunto validado e a entidade Estado de Santa Catarina.")
    federal = profile.federal_request(subject["codigo"])
    if federal:
        expected = {
            "jurisdicao": profile.federal_location,
            "classe": profile.federal_class,
            "competencia": "Previdenciário",
            "sigilo": "Sem Sigilo (Nível 0)",
        }
        if "rito" in classification:
            expected.update(rito="JUIZADO ESPECIAL FEDERAL", competencia="Previdenciária")
        if (
            any(folded(classification[key]) != folded(value) for key, value in expected.items())
            or subject["codigo"] != URBAN_RETIREMENT[0]
            or folded(subject["nome"]) != folded(URBAN_RETIREMENT[1])
            or folded(body) != folded(profile.federal_entity)
        ):
            raise InputError("Confira a autuação previdenciária validada no guia deste Eproc e a entidade INSS.")
    docs = []
    types = {folded(label): label for label, _ in profile.document_types}
    ordered = sorted(pedido.documentos, key=lambda doc: not doc.principal)
    for doc, ref in zip(ordered, spec.ordered_refs, strict=True):
        fields = doc.fields()
        kind, secrecy, description = fields.get("tipo"), fields.get("sigilo"), fields.get("descricao", "")
        kind = types.get(folded(kind)) if isinstance(kind, str) else None
        if (
            ref is None
            or kind is None
            or not isinstance(secrecy, str)
            or (federal and folded(secrecy) != folded("Sem Sigilo (Nível 0)"))
            or not isinstance(description, str)
            or set(fields) - {"tipo", "sigilo", "descricao"}
            or (kind == "PETIÇÃO INICIAL") != doc.principal
            or (kind == "OUTROS" and not description.strip())
            or (kind != "OUTROS" and profile.portal != "tjsc-1g" and bool(description.strip()))
        ):
            raise InputError("Informe tipo e sigilo de cada PDF, a descrição de Outros e a petição inicial principal.")
        docs.append(Document(ref, kind, secrecy, description))
    return DraftPlan(
        spec.tenant,
        spec.draft_hash,
        classification,
        canonical_amount,
        subject["codigo"],
        subject["nome"],
        name,
        re.sub(r"\D", "", cpf),
        body,
        tuple(docs),
    )
