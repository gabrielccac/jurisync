# Protocolo inicial: trt5-1g

Guia gerado do catálogo do portal; não edite à mão. Cada campo abaixo foi visto na tela de autuação do
próprio portal (API do TRT5 1º grau e módulo de autuação do pjekz (10/12/2026), com releituras de rascunho de teste). A padronização do escritório (advogados, marcações usuais) fica na skill
do escritório; o pedido usa os ids desta tabela.

Família: `pje-jt-kz`. Campos: 96 (12 preenche e confere, 16 parcial, 68 ainda não).

Um pedido com campo marcado como "ainda não" (ou fora do que um campo parcial cobre) é recusado antes de
qualquer login, com o motivo: nada é descartado em silêncio. O rascunho nunca é protocolado; o advogado
revisa e protocola.

Execute `python -m jurisync.connectors.pje.kz_filing` com os comandos abaixo.
Use `validate --request PEDIDO` para validar sem sessão,
`create-fill --request PEDIDO --run DIR` para preparar e
`verify --request PEDIDO --run DIR` para reler o rascunho.

A classe define os papéis dos polos. Use `options` para consultar os papéis e copiar os rótulos.
Os tipos de anexo vêm da minuta de um rascunho já existente. A consulta apenas lê esse rascunho.
Informe o valor da causa como texto em reais, maior que zero.
Os totais de classes e assuntos referem-se ao recorte Salvador e Rito Ordinário, respectivamente.
A conferência de classe, assunto, papel e cadastros usa a API do PJe antes da criação do rascunho.

## Formato do pedido

O pedido é um JSON com `portal`, `processo` (objeto), `partes` (lista) e `documentos` (lista). Cada chave usa
o id da tabela sem o prefixo:

- `processo.k` é a chave `k` de `processo`;
- Em `processo.assuntos`, use `kz_filing options --portal trt5-1g --jurisdicao J --classe C --assunto BUSCA` para obter `codigo` e `nome`
  da linha selecionável. Copie o texto consultado em `busca`. Nunca presuma o código CNJ.
- `parte.k` é a chave `k` de uma parte; `parte.endereco.k` fica em `endereco` (objeto) e `representante.k`
  em cada item de `representantes` (lista) da parte;
- `documento.k` é a chave `k` de cada item de `documentos`.

Chaves estruturais, sem id próprio na tabela:

- `polo` de cada parte (`parte.polo`); o `papel` da parte é o campo do seu polo (`ativo`: `parte.papel_polo_ativo`, `passivo`: `parte.papel_polo_passivo`, `outros`: `parte.papel_outros`).
- Informe em `nome` a grafia do cadastro do portal. O Jurisync confere o nome do autor e do representante.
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

Exemplo com dados fictícios (só campos que o Jurisync preenche; os parciais têm o limite dito na tabela):

