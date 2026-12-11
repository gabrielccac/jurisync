# Rascunhos em Não Protocolados

A rodada de 11/12/2026 leu **287 rascunhos iniciais** em **7 combinações de escritório e portal**. O teto padrão foi de 30. O TRF1 1G do escritório B foi consultado com `--todos`. A ordem é decrescente por data nas listas que expõem esse campo. A unidade de contagem é o rascunho, que pode aparecer em mais de uma categoria.

## Rodada hospedada

| Escritório | Portal | Login e leitura | Rascunhos |
| --- | --- | --- | ---: |
| A | trt5-1g | Teto da amostra | 30 |
| A | trt5-2g | Lista vazia | 0 |
| A | trt10-1g | Lista vazia | 0 |
| A | trt10-2g | Fim da lista | 4 |
| A | trt20-1g | Lista vazia | 0 |
| A | trt20-2g | Lista vazia | 0 |
| A | tst | Login interrompido em `portal_error` | — |
| A | tjba-1g | Teto da amostra, 1 linha ignorada | 30 |
| A | tjba-2g | Fim da lista, 5 linhas ignoradas | 17 |
| A | trf1-1g | Fim da lista | 3 |
| B | trf1-1g | Fim da lista | 197 |
| B | trf5-1g | Fim da lista | 6 |
| B | trf4-1g-pr | Lista vazia | 0 |

Os recortes já vazios e sem alteração específica de leitura mantêm as contagens anteriores.

| Escritório | Portal | Rascunhos |
| --- | --- | ---: |
| A | trf1-2g | 0 |
| A | trf5-tru | 0 |
| A | tjdft-1g | 0 |
| A | tjdft-2g | 0 |
| B | trf1-2g | 0 |
| B | trf3-1g | 0 |

A execução usou o cofre pelo `LoadCredential`, respeitou as recusas persistidas e executou o código do PR em arquivos temporários em memória. Nenhum rascunho foi alterado.

## Diagnóstico e correções

| Portal | Evidência da releitura | Resultado |
| --- | --- | --- |
| trt5-2g | HTTP 200 com envelope de paginação e `totalRegistros=0`. A chave `resultado` foi omitida. | Lista vazia |
| trt10-1g | HTTP 200 com envelope de paginação e `totalRegistros=0`. A chave `resultado` foi omitida. | Lista vazia |
| trt20-1g | HTTP 200 com envelope de paginação e `totalRegistros=0`. A chave `resultado` foi omitida. | Lista vazia |
| trt20-2g | HTTP 200 com envelope de paginação e `totalRegistros=0`. A chave `resultado` foi omitida. | Lista vazia |
| tst | Página de entrada HTTP 200 sem desafio PJeOffice. A entrada alternativa `authenticateSSO.seam` respondeu HTTP 404. | `portal_error` com a etapa e o HTTP 404. O fluxo parou antes do envio do certificado ou de um código. |

Nos quatro TRTs, o envelope vazio veio com `pagina`, `tamanhoPagina`, `qtdPaginas` e `totalRegistros`, todos inteiros. A API aceitou `tamanhoPagina=10` e `tamanhoPagina=30` sem parâmetro de ordenação. Sem parâmetros, retornou página 1 com tamanho 20. O valor `pagina=0` foi normalizado para 1. Em páginas fora do total, a API também omitiu `resultado`, inclusive quando ainda havia registros nas páginas anteriores. Com registros, as instâncias observadas devolveram `resultado` como lista de objetos. O `PortalError` histórico deixou de ocorrer na releitura. O corpo daquela resposta histórica não foi preservado.

O teste offline cobre lista direta, envelope com `resultado`, envelope vazio, página fora do total, HTTP 204 e corpo vazio. A releitura filtrada do KZ continua enviando `pagina=1`, `tamanhoPagina=10` e `idProcesso` e conferindo o identificador da linha retornada. O filtro foi confirmado ao vivo nos dois TRTs com rascunhos. Os testes offline exercitam os formatos legados e o preparo e a verificação pós-preenchimento.

No KZ, a petição principal pode aparecer em `peticaoInicial` ou na listagem de documentos mesmo quando `minuta/U/metadados` responde HTTP 204. O leitor usa esses metadados e agrupa os vínculos devolvidos em `representantes`. As respostas abertas para diagnóstico não apresentaram matéria processual. Em duas instalações, a lista expôs competências, enquanto a ficha expôs data de início. A matéria ficou desconhecida quando ausente.

