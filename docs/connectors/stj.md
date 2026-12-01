# STJ: conector da Central do Processo Eletrônico (CPE)

Servidor MCP `stj` (`jurisync-stj`, `python -m jurisync.connectors.stj.server`). Lê os processos do advogado no STJ,
os dados do processo e os documentos. É somente leitura em relação ao STJ.

## Login

- Usa o certificado A1 (e-CPF) por mTLS: `POST https://cpe-auth.web.stj.jus.br/api/auth/cert` com corpo `{}`. O
  certificado vai no handshake TLS e não há 2FA.
- Credenciais: `STJ_A1_P12`/`STJ_A1_PIN` quando o escritório tem um A1 só para o STJ; senão, o A1 compartilhado
  `PJE_A1_P12`/`PJE_A1_PIN` (`core.certificate.credential_names("STJ")`). No modo hospedado, os mesmos nomes vêm do
  cofre do escritório.
- A resposta traz um JWT (`token`) com `exp` de cerca de 4 h. As chamadas seguintes mandam o JWT cru no cabeçalho
  `authorization`. Ele fica só em memória, no `SessionPool`: o pool faz login de novo quando faltam menos de 10 min
  para o `exp` ou quando a API responde 401.
- **Advogado não cadastrado**: antes do login, o conector pergunta `GET /api/credenciado/isCredenciado/{cpf}`. Esse
  endpoint é público e o CPF sai do CN do e-CPF. Se a resposta não for `true`, ou se o login devolver
  `novoCredenciado: true`, o conector levanta `StjNotRegistered` com uma mensagem clara e para. Não segue para o
  cadastro.
- Um A1 sem CPF no CN (e-CNPJ) é recusado antes de qualquer requisição.
- O login por CPF+senha (reCAPTCHA + TOTP/e-mail) e o gov.br não foram implementados.

## Tools

| Tool | Endpoint(s) CPE | Observação |
|---|---|---|
| `stj_list_processes(status, page, page_size)` | `POST /api/advogados/processosFiltro` `{page, qtd, tramitando: S\|N\|T}` | Processos do advogado ("Meus processos"). O POST só filtra |
| `stj_get_process(process, include_documents)` | `getNumeroRegistroByNumeroUnico` / `getNumeroRegistroBySiglaClasseNumero` → `/processo/{reg}`, `/partesadvogados`, `/faseprocessoext`, `/indiceprocesso` | Aceita CNJ, registro STJ (`2026/0000001-0`) ou classe e número (`AREsp 9000002`). Quando um CNJ tem vários registros, usa o mais recente e lista os outros em `relatedRecords`. Não devolve CPF/CNPJ das partes |
| `stj_read_documents(process, document_ids)` | `/pecas/{reg}/getPecaAutorizacao?indLocal=P&seq={sequencialPeca}` → `/visualizador/externo/processos/{reg}/peca?autorizacao&token` | 1 a 5 ids, todos do índice recém-lido. A autorização da peça nunca sai do cliente. Devolve o texto via `core.document_text` |
| `stj_download_document(process, document_id)` | idem | Salva o arquivo em `JURISYNC_DOCUMENTS_DIR` como `STJ_<registro>_<id>.pdf` |
| `stj_list_publicacoes(oab, page, page_size)` | `/api/advogados/minhasOABs/{cpf}` → `/api/advogados/{OAB}/publicacoes` | DJe próprio do STJ, que é legado (casos antigos) |
| `stj_get_counters()` | `/api/advogados/{OAB}/qtdprocessotramitacao`, `processosInteresse`, `/api/mensagens/proxima`, `/api/processo/{registro}/vistasEmAberto` | Resumo: processos ativos/encerrados por OAB, interesses, processos com vista aberta, mensagem não lida do CPE. Intimações não entram (vão pelo DJEN) |
| `stj_list_intimacoes(days, include_text, situacao)` | vistas em aberto (`values` = `seq` das partes que o advogado representa) + DJEN `siglaTribunal=STJ` | Itens `origem` `cpe_vista` e `djen` com `situacao` comum (veja abaixo). Nada é aberto nem recebe ciência; a ciência antecipada segue recusada |

As **intimações** do STJ saem no DJEN (`djen_search_comunicacoes` com `tribunal=STJ`). O `djen.resolve_portal`
reconhece links de `processo.`, `ww2.` e `cpe.web.stj.jus.br` e o CNJ J=3 TR=00 como portal `stj`.

## Formato comum (JURI-33)

- **Listas** (`stj_list_processes`, `stj_list_publicacoes`, `stj_list_intimacoes`): envelope `returned`, `total`,
  `next`. Em processos, `total` é o `qtdTotalProcessos` do CPE e `next` é `{page}`; no DJe o CPE não dá total
  (`null`) e `next` aparece quando a página veio cheia.
