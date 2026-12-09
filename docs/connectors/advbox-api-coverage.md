# ADVBOX: cobertura da API pública pelas tools do conector

Cada operação da [API pública do ADVBOX](https://api.softwareadvbox.com.br/docs/referencia) tem, no app web, uma rota
interna (a mesma que o conector usa, com a sessão por cookie). Esta página diz qual tool cobre cada operação, como foi
provado e o que ficou de fora. Foi mapeada e provada ao vivo em 09/12/2026 no escritório do Victor, com dados de teste
fictícios ("TESTE JURISYNC - apagar"); nada de dado real de cliente está aqui.

Legenda da prova: **leitura** = GET ou POST de consulta contra o escritório; **escrita** = criado, lido de volta e
editado em item de teste, depois apagado ou arquivado; **offline** = só testes com páginas fictícias.

## Leituras

| Operação pública | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| customers/getCustomers | `advbox_list_customers` (`kind`, `state`, `city`, `originIds`, `archived`, datas de cadastro) | `GET /content/customers` | leitura |
| customers/getCustomerById | `advbox_get_customer` (com os processos do cliente) | `GET /customers/<id>/edit`, `GET /search/lawsuits/<id>` | leitura |
| customers/getCustomersBirthdays | `advbox_list_customers` com `kind=birthdays` (hoje) ou `birthdays_month` (mês atual) | `GET /content/customers?type=` | leitura. O ADVBOX não tem parâmetro de mês: só hoje e o mês corrente |
| settings/getSettings | `advbox_get_settings` (`origins`, `task_types`, `stages`, `lawsuit_types`, `groups`, `users`, `partners`, `workflows`, `courts`, `systems`, `financial`) | `GET /content/<tabela>`, `/transactions/create`, `/lawsuits/create` | leitura. `users` traz `financialAccess` (none, medium, high): diz se o usuário do conector pode editar o financeiro |
| documents/getDocuments | `advbox_list_files` (`search` busca o nome em todas as pastas) | `POST /file/search` | leitura, só por cliente. Documentos por tarefa, lançamento ou nome sem cliente: o ADVBOX não tem rota |
| documents/downloadDocument | `advbox_download_file`, `advbox_download_folder`, `advbox_save_folder` (já existiam) | `GET /files/<cliente>/<arquivo>?f=<id>&download=true` (302 para o S3) | leitura |
| lawsuits/getLawsuits | `advbox_list_lawsuits` (`captured`, `customerId`, `groups`, `lawsuitTypes`, `stages`, `subStages`, `courts`, `responsible`, `contingency`, `archived`) | `GET /content/lawsuits` | leitura |
| lawsuits/getLawsuitById | `advbox_get_lawsuit` | `GET /lawsuits/<id>/edit` | leitura. Um usuário que só consulta o processo recebe o formulário reduzido: os campos que faltam vêm `null` |
| lawsuits/getMovementsByLawsuitId | `advbox_list_movements` (`origin`: all, court, manual) | `POST /filter-movements` | leitura. O filtro `type` do ADVBOX não filtra: a origem sai do próprio andamento |
| lawsuits/getLastMovements | `advbox_list_last_movements` (`captured`, `dateFrom`/`dateTo`) | `GET /content/lawsuits` ordenado pelo andamento | leitura. O ADVBOX não tem intervalo de datas de andamento: as datas cortam só a página lida |
| lawsuits/getHistoryByLawsuitId | `advbox_get_lawsuit_history` (`kinds`, `status`, `full`) | `POST /lawsuits/history/<id>` | leitura |
| tasks/getPosts | `advbox_search_tasks` (`column`: start, date_deadline, created_at, completed), `advbox_list_agenda` (`includeOverdue`) | `POST /content/posts`, `GET /fullcalendar`, `GET /schedules/overdue` | leitura. Não há filtro por processo nem lista "todas" (pendentes e concluídas são duas chamadas) |
| publications/getPublications | `advbox_list_publicacoes` (janela de 31 dias validada), `advbox_get_activity` (título e texto da intimação) | `GET /content/publications`, `GET /posts/<id>/edit?autoread=0` | leitura. Sem `received_at`, `term` nem `publication_url` próprios; mais de 31 dias: `advbox_get_lawsuit_report` |
| transactions/getTransactionById | `advbox_get_transaction` | `GET /transactions/<id>/edit` | leitura (o lançamento de teste do explorador). Um 404 pode ser falta de permissão financeira |

## Escritas (sob `ADVBOX_ALLOW_WRITES`, todas com `dryRun`)

| Operação pública | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| customers/createCustomer | `advbox_create_customer` | `POST /customers` | escrita. Recusa CPF/CNPJ já cadastrado antes de enviar; o ADVBOX não devolve o id, que é achado listando antes e depois |
| (editar cliente) | `advbox_update_customer` | `POST /customers/<id>` com `_method=PUT` | escrita. Reenvia o formulário inteiro e confere relendo |
| lawsuits/createLawsuit | `advbox_create_lawsuit` | `POST /lawsuits` | escrita. Etapa que dispara fluxo de trabalho é recusada (criaria tarefas); CNJ existente é recusado. CNJ real: offline (o servidor só aceita número que existe) |
| lawsuits/updateLawsuit | `advbox_update_lawsuit` (+ `advbox_update_lawsuit_stage` para fase e etapa) | `POST /lawsuits/<id>` com `_method=PUT` | escrita. Formulário reduzido (sem grupo, tipo, responsável) é recusado: salvá-lo apagaria esses campos |
| lawsuits/createLawsuitMovement | `advbox_create_movement`, `advbox_delete_movement` | `POST /movements`, `DELETE /movements/<id>` | escrita. O mesmo texto no mesmo dia volta como duplicado; só andamento manual apaga |
| tasks/createPost | `advbox_create_task` (`local`, `important`, `urgent`, `displaySchedule`, `endDate`, `endHour`) | `POST /posts` | escrita. Recorrência não foi provada e não é enviada |
| transactions/createTransaction | `advbox_create_transaction` (despesa ou receita) | `POST /transactions` | offline e `dryRun` ao vivo; a criação foi provada pelo explorador. Não repetida ao vivo porque o ADVBOX não deixa este usuário editar nem arquivar o lançamento: sobraria outro item de teste |

## O que não existe nas tools, e por quê

- **Listagem geral do financeiro** (transactions/getTransactions): `GET /content/transactions` responde 404 "Does not open
  for regular users" para este usuário. O substituto por processo é a seção Financeiro de `advbox_get_lawsuit_report`.
- **Editar lançamento** (transactions/updateTransaction): `POST /transactions/<id>` com `_method=PUT` responde 402 sem o
  acesso financeiro completo. Não provado, não implementado.
- **Boleto e cobrança**: contas Asaas e cartões de crédito são recusados em `advbox_create_transaction`;
  `enable_ticket` nunca é enviado.
- **Exclusão definitiva** de cliente, processo, lançamento, modelo ou workflow: o ADVBOX não tem. O botão "excluir" do app
  manda `DELETE` com `action=arquivar` (lixeira) e **qualquer outra `action` restaura** o registro. Arquivar e restaurar
  existem em `advbox_update_archive`, que só recebe `archived: bool` (o código mapeia para `arquivar`/`desarquivar`) e
  `AdvboxSession.delete` só aceita esses dois valores, nas rotas de cliente, processo, workflow e modelo, e a rota de
  andamento manual. Lançamento continua sem arquivar.
- **Datas de fechamento, trânsito em julgado e arquivamento** do processo (`closureDate`, `finalJudgmentDate`,
  `archivingDate` em `advbox_update_lawsuit`) existem na API pública e no formulário, mas não foi provado ao vivo se
  preenchê-las muda o estado do processo no ADVBOX. Use com a confirmação do usuário.
- **Ciência**: o ADVBOX não registra ciência de tribunal; ler o texto de uma intimação (`advbox_get_activity`, com
  `autoread=0`) não a marca como lida. As tools ficam como `READ_ONLY` e não devolvem o bloco `ciencia`.

## Correções feitas junto

- `advbox_update_task` zerava `important` e `urgent`: o formulário de edição não os traz marcados e o ADVBOX os guarda
  por usuário. O conector lê o estado do usuário na linha da listagem (ou na agenda do dia) e o reenvia; se não
  conseguir ler, recusa a edição em vez de zerar.
- `advbox_get_activity` devolvia título vazio numa intimação (o `<h1>` tem `style`) e não trazia o texto: agora devolve
  `title` e `description`.
- `advbox_list_publicacoes` valida a janela de 31 dias e responde `invalid_input` com o próximo passo, no lugar do 422.
- `advbox_search_tasks` aceita `column` (`start`, `date_deadline`, `created_at`, `completed`).
- Listas grandes respondem 413 do ADVBOX como `invalid_input` pedindo filtro mais estreito.

## Fase 2: rotas internas do app (mapeadas e provadas em 09/12/2026)

Mesma legenda. As rotas vêm dos mapas de exploração da fase 2 (tenant do Victor, só artefatos "TESTE JURISYNC - apagar").
Todas as escritas têm `dryRun`, passam por `ADVBOX_ALLOW_WRITES` e confirmam por releitura. Prova **ao vivo** foi feita
pela camada MCP (as próprias tools), exceto onde diz **offline**.

### Arquivos da nuvem do cliente

| Operação | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| Criar pasta | `advbox_create_folder` (já existia) | `POST /file/create-folder` | escrita |
| Upload (agora também na **raiz**, `folder=""`; extensão validada antes: jpg jpeg png gif bmp pdf doc docx xls xlsx ods odt odp mp3 mp4 wma avi csv zip txt msg; nome gravado ganha o sufixo `_nnnn`) | `advbox_upload_files` | `POST /s3` (`path_filter` vazio = raiz) | escrita (raiz e pasta); `.exe` recusado antes de enviar |
| Renomear arquivo ou pasta | `advbox_update_file` (`newName`) | `POST /file/rename` | escrita; o fileId não muda e a pasta leva os arquivos |
| Mover arquivo (pasta ↔ raiz) | `advbox_update_file` (`moveTo`) | `POST /file/move` | escrita. `Compartilhados` (expõe a outro escritório) e pastas de sistema são recusados |
| Apagar arquivo ou pasta **vazia** | `advbox_delete_file` | `POST /s3` com `_method=DELETE` | escrita. Apaga de verdade; a descrição avisa dos processos vinculados (`linkedLawsuits`) |
| Listar (agora inclui os `.advbox` do editor e `linkedLawsuits`) | `advbox_list_files` | `POST /file/search` | leitura |
| Anexo em tarefa | `advbox_create_task` / `advbox_update_task` (`attachments`) | `POST /s3` (`root=posts`) + `POST /posts` | fase 1 |

Fora: vincular arquivo a processo (`/lawsuits/{id}/files/*`, 404 neste escritório: recurso não habilitado), foto do cliente,
marca d'água, `document/mailer`, `document/{id}/public`, `document/rating`, `library/lawx-token`.

### Modelos de documento e geração

| Operação | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| Listar modelos (`own`, `public`, `archived`; catálogo de campos com `scope=fields`) | `advbox_list_templates` | `POST /library` | leitura |
| Ler um modelo (texto com `[[Campos]]`, cortado pelo teto) | `advbox_list_templates` (`templateId`) | `GET /documents/{id}/edit` | leitura |
| Criar modelo (`is_public=0` sempre; avisa campo desconhecido) | `advbox_create_template` | `POST /documents` | escrita |
| Editar modelo | `advbox_update_template` | `POST /documents/{id}` (`_method=PUT`) | escrita |
| Arquivar / restaurar modelo | `advbox_update_archive` (`kind=template`) | `DELETE /documents/{id}` | escrita |
| **Gerar** documento de um modelo para cliente (e processo) | `advbox_create_document` (`outputs`: `advbox`, `pdf`, `pdf_cloud`) | `GET /document?documents[]=`, `POST /document/placeholders`, `POST /document/pdf`, `POST /document/files` | escrita |

O ADVBOX **não mescla** os `[[Campos]]` no servidor (é o editor do navegador que faz): o conector faz o mesmo, com os dados
de `placeholders` (cliente, processo, usuário, escritório), e depois chama `document/pdf`. `advbox` grava um `.advbox` na raiz
da nuvem do cliente (nome com data e hora); `pdf` salva o PDF na pasta de documentos compartilhada; `pdf_cloud` envia o mesmo
PDF à raiz da nuvem. A resposta traz só contagens e nomes de campos (`merged`, `blank`, `unknown`), nunca os valores. Campos
sem valor ficam `____________`. Fora: `document/thumb` (500), e-mail, publicar na biblioteca.

### Pessoas, processos e quadro CRM

| Operação | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| Busca global (pessoas e processos; termo >= 3 caracteres) | `advbox_search_records` | `POST /search` | leitura |
| CPF/CNPJ já cadastrado | `advbox_search_records` (`mode=tax_id`) | `POST /customers/exists/{valor}` | leitura |
| Tribunal e ramo pelo CNJ | `advbox_search_records` (`mode=cnj`) | `POST /autocomplete-process` | leitura. Pede CNJ com DV válido (`00` nunca é) |
| Quadro CRM por fase, com totais | `advbox_get_board` | `POST /board-crm`, `POST /crm-performance` | leitura |
| Mover processo de etapa | `advbox_update_lawsuit_stage` (já existia) | `PUT /lawsuits/{id}` | fase 1. O `POST /kanban/toggle` do quadro não é usado: o `PUT` cobre fase e etapa e é confirmado por releitura |
| Arquivar / restaurar cliente, processo, workflow, modelo | `advbox_update_archive` | `DELETE /customers\|lawsuits\|workflows\|documents/{id}` | escrita |
| Partes do processo (clientes e contrárias) | `advbox_update_lawsuit` (`customerIds`, `contraryIds`) | `PUT /lawsuits/{id}` (`customer_list[]`, `contrary_list[]`) | escrita. `account_list[]` (compartilhar com parceiro) nunca é enviado |

Fora: `POST /finder` (consulta dados de terceiros pelo CPF), parceiros e convites, `kanban/toggle-board`, desfazer fase.

### Tarefas

| Operação | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| Concluir | `advbox_complete_task` | `POST /posts/status/{id}` | fase 1 |
| Reabrir | `advbox_complete_task` (`reopen=true`) | `POST /posts/done/{id}` (`done=0`) | escrita. A recusa de tarefa retroativa é **offline** |
| Comentar / responder (responsável só o usuário logado, sem SMS nem e-mail) | `advbox_create_comment` | `POST /posts` (forma `answer`) | escrita. O tipo "COMENTÁRIO" é achado em `POST /tasks/autocomplete` |
| Atividade e respostas do processo | `advbox_list_comments` | `POST /posts/answers` | leitura |
| Busca de tarefas | `advbox_search_tasks` | `POST /content/posts` | fase 1 |

Fora: `post-events` (e-mail e encaminhar), `ai_task`, Justin-e e Donna, `markasread`, atribuir a colega.

### Workflows e automações

| Operação | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| Listar workflows (ativos e arquivados, com nº de tarefas e etapa) | `advbox_list_workflows` | `GET /content/workflow` | leitura |
| Ler os passos de um workflow | `advbox_list_workflow_tasks` | `POST /workflow/tasks` | fase 1 |
| Criar e editar workflow (nome em maiúsculas, até 40 caracteres; 1 a 20 tarefas) | `advbox_create_workflow`, `advbox_update_workflow` | `POST /workflows`, `POST /workflows/{id}` | escrita |
| Arquivar / restaurar workflow | `advbox_update_archive` (`kind=workflow`) | `DELETE /workflows/{id}` | escrita |
| Automações (Flowter), **só leitura** | `advbox_list_automations` | `GET /content/automations`, `POST /automations/{id}` (abre o editor), `GET /automations/{eventId}/edit` | leitura. Eventos `http`/`sms` aparecem só pelo cartão |

Fora: criar, editar, ligar ou desligar automação (já nasce ligada e pode disparar HTTP/SMS), termos monitorados (cobrança de
R$ 35/mês acima do plano), vínculo de workflow com etapa.

### Configuração e relatórios (só leitura)

| Operação | Tool | Rota interna | Prova |
| --- | --- | --- | --- |
| Tabelas de configuração, com `archived` e a tabela `squads` (times) | `advbox_get_settings` | `GET /content/<tabela>` | leitura |
| Painel do usuário (pendentes, concluídas, pontos) | `advbox_get_report` (`report=my_panel`) | `POST /user-performance` | leitura. Não aceita filtros: o ADVBOX devolve o mesmo |
| Produtividade por usuário | `report=productivity` | `POST /management/productivity` | leitura |
| Tarefas vencidas por tipo | `report=overdue` | `POST /management/overdue-tasks` | leitura |
| Tempo de vida e honorários | `report=lifetime` | `POST /management/lifetime`, `lifetime-type` | leitura |
| Despesas (período de até 2 anos; a consulta é pesada e usa um timeout maior só nela) | `report=expense` | `POST /management/expense` | leitura |

Fora: exportações `report/*` (mandam e-mail), `management/productivity-overview` (404), metas, caixa de entrada e avisos do
escritório (formulários de configuração), usuários, permissões, conta, assinatura, tokens, certificado e SSO.

### Limites conhecidos

- `GET /customers/<id>/edit` de um id que não existe **redireciona**; a sessão lê isso como "sessão expirada" e refaz o
  login uma vez. Vale para `advbox_get_customer` e para `customerIds`/`contraryIds` de `advbox_update_lawsuit` com id errado.
- Listagens em rajada (várias buscas seguidas de pessoas ou arquivos) recebem 413 do ADVBOX; o conector espera e tenta de novo
  nas leituras de arquivos e responde `invalid_input` com o próximo passo nas demais.
- O `tools/list` do ADVBOX passou de 39 para 54 tools; o teto de superfície foi de 55.104 para 66.305 caracteres (os
  `title` que o pydantic deriva do nome de cada argumento saem do schema, o que já devolve cerca de 7 mil caracteres).
