# TRF5 PJe: prepare a process draft

`src/jurisync/connectors/pje/filing/` creates and fills a TRF5 1G PJe draft by
direct HTTP requests. It stops with the draft in **Não Protocolados**, ready for
review and manual **Protocolar**.
The office defaults live in `customers/victor/filing-profile.json` and the folder preparation and document routing
in the generic filing tools (`src/jurisync/workflows/filing/`); this PJe adapter consumes the resulting explicit
payload. See [Victor's workflow guide](../../customers/victor/README.md) for the
Advbox preparation command, Jev review, and private case-facts format.

## How the package is organised and how re-runs stay fast

```text
src/jurisync/connectors/pje/filing/
  transport.py        PjeTransport: one Portal's draft pages (no fixed host or /pje/ route), ViewState of the last
                      answer on every postback, expired session -> SessionExpired, read-only mode, bound-draft guard
  plan.py             DraftPlan: what the draft must hold, from the core's InitialFilingDraft (from_spec) or a local
                      payload (payload.plan_from_payload); per-phase fingerprints (the classification included)
  manifest.py         the immutable document manifest (sha256, size, pages, order, type, volume) and its matching
  parsing.py          pure readers of the pages (grids, poles, priorities, Não Protocolados columns)
  classification.py subjects.py parties.py author.py characteristics.py documents.py pending.py
                      the steps: each receives the transport (composition, no mixins)
  adapter.py          PjeFilingAdapter: AsyncPreparationAdapter + RemoteDraftDeleter for the filing core's runner
  local.py run.py status.py timeline.py checkpoint.py
                      the local tools and the command line: the same adapter with checkpoint.json as its context
```

The adapter runs six phases: `create_draft`, `subjects`, `parties`, `characteristics`, `documents` and `verify`.
Each phase acts only on what the draft lacks and is recorded with a fingerprint of the plan slice it used; a resume
skips a phase whose fingerprint still matches. `verify` checks every area and is the only way to `ready`. A full
TRF5 creation reuses the portal reads made after the last write to the parties, characteristics and documents tabs.
The independent status check reads all areas from the portal in read-only mode. Capabilities are `draft_only`:
no send, signature or receipt.

Rules the steps keep:

- **New logins.** Creating a draft, reopening one by its locator and confirming a deletion each need a session in
  which no draft was selected: a dedicated login by the portal's configured method (`run.new_login`, that is
  `process.authenticate`, with `a3.require_ready` for an A3), never the cookie cache, made by the pool's
  `SessionPool.fresh_login` (`run.fresh_opener`): the portals the server serves, the wait after a refused login and
  `JURISYNC_MAX_LOGINS` apply, the pool keeps nothing and never takes the portal's session lock, and the session is
  closed however the run ends. The CLI uses its own pool (`run.logins`), the MCP server its `sessions`. The branch is
  chosen before any session is opened: a creation (no draft bound yet) opens exactly that one login and runs whole on
  it, never the run's or the server's pooled session first; a bound draft resumes on the run's session. Only a
  session a login has just made is taken as new: one that records no login (`auth.record`; restored from the cookie
  cache) or that any draft conversation already used is refused before the reservation. The login functions record on
  the session the method used and, for an A1, its holder's CPF; every session a `PjeTransport` was made on (a
  search's included) is marked used. A dedicated password login sends its credentials once (no second login after a
  Keycloak flow error), and any session a failed login opened is closed. Without such an opener nothing is created
  or deleted.
- **A creation stopped before its reservation** (a busy login slot, a refused or deferred login) leaves the run
  usable: `create`/`create-fill` on the same run creates it, once its office, portal and documents are checked under
  the run's lock. A stop after the reservation and before the draft is bound (a lost answer to Incluir) is
  `filing_creation_ambiguous` on the first answer, never a retryable error. The status and the CLI keep the error's
  next step (until when a refused login waits).
- **Creation.** **Incluir** is pressed only in a new login where no draft page nor Não Protocolados was requested.
  That conversation can show only the draft its Incluir created, so its page is taken as that draft
  (`PjeTransport.born_of`), even without `ca`, until the author's CPF search finds its row; any other conversation
  needs the `ca` token or a page that names the ID. Incluir's answer is taken only from that POST, only as a 200 whose
  `Location` header and `Location` meta name the same `update.seam` of the portal, with one numeric `idProcesso` and
  an `id` equal to it; a login page or an error page (`error.seam`, `errorUnexpected.seam`) anywhere in it, the body
  of a 200 included, refuses it. Anywhere else a `Location` header is a redirect and refused.
  `reserve_remote_creation` is committed right before **Incluir**; the `idProcesso` of PJe's answer is
  bound right after it, before any other request, and only if the URL is this portal's `update.seam` with one numeric
  ID. A lost answer leaves the job `creation_ambiguous` (the local checkpoint keeps `creating: true`): nothing creates
  a second draft until a person checks Não Protocolados.
