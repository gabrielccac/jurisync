# Jurisync

MCP connectors that let LLM agents read Brazilian court portals (PJe, Eproc,
e-SAJ, Projudi, STJ, Tucujuris, JPe, the TJSE Portal do Advogado and DJEN) and work with legal management tools (Juridiq, ADVBOX), plus the
customer workflows and agent skills built on them. Everything is Python.

Connectors supply evidence and mechanics; legal judgment stays with the calling
agent and its customer skill. Writes are off unless explicitly enabled per
connector.

## Layout

```text
src/jurisync/
  portals.py            Registry of every court deployment (system, tribunal, instance, host, login)
  core/                 Shared plumbing
    mcp.py              Server runner, .env loading, safe tool errors, read-only annotations
    session_pool.py     In-memory authenticated sessions, one per portal
    totp.py             Authenticator exports / otpauth URIs / QR images → TOTP codes
    pdf.py              PDF text + metadata (pdf-inspector), safe download paths
    document_text.py    HTML/PDF text with access-denied and expired-session detection
    redaction.py        Strip tokens and raw URLs from results and logs
    http.py             URL guard, redirect follower, request conventions, request logging
    certificate.py      A1 certificate: load the .p12 (file or vault bytes), PEM pair for mutual TLS
    documents.py        Document-read limits (5 per call, 10 MB), id validation, bounded streaming
    documents_dir.py    Shared documents folder: saved files and saved subfolders (tenant-scoped)
    runs.py             Where a filing run lives, for the filing workflow and the portal that files it
    word_to_pdf.py      DOC/DOCX → PDF through headless LibreOffice
  connectors/           One folder per system; each has a server.py MCP entry point
    projudi/            TJGO (A1 over mutual TLS), TJPR and TJRR (Keycloak, CPF + password + TOTP) and TJAM (local form):
                        lawyer's desk lists, process, documents. base.py holds the shared plumbing; one adapter per
                        Projudi generation (tjgo.py, tjpr.py for TJPR/TJRR, tjam.py; tjba.py for TJBA, still wired=False)
    stj/                STJ Central do Processo Eletrônico (A1 over mutual TLS, REST): processes, process, documents, DJe
    esaj/               e-SAJ TJSP, TJMS, TJAL, TJAM (CAS: A1 certificate or CPF + password): panel lists, process, documents
    tucujuris/          Tucujuris TJAP (OAB + password + TOTP, REST): processes, process, comunicações, files
    jpe/                JPe/Themis, TJMG 2nd instance (A1 certificate, own login or PDPJ): comunicações, processes, documents
    tjnet/              TJSE Portal do Advogado (CPF + password + CAPTCHA + e-mailed code): panel, intimações and processes
    pje/                Every PJe deployment in portals.py (TRFs, TJs, the PJe 1.x host trf5-legacy, and TRTs/TST through PJe-JT, kz.py): one search flow for every deployment, documents,
                        Expedientes panel inboxes (inbox.py), Push registry, TRF5 draft filing; jsf.py holds the shared JSF mechanics
                        (auth/ holds SSO, A1 certificate, session cache)
    eproc/              TRF2, TRF4, TRF6, TNU and the state courts on Eproc (list in portals.py): notice queues, process, documents (A1 certificate or Selenium login)
    djen/               Public DJEN/Comunica search, certidão text, JFPE deadline calendar
    juridiq/            Juridiq REST API
    advbox/             ADVBOX web session: customers, lawsuits, activities, files, tasks
  workflows/
    publications/       Juridiq publication → task pipeline and evidence validation
    filing/             Profile-driven filing prep (a folder of pulled documents → payload) and its MCP server; where the
                        documents come from is each office's connector tools, never this module. The portal side of a
                        filing lives in the portal's connector (pje/filing for TRF5)
  install/              setup, credential bundles, skills sync, local HTTP serving
customers/
  jean/                 Juridiq publication triage: profile, skill, notes
  victor/               DJEN → ADVBOX routing skill, TRF5 filing prep
  elisandra/            DJEN → eproc intimações skill (TRF4 SC/RS, TJRS), task drafts for approval
  wesley/               PJe (TRF1, TRF3, TRF5) and Eproc (TRF4) access on the A1 certificate
cli/                    Diagnostics: juridiq_read, eproc_portal_smoke
tests/                  Offline tests mirroring src/ and customers/
docs/                   Architecture, publication workflow, connector references
```

