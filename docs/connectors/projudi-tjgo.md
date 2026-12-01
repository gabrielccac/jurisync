# Projudi TJGO — exploração

Levantamento ao vivo em **2026-11-05**, read-only, com o A1 de uma cliente
(`JURISYNC_CUSTOMER=<cliente>`). Cobre login, abertura de processo, índice de
documentos, anexos por movimentação, download e extração de texto. O conector
está em `src/jurisync/connectors/projudi/` (`tjgo.py`).

Sistema: `https://projudi.tjgo.jus.br` (Java servlets, HTML ISO-8859-1,
jQuery; não é JSF).

## Resumo

| Capacidade | Situação |
|---|---|
| Login com certificado A1 (mTLS) | **Validado** |
| Login PDPJ (SSO Keycloak) | **Quebrado no TJGO** (`invalid redirect_uri`) |
| Login usuário/senha + OTP por e-mail | Existe, não automatizável sem a caixa de e-mail |
| Abrir processo por número CNJ | **Validado** |
| Índice completo de documentos | **Validado** (86 movimentações, 47 arquivos no processo testado) |
| Anexos por movimentação | **Validado** (até 17 arquivos em uma movimentação) |
| Download PDF/HTML | **Validado** |
| Extração de texto | **Validado** em 6 arquivos amostrados (PDF e HTML) |

## Autenticação

### Certificado A1 — caminho recomendado

Login por **mutual TLS**, sem TOTP e sem código por e-mail.

```text
GET  /                                  -> 200, cookie JSESSIONID
POST /LogOn        PaginaAtual=6        -> 302 /certificado?hashFluxo=...
GET  /certificado?hashFluxo=...         -> handshake TLS pede certificado cliente
                                        -> 302 /Usuario
                                        -> 302 /Usuario?PaginaAtual=7&...&LoginPronto=S
```

Detalhes:

- `/certificado` exige o certificado no handshake TLS. Sem ele:
  `sslv3 alert handshake failure`.
- Aceita A1 ICP-Brasil. É preciso enviar a cadeia de intermediários no PEM,
  junto com a chave e o certificado.
- O `hashFluxo` vem do POST `/LogOn`; sem ele o fluxo não abre.
- Depois do login, as requisições seguintes usam só o cookie de sessão; não
  precisam mais do certificado.
- Cookies observados: `JSESSIONID`, `WIDPROP` (sticky), `dtCookienncenbbl`.
- Sessão expirada: redirect para `/LogOn?PaginaAtual=-200`.
- O certificado é vinculado ao usuário pelo CPF. Certificado não cadastrado
  entra no fluxo “Cadastro com Certificado Digital” (`PaginaAtual=8`).

Evidência: painel abriu como a titular, OAB/GO, com os processos ativos dela;
a leitura subsequente funcionou sem o certificado.

### PDPJ — indisponível hoje

O botão “Acessar com PDPJ” monta:

```text
https://sso.cloud.pje.jus.br/auth/realms/pje/protocol/openid-connect/auth
  ?client_id=projudi-tjgo
  &redirect_uri=https://projudi.tjgo.jus.br/LogOnSSO
  &response_type=code&scope=openid
```

O Keycloak responde **400 “Parâmetro inválido: redirect_uri”**. O client
`projudi-tjgo` existe (com client inexistente a mensagem seria “Cliente não
encontrado”), mas o redirect registrado não bate com `/LogOnSSO`. Testadas
variações de path, http/https, barra final e `www`: todas rejeitadas. É
configuração do TJGO/CNJ; não há contorno no cliente. Retestar
periodicamente. Se corrigirem, o fluxo Keycloak pode reaproveitar o login por
certificado que o conector PJe já implementa.

### Usuário/senha + OTP por e-mail — fallback

