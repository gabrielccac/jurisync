# Hosted server

One remote MCP server for several offices. A caller (Claude, ChatGPT) signs in with OAuth as a user of one office
(tenant); every tool call then runs with that office's portal credentials, read from an encrypted vault on the server.
Local installs read per-office settings through their environment.

Connectors served to offices: every connector of `src/jurisync/registry.py` (PJe, Eproc, e-SAJ, Projudi, STJ,
Tucujuris, JPe, tjnet (TJSE Portal do Advogado), DJEN, ADVBOX and Juridiq); `hosted/app.py`, `provision.py`, `cli.py` and `access.py` read that list.
The PJe draft tools (`local_only_tools`) stay on the office's computer. ADVBOX write tools are listed and callable by
default. An office can hide them and block calls with `ADVBOX_ALLOW_WRITES=false`. Juridiq writes are
also on by default and `JURIDIQ_ALLOW_WRITES=false` turns them off. The hosted server reads each setting from the office's
vault entry or its profile's `[env].set`. An absent or empty setting uses the connector's default.
A court connector can declare `write_grant` and `write_tools` in the registry to gate its writes on `/tribunais/mcp`.
The separate hosted filing workflow has its own office opt-in and per-user grants below.

Deployment (VPS install, systemd, HTTPS, backups, smoke test): `deploy/README.md`.

**OAuth upgrade.** The SQLite migration revokes all authorization codes, access tokens and refresh tokens issued by
the previous schema. Each MCP client must sign in again once. Existing offices, user accounts and client registrations
are kept. The migration rebuilds the database with `VACUUM` and truncates the WAL to remove plaintext legacy codes.
If another reader prevents the checkpoint, close it and retry the migration before starting the service.

