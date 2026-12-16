# Padrões do jurisync

Guia único de convenções para quem escreve conector, workflow ou código do core. Cada regra aqui tem uma checagem
automática (lint ou teste) sempre que possível; a coluna "como é checado" diz qual. O molde executável de conector está
em [`templates/connector/`](../templates/connector/README.md) e passa pelos mesmos testes que os conectores reais.

## 1. Idioma

| O quê | Idioma | Exemplo |
|---|---|---|
| Identificadores, docstrings, comentários, mensagens de log | inglês | `def list_processes(session, archived)` |
| Termos do domínio jurídico brasileiro, em qualquer lugar | português, sem acento em identificadores | `intimacoes`, `expediente`, `ciencia`, `certidao`, `publicacoes` |
| Texto que o usuário final (advogado, equipe) lê | português | `ciencia.aviso`, mensagens de elicitação, `next_step` dos erros |
| Descrições de tools e de parâmetros MCP | inglês, com os termos jurídicos em português | "List the account's pending intimações" |
| Documentação em `docs/` | português para guias e decisões; inglês aceito nos documentos técnicos já existentes | |

Regra prática: se o termo tem tradução jurídica imprecisa (ciência ≠ *acknowledgement*, intimação ≠ *notice*,
expediente, certidão, publicação no diário), use o termo em português. Se é termo de computação (list, document,
process number, session), use inglês. `process` é o processo judicial; não traduzir para "lawsuit" fora do ADVBOX,
onde o próprio sistema chama de *lawsuit*.

## 2. Código

- Python 3.12, `ruff check` e `ruff format` limpos (linha de 120). As regras ativas estão em `pyproject.toml`;
  `# noqa` só com o código da regra e o motivo depois de ` - `.
- Funções curtas e nomeadas pelo efeito; retorno antecipado em vez de `if` aninhado; sem helper de uso único.
- Sem estado global mutável por escritório: estado de sessão vive no `SessionPool` (portais) ou no `TenantLocal`
  (serviços), sempre por tenant. Nada de `if cliente == ...` em `src/`: política de escritório vai para
  `customers/<nome>/`.
- Configuração de conta e de escritório só por `jurisync.core.credentials` (`credentials.env`, `has`,
  `read_file`) ou pelo `Portal.env` do registro. Nunca `os.environ` direto em conector ou código de cliente: no modo
  hospedado o ambiente do processo não é o do escritório.
- Arquivos de texto sempre com `encoding="utf-8"`; caminhos com `pathlib.Path`, nunca concatenando `/`.
- Toda requisição com `timeout=`; toda paginação com teto; hosts permitidos por `core.http.require_url`.
- `except Exception` só na borda (servidor, laço de lote) e registrando o motivo; dentro de conector, capture o tipo
  que a operação levanta.
- Testes offline, com fixtures e dados fictícios (CNJ com DV `00`, CPF sintético, nomes inventados). `-m live` é
  opt-in.

## 3. Nomes de ferramentas

Padrão: `<portal>_<verbo>_<objeto>`, em snake_case, até 64 caracteres. `<portal>` é o nome do conector no
`registry.py` (`pje`, `eproc`, `esaj`, `projudi`, `stj`, `tucujuris`, `jpe`, `djen`, `jte`, `advbox`, `juridiq`).

Verbos (inglês, fechados):

| Verbo | Uso | Annotation esperada |
|---|---|---|
| `get` | um item por id/número, com detalhes | leitura |
| `list` | itens de uma fila ou da conta, sem busca livre | leitura |
| `search` | busca com termo ou filtro livre | leitura |
| `read` | texto de documentos | leitura que pode dar ciência |
| `download` | salva arquivo na pasta compartilhada | leitura que salva arquivo |
| `calculate` | cálculo local sem consulta (prazo) | leitura |
| `create` / `update` / `delete` / `upload` / `complete` / `fill` / `mark` | escrita no sistema | escrita / destrutiva |
| `verify` / `save` | confirma um código / salva arquivos localmente | escrita |

Objetos (português para o domínio jurídico, inglês para o resto): `intimacoes` (tudo que aguarda ciência ou corre
prazo: caixa, expedientes, comunicações pendentes), `publicacoes` (diário), `comunicacoes` (DJEN), `counters`,
`processes`, `process`, `documents`, `document`, `tasks`, `customers`, `members`, `files`, `folders`.

