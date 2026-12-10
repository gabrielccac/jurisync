# Protocolo inicial: trf5-1g

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.
   No MCP, use `pje_list_filing_options` com `portal` e `materia`. Passe `jurisdicao` para listar suas
   classes e `runId` de um rascunho vinculado para ler também as prioridades, os tipos da petição principal
   e as opções de participação. No terminal, execute o comando correspondente.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --materia "DIREITO PREVIDENCIÁRIO"
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --materia "DIREITO PREVIDENCIÁRIO" --jurisdicao "PE / Recife/Jaboatão dos Guararapes"
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --materia "DIREITO PREVIDENCIÁRIO" --jurisdicao "PE / Recife/Jaboatão dos Guararapes" --run DIR
   ```

   Nos seletores, o Jurisync aceita um trecho delimitado quando ele identifica uma única opção. A escolha
   ignora acentos, maiúsculas e espaços repetidos e dá preferência ao rótulo completo.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
   Use um rascunho já vinculado da mesma classificação. No MCP, chame `pje_search_filing_subjects` com
   `portal: "trf5-1g"`, `runId` e `search: "Aposentadoria por Idade"`. O terminal oferece a mesma consulta.

   ```sh
   python -m jurisync.connectors.pje.filing.generic options --portal trf5-1g --run DIR --assunto "Aposentadoria por Idade"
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

