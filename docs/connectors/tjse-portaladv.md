# TJSE — Portal da Advocacia e Defensoria Pública (tjnet)

Conector `connectors/tjnet`, servidor MCP `jurisync-tjnet` (`python -m jurisync.connectors.tjnet.server`), no grupo
`tribunais` do servidor hospedado. Portal `tjse-portaladv` em `portals.py` (sistema `tjnet`, prefixo
`TJSE_PORTALADV`, CNJ J=8, TR=25). O host é o site público do TJSE, por isso um número sozinho nunca aponta para cá.

> **Status: validado ao vivo em 01/12/2026** (conta de um escritório cliente): login com o código do e-mail, painel, e processos de
> 1º e 2º grau lidos pela API do portal, com partes, movimentos, documentos, leitura do texto e download. Ainda não
> verificado: se ler um documento pela API registra algo no portal (as intimações do TJSE saem no DJEN).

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
um GET do painel e um GET de verificação em `consultas/consultaUnificadaNumProcesso.wsp?tmp.origem=2` (somente leitura:
observado em 02/12/2026 que `index.wsp` e `menu.wsp` respondem HTTP 200 mesmo com a sessão expirada, enquanto a consulta
redireciona para `/tjnet/sessaoExpirou.wsp` ou responde HTTP 403): se a consulta abre, nenhuma senha, CAPTCHA ou código
é enviado; se o portal redireciona para o login/`sessaoExpirou.wsp` ou devolve 403, o arquivo é apagado e segue um
login normal; se o portal está fora do ar (5xx/rede), o arquivo fica. O `portal check` do operador grava a sessão que
abriu, então a chamada seguinte do servidor já a usa. `portal remove`, `certificate remove` e um novo `portal check`
apagam o arquivo.

> **Medido em 01/12/2026:** a sessão continuava aberta 60 minutos depois do login, com leituras no meio. O tempo
> ocioso máximo e se o TJSE prende a sessão ao IP ou ao navegador ainda não foram medidos.

Variáveis: `TJSE_PORTALADV_USERNAME` (o CPF) e `TJSE_PORTALADV_PASSWORD`. Método no `portals.toml`:
`password_email`.

## Leituras

| Ferramenta | O que faz |
| --- | --- |
| `tjnet_get_panel()` | Título e entradas do menu do painel (rótulo e caminho), só as que o `guard` aceita. |
| `tjnet_get_process(process_number, include_documents)` | Capa (classe, assuntos, vara e comarca, datas, valor, marcadores como sigilo e trânsito), partes (`pole`, `role`, `name`, `taxId` mascarado, advogados), os 100 movimentos mais novos e, com `include_documents`, o `documentId` dos arquivos de cada movimento (dos 40 movimentos mais novos que têm arquivo). |
| `tjnet_read_documents(process_number, document_ids)` | Texto de 1 a 5 documentos, com o bloco `ciencia`. |
| `tjnet_download_document(process_number, document_id)` | Salva um documento na pasta compartilhada (`savedAs`). |
| `tjnet_verify_login_code(code)` | Entrega o código do e-mail ao login que espera por ele. |

### Como o portal é lido (mapeado ao vivo em 01/12/2026; atualizado em 02/12/2026)

- O painel (`index.wsp`) é um frameset: `cabecalho.wsp` sobre `index2.wsp`, que carrega `menu.wsp` ao lado de
  `main.wsp`. O menu **não tem lista de intimações**: o TJSE publica as intimações no DJEN (use as tools `djen_*`), e
  os avisos do painel apontam para lá. "Processos Distribuídos" e "Tramitados por Advogado" são relatórios por período
  que exigem escolher o advogado por nome, e não são lidos.
- Ao carregar `main.wsp` (com `Referer: index2.wsp`), o portal gera o JWT OAuth de 12 horas da advogada no servidor,
  salva-o na sessão e o grava em `sessionStorage.setItem("OAuth Token", '<JWT>')`. Sem abrir `main.wsp` primeiro, a
  consulta `POST consultas/respnumprocesso.wsp` devolve o link `[Processo Materializado]` com token vazio. O conector lê
  esse JWT diretamente de `main.wsp` (com fallback na consulta `respnumprocesso.wsp` se `main.wsp` vier sem token) e o
  guarda até 5 minutos antes de expirar; um 401/403 da API faz uma nova leitura de `main.wsp` e uma nova tentativa.
- Esse JWT é da advogada, vale 12 horas e serve para **qualquer processo** que a conta vê. Com ele em
  `Authorization: Bearer`, a API JSON que o visualizador do próprio TJSE usa responde: `integracao-legado.tjse.jus.br/
  api/v1/processos/{cnj}` (capa), `/movimentos`, `/partes/{id}`, `/movimentos/{id}/anexos`, e
  `documento-api.tjse.jus.br/v1/documentos/{hash}` (o arquivo, em geral PDF).
- Os autos inteiros (`materializacao-api…/v1/materializacoes/{cnj}`) têm limite de 7 pedidos a cada 5 minutos e não
  são usados: os documentos são baixados um a um.
- Das partes, só saem nome, papel, polo, CPF mascarado (CNPJ inteiro) e advogados; endereço, e-mail, nascimento e
  filiação que a API traz ficam de fora.

## Segurança e ciência

`client.guard` aceita só `www.tjse.jus.br` na porta padrão: GETs na página de login, no CAPTCHA e em
`/tjnet/portaladv/*.wsp`, e exatamente os três POSTs do login e o POST da consulta por número. `client.api_guard` aceita
na API só GETs nos caminhos de leitura listados acima (processo, movimentos, partes, anexos e documento por hash). Recusa antes de enviar qualquer caminho com sair,
logout, senha, alterar, excluir, cadastro, credenciamento, peticionamento ou protocolo, e qualquer link com ciência,
tomar, visualizar, abrir, ler, lida, leitura ou marcar na URL ou no rótulo (esses rótulos nem entram no menu lido). O
painel mostra só o caminho dos links, sem a query string.

Pela Lei 11.419/2006, art. 5º, a intimação eletrônica se considera feita quando o advogado a consulta no portal. O
TJSE publica as intimações no DJEN, e o conector não abre nenhum relatório de intimações. As leituras de documento
respondem `ciencia.estado = desconhecida`, com um aviso para conferir a intimação e o prazo no DJEN, porque não foi
verificado se a leitura pela API registra algo no portal.

Fontes: [entrada e JavaScript público do portal](https://www.tjse.jus.br/portaldoadvogado/), manual do Portal do
Advogado (`portal_advogado.pdf`, linkado na entrada).
