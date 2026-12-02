# PJe-JT (Justica do Trabalho) coverage

Validated with an A1 certificate + TOTP through the national SSO (`flavor="kz"`, same flow as TRT7/TRT18). Read-only: login, counters, Meus Expedientes, process read and document read. Since JURI-31 (30/11/2026) a document of an expediente without ciência is not held back: the read happens and the `ciencia` block reports it (`dada`, or `desconhecida` when the expedientes could not be read in full).

| Portal | Validated | Reads that work | Notes |
| --- | --- | --- | --- |
| trt12-1g | 2026-11-13 | counters (Acervo Geral/Meus Expedientes/Arquivados), Meus Expedientes (10 caixas), process read (timeline + 36 expedientes), document read (PDF + text) | 207 intimacoes/30d |
| trt12-2g | 2026-11-13 | counters, Meus Expedientes, process read, document read (PDF + text) | |
| trt15-1g | 2026-11-13 | counters (36/4/5), Meus Expedientes (4 caixas), process read (5 expedientes completos), document read (PDF + text) | 30 intimacoes/30d |
| trt15-2g | 2026-11-13 | counters (2/1/2), Meus Expedientes, process read, document read (PDF + text) | |
| trt1-1g | 2026-11-13 | counters (22/3/7), Meus Expedientes (3 caixas), process read (17 expedientes completos), document read (PDF + text) | 25 intimacoes/30d |
| trt1-2g | 2026-11-13 | counters (1/0/0), Meus Expedientes (vazia no momento), process read e document read via Acervo Geral (PDF + text) | |
| trt3-1g | 2026-11-13 | counters (14/4/7), Meus Expedientes (4 caixas), process read (23 expedientes completos), document read (PDF + text) | 19 intimacoes/30d |
| trt3-2g | 2026-11-13 | counters (2/0/1), Meus Expedientes (vazia no momento), process read e document read via Acervo Geral (PDF + text) | |
| trt23-1g | 2026-11-25 | counters, acervo (1), process read, document read | conta com 1 processo |
| trt23-2g | 2026-11-25 | — | login aceito; conta sem cadastro neste PJe (`not_registered`) |

## Panel model, ciência and hearings (JURI-26/JURI-27, 30/11/2026)

- The panel has three buckets with the API's own ids: Acervo Geral (1), Meus Expedientes (2) and Arquivados (5 on 1st
  degree) or Baixados/Arquivados (6 on 2nd degree and TST). There are no buckets by situação: Meus Expedientes is
  classified row by row (`inbox.row_situation`). A row whose ciência is pending is never `respondido`, even with
  `pendenteResposta=false` (a row that asks no answer).
- Expedientes carry `tipoPrazo` ("dias úteis", "sem prazo", "data certa"), `prazoVencido` and `fechado`. A
  `DATA_CERTA` expediente has its end date as `limite` and `semPrazo=false` (no `prazoDias`).
- `pje_list_audiencias` reads the app's "Minha Pauta" (`GET /pauta-usuarios-externos`, `dataInicio`, `dataFim`,
  `numeroPagina`, `tamanhoPagina`); `status` is a code (M designada, C cancelada) beside `statusDescricao`.
  `pje_get_process` lists the process' hearings from `GET /processos/id/{id}/audiencias` (status printed, room in
  `salaFisica`; an HTTP 204 is no hearing).
- Hearings (02/12/2026): the pauta and the process list read live on trt1-1g (pauta in 2 pages, every row counted;
  the process list with the same hearings) and trt1-2g (pauta answered empty, `totalRegistros` 0). TRT5 and TRT20
  answer the same routes on the shared host for both degrees (without a session: `ARQ-516` on
  `/pauta-usuarios-externos`, `ARQ-013` on an unknown route), so they take the same read; no login of theirs was
  available to read them. The pauta's `tipo.isVirtual` is false even for "por videoconferência" with a Zoom link,
  while the process list says true: `virtual` is also true when the type names videoconferência/telepresencial or
  the row has `urlAudienciaVirtual`.
- `pje_get_process` reads every expediente of the process (`kz.read_expedientes`, all pages; `expedientes_complete`
  says whether that is all of them). Nothing is refused for a row awaiting ciência (JURI-31, 30/11/2026; the
  `inbox.queue_ciencia` check this note described is no longer in the code): `pje_read_documents` and `pje_read_expediente_ato` report it in the `ciencia`
  block.

## Registrados em 30/11/2026: login sem cadastro (JURI-35)

`trt4-2g`, `trt9-2g`, `trt11-1g/2g`, `trt14-1g/2g` e `trt21-1g/2g` seguem o mesmo padrão (`pje.trtN.jus.br`,
`/primeirograu/` e `/segundograu/`, `justice="5"`, `flavor="kz"`, prefixos `TRTn_1G`/`TRTn_2G`). Um GET público em
`login.seam` respondeu 200 em todos (o TRT9 devolve 403 a clientes sem User-Agent de navegador, como o 1G já registrado).

Rodada ao vivo de 30/11/2026, uma tentativa por portal, senha + TOTP PDPJ de uma advogada cadastrada em outros 12 TRTs
(a mesma conta entra no TRT1 e TRT3 1G/2G):

| Portal | Resultado |
|---|---|
| trt4-2g, trt9-2g, trt11-1g, trt11-2g, trt14-1g, trt14-2g, trt21-1g, trt21-2g | `not_registered`: o SSO aceitou o CPF e a senha e, no lugar do formulário do código, mostrou a página JBoss do tribunal `HTTP Status 401 - This request requires HTTP authentication`. Nenhum código foi enviado |

A conta não tem cadastro nesses tribunais, então contadores, expedientes e processos não foram lidos nesses portais. A
leitura é a mesma do PJe-JT kz já validado (TRT3, TRT23).

O `keycloak.credential_failure` passou a tratar essa página como `unregistered`, que vira
`LoginRejected(reason="not_registered")`. Antes ela era `unexpected`, que permite nova tentativa. A resposta do
Keycloak a esse POST é HTTP 200: o 401 é o do tribunal, reproduzido dentro do alerta do SSO. Por isso a regra exige
a página de status do JBoss inteira (`JBWEB…: HTTP Status 401` seguido de `requires HTTP authentication`) dentro de um
alerta do SSO, e só é avaliada depois das checagens de senha, conta, WAF e fluxo (sessão ou cookie perdidos). **A regra
saiu de um único caso negativo:** uma conta sem cadastro nesses 8 portais. Nenhuma conta cadastrada foi vista recebendo
essa página, e um caso novo que a contradiga deve reabrir a regra.

