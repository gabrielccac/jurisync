# Rascunhos em Não Protocolados

Rodada de 11/12/2026 em dois escritórios. Foram lidos **120 rascunhos iniciais** em sete combinações de escritório e portal. A amostra seguiu a ordenação retornada pelo portal, com teto de 30 rascunhos abertos por combinação. A ordenação por data de criação ficou sem confirmação onde a lista não expôs a data. A unidade das contagens é o rascunho. Uma linha pode aparecer em várias categorias. Cada tabela contém apenas distribuições marginais.

## Rodada hospedada

| Escritório | Portal | Login e leitura | Rascunhos |
| --- | --- | --- | ---: |
| A | trt5-1g | Teto da amostra | 30 |
| A | trt5-2g | Login aceito, erro da API ao listar (`PortalError`) | — |
| A | trt10-1g | Login aceito, erro da API ao listar (`PortalError`) | — |
| A | trt10-2g | Fim da lista | 4 |
| A | trt20-1g | Login aceito, erro da API ao listar (`PortalError`) | — |
| A | trt20-2g | Login aceito, erro da API ao listar (`PortalError`) | — |
| A | tst | Falha no login (`RuntimeError`), causa específica indisponível | — |
| A | tjba-1g | Teto da amostra, 1 linha sem inicial legível | 30 |
| A | tjba-2g | Fim da lista, 5 linhas sem inicial legível | 17 |
| A | trf1-1g | Fim da lista | 3 |
| A | trf1-2g | Lista vazia | 0 |
| A | trf5-tru | Lista vazia | 0 |
| A | tjdft-1g | Lista vazia | 0 |
| A | tjdft-2g | Lista vazia | 0 |
| B | trf1-1g | Teto da amostra | 30 |
| B | trf1-2g | Lista vazia | 0 |
| B | trf3-1g | Lista vazia | 0 |
| B | trf5-1g | Fim da lista | 6 |
| B | trf4-1g-pr | Lista vazia | 0 |

TRF5 1G, TRF5 2G e TRT1 ficaram fora da rodada do escritório A, conforme o recorte solicitado. A rodada compartilhou a cota de recusas do servidor e usou uma tentativa por portal. O diretório temporário da execução foi removido. Nenhum rascunho foi alterado.

### PR #190

No TRF1 1G do escritório B, nenhum dos 30 rascunhos lidos correspondeu ao sinal de identificação do teste. A lista continuava além da amostra. Presença, ausência e data permanecem sem confirmação. Nenhum rascunho foi identificado pelos marcadores de teste nos demais recortes. O marcador de teste depende dos metadados disponíveis.

## Lacunas de cobertura observadas

| Rascunho manual que o preparo atual não reproduz | A | B | Total |
| --- | ---: | ---: | ---: |
| Valor da causa em branco no JSF. O pedido exige um valor textual. | 33 | 24 | **57** |
| Polo ativo vazio. O preparo JSF e KZ exige parte ativa. | 39 | 4 | **43** |
| Nenhum assunto. O preparo JSF e KZ exige pelo menos um. | 19 | 5 | **24** |
| Nenhum documento no KZ. O preparo exige petição principal. | 11 | 0 | **11** |
| Polo passivo vazio no KZ. O preparo exige parte passiva. | 7 | 0 | **7** |

Essas lacunas dizem respeito ao ponto em que o escritório pode pausar o preenchimento. O preparo JSF admite um pedido sem documentos e admite polo passivo vazio. Entre os rascunhos com documentos, a rodada não confirmou se havia principal quando o JSF listou tipos diferentes de Petição Inicial ou quando o KZ deixou de retornar os metadados da minuta.

## Padrões por portal e situação no preparo

**V** significa coberto e validado em teste de escrita anterior do portal. **S** significa coberto sem evidência de validação ao vivo daquele padrão. **N** significa não coberto pelo pedido do portal. **?** indica leitura inconclusiva ou granularidade insuficiente para classificar. A rodada usou somente leitura. Para a comparação, foram consultados os catálogos e perfis da base do PR, os adapters JSF, KZ e Eproc e o histórico resumido nos [guias de protocolo](protocolo/guias/). Nos portais com lista vazia ou leitura bloqueada, faltou amostra para o cruzamento.

