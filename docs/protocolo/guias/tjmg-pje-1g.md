# Protocolo inicial: tjmg-pje-1g

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
   No MCP, use `pje_list_filing_options` com `portal` e `materia`. Passe `jurisdicao` para listar suas
   classes e `runId` de um rascunho vinculado para ler também as prioridades, os tipos da petição principal
   e as opções de participação. No terminal, execute o comando correspondente.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal tjmg-pje-1g --materia "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO"
   python -m jurisync.connectors.pje.filing.generic options --portal tjmg-pje-1g --materia "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO" --jurisdicao "Belo Horizonte"
   python -m jurisync.connectors.pje.filing.generic options --portal tjmg-pje-1g --materia "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO" --jurisdicao "Belo Horizonte" --run DIR
   ```

   Nos seletores, o Jurisync aceita um trecho delimitado quando ele identifica uma única opção. A escolha
   ignora acentos, maiúsculas e espaços repetidos e dá preferência ao rótulo completo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com
   `portal: "tjmg-pje-1g"`, `runId` e `search: "Recurso Administrativo"`. O terminal oferece a mesma consulta.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal tjmg-pje-1g --run DIR --assunto "Recurso Administrativo"
   ```

   Confira o `caminho` e siga `next` no MCP ou avance com `--page 2` no terminal. O portal omite os
   assuntos já associados ao rascunho consultado.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

   `python -m jurisync.connectors.pje.filing.generic validate --request pedido.json`


## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (Recorte do teste autenticado em Belo Horizonte em 12/12/2026. Listas parciais.). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `pje-jsf`. Campos: 36 (21 preenche e confere, 1 ainda não, 14 bloqueado).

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

- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo (`ativo`: `parte.papel_polo_ativo`, `passivo`: `parte.papel_polo_passivo`).
- Informe em `nome` a grafia do cadastro do portal. O Jurisync confere o nome do autor e do representante.
- Para um órgão público (`orgao_publico: true`), informe o `cnpj` da linha da busca. O Jurisync
  confere o CNPJ e o papel associados no polo correspondente.
- `arquivo` (o PDF, relativo à pasta do pedido) e `principal` (`true` na petição; um só) de cada documento.

Um valor vazio (`null`, `""` ou `[]`) conta como ausente. Formato de cada tipo:

| Tipo | Valor |
|---|---|
| choice | texto com o rótulo completo de uma das opções, tal como aparece no portal |
| boolean | `true` ou `false` |
| text | texto |
| date | texto `"AAAA-MM-DD"` |
| money | texto em reais, `"1.234,56"` |
| cpf | texto com 11 dígitos, pontuação opcional (`"123.456.789-09"`) |
| cnpj | texto com 14 dígitos, pontuação opcional (`"11.222.333/0001-00"`) |
| cep | texto com 8 dígitos, hífen opcional (`"00000-000"`) |
| lookup | texto da busca no portal; numa lista (assuntos), objetos com `codigo`, `busca` e `nome` |
| file | caminho do PDF, relativo à pasta do pedido |

Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.

```json
{
  "portal": "tjmg-pje-1g",
  "processo": {
    "materia": "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO",
    "jurisdicao": "Belo Horizonte",
    "classe": "[CÍVEL] PROCEDIMENTO COMUM CÍVEL (7)",
    "assuntos": [
      {
        "codigo": "00000",
        "busca": "texto da busca",
        "nome": "NOME QUE O PORTAL MOSTRA"
      }
    ],
    "justica_gratuita": false,
    "tutela_liminar": false,
    "valor_causa": "1.000,00"
  },
  "partes": [
    {
      "polo": "ativo",
      "papel": "AUTOR",
      "tipo_pessoa": "Física",
      "cpf": "123.456.789-09",
      "nome": "NOME FICTÍCIO DA PARTE",
      "endereco": {
        "cep": "00000-000",
        "numero": "100"
      }
    }
  ],
  "documentos": [
    {
      "arquivo": "peticao.pdf",
      "principal": true,
      "tipo": "Petição Inicial",
      "descricao": "Petição inicial"
    }
  ]
}
```

## Observações da autuação