- **Which draft is open.** On TRF5 1G (read-only capture, 12/2026) `update.seam?idProcesso=N` built from the ID
  opens a draft page that never names N, so a URL proves nothing. A draft is opened only by a link the portal gave:
  the Incluir answer (kept in the local checkpoint) or its Não Protocolados row, whose link carries the portal's `ca`
  token (searched by the author's CPF). A draft bound before its author was added is not listed that way: it is
  reopened by its *locator*, the Incluir link the core binds with the ID in the same transaction (local runs keep it
  in the checkpoint). The core never shows the locator (not in events, progress, audit or status). TRF5's Incluir
  answers `update.seam?idProcesso=N&id=N` *without* `ca` (live run, 12/2026); that link is kept all the same, but it
  is followed only in a brand-new session and only with proof that the page is draft N: the portal's `ca` token in
  the link, or a page that names exactly that `idProcesso`. TRF5 gives neither (its draft page never names the ID),
  so there a draft that stopped before its author stays with a person; a portal whose page names the ID is reopened.
  The reopened page must also show the reviewed classification; a missing locator, or one that fails or proves
  nothing, stops the job for a person (`needs_human`) and never creates the draft again. A page that names
  another `idProcesso` is a mismatch; a page opened by a built URL without evidence is inconclusive; in both cases
  nothing is written. A resumed draft must also show, in its "Dados iniciais" tab (`form`), the reviewed area,
  jurisdiction and class before anything is written.
- **Tabs.** Each area is read from its own tab: `assunto` (subjects and their search), `tabPartes`,
  `processoPrioridadeProcesso`, `novoAnexo`, `informativo`, `form`. A Não Protocolados link (`tab=form`, with the
  `cid` of the session that listed it) opens "Dados iniciais", without the subject list (live run, 12/2026); the
  Incluir link opens `assunto`. So subjects are never read from the page a link opens.
  A full TRF5 creation switches tabs with the current ViewState of the proven editor. A transient read failure
  reopens the editor from its verified link. Uploads still start with a fresh upload view for each PDF.
- **Resume.** A full run re-reads a draft it resumes, reopens each recorded phase the draft no longer satisfies (a
  subject removed by hand, say), stops before any write on a conflict, and always ends with `verify`.
- **Identity.** Each party row is read field by field (`NAME - [OAB UF000 -] CPF|CNPJ: number (ROLE)`): the author
  is the row with its CPF, its whole normalized name and an author's role (an attorney or a homonym never counts); the
  attorney by CPF, whole name, OAB and the ADVOGADO role; a public body by CNPJ and role. The author's row must show
  the reviewed role itself (`AUTOR` by default), not any author role; a passive body's row its reviewed role (`RÉU`). PJe adds by itself, to the
  active pole, the lawyer whose certificate logged in (an ADVOGADO row with OAB and that CPF; live run, 12/2026): one
  such row is expected only when the session records an A1 login and that holder's CPF (`auth.record`); a password
  or A3 login, or a session from the cache, proves no holder, and the row (or a second one) is `needs_review`. An address is reused only
  with the same CEP *and* number; a priority counts only in the priority grid. `verify` compares whole sets: an extra
  subject, party or priority is `needs_review`.
- **Fail closed until proven live.** Whatever depends on PJe behaviour not yet observed live refuses instead of
  inferring success: a search counts as complete only on positive evidence (the first answer is page 1, every page
  before the last holds the portal's capacity, 20 on TRF5, a page without a slider holds fewer, the answer echoes the
  filter and carries no message); the Remover needs the ViewState of the very answer it comes from; a draft is
  reopened by its locator only in a brand-new session; each PDF is followed by a new read of the list.
- **Partial lists.** A grid is read from its own rows only (PJe nests modal tables inside the action cells): a data
  row that cannot be read, a visible datascroller (a hidden one, `display: none`, means one page) or a count that does
  not match the rows read makes the list inconclusive. A grid that is not rendered at all is not an empty one: a pole
  or the priority area counts as empty only with its grid rendered without rows, or a message saying so ("Nenhum
  registro encontrado") (subjects, parties, priorities, documents, Não Protocolados): the
  run stops resumably (`portal_unavailable`) and nothing is called verified. Party rows are read from their data cell;
  the text after the role (the party's representation) is not part of its identity.
- **Documents.** They come from `ArtifactRef`s resolved in the filing's tenant (`core.artifacts`); the bytes checked
  are the bytes uploaded. Each is uploaded under its reviewed name (folded to ASCII, as before): that is the name in
  the case. The final names must be unique once normalized, checked before login. TRF5 stores a supporting
  document's description as its file name without `.pdf`, whatever the row's `descDoc` sends (live run, 12/2026; the
  field that would set it was not found): a supporting description that reads otherwise (accents, case and spacing
  aside) is refused before login, and the stem is what `verify` expects. A listed row is an item's only by
  that name, its type and description, one row per item and one item per row, in the manifest's order; a PDF on the
  draft that the manifest lacks, a wrong type, a duplicate, a row two items claim or another order is `needs_human`.
  A round stops at the first row that fails, including a save PJe answers with HTTP 200 and a validation message, and
  reads the list again before sending anything else. A saved supporting PDF keeps its row in the upload area (live run,
  12/2026): before a supporting PDF is sent, the upload area's rows must be, one for one, the supporting rows of the
  complete document list (the main petition once, aside); any other state stops before anything is sent. The Informativo grid shows each document's Id and, in its
  download link, a 40-hex `numeroDocumento`; its meaning is not confirmed. Bytes count as proven only when that value
  is the SHA-1 of the document's bytes; otherwise the name is limited evidence and `verify` records
  `hash_unverifiable`. Answers are ISO-8859-1; the client decodes by the declared charset.
- **Não Protocolados.** The GET lists all of the account's drafts, including old ones that are not the
  integration's: that listing is never read. Every search, resume lookup and deletion filters by the author's name
  and/or CPF and pages only through the filtered result; a search without a filter is refused before any request.
  Results come 20 per page, with no result count; the pages come from a
  `rich:inputNumberSlider` in its own form after the grid (found by structure, not by its generated ids). Columns:
  actions (open link with `ca`, Remover), checkbox, process (class, subject, then the poles in their own element as
  `ACTIVE X PASSIVE`), situation. The ID is not shown as text: it is the `idProcesso` (and `id`) of the row's one
  opening link. A search is complete only when every page of the slider was read, each answer is the page asked for
  with the same number of pages, every page before the last holds as many rows as the first and no row was unreadable.
- **Deletion.** It needs the author's CPF (the search filter) and full name. The search must be complete and list the
  draft exactly once, its link naming exactly the ID and its active pole being the author's whole name. The run then
  goes back to that row's page (the Remover is indexed by the row's position on the page shown and carries that page's
  `firstResult`/`page`) and takes the row, its Remover and the ViewState from that one answer. Two independent proofs
  confirm it: a complete new search without the draft, and the draft's own row link (with its `ca`, kept before the
  Remover) landing, in a new login, on the portal's error page (a redirect to, or a meta naming, `error.seam` or
  `errorUnexpected.seam`). A search alone cannot: a page that omits the row looks like a page without the draft.
  Without a new login for the proof nothing is sent. A guard that fails raises `FilingRejected` (nothing was sent);
  an unconfirmed deletion leaves it uncertain.