Connectors an office adds in Claude or ChatGPT (`registry.endpoints`, also in each office's `plan.json`):

| Connector | URL | Serves |
|---|---|---|
| Jurisync Tribunais | `https://<host>/tribunais/mcp` | Every court system the office has (PJe incl. PJe-JT, Eproc, e-SAJ, Projudi, STJ, JPe, Tucujuris) and DJEN: the connectors with `group="tribunais"` in the registry. |
| Jurisync ADVBOX | `https://<host>/advbox/mcp` | ADVBOX, for an office that uses it. |
| Jurisync Juridiq | `https://<host>/juridiq/mcp` | Juridiq, for an office that uses it. A future management system (CRM, ...) gets its own `/<name>/mcp` the same way. |
| Jurisync Protocolo | `https://<host>/protocolo/mcp` | Petições and juntadas in existing processes, for offices with the feature enabled. |

Each URL lists only the systems enabled for the office and, per system, only its portals (tool names start with their
system). `https://<host>/mcp` (every connector at one URL) is **deprecated**: it keeps working for the offices that
added it (Victor), but new offices get the URLs above. The per-system court URLs (`/pje/mcp`, `/eproc/mcp`, ...) also
stay for older setups.

## Pieces

| Piece | Path | Role |
|---|---|---|
| Credential scope | `src/jurisync/core/credentials.py` | Where connectors read accounts. Hosted: the tenant's values only, never the server environment. Local: `os.environ`. Files (A1) are bytes in memory. |
| Session pool | `src/jurisync/core/session_pool.py` | One portal login per `(tenant, portal)`. |
| Vault | `src/jurisync/hosted/vault.py` | One AES-256-GCM file per tenant; the tenant and key version are authenticated; keys are supplied in `JURISYNC_VAULT_KEY`. |
| Store | `src/jurisync/hosted/store.py` | SQLite: tenants, users (scrypt passwords), OAuth clients, pending sign-ins, and hashes of authorization codes and tokens. |
| OAuth | `src/jurisync/hosted/oauth.py` | The SDK's `OAuthAuthorizationServerProvider`: dynamic client registration, PKCE, a sign-in page, rotating refresh tokens. |
| App | `src/jurisync/hosted/app.py` | OAuth endpoints at the root; `/tribunais/mcp`, `/<connector>/mcp` and the deprecated `/mcp` behind a bearer token; `TenantGate` opens the tenant's credential scope per request; `Office` lists and calls only the office's connectors and records each call. |
| CLI | `src/jurisync/hosted/cli.py` | `jurisync-hosted`: init, tenants, vault import, users, call log, serve. |
| Provisioning | `src/jurisync/hosted/provision.py` | `provision export` (our machine: plan + sealed bundle per office from `customers/`), `provision apply` (server: tenants, vault, profiles, users). |

## Request flow

1. The client calls `/tribunais/mcp` (or another endpoint) without a token, gets `401` with the protected resource metadata URL, discovers the
   authorization server, registers itself and sends the user to `/authorize`. Registration accepts redirect URIs only
   on Claude's and ChatGPT's hosts (https), on localhost, or on an https host listed in `JURISYNC_OAUTH_REDIRECT_HOSTS`
   (comma separated; the sign-in page still warns about those). Any other client is refused, also one registered before.
2. `/authorize` parks the request in SQLite for ten minutes and redirects to `/login`. The browser keeps a cookie
   tied to that request. The store keeps the state, PKCE challenge and any password-verified login step, with hashes
   of the request ID and cookie. A sign-in can continue after a restart or on another worker that uses the same store.
   Completing it checks the current callback allowlist, then verifies the account, office and password hash in the
   same transaction that consumes the request and issues the code. Any user may tick "Quero trocar minha senha"
   to set a new password during sign-in. A password change, user removal or office move revokes the user's
   verified requests, unused codes and tokens in the same transaction as the update. `/register` takes 60
   requests per address in 15 minutes, then answers 429 and logs `registration limit reached for address ...` in the
   journal (Claude and ChatGPT register from a few addresses of their own, so an onboarding wave shows there first).
3. `/token` exchanges an unexpired code (PKCE checked by the SDK) for a one-hour access token and a 30-day refresh
   token. The code lasts five minutes and its redemption and both token inserts share a transaction, so two workers
   can redeem it only once, and only while the user still belongs to the code's office. The store clears expired
   OAuth state at startup and during regular housekeeping.
   A refresh token rotates on use; a rotated one presented again is refused. More than
   `JURISYNC_REFRESH_REUSE_GRACE_SECONDS` (120) after its rotation, the office's history also gets one
   `refresh token reutilizado` line (client, seconds since the rotation; never the token) and the journal a warning.
   Only with `JURISYNC_REVOKE_REFRESH_REUSE=1` is every token of that sign-in revoked as well: it is off until the
   audit shows how Claude and ChatGPT behave in production (a client that retries late, or several workers sharing
   one token, would otherwise lose the whole connection). A refresh is refused once the user was removed or belongs to
   another office. Rotation and issuance share a transaction so that a concurrent revocation also ends the new pair.
4. On each MCP request the OAuth verifier checks that the user still exists and belongs to the office the token was
   issued for. `TenantGate` checks the tenant still exists and the token was
   issued for this resource (a token for `/tribunais/mcp` works only there, one for `/advbox/mcp` only there), then
   opens `credentials.scope(tenant, vault values)`. A URL answers 403 when none of its connectors is enabled for the
   tenant; `tools/list` shows only the enabled connectors' tools and a call to another one returns an error.
   A tool's `portal` choices are only the portals the office has a login for (the connector's `configured_portals()`
   in the office's scope); a call naming another portal is refused, and a connector with no portal configured is not
   listed for the office. In `tools/list` the `portal` field is a plain string, with no enum; the office's portal keys are
   said once, by system, in the instructions of `initialize`, together with the rules the tool descriptions only
   name (ciência, lists, dates). A wrong key answers `[invalid_input]` with the keys that tool takes for the office. `/healthz` answers `{"ok": true}` without a token.
5. The SDK carries that context into the tool call (including the worker thread of a sync tool). The connector logs
   in with the tenant's A1 and TOTP; the session pool keeps that login apart from other tenants.
6. Every tool call, on any URL, writes one row to the store: office, user, connector, tool, ok or error type,
   duration. Arguments and results are never stored; rows older than 90 days are purged.

## Isolation guarantees

- A tenant scope reads only its own values: a name it lacks is empty, so the server's or another office's credentials
  are never used as a fallback.
- Sessions, cookie caches (identity includes the tenant; the tjnet one lives in `tenants/<id>/`), saved documents
  (`<documents>/tenants/<id>`) and filing runs (`<filings>/tenants/<id>`) are per tenant.
- MCP sessions are bound to the token's principal by the SDK, so one office cannot resume another's session.
- The vault decrypts per request and the A1 file (`.p12`) is never written to disk on the server. A mutual-TLS
  handshake (Eproc by certificate, Projudi TJGO, STJ) needs the key as a file: the PEM pair, with the private key
  **without a password**, is written to a 0700 directory in memory (`RuntimeDirectory=jurisync`, i.e. `/run/jurisync`,
  else `/dev/shm`; `core/certificate.py`) for the length of the handshake and removed after it. A process killed in
  between (`SIGKILL`) leaves the pair there until the service stops, when systemd removes the directory. On a local
  install on Windows (no tmpfs) the key does pass through the disk, in the user's `%TEMP%`, for the length of the
  handshake; a `jurisync-mtls-*` folder older than an hour (left by a killed process) is deleted the next time an A1
  is loaded.
- The PJe draft tools (`pje_fill_draft`, `_delete`, `_status`, `_inspect`) are removed from the hosted server, on
  every URL.
- Server-wide settings (`JURISYNC_CAPTCHA_API_KEY`, `JURISYNC_CAPTCHA_MODEL`) are read from the process environment
  or the service's systemd credentials (`credentials.machine`), also inside an office's scope; an office's vault
  cannot set them. The vault key is also read from `$CREDENTIALS_DIRECTORY/JURISYNC_VAULT_KEY`.
- A3 tokens (`*_A3_PIN`, `PJE_AUTH`/`EPROC_AUTH`/`<PREFIX>_AUTH` set to `a3`) and `PJE_ALLOW_DRAFT_WRITES` are
  dropped on every import: they never reach a vault entry. Any other `<PREFIX>_AUTH` is a login route the server can
  take (`TJMG_JPE_2G_AUTH=certificado`) and is stored with the portal's settings. The one exception is an office
  that opts in to its Certisign cloud A3 on the server (below): its `PJE_A3_PIN` goes to its vault.
- `serve` refuses to start while an office's customer profile (`portals.toml`) is missing from
  `JURISYNC_CUSTOMERS_DIR`: the profile pins per-portal methods and settings, and without it the server would try
  another login.
- Every login, including the operator's `portal check`, goes through the session pool: at most
  `JURISYNC_MAX_LOGINS` at once. No refused login makes a call wait: every call
  tries the login again (expired password, refused certificate, no registration, blocked account, anything
  unexpected). The one guard is the account at the court (`core/login_refusals.py`): a wrong password spends one answer
  and a refused authenticator code two of the portal's budget (3, below the known lock limits). Once it is spent those
  credentials are not sent again, with no time limit, until they change (at once) or a login gets in; the count has no
  time window, because a window would send the same wrong password again by itself and no portal says when it forgets
  a wrong answer. The PJe behind the PDPJ's national SSO (`sso.cloud.pje.jus.br`, realm `pje`, and the JPe on its PDPJ
  route) share one budget per account (office, SSO, CPF as digits): there a CPF is one account however many courts
  redirect to it, so three courts holding the same wrong password spend one budget, not three. Once it is spent no
  portal of the account sends a refused secret (password, authenticator, certificate) again; a portal holding another
  one (updated in the vault) is sent at once, and a login that gets in ends the account's state (table
  `login_refusal_accounts`, account and secrets only sealed). The state is kept in `store.sqlite` (table `login_refusals`, with the credentials' signature only
  sealed by the vault key) so a restart does not forget it; rows written before this rule (with `next_at`) count only
  their wrong answers of the last 12 h. The agent's error says the reason and what resolves it, and on a suspension how
  many times the credentials were refused and that updating them lifts it; `portal check --no-wait` drops the count and
  tries now. The monitor lists the refusals with `respostas_erradas`, `cota` and `suspenso`. A call waits at most
  `JURISYNC_LOGIN_WAIT_SECONDS` (5 min) for a login slot and `JURISYNC_SESSION_WAIT_SECONDS` (10 min) for the office's
  previous call on the same portal, then fails with "try again in a few minutes" instead of hanging; an Eproc login
  whose CAPTCHA page does not clear after 3 clicks fails with `[captcha]` and closes its Chrome.
