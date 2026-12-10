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

## Fase 2

As rotas desta fase foram mapeadas pelo app web. Os filtros aceitos, os campos obrigatórios e a exigência de
confirmação aparecem em `juridiq_get_record_fields`. As tools unitárias legadas conservam os mesmos
argumentos e validam o objeto no servidor. Seus esquemas completos aparecem na consulta de campos.

O snapshot hospedado mantém 43 tools e passa de 57.479 para 39.382 caracteres na serialização JSON compacta
da lista. Os recursos de leitura agrupada passam de 53 para 123, os de download de 2 para 6, e os de escrita
agrupada de 31 para 56, contando cada recurso de escrita uma vez.

| Área | Recursos de leitura e artefatos | Rotas e projeção |
| --- | --- | --- |
| Pessoas e documentos | `person_history`, `person_field_usage`, `person_documents`, `person_document` | `GET /person/{id}/history`, `/person-custom-fields/{id}/usage`, `/docs` e `/docs/{id}/findOne`. O histórico devolve os nomes dos campos alterados. A lista de documentos usa `personId`, e os blocos são consultados por documento e pessoa. |
| Arquivos | `file_roots`, `drive_folder`, `recent_files`, `drive_zip`, `letterhead_pdf` | `GET /file/folders`, `/file/nodes/{id}`, `/file`, `/file/recents`, `POST /file/zip` e `/document-template/letterhead/convert`. As pastas usam IDs de nó. ZIP aceita até 25 arquivos explícitos de uma raiz. A conversão recebe um artefato DOCX. |
| Wiki | `wiki_pages`, `wiki_page_search`, `wiki_page_comments`, `wiki_favorites`, `wiki_trash`, `wiki_attachment` | `GET /wiki/pages/tree`, detalhe e comentários da página, `/wiki/search`, `/wiki/favorites`, `/wiki/trash` e `/wiki/attachments/url`. O detalhe inclui blocos e referências de anexos. O download confere página e tenant antes de resolver a URL. |
| Processos e publicações | `lawsuit_field_usage`, `linked_lawsuits`, `lawsuit_registration_preview`, `publication_lawsuit_prefill`, `publication_count`, `publication_monitors`, `publication_tribunal_scopes`, `publication_linked_records` | `GET /law-suit-custom-fields/{id}/usage`, `/lawSuit/linked/{id}`, `/lawSuit/cnj/{processNumber}` e as rotas de contagem, configurações, escopos, preenchimento e vínculos em `/publication`. As projeções retornam referências e indicadores sem termos monitorados ou cadastro das partes. |
| Agenda | `calendar_blocks`, `overdue_task_counts`, `legal_deadline_options`, `legal_deadline` | `GET /calendar-block`, `/event/overdue-count`, `/juridiq-calc/legal-deadlines/options` e `POST /juridiq-calc/legal-deadlines/calculate`. O cálculo recebe data ISO, dias e códigos do catálogo. A contagem agrega por data. |
| Tarefas, consultivo e workflows | `consulting_field_usage`, `task_board_templates`, `task_workflow_releases`, `workflow_templates`, `workflow_step_placement_rules`, `workflow_requests`, `workflow_start_items`, `workflow_start_responsibles`, `workflow_jurichat_status` | Uso de campo em `/consulting-custom-fields/{id}/usage`, catálogo de quadros e liberações por tarefa, e leituras de catálogos e opções em `/workflow`. A busca de itens para início exige termo. |
| Painel | `dashboard_home`, `dashboard_chart`, `dashboard_schedule`, `general_search`, `generic_table`, `generic_table_templates`, `productivity_metrics`, `retrospective`, `office_retrospective` | Rotas `/general`, `/generic-tables` e `/metrics`. O gráfico respeita `showMetrics`. A busca geral usa o módulo de processos provado, e a tabela genérica usa filtro de título em tarefas. |
| Relatórios | `report_presets`, `report_export`, `report_status` e download `report` | `GET /report-presets`, `POST /reports/{type}`, `GET /reports/status/{id}` e `/reports/download/{id}`. Exporta audiências, processos, pessoas, tarefas, parceiros e métricas de parceiros em XLSX com colunas e filtros por tipo. A consulta e o download usam a referência de job emitida para o tenant. A retenção no Juridiq ainda não foi aferida. |
| Financeiro | `dre_layout`, `dre_template`, `partner_options`, `partner_metrics`, `credits_summary`, `fiscal_status`, `transaction_import_preview` e quatro recursos `interest_*` | Estrutura e mapeamento de DRE, opções e métricas de parceiros, créditos por módulo, status fiscal, prévia CSV e cálculo de juros sem registro. A prévia omite dados de conciliação e a consulta de créditos omite conta, cartão e identificadores internos. |
| Apoio e calculadora | `audit_log`, `notifications`, `notification_summary`, `integration_status`, `athena_status`, `athena_learning_status`, `athena_usage_summary`, `office_preferences`, `office_oabs`, `alert_settings`, `calculation_history`, `calculation_indices`, `calculation_tables`, `calculation_table_composition` | Auditoria, resumo da própria conta, estado agregado de integrações, campos operacionais do escritório e catálogos da calculadora. As projeções excluem conversas, custos internos, consentimentos, dados de contato, destinatários e credenciais. |