```text
POST /LogOn  PaginaAtual=7&Usuario=...&Senha=...&AJAX=true
  -> 403 JSON {"requerOtp": true, ...}
  -> envia código de 6 caracteres para o e-mail cadastrado
POST /LogOn  ...&acaoOtp=validar&codigoOtp=XXXXXX
  -> JSON {"sucesso": true, "urlRedirect": "..."}
```

Código válido por 5 minutos, com limite de reenvios e bloqueio temporário após
excesso de tentativas. Não serve para automação sem acesso à caixa de e-mail
do usuário.

## Processos

Abrir por número CNJ (fluxo usado no teste):

```text
POST /BuscaProcesso
  PaginaAtual=2
  ProcessoNumero=<NNNNNNN-DD.AAAA.J.TR.OOOO>
  BuscaPublica=false
  QuantidadeRegistrosPagina=10
```

Com um único resultado, retorna a tela `Dados Processo` e deixa o processo
como contexto da sessão. A tela traz número, área, classe, partes, valor,
movimentações e a tabela `Eventos do Processo`.

O índice de documentos **depende desse contexto**: sessão nova sem processo
aberto retorna `[]`.

Sem filtro de status, a busca cobre só processos ativos (`ProcessoStatus=Ativo`,
`ProcessoStatusCodigo=0`) e responde `Nenhum Processo foi localizado.` para os
arquivados. Eles abrem repetindo a busca com `ProcessoStatus` vazio e
`ProcessoStatusCodigo=1` (validado em 2026-11-05 em quatro processos arquivados).

Lista dos processos do advogado (opcional para o MVP):

```text
GET /BuscaProcesso?PaginaAtual=2&Proprio=1&Id_ServentiaSubTipo=1&ProcessoStatusCodigo=0
```

A tabela mostra número reduzido, partes, distribuição e um `Id_Processo`
interno usado para abrir o detalhe.

## Documentos

No Projudi todo arquivo do processo está pendurado em uma movimentação. Não foi
encontrado endpoint de documento avulso; a aba “Navegação de Arquivo” é uma
árvore sobre o mesmo índice.

### Índice completo (uma chamada)

```text
GET /BuscaProcesso?PaginaAtual=9&PassoBusca=5&AJAX=AJAX
Header: X-Requested-With: XMLHttpRequest
```

Resposta JSON:

```json
[
  {
    "titulo": "Petição Enviada",
    "complemento": "",
    "arquivos": [
      {
        "id": "615...",
        "id_movi_arq": "615...",
        "hash": "...",
        "nome": "01._inicial_....pdf"
      }
    ]
  }
]
```

- `titulo` + `complemento` descrevem a movimentação.
- `arquivos` pode ser `null` ou uma lista com 1..N anexos.
- No processo testado: **86 movimentações**, **47 arquivos** (35 PDF, 12 HTML).
- `id_movi_arq` + `hash` são o que o download precisa.

### Anexos de uma movimentação

```text
GET /MovimentacaoArquivo?AJAX=ajax&PaginaAtual=8&Id_Movimentacao=<Id_Movimentacao>
Header: X-Requested-With: XMLHttpRequest
```

Resposta traz mais metadados por arquivo:

```json
{
  "id": "...",
  "id_arquivo": "...",
  "id_movi_arq": "...",
  "nome_arquivo": "decisao.html",
  "arquivo_tipo": "Decisão",
  "usuario_assinador": "...",
  "AcessoArquivo": 1,
  "AcessoUsuario": 3,
  "hash": "...",
  "codigo_temp": "0"
}
```

Regra de acesso do próprio portal: o arquivo é liberado quando
`AcessoUsuario >= AcessoArquivo`. Os 47 arquivos do teste estavam liberados.

### Download

```text
GET /BuscaProcesso?PaginaAtual=6&Id_MovimentacaoArquivo=<id_movi_arq>&hash=<hash>
```