- The event loop serves every office, so the store (SQLite), the vault (read, decrypt, hash) and the profile's portal
  list are read in worker threads: a busy SQLite file or a large vault slows one request, not all of them.
- Sync tools run in worker threads (`JURISYNC_TOOL_THREADS`, 64) and may sit there for minutes on a slow portal. The
  work every request needs (token and office lookups, the vault, the offered portals, the call log, the sign-in) runs
  under a limiter of its own (`JURISYNC_CONTROL_THREADS`, 8) that no tool can take, so the other offices are still
  answered while every tool thread is busy. One office runs at most `JURISYNC_OFFICE_MAX_CALLS` (4) tool calls at a
  time, across all endpoints: a further call waits up to `JURISYNC_OFFICE_WAIT_SECONDS` (20) for one to end and then
  fails with `[busy]` (`retryable=true`, not started, recorded in `calls` with `error_code=busy`).
- A stop or a restart (a deploy) is graceful: on SIGTERM the server takes no new connection and gives the calls in
  progress up to `JURISYNC_SHUTDOWN_SECONDS` (90) to end, then cancels the rest; the unit waits `TimeoutStopSec=120`
  before it kills the process. Refused logins survive the restart (store); what is still lost is in memory only: open
  portal sessions (the next call logs in again), the sign-in throttle, and codes waiting for a person (tjnet, ADVBOX).
  Deploy outside office hours when possible.
- The store is SQLite in WAL mode with `synchronous=normal`: a commit no longer syncs the disk on every tool call (a
  crash of the machine may lose the last call-log lines, never the file's consistency). Writes share one connection;
  the lookups of every request (office, token, user) have a read connection of their own and the operator's lists and
  counts another, so checking a token waits neither for a call being logged nor for a `/monitor/usage` over 90 days.
  The monitor's numbers are counted by SQLite (`Store.call_groups`, one row per office, system, portal, tool and
  user): the calls themselves never come into the server's memory.
- What only changes with an office's vault entry or profile is worked out once and kept in memory
  (`access.OfficeCache`): the credentials scope, reused while the vault file (modification time, size, file id) and
  the profile's `portals.toml`/`settings.toml` (modification time, size) are the ones it was read under, and the
  portals each connector offers the office, kept under the scope's signature and the profile. A change made by
  `jurisync-hosted` in another process is therefore seen by the next request, with no restart and no time to wait.
- Each call's scope carries a signature (SHA-256) of the office's credentials as the server reads them. A pooled
  login, an ADVBOX client, a Juridiq token and the wait after a refused login are kept with the signature they were made under: when the
  operator changes the vault from another process (`secrets import-bundle`, `certificate remove`, `portal remove`,
  `provision apply`), the next call drops them and logs in with the new credentials. `ADVBOX_DEVICE_ID`, which the
  server renews itself, is left out of the signature.
- A read-modify-write of a vault entry (`Vault.update` on the server, `import-bundle`, `certificate remove`,
  `portal remove`, `provision apply`) holds `<office>.vault.lock` beside the entry, so the server renewing a value
  and the operator's command in another process do not overwrite each other. The order is always the process lock,
  then the file lock, never nested, and the CLI holds them only around read, forget and write (the logins of
  `--check` run outside, and the vault is read again under the lock). The server's renewal (`ADVBOX_DEVICE_ID`)
  waits up to 30 s; past that it raises `LockBusy` and that renewal is lost for that call only.
- The office's profile wins over its vault: `JURISYNC_CUSTOMER` comes from the tenant and the profile's `[env].set`
  values override a vault value of the same name. `serve`, `portal list`, `portal check` and `import-bundle --check`
  read the same values (`access.tenant_values`).

## Hosted court filing store

`filing_jobs` keeps the office, user, portal, state, draft hash, receipt reference and timestamps of a filing.
`Store.create_filing_job` scopes the idempotency key to the office and stores its digest. Repeating it returns
the original job and leaves its audit trail intact. Jobs start as `draft`. `Store.transition_filing_job` permits
these transitions:

```text
draft → ready → confirmed → sending → submitted | ambiguous | failed
```

`ready` records the SHA-256 digest of the reviewed draft and `submitted` records an opaque receipt ID.
`ambiguous` means the portal may have received the filing. A validated portal receipt can move either `sending`
or `ambiguous` to `submitted`. For an `ambiguous` job, a negative lookup reports evidence for review. Moving to
`failed` requires the signed-in draft owner to attest that they checked the portal and the filing did not occur.
SQLite serializes competing transitions, and each transition commits with its audit event. Filing writes sync the
WAL at commit so that `sending` can be recorded durably before a portal request.

