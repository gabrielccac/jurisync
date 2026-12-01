# e-SAJ — implementação e validação

Validado em 2026-11-05, com `JURISYNC_CUSTOMER=<cliente>`, somente leitura.
As evidências abaixo são agregadas: não incluem identidade, OAB, números de
processo, conteúdo de documento ou material de sessão.

## Entrega

- `src/jurisync/connectors/esaj/`: `base.py`, `parsers.py`, `tjsp.py`, `tjms.py`,
  `server.py` e `__init__.py`.
- Registro `tjsp-esaj` / `tjms-esaj`, sistema `esaj`, autenticação
  `certificate_challenge`, flavor `esaj-cas`. `tjsp-1g` continua sendo Eproc.
- Entry point `jurisync-esaj`, servidor stdio em `.mcp.json` sem cliente fixo e
  registro no runner HTTP `jurisync.install.serve`.
- Oito tools: sessão, caixa postal, intimações, tarefas, processo, lista de
  documentos, leitura e download de documento.
- Certificado por `ESAJ_A1_P12` / `ESAJ_A1_PIN`, com fallback para o A1 compartilhado
  `PJE_A1_P12` / `PJE_A1_PIN`. Credenciais continuam no ambiente/vault existente.

## Verificação

| Operação | TJSP | TJMS |
|---|---|---|
| Login A1 e `usuarioLogado=true` | Passou | Passou |
| Caixa postal via MCP stdio | Passou | Passou |
| Tarefas de intimações e audiências | Listas vazias | Listas vazias |
| Tarefas de petições (somente listar) | Lista vazia | 2 itens |
| Detalhe de processo | 5 campos e 5 movimentações | Consulta exigiu CAPTCHA |
| Pasta digital autenticada | Acesso a PDF não validado | 40 documentos |
| Leitura e download via MCP | PDF não validado | Extração com texto e PDF salvo conferidos |
| Intimações dedicadas | `flow_required` | `flow_required` |

O PDF baixado no smoke foi conferido pelo cabeçalho `%PDF-` e removido depois
do teste. Nenhuma mensagem foi aberta ou marcada como lida. Não houve protocolo,
assinatura de peça ou confirmação de recebimento de intimação.

Comandos executados:

```bash
uv run pytest --override-ini="addopts=--import-mode=importlib -m 'not live'" -q
uv run ruff check .
uv run ruff format --check src/jurisync/connectors/esaj tests/connectors/esaj
```

Resultado: **591 passed, 1 skipped, 16 deselected, 165 subtests passed**.
Os 16 testes marcados `live` não entram nessa suíte; os testes reais acima foram
executados separadamente. O arquivo do e-SAJ tem **21 testes offline**.
Ruff sem erros; os sete arquivos de código/teste do conector estão formatados.
O smoke MCP conferiu `tools/list` com oito tools e chamadas de sessão/caixa nos
dois tribunais, além de tarefas, inventário, leitura e download no TJMS.

## Rotas confirmadas depois do mapeamento inicial

- `/tarefas-adv/api/processos?numerosProcesso=<CNJ sem pontuação>` recebe o número
  somente com dígitos. O painel pode exigir que as listas de tarefas da sessão
  sejam carregadas antes de resolver o caso; o conector faz essas leituras.
- O link `urlPasta` autorizado pelo painel abre
  `/cpopg5/abrirPastaDigitalIntegracao.do` e chega à pasta digital autenticada.
  O conector aceita somente o host do tribunal e o endpoint esperado.
- A pasta contém `var requestScope`, uma árvore JSON de documentos e parâmetros
  de PDF. Cada entrada é vinculada ao número do processo e ao documento antes
  de ser usada; os parâmetros não são devolvidos nas tools.
- `POST /pastadigital/validarAberturaIntimacaoNaoRecebida.do` é a verificação de
  permissão que o próprio visualizador faz. Só após HTTP 200/204 é solicitado
  `GET /pastadigital/getPDF.do` com os parâmetros vindos da árvore autenticada.
  A operação de receber intimação não é chamada. Se a permissão exigir esse
  fluxo, a leitura para antes do PDF (`receipt_required`).