Os recursos de escrita abaixo usam `juridiq_create_record`, `juridiq_update_record` ou `juridiq_delete_record`.
Nas ações confirmadas, copie o `expect` da prévia e repita os mesmos argumentos. O conector relê o estado antes de
executar. A unificação de pessoas é assíncrona. Use `people` para verificar o cadastro principal e as duplicatas após a aceitação.

| Recursos de escrita | Operação |
| --- | --- |
| `person_document`, `person_batch_tags`, `person_unify` | Criar documento vinculado, etiquetar IDs explícitos e unificar duplicatas com a mesma origem. |
| `drive_file`, `drive_rename`, `drive_move`, `drive_reorder` | Conferir nó e raiz e usar artefato do tenant. O upload faz preparação, PUT sem bearer e conclusão. Mover e renomear atuam em arquivo. Reordenar exige todos os filhos imediatos. |
| `wiki_page`, `wiki_favorite`, `wiki_attachment`, `wiki_page_move`, `wiki_page_duplicate`, `wiki_page_trash`, `wiki_page_restore` | Criar e editar páginas privadas, exigir a versão lida no PATCH, gerenciar favoritos e anexos e confirmar as ações com impacto na árvore. A exclusão permanente exige página privada na lixeira e permissão de remoção. |
| `calendar_block`, `lawsuit_batch_archive`, `lawsuit_unlink`, `movement_handled`, `movements_handled` | Bloqueio pessoal e exclusão com `canDelete`. Arquivamento e remoção de vínculos por IDs. As alterações no feed usam a página de movimentos para conferir os IDs e representam estado interno do Juridiq. |
| `task_batch_archive`, `task_reorder_subtasks`, `timesheet_cancel` | Arquivar tarefas explícitas, permutar todas as subtarefas do pai ou cancelar apontamentos pendentes selecionados. Use `task_card` para mover uma tarefa selecionada entre colunas. |
| `transaction_import`, `transaction_split`, `transaction_redistribute` | Importar uma linha CSV nova e pendente em carteira sem conexão, dividir lançamento avulso com soma em centavos e redistribuir série pendente. A prova de redistribuição veio da fase 1. |

A unificação de processos ficou fora porque a tentativa registrada foi recusada. A movimentação de uma coluna
inteira não recebe IDs de tarefa no corpo. O CRUD de presets, o CSV contábil, a geração de relatórios consultivo,
de eventos ou financeiro e os detalhes de assinatura sem resposta de sucesso ficaram fora. A escrita de
comentários de páginas depende de controle de destinatários. As rotas de criação de cálculos, envio de prompts,
operações externas e administração ficam fora do escopo desta cobertura.