- `id_proc` é opcional; o download funciona só com id + hash.
- Variantes: `&acessibilidade=true`, `&recibo=true`, `&CodigoVerificacao=true`.
- `Content-Type` observado: `application/pdf` (35) e `text/html` (12).
- Alguns HTMLs vêm com `Content-Disposition: filename=decisao.html`.
- Nomes `.p7s` são exibidos sem a extensão; o download entrega o conteúdo real.

### Extração de texto

Testado com `core.document_text.extract_document_text` e `pypdf`:

| Tipo | Amostra | Texto extraído |
|---|---|---|
| PDF | 3 páginas | 6.716 chars |
| PDF | 2 páginas | 3.130 chars |
| PDF | 1 página | 1.213 chars |
| HTML | decisão | 3.830 chars |
| HTML | certidão | 539 chars |
| HTML | certidão | 524 chars |
| PDF | via índice completo | 37.758 chars |

PDFs com camada de texto extraem direto; escaneados devem retornar
`ocr_needed`. HTMLs são documentos renderizados pelo tribunal em ISO-8859-1 e
precisam de strip de tags. O extrator do repo já cobre `access_denied` e
`session_expired`.

## Mesa do advogado, intimações e ciência (2026-11-17)

Levantamento ao vivo, read-only, com a conta de uma advogada (A1). Nenhuma
pendência foi aberta, marcada ou descartada.

- **Página inicial** (`Usuario?PaginaAtual=-10`, o `userMainFrame` do painel):
  `GET /Usuario` sem parâmetros serve a página pública (com o formulário de
  login) mesmo com sessão viva; não serve para checar a sessão. Sessão caída
  responde 200 "Problema no pedido … Usuário inválido ou sessão expirada".
- **Processos Ativos/Audiências**: um link por tipo de serventia
  (`BuscaProcesso?PaginaAtual=2&Proprio=1&Id_ServentiaSubTipo=<n>&ProcessoStatusCodigo=0`)
  com a quantidade (atualizada de hora em hora). Com
  `&QuantidadeRegistrosPagina=500` a lista vem inteira (número curto
  `NNNNNNN-DD`, partes, distribuição, "Total de: N"); com um único processo o
  portal abre direto a tela "Dados Processo".
- **Pendências**: tabela "Intimações/Citações Publicadas no Diário Eletrônico"
  (id da pendência, número curto `NNNNNNN.DD`, movimentação, data de
  publicação, possível data limite, "Quantidade: N"), com os botões "Marcar
  Aguardando Peticionamento" e "Retirar da Página Inicial"
  (`DescartarPendenciaProcesso`, nunca seguidos). Depois dela vêm as
  comunicações do próprio portal aguardando leitura; na conta testada,
  "Não há pendências".
- **Intimações lidas / Citações lidas** (`Pendencia?PaginaAtual=7&fluxo=7|12`,
  dados por `PendenciaJson?AJAX=ajax&PaginaAtual=3&fluxo=17|14`, 15 por página,
  filtro `dataInicialFim`): a intimação do Diário já aparece como "lida" desde a
  disponibilização, com a **data de leitura igual à data de publicação**, que
  pode estar no futuro. As citações por carta mostram a hora real da leitura no
  portal.

Conta com muitas serventias (OAB GO + suplementares; 508 processos, 314
intimações do Diário): o mesmo bloco "Processos Ativos/Audiências" pode trazer
contadores de audiência (`Audiencia?...`, ex. "Mediação CEJUSC para Hoje"),
que não são tipos de processo. A busca por número curto não achou três
processos de 2º grau dela; o link da própria lista
(`BuscaProcesso?Id_Processo=<id>`, o mesmo das linhas do Diário) abre o
processo e é o caminho de reserva do conector.

Rede (17/11/2026): dos quatro endereços do portal (2 IPv4, 2 IPv6), um por vez
deixava de aceitar conexão ou fechava o TLS. Com 90 s de timeout total, o login
morria em "Connection timed out after 90000 ms". O conector usa 15 s para
conectar e tenta de novo (até 3 vezes) quando a conexão nem abriu; quando o
portal não responde, o erro começa com `portal_timeout`.

