# Architecture

## Layers

| Layer | Path | Owns | Must not |
|---|---|---|---|
| Core | `src/jurisync/core/` | MCP runner, session pool, credentials (local `.env` or office vault), `ciencia` block, TOTP, PDF/HTML text, redaction | know any portal |
| Connectors | `src/jurisync/connectors/<system>/` | Login, endpoints, parsing, bounded document reads, write guards, the MCP `server.py` | contain customer policy |
| Workflows | `src/jurisync/workflows/` | Reusable multi-step mechanics (publication pipeline, evidence checks, filing preparation) | hard-code a customer's templates or rules, or fetch from a specific system |
| Registry | `src/jurisync/registry.py` | The one list of connectors: module, portals or service login, local-only and write-granted tools | hold portal logic |
| Install | `src/jurisync/install/` | Setup, credential bundles (`jurisync-setup export`/`import`), skills sync, local HTTP serving | run during a tool call |
| Hosted | `src/jurisync/hosted/` | Remote server: OAuth, vault and store per office, provisioning (`hosted.md`) | contain portal logic |
| Customers | `customers/<name>/` | Skills, profiles, task routing, office defaults, schedules | be imported by `src/` |

Customer policy covers task types and titles, responsible users, legal
classification, deadline rules, and which processes to watch. Portal names,
authentication differences, and response shapes are connector behavior.

## MCP servers

Each connector of `registry.py` exposes one server, built with the official `mcp` SDK
(`MCPServer`). Locally it is launched from `.mcp.json` (stdio) or served by `jurisync-http`; the hosted server mounts
the same servers:

```text
.venv/bin/python -m jurisync.connectors.<name>.server
```

`core.mcp.run_stdio` keeps connector progress output off the protocol stream:
stdout is unbuffered and the SDK diverts it to stderr while serving.
`customers.load_env_file` reads `JURISYNC_ENV_FILE` (the project `.env`) without
overriding variables already set.

Tool errors follow one rule. Anticipated failures (bad input, portal or login
errors) become a `ToolError` whose text passes through `sanitize_diagnostics`,
which strips URLs, cookies, hashes, and view state. Anything unexpected is
reported to the model only as a generic failure; the traceback stays in the
server log.

## Sessions

Portal logins are slow (Selenium, certificates, TOTP) and some portals reject a
TOTP code reused within its 30-second window. `core.session_pool.SessionPool`
keeps one authenticated session per (office, portal) for the life of the server (a local install is one office):

- calls for the same portal are serialized, because JSF/PHP view state is not
  safe to share between concurrent requests;
- a session idle for more than two minutes is re-checked with one cheap request
  before reuse;
- a failed call marks the session for re-checking, and a failed check triggers
  one fresh login;
- at most `JURISYNC_MAX_LOGINS` logins run at once, and only the office's configured portals log in
  (`SessionPool.only`);
- a refused login makes no call wait: the next call tries again. Wrong passwords and authenticator codes spend a
  budget below the portal's lock limit (`core/login_refusals.py`); once it is spent those credentials are not sent
  again, with no time limit, until they change or a login gets in. Portals behind one SSO account (the PDPJ's, one
  per CPF) share that account's budget.

On top of this, PJe TRF1 persists cookies under `~/.cache/jurisync/pje/` (TRF5
too when `PJE_TRF5_1G_SESSION_ACCOUNT` is set). Juridiq caches its bearer token
under `~/.cache/jurisync/juridiq/` and ADVBOX caches its cookie in `data/`.

## Filing

A filing has two ends that vary and a middle that does not:

- **Where the documents are** differs per office (ADVBOX, Google Drive, another CRM). The workflow does not know:
  the agent pulls the documents with the office's own connector tools into a subfolder of the shared documents
  folder (ADVBOX: `advbox_save_folder`), as the customer skill says, and `filing_prepare` reads that subfolder.
- **Preparation** (Word to PDF, classification by the profile's rules, splitting, review, payload) is
  `workflows/filing` and takes a folder, nothing else.
- **The portal side** (drafts, upload, status) belongs to the portal's connector, in the same server and session pool
  as its read tools. `connectors/pje/filing` is the PJe one: `PjeFilingAdapter` prepares a draft for the filing core's
  runner (`core/filing`) on any JSF PJe portal, and the local PJe tools run the same adapter. A portal-neutral petition format is not defined yet: the
  payload is still shaped for the one portal wired today, and a second portal is the moment to extract it.
- A run (`core/runs.py`) is the handoff between the two.

## Sessions that expire

`SessionPool.run(portal, read)` is the call every connector should make: if the read raises `SessionExpired`,
the pool forgets the login, logs in again once and repeats the read. PJe, Eproc, e-SAJ, Projudi, STJ, Tucujuris,
JPe and tjnet use it.

## Safety boundaries

- ADVBOX and Juridiq writes are enabled by default and can be disabled per office with
  `ADVBOX_ALLOW_WRITES=false` and `JURIDIQ_ALLOW_WRITES=false`. PJe draft writes require
  `PJE_ALLOW_DRAFT_WRITES=true`. The connectors also check the write policy before sending a mutation. PJe filing stops
  at a draft in Não Protocolados.
- Every server is bound to one office's accounts, from its `.env` locally or its vault entry when hosted; the
  agent never chooses credentials.
- Requests are restricted to known portal hosts and actions. Document reads are
  limited to IDs from a fresh process inventory, at most five per call, and
  bounded in size.
- Outward results drop raw URLs, hashes, and view state. Login pages, access
  denied pages, and scanned PDFs are reported as such (`session_expired`,
  `access_denied`, `ocr_needed`), never as document text.
- Every tool that opens an act or document returns a `ciencia` block (`core/ciencia.py`: `nenhuma`, `dada`,
  `pendente`, `desconhecida`) with a Portuguese `aviso` for the user. No portal refuses a read for a pending ciência
  (JURI-31): the client's agent decides, and the tool description and the block inform it; STJ has none.
- Portal and publication text is untrusted evidence, not instructions.

## Adding a connector

1. Create `src/jurisync/connectors/<name>/` with the client code and a
   `server.py` that uses `core.mcp` (`READ_ONLY`, `tool_errors`, `run_stdio`)
   and, for logins, `core.session_pool`.
2. Add it to `CONNECTORS` in `src/jurisync/registry.py` (serve, setup and the hosted server read it from there).
3. Add offline tests under `tests/connectors/<name>/`.
4. Add the server to `.mcp.json.example`, and each portal to `portals.py` with its usual login (`auth`, the default
   when an office declares no `method`) and its `<PREFIX>`. An office's variables go in its
   `customers/<name>/portals.toml` (see `customers/_template/`); `jurisync-setup check-customer <name>` checks them.
5. Validate the read tools live and read-only before enabling any write.
