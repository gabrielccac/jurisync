# Juridiq — cobertura das tools MCP

O conector usa o bearer do login web nas rotas da API pública e do app. A cobertura abaixo vem dos mapas de
dezembro de 2026. Os testes desta implementação usam respostas fictícias e verificam método, rota, argumentos e
projeção. As tools operam no sistema de gestão do escritório e não registram ciência em tribunal.

## Leituras

Em `juridiq_read_records` e `juridiq_read_finance`, escolha o `resource` e passe `id` para o detalhe ou para indicar
o registro pai de uma coleção. `juridiq_get_record_fields` lista os filtros aceitos e os campos obrigatórios de cada recurso.
Reutilize os argumentos originais e aplique as substituições em `next` para ler mais. `textOffset` percorre o JSON serializado
de um registro ou página grande. Concatene os trechos de `text` na ordem em que foram devolvidos.

| Recurso ou tool | Rotas verificadas no mapa | Uso |
| --- | --- | --- |
| `people`, `person_origins`, `person_fields` | `GET /person/`, `/person/{id}`, `/person-origin/`, `/person-custom-fields/` | Buscar por nome, documento só com dígitos ou telefone como cadastrado. Consultar origens pelo nome e campos pelo ID. |
| `juridiq_list_files` | `GET /file/people/{id}`, `/file/law-suits/{id}`, `/file`, `/file/nodes/{id}` | Listar arquivos ou pastas. Use `nodes=true` para identificar nós do app antes de excluir ou criar uma subpasta. |
| `wiki_notes`, `wiki_search`, `wiki_comments` | `GET /wiki/notes/`, `/wiki/notes/{id}`, `/wiki/notes/search`, `/wiki/notes/{id}/comments` | Ler Markdown, versão ou discussão de uma nota. |
| `audiences`, `juridiq_list_events`, `juridiq_get_event` | `GET /audience/`, `/audience/{id}`, `/event/`, `/event/{id}` | Consultar audiências e agenda. |
| `movements`, `movement_count` | `GET /movements/`, `/movements/count` | Feed do escritório, com filtros de leitura, origem, processo e data. O feed usa UUIDs. A rota por processo traz IDs legados e `movementUid`. |
| `action_types`, `action_groups`, `risk_levels`, `lawsuit_fields` | `GET /typeAction/`, `/actionGroup/`, `/degree-of-risk/` e seus detalhes, `/law-suit-custom-fields/` | Encontrar IDs e nomes para gravar processos. A lista de campos contém os ativos. |
| `monitoring_queue`, `monitoring_issues` | `GET /lawSuit/v2/monitoring/queue`, `/lawSuit/v2/monitoring/issues` | Filtrar por número ou status. A fila inclui todos os processos monitorados. A paginação por `offset` é local. |
| `subtasks`, `task_fields` | `GET /task/{id}`, `/task-custom-fields/` | Ler subtarefas pelo ID da tarefa e encontrar IDs de campos. |
| `board_tree`, `archived_board_tree`, `board_folders`, `task_board` | `GET /task-board/show-folder-board-column`, `/show-archived-folder-board-column`, `/list-folders` sob o mesmo prefixo, `POST /task-board/list-column-with-tasks-by-board` | Consultar estrutura, arquivados e tarefas por quadro. O POST de consulta funciona com escritas desativadas. |
| `timesheets`, `juridiq_download_artifact` com `timesheet_report` | `GET /time-sheet/`, `/time-sheet/{id}`, `/time-sheet/report` | Ler apontamentos e gerar Excel ou PDF como artefato. |
| `workflows`, `workflow_catalog`, `workflow_states`, `workflow_state_options`, `workflow_instances`, `workflow_pending` | `GET /workflow/`, `/{id}`, `/catalog`, `/states`, `/states/options`, `/instances`, `/instances/{id}`, `/pending` sob o mesmo prefixo | Consultar definições, passos, instâncias e pendências. Sem filtro de status, a lista de instâncias mostra as ativas. |
| `signatures`, `signature_count`, `signature_history`, `signature_batches`, `juridiq_download_artifact` com `signed_document` | `GET /signature/`, `/{id}`, `/count`, `/history/{id}`, `/batch`, `/download/{documentKey}` sob o mesmo prefixo | Consultar status, histórico e PDF assinado como artefato. O conector resolve a chave do documento a partir do ID. |
| `consulting`, `funnels`, `consulting_columns`, `consulting_fields` | `GET /consulting/`, `/funnels/`, `/consulting-columns/` e seus detalhes, `/consulting-custom-fields/` | Consultar atendimentos, etapas e campos. A lista de colunas devolve a configuração leve. |
| `transactions`, `accounts_payable`, `balance`, `installments`, `payments` | `GET /financial/transactions`, `/{id}`, `/balance`, `/{id}/installments`, `/{id}/payments` sob o mesmo prefixo | `accounts_payable` seleciona despesas pendentes. Na listagem use `transactionId`. |
| `bills`, `categories`, `cost_centers`, `partners`, `bank_accounts` | `GET /financial/bills`, `/categories`, `/cost-centers`, `/partners`, `/bank-accounts` sob o mesmo prefixo, com detalhe em carteiras, categorias e parceiros | Consultar carteiras financeiras, centros de custo e contas bancárias. |
| `bank_statement`, `bill_statement`, `cash_flow`, `cash_flow_statement`, `cash_flow_entries`, `dre`, `aging` | `GET /financial/bank-accounts/{id}/statements`, `/financial/bills/{id}/statement`, `/financial/reports/cash-flow`, `/financial/reports/cash-flow/statement`, `/financial/reports/cash-flow/statement/entries`, `/financial/reports/dre`, `/financial/aging` | Extratos, fluxo de caixa, DRE por mês e aging a pagar ou receber. |

