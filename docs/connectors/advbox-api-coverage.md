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
- **Arquivar, restaurar ou "excluir" cliente, processo e lançamento**: o ADVBOX não tem exclusão definitiva. O botão
  "excluir" do app manda `DELETE` com `action=arquivar` (lixeira), e **qualquer outra `action` restaura** o registro.
  Nenhuma tool oferece isso. `AdvboxSession.delete` só aceita `/movements/<id>`.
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