Itens de `<sistema>_list_intimacoes`: PJe (JSF e PJe-JT), Eproc, e-SAJ, Projudi, STJ e JPe devolvem `situacao`,
`prazoFinal`, `prazoFinalTipo` e `cienciaPendente`. As situações de `jurisync.core.intimacao` são `aguardando_ciencia`,
`aguardando_publicacao`, `prazo_correndo`, `prazo_vencido`, `sem_prazo`, `respondido` e `desconhecida`.
Sem filtro, PJe, Eproc, e-SAJ, Projudi e STJ retornam os itens que pedem atenção (aguardando ciência, aguardando
publicação e prazo correndo). O JPe lista uma fila por chamada, com `status` padrão `pendentes_leitura`. Para processos no
JPe, `total` conta os resultados que correspondem à busca e `portalTotal` informa a contagem original do portal quando
há `query`. O Tucujuris usa `situacao` `naolidas`/`lidas`. No TJSE, consulte intimações pelas tools do DJEN e use
`tjnet_get_process` para consultar um processo por número.

Renomear uma tool mantém o nome antigo em `jurisync.core.names.ALIASES`: aceito em `tools/call` (local e
hospedado, inclusive na checagem de concessão de escrita), fora do `tools/list`. Remover um alias depende de decisão do
Gabriel. Skills, plugins e docs são atualizados no mesmo PR da renomeação; relatórios de validação antigos ficam como
estão (são registro do que rodou).

### Variáveis de ambiente

Variável de portal é `<PREFIXO>_<CAMPO>` (`USERNAME`, `PASSWORD`, `2FA_DATA`, `CERT`, `AUTH`...), com `PREFIXO` = a chave
do portal em maiúsculas e `-` como `_` (`trf1-1g` -> `TRF1_1G`, `tjms-eproc-1g` -> `TJMS_EPROC_1G`). As exceções ficam em
`portals.ENV_PREFIX_EXCEPTIONS`, cada uma com o motivo: o TRF6 Eproc divide uma conta entre as instâncias (`TRF6`) e o PJe
do TJRJ fica com `TJRJ_PJE_*` porque `TJRJ_1G` era do Eproc. Variável que não é de portal leva o nome do serviço
(`ADVBOX_*`, `JURIDIQ_*`, `PJE_A1_*`, `JURISYNC_*`).

Um prefixo antigo vai para `legacy_env_prefixes` e continua sendo lido; o atual vence quando os dois existem. Um
`portals.toml` que ainda cita o nome antigo aceita o novo (`Portal.variable_names`), então nenhum escritório precisa
mexer no `.env`. Os prefixos legados aceitos estão em `portals.py`.

O `.env.example` de um escritório sai do `portals.toml`: `jurisync-setup env-example <nome> --write`.

## 4. Annotations MCP

Toda tool usa um preset de `jurisync.core.mcp`, nunca um `ToolAnnotations` próprio, e tem `title`:

| Preset | Quando | readOnly / destructive / idempotent |
|---|---|---|
| `READ_ONLY` | só lê, não abre nada que dê ciência | sim / não / sim |
| `SAVES_FILE` | lê e salva arquivo na pasta compartilhada ou numa pasta local de execução | não / não / sim |
| `MAY_GIVE_CIENCIA` | abre ato ou documento que pode registrar ciência | não / sim / não |
| `WRITE` | acrescenta algo no sistema (tarefa, rascunho, dispositivo) | não / não / não |
| `WRITE_IDEMPOTENT` | acrescenta, mas repetir devolve o que já existe (pasta com o mesmo nome) | não / não / sim |
| `DESTRUCTIVE` | altera ou apaga o que existe | não / sim / não |
| `REPLACE` | troca um valor; repetir não muda mais nada (fase do processo) | não / sim / sim |

A regra da ciência é uma só em todos os portais: qualquer tool que **possa** registrar ciência usa
`MAY_GIVE_CIENCIA` (dar ciência inicia prazo e não se desfaz). Annotations são dicas para o cliente; as travas reais
(concessão de escrita por escritório, allowlist de rotas) ficam no servidor.

