# Protocolo inicial: tst

## Como montar o pedido

1. Consulte ao vivo cada campo de lista longa do pedido e copie o rótulo completo da opção aplicável.
   Use a fonte indicada na coluna Opções de cada campo.

Execute `python -m jurisync.connectors.pje.kz_filing` com os comandos abaixo.
Use `validate --request PEDIDO` para validar sem sessão,
`create-fill --request PEDIDO --run DIR` para preparar e
`verify --request PEDIDO --run DIR` para reler o rascunho.

A classe define os papéis dos polos. Use `options` para consultar os papéis e copiar os rótulos.
O domínio geral de documentos retornou 676 tipos.
A minuta do rascunho de teste retornou 92 tipos de anexo. Use `options --run DIR` e copie o rótulo de `tiposAnexo` da minuta do seu rascunho.
Informe o valor da causa como texto em reais, maior que zero.
O domínio de Mandado de Segurança Cível no TST retornou 1025 assuntos selecionáveis.
Escrita de rascunho validada em Mandado de Segurança Cível na jurisdição do TST. A releitura confirmou o titular, a autoridade e dois PDFs de teste. O rascunho foi excluído, com ausência confirmada em Não Protocolados.
A referência facultativa ficou vazia no ensaio. O preenchimento e a conferência da referência têm cobertura no teste offline da classe.
A conferência de classe, assunto, papel e cadastros usa a API do PJe antes da criação do rascunho.
Informe os advogados por CPF, nome, número e UF da OAB. Sem lista, o polo ativo usa o advogado da sessão.
Use objetos `contato`, `documento_identificacao` e `outro_nome` dentro da parte.
Para domínios de município, informe `--uf`; use `--search` para pesquisar pelo rótulo.
Para Editor HTML, informe `texto_editor` na petição principal no lugar de `arquivo`.
As linhas de texto viram parágrafos no editor.
Alterações de pessoa, contato, endereço, identificação e outros nomes afetam o cadastro global.
Envie apenas os valores a gravar ou conferir. O motor compara os existentes e dispensa gravações iguais.
2. Para cada assunto, consulte a busca de assuntos do portal. Copie `codigo` e `nome` da linha selecionável
   e registre em `busca` o texto consultado. Nunca presuma o código.
3. Monte o JSON conforme o formato abaixo, com todos os campos que o caso pede.
4. Valide o pedido offline. Corrija os problemas, confira os avisos e repita até obter `ok: true`.

## Campos do portal

O catálogo gera este guia com os campos observados na tela de autuação do portal.
O catálogo usa esta fonte do portal (API do TST e módulo de autuação do pjekz consultados em 10/12/2026, com releitura independente de rascunho de teste). A skill do escritório orienta sobre advogados e marcações usuais.
Use os ids das tabelas para montar o pedido.

Família: `pje-jt-kz`. Campos: 105 (88 preenche e confere, 7 do portal, somente leitura, 10 bloqueado).

Campos "do portal" podem ser conferidos na tela. O pedido recusa esses campos e os bloqueados
antes do login, com o motivo. A execução prepara um rascunho para revisão do advogado.

## Formato do pedido

O pedido é um JSON com `portal`, `processo` (objeto), `partes` (lista) e `documentos` (lista). Cada chave usa
o id da tabela sem o prefixo:

- `processo.k` é a chave `k` de `processo`;
- Em `processo.assuntos`, use `kz_filing options --portal tst --jurisdicao J --classe C --assunto BUSCA` para obter `codigo` e `nome`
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

Exemplo de estrutura com dados fictícios. Substitua os marcadores pelas opções confirmadas no portal.

