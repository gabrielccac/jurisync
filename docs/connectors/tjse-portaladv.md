# TJSE — Portal da Advocacia e Defensoria Pública (tjnet)

Conector `connectors/tjnet`, servidor MCP `jurisync-tjnet` (`python -m jurisync.connectors.tjnet.server`), no grupo
`tribunais` do servidor hospedado. Portal `tjse-portaladv` em `portals.py` (sistema `tjnet`, prefixo
`TJSE_PORTALADV`, CNJ J=8, TR=25). O host é o site público do TJSE, por isso um número sozinho nunca aponta para cá.

> **Status: não validado ao vivo.** Login e leituras foram escritos a partir do JavaScript público e testados só com
> páginas fictícias. Em 30/11/2026, a tentativa ao vivo (cliente Hérica) foi interrompida antes do código do e-mail e
> não leu nada. Pendentes: um login real, a forma real do painel e das listas (os parsers leem por rótulo e cabeçalho
> de tabela) e a conferência de que nenhuma entrada de menu escolhida registra ciência.

Este portal não é o Eproc do TJSE (`tjse-1g`/`tjse-2g`): a conta do advogado no Portal do Advogado não serve no
SSO do Eproc.

## Login (mapeado em 30/11/2026 pelo JavaScript público, só com GETs)

1. `GET /portaldoadvogado/`: o formulário com CPF, senha e CAPTCHA.
2. `GET /tjnet/Captcha.jpg`: PNG com 6 dígitos pretos sobre fundo transparente, sem ruído. A imagem vale para o
   cookie da sessão. O conector põe a imagem sobre fundo branco e só responde quando duas leituras concordam (OCR local
   e modelo, ou o modelo duas vezes; `core.image_captcha`, pago por `JURISYNC_CAPTCHA_API_KEY` ou
   `OPENROUTER_API_KEY`). Se não concordarem, busca outra imagem, até 3. Nenhuma senha é enviada antes disso.
3. `POST /tjnet/portaladv/loginjsoncpf.wsp` (formulário) com `tmp.cpf` (só dígitos), `tmp.senha` (o **MD5 hex da
   senha**, calculado na página por `calcMD5`) e `tmp.valorcaptcha`. A resposta JSON traz:
   - `erro` ou `dados_incorretos` + `msg`: recusa (`LoginRejected`; `captcha` quando a mensagem fala do CAPTCHA);
   - `msg_oab_suspensa`: conta suspensa (`blocked`);
   - `validaToken == "0"`: entra direto no painel;
   - `params2FA`: texto `[e-mails],[telefones]`; segue o segundo fator.
4. `POST /autenticacao/rest/auth/generate2f` (JSON `{listaEmails, listaNumeroCelular: []}`): o próprio navegador pede
   o envio do código por e-mail e recebe `tokenIdentificacaoEmail`.
5. `POST /autenticacao/rest/auth/validateToken` (JSON `{tokenIdentificacao, tokenValidacao, cpf}`): 200 abre
   `/tjnet/portaladv/index.wsp`; 401 é código errado (`otp_refused`).

O portal **não oferece "lembrar este dispositivo"**: todo login novo pede código.

A senha vai uma vez por login, e uma recusa nunca é repetida (o pool bloqueia novos logins até o fim do intervalo).

### O código do e-mail

O código chega a uma pessoa, não ao servidor. Há dois modos, e nos dois a senha não é reenviada enquanto o código é
esperado:

- **Hospedado ou servidor local:** a leitura que precisou do login devolve o erro `[code_required]` com os e-mails
  mascarados. O login pela metade (cookies e token) fica em memória por 10 minutos (`client.CODE_TTL`). O agente pede
  o código ao usuário, chama `tjnet_verify_login_code(code)` e repete a leitura. Passados os 10 minutos, a chamada
  seguinte responde "código expirado" e descarta esse login sem fazer outro; só a chamada depois dela começa um login
  novo (e um novo código).
