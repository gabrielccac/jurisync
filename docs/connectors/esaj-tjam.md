# e-SAJ TJAM (acervo antigo) — validação de 13/11/2026

Portal `tjam-esaj`, host `consultasaj.tjam.jus.br`, login por desafio do A1 (mesmo
fluxo de TJSP/TJMS/TJAL). Cadastrado no registro; correção de `http://` herdada do
TJAL (`esaj.base.upgrade_scheme`, cherry-pick do commit 504a9d9).

Hérica, 2 logins por certificado (limite desta tarefa):

1. Login ok (CASTGC emitido; o redirect `http://consultasaj.tjam.jus.br/esajperfil/...`
   foi elevado a https no mesmo host). Leituras HTTP 200 autenticadas:
   intimações 0, audiências 0, petições 0, caixa postal 1 item.
   `esaj/api/auth/session` responde **404** no TJAM: `usuarioLogado` não pôde ser
   lido; a prova de sessão é o acesso às APIs `tarefas-adv` e à caixa postal sem
   voltar ao CAS. O conector `get_session`/`refresh` ainda falha no TJAM por isso.
2. O CAS devolveu, após a assinatura, `https://consultasaj.tjam.jus.br/tarefas-adv/erroDesconhecido.do;jsessionid=...`
   (página de erro do próprio portal). O guard recusou o endereço (`;` no caminho)
   e não houve sessão. Não repetido; sem terceira tentativa.

Pendente: achar o equivalente de `usuarioLogado` no TJAM e entender o
`erroDesconhecido.do` intermitente. Nenhum documento aberto, nenhuma ciência.

## 2026-11-30: conectividade e login por CPF e senha

O `consultasaj.tjam.jus.br` voltou a responder (DNS ok, TCP 443 e TLS 1.3 em 0,1 s; `esaj.tjam.jus.br` aponta para o
mesmo IP; a porta 80 não responde). O CAS (`/sajcas/login`) oferece "CPF/CNPJ" + "Senha" além do certificado. Com
`method = "password_totp"` no `portals.toml` da conta e `TJAM_ESAJ_USERNAME`/`_PASSWORD`, o conector entra pela aba
de senha (`cas.uses_password`): um login, aceito, sem código por e-mail. Leituras ok: intimações (0), caixa postal
(1 mensagem, só a lista), audiências (0), tarefas (0). `esaj_list_processes` responde `not_supported` (este e-SAJ
não tem a API de conta com as OABs), como antes.

## 2026-12-05 — Consulta de 2º grau no acervo antigo

No e-SAJ, o TJAM indica `/cposgcr/open.do` tanto para 2º grau quanto para Turma Recursal.
Use `instancia=2g` em `esaj_search_processes` e `esaj_get_process`, inclusive sem login.
`esaj_list_processes` usa as OABs que o menu da conta obtém de
`/sajcas/conteudoIdentificacaoJson` e percorre as consultas de 1º e 2º graus.
