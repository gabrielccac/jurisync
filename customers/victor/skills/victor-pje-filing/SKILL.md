---
name: victor-pje-filing
description: Prepare Victor's Advbox 00-PROTOCOLAR files and create or review a TRF5 PJe 1G process draft through the PJe MCP. Use for initial-filing preparation and Não Protocolados drafts; never for final Protocolar submission.
---

# Victor: Advbox to PJe draft

Prepare an initial filing for `trf5-1g` only. Victor's office defaults live in
`customers/victor/filing-profile.json` (profile `victor`); the generic filing tools
(`src/jurisync/workflows/filing`) and the PJe adapter do the work. Neither path submits
**Protocolar**.

1. Resolve the intended Advbox customer and lawsuit. Gather the author's CPF
   and PJe registry name, jurisdiction, judicial class, and claim value from
   the lawsuit and petition. For Assuntos, read
   [references/subjects.md](references/subjects.md) and call `filing_subjects` with
   `profile: "victor"` and this exact lawsuit ID or CNJ number (it returns what was filed for
   that case) before choosing the ordered `processo.assuntos` list. The Advbox `Ação` and codes filed in
   other lawsuits are candidates, not defaults. PJe's `subject-options` lookup
   requires an existing draft; use it after `stage: create` if an advance
   check is needed. The `create-fill` path itself matches each code and name
   against PJe's lookup before adding it. Ask for missing or conflicting
   facts; never substitute another case's mock values.
   Graziele is the attorney added to the author; the logged-in Victor is not
   the `representantes` entry on the active party. Her CPF comes from the private
   `VICTOR_PJE_GRAZIELE_CPF` setting. This office always includes
   `Juízo 100% Digital`; the workflow sets that priority regardless of
   any priority text in case facts. Do not ask for or edit that field.
   Compare any address in the petition with the Advbox customer record. If
   they agree, include it as optional `partes[].endereco` in case facts, with
   `cep` and `numero` when available. The adapter reuses an existing PJe
   address with the same CEP, or adds one through PJe's CEP lookup and confirms
   the selected CEP after saving the party. Surface conflicting addresses for
   user review. A missing address does not block a draft while PJe accepts it
   as optional.
2. Choose a new alphanumeric `runId`. With a shell, use a private run directory under the
   PJe MCP's configured `JURISYNC_FILING_DIR` (the agent and MCP must use the same root;
   do not assume the fallback `~/.local/share/jurisync/filings` is writable). Write
   reviewed facts to a private JSON file with `processo` (including `valor_causa` and ordered
   `assuntos` objects with `codigo`, `busca` and `nome`), `partes` (the active party's `cpf`
   and `nome`) and `fiscalDaLei` (true or false). Then run
   `python -m jurisync.workflows.filing prepare --profile victor
   --source-dir <folder with the pulled 00-PROTOCOLAR files> --facts <facts.json> --out <run-directory>`
   (it loads the credentials file itself). Without a shell, use the `filing` tools in the
   next section instead.
   Do not create a separate `documents.json`; this script converts and
   classifies the pulled files, then writes `review.json` and, when ready, `pedido.json`.
   Treat both files as script outputs; do not write or replace them manually.
   `review.json` must contain a `files` array for the `finalize` command.
   Read `review.json`: inspect every file, suggested PJe type, fallback,
   duplicate, and size/split flag. If needed, use the same module's `finalize`
   command with `--review` and `--overrides` to resolve selections. Continue only when it emits
   `ready: true` and `pedido.json` exists.
3. Show the user the reviewed facts, selected subjects, address status,
   document list and classifications, and unresolved limitations. Use
   `pje_get_draft` with `stage: classification` and the run ID to check
   current PJe choices. Search
   **Não Protocolados** with `pje_search_pending_drafts` using the author's CPF
   before creating a new draft; show possible existing drafts for review.
4. When the user has asked to create the draft, call `pje_fill_draft` with
   `stage: create-fill` and the same run ID. Draft writes require
   `PJE_ALLOW_DRAFT_WRITES=true` in the PJe MCP process. The adapter writes
   `checkpoint.json` immediately after **Incluir**. If filling later fails,
   inspect that checkpoint and the live draft. Correct case facts and
   regenerate `pedido.json` with `finalize --review <run-directory>/review.json
   --facts <facts.json>` rather than editing it by hand. Resume with the
   targeted `pje_fill_draft` stage (`characteristics`, then `documents`, for
   a characteristics failure); do not repeat `create` or `create-fill`. After a
   failed or interrupted run call `pje_fill_draft` with `stage: resume`: it
   continues the same draft in the background and uploads only the documents
   PJe's list still lacks. Read `pje_get_draft_status` with `checkPje: true`: its
   `onDraft`, `missing` and `wrongType` lists show what is really in the draft
   and `next` says whether to resume or fix by hand.
5. Call `pje_get_draft` with `stage: pending` to confirm the draft appears
   in **Não Protocolados**. Return the draft ID/URL and report which fields and
   PDFs were actually saved. Have the user review the draft in PJe before any
   final filing. There is no Protocolar tool in this workflow.

The filing-run root must be the same for the script and PJe MCP process.

## Without a shell: the generic `filing` tools

A chat session that only has MCP tools cannot run the `prepare` command in a terminal. The `filing` MCP does the same
work and never takes file paths. It is not Victor-specific: every filing tool takes a `profile` name, and **this skill
always passes `profile: "victor"`**. Steps 1, 3, 4 and 5 above are unchanged; replace step 2 with:

1. `filing_profiles` lists the available profiles (confirm `victor` is there). `filing_subjects` with
   `profile: "victor"` (and optionally the lawsuit ID or CNJ) returns the reference subject codes and the README record
   of what was filed for that exact case. They are candidates for the user to confirm, never defaults.
2. Pull the documents first, with Victor's own system: `advbox_list_files` finds the customer's `00-PROTOCOLAR` folder
   and `advbox_save_folder` saves it, unparsed, into a subfolder of the shared documents folder (use the `runId` as
   the `into` name). Then `filing_prepare` with `profile: "victor"`, a new `runId`, `sourceFolder` (that subfolder)
   and the reviewed facts. Facts may
   be partial: missing ones come back as review items, and `candidates` lists the claim values and CPFs the petition
   states. Document text is not sent to Jev unless `useJev` is true.
3. Resolve every item in `review`: each file's `id` is the key for `overrides` (`{role, type}`, or `{role: "skip"}`
   for a duplicate such as a `.docx` copy of the petition). `filing_review` shows the run again.
4. `filing_finalize` with `profile: "victor"` and `overrides` writes `pedido.json` only when the checks pass (one main
   petition; the reviewed claim value and CPF agree with any values found in the petition). Show the returned `pedido` summary to the user before creating the draft.
5. `pje_fill_draft` with `create-fill` starts the fill in the background. Follow it with `pje_get_draft_status`, and use
   `checkPje: true` to confirm the draft in PJe. `pje_delete_draft` removes a draft by number with the author's full name and CPF (it asks first).

The filing root (`JURISYNC_FILING_DIR`) is shared by both servers, so the same `runId` works in each.
