# Architecture

PaperLoom (知织) uses `paperloom` as its distribution and Python package name.
Start the CLI with `paperloom` or `python -m paperloom`.

This project is a local-first application. The web UI and CLI are entry points;
research data remains in the configured output directory and integrations only
write to destinations explicitly enabled by the user.

## Source organization

The source tree follows the domain directories documented in CONTRIBUTING.md.
The web package assembles the application and registers task-specific page
adapters from web/routes/. Cross-entry task execution lives in runtime/jobs/;
model access and validated configuration writes live in runtime/model_access/.
Published artifact URLs are a persisted receipt contract in runtime/artifacts.py,
not a dependency on the web catalog. Resources are resolved by resources.py.
Table placement is owned by reports/tables/placement.py and shared by current
publication and legacy restoration. Tests mirror the domain directories.
Maintenance scripts live in scripts/maintenance/; launcher paths remain stable.

Reading sessions keep the distinct report texts for their messages in the same
atomic JSON file as the conversation. Each round retains its report ID, PDF
source and index into that session's text list. The storage code also reads
older inline texts and packs them on the next save. Rollback archives retain
their own copies of the texts referenced by their messages.

While a reading answer is running, its latest text, evidence and timing are
atomically saved in a session-specific `.progress` file. The session JSON
identifies the revision it accepts. Detail, history, restart recovery and
backup all read the same merged state. A terminal save commits the complete
session before removing progress. Portable backups contain standalone session
JSON. Sending and stopping acknowledge the operation. The detail and event
routes return the visible conversation. Short-polling browser tabs and event
subscribers share a base history without report bodies. A matching view revision
returns the current answer alone. A full save or a change to a historical
reference's availability causes the next poll to refresh the history.

## Module boundaries

```text
CLI / local Web UI
        │
        ▼
DailyPipeline and feature orchestrators
        │
        ├── discovery: arxiv_client, ranker, feedback, profiles
        ├── enrichment: metadata, abstracts, pdf_pipeline, report
        ├── integrations: emailer
        └── outputs: render, activity, weekly, comparison, version_tracker, citation_graph
```

- `cli.py` parses commands and starts the local server. It contains no research
  or storage logic.
- `web/__init__.py` owns HTTP boundaries and route composition. Reusable web concerns are
  separated into `web/web_catalog.py` (read models), `runtime/model_access/settings.py` (validated
  configuration writes), and `runtime/jobs/manager.py` (persistent cross-entry task execution).
- `discovery/pipeline.py` coordinates one daily run. Its stages are deliberately separate:
  ranking, selection, metadata verification, publication, and follow-ups (weekly report,
  version check). The offline `demo` sample uses keyword ranking only and publishes under
  `run/demo/`, never touching the live daily page, history or deduplication state.
- `papers/storage.py` defines profile-aware artifact paths and backward-compatible
  recommendation reads. Core orchestration must not depend on a web module.
- `utils.py` contains dependency-free primitives, including atomic UTF-8 and
  JSON replacement.
- `versions/version_catalog.py` assembles material-version facts from reports, saved
  papers, tracking state and sync receipts. Automatic sync reads these facts
  directly; `web/web_catalog.py` adds URLs, translated status labels and event order.
- Single-paper CLI commands, queued report jobs and version sync call
  `PaperReportBuilder`. `ReportGenerator.compose` returns a `GeneratedReport`
  with Markdown, frozen tables and the drafts needed for revision; when the model or
  full text is unavailable it returns `abstract_report`. `ReportGenerator.generate`
  lays a report out without a folder, so its citation markers stay unresolved.
- `reports/report_attempt.py` owns one attempt folder: report.md/html, metadata.json,
  the drafts and frozen tables, the figure inventories, evidence.json and
  page-texts.json. Fresh reports and revisions publish through
  `ReportAttempt.assemble` (run warnings, layout, tables, citations, evidence
  summary, and the page texts the citations were located in) and `save`;
  comparisons read located evidence through it. `prose_from_draft` is the one
  cleanup of a writer draft. Revisions that bind citations use the saved page
  texts. Attempts saved before page texts were kept read paper.pdf again; when the
  installed PyMuPDF reads different text, `rebind` finds each located citation
  by its saved quote on its page and renames the IDs in the drafts and the sealed
  table catalogue, and the revision warns how many could not be located.
- In `reports/tables/`, `table_markdown.py` reads numbered matrices from notes.
  `report_tables.py` freezes their headers, conditions, cells and footnotes.
  `table_organization.py` optionally organizes repeated extractions in one model
  call. `legacy_tables.py` validates saved annotation selections and localized
  captions and supplies the default caption display. `ReportTables.from_dict`
  checks the complete snapshot digest before reading catalogue versions 1–4.
- `reports/report_publication.py` owns `ReportPublisher`. Fresh reports and
  revisions use the same outline, figure placement, structured metadata and
  frozen-table rendering. The publisher binds available source links after
  layout and falls back to the original cells if presentation changes them.
