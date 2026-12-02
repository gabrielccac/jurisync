# JTe (Justiça do Trabalho Eletrônica): pauta pública dos TRTs

Levantamento feito em 02/12/2026 com requisições públicas e espaçadas, sem login. As consultas usaram somente GET.
Para ler o código do app JTe, também foi feito um POST de leitura em `/mobileservices`. Nenhum cadastro, inscrição
ou favorito foi enviado. Os exemplos abaixo são **sanitizados**: nomes inventados, CNJ com DV `00`.

Conector: [`src/jurisync/connectors/jte/`](../../src/jurisync/connectors/jte/). Todas as tools são `READ_ONLY`.
A inscrição para sustentação oral é uma escrita e fica fora deste conector. Ela entra numa fase futura, no trilho de
protocolo com aprovação.

## Visão geral

| Camada | Host | Acesso anônimo | Uso no conector |
|---|---|---|---|
| App JTe (Angular/Ionic) | `jte.csjt.jus.br` | página pública; CloudFront recusa `curl` sem fingerprint de navegador | só para mapear |
| Config do JTe | `jte.trt5.jus.br/jte/config-api/` | GET público (JSON) | não usado |
| Serviços do app | `jte.trtN.jus.br/mobileservices/*` | POST com corpo e cabeçalho **cifrados no cliente** e token do AWS WAF | não usado |
| Integração PJe do app | `jte.trtN.jus.br/pje/integracao-api/trtN/*` | 401 sem `X-Authorization-Client` (token interno) | não usado |
| Consulta pública do PJe-JT | `pje.trtN.jus.br/pje-consulta-api/api/*` | GET público (JSON) | **usado** |
| Página da consulta | `pje.trtN.jus.br/consultaprocessual/` | atrás de desafio JS do AWS WAF em vários TRTs | não usado |

Para a **pauta de sessões de julgamento**, o próprio app JTe leva o usuário para a consulta do PJe do regional
(`linkPautaSessaoPje`, que abre `https://pje.trtN.jus.br/consultaprocessual/pautas`). A página lê a API pública
`/pje-consulta-api/api` no mesmo host. O conector chama essa API diretamente.

### Tribunais integrados ao JTe

`GET https://jte.trt5.jus.br/jte/config-api/tribunais-integrados` devolve a lista de regionais
(`[{id, siglaTribunal, ufEstado, urlBase, urlPje, ativo, fusoHorario, municipioSede, escopo}]`):
`id` 500 é o TST, 501 a 524 são TRT1 a TRT24. `urlBase` é o `mobileservices` do regional e `urlPje` é
`https://pje.trtN.jus.br`. O TRT4 usa `mob.trt4.jus.br` para o app; o PJe do TRT4 continua em `pje.trt4.jus.br`.

## Endpoints da consulta pública (usados)

Base: `https://pje.trtN.jus.br/pje-consulta-api/api/`. Todas as chamadas levam `X-Grau-Instancia: 1` (1º grau) ou
`2` (2º grau). Sem esse cabeçalho, a API responde `500 {"codigoErro": "ARQ-012", "mensagem": "Grau da instância não
definido."}`.

### `GET orgaosjulgadores?somenteOJCs=true`

São os órgãos julgadores da instância. No 2º grau, `somenteOJCs=true` traz os colegiados (turmas, seções, pleno),
os mesmos que a página de pautas oferece. Com `false`, a resposta inclui também os gabinetes. No 1º grau, os dois
valores trazem as varas.

```json
[
  {"id": 9, "sigla": "T01", "descricao": "Primeira Turma", "ativo": true, "ojc": true,
   "email": "turma1@exemplo.invalid",
   "endereco": {"logradouro": "Rua Fictícia", "numero": "1", "bairro": "Centro", "municipio": "SALVADOR",
                "estado": "BA", "cep": "40000-000"},
   "telefones": [{"ddd": "71", "numero": "30000000"}]}
]
```

Em alguns regionais, a `sigla` pode faltar. O conector devolve `{id, acronym, name, collegiate, active, city, state}`.

### `GET audiencias?idOj=&data=AAAA-MM-DD&pagina=&tamanhoPagina=`

Traz a pauta de um órgão em um dia. No 2º grau, são os processos da sessão de julgamento. No 1º grau, são as
audiências. Parâmetros opcionais da página: `ordenacaoColuna` e `ordenacaoCrescente`.

