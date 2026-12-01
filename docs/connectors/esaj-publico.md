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
- As outras tools continuam exigindo login e respondem o mesmo erro de login, com o próximo passo citando as duas tools
  públicas.
- Com login funcionando, nada muda: mesmas tools, mesmos campos, sem `acesso`.

## Escritório sem login no tribunal (local e hospedado)

No `portals.toml` do escritório:

```toml
[tjsp-esaj]
method = "public"
```

Sem `secrets`. O método vale só para portais e-SAJ. No hospedado, o provisionamento oferece o portal sem guardar
nada no cofre e sem `portal check` (não há login a testar); no plano sai a nota "sem login: só a consulta pública".
Localmente, sem nenhuma credencial do e-SAJ, todos os portais já ficam disponíveis e as duas tools leem a consulta
pública.

## Outros tribunais

O mesmo caminho vale para todo e-SAJ do registro (TJSP, TJMS, TJAL, TJAM): o código da consulta é o mesmo. TJAL
respondeu igual ao TJSP (sem CAPTCHA); TJMS pede reCAPTCHA v3, resolvido pelo caminho de token já existente; o TJAM não
respondeu do laptop do teste (timeout de conexão). TJCE e TJAC não estão no registro.

## Processos de numeração 6xxxxxx do TJSP

Estão no eproc do TJSP (`tjsp-1g`/`tjsp-2g`), não no e-SAJ. A consulta pública do eproc pede Cloudflare Turnstile, que
o projeto não resolve; ficou fora desta frente.