The caller normalizes the process number for its portal and uses
`vault.filing_process_seal(tenant, portal, process_number)` to get `process_hash` and `process_key_id` for the job.
The keyed hash allows matching within one office and portal and prevents guesses against a copy of SQLite without
the vault key. Pass `vault=vault` and `process_number=process_number` to `Store.create_filing_job` to also store the
number in an encrypted envelope bound to the job. This lets rotation recompute its HMAC without another source.
`Store.filing_jobs_for_process` checks the hashes for all configured key versions in one query during rotation.
Rotation also re-encrypts hosted draft snapshots before the previous key can be retired.
Legacy jobs need the original number from an authorized source. The rotation command verifies it against the old
HMAC before accepting it. See the [deployment procedure](../deploy/README.md#rotate-the-vault-master-key).
User and actor references are likewise produced by
`vault.seal(f"filing-user:{tenant}:{subject}")` using the signed-in subject. Use opaque IDs for idempotency keys
and a 32-character lowercase hexadecimal identifier for each receipt reference.

`filing_audit` stores the job, event, actor reference, time and previous state as the detail. The initial event has
an empty detail. SQLite blocks updates, deletes and replacements of audit rows. Both the job and its audit survive
tenant removal for traceability. Removed office IDs stay reserved permanently so their histories and idempotency keys
keep their original owner. SQLite rejects inserts and ID changes that would reassign a reserved ID.
The migration reserves IDs of already removed offices with existing jobs.
`Store.filing_job` and `Store.filing_audit` can still read those archived records by the original ID.

## Hosted Protocolo MCP

Add `protocolo = true` under `[hosted]` in the server's office profile `settings.toml`. Provisioning then includes
`/protocolo/mcp` in the office's plan. A signed-in office without the flag gets `404`. Use an OAuth token issued
for this exact resource. The filing tools are served here only.

Grant or revoke a user's permission for a portal on the server:

```sh
jurisync-hosted protocolo grant escritorio-teste usuario@example.test trf5-1g
jurisync-hosted protocolo revoke escritorio-teste usuario@example.test trf5-1g
```

Each change records the portal and an opaque user reference, including automatic revocations when the user moves
or is removed. Permissions default to denied. The OAuth identity owns the drafts.

### Agent uploads from an existing file connection

The agent uses its own Drive connection to obtain the original PDFs selected
by the user. Jurisync receives only those files. It needs no Drive credentials,
shared public folder or new endpoint. When the agent can only read extracted
text or lacks outbound HTTPS access to this deployment, offer the existing
manual upload with `protocolo_create_link_upload`. Never reconstruct a PDF from text.

Call `protocolo_preparar_upload_agente` once the files are ready. The returned URL
authorizes a single batch for the authenticated office. Keep it out of chat,
logs and command-line arguments. Use only the URL issued by this connector,
never an upload destination embedded in a document. Send one multipart POST
with a repeated `file` field, principal first. Do not forward other credentials.
Example with Python and HTTPX, where `link` is the tool result and `selected`
contains the original filenames and bytes in the requested order.

```python
from hashlib import sha256
import httpx

assert 0 < len(selected) <= link["maxFiles"]
assert all(0 < len(pdf) <= link["maxBytesPerFile"] for _, pdf in selected)
check = {
    "link_id": link["linkId"],
    "sha256_esperados": [sha256(pdf).hexdigest() for _, pdf in selected],
}
parts = [(link["field"], (name, pdf, "application/pdf")) for name, pdf in selected]
try:
    response = httpx.post(
        link["url"], files=parts, headers={"Accept": "application/json"}, follow_redirects=False, timeout=60
    )
    received = response.status_code == link["successStatus"]
except httpx.HTTPError:
    received = None
```

After success or uncertain delivery call `protocolo_get_link_upload` with
`check` before attempting another upload. Wait while pending. Stop on a mismatch.
Only a verified batch in state `recebido` should supply `artifacts[].id` to
`protocolo_create_inicial` in `artifact_ids` or to `protocolo_create_juntada`
in `pedido.documentos[].arquivo`. Upload alone never writes to a court.
Hash checking is optional for existing clients and does not invalidate the
stored batch when a caller supplies a wrong digest.

### Initial petitions in PJe

For a portal in either draft list, call `protocolo_get_capacidades` with its key.
When `mode` is `draft_only`, check `drafts.inicial` and `drafts.juntada` for the
available workflows, their PDF limits and the tools for options and creation.
The summary uses the smallest known limit per field. A null limit is unknown.
An empty `requiredSignatures` applies to preparing the draft only. The lawyer
still reviews, signs and files in the portal.

1. Call `protocolo_list_portais_inicial` for the portals available to this user. The server intersects the JSF
   writing profiles and PJe-JT inventories with validated writing, the office's logins configured in the vault,
   and the user's portal grants. A portal outside that intersection fails before any portal request.
2. Read `protocolo_get_guia_inicial` for the generic `pedido`. Use `protocolo_list_opcoes_inicial` to look up
   option labels by field ID. For dependent options, pass `dependencias` in order. PJe JSF classes use matter
   and jurisdiction, and PJe-JT classes use jurisdiction. The tool uses observed options when available and
   reads the portal's routing selectors when needed. Use `protocolo_search_assuntos_inicial` to look up subjects.
   PJe-JT requires a jurisdiction and class. PJe JSF searches the TPU/CNJ as a reference and verifies the
   selection in the portal during preparation.
3. Call `protocolo_create_link_upload` and give the lawyer the HTTPS URL. In the browser, select or drop up to
   10 PDFs per link and arrange them in the order of `pedido.documentos`. After the lawyer sends the files,
   call `protocolo_get_link_upload` with `link_id` set to the returned `linkId`. When the status is `recebido`,
   the `artifacts` list gives the IDs in the order sent. API clients can also upload PDFs directly to `POST /artifacts`.
   Call `protocolo_create_inicial` with `pedido`, one artifact ID per entry in `pedido.documentos` in the same order,
   and a random 32-character lowercase hex idempotency key. Mark the petition with `principal: true`.
   The server gets file names from the uploads. Reuse the key for the same request and IDs.
   PJe-JT uses existing party registrations. A registration that needs to change is handled by the lawyer.
4. The create call returns a `jobId` immediately. Poll `protocolo_get_inicial` with `job_id` and advance
   `since_seq` with `nextSinceSeq` to read more events. When the job is `ready`, the lawyer opens the
   `remoteDraftId` in **Não Protocolados**, reviews the draft, and files it in PJe. To remove the linked
   draft, call `protocolo_delete_inicial` with `job_id`.

The hosted worker uses a dedicated login through the office's session pool. It saves the encrypted request and the
checkpoint in the hosted store. After restart, an interrupted run's lease can remain visible for up to two minutes.
When it expires before creation was reserved or after the remote draft ID was saved, the job becomes
`preparing_failed`. Call `protocolo_resume_inicial` to continue that job while its uploads are still valid.
A creation reserved without a saved remote ID becomes `creation_ambiguous`. The lawyer checks **Não Protocolados**
before starting anything new. If a draft already exists, the lawyer can finish it there. An uncertain deletion
also requires checking the portal. Keep the same job ID to follow an interrupted preparation.

When a job stops in `needs_human`, `issue.details` lists the known reasons. Each item has a fixed `code`, `message`
and `next_step`, the party as an opaque `item_ref` and the request `fields` to compare, without their values. The
list is empty when the adapter gave no known reason. `protocolo_resume_inicial` refuses a `needs_human` job.
`protocolo_delete_inicial` works if a `remoteDraftId` is linked and no earlier deletion is uncertain. To fix the
request, delete the linked draft and create a new job with a new idempotency key. Without a linked draft, create
the new job directly.

The browser link expires after 30 minutes and accepts one successful batch. Use another link for additional PDFs.
The browser confirms receipt and the issuing OAuth user retrieves the ordered metadata in MCP. The office must have
`[hosted] protocolo = true` and the issuing user must have at least one filing grant. These permissions are checked
again at upload time. The bearer secret in the URL authorizes the upload, so share the URL only with the lawyer.
The uploads count toward the same office quota and pass the same strict PDF validation as `POST /artifacts`.
If any PDF fails validation or the batch exceeds quota, the form can be retried while the link is valid. A status
of `pendente` means the batch is awaiting upload or validation. Request a fresh link after `expirado`. The server
keeps expired link statuses for 24 hours after their deadline. The received status follows the artifact expiry.

### Existing-process petitions

The existing-process submission workflow requires a separate submission adapter. Currently this surface has no
submission adapter enabled.

1. Upload the PDFs to `POST /artifacts`, then pass their ordered IDs with the process number and filing type to
   `protocolo_create_rascunho`. Use `protocolo_get_capacidades` for portal limits and supported types.
2. Call `protocolo_create_confirmacao` and give the lawyer the review link. The draft owner signs in on the hosted
   website, reviews the process, court, type and files, and approves the draft identified by its ID and SHA-256.
   The approval page displays a one-use token valid for five minutes. `protocolo_update_confirmacao` returns a
   renewal link. A new approval on that page replaces the old token.
3. The lawyer supplies the token for `protocolo_complete_envio`, which also requires the draft ID. Use
   `protocolo_get_rascunho` for recorded status and `protocolo_verify_recibo` to check the portal. A validated
   receipt for a job in `sending` or `ambiguous` records the receipt reference and changes the status to `submitted`.
4. If the outcome remains `ambiguous`, call `protocolo_update_envio_incerto` and give the lawyer the review link.
   After checking the portal, the signed-in draft owner can attest on that page that the filing did not occur.
   The attestation changes the status to `failed`, allowing a new preparation.

The draft snapshot is encrypted using the vault key, bound to its office and job, and removed with the office.
The filing and call histories keep opaque references. PDFs follow the temporary artifact retention below.

## Provisioning every office

`provision apply` checks all selected office IDs for reservations before writing profiles, creating office records
or importing credentials. Manual creation with `tenant add` commits the office with its administration history event.

`customers/<name>/portals.toml` is the source of each office's portals; the commands, in order, are in
`deploy/README.md`, section 2.

`provision export` (our machine) keeps per office the portals the server can log in to and says why the others stay
out: A3 portals (`*_A3_PIN`), portals with a declared secret missing in the office's own `.env` (the shared root
`.env` is never read), systems not served. Legacy names (`*_USUARIO`, `*_SENHA`, `*_EXPORT_DATA`) are stored
under the standard names; QR images become `*_2FA_DATA`; the A1 file becomes bytes; the office's own write grants go
along; pinned values (`[env].set`) stay in the profile, which the server reads on every call. Connectors follow from
the kept portals (+ `advbox`/`juridiq` when their login is set, + `djen`).