Como o conector trata a ciência: antes de abrir o processo para ler ou salvar
um documento, lê a página inicial e as duas listas "lidas" filtradas a partir
de amanhã. Nunca recusa: quando o processo tem comunicação do portal aguardando
leitura ou intimação do Diário com publicação ainda futura (ler antes pode ser
tomado como ciência inequívoca), o bloco `ciencia` sai `pendente` no processo e
`dada` na leitura de documento, com aviso; quando alguma dessas listas não pode
ser lida por inteiro, sai `desconhecida` com o `motivo`. O formato da lista de comunicações do portal não
foi observado (a conta não tinha nenhuma): qualquer conteúdo ali que não seja
uma linha com número de processo deixa a ciência "não verificada".

## Outros tribunais Projudi

O mapa dos tribunais Projudi e dos adapters, com o relatório de cada um, está em
[projudi-mapping.md](projudi-mapping.md). Fora desses, a sondagem pública de
2026-11-05 achou o TJPI (`projudi.tjpi.jus.br/projudi`: Projudi 1.9.8, Tomcat
6.0.20, form local `/projudi/publico/Logon`, CAPTCHA na consulta, sem A1/mTLS)
e NXDOMAIN em `projudi.*` de TJMS, TJSE, TJRO, TJAL, TJTO e TJPE.

As rotas do TJGO não são comuns. Sondagem sem sessão:

| Portal | `/BuscaProcesso?PaginaAtual=9...` | `/MovimentacaoArquivo?...` |
|---|---|---|
| TJGO | 200 (JSON vazio sem processo) | 555 (precisa de sessão/contexto) |
| TJPR | redirect ao Keycloak | redirect ao Keycloak |
| TJRR | redirect ao Keycloak | redirect ao Keycloak |
| TJAM | 404 | 404 |
| TJPI | 404 | 404 |

Ou seja: `tjgo-servlet` tem rotas próprias; os outros exigem outro adapter,
outro login e outra descoberta de documentos.

## Testes

Offline (sem credenciais):

- parsing do índice JSON (movimentações com e sem arquivos);
- parsing de `MovimentacaoArquivo`;
- montagem da URL de download;
- extração de HTML/PDF;
- `access_denied`, `session_expired`, índice vazio;
- limite de 5 documentos.

Live (read-only, opt-in `-m live`):

1. `JURISYNC_CUSTOMER=<cliente>`, login com A1;
2. abrir um processo da própria cliente pelo número;
3. índice com movimentações e arquivos;
4. baixar 1 PDF e 1 HTML;
5. extrair texto dos dois;
6. repetir via MCP stdio.

## Riscos e questões abertas

- **PDPJ instável**: não usar como dependência; certificado mTLS é o caminho.
- **Sessão**: o índice exige processo aberto; session pool precisa reabrir o
  processo após expirar.
- **Layout**: Projudi é HTML de servlet, sem contrato estável; parsers devem
  falhar alto, não devolver lista vazia enganosa.
- **Certificado**: sem cadeia completa o handshake falha; validar o PEM antes.
- **A3/token**: funciona no navegador via store do SO; automação headless
  exige PKCS#11, fora do MVP.
- **MNI 2.2.2**: `https://projudi.tjgo.jus.br/IntercomunicacaoService?WSDL`
  expõe `consultarProcesso`, `consultarAvisosPendentes`,
  `consultarTeorComunicacao` e `entregarManifestacaoProcessual`, mas
  `consultarProcesso` pede `idConsultante`/`senhaConsultante` (credencial MNI)
  e não foi testado. Não substitui o login do portal no MVP.
- **Dados pessoais**: testes live não devem registrar partes, números de
  processo nem conteúdo de documentos em logs ou no repositório.
