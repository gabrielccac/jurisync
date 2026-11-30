# eproc TJAL (1º grau)

Portal `tjal-eproc-1g` (`eproc1g.tjal.jus.br`, raiz `/eproc/`), CNJ J=8 TR=02. O TJAL também tem e-SAJ
(`tjal-esaj`, `www2.tjal.jus.br`) com números do mesmo formato, por isso o eproc nunca é sugerido só pelo número
(`guess_by_number=False`): só um link do host do eproc ou o `portals.toml` do escritório apontam para ele.

`tjal-eproc-2g` (`eproc2g.tjal.jus.br`) fica registrado mas não ligado (`wired=False`): em 30/11/2026 o host resolve,
mas responde `503 Service Temporarily Unavailable` em qualquer caminho (2º grau ainda não implantado no eproc).

## Login

Mesma família Keycloak dos outros TJs (TJRJ, TJMS, TJAC): a raiz vai a `externo_controlador.php?acao=SSO/login`, ao
broker nacional (`sso.cloud.pje.jus.br`, IdP `eproc-tjal`) e ao Keycloak do tribunal (`sso.tjal.jus.br`, realm
`eproc`). A diferença está no botão "Certificado Digital" (`kc-login-certificate`): em vez de
`document.location.host = '<host de certificado>'`, ele é um link para o broker de IdP do próprio realm,
`/realms/eproc/broker/certificado/login?...`, que manda (303) para o realm `certificado` em
`certificado-sso.tjal.jus.br`, onde o A1 é pedido por mTLS. Depois vem o código do autenticador e o painel.

`connectors/eproc/certificate.py` passou a reconhecer esse botão (`_broker_certificate_url`): o link é resolvido contra
a página de login e só é aceito se ficar num host SSO do próprio tribunal (`require_login_url`). O resto do fluxo
(`kc-x509-login-info` se houver, `kc-otp-login-form`, escolha de perfil, `rooted`) é o mesmo dos outros Keycloak. Como no
TJAC, o callback do SSO volta sem `/eproc/` (`/externo_controlador.php?acao=SSO/callback`) e `rooted` repõe a raiz.

## Configuração do cliente

- Método `certificate_mtls` (ou `certificate_totp`) no `portals.toml`, que liga `TJAL_EPROC_1G_CERT`, com `PJE_A1_P12`
  e `PJE_A1_PIN`.
- 2FA: perfil `Eproc/TJAL` do autenticador. O prefixo atual é `TJAL_EPROC_1G_`; `TJAL_EPROC_` (o nome que os `.env`
  já usavam, `TJAL_EPROC_2FA_QR` / `TJAL_EPROC_OTP_PROFILE_MATCH`) é prefixo legado e continua valendo para os dois graus.

## Validação ao vivo (30/11/2026, Hérica, só leitura, um login)

| Leitura | Resultado |
|---|---|
| login A1 + TOTP até o painel | ok (uma tentativa) |
| `eproc_list_processes` | ok, 0 processos (relatório completo, 1 página) |
| `eproc_list_intimacoes` (filas pendentes e prazo aberto) | ok, 0 em todas |
| `eproc_get_counters` | ok, todos os contadores do painel em 0 |
| processo / documento | não verificado: a conta não tem processo no eproc do TJAL |

Nenhuma ciência foi dada, nenhum documento aberto, nenhum dispositivo liberado.

## TJMS 1G: mesma família agora

O "Local eproc certificate login form was not returned" do `tjms-eproc-1g` (27/11) tem causa própria, não a do TJAL: o
conector mandava o TJMS para o formulário local (`_local_certificate_login`), mas a raiz do eproc do TJMS agora
redireciona ao Keycloak (`sso-eproc.tjms.jus.br`, certificado em `certificado-sso-eproc.tjms.jus.br`, botão
`document.location.host`). O TJMS saiu de `LOCAL_CERTIFICATE` e segue o fluxo Keycloak. O TJMG 2G continua com o
formulário local. A exceção que liberava `mtls.tjms.jus.br/priv/login_cert.php` no `require_login_url` saiu junto: a
página de login de 30/11/2026 manda o certificado para `certificado-sso-eproc.tjms.jus.br`, que já é host SSO do próprio
tribunal, e nenhum outro host do TJMS é aceito.

## Revalidação ao vivo (30/11/2026, JURI-35, só leitura, um login por portal)

| Portal | Conta | Contadores | Intimações | Processos | Audiências |
|---|---|---|---|---|---|
| `tjal-eproc-1g` | A1 + TOTP `Eproc/TJAL` (Hérica) | ok, 9 itens do painel | ok, 0 nas 5 filas | ok, 0 | ok, 0 |
| `tjms-eproc-1g` | A1 + TOTP `Eproc/TJMS` (Juliana), fluxo Keycloak | ok, 9 itens do painel | ok, 0 nas 5 filas | ok, 3, formato comum (`processNumber`, datas ISO, partes `{pole, role, name}`) | ok, 1, `start` ISO |

Nenhum processo, expediente ou documento foi aberto e nenhuma ciência foi dada.