```json
{
  "portal": "tst",
  "processo": {
    "jurisdicao": "Tribunal Superior do Trabalho",
    "classe": "Mandado de Segurança Cível",
    "tipo_ato": "Judicial",
    "assuntos": [
      {
        "codigo": "00000",
        "busca": "texto da busca",
        "nome": "NOME QUE O PORTAL MOSTRA"
      }
    ],
    "valor_causa": "1.000,00",
    "processo_referencia": "0000000-00.2026.5.00.0000",
    "estado": "BA",
    "municipio": "Município Fictício",
    "atividade_economica": "ATIVIDADE QUE O PORTAL MOSTRA"
  },
  "partes": [
    {
      "polo": "ativo",
      "papel": "IMPETRANTE",
      "tipo_pessoa": "Física",
      "cpf": "123.456.789-09",
      "nome": "PESSOA FICTÍCIA"
    },
    {
      "polo": "passivo",
      "papel": "IMPETRADO",
      "tipo_pessoa": "Jurídica",
      "autoridade": "AUTORIDADE FICTÍCIA",
      "nome": "AUTORIDADE FICTÍCIA"
    }
  ],
  "documentos": [
    {
      "arquivo": "peticao.pdf",
      "principal": true,
      "tipo": "Petição Inicial"
    },
    {
      "arquivo": "anexo.pdf",
      "tipo": "Documento Diverso",
      "descricao": "Anexo fictício"
    }
  ]
}
```

## Observações da autuação