- **Public bodies.** TRF5 answers the lookup, each result page and the selection with a partial A4J region and no
  `<form>` (live run, 12/2026): every id carries the lookup form's prefix (`preCadastroPessoaFisicaForm:`). Each
  answer is read in that region (or in the form, when it comes whole) and posted with the lookup form's own fields
  merged with the region's. The result grid is the one `rich-table` with that prefix; each row is selected by the link
  inside its `radionButtonOrgao` div (an image of a radio, not an input); the page slider after the grid posts the
  A4J action of its own `onchange`. Every page the slider announces is read, each answer must be the page asked for, and a
  row's CNPJ comes from its cells, not its action; a row without one CNPJ, or a partial lookup, is inconclusive
  (`portal_unavailable`, retryable). The CNPJ must appear once in the whole result; the selection, made on that row's
  own page, must show that CNPJ and no other before **Inserir**.
- **No personal data in logs or events.** Events carry codes, counts and references (`doc-01`, `party-active-01`);
  logs carry exception class names, never an exception's text (some quote a label or a name the user gave) nor a raw
  traceback, the background fill's included. `filing-steps.json` holds the same, and a run's recorded error is a typed
  error's fixed text or a class name. For a live check on the lawyer's machine, `--diagnostics` (or
  `PJE_FILING_DIAGNOSTICS=1`) also logs the call's reference and the code locations the error went through (the
  code's file, line and function only); it is off by default and never applies inside a hosted call. In that mode
  an answer that left a step inconclusive is also kept for inspection in `PJE_FILING_DIAGNOSTICS_DIR` (default
  `~/.cache/jurisync/pje-diagnostics`), sanitized: the text's and the values' letters as "x", runs of five or more
  digits as zeros, no ViewState, no query string in links; only the file's name is logged.

Local runs hold a lock on the checkpoint for the whole operation (one process per run). They hash each payload PDF
and store it once in `<run>/artifacts`; the checkpoint pins the portal, the tenant and the documents (sha256, size,
pages), and a payload that changes any of them is refused before login. Local writes are for TRF5 1G only. A single
stage (`author`, `main-document`...) does only what it names and leaves the run `partial`; only a full run that
passed `verify` is `complete`. `status` reads the local files only (no PDF is opened, nothing is written); a
checkpoint or `filing-steps.json` written by an older version is read through an allowlist that drops names, file
names and free error text.

## Codex desktop chat and MCP

The PJe MCP exposes `pje_get_draft` for current classification choices,
subject choices, and **Não Protocolados** checks. `pje_fill_draft` exposes the
CLI's create/fill stages and requires `PJE_ALLOW_DRAFT_WRITES=true` in the MCP
process. Neither tool exposes **Protocolar**.
`pje_search_pending_drafts` searches **Não Protocolados** by party name, CPF, or
both (one of them is required), reading every page of the filtered result, without
requiring a filing run. The run-less tools use TRF5 1G; the local write stages are
for TRF5 1G only, and their guards (portal, the run's pinned portal and office, an
unanswered creation) run before any login.

Migrating callers of the two tools changed in this version:

```text
pje_search_pending_drafts {cpf}            before: result = [{draftId, draftUrl, summary}, ...]
                                           now:    result = {drafts: [{draftId, draftUrl, summary,
                                                   summaryTruncated?}], returned, total, next, complete}
                                                   next = {offset: n} reads on; complete=false means some page
                                                   or row could not be read: an absence then proves nothing
                                                   a link longer than 2048 characters is left out:
                                                   draftUrl = null and draftUrlTooLong = true (never cut)
pje_delete_draft {draftId, authorName}     now also requires authorCpf (the search filter); authorName is the
                                           author's full name as PJe shows it in the active pole; deleted only
                                           with both proofs, otherwise uncertain (see Deletion)
```

Outputs of the single local stages in this version:

```text
create          {draftId, draftUrl, stage: "created", completed}: draftUrl is Incluir's link again (the run's
                locator; on TRF5 it has no ca token)
create-fill     {draftId, completed, items?, documentStates?}; fill and the single stages the same
subject-options needs the run's payload (the draft is found by its author) unless the checkpoint's draftUrl has
                the portal's ca token; otherwise refused before any login (TRF5's Incluir link has none)
status          pje.areas.documents = "inconclusive" whenever pje.documents = {checked: false}
error (status)  a typed error's fixed text, or only the exception's class
```

The inspection and write tools take a `runId` and read `payload.json` and `checkpoint.json` from
`$JURISYNC_FILING_DIR/<runId>` (default:
`~/.local/share/jurisync/filings/<runId>`). Prepare Victor's reviewed payload
with `--out` set to that same directory. Keep one unique run ID per draft;
after **Incluir**, reuse its checkpoint and never call `create` again for that
run. The desktop workflow is described in
[Victor's filing skill](../../customers/victor/skills/victor-pje-filing/SKILL.md).
The local Codex desktop setup already registers this PJe MCP server. Ordinary
ChatGPT chat needs a separate local plugin connection to use these tools.

## Payload

The agent no longer needs to write this payload by hand: it writes the portal's generic request (`pedido`, keyed by
the catalog ids, shape and example in `docs/protocolo/guias/<portal>.md`, section "Formato do pedido") and
`python -m jurisync.connectors.pje.filing.generic validate --request pedido.json` checks it against the portal's
catalog and what the engine covers, without any login. `create-fill --request pedido.json --run DIR` and
`verify --request pedido.json --run DIR` write `DIR/payload.json` (this format) and run the stages `create-fill` and
`status-check` with `DIR/checkpoint.json`.

