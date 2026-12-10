"""An offline PJe-JT (KZ) REST API for the draft flow: the endpoints ``kz_filing`` calls, with state in memory.

Every person, CPF, CNPJ, document and draft here is invented (CPF 123.456.789-09 is the fictitious one; the CNPJ has
wrong check digits on purpose).
"""

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

AUTHOR = {"id": 501, "nome": "Fulana Fictícia de Teste", "cpf": "12345678909"}
DEFENDANT = {"id": 601, "nome": "EMPRESA FICTÍCIA LTDA", "cnpj": "11222333000100"}
LAWYER_ID = 777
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
    fail: dict[str, int] = field(default_factory=dict)  # "METHOD path-regex" -> status, once
    drafts: dict[int, dict] = field(default_factory=dict)
    calls: list[tuple[str, str, Any, dict]] = field(default_factory=list)
    next_id: int = DRAFT_ID
    xsrf: str = "xsrf-fake-1"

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
            return Response(200, {"access_token": _token(LAWYER_ID)})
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
                    # TRT5's read leaves processoJT out (live run, 12/2026); the app sends it on every PUT.
                },
                "subjects": [],
                "priorities": [],
                "parties": {"ATIVO": [], "PASSIVO": []},
                "main": None,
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
        if method == "POST" and path == "/pessoas/fisicas":
            assert body == {"cpf": AUTHOR["cpf"], "consulente": {}}
            self.author_registered = True  # registered from the Receita Federal's data
            return Response(200, AUTHOR)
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
        return Response(404, {"codigoErro": "404", "mensagem": "API solicitada não existe"})

    def get(self, path: str, params: dict) -> Response:
        if path == "/dominio/jurisdicoes":
            return Response(200, JURISDICTIONS)
        if re.fullmatch(r"/dominio/classesjudiciais/jurisdicao/\d+", path):
            return Response(200, CLASSES)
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
        if path == "/dominio/assuntos":
            return Response(200, SUBJECTS)
        if path == "/dominio/prioridadesprocessuais/listar":
            assert params.get("ativo") == "true"
            return Response(200, PRIORITIES)
        if path == "/parametros/PARAMETRO_ID_TIPO_PETICAO_INICIAL":
            return Response(200, {"valorVariavel": "12", "ativo": True})
        if path == f"/pessoas/fisicas/cpf/{AUTHOR['cpf']}" and self.author_registered:
            return Response(200, AUTHOR)
        if path.startswith("/pessoas/fisicas/cpf/"):
            return Response(500, text="Pessoa física não encontrada")  # TRT5's answer to an unregistered CPF
        if path == "/pessoas/juridicas" and "situacao" in params:
            return Response(404, {"codigoErro": "ARQ-013", "mensagem": "API solicitada não existe"})
        if path == "/pessoas/juridicas":
            return Response(200, [DEFENDANT] if params.get("cnpj") == DEFENDANT["cnpj"] else [])
        if path == f"/pessoas/fisicas/advogados/{LAWYER_ID}":
            return Response(200, LAWYER)
        if re.fullmatch(r"/pessoas/\d+/enderecos", path):
            return Response(200, [{"id": 10}, ADDRESS])
        if path == "/processos/naoprotocolados":
            wanted = int(params.get("idProcesso", 0))
            rows = [{"id": wanted}] if wanted in self.drafts else []
            return Response(200, {"pagina": 1, "totalRegistros": len(rows), "resultado": rows})
        match = re.fullmatch(r"/processos/id/(\d+)(/.*)?", path)
        if match and int(match.group(1)) in self.drafts:
            draft = self.drafts[int(match.group(1))]
            rest = match.group(2) or ""
            if rest == "":
                return Response(200, json.loads(json.dumps(draft["process"])))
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
            pole = {"A": "ATIVO", "P": "PASSIVO"}[body["polo"]]
            person = AUTHOR if body["idPessoa"] == AUTHOR["id"] else DEFENDANT
            row = {
                "id": 9000 + len(draft["parties"]["ATIVO"]) + len(draft["parties"]["PASSIVO"]),
                "polo": body["polo"],
                "idPessoa": body["idPessoa"],
                "idTipoParte": body["idTipoParte"],
                "idEndereco": body.get("idEndereco"),
                "nome": person["nome"],
                "documento": person.get("cpf") or person.get("cnpj"),
                "status": "A",
                "representantes": [],
            }
            if pole == "ATIVO" and self.auto_lawyer:
                row["representantes"] = [self.lawyer(LAWYER_ID)]
            draft["parties"][pole].append(row)
            return Response(200, {})
        if rest == "partes/porParteAdvogados":
            for row in draft["parties"]["ATIVO"]:
                if row["id"] in body["idParteProcessuals"]:
                    row["representantes"] += [self.lawyer(item) for item in body["idAdvogados"]]
            return Response(200, {})
        if rest == "prioridades/":
            assert body["idPessoa"] == AUTHOR["id"]
            assert body["prioridadeProcessual"] == {"id": PRIORITIES[0]["id"]}
            draft["priorities"].append(body)
            return Response(200, body)
        if rest == "documentos/minuta/U/metadados":
            assert body["persistirPDF"] is True and body["tipoArquivo"] == "PDF"
            if "idTipo" not in body or not isinstance(body.get("tipo"), str) or not body.get("estruturaDocumento"):
                return Response(400, {"codigoErro": "PJE-011", "mensagem": "Tipo de documento não suportado."})
            content = base64.b64decode(body["conteudoBase64"])
            draft["main"] = {
                "id": 7001,
                "idTipoDocumento": body["idTipo"],
                "titulo": body["titulo"],
                "tamanho": len(content),
                "assinado": False,
            }
            return Response(200, draft["main"])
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
            }
            draft["documents"].append(row)
            return Response(200, row)
        return Response(404, {"codigoErro": "404", "mensagem": "API solicitada não existe"})

    @staticmethod
    def lawyer(person: int) -> dict:
        return {"idPessoa": person, "status": "A", "tipo": "ADVOGADO", "cpf": LAWYER["cpf"], "nome": LAWYER["nome"]}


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
