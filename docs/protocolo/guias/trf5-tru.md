# Protocolo inicial: trf5-tru

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
   No MCP, use `pje_list_filing_options` com `portal` e `materia`. Passe `jurisdicao` para listar suas
   classes e `runId` de um rascunho vinculado para ler também as prioridades, os tipos da petição principal
   e as opções de participação. No terminal, execute o comando correspondente.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-tru --materia "DIREITO DO CONSUMIDOR"
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-tru --materia "DIREITO DO CONSUMIDOR" --jurisdicao "TRF5"
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-tru --materia "DIREITO DO CONSUMIDOR" --jurisdicao "TRF5" --run DIR
   ```

   Nos seletores, o Jurisync aceita um trecho delimitado quando ele identifica uma única opção. A escolha
   ignora acentos, maiúsculas e espaços repetidos e dá preferência ao rótulo completo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com
   `portal: "trf5-tru"`, `runId` e `search: "Aposentadoria por Idade"`. O terminal oferece a mesma consulta.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-tru --run DIR --assunto "Aposentadoria por Idade"
   ```

   Confira o `caminho` e siga `next` no MCP ou avance com `--page 2` no terminal. O portal omite os
   assuntos já associados ao rascunho consultado.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

   `python -m jurisync.connectors.pje.filing.generic validate --request pedido.json`


## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (Leitura autenticada da autuação do Tribunal e da TRU do TRF5 e das seis abas na classe Produção Antecipada de Provas em 2026-12-10.). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `pje-jsf`. Campos: 40 (25 preenche e confere, 1 ainda não, 14 bloqueado).

Campos "do portal" podem ser conferidos na tela. O pedido recusa esses campos e os bloqueados
antes do login, com o motivo. A execução prepara um rascunho para revisão do advogado.

## Formato do pedido

O pedido é um JSON com `portal`, `processo` (objeto), `partes` (lista) e `documentos` (lista). Cada chave usa
o id da tabela sem o prefixo:

- `processo.k` é a chave `k` de `processo`;
- Em `processo.assuntos`, use `generic options --run DIR --assunto` para obter `codigo` e `nome`
  da linha selecionável. Copie o texto consultado em `busca`. Nunca presuma o código CNJ.
- `parte.k` é a chave `k` de uma parte; `parte.endereco.k` fica em `endereco` (objeto) e `representante.k`
  em cada item de `representantes` (lista) da parte;
- `documento.k` é a chave `k` de cada item de `documentos`.

Chaves estruturais, sem id próprio na tabela:

- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo (`ativo`: `parte.papel_polo_ativo`).
- Informe em `nome` a grafia do cadastro do portal. O Jurisync confere o nome do autor e do representante.
- Para um órgão público (`orgao_publico: true`), informe o `cnpj` da linha da busca. O Jurisync
  confere o CNPJ e o papel associados no polo correspondente.
- `arquivo` (o PDF, relativo à pasta do pedido) e `principal` (`true` na petição; um só) de cada documento.

Um valor vazio (`null`, `""` ou `[]`) conta como ausente. Formato de cada tipo:

| Tipo | Valor |
|---|---|
| choice | texto com o rótulo completo de uma das opções, tal como aparece no portal |
| multi_choice | lista de textos, cada um uma das opções do portal |
| boolean | `true` ou `false` |
| text | texto |
| date | texto `"AAAA-MM-DD"` |
| money | texto em reais, `"1.234,56"` |
| cpf | texto com 11 dígitos, pontuação opcional (`"123.456.789-09"`) |
| lookup | texto da busca no portal; numa lista (assuntos), objetos com `codigo`, `busca` e `nome` |
| file | caminho do PDF, relativo à pasta do pedido |

Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.

```json
{
  "portal": "trf5-tru",
  "processo": {
    "materia": "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO",
    "jurisdicao": "TRF5",
    "classe": "<uma das opções do portal>",
    "assuntos": [
      {
        "codigo": "00000",
        "busca": "texto da busca",
        "nome": "NOME QUE O PORTAL MOSTRA"
      }
    ],
    "processo_referencia": "0000001-00.2026.8.05.0001",
    "justica_gratuita": false,
    "tutela_liminar": false,
    "valor_causa": "1.000,00",
    "segredo_justica": false,
    "prioridades": [],
    "conflito_competencia": "TRF - RESIDUAL - CONSUMIDOR - Seção Especialização"
  },
  "partes": [
    {
      "polo": "ativo",
      "papel": "REQUERENTE",
      "tipo_pessoa": "<uma das opções do portal>",
      "cpf": "123.456.789-09",
      "nome": "NOME FICTÍCIO DA PARTE"
    }
  ],
  "documentos": [
    {
      "arquivo": "peticao.pdf",
      "principal": true,
      "tipo": "<uma das opções do portal>",
      "descricao": "Petição inicial"
    }
  ]
}
```

