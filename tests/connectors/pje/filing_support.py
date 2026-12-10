"""Shared pieces of the PJe filing tests: invented parties, PDFs, specs, the fake portal and the runner.

Every person, CPF, CNPJ, file and draft here is invented.
"""

import io
from contextlib import nullcontext

from pypdf import PdfReader, PdfWriter

from jurisync import portals
from jurisync.connectors.pje.filing import PjeFilingAdapter, StoredArtifacts
from jurisync.core.filing import ArtifactRef, FilingRequestSnapshot, FilingRunner
from jurisync.core.filing.models import LegacyFilingSnapshot, thaw_json
from tests.connectors.pje.pje_draft_fake import FakePortal, Person

TRF5 = portals.pje("trf5-1g")
TENANT = "office-test"
AUTHOR = "Fulana Fictícia de Teste"
AUTHOR_CPF = "12345678909"
HOMONYM_CPF = "98765432100"
LAWYER = "Beltrano Inventado Advogado"
LAWYER_CPF = "11122233344"
INSS = ("INSTITUTO FICTÍCIO DE SEGURO", "11444777000100")
CEAB = ("CENTRAL FICTÍCIA DE BENEFÍCIOS", "22333444000100")
MP = ("MINISTÉRIO PÚBLICO IMAGINÁRIO", "33444555000100")
FILE_NAMES = ("Petição inicial de Fulana.pdf", "Laudo Médico Fulana.pdf", "Procuração Fulana.pdf")
SECRETS = (AUTHOR, "Fulana", AUTHOR_CPF, "123.456.789-09", LAWYER, LAWYER_CPF, "Laudo", "Procura", INSS[0], MP[0])


def pdf(label: str) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": label})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def pages_in_process(stream):
    stream.seek(0)
    return len(PdfReader(stream).pages)


def stored(store, name, content):
    artifact = store.put(TENANT, name, io.BytesIO(content))
    return ArtifactRef(artifact_id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size, pages=artifact.pages)


def make_spec(artifacts, *, portal="trf5-1g", names=FILE_NAMES, contents=None, priorities=("Juízo 100% Digital",)):
    contents = contents or [pdf(f"doc {index}") for index in range(len(names))]
    refs = tuple(stored(artifacts, name, content) for name, content in zip(names, contents, strict=True))
    return FilingRequestSnapshot(
        tenant=TENANT,
        user="lawyer-1",
        court=portal,
        artifacts=refs,
        request={
            "portal": portal,
            "processo": {
                "materia": "DIREITO PREVIDENCIÁRIO",
                "jurisdicao": "Cidade Fictícia",
                "classe": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
                "assuntos": [{"busca": "Benefício", "codigo": "11946", "nome": "Benefício Fictício"}],
                "valor_causa": "5.000,00",
                "justica_gratuita": True,
                "prioridades": list(priorities),
            },
            "partes": [
                {
                    "polo": "ativo",
                    "nome": AUTHOR,
                    "cpf": AUTHOR_CPF,
                    "endereco": {"cep": "50000-000", "numero": "10"},
                    "representantes": [{"nome": LAWYER, "cpf": LAWYER_CPF, "oab_numero": "12345", "oab_uf": "PE"}],
                },
                {
                    "polo": "passivo",
                    "nome": INSS[0],
                    "cnpj": INSS[1],
                    "orgao_publico": True,
                    "orgao_publico_nome": "instituto",
                },
                {
                    "polo": "outros",
                    "papel": "FISCAL DA LEI",
                    "nome": MP[0],
                    "cnpj": MP[1],
                    "orgao_publico": True,
                    "orgao_publico_nome": "ministério",
                },
            ],
            "documentos": [
                {
                    "arquivo": names[0],
                    "principal": True,
                    "tipo": "Petição inicial",
                    "descricao": "Petição inicial",
                },
                *(
                    {
                        "arquivo": name,
                        "tipo": "Documento Comprobatório" if index == 1 else "Procuração",
                        "descricao": name.rsplit(".", 1)[0],
                        **({"numero": "1/1"} if index == 1 else {}),
                    }
                    for index, name in enumerate(names[1:], 1)
                ),
            ],
        },
    )