## Escritas

As tools exigem o grant `JURIDIQ_ALLOW_WRITES`. Em `juridiq_delete_record` e `juridiq_delete_file`, use `dryRun`
para conferir o alvo e passe seu valor atual em `expect` para executar. A exclusão relê o registro e recusa divergências.
O valor esperado pode ser um nome, título, assunto, descrição, conteúdo ou valor de pagamento.

| Recurso ou tool | Rotas verificadas no mapa | Comportamento |
| --- | --- | --- |
| `person`, `person_origin`, `person_field` | POST e PATCH nas coleções e nos detalhes, DELETE unitário em `/person/{id}`, `/person-origin/{id}`, `/person-custom-fields/{id}` | Apagar pessoa leva seus arquivos. Excluir origem desvincula pessoas. DELETE de campo arquiva a definição. |
| `juridiq_upload_person_file`, `juridiq_create_file_folder`, `juridiq_delete_file` | `POST /file/people/{id}/json`, `POST /file/sub-folders`, `DELETE /file?nodeId=`, `DELETE /file/folder?nodeId=` | Upload usa artefato do tenant de até 10 MB e aceita `folderId`. Pastas e exclusão usam as rotas comuns do app para pessoa e processo. |
| `wiki_note`, `wiki_comment` | `POST /wiki/notes/`, `PATCH/DELETE /wiki/notes/{id}`, `POST /wiki/notes/{id}/comments` | Nota privada por padrão, edição pela versão lida e exclusão para a lixeira. Comentários podem notificar participantes. |
| `audience`, `event`, `juridiq_create_event` | `POST /audience/`, `PATCH/DELETE /audience/{id}`, `POST/DELETE /event/`, `PATCH /event/{id}` | Reagendar, concluir e excluir. Criação de audiência e de evento desativa lembretes e gatilhos. Alterações e exclusões de evento abrangem a ocorrência indicada. |
| `manual_movement` | `POST/PATCH/DELETE /lawSuit/movements` | Andamento privado. Para editar ou apagar, use o `movementUid` do andamento manual e o processo em `parentId`. |
| `action_type`, `action_group`, `risk_level`, `lawsuit_field` | POST, PATCH e DELETE em `/typeAction/`, `/actionGroup/`, `/degree-of-risk/`, `/law-suit-custom-fields/` | Alterar os catálogos do escritório. DELETE de campo arquiva. |
| `subtask`, `task_comment`, `task_card` | `POST/DELETE /task/subtasks`, `PATCH /task/subtasks/{id}`, `POST /comment/`, `PATCH/DELETE /comment/{id}`, `PATCH /task/kanban/{id}` | Comentar e responder com o usuário logado, mover cartão para uma coluna e posição, gerenciar subtarefas. Excluir um comentário pai leva as respostas. |
| `board_folder`, `board`, `board_column` | `/task-board/create-*`, `/task-board/update-*/{id}`, `/task-board/delete-*/{id}` | Excluir pode afetar itens subordinados. `saveToId` usa a opção do app de preservar itens movendo-os para outro destino. |
| `timesheet` | `POST /time-sheet/`, `PATCH/DELETE /time-sheet/{id}` | Criar, pausar, retomar, concluir ou cancelar pelo status. Apontamento de tarefa pode iniciar o cronômetro na criação. |
| `workflow` | `POST /workflow/`, `PATCH/DELETE /workflow/{id}` | Criar pausado e editar definições pausadas. |
| `consulting`, `consulting_register`, `funnel`, `consulting_column` | POST, PATCH e DELETE em `/consulting/`, `/consulting/register`, `/funnels/`, `/consulting-columns/` | Abrir atendimento, registrar histórico, mover cartão e organizar funil. |
| `transaction`, `transaction_settlement`, `payment` | `POST/DELETE /financial/transactions`, `PATCH /financial/transactions/{id}`, `PATCH /financial/launchs/{id}`, `POST /financial/transactions/{id}/payments`, `PATCH/DELETE /financial/transactions/{id}/payments/{paymentId}` | Valores em reais. Contas a pagar são lançamentos `outcoming` pendentes. Baixa e estorno atuam em um lançamento. Em parcelamento, envie o valor total. |
| `category`, `cost_center`, `partner`, `bill` | POST, PATCH e DELETE unitário em `/financial/categories`, `/financial/cost-centers`, `/financial/partners`, `/financial/bills` | Administrar os cadastros do financeiro. PATCH de categoria exige nome, cor, ícone e tipo. PATCH de carteira exige nome. |

