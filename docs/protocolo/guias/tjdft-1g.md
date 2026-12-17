# Protocolo inicial: tjdft-1g

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
   No MCP, use `pje_list_filing_options` com `portal` e `materia`. Passe `jurisdicao` para listar suas
   classes e `runId` de um rascunho vinculado para ler também as prioridades, os tipos da petição principal
   e as opções de participação. No terminal, execute o comando correspondente.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal tjdft-1g --materia "DIREITO DO CONSUMIDOR"
   python -m jurisync.connectors.pje.filing.generic options --portal tjdft-1g --materia "DIREITO DO CONSUMIDOR" --jurisdicao "Brasília - Fórum Des. Joaquim Sousa Neto - (VERDE)"
   python -m jurisync.connectors.pje.filing.generic options --portal tjdft-1g --materia "DIREITO DO CONSUMIDOR" --jurisdicao "Brasília - Fórum Des. Joaquim Sousa Neto - (VERDE)" --run DIR
   ```

   Nos seletores, o Jurisync aceita um trecho delimitado quando ele identifica uma única opção. A escolha
   ignora acentos, maiúsculas e espaços repetidos e dá preferência ao rótulo completo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com
   `portal: "tjdft-1g"`, `runId` e `search: "Aposentadoria por Idade"`. O terminal oferece a mesma consulta.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal tjdft-1g --run DIR --assunto "Aposentadoria por Idade"
   ```

   Confira o `caminho` e siga `next` no MCP ou avance com `--page 2` no terminal. O portal omite os
   assuntos já associados ao rascunho consultado.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

   `python -m jurisync.connectors.pje.filing.generic validate --request pedido.json`


## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (Leitura autenticada da autuação e das seis abas na classe PROCEDIMENTO COMUM CÍVEL (7) em 2026-12-10.). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `pje-jsf`. Campos: 54 (22 preenche e confere, 18 parcial, 1 ainda não, 13 bloqueado).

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
- Use listas de objetos para `contato`. Cada objeto é um item da grade de cadastro da parte.
- `documento.k` é a chave `k` de cada item de `documentos`.

Chaves estruturais, sem id próprio na tabela:

- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo (`ativo`: `parte.papel_polo_ativo`, `passivo`: `parte.papel_polo_passivo`, `outros`: `parte.papel_outros`).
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
| cnpj | texto com 14 dígitos, pontuação opcional (`"11.222.333/0001-00"`) |
| cep | texto com 8 dígitos, hífen opcional (`"00000-000"`) |
| lookup | texto da busca no portal; numa lista (assuntos), objetos com `codigo`, `busca` e `nome` |
| file | caminho do PDF, relativo à pasta do pedido |

Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.