- `runtime/model_access/llm.py` is the model gateway seam: `complete(ModelRequest)` returns a
  `ModelResponse` or raises. `LLMClient` is the OpenAI-compatible adapter and owns the
  transport (streaming, gateways that ignore `stream`, learned fallbacks for unsupported
  parameters, `Retry-After`, budgets); tests use the in-memory adapters in
  `tests/model_fakes.py`. Callers state their policy on the request instead of relying on
  stage names: `require_complete` (default: report roles), `transport_retry` (off when the
  caller backs off itself, as the direction overview does), `short_timeout`, `validate`,
  and the `label` and `resume_hint` used in progress and failure messages. A missing
  complete answer raises `AnswerTruncated`, `AnswerInterrupted` or `AnswerEmpty` (all
  `IncompleteAnswer`); `is_transient` and `retry_delay` are the one retry policy, shared
  by the overview backoff. A stream that breaks off after
  part of the answer arrived is continued: the received text up to its last line break goes
  back as the assistant's message with `CONTINUE_PROMPT`, up to `MAX_CONTINUATIONS` times
  (not in JSON mode, and not when a stream merely ends without a finish reason). A cut after
  `LONG_STREAM_SECONDS` most likely met a relay's duration cap and continues at once; an
  earlier cut waits `CUT_RETRY_DELAYS` (a busy provider waits `BUSY_RETRY_DELAYS`). Attempt
  records keep the provider's error event type, code and a short message with token-like
  runs removed (`provider_error_fields`). Some relays
  report a rate or concurrency limit as an error event inside an HTTP 200 stream;
  `provider_busy` treats it as HTTP 429 and waits `BUSY_RETRY_DELAYS`. `chat()` is a shortcut for a
  general request. Attempt events go to an explicit `on_attempt` observer or to observers
  bound with `observe_model_attempts` (report request logs, daily scoring's 429 signal).
  Feature prompts stay with their features: candidate scoring in `discovery/rerank.py`,
  figure readings in `reports/report_figures.py`.
- The reading chat has no transport of its own. `reading_chat.generate` opens an
  `LLMClient` on the reading model's connection; its summaries of earlier discussion are
  `complete` requests, and every turn of the tool loop (`reading_model.run_reading`) is a
  `ChatTurn` sent with `stream_turn`, which streams text, reasoning and tool calls back
  through `on_delta`. Until anything, reasoning included, was shown, a busy provider waits
  `BUSY_RETRY_DELAYS`, other transient failures follow `retry_delay` and rejected
  parameters are learned as for `complete`; afterwards a failure ends the answer and keeps
  what was shown. Unlike `complete`, a turn reserves no model budget, reports to no attempt
  observer and needs a provider that streams, since reading runs outside report tasks.
  Tests script turns with `tests/model_fakes.ScriptedTurns`.
- `static/app.js` retains shared requests, notifications and job state. Settings
  and conference entry scripts load only on their respective pages, after the
  shared script, using content-versioned asset URLs. Page scripts use the small
  `window.PaperLoom` interface; conference job presentation observes the shared
  renderer's `paperloom:job-rendered` event.
- The integration module (`integrations/emailer.py`) is an adapter; it does not decide
  which papers are recommended. Zotero, Obsidian and mobile report publishing were
  removed; `config.py` (`_RETIRED_FIELDS`, `config_from_snapshot`) ignores their
  retired settings in older configs, profiles and task snapshots, and saving settings
  drops them from `config.yaml`.
- PDF downloads go through `ArxivClient`, sharing retries, resumable streams and the
  configured HTTP/curl transport. `pdf_download` checks minimum size and the PDF header
  before publication and pinned-cache reuse; invalid caches are replaced only after a
  valid download. These checks reject obvious error bodies, not all damaged PDFs;
  parsing still belongs to the configured PDF parser.
- `sources/pdf_pipeline.py` returns the text, the physical page texts and, unless a
  caller asks for text only (`figures=False`, as direction overviews do), the captioned
  page figures as image crops. Embedded image objects are never exported. Pages whose
  drawing content (their streams and the forms they place, such as LaTeX PDF plots)
  exceeds 1.5 MB skip vector extraction, which costs about 48 MiB per MB, and crop from
  images and text layout instead.
- Every PyMuPDF document is opened through `sources/pdf_documents.open_document`. Reading
  one paper can take over 100 MiB, and MuPDF's resource cache and glibc's free lists keep
  that memory after the document closes. When no document is open the cache is emptied
  and `malloc_trim` returns free memory to the system. In low-memory mode one document is
  open at a time across threads, so concurrent tasks never parse at once; model requests
  keep their configured parallelism. The job queue also returns free memory
  (`runtime/memory.py`) after every task, so the service does not keep the peak of its
  busiest moment.
- `discovery/discovery.py` coordinates arXiv and alphaXiv. `hybrid` actively queries both;
  `auto` preserves legacy fallback semantics and `arxiv` uses only arXiv.
  Candidates merge by arXiv ID, retaining per-paper provenance. arXiv hydrates
  partial semantic results; failures remain explicit in a profile/run manifest.
- `discovery/alphaxiv.py` speaks MCP and returns partial papers, with unknown dates and
  versions preserved. `papers/paper_data.py` owns `PaperResolver`, local snapshot lookup,
  revision matching, complete metadata caches, and best-available recovery.
  Historical reads preserve their selected revision; unversioned direct requests
  refresh from arXiv. Exact revision requests never substitute another revision.
  Publication venue verification remains in `discovery/metadata.py`.
- `papers/reading_state.py` owns saved/dismissed transitions and migration. The existing
  library and feedback interfaces retain collection and scoring behavior. One
  locked atomic write updates both states; callers never coordinate two writes.
- `runtime/research_clients.py` owns lazy construction and lifetime of task dependencies.
  Pipeline, profile generation, weekly synthesis and version tracking
  accept this module explicitly. Injected adapters remain caller-owned. Web/CLI
  execution scopes close created clients on both success and failure.
- History/feedback filtering precedes prefilter truncation. Semantic candidates
  have an explicit concept-group threshold; shared files never control ranking.
- Version 2 profile plans distinguish topic clues, preferences and confirmed hard
  conditions. `profile_plan` validates intent and compiles its discovery settings;
  `profiles` persists revisioned drafts separately from formal profiles. Legacy
  profiles retain their original concept-group rules until explicitly copied.
- `web_profiles` owns draft HTTP routes. `profile_preview` runs bounded, read-only
  discovery using the same `plan_selection` evidence evaluator as `DailyPipeline`.
  Preview jobs cannot write recommendation/read-state artifacts. Semantic hard
  conditions require grounded title/abstract evidence; unknown conditions never
  qualify for final recommendation. Structured category conditions use metadata.
- `profile_drafts.ProfileDraftWorkflow` owns creation validation and idempotency,
  revision checks, regeneration intent/merge/commit, and preview submission and
  completion. Creation/mutation JSON/form adapters decode input and translate
  results/errors rather than defining generation and completion steps.
  Model generation runs outside storage locks, against captured configuration.
  `ProfileManager` retains atomic revision and deletion checks: a late generation
  cannot overwrite edits, deletion, purge or restoration. Preview completion never
  recreates a deleted draft; after edits/restoration its original revision remains
  visible as stale. New drafts may include a revision-scoped `core_check`.
  Preview sources may include query groups and newly eligible counts. Both
  additions are optional when reading older records.
- Structured query branches share the existing base arXiv budget, reserving at
  least half for core retrieval. After successful queries, a shortfall of distinct,
  eligible IDs can trigger up to two local variations of the core query. They
  draw on unused capacity and preserve category and date constraints. Manually
  edited branches remain exact. Discovery retains branch provenance during merge
  and records the executed queries in the selection audit. Recent-interest requests
  retain their independent supplemental allowance.
- Daily active search allows ten distinct attempts and plans up to two at once.
  Each empty topic result can use one remaining attempt for a relaxed query.
  Concept groups, synonyms and the relaxed query are recorded with the attempt.
  A terminal Semantic Scholar 429 disables both graph tools for that search.
  Daily scoring binds a per-run concurrency limit (default five) around the
  structured and legacy scoring paths. Workers inherit task hooks and model
  budgets. The coordinator merges results in input order, reports completed
  batches and switches pending work to serial after a model 429. Other callers
  of the same evaluators stay serial. A fully scored shortlist below the
  selection target can draw up to 16 more eligible papers once. Both rounds
  share limits and final ranking. Supplemental candidates require valid scores.
  Up to one quarter of the shortlist is reserved for active-only papers.
  Recent and alphaXiv-only discoveries share the remaining reserved capacity
  (up to a fifth each). All reservations together are capped at half.

## Persistent data contract

The following are user data and must never be overwritten by an application
upgrade:

```text
.env
config.yaml
profiles/
run/ (or the configured output_dir)
```

Daily recommendation data is stored per research direction as
`run/YYYY-MM-DD/recommendations-<profile-id>.json`. The legacy
`recommendations.json` remains a compatibility alias. Deduplication, feedback,
and document-library state are also profile scoped.

Daily publication replaces the day's recommendation snapshot under a profile
file lock. Each publication stores its input and the preceding daily snapshot
under `YYYY-MM-DD/batches/<profile>/<batch-id>/`, so a superseded list stays recoverable. SMTP sends only that batch;
processed IDs are merged with current state only after delivery succeeds.
Weekly recommendation collection keeps the highest revision among the same day's
snapshots; research activity can select the revision actually read instead.

`reports/report_store.py` selects evidence using metadata identity: profile, arXiv ID,
and revision must match. Unscoped legacy metadata remains compatible, but a
known revision never falls back to unknown or different revisions. Scoped
reports take precedence over legacy reports of the same revision.

Report discovery reads metadata into operation-local `StoredReport` records with
the sibling HTML, Markdown and PDF paths. Weekly activity and evidence share one
directory scan. Weekly synthesis, direction overviews and abstract localization
use a revision index scoped to each operation and check Markdown availability at
selection time. The comparison picker reads the catalog once for both local
paper choices and their HTML report quality. The web catalog and evidence lookup use
these shared facts but retain separate selection policies: direction-local HTML
selection keeps catalog date/generated-time order for equal scope and quality;
Markdown evidence uses its file modification time; the cross-direction overview
retains revision/quality/HTML modification-time ranking. Explicit report selection
never substitutes a preferred report and resolves its metadata in one scan. Records
are not cached across requests or file transactions. Report publication and deletion
locking are unchanged. Deleting a paper's reports (`delete_selected_reports`) confirms
the default report and a token over all of its attempts. Clearing its history removes
`history_ids`, confirmed by their own `history_token`: every attempt, unfinished ones
included, except what backups also keep, which is per research direction the report the
library shows and its most complete report of any version, and every report that a
reading session or comparison names (`reports_in_use`). It returns the token of the
remaining attempts from the same catalog read, under the same locks.

All JSON state writes use atomic same-directory replacement. A result is only
published after localization is complete, and processed-paper state is committed
only after requested email delivery succeeds.
Windows replacement retries access/sharing violations for a bounded interval,
because a temporary read handle may deny deletion even while writers are serialized.
Persistent failures still raise and leave the previous destination intact.

Reading state is authoritative in `reading-state-<profile-id>.json`. On first
mutation the two legacy library/feedback files are imported under a profile lock
and retained unchanged. After migration, writing those legacy files from an old
application or external script does not update the new state. Do not run old and
new writers against the same output directory. Conflicting legacy entries use the
later update timestamp; ties or missing timestamps favor the negative feedback.
Malformed authoritative state raises an error rather than silently resetting it.

New reports include profile and revision in their folder names. Weekly outputs,
citation maps and version comparisons also use profile-specific names. Existing
artifact catalogs continue to discover legacy layouts.

## Concurrency model

`versions/version_sync.py` coordinates a revision-pinned single-paper update. An
authoritative arXiv lookup selects the target; a failed lookup never substitutes
cached metadata as the latest revision. `papers/<profile>/<id>/sync.json` stores
per-revision options and stage outcomes; `vN/` contains validated PDFs, metadata,
and the pre-update library snapshot. A profile/paper lock serializes updates.
Library refresh preserves original save time and source date, uses compare-and-
update, and never downgrades an existing newer revision or restores removed entries.
PDF publication precedes optional report generation. Report metadata distinguishes full and abstract-level output. Retrying a
pinned target reuses successful stages and retries failed, degraded or interrupted
ones. Older records may list retired export steps; `version_scope.active_steps` ignores them.
Paper sync stages have their own durable recovery. The GUI additionally persists
generic task records and supports explicit request re-execution as described below.

`versions/version_batch.py` adds durable manual batch plans. Preview validates selections
against the local update catalog, freezes revision targets, selected stages and
an `AppConfig` snapshot, and performs no downloads or model calls. Execution is
sequential under a batch file lock; each paper uses the existing revision-pinned
sync service. Successful papers are skipped on resume, and unfinished papers reuse
successful single-paper stages. Explicit batch options never inherit additional
model work from earlier single-paper requests. `task_subtask` maps single-paper progress into the
batch range while forwarding warnings and cancellation. Durable plans and item
outcomes survive process loss; the GUI queue now also retains task records. Credentials
remain environment-variable references, not copied secret values. GET catalogs
perform no network requests. Recent history retains all unfinished execution batches
in addition to the latest 20 plans.

Version tracking stores all candidates and rotates a bounded batch by persisted
attempt sequence. It excludes dismissed papers and includes saved papers by
default. Detection is persisted before PDF/model comparison, so comparison failure
does not erase the update. Page catalogs derive available local revisions from
current files instead of trusting stale tracking state.

`versions/version_auto.py` applies the profile-local `VersionSyncConfig` after each check,
while the tracker file lock is still held. Disabled policies do no synchronization.
It re-reads local file/reading state, excludes untracked or failed-query entries,
caps the round, and persists an `origin=automatic` batch before doing work. All
automatic plans (including prepared plans after a process crash) form an attempt
ledger keyed by paper and revision. Repeated checks do not retry these revisions;
users explicitly resume the durable batch instead. New remote revisions remain
eligible. Limits defer entire papers to later checks; they never silently drop
requested report/export steps after a PDF succeeds. `automatic.json` holds the
latest round summary/errors; individual outcomes remain in batch history.

Policy settings live in the direction YAML; a new direction never inherits a
globally enabled policy. The initial default-profile migration preserves an
existing no-profile policy. The web save endpoint rejects a stale direction ID.
Daily, CLI and GUI checks share this orchestration; no new scheduler is installed.

`runtime/model_access/model_budget.py` provides a ContextVar request counter for each automatic batch
execution, including explicit resumes. `LLMClient` reserves and persists each
outbound request before dispatch; budgeted requests disable SDK internal retries.
Both vision requests and compatibility retries consume quota. Scope restoration
prevents quota leaking into other concurrent jobs or the independent version-diff
analysis. Steps that swallow a quota exception through a content fallback are
still marked degraded by the sync service. A manual continuation receives a new
quota from the frozen policy; cumulative and per-execution counts are recorded.

- The GUI queue starts every admitted job at once and coalesces duplicate active jobs.
  In low-memory mode at most four tasks run at once (`LOW_MEMORY_PARALLEL`); reading
  answers are short and wait on the model, so they never wait for that limit. The mode is
  the saved `low_memory` setting or `PAPERLOOM_LOW_MEMORY=1`, which a deployment that
  also caps the service's memory sets and the setting cannot override. The queue reads it
  whenever it admits a task, so switching it needs no restart. A legacy
  `jobs.max_parallel` setting is ignored.
- `runtime/process_settings.py` owns this computer's own settings: the outbound proxy,
  low-memory mode and cloud backup, the `AppConfig` fields marked as installation
  settings (`INSTALLATION_SETTINGS`). The CLI, the web app and a saved settings form call
  `apply`, after which new requests, tasks and PDF reads follow them; `low_memory_mode` and
  `runtime_pdf` answer for the running process. Tasks record `task_settings`, the
  configuration without these fields, so they never make two requests different tasks,
  and snapshots that recorded them are read without them. A cloud import keeps this
  computer's installation settings (`keep_local`) and the `.env` variables that describe it
  (`local_variables`: the WebDAV account, proxy and deployment variables).
- Every `LLMConfig` field names its roles where it is declared, and `llm_settings` derives
  the lists from them: `route` settings (the connection and its limits) are what a retry
  takes from the current configuration, `work` settings identify completed model work in
  a report checkpoint. A setting with neither keeps its submitted value and never discards
  work; a test fails when a new field names no roles.
- Job configuration is copied at submission. Deduplication uses kind, operation
  parameters, project root and configuration, not display text. Historical report
  jobs capture their selected snapshot before queuing. Shutdown leaves recoverable
  undispatched jobs interrupted; active jobs finish and release task-owned clients.
- Reading-state operations coordinate independent store instances and processes
  through a profile file lock. Atomic replacement alone is not a transaction.
  Metadata repair uses compare-and-update so a page read cannot resurrect a removed
  or dismissed paper. Toggle decisions also run entirely under the same lock.
- Semantic Scholar requests share a process-wide rate limiter.
- Page-rendering routes use cached or local summaries and do not wait for LLM
  generation.

## Adding a feature

### September 24 reliability and reading records

- Browser forms and asynchronous requests carry the rendered profile ID. The
  HTTP boundary rejects stale pages and captures one configuration per request,
  including thread-pool work. Legacy API clients without a profile parameter
  retain active-profile semantics. Report pages belong to their report's direction
  rather than the active one: they send it as `X-PaperLoom-Report-Profile`, and their
  requests run in that direction (the active one if it was deleted or never existed). Collection actions resolve explicit source
  dates/revisions or report artifact IDs; repeated adds never downgrade a saved
  revision.
- The reading-state document has an optional `reading` map, separate from
  `library` and `feedback`. Personal notes survive preference changes. Updates
  use the existing file lock and atomic replacement plus an expected timestamp
  to reject stale editors. Reading revision/history do not advance when the
  saved-paper metadata advances. Old state documents remain readable.
- Report Markdown is sanitized with nh3; math elements and evidence tables
  remain supported. Report interaction code lives in `static/report.js`.
  `web/web_artifacts.py` presents legacy reports safely from local Markdown using
  StaticFiles containment checks. No user artifact is rewritten by a GET.
- Report generations use distinct directories, preserving preceding attempts.
  Exact-profile/revision evidence and library links prefer full reports over
  abstract fallbacks. Generation metadata includes model, time and parsed
  pages/characters when known; these are processing facts, not factuality scores.
- PDF synchronization verifies stored SHA-256 digests, with page validation for
  legacy files. The library stage reconciles current state on every execution;
  a prior success cannot certify a later user-modified collection.
- Fallback abstract cache entries may be retried by explicit generation, never by GET.

### Recommendation controls and report evidence

- `discovery/ranker.py` produces score components from the same calculation that determines
  lexical rank. `Paper.ranking_explanation` persists matched keywords, categories,
  concept groups and final score inputs. History is never re-explained using a
  newer configuration. A run captures library and feedback together under the
  reading-state lock, so scoring and exclusion use the same preference snapshot.
- Feedback adds an explicit `scope`: `paper` excludes only that arXiv ID; `topic`
  uses user-entered terms with phrase boundaries. Unscoped legacy rules retain
  their earlier similarity behavior and are labeled accordingly. A dismissal
  retains `previous_library`; undo checks its feedback timestamp under the same
  lock, restores the saved entry when appropriate, and leaves personal notes
  intact. A later save or feedback edit invalidates an older undo request.
- Each recommendation attempt writes an immutable
  `selection-<profile>-<uuid>.json` alongside daily outputs. It records all papers
  returned to the ranking pipeline, selected papers and filtering reasons. The
  read-only feedback page resolves run IDs from an exact profile filename match
  and verifies the payload profile. The optional `arxiv_queries` map records
  the attempted base queries, their status and counts, including failed runs.
  Each new recommendation carries its audit UUID in `selection_id`. Legacy
  snapshots require a unique same-day match on the ordered paper identities
  and scores. The optional `scoring` object records batch counts, worker limit,
  throttling, elapsed time and, when applicable, first-round, additional and
  additional selected paper counts. Local results join `search_log` hits with the
  audited active routes and selected IDs. The email omits this search trace.
  The audit cannot explain individual papers absent from all sources. The UI
  lists the latest 100 runs; older files remain.
- `reports/report_citations.py` owns quote validation and PDF location links. Model output uses
  `[[证据:verbatim quote]]`; normalization permits whitespace/Unicode differences,
  and only a unique physical-page match of 20–600 non-whitespace characters gets
  a link. Both parsers provide physical PDF page text; Docling Markdown remains
  the reading input, while PyMuPDF extracts independent page text for matching.
  Model-generated page fragments are not accepted as verified locations.
- `sources/source_spans.py` additionally builds page-local, overlapping source windows
  (500 raw characters, 100 overlap, at least 20 non-whitespace characters).
  `[[证据ID:ID]]` identifies the span format version, a 24-hex prefix of the
  whole page-text SHA-256, page and character offsets. IDs resolve only against
  the page-text snapshot they were issued for, which each attempt keeps; they
  anchor repeated text to a known page. Another PyMuPDF version can read the same
  PDF with different whitespace, so Linux installs pin it in
  `requirements/linux-constraints.txt`.
  Legacy free-text quotes still require a unique page. Accepted ID citations
  store offsets and the full text digest; new comparison snapshots carry these
  fields forward. Neither mechanism validates semantic entailment.
- `SourceMaterial.build` prepares the extraction shards and their inline page
  anchors. Report synthesis expands the returned anchors before assembling the
  fact dossier. The writing stage receives the dossier and frozen table
  information. When parser Markdown needs separate PDF context, explicit table
  captions get nearby complete physical-page segments first. The remaining
  budget accepts whole segments and the prompt preserves physical order.
  Offline request estimates count these same extraction shards.
- `reports/report_metadata.py` replaces model front-matter tables with structured title,
  author, revision, category and publication fields. Paper-snapshot author names
  take precedence over metadata-provider spelling. Separate model institution
  text remains labeled unverified, with no fuzzy author/affiliation join. This
  does not independently verify upstream metadata or rewrite body claims.
- Each attempt stores accepted quotes, physical pages and report sections in
  `evidence.json`. An unavailable location leaves the surrounding prose intact.
  Citation binding uses local page text and adds no model call.

### Research activity and cross-paper comparison

- Comparison quote selection uses section round-robin with a per-paper cap of
  60 excerpts and 12,000 quote characters, then restores source order for IDs.
  This replaces the first-20 rule that excluded later numeric rows and limits.
  Each quote remains capped at 1,000 characters; location validation is unchanged.
  The model must supply exactly the same evidence-ID set in each cell's evidence
  list and support list. This format requirement is not entailment validation.

- `papers/reading_state.py` adds optional `activity_started_at` and `activity` fields to
  schema v1. Collection, removal/restoration, revision, reading and note changes
  append events in the same locked atomic write as their state mutation. Repeated
  identical updates do not generate new events. Historical note snapshots remain
  local and survive collection removal.
- `papers/activity.py` combines this journal with profile-matching report metadata and
  version discoveries within timezone-aware calendar boundaries through the report
  cutoff. Legacy state contributes only timestamp-confirmable events before the
  journal began. Current note text is never assigned to an earlier historical date.
- `reports/weekly.py` captures reading state once, prioritizes active papers within the
  corpus limit and appends deterministic event counts/history after synthesis.
  Reading an older revision cannot borrow the saved newer revision's abstract;
  report selection honors exact identity and the report cutoff. Notes are excluded
  from model input and appended locally only with explicit `include_notes`.
- Weekly attempts use `weekly/<week>-<profile>-<uuid>/` and preserve prior output.
  Alongside Markdown/HTML and metadata, `activity.json` stores the event snapshot
  (without private notes/tags by default), and `sources.json` stores the selected
  corpus and report excerpts. Each deep-report source retains the legacy
  `excerpt` and records the exact `prompt_excerpt` sent for that paper (empty
  when the prompt omitted it). The evidence budget gives extra space to results,
  experimental conditions and limitations. Catalogs order attempts by
  generation time, so the newest weekly attempt is shown as current.
- `reports/comparison.py` validates 2–5 distinct papers with known revisions from local
  recommendations, saved papers or scoped reports. Preparation freezes public
  material before enqueueing: exact revision/profile, preferred full report,
  bounded section excerpts, located quotes, report artifact ID and SHA-256.
  Unscoped legacy reports are excluded. Notes/tags never enter the snapshot.
- One structured model response populates seven fixed comparison dimensions.
  Each cell distinguishes source summary, inference and unknown; evidence IDs must
  belong to that paper and have exact support excerpts. Invalid/missing references
  or excerpts become unknown. This validates literal support, not semantic
  entailment. Quote page links reuse the original
  report's verified locations; experimental comparability remains a manual check.
  Model failures preserve an unknown matrix and the available evidence list.

### Quality guards and offline evaluation

- `reports/quality.py` normalizes literal numeric values with exact Decimal equality,
  Unicode/spacing normalization and a bounded set of unit aliases. It preserves
  signs and distinguishes percentages, percentage points and time units; it does
  not calculate relative gains or infer conversions. Compound formulas, known
  figure/table references and alphanumeric model/metric IDs are excluded.
- For a single-paper report, `ReportTables.data_intact` compares the displayed
  data columns and row order with the frozen catalogue. Reference columns may
  gain or lose PDF links during publication.
- Comparison output now requires `support: [{evidence, quote}]` per cell, with a
  continuous 8–600 non-whitespace character span for every cited source. Quotes
  must occur in the cited frozen evidence; numbers must occur in primary support
  (abstract or located quote), not merely elsewhere in the paper or in a model
  report. Report-only nonnumeric cells become inference. Mixed primary/report
  support also becomes inference with `basis: mixed_sources`; adding an abstract
  must not relabel the report's claims as entirely primary evidence. Obvious explicit
  cross-paper rankings, malformed cells and duplicate paper rows become unknown.
  Rejection reasons and accepted support spans persist in `matrix.json`; metadata
  records accepted/rejected/unknown counts with `semantic_support: not_assessed`.
- Invalid structured model output is discarded before generating the fallback
  matrix. Publication remains immutable and does not rewrite old comparisons.
  The guards add no model requests. Prompt changes flow through existing exact
  prompt signatures, invalidating incompatible report checkpoints on retry.
- The independent prose review stage has been retired. Task records of a report
  `review` stage remain readable in the history but cannot be retried.
- Report synthesis additionally receives bounded, uncompressed first-page text
  (5,000 characters) and up to 12 URL contexts (500 characters each), drawn from
  physical page text and parser text. These remain untrusted paper material;
  links are not fetched, resolved or automatically classified as project resources.
  This bypasses lossy chunk notes without introducing a new model request.
- `scripts/maintenance/experiment_regression.py` replays recorded requests
  against three pinned local PDFs and checks prompts, drafts, tables and
  citation locations. Use `--review` to include the review stage. Only
  `--live` contacts the configured model and records a new run outside the
  library. The script leaves the original reports untouched.
- `comparisons/<date>-<profile>-<uuid>/` holds independent report, matrix, source
  snapshot and metadata files. Jobs deduplicate on the frozen snapshot and question;
  stale-profile submissions fail at the HTTP boundary. The GUI and CLI share the
  service and perform no automatic download or single-paper generation. Both new
  operations use the durable GUI task records and explicit recovery entry point.
- Literal note and evidence text is escaped before Markdown rendering; math
  delimiters use entities so copied links or LaTeX are not mistaken for formulas.

### Durable GUI tasks and explicit recovery

- `runtime/jobs/job_store.py` atomically publishes versioned JSON records under the output
  directory's private `.jobs/`. A nonblocking OS file lock allows one live GUI
  queue per output root. The lock remains held during graceful shutdown until
  active workers finish; the OS releases it if the process dies. `web/web_artifacts.py`
  denies access to the ledger, including case variants on Windows.
- `runtime/jobs/manager.py` writes each request before dispatch and persists state transitions,
  progress, warnings, result URLs, original submission details and retry links.
  Startup restores history and changes queued/running/cancelling records to
  interrupted. It performs no automatic replay. Malformed/unsupported records
  remain untouched and produce visible load warnings rather than an empty reset.
- `runtime/jobs/job_requests.py` captures dataclass configuration and operation parameters,
  not closures or serialized executable objects. Credentials remain environment
  references; current runtime values are resolved by the existing clients.
  Recovery reuses the saved profile/configuration and current queue's output root.
  A stale or different-profile retry is rejected before execution.
- `runtime/model_access/model_route.py` decides which model connection a task uses.
  Capture (`JobContext.capture`, `capture_request`) keeps the active preset's own
  credential references when the live connection is a saved preset, so a task waiting
  in the queue stays on that preset after a switch; version batch plans pin it when
  they are frozen. Saved requests (`capture_request`) also record secret-free
  identities of the main and figure connections, and a model client opened for the
  task refuses to start if that connection itself changed meanwhile. A retry keeps the
  recorded connection while it still opens; reports, and tasks whose connection no
  longer opens, move to the current one (`llm_settings("route")`), a full report after a
  preview. Older report records keep their identity under `report_connection`.
- Web and scheduled recoverable tasks use `JobManager.submit_request`: the saved
  request determines task kind, profile and execution, so callers do not maintain
  a separate execution closure. Each recoverable kind is one `Operation` in
  `job_requests.OPERATIONS`: how it runs from the saved request (first attempts and
  recovery alike), which checkpoint keys the queue keeps, which parameters a retry
  changes (a digest never resends email), the retry note, the warning that fails it
  (a report's PDF failure), whether a retry moves to the current model connection and
  what happens once a retry is queued. `JobManager` consults the operation; beyond
  storing records, dispatching, cancelling and deduplicating it releases report work
  folders and serves the full-report retry preview. Callers use `busy`,
  `wait_until_idle`, `exclusive` and `wait_for_workers` instead of its lock and executor. Task record version 1,
  submission identities and the queue's cancellation rules are unchanged.
  Nonrecoverable operations continue to use the queue's callable submission.
- Supported recovery requests are report, digest, weekly, comparison and version
  batch. Report hooks persist the resolved public paper before PDF/model work;
  replay pins that revision or the original selected snapshot. Comparisons keep
  their complete prepared source snapshot. Weekly requests keep their cutoff and
  note opt-in; activity/materials are read again at execution. Weekly `generated_at`
  records actual publication time separately from `period_end` for correct catalog
  ordering after a delayed recovery.
- Digest recovery preserves retrieval options but forces `deliver=False`, even
  when the initial request selected email. This avoids repeating a possibly sent
  email after an ambiguous interruption. It re-queries sources and applies current
  reading preferences. Configured follow-ups (weekly report, version check) can run again.
- Retrying creates a new attempt without replacing the original. A stored child
  `retry_of` repairs a missing parent link after a crash between the two writes.
  Duplicate retry submissions return the existing child, including after success.
  Recovery identities are separate from fresh submissions: a pinned v2 recovery
  cannot coalesce with an active unversioned request that may be fetching v3.
  To retry another failure, operate on that newer failed attempt. Version batches
  reuse their own step ledger; single-report tasks additionally reuse the
  checkpoints described below. Other operations rerun their requests.
  External effects do not have an exactly-once guarantee.
- The task page paginates historical records and retains unresolved recoverable
  attempts on its first page. Other GUI task kinds retain records but use their
  existing feature-specific entry points. CLI commands are outside the generic
  GUI ledger (except the scheduler's shared queue). No automatic recovery replay
  or record-pruning policy is added.

### Single-report step recovery

- `reports/report_checkpoint.py` owns private, disposable `.jobs/report-work/<uuid>/`
  directories. Only explicit retries share the ID; fresh reports never coalesce
  with this cache. The ID is saved to the job before PDF/model processing. A
  task-local context scopes use to GUI single-report generation, preserving the
  reporter interface and avoiding global mutable state on shared clients.
- Parse snapshots store text, physical page text, parser metadata, PDF and image
  files. Portable relative paths are containment-checked, file hashes and parsed
  data hashes verified before copying into a new immutable report artifact.
  Paper/profile mismatches create a new cache; parser/source changes invalidate
  dependent model work. Missing caches after backup restore safely recompute.
- Each successful chunk, figure explanation and synthesis response is atomically
  saved before the next cancellation boundary. Text-call signatures include exact
  prompts, model configuration, a hash of the effective endpoint, and verified
  source identity. Figure signatures additionally cover image bytes and supplied
  paper/caption information; its prompt protocol is explicitly versioned.
  Runtime credentials are never persisted. Changing a served model behind an
  unchanged model name/endpoint cannot be detected; a fresh report bypasses reuse.
- Only nonempty, integrity-checked responses qualify as completed. Corrupt or
  incompatible entries warn and recompute the affected work. Checkpoint write
  failure aborts instead of disguising it as an abstract fallback. A response
  lost before persistence may require another request; no exactly-once model
  execution guarantee is made.
- Job records expose only saved-step counts/flags, not cached evidence. Abstract
  fallbacks after failure retain their result link and permit explicit retry.
  In particular a truncated final writing call, or one still cut off after its
  continuations, stops full-report synthesis. The builder may publish a separately labelled abstract report and
  keeps the completed analysis checkpoints for “继续全文分析”. A normal writing
  response that fails structural validation (`rewrite_problems`: missing core sections,
  table slots or experiment figure groups, or far too short) is written once more
  (`REWRITE_ATTEMPTS`); only a second failure publishes the fact dossier, and its warning
  names what the last answer missed.
  Retry linkage, profile guards and no automatic replay remain unchanged. The
  first history page retains these unresolved fallback tasks. Metadata and HTML
  figure discovery still run.
- The existing backup allowlist deliberately excludes these cache directories;
  task records and selected published artifacts remain backed up. Only report and
  direction-overview tasks offer checkpoints, so CLI reports, daily/nested report
  workflows and version batches run without a work folder. Version batches retain
  their existing step ledger.
- A work folder lives only while a retained task can still resume it: an active,
  interrupted, failed or cancelled report task, or a resumable abstract fallback.
  It is deleted after a full success, when its record is cleared, and at startup
  when no record references it; a retry shares its parent's folder.

### Local full-text search

- `papers/search.py` owns a disposable SQLite index under private `.search/`, with one
  database per hashed profile identity. It gathers saved/recommended metadata,
  retained notes, single-paper Markdown reports and already-local report/sync
  PDFs. Unscoped legacy artifacts keep the catalog's shared visibility rules.
  Original JSON, Markdown and PDFs remain authoritative; no model/network calls
  or third-party vector store are involved.
- GUI refresh runs as a normal queued task with captured profile identity. JSON
  records use content signatures; report/PDF signatures include metadata and
  body size/mtime. Unchanged sources reuse extracted chunks. PDF chunks retain
  physical page numbers; notes use `read_version`, including removed favorites.
  Invalid PDFs are omitted with warnings; empty pages are counted without OCR.
- A per-profile OS lock serializes updates. One SQLite transaction replaces
  changed/deleted sources, chunk rows and FTS entries together. Cancellation or
  failure rolls back; full rebuild creates a separate database before replacement,
  including when the previous database is corrupt. Background tasks can return
  no artifact; index tasks use the search page and do not publish database links.
- NFKC/case normalization and whitespace normalization are shared by indexing
  and query parsing. FTS5 trigram accelerates literal terms of at least three
  characters, with bound `instr` predicates for exact containment and shorter
  terms. User input never becomes raw FTS or SQL syntax. All terms must appear
  in one chunk/title, not anywhere in a whole paper. Results group by source and
  paginate at 20; ordering is deterministic by title/ID/revision/source.
- GET searches read the last explicitly refreshed snapshot. Source previews check
  current signatures before displaying cached text; changed/deleted sources demand
  refresh. Search pages are `no-store`, source text is escaped, and `.search`
  downloads are denied case-insensitively. Old-profile forms/source links return
  409. The cache is local plaintext, not encrypted storage.
- First release excludes OCR, weekly/comparison artifacts, semantic search and
  external libraries. Short terms scan indexed chunks; large-library benchmarks
  remain future work. SQLite must support FTS5's trigram tokenizer (3.34+).

### Portable backups and isolated restoration

- `papers/backup.py` defines a version-1 ZIP manifest with explicit project/data namespaces,
  sizes and SHA-256 for every payload. The allowlist includes configuration,
  profiles, direction state, recommendation JSON, version state/batches, reading
  chat preferences and GUI job records. Reports/figures and PDFs are independent
  opt-ins; PDF-only backups retain adjacent metadata. Superseded report generations
  are left out. `.env` is a separate explicit plaintext opt-in.
  Runtime environment values, code, external libraries, locks and search caches
  are excluded. Backups are private data, not sanitized exports.
- Creation streams files, compares selected source membership/size/mtime before
  and after, then verifies the ZIP before publishing it under project `backups/`.
  It requires quiescent writers rather than claiming a filesystem-wide snapshot.
  The GUI refuses creation while background jobs are pending/running. CLI users
  must also stop concurrent writes. Archive limits bound file count and declared
  uncompressed size; transformed configuration/job JSON is additionally bounded.
  For an active reading session above 64 MiB, backup streams the packed history
  and its revision-tagged progress into one JSON record. Opening that record
  applies the usual revision check. Completed histories are copied directly.
- Restore targets only managed `restored/<name>` folders. Preview validates all
  archive paths/hashes and reports file-level keep/replace decisions against the
  migrated payload. Its token binds archive contents, destination tree contents,
  path and mode. Execution revalidates it and stages a complete destination copy;
  extra destination files are retained. Before publication, the archive and target
  are hashed again. The old directory is renamed to a retained `before` sibling.
  Each operation reads one open archive handle. Staging checks member bytes
  against the inspected manifest while copying or transforming them.
- `config.yaml` output becomes relative `run`; job and batch configuration paths
  are relocated and version-state report paths remapped. Personal note strings
  are not rewritten. External connection settings remain as configured and are
  not executed by restoration. Missing optional report/PDF files are not fetched.
- A durable prepared/complete journal surrounds the directory handoff. If the
  second rename fails, the old directory is put back. After process interruption,
  explicit reconcile restores a missing target from `before`, or keeps an already
  published target; unpublished staging directories are retained for inspection.
  Windows rename retries handle transient sharing failures without rerunning the
  entire operation. This does not promise durability against all disk failures.
- A per-target update lock serializes restores. Standard restored GUI queues also
  hold an external `restored/.owners/<name>/.jobs/owner.lock`, preventing startup
  during publication and replacement while the queue is alive. This guard shares
  the main JobStore lifetime, including workers finishing after GUI shutdown.
  Non-GUI writers remain outside this coordination and must be stopped.
- The settings page exposes create/download/preview/restore/reconcile, with profile
  checks on mutations and no-store responses. Archive download is an explicit
  route; generic artifacts deny `backups`/`restored` components as well as private
  job/search data. CLI exposes the same service through `backup` subcommands.
  Restore never targets the live source installation or arbitrary existing folders.

### Cloud backups (WebDAV)

- `runtime/webdav.py` is a small httpx WebDAV client (PROPFIND depth 0/1, MKCOL, PUT, GET,
  DELETE) that follows the process proxy settings. It retries transport failures and 5xx
  responses, but not a provider rate limit: Jianguoyun allows 600 requests per 30 minutes
  (1500 paid), blocks for hours once exceeded, and accepts files up to 500 MB.
- `papers/cloud_backup.py` stores a repository in one WebDAV folder: `packs/<sha256>.zip`
  (contents named by SHA-256, about 64 MB each, text deflated), `snapshots/<id>.json.gz`
  (every path with its content hash and size), a catalogue in two alternating gzip slots
  (the higher generation wins, so a damaged write leaves the previous one) and a writer
  lease in `lock.json`. A backup selects what `BackupService.selection` returns with reports,
  reading sessions and the configured PDF/.env options, reuses hashes while size and mtime
  are unchanged (`.cloud-backup/hashes.json`), uploads only missing contents in priority
  order and saves the catalogue after each pack. A failed upload records a partial snapshot;
  the next run reuses every pack already listed. Unchanged data records no snapshot.
  Retention keeps each device's newest snapshots plus its newest complete one; packs no
  snapshot names are deleted after two days, after the catalogue stops naming them.
- Backup selection, local or cloud, skips report generations a newer one replaces
  (`superseded_reports`): per paper and direction it keeps the newest report of the latest
  version and the best report of any version, so an abstract fallback never displaces the
  only full report. Reports a reading session or comparison names stay, so those
  conversations can go on after a restore. Direction overview attempts their `state.json`
  no longer names are left out.
- An import holds the lease, verifies every pack and file hash, stages the snapshot under
  `.cloud-backup/import/`, migrates configuration and task paths like a local restore and
  keeps this installation's `network` and `cloud_backup` sections. `apply_pending_import`
  runs in `gui_process.run` and the desktop server before `.env` is loaded and the app opens
  any data. It first checks that the staged configuration loads (a backup from a newer
  version is refused before anything changes), then journals the swap: configuration,
  profiles and the `run` entry (a link is moved as a link) go to `backups/before-import-*`,
  an output folder inside the project goes with them and one outside it stays in place.
  The staged copies are published, a backed-up `.env` is merged without the local WebDAV
  account, and `.paperloom-restore.json` pauses schedules until confirmed. Any failure
  moves every entry back and restores `.env`, the process variables and the restore marker,
  so the installation is either imported or unchanged; the page can retry the same
  download. A start interrupted mid-swap finishes the journal.
- Cloud backups do not wait for background tasks. Each file is read whole once and the
  application replaces files atomically, so every backed-up file is consistent on its own;
  a report still being written is complete in the next backup.
- The lease is written, then read back after a three-second settle, so of two devices that
  start together only the last writer proceeds; renewals check the token, and imports renew
  during downloads so no device prunes packs they still need.
- `runtime/jobs/cloud_backup_runner.py` runs one backup or import at a time on its own
  thread, outside the job queue and its low-memory limit. A 60-second poller starts the
  daily backup once its local time has passed and retries a failed one after 30 minutes,
  three attempts a day. Progress, the last results and the daily attempts live in
  `.cloud-backup/status.json`; the backups page polls a no-store status route. Settings
  are validated and saved by `cloud_backup.save_settings`; the connection test runs off
  the event loop with fewer retries.

### Explicit multi-profile scheduling

- `load_config(path, profile_id=...)` loads a named profile without modifying
  `profiles/active.txt`; missing/invalid explicit IDs fail rather than falling back
  to the active profile. Normal callers retain the existing active-profile behavior.
- `runtime/jobs/scheduler.py` stores a versioned master switch and per-profile time, timezone,
  weekdays, email opt-in and effective timestamp in `schedule-config.json`.
  Defaults are disabled. GUI lifespan starts a 30-second polling thread; CLI
  `schedule` shares it and `--once` waits for that tick's jobs to finish. The
  existing JobStore owner lock prevents simultaneous GUI/CLI dispatchers.
- Daily identities use profile plus local calendar date. Windows of up to two
  hours permit delayed dispatch; older slots are marked missed, prior dates are
  not backfilled, and slots before a save/enable timestamp are not eligible.
  DST gaps are skipped and folds choose the first instant. Editing a plan does
  not clear existing date identities. Queue start time may be later than dispatch.
- A schedule lock serializes ticks/settings edits. Intent is written to
  `schedule-state.json` before queue submission. Jobs use immutable
  `schedule:<profile>:<date>` identities and saved digest requests. Reconciliation
  links a published child after an interrupted linkage write; a reservation with
  no known job becomes interrupted without replay. Completed identities can also
  repair a missing schedule entry. State writes are skipped when unchanged.
- Each submission captures that profile's config and uses its scheduled timezone
  for the pipeline. Existing parallelism applies. An active digest of that profile
  delays dispatch within the grace window. Pause stops future submissions, not
  already-queued work. Failure/cancellation/interruption is never automatically
  retried, and manual digest recovery retains its no-email contract. Invalid or
  missing profiles surface errors without blocking healthy profiles.
- Schedule files join default backups and are blocked from generic artifact
  downloads. A restored project's existing marker blocks dispatch unless an
  explicit enable action records `scheduling_confirmed`; copied enabled settings
  alone cannot activate automation. This does not change external configuration.
- The Windows installer optionally replaces the same legacy task using
  `-MultiProfile`, checking `schedule --once` every five minutes with IgnoreNew.
  Legacy `run` and manual CLI commands are outside schedule identity deduplication;
  they must not be used as a parallel automatic entry point. No machine task is
  installed by application startup or development tests.

### Feature checklist

1. Put external API protocol details in a dedicated adapter module.
2. Keep profile-aware paths and durable formats in `papers/storage.py` or a focused
   store class.
3. Add orchestration to the relevant pipeline or synthesizer, not to a template.
4. Expose the operation through a thin CLI command or web route.
5. Add an offline test for the success path and at least one failure/retry case.
6. Never add credentials, live user data, generated reports, or caches to a
   release archive.

## Compact report presentation

### Grounding chunk quotations before synthesis

`source_spans.ground_note_quotes` resolves continuous legacy chunk quotations
against the current physical page snapshot before final synthesis. Exact unique
locations become Q1 range IDs with the existing whole-page-text digest, page,
and character offsets. Fixed S1 windows are unchanged. NFKC/whitespace changes
are allowed; fuzzy matching, punctuation repair and cross-page joining are not.
When an excerpt is ambiguous or missing, grounding drops its marker and keeps
the surrounding prose. The writing prompt asks the model to retain the IDs
from the fact dossier. Publication resolves them against the original pages.

`reports/report_citations.py` binds a Q1 range to its PDF page after
`sources/source_spans.py` verifies the digest, offsets and length. Accepted
locations retain the source ID, page, offsets and full page-text digest.

### Presentation

A single-paper report links available citations inline and stores their
locations in `evidence.json`. Comparison reports link their matrix references
to versioned papers, local PDFs or reports and retain their material and
per-cell checks in `sources.json` and `matrix.json`.

`report_presentation.compact_report` adapts the known generated appendices in
historical Markdown at the HTML rendering boundary. It preserves
core sections, remaps old comparison anchors before dropping the excerpt section,
and ignores apparent section headings in fenced code. Historical source files
are not rewritten.

Disk HTML resolves packaged assets relative to its location (file URI for a
different Windows drive); HTTP `ReportStaticFiles` renders with `/static` URLs.
The existing HTML sanitizer and HTTP CSP remain in force. Disk reports depend on
the installed package assets and are not self-contained portable exports.

`reports/markdown_rendering.py` defines the shared HTML dialect: markdown-it-py
CommonMark with tables and strikethrough. Lists may interrupt prose and nest
according to their marker indentation. Math is parsed as block/inline tokens,
so code spans and fences remain literal. The earlier table-boundary preprocessor
and whole-document math placeholder substitution have been retired. A narrow
table adapter preserves pipes inside code/math, terminates tables before plain
prose, and rejects extra cells instead of silently truncating them. Alignment
uses sanitized `align` attributes. Wide tables scroll within the article.

Before any caller publishes HTML, the common renderer checks for recognizable
unparsed bullet/table syntax in paragraphs, then compares parsed structural
counts and heading targets with sanitized HTML. Single-paper reports, direction
overviews, weekly reports and comparisons (`report_content`) contain a failed
check to the affected blocks: those blocks are shown as escaped source text, the
rest renders normally, and the running task and the server log record a warning.
Version-tracking results (`task_document`) stop on `ReportRenderError` before
atomic replacement; their HTTP view returns a readable 422 error and source link.
Generation saves Markdown first, retaining it for diagnosis.
The tests inject parser/sanitizer failures and exercise the actual paper
pipeline, so a passing syntax-only unit test cannot stand in for publication
behavior. These checks do not assess semantic truth, validate all TeX commands,
or guarantee detection of every malformed Markdown dialect.

Heading IDs still use Python-Markdown's slug/uniqueness helper and the directory
links are generated from the same parsed tokens. Math-bearing heading IDs can
change because literal TeX replaces the old transient placeholder IDs; ordinary
headings and source/PDF links keep their existing conventions.

## Test commands

```powershell
$env:PYTHONPATH = (Resolve-Path "src").Path
python -m pytest -q -p no:cacheprovider --basetemp work\pytest-release
python -m compileall -q src tests
python -m pip check
```

Keep tests and reproducible fixtures in the Git repository. User source packages
omit tests and evaluation scripts; contributors should clone the repository.
Only maintained user and architecture documentation belongs in `docs/`.
UI QA captures, dated reviews, local evaluation results and planning notes belong
in ignored `work/`. Selected public UI screenshots live in `assets/screenshots/`.
Build products live under `release/<version>/`; temporary output belongs in
ignored `work/`, `build/`, or `dist/` directories.


## Related-work maps

`CitationExplorer.generate` is the shared GUI/CLI seam. `graph_source` enforces a
per-generation request budget across pagination, retries and batch references,
records each source's freshness and falls back only to compatible cache data.
Recommendations use the upstream `recent` pool; the provider currently offers
`recent` and `all-cs`, not an unrestricted all-years pool. Temporary transport,
429 and server failures retry within budget, outside the shared service lock.

`graph_model` merges stable identities, applies profile reading preferences and
conservative hard-condition evaluation, then selects a diverse, bounded view.
The default path stays local without hard conditions. Explicit arXiv category
conditions use official metadata in batches of at most fifty identities; these
requests and retries share the graph budget and preserve cross-reference capacity.
Missing category metadata stays unknown and cannot be replaced by a model guess.
`graph_conditions` reuses the configured LLM only for semantic hard conditions when model ranking is enabled,
in batches of twenty, with grounded quotes. The existing model request budget
counts every attempt against the graph total and preserves cross-reference
capacity. Unknown conditions remain pending; verified conflicts are excluded. TF-IDF weights use the fixed eligible corpus;
positive similarity edges, directed citations and recommendation provenance have
separate meanings. Unsupported text never creates invented similarity edges.

`graph_store` writes immutable snapshot folders containing JSON, HTML and local
assets; one atomic active pointer publishes the complete group. `task_commit`
serializes that pointer update with GUI cancellation; a committed result wins a
late cancel. Other jobs keep their existing cancellation semantics. The catalog
resolves only the active complete snapshot and scopes it to the current profile.
Old snapshots and original legacy files remain available, without automatic GC.

The graph document uses external packaged scripts and CSS, embedded escaped JSON,
text-only DOM construction and safe external links. App artifact reads adapt old
graphs without overwriting them and enforce the same script CSP as reports.
Independent generated HTML loads versioned sibling assets without a CDN. Backup
permits only the two named graph assets at their exact snapshot path shape.

Graph integration tests replace only external HTTP transport. Optional browser
QA: run `python tests/browser/serve_graph_fixture.py` with the project environment,
then `node tests/browser/graph_smoke.cjs` with Playwright available. The fixture
serves an isolated app on loopback port 8768 and creates generated maps only under
ignored `work/graph-preview`; the browser defaults to installed Edge (override
`PLAYWRIGHT_CHANNEL`) and writes screenshots and timing evidence under
`work/graph-qa`. This is not a production service or a live-data benchmark.