Códigos de classe e assunto são categorias processuais. No KZ, jurisdição, papel e tipo de documento também aparecem pelos códigos de domínio da instalação. Os rótulos fora das opções conhecidas foram agrupados. No JSF, os representantes foram reconhecidos no polo, sem confirmação de vínculo por parte nessa rodada. Um CNPJ sem marca de autoridade foi agrupado em pessoa jurídica/ente. A presença de endereço ficou inconclusiva no JSF.

### trt5-1g, escritório A

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **?** desconhecido (30) |
| Jurisdição | **S** 46 (20), 54 (7), 43 (1), 61 (1), 69 (1) |
| Classe | **V** 985 (16)<br>**S** 156 (7), 1125 (4), 157 (2), 980 (1) |
| Quantidade de assuntos | **S** 3 (8), 6 (7), 5 (5), 1 (3), 4 (2), 2 (1), 7 (1), 10 (1)<br>**N** 0 (2) |
| Assunto principal | **S** 14014 (10), 13970 (5), 13875 (3), 12991 (2), 13235 (2), 13179 (1), 13605 (1), 13844 (1), 14010 (1), 14015 (1), 14023 (1) |
| Assuntos adicionais | **S** 13452 (18), 14024 (13), 14015 (12), 12416 (10), 13949 (6), 13983 (5), 13235 (4), 14014 (3), 13605 (2), 13853 (2), 13875 (2), 13970 (2), 13237 (1), 13426 (1), 13481 (1), 13509 (1), 13531 (1), 13844 (1), 13856 (1), 13863 (1), 13901 (1), 13999 (1), 14000 (1), 14010 (1), 14023 (1), 14122 (1) |
| Valor da causa | **S** acima de R$ 100 mil (16), R$ 10–100 mil (4), até R$ 1 mil (1), R$ 1–10 mil (1)<br>**?** desconhecido (8) |
| Gratuidade | **S** sim (22), não (8) |
| Tutela/liminar | **S** sim (22), não (8) |
| Prioridades | **S** nenhuma (30) |
| Segredo de justiça | **S** não (30) |
| Juízo 100% digital | **S** não (24), sim (6) |
| Partes no polo ativo | **S** 1 (23)<br>**N** 0 (7) |
| Partes no polo passivo | **S** 1 (17), 2 (7)<br>**N** 0 (6) |
| Outros participantes | **S** 0 (30) |
| Tipo e papel no ativo | **S** pessoa física · 65 (16), pessoa jurídica · 37 (5), pessoa física · 1 (1), pessoa jurídica · 65 (1) |
| Tipo e papel no passivo | **S** pessoa jurídica · 66 (17), pessoa jurídica · 38 (5), pessoa jurídica · 2 (2) |
| Representante no ativo | **V** advogado (23) |
| Representante no passivo | **?** desconhecido (24) |
| Presença de endereço no ativo | **S** sim (23) |
| Presença de endereço no passivo | **S** sim (24) |
| Quantidade de documentos | **S** 11 (4), 1 (3), 7 (2), 8 (2), 19 (2), 4 (1), 5 (1), 10 (1), 12 (1), 13 (1), 15 (1), 18 (1), 21 (1)<br>**N** 0 (9) |
| Tipo e quantidade de documentos | **S** 12 × 1 (21), 653 × 1 (17), 704 × 1 (14), 551 × 1 (11), 115 × 1 (5), 573 × 1 (5), 598 × 1 (5), 527 × 1 (4), 528 × 1 (4), 604 × 1 (4), 115 × 2 (3), 552 × 1 (3), 576 × 1 (3), 115 × 5 (2), 115 × 8 (2), 598 × 2 (2), 698 × 2 (2), 115 × 3 (1), 115 × 4 (1), 115 × 6 (1), 115 × 7 (1), 115 × 9 (1), 115 × 14 (1), 527 × 2 (1), 533 × 1 (1), 542 × 1 (1), 542 × 2 (1), 576 × 3 (1), 580 × 1 (1), 583 × 1 (1), 583 × 2 (1), 597 × 1 (1), 597 × 3 (1), 598 × 3 (1), 649 × 1 (1), 690 × 1 (1), 700 × 3 (1), 702 × 2 (1), 704 × 2 (1), 704 × 5 (1) |
| Principal pela leitura da rodada | **V** sim (8)<br>**?** não (22) |