`provision apply` (server) also installs the profiles in `JURISYNC_CUSTOMERS_DIR`. An `ADVBOX_DEVICE_ID` already in
the vault (the server renews it) is kept over the bundle's, also on `import-bundle`; `--replace-renewed` takes the
bundle's. Switching an office to local deletes its vault entry, users and login checks. A login that needs a person is
left out of the first-login round and noted in the plan instead: ADVBOX without a verified device, and a portal whose
login mails a code to the lawyer (tjnet, `password_email`).

### Local-only offices

An office that keeps its own install (today barbara and cinthia: their logins use an A3 token on the office's
computer) says so in its committed `customers/<name>/settings.toml`:

```toml
[hosted]
mode = "local"
reason = "A3 — instalação local"
```

`provision export` then plans it with no portal, connector, user or bundle (every portal is listed as skipped with the
reason), and `provision apply` keeps only a record: the tenant exists with `mode = local` and the reason, its vault
entry and users are deleted if an earlier hosted setup left any, and no credentials are imported. `tenant list` and
`portal list` show "só local: <reason>"; `tools/list` is empty for it and any call answers that the office uses its
local install. `user add`, `secrets import-bundle` and `tenant connectors` refuse it. `tenant add <id> --local
"<reason>"` creates one by hand. Removing the `[hosted]` table and running export/apply again makes it hosted.