- O exemplo de estrutura acima mostra o autor. Informe também a parte passiva com papel RÉU/RÉ, tipo_pessoa Jurídica, orgao_publico true, orgao_publico_nome, nome e cnpj. O AUTOR exige CPF e endereço já cadastrado com CEP e número que identifiquem uma única linha.
- Procedimento comum cível (7) em Belo Horizonte. PDF principal Petição Inicial e anexos Documento de Comprovação. O portal salva o principal ao concluir o upload. A releitura e a exclusão foram verificadas em sessões independentes.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.materia` | Matéria (área do direito) | choice | sim |  | DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO | preenche e confere |
| `processo.jurisdicao` | Jurisdição | choice | sim | `processo.materia` | Belo Horizonte, consulte `pje_list_filing_options` ou `generic options` com `--materia` | preenche e confere |
| `processo.classe` | Classe judicial | choice | sim | `processo.materia`, `processo.jurisdicao` | [CÍVEL] PROCEDIMENTO COMUM CÍVEL (7), consulte `pje_list_filing_options` ou `generic options` com `--materia` e `--jurisdicao` | preenche e confere |
| `processo.assuntos` | Assuntos (o primeiro é o principal) | lookup (lista) | sim | `processo.classe` | consulte `pje_search_filing_subjects` ou `generic options --run DIR --assunto` | preenche e confere: Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere |
| `processo.valor_causa` | Valor da causa (R$) | money | sim |  |  | preenche e confere |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo; outros | preenche e confere: Indique o polo de cada parte. A conferência usa a grade daquele polo. |
| `parte.papel_polo_ativo` | Tipo da parte no polo ativo | choice |  | `processo.classe`, `parte.polo` | AUTOR | preenche e confere: Escolha o rótulo oferecido para a classe do processo. |
| `parte.papel_polo_passivo` | Tipo da parte no polo passivo | choice |  | `processo.classe`, `parte.polo` | RÉU/RÉ | preenche e confere: Escolha o rótulo oferecido para a classe do processo. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice |  | `parte.polo` | Física; Jurídica | preenche e confere: O papel define as opções do seletor. Os campos de identificação são revelados após escolher o tipo. |
| `parte.cpf` | CPF | cpf |  | `parte.tipo_pessoa` |  | preenche e confere: CPF consultado e conferido na grade do polo escolhido. |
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
| `parte.cnpj` | CNPJ (pessoa jurídica que não é órgão público) | cnpj |  | `parte.orgao_publico` |  | preenche e confere: Busca pelo documento principal e conferência de CNPJ, nome e papel na grade. |
| `parte.autoridade` | Ente ou autoridade (busca) | lookup |  | `parte.tipo_pessoa` | consulte a busca de entes e autoridades do portal | bloqueado: O controle não apareceu nas telas consultadas deste portal. |

## Parte: endereços

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.endereco.cep` | CEP | cep (lista) |  |  |  | preenche e confere: Consulta a sugestão do CEP e confere a grade do cadastro. |
| `parte.endereco.numero` | Número | text (lista) |  |  |  | preenche e confere: Conferido na coluna Número da grade de endereços. |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representação | choice (lista) |  | `processo.classe`, `parte.polo` | consulte o seletor correspondente na autuação do PJe | ainda não |
| `representante.nome_social` | Nome social do advogado | boolean (lista) |  | `representante.tipo` |  | bloqueado: O controle não apareceu nas telas consultadas deste portal. |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file (lista) |  |  |  | preenche e confere: Obrigatório para o formato Arquivo PDF e para anexos. |
| `documento.tipo` | Tipo de documento | choice (lista) |  |  | Petição Inicial; PETIÇÃO INICIAL; Documento de Comprovação; Outros documentos, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal) | preenche e confere: Obrigatório para anexos. Na principal, o padrão é Petição inicial. |
| `documento.descricao` | Descrição | text (lista) |  |  |  | preenche e confere: no TRF5 e no TRF1, use o nome do arquivo sem `.pdf` na descrição de cada anexo. O PJe guarda assim. |
| `documento.numero` | Número (opcional) | text (lista) |  |  |  | preenche e confere |