The current working mock payload is private at
`~/.local/share/jurisync/pje-draft-payload.json`. Its shape is:

```json
{
  "portal": "trf5-1g",
  "classification": {
    "area": "DIREITO PREVIDENCIÁRIO",
    "jurisdiction": "PE / Petrolina",
    "judicialClass": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)"
  },
  "subjects": [
    {"search": "Assistencial", "code": "11946", "name": "Pessoa com Deficiência"}
  ],
  "authorCpf": "<CPF do autor>",
  "author": {"name": "<nome esperado no cadastro do PJe>", "address": {"cep": "<8 dígitos>", "numero": "<número>"}},
  "attorney": {
    "cpf": "<CPF da advogada>",
    "name": "GRAZIELE ALVES DA SILVA",
    "oabNumber": "48647",
    "oabState": "PE"
  },
  "passive": {
    "search": "inss",
    "cnpj": "29979036000140",
    "name": "INSTITUTO NACIONAL DO SEGURO SOCIAL - INSS"
  },
  "otherParticipants": [
    {
      "role": "ÓRGÃO DE CUMPRIMENTO",
      "search": "ceab",
      "cnpj": "29979036001465",
      "name": "CEAB-DJ INSS"
    },
    {
      "role": "FISCAL DA LEI",
      "search": "ministério público",
      "cnpj": "26989715005414",
      "name": "MINISTERIO PUBLICO DA UNIAO"
    }
  ],
  "characteristics": {
    "claimValue": "5.000,00",
    "legalAid": true,
    "injunction": false,
    "priority": "Juízo 100% Digital"
  },
  "documents": {
    "main": {
      "path": "/absolute/path/peticao.pdf",
      "type": "Petição inicial",
      "description": "Petição inicial"
    },
    "supporting": [
      {
        "path": "/absolute/path/anexo.pdf",
        "type": "Documento Comprobatório",
        "description": "anexo"
      }
    ]
  }
}
```

The example identifiers and classifications reflect the captured mock case;
replace them for each real matter. PDF paths must exist on the machine running
the script. The live TRF5 upload panel shows PDF files up to 10.0 MB; this
client uses a conservative 10,000,000-byte limit per file. DOC/DOCX sources
must be converted before this adapter receives them. `number` is an optional
document field; supporting `description` defaults to the filename stem and, on
TRF5, must be that stem (PJe stores it whatever is sent). Victor's split
supporting PDFs set `number` to the volume fraction (for example, `1/2`) and
carry it in the file name, which is the description PJe shows.
`claimValue` uses Brazilian currency format, and `legalAid` and `injunction`
are JSON booleans. Omit `characteristics` or `documents` only when intentionally
stopping before those stages.

### How selections are resolved

| Item | Payload search input used now | Result selected or checked | Other lookup fields shown by PJe |
| --- | --- | --- | --- |
| Area, jurisdiction, class | Exact displayed labels | Script reads each option's current value after the preceding selection refreshes the list. The captured jurisdiction value was `30`; it is not stored in the payload. | No alternate lookup implemented. |
| Subjects | Each `subjects[].search` text | Each code and name must match one result row; subjects are added in array order. | Code/name are result identifiers; searching directly by code has not been verified. |
| Author | `authorCpf`; optional `author.address.cep` | `author.name` must match the person PJe returns; the CPF is masked for the form. A unique registered address with the requested CEP is reused, otherwise PJe's CEP suggestion is selected and `author.address.numero` is required. | The name is a returned identity field, not a second search mode in this implementation. |
| Attorney | `attorney.cpf` | Returned `attorney.name`; associated row must contain the CPF, name, and `attorney.oabState` + `attorney.oabNumber`. | The attorney form also shows OAB number and UF inputs. Searching by OAB instead of CPF is not implemented or verified. |
| INSS and other public bodies | `search` name text | Select the unique row with `cnpj`, then associate it with the chosen pole or `role`. | The name search may return multiple rows; CNPJ identifies the intended result. Direct CNPJ search has not been verified. |
| Priority and document types | Exact displayed labels | Script reads current select values from PJe. | Numeric option values from captures are not stable payload values. |

PJe's benefit choice in this flow is the **Assunto** lookup. The integration can
now list its current choices without adding one to a draft:

```bash
.venv/bin/python -m jurisync.connectors.pje.filing \
  --stage subject-options \
  --checkpoint /home/gabriel/.local/share/jurisync/pje-draft-checkpoint-new.json \
  --search "Incapacidade Temporária" --page 1
```

The response contains each result's exact code, leaf name, full subject path,
and the total result count. Search again with `--page 2` when needed. A broad
term may return other legal areas, and PJe omits subjects already attached to
the queried draft. Check the intended area and exact code before selection.
Historical TRF5 filings can have several associated Assuntos. Supply one or
more distinct entries in `subjects`; each is looked up and verified on the
draft. The older singular `subject` form remains accepted. Resolve the full
subject set from the petition and case review before filling a real draft.

The logged-in certificate user is not an `attorney` payload entry: PJe adds that
lawyer to the active pole by itself, and the check expects that row only when
the session proves an A1 login and its holder (see Identity). The script
explicitly associates Graziele by CPF. Review the actual Partes tab before protocol.

## Run and review

Certificate and 2FA settings come from the environment: `PJE_A1_P12`,
`PJE_A1_PIN`, and `PJE_TRF5_2FA_DATA` or `PJE_TRF5_2FA_QR`. Keep them out of
the JSON payload. With those values loaded:

```bash
.venv/bin/python -m jurisync.connectors.pje.filing \
  --stage create-fill \
  --payload /home/gabriel/.local/share/jurisync/pje-draft-payload.json \
  --checkpoint /home/gabriel/.local/share/jurisync/pje-draft-checkpoint-next.json
```

Use a new checkpoint filename for each new draft. **Incluir** creates the
draft; the script reserves the creation in the checkpoint before it and saves
the ID right after it. A later
failure does not erase that draft. Resume the same draft with `--stage fill`,
the same payload, and that checkpoint. `--stage documents` only handles the
PDFs on an existing draft. These stages authenticate once per run and keep the
same session for that run.

The sequence is:

1. Select area, jurisdiction, then class, and press **Incluir** to create the draft.
2. Search and associate each subject, then the author, attorney, passive INSS, CEAB, and Ministério Público.
3. Save Justiça gratuita, tutela/liminar, and valor da causa; separately include Juízo 100% Digital when requested. Set `priority` to `false` or omit it to leave the priority list unchanged; `"NÃO"` is not a PJe option label.
4. Upload and save the single main petition PDF, then upload, classify, and save each supporting PDF. Read the **Informativo** document grid back to confirm them.
5. Confirm the draft appears in **Não Protocolados**. Open it in PJe and review all fields and PDFs. Submit **Protocolar** manually when the real case is ready.

The individual direct-request actions and readbacks were exercised on mock
draft `4167920`, including the documents. A full `create-fill` run from an
empty new draft through documents has not yet been exercised in one invocation.
The final protocol request and its signing or result flow have not been mapped.

## Abrir o rascunho logado no navegador do cliente (revisão humana)

`pje_create_draft_handoff` deixa o advogado revisar um rascunho de **Não Protocolados** no próprio navegador, já
logado, sem extensão. Quem executa os passos é o agente do cliente, com qualquer navegador que ele controle. O valor
dos cookies nunca passa pelo modelo nem pela resposta da tool.

### O que foi provado ao vivo (TRF5 1G, 12/2026)

Um login feito no servidor deixa cookies de `pje1g.trf5.jus.br` (`JSESSIONID` e `KEYCLOAK_IDENTITY` em `/pje`,
`PJE-TRF5-1G-StickySessionRule`, `ROUTER_ID` e os do balanceador F5 `trf50...` em `/` e `/pje`,
`OAuth_Token_Request_State` em `/`) e de `sso.cloud.pje.jus.br` (o Keycloak central). Num navegador limpo, mesmo de
outro IP, o rascunho abriu logado com três passos: abrir `https://pje1g.trf5.jus.br/robots.txt` (não seta cookie),
gravar só os cookies do host do tribunal por `document.cookie` (com `path` e `secure`) e navegar até o link do
rascunho em Não Protocolados, com `ca` e `cid`. A aba **Protocolar inicial** mostra o resumo completo.

### Fluxo

1. **Tool** (`connectors/pje/server.py`, `filing/handoff.py`). Identifica o rascunho por `draftId` + `authorCpf`
   (e `authorName`, opcional, conferido no polo ativo), como `pje_delete_draft`. A identificação por execução
   (`runId`) não é oferecida: as pastas de execução são locais e a tool só funciona no hospedado. Antes de qualquer
   login, verifica a concessão de escrita (`PJE_ALLOW_DRAFT_WRITES=true`), o formato de `draftId` (só dígitos) e de
   `authorCpf` (11 dígitos, com ou sem pontuação), o portal (PJe JSF com
   `PjeFilingProfile`, hoje só `trf5-1g`), a existência do endpoint de troca neste processo e a vaga do escritório
   (no máximo 3 códigos pendentes). Faz então **um login novo e dedicado** (`fresh_opener`, sob as regras do pool;
   nunca a sessão de leitura nem o cache de cookies), acha o rascunho por uma busca completa pelo CPF do autor
   (`PendingStep.find`) e exige que o link da linha traga o token `ca`. Guarda só os cookies cujo domínio é
   exatamente o host do portal: os de `sso.cloud.pje.jus.br` (que abririam qualquer PJe da conta) e os de domínio
   pai ficam de fora. O login não é encerrado (o navegador continua com ele); o cliente HTTP do servidor é fechado.
   Um argumento fora do esquema da tool recebe `invalid_input` com o nome do campo, nunca o valor dado (o núcleo
   troca o texto do Pydantic, que repetiria o CPF, em `core/mcp.py`).
2. **Código** (`core/handoff.py`). 256 bits de `secrets`, válido por 120 s, preso ao escritório e à origem
   `https://<host do tribunal>`, guardado só na memória do processo. A resposta da tool traz `exchangeUrl`
   (`https://<jurisync>/handoff`, sem o código), `openFirst` (`https://<host>/robots.txt`), `snippet` (que leva o
   código), `steps`, `expiresAt`/`expiresInSeconds` e `aviso`. O snippet confere que está na origem do tribunal, faz um
   `POST` com o corpo `{"code": "..."}` enviado como texto (`text/plain`, requisição CORS simples, sem preflight;
   `credentials: 'omit'`), confere que o link volta para a mesma origem, grava os cookies e navega.
3. **Troca** (`hosted/handoff.py`, `POST /handoff`). Sem token: o código é a credencial e vai só no corpo, nunca na
   URL; o caminho que o Caddy e o uvicorn registram é só `/handoff`, e a rota não registra nada do corpo. Antes de
   ler o código, a rota exige o esquema efetivo `https` (o `X-Forwarded-Proto` só vale vindo do proxy deste host,
   `throttle.behind_local_proxy`); em HTTP, 404 sem consultar nem gastar o código. A busca compara o digest do código
   com todos os pendentes (tempo constante). A primeira chamada que chega ao registro gasta o código, qualquer que
   seja o resultado; código usado, expirado, de outra origem ou de escritório que deixou de ser atendido recebem o
   mesmo 404 sem corpo. Uma chamada sem `Origin`, ou com um corpo que não traz um código bem formado, recebe 404 e não
   gasta o código. Só o sucesso leva `Access-Control-Allow-Origin`, com a origem do tribunal daquele código (nunca
   `*`, nunca credenciais), e `Cache-Control: no-store`. A resposta é `{draftUrl, cookies: [{name, value, path,
   secure}]}` e o registro é esvaziado logo depois. Não há rota `OPTIONS`.