**Ciência: informar, nunca travar** (decisão do Gabriel, 30/11/2026, JURI-31). Nenhum portal recusa uma leitura por
causa de ciência pendente, e não há configuração por escritório para isso: quem decide se lê é o agente do cliente,
com a instrução do usuário ("pode dar ciência nas leituras"). O servidor informa antes e depois:

- antes: as listas marcam `cienciaPendente`/`cienciaDada`, a descrição de toda tool `MAY_GIVE_CIENCIA` traz a forma
  curta `core.ciencia.NOTICE` (abrir pode registrar a ciência e iniciar o prazo) e a regra inteira
  (`core.ciencia.RULE`) vai uma vez nas `instructions` do `initialize` (ver "Descrições" abaixo);
- depois: o bloco `ciencia` diz o que a leitura fez (`nenhuma`, `dada`, `pendente`, `desconhecida`), com `aviso`.
  Quando a lista de pendentes não pôde ser conferida (layout inesperado, lista incompleta) o estado é
  `desconhecida`, com `motivo`, e a leitura acontece; nunca vira `nenhuma`. Um pedido que chegou ao portal e falhou
  (o ato não voltou) também é `desconhecida` com `motivo`, nunca `pendente`: a ciência pode ter sido registrada.

`acknowledgeCiencia` saiu do schema das tools (JURI-37 S1). Um agente antigo que ainda o mande não recebe erro: o SDK
descarta em silêncio o argumento que a tool não declara (teste em `tests/hosted/test_tool_surface.py`). `ciencia_on_read` no `settings.toml` é ignorado.
Continuam valendo as proteções que não são trava de ciência: allowlist de rotas (`require_route`, `client.guard`),
bloqueio de ações de escrita e de "marcar como lida", e falha fechada em layout inesperado.

## 5. Erros

Um modelo só, em `jurisync.core.errors`. Toda falha prevista chega ao agente como `isError: true` neste formato:

```text
[otp_refused] PJe: the portal refused the authenticator code
Próximo passo: não repita agora; o código do autenticador foi recusado: confira a conta escolhida no QR (...). O
login já respondeu com o código da janela atual e com o da seguinte: confira também o relógio do servidor. Um
autenticador corrigido no cadastro do escritório vale já na próxima chamada.
retryable=false · quem resolve: usuário · ref=c-7f3a9e
```

- **Código** estável em snake_case: os motivos de login de `session_pool.REASONS` (`otp_refused`,
  `credentials_refused`...) ou o `code` da classe: `invalid_input`, `not_found`, `portal_error`,
  `portal_unavailable`, `not_configured`, `writes_disabled`, `busy`.
- **Próximo passo** em português, dizendo se vale repetir e o que mudar.
- **Quem resolve**: `agente` (corrige e repete), `usuário` (o advogado age no portal ou na própria instalação) ou
  `suporte`. Configuração (login, certificado, liberação de escrita) é do usuário na instalação local e do suporte no
  modo hospedado; a mensagem muda sozinha conforme o modo (`errors.SETUP`), então nunca escreva "edite o .env" à mão.
- **ref**: id da chamada (`core.calls`), o mesmo que o suporte procura no log.

Como usar num conector:

- Envolva a chamada com `with tool_errors("PJe"):`; não há mais tupla de exceções por servidor.
- Levante a classe que diz o que houve: `InputError`, `NotFound`, `PortalError`, `PortalUnavailable`,
  `NotConfigured(setting=...)`, `WritesDisabled(setting=...)`, ou os erros de login do `session_pool`. Fora de
  `tool_errors`, use `raise tool_error("PJe", InputError(...))`.
- `ValueError` e `RuntimeError` levantados de propósito ainda são previstos (`invalid_request`, `portal_error`) e
  erros de rede viram `portal_unavailable`. `KeyError`, `AttributeError`, `TypeError` e afins são bug: o agente
  recebe só `[unexpected] ... ref=...` e o detalhe fica no log.
- Toda mensagem passa por `sanitize_diagnostics` (sem URL, caminho, cookie, token ou CPF).
- CPF em dado de resultado (partes, `taxId`) sai como `123.***.***-45` por `redaction.mask_cpf`, a mesma regra;
  CNPJ fica inteiro. Exceção: o ADVBOX devolve o CPF inteiro, porque é o cadastro de clientes do próprio escritório.
  O texto de documentos, atos e linha do tempo não é mascarado, de propósito: é o conteúdo que o
  advogado precisa ler como está no processo.