```json
{
  "portal": "trt5-1g",
  "processo": {
    "jurisdicao": "Salvador",
    "classe": "Ação Trabalhista - Rito Ordinário",
    "assuntos": [
      {
        "codigo": "00000",
        "busca": "texto da busca",
        "nome": "NOME QUE O PORTAL MOSTRA"
      }
    ],
    "valor_causa": "1.000,00",
    "justica_gratuita": true,
    "tutela_liminar": false,
    "segredo_justica": false,
    "juizo_100_digital": false
  },
  "partes": [
    {
      "polo": "ativo",
      "papel": "RECLAMANTE",
      "tipo_pessoa": "Física",
      "cpf": "123.456.789-09",
      "nome": "PESSOA FICTÍCIA"
    },
    {
      "polo": "passivo",
      "papel": "RECLAMADO",
      "tipo_pessoa": "Jurídica",
      "cnpj": "11.222.333/0001-00",
      "nome": "EMPRESA FICTÍCIA LTDA"
    }
  ],
  "documentos": [
    {
      "arquivo": "peticao.pdf",
      "principal": true,
      "tipo": "Petição Inicial"
    }
  ]
}
```

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Jurisdição | choice | sim |  | 31 opções, consulte `kz_filing options --portal trt5-1g` | preenche e confere |
| `processo.classe` | Classe judicial | choice | sim | `processo.jurisdicao` | 39 opções, consulte `kz_filing options --portal trt5-1g --jurisdicao J` | parcial: classes que dispensam processo de referência obrigatório |
| `processo.processo_referencia` | Número do processo de referência | text |  | `processo.classe` |  | ainda não: o portal exige para determinadas classes |
| `processo.assuntos` | Assuntos | lookup (lista) | sim | `processo.jurisdicao`, `processo.classe` | 848 opções, consulte `kz_filing options --portal trt5-1g --jurisdicao J --classe C --assunto BUSCA` | preenche e confere: o primeiro assunto da lista é o principal |
| `processo.competencia` | Competência | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `processo.distribuir_plantao` | Distribuir no plantão | boolean |  |  |  | ainda não |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere |
| `processo.segredo_justica` | Segredo de justiça | boolean |  |  |  | preenche e confere |
| `processo.juizo_100_digital` | Juízo 100% Digital | boolean |  |  |  | preenche e confere |
| `processo.perspectiva_de_genero` | Perspectiva de gênero | boolean |  |  |  | ainda não: a tela exibe em processo distribuído ou aguardando distribuição |
| `processo.valor_causa` | Valor da causa | money |  |  |  | preenche e confere |
| `processo.prioridades` | Prioridades processuais | multi_choice (lista) |  |  | Acidente de Trabalho; Aprendizado; Assédio Moral ou Sexual; Discriminação; Falência ou Recuperação Judicial; Gestante; Idoso; Idoso acima de 80 Anos; Lactante; Pagamento de Salário; Pessoa com Deficiência; Pessoa com Doença Grave; Pessoa com transtorno do espectro autista (TEA); Pessoa em Situação de Rua; Puérpera; Trabalho Escravo; Trabalho Infantil; Violência no Trabalho | parcial: prioridades do autor pessoa física, exceto a que exige cadastro de deficiência |
| `processo.prioridade_parte` | Pessoa beneficiária da prioridade | lookup |  |  |  | ainda não |
| `processo.prioridade_deficiencias` | Deficiências para a prioridade | multi_choice |  |  | consulte formulário do PJe-JT | ainda não |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo | choice | sim |  | ativo; passivo; outros | parcial: uma parte no polo ativo e uma no passivo |
| `parte.papel_polo_ativo` | Papel do polo ativo | choice |  | `processo.classe`, `parte.polo` | AUTOR; CONSIGNANTE; EMBARGANTE; EXEQUENTE; IMPETRANTE; OPOENTE; PACIENTE; RECLAMANTE; REQUERENTE; REQUERENTES | preenche e confere |
| `parte.papel_polo_passivo` | Papel do polo passivo | choice |  | `processo.classe`, `parte.polo` | COATOR; CONSIGNATÁRIO; EMBARGADO; EXECUTADO; IMPETRADO; INTERESSADO; OPOSTO; RECLAMADO; REQUERENTES; REQUERIDO; RÉU | preenche e confere |
| `parte.papel_outros` | Papel de terceiro | choice |  | `parte.polo` | consulte formulário do PJe-JT | ainda não |
| `parte.tipo_pessoa` | Tipo de pessoa | choice | sim |  | Física; Jurídica | parcial: Física no polo ativo e Jurídica no passivo |
| `parte.nome` | Nome do cadastro | text | sim |  |  | preenche e confere |
| `parte.autoridade` | Autoridade | lookup |  |  |  | ainda não |
| `parte.autoridade_judicial` | Autoridade judicial | lookup |  |  |  | ainda não |
| `parte.tipo_entidade` | Tipo de entidade | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.esfera_governamental` | Esfera governamental | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.orgao_vinculacao` | Órgão de vinculação | lookup |  |  |  | ainda não |
| `parte.motivo_alteracao_cadastral` | Motivo da alteração cadastral | long_text |  |  |  | ainda não |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cpf` | CPF | cpf |  | `parte.tipo_pessoa` |  | parcial: somente do reclamante (pessoa física já cadastrada) |
| `parte.brasileiro` | Nacionalidade brasileira | boolean |  |  |  | ainda não |
| `parte.sem_cpf` | Não possui CPF | boolean |  |  |  | ainda não |
| `parte.situacao_cpf` | Situação do CPF na Receita Federal | text |  |  |  | ainda não |
| `parte.nome_no_processo` | Nome ou alcunha | text |  |  |  | ainda não |
| `parte.nome_social` | Nome social | text |  |  |  | ainda não |
| `parte.nome_genitor` | Nome do pai | text |  |  |  | ainda não |
| `parte.nome_genitora` | Nome da mãe | text |  |  |  | ainda não |
| `parte.data_nascimento` | Data de nascimento | date |  |  |  | ainda não |
| `parte.data_obito` | Data de óbito | date |  |  |  | ainda não |
| `parte.escolaridade` | Escolaridade | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.estado_civil` | Estado civil | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.sexo` | Sexo | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.etnia` | Raça ou etnia | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.etnia_indigena` | Povo, comunidade ou etnia | lookup |  |  |  | ainda não |
| `parte.profissao` | Profissão | text |  |  |  | ainda não |
| `parte.nacionalidade` | Nacionalidade | choice |  |  | 246 opções, consulte formulário do PJe-JT | ainda não |
| `parte.municipio_nascimento` | Naturalidade | lookup |  |  |  | ainda não |
| `parte.passaporte` | Passaporte | text |  |  |  | ainda não |
| `parte.pais_passaporte` | País emissor do passaporte | choice |  |  | 246 opções, consulte formulário do PJe-JT | ainda não |

## Parte: pessoa jurídica

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cnpj` | CNPJ | cnpj |  | `parte.tipo_pessoa` |  | parcial: somente do reclamado (pessoa jurídica já cadastrada) |
| `parte.sem_cnpj` | Não possui CNPJ | boolean |  |  |  | ainda não |
| `parte.nome_fantasia` | Nome fantasia | text |  |  |  | ainda não |
| `parte.nome_responsavel` | Nome do responsável | text |  |  |  | ainda não |
| `parte.cpf_responsavel` | CPF do responsável | cpf |  |  |  | ainda não |
| `parte.data_abertura` | Data de abertura | date |  |  |  | ainda não |
| `parte.data_encerramento` | Data de encerramento de atividade | date |  |  |  | ainda não |
| `parte.situacao_cadastral` | Situação cadastral | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.atividade_economica` | Atividade econômica | lookup |  |  |  | ainda não |
| `parte.ramo_atividade` | Ramo de atividade | lookup |  |  | 2366 opções | ainda não |

## Parte: endereços

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.endereco.pais` | País | choice |  |  | 246 opções, consulte formulário do PJe-JT | ainda não |
| `parte.endereco.cep` | CEP | cep |  |  |  | parcial: do autor, seleciona endereço já cadastrado pelo CEP, número e complemento |
| `parte.endereco.uf` | Estado | choice |  |  | 28 opções, consulte formulário do PJe-JT | ainda não |
| `parte.endereco.cidade` | Município | lookup |  |  |  | ainda não |
| `parte.endereco.bairro` | Bairro | text |  |  |  | ainda não |
| `parte.endereco.logradouro` | Logradouro | text |  |  |  | ainda não |
| `parte.endereco.numero` | Número | text |  |  |  | parcial: do autor, selecione um endereço cadastrado informando o número |
| `parte.endereco.complemento` | Complemento | text |  |  |  | parcial: do autor, informe para distinguir registros com mesmo CEP e número |
| `parte.endereco.correspondencia` | Endereço para correspondência | boolean |  |  |  | ainda não |
| `parte.endereco.desconhecido` | Endereço desconhecido | boolean |  |  |  | ainda não |