4. **Auditoria**. Cada evento (`emitido`, `entregue`, `expirado`, `origem recusada`, `recusado`) vai para a
   auditoria do escritório (`jurisync-hosted history`) com o portal e o número do rascunho, sem valores.

No MCP local (stdio) não há servidor HTTP que o navegador alcance: a tool responde `not_supported`, sem login, com o
próximo passo (usar o conector hospedado ou abrir o rascunho no próprio PJe). O `jurisync-http` local também não monta
a troca: de uma página `https` do tribunal, um `fetch` para `http://127.0.0.1` cairia no bloqueio de conteúdo misto.

### Quem recebe o código

A troca **não prova qual escritório recebe** a sessão, e isso é uma decisão de desenho. O navegador que roda o snippet
não se autentica no Jurisync: pedir login ou token no navegador do cliente traria de volta o problema que o handoff
resolve. O código segue o padrão de um código de autorização OAuth: é um portador de 256 bits, de uso único, válido por
120 s, preso à origem do tribunal do rascunho, e só é entregue na resposta da tool, dentro da conversa MCP autenticada
do escritório emissor (OAuth do hospedado). Quem apresentar o código primeiro, da origem certa e dentro do prazo,
recebe a sessão; com A e B habilitados no mesmo servidor, o código de A só é aceito na origem do tribunal de A e uma
única vez, e a auditoria registra a entrega no escritório A.

Risco residual: se o código vazar da conversa de A (cópia para outra pessoa, transcrição compartilhada, log do
cliente MCP) e alguém o usar antes de A, numa página da origem do tribunal e dentro de 120 s, essa pessoa recebe a
sessão do advogado de A. A conferência de origem não impede isso, porque qualquer navegador pode abrir a página do
tribunal. O que limita o dano é o prazo de 120 s, o uso único (A percebe a falha, porque seu código já foi gasto, e a
auditoria mostra o `entregue`) e o limite de 3 códigos pendentes por escritório.

### Riscos e recomendações

- **O cookie equivale ao certificado do advogado.** Quem tiver a sessão pode protocolar em nome dele até ela expirar.
  Por isso a tool fica atrás da mesma concessão de escrita dos rascunhos, os cookies nunca aparecem na resposta, o
  código vale uma vez e por 2 minutos, e só os cookies do host do tribunal saem (nunca os do SSO central).
- **Perfil limpo.** Abra numa janela anônima, num perfil novo ou no navegador embutido, sem outra sessão do PJe.
  Feche a janela ao terminar.
- **Nada de Protocolar pelo agente.** A descrição e os `steps` mandam o agente mostrar o rascunho ao usuário e nunca
  clicar em Protocolar nem alterar o rascunho por conta própria.
- **Cookies acessíveis à página.** `document.cookie` não cria cookie `HttpOnly`: enquanto a janela estiver aberta, um
  script da própria página do tribunal consegue ler a sessão.
- **Memória do processo.** O Python não apaga strings da memória; o registro deixa de referenciar os valores ao
  responder ou expirar. Um reinício do servidor perde os códigos pendentes (basta pedir outro).

### Habilitação no hospedado

A tool é uma escrita concedida (`registry.py`: `write_grant="PJE_ALLOW_DRAFT_WRITES"`): fica fora do `tools/list` e
recusa a chamada do escritório sem a concessão. Hoje `hosted/cli.py` (`NEVER_HOSTED`) não guarda
`PJE_ALLOW_DRAFT_WRITES` no cofre, então nenhum escritório hospedado vê a tool até que essa decisão mude. A troca só é
montada quando o endereço público do hospedado é `https`. Os códigos ficam na memória de um processo: o hospedado roda
um processo só (o pool de sessões também é em memória); com vários processos, a emissão e a troca precisariam de um
armazenamento comum.

### Limitações que ainda pedem teste ao vivo

- **CSP da página neutra.** Se `robots.txt` (ou a página escolhida) vier com `Content-Security-Policy` que restrinja
  `connect-src`, o `fetch` para o domínio do Jurisync é bloqueado. O teste ao vivo foi feito gravando os cookies sem
  esse `fetch`.
- **Cookie `HttpOnly` pré-existente.** Se o navegador já tiver um cookie `HttpOnly` do tribunal com o mesmo nome e
  caminho (uma sessão anterior), `document.cookie` não o sobrescreve e o rascunho abre na sessão antiga (ou deslogado).
  Daí a recomendação de perfil limpo.
- **Aba Protocolar inicial.** O link de Não Protocolados abre "Dados iniciais" (`tab=form`); a URL que abre direto na
  aba **Protocolar inicial** ainda não foi mapeada, então o usuário clica nela.
- **Cookies de domínio pai.** Só saem cookies do host exato; se o TRF5 depender de algum cookie de `.trf5.jus.br`, o
  teste ao vivo mostra.
- **Duração da sessão.** O tempo até a sessão entregue expirar no PJe não foi medido.

## When PJe is slow or a run stops halfway

PJe times out, answers a postback with a partial page, or drops the login. The draft client is built so a stopped run
can be continued from PJe's own state instead of started over.

- **Reads are retried.** A GET, and the postback that reads the document list, are repeated after 2 s and 5 s when they
  time out, the connection drops or PJe answers 5xx or an error page (`filing/retry.py`). A write postback is never
  repeated blindly.
