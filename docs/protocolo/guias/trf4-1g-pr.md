# Catálogo de protocolo inicial do trf4-1g-pr

**Escrita não validada para trf4-1g-pr. O preparo exige gravar e reler um rascunho de teste.**
Os estados dos campos descrevem a implementação da família do portal.

Inspeção autenticada no Eproc da Justiça Federal do Paraná em 10/12/2026.

Família `eproc`. 23 campos (0 preenche e confere, 0 parcial, 23 ainda não).

## Observações da autuação

- O inventário cobre os controles observados na sessão do portal. A lista inicial de classes antecede o filtro por localidade, rito e área.
- A árvore e a busca de assuntos dependem do contexto da autuação. Os códigos selecionáveis são os retornados pelo Eproc.
- No recorte Curitiba, rito ordinário, área cível e Procedimento Comum, o portal apresentou DPVAT (022004) como selecionável para assunto principal e Responsabilidade Civil (0220) como selecionável para assunto complementar.
- O inventário ao vivo alcançou a tela de autores. O Eproc documenta a etapa Documentos com seleção de arquivo, tipo e sigilo. Os tipos disponíveis para uma inicial e o limite por PDF da instalação federal do Paraná ainda exigem conferência na tela.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Localidade judicial | choice | sim |  | Apucarana; Arapongas; Astorga - Londrina; Astorga - Maringá; Campo Mourão; Cascavel; Curitiba; Foz do Iguaçu; Francisco Beltrão; Guaíra; Guarapuava; Ibaiti - Jacarezinho; Ibaiti - Londrina; Ibaiti - Telêmaco Borba; Ivaiporã; Jacarezinho; Londrina; Maringá; Paranaguá; Paranavaí; Pato Branco; Pitanga; Ponta Grossa; Telêmaco Borba; Toledo; Umuarama; União da Vitória; Wenceslau Braz | ainda não |
| `processo.rito` | Rito do processo | choice | sim | `processo.jurisdicao` | JUIZADO ESPECIAL FEDERAL; RITO ORDINÁRIO (COMUM) | ainda não |
| `processo.competencia` | Área | choice |  | `processo.jurisdicao`, `processo.rito` | Cível; Criminal; Execução Fiscal; Habitacional; Previdenciária; Saúde; Tributária | ainda não |
| `processo.classe` | Classe processual | choice | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia` | até 136 opções, consulte a etapa Informações do processo no Eproc | ainda não: Opções iniciais da tela. O portal filtra a elegibilidade conforme localidade, rito e área. |
| `processo.sigilo` | Nível de sigilo do processo | choice | sim |  | Sem Sigilo (Nível 0); Segredo de Justiça (Nível 1) | ainda não |
| `processo.valor_causa` | Valor da causa | money |  |  |  | ainda não: A tela oferece também Não se aplica, Renúncia e Valor de alçada, conforme o rito. |
| `processo.valor_nao_aplicavel` | Não se aplica valor da causa | boolean |  |  |  | ainda não |
| `processo.renuncia_valor` | Renúncia de valor | boolean |  | `processo.rito` |  | ainda não |
| `processo.valor_alcada` | Valor de alçada | boolean |  | `processo.rito` |  | ainda não |
| `processo.assuntos` | Assunto principal e assuntos adicionais | lookup | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia`, `processo.classe` |  | ainda não: A etapa Assuntos usa busca por assunto ou glossário, com árvore filtrada pelo contexto da autuação. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo | ainda não: O formulário abre a etapa de autores primeiro. O avanço para réus depende do preenchimento do polo ativo. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice | sim |  | Entidade; Pessoa Física; Pessoa Jurídica | ainda não: Opções observadas na consulta do polo ativo. |
| `parte.nome` | Pesquisar pelo nome | lookup |  |  |  | ainda não: Localiza uma pessoa cadastrada para associação ao polo. |
| `parte.papel_polo_ativo` | Tipo de parte no polo ativo | choice |  |  | consulte a grade de autores após incluir uma parte | ainda não |
| `parte.principal` | Parte principal | boolean |  |  |  | ainda não |
| `parte.tipo_representacao` | Tipo de representação | choice |  |  | consulte a grade de autores após incluir uma parte | ainda não |
| `parte.justica_gratuita` | Justiça gratuita | choice |  |  | consulte a grade de autores após incluir uma parte | ainda não: Campo por autor observado no cabeçalho da grade. As opções dependem da inclusão de uma parte. |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cpf` | CPF | cpf |  | `parte.tipo_pessoa` |  | ainda não |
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