- **Terminal:** `client.login(ask_code=...)` pede o código na hora (`input()`). No servidor hospedado é o que
  `jurisync-admin portal check <escritório> tjse-portaladv` faz quando roda num terminal: o operador digita o código
  que o advogado lê. Sem terminal, ou com resposta vazia, o teste falha com `code_required`. Por isso o `provision`
  deixa o portal fora de `checks` (o `check-office.sh` não o testa) e registra uma nota no plano.

### Sessão guardada em disco

Cada login novo custa um código a uma pessoa. Os cookies da sessão do painel ficam num arquivo privado (0600) por
escritório e CPF, em `TJNET_SESSION_DIR` ou `~/.cache/jurisync/tjnet` (`tenants/<escritório>/` no servidor), como o
cache de cookies do PJe. Depois de um restart, `client.open_session` (o login do pool) tenta primeiro esses cookies com
um GET do painel: se o painel abre, nenhuma senha, CAPTCHA ou código é enviado; se o portal devolve a página de login, o
arquivo é apagado e segue um login normal; se o portal está fora do ar, o arquivo fica. O `portal check` do operador
grava a sessão que abriu, então a chamada seguinte do servidor já a usa. `portal remove`, `certificate remove` e um
novo `portal check` apagam o arquivo.

> **Pendente de validação ao vivo:** quanto tempo o TJSE mantém a sessão (ociosa e total) e se ele a prende ao IP ou ao
> navegador. Se a sessão durar pouco, o arquivo só cobre restarts curtos e o código volta a ser pedido.

Variáveis: `TJSE_PORTALADV_USERNAME` (o CPF) e `TJSE_PORTALADV_PASSWORD`. Método no `portals.toml`:
`password_email`.

## Leituras

| Ferramenta | O que faz |
| --- | --- |
| `tjnet_get_panel()` | Título e entradas do menu do painel (rótulo e caminho), só as que o `guard` aceita. |
| `tjnet_list_intimacoes()` | Abre a entrada do menu de intimações e lê a tabela como o portal mostra: `processNumber` (CNJ da linha) e `columns`. Bloco `ciencia`: `pendente` com os processos listados. |
| `tjnet_list_processes(query)` | Abre a entrada "Meus Processos" e lê a tabela; `query` filtra por dígitos ou parte do nome da parte. |
| `tjnet_verify_login_code(code)` | Entrega o código do e-mail ao login que espera por ele. |

As páginas do painel ainda não tinham sido vistas logado quando o conector foi escrito: a entrada do menu é escolhida
pelo rótulo, e as tabelas são lidas pela linha de cabeçalho. Uma página sem tabela devolve `recognized: false`, e um
painel sem a entrada devolve `NotRecognized` com os rótulos que tem, em vez de um palpite.

## Segurança e ciência

`client.guard` aceita só `www.tjse.jus.br` na porta padrão: GETs na página de login, no CAPTCHA e em
`/tjnet/portaladv/*.wsp`, e exatamente os três POSTs do login. Recusa antes de enviar qualquer caminho com sair,
logout, senha, alterar, excluir, cadastro, credenciamento, peticionamento ou protocolo, e qualquer link com ciência,
tomar, visualizar, abrir, ler, lida, leitura ou marcar na URL ou no rótulo (esses rótulos nem entram no menu lido). O
painel mostra só o caminho dos links, sem a query string.

Pela Lei 11.419/2006, art. 5º, a intimação eletrônica se considera feita quando o advogado a consulta no portal. O
manual diz o mesmo de clicar no processo no relatório de intimações. Por isso nenhum link de linha das listas é
seguido: as linhas são lidas como estão, e o bloco `ciencia` informa as pendentes.

Fontes: [entrada e JavaScript público do portal](https://www.tjse.jus.br/portaldoadvogado/), manual do Portal do
Advogado (`portal_advogado.pdf`, linkado na entrada).