- A API oferece 21 classes iniciais na jurisdição Tribunal Superior do Trabalho e 18 no Conselho Superior da Justiça do Trabalho.
- No TST, Mandado de Segurança Cível, Mandado de Segurança Coletivo e Ação Rescisória oferecem referência facultativa (`FC`). Petição Cível deixa o campo indisponível (`NE`) e Suspensão de Segurança Cível exige a referência (`OB`).
- Correição Parcial ou Reclamação Correicional aparece no CSJT, com referência facultativa. Escolha a jurisdição antes de consultar as classes e os papéis dos polos.
- O seletor de autoridade aparece quando a classe o permite. Em Mandado de Segurança, o tipo de ato Judicial é o padrão, e o seletor lista autoridades judiciais. Informe o nome exato ou o ID fornecido pelo seletor.
- O portal atribui o órgão julgador na distribuição. A referência é um campo da classe, e a inclusão de processos associados tem permissão própria.
- Conselho Superior da Justiça do Trabalho oferece Auditoria (A), Avaliação de Obras (AvOb), Consulta Administrativa (ConsAdm), Correição Extraordinária (CorExt), Correição Ordinária (CorOrd), Correição Parcial ou Reclamação Correicional (CorPar), Mandado de Segurança Cível (MSCiv), Pedido de Esclarecimento (PE), Pedido de Providências (PP), Petição Cível (PetCiv), Procedimento de Controle Administrativo (PCA), Proposta de Anteprojeto de Lei (AL), Reclamação (Rcl), Reclamação Disciplinar (RD), Reclamação para Garantia das Decisões (RGD), Representação por Excesso de Prazo (REP), Revisão Disciplinar (RevDis), Tutela Cautelar Antecedente (TutCautAnt).
- Tribunal Superior do Trabalho oferece Ação Anulatória de Cláusulas Convencionais (AACC), Ação Rescisória (AR), Dissídio Coletivo (DC), Dissídio Coletivo de Greve (DCG), Efeito Suspensivo (ES), Embargos de Terceiro Cível (ETCiv), Habeas Corpus Cível (HCCiv), Incidente de Superação e Revisão de Precedente em Incidente de Resolução de Demandas Repetitivas (ISRPIRDR), Incidente de Superação e Revisão de Precedentes em Incidente de Assunção de Competência (ISRPIAC), Incidente de Superação e Revisão de Precedentes em Recurso de Revista e Embargos Repetitivos (ISRPIRR), Mandado de Segurança Coletivo (MSCol), Mandado de Segurança Cível (MSCiv), Petição Cível (PetCiv), Protesto (Protes), Reclamação (Rcl), Reclamação Pré-processual (RPP), Recurso Ordinário em Mandado de Segurança (ROMS), Suspensão de Liminar e de Sentença (SLS), Suspensão de Segurança Cível (SSCiv), Tutela Antecipada Antecedente (TutAntAnt), Tutela Cautelar Antecedente (TutCautAnt).

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Jurisdição | choice | sim |  | Conselho Superior da Justiça do Trabalho; Tribunal Superior do Trabalho, consulte `kz_filing options --portal tst` | preenche e confere: GET /dominio/jurisdicoes e POST de autuação. Confira jurisdicao.id na releitura do processo. |
| `processo.classe` | Classe judicial | choice | sim | `processo.jurisdicao` | até 21 opções, consulte `kz_filing options --portal tst --jurisdicao J` | preenche e confere: GET de classes por jurisdição e POST de autuação. Confira classeJudicial.id na releitura. |
| `processo.tipo_ato` | Tipo de ato do mandado de segurança | choice |  | `processo.classe` | Judicial; Administrativo | preenche e confere: `POST /processos/dadosiniciaisautuacao/`, releitura em `GET /processos/id/{draft}`, caminho `mandadoSeguranca.tipoAto`. O bundle exibe esse controle fora do 1º grau. `GET /dominio/classesjudiciais/mandadoseguranca` verifica se a classe o aceita. |
| `processo.processo_referencia` | Número do processo de referência | text |  | `processo.classe` |  | preenche e confere: `POST /processos/dadosiniciaisautuacao/`, releitura em `GET /processos/id/{draft}`, caminho `numeroProcessoReferencia`. O bundle renderiza o campo para classes `OB` e `FC`. O portal devolve o número no objeto do rascunho. |
| `processo.assuntos` | Assuntos | lookup (lista) | sim | `processo.jurisdicao`, `processo.classe` | até 1218 opções, consulte `kz_filing options --portal tst --jurisdicao J --classe C --assunto BUSCA` | preenche e confere: POST e GET de assuntos do rascunho. O primeiro assunto da lista é o principal. |
| `processo.processos_associados` | Processos associados | text |  |  |  | bloqueado: A aba de autuação lista `GET /processos/id/{draft}/associados`. No módulo de distribuição, `perfilPodeIncluirProcessosAssociados` reserva a inclusão aos perfis do tribunal. |
| `processo.orgao_julgador` | Órgão julgador | text |  |  |  | do portal, somente leitura: O portal determina o órgão na distribuição. O módulo de autuação exibe o órgão prevento em Processos Não Distribuídos e não oferece seleção de órgão julgador nos dados iniciais. |
| `processo.competencia` | Competência | choice |  |  | consulte formulário do PJe-JT | bloqueado: O seletor de competência no módulo de autuação envia a escolha no protocolo. O bundle não persiste a escolha no rascunho. |
| `processo.distribuir_plantao` | Distribuir no plantão | boolean |  |  |  | bloqueado: O diálogo de plantão devolve o valor à chamada salvarAlteracoesEProtocolarProcesso. |
| `processo.justica_gratuita` | Justiça gratuita | boolean |  |  |  | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `justicaGratuita`. |
| `processo.tutela_liminar` | Pedido de tutela ou liminar | boolean |  |  |  | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `tutelaOuLiminar`. |
| `processo.segredo_justica` | Segredo de justiça | boolean |  |  |  | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `segredoDeJustica`. |
| `processo.juizo_100_digital` | Juízo 100% Digital | boolean |  |  |  | preenche e confere: `POST /processos/dadosiniciaisautuacao/`, releitura em `GET /processos/id/{draft}`, caminho `juizoDigital`. Confira o e-mail e o celular com DDD dos advogados do polo ativo e o endereço do responsável no PJe. No 2º grau, o bundle exibe o seletor em Características, e a API devolve `juizoDigital` na releitura. |
| `processo.perspectiva_de_genero` | Perspectiva de gênero | boolean |  |  |  | bloqueado: O componente condiciona o seletor ao estado distribuído ou aguardando distribuição. |
| `processo.valor_causa` | Valor da causa | money |  |  |  | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `valorDaCausa`. Máximo de R$ 9.999.999.999,99. Confira os limites da classe e a exceção para ente público no rito ordinário. |
| `processo.estado` | Estado | choice | sim |  | consulte `kz_filing options --portal tst --field processo.estado` (`GET /estados`) | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `processoJT.municipio.idEstado`. Aba Informações da Justiça do Trabalho. O PJe não protocola com este campo vazio. Se o caso não trouxer o dado, pergunte ao advogado. Gravado junto com o município. |
| `processo.municipio` | Município | lookup | sim | `processo.estado` | consulte `kz_filing options --portal tst --field processo.municipio` (`GET /estados/{processoJT.municipio.idEstado}/municipios`) | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `processoJT.municipio`. Aba Informações da Justiça do Trabalho. O PJe não protocola com este campo vazio. Se o caso não trouxer o dado, pergunte ao advogado. A tela não diz qual local usar. Confirme com o advogado. |
| `processo.atividade_economica` | Atividade econômica | lookup | sim |  | consulte `kz_filing options --portal tst --field processo.atividade_economica` (`GET /dominio/atividadeseconomicas`) | preenche e confere: `PUT /processos/{draft}`, releitura em `GET /processos/id/{draft}`, caminho `processoJT.atividade`. Aba Informações da Justiça do Trabalho. O PJe não protocola com este campo vazio. Se o caso não trouxer o dado, pergunte ao advogado. É a atividade da empresa ré, em lista própria do PJe. O CNAE do cadastro serve só de referência. |
| `processo.prioridades` | Prioridades processuais | multi_choice (lista) |  |  | Acidente de Trabalho; Aprendizado; Assédio Moral ou Sexual; Discriminação; Estatuto da Criança e do Adolescente; Falência ou Recuperação Judicial; Gestante; Idoso; Idoso acima de 80 Anos; Lactante; Lei 12.016/2009; Lei 13.015/2014; Pagamento de Salário; Pessoa com Deficiência; Pessoa com Doença Grave; Pessoa com transtorno do espectro autista (TEA); Pessoa em Situação de Rua; Puérpera; Trabalho Escravo; Trabalho Infantil; Violência no Trabalho, consulte `kz_filing options --portal tst` | preenche e confere: POST e GET de prioridades do rascunho. O padrão é a parte ativa. |
| `processo.prioridade_parte` | Pessoa beneficiária da prioridade | lookup |  | `processo.prioridades` |  | preenche e confere: `POST /processos/id/{draft}/prioridades/`, releitura em `GET /processos/id/{draft}/prioridades`, caminho `idPessoa`. Informe o nome da parte beneficiária ou use ativo/passivo para a primeira parte do polo. |
| `processo.prioridade_deficiencias` | Deficiências para a prioridade | multi_choice |  | `processo.prioridades` | F; V; O; L; I; A; B; C; D | preenche e confere: Códigos do enum do bundle, gravados e relidos em /pessoas/fisicas/{person}/deficiencias/codigos. |
| `processo.cadastrar_autor` | Cadastrar autor ausente | boolean |  |  |  | preenche e confere: Autoriza cadastrar o autor por CPF quando não consta no PJe-JT. O cadastro é relido antes do vínculo. |

