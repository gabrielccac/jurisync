# Catálogo de protocolo inicial do trf6-1g

**Escrita não validada para trf6-1g. O preparo exige gravar e reler um rascunho de teste.**
Os estados dos campos descrevem a implementação da família do portal.

Leitura autenticada dos seletores de autuação do Eproc em 12/12/2026.

Família `eproc`. 27 campos (11 preenche e confere, 5 parcial, 11 ainda não).

## Observações da autuação

- A lista inicial de classes muda com a escolha dos filtros. A seleção deve ser confirmada no formulário da instalação.
- O portal filtra a área e a classe por localidade e rito.
- Em 14/12/2026, a inicial reabriu sem a competência selecionada. A conferência dos PDFs exigiu nova seleção. Exclusão confirmada em sessão independente. A escrita automática continua bloqueada.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Localidade judicial | choice | sim |  | Belo Horizonte; Divinópolis; Governador Valadares; Ipatinga; Ituiutaba; Janaúba; Juiz de Fora; Lavras; Manhuaçu; Montes Claros; Muriaé; Paracatu; Passos; Patos de Minas; Poços de Caldas; Ponte Nova; Pouso Alegre; São João Del Rei; São Sebastião do Paraíso; Sete Lagoas; Teófilo Otoni; Uberaba; Uberlândia; Unaí; Varginha; Viçosa | preenche e confere |
| `processo.rito` | Rito do processo | choice | sim | `processo.jurisdicao` | JUIZADO ESPECIAL FEDERAL; RITO ORDINÁRIO (COMUM) | preenche e confere |
| `processo.competencia` | Área | choice | sim | `processo.jurisdicao`, `processo.rito` | Cível; Criminal; Execução Fiscal; Previdenciária | preenche e confere |
| `processo.classe` | Classe processual | choice | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia` | até 205 opções, consulte a etapa Informações do processo no Eproc | preenche e confere: Inclui a classe do Juizado observada após selecionar o rito e a área previdenciária. A combinação precisa ser confirmada no portal. |
| `processo.sigilo` | Nível de sigilo do processo | choice | sim |  | Sem Sigilo (Nível 0); Segredo de Justiça (Nível 1) | preenche e confere |
| `processo.valor_causa` | Valor da causa | money | sim |  |  | preenche e confere: A tela oferece também Não se aplica, Renúncia e Valor de alçada, conforme o rito. |
| `processo.valor_nao_aplicavel` | Não se aplica valor da causa | boolean |  |  |  | ainda não |
| `processo.renuncia_valor` | Renúncia de valor | boolean |  | `processo.rito` |  | ainda não |
| `processo.valor_alcada` | Valor de alçada | boolean |  | `processo.rito` |  | ainda não |
| `processo.assuntos` | Assunto principal | lookup (lista) | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia`, `processo.classe` |  | parcial: Uma linha selecionável como principal, no formato codigo, nome e busca. A competência precisa ser unívoca para o pedido. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo | preenche e confere: O formulário abre a etapa de autores primeiro. O avanço para réus depende do preenchimento do polo ativo. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice | sim |  | Pessoa Física; Entidade | parcial: Pessoa Física no polo ativo e Entidade no polo passivo. O Eproc deve localizar os cadastros existentes. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.nome` | Nome registrado no Eproc | lookup | sim |  |  | preenche e confere: Nome exato do autor encontrado por CPF e da entidade ré escolhida da lista do portal. |
| `parte.papel_polo_ativo` | Tipo de parte no polo ativo | choice |  |  | consulte a grade de autores após incluir uma parte | ainda não |
| `parte.principal` | Parte principal | boolean | sim |  |  | parcial: Informe true para as duas partes. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.tipo_representacao` | Tipo de representação | choice |  |  | consulte a grade de autores após incluir uma parte | ainda não |
| `parte.justica_gratuita` | Justiça gratuita | choice |  |  | consulte a grade de autores após incluir uma parte | ainda não: Campo por autor observado no cabeçalho da grade. As opções dependem da inclusão de uma parte. |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cpf` | CPF | cpf |  | `parte.tipo_pessoa` |  | preenche e confere: Identifica o autor pessoa física já cadastrado no Eproc. |
| `parte.sem_cpf` | Motivo para consulta sem CPF | choice |  | `parte.tipo_pessoa` | ESTRANGEIRO SEM CPF; MENOR DE IDADE | ainda não |

## Parte: pessoa jurídica

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cnpj` | CNPJ | cnpj |  | `parte.tipo_pessoa` |  | ainda não |
| `parte.sem_cnpj` | Motivo para consulta sem CNPJ | choice |  | `parte.tipo_pessoa` | SEM DOCUMENTOS | ainda não |

## Parte: documentos de identificação

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.documento_identificacao.tipo` | Tipo de outro documento para consulta | choice |  |  | Certidão de Nascimento; Carteira Nacional de Habilitação; Conselho Regional de Administração; Carteira de Trabalho e Previdência Social; Inscrição Estadual; Inscrição Municipal; Ordem dos Advogados do Brasil; Passaporte; PIS/PASEP; Registro Geral; Registro Nacional de Estrangeiro; Identificação dos Procuradores; Título de Eleitor | ainda não |
| `parte.documento_identificacao.numero` | Número do outro documento para consulta | text |  | `parte.documento_identificacao.tipo` |  | ainda não |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | PDF | file | sim |  |  | preenche e confere |
| `documento.tipo` | Tipo de documento | choice | sim |  | PETIÇÃO INICIAL; OUTROS | parcial: Marque principal=true apenas na PETIÇÃO INICIAL. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `documento.sigilo` | Nível de sigilo do PDF | choice | sim |  | Sem Sigilo (Nível 0); Segredo de Justiça (Nível 1) | preenche e confere |
| `documento.descricao` | Observação do PDF | text |  | `documento.tipo` |  | parcial: Obrigatória para OUTROS. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