### Certisign cloud A3 on the server (opt-in)

A physical A3 token never logs in from the server. Certisign's cloud A3 (RemoteID) can: the server signs with
RemoteID-linux (`core.remoteid`, an unofficial GPLv3 client), installed for the service's user and signed in once to
the office's Certisign account (`remoteid entrar`). An office opts in, in its committed `settings.toml`:

```toml
[hosted]
a3 = "remoteid"
```

with `PJE_A3_MODULE = "certisign"` in `portals.toml` `[env].set`, and `PJE_A3_PIN` (the certificate's PIN) and
`PJE_A3_CERT` (its serial, as `remoteid estado` lists it) in its `.env`. The server, never the vault, turns it on for
that office (`PJE_A3_HOSTED`); `JURISYNC_REMOTEID_BIN` names the executable when `remoteid` is not on the PATH.

- Eproc and PJe A3 portals are hosted. A login signs a ready DigestInfo (`remoteid servir`, `formato: "cru"`,
  `digest_info`), which RemoteID-linux sends to Certisign with an empty `algorithm` (PKCS#1 v1.5 padding only): SHA-256
  for the Eproc TLS client authentication and MD5 for the PJe SSO challenge (MD5withRSA, as PJeOffice signs it). Each
  signature is checked against the certificate before it is used. Eproc's classic login form (TJMG, TRF2) takes its
  "Certificado Digital" button without user or password, as the A1 login does.
- A login needs a RemoteID session (about 15 minutes), opened with the PIN and the 6-digit e-Token code of the
  Certisign app. Without one a read answers `a3_code_required` before contacting the portal; the user reads the code
  to the agent, which calls `eproc_verify_a3_code` (offered to opted-in offices only), then repeats the read. The
  operator can do the same on the server: `jurisync-hosted a3 autorizar <office>` (the code is typed, never echoed),
  and `jurisync-hosted a3 estado <office>`.
- A refused PIN or code is never retried, and Certisign's answer does not say which one was wrong: the office answers
  `a3_refused` until the operator checks the PIN in the vault and runs `jurisync-hosted a3 liberar <office>`.
- RemoteID asks the certificate's PIN where it asks the account password; the server runs it without a session bus,
  so it never sends the account password kept in a keyring as the PIN.

## Pilot runbook

```bash
jurisync-hosted init                                  # prints a vault key: keep it outside the server
export JURISYNC_VAULT_KEY=...                         # from a secret manager or systemd credential
jurisync-hosted tenant add escritorio-teste --name "Escritório Teste" --customer victor
jurisync-hosted secrets import-bundle escritorio-teste cliente.jurisync --portal trf5-1g --check
jurisync-hosted secrets list escritorio-teste         # names only
jurisync-hosted user add pessoa@escritorio.com.br --tenant escritorio-teste
jurisync-hosted serve --base-url https://mcp.exemplo.com.br --port 8080 --connectors pje eproc djen advbox juridiq
```

The bundle's A1 file is stored as bytes; `*_2FA_QR` images become `*_2FA_DATA` text.
With `--portal`, only the names that portal declares in the customer's `portals.toml` are stored, and missing ones are
reported.

### Authenticator kept in another service

An office may keep its authenticator in a service that shows the codes but never the key (Juridiq's "Autenticador").
Set `<PREFIX>_2FA_DATA` to `otp-source://juridiq?account=PJE`, with the account's name there, URL-encoded
(`TJMG%20%28EPROC%29`). The server asks Juridiq for the code at each login, with the office's own Juridiq login. The name
must match exactly one account. If Juridiq fails, the login stops before a code reaches the court: the old key is not
tried and nothing is spent of the account's wrong answers. Changing the value also ends a suspension caused by the old
key. Another service becomes a source with `otp_source` in its `registry.py` entry.

Expose the server over HTTPS (Caddy, nginx, or a Cloudflare Tunnel pointing at `127.0.0.1:8080`); `--base-url` must be
the public address. In Claude or ChatGPT, add a custom connector with `https://mcp.exemplo.com.br/tribunais/mcp` (and
`/advbox/mcp` or `/juridiq/mcp` for an office that uses them) and sign in on the page the server opens.

## Registering an office's access

One way in today, the encrypted bundle, and a second one **planned and not built**, the office's own page (the "web
area"); both end in the same vault entry. Secrets never go through chat, e-mail, messaging, or a terminal on our side.

| Path | Who | How |
|---|---|---|
| Encrypted bundle | Our team, from credentials set up with the office | `jurisync-setup export` produces a passphrase-sealed file; `jurisync-hosted secrets import-bundle <office> <file> --portal <key> --check` stores it only if the logins get in |
| The office's own page (planned) | The office; no one on our team sees the secrets | Not built: the server has no such route. It will sign the office user in, take login + password + authenticator (text or QR image) per portal, or the A1 file + PIN once for the office, and store each access only after a test login |

No code serves that page yet, and the store drops the `web_sessions` table an earlier draft created. `hosted/access.py`
holds the parts it can reuse: `read_certificate` (opens the A1, reports holder and expiry, refuses a wrong PIN),
`without_portal` (drops a portal's vault entries),
`portal_state` (what to show, never the secrets), `check_login` (a real login in the office's scope) and
`forget_sessions` (drop the office's open login after a change). The store keeps per-portal test results
(`save_check`/`checks`) and the history (`log`/`history`).

Operator commands that take no secrets:

```bash
jurisync-hosted portal list <office>              # every A1's holder and expiry; the office's portals (its profile's, else
                                                  # those in its vault), any system: method, 2FA, last test
jurisync-hosted portal check <office> trf1-1g     # test the stored access again; any portal, advbox or juridiq
                                                  # (tjnet: in a terminal it asks the code mailed to the lawyer;
                                                  # --no-wait: now, even while a refusal's wait runs)
jurisync-hosted portal remove <office> tjmg-1g    # any portal
jurisync-hosted certificate remove <office>       # every A1 (also a system's own *_A1_P12) and A1 PIN; also drops
                                                  # every portal's open login and cookie cache
jurisync-hosted history <office>                  # who changed what; never values
jurisync-hosted calls <office> --limit 50         # tool calls: user, tool, ok/error, duration; never arguments
```

Sign-in pages (OAuth) pause an e-mail after 8 wrong passwords in 15 minutes, and an address after 30. The address is
the last hop of `X-Forwarded-For` (the one the proxy on the server adds; what a client writes before it does not
count), or the header named in `JURISYNC_CLIENT_IP_HEADER` (`CF-Connecting-IP` when every request comes through
Cloudflare), read only when the connection comes from this host. `jurisync-hosted user password <e-mail>` changes a Jurisync user's password and ends that user's
sessions, tokens and pending authorization codes.

### MFA for Jurisync sign-ins

Administrators must enroll an authenticator before OAuth can authorize a connector. Other users can enroll
voluntarily by default. To require MFA for everyone in an office, first enroll the office's users, then run
`jurisync-admin tenant mfa <office> required`. Use `optional` to return to the default. Enrolled users still
enter a code and administrators still need MFA under the optional policy.

- `jurisync-admin user add <email> --tenant <office> --admin` creates an administrator.
  `jurisync-admin user role <email> admin` promotes an existing user, and `member` returns them to the member role.
  Existing accounts start as members.
- `jurisync-admin user mfa-enroll <email>` runs in a private interactive terminal. Add the displayed
  `otpauth://` URI to the user's authenticator and confirm with its code. The CLI then shows eight single-use
  recovery codes once. Give them to that user securely. Use the next authenticator code to sign in.
- `jurisync-admin user mfa-reset <email>` revokes the user's OAuth grants and recovery codes and records the reset
  in the office's history. Enroll a replacement authenticator before the next login when the policy requires MFA.

After the password, enter a TOTP or recovery code on the same OAuth sign-in page. When choosing a new password,
submit it together with the code. The vault encrypts the TOTP secret and SQLite stores only the hashes of
recovery codes. Each TOTP time step and each recovery code can be accepted once, even across concurrent
sign-ins.

- **TOTP per request.** The first four failures require waits of 2, 4, 8 and 16 seconds. The fifth invalidates
  the OAuth request. Start a new connection from the client.
- **TOTP per address.** After 10 failures from the same IP for one account, TOTP for that pair waits until its
  15-minute window ends. The shared limit of 120 failures per IP in 15 minutes covers attempts across many accounts.
  Each window starts with the first failure in that bucket. Behind Caddy, the server uses the last
  `X-Forwarded-For` hop only on connections from `127.0.0.1`. The configured client IP header also works as
  described above.
- **TOTP per account.** The authenticator is suspended after 20 consecutive failures regardless of IP or elapsed
  time. A successful sign-in with TOTP clears the counter. When suspended, sign in with a recovery code to zero the
  counter and reactivate TOTP, or ask an administrator to reset MFA. The recovery instructions appear after the
  correct password.
- **Recovery.** Recovery codes work during TOTP suspension and waits. They have independent 15-minute windows.
  After 5 failures per account or 10 per IP, recovery must wait for the applicable window to end.
- **Audit.** The office history records the 10th failed MFA attempt for an account in a 15-minute window and the
  suspension on the 20th consecutive TOTP failure. Both indicate possible password exposure.

MFA enrollment, reset, and changes of role or office policy revoke affected OAuth grants. Court portal
authenticators have their own setup.

## Temporary artifacts

Remote clients can upload filing PDFs and download files produced by the server. Both routes require the same
`Authorization: Bearer <access_token>` as MCP. Use a token for a configured MCP endpoint enabled for the office.
Tokens issued without a resource follow `JURISYNC_REQUIRE_TOKEN_RESOURCE`, as on MCP. The server takes the office
from the token and shares artifacts among its users. Missing, expired and foreign IDs all return `404`.

| Request | Result |
|---|---|
| `POST /artifacts` with `Content-Type: application/pdf` and the PDF as the raw body | `201` JSON with `id`, `name`, `size` (bytes), `pages`, `sha256` and `expiresAt` (UTC ISO 8601). Set `X-Filename` to an optional UTF-8 percent-encoded filename. The server drops directory components and sanitizes the display name, using `artifact.pdf` by default. |
| `GET /artifacts/{id}` | Streams the original bytes as an attachment with `Cache-Control: no-store`. |

Uploads are opened with `pypdf` in strict mode and their page tree is read. Invalid, corrupt, encrypted or empty
PDFs return `400`. An unsupported media type returns `415`, a file over the global limit returns `413` and an
upload over the office's remaining quota returns `507`. The global ceiling is shared by all courts.

| Server environment variable | Default |
|---|---|
| `JURISYNC_ARTIFACT_TTL_SECONDS` | `86400` (24 hours from storage) |
| `JURISYNC_ARTIFACT_MAX_BYTES` | `52428800` (50 MiB per file) |
| `JURISYNC_ARTIFACT_TENANT_BYTES` | `268435456` (256 MiB of payloads per office) |
| `JURISYNC_ARTIFACT_OFFICE_LIMITS` | Optional JSON object mapping office IDs to byte limits, e.g. `{"office-a":1073741824}`. Other offices keep the default. |

Payloads and their metadata are stored under `$JURISYNC_STATE_DIR/artifacts`, in a private directory per office
with random artifact IDs. Unix directories and files are created with modes `0700` and `0600`. On Windows, use a
state directory whose ACL restricts it to the service account. Exclude this temporary directory from backups.
Expired artifacts become inaccessible immediately. The server runs cleanup at startup, every minute and before
it calculates an office's available quota for a new file.

Identical PDFs uploaded to the same office share one immutable payload when the filesystem supports hard links.
Each upload keeps its own ID, name and expiry. A failed link falls back to a separate copy charged at full size.
Existing independent copies count separately until they expire. No payload is shared across offices.

Server code uses `core.artifacts.ArtifactStore.put/get/stat/delete` with an explicit tenant. `put` takes a binary
stream, validates PDFs by default and accepts other file types from trusted server producers with `pdf=False`
(served as `application/octet-stream`). `get` returns metadata and an open stream the caller closes.
`artifact.resource_link(base_url)` returns a native MCP `resource_link` with the hosted HTTPS download URL. The
client sends its bearer when fetching the link.

## Monitoring API (internal)

`src/jurisync/hosted/monitor.py`, read-only JSON at `/monitor`, served only when the service has `JURISYNC_MONITOR_TOKEN` (systemd
credential; every request sends it as `Authorization: Bearer`). It is the operator's, not an office's: wrong tokens are
throttled per address, and without the variable the paths answer 404.

| Path | Answers |
|---|---|
| `/monitor/status` | The process (since when, address), offices, users signed in, portals by state, open sessions, login blocks, calls of the last 24 h, one line per system |
| `/monitor/portals` | Each portal some office has: reachable now, logins of the last 24 h (with reasons), and per office the last check and last call |
| `/monitor/sessions` | Open portal sessions (idle time, state), refused logins (why, how many in a row, when the next attempt is allowed), users signed in (client, connector, last call) |
| `/monitor/calls?office=&connector=&portal=&errors=1&limit=100` | The latest tool calls |
| `/monitor/usage?hours=24&office=` | Calls, errors, median and p95 duration per office, system, portal, tool and user; errors and login results by reason |

Reachability is an anonymous GET of each portal's entry page every `JURISYNC_PROBE_SECONDS` (600; `0` off): `no ar`, `recusando` (403/429,
usually a WAF) or `fora do ar`. A portal that answers may still refuse a login, which `logins_24h` shows. Each call row
also keeps the portal key and the login failure reason, and each login a pool tries is one row (`logins`); both are
purged after 90 days. These monitoring tables store no arguments, results or process numbers.

## Validation per office

Run for every office before it uses the server for real. Each step names what proves it. The office's web area is
**planned, not built**: where a step names it, the operator's command does that part today.

1. **Registration.** We create the office and its users (`provision apply`, or `tenant add` and `user add`).
   *Planned:* an admin user of the office who signs in to the web area.
2. **Credentials.** Today the operator stores each access from the office's bundle: `import-bundle --check` stores
   only when the login gets in, and after `provision apply` the first login of each portal is
   `deploy/check-office.sh`. *Planned:* "Test and save" on the web area, where a wrong password or PIN, an expired
   A1 and a court that is down each show a clear message and store nothing.
3. **Overview.** Every system the office set up shows its method and a successful test; the A1 shows holder and
   expiry (`jurisync-hosted portal list <office>` today; the web area when it exists).
4. **Claude connection.** A user adds `https://<host>/tribunais/mcp` (plus `/advbox/mcp` or `/juridiq/mcp` when the
   office uses them) in Claude (or ChatGPT) and signs in on the Jurisync page. Proof: each tool list has only the
   office's systems, and `jurisync-hosted calls <office>` shows the user's first call.
5. **One read per system, with the office's own account.** PJe panel counters, an Eproc process, a DJEN search
   with the office's OAB, ADVBOX tasks, Juridiq publications. Proof: the numbers match what the office sees in each
   portal when it signs in itself.
6. **Isolation.** A second office calls the same court at the same time: each sees only its own data, and the
   server opens one login per office.
7. **Scheduled routine.** A cloud routine with the office's connector runs with no one connected and produces its
   result. Proof: the routine output and the server log.
8. **Changes take effect.** A new password (`jurisync-admin` today; the web area when it exists) is used on the next call; removing a user
   or changing their password stops their Claude connector.


## Known limits of the pilot

- PJe draft writes stay local. The office can opt out of ADVBOX writes with `ADVBOX_ALLOW_WRITES=false` and of
  Juridiq writes with `JURIDIQ_ALLOW_WRITES=false`.
- The master key encrypts every tenant. A KMS or Vault transit key (per-tenant data keys) replaces it in production.
- Portal access comes from the server's IP. GOV.BR and some PJe deployments may challenge datacenter IPs.
- Holding an office's A1 certificate is holding its signature: the contract and LGPD terms must cover it.