```json
{
  "portal": "tjdft-1g",
  "processo": {
    "materia": "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO",
    "jurisdicao": "Brasília - Fórum Des. Joaquim Sousa Neto - (VERDE)",
    "classe": "PROCEDIMENTO COMUM CÍVEL (7)",
    "assuntos": [
      {
        "codigo": "00000",
        "busca": "texto da busca",
        "nome": "NOME QUE O PORTAL MOSTRA"
      }
    ],
    "justica_gratuita": false,
    "tutela_liminar": false,
    "valor_causa": "1.000,00",
    "segredo_justica": false,
    "prioridades": [],
    "conflito_competencia": "Meio Ambiente"
  },
  "partes": [
    {
      "polo": "ativo",
      "papel": "RECONVINTE",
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

- A captura cobre as jurisdições das 29 matérias e uma amostra de classes por matéria e jurisdição. Use a consulta ao vivo para as demais combinações.
- Na autuação testada, o PJe ofereceu Depoimento (10940) como assunto principal e REQUERENTE no polo ativo.
- A conferência independente encontrou a classificação, o assunto, a parte ativa, as características e os PDFs com os tipos Petição Inicial e Comprovante.
- Após Remover, o rascunho saiu da lista de Não Protocolados e o link direto retornou a página de erro do PJe.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.materia` | Matéria (área do direito) | choice | sim |  | DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO; DIREITO AMBIENTAL; DIREITO ASSISTENCIAL; DIREITO CIVIL; DIREITO CIVIL > COISAS; DIREITO CIVIL > EMPRESAS; DIREITO CIVIL > FAMíLIA; DIREITO CIVIL > FATOS JURíDICOS; DIREITO CIVIL > OBRIGAçõES; DIREITO CIVIL > PESSOAS JURíDICAS; DIREITO CIVIL > PESSOAS NATURAIS; DIREITO CIVIL > RESPONSABILIDADE CIVIL; DIREITO CIVIL > SUCESSõES; DIREITO DA CRIANÇA E DO ADOLESCENTE; DIREITO DA SAÚDE; DIREITO DO CONSUMIDOR; DIREITO DO CONSUMIDOR > CONTRATOS DE CONSUMO; DIREITO INTERNACIONAL; DIREITO MARÍTIMO; DIREITO PENAL; DIREITO PENAL MILITAR; DIREITO PREVIDENCIÁRIO; DIREITO PROCESSUAL CIVIL E DO TRABALHO; DIREITO PROCESSUAL PENAL; DIREITO PROCESSUAL PENAL MILITAR; DIREITO TRIBUTÁRIO; DIREITO À EDUCAÇÃO; QUESTÕES DE ALTA COMPLEXIDADE, GRANDE IMPACTO E REPERCUSSÃO; REGISTROS PÚBLICOS | preenche e confere |
| `processo.jurisdicao` | Jurisdição | choice | sim | `processo.materia` | Brasília - Fórum Des. Joaquim Sousa Neto - (VERDE); Brasília - Fórum Des. José Júlio Leal Fagundes; Brasília - Fórum Des. Milton Sebastião Barbosa; Brazlândia - Fórum Des. Márcio Ribeiro; Ceilândia - Fórum Des. José Manoel Coelho; Gama - Fórum Des. José Fernandes de Andrade; Guará - Fórum Desa. Maria Thereza de Andrade Braga Haynes; Itapoã - Fórum Desa. Maria Aparecida Fernandes da Silva; Núcleo Bandeirante - Fórum Des. Hugo Auler; Paranoá - Fórum Des. Mauro Renan Bittencourt; Planaltina - Fórum Des. Lúcio Batista Arantes; Recanto das Emas - Fórum Des. Valtênio Mendes Cardoso; Riacho Fundo - Fórum Des. Cândido Colombo Cerqueira; Samambaia - Fórum Des. Raimundo Macedo; Santa Maria - Fórum Des. José Dilermando Meireles; Sobradinho - Fórum Des. Juscelino José Ribeiro; São Sebastião - Fórum Des. Everards Mota E Matos; Taguatinga - Fórum Des. Antônio Melo Martins; Águas Claras - Fórum Des. Helládio Toledo Monteiro, consulte `pje_list_filing_options` ou `generic options` com `--materia` | preenche e confere |
| `processo.classe` | Classe judicial | choice | sim | `processo.materia`, `processo.jurisdicao` | PROCEDIMENTO COMUM CÍVEL (7), consulte `pje_list_filing_options` ou `generic options` com `--materia` e `--jurisdicao` | preenche e confere |
| `processo.assuntos` | Assuntos (o primeiro é o principal) | lookup (lista) | sim | `processo.classe` | consulte `pje_search_filing_subjects` ou `generic options --run DIR --assunto` | preenche e confere: Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ. |
| `processo.processo_referencia` | Processo referência (CNJ) | text |  | `processo.classe` |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Informe o número no formato NNNNNNN-DD.AAAA.J.TR.OOOO quando a classe exibir o campo. O Jurisync envia o número com Incluir e confere em Dados iniciais. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere |
| `processo.valor_causa` | Valor da causa (R$) | money | sim |  |  | preenche e confere |
| `processo.segredo_justica` | Segredo de justiça (gravado à parte) | boolean |  |  |  | preenche e confere |
| `processo.segredo_justica_motivo` | Motivo do segredo de justiça (obrigatório quando há segredo) | choice |  | `processo.segredo_justica` | consulte o seletor correspondente na autuação do PJe | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.prioridades` | Prioridades de tramitação | multi_choice (lista) |  |  | 26 opções, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` | preenche e confere: A grade é relida após cada inclusão. |
| `processo.juizo_100_digital` | Juízo 100% Digital | boolean |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `processo.conflito_competencia` | Conflito de competência | choice |  | `processo.classe`, `processo.assuntos` | Meio Ambiente; Fazenda Pública; Saúde, consulte o seletor Conflito de competência da aba Informativo | preenche e confere: Consulte a lista após incluir os assuntos. O seletor grava ao alterar e o valor é conferido ao reabrir o Informativo. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo; outros | preenche e confere: Indique o polo de cada parte. A conferência usa a grade daquele polo. |
| `parte.papel_polo_ativo` | Tipo da parte no polo ativo | choice |  | `processo.classe`, `parte.polo` | RECONVINTE; ASSISTENTE LITISCONSORCIAL; REQUERENTE ESPÓLIO DE; REQUERENTE MASSA FALIDA DE; AUTOR ESPÓLIO DE; EXEQUENTE ESPÓLIO DE; HERDEIRO; HERDEIRO ESPÓLIO DE; RECONVINTE ESPÓLIO DE; AUTOR; REQUERENTE; AUTOR MASSA FALIDA DE; ASSISTENTE | preenche e confere: Escolha o rótulo oferecido para a classe do processo. |
| `parte.papel_polo_passivo` | Tipo da parte no polo passivo | choice |  | `processo.classe`, `parte.polo` | consulte o seletor correspondente na autuação do PJe | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Escolha o rótulo oferecido para a classe do processo. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.papel_outros` | Participação (outros participantes) | choice |  | `processo.classe`, `parte.polo` | consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Escolha a participação oferecida para a classe. Ela define os tipos de pessoa disponíveis. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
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
| `parte.orgao_publico` | Órgão público? | boolean |  | `parte.tipo_pessoa` |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. True busca um órgão público no passivo ou em outros. False usa o formulário de CNPJ. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.orgao_publico_nome` | Órgão público (busca pelo nome) | lookup |  | `parte.orgao_publico` | consulte a busca de órgãos públicos do portal | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. O CNPJ identifica uma linha da busca. O polo e o papel são conferidos na grade. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.cnpj` | CNPJ (pessoa jurídica que não é órgão público) | cnpj |  | `parte.orgao_publico` |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Busca pelo documento principal e conferência de CNPJ, nome e papel na grade. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.autoridade` | Ente ou autoridade (busca) | lookup |  | `parte.tipo_pessoa` | consulte a busca de entes e autoridades do portal | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Informe o nome completo. Se o PJe mostrar o mesmo nome em várias linhas, indique a posição entre essas linhas com {"nome": "...", "ocorrencia": "1"}. A grade confirma o nome e o papel no polo escolhido. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco_desconhecido` | Endereço desconhecido | boolean |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Informe quando o endereço da parte for desconhecido. A marca pertence ao processo. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

## Parte: endereços

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.endereco.cep` | CEP | cep (lista) |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Consulta a sugestão do CEP e confere a grade do cadastro. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.bairro` | Bairro | text (lista) |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. O PJe preenche pelo CEP. Quando o formulário permitir, grave o valor pedido e confira a grade. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.logradouro` | Logradouro | text (lista) |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. O PJe preenche pelo CEP. Quando o formulário permitir, grave o valor pedido e confira a grade. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.numero` | Número | text (lista) |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Conferido na coluna Número da grade de endereços. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.complemento` | Complemento | text (lista) |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Conferido na coluna Complemento da grade de endereços. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.correspondencia` | Endereço de correspondência | boolean (lista) |  |  |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Grava no endereço novo ou atualiza a marca na ficha do endereço existente. Confere ao reabrir a ficha. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

## Parte: meios de contato

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.contato.tipo` | Tipo do meio de contato | choice (lista) |  |  | consulte o seletor correspondente na autuação do PJe | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.contato.identificacao` | Identificação (telefone, e-mail...) | text (lista) |  | `parte.contato.tipo` |  | parcial: Somente se a tela oferecer o campo. A captura local não confirma esta opção. Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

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
| `documento.tipo` | Tipo de documento | choice (lista) | sim |  | 101 opções, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal) | preenche e confere: Obrigatório para anexos. Na principal, o padrão é Petição inicial. |
| `documento.descricao` | Descrição | text (lista) |  |  |  | preenche e confere: Na validação, a descrição do anexo coincidiu com o nome do arquivo sem `.pdf`. |
| `documento.numero` | Número (opcional) | text (lista) |  |  |  | preenche e confere |
| `documento.sigiloso` | Documento sigiloso | boolean (lista) |  |  |  | preenche e confere |
| `documento.formato_principal` | Petição como arquivo PDF ou pelo editor | choice |  |  | consulte o seletor correspondente na autuação do PJe | preenche e confere: Escolha Arquivo PDF com arquivo ou Editor de texto com texto_editor na petição principal. |