## Parte: meios de contato

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.contato.email` | E-mail | text |  |  |  | ainda não |
| `parte.contato.ddd_celular` | DDD do celular | text |  |  |  | ainda não |
| `parte.contato.celular` | Celular | text |  |  |  | ainda não |
| `parte.contato.celular_mensagens` | Usar celular para mensagens | boolean |  |  |  | ainda não |
| `parte.contato.ddd_residencial` | DDD residencial | text |  |  |  | ainda não |
| `parte.contato.telefone_residencial` | Telefone residencial | text |  |  |  | ainda não |
| `parte.contato.ddd_comercial` | DDD comercial | text |  |  |  | ainda não |
| `parte.contato.telefone_comercial` | Telefone comercial | text |  |  |  | ainda não |

## Parte: documentos de identificação

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.documento_identificacao.outro` | Possui outro documento de identificação | boolean |  |  |  | ainda não |
| `parte.documento_identificacao.tipo` | Tipo de documento de identificação | choice |  |  | consulte formulário do PJe-JT | ainda não |
| `parte.documento_identificacao.numero` | Número do documento de identificação | text |  |  |  | ainda não |
| `parte.documento_identificacao.nome` | Nome no documento | text |  |  |  | ainda não |
| `parte.documento_identificacao.orgao_expedidor` | Órgão expedidor | text |  |  |  | ainda não |
| `parte.documento_identificacao.uf` | UF expedidora | choice |  |  | 28 opções, consulte formulário do PJe-JT | ainda não |
| `parte.documento_identificacao.data_expedicao` | Data de expedição | date |  |  |  | ainda não |
| `parte.documento_identificacao.falso` | Documento utilizado falsamente | boolean |  |  |  | ainda não |

## Parte: outros nomes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.outro_nome.nome` | Outro nome | text |  |  |  | ainda não |
| `parte.registro_complementar` | Registro complementar | text |  |  |  | ainda não |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representante | choice |  |  | consulte formulário do PJe-JT | parcial: um ADVOGADO do autor, titular da sessão |
| `representante.cpf` | CPF do advogado | cpf |  |  |  | parcial: do ADVOGADO titular da sessão |
| `representante.nome` | Nome do advogado no cadastro | text |  |  |  | parcial: do ADVOGADO titular da sessão |
| `representante.oab_numero` | Número da OAB | text |  |  |  | parcial: do ADVOGADO titular da sessão |
| `representante.oab_uf` | UF da OAB | choice |  |  | consulte formulário do PJe-JT | parcial: do ADVOGADO titular da sessão |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file | sim |  |  | parcial: PDF, conferido no portal pelo tamanho, título e tipo |
| `documento.tipo` | Tipo de documento | choice |  |  | 95 opções, consulte `kz_filing options --portal trt5-1g --draft-id ID` (rascunho existente) | preenche e confere: Petição Inicial para o principal; para anexos, copie o rótulo dos tipos da minuta |
| `documento.descricao` | Título do documento | text |  |  |  | preenche e confere |
| `documento.formato_principal` | Formato da petição inicial | choice | sim |  | Arquivo PDF; Editor HTML | parcial: Arquivo PDF apenas |
| `documento.texto_editor` | Texto da petição no editor | long_text |  | `documento.formato_principal` |  | ainda não |
| `documento.sigiloso` | Documento sigiloso | boolean |  |  |  | ainda não |