- **Documents are reconciled in rounds** (`DocumentsStep.ensure`). Each round matches the draft's list with the
  manifest, uploads what is missing in manifest order, and reads the list again, up to 3 rounds. The type select and
  its options are read from the registration answer, which holds every row; the answers to the row actions are
  partial pages. A conflict (another type, a copy too many, an extra PDF, another order) stops the run for a person.
- **Each document has a state** in the checkpoint (`documentStates`, keyed `doc-01`, `doc-02`...).
- **`pje_get_draft_status` with `checkPje=true` runs the read-only inspection**: `areas` (listed, subjects, parties,
  characteristics, documents: `verified`, `missing`, `needs_review` or `inconclusive`) and `documents` by reference
  (`ok`, `missing`, `wrongType`, `duplicates`, `unexpected` count, `ordered`, `complete`). `next` says what to do:
  `resume`, `needsHuman: ...` or nothing.
- **Continue with `resume`**, not `create-fill` (which would create a second draft). It runs `fill` in the background on
  the same draft: finished phases are skipped by their fingerprint, and the documents phase uploads only what PJe's list
  still lacks. The single-stage calls (`documents`, `characteristics`, ...) run inside the tool call, which can expire
  while the portal is slow.
- **Background fills borrow the server's pooled login** instead of logging in again, and a certificate login that stops
  short is repeated once after the TOTP window changes. A start that failed before it reached the checkpoint appears in
  the status as `lastStartError`.

## Historical document types in Minhas petições

The authenticated **Painel do Advogado** is
`/pje/Painel/painel_usuario/advogado.seam`. Its `tabPeticoes` tab opens
**Minhas petições**. The `pedidoPeticaoForm` can filter by CNJ process number
and inclusion/juntada dates. Results show process number, document description,
PJe document type, and document/receipt links. PJe permits at most **12 months**
between search dates. A read-only search on 2026-10-05 used
05/10/2025–05/10/2026 and one authenticated session for ten process-number
queries. The grid displays at most 16 rows per page.

| Process | Rows seen / reported | Relevant saved types |
| --- | ---: | --- |
| `0000100-00.2026.4.05.8308` | 16 / 18 | Laudos → Laudo Médico; PA → Processo Administrativo; quesitos and procuração → Outros Documentos |
| `0000101-00.2025.4.05.8303` | 16 / 32 | Later identity/residence bundle and certificates → Outros Documentos; initial package is beyond the visible page |
| `0000103-00.2026.4.05.8303` | 12 / 12 | Comunicado, laudos, quesitos → Documento Comprobatório; PA → Processo Administrativo |
| `0000102-00.2026.4.05.8304` | 15 / 15 | Comunicado and laudos → Documento Comprobatório; PA → Processo Administrativo |
| `0000104-00.2026.4.05.8308` | 16 / 16 | Comunicado → Carta de Concessão; comunicado de cessação → Carta de Indeferimento; laudos → Laudo Médico; contrato de honorários → Documento Comprobatório |
| `0000105-00.2025.4.05.8303` | 16 / 18 | PA → Documento Comprobatório; procuração → Outros Documentos |
| `0000106-00.2026.4.05.8303` | 10 / 10 | Comunicado → Carta de Indeferimento; contrato e procuração → Instrumento de Procuração; PA → Processo Administrativo |
| `0000107-00.2026.4.05.8308` | 14 / 14 | Comunicado and laudos → Documento Comprobatório; procuração → Instrumento de Procuração; PA → Processo Administrativo |
| `0000109-00.2025.4.05.8303` | 11 / 11 | Comunicado and laudos → Documento Comprobatório; procuração → Outros Documentos |
| `0000108-00.2025.4.05.8303` | 14 / 14 | Comunicado and laudos → Documento Comprobatório; procuração e contrato → Outros Documentos |

For a **new initial petition** payload, use the stable filename rules first
and inspect content when the type remains uncertain:

| Source document | Proposed PJe type | Review condition |
| --- | --- | --- |
| Main petition | Petição inicial | Exactly one main petition. |
| Valor da causa / RMI calculation | Planilha | A later calculation petition used Planilha de Cálculo; keep that separate from the initial value sheet. |
| Author's RG or identity card | Documento de Identificação | A family member's or representative's ID in a combined proof bundle may be Documento Comprobatório. |
| Procuração; contract | Outros Documentos | Matches the collaborator's current instruction. Historical filings also used Instrumento de Procuração for powers of attorney and Documento Comprobatório for a fee contract. |
| Quesitos | Outros Documentos | One historical filing used Documento Comprobatório; retain the collaborator's requested default. |
| Administrative process / PA | Processo Administrativo | Prefer the specific type; one historical case used Documento Comprobatório. |
| Comunicado de decisão | Carta de Indeferimento or Carta de Concessão | Read the decision outcome: explicit denial → Indeferimento; explicit grant → Concessão. A cessation or refusal to extend an existing benefit needs review. Historical generic labels are not reliable evidence of the outcome. |
| Medical reports and exams | Laudo Médico or Documento Comprobatório | Choose from the actual content and the intended filing convention; both occur in initial packages. |
| CNIS/CTPS, residence, rural/family/LOAS evidence | Documento Comprobatório | The general fallback applies to supporting evidence of this kind. |

### What the decision letters actually say

The eight available PDFs behind the visible **Comunicado de decisão** rows
were inspected on 2026-10-05, including rendered pages where text extraction
failed. Personal names and benefit numbers are omitted here.