### trt10-2g, escritório A

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **?** desconhecido (4) |
| Jurisdição | **S** 40 (4) |
| Classe | **V** 120 (4) |
| Quantidade de assuntos | **S** 1 (3), 3 (1) |
| Assunto principal | **S** 13619 (3), 13063 (1) |
| Assuntos adicionais | **S** 8919 (1), 12407 (1) |
| Valor da causa | **S** até R$ 1 mil (3)<br>**?** desconhecido (1) |
| Gratuidade | **S** sim (3), não (1) |
| Tutela/liminar | **S** sim (3), não (1) |
| Prioridades | **S** nenhuma (2), Pessoa com Doença Grave (2) |
| Segredo de justiça | **S** não (4) |
| Juízo 100% digital | **S** não (3), sim (1) |
| Partes no polo ativo | **S** 1 (3)<br>**N** 0 (1) |
| Partes no polo passivo | **S** 2 (3)<br>**N** 0 (1) |
| Outros participantes | **S** 0 (4) |
| Tipo e papel no ativo | **V** pessoa física · 35 (3) |
| Tipo e papel no passivo | **V** ente/autoridade · 197 (3)<br>**S** pessoa jurídica · 197 (3) |
| Representante no ativo | **V** advogado (3) |
| Representante no passivo | **?** desconhecido (3) |
| Presença de endereço no ativo | **S** sim (3) |
| Presença de endereço no passivo | **S** não (3), sim (3) |
| Quantidade de documentos | **S** 1 (1), 21 (1)<br>**N** 0 (2) |
| Tipo e quantidade de documentos | **S** 12 × 1 (2), 115 × 18 (1), 864 × 1 (1), 932 × 1 (1) |
| Principal pela leitura da rodada | **V** sim (2)<br>**?** não (2) |

### tjba-1g, escritório A

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **S** DIREITO PREVIDENCIÁRIO (20), DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO (10) |
| Jurisdição | **S** FEIRA DE SANTANA (30) |
| Classe | **V** 7 (29)<br>**S** 14695 (1) |
| Quantidade de assuntos | **S** 2 (15), 1 (5), 3 (1)<br>**N** 0 (9) |
| Assuntos adicionais | **S** 6107 (15), 6177 (9), 6179 (5), 6042 (4), 6178 (1), 8843 (1), 10357 (1), 10656 (1), 10671 (1) |
| Valor da causa | **S** R$ 10–100 mil (9), zero (1)<br>**N** em branco (20) |
| Gratuidade | **S** não (21), sim (9) |
| Tutela/liminar | **S** não (21), sim (9) |
| Prioridades | **S** nenhuma (30) |
| Segredo de justiça | **S** não (30) |
| Juízo 100% digital | **S** não (21), sim (9) |
| Partes no polo ativo | **S** 1 (11)<br>**N** 0 (19) |
| Partes no polo passivo | **S** 0 (21), 1 (9) |
| Outros participantes | **S** 0 (30) |
| Tipo e papel no ativo | **V** pessoa física · AUTOR (11) |
| Tipo e papel no passivo | **?** desconhecido · REU (9) |
| Representante no ativo | **S** advogado (30) |
| Presença de endereço no ativo | **?** desconhecido (11) |
| Presença de endereço no passivo | **?** desconhecido (9) |
| Quantidade de documentos | **S** 0 (23), 8 (2), 11 (2), 1 (1), 12 (1), 16 (1) |
| Tipo e quantidade de documentos | **S** Petição Inicial × 1 (7), Procuração × 1 (6), Documento de Identificação × 1 (4)<br>**?** outra opção × 9 (3), outra opção × 5 (2), outra opção × 13 (1) |
| Principal pela leitura da rodada | **V** sim (7)<br>**?** não (23) |