Família: `pje-jsf`. Campos: 78 (16 preenche e confere, 18 parcial, 44 ainda não).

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
  "portal": "trf5-1g",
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
    "justica_gratuita": false,
    "tutela_liminar": false,
    "valor_causa": "1.000,00",
    "segredo_justica": false,
    "prioridades": []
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

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.materia` | Matéria (área do direito) | choice | sim |  | DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO; DIREITO AMBIENTAL; DIREITO ASSISTENCIAL; DIREITO CIVIL > COISAS; DIREITO CIVIL > EMPRESAS; DIREITO CIVIL > FAMíLIA; DIREITO CIVIL > FATOS JURíDICOS; DIREITO CIVIL > OBRIGAçõES; DIREITO CIVIL > PESSOAS JURíDICAS; DIREITO CIVIL > PESSOAS NATURAIS; DIREITO CIVIL > RESPONSABILIDADE CIVIL; DIREITO CIVIL > SUCESSõES; DIREITO DA CRIANÇA E DO ADOLESCENTE; DIREITO DA SAÚDE; DIREITO DO CONSUMIDOR; DIREITO DO TRABALHO; DIREITO ELEITORAL; DIREITO INTERNACIONAL; DIREITO MARÍTIMO; DIREITO PENAL; DIREITO PREVIDENCIÁRIO; DIREITO PROCESSUAL CIVIL E DO TRABALHO; DIREITO PROCESSUAL PENAL; DIREITO TRIBUTÁRIO; DIREITO À EDUCAÇÃO; QUESTÕES DE ALTA COMPLEXIDADE, GRANDE IMPACTO E REPERCUSSÃO; REGISTROS PÚBLICOS | preenche e confere |
| `processo.jurisdicao` | Jurisdição | choice | sim | `processo.materia` | até 45 opções, consulte `pje_list_filing_options` ou `generic options` com `--materia` | preenche e confere |
| `processo.classe` | Classe judicial | choice | sim | `processo.materia`, `processo.jurisdicao` | até 84 opções, consulte `pje_list_filing_options` ou `generic options` com `--materia` e `--jurisdicao` | preenche e confere |
| `processo.assuntos` | Assuntos (o primeiro é o principal) | lookup (lista) | sim | `processo.classe` | consulte `pje_search_filing_subjects` ou `generic options --run DIR --assunto` | preenche e confere: Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere |
| `processo.valor_causa` | Valor da causa (R$) | money | sim |  |  | preenche e confere |
| `processo.segredo_justica` | Segredo de justiça (gravado à parte) | boolean |  |  |  | preenche e confere |
| `processo.segredo_justica_motivo` | Motivo do segredo de justiça (obrigatório quando há segredo) | choice | sim | `processo.segredo_justica` | Lei 5.869/73 Art.155 I - Exigência do interesse público.; Lei 5.869/73 Art.155 II - Casamento, filiação, separação, divórcio, alimentos e guarda de menores. | preenche e confere |
| `processo.prioridades` | Prioridades de tramitação | multi_choice (lista) |  |  | Doença terminal; Pessoa com deficiência; Pessoa com transtorno do espectro autista; Pessoa em situação de rua; Pessoa idosa (60+); Pessoa idosa (80+); Quilombola; Ré(éu) presa(o), consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` | parcial: Uma prioridade por pedido. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo; outros | parcial: Um autor pessoa física. Um órgão público no passivo e órgãos públicos em outros. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.papel_polo_ativo` | Tipo da parte no polo ativo | choice |  | `processo.classe`, `parte.polo` | AUTOR | parcial: só AUTOR (ou REQUERENTE) Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.papel_polo_passivo` | Tipo da parte no polo passivo | choice |  | `processo.classe`, `parte.polo` | REU | parcial: só RÉU, de órgão público Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.papel_outros` | Participação (outros participantes) | choice |  | `processo.classe`, `parte.polo` | FISCAL DA LEI; ÓRGÃO DE CUMPRIMENTO | parcial: só órgão público Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice |  | `parte.polo` | Física; Jurídica; Ente ou autoridade | parcial: física no polo ativo; jurídica (órgão público) nos demais Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.cpf` | CPF | cpf | sim | `parte.tipo_pessoa` |  | parcial: autor do polo ativo Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.brasileiro` | Brasileiro? (não: estrangeiro, sem CPF) | boolean |  | `parte.tipo_pessoa` |  | ainda não |
| `parte.nao_individualizada` | Pessoa não individualizada | boolean |  | `parte.tipo_pessoa` |  | ainda não |
| `parte.orgao_publico` | Órgão público? | boolean |  | `parte.tipo_pessoa` |  | parcial: sim, nos polos passivo e outros Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.orgao_publico_nome` | Órgão público (busca pelo nome) | lookup |  | `parte.orgao_publico` | consulte a busca de órgãos públicos do portal | parcial: polos passivo e outros Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.cnpj` | CNPJ (pessoa jurídica que não é órgão público) | cnpj | sim | `parte.orgao_publico` |  | ainda não |
| `parte.autoridade` | Ente ou autoridade (busca) | lookup |  | `parte.tipo_pessoa` | consulte a busca de entes e autoridades do portal | ainda não |
| `parte.nome_no_processo` | Nome da parte no processo (entre os nomes cadastrados) | choice |  |  | 66 opções, consulte os nomes cadastrados da pessoa no portal | ainda não |
| `parte.sigilosa` | Parte sigilosa | boolean |  |  |  | ainda não |
| `parte.situacao_rua` | Parte em situação de rua (Res. 425) | boolean |  |  |  | ainda não |
| `parte.procuradoria_defensoria` | Procuradoria ou Defensoria | choice |  |  | DEFENSORIA PÚBLICA DA UNIÃO (DPU) | ainda não |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.nome_civil` | Nome civil | text | sim |  |  | parcial: vem do cadastro da Receita pelo CPF; o Jurisync confere, não altera Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.nome_social` | Nome social | text |  |  |  | ainda não |
| `parte.nome_genitora` | Nome da mãe | text |  |  |  | parcial: vem do cadastro da Receita pelo CPF; o Jurisync confere, não altera Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.nome_genitor` | Nome do pai | text |  |  |  | ainda não |
| `parte.sexo` | Sexo | choice |  |  | Masculino; Feminino | ainda não |
| `parte.data_nascimento` | Data de nascimento | date |  |  |  | parcial: vem do cadastro da Receita pelo CPF; o Jurisync confere, não altera Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.data_obito` | Data de óbito | date |  |  |  | ainda não |
| `parte.etnia` | Raça ou etnia | choice |  |  | AMARELA; BRANCA; INDÍGENA; NÃO DECLARADA; PARDA; PRETA; QUILOMBOLA | ainda não |
| `parte.estado_civil` | Estado civil | choice |  |  | Casado; Divorciado; Separado; Solteiro; União Estável; Viúvo | ainda não |
| `parte.escolaridade` | Escolaridade | choice |  |  | Analfabeto; Ensino Básico; Ensino Básico Incompleto; Ensino Médio; Ensino Médio Incompleto; Ensino Superior; Ensino Superior Incompleto | ainda não |
| `parte.profissao` | Profissão | text |  |  |  | ainda não |
| `parte.pais_nascimento` | País de nascimento | choice | sim |  | 250 opções, consulte o seletor correspondente na autuação do PJe | ainda não |
| `parte.uf_nascimento` | Estado de nascimento | choice | sim |  | ACRE; ALAGOAS; AMAPÁ; AMAZONAS; BAHIA; CEARÁ; DISTRITO FEDERAL; ESPÍRITO SANTO; GOIÁS; MARANHÃO; MATO GROSSO; MATO GROSSO DO SUL; MINAS GERAIS; PARANÁ; PARAÍBA; PARÁ; PERNAMBUCO; PIAUÍ; RIO DE JANEIRO; RIO GRANDE DO NORTE; RIO GRANDE DO SUL; RONDÔNIA; RORAIMA; SANTA CATARINA; SERGIPE; SÃO PAULO; TOCANTINS | ainda não |
| `parte.municipio_nascimento` | Município de nascimento | text | sim | `parte.uf_nascimento` |  | ainda não |

## Parte: pessoa jurídica

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.nome_fantasia` | Nome de fantasia | text |  |  |  | ainda não |
| `parte.nome_responsavel` | Nome do responsável | text |  |  |  | ainda não |
| `parte.cpf_responsavel` | CPF do responsável | cpf |  |  |  | ainda não |
| `parte.data_abertura` | Data de abertura | date |  |  |  | ainda não |
| `parte.data_encerramento` | Data de encerramento de atividades | date |  |  |  | ainda não |

