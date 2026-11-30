# Projudi — mapa dos tribunais e adapters

Levantamento público e read-only em **2026-11-05**, por subagentes, sem
credenciais e sem login nos tribunais além do TJGO. O objetivo é decidir o
desenho do conector `projudi` e o que cada tribunal exige.

**Conclusão curta:** Projudi não é um sistema homogêneo. O TJGO é a geração
nova com A1/mTLS; TJPR e TJRR usam Keycloak com TOTP; TJAM usa login local com
certificado interno; O
conector precisa de **core compartilhado + adapter por flavor**, e as rotas do
TJGO não são reutilizáveis.

## Matriz

| Tribunal | Versão observada | Login | 2FA | Certificado | Consulta pública | Documentos | Adapter | Status |
|---|---|---|---|---|---|---|---|---|
| **TJGO** | servlet novo | `/LogOn` + `/certificado` A1/mTLS | não no cert | A1 ICP-Brasil validado | pública | índice JSON + download PDF/HTML validados | `tjgo-servlet` | **validado** |
| **TJPR** | v25.0.28 | `sso.projudi.tjpr.jus.br`, realm `projudi`, client `projudi`; CPF/CNPJ + senha | TOTP (Google Authenticator) | botão A3 → `projudicrt.tjpr.jus.br` mTLS; A1 é hipótese | `consulta.tjpr.jus.br` com reCAPTCHA | desconhecido sem login | `legacy-keycloak` | não validado |
| **TJRR** | v5.12.33.1 | `keycloak.tjrr.jus.br`, realm `projudi`, client `projudi-client`; CPF + senha | TOTP obrigatório (documentado) | não usa A1/mTLS no portal | SPA `consultaprojudi.tjrr.jus.br` + captcha | Mesa do TJAM (menu `add_menu`) | `legacy-keycloak` | validado ao vivo em 2026-11-30 (listas e processo) |
| **TJAM** | v2026.1.11 | form local `/projudi/usuario/logon.do`; `login`/`senha` | não observado | **sem A1/mTLS**; certificado interno do Projudi | F5/reCAPTCHA | `arquivo.do?id=` observado, protegido | `legacy-local` | não validado |

Detalhes por tribunal:

- [TJGO](projudi-tjgo.md) — validado: login A1/mTLS, processo, índice de
  documentos, anexos por movimentação, download e extração.
- [TJPR](projudi-tjpr.md) — Keycloak externo, TOTP, botão de certificado A3,
  consulta pública com reCAPTCHA, sem JSON público.
- [TJRR](projudi-tjrr.md) — Keycloak, TOTP, `autoSSO` local, consulta SPA com
  captcha, bloqueio geográfico documentado.
- [TJAM](projudi-tjam.md) — frameset legado, login local, certificado interno,
  consulta pública atrás de F5/captcha.

## Credenciais necessárias para validar de verdade

| Tribunal | O que falta |
|---|---|
| TJGO | A1 `.p12` + PIN — **já validado** com a cliente |
| TJPR | CPF/CNPJ + senha + TOTP; ou teste do A1/A3 no `projudicrt` (mTLS) |
| TJRR | CPF + senha + TOTP; cadastro manual via OAB-RR/TJRR; IP brasileiro |
| TJAM | usuário/senha local; certificado interno para assinatura, não para login |

Nenhum desses quatro tem credencial no repo. O que foi validado é o
**mecanismo** de credenciamento (formulário, SSO, TOTP, certificado), não uma
sessão autenticada. Não tentar login com o A1 da Ana nos outros tribunais sem
confirmação de que ele está cadastrado/credenciado lá.

## Adapters

```text
connectors/projudi/
  base.py        # sessão, cookies, A1/PEM, limites, texto, erros
  tjgo.py        # flavor "tjgo-servlet" (validado)
  keycloak.py    # TJPR/TJRR: OAuth code + TOTP, configurado por portal
  tjam.py        # flavor "legacy-local" (form login, certificado interno)
  server.py      # tools MCP; escolhe o adapter pelo portal
```

Regras:

- todas as tools recebem `portal` (default `tjgo-1g`);
- um portal só fica `wired=True` depois de um smoke ao vivo: TJAM (16/11), TJPR (24/11) e TJRR (30/11/2026) já
  passaram; o TJBA (`tjba-projudi-1g`) segue `wired=False`;
- não reutilizar rotas/parsers do TJGO nos outros;
- credenciais por prefixo (`TJPR_*`, `TJRR_*`, `TJAM_*`), A1 global só
  no TJGO;
- CAPTCHA, TOTP e cadastro manual são bloqueios de automação; documentar em vez
  de contornar.

## Ordem sugerida de implementação

1. **TJGO** — concluir o conector validado (em andamento com o Claudio).
2. **TJPR** — maior chance de reuso do padrão Keycloak; validar A3/A1 no
   `projudicrt` e mapear documentos com uma credencial real.
