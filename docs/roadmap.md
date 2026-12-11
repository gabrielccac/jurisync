# Roadmap do Jurisync (23/11/2026)

Documento único de planejamento. Substituiu os planos, revisões e o backlog antigos, que ficam só no histórico do git.
Referência que continua valendo: `architecture.md`,
`hosted.md`, `performance.md`, `service-layer-design.md` (desenho para depois), `connectors/`.

## Estado atual (conferido no código)

**Um código só, dois modos de uso.**

- **Instalação local**: servidores MCP por stdio (`.mcp.json`) ou `jurisync-http` (`install/serve.py`), credenciais
  no `.env` do escritório. `jurisync-setup export` gera um pacote cifrado com senha; `jurisync-setup import` instala
  na máquina do escritório e testa os logins (`install/setup.py`, `install/credentials_bundle.py`).
  Escritórios com token A3 ficam locais: `customers/<nome>/settings.toml` com `[hosted] mode = "local"` (hoje barbara
  e cinthia). No servidor eles existem só como registro, sem credenciais, usuários nem ferramentas.
- **Servidor hospedado** (`jurisync-hosted`, `src/jurisync/hosted/`): OAuth por escritório, cofre AES-256-GCM por
  escritório, uma URL por conector (`/tribunais/mcp`, `/advbox/mcp`, `/juridiq/mcp`; o `/mcp` antigo está
  descontinuado) com as ferramentas dos conectores do escritório; cada ferramenta só oferece os portais
  em que o escritório tem login. `provision export/apply` monta escritórios a partir de `customers/`. Detalhes em
  `hosted.md`; implantação em `deploy/README.md`.
- **Registro único** (`src/jurisync/registry.py`): a lista de conectores que `install/serve`, `install/setup` e
  `hosted/` leem. Ferramentas de rascunho do PJe (`pje_draft_*`) ficam na máquina do escritório.
  Cada escritório pode desligar as escritas do ADVBOX com `ADVBOX_ALLOW_WRITES=false` e as do
  Juridiq com `JURIDIQ_ALLOW_WRITES=false`.

**Conectores** (`registry.py`): PJe (inclusive PJe-JT/KZ), Eproc, e-SAJ, Projudi, STJ, Tucujuris, JPe, tjnet (Portal do Advogado do TJSE), DJEN, ADVBOX,
Juridiq. Fora do registro: `jurisync-filing` (preparação de protocolo, local). O fluxo de petições e o cliente MindChat
foram para o repositório gabrielccac/peticionamento.

**Bloco de ciência** (`core/ciencia.py`): toda ferramenta que abre ato ou documento devolve `ciencia.estado` =
`nenhuma`, `dada`, `pendente` ou `desconhecida`, com `aviso` em português para repassar ao usuário. Ler pode dar
ciência; o usuário sempre fica sabendo o que a leitura fez. Por sistema, hoje:

- Todos os portais só informam: nenhuma leitura é recusada por ciência pendente (decisão do Gabriel de 30/11/2026,
  JURI-31, que retirou as travas com `acknowledgeCiencia` e `ciencia_on_read`). Quem decide é o agente do cliente,
  com a instrução do usuário; `docs/padroes.md` (seção 4) tem a regra.
- e-SAJ: se o próprio portal pedir a confirmação de recebimento (`receipt_required`), ela ainda é feita no portal.
- STJ: nada ali registra ciência.

**Sessões** (`core/session_pool.py`): uma sessão por (escritório, portal), reaproveitada entre chamadas.
`sessions.run` refaz o login uma vez quando a sessão expira (PJe, Eproc, e-SAJ, Projudi, STJ, Tucujuris, JPe). No
máximo `JURISYNC_MAX_LOGINS` logins ao mesmo tempo; nenhuma recusa faz esperar, e só senha ou código errados gastam
uma cota abaixo do limite de bloqueio do portal, que, esgotada, suspende aquela credencial até ela mudar ou um login
entrar (`core/login_refusals.py`). Só portais configurados para o escritório abrem login (`SessionPool.only`). No
servidor, sessões, clientes ADVBOX, tokens Juridiq e a contagem de recusas guardam a assinatura das credenciais do escritório (`credentials.signature()`): uma troca feita pelo
`jurisync-admin` vale na chamada seguinte, sem reiniciar.
Todo login falho traz um motivo fixo (`core/session_pool.REASONS`) com a explicação em português.

## Portais novos (25 e 30/11)

- Portais novos (25/11): `trt23-1g/2g`, `tjdft-2g`, `tjrs-2g`, `trf6-pje-1g/2g` e `tjba-eproc-1g`
  (`historico/portais-novos-2026-11-25.md`); `Portal.inherited` para processos que vieram de outro tribunal.