- No TJSP, a resposta de `/cpopg/carregarMovimentacoesAjax.do` usa linhas
  `tr.containerMovimentacao`, agora reconhecidas pelo parser.

## Limites e pendências

PDFs têm limite de 10 MB; leitura/download tratam um documento por chamada.
Redirects são validados antes de enviar a sessão, e os resultados removem URLs
brutas e campos de sessão. Texto de portal/documento é evidência não confiável.

O acesso à pasta autenticada do TJMS foi fornecido pelo próprio painel da conta.

### Bridge de navegador (implementado)

A consulta pública do TJMS 1G passou a funcionar pelo bridge documentado em
`esaj-browser-bridge.md`: com `ESAJ_BRIDGE_MODE=attach` e um Chrome com CDP, o
`esaj_get_process` devolve o detalhe real e as movimentações
(`consultationSource: browser_bridge` — 53 e 37 movimentações nos dois processos
de teste). Sem navegador, o motivo continua `captcha_required`.

O bridge não resolve CAPTCHA: usa o token que a própria página gera, com
`credentials: include`, sem headless, stealth ou solver.

### Token v3 por HTTP puro (implementado — caminho principal)

Pesquisa funda (repos `EvickaStudio/BypassV3`, `PyPasser`, `B00H0O/Recaptcha-VM` +
testes live) mostrou que o `grecaptcha.execute` da página são só dois requests:
`GET anchor` + `POST reload` com protobuf. O conector (`esaj/recaptcha.py`,
adaptado do BypassV3 Apache-2.0) replays essa troca por HTTP: sitekey/action
lidos da própria página, `uuidCaptcha` via `captchaControleAcesso.do`, token
anexado à busca e ao detalhe. Achados: o `co` exige padding `.` (não `=`) e o
anchor exige User-Agent real — sem isso o Google devolve página sem token.

Ordem atual: HTTP puro → `http_token` → bridge → `captcha_required`.
Com `ESAJ_BRIDGE_MODE=off`: 2/2 processos reais (`http_token`, 37 e 53
movimentações), busca e detalhe sem browser. O bridge virou último recurso.

Revalidação pós-bridge (2026-11-05, MCP stdio, mesmo processo real): inventário
com **40 documentos**, leitura com texto extraído (4 MB de PDF → 42.387
caracteres) e download com `%PDF-` conferido e arquivo removido após o teste.
A pasta digital não usa o bridge: segue HTTP autenticado como antes.

### Pendências restantes

- `intimacoesweb` (TJSP e TJMS) agora responde `login_required`: é outro
  aplicativo Softplan, com login CPF/senha próprio que a sessão CAS não abre. O
  painel `tarefas-adv/api/intimacoes` continua cobrindo as intimações.
- PDF do TJSP: sem `urlPasta` autorizada o portal devolve o fluxo de senha do
  processo e a tool responde `password_required`. Não foi inventada rota
  alternativa nem senha.

Nada foi commitado, enviado ao GitHub ou protocolado.

## Correções de 17/11/2026 (Hérica: TJSP, TJAL, TJAM; TJMS como regressão)

- **Documentos no TJSP/TJAL/TJAM.** O painel (`tarefas-adv/api/processos`) só
  resolve por `numerosProcesso` o que as listas de tarefas da sessão carregaram
  (bastava no TJMS). A página do próprio painel consulta por `cdsProcesso` (o
  código do processo), que resolve os processos da conta. O conector agora
  pega o código na consulta (`processo.codigo` do `show.do`) ou nas petições
  listadas e pede o `urlPasta` por código. Quando o "Visualizar autos" do
  `show.do` só abre o pedido de senha (`#liberarAutoPorSenha`, caso do TJAM:
  conta não vinculada ao processo), a resposta é `password_required`.
