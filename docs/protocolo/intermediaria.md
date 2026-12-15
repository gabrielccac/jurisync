# Juntada em processo em andamento

Reconhecimento autenticado em 12/12/2026. O Acervo do PJe e a Relação de Processos do Eproc forneceram os casos da carteira do advogado. A coleta usou GET e postbacks de leitura para buscar processos, abrir abas e carregar opções. Os retornos de catálogo foram reduzidos aos campos de domínio e os formulários foram reconstruídos com os controles relevantes. As fixtures omitem dados dos autos, valores pessoais e credenciais. Nenhuma peça foi aberta, anexada, salva, assinada, protocolada ou excluída.

## PJe JSF

**Entrada.** No Acervo, o atalho **Peticionar nos autos** abre `GET /pje/Processo/ConsultaProcesso/Detalhe/listProcessoCompletoAdvogado.seam?id=<ID>&ca=<CHAVE>&aba=tbAnexar`. No TJBA 1G, a página retornou o controle **Juntar documentos**. O postback de `navbar:linkAbaIncluirPeticoes` abriu a aba no formulário `formularioUpload`. A chave `ca` veio do link no Acervo.

**Entrada pelo número.** TJDFT 1G, TRF1 1G e TJBA 1G serviram `GET /pje/Processo/CadastroPeticaoAvulsa/listView.seam`. O formulário `fPP` separa as partes de `<CNJ>` e oferece a ação Pesquisar. O menu também referencia `CadastroPeticaoAvulsa/peticaoavulsa.seam`. O reconhecimento parou na tela de busca dessa variante. Para processos da carteira, o atalho do Acervo fornece a entrada já vinculada ao processo. [FAQ do PJe no TJDFT](https://www.tjdft.jus.br/informacoes/perguntas-mais-frequentes/processo-judicial-eletronico-pje)

**Formulário no TJBA.** `cbTDDecoration:cbTD` é obrigatório. A lista tem 56 opções selecionáveis, incluindo rótulos repetidos com valores distintos. A seleção de **Petição** preencheu a descrição com o nome do tipo. Descrição e número opcional têm até 255 caracteres. Há um checkbox **Sigiloso**. A troca de tipo revelou `raTipoDocPrincipal`, com **Arquivo PDF** ou **Editor de texto**, inicialmente marcado no editor. Ao selecionar PDF, a tela mostrou um seletor de arquivo principal com limite de 10 MB. O fragmento HTML expôs `docPrincipalEditorTextArea` e **Salvar**. [Fixture TJBA 1G](../../tests/connectors/pje/fixtures/intermediaria/tjba-1g.html)

**Rascunho e envio.** O botão **Salvar** do editor é separado da assinatura. O manual do TJDFT também mostra que a inclusão e classificação de anexos ocorrem antes de **Assinar documento(s)**. A coleta no TJBA parou antes de salvar o principal. Ficaram pendentes a lista de tipos de anexo, o limite por anexo e a quantidade máxima, os campos obrigatórios do PDF depois de selecionado e a confirmação de persistência após fechar o editor. O TJDFT expôs **Documentos não assinados** em `/pje/Painel/advogado/consultaDocnaoAssinado.seam`, com filtro por número, sem linhas na consulta. Nenhuma linha de juntada existente foi identificada para confirmar seu ID, reabertura ou exclusão. [Manual do TJDFT, aba Incluir petições e documentos](https://www.tjdft.jus.br/servicos/carta-precatoria/manual-juizo-deprecante-carta-precatoria-novo-janeiro2025.pdf/@@download/file/Manual%20Ju%C3%ADzo%20Deprecante%20%28carta%20precat%C3%B3ria%29%20-%20NOVO%20Janeiro2025.pdf#page=7)

**Instalações.** O TJDFT autenticou, mas o Acervo consultado ficou vazio. O TRF1 anunciou o atalho com `aba=tbAnexar` e devolveu a página de detalhes do processo. A página devolvida para aquele caso não trouxe **Juntar documentos** no menu recebido. O TJBA trouxe a ação em dois controles do menu, incluindo o controle que efetivamente abriu a aba. A lista **Documentos não assinados** apareceu no painel do TJDFT. Os painéis lidos de TRF1 e TJBA não anunciaram a mesma rota.

## PJe-JT KZ

**Entrada.** Para o advogado habilitado, a aplicação anuncia **Peticionar** em `/pjekz/processo/<ID>/anexar`. O ID vem do Acervo Geral. A tela usa `GET /pje-comum-api/api/processos/id/<ID>/documentos/minuta/A/parametros`. Esse GET retornou a estrutura **Anexar Documentos Usuários Externos** nos dois TRTs. A entrada por número tem as rotas `/pjekz/peticionamento/peticionamento-avulso` e `/pjekz/peticionamento/peticionamento-avulso/<CNJ>`. A própria tela indica que a variante avulsa é para quem ainda não consta como representante habilitado naquele processo.

**Formulário.** O componente da aplicação expõe tipo, título/descrição, sigilo quando permitido e alternância PDF/editor HTML. O PDF é o padrão do papel de advocacia. O tipo do principal é obrigatório. O formulário valida a descrição quando o campo está ativo e controla sua edição conforme o papel e a seleção do tipo. O principal PDF pode usar o nome do arquivo como descrição inicial. Cada anexo tem classificação própria. O catálogo observado traz 147 entradas, 52 habilitadas para principal em PDF e HTML e 95 para anexos. O parâmetro autenticado `PARAMETRO_TAMANHO_MAXIMO_ARQUIVO_PDF` retornou 10 MB no TRT10 e no TRT20. O teto de quantidade de anexos não apareceu nos parâmetros consultados. [Fixture TRT10 1G](../../tests/connectors/pje_kz/fixtures/intermediaria/trt10-1g.json)

**Rascunho.** O código da tela lê e grava metadados da minuta em `/processos/id/<ID>/documentos/minuta/A/metadados` via GET e POST, respectivamente. O GET retornou HTTP 204 em ambos os casos consultados. A tela reaproveita o editor **Peticionar** para recuperar a minuta em elaboração e oferece **Excluir minuta em elaboração**. O código liga a exclusão a `DELETE /processos/id/<ID>/documentos/id/<ID_DOCUMENTO>`, com confirmação na interface. Isso distingue o ID do documento do ID do processo. Sem uma minuta existente, ficaram abertas a confirmação do identificador retornado pela gravação, a retomada em outra sessão, a visibilidade por usuário e o efeito sobre anexos na exclusão.

**Envio e instalações.** O componente tem gravação de metadados e **Assinar documento e juntar ao processo** como ações distintas. A assinatura chama o fluxo de assinatura do PJe e fica fora do preparo. TRT10 1G e TRT20 1G retornaram os mesmos rótulos e permissões de uso por formato. Na comparação por rótulo e papel, o ID da estrutura e 123 IDs de tipo diferiram entre os tribunais. Resolva o tipo no catálogo da instância de destino.

**Adapter de preparo.** O adapter resolve `<CNJ>` no Acervo Geral do advogado autenticado e confere no detalhe se o ID corresponde ao número e se a fase é Conhecimento, Liquidação ou Execução. Também confirma que o processo tramita na própria instância, como faz a interface do PJe-JT antes de abrir Peticionar. Um GET 204 de metadados confirma a ausência de minuta `A` para a conta. Uma minuta sem vínculo com o job interrompe a criação. O POST dos metadados grava o PDF principal e o adapter espera um objeto com `id` do documento e `idProcesso`. A referência interna combina usuário, processo e documento, com prefixo próprio da juntada. Cada anexo usa `POST /processos/id/<ID>/documentos/`, com a referência do principal e a posição. O KZ omite `anexos` quando só há o principal. A releitura verifica os metadados da minuta e dos anexos e emite `hash_unverifiable`. Para excluir, o adapter confere a referência e o estado pendente, faz o DELETE por ID do documento e exige um novo GET 204.

**Catálogo para Protocolo.** O hosted oferece o preparo de juntada no TRT5 e TRT10 em ambos os graus, no TRT20 1G e no TST para contas com login configurado e permissão de Protocolo. Cada instalação tem seu catálogo de tipos PDF em `kz_filing/observed/juntada/`, que permite listar as opções sem login no portal. Antes de gravar, o adapter consulta os parâmetros do próprio processo e exige que os códigos e rótulos escolhidos continuem válidos. O tipo da petição coincide com o do PDF principal. A opção de sigilo segue indisponível enquanto a operação adicional de visibilidade da interface aguarda validação.

**Diagnóstico da seleção.** No TRT10 1G, o Acervo Geral retornou duas linhas em uma página, com CNJ formatado e ID numérico. O filtro que descartava toda linha com `dataArquivamento` eliminou ambas. A busca por número confirmou os mesmos IDs. O detalhe e a consulta de tramitação confirmaram fase de Conhecimento na própria instância. A lista de partes também confirmou a representação pelo advogado autenticado. O adapter agora usa o estado atual do processo para decidir a elegibilidade.

**Validação do ciclo.** Em cada instalação, um GET 204 precedeu o preparo de dois PDFs fictícios, com Manifestação como principal e Documento Diverso como anexo. O POST devolveu o ID numérico do documento principal em `id` e o ID do processo em `idProcesso`. Os dois foram registrados no checkpoint antes da conferência. As leituras foram de metadados. A visibilidade por outros perfis segue sem validação.

| Instalação | Reabertura em sessão independente | Após DELETE do principal, em outra sessão |
| --- | --- | --- |
| TRT10 1G | Principal e anexo sem assinatura, com vínculo e ordem conferidos | GET 204 da minuta e GET 404 dos metadados do anexo |
| TRT20 1G | Principal e anexo sem assinatura, com vínculo e ordem conferidos | GET 204 da minuta e GET 404 dos metadados do anexo |

## Eproc

**Entrada.** Na Relação de Processos do TJSC 1G, a pesquisa rápida de `<CNJ>` leva a `processo_selecionar`. A ação **Movimentar/Peticionar** no detalhe publicou `GET /eproc/controlador.php?acao=processo_movimento_consultar&acao_origem=movimentar_peticionar&txtNumProcesso=<CNJ>&hash=<HASH>`. O formulário também abre vazio por **Petição/Movimentação Individual**, em `GET /eproc/controlador.php?acao=processo_movimentar&hash=<HASH>`, com `txtNumProcesso` para a busca pelo número.

**Formulário.** O `frmProcessoLista` exige a seleção do **Evento a ser lançado** (`txtEvento` e `hdnEvento`). A autocomplete do processo devolveu 93 eventos. Cada arquivo pode ter tipo próprio (`txtTipo_N` e `selTipoArquivo_N`) e sigilo, com opções **Sem Sigilo (Nível 0)** e **Segredo de Justiça (Nível 1)** no seletor padrão. A observação por arquivo é exigida para certos tipos, como **OUTROS**, conforme a validação da tela. O evento pode exigir documento ou vínculo com prazo e habilitar campos complementares. A coleta não selecionou expediente. O endpoint de tipos retornou 399 opções sem filtro e 327 para o evento **PETIÇÃO** (código 52). O front-end permite adicionar mais documentos e alterar sua ordem. A tela examinada não mostrou distinção explícita entre principal e anexos, nem expôs um editor HTML inline para a petição. [Formulário TJSC 1G](../../tests/connectors/eproc/fixtures/intermediaria/tjsc-1g.html) · [Opções TJSC 1G](../../tests/connectors/eproc/fixtures/intermediaria/tjsc-1g-opcoes.json)

**Limites e anexos.** A ajuda da tela anunciou PDF e imagens até 11 MB e áudio e vídeo até 250 MB por arquivo. O máximo de quantidade não ficou demonstrado. **Confirmar seleção de documentos** chama a inclusão após selecionar os arquivos e ficou fora da coleta.

**Rascunho.** A tela ofereceu **Preparar Movimentação** (valor **Salvar para Petição Futura**), com fluxo próprio de preparação e referência a `acao_ajax=preparar_movimentacao`. **Movimentações pendentes**, em `movimentacao_preparada_listar`, abriu sem linhas. Seu JavaScript vincula a desativação de uma linha a `hdnInfraItemId` e ao POST `movimentacao_preparada_desativar`, com confirmação. O formulário de juntada carrega a chave `idProcessoPendenteMovimentacao` na URL. A lista vazia impediu confirmar a relação dessas chaves com o ID retornado ao salvar e o link exato para reabrir a linha.

**Envio e instalações.** **Peticionar** (`sbmMovimentar`) executa a validação e submete `frmProcessoLista`. A lista de pendentes também anuncia o POST `movimentacao_preparada_peticionar`. A interface contém código para assinatura digital. A sequência de assinatura, a eventual confirmação final e a visibilidade do rascunho para outros usuários ficaram por validar. Os dois graus do TJSC passaram pelo ciclo de minuta. A experiência anterior do TRF4-PR cobre a inicial.

## Conferência antes da gravação

O operador pode executar `uv run python -m tools.check_juntada <tenant>` no ambiente do
cofre, com um JSON de `JuntadaRequest` na entrada padrão. A saída contém apenas o resultado
da conferência, a quantidade de opções e a indicação de conferência dos tipos de anexo,
ou um código de erro. O comando abre uma sessão dedicada e a fecha ao terminar.
Ele não acessa os bytes dos PDFs, não salva minuta e não chama a assinatura.

Na conferência autenticada de 12/12/2026, o Acervo do TJBA 1G levou ao seletor de PDF
com 56 tipos de principal. No TRF1 1G, três processos ofereciam o atalho Peticionar
sem a aba Juntar documentos. Outro processo abriu a aba, com 81 tipos, e permitiu
selecionar PDF para Manifestação. O TJDFT 1G não apresentou processos na carteira
consultada. A conferência exige a aba no processo solicitado e não usa a petição avulsa
como alternativa. A escolha dos tipos depende do catálogo da sessão, inclusive quando
dois códigos têm o mesmo rótulo. A classificação de anexos ainda depende do primeiro salvamento.

No TJSC 1G a conferência consultou a carteira e as movimentações pendentes, verificou
o número no formulário e obteve os 327 tipos do evento PETIÇÃO. Os dois botões de
preparo da tela executam a mesma ação. O contador de documentos começa em zero.
A tela pediu a escolha do usuário da movimentação futura. O formulário auxiliar
apresentou uma única opção já selecionada. O comando confere o destino do formulário,
o número do processo, o campo de movimentação pendente vazio e a ação específica
de preparação futura. Ele recusa seleções adicionais e responsáveis ambíguos.
Nenhuma seleção foi enviada.

## Preparo hospedado de juntada

O registro para JSF e Eproc inclui os dois graus do TJBA, TRF1 e TJSC. A conta precisa de
login configurado e permissão de Protocolo para o portal. A opção de inicial é
independente. TJDFT 1G permanece sem preparo de juntada por falta de processo no Acervo.

| Portal | Pedido | Principal | Anexo |
| --- | --- | --- | --- |
| TJBA 1G e 2G | `peticao` | `peticao` (Petição) | `anexo` (Outros documentos) |
| TRF1 1G e 2G | `peticao` | `peticao` (Manifestação) | `anexo` (Documentos Diversos) |
| TJSC 1G e 2G | `52` (PETIÇÃO) | `13` (PETIÇÃO) | `262` (Anexo) |

Os seis perfis aceitam PDFs sem seleção de sigilo. No PJe, use nomes distintos e
omita a descrição do anexo ou use o nome sem extensão. No TJSC, coloque o principal
primeiro e use descrições de até 100 caracteres ASCII imprimíveis. O adaptador
atribui nomes técnicos aos PDFs e usa as descrições para conferência. O perfil
atual exige a lista de pendências vazia ao criar e uma única linha ao excluir.
Se houver outras pendências, o preparo para e pede conferência.

## Ampliação em 12/12/2026

Cada teste usou dois PDFs fictícios, sem assinatura ou protocolo. A execução foi
serial, com registro local da etapa e do vínculo antes de avançar. A conferência
remota vale para os metadados disponíveis. Não comprova igualdade dos bytes nem
a visibilidade por outras contas.

| Instalação | Releitura independente | Confirmação da exclusão em nova sessão |
| --- | --- | --- |
| TRT5 1G e 2G, TRT10 2G, TST | Manifestação e Documento Diverso, vínculo, ordem e estado sem assinatura | GET 204 da minuta em cada instalação. Sem consulta separada do anexo por ID. |
| TJBA 2G, TRF1 2G | Principal e um anexo vinculados ao pedido | Editor vazio e ID ausente na grade |
| TJSC 2G | Evento 52 com os dois documentos vinculados à movimentação pendente | Pendência ausente e editor sem documentos do teste |

No primeiro teste do TRF1 2G, a releitura exibiu um expediente selecionado. O
preparo parou antes do anexo. A linha exclusiva do principal foi conferida pelo
ID, marcador, tipo e estado não juntado e removida pelo formulário da grade.
Outra sessão confirmou a ausência. A verificação de seleções agora também
antecede o primeiro postback de formato e se repete nos fragmentos recebidos.
O ciclo completo ocorreu em outro processo sem expediente no formulário.

Consulte o [controle por instalação](cobertura-regionais.md) para distinguir as
validações de juntada da disponibilidade de iniciais.

## Exclusão da minuta no TJBA 1G

Depois do levantamento em leitura, a validação usou uma única minuta com dois PDFs
fictícios. A reabertura em outra sessão confirmou o principal e o anexo. A ação
**Excluir PDF** deixou a minuta no processo como **não juntado**. O fragmento
de troca de formato veio vazio, mas o formulário completo manteve a descrição,
o ID do documento e a linha do anexo.

1. Abra **Juntar documentos** pelo Acervo. Confira o CNJ e os IDs do processo e do
   documento principal com o registro da criação. Confira a coleção completa de anexos.
   O TJBA usou o nome sem a extensão como descrição do anexo. Entre sessões, o valor
   da opção do tipo mudou. Só aceite a troca quando o valor anterior sumir do seletor
   e o mesmo rótulo identificar uma única opção.
2. Use **Excluir** na linha do anexo. A próxima sessão deve mostrar a mesma minuta
   sem aquela linha. O botão **Limpar** atua sobre a coleção inteira e fica fora do fluxo.
3. Sem anexos, abra **Documentos** e encontre o ID na coluna própria. Confira o estado
   **não juntado**, a descrição, o tipo e a referência pendente do mesmo documento.
   Use o formulário de exclusão exclusivo da linha, com o estado atual da página.
4. Em nova sessão, exija o editor vazio e a ausência do ID na grade completa. Se a grade
   estiver paginada, incompleta ou ambígua, interrompa e preserve o registro de criação.
   Não repita uma escrita sem confirmar o efeito da tentativa anterior.

O primeiro teste confirmou os passos individuais e a ausência final em duas sessões
após a retirada do PDF. No teste seguinte, o adaptador salvou o principal e um anexo.
Outra sessão confirmou a identidade da minuta, os nomes, a ordem e os tipos.
O PJe pode abrir o editor de texto por padrão. A troca para PDF deve preservar a grade
de anexos e usar o ViewState atualizado. A verificação remota não comprova os hashes
dos arquivos. O adaptador registra essa limitação.

A exclusão automática parou após a remoção do anexo. Outra sessão confirmou que
o principal continuava pendente, sem anexos. Com autorização para remover somente
esse resíduo, a retomada conferiu ID, marcador e estado do principal com PDF intacto
e o excluiu pela grade. Duas sessões independentes confirmaram editor vazio e ausência do ID.

### TRF1 1G

O teste usou uma única minuta. A grade tem uma coluna a mais antes do ID. A releitura
do seletor após salvar o principal identificou **Documentos Diversos**. A remoção individual
exige `ajaxSingle` apontando para o mesmo botão da linha. As verificações interromperam
o teste antes das respectivas ações até o ajuste do perfil. A retomada confirmou os dois
PDFs e uma sessão independente confirmou a remoção do principal e do anexo.

### TJSC 1G

Após confirmar a seleção dos dois PDFs, a lista de movimentações ainda estava vazia,
mas o editor reaberto já continha ambos. A retomada conferiu os dois IDs, nomes,
descrições, tipos, ordem e nível de sigilo antes de usar **Preparar Movimentação**.
A ação observada foi `preparar_processo_futura_movimentacao_movimentar`. A resposta
redirecionou para o processo sem devolver o ID da pendência.

Outra sessão encontrou a movimentação em **Movimentações pendentes**. O ID do checkbox,
o link de consulta e a ação de desativar identificaram a mesma linha. Na reabertura,
o processo, o evento e os dois documentos corresponderam aos registros anteriores.
Após desativar a linha, uma nova sessão confirmou a lista vazia e zero documentos no
editor, sem os IDs ou nomes usados no teste.

Os testes práticos cobriram os passos dos conectores com retomadas. A integração com
as ferramentas hospedadas foi testada offline. Nenhum teste assinou ou protocolou
documentos. A visibilidade para outros perfis permanece sem validação.

## Comparação

| Motor | Entrada observada | Peça e classificação | Guarda sem assinatura | Ação final a bloquear no preparo |
| --- | --- | --- | --- | --- |
| PJe JSF | Acervo → Peticionar nos autos → Juntar documentos no TJBA | PDF principal 10 MB ou editor HTML. 56 tipos do principal | TJBA e TRF1 1G confirmaram persistência, ID e exclusão pela grade Documentos. TJDFT aguarda processo | Assinar documento(s), segundo o manual do TJDFT |
| PJe-JT KZ | Processo → Peticionar, minuta de funcionalidade `A` | PDF 10 MB ou HTML. Catálogo distingue principal de anexo | GET da minuta no mesmo editor e ação de exclusão por ID do documento no código da tela. Os dois GETs de metadados voltaram vazios | Assinar documento e juntar ao processo |
| Eproc | Detalhe → Movimentar/Peticionar ou Petição/Movimentação Individual | Evento e tipo/sigilo por arquivo. PDF 11 MB | Preparar Movimentação e lista Movimentações pendentes. Desativação por ID e limpeza confirmadas no TJSC 1G | Peticionar no formulário ou na lista de pendentes |

## Diretrizes para ampliar o preparo

A entrada de juntada deve aceitar `portal`, `processo` e `tipo` da petição ou evento. A lista de `documentos` deve ter um principal e zero ou mais anexos. Cada item leva referência de artefato do tenant, papel, tipo e descrição, além de sigilo quando o portal e o tipo permitirem. O principal pode herdar o tipo da petição nos dois PJe se o catálogo confirmar essa ligação. No Eproc, o evento e o tipo do documento principal continuam campos distintos. Para o primeiro recorte, PDF satisfaz o pedido comum. A ordem no Eproc pode seguir principal primeiro, com os demais documentos na sequência pedida.

Modele essa entrada com os modelos estritos de preparo em `core/filing/`. O `FilingDraft` intermediário atual descreve um caminho `submit`. Use o ciclo `draft_only` da inicial em `hosted/initial_drafts.py` e `core/filing/runner.py`, com snapshots, checkpoints, lease por tarefa, retomada, inspeção e exclusão. Resolva os PDFs por tenant em `core/artifacts.py`. Habilite cada adapter só para as instalações em que a criação, a releitura e a remoção de um rascunho em andamento forem comprovadas. A assinatura e o envio ficam no portal, pelo advogado.

1. **Conferir o alvo.** Resolva o CNJ no Acervo ou na Relação, confirme representação, instância e identidade da sessão e consulte apenas metadados autorizados. Leia os catálogos da instalação, por formato ou evento, antes de tocar no rascunho. Se o evento exigir escolher prazo ou expediente, encaminhe ao advogado sem abrir ato de comunicação. Preserve o bloco `ciencia` nas tools de leitura conforme o contrato existente.
2. **Vincular o rascunho.** Use uma identidade composta por tenant, portal, processo e ID do rascunho. Leia a lista de pendências antes da primeira escrita. No JSF, ache uma linha de documento não assinado do processo e prove seu ID e vínculo com o principal. No KZ, leia os metadados da minuta `A` e prove que o ID do documento pertence ao preparo atual. No Eproc, prove o ID da linha em Movimentações pendentes e sua chave de reabertura, além do evento e documentos. Se houver rascunho anterior sem vínculo ao job ou criação de resultado ambíguo, peça reconciliação pela inspeção. Preserve o rascunho que já estava no processo.
3. **Preparar e conferir.** No JSF, o adapter precisa do fluxo de seleção do principal, gravação e classificação dos anexos, e dos controles de releitura da instalação. No KZ, precisa dos metadados e do conteúdo da minuta `A`, mais o vínculo dos anexos. No Eproc, precisa do evento, da seleção ordenada com tipo/sigilo por arquivo, da preparação futura e da releitura da movimentação. Confira identidade do alvo, estado sem assinatura, principal, tipos, sequência, sigilo e metadados dos arquivos. Verifique o hash quando houver uma leitura segura dos bytes. Use o aviso existente quando só os metadados puderem ser conferidos.
4. **Reabrir ou excluir.** Reconstrua a entrada autenticada a partir do ID já confirmado, renovando chaves da sessão. Mostre ao advogado onde revisar e assinar no portal. Para excluir, releia o alvo e confirme que ele pertence ao job, ao mesmo processo e ainda está pendente. Use a remoção da minuta KZ, a desativação da pendência Eproc ou a exclusão JSF pela grade Documentos. Após a operação, confira a ausência da mesma pendência. Uma resposta ambígua pede inspeção antes de repetir.

O preparo grava dados em um processo em andamento. Mudanças manuais entre preparo, retomada e exclusão podem alterar a ordem, o conteúdo ou o estado da minuta. Confira o estado imediatamente antes de excluir, recuse alterações em minutas alheias e use o checkpoint para evitar anexos ou petições duplicados após interrupções. A automação mantém assinatura, envio, ciência e resposta a expediente fora do fluxo de preparo.


## Validação federal de 14/12/2026

Em cada teste, o processo precisava pertencer à carteira e o editor precisava estar vazio.
A conferência em nova sessão verificou o vínculo da minuta e os metadados dos dois PDFs
fictícios. O evento `hash_unverifiable` indica que a releitura não comprovou os bytes remotos.
As minutas ficaram pendentes para revisão, sem assinatura ou envio.

| Instalação | Resultado da conferência |
| --- | --- |
| TRF1 1G e 2G | Manifestação e Documentos Diversos no editor do PJe. No 2º grau, nem todo atalho Peticionar apresentou a aba necessária. |
| TRF3 1G | Manifestação e Documento Comprobatório. A linha de anexo usa `repeatAnexos`. |
| TRF5 1G | Manifestação e Documentos Diversos. O link do Acervo usa `idProcesso`. |
| TRF6 1G | Movimentação preparada com evento 52, PETIÇÃO (13) e ANEXO (262). |

No TRF3 e TRF5, a leitura identificou os controles individuais de remoção do anexo
e do principal. No TRF6, a lista de movimentações preparadas apresentou a ação de
desativação. O registro dessas três instalações no serviço hospedado aguarda o teste
de exclusão e a confirmação de ausência em sessão independente.

No TRF4 de 1º grau (PR, RS e SC), TRF4 de 2º grau e TRF6 de 2º grau, o relatório de
processos ativos da carteira consultada veio vazio. Isso não estabelece uma limitação
do portal para outros perfis.
