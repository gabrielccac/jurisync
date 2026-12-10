# Catálogo de protocolo inicial do tjba-1g

Leitura da tela Cadastro de processo e das seis abas de um rascunho existente em 2026-12-10. Foram capturadas classes em 229 das 5.088 combinações, com todas as matérias de Salvador e todas as jurisdições de Direito do Consumidor.
O preparo de rascunhos exige validação de gravação e releitura neste portal.

Família `pje-jsf`. 47 campos (47 com preenchimento bloqueado).

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.materia` | Matéria (área do direito) | choice |  |  | DIREITO ADMINISTRATIVO E OUTRAS MATÉRIAS DE DIREITO PÚBLICO; DIREITO AMBIENTAL; DIREITO ASSISTENCIAL; DIREITO CIVIL > COISAS; DIREITO CIVIL > EMPRESAS; DIREITO CIVIL > FAMÍLIA; DIREITO CIVIL > FATOS JURÍDICOS; DIREITO CIVIL > OBRIGAÇÕES; DIREITO CIVIL > PESSOAS JURÍDICAS; DIREITO CIVIL > PESSOAS NATURAIS; DIREITO CIVIL > RESPONSABILIDADE CIVIL; DIREITO CIVIL > SUCESSÕES; DIREITO DA CRIANÇA E DO ADOLESCENTE; DIREITO DA SAÚDE; DIREITO DO CONSUMIDOR; DIREITO DO TRABALHO; DIREITO PENAL; DIREITO PENAL MILITAR; DIREITO PREVIDENCIÁRIO; DIREITO PROCESSUAL CIVIL E DO TRABALHO; DIREITO PROCESSUAL PENAL; DIREITO PROCESSUAL PENAL MILITAR; DIREITO TRIBUTÁRIO; DIREITO À EDUCAÇÃO; QUESTÕES DE ALTA COMPLEXIDADE, GRANDE IMPACTO E REPERCUSSÃO; REGISTROS PÚBLICOS | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.jurisdicao` | Jurisdição | choice |  | `processo.materia` | até 204 opções, consulte o seletor ou a busca correspondente na autuação do PJe | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.classe` | Classe judicial | choice |  | `processo.materia`, `processo.jurisdicao` | até 169 opções, consulte o seletor ou a busca correspondente na autuação do PJe | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.assuntos` | Assuntos (o primeiro é o principal) | lookup (lista) | sim | `processo.classe` | consulte o seletor ou a busca correspondente na autuação do PJe | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.valor_causa` | Valor da causa (R$) | money | sim |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.segredo_justica` | Segredo de justiça (gravado à parte) | boolean |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.prioridades` | Prioridades de tramitação | multi_choice (lista) |  |  | Criança e Adolescente; Doença Terminal; Doença grave; Idoso acima de 80 anos; Idoso(a); Pessoa com Deficiência (PCD); Pessoa com Transtorno do Espectro Autista (TEA); Pessoa em situação de rua; Portador de Doença Grave; Réu Preso; Violência doméstica e familiar, consulte o seletor ou a busca correspondente na autuação do PJe | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.juizo_100_digital` | Juízo 100% Digital | boolean |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `processo.conflito_competencia` | Conflito de competência | choice |  |  | Fazenda Pública - Tributos; Cível; Vara Empresarial; Relações de Consumo | bloqueado: O seletor aparece na aba Informações. A gravação e a releitura desse campo ainda precisam ser verificadas. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo da parte | choice | sim |  | ativo; passivo; outros | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.papel_polo_ativo` | Tipo da parte no polo ativo | choice |  | `processo.classe`, `parte.polo` | INTERESSADO; MENOR; CUSTOS LEGIS; AUTOR; INVENTARIANTE; FALECIDO; REPRESENTANTE; REQUERENTE | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.papel_polo_passivo` | Tipo da parte no polo passivo | choice |  | `processo.classe`, `parte.polo` | INTERESSADO; CUSTOS LEGIS; REU; FALECIDO; REPRESENTADO; REQUERIDO | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.papel_outros` | Participação (outros participantes) | choice |  | `processo.classe`, `parte.polo` | PERITO DO JUÍZO; INTERESSADO; TESTEMUNHA; MENOR; CUSTOS LEGIS; AUTOR; REU; FALECIDO; REPRESENTANTE; REQUERENTE; REQUERIDO | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice |  | `parte.polo` | Física; Jurídica; Ente ou autoridade | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.cpf` | CPF | cpf | sim | `parte.tipo_pessoa` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.brasileiro` | Brasileiro? (não: estrangeiro, sem CPF) | boolean |  | `parte.tipo_pessoa` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.passaporte` | Número do passaporte | text |  | `parte.brasileiro` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.pais_passaporte` | País do passaporte | choice |  | `parte.brasileiro` | consulte o seletor de países após marcar Brasileiro? como Não | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.nao_individualizada` | Pessoa não individualizada | boolean |  | `parte.tipo_pessoa` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.tem_documento_alternativo` | Pessoa não individualizada tem documento alternativo? | boolean |  | `parte.nao_individualizada` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.alcunha` | Alcunha da pessoa sem documento | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.tipo_documento_alternativo` | Tipo de documento alternativo | choice |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` | consulte o seletor revelado na identificação da pessoa não individualizada | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.numero_documento_alternativo` | Número de documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.nome_documento_alternativo` | Nome no documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.uf_documento_alternativo` | UF do documento alternativo | choice |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` | consulte o seletor revelado na identificação da pessoa não individualizada | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.nascimento_documento_alternativo` | Nascimento no documento alternativo | date |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.expedicao_documento_alternativo` | Expedição do documento alternativo | date |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.orgao_documento_alternativo` | Órgão expedidor do documento alternativo | text |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.documento_alternativo_usado_falsamente` | Documento alternativo usado falsamente? | boolean |  | `parte.nao_individualizada`, `parte.tem_documento_alternativo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.orgao_publico` | Órgão público? | boolean |  | `parte.tipo_pessoa` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.orgao_publico_nome` | Órgão público (busca pelo nome) | lookup |  | `parte.orgao_publico` | consulte a busca de órgãos públicos do portal | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.cnpj` | CNPJ (pessoa jurídica que não é órgão público) | cnpj | sim | `parte.orgao_publico` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.autoridade` | Ente ou autoridade (busca) | lookup |  | `parte.tipo_pessoa` | consulte a busca de entes e autoridades do portal | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.sigilosa` | Parte sigilosa | boolean |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `parte.situacao_rua` | Parte em situação de rua (Res. 425) | boolean |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representação | choice (lista) |  |  | 3 opções | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `representante.nome_social` | Nome social do advogado | boolean (lista) |  | `representante.tipo` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `representante.aproveitar_de_processo` | Aproveitar advogados de outro processo | lookup |  |  | consulte o número CNJ do processo de origem | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file (lista) |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `documento.tipo` | Tipo de documento | choice (lista) |  |  | 55 opções, consulte o seletor ou a busca correspondente na autuação do PJe | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `documento.descricao` | Descrição | text (lista) |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `documento.numero` | Número (opcional) | text (lista) |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `documento.sigiloso` | Documento sigiloso | boolean (lista) |  |  |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `documento.formato_principal` | Petição como arquivo PDF ou pelo editor | choice |  |  | Arquivo PDF; Editor de texto | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
| `documento.texto_editor` | Texto da petição no editor | long_text |  | `documento.formato_principal` |  | bloqueado: Gravação e releitura em rascunho de teste deste portal ainda sem evidência. |
