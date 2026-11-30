# JPe / Themis (TJMG, 2ª instância)

Conector `connectors/jpe`, servidor MCP `jurisync-jpe` (`python -m jurisync.connectors.jpe.server`). Portal
`tjmg-jpe-2g` em `portals.py` (sistema `jpe`, prefixo `TJMG_JPE_2G`, prefixo antigo aceito `TJMG_THEMIS_2G`, CNJ
J=8, TR=13, `guess_by_number=False`). Somente leitura em relação ao portal.

**Estado em 30/11/2026: validado ao vivo pelo login por certificado** (A1 da Hérica, entrada `pe.tjmg.jus.br`, sem
TOTP). Comunicações (as cinco listas), contadores, "Meus Processos" com paginação e a janela do processo (abas
carregadas por Ajax) foram conferidos nessa sessão e os parsers foram corrigidos para o formato real. O login pelo
PDPJ continua recusado pelo próprio SSO (abaixo). Os parsers casam por texto visível (rótulos de menu, cabeçalhos de
coluna, nomes de aba), nunca por id gerado pelo JSF. Quando a página não tem o formato esperado, a ferramenta responde
"not recognized" em vez de adivinhar.

## Arquitetura do portal (visto ao vivo, só GET)

- `pe.tjmg.jus.br` e `jpe.tjmg.jus.br` são a mesma aplicação (`jpe` é alias DNS de `pe`). O registro usa
  `pe.tjmg.jus.br`, o nome https que a própria página passa ao PJeOffice; links com `jpe.tjmg.jus.br` também apontam
  para o portal (`portals.HOST_ALIASES`).