- **`processNumber`** (CNJ com pontuação) em processos, no `stj_get_process`, nas intimações e no DJe. O DJe só traz o
  registro: o número vem dos primeiros 100 processos do advogado (uma requisição) e fica `null` fora deles. `cnj`
  fica por um ciclo.
- **Datas** em ISO no horário de Brasília. As listas do CPE carimbam UTC (`...T03:00:00.000+0000` é meia-noite em
  Brasília): uma fase depois das 21 h caía no dia seguinte. Capa e fases já vêm no horário local. O texto do portal
  fica em `<campo>Text` por um ciclo quando o valor muda.
- **Partes** `{pole, role, name}` com `mask_cpf` no nome. No processo, `lawyers` continua em cada parte e `side`
  (nome antigo de `pole`) fica por um ciclo; na lista, `role` é `null` e `plaintiff`/`defendant` ficam por um ciclo.
  CPF/CNPJ das partes continuam fora.
- **Intimações**:
  - Vista em aberto no CPE: `desconhecida`, com `cienciaPendente: null` e uma `nota`. Nenhuma vista foi vista ao vivo,
    então não se sabe se ela espera a ciência do advogado nem quando o prazo acaba; por isso ela entra no filtro padrão.
  - Comunicação do DJEN: antes da publicação (`dataPublicacao`, o dia útil seguinte à disponibilização pelo calendário
    base do DJEN, sem feriados locais do STJ) é `aguardando_publicacao`. Depois vira `prazo_correndo` com
    `prazoFinal` `null`, o que aqui quer dizer "publicada, prazo não calculado": durante toda a janela (até 90 dias) o
    item fica assim, mesmo que o prazo do ato já tenha acabado. `cienciaDada` é `{por: "publicação no DJEN", em}` e
    `cienciaPendente` é `false` (a publicação dá a ciência).
  - Só uma ata de distribuição (`ATA` e `DISTRIBUI` no `tipoDocumento`) é `sem_prazo`; redistribuição e certidão
    continuam `prazo_correndo`.
  - "Hoje" é a data de Brasília, não a da máquina.
  - Sem filtro vêm `aguardando_ciencia`, `aguardando_publicacao`, `prazo_correndo` e `desconhecida`. Saíram `vistas`,
    `notices` e `activeProcesses` (os ativos estão em `stj_list_processes(status="active")`).
- **Ciência**: sem trava. `stj_get_process`, `stj_read_documents` e `stj_download_document` devolvem
  `ciencia: {estado: "nenhuma"}`. Não há `acknowledgeCiencia` no STJ.

## Somente leitura

`client.require_read` roda antes de qualquer requisição e só deixa passar:

- `GET` em `/api/...`;
- `POST` somente em `/api/advogados/processosFiltro`.

Qualquer caminho que case com escrita é recusado com `PermissionError`, seja qual for o método: ciência antecipada
(`/cienciaAntecipada/*`, inclusive a lista), petição/peticionamento, `incluir*`, cadastro e conta (`signup`,
`register`, `reset*`, `credenciado/*` exceto `isCredenciado`/`comPerfis`), favoritos, interesse, anotações, marcar
mensagem como lida, chave de acesso, Sisbajud e `auth/*` exceto `auth/cert`. Os testes em
`tests/connectors/stj/test_stj.py` cobrem a lista e confirmam que nenhuma tool manda uma requisição fora dela.

Ler peças não registra ciência: o STJ intima pelo DJEN, e a ciência antecipada é um POST à parte, que o conector recusa.

## Registro

- Portal: `portals.py` `stj` (host `stj.jus.br`, `certificate_mtls`, prefixo `STJ`, `wired=True`).
- `pyproject` (`jurisync-stj`), `.mcp.json` (`stj`), `install/serve.py`, `install/setup.py` e
  `registry.py` (o hosted serve todo conector do registro).

## Validação

Feita ao vivo em 16/11/2026 com a anaflavia: veja [historico/stj-validacao-2026-11-16.md](../historico/stj-validacao-2026-11-16.md).

Em 30/11/2026 (JURI-33), com o A1 da Hérica, duas sessões só leitura: contadores, intimações (vistas e DJEN), processos,
DJe e um `stj_get_process` (processo encerrado sem vista nem comunicação, sem abrir documentos) leram certo, e foi
dali que saiu a correção de fuso das listas. O A1 da Juliana parou no
`isCredenciado` (`false`): ela não tem cadastro no CPE e o conector não seguiu para o login nem para o cadastro.