### tjba-2g, escritório A

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **S** DIREITO CIVIL > OBRIGAÇÕES (6), DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO (3), DIREITO DO TRABALHO (2), DIREITO PREVIDENCIÁRIO (2), DIREITO CIVIL > RESPONSABILIDADE CIVIL (1)<br>**?** desconhecido (3) |
| Jurisdição | **S** Tribunal de Justiça (15), Turmas Recursais (2) |
| Classe | **V** 202 (11)<br>**S** 241 (2), 47 (1), 119 (1), 156 (1)<br>**?** desconhecido (1) |
| Quantidade de assuntos | **S** 1 (7), 2 (2), 3 (1)<br>**N** 0 (7) |
| Assuntos adicionais | **S** 7757 (2), 10226 (2), 6062 (1), 6147 (1), 9517 (1), 10249 (1), 10290 (1), 10310 (1), 10312 (1), 10357 (1), 10656 (1), 12416 (1) |
| Valor da causa | **S** até R$ 1 mil (2), R$ 10–100 mil (2), acima de R$ 100 mil (1), zero (1)<br>**N** em branco (11) |
| Gratuidade | **S** não (13), sim (4) |
| Tutela/liminar | **S** não (14), sim (3) |
| Prioridades | **S** nenhuma (17) |
| Segredo de justiça | **S** não (17) |
| Juízo 100% digital | **S** não (17) |
| Partes no polo ativo | **S** 1 (7), 2 (1)<br>**N** 0 (9) |
| Partes no polo passivo | **S** 0 (9), 1 (6)<br>**?** desconhecido (2) |
| Outros participantes | **S** 0 (17) |
| Tipo e papel no ativo | **V** pessoa física · AGRAVANTE (5)<br>**S** pessoa física · AUTOR (1)<br>**?** pessoa jurídica/ente · AGRAVANTE (2), pessoa física · outra opção (1) |
| Tipo e papel no passivo | **?** pessoa jurídica/ente · AGRAVADO (5), desconhecido · AGRAVADO (1), pessoa jurídica/ente · outra opção (1) |
| Representante no ativo | **V** advogado (17) |
| Presença de endereço no ativo | **?** desconhecido (8) |
| Presença de endereço no passivo | **?** desconhecido (7) |
| Quantidade de documentos | **S** 0 (14), 1 (1), 2 (1), 14 (1) |
| Tipo e quantidade de documentos | **S** Documento de Comprovação × 8 (1), Documento de Identificação × 1 (1), Petição × 1 (1), Petição Incidental × 2 (1), Petição Inicial × 1 (1), Petição Inicial × 2 (1), Planilha de cálculo (deve coincidir com o valor requisitado) × 1 (1), Procurações/substabelecimentos e contrato de honorários para destacamento da verba × 1 (1) |
| Principal pela leitura da rodada | **V** sim (2)<br>**?** não (15) |

### trf1-1g, escritório A

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **S** DIREITO PREVIDENCIÁRIO (3) |
| Jurisdição | **S** Subseção Judiciária de Feira de Santana-BA (2), Seção Judiciária da Bahia (1) |
| Classe | **S** 7 (3) |
| Quantidade de assuntos | **S** 2 (1), 3 (1)<br>**N** 0 (1) |
| Assuntos adicionais | **S** 6107 (1), 6178 (1), 6179 (1), 7757 (1), 14839 (1) |
| Valor da causa | **S** R$ 10–100 mil (1)<br>**N** em branco (2) |
| Gratuidade | **S** não (2), sim (1) |
| Tutela/liminar | **S** não (2), sim (1) |
| Prioridades | **S** nenhuma (3) |
| Segredo de justiça | **S** não (3) |
| Juízo 100% digital | **S** sim (1)<br>**?** desconhecido (2) |
| Partes no polo ativo | **N** 0 (3) |
| Partes no polo passivo | **S** 0 (3) |
| Outros participantes | **S** 0 (3) |
| Representante no ativo | **V** advogado (3) |
| Quantidade de documentos | **S** 0 (2), 16 (1) |
| Tipo e quantidade de documentos | **?** outra opção × 16 (1) |
| Principal pela leitura da rodada | **?** não (3) |

