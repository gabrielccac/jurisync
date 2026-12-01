# e-SAJ sem login: consulta pública

Levantado ao vivo no TJSP em 01/12/2026 (JURI-52), só leitura e sem login. O e-SAJ deixa abertas as consultas
processuais; o conector usa esse caminho quando o escritório não tem login no tribunal ou quando o login falha.

## O que abre sem login

| Página | Caminho | CAPTCHA |
|---|---|---|
| Consulta de 1º grau por número e por parte, documento, advogado, OAB, carta precatória, documento da delegacia, CDA | `cpopg/search.do` (`cbPesquisa`), 25 por página em `trocarPagina.do` | nenhum no TJSP e no TJAL; reCAPTCHA v3 no TJMS (o conector já cunha o token) |
| Detalhe do processo: capa, partes e advogados, petições diversas, incidentes, apensos, audiências | `cpopg/show.do` | idem |
| Movimentações completas | `cpopg/carregarMovimentacoesAjax.do` (cursor) | nenhum |
| 2º grau e Colégio Recursal, mesmas buscas menos precatória, delegacia e CDA | `cposg`, `cposgcr` | nenhum |

Um termo amplo demais volta como "Foram encontrados muitos processos... refine sua busca": a tool responde
`invalid_request` pedindo um termo mais preciso.

## O que exige login (ou senha do processo)

- Autos e documentos: os links da pasta digital e dos documentos das movimentações apontam para `#liberarAutoPorSenha`.
- Intimações, painel do advogado, caixa postal, petições e dados da parte: redirecionam para `sajcas/login`.
- Processo em segredo de justiça: a página traz só o pedido de "senha do processo", sem capa, partes nem movimentações
  (`popupSenha: { mostrar: 'true' }`). A tool responde `[password_required]`.

Também ficam abertos, mas não estão no conector: jurisprudência (`cjsg`, reCAPTCHA v3), julgados de 1º grau (`cjpg`),
DJE (`cdje`), ordem de julgamento (`cop`), pauta de julgamento virtual, requisitórios e lista de pagamentos de
precatórios.

## Como o conector usa

- `esaj_get_process` e `esaj_search_processes` tentam o login do escritório; sem login (`login_missing`) ou com o login
  recusado, leem a consulta pública numa sessão nova, sem login, e a resposta traz `acesso`: `modo`
  (`consulta_publica`), `motivo` (o código do login), `aviso` e `foraDoAlcance`. O bloco `ciencia` é `nenhuma`: a
  consulta pública não abre intimação nem documento, e os prazos do painel não são conferidos.
- Com ou sem login, o JSON de `esaj_get_process` cabe em 60 mil caracteres. A capa acompanha cada resposta. Partes,
  movimentações, seções, etiquetas (`tags`) e alternativas de 2º grau (`alternatives`) entram na mesma paginação.
  Passe `next.offset` e `next.check` juntos, preservando os demais argumentos. O `check` é um hash curto das linhas
  entregues até o `offset`, na ordem em que saíram. Cada chamada relê do início para validar todas essas linhas e
  preencher a resposta. Quando a releitura diverge, `[results_changed]` pede para recomeçar.
- `returned` conta as linhas desta resposta e `total` conta as linhas do processo quando o histórico foi lido até o
  fim. Enquanto houver páginas de movimentação a buscar, `total` vem `null` e `next` permite continuar. A leitura
  de movimentações usa até 400 requisições de páginas AJAX e 90 segundos contados desde o início da chamada.
  As tentativas compartilham os dois limites, inclusive após um novo login. As 400 requisições limitam a carga
  mesmo quando o portal responde rápido e cobrem cerca de 2.000 movimentações no formato de cinco por página
  do TJSP em 1º grau. Quando um limite interrompe a leitura, ou o portal repete um cursor ou uma página, a resposta
  traz `total: null`, `next: null`, `movementsTruncated` e `movementsAviso` indicando que o restante deve ser
  consultado no portal ou nos autos. A resposta traz as linhas disponíveis a partir do `offset` se a releitura
  conseguiu confirmar o prefixo. Se uma página falhar, o aviso pede para refazer a consulta do início. Se a primeira
  página AJAX falhar, a resposta pode trazer a amostra da capa.