| Process | PDF content | Saved PJe type | Content-based route |
| --- | --- | --- | --- |
| `0000103-00.2026.4.05.8303` | Medical review did not recognize incapacity; an existing benefit was not extended | Documento Comprobatório | Review as non-extension/cessation |
| `0000102-00.2026.4.05.8304` | BPC right not recognized; request denied | Documento Comprobatório | Carta de Indeferimento |
| `0000104-00.2026.4.05.8308` (decision) | Explicit *Deferimento do Pedido* and recognized right to benefit | Carta de Concessão | Carta de Concessão |
| `0000104-00.2026.4.05.8308` (cessation) | Rehabilitation completed; existing benefit ended | Carta de Indeferimento | Review as cessation; it is not an initial denial |
| `0000106-00.2026.4.05.8303` | Explicit *Indeferimento do Pedido* | Carta de Indeferimento | Carta de Indeferimento |
| `0000107-00.2026.4.05.8308` | Explicit *NEGADO* | Documento Comprobatório | Carta de Indeferimento |
| `0000109-00.2025.4.05.8303` | Explicit *Indeferimento do Pedido* | Documento Comprobatório | Carta de Indeferimento |
| `0000108-00.2025.4.05.8303` | Explicit *NEGADO* | Documento Comprobatório | Carta de Indeferimento |

Thus, the title *Comunicado de decisão* does not determine the type, but the
decision text usually does: five of eight are direct denials, one is a grant,
and two concern ending or not extending an existing benefit. Four direct
denials were historically saved as Documento Comprobatório, so the saved PJe
type is a record of user choice, not a dependable semantic label. For a new
draft, extract the operative decision language and route clear denials and
grants by outcome. Victor's preparation workflow flags cessation/non-extension,
illegible pages, mixed decisions, and missing operative language and assigns
`Outros Documentos` as the upload fallback. Review the flagged list before
manual protocol.

Do not route a document only because its name contains a keyword: later
**Manifestação**, **Petição (outras)**, **Réplica**, and appeal filings in these
same processes use procedural types, and combined PDFs may need a different
type from their individual components. The shared PJe script accepts an
explicit `type` per PDF and checks that PJe offers that label.

### Advbox filename coverage

A review of ten `00-PROTOCOLAR` client folders found many stable filename
patterns (`VALOR DA CAUSA`, `DOCUMENTO DE IDENTIFICAÇÃO`, `CNIS E CTPS`,
`PROCURAÇÃO`, `QUESITOS`, `PA`) plus these cases requiring another step:

| Actual filename pattern | Handling before PJe upload |
| --- | --- |
| `COMUNICADO DE DECISÃO` / `COMUNICAÇÃO DE DECISÃO` | Read the decision outcome; the filename does not say grant, denial, or cessation. |
| `INFBEN`, `DESPACHO`, process-number-only PDF | Inspect content and decide whether the file belongs in the initial filing. |
| `LAUDO INSS`, `LAUDO MÉDICO ADMINISTRATIVO`, `DOCUMENTOS MEDICOS`, `LAUDOS MÉDCIOS E RECEITUARIOS` | Recognize spelling and wording variants, then inspect where the medical-document type is uncertain. |
| `FORMULARIO LOAS E CADUNICO`, `DOCUMENTOS DO GRUPO FAMILIAR`, `COMPROVANTE DE REQUERIMENTO` | Treat as supporting evidence after confirming its role in the case. |
| Two rural-proof or CNIS PDFs; petition in both DOCX and PDF | Keep distinct evidence when relevant; compare possible duplicate or alternate petition versions before choosing files. |
| `PETIÇÃO.doc`, `PETIÇÃO INICIAL.docx` | Identify the main petition and convert the selected version to PDF before upload. |

Numeric prefixes, generated suffixes, `(ATUAL)`, accents, capitalization, and
extra spaces can be normalized for filename matching. A specific known match
may bypass content classification; unknown, mixed, or conflicting matches go
to content inspection, then Victor's flagged `Outros Documentos` fallback if
their type remains uncertain.

**Minhas petições** provides historical submissions associated with the logged-in
lawyer; it is not a verified inventory of every document in a process. The
current `filing` package reads the new draft's **Informativo** document grid but
does not yet expose a historical **Minhas petições** search command. For a new
draft, review each Advbox file, choose its PJe type, and provide a PDF path in
the payload. A protocol folder can also contain editable petition drafts,
older process PDFs, or duplicate files.

## Author address capture

`author.address` is optional. The direct request adapter opens **Endereços**
for the author and compares registered rows by CEP. If a row with that CEP is
already selected, it continues. If another row is selected, it selects the
matching row, saves **Atualizar Parte**, then reopens the editor to verify the
selected CEP. If no row matches, it uses PJe's CEP suggestion, fills the
required `numero` and optional `complemento`, clicks **Incluir**, saves the
party, and rereads the selected CEP. A CEP with multiple or no suggestions
requires manual review. No address in the payload leaves the optional PJe
address flow unchanged.

The focused browser capture
`~/.local/share/jurisync/captures/pje-address-manual-20261006-150811.mitm`
maps an existing author's address edit on PJe 1G:

1. **Adicionar endereço** renders the existing address grid and the CEP
   autocomplete. Entering a CEP sends an Ajax lookup; selecting a returned
   suggestion sends a second Ajax request with its row selection and fills
   state, city, neighborhood, and street. Typing the CEP alone does not fill
   those fields. The separate **Pesquisar endereço** tab returned no result in
   this capture.
2. Supply the remaining fields, including number, and click **Incluir**
   (`cadastroPartePessoaEnderecobtnGravarEndereco`). PJe returned "Registro
   inserido com sucesso" and changed the grid from one address to two. The
   newly added address appeared marked **Usar no processo**.
3. Each address row has its own **Usar no processo** Ajax action. Choosing the
   older row changed the selected icon to that row; choosing the new row
   changed it back. Row indexes and JSF component IDs are generated by PJe,
   so an implementation must find the row by its rendered address, not by its
   index.
4. The final **Atualizar Parte** request
   (`formInserirParteProcesso:btnAtualizarParte`) saved the party update, and
   the party list was rendered again. The capture ends after reloading the
   process page, before reopening the address grid; persistence of the final
   selection after a fresh load has not been independently read back.

The captured address is urban; rural addresses, "sem número", and CEPs
without suggestions still need their own observed paths before automation.
