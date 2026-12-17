# Protocolo inicial: trf1-1g

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
   No MCP, use `pje_list_filing_options` com `portal` e `materia`. Passe `jurisdicao` para listar suas
   classes e `runId` de um rascunho vinculado para ler também as prioridades, os tipos da petição principal
   e as opções de participação. No terminal, execute o comando correspondente.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal trf1-1g --materia "DIREITO PREVIDENCIÁRIO"
   python -m jurisync.connectors.pje.filing.generic options --portal trf1-1g --materia "DIREITO PREVIDENCIÁRIO" --jurisdicao "Seção Judiciária da Bahia"
   python -m jurisync.connectors.pje.filing.generic options --portal trf1-1g --materia "DIREITO PREVIDENCIÁRIO" --jurisdicao "Seção Judiciária da Bahia" --run DIR
   ```

   Nos seletores, o Jurisync aceita um trecho delimitado quando ele identifica uma única opção. A escolha
   ignora acentos, maiúsculas e espaços repetidos e dá preferência ao rótulo completo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com
   `portal: "trf1-1g"`, `runId` e `search: "Aposentadoria por Idade"`. O terminal oferece a mesma consulta.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal trf1-1g --run DIR --assunto "Aposentadoria por Idade"
   ```

   Confira o `caminho` e siga `next` no MCP ou avance com `--page 2` no terminal. O portal omite os
   assuntos já associados ao rascunho consultado.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

   `python -m jurisync.connectors.pje.filing.generic validate --request pedido.json`


## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (inventory of a test draft, read-only (12/2026)). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `pje-jsf`. Campos: 79 (75 preenche e confere, 1 parcial, 2 do portal, somente leitura, 1 bloqueado).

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
- Use listas de objetos para `contato`, `filiacao`. Cada objeto é um item da grade de cadastro da parte.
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
| long_text | texto (pode ter várias linhas) |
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
  "portal": "trf1-1g",
  "processo": {
    "materia": "DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO",
    "jurisdicao": "<uma das opções do portal>",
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
    "juizo_100_digital": false
  },
  "partes": [
    {
      "polo": "ativo",
      "papel": "ASSISTENTE",
      "tipo_pessoa": "Física",
      "cpf": "123.456.789-09",
      "nome": "NOME FICTÍCIO DA PARTE",
      "endereco": {
        "cep": "00000-000",
        "numero": "100"
      },
      "representantes": [
        {
          "tipo": "ADVOGADO",
          "cpf": "123.456.789-09",
          "oab_numero": "00000",
          "oab_uf": "AC",
          "nome": "NOME FICTÍCIO DO ADVOGADO"
        }
      ]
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

- No Mandado de Segurança Cível (120), escolha IMPETRANTE para a pessoa física do polo ativo e IMPETRADO no polo passivo. Após escolher IMPETRADO, o PJe oferece Jurídica, com a opção Órgão público, e Ente ou autoridade. Em Ente ou autoridade, use o nome completo exibido pelo PJe e indique a ocorrência quando ele se repetir.
- O PJe incluiu FISCAL DA LEI ao criar o rascunho da classe 120. Se aparecer na grade, inclua o nome, o CNPJ e o papel em outros participantes para conferir a linha criada pelo portal.
- Para a classe 12078, informe a matéria e a jurisdição da origem e use o rótulo completo da classe. Descreva no pedido as partes já trazidas pelo PJe para que o Jurisync as confira e complete as que estiverem faltando.
- No incidente, se Incluir vier sem ID, o Jurisync vincula apenas um novo ID da classe em Não Protocolados. O status-check confere Processo originário no resumo da aba Protocolar Inicial. Ele informa editor quando encontra o vínculo e confirmed_at_creation quando a evidência vem da confirmação da origem antes de Incluir.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.materia` | Matéria (área do direito) | choice | sim |  | DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO; DIREITO AMBIENTAL; DIREITO ASSISTENCIAL; DIREITO CIVIL > COISAS; DIREITO CIVIL > EMPRESAS; DIREITO CIVIL > FAMíLIA; DIREITO CIVIL > FATOS JURíDICOS; DIREITO CIVIL > OBRIGAçõES; DIREITO CIVIL > PESSOAS JURíDICAS; DIREITO CIVIL > PESSOAS NATURAIS; DIREITO CIVIL > RESPONSABILIDADE CIVIL; DIREITO CIVIL > SUCESSõES; DIREITO DA CRIANÇA E DO ADOLESCENTE; DIREITO DA SAÚDE; DIREITO DO CONSUMIDOR; DIREITO ELEITORAL; DIREITO INTERNACIONAL; DIREITO MARÍTIMO; DIREITO PENAL; DIREITO PREVIDENCIÁRIO; DIREITO PROCESSUAL CIVIL E DO TRABALHO; DIREITO PROCESSUAL PENAL; DIREITO TRIBUTÁRIO; DIREITO À EDUCAÇÃO; QUESTÕES DE ALTA COMPLEXIDADE, GRANDE IMPACTO E REPERCUSSÃO; REGISTROS PÚBLICOS | preenche e confere |
| `processo.jurisdicao` | Jurisdição | choice | sim | `processo.materia` | até 69 opções, consulte `pje_list_filing_options` ou `generic options` com `--materia` | preenche e confere |
| `processo.classe` | Classe judicial | choice | sim | `processo.materia`, `processo.jurisdicao` | até 96 opções, consulte `pje_list_filing_options` ou `generic options` com `--materia` e `--jurisdicao` | preenche e confere |
| `processo.assuntos` | Assuntos (o primeiro é o principal) | lookup (lista) | sim | `processo.classe` | consulte `pje_search_filing_subjects` ou `generic options --run DIR --assunto` | preenche e confere: Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ. |
| `processo.processo_referencia` | Processo referência (CNJ) | text |  | `processo.classe` |  | preenche e confere: Obrigatório para Cumprimento de Sentença contra a Fazenda Pública (12078). Informe o CNJ completo da origem neste PJe. O Jurisync usa Novo processo incidental e escolhe a classe na competência da origem. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere |
| `processo.valor_causa` | Valor da causa (R$) | money | sim |  |  | preenche e confere |
| `processo.segredo_justica` | Segredo de justiça (gravado à parte) | boolean |  |  |  | preenche e confere |
| `processo.segredo_justica_motivo` | Motivo do segredo de justiça (obrigatório quando há segredo) | choice | sim | `processo.segredo_justica` | Lei 5.869/73 Art.155 I - Exigência do interesse público.; Lei 5.869/73 Art.155 II - Casamento, filiação, separação, divórcio, alimentos e guarda de menores. | preenche e confere |
| `processo.prioridades` | Prioridades de tramitação | multi_choice (lista) |  |  | Art. 1048, II, do CPC (ECA); Art. 1048, III, do CPC (Lei Maria da Penha); Art. 1048, IV, do CPC (Licitação); Art. 13 - Portaria Conjunta CNJ Nº 7 de 23/10/2023; Art. 189-A, da Lei n. 11.101/2005; Art. 19, da Lei n. 9.507/1997; Art. 7o, parágrafo 4o, da Lei n. 12.016/2009; Idoso(a); Idoso(a) maior de 80 anos; Pessoa com deficiência; Pessoa com transtorno do espectro autista; Pessoa em situação de rua; Portador(a) de doença grave; Réu Preso, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` | preenche e confere: A grade é relida após cada inclusão. |
| `processo.juizo_100_digital` | Juízo 100% Digital | boolean |  |  |  | preenche e confere |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo; outros | preenche e confere: Indique o polo de cada parte. A conferência usa a grade daquele polo. |
| `parte.papel_polo_ativo` | Tipo da parte no polo ativo | choice |  | `processo.classe`, `parte.polo` | ASSISTENTE; TESTEMUNHA; TERCEIRO INTERESSADO; AUTOR; LITISCONSORTE; IMPETRANTE | preenche e confere: Escolha o rótulo oferecido para a classe do processo. |
| `parte.papel_polo_passivo` | Tipo da parte no polo passivo | choice |  | `processo.classe`, `parte.polo` | TERCEIRO INTERESSADO; REU; LITISCONSORTE; TESTEMUNHA; IMPETRADO | preenche e confere: Escolha o rótulo oferecido para a classe do processo. |
| `parte.papel_outros` | Participação (outros participantes) | choice |  | `processo.classe`, `parte.polo` | TESTEMUNHA; TERCEIRO INTERESSADO; FISCAL DA LEI; LITISCONSORTE; PERITO; AMICUS CURIAE | preenche e confere: Escolha a participação oferecida para a classe. Ela define os tipos de pessoa disponíveis. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice |  | `parte.polo` | Física; Jurídica; Ente ou autoridade | preenche e confere: O papel define as opções do seletor. Os campos de identificação são revelados após escolher o tipo. |
| `parte.cpf` | CPF | cpf | sim | `parte.tipo_pessoa` |  | preenche e confere: CPF consultado e conferido na grade do polo escolhido. |
| `parte.brasileiro` | Brasileiro? (não: estrangeiro, sem CPF) | boolean |  | `parte.tipo_pessoa` |  | preenche e confere |
| `parte.passaporte` | Número do passaporte | text |  | `parte.brasileiro` |  | preenche e confere |
| `parte.pais_passaporte` | País do passaporte | choice |  | `parte.brasileiro` | consulte o seletor de países após marcar Brasileiro? como Não | preenche e confere |
| `parte.nao_individualizada` | Pessoa não individualizada | boolean |  | `parte.tipo_pessoa` |  | preenche e confere |
| `parte.tem_documento_alternativo` | Pessoa não individualizada tem documento alternativo? | boolean |  | `parte.nao_individualizada` |  | preenche e confere |
| `parte.alcunha` | Alcunha da pessoa sem documento | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.tipo_documento_alternativo` | Tipo de documento alternativo | choice |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` | consulte o seletor revelado na identificação da pessoa não individualizada | preenche e confere |
| `parte.numero_documento_alternativo` | Número de documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.nome_documento_alternativo` | Nome no documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.uf_documento_alternativo` | UF do documento alternativo | choice |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` | consulte o seletor revelado na identificação da pessoa não individualizada | preenche e confere |
| `parte.nascimento_documento_alternativo` | Nascimento no documento alternativo | date |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.expedicao_documento_alternativo` | Expedição do documento alternativo | date |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.orgao_documento_alternativo` | Órgão expedidor do documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.documento_alternativo_usado_falsamente` | Documento alternativo usado falsamente? | boolean |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | preenche e confere |
| `parte.orgao_publico` | Órgão público? | boolean |  | `parte.tipo_pessoa` |  | preenche e confere: True busca um órgão público no passivo ou em outros. False usa o formulário de CNPJ. |
| `parte.orgao_publico_nome` | Órgão público (busca pelo nome) | lookup |  | `parte.orgao_publico` | consulte a busca de órgãos públicos do portal | preenche e confere: O CNPJ identifica uma linha da busca. O polo e o papel são conferidos na grade. |
| `parte.cnpj` | CNPJ (pessoa jurídica que não é órgão público) | cnpj | sim | `parte.orgao_publico` |  | preenche e confere: Busca pelo documento principal e conferência de CNPJ, nome e papel na grade. |
| `parte.autoridade` | Ente ou autoridade (busca) | lookup |  | `parte.tipo_pessoa` | consulte a busca de entes e autoridades do portal | preenche e confere: Informe o nome completo. Se o PJe mostrar o mesmo nome em várias linhas, indique a posição entre essas linhas com {"nome": "...", "ocorrencia": "1"}. A grade confirma o nome e o papel no polo escolhido. |
| `parte.nome_no_processo` | Nome da parte no processo (entre os nomes cadastrados) | choice |  |  | 2 opções, consulte os nomes cadastrados da pessoa no portal | preenche e confere: Grava na edição da parte e confere ao reabrir. |
| `parte.sigilosa` | Parte sigilosa | boolean |  |  |  | preenche e confere: Grava na edição da parte e confere ao reabrir. |
| `parte.situacao_rua` | Parte em situação de rua (Res. 425) | boolean |  |  |  | preenche e confere: Grava na edição da parte e confere ao reabrir. |
| `parte.procuradoria_defensoria` | Procuradoria ou Defensoria | choice |  |  | MT - Núcleo de Práticas Jurídicas da UFMT; GO - Núcleo de Prática Jurídica da Pontifícia Universidade Católica; DF - Núcleo de Práticas Jurídicas do UniCEUB; AP - Núcleo de Práticas Jurídicas da Faculdade Estácio do Amapá; BA - Núcleo de Práticas Jurídicas da Faculdade de Ilhéus; BA - Núcleo de Práticas Jurídicas da Faculdade Pitágoras; BA - Núcleo de Práticas Jurídicas da Faculdade São Francisco de Barreiras; BA - Núcleo de Práticas Jurídicas da Faculdades Integradas do Extremo Sul da Bahia; DF - Núcleo de Práticas Jurídicas IESB; MG - Núcleo de Práticas Jurídicas da Universidade FUMEC; DF - Núcleo de Prática Jurídica do Instituto Euro Americano de Educação Ciência Tecnologia; DF - Núcleo de Práticas Jurídicas UDF; MG - Núcleo de Práticas Jurídicas - UNILAVRAS; TO - Núcleo de Práticas Jurídicas da Faculdade Católica Dom Orione (FACDO); MG - Núcleo de Práticas Jurídicas ESAJUP/UFU; TO - Núcleo de Prática Jurídica do Centro Universitário Tocantinense Presidente Antônio Carlos - NPJ/UNITPAC; MG - Núcleo de Práticas Jurídicas da Escola Superior Dom Helder Câmara; MG - Núcleo de Práticas Jurídicas UNIFACIG; TO - Núcleo de Práticas Jurídicas do Curso de Direito da Universidade Unirg; MT - Núcleo de Práticas Jurídicas da Instituição de Ensino da UNIC - Ary Coelho; DF - Núcleo de Práticas Jurídicas da Universidade Católica de Brasília; TO - Núcleo de Práticas Jurídicas da Faculdade de Ciências do Tocantins (FACIT); RO - Núcleo de Práticas Jurídicas da Faculdade Católica (FCR); MT - Núcleo de Práticas Jurídicas - Uniasselvi Rondonópolis; PI - Núcleo de Práticas Jurídicas da Universidade Estadual de Parnaíba (SAJU); DF - Núcleo de Prática Jurídica do Centro Universitário do Planalto Central Apparecido dos Santos - UNICEPLAC; PI - Núcleo de Prática Jurídica da UNINASSAU; Defensoria Pública da União nos Estados e no Distrito Federal | preenche e confere: Grava na edição da parte e confere ao reabrir. |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.nome_civil` | Nome civil | text | sim |  |  | do portal, somente leitura: O campo nome é readonly na aba de informações pessoais do cadastro consultado por CPF. Use nome para conferir a identidade. |
| `parte.nome_social` | Nome social | text |  |  |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.nome_genitor` | Nome do pai | text |  |  |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.data_obito` | Data de óbito | date |  |  |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.etnia` | Raça ou etnia | choice |  |  | AMARELO; BRANCO; INDÍGENA; MULATO; NEGRO-PARDO; NEGRO-PRETO; NÃO DECLARADA; ÍNDIO | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.etnia_indigena` | Etnia indígena | text | sim | `parte.etnia` |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.estado_civil` | Estado civil | choice |  |  | Casado; Divorciado; Separado; Solteiro; União Estável; Viúvo | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.escolaridade` | Escolaridade | choice |  |  | Analfabeto; Doutorado; Ensino Básico; Ensino Básico Incompleto; Ensino Médio; Ensino Médio Incompleto; Ensino Superior; Ensino Superior Incompleto; Especialização; Mestrado | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.profissao` | Profissão | text |  |  |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.pais_nascimento` | País de nascimento | choice | sim |  | 251 opções, consulte o seletor correspondente na autuação do PJe | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.uf_nascimento` | Estado de nascimento | choice | sim | `parte.pais_nascimento` | ACRE; ALAGOAS; AMAPÁ; AMAZONAS; BAHIA; CEARÁ; DISTRITO FEDERAL; ESPÍRITO SANTO; GOIÁS; MARANHÃO; MATO GROSSO; MATO GROSSO DO SUL; MINAS GERAIS; PARANÁ; PARAÍBA; PARÁ; PERNAMBUCO; PIAUÍ; RIO DE JANEIRO; RIO GRANDE DO NORTE; RIO GRANDE DO SUL; RONDÔNIA; RORAIMA; SANTA CATARINA; SERGIPE; SÃO PAULO; TOCANTINS | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.municipio_nascimento` | Município de nascimento | text | sim | `parte.uf_nascimento` |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |

## Parte: pessoa jurídica

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.nome_fantasia` | Nome de fantasia | text |  |  |  | do portal, somente leitura: idCadastroPPJnomeFantasia aparece readonly na aba de informações da PJ. O CNPJ consulta o cadastro já existente. |
| `parte.data_encerramento` | Data de encerramento de atividades | date |  |  |  | preenche e confere: Releitura na aba de cadastro. Uma alteração afeta o cadastro global da pessoa. |

## Parte: endereços

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.endereco.cep` | CEP | cep (lista) | sim |  |  | preenche e confere: Consulta a sugestão do CEP e confere a grade do cadastro. |
| `parte.endereco.uf` | Estado (vem do CEP) | text (lista) |  |  |  | preenche e confere: A consulta de CEP preenche o estado. Se o controle continuar desabilitado, apenas confira o valor cadastrado. |
| `parte.endereco.cidade` | Cidade (vem do CEP) | text (lista) |  |  |  | preenche e confere: A consulta de CEP preenche a cidade. Se o controle continuar desabilitado, apenas confira o valor cadastrado. |
| `parte.endereco.bairro` | Bairro | text (lista) | sim |  |  | preenche e confere: O PJe preenche pelo CEP. Quando o formulário permitir, grave o valor pedido e confira a grade. |
| `parte.endereco.logradouro` | Logradouro | text (lista) | sim |  |  | preenche e confere: O PJe preenche pelo CEP. Quando o formulário permitir, grave o valor pedido e confira a grade. |
| `parte.endereco.numero` | Número | text (lista) |  |  |  | preenche e confere: Conferido na coluna Número da grade de endereços. |
| `parte.endereco.complemento` | Complemento | text (lista) |  |  |  | preenche e confere: Conferido na coluna Complemento da grade de endereços. |
| `parte.endereco.correspondencia` | Endereço de correspondência | boolean (lista) |  |  |  | preenche e confere: Grava no endereço novo ou atualiza a marca na ficha do endereço existente. Confere ao reabrir a ficha. |

## Parte: meios de contato

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.contato.tipo` | Tipo do meio de contato | choice (lista) | sim |  | E-mail; Telefone; Whatsapp | preenche e confere: Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.contato.identificacao` | Identificação (telefone, e-mail...) | text (lista) | sim | `parte.contato.tipo` |  | preenche e confere: Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa. |

## Parte: filiação

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.filiacao.nome` | Nome (outra filiação) | text (lista) | sim |  |  | preenche e confere: Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa. |
| `parte.filiacao.tipo` | Mãe ou pai | choice (lista) |  |  | Mãe; Pai | preenche e confere: Inclui o item e relê a grade de cadastro. Uma alteração afeta o cadastro global da pessoa. |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representação | choice (lista) |  | `processo.classe`, `parte.polo` | ADVOGADO | parcial: ADVOGADO foi vinculado e conferido na grade. No Juizado Especial Cível (436), o seletor do polo ativo ofereceu CURADOR, REPRESENTANTE e TUTOR. O PJe exigiu selecionar um endereço de REPRESENTANTE, e a rodada parou diante de mais de um endereço cadastrado. A releitura não encontrou a linha de REPRESENTANTE. O reaproveitamento do endereço já marcado na ficha foi coberto em teste offline. A classe e o polo definem as opções e a parte principal precisa estar vinculada (RN313, RN355 e RN444 do PJe). Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `representante.cpf` | CPF do representante | cpf (lista) |  |  |  | preenche e confere |
| `representante.oab_numero` | Número da OAB | text (lista) |  | `representante.tipo` |  | preenche e confere |
| `representante.oab_uf` | UF da OAB | choice (lista) |  | `representante.tipo` | AC; AL; AP; AM; BA; CE; DF; ES; GO; MA; MT; MS; MG; PR; PB; PA; PE; PI; RJ; RN; RS; RO; RR; SC; SE; SP; TO | preenche e confere |
| `representante.nome_social` | Nome social do advogado | boolean (lista) |  | `representante.tipo` |  | bloqueado: No TRF1 a busca do advogado por CPF devolve a tabela preCadastroAdvogadoForm:table, sem o controle verificarNomeSocialAdvogado. |
| `representante.aproveitar_de_processo` | Aproveitar advogados de outro processo | lookup |  |  | consulte o número CNJ do processo de origem | preenche e confere: A busca deve identificar o advogado solicitado. A ficha confirma o vínculo com a parte. |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file (lista) |  |  |  | preenche e confere: Obrigatório para o formato Arquivo PDF e para anexos. |
| `documento.tipo` | Tipo de documento | choice (lista) | sim |  | 82 opções, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal) | preenche e confere: Obrigatório para anexos. Na principal, o padrão é Petição inicial. |
| `documento.descricao` | Descrição | text (lista) |  |  |  | preenche e confere: no TRF5 e no TRF1, use o nome do arquivo sem `.pdf` na descrição de cada anexo. O PJe guarda assim. |
| `documento.numero` | Número (opcional) | text (lista) |  |  |  | preenche e confere |
| `documento.sigiloso` | Documento sigiloso | boolean (lista) |  |  |  | preenche e confere |
| `documento.formato_principal` | Petição como arquivo PDF ou pelo editor | choice |  |  | Arquivo PDF; Editor de texto | preenche e confere: Escolha Arquivo PDF com arquivo ou Editor de texto com texto_editor na petição principal. |
| `documento.texto_editor` | Texto da petição no editor | long_text |  | `documento.formato_principal` |  | preenche e confere |
