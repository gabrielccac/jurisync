# Classes de inicial no PJe

Revisão de 16/12/2026. Os casos abaixo distinguem o que foi conferido no portal
do que foi exercitado com dados fictícios no simulador. A disponibilidade de
uma classe depende da matéria, da jurisdição e do perfil do usuário. Consulte
as opções do portal antes de montar o pedido. O preparo termina no rascunho.
O advogado confere as pendências, assina e protocola no tribunal.

## Várias partes no PJe-JT

Inclua cada pessoa ou entidade em uma entrada de `partes`, com o polo
correto. Preserve todos os integrantes do pedido. A ordem dos eventos pode
diferir da ordem do pedido, pois o conector começa pela primeira parte de
cada polo. A numeração dentro de cada polo segue a ordem do pedido.

Em `protocolo_get_inicial`, consulte `issue.details`. Por exemplo,
`party-passive-02` com `parte.nome` e `nome_divergente` indica a segunda
parte passiva. Confira o documento e a grafia do cadastro. Se o motivo for
`endereco_ambiguo`, confira quais campos distinguem um único endereço
cadastrado. O retorno não reproduz os valores pessoais do portal.

| Estado | Como proceder |
| --- | --- |
| `preparing_failed` | Confira os eventos e o rascunho. Quando o pedido continua válido e os arquivos estão disponíveis, use `protocolo_resume_inicial` com o mesmo `job_id`. Uma inclusão aceita pelo PJe pode ter ocorrido mesmo sem evento de sucesso. A fase de partes relê os polos antes de incluir as partes faltantes. |
| `needs_human` | A retomada automática é recusada. Confira o pedido e o portal. Uma correção no pedido exige novo job e nova chave de idempotência. |
| Pedido antigo sem os três campos trabalhistas | A versão atual exige estado, município e atividade econômica. O pedido salvo é imutável. Confira se cabe concluir o rascunho no próprio portal ou recriar o pedido completo. |

Se houver `remoteDraftId` e o advogado decidir descartar o rascunho, use
`protocolo_delete_inicial` com o `job_id` correspondente. Confira o estado
`deleted` antes de recriar. Sem rascunho vinculado, não há o que excluir
por esse job. Em caso de criação ou exclusão incerta, confira o portal.

## Validação nos portais em 16/12/2026

Foram criados, reabertos em outra sessão e excluídos 17 rascunhos de teste em
19 portais com catálogo de iniciais PJe. Nenhum foi assinado ou protocolado.
Não foram cadastradas partes, vinculados processos de origem ou enviados PDFs
nesta rodada. A tabela indica o que foi gravado e relido.

| Portais | Classe | Conferência |
| --- | --- | --- |
| TRT1, TRT5, TRT10 e TRT20, 1º grau | Ação Trabalhista pelo Rito Ordinário (985) | Estado, município e atividade econômica nos quatro portais. |
| TRT1, TRT5, TRT10 e TRT20, 2º grau, e TST | Mandado de Segurança Cível (120) | Os mesmos três campos nos cinco portais. |
| TJBA, TJDFT e TRF1 nos dois graus, TJMG PJe 1º grau e TRF5 na jurisdição TRF5 de `trf5-tru` | Mandado de Segurança Cível (120) | Classe e assunto principal nos oito portais. As seis abas foram abertas. |
| TRF5, 1º grau | Sem criação | O portal redirecionou o usuário ao pré-cadastro. |
| TRF3, 1º grau | Sem criação | Não havia permissão de protocolo no ambiente de teste. |

No TJBA de 2º grau, a lista omitiu a data de criação que o fluxo local de
exclusão por checkpoint exige. Para a limpeza dos oito testes JSF, a rotina
de teste conferiu o ID devolvido pelo PJe, a classe e a grade de assuntos,
releu a linha antes de usar Remover e confirmou a ausência em duas sessões.
O fluxo de exclusão do serviço por CPF e nome do autor não foi exercitado.

### Processo de referência na tela de cadastro

| Portal e jurisdição consultada | Agravo de Instrumento (202) | Ação Rescisória (47) | Mandado de Segurança Cível (120) |
| --- | --- | --- | --- |
| TJBA e TJDFT, 2º grau | Obrigatório | Obrigatório | Facultativo |
| TRF1, 2º grau, e TRF5 na jurisdição TRF5 de `trf5-tru` | Obrigatório | Facultativo | Facultativo |

Essas regras foram conferidas na seleção da classe. A jurisdição TRU tem
lista própria de classes. O teste não comprova a aceitação de um CNJ pelo
tribunal nem a validação final do protocolo.

## Outras evidências por classe

| Classe | Portal | Evidência e campos que precisam de atenção |
| --- | --- | --- |
| Agravo de Instrumento (202) | [TJBA](guias/tjba-2g.md) e [TRF1](guias/trf1-2g.md), 2º grau | Rascunho relido no portal com CNJ de origem, assuntos, polos e documentos. Use o rótulo completo com o código 202 e os papéis AGRAVANTE e AGRAVADO. |
| Ação Rescisória (47) | TJBA e TRF1, 2º grau | A classe apareceu nas duas telas. A referência é obrigatória no TJBA e facultativa no TRF1. A validação offline cobre a diferença. Falta conferir o ciclo completo da classe. |
| Mandado de Segurança Cível (120) | [TRF1](guias/trf1-1g.md) e [TRF5](guias/trf5-1g.md), 1º grau, TJBA e TRF1, 2º grau | Os formulários mostram IMPETRANTE e IMPETRADO. O simulador cobre a pesquisa por órgão e por autoridade, incluindo nomes repetidos. Confira a participação do FISCAL DA LEI quando a grade já trouxer essa linha. |
| Mandado de Segurança Cível (120) | [TJDFT](guias/tjdft-2g.md), 2º grau | O portal confirmou o polo ativo, a classificação, o assunto, características e PDFs. A referência foi facultativa. O polo passivo foi conferido no simulador. |
| Mandado de Segurança Cível (120) | TRT1, TRT5, TRT10 e TRT20, 2º grau, e TST | Consulte o tipo de ato, a autoridade e a regra de referência da classe. A rodada de 16/12 confirmou os três campos da aba trabalhista. |
| Cumprimento de Sentença (156) | [TRT20](guias/trt20-1g.md), 1º grau | A classe observada pede o CNJ de referência. O teste simula EXEQUENTE e EXECUTADO. |
| Cumprimento de Sentença contra a Fazenda Pública (12078) | [TRF1](guias/trf1-1g.md), 1º grau | O adaptador usa Novo processo incidental, exige o CNJ e confere as partes trazidas da origem. Essa rota não foi confirmada no TRF5. |

Ao reler o rascunho, o adaptador JSF confere a marca de assunto principal e
sinaliza o botão Protocolar desabilitado quando ele aparece na aba final.
A conferência não executa as validações que o tribunal faz ao clicar no botão.
Nos portais com captura incompleta, o guia identifica os campos condicionais.
Se a tela não oferecer o controle solicitado, interrompa o preparo e confira
o rascunho existente antes de iniciar outro.