- `except Exception` que não relança só com motivo: `# noqa: BLE001 - <por quê>` (regra `BLE` do ruff). Os casos aceitos são
  fronteira de CLI ou de job em segundo plano, item de lote que não pode parar os outros, sonda ou limpeza que não pode
  custar o resultado, e biblioteca que levanta tipos demais (pypdf, OCR, navegador). Se der para registrar, registre com
  `exc_info=True` em vez do `noqa`.
- Item de lote que falha guarda `errors.summary(error)`: `[code] mensagem` quando previsto; um bug vira
  `[unexpected] ... (ref=...)` e o texto e o trace ficam só no log.

## 6. Respostas

Helpers em `jurisync.core.responses`:

- **Orçamento:** uma resposta fica em até `BUDGET` = 60.000 caracteres (~15k tokens, abaixo do corte de 25k tokens do
  Claude Code); textos de documentos usam até `TEXT_BUDGET` = 50.000 e o resto fica para os metadados. O servidor
  registra um `WARNING` quando uma resposta passa do orçamento.
- **Texto cortado diz como continuar:** `fit_texts` reparte o orçamento entre os textos (os curtos ficam inteiros) e
  marca cada texto cortado com `truncated: {shown, total, nextOffset}`; a tool aceita `offset` para ler o resto
  (`pje_read_documents`). Tool sem `offset` usa `fitted`: um documento lido sozinho fica com o limite do conector e
  vários repartem `TEXT_BUDGET`, com uma `note` mandando ler menos documentos por chamada.
- **Listas:** `listing(items, key=..., total=..., more=...)` dá `{<key>: [...], returned, total, next}`; `total`
  conta todos os itens que atendem aos filtros, quando o portal informa a contagem ou a tool carrega a lista completa.
  Quando a contagem é desconhecida, `total` é `null`. `next` são os argumentos a
  trocar na mesma chamada, mantendo todos os outros como estavam, para ler o resto (`{"maxPages": 10}`), ou `null`
  quando esta tool não lê mais. A chamada nova lê de novo desde a primeira página. Conector novo usa o envelope.
  Migre as listas antigas ao tocá-las, preservando as chaves que as skills já leem. Em listas agrupadas, preserve os
  grupos existentes (no Projudi, `lists`, `groups`, `categories` e `diario`) e conte todas as linhas no envelope.
  `responses.ENVELOPE` é a frase curta da descrição; a regra inteira (`responses.ENVELOPE_RULE`) vai nas
  `instructions`.
- **Descrições (JURI-37 S2):** cada descrição tem três blocos curtos, nesta ordem: o que a tool faz e quando usar
  (com `Read-only` ou a nota de ciência); `Cost:` os parâmetros que mudam o custo; `Answer:` o que a resposta traz.
  Teto de 800 caracteres por descrição (`tests/hosted/test_tool_surface.py`). O que toda tool repetiria é dito uma
  vez nas `instructions` do `initialize` (`core/guide.py`): regra de ciência, `situacao` das intimações, envelope de
  lista e formato de datas. A descrição leva só a forma curta de cada regra (`ciencia.NOTICE`,
  `intimacao.DESCRIPTION`, `responses.ENVELOPE`, `responses.DATES`), para um cliente que não mostra as `instructions`
  ao modelo não ficar sem o essencial. No modo local o próprio `JurisyncServer` entrega essas regras; no hosted, o
  `Office`. Antes de mexer em descrição, schema ou `instructions`, rode o eval de `tests/evals/tool_choice`.
- **Número do processo:** todo item que é de um processo traz `processNumber` (CNJ com pontuação). As listas do
  Projudi TJGO só mostram o número curto (`0000000-00`): ali `processNumber` é esse número, repetido em `shortNumber`,
  que as tools aceitam; o `projudi_get_process` do TJGO traz o CNJ e o `shortNumber`.