## Observações da autuação

- O portal do Tribunal em segundo grau e da TRU oferece as jurisdições TRF5 e TRU.
- A captura cobre as jurisdições das 24 matérias e uma amostra de classes por matéria e jurisdição. Use a consulta ao vivo para as demais combinações.
- Na classe Produção Antecipada de Provas (15620), a busca ofereceu Abatimento proporcional do preço (7769) como assunto principal. O polo ativo ofereceu REQUERENTE e TERCEIRO INTERESSADO.
- A conferência independente confirmou a classificação, o assunto principal, a parte ativa, as características e os hashes dos dois PDFs. Após Remover, o rascunho deixou a lista de Não Protocolados e o link direto retornou a página de erro do PJe.
- O seletor da petição principal oferece Petição inicial e Petição Inicial. Na classe testada, a grade registrou Petição inicial. Use essa grafia completa para reproduzir o preparo conferido.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.materia` | Matéria (área do direito) | choice | sim |  | DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO; DIREITO À EDUCAÇÃO; DIREITO AMBIENTAL; DIREITO ASSISTENCIAL; DIREITO CIVIL > COISAS; DIREITO CIVIL > EMPRESAS; DIREITO CIVIL > FAMÍLIA; DIREITO CIVIL > FATOS JURÍDICOS; DIREITO CIVIL > OBRIGAÇÕES; DIREITO CIVIL > PESSOAS JURÍDICAS; DIREITO CIVIL > PESSOAS NATURAIS; DIREITO CIVIL > RESPONSABILIDADE CIVIL; DIREITO DA CRIANÇA E DO ADOLESCENTE; DIREITO DA SAÚDE; DIREITO DO CONSUMIDOR; DIREITO ELEITORAL; DIREITO INTERNACIONAL; DIREITO MARÍTIMO; DIREITO PENAL; DIREITO PREVIDENCIÁRIO; DIREITO PROCESSUAL CIVIL E DO TRABALHO; DIREITO PROCESSUAL PENAL; DIREITO TRIBUTÁRIO; QUESTÕES DE ALTA COMPLEXIDADE, GRANDE IMPACTO E REPERCUSSÃO | preenche e confere |
| `processo.jurisdicao` | Jurisdição | choice | sim | `processo.materia` | TRF5; TRU, consulte `pje_list_filing_options` ou `generic options` com `--materia` | preenche e confere |
| `processo.classe` | Classe judicial | choice | sim | `processo.materia`, `processo.jurisdicao` | até 41 opções, consulte `pje_list_filing_options` ou `generic options` com `--materia` e `--jurisdicao` | preenche e confere |
| `processo.assuntos` | Assuntos (o primeiro é o principal) | lookup (lista) | sim | `processo.classe` | consulte `pje_search_filing_subjects` ou `generic options --run DIR --assunto` | preenche e confere: Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ. |
| `processo.processo_referencia` | Processo referência (CNJ) | text |  | `processo.classe` |  | preenche e confere: Na jurisdição TRF5 em 16/12/2026, o Agravo de Instrumento (202) exigiu o CNJ. A Ação Rescisória (47) e o Mandado de Segurança Cível (120) exibiram referência facultativa. A gravação do número foi testada apenas no simulador. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere |
| `processo.valor_causa` | Valor da causa (R$) | money | sim |  |  | preenche e confere |
| `processo.segredo_justica` | Segredo de justiça (gravado à parte) | boolean |  |  |  | preenche e confere |
| `processo.prioridades` | Prioridades de tramitação | multi_choice (lista) |  |  | Doença terminal; Juízo 100% Digital; Pessoa com deficiência; Pessoa com transtorno do espectro autista; Pessoa em situação de rua; Pessoa idosa (60+); Pessoa idosa (80+); Quilombola; Ré(éu) presa(o), consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` | preenche e confere: A grade é relida após cada inclusão. |
| `processo.conflito_competencia` | Conflito de competência | choice |  | `processo.classe`, `processo.assuntos` | TRF - RESIDUAL - CONSUMIDOR - Seção Especialização; TRF - RESIDUAL - SAÚDE - Seção Especialização; TRF - RESIDUAL - Seção Especialização; TRF - RESIDUAL - SEQUESTRO INTERNACIONAL DE CRIANÇAS - Seção Especialização; TRF - RESIDUAL - SISTEMA FINANCEIRO DE HABITAÇÃO - Seção Especialização; TRF - TRIBUTÁRIO - Seção Especialização; TRF - ADMINISTRATIVO - IMPROBIDADE - Seção Especialização; TRF - ADMINISTRATIVO - Seção Especialização; TRF - ADUANEIRO - Seção Especialização; TRF - ASSISTENCIAL - Seção Especialização; TRF - ADMINISTRATIVO/RESIDUAL - DESAPROPRIAÇÃO E AGRÁRIO - Seção Especialização; TRF - EXECUÇÃO FISCAL - Seção Especialização; TRF - PREVIDENCIÁRIO - Seção Especialização; TRF - RESIDUAL - AMBIENTAL - Seção Especialização, consulte o seletor Conflito de competência da aba Informativo | preenche e confere: Consulte a lista após incluir os assuntos. O seletor grava ao alterar e o valor é conferido ao reabrir o Informativo. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo; outros | preenche e confere: Indique o polo de cada parte. A conferência usa a grade daquele polo. |
| `parte.papel_polo_ativo` | Tipo da parte no polo ativo | choice |  | `processo.classe`, `parte.polo` | REQUERENTE; TERCEIRO INTERESSADO | preenche e confere: Escolha o rótulo oferecido para a classe do processo. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice |  | `parte.polo` | consulte o seletor correspondente na autuação do PJe | preenche e confere: O papel define as opções do seletor. Os campos de identificação são revelados após escolher o tipo. |
| `parte.cpf` | CPF | cpf | sim | `parte.tipo_pessoa` |  | preenche e confere: CPF consultado e conferido na grade do polo escolhido. |
| `parte.brasileiro` | Brasileiro? (não: estrangeiro, sem CPF) | boolean |  | `parte.tipo_pessoa` |  | preenche e confere |
| `parte.passaporte` | Número do passaporte | text |  | `parte.brasileiro` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.pais_passaporte` | País do passaporte | choice |  | `parte.brasileiro` | consulte o seletor de países após marcar Brasileiro? como Não | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.tem_documento_alternativo` | Pessoa não individualizada tem documento alternativo? | boolean |  | `parte.nao_individualizada` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.alcunha` | Alcunha da pessoa sem documento | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.tipo_documento_alternativo` | Tipo de documento alternativo | choice |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` | consulte o seletor revelado na identificação da pessoa não individualizada | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.numero_documento_alternativo` | Número de documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.nome_documento_alternativo` | Nome no documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.uf_documento_alternativo` | UF do documento alternativo | choice |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` | consulte o seletor revelado na identificação da pessoa não individualizada | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.nascimento_documento_alternativo` | Nascimento no documento alternativo | date |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.expedicao_documento_alternativo` | Expedição do documento alternativo | date |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.orgao_documento_alternativo` | Órgão expedidor do documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.documento_alternativo_usado_falsamente` | Documento alternativo usado falsamente? | boolean |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `parte.orgao_publico` | Órgão público? | boolean |  | `parte.tipo_pessoa` |  | preenche e confere: True busca um órgão público no passivo ou em outros. False usa o formulário de CNPJ. |
| `parte.orgao_publico_nome` | Órgão público (busca pelo nome) | lookup |  | `parte.orgao_publico` | consulte a busca de órgãos públicos do portal | preenche e confere: O CNPJ identifica uma linha da busca. O polo e o papel são conferidos na grade. |
| `parte.autoridade` | Ente ou autoridade (busca) | lookup |  | `parte.tipo_pessoa` | consulte a busca de entes e autoridades do portal | bloqueado: O controle não apareceu nas telas consultadas deste portal. |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representação | choice (lista) |  | `processo.classe`, `parte.polo` | consulte o seletor correspondente na autuação do PJe | ainda não |
| `representante.nome_social` | Nome social do advogado | boolean (lista) |  | `representante.tipo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |
| `representante.aproveitar_de_processo` | Aproveitar advogados de outro processo | lookup |  |  | consulte o número CNJ do processo de origem | preenche e confere: A busca deve identificar o advogado solicitado. A ficha confirma o vínculo com a parte. |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file (lista) |  |  |  | preenche e confere: Obrigatório para o formato Arquivo PDF e para anexos. |
| `documento.tipo` | Tipo de documento | choice (lista) | sim |  | 141 opções, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal) | preenche e confere: Obrigatório para anexos. Na principal, o padrão é Petição inicial. |
| `documento.descricao` | Descrição | text (lista) |  |  |  | preenche e confere: Na validação, o anexo manteve como descrição o nome do arquivo sem `.pdf`. |
| `documento.numero` | Número (opcional) | text (lista) |  |  |  | preenche e confere |
| `documento.sigiloso` | Documento sigiloso | boolean (lista) |  |  |  | preenche e confere |
| `documento.formato_principal` | Petição como arquivo PDF ou pelo editor | choice |  |  | consulte o seletor correspondente na autuação do PJe | preenche e confere: Escolha Arquivo PDF com arquivo ou Editor de texto com texto_editor na petição principal. |