No TRF1 1G do escritório B, as 197 grades lidas mostraram o polo passivo vazio. A abertura direta da aba de partes nos 197 rascunhos confirmou esse resultado e encontrou endereço selecionado nas duas fichas com parte ativa. Para verificar endereços no JSF, o leitor abriu a ficha da parte e a aba de endereço por A4J. O filtro de endereços considera somente as fichas das partes e foi confirmado na releitura do TRF1 1G. A regra da petição principal passou a reconhecer `Inicial`, `Petição Inicial` e as variações de sufixo. A cobertura de preenchimento por portal consta nos guias de protocolo. [Guias de protocolo](protocolo/guias/)

## Rascunho do PR #190

Foram lidos todos os **197 rascunhos** do TRF1 1G do escritório B. O titular do login foi identificado. Nenhuma das 197 grades abertas diretamente apresentou o titular como autor, e o leitor não encontrou marcadores dos PDFs fictícios. O rascunho do PR #190 não apareceu na lista atual e a data de criação não pôde ser verificada.

O rascunho foi procurado somente por leitura.

## Lacunas de cobertura observadas

| Rascunho manual que o preparo não reproduz | A | B | Total |
| --- | ---: | ---: | ---: |
| Valor da causa em branco no JSF | 16 | 160 | 176 |
| Polo ativo vazio | 39 | 199 | 238 |
| Nenhum assunto | 19 | 39 | 58 |
| Nenhum documento no KZ | 11 | 0 | 11 |
| Polo passivo vazio no KZ | 7 | 0 | 7 |

## Categorias e contagens por portal

As jurisdições aparecem somente por UF. Os códigos de classe, assunto, papel e tipo de documento são categorias do portal. No KZ, os campos sem representantes devolvidos pela API aparecem como `nenhum retornado`.

### trt5-1g, escritório A

| Campo | Ocorrências |
| --- | --- |
| Matéria | desconhecido (30) |
| UF | BA (30) |
| Classe | 985 (16), 156 (7), 1125 (4), 157 (2), 980 (1) |
| Quantidade de assuntos | 3 (8), 6 (7), 5 (5), 1 (3), 0 (2), 4 (2), 10 (1), 2 (1), 7 (1) |
| Assunto principal | 14014 (10), 13970 (5), 13875 (3), 12991 (2), 13235 (2), 13179 (1), 13605 (1), 13844 (1), 14010 (1), 14015 (1), 14023 (1) |
| Assuntos adicionais | 13452 (18), 14024 (13), 14015 (12), 12416 (10), 13949 (6), 13983 (5), 13235 (4), 14014 (3), 13605 (2), 13853 (2), 13875 (2), 13970 (2), 13237 (1), 13426 (1), 13481 (1), 13509 (1), 13531 (1), 13844 (1), 13856 (1), 13863 (1), 13901 (1), 13999 (1), 14000 (1), 14010 (1), 14023 (1), 14122 (1) |
| Valor da causa | acima de R$ 100 mil (16), desconhecido (8), R$ 10–100 mil (4), até R$ 1 mil (1), R$ 1–10 mil (1) |
| Gratuidade | sim (22), não (8) |
| Tutela ou liminar | sim (22), não (8) |
| Prioridades | nenhuma (30) |
| Segredo de justiça | não (30) |
| Juízo 100% digital | não (24), sim (6) |
| Partes no polo ativo | 1 (23), 0 (7) |
| Partes no polo passivo | 1 (17), 2 (7), 0 (6) |
| Outros participantes | 0 (30) |
| Tipo e papel no ativo | pessoa física · 65 (16), pessoa jurídica · 37 (5), pessoa física · 1 (1), pessoa jurídica · 65 (1) |
| Tipo e papel no passivo | pessoa jurídica · 66 (17), pessoa jurídica · 38 (5), pessoa jurídica · 2 (2) |
| Representante no ativo | advogado (23) |
| Representante no passivo | nenhum retornado (24) |
| Endereço no ativo | sim (23) |
| Endereço no passivo | sim (24) |
| Quantidade de documentos | 0 (9), 11 (4), 1 (3), 19 (2), 7 (2), 8 (2), 10 (1), 12 (1), 13 (1), 15 (1), 18 (1), 31 (1), 4 (1), 5 (1) |
| Tipo e quantidade de documentos | 12 × 1 (21), 653 × 1 (17), 704 × 1 (14), 551 × 1 (11), 115 × 1 (5), 573 × 1 (5), 598 × 1 (5), 527 × 1 (4), 528 × 1 (4), 604 × 1 (4), 115 × 2 (3), 552 × 1 (3), 576 × 1 (3), 115 × 5 (2), 115 × 8 (2), 598 × 2 (2), 698 × 2 (2), 115 × 14 (1), 115 × 3 (1), 115 × 4 (1), 115 × 6 (1), 115 × 7 (1), 115 × 9 (1), 527 × 2 (1), 533 × 1 (1), 542 × 1 (1), 542 × 2 (1), 576 × 3 (1), 580 × 1 (1), 583 × 2 (1), 583 × 7 (1), 597 × 1 (1), 597 × 5 (1), 598 × 3 (1), 649 × 1 (1), 690 × 1 (1), 699 × 1 (1), 700 × 4 (1), 702 × 2 (1), 704 × 2 (1), 704 × 5 (1) |
| Petição principal | sim (21), não (9) |