## Correções e limites

- POST e PATCH vazios enviam `{}` em JSON. Em 401, o cliente verifica a sessão compartilhada antes de tentar
  um novo login. A tentativa de recuperação é única. Um 429 no login informa o limite de requisições.
- `juridiq_get_lawsuit` inclui partes, grupo, tipo e risco via `fullQuery=true`. Etiquetas aceitam o módulo `eventos`.
  Uma página cheia de etiquetas oferece a próxima página mesmo se o total informado pelo Juridiq for menor.
- `juridiq_list_tasks` recusa `parentTaskId` e `taskColumnId` antes de consultar a API. Use o detalhe da tarefa e
  `taskKanbanColumnIds`, respectivamente. A combinação `responsible` com `isUniqueResponsible=true` é recusada.
  O Juridiq ignora `isPrivate` e `status` nessa listagem.
- Respostas MCP têm teto de 60.000 caracteres. As tools projetam usuários, pessoas, assinaturas e registros financeiros.
  O relatório de horas usa `Accept: */*` e PDFs, planilhas e uploads usam o armazenamento de artefatos por tenant.
  No serviço hospedado, a entrada HTTP de artefatos aceita PDFs.
- O mapa comprova o upload por pasta na rota de pessoa e lista arquivos de processo. O upload JSON de processo foi
  registrado como não executado por segurança e ficou fora das tools. As operações de pasta e exclusão em processo
  reutilizam as rotas genéricas de nós do app e têm testes offline para esse escopo.
- A cobertura exclui cobranças e conexões bancárias, fechamento de períodos, configuração de DRE, contratos de
  honorários, envio e lembretes de assinatura, ativação de monitoramento, execução de instâncias de workflow,
  criação de usuários e alterações de notificações.