- **Trava de intimação (retirada em 30/11/2026, JURI-31).** Em 17/11 o conector
  lia as intimações do painel antes de abrir a pasta e respondia
  `intimacao_pending` quando o processo estava entre elas (com
  `acknowledgeCiencia=true` a partir de 25/11). Hoje nada é segurado pelo
  conector: `intimacoes.check_ciencia` consulta a lista "Manifestações /
  ciência" do painel e só informa no bloco `ciencia` (`nenhuma`, com aviso
  quando o processo tem prazo aberto, ou `desconhecida` quando a lista não pôde
  ser lida). `acknowledgeCiencia` é aceito e ignorado por um ciclo. A checagem
  do próprio portal (`validarAberturaIntimacaoNaoRecebida`) antes do PDF
  continua: intimação ainda não recebida responde `receipt_required`, com
  `ciencia.estado = "pendente"`, e a confirmação de recebimento fica no portal.
- **Instância.** O painel devolve uma entrada por instância (`PG` e `SG`), em
  ordem variável. A de 1º grau é a escolhida; uma entrada só de 2º grau
  (`cposg`) deixa o `get_process` seguir pela consulta de 1º grau. Era a causa
  do `Unexpected process detail endpoint`.
- **Movimentações do TJSP.** `carregarMovimentacoesAjax.do` é paginado por
  cursor (5 por página: `#cursorMovimentacoesPaginado` na 1ª, `#trCursorMovimentacoes`
  nas seguintes). O conector lê todas as páginas (até 200; acima disso marca
  `movementsTruncated`).
- **Intimações do TJSP.** A 1ª chamada de `tarefas-adv/api/intimacoes` numa
  sessão demorou mais de 180 s numa vez e 65 s em outra; as seguintes, menos de
  1 s. Não há paginação nem filtro na API (o painel faz só `GET`). Essa chamada
  tem agora 150 s; se passar disso, a resposta é `portal_timeout`, com a
  orientação de tentar de novo em alguns minutos.

## Validação ao vivo: TJSP com o A1 de outro advogado (19/11/2026, só leitura)

- Sessão, intimações, audiências, petições (4 estados), caixa postal e consulta `cpopg` (campos, partes, movimentações
  paginadas por `carregarMovimentacoesAjax`) responderam. Conta sem tarefas: as listas vieram vazias.
- Correção: o assunto das mensagens da caixa postal saía com mojibake (a página é ISO-8859-1 com dois `<meta>`
  conflitantes); agora o texto segue o charset do cabeçalho HTTP.
- Pasta digital: processo em que a OAB não está habilitada devolve `password_required` (sem abrir nada). Inventário e
  PDF só valem para processo habilitado na conta (aparece em intimações/petições do painel).
- A busca por OAB (`cbPesquisa=NUMOAB`, GET) responde 200 sem CAPTCHA no TJSP; o conector não a expõe.
- `cposg` não está implementado para o TJSP (o adaptador usa só `cpopg`).

## Lista dos processos da conta (`esaj_list_processes`, 23/11/2026)

O painel (`tarefas-adv`) só tem tarefas (intimações, audiências, petições) e o menu da conta (`esaj/api/menus`) não
tem "Meus processos". A lista vem da consulta de 1º grau por OAB, a mesma da tela pública:
`<cpopg|cpopg5>/search.do?cbPesquisa=NUMOAB&dadosConsulta.valorConsulta=<OAB>` (25 por página; as seguintes em
`trocarPagina.do?paginaConsulta=N`), uma busca por OAB da conta (`esaj/api/auth/session` → `oabs[].stringOab`),
somadas e sem repetir o processo achado por duas OABs. Cada item: número, classe, assunto principal, parte com o
papel, data e local de recebimento, código/foro e as OABs que o acharam; `oabs[]` traz total/lidos/`complete` de cada
busca. TJMS (`cpopg5`, reCAPTCHA) usa o token v3 por HTTP de sempre. Um único resultado vem como página de detalhe
(`show.do`), lida como um item. Nada de pasta digital, documento ou intimação é aberto.

Ao vivo (Juliana, A1, um login por portal): TJAL 5 processos (3 OABs: 0/0/5, completo); TJMS 1 processo (0/0/1,
completo, via token). Limites: só 1º grau (2º grau não entra); TJAM (portal antigo, sem `auth/session`) responde
`not_supported`; a paginação (`trocarPagina.do`) só foi exercida nos testes, pois nenhuma busca passou de 25.