```json
{"pagina": 1, "tamanhoPagina": 100, "qtdPaginas": 2, "totalRegistros": 3, "resultado": [
  {"indice": 1, "data": "2026-12-02T00:00:00", "idProcesso": 101, "classeProcesso": "ROT",
   "numeroProcesso": "0000001-00.2026.5.05.0001", "sala": "PRINCIPAL", "tipo": "Ordinária Presencial",
   "status": "Pendente",
   "poloAtivo": [{"nome": "FULANA DE TAL EXEMPLO", "utilizaLoginSenha": false}],
   "resumoPoloAtivo": "FULANA DE TAL EXEMPLO",
   "poloPassivo": [{"nome": "EMPRESA FICTÍCIA LTDA", "utilizaLoginSenha": false}],
   "resumoPoloPassivo": "EMPRESA FICTÍCIA LTDA", "juizoDigital": true}
]}
```

- Dia sem pauta: `200 {"pagina": 1, "tamanhoPagina": N, "qtdPaginas": 0, "totalRegistros": 0}`, sem `resultado`.
  O mesmo vale para um `idOj` inexistente.
- `data` em `DD/MM/AAAA` responde `404 ARQ-013` ("API solicitada não existe").
- `tamanhoPagina` de 500 foi aceito. O conector usa 100.
- No 2º grau, `data` vem com hora `00:00:00`. A sessão não tem hora por processo, então o conector devolve só a data.
  `status` observado: `Pendente`, `Adiado` e `Julgado`. `sala` traz a sessão ou o bloco, como `PRINCIPAL`, `Adiados`
  ou blocos de embargos.
- No 1º grau, `data` traz a hora da audiência. `status` observado: `DESIGNADA`. `tipo` informa o tipo, como
  "Inicial por videoconferência" ou "Instrução". Algumas varas também enviam `urlAudienciaVirtual`.
- A resposta **não traz relator, advogado, OAB ou CPF**. A busca por parte ou por processo é um filtro local sobre a
  pauta lida.

### `GET processos/dadosbasicos/{20 dígitos}`

Traz os dados básicos públicos de um processo, por instância. Para um número que a instância não conhece, a resposta
é uma lista vazia. Um DV inválido responde `400 ARQ-033`.

```json
[{"id": 101, "numeroIdentificacaoJustica": 5, "numero": "0000001-00.2026.5.05.0001",
  "classe": "RECURSO ORDINÁRIO TRABALHISTA", "codigoOrgaoJulgador": "9", "segredoJustica": false,
  "juizoDigital": true}]
```

### Fora do conector

- `GET processos/{id}` responde `{"tokenDesafio", "imagem"}`, um **CAPTCHA**. Movimentos e documentos ficam atrás
  dele, e o conector não tenta contorná-lo. Para essas leituras, use as tools do PJe com login.
- `GET audiencias/qrcode?siglaOj=&data=` devolve uma imagem (QR code da pauta). Não foi usado.
- A consulta de terceiros (`processos?...&oab=...`) usa o token do usuário logado no PJe (`access_token_{N}g`).
  A busca por OAB ou advogado depende de autenticação.

## O app JTe (mapeado, não usado)

- `GET /jte/config-api/tribunais-integrados`, `/jte/config-api/waf/token-ttl-ms` e `/jte/config-api/trt5/recursos`
  são públicos.
- A pauta do app usa `POST {urlBase}/consultaAudiencia` (audiências e CEJUSC), `POST {urlBase}/consultaSessaoAvancada`
  (`{siglaOrgao, dataPauta, situacaoSessao, relator, oab, advogado, parte}`) e `POST {urlBase}/pautaAdvogado`
  (`{cpf, mes, ano}`, com login). O app cifra o corpo e o cabeçalho com AES antes do envio e manda o token do AWS WAF
  (`x-aws-waf-token`). Um JSON comum recebe `500` ("HTTP operation failed invoking .../pea/consultaSessaoAvancada").
  O conector não reproduz a cifra do app nem o desafio do WAF. Por isso, a busca por relator, OAB ou advogado dessa
  rota fica pendente de um acesso autorizado.
- A inscrição para sustentação oral (`COD_PARAMETRO_HABILITA_SUSTENTACAO_ORAL_TIPO` e
  `COD_PARAMETRO_PRAZO_SUSTENTACAO_ORAL`) exige login no app. É uma escrita e fica fora deste PR.

## Regionais

O conector atende os TRTs que têm portal PJe registrado em `portals.py` (`portals.labor_hosts()`). Os hosts
permitidos são fixos (`pje.trt1.jus.br` a `pje.trt24.jus.br`, `client.HOSTS`).

Em 02/12/2026, `GET orgaosjulgadores` sem login, com `X-Grau-Instancia: 2`, teve estes resultados:

| Resultado | Regionais |
|---|---|
| JSON público | TRT1, 2, 4, **5**, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 24 |
| AWS WAF (405 captcha) | TRT3 |
| Bloqueio (403 HTML) | TRT12 |
| Página HTML em vez de JSON | TRT23 |