- **Partes:** `parties: [{pole, role, name, taxId?}]`; `pole` é `active`, `passive` ou `other`,
  `role` o papel processual (ou `null` onde a lista só mostra os dois lados) e `taxId` sai com o CPF mascarado
  (`core.redaction.mask_cpf`). No PJe, o Acervo e a consulta de processo usam `parties`. Quando o painel abrevia
  um polo com “e outros”, a parte tem `andOthers: true`. Se o painel indicar quantos, `otherPartyCount` é o número
  de partes adicionais naquele polo. O Eproc usa `role`,
  `name` e `taxId`; a Relação de Processos informa `pole` e devolve `role: null`.
- **Ciência pendente:** linha de lista de intimações traz `cienciaPendente` (booleano), como no PJe e no Projudi; no
  Eproc é `true` nas filas `pending*` e `art334`. Vale para a linha; o bloco `ciencia` da leitura olha o processo
  inteiro, então uma linha `false` não garante que nenhum documento do processo esteja ligado a ciência pendente.
- **camelCase:** chave de resposta é camelCase. No PJe, `responses.camel` converte chaves snake_case antes de medir
  o orçamento e aplicar `fit_texts`. Em `pje_get_process`, `metadata.filedAt`, `metadata.lastDistribution`,
  `timeline[].date` e `movementCandidates[].date` saem em ISO.
- **Datas:** ISO 8601 (`AAAA-MM-DD` ou `AAAA-MM-DDTHH:MM:SS`, com frações de segundo quando informadas) em todo
  campo estruturado, e `null` (nunca `""`) para vazio. `iso(valor)` converte a data do portal (`DD/MM/AAAA[ HH:MM[:SS]]`).
- **`ciencia`** é só o bloco de estado (`core.ciencia.report`). Quem deu a ciência e quando, por expediente do PJe, é
  `cienciaDada: {por, em}`.
- **JSON compacto:** o `JurisyncServer` troca a cópia em texto indentada do SDK pelo mesmo JSON sem espaços (25-33%
  menor), sem mudar o `structuredContent`.
- Retorno de tool é um `dict` com `success`; texto vindo de portal leva o `notice` de evidência não confiável;
  toda tool que abre ato ou documento devolve o bloco `ciencia` (`core.ciencia.report`).

Os blocos compartilhados de leitura usam os `TypedDict` de `core/contracts.py`, validados via `TypeAdapter`
nos testes. Ao mudar esses contratos, `tools/list` ou rotas HTTP do hosted, rode `uv run python -m contracts.export`
e inclua o diff de [`contracts/`](../contracts/README.md) no PR. Mudanças de rota ou contrato HTTP também exigem
atualizar o OpenAPI.

O protocolo judicial usa os modelos Pydantic estritos de `core/filing/`. O `FilingAdapter` liga o portal ao
fluxo de protocolo, que exige aprovação verificável fora do loop autônomo. Use o `ArtifactStore` de
`core/artifacts.py` para armazenar e recuperar anexos por tenant. O registro de conectores define `write_grant`
e `write_default` para as escritas em sistemas de gestão. No ADVBOX, `ADVBOX_ALLOW_WRITES=false` desliga
as escritas do escritório. No Juridiq, `JURIDIQ_ALLOW_WRITES=false` faz o mesmo.

## 7. Logs

- `logging.getLogger(__name__)`, nunca `print` para diagnóstico em código novo (progresso de CLI é exceção).
- Mensagem com `%`-args (`log.info("login %s", portal)`), não f-string: a formatação só acontece se o nível passar
  (regra `G` do ruff).
- Nunca logar argumentos ou resultados inteiros de tools, credenciais, CPF ou número de processo (LGPD). URLs só pela
  forma (`core.redaction.url_shape`).
- Servidores (MCP local, hospedado, `jurisync-serve`) escrevem uma linha JSON por evento no stderr (`core.logs`):
  `at, level, logger, message` e os campos da chamada em curso, `call, tool, tenant, portal` (`core.calls`, um
  `ContextVar`; `portal` só com formato de chave; o core não conhece os portais). Cada chamada termina com uma linha `event: "call"`, `ok`,
  `error_code` (o `[code]` que o agente recebeu, seção 5) e `duration_ms`; um bug traz `exception` e `trace` sob o
  mesmo `call` do `ref`. CLIs continuam em texto. `JURISYNC_LOG_FORMAT=text|json` força um dos dois.