## Parte: endereços

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.endereco.cep` | CEP | cep (lista) | sim |  |  | parcial: endereço do autor (CEP e número) Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.uf` | Estado (vem do CEP) | text (lista) |  |  |  | ainda não |
| `parte.endereco.cidade` | Cidade (vem do CEP) | text (lista) |  |  |  | ainda não |
| `parte.endereco.bairro` | Bairro | text (lista) | sim |  |  | parcial: o do CEP, para o autor Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.logradouro` | Logradouro | text (lista) | sim |  |  | parcial: o do CEP, para o autor Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.numero` | Número | text (lista) |  |  |  | parcial: endereço do autor Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `parte.endereco.complemento` | Complemento | text (lista) |  |  |  | ainda não |
| `parte.endereco.correspondencia` | Endereço de correspondência | boolean (lista) |  |  |  | ainda não |

## Parte: meios de contato

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.contato.tipo` | Tipo do meio de contato | choice (lista) | sim |  | Celular; E-mail; Telefone; Whatsapp | ainda não |
| `parte.contato.identificacao` | Identificação (telefone, e-mail...) | text (lista) | sim | `parte.contato.tipo` |  | ainda não |

## Parte: documentos de identificação

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.documento_identificacao.tipo` | Tipo do documento | choice (lista) | sim | `parte.tipo_pessoa` | CARTÃO DE CIDADÃO PORTUGUÊS; INSCRIÇÃO NA ORDEM DOS ADVOGADOS DO BRASIL; PASSAPORTE; RG; TÍTULO ELEITORAL; INSCRIÇÃO EMPRESARIAL | ainda não |
| `parte.documento_identificacao.numero` | Número | text (lista) | sim |  |  | ainda não |
| `parte.documento_identificacao.uf` | Estado emissor | choice (lista) | sim |  | ACRE; ALAGOAS; AMAPÁ; AMAZONAS; BAHIA; CEARÁ; DISTRITO FEDERAL; ESPÍRITO SANTO; GOIÁS; MARANHÃO; MATO GROSSO; MATO GROSSO DO SUL; MINAS GERAIS; PARANÁ; PARAÍBA; PARÁ; PERNAMBUCO; PIAUÍ; RIO DE JANEIRO; RIO GRANDE DO NORTE; RIO GRANDE DO SUL; RONDÔNIA; RORAIMA; SANTA CATARINA; SERGIPE; SÃO PAULO; TOCANTINS | ainda não |
| `parte.documento_identificacao.nome` | Nome registrado no documento | text (lista) | sim |  |  | ainda não |
| `parte.documento_identificacao.principal` | Documento principal? | boolean (lista) |  |  |  | ainda não |
| `parte.documento_identificacao.ativo` | Situação (ativo ou inativo) | choice (lista) |  |  | Ativo; Inativo | ainda não |
| `parte.documento_identificacao.falso` | Documento usado falsamente? | boolean (lista) |  |  |  | ainda não |

