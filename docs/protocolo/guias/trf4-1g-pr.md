# Protocolo inicial: trf4-1g-pr

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
   Informe o código, o nome do assunto e o texto de busca. A competência deve constar na lista devolvida pelo portal.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (Autuação e conferência de minuta em sessões independentes em 14/12/2026). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `eproc`. Campos: 27 (11 preenche e confere, 5 parcial, 11 ainda não).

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

- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo (`ativo`: `parte.papel_polo_ativo`).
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
| cnpj | texto com 14 dígitos, pontuação opcional (`"11.222.333/0001-00"`) |
| lookup | texto da busca no portal; numa lista (assuntos), objetos com `codigo`, `busca` e `nome` |
| file | caminho do PDF, relativo à pasta do pedido |

Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.

```json
{
  "portal": "trf4-1g-pr",
  "processo": {
    "jurisdicao": "Apucarana",
    "rito": "JUIZADO ESPECIAL FEDERAL",
    "competencia": "Cível",
    "classe": "AÇÃO CIVIL COLETIVA",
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

- O Eproc filtra o contexto de autuação por localidade, rito, área, classe e assunto. As opções de classe incluem a lista inicial da tela.
- O preparo usa um autor pessoa física e uma entidade ré já cadastrados. Informe principal=true em ambos e copie a grafia do cadastro.
- Informe um valor de causa em reais e um assunto principal. Classes com etapas ou representações adicionais exigem preparo manual.
- Os PDFs aceitos pelo perfil são Petição Inicial e Outros, com descrição obrigatória em Outros. O Jurisync limita cada PDF a 10.000.000 bytes.
- O rascunho fica nas iniciais pendentes de distribuição. A conferência reabre a inicial em outra sessão e compara o conteúdo de cada PDF.
- Para o assunto 04010201 (APOSENTADORIA POR IDADE - URBANA (ART. 48/51)), use Curitiba, Juizado Especial Federal, Previdenciária, PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL e JEF Previdenciária. Autor pessoa física já cadastrado, entidade ré INSTITUTO NACIONAL DO SEGURO SOCIAL - INSS e nenhum sigilo. A inicial fica pendente para revisão.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Localidade judicial | choice | sim |  | Apucarana; Arapongas; Astorga - Londrina; Astorga - Maringá; Campo Mourão; Cascavel; Curitiba; Foz do Iguaçu; Francisco Beltrão; Guaíra; Guarapuava; Ibaiti - Jacarezinho; Ibaiti - Londrina; Ibaiti - Telêmaco Borba; Ivaiporã; Jacarezinho; Londrina; Maringá; Paranaguá; Paranavaí; Pato Branco; Pitanga; Ponta Grossa; Telêmaco Borba; Toledo; Umuarama; União da Vitória; Wenceslau Braz | preenche e confere |
| `processo.rito` | Rito do processo | choice | sim | `processo.jurisdicao` | JUIZADO ESPECIAL FEDERAL; RITO ORDINÁRIO (COMUM) | preenche e confere |
| `processo.competencia` | Área | choice | sim | `processo.jurisdicao`, `processo.rito` | Cível; Criminal; Execução Fiscal; Habitacional; Previdenciária; Saúde; Tributária | preenche e confere |
| `processo.classe` | Classe processual | choice | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia` | até 136 opções, consulte a etapa Informações do processo no Eproc | preenche e confere: Opções iniciais da tela. O portal filtra a elegibilidade conforme localidade, rito e área. |
| `processo.sigilo` | Nível de sigilo do processo | choice | sim |  | Sem Sigilo (Nível 0); Segredo de Justiça (Nível 1) | preenche e confere |
| `processo.valor_causa` | Valor da causa | money | sim |  |  | preenche e confere: A tela oferece também Não se aplica, Renúncia e Valor de alçada, conforme o rito. |
| `processo.valor_nao_aplicavel` | Não se aplica valor da causa | boolean |  |  |  | ainda não |
| `processo.renuncia_valor` | Renúncia de valor | boolean |  | `processo.rito` |  | ainda não |
| `processo.valor_alcada` | Valor de alçada | boolean |  | `processo.rito` |  | ainda não |
| `processo.assuntos` | Assunto principal | lookup (lista) | sim | `processo.jurisdicao`, `processo.rito`, `processo.competencia`, `processo.classe` |  | parcial: Informe apenas um assunto principal. O Eproc precisa confirmar o código, o nome e a competência. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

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