- `truncated` informa os comprimentos `{shown, total}` de textos sanitizados cortados em 2.000 caracteres.
  Os avisos da capa ficam em `truncated.fields`, e os de `tags` ficam em `truncated.tags` com `index` na lista da
  resposta. Em listas internas, como `parties[].advogados`, `shown` é o número de itens incluídos e `total` é o
  número de itens da lista original. Quando presente, `textFields` conta os textos acima de 2.000 caracteres na
  lista original, incluindo os de itens omitidos. `shown` pode ser igual a `total` quando só há cortes de texto.
- `esaj_search_processes` devolve as linhas no envelope de lista, com `parties` no formato comum. Lê a partir de
  `page` (linha `offset`) até `maxPages` páginas de 25. Cada linha é medida antes de entrar: uma página que não cabe
  inteira no orçamento da resposta é cortada por linhas, e `next` traz `{"page": n, "offset": k, "check": h}`, a
  primeira linha não entregue, para a próxima chamada seguir exatamente dali (nenhuma linha perdida nem repetida).
  `check` é uma impressão curta (12 hex do SHA-256 da busca e das linhas que o portal listou antes desse ponto), sem
  dado de processo legível; `page`/`offset` só seguem uma busca junto com o `check` do mesmo `next`. Se a lista do
  portal mudou entre as chamadas (um processo saiu ou entrou antes desse ponto), a releitura não bate com o `check` e
  a tool responde o erro de entrada `[results_changed]` pedindo para refazer a busca do início, em vez de pular ou
  repetir um processo. Um processo que o
  portal repete em qualquer página depois é entregue uma vez só; a chamada que começa depois da página 1 relê as
  páginas anteriores para saber o que já saiu (o `next` não carrega dado de processo). A busca só termina no fim do
  portal (página vazia ou a contagem atingida), nunca porque uma página só repetiu. Texto acima de 2.000 caracteres é
  cortado e `truncated` de cada linha só resume (contagens), sem crescer com o corte. A regra de termo
  amplo demais (recusa pedindo refinar) vale só para esta busca; `esaj_list_processes` segue como antes.
- As outras tools continuam exigindo login e respondem o mesmo erro de login, com o próximo passo citando as duas tools
  públicas. Com o portal declarado `public`, elas recusam antes de pegar sessão do pool: uma sessão de um login feito
  antes da troca do método nunca é usada.
- Quando a leitura pública precisa da ponte do Chrome (TJMS), ela sempre abre um Chrome próprio num perfil temporário,
  mesmo com `ESAJ_BRIDGE_MODE=attach`/`auto`: o Chrome do operador pode estar logado no tribunal. Toda página da ponte
  é conferida onde terminou (origem exata do portal: https, host e porta padrão; e só `open.do`, `search.do` e
  `show.do` da consulta de 1º grau), com endereço e HTML lidos na mesma avaliação, não só onde foi pedida.

## Escritório sem login no tribunal (local e hospedado)

No `portals.toml` do escritório:

```toml
[tjsp-esaj]
method = "public"
```

Sem `secrets`. O método vale só para portais e-SAJ. No hospedado, o provisionamento oferece o portal sem guardar
nada no cofre (usuário, senha ou ajustes do portal que tenham sobrado no `.env` ficam fora, mesmo listados em
`[env].optional`, e `secrets import-bundle --portal` também não os leva) e sem `portal check` (não
há login a testar); no plano sai a nota "sem login: só a consulta pública". Um escritório que passou do login para
`public` perde, no próximo `secrets import-bundle`, o que o cofre guardava desse portal (usuário, senha, A1, PIN,
ajustes), e `--check --portal` com o portal público só avisa que não há login a validar e grava o resto.
Localmente, sem nenhuma credencial do e-SAJ, todos os portais já ficam disponíveis e as duas tools leem a consulta
pública.

## Outros tribunais

O mesmo caminho vale para todo e-SAJ do registro (TJSP, TJMS, TJAL, TJAM): o código da consulta é o mesmo. TJAL
respondeu igual ao TJSP (sem CAPTCHA); TJMS pede reCAPTCHA v3, resolvido pelo caminho de token já existente; o TJAM não
respondeu do laptop do teste (timeout de conexão). TJCE e TJAC não estão no registro.

## Processos de numeração 6xxxxxx do TJSP

Estão no eproc do TJSP (`tjsp-1g`/`tjsp-2g`), não no e-SAJ. A consulta pública do eproc pede Cloudflare Turnstile, que
o projeto não resolve; ficou fora desta frente.