O **TRT5** foi validado de ponta a ponta. No 2º grau, foram lidos 15 colegiados e a pauta de uma turma, com
paginação (262 processos em 6 páginas de 50). No 1º grau, foram lidos 107 órgãos e as audiências de duas varas em dois
dias. Também foram conferidos os dados básicos de um processo nas duas instâncias. O TRT15 respondeu à pauta do 2º grau
com o mesmo envelope, sem sessões nos dias consultados.

Os TRTs 8, 13, 16 e 22 respondem à API, mas ainda não têm portal em `portals.py`. Enquanto isso, o conector responde
`not_supported`. Quando um TRT bloqueia a chamada (WAF/HTML), o conector responde `portal_unavailable`. Essa resposta
pode ser repetida e o erro explica o bloqueio.

## Tools

| Tool | O que faz | Requisições |
|---|---|---|
| `jte_list_orgaos_julgadores` | órgãos julgadores do TRT por instância, com o `id` usado na pauta | 1 |
| `jte_list_pauta` | pauta de um órgão de `dateFrom` a `dateTo` (até 31 dias), com filtros locais `processNumber`, `party` (sem acento e sem diferenciar maiúsculas) e `status` | 1 por dia e por página de 100; `maxPages` até 50 |
| `jte_get_process` | dados básicos públicos do processo nas duas instâncias; o TRT sai do CNJ (`J` = 5, `TR` = região) | 2 |

As respostas usam o envelope de lista (`returned`, `total`, `next`). `next` indica como continuar:

- `{"offset": n}`: o orçamento de 60.000 caracteres cortou a resposta. A chamada nova lê as mesmas páginas e pula os
  itens já entregues. Vale para `jte_list_pauta` e `jte_list_orgaos_julgadores`.
- `{"dateFrom": dia, "startPage": p}`: `maxPages` acabou antes do fim do período. A chamada nova retoma no dia e na
  página que não foram lidos, inclusive num dia com mais de 50 páginas.

`total` só aparece quando cobre o período pedido inteiro. Sem filtro, ele é a soma das contagens da API, desde que
todos os dias tenham sido alcançados e a leitura tenha começado na página 1. Com filtro, ele só aparece quando o
período foi lido até o fim. Nos outros casos, `total` é `null` e `complete` é `false`.

Para caber no orçamento, cada campo de texto é cortado em 300 caracteres e cada item da pauta mantém até 20 partes;
as demais são contadas em `partiesOmitted`. `jte_get_process` também respeita o teto e marca `complete: false` quando
corta instâncias.

Os campos seguem estes formatos:

- `processNumber` é o CNJ com pontuação.
- Datas usam ISO. Uma data que o portal envia como `DD/MM/AAAA[ HH:MM]` é convertida.
- `parties` traz `{pole, role: null, name}`.
- O bloco `ciencia` tem `estado: "nenhuma"` e um aviso de que a consulta pública não registra ciência.

Os argumentos `dateFrom` e `dateTo` precisam estar exatamente em `AAAA-MM-DD`. Um dia inexistente, `AAAAMMDD`,
`DD/MM/AAAA` ou texto vazio responde `invalid_input`.

### Erros e log

| Resposta do portal | Resultado |
|---|---|
| `200` com `codigoErro`, ou pauta sem `totalRegistros`/`qtdPaginas` inteiros, ou página não vazia sem `resultado` | `portal_error` (nunca pauta vazia) |
| `204` sem corpo | dia sem pauta; em `jte_get_process`, instância sem o processo (`not_found` se nenhuma tem) |
| HTML ou outro conteúdo sem JSON (WAF) | `portal_unavailable`, com a orientação sobre o AWS WAF |
| `400` / `404` / `5xx` e `429` | `invalid_input` / `not_found` / `portal_unavailable` |

O log HTTP nunca leva o número do processo: o segmento de 20 dígitos do caminho de `dadosbasicos` sai como
`{process}` (`client.logged_url`).

## Pendências

- Busca por OAB, advogado ou relator: a API pública não oferece. A rota do app depende de cifra e WAF, e a consulta de
  terceiros depende de login no PJe.
- Movimentos e documentos: ficam atrás do CAPTCHA da consulta. Use as tools do PJe com login.
- TST (`X-Grau-Instancia: 3`) e os TRTs sem portal registrado.
- Inscrição para sustentação oral: é uma escrita e depende do trilho de protocolo com aprovação.
- Habilitação no hosted: o conector está em `registry.py`, no grupo `tribunais`. O provisionamento não o liga
  sozinho; o escritório recebe o `jte` quando o conector é adicionado ao tenant.