- `https://jpe.tjmg.jus.br/` redireciona para `/rupe/portaljus/intranet/principal.rupe?contexto=jpe` ("Portal do
  Processo Eletrônico", v9.33.11). Páginas `.rupe` em JSF 1.2 + RichFaces 3.3.3 (`A4J.AJAX.Submit`), ViewState no
  servidor (`j_idN`), sessão no cookie `JSESSIONID` (o servidor põe `;jsessionid=` nos links até ver o cookie; o
  conector tira esse parâmetro e confia no cookie). HTML em ISO-8859-1.
- A página de entrada tem três logins:
  1. `formLogin` → `POST /rupe/j_security_check` com `j_username`/`j_password` (o "Usuário" do JPe, criado por
     autocadastro com certificado ICP; **não é o CPF**);
  2. `formLoginCertificado` → `/rupe/loginCertificado`, pelo PJeOffice (`cnj.autenticador`): o script da página
     pede `?tipoAssinatura=1` e um desafio (`?gerarChallenge=true`); o PJeOffice assina o desafio (MD5withRSA) e
     posta `assinatura` e `cadeiaCertificado` (PkiPath Java) no mesmo servlet com o cookie da sessão; a página então
     recarrega já logada. O conector faz o mesmo com o A1 em memória (visto ao vivo em 30/11/2026);
  3. botão Jusbr "Login por credencial do PJE": `submitSsoLogin()` envia `formLoginSSO` (`origemURL` vazio) para
     `/rupe/loginSsoKeycloakServlet`, que redireciona para `sso.cloud.pje.jus.br/auth/realms/pje/...` com
     `client_id=jpe-tjmg-2g` e `redirect_uri=https://jpe.tjmg.jus.br/rupe/loginSsoKeycloakServlet/callback`.
  No primeiro acesso de um navegador a página ainda envia sozinha `formCheckSsoUser` (checagem silenciosa,
  `prompt=none`), que recebe a mesma recusa.

## O botão do PDPJ (19/11/2026)

Com navegador real (SeleniumBase, headless), sem digitar credencial nenhuma: tanto a checagem silenciosa quanto o
clique no botão Jusbr terminam na página de erro do SSO, título "PDPJ - Plataforma Digital do Poder Judiciário",
`#kc-error-message` = "Parâmentro inválido: redirect_uri" (HTTP 400). O client `jpe-tjmg-2g` existe (senão a
mensagem seria de client desconhecido) e o link "Voltar para login" dele aponta para `https://pje.tjmg.jus.br/pje`,
mas a lista de redirect URIs dele não aceita o callback do JPe. O erro é do lado do tribunal/CNJ, antes de qualquer
senha. O conector reconhece essa página e levanta `SsoRefused` (um `LoginRejected`: o pool não repete) com a
mensagem "o JPe recusou o login pelo PDPJ do lado do tribunal; use o login próprio do JPe ou peça ao TJMG que corrija
o client jpe-tjmg-2g". Fixture real: `tests/connectors/jpe/fixtures/sso_redirect_uri.html`.

### 30/11/2026: o SSO passou a aceitar pela entrada `pe.tjmg.jus.br`

Com a entrada `pe.tjmg.jus.br` o servlet envia `redirect_uri=https://pe.tjmg.jus.br/rupe/loginSsoKeycloakServlet/callback`
e o SSO aceita: mostra o formulário de login, recebe CPF, senha e TOTP e volta para o callback do JPe (uma tentativa
ao vivo, só leitura, JURI-42). O callback então redireciona para
`http://pe.tjmg.jus.br/rupe/portaljus/intranet/principal.rupe` (http, no próprio host). A guarda recusava esse salto
(`UnsafeUrlError`); agora `client._hop` troca só o esquema para https quando o host é o do JPe na porta padrão, e as
checagens de host e caminho continuam valendo. A chegada na área do advogado por essa rota ainda não foi conferida ao
vivo depois da correção.

## Configuração (escolhida no `.env`, nunca adivinhada no login)

| Rota | Variáveis | Quando |
|---|---|---|
| Certificado (A1) | `PJE_A1_P12`, `PJE_A1_PIN` | `method = "certificate_challenge"` no `portals.toml` do cliente, ou `TJMG_JPE_2G_AUTH=certificado` |
| Login próprio do JPe | `TJMG_JPE_2G_LOGIN`, `TJMG_JPE_2G_LOGIN_PASSWORD` | quando `_LOGIN` existe |
| PDPJ | `TJMG_JPE_2G_USERNAME` (CPF), `_PASSWORD`, `_2FA_DATA` ou `_2FA_QR`, `_OTP_PROFILE_INDEX`/`_MATCH` | quando não há `_LOGIN` e o USERNAME é um CPF |

`TJMG_JPE_2G_AUTH=certificado|jpe|pdpj` força a rota. Todas as variáveis também são lidas com o prefixo `TJMG_THEMIS_2G`. A
senha do login próprio fica numa variável separada (`_LOGIN_PASSWORD`) de propósito: a senha do PDPJ nunca é enviada
ao formulário do JPe por engano. Um USERNAME que não é CPF é erro de configuração (o Login do JPe vai em `_LOGIN`).

No PDPJ o fluxo é o do PJe: formulário `loginForm` ou `kc-form-login` (neste o CPF vai só com dígitos,
`core.keycloak.sso_username`), depois `kc-otp-login-form` com o TOTP (espera a próxima janela se faltarem menos de
8 s), depois o callback do JPe. Recusa de senha, senha expirada ou conta bloqueada viram `LoginRejected` com a
mensagem do SSO (`core.keycloak.credential_failure`).

## Ferramentas

| Ferramenta | Caminho no portal |
|---|---|
| `jpe_get_counters()` | página inicial: "Total de Comunicações" (Pendentes de Leitura / de Manifestação) e "Total de Processos" (Ativos / Arquivados / Não protocolizados × Polo Ativo / Polo Passivo); painéis recolhidos são abertos pelo próprio cabeçalho |
| `jpe_list_intimacoes(status)` | menu Comunicações > Pendentes de Leitura / Pendentes de Manifestação / Lidas / Manifestadas / Sem Manifestação (Decurso de Prazo); grade "Processo CNJ, Processo TJ, Classe, Envio, Órgão Julgador, Destinatário, Finalidade, Urgente" |
| `jpe_list_processes(query)` | menu Consulta Processo > Meus Processos (processos ativos em que a conta é representante), todas as páginas pelo "Ir" do paginador ("N resultados, página X de Y"), até 20 páginas; número TJ com o sufixo `/001` (17 dígitos) |
| `jpe_get_process(process_number, include_documents)` | linha da Consulta → botão de visualizar → janela "Dados Processo" (abas Dados de Origem, Dados Básicos, Partes, Petições e Documentos, Andamentos) |
| `jpe_read_documents(process_number, document_ids)` | aba Petições e Documentos → botão de baixar de cada linha |
| `jpe_download_document(process_number, document_id)` | idem; salva em `JURISYNC_DOCUMENTS_DIR` |

## Regras de segurança

- Só o host `pe.tjmg.jus.br` sob `/rupe/` (e o SSO durante o login). Os menus seguidos são só os da lista
  `parsers.MENU_LABELS`; Cadastro, Peticionamento e Sair nunca.
- Em JSF não dá para filtrar por URL, então o filtro é no controle: `client.click` recusa qualquer controle cujo
  rótulo ou script fale em peticionar, manifestar, cadastrar, assinar, protocolar, enviar, salvar, confirmar,
  justificativa, "Acesso de Terceiros" ou comunicação.
- **Comunicação nunca é aberta.** Pelo manual, abrir os documentos de uma comunicação ou os "dados da comunicação"
  registra a leitura. O conector só lista as grades de comunicações.
- **Ciência:** antes de abrir um documento, a lista "Pendentes de Leitura" é lida. Nada é recusado por isso
  (JURI-31): processo com comunicação pendente dá `ciencia.estado = "dada"`, lista que não pôde ser lida inteira dá
  `desconhecida` com `motivo`. `acknowledgeCiencia` saiu do schema; quem ainda o manda não recebe erro.
- **Processo de terceiro nunca é aberto.** Só processos da lista inicial da Consulta (os que a conta representa).
  Se a página pedir justificativa de acesso, a chamada para (`ThirdPartyAccess`) sem enviar nada.

## Visto ao vivo em 30/11/2026 (login por certificado)

- Os menus são links simples (`<a href>`); "Consulta Processo > Meus Processos" abre a lista dos processos ativos.
- A grade de processos tem uma linha de título de uma célula acima dos cabeçalhos e o rodapé "N resultados, página X
  de Y" com campo de página e botão "Ir" (Ajax); o conector pagina por ele.
- As abas da janela do processo são carregadas por Ajax; o script fica na tabela `<aba>_shifted` em volta do rótulo,
  e a resposta traz a janela inteira, então o conector guarda só o conteúdo da aba pedida.
- A página inicial também mostra "Total de Processos em Sessão de Julgamento" (datas de pauta); ainda não é lida.

## Validação pendente

1. Leitura e download de documento (`jpe_read_documents`) num processo sem comunicação pendente.
2. Uma lista de comunicações com linhas (todas as listas da conta usada estavam vazias).
3. O login próprio do JPe, e a chegada na área do advogado pelo PDPJ (o SSO já aceita; ver acima).