## Setup

Python 3.12+ and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

```bash
cp .env.example .env
```

Fill in only the connectors you use; `.env.example` documents every variable.

```bash
cp .mcp.json.example .mcp.json
```

Claude Code picks up `.mcp.json` from the project root. The file is gitignored, so each machine keeps its own copy;
the versioned `.mcp.json.example` runs every server as `uv run --project <checkout> python -m <module>`, which
works on Windows, Linux and macOS, and loads `.env` on startup. The checkout's `.env` holds machine settings (paths,
timeouts, `JURISYNC_*`) and, to work as one office, the line `JURISYNC_CUSTOMER=<name>`; the office's logins go in
`customers/<name>/.env` (from `customers/<name>/.env.example`). Every server then reads `customers/<name>/.env` and
`customers/<name>/portals.toml`. An office never reads another account's logins: with a customer selected, the
checkout's `.env` gives machine settings only, even when it names the office, and a portal whose credentials are not
in `customers/<name>/.env` shows as missing. Only an installed office's own file outside the checkout
(`~/.config/jurisync/.env`, written by `jurisync-setup import` with `JURISYNC_CUSTOMER=<name>` inside) holds its
logins. Restart Claude Code (or reload MCP servers) after changing `.env`.

**Migrating a checkout that kept an office's logins in the root `.env`.** Since JURI-42 those lines are ignored:
the server log, the `login_missing` error of a portal and `jurisync-setup check-customer <name>` name the ignored
variables (names only) and the command below. It moves the lines the office's `portals.toml` declares to
`customers/<name>/.env`, leaves machine settings and everything else in place, backs up both files first
(`.env.bak-<date>`, gitignored), prints no value and does nothing on a second run. It refuses a file that does not
say `JURISYNC_CUSTOMER=<name>`, since such a file may hold another person's logins, unless you confirm with
`--sao-deste-escritorio`. An installed office (`jurisync-setup import`, logins in `~/.config/jurisync/.env`) needs
nothing.

```bash
uv run jurisync-setup check-customer <name>
uv run jurisync-setup mover-credenciais <name>            # or --arquivo <path of the shared .env>
```

## Installing on another machine (Claude and Codex)