### trt10-2g, escritório A

| Campo | Ocorrências |
| --- | --- |
| Matéria | desconhecido (4) |
| UF | desconhecido (4) |
| Classe | 120 (4) |
| Quantidade de assuntos | 1 (3), 3 (1) |
| Assunto principal | 13619 (3), 13063 (1) |
| Assuntos adicionais | 12407 (1), 8919 (1) |
| Valor da causa | até R$ 1 mil (3), desconhecido (1) |
| Gratuidade | sim (3), não (1) |
| Tutela ou liminar | sim (3), não (1) |
| Prioridades | nenhuma (2), Pessoa com Doença Grave (2) |
| Segredo de justiça | não (4) |
| Juízo 100% digital | não (3), sim (1) |
| Partes no polo ativo | 1 (3), 0 (1) |
| Partes no polo passivo | 2 (3), 0 (1) |
| Outros participantes | 0 (4) |
| Tipo e papel no ativo | pessoa física · 35 (3) |
| Tipo e papel no passivo | ente/autoridade · 197 (3), pessoa jurídica · 197 (3) |
| Representante no ativo | advogado (3) |
| Representante no passivo | nenhum retornado (3) |
| Endereço no ativo | sim (3) |
| Endereço no passivo | não (3), sim (3) |
| Quantidade de documentos | 0 (2), 1 (1), 22 (1) |
| Tipo e quantidade de documentos | 12 × 1 (2), 115 × 18 (1), 864 × 1 (1), 932 × 1 (1), 988 × 1 (1) |
| Petição principal | não (2), sim (2) |

### tjba-1g, escritório A

| Campo | Ocorrências |
| --- | --- |
| Matéria | DIREITO PREVIDENCIÁRIO (20), DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO (10) |
| UF | BA (30) |
| Classe | 7 (29), 14695 (1) |
| Quantidade de assuntos | 2 (15), 0 (9), 1 (5), 3 (1) |
| Assuntos adicionais | 6107 (15), 6177 (9), 6179 (5), 6042 (4), 10357 (1), 10656 (1), 10671 (1), 6178 (1), 8843 (1) |
| Valor da causa | zero (12), em branco (9), R$ 10–100 mil (9) |
| Gratuidade | não (21), sim (9) |
| Tutela ou liminar | não (21), sim (9) |
| Prioridades | nenhuma (30) |
| Segredo de justiça | não (30) |
| Juízo 100% digital | não (21), sim (9) |
| Partes no polo ativo | 0 (19), 1 (11) |
| Partes no polo passivo | 0 (21), 1 (9) |
| Outros participantes | 0 (30) |
| Tipo e papel no ativo | pessoa física · AUTOR (11) |
| Tipo e papel no passivo | desconhecido · REU (9) |
| Representante no ativo | advogado (30) |
| Representante no passivo | nenhum na grade (9) |
| Endereço no ativo | desconhecido (11), sim (11) |
| Endereço no passivo | desconhecido (9) |
| Quantidade de documentos | 0 (23), 11 (2), 8 (2), 1 (1), 12 (1), 16 (1) |
| Tipo e quantidade de documentos | Petição Inicial × 1 (7), Procuração × 1 (6), Documento de Identificação × 1 (4), outra opção × 9 (3), outra opção × 5 (2), outra opção × 13 (1) |
| Petição principal | não (23), sim (7) |