## Partes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.polo` | Polo | choice | sim |  | ativo; passivo; outros | preenche e confere: POST e GET de partes do rascunho. Informe ao menos uma parte ativa e uma passiva. |
| `parte.papel_polo_ativo` | Papel do polo ativo | choice |  | `processo.classe`, `parte.polo` | AUTOR; CONSULENTE; CORRIGENTE; EMBARGANTE; IMPETRANTE; RECLAMANTE; RECORRENTE; REPRESENTANTE; REQUERENTE; SUSCITANTE, consulte `kz_filing options --portal tst --jurisdicao J --classe C` | preenche e confere: Tipo da classe por GET tipospartedospolos e releitura de idTipoParte no polo ativo. |
| `parte.papel_polo_passivo` | Papel do polo passivo | choice |  | `processo.classe`, `parte.polo` | COATOR; CONSULTADO; CORRIGIDO; EMBARGADO; IMPETRADO; RECLAMADO; RECORRIDO; REPRESENTADO; REQUERIDO; RÉU; SUSCITADO, consulte `kz_filing options --portal tst --jurisdicao J --classe C` | preenche e confere: Tipo da classe por GET tipospartedospolos e releitura de idTipoParte no polo passivo. |
| `parte.papel_outros` | Papel de terceiro | choice |  | `parte.polo` | AGRAVADO; AGRAVANTE; AMICUS CURIAE; ARREMATANTE; ASSISTENTE; AUTORIDADE COATORA; CRIANÇA INTERESSADA; CUSTOS LEGIS; DEPOSITÁRIO; EMBARGADO; EMBARGANTE; LEILOEIRO; LITISCONSORTE; PACIENTE; PERITO; RECORRENTE; RECORRIDO; TERCEIRO INTERESSADO; TESTEMUNHA, consulte `kz_filing options --portal tst --jurisdicao J --classe C` | preenche e confere: Domínio GET /dominio/tiposparte?apenasTerceiros=true. Conferido em GET de partes. |
| `parte.tipo_pessoa` | Tipo de pessoa | choice | sim |  | Física; Jurídica | preenche e confere: GET de partes e cadastro. Use CPF para PF e CNPJ para PJ. |
| `parte.nome` | Nome do cadastro | text | sim |  |  | preenche e confere: A seleção confere a grafia no cadastro e na parte retornada por GET de partes. |
| `parte.autoridade` | Autoridade | lookup |  |  |  | preenche e confere: `POST /processos/id/{draft}/partes/`, releitura em `GET /pessoas/autoridades`, caminho `idPessoa`. A seleção por nome usa o filtro `judicial=true` no mandado de segurança judicial. A conferência compara `idPessoa` e o marcador `autoridade` no polo. |
| `parte.autoridade_judicial` | Autoridade judicial | lookup |  |  |  | do portal, somente leitura: O seletor exibe o atributo judicial do cadastro com disabled=true. |
| `parte.tipo_entidade` | Tipo de entidade | choice |  | `parte.esfera_governamental` | O; A | preenche e confere: Filtro tipoEntidade em GET /pessoas/juridicas. Use O (Órgãos), A (Autarquias e Fundações). Confira o ente no polo. |
| `parte.esfera_governamental` | Esfera governamental | choice |  | `parte.tipo_entidade` | F; E; M | preenche e confere: Filtro esfera em GET /pessoas/juridicas. Use F (Federal), E (Estadual), M (Municipal). Confira o ente no polo. |
| `parte.orgao_vinculacao` | Órgão de vinculação | lookup |  |  |  | do portal, somente leitura: No seletor de autoridade, nomeOrgaoVinculacao vem da consulta e é readonly. |
| `parte.motivo_alteracao_cadastral` | Motivo da alteração cadastral | long_text |  | `parte.nome_social`, `parte.contato.email`, `parte.endereco.cep`, `parte.documento_identificacao.tipo`, `parte.outro_nome.nome`, `processo.prioridade_deficiencias` |  | preenche e confere: Obrigatório quando o pedido muda dados de cadastro, após comparar a releitura. Segue no objeto cadastral quando a operação aceita motivo. O relatório guarda somente os ids dos campos alterados. |

