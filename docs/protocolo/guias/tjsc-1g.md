# Protocolo inicial: tjsc-1g

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
Use 010306, Inquérito / Processo / Recurso Administrativo. A competência precisa estar disponível no portal.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (Ciclo de inicial no TJSC em 12/12/2026). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `eproc`. Campos: 16 (6 preenche e confere, 10 parcial, 0 ainda não).

Um pedido com campo marcado como "ainda não" (ou fora do que um campo parcial cobre) é recusado antes de
qualquer login, com o motivo: nada é descartado em silêncio. O rascunho nunca é protocolado; o advogado
revisa e protocola.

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

- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo.
- Informe em `nome` a grafia do cadastro do portal. O Jurisync confere o nome do autor e do representante.
- `arquivo` (o PDF, relativo à pasta do pedido) e `principal` (`true` na petição; um só) de cada documento.

Um valor vazio (`null`, `""` ou `[]`) conta como ausente. Formato de cada tipo:

| Tipo | Valor |
|---|---|
| choice | texto com o rótulo completo de uma das opções, tal como aparece no portal |
| boolean | `true` ou `false` |
| text | texto |
| money | texto em reais, `"1.234,56"` |
| cpf | texto com 11 dígitos, pontuação opcional (`"123.456.789-09"`) |
| lookup | texto da busca no portal; numa lista (assuntos), objetos com `codigo`, `busca` e `nome` |
| file | caminho do PDF, relativo à pasta do pedido |

Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.

```json
{
  "portal": "tjsc-1g",
  "processo": {
    "jurisdicao": "Florianópolis",
    "rito": "RITO ORDINÁRIO (COMUM)",
    "competencia": "Fazenda Pública",
    "classe": "PROCEDIMENTO COMUM CÍVEL",
    "sigilo": "Sem Sigilo (Nível 0)",
    "valor_causa": "1.000,00",
    "assuntos": [
      {
        "codigo": "00000",
        "busca": "texto da busca",
        "nome": "NOME QUE O PORTAL MOSTRA"
      }
    ]
  },
  "partes": [
    {
      "polo": "ativo",
      "tipo_pessoa": "Pessoa Física",
      "cpf": "123.456.789-09",
      "nome": "NOME FICTÍCIO DA PARTE"
    }
  ],
  "documentos": [
    {
      "arquivo": "peticao.pdf",
      "principal": true,
      "tipo": "PETIÇÃO INICIAL",
      "descricao": "Petição inicial"
    }
  ]
}
```

## Observações da autuação

- Recorte de Florianópolis, Fazenda Pública, competência residual e Estado de Santa Catarina no polo passivo. O preparo termina em Salvar para distribuição futura.
- Um autor pessoa física já cadastrado, sem inclusão de endereço ou alteração de cadastro. Os PDFs são conferidos por SHA-256 na releitura.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Localidade judicial | choice | sim |  | Florianópolis | parcial: Somente a opção validada para o procedimento comum de Florianópolis. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.rito` | Rito do processo | choice | sim | `processo.jurisdicao` | RITO ORDINÁRIO (COMUM) | parcial: Somente a opção validada para o procedimento comum de Florianópolis. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.competencia` | Área | choice | sim | `processo.jurisdicao`, `processo.rito` | Fazenda Pública | parcial: Somente a opção validada para o procedimento comum de Florianópolis. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.classe` | Classe processual | choice | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia` | PROCEDIMENTO COMUM CÍVEL | parcial: Somente a opção validada para o procedimento comum de Florianópolis. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.sigilo` | Nível de sigilo do processo | choice | sim |  | Sem Sigilo (Nível 0) | parcial: Somente a opção validada para o procedimento comum de Florianópolis. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.valor_causa` | Valor da causa | money | sim |  |  | preenche e confere |
| `processo.assuntos` | Assunto principal | lookup (lista) | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia`, `processo.classe` |  | parcial: Informe codigo, nome e busca para 010306. A seleção exige a opção Fazenda Pública - Competência Residual. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo | preenche e confere: O formulário abre a etapa de autores primeiro. O avanço para réus depende do preenchimento do polo ativo. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice | sim |  | Pessoa Física; Entidade | parcial: Pessoa Física no polo ativo e Entidade no polo passivo. O Eproc deve localizar os cadastros existentes. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.nome` | Nome registrado no Eproc | lookup | sim |  |  | preenche e confere: Nome exato do autor encontrado por CPF e da entidade ré escolhida da lista do portal. |
| `parte.principal` | Parte principal | boolean | sim |  |  | parcial: Informe true para as duas partes. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cpf` | CPF | cpf |  | `parte.tipo_pessoa` |  | preenche e confere: Identifica o autor pessoa física já cadastrado no Eproc. |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | PDF | file | sim |  |  | preenche e confere |
| `documento.tipo` | Tipo de documento | choice | sim |  | PETIÇÃO INICIAL; OUTROS | parcial: Marque principal=true apenas na PETIÇÃO INICIAL. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `documento.sigilo` | Nível de sigilo do PDF | choice | sim |  | Sem Sigilo (Nível 0) | preenche e confere |
| `documento.descricao` | Observação do PDF | text |  | `documento.tipo` |  | parcial: Obrigatória para OUTROS. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
