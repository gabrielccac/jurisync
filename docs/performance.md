# Performance of remote tool calls

Notes from the first hosted test (2026-10-30, Victor, server in Nuremberg), plus measured connector changes.
The options below remain proposals unless explicitly recorded as implemented.

State on 23/11/2026 (code on `chore/hardening`): already done are the `bucket` argument of
the counters (one bucket instead of `regions=true`), skipping inboxes counted empty, Push pagination
(`limit`/`offset`/`processNumber`), saved DJEN searches in parallel, the process search kept 180 s per PJe session
(`get_process` → `read_documents` → `read_expediente_ato` in 1–2 requests; the Expedientes tab is always re-read),
the Eproc pending queues kept 120 s per session, and the draft tools removed from the hosted server.

## Implemented: short MCP read cache and single-flight (wave 4, A2)

- An offline test sends six simultaneous MCP calls from separate threads, through the SDK and `SessionPool`.
  For identical eligible reads, the test records one portal request and one login, even with response retention
  disabled. A repeated call within the TTL uses the same response and makes zero portal requests or logins.
- The allowlist covers PJe, Eproc and JPe counters and inboxes, e-SAJ messages and inboxes, STJ counters,
  and Projudi and Tucujuris inboxes. Each entry lasts 30 seconds by default. Process and document opens,
  writes and tools returning a `ciencia` block run live. Entries are scoped by tenant, user and credentials
  with a process-wide limit of 256 responses and 8 MiB of serialized payloads.
- The MCP `call` event includes `duration_ms`, `portal_requests`, `logins`, `session_retries`, `cache_hit`,
  `source`, `session_cache_hits` and `session_cache_misses`. Sum hits and misses across calls for a session
  cache hit rate. Group by tool and source to separate live requests from cached and shared results.
  Count each synchronous curl dispatch once, even on failure. Where no curl dispatch is observed, count
  explicit HTTP reports. The total includes redirects reported by curl. Browser traffic is outside this measure.
