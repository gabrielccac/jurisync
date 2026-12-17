"""An offline PJe-JT (KZ) REST API for the draft flow: the endpoints ``kz_filing`` calls, with state in memory.

Every person, CPF, CNPJ, document and draft here is invented (CPF 123.456.789-09 is the fictitious one; the CNPJ has
wrong check digits on purpose).
"""

import base64
import json
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

AUTHOR = {"id": 501, "nome": "Fulana Fictícia de Teste", "cpf": "12345678909"}
DEFENDANT = {"id": 601, "nome": "EMPRESA FICTÍCIA LTDA", "cnpj": "11222333000100"}
LAWYER_ID = 777
AUTHORITY = {"id": 707, "nome": "Autoridade Fictícia", "judicial": True}
LAWYER = {
    "id": LAWYER_ID,
    "nome": "Advogada Fictícia",
    "cpf": "11144477735",
    "numeroOab": "12345",
    "ufOab": {"sigla": "BA"},
}
PRIORITIES = [{"id": 10, "codigo": "P01", "descricao": "Idoso", "ativo": True, "tipoPessoaPermitido": "F"}]
ADDRESS = {"id": 12, "nroCep": "40020-000", "numero": "1", "complemento": "Sala inventada"}
JURISDICTIONS = [{"id": 43, "descricao": "Salvador"}, {"id": 44, "descricao": "Alagoinhas"}]
CLASSES = [
    {"id": 535, "codigo": "985", "sigla": "ATOrd", "descricao": "Ação Trabalhista - Rito Ordinário"},
    {"id": 608, "codigo": "1125", "sigla": "ATSum", "descricao": "Ação Trabalhista - Rito Sumaríssimo"},
]
SUBJECTS = [
    {"id": 6033, "codigo": "14010", "descricao": "Indenização por Dano Moral", "podeAdicionarAoProcesso": True},
    {"id": 5899, "codigo": "13875", "descricao": "Adicional de Insalubridade", "podeAdicionarAoProcesso": True},
]
# The activities come in groups; the screen only lets the user pick a row that groups no other.
ACTIVITIES = [
    {"id": 8, "nome": "Grupo Fictício"},
    {"id": 9, "nome": "Atividade Fictícia", "pai": {"id": 8, "nome": "Grupo Fictício"}, "filhos": []},
    {"id": 12, "nome": "Outro Grupo"},
    {"id": 13, "nome": "Repetida", "pai": {"id": 8, "nome": "Grupo Fictício"}},
    {"id": 14, "nome": "Repetida", "pai": {"id": 12, "nome": "Outro Grupo"}},
]
DRAFT_ID = 9100


def _token(user: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"id": user, "instancia": 1}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


class Response:
    def __init__(self, status: int, body: Any = None, text: str | None = None) -> None:
        self.status_code = status
        self._body = body
        self.text = text if text is not None else ("" if body is None else json.dumps(body))

    def json(self) -> Any:
        if self._body is None:
            return json.loads(self.text)
        return self._body