## Parte: pessoa física

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cpf` | CPF | cpf |  | `parte.tipo_pessoa` |  | preenche e confere: busca em GET /pessoas/fisicas/cpf/{cpf} e conferência no polo escolhido |
| `parte.brasileiro` | Nacionalidade brasileira | boolean |  |  |  | preenche e confere: CPF no fluxo brasileiro. No passaporte, selecione o país emissor e confira o ID da PF no polo. |
| `parte.sem_cpf` | Não possui CPF | boolean |  |  |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. |
| `parte.situacao_cpf` | Situação do CPF na Receita Federal | text |  |  |  | do portal, somente leitura: Campo readonly no formulário de PF. GET /pessoas/fisicas/cpf/{cpf} traz situacaoCpfReceitaFederal.descricao. |
| `parte.nome_no_processo` | Nome ou alcunha | text |  | `parte.sem_cpf` |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. |
| `parte.nome_social` | Nome social | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `nomeSocial`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.nome_genitor` | Nome do pai | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `nomeGenitor`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.nome_genitora` | Nome da mãe | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `nomeGenitora`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.data_nascimento` | Data de nascimento | date |  |  |  | bloqueado: Na PF já cadastrada, a tela exige perfil de administrador para editar dataNascimento. |
| `parte.data_nascimento_sem_cpf` | Data de nascimento no cadastro sem CPF | date |  | `parte.sem_cpf` |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. |
| `parte.data_obito` | Data de óbito | date |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `dataObito`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.escolaridade` | Escolaridade | choice |  |  | consulte `kz_filing options --portal tst --field parte.escolaridade` (`GET /escolaridades`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `escolaridade`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.estado_civil` | Estado civil | choice |  |  | consulte `kz_filing options --portal tst --field parte.estado_civil` (`GET /estadoscivis`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `estadoCivil`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.sexo` | Sexo | choice |  |  | consulte formulário do PJe-JT | bloqueado: O formulário de dados da pessoa física fixa disabled=true no seletor codigoSexo. |
| `parte.etnia` | Raça ou etnia | choice |  |  | consulte `kz_filing options --portal tst --field parte.etnia` (`GET /etnias`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `etnia`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.etnia_indigena` | Povo, comunidade ou etnia | lookup |  | `parte.etnia` |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `povoComunidadeEtnia`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.profissao` | Profissão | text |  |  | consulte `kz_filing options --portal tst --field parte.profissao` (`GET /profissoes`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `profissao`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.nacionalidade` | Nacionalidade | choice |  |  | 246 opções, consulte `kz_filing options --portal tst --field parte.nacionalidade` (`GET /paises`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `paisNascimento`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.uf_nascimento` | UF de nascimento | choice |  |  | consulte `kz_filing options --portal tst --field parte.uf_nascimento` (`GET /estados`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `ufNascimento`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.municipio_nascimento` | Naturalidade | lookup |  | `parte.uf_nascimento` | consulte `kz_filing options --portal tst --field parte.municipio_nascimento` (`GET /estados/{ufNascimento.id}/municipios`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `naturalidade`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.passaporte` | Passaporte | text |  | `parte.brasileiro` |  | preenche e confere: CPF no fluxo brasileiro. No passaporte, selecione o país emissor e confira o ID da PF no polo. |
| `parte.pais_passaporte` | País emissor do passaporte | choice |  | `parte.passaporte` | até 246 opções, consulte `kz_filing options --portal tst --field parte.pais_passaporte` (`GET /paises`) | preenche e confere: CPF no fluxo brasileiro. No passaporte, selecione o país emissor e confira o ID da PF no polo. |

## Parte: pessoa jurídica

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.cnpj` | CNPJ | cnpj |  | `parte.tipo_pessoa` |  | preenche e confere: busca em GET /pessoas/juridicas e conferência no polo escolhido |
| `parte.sem_cnpj` | Não possui CNPJ | boolean |  |  |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. |
| `parte.nome_fantasia` | Nome fantasia | text |  |  |  | bloqueado: O formulário de PJ usa readonly quando ehAdministrador é falso. |
| `parte.nome_responsavel` | Nome do responsável | text |  |  |  | bloqueado: O formulário de PJ usa readonly quando ehAdministrador é falso. |
| `parte.cpf_responsavel` | CPF do responsável | cpf |  |  |  | bloqueado: O formulário de PJ usa readonly quando ehAdministrador é falso. |
| `parte.data_abertura` | Data de abertura | date |  |  |  | do portal, somente leitura: No cadastro por CNPJ, GET /pessoas/juridicas traz dataAbertura e a tela só habilita a edição para administrador. O cadastro sem CNPJ tem outra regra. |
| `parte.data_abertura_sem_cnpj` | Data de abertura no cadastro sem CNPJ | date |  | `parte.sem_cnpj` |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. |
| `parte.data_encerramento` | Data de encerramento de atividade | date |  |  |  | bloqueado: O formulário de PJ exige ehAdministrador para editar dataFimAtividade. |
| `parte.situacao_cadastral` | Situação cadastral | choice |  |  | consulte formulário do PJe-JT | do portal, somente leitura: GET /pessoas/juridicas traz situacaoCnpjReceitaFederal. O resumo exibe o valor da Receita. |
| `parte.ramo_atividade` | Ramo de atividade | lookup |  |  | 2366 opções | do portal, somente leitura: O cadastro exibe dsRamoAtividade e codigoRamoAtividade obtidos pelo CNPJ. |

## Parte: endereços

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.endereco.pais` | País | choice |  |  | 246 opções, consulte `kz_filing options --portal tst --field parte.endereco.pais` (`GET /paises`) | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `pais`. |
| `parte.endereco.cep` | CEP | cep |  |  |  | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `nroCep`. |
| `parte.endereco.uf` | Estado | choice |  | `parte.endereco.pais` | até 28 opções, consulte `kz_filing options --portal tst --field parte.endereco.uf` (`GET /estados`) | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `estado`. |
| `parte.endereco.cidade` | Município | lookup |  | `parte.endereco.uf` | consulte `kz_filing options --portal tst --field parte.endereco.cidade` (`GET /estados/{estado.id}/municipios`) | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `municipio`. |
| `parte.endereco.bairro` | Bairro | text |  |  |  | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `bairro`. |
| `parte.endereco.logradouro` | Logradouro | text |  |  |  | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `logradouro`. |
| `parte.endereco.numero` | Número | text |  |  |  | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `numero`. |
| `parte.endereco.complemento` | Complemento | text |  |  |  | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `complemento`. |
| `parte.endereco.correspondencia` | Endereço para correspondência | boolean |  |  |  | preenche e confere: `POST /enderecos`, releitura em `GET /pessoas/{person}/enderecos`, caminho `correspondencia`. |
| `parte.endereco.desconhecido` | Endereço desconhecido | boolean |  |  |  | preenche e confere: `POST /processos/id/{draft}/partes/`, releitura em `GET /processos/id/{draft}/partes`, caminho `enderecoDesconhecido`. |

## Parte: meios de contato

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.contato.email` | E-mail | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `email`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.ddd_celular` | DDD do celular | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `dddCelular`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.celular` | Celular | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `numeroCelular`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.celular_mensagens` | Usar celular para mensagens | boolean |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `podeUsarCelularParaMensagem`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.ddd_residencial` | DDD residencial | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `dddResidencial`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.telefone_residencial` | Telefone residencial | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `numeroResidencial`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.ddd_comercial` | DDD comercial | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `dddComercial`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |
| `parte.contato.telefone_comercial` | Telefone comercial | text |  |  |  | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `numeroComercial`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |

## Parte: documentos de identificação

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.documento_identificacao.outro` | Possui outro documento de identificação | boolean |  |  |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. Informe tipo, número, nome e data de expedição. Se o tipo exigir, inclua órgão expedidor e UF. |
| `parte.documento_identificacao.tipo` | Tipo de documento de identificação | choice |  |  | consulte `kz_filing options --portal tst --field parte.documento_identificacao.tipo` (`GET /tiposdocumentosidentificacao`) | preenche e confere: `POST /pessoas/{person}/documentosidentificacao/`, releitura em `GET /pessoas/{person}/documentosidentificacao`, caminho `tipo`. |
| `parte.documento_identificacao.numero` | Número do documento de identificação | text |  |  |  | preenche e confere: `POST /pessoas/{person}/documentosidentificacao/`, releitura em `GET /pessoas/{person}/documentosidentificacao`, caminho `numero`. |
| `parte.documento_identificacao.nome` | Nome no documento | text |  | `parte.documento_identificacao.outro` |  | preenche e confere: Cadastro sem CPF/CNPJ via POST de PF/PJ. Confira a identidade pela releitura do cadastro e do polo. |
| `parte.documento_identificacao.orgao_expedidor` | Órgão expedidor | text |  |  |  | preenche e confere: `POST /pessoas/{person}/documentosidentificacao/`, releitura em `GET /pessoas/{person}/documentosidentificacao`, caminho `orgaoExpedidor`. |
| `parte.documento_identificacao.uf` | UF expedidora | choice |  |  | 28 opções, consulte `kz_filing options --portal tst --field parte.documento_identificacao.uf` (`GET /estados`) | preenche e confere: `POST /pessoas/{person}/documentosidentificacao/`, releitura em `GET /pessoas/{person}/documentosidentificacao`, caminho `ufExpedidor`. |
| `parte.documento_identificacao.data_expedicao` | Data de expedição | date |  |  |  | preenche e confere: `POST /pessoas/{person}/documentosidentificacao/`, releitura em `GET /pessoas/{person}/documentosidentificacao`, caminho `dataDeExpedicao`. |
| `parte.documento_identificacao.falso` | Documento utilizado falsamente | boolean |  |  |  | preenche e confere: `POST /pessoas/{person}/documentosidentificacao/`, releitura em `GET /pessoas/{person}/documentosidentificacao`, caminho `usadoFalsamente`. |

## Parte: outros nomes

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `parte.outro_nome.nome` | Outro nome | text |  |  |  | preenche e confere: `POST /pessoas/{person}/nomesalternativos`, releitura em `GET /pessoas/{person}/nomesalternativos`, caminho `nomeAlternativo`. |
| `parte.registro_complementar` | Registro complementar | text |  |  | consulte `kz_filing options --portal tst --field parte.registro_complementar` (`GET /pessoasfisicasregistroscomplementares`) | preenche e confere: `PUT /pessoas/fisicas/{person}`, releitura em `GET /pessoas/fisicas/{person}`, caminho `registroComplementar`. A edição exige que a pessoa seja titular da sessão, conforme possuiPermissaoDeEdicao no bundle. |

## Representantes (advogados e outros)

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `representante.tipo` | Tipo de representante | choice |  |  | consulte formulário do PJe-JT | preenche e confere: ADVOGADO para identificação por CPF e OAB. POST porParteAdvogados e GET de partes. |
| `representante.cpf` | CPF do advogado | cpf |  |  |  | preenche e confere: Conferido no cadastro OAB e na leitura de representantes da parte. |
| `representante.nome` | Nome do advogado no cadastro | text |  |  |  | preenche e confere: Conferido no cadastro OAB e na leitura de representantes da parte. |
| `representante.oab_numero` | Número da OAB | text |  |  |  | preenche e confere: Conferido em GET /pessoas/fisicas/advogados/{id} pelo CPF do representante. |
| `representante.oab_uf` | UF da OAB | choice |  |  | consulte formulário do PJe-JT | preenche e confere: Conferida em GET /pessoas/fisicas/advogados/{id} pelo CPF do representante. |

## Documentos

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `documento.arquivo` | Arquivo PDF | file | sim |  |  | preenche e confere: PDF, conferido no portal pelo tamanho, título e tipo |
| `documento.tipo` | Tipo de documento | choice |  |  | 92 opções, consulte `kz_filing options --portal tst --draft-id ID` (rascunho existente) | preenche e confere: Tipo nos parâmetros da minuta e conferência de idTipoDocumento após salvar. |
| `documento.descricao` | Título do documento | text |  |  |  | preenche e confere: Título gravado e conferido nos metadados da minuta e na lista de anexos. |
| `documento.formato_principal` | Formato da petição inicial | choice | sim |  | Arquivo PDF; Editor HTML | preenche e confere: tipoArquivo dos metadados da minuta, PDF ou HTML |
| `documento.texto_editor` | Texto da petição no editor | long_text |  | `documento.formato_principal` |  | preenche e confere: `PUT /processos/id/{draft}/documentos/minuta/{document}`, releitura em `GET /processos/id/{draft}/documentos/minuta/{document}`, caminho `topicos.0.conteudo`. |
| `documento.sigiloso` | Documento sigiloso | boolean |  |  |  | preenche e confere: `POST /processos/id/{draft}/documentos/minuta/U/metadados`, releitura em `GET /processos/id/{draft}/documentos/minuta/U/metadados`, caminho `sigiloso`. |