- `JURISYNC_READ_CACHE=off` disables both mechanisms. See the
  [service-layer design](service-layer-design.md#41-implementado-na-onda-4) for per-tool TTLs and cache limits.

## Implemented: connector performance front F5 (2026-11-26)

- **DJEN OAB variants in parallel:** the 7 suffixes are read 3 at a time. Live, one day and a made-up OAB:
  **1.51 s → 0.59 s**. A failed variant no longer hides the others: the search marks it with `error` and the
  result as incomplete; the poll refuses the window and keeps its state. The API answers with
  `X-RateLimit-Limit: 20`, so the saved searches (up to 4 × 7 requests) can still meet a 429 on their own.
- **Push walk continues:** rows read and the paginator's position are kept 5 minutes per session; `offset += limit`
  and `processNumber` lookups continue instead of starting at page 1. KZ fake of 9 053 rows, `limit=500`: a full
  walk asks **1 459 → 182** pages. `MAX_PUSH_PAGES` now caps each call, not the walk.
- **PJe documents keep to 360 s:** each wait is cut to what is left of the call; no retry or new document with
  less than 30 s left. Simulated silent portal, 5 documents: **540 s → 360 s**. Downloads stay sequential inside
  the session lock: whether the REST download accepts parallel requests on one Seam session is unverified.
- **PJe 1.x timeout** is a parameter of `jsf.get`/`jsf.post`, no longer a module global other offices read.
- **ADVBOX OCR bounded:** at most `JURISYNC_OCR_MAX_PAGES` pages per PDF, `JURISYNC_OCR_SECONDS` per folder call,
  offline models only, off with `JURISYNC_OCR=off`; skipped files keep their text layer and say why
  (`ocrSkipped`).
- **State files:** the DJEN poll state is locked between processes and ages out (IDs 31 days before the window);
  the per-session process memo keeps at most 20 unexpired processes.

## Implemented: shared Eproc password login (2026-11-04)

The login used to wait for each alternate field separately. On TRF6's legacy form, absent SSO selectors cost
20 s for `#username`, 20 s for `#password`, and 10 s for `#otp`. The shared `_first_element` helper now polls
all alternatives within one timeout, retaining visibility checks, alert handling, and stale-field retries.

One fresh Wesley/TRF6 1G login before and after the change took **66.676 s → 15.244 s** (77% less time).
Both runs confirmed the authenticated panel and session cookie; no process was opened. Other portals have
not been benchmarked live for this change.

This code is shared by password logins for all 20 registered Eproc portals, through the CLI, local/HTTP MCP,
and hosted access checks. Eproc certificate login and the HTTP-based PJe, ADVBOX, and Juridiq logins do not
use this selector helper. Long-running Eproc MCP servers already reuse sessions per tenant and portal.
Running processes must restart to load the change; separately installed packages and hosted deployments must
also receive the updated code. This repository change alone does not update those installations.

## Browser workers

The Eproc browser login, AWS WAF and Tencent CAPTCHA flows, and e-SAJ launches run in a fresh process for
each task. Concurrent requests share the server's worker limit. The waiting queue holds twice that limit
and serves requests in arrival order. A full queue returns `busy`. A task that reaches its deadline returns a timeout.

| Machine environment variable | Default | Effect |
| --- | --- | --- |
| `JURISYNC_BROWSER_MODE` | `worker` | Set to `in-process` and restart the server to restore the previous browser execution. |
| `JURISYNC_BROWSER_MAX_WORKERS` | `2` | Maximum simultaneous browser tasks per server process. |
| `JURISYNC_BROWSER_TIMEOUT_SECONDS` | Per task | Optional deadline in seconds, including time in the queue. Eproc defaults to 300 s, the CAPTCHA solvers scale with the puzzle limit, and e-SAJ uses `45 + 2 × ESAJ_BRIDGE_TIMEOUT`. |
| `JURISYNC_BROWSER_MEMORY_MB` | `2048` | Memory per browser tree in MiB. Windows uses a kernel Job Object and Linux samples total resident memory every 200 ms. |

The Windows Job Object and the Linux supervisor terminate owned browser processes when a task ends.
Each task uses its own temporary directory for Chrome profiles and SeleniumBase working files.
Local e-SAJ `attach` and `auto` with an available Chrome open a tab from the calling process, using the
operator's existing Chrome profile and cookies. Public e-SAJ reads use a fresh profile in the worker.
Eproc generates OTPs and uses the shared A3 token in the caller, passing only the code or the certificate step's
result over the private process channel. A deadline or a cancelled call stops the browser. The caller then waits up
to 60 more seconds for a callback already in progress. The callback holds the worker slot until it finishes.
Workers omit `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` from the inherited environment, including lowercase
variants. They retain `NO_PROXY`. A deployment that needs those proxy URLs can use `JURISYNC_BROWSER_MODE=in-process`.

## Measured

Server log of `pje_get_counters(trf5-1g, regions=true)` followed by `pje_list_intimacoes(trf5-1g,
expedidoDe=expedidoAte=2026-10-30)`:

- Certificate login (A1 + TOTP): about 2 s. Not the bottleneck.
- 79 POSTs to the PJe panel (`advogado.seam`) for both calls, sequential, about 0.7 s each from Germany to TRF5.
- Counters: open the panel, open each bucket, expand each of the 13 jurisdictions, one request each.
- Inbox list: open the bucket, expand the 13 jurisdictions again, then for each of the 14 inboxes open it and apply
  the date filter (2 requests per inbox), including inboxes the counters already showed empty (`RPV`, 0).
- Panel requests cannot run in parallel on one session: JSF view state belongs to the session
  (`core.session_pool` serializes them on purpose).
- Server load stayed near zero (load 0.03): the time is spent waiting on the portal and the network.

## Test round: every PJe tool (2026-10-30, Victor, TRF5 1G, hosted server)

"Total" is measured on the caller's side and includes the client, the MCP transport and the model's own turn; a call
with a single portal request still took 12 s, so about 10 to 13 s of every total happens outside the server.
"Portal" is the span from the first to the last request the server made to the PJe. Every call reused the pooled
session: no login was needed in this round. Mean gap between consecutive PJe requests: 1.29 s (139 samples).

| # | Tool and arguments | Total | Portal | PJe requests | Notes |
|---|---|---|---|---|---|
| 1 | `pje_get_counters` | 12.4 s | under 1 s | 1 | One panel page |
| 2 | `pje_get_counters` regions=true | 103.5 s | 74.4 s | 62 | Expands 13 jurisdictions in each of the 6 non-empty buckets |
| 3 | `pje_list_intimacoes` regions=["Serra Talhada"], today | 22.7 s | 8.4 s | 7 | Filtered: 2 inboxes |
| 12 | `pje_list_intimacoes` all jurisdictions, today | 59.8 s | 43.3 s | 43 | 14 inboxes, 13 of them empty for the date |
| 4 | `pje_get_process` scope=latest | 21.9 s | 9.1 s | 6 | |
| 5 | `pje_get_process` scope=page | 23.4 s | 10.2 s | 7 | 28 movements, 48 documents, 10 expedientes |
| 6 | `pje_read_documents` 1 document | 26.4 s | 11.2 s | 7 | Returned only the HTML cover ("Laudo Pericial"); the content is in the attachments |
| 7 | `pje_read_documents` 2 PDFs (2.4 MB + 0.56 MB) | 38.2 s | 11.0 s | 7 | Text extracted; the extra time is download and PDF extraction |
| 8 | `pje_read_expediente_ato` closed expediente | 27.0 s | 12.5 s | 8 | |
| 9 | `pje_list_watched_processes` | 55.5 s | not logged | not logged | 9,053 watched processes, 1.36 million characters: too large for the model to read |
| 10 | `pje_search_pending_drafts` by name | 19.4 s | not logged | not logged | |
| 11 | `pje_get_draft_status`, `pje_get_draft` | 19.5 s | none | 0 | No filing run on the server: errors, as expected |

### Findings from this round

- Reading one process or document costs 6 to 8 portal requests, about 10 s, even when the caller already knows the
  process: the process search, the process page and the Expedientes tab are fetched again on every call.
- `pje_read_documents` and `pje_read_expediente_ato` read the Expedientes tab to check pending ciência before reading;
  that check is needed, but its result can be reused for the same process within a call sequence.
- The counters with regions are the most expensive call (62 requests): each bucket's tree is expanded even when the
  caller wants one bucket.
- `pje_list_watched_processes` returns everything (9,053 rows). It needs pagination or a filter (process number, date).
- `pje_get_draft` returned a server file path in its error message: diagnostics must strip local paths.
- `pje_get_draft_status` and `pje_get_draft` only work with a filing run on the same machine; filing is not hosted, so
  they should be removed from the hosted server like the draft writes.
- The Push, pending-draft and filing requests do not appear in the server log: their HTTP calls bypass the request
  logging, so their timing cannot be measured yet.

## Options by layer

Two products will use this: the MCP (tools for Claude) and a separate HTTP API. Most of the cost is in the connector
layer, which both share; the MCP layer decides how much data reaches the model and how long it waits in silence.

### Connector layer (shared by the MCP and the API)

| Change | Expected effect |
|---|---|
| Cache the process id and the process page per office and process for a few minutes | `pje_get_process`, `pje_read_documents` and `pje_read_expediente_ato` on the same process skip the search and the page: about half of their 6 to 8 requests |
| Reuse the Expedientes tab read within that window for the ciência check | One request less per document or act read |
| Counters: expand regions only for the requested bucket | 62 requests become about 14 for one bucket |
| Inbox: skip inboxes whose count is zero in the bucket | Fewer requests when no date filter is used |
| Push registry: page and filter it | From 1.36 million characters to a page the caller asks for |
| Log every portal request (Push and filing included) with its duration | Complete timing data |
| Strip local paths from error diagnostics | No server details in errors |

### MCP layer

| Change | Expected effect |
|---|---|
| Progress notifications from long tools ("inbox 5 of 14") | The caller sees progress instead of a silent wait |
| Output budgets and compact mode on large results (process timeline, document inventory, Push) | Answers fit in the model's context; less to read |
| Remove tools that cannot work remotely (`pje_get_draft_status`, `pje_get_draft`) | Fewer useless tools for the model to consider |
| Tool descriptions that steer to the cheap call (filter by region, `scope=latest`) | The model picks the fast path by default |

### HTTP API layer

| Change | Expected effect |
|---|---|
| Asynchronous jobs for fan-out reads (start, then poll or receive a webhook) | No request held open for a minute |
| Pagination and field selection on every list | Clients fetch only what they show |
| `ETag` / "as of" time on cached answers, `refresh=true` to force a live read | Clients know how fresh the data is |
| Per-office rate limits that match the portals' tolerance | Fewer blocks from the courts |

### Earlier options (first round)

#### Infrastructure

| Change | Expected effect |
|---|---|
| Server in Brazil | Part of the 0.7 to 1.3 s per request is the Germany-Brazil round trip; also removes the need for the DJEN bridge |
| Warm session before scheduled routines (log in a few minutes ahead and keep the session alive) | The routine's first call skips the login and a possible wait for the next TOTP window (up to 30 s) |
| DJEN bridge with one minimum instance on Cloud Run | Removes the 1 to 2 s cold start, for a small fixed cost |

#### Architecture (largest effect, for many offices)

Background sync per office: a server job reads the PJe panel, DJEN and ADVBOX on a schedule (hourly, and just
before each routine), incrementally by expediente / communication id, into a local store. Tools answer from the store
at once with an "as of" time; a live read happens only when asked (`refresh=true`).

- Gains: sub-second answers, less load on the portals (lower risk of being blocked), and the base for new-expediente
  alerts (in `roadmap.md`, "Pendências conhecidas").
- Costs: one more moving part, and data a few minutes old, acceptable for daily routines.

## Operator checks

Use `jurisync-hosted metrics --tenant office-a < calls.jsonl` with a time-bounded export of the server's JSON logs.
Omit the filter to combine offices. Rows are grouped by tool and portal and ordered by request volume.
The request average uses measured calls only. Older events contribute to duration and error counts.
The 95th percentile uses nearest rank. Session hit rate is a fraction, or null without lookups.
Use `jurisync-hosted alerts office-a` to check A1 files expiring within 30 days, expired or unreadable files,
and recorded refusals without attempting a login. A recorded refusal is historical evidence, not a live check.

For quick STJ totals, pass `include_open_vistas=false`. Missing vista fields mean the scan was skipped.
The default checks the active list and shares only a completed vista scan for up to 30 seconds.
The first 100 represented processes can still require 200 individual lookups.
The Eproc session retains up to eight recent processes for 30 seconds, checking details and event changes
on reuse. Opening a document clears those entries. PJe KZ reuses only complete expediente listings.

Run the offline regression subset with
`uv run pytest -q tests/connectors/stj/test_stj.py tests/connectors/eproc/test_eproc_ciencia.py tests/connectors/pje/test_pje_kz_requests.py tests/core/test_service.py tests/hosted/test_operations.py`.
The full CI suite includes these request-count assertions.

For local iterations run `uv run python -m tools.test_changed --list` from the repository root to inspect
the selection, then omit `--list` to run it. The default compares the working tree to HEAD and includes
untracked files. Use `--base origin/main` to include committed changes. Shared code and fixtures select
the full suite. This shortcut does not replace the required repository gates.