- Portais de 30/11 (detalhes em `connectors/`):
  - STJ: listas no formato comum de intimações (`situacao`, `cienciaPendente`), validado com A1 (#57, `stj.md`).
  - JPe (`tjmg-jpe-2g`): login por certificado pela entrada `pe.tjmg.jus.br`, validado ao vivo; o PDPJ segue recusado
    pelo SSO (#55, `jpe.md`).
  - Eproc: `tjal-eproc-1g` (validado ao vivo) e `tjms-eproc-1g` pelo Keycloak; `tjal-eproc-2g` registrado sem ligar
    (host responde 503) (#54, `eproc-tjal.md`); `tjse-1g/2g` pelo Keycloak do TJSE, login visto só com conta sem
    cadastro (#55).
  - Projudi TJRR (`tjrr-1g`) ligado pelo adapter do TJPR (#59, `projudi-tjrr.md`).
  - tjnet, Portal do Advogado do TJSE (`tjse-portaladv`, CPF + senha + CAPTCHA + código por e-mail): **não validado ao
    vivo** (#58, `tjse-portaladv.md`).
  - PJe-JT: `trt4-2g`, `trt9-2g`, `trt11-1g/2g`, `trt14-1g/2g`, `trt21-1g/2g` registrados; o login só foi testado com
    conta sem cadastro (`not_registered`) (#53, `pje-jt-coverage.md`).

## Próximas etapas (em ordem)

1. **Terminar a limpeza**: um só fluxo Keycloak/x509/OTP para PJe, Eproc e Projudi (hoje `pje/auth/sso.py`,
   `eproc/auth.py`/`http_login.py` e `projudi/keycloak.py`); ligar o Projudi TJBA quando houver uma senha válida.
2. **Testar o servidor com escritórios reais**, um de cada vez, com o checklist "Validation per office" de
   `hosted.md`:
   - piloto: victor (comparar com a instância atual "Pje Victor Hugo" por uma semana antes de desligá-la);
   - onda 1, A1 (login sem navegador na maioria): fernanda → herica → anaflavia → denis → wesley → patricia → allan;
   - onda 2, senha + TOTP (mais Chrome no Eproc): eliane, natalia, thaile, joao, kirlia, jean, navarro, elisandra,
     priscila;
   - barbara e cinthia continuam locais (A3).
   Antes da onda 1: teste de IP de datacenter por sistema, `JURISYNC_REQUIRE_TOKEN_RESOURCE=1` depois de testar o
   login no Claude e no ChatGPT, termo de custódia do A1 e das senhas (LGPD).
3. **Depois: camada de serviço** (desenho em `service-layer-design.md`): medição de uso por chamada (requisições,
   logins, origem), cache das leituras ao vivo com single-flight, read model por escritório + sincronização (DJEN,
   contadores, caixa, processos ativos), ferramentas de fluxo (`jurisync_whats_new`, `jurisync_agenda`,
   `jurisync_process_overview`), API HTTP para a página do escritório e relatórios. Começa com uns 5 escritórios no
   servidor.

## Pendências conhecidas

Do antigo backlog e dos planos antigos, ainda abertas e não cobertas acima:

- **Página do escritório** (cadastro self-service de senha, TOTP/QR, A1): `hosted/access.py` só lê o A1 e o estado por portal; o cadastro e a tela
  não existem. Até lá, troca de credencial = novo pacote + `secrets import-bundle --check`.
- **Servidor**: pedidos de login OAuth em memória (um processo só); chave-mestra única (KMS/chaves por escritório e
  rotação); papéis de usuário (admin/membro), convites, 2FA no login do Jurisync; aviso quando o refresh de uma rotina
  agendada falha; limites por escritório; ambiente de homologação.
- **Arquivos para o cliente remoto**: documentos salvos (`save=true`, downloads ADVBOX) ficam no servidor; falta
  devolver como `resource_link` ou link assinado.
- **PJe Expedientes e Push**: detectar expedientes novos entre execuções (guardar `expedienteId` vistos); filtros de
  órgão julgador e prioridade; ler os prefixos dos outros buckets num perfil com itens. Push continua só leitura.
- **Eproc**: fixtures revisadas de PJe e Eproc dos mesmos tipos de processo; paginação além da página 0, documentos
  restritos e PDFs escaneados conferidos ao vivo.
- **Sem conector ainda**: Meu INSS/GERID (navegador + CAPTCHA), Jurichat.
- **Decisões em aberto**: onde roda a instância atual do Victor (e do Fabrício, hoje fora do ar) e provedor/domínio
  da VM de produção.
- **Instalação local**: `jurisync-http` exposto só com caminho secreto (sem OAuth).

## Decisões tomadas

- Configuração na instalação, não em tempo de execução: escolhas como o perfil TOTP são mapeadas uma vez no setup e
  gravadas no `.env`; nada de adivinhar no login.
- Escritórios com A3 ficam na instalação local (`[hosted] mode = "local"`); o servidor guarda só o registro.
- Ciência: o usuário é sempre informado pelo bloco `ciencia`; ler pode dar ciência. Nunca ciência automática
  silenciosa.
- Uma branch base, `main` (mais `feat/hosted-rollout` no remoto); nada de branch por cliente ou por portal.
- Sem microserviços, Celery/Redis ou Postgres por enquanto: um processo, SQLite por escritório quando houver store.
- Sem sincronizar ADVBOX/Juridiq nem históricos inteiros; sem guardar texto de documento antes da ciência.