- Para ler: `jq 'select(.call == "c-1a2b3c4d")'` junta tudo de uma chamada; `select(.event == "call" and .ok == false)`
  lista as falhas com o código.
- Num servidor, todo logger sai pela raiz numa só linha JSON (`core.http.enable_request_logging`): as linhas do SDK do
  MCP, que trazem o texto de erro que o agente recebeu, entram com o mesmo `call`, e o handler Rich do SDK sai. O
  formatter mascara número de processo, CPF, CNPJ e e-mail na mensagem e no trace (`redaction.mask_identifiers`).
- No hospedado, a tabela `calls` guarda também `error_code`, `call_id` (o `call` dos logs, que é o `ref` dos erros) e
  `message` (o texto do erro que o agente recebeu, mascarado, até 500 caracteres); fica 90 dias, mais que o journal.
  `jurisync-hosted calls <escritório>` lista com o `call_id`; `jurisync-hosted call <call_id>` dá a um agente, em
  linhas JSON, a linha da tabela e todo o log daquela chamada.

## 8. Esqueleto de conector

```text
src/jurisync/connectors/<portal>/
  __init__.py
  client.py     HTTP e login: requisições, guarda de rotas, nada de MCP
  parsers.py    funções puras: HTML/JSON do portal -> dict; testadas com fixtures
  server.py     MCP: create_server(keys=None) -> JurisyncServer, tools, configured_portals(), sessions, main()
tests/connectors/<portal>/
  fixtures/     respostas do portal com dados fictícios
  test_<portal>_parsers.py, test_<portal>_server.py
```

Passos para um conector novo:

1. Copie `templates/connector/` para `src/jurisync/connectors/<portal>/` e troque `exemplo` pelo nome.
2. Registre os portais em `portals.py` e o conector em `registry.py` (o resto do sistema lê dali).
3. Descreva cada tool em três blocos curtos: o que faz e quando usar; parâmetros que mudam custo ou efeito; o que a
   resposta traz.
4. Testes de parser com fixtures fictícias e de servidor com sessão falsa, como os do molde.

## 9. Checagens automáticas

| Regra | Como é checado |
|---|---|
| Lint e formato | `ruff check`, `ruff format --check` no CI |
| Código novo sem diagnósticos de tipo adicionais | `uv run basedpyright --baselinemode=lock` com `.basedpyright/baseline.json` |
| Logging com `%`-args, sem `print` em código de biblioteca | regras `G`, `LOG`, `T10`, `T201` do ruff |
| Sem acesso direto a `os.environ` em conectores | regra `TID251` do ruff |
| `except Exception` só com motivo (`noqa: BLE001 - ...`) ou registrado | regra `BLE` do ruff |
| Comprehensions e literais simples | regras `C4`, `PIE`, `ISC` do ruff |
| Molde de conector válido | `tests/core/test_connector_template.py` |
| Toda tool com `title` e preset; regra única da ciência | `tests/core/test_annotations.py` |
| Orçamento, offset, JSON compacto (pior caso do `pje_read_documents`), envelope de lista e datas ISO | `tests/core/test_responses.py` |
| Contratos MCP, HTTP e de resposta sincronizados com os snapshots | `tests/hosted/test_contract_snapshots.py` |
| Blocos compartilhados de leitura validados via `TypeAdapter` | `tests/core/test_response_contracts.py` |
| Nomes no vocabulário; todo alias aponta para uma tool listada e funciona | `tests/core/test_names.py` |
| Prefixo de variável = chave do portal (ou exceção listada); nome antigo aceito; `.env.example` gerado passa no `check-customer` | `tests/core/test_env_names.py` |
| Logs JSON com a chamada, código de erro no fim de cada chamada, sem argumentos | `tests/core/test_logs.py` |
| Formato único de erro, bug sem vazar texto, todo conector monta `JurisyncServer` | `tests/core/test_errors.py` |
| O core não importa `customers`, `portals`, `registry` nem `connectors`, nem dentro de função (única exceção: o shim dos nomes antigos de `core.mcp`, `core.mcp.MOVED`, que sai num ciclo futuro) | `tests/core/test_core_imports.py` |