### tjba-2g, escritório A

| Campo | Ocorrências |
| --- | --- |
| Matéria | DIREITO CIVIL > OBRIGAÇÕES (6), desconhecido (3), DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO (3), DIREITO DO TRABALHO (2), DIREITO PREVIDENCIÁRIO (2), DIREITO CIVIL > RESPONSABILIDADE CIVIL (1) |
| UF | BA (17) |
| Classe | 202 (11), 241 (2), 119 (1), 156 (1), 47 (1), desconhecido (1) |
| Quantidade de assuntos | 0 (7), 1 (7), 2 (2), 3 (1) |
| Assuntos adicionais | 10226 (2), 7757 (2), 10249 (1), 10290 (1), 10310 (1), 10312 (1), 10357 (1), 10656 (1), 12416 (1), 6062 (1), 6147 (1), 9517 (1) |
| Valor da causa | em branco (7), zero (5), até R$ 1 mil (2), R$ 10–100 mil (2), acima de R$ 100 mil (1) |
| Gratuidade | não (13), sim (4) |
| Tutela ou liminar | não (14), sim (3) |
| Prioridades | nenhuma (17) |
| Segredo de justiça | não (17) |
| Juízo 100% digital | não (17) |
| Partes no polo ativo | 0 (9), 1 (7), 2 (1) |
| Partes no polo passivo | 0 (9), 1 (6), desconhecido (2) |
| Outros participantes | 0 (17) |
| Tipo e papel no ativo | pessoa física · AGRAVANTE (5), pessoa jurídica/ente · AGRAVANTE (2), pessoa física · AUTOR (1), pessoa física · outra opção (1) |
| Tipo e papel no passivo | pessoa jurídica/ente · AGRAVADO (4), desconhecido · AGRAVADO (1), ente/autoridade · AGRAVADO (1), ente/autoridade · outra opção (1) |
| Representante no ativo | advogado (17) |
| Representante no passivo | nenhum na grade (4), procuradoria (2) |
| Endereço no ativo | desconhecido (8), sim (6), não (2) |
| Endereço no passivo | desconhecido (6) |
| Quantidade de documentos | 0 (14), 1 (1), 14 (1), 2 (1) |
| Tipo e quantidade de documentos | Documento de Comprovação × 8 (1), Documento de Identificação × 1 (1), Petição × 1 (1), Petição Incidental × 2 (1), Petição Inicial × 1 (1), Petição Inicial × 2 (1), Planilha de cálculo (deve coincidir com o valor requisitado) × 1 (1), Procurações/substabelecimentos e contrato de honorários para destacamento da verba × 1 (1) |
| Petição principal | não (15), sim (2) |

### trf1-1g, escritório A

| Campo | Ocorrências |
| --- | --- |
| Matéria | DIREITO PREVIDENCIÁRIO (3) |
| UF | BA (3) |
| Classe | 7 (3) |
| Quantidade de assuntos | 0 (1), 2 (1), 3 (1) |
| Assuntos adicionais | 14839 (1), 6107 (1), 6178 (1), 6179 (1), 7757 (1) |
| Valor da causa | zero (2), R$ 10–100 mil (1) |
| Gratuidade | não (2), sim (1) |
| Tutela ou liminar | não (2), sim (1) |
| Prioridades | nenhuma (3) |
| Segredo de justiça | não (3) |
| Juízo 100% digital | desconhecido (2), sim (1) |
| Partes no polo ativo | 0 (3) |
| Partes no polo passivo | 0 (3) |
| Outros participantes | 0 (3) |
| Representante no ativo | advogado (3) |
| Quantidade de documentos | 0 (2), 16 (1) |
| Tipo e quantidade de documentos | outra opção × 16 (1) |
| Petição principal | não (3) |

### trf1-1g, escritório B