def legacy_snapshot(spec):
    """Conteúdo que o escritor v1 gravava no SQLite para este perfil fictício."""
    data = thaw_json(spec.request)
    process = data["processo"]
    active, passive, other = data["partes"]
    bodies = [
        {
            "pole": pole,
            "role": role,
            "name": party["nome"],
            "tax_id": party["cnpj"],
            "person_type": "public_body",
            "address": None,
            "representatives": [],
        }
        for party, pole, role in ((passive, "passive", "RÉU"), (other, "other", "FISCAL DA LEI"))
    ]
    docs = [
        {
            "role": "main" if doc.get("principal") else "supporting",
            "description": doc["descricao"],
            "doc_type": doc["tipo"],
            "volume": doc.get("numero"),
            "artifact": ref.model_dump(mode="json"),
        }
        for doc, ref in zip(data["documentos"], spec.artifacts, strict=True)
    ]
    return LegacyFilingSnapshot(
        data={
            "tenant": spec.tenant,
            "user": spec.user,
            "portal": spec.portal,
            "court": spec.court,
            "parties": [
                {
                    "pole": "active",
                    "role": "AUTOR",
                    "person_type": "PF",
                    "name": active["nome"],
                    "tax_id": "123.456.789-09",
                    "address": {**active["endereco"], "complemento": None},
                    "representatives": [{"name": LAWYER, "cpf": LAWYER_CPF, "oab_number": "12345", "oab_state": "PE"}],
                },
                *bodies,
            ],
            "attributes": {
                "claim_value_cents": 500000,
                "legal_aid": True,
                "injunction": False,
                "priorities": process["prioridades"],
                "secrecy_level": 0,
            },
            "documents": docs,
            "routing": {
                "classification": {
                    "area": process["materia"],
                    "jurisdiction": process["jurisdicao"],
                    "judicialClass": process["classe"],
                },
                "subjects": [
                    {"search": item["busca"], "code": item["codigo"], "name": item["nome"]}
                    for item in process["assuntos"]
                ],
                "publicBodySearch": {party["cnpj"]: party["orgao_publico_nome"] for party in (passive, other)},
            },
        }
    )


def make_server(portal=TRF5):
    server = FakePortal(portal)
    server.people[AUTHOR_CPF] = Person(AUTHOR, AUTHOR_CPF)
    server.lawyers[LAWYER_CPF] = (LAWYER, "OAB PE12345")
    server.bodies = [INSS, CEAB, MP]
    server.subjects = {
        "11946": "DIREITO PREVIDENCIÁRIO | Benefício Fictício (11946)",
        "6101": "DIREITO PREVIDENCIÁRIO | Benefício Inventado (6101)",
    }
    server.ceps = {"50000-000"}
    return server


def adapter_for(server, artifacts, portal=TRF5, *, fresh=True, profile=None):
    """The adapter on the fake; ``fresh`` gives it an opener of brand-new sessions (no draft selected). ``profile``
    is the portal's filing profile when it has no registered one (a portal of the tests only)."""
    return PjeFilingAdapter(
        portal,
        lambda _: nullcontext(server.session()),
        StoredArtifacts(artifacts),
        sleep=lambda seconds: None,
        fresh_sessions=(lambda _: nullcontext(server.session())) if fresh else None,
        profile=profile,
    )


def runner_for(store, adapter, key="trf5-1g"):
    return FilingRunner(store, {key: adapter}, owner="runner:test", lease_seconds=30, heartbeat_seconds=0.05)


def run_to_end(runner, spec, key="k1"):
    snapshot = runner.enqueue(spec, idempotency_key=key)
    assert runner.wait(snapshot.job_id, 30)
    return runner.status(spec.tenant, snapshot.job_id, event_limit=100)


def resume(runner, spec, job_id):
    runner.start_or_resume(spec.tenant, job_id)
    assert runner.wait(job_id, 30)
    return runner.status(spec.tenant, job_id, event_limit=100)


# -- helpers for the scenarios -------------------------------------------------------------------------------------


class Context:
    """A PreparationContext in memory, for calling the adapter without the runner."""

    def __init__(self, remote=None, done=None):
        self.remote, self.done, self.events, self.items = remote, dict(done or {}), [], {}

    job_id = "job-test"

    @property
    def remote_draft_id(self):
        return self.remote

    def completed(self, phase):
        return self.done.get(phase)

    def reserve_remote_creation(self):
        self.events.append(("reserve",))

    def bind_remote_draft(self, remote):
        self.remote = remote
        self.events.append(("bind", remote))

    def record_phase_done(self, phase, fingerprint):
        self.done[phase] = fingerprint

    def emit_event(self, phase, code, **details):
        self.events.append((phase, code, details.get("item_ref"), details.get("status", "ok")))

    def update_items(self, kind, **counts):
        self.items[kind] = counts

    def heartbeat(self):
        pass


def assert_no_personal_data(caplog, *texts):
    """Nothing a test used as a name, CPF, file name or draft link reaches the logs or the status."""
    blob = caplog.text + "".join(str(text) for text in texts)
    for secret in SECRETS:
        assert secret not in blob, secret
    assert "idProcesso" not in blob and "update.seam" not in blob
    assert "900" not in caplog.text  # the draft's number is in the status, never in the log


def bound_transport(server, artifacts, draft_id):
    adapter = adapter_for(server, artifacts)
    context = adapter.transport()
    transport = context.__enter__()
    transport.bind(draft_id)
    return adapter, transport


def ready_draft(server, artifacts, store, spec=None):
    spec = spec or make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert status.state == "ready", status.issue
    runner.shutdown()
    return spec, status.remote_draft_id


def draft_link(transport, draft):
    """The portal's own link to a fake draft (with its token), as Incluir and Não Protocolados give it."""
    return f"{transport.update_url}?idProcesso={draft.id}&id={draft.id}&ca={draft.token}"