Needs [`uv`](https://docs.astral.sh/uv/) and read access to the (private) GitHub repository.

```bash
uv tool install git+https://github.com/gabrielccac/jurisync
```

This installs one command per server (`jurisync-pje`, `jurisync-advbox`, `jurisync-djen`, `jurisync-eproc`,
`jurisync-juridiq`, `jurisync-filing`), `jurisync-http` and `jurisync-setup`.

**Customer skills from GitHub.** `jurisync-setup skills --customer <name>` clones the
repository into `~/jurisync-src` (or fast-forwards it) on the branch the package was installed from, links each
`customers/<name>/skills/<skill>` into `~/.claude/skills` for Claude Code, and writes `<skill>.zip` to Downloads
for upload in Cowork, only when the skill changed. Running it again is the update; it stops instead of overwriting
when the clone has local edits or commits.

**Customer credentials without editing files.** The operator exports a customer's logins into one encrypted
bundle and the customer's machine imports it:

```bash
jurisync-setup export --customer elisandra --out elisandra.jurisync   # prints a one-use passphrase
jurisync-setup import elisandra.jurisync                              # passphrase is typed on a local page
```

The bundle carries the portal logins, authenticator exports, certificate files (A1 `.p12`) and the variables
declared in the customer's `portals.toml` (`[env]` for ADVBOX, CPF and API keys). `import` writes
`~/.config/jurisync/.env` and `~/.config/jurisync/files/` with owner-only permissions, tests each login
(`eproc`, `pje`, `advbox`) and registers the servers with Claude Desktop and Claude Code. Send the file and the
passphrase over different channels.

**Installing on an office's machine (local mode).** For an office whose `settings.toml` says `[hosted] mode =
"local"`. The operator exports the bundle (above), gives the office's GitHub account read access to the repository, and
sends the `.jurisync` file and its passphrase over different channels. On the office's machine, Claude (Claude Code or
the Code tab of Claude Desktop) does the install: Git and `uv` if missing (`winget` on Windows, `xcode-select
--install` on macOS, which must be Apple Silicon), `uv tool install` as above, `jurisync-setup import <file>`, then
`jurisync-setup skills --customer <name>` when the office has skills. Rules to give it: stop at the first error; never
print `~/.config/jurisync/.env`, `~/.config/jurisync/files/` or the bundle; the passphrase is typed only on the local
page `import` opens, never in the chat; run each login once (repeated attempts can lock the account), and never two
Eproc logins in parallel.

Machine details the install needs:

- **Windows, before anything is installed with `uv`:** set three permanent user variables, because the Claude app
  redirects what is written under AppData and `uv` breaks there: `UV_PYTHON_INSTALL_DIR`, `UV_TOOL_DIR` and
  `UV_CACHE_DIR`, pointing to `%USERPROFILE%\.local\share\uv\python`, `...\tools` and `...\cache` (for example
  `[Environment]::SetEnvironmentVariable("UV_TOOL_DIR", "$env:USERPROFILE\.local\share\uv\tools", "User")`), and set
  them in the current session too.
- **Chrome:** the browser logins (Eproc TRF6 and TJMG, for example) and HTML-to-PDF need Google Chrome. On macOS and
  Windows add `JURISYNC_CHROME_PATH="<chrome executable>"` to `~/.config/jurisync/.env` (`/Applications/Google
  Chrome.app/Contents/MacOS/Google Chrome`, `C:\Program Files\Google\Chrome\Application\chrome.exe`).
- **A3 token:** the token's own program (driver) must be installed and the token plugged in. Find its PKCS#11 library:
  SafeSign / G&D StarSign `/Applications/tokenadmin.app/Contents/Frameworks/libaetpkss.dylib`,
  `C:\Windows\System32\aetpkss1.dll` or `/usr/lib/libaetpkss.so`; SafeNet eToken `/usr/local/lib/libeTPkcs11.dylib`,
  `C:\Windows\System32\eTPKCS11.dll` or `/usr/lib/libeTPkcs11.so`; another maker, the `.dylib`/`.dll`/`.so` its
  program installed. Before `import`, check that Jurisync sees the token without the PIN: the installed Python
  (`~/.local/share/uv/tools/jurisync/bin/python`, on Windows `...\tools\jurisync\Scripts\python.exe`) with
  `-m jurisync.connectors.pje.auth.a3 check` and `PJE_A3_MODULE` set to that path (never `--sign`). Run `import` with
  the same variable, then add `PJE_A3_MODULE="<library path>"` to `~/.config/jurisync/.env`.
- **Updating:** `uv tool install --force --python 3.12 "git+https://github.com/gabrielccac/jurisync@main"`, then fully
  quit and reopen Claude. Do not run `jurisync-setup import` again: the credentials are already installed.

**Where the credentials go.** One shared file, `~/.config/jurisync/.env`, in the same `KEY=value` format as
`.env.example`. Servers read it when they start, so restart them after editing. Variables already set in the
environment win over the file; `JURISYNC_ENV_FILE` points to a different file.

**Claude** (stdio): register the commands, with no credentials in the command:

```bash
claude mcp add pje -- jurisync-pje
claude mcp add advbox -- jurisync-advbox
```

**Codex CLI** (stdio, local, same commands as Claude):

```bash
codex mcp add pje -- jurisync-pje
codex mcp add advbox -- jurisync-advbox
```

This writes `[mcp_servers.pje]` and `[mcp_servers.advbox]` to `~/.codex/config.toml`. The servers start in about
1.3 s, inside Codex's default 10 s startup limit (`startup_timeout_sec` raises it).

**ChatGPT app** (web/desktop; only for when Codex or Claude cannot be used): its custom connectors reach only
public HTTPS, not local programs, so serve the servers over HTTP from one process and expose it through a tunnel.

```bash
cloudflared tunnel --url http://127.0.0.1:8000         # prints https://<name>.trycloudflare.com
jurisync-http pje advbox --public-host <name>.trycloudflare.com
```

`jurisync-http` answers only to this machine (`Host`/`Origin` checked against DNS rebinding) and to the host given in
`--public-host`. With `--public-host` (or `--host` set to a LAN address; 0.0.0.0 needs `--public-host`) every URL
starts with a secret path, printed
at start: `https://<name>.trycloudflare.com/<secret>/pje/mcp`. Add one custom connector per server in ChatGPT's
developer mode with that URL, with no authentication; set `JURISYNC_HTTP_SECRET` (24+ letters, digits, `-` or `_`) to
keep the same URL across restarts. **This is for local tests only**: whoever has the full URL calls the tools with
the machine's credentials, so keep it private and stop the tunnel when you finish. One server alone also runs with
`jurisync-pje --http --port 8000` (same `--public-host`). Mutable state (ADVBOX session, downloads) lives in `~/.local/share/jurisync/`
for an installed package and beside the code in a checkout.

## Connectors

`*` marks tools that write (locally or remotely).

| Server | Tools | Login | Writes |
|---|---|---|---|
| `pje` | `pje_get_process`, `pje_get_counters`, `pje_list_intimacoes`, `pje_list_audiencias`, `pje_list_watched_processes`, `pje_list_processes`, `pje_get_draft`, `pje_search_pending_drafts`, `pje_fill_draft`* | The `method` the customer's `portals.toml` declares for the portal: `certificate_totp` (A1 certificate; the SSO asks for TOTP only when it requires one) or `password_totp` (password + TOTP); the A3 token with `<PREFIX>_AUTH=a3` or `PJE_AUTH=a3`. Without a customer profile, the registry's default: password + TOTP (A1 with `<PREFIX>_CERT=true`), A1 + TOTP on TRF5 and the TRTs | `PJE_ALLOW_DRAFT_WRITES=true` (drafts only; never protocols) |
| `filing` | `filing_profiles`, `filing_subjects`, `filing_prepare`*, `filing_review`, `filing_finalize`* (every tool that needs one takes a `profile` name; a profile is `customers/<name>/filing-profile.json`) | none: it prepares a folder of documents the agent pulled with the office's own connector (ADVBOX: `advbox_save_folder`) | local run files under `JURISYNC_FILING_DIR`; Jev (outside classifier) off unless `useJev` |
| `eproc` | `eproc_list_intimacoes`, `eproc_get_counters`, `eproc_list_audiencias`, `eproc_list_processes`, `eproc_search_processes`, `eproc_list_mensagens`, `eproc_list_paradas`, `eproc_list_peticoes_preparadas`, `eproc_list_custas`, `eproc_get_process` (argument `portal`: the Eproc portals of `portals.py` the office has a login for) | The declared `method`: `browser_totp` (browser login + TOTP) or `certificate_totp`/`certificate_mtls` (A1 certificate); the A3 token with `<PREFIX>_AUTH=a3` or `EPROC_AUTH=a3`. Without a profile, browser login unless `<PREFIX>_CERT=true`; once per portal | none |
| `projudi` | `projudi_list_intimacoes`, `projudi_list_audiencias`, `projudi_list_processes`, `projudi_list_movimentacoes`, `projudi_get_process`, `projudi_list_documents`, `projudi_read_documents`, `projudi_download_document` (argument `portal`: `tjgo-1g`, `tjpr-projudi-1g`, `tjrr-1g`, `tjam-1g`) | TJGO: A1 certificate over mutual TLS (`PJE_A1_P12`/`PJE_A1_PIN`, or `PROJUDI_A1_*`); TJPR and TJRR: CPF + password + TOTP on the court's Keycloak; TJAM: login + password on the local form | none |
| `stj` | `stj_get_counters`, `stj_list_intimacoes`, `stj_list_processes`, `stj_get_process`, `stj_read_documents`, `stj_download_document`*, `stj_list_publicacoes` (STJ notices come from `djen`, tribunal STJ) | A1 e-CPF over mutual TLS, no TOTP (`STJ_A1_P12`/`STJ_A1_PIN`, else `PJE_A1_*`); the lawyer must already be registered in the CPE | none toward the STJ (endpoints that write are refused) |
| `esaj` | `esaj_get_session`, `esaj_list_messages`, `esaj_list_intimacoes`, `esaj_list_tasks`, `esaj_list_audiencias`, `esaj_list_processes`, `esaj_get_process`, `esaj_list_documents`, `esaj_read_document`, `esaj_download_document`* (argument `portal`: `tjsp-esaj`, `tjms-esaj`, `tjal-esaj`, `tjam-esaj`) | CAS login: A1 certificate (`certificate_challenge`) or CPF + password | none toward the portal |
| `tucujuris` | `tucujuris_list_processes`, `tucujuris_list_intimacoes`, `tucujuris_get_process`, `tucujuris_list_documents`, `tucujuris_read_documents`, `tucujuris_download_document`* | OAB + password + TOTP | none toward the portal (the route that marks a comunicação read is refused) |
| `jpe` | `jpe_get_counters`, `jpe_list_intimacoes`, `jpe_list_processes`, `jpe_get_process`, `jpe_read_documents`, `jpe_download_document`* | A1 certificate signing the page's challenge (`certificate_challenge`, validated), the JPe's own login + password, or PDPJ (refused by the SSO since 19/11/2026) | none toward the portal |
| `tjnet` | `tjnet_get_panel`, `tjnet_list_intimacoes`, `tjnet_list_processes`, `tjnet_verify_login_code` (portal `tjse-portaladv`; not validated live yet) | CPF + password + image CAPTCHA, then a code mailed to the lawyer (`password_email`) | none: lists only, nothing is opened |
| `djen` | `djen_search_comunicacoes`, `djen_read_certidao`, `djen_calculate_deadline` | public | none |
| `juridiq` | 18 read tools (publications, lawsuits, movements, events, tasks, templates, users, tags) + 8 write tools* | email + password, bearer token cached | write tools registered only with `JURIDIQ_ALLOW_WRITES=true` |
| `advbox` | 12 read tools (customers, lawsuits, activities, intimações via `advbox_list_publicacoes`, members, workflows, reports, files) + downloads* + `advbox_save_folder`* (a folder into the shared documents folder, for filing) + `advbox_create_task`*, `advbox_complete_task`*, `advbox_delete_task`* | email + password + approved device | `ADVBOX_ALLOW_WRITES=true` |

Long-running servers keep each portal's authenticated session in memory, so
only the first call logs in; later calls reuse it until it expires.

## Customers

Each customer folder owns its policy: skills, profiles, workflows, and notes.
Shared code never imports from `customers/`.

- **Jean** — Juridiq publication triage skill.
- **Victor** — DJEN → ADVBOX task routing skill; TRF5 initial-filing preparation
  (`python -m jurisync.workflows.filing --help`, profile `victor`).

Add a customer by copying `customers/_template/` to `customers/<name>/` and following its README: `portals.toml`
(login method and variable names per portal; the declared `method` is the login the connectors use, whatever else the
`.env` holds), `settings.toml`, `.env.example` and a README. `jurisync-setup
check-customer <name>` checks the folder without reading secrets, and the test suite runs the same check on every
folder. Skills go under `skills/`; `jurisync-setup skills --customer <name>` installs them for Claude Code.

## Command line

```bash
.venv/bin/python -m jurisync.connectors.pje.process --portal trf1-1g --process-number 1000001-00.2023.4.01.3400
```

```bash
.venv/bin/python -m jurisync.connectors.eproc.client processes --portal trf6-1g
.venv/bin/python -m jurisync.connectors.eproc.client process --portal trf4-1g-sc --process-number 5000002-00.2026.4.04.7220
```

```bash
.venv/bin/python -m jurisync.connectors.djen.client --numero-oab 14663 --uf-oab PB --inicio 2026-10-01 --fim 2026-10-02 --normalized
```

```bash
.venv/bin/python cli/juridiq_read.py --path /user/me
```

## Development

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check .
```

Tests are offline and need no credentials. Live checks against real portals are
manual and read-only.

## Docs

- [Architecture](docs/architecture.md) — boundaries, sessions, safety rules
- [Connector references](docs/connectors/) — endpoints, TRF5 filing, one note per portal family
- [Roadmap](docs/roadmap.md)