| Campo | Ocorrências |
| --- | --- |
| Matéria | DIREITO PREVIDENCIÁRIO (188), DIREITO DO CONSUMIDOR (7), DIREITO ASSISTENCIAL (1), DIREITO CIVIL > OBRIGAçõES (1) |
| UF | BA (196), PA (1) |
| Classe | 436 (182), 120 (9), 7 (4), 241 (1), 69 (1) |
| Quantidade de assuntos | 1 (146), 0 (39), 2 (9), 3 (2), 4 (1) |
| Assuntos adicionais | 6101 (45), 6103 (45), 6098 (22), 6104 (17), 11946 (15), 6095 (9), 11807 (3), 6107 (3), 7779 (3), 12216 (2), 14925 (2), 10305 (1), 11811 (1), 14771 (1), 14829 (1), 6109 (1), 6110 (1), 6114 (1), 7780 (1) |
| Valor da causa | em branco (155), R$ 1–10 mil (18), zero (18), R$ 10–100 mil (5), acima de R$ 100 mil (1) |
| Gratuidade | não (173), sim (24) |
| Tutela ou liminar | não (173), sim (24) |
| Prioridades | nenhuma (195), Idoso(a) (2) |
| Segredo de justiça | não (197) |
| Juízo 100% digital | desconhecido (146), não (50), sim (1) |
| Partes no polo ativo | 0 (195), 1 (2) |
| Partes no polo passivo | 0 (197) |
| Outros participantes | 0 (197) |
| Tipo e papel no ativo | pessoa física · AUTOR (2) |
| Representante no ativo | advogado (197) |
| Endereço no ativo | sim (2) |
| Quantidade de documentos | 0 (174), 1 (6), 6 (5), 2 (2), 5 (2), 7 (2), 10 (1), 11 (1), 13 (1), 16 (1), 3 (1), 8 (1) |
| Tipo e quantidade de documentos | Petição Inicial × 1 (22), Comprovante de Residência × 1 (14), Documento de Identificação × 1 (13), Inicial × 1 (13), Procuração × 1 (13), Processo administrativo × 1 (9), outra opção × 2 (3), Declaração de hipossuficiência/pobreza × 1 (2), outra opção × 3 (2), Substabelecimento × 1 (2), Declaração de hipossuficiência/pobreza × 2 (1), Declaração de hipossuficiência/pobreza × 3 (1), Documento de Identificação × 2 (1), Documento de Identificação × 9 (1), Documentos Diversos × 1 (1), Documentos Diversos × 2 (1), Exame médico × 3 (1), outra opção × 1 (1), Procuração × 2 (1) |
| Petição principal | não (175), sim (22) |

### trf5-1g, escritório B

| Campo | Ocorrências |
| --- | --- |
| Matéria | DIREITO PREVIDENCIÁRIO (6) |
| UF | RN (5), PE (1) |
| Classe | 436 (5), 120 (1) |
| Quantidade de assuntos | 1 (6) |
| Assuntos adicionais | 11946 (5), 14769 (1) |
| Valor da causa | em branco (5), R$ 10–100 mil (1) |
| Gratuidade | não (5), sim (1) |
| Tutela ou liminar | não (5), sim (1) |
| Prioridades | nenhuma (6) |
| Segredo de justiça | não (6) |
| Juízo 100% digital | desconhecido (6) |
| Partes no polo ativo | 0 (4), 1 (2) |
| Partes no polo passivo | 0 (4), 1 (2) |
| Outros participantes | 0 (6) |
| Tipo e papel no ativo | pessoa física · AUTOR (1), pessoa física · IMPETRANTE (1) |
| Tipo e papel no passivo | ente/autoridade · IMPETRADO (1), ente/autoridade · REU (1) |
| Representante no ativo | advogado (6) |
| Representante no passivo | procuradoria (2) |
| Endereço no ativo | desconhecido (2), sim (2) |
| Endereço no passivo | desconhecido (2) |
| Quantidade de documentos | 0 (6) |
| Petição principal | não (6) |

## Repetir a coleta

Execute `python -m tools.pending_drafts TENANT PORTAL [PORTAL ...]` no checkout da revisão, com o ambiente e o `LoadCredential` do servidor hospedado. `--limite` aceita de 1 a 30. `--todos` percorre a lista inteira. O comando escreve somente as distribuições agregadas e os marcadores do teste do PR #190.