## Parte: outros nomes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.outro_nome.nome` | Outro nome | text (lista) | sim |  |  | ainda não |
| `parte.outro_nome.tipo` | Tipo (outro nome ou alcunha) | choice (lista) |  |  | Outros nomes; Alcunha | ainda não |

## Parte: filiação

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.filiacao.nome` | Nome (outra filiação) | text (lista) | sim |  |  | ainda não |
| `parte.filiacao.tipo` | Mãe ou pai | choice (lista) |  |  | Mãe; Pai | ainda não |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representação | choice (lista) |  |  | ADVOGADO; CURADOR; PROCURADOR; REPRESENTANTE; TESTEMUNHA; TUTOR | parcial: Um ADVOGADO do autor por pedido. Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
| `representante.cpf` | CPF do advogado | cpf (lista) |  |  |  | preenche e confere |
| `representante.oab_numero` | Número da OAB | text (lista) |  |  |  | preenche e confere |
| `representante.oab_uf` | UF da OAB | choice (lista) |  |  | AC; AL; AP; AM; BA; CE; DF; ES; GO; MA; MT; MS; MG; PR; PB; PA; PE; PI; RJ; RN; RS; RO; RR; SC; SE; SP; TO | preenche e confere |
| `representante.nome_social` | Nome social do advogado | boolean (lista) |  |  |  | ainda não |
| `representante.aproveitar_de_processo` | Aproveitar advogados de outro processo | lookup |  |  | consulte a busca de processos do portal, por nome da parte ou número | ainda não |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file (lista) | sim |  |  | preenche e confere |
| `documento.tipo` | Tipo de documento | choice (lista) | sim |  | 146 opções, consulte `pje_list_filing_options` com `runId` ou `generic options` com `--run DIR` (tipos da petição principal) | preenche e confere |
| `documento.descricao` | Descrição | text (lista) |  |  |  | preenche e confere: no TRF5 e no TRF1, use o nome do arquivo sem `.pdf` na descrição de cada anexo. O PJe guarda assim. |
| `documento.numero` | Número (opcional) | text (lista) |  |  |  | preenche e confere |
| `documento.sigiloso` | Documento sigiloso | boolean (lista) |  |  |  | ainda não |
| `documento.formato_principal` | Petição como arquivo PDF ou pelo editor | choice |  |  | Arquivo PDF; Editor de texto | parcial: arquivo PDF Fora dessa cobertura, o Jurisync ainda não preenche e o pedido é recusado com o motivo. |