3. **TJAM** — login local simples, mas documentos e consulta atrás de
   F5/captcha; mapear rotas autenticadas.
4. **TJRR** — Keycloak + TOTP + bloqueio geográfico; depende de credencial e
   liberação de IP.

## Riscos e questões abertas

- TJPR: o A1 é aceito no mTLS do `projudicrt` ou o app exige política A3?
- TJPR/TJRR: como obter o segredo TOTP para automação? Sem isso, login manual.
- TJRR: bloqueio geográfico e limite de sessões.
- TJAM: rotas autenticadas de busca/movimentações/documentos não mapeadas.
- Nenhum tribunal além do TJGO expôs A1/mTLS na sondagem pública.
- Consulta pública com captcha não serve de fallback automatizado.

## Formato comum e ciência informada (30/11/2026, JURI-26 Frente B)

- **Respostas** (docs/padroes.md, seção 6): as listas (`projudi_list_intimacoes`, `projudi_list_processes`,
  `projudi_list_audiencias`) mantêm os grupos de antes (`items`, `lists`, `groups`, `categories`, `diario`) e
  ganham `returned`, `total` e `next`: `{"maxPages": n}` quando uma lista parou em `maxPages` com páginas sobrando
  (antes o TJPR cortava em 200 linhas sem avisar) e `{"offset": n}` quando as linhas lidas não cabem nos 60k da
  resposta. Toda linha traz `processNumber` (no TJGO, o número curto da lista, repetido em `shortNumber`), datas ISO
  com `<campo>Text` por um ciclo e `null` no vazio, e `parties: [{pole, role, name}]` ao lado de `partes`. As linhas
  do TJGO ganham `cienciaPendente`. O `projudi_get_process` traz `processNumber` (TJGO também `shortNumber`), partes
  com `pole` e datas ISO nos movimentos e nas tabelas do recurso.
- **Ciência só informada** (regra do Gabriel, 30/11/2026, todos os portais): nenhuma tool recusa por ciência e não
  há `ciencia_on_read`; o `acknowledgeCiencia` segue aceito e ignorado por um ciclo, para um agente que ainda o
  mande não levar erro de schema. `projudi_get_process` e `projudi_list_documents` abrem o processo,
  então fazem a mesma checagem das leituras de documento **antes** da busca e respondem com o bloco `ciencia`:
  `pendente` (há comunicação aguardando ciência; abrir os autos ou ler documentos pode registrá-la), `nenhuma` ou
  `desconhecida` (listas ilegíveis, ou o TJBA, que não tem lista de pendentes no conector; `motivo` diz por quê).
  `projudi_read_documents`/`projudi_download_document` leem e respondem `dada` quando havia comunicação pendente. O
  bloco traz `aviso` e a descrição das tools diz que abrir os autos ou documentos pode registrar ciência; quem decide
  é o agente do cliente. Se abrir a capa registra ciência nunca foi observado; o conector avisa como se registrasse.
- **Intimação sem leitura no próprio processo** (TJAM/TJPR): a tabela de intimações do recurso não tem coluna de
  destinatário (cabeçalho observado: Data de Leitura, Prazo, Data Cumprimento, Data Decurso, Data Interrupção,
  Status, Tipo e, no TJAM, DJEN), então não dá para mapear de quem é a linha "Aguardando início" sem leitura. Linha
  sem nenhuma data de leitura, cumprimento, decurso, renúncia ou interrupção (do recurso, ou de um movimento quando
  as intimações dele foram lidas) deixa o bloco `ciencia` do `projudi_get_process` e das leituras de documento
  em `desconhecida`, com as linhas em `intimacoes`; a leitura não é recusada.
- **`ultimoDia`** (TJPR, Mesa): a linha aguardando ciência sai com `prazoFinal` = último dia para ler, como
  `estimado`; depois dele o portal lê sozinho e o prazo começa. As listas do menu (TJAM) não têm essa coluna.
- **Mesa "Últimas movimentações"** (TJPR e TJAM): `projudi_list_movimentacoes` posta a aba
  (`mesaAdvogado.do?actionType=listaUltimasMovimentacoes`, `selectedIcon=tabUltimasMovimentacoes`) página a página, 20
  linhas cada: `dataHora`, `processNumber` (a aba imprime 20 dígitos), `instance`, `parte`, `movimentacao` e
  `complemento`, mais a janela do título (`window`, "últimos 10 dias"). Na exploração a aba mostrou 20 linhas com
  `pageSize=100` e a navegação contou páginas de 100; por isso a leitura para (`complete=false`) se uma página não
  começar onde a anterior terminou.
- **TJGO audiências (B4)**: pendente. As duas contas tinham as listas de audiências e sessões vazias, então o layout
  das linhas nunca foi visto; `projudi_list_audiencias` do TJGO continua `supported=false`, agora com o envelope.