@dataclass
class FakeKz:
    """State of the portal; ``session()`` gives a client of it."""

    author_registered: bool = True
    auto_lawyer: bool = False  # PJe adds the logged-in lawyer by itself when the reclamante is included
    draft_requires_document_cleanup: bool = False
    drops_labor_tab: bool = False  # the PUT answers 200 and the next read comes without processoJT
    fail: dict[str, int] = field(default_factory=dict)  # "METHOD path-regex" -> status, once
    drafts: dict[int, dict] = field(default_factory=dict)
    calls: list[tuple[str, str, Any, dict]] = field(default_factory=list)
    next_id: int = DRAFT_ID
    xsrf: str = "xsrf-fake-1"
    people: dict[int, dict] = field(default_factory=lambda: {AUTHOR["id"]: deepcopy(AUTHOR)})
    companies: dict[int, dict] = field(default_factory=lambda: {DEFENDANT["id"]: deepcopy(DEFENDANT)})
    lawyers: dict[int, dict] = field(default_factory=lambda: {LAWYER_ID: deepcopy(LAWYER)})
    address_book: dict[int, list[dict]] = field(default_factory=dict)
    registrations: dict[tuple[int, str], list[dict]] = field(default_factory=dict)
    user: int = LAWYER_ID
    disabilities: dict[int, list[str]] = field(default_factory=dict)
    priorities: list[dict] = field(default_factory=lambda: deepcopy(PRIORITIES))

    def session(self) -> "FakeSession":
        return FakeSession(self)

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _, _ in self.calls if method != "GET"]

    # -- dispatch ------------------------------------------------------------------------------------------------

    def handle(self, method: str, url: str, params: dict | None, data: str | None, headers: dict) -> Response:
        path = urlsplit(url).path
        body = json.loads(data) if data else None
        self.calls.append((method, path, body, dict(headers)))
        for pattern, status in list(self.fail.items()):
            wanted, regex = pattern.split(" ", 1)
            if wanted == method and re.search(regex, path):
                del self.fail[pattern]
                return Response(status, {"codigoErro": "ERR", "mensagem": "falha simulada"})
        if path == "/pje-seguranca/api/token/refresh":
            self.xsrf = self.xsrf + "r"
            return Response(200, {"access_token": _token(self.user)})
        if method != "GET" and headers.get("X-XSRF-TOKEN") != self.xsrf:
            return Response(403, {"codigoErro": "XSRF", "mensagem": "token inválido"})
        api = path.removeprefix("/pje-comum-api/api")
        return self.route(method, api, params or {}, body)

    def route(self, method: str, path: str, params: dict, body: Any) -> Response:
        if method == "GET":
            return self.get(path, params)
        if method == "POST" and path == "/processos/dadosiniciaisautuacao/":
            draft = self.next_id
            self.next_id += 1
            self.drafts[draft] = {
                "process": {
                    "id": draft,
                    "jurisdicao": body["jurisdicao"],
                    "classeJudicial": body["classeJudicial"],
                    "valorDaCausa": None,
                    "justicaGratuita": False,
                    "tutelaOuLiminar": False,
                    "segredoDeJustica": False,
                    "juizoDigital": body["juizoDigital"],
                    "numeroProcessoReferencia": body.get("numeroProcessoReferencia"),
                    **({"mandadoSeguranca": body["mandadoSeguranca"]} if "mandadoSeguranca" in body else {}),
                    # TRT5's read of a new draft leaves processoJT out (live run, 12/2026); the app sends it on every PUT.
                },
                "subjects": [],
                "priorities": [],
                "parties": {"ATIVO": [], "PASSIVO": []},
                "main": None,
                "html": None,
                "documents": [],
            }
            return Response(200, text=f"Processo incluído com sucesso: {draft}")
        match = re.fullmatch(r"/processos/id/(\d+)/(.*)", path)
        if method == "POST" and match:
            draft = self.drafts[int(match.group(1))]
            return self.post(draft, match.group(2), body)
        match = re.fullmatch(r"/processos/(\d+)", path)
        if method == "PUT" and match and params.get("alteracaoParcial") == "true":
            draft = self.drafts[int(match.group(1))]
            assert body["id"] == int(match.group(1))
            if (body.get("processoJT") or {}).get("idProcesso") != body["id"]:
                return Response(500, {"codigoErro": "ARQ-516", "mensagem": "Erro de permissão ao acessar o recurso."})
            draft["process"] = body
            return Response(200, body)
        if method == "POST" and path == "/pessoas/fisicas" and "cpf" in body:
            assert body == {"cpf": AUTHOR["cpf"], "consulente": {}}
            self.author_registered = True  # registered from the Receita Federal's data
            return Response(200, AUTHOR)
        if method == "POST" and path in {"/pessoas/fisicas", "/pessoas/juridicas"}:
            group = self.people if path.endswith("/fisicas") else self.companies
            person = 2400 + len(self.people) + len(self.companies)
            group[person] = {**body, "id": person}
            if doc := body.get("documentoIdentificacao"):
                self.registrations[(person, "documentosidentificacao")] = [{**doc, "id": 81}]
            return Response(200, group[person])
        match = re.fullmatch(r"/pessoas/fisicas/(\d+)", path)
        if method == "PUT" and match:
            self.people[int(match[1])] = {key: value for key, value in body.items() if key != "motivo"}
            return Response(200, self.people[int(match[1])])
        if method == "POST" and path == "/enderecos":
            rows = self.address_book.setdefault(body["idPessoa"], [{"id": 10}, deepcopy(ADDRESS)])
            rows.append({**body, "id": 100 + len(rows)})
            return Response(200, rows[-1])
        match = re.fullmatch(r"/enderecos/(\d+)", path)
        if method == "PUT" and match:
            rows = self.address_book.setdefault(body["idPessoa"], [{"id": 10}, deepcopy(ADDRESS)])
            current = next(row for row in rows if row["id"] == int(match[1]))
            current.update(body)
            return Response(200, current)
        match = re.fullmatch(r"/pessoas/fisicas/(\d+)/deficiencias/codigos", path)
        if method == "PUT" and match:
            self.disabilities[int(match[1])] = body
            return Response(200, {})
        match = re.fullmatch(r"/pessoas/(\d+)/(documentosidentificacao|nomesalternativos)/?", path)
        if method == "POST" and match:
            rows = self.registrations.setdefault((int(match[1]), match[2]), [])
            rows.append({**body, "id": 100 + len(rows)})
            return Response(200, rows[-1])
        if method == "PATCH" and path == "/processos/naoprotocolados/remover":
            assert isinstance(body, list)
            for draft in body:
                if self.draft_requires_document_cleanup and self.drafts.get(draft, {}).get("main"):
                    return Response(500, {"codigoErro": "ARQ-028", "mensagem": "O PJe recusou excluir a minuta."})
                self.drafts.pop(draft, None)
            return Response(200, text="")
        match = re.fullmatch(r"/processos/id/(\d+)/documentos", path)
        if method == "PATCH" and match:
            draft = self.drafts[int(match[1])]
            for doc in draft["documents"]:
                if doc["id"] in body:
                    doc["ativo"] = False
            return Response(200, {})
        match = re.fullmatch(r"/processos/id/(\d+)/documentos/id/(\d+)", path)
        if method == "DELETE" and match:
            draft = self.drafts[int(match[1])]
            assert draft["main"]["id"] == int(match[2])
            assert not any(doc["ativo"] for doc in draft["documents"])
            draft["main"] = None
            return Response(200, {})
        match = re.fullmatch(r"/processos/id/(\d+)/documentos/minuta/(\d+)", path)
        if method == "PUT" and match:
            draft = self.drafts[int(match[1])]
            assert body["id"] == int(match[2]) == draft["main"]["id"]
            draft["html"] = body
            return Response(200, body)
        return Response(404, {"codigoErro": "404", "mensagem": "API solicitada não existe"})

    def get(self, path: str, params: dict) -> Response:
        if path == "/escritoriosadvocacia/responsaveis/enderecos":
            return Response(200, [{"id": 1}])
        if path == "/dominio/competencias":
            assert params["conflitoCompetencia"] == "true" and int(params["idProcesso"]) in self.drafts
            return Response(200, [{"id": 1}])
        if path.endswith("/partes/possuientespublicos"):
            return Response(200, False)
        if path == "/dominio/jurisdicoes":
            return Response(200, JURISDICTIONS)
        if re.fullmatch(r"/dominio/classesjudiciais/jurisdicao/\d+", path):
            return Response(200, CLASSES)
        if path == "/dominio/classesjudiciais/mandadoseguranca":
            return Response(200, params["codigoClasseJudicial"] in {"119", "120"})
        if path == "/dominio/classesjudiciais/105/tipospartedospolos":
            return Response(
                200,
                {
                    "idTipoPartePoloAtivo": 35,
                    "idTipoPartePoloPassivo": 36,
                    "descricaoTipoPartePoloAtivo": "IMPETRANTE",
                    "descricaoTipoPartePoloPassivo": "IMPETRADO",
                },
            )
        if re.fullmatch(r"/dominio/classesjudiciais/\d+/tipospartedospolos", path):
            return Response(
                200,
                {
                    "idTipoPartePoloAtivo": 2,
                    "idTipoPartePoloPassivo": 3,
                    "descricaoTipoPartePoloAtivo": "RECLAMANTE",
                    "descricaoTipoPartePoloPassivo": "RECLAMADO",
                },
            )
        if path == "/dominio/tiposparte":
            assert params == {"apenasTerceiros": "true"}
            return Response(200, [{"id": 49, "descricao": "TERCEIRO FICTÍCIO"}])
        if path == "/dominio/assuntos":
            return Response(200, SUBJECTS)
        if path == "/dominio/prioridadesprocessuais/listar":
            assert params.get("ativo") == "true"
            return Response(200, self.priorities)
        if path == "/parametros/PARAMETRO_ID_TIPO_PETICAO_INICIAL":
            return Response(200, {"valorVariavel": "12", "ativo": True})
        if path == f"/pessoas/fisicas/cpf/{AUTHOR['cpf']}" and self.author_registered:
            return Response(200, self.people[AUTHOR["id"]])
        match = re.fullmatch(r"/pessoas/fisicas/(\d+)", path)
        if match and int(match[1]) in self.people:
            return Response(200, deepcopy(self.people[int(match[1])]))
        match = re.fullmatch(r"/pessoas/fisicas/(\d+)/deficiencias/codigos", path)
        if match:
            return Response(200, self.disabilities.get(int(match[1]), []))
        if path.startswith("/pessoas/fisicas/cpf/"):
            document = path.split("/")[-1]
            known = [*self.lawyers.values(), *(row for row in self.people.values() if row["id"] != AUTHOR["id"])]
            other = next((row for row in known if row.get("cpf") == document), None)
            if other:
                return Response(200, other)
            return Response(500, text="Pessoa física não encontrada")  # TRT5's answer to an unregistered CPF
        if path == "/pessoas/fisicas/pais/1/passaporte/INV000":
            return Response(200, self.people[AUTHOR["id"]])
        if path == "/pessoas/nomes":
            return Response(
                200, [p for p in (*self.people.values(), *self.companies.values()) if p["nome"] == params["nome"]]
            )
        if path == "/pessoas/autoridades":
            return Response(200, [AUTHORITY] if params["nome"] == AUTHORITY["nome"] else [])
        if path == f"/pessoas/autoridades/{AUTHORITY['id']}":
            return Response(200, AUTHORITY)
        match = re.fullmatch(r"/pessoas/juridicas/(\d+)", path)
        if match and int(match[1]) in self.companies:
            return Response(200, deepcopy(self.companies[int(match[1])]))
        if path == "/pessoas/juridicas" and "situacao" in params:
            return Response(404, {"codigoErro": "ARQ-013", "mensagem": "API solicitada não existe"})
        if path == "/pessoas/juridicas":
            if "esfera" in params:
                assert params["esfera"] == "F" and params["tipoEntidade"] == "A"
            wanted = params.get("cnpj")
            return Response(200, [row for row in self.companies.values() if wanted and row.get("cnpj") == wanted])
        match = re.fullmatch(r"/pessoas/fisicas/advogados/(\d+)", path)
        if match and int(match[1]) in self.lawyers:
            return Response(200, self.lawyers[int(match[1])])
        match = re.fullmatch(r"/pessoas/(\d+)/enderecos", path)
        if match:
            return Response(200, deepcopy(self.address_book.get(int(match[1]), [{"id": 10}, ADDRESS])))
        match = re.fullmatch(r"/pessoas/(\d+)/(documentosidentificacao|nomesalternativos)", path)
        if match:
            return Response(200, deepcopy(self.registrations.get((int(match[1]), match[2]), [])))
        domains = {
            "/paises": [{"id": 1, "descricao": "Brasil"}],
            "/estados": [{"id": 29, "sigla": "BA"}],
            "/estados/29/municipios": [{"id": 37, "nome": "Município Fictício"}],
            "/estadoscivis": [{"id": 1, "descricao": "Solteiro"}],
            "/dominio/atividadeseconomicas": ACTIVITIES,
            "/tiposdocumentosidentificacao": [{"codTipo": "RG", "tipoDocumento": "Registro Geral"}],
        }
        if path in domains:
            return Response(200, domains[path])
        if path == "/processos/naoprotocolados":
            wanted = int(params.get("idProcesso", 0))
            rows = [{"id": wanted}] if wanted in self.drafts else []
            return Response(200, {"pagina": 1, "totalRegistros": len(rows), "resultado": rows})
        match = re.fullmatch(r"/processos/id/(\d+)(/.*)?", path)
        if match and int(match.group(1)) in self.drafts:
            draft = self.drafts[int(match.group(1))]
            rest = match.group(2) or ""
            if rest == "":
                process = json.loads(json.dumps(draft["process"]))
                if self.drops_labor_tab:
                    process.pop("processoJT", None)
                return Response(200, process)
            if rest == "/partes":
                return Response(200, draft["parties"])
            if rest == "/assuntos":
                return Response(200, draft["subjects"])
            if rest == "/prioridades":
                return Response(200, draft["priorities"])
            address = re.fullmatch(r"/partes/(\d+)/enderecos", rest)
            if address:
                party = next(row for rows in draft["parties"].values() for row in rows if row["id"] == int(address[1]))
                return Response(200, party["idEndereco"])
            if rest == "/documentos":
                return Response(200, {"resultado": draft["documents"]})
            if rest == "/documentos/minuta/U/metadados":
                return Response(200, draft["main"]) if draft["main"] else Response(204, text="")
            if rest == "/documentos/minuta/7001":
                return Response(200, draft["html"]) if draft["html"] else Response(404, text="")
            if rest == "/documentos/minuta/U/parametros":
                return Response(
                    200,
                    {
                        "estruturasDocumento": [{"id": 82, "titulo": "Anexar Documentos"}],
                        "tiposDocumentoProcessoRecurso": [
                            {
                                "id": 4900,
                                "tipo": {"id": 52, "nomeTipoProcessoDocumento": "Procuração"},
                                "documentoAnexo": True,
                            },
                            {
                                "id": 4901,
                                "tipo": {"id": 7, "nomeTipoProcessoDocumento": "Sentença"},
                                "documentoAnexo": False,
                            },
                        ],
                    },
                )
        if match:
            return Response(404, {"codigoErro": "404", "mensagem": "processo não encontrado"})
        return Response(404, {"codigoErro": "404", "mensagem": "API solicitada não existe"})

    def post(self, draft: dict, rest: str, body: Any) -> Response:
        if rest == "assuntos/":
            subject = body["assunto"]
            draft["subjects"].append(
                {"id": len(draft["subjects"]) + 1, "assunto": subject, "principal": body["principal"]}
            )
            return Response(200, {})
        if rest == "partes/":
            pole = {"A": "ATIVO", "P": "PASSIVO", "T": "OUTROS"}[body["polo"]]
            rows = draft["parties"].setdefault(pole, [])
            authority = body["idPessoa"] == AUTHORITY["id"]
            if authority:
                assert "autoridade" not in body and "idEndereco" not in body
            person = AUTHORITY if authority else (self.people | self.companies)[body["idPessoa"]]
            row = {
                "id": 9000 + sum(map(len, draft["parties"].values())),
                "polo": body["polo"],
                "idPessoa": body["idPessoa"],
                "idTipoParte": body["idTipoParte"],
                "idEndereco": body.get("idEndereco"),
                "enderecoDesconhecido": body.get("enderecoDesconhecido"),
                "autoridade": authority,
                "nome": person["nome"],
                "documento": person.get("cpf") or person.get("cnpj"),
                "status": "A",
                "representantes": [],
            }
            if pole == "ATIVO" and self.auto_lawyer:
                row["representantes"] = [self.lawyer(LAWYER_ID)]
            rows.append(row)
            return Response(200, {})
        if rest == "partes/porParteAdvogados":
            for rows in draft["parties"].values():
                for row in rows:
                    if row["id"] in body["idParteProcessuals"]:
                        row["representantes"] += [self.lawyer(item) for item in body["idAdvogados"]]
            return Response(200, {})
        if rest == "prioridades/":
            assert body["idPessoa"] in (AUTHOR["id"], DEFENDANT["id"])
            assert body["prioridadeProcessual"]["id"] in {row["id"] for row in self.priorities}
            draft["priorities"].append(body)
            return Response(200, body)
        if rest == "documentos/minuta/U/metadados":
            assert body["persistirPDF"] is (body["tipoArquivo"] == "PDF")
            if "idTipo" not in body or not isinstance(body.get("tipo"), str) or not body.get("estruturaDocumento"):
                return Response(400, {"codigoErro": "PJE-011", "mensagem": "Tipo de documento não suportado."})
            content = base64.b64decode(body.get("conteudoBase64", ""))
            draft["main"] = {
                "id": 7001,
                "idTipoDocumento": body["idTipo"],
                "titulo": body["titulo"],
                "tamanho": len(content),
                "assinado": False,
                "sigiloso": body.get("sigiloso", False),
                "tipoArquivo": body["tipoArquivo"],
                "version": 1,
            }
            return Response(200, draft["main"])
        if rest == "documentos/minuta/U/template":
            return Response(200, {"topicos": [{"conteudo": "", "ordem": 1}]})
        if rest == "documentos/":
            if body.get("idTipo") != body["idTipoDocumento"] or not isinstance(body.get("tipo"), str):
                return Response(400, {"codigoErro": "PJE-011", "mensagem": "Tipo de documento não suportado."})
            content = base64.b64decode(body["conteudoBase64"])
            row = {
                "id": 7100 + len(draft["documents"]),
                "idDocumentoPrincipal": body["idDocumentoPrincipal"],
                "idTipoDocumento": body["idTipoDocumento"],
                "titulo": body["titulo"],
                "tamanho": len(content),
                "ativo": True,
                "assinado": False,
                "sigiloso": body.get("sigiloso", False),
            }
            draft["documents"].append(row)
            return Response(200, row)
        return Response(404, {"codigoErro": "404", "mensagem": "API solicitada não existe"})

    def lawyer(self, person: int) -> dict:
        row = self.lawyers.get(person) or LAWYER
        return {
            "idPessoa": person,
            "status": "A",
            "tipo": "ADVOGADO",
            "cpf": row["cpf"],
            "nome": row["nome"],
            "emails": ["advogado@example.test"],
            "dddCelular": "00",
            "numeroCelular": "000000000",
        }


class FakeCookies(dict):
    pass


class FakeSession:
    def __init__(self, portal: FakeKz) -> None:
        self.portal = portal
        self.closed = False

    @property
    def cookies(self) -> FakeCookies:
        return FakeCookies({"Xsrf-Token": self.portal.xsrf, "access_token": "a"})

    def _call(self, method: str, url: str, **options: Any) -> Response:
        assert options.get("allow_redirects") is False
        return self.portal.handle(method, url, options.get("params"), options.get("data"), options.get("headers") or {})

    def get(self, url: str, **options: Any) -> Response:
        return self._call("GET", url, **options)

    def post(self, url: str, **options: Any) -> Response:
        return self._call("POST", url, **options)

    def put(self, url: str, **options: Any) -> Response:
        return self._call("PUT", url, **options)

    def patch(self, url: str, **options: Any) -> Response:
        return self._call("PATCH", url, **options)

    def delete(self, url: str, **options: Any) -> Response:
        return self._call("DELETE", url, **options)

    def close(self) -> None:
        self.closed = True