### trf1-1g, escritório B

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **S** DIREITO PREVIDENCIÁRIO (28), DIREITO ASSISTENCIAL (1), DIREITO CIVIL > OBRIGAçõES (1) |
| Jurisdição | **S** Subseção Judiciária de Irecê-BA (16), Subseção Judiciária de Barreiras-BA (11), Subseção Judiciária de Bom Jesus da Lapa-BA (3) |
| Classe | **V** 436 (30) |
| Quantidade de assuntos | **S** 1 (20), 2 (5)<br>**N** 0 (5) |
| Assuntos adicionais | **S** 6098 (8), 6101 (8), 6095 (5), 6104 (4), 6103 (2), 6114 (1), 10305 (1), 11946 (1) |
| Valor da causa | **S** R$ 1–10 mil (11)<br>**N** em branco (19) |
| Gratuidade | **S** não (19), sim (11) |
| Tutela/liminar | **S** não (19), sim (11) |
| Prioridades | **S** nenhuma (30) |
| Segredo de justiça | **S** não (30) |
| Juízo 100% digital | **S** não (30) |
| Partes no polo ativo | **S** 1 (30) |
| Partes no polo passivo | **S** 0 (30) |
| Outros participantes | **S** 0 (30) |
| Tipo e papel no ativo | **V** pessoa física · AUTOR (30) |
| Representante no ativo | **V** advogado (30) |
| Presença de endereço no ativo | **?** desconhecido (30) |
| Quantidade de documentos | **S** 0 (19), 6 (4), 1 (2), 5 (2), 2 (1), 7 (1), 8 (1) |
| Tipo e quantidade de documentos | **S** Petição Inicial × 1 (11), Inicial × 1 (9), Comprovante de Residência × 1 (8), Documento de Identificação × 1 (8), Procuração × 1 (8), Processo administrativo × 1 (6), Substabelecimento × 1 (1)<br>**?** outra opção × 2 (1) |
| Principal pela leitura da rodada | **V** sim (11)<br>**?** não (19) |

### trf5-1g, escritório B

| Campo | Ocorrências por cobertura |
| --- | --- |
| Matéria | **S** DIREITO PREVIDENCIÁRIO (6) |
| Jurisdição | **S** RN / Pau dos Ferros (3), RN / Natal (2), PE / Recife/Jaboatão dos Guararapes (1) |
| Classe | **V** 436 (5)<br>**S** 120 (1) |
| Quantidade de assuntos | **S** 1 (6) |
| Assuntos adicionais | **S** 11946 (5), 14769 (1) |
| Valor da causa | **S** R$ 10–100 mil (1)<br>**N** em branco (5) |
| Gratuidade | **S** não (5), sim (1) |
| Tutela/liminar | **S** não (5), sim (1) |
| Prioridades | **S** nenhuma (6) |
| Segredo de justiça | **S** não (6) |
| Juízo 100% digital | **?** desconhecido (6) |
| Partes no polo ativo | **S** 1 (2)<br>**N** 0 (4) |
| Partes no polo passivo | **S** 0 (4), 1 (2) |
| Outros participantes | **S** 0 (6) |
| Tipo e papel no ativo | **V** pessoa física · AUTOR (1)<br>**S** pessoa física · IMPETRANTE (1) |
| Tipo e papel no passivo | **?** pessoa jurídica/ente · IMPETRADO (1), pessoa jurídica/ente · REU (1) |
| Representante no ativo | **V** advogado (6) |
| Presença de endereço no ativo | **?** desconhecido (2) |
| Presença de endereço no passivo | **?** desconhecido (2) |
| Quantidade de documentos | **S** 0 (6) |
| Principal pela leitura da rodada | **?** não (6) |

## Repetir a coleta

Use `python -m tools.pending_drafts TENANT PORTAL [PORTAL ...]` no checkout da revisão, com o ambiente e `LoadCredential` do servidor hospedado. `--limite` aceita de 1 a 30. Use uma execução por tenant e preserve a ordem dos portais. O comando usa as credenciais e recusas persistidas do servidor e escreve apenas as distribuições sanitizadas.

O comando é de operador. A comparação cruza rascunhos de uma conta inteira e depende das permissões e do cofre do operador. A superfície MCP e os contratos HTTP seguem os fluxos existentes de preparo e leitura.
