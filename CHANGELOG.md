# Changelog

All notable changes to `fluvo` are recorded here. This project follows
[Keep a Changelog](https://keepachangelog.com/) and semantic-ish versioning while
in `0.0.x` beta. The published notes for each tagged release also appear on the
[GitHub releases page](https://github.com/getfluvo/fluvo/releases).

## [Unreleased]

### Added

- **An explicit `--o2m --size N` now logs that it bundles, so an upgrade from
  0.5.0 is not a silent change.** In 0.5.0 an `--o2m` import always loaded one
  parent record per `load()` call whatever `--size` said; now an explicit
  `--size` greater than one bundles that many parents per call. A script that
  passed `--o2m --size 200` out of habit therefore switched from one parent per
  call to 200-parent bundles with no visible sign. Fluvo now logs one `INFO` line
  when a `--size` actually bundles, naming the size and — unless `--groupby` is
  already set — pointing at `--groupby journal_id/id` for lock-contended models.
  Drop `--size` (or pass `--size 1`) for the old one-parent-per-call behaviour.
  The performance guide gains an upgrade note. Behaviour is otherwise unchanged.
- **An `--o2m` import now reports when it splits a bundle or retries one.** When a
  bundle fails on a bad record, fluvo splits it on record boundaries to isolate
  the offender (the rest still import); when a bundle hits a transient error, it
  retries the whole bundle with backoff. Both were silent — visible only by
  reading the log line by line. Each now logs one `INFO` line naming how many
  parent records are involved, the reason, and (for a retry) the attempt number,
  and the run summary totals how many bundles were split and how many were
  retried, so the fault isolation is no longer invisible.
- **`fluvo import --fail-on-partial` makes a partial import exit non-zero.** By
  default a partial import (Odoo rejected some rows to the fail file) still exits
  0 and the fail file is the signal, matching the long-standing contract. Pass
  `--fail-on-partial` to have the command exit non-zero when any rows land in the
  fail file, for stricter automation. The exit code is `3` (`EXIT_PARTIAL`),
  the same code a partial flow run uses and distinct from a fatal abort's `1`,
  so a script can tell "partial — fail file written" from "fatal — nothing
  imported". "Partial" is counted exactly as in a flow run (the shared
  `_count_fail_file_rows`), so the word means one thing across fluvo. A clean run
  truncates its own fail file first, so an earlier run's failures never count.
  The audit-file stage does not set the flag.
- **`fluvo auditfile stage` can accept a single preflight warning without
  accepting them all.** `--accept-warning CODE` (repeatable) lets the named
  warning code through so it no longer blocks, while every other warning still
  does — a targeted alternative to the all-or-nothing `--allow-warnings`. The
  block message now names a blocking warning code and points at the option. A
  typo'd or unknown code is a usage error that lists the valid warning codes, and
  an error code is refused (errors always block). `preflight.json` records which
  warnings were accepted — their code, count and whether via `--accept-warning`
  or `--allow-warnings` — so a sign-off can show what was deliberately let
  through.
  Relatedly, the `derived_due_date` finding is downgraded from a warning to an
  informational note (never blocks) once `--default-payment-days` is set
  explicitly: deriving the due date is then the operator's deliberate choice.
  Preflight reports gain an `info` severity and count for such notes.
- **`fluvo auditfile stage` can set the import parallelism and batch size of the
  generated flow.** New `--import-worker N` and `--import-batch-size N` options
  write `worker: N` / `batch_size: N` onto every import step of the generated
  `flows.yml`, so a staged load can be tuned without hand-editing the file. Both
  default to the import command's own defaults (single worker). A parallel
  `account.move` load can contend on database locks — the import command warns
  when that parallelism is asked for.
- **Flows can resolve relative paths against the flow file, and generated
  audit-file stages are portable.** A new optional top-level `paths:` key chooses
  how a relative path option is resolved: the default `cwd` keeps the historical
  behaviour (resolved against the process working directory), and `flow_dir`
  resolves it against the flow file's own directory, so a flow and its data move
  together and run from anywhere. Under `flow_dir` every path option of a step is
  resolved — the set is derived from each command's own option types, so one flow
  has a single meaning of "relative" and a new path option is covered
  automatically. Existing flows are unaffected (the default is `cwd`).
  `fluvo auditfile stage` now writes `paths: flow_dir` plus relative CSV paths
  into the generated `flows.yml`, and the connection file as a `{{ vars.conf }}`
  variable (default: a path relative to the stage when it lives under it, else the
  absolute path) which `--var conf=...` can override to select another
  environment at load time — so a staged directory is portable across machines. A
  `--var` that supplies a path is resolved the same way as the flow's `paths`
  mode. An absolute path is always left as written. Note: a stage generated by
  this version carries the `paths` key, so it must be loaded with a fluvo new
  enough to understand it; an older fluvo rejects the unknown key.
- **`import` warns before a parallel `account.move` import without lock
  protection.** Journal-entry models (`account.move`, `account.move.line`)
  contend on database locks under concurrent writes, so importing them with
  `--worker` greater than 1 tends to bounce a large share of rows to the fail
  file. Those rows are not lost — they are written to the fail file and
  recoverable with `--fail` — but the run is slow and noisy, so fluvo now warns
  up front. The warning is silent only when `--o2m` and `--groupby journal_id`
  (or `journal_id/id`) are both in effect, since only then does the group→worker
  scheduler keep each journal's moves on one worker; `--groupby` alone, without
  `--o2m`, only orders the batches and does not prevent the contention. With
  `--o2m` set the warning points at adding the grouping; otherwise it points at
  `--worker 1` (or `--o2m` with the grouping when the source has parent and line
  rows). `--fail` recovery runs single-connection, so the warning does not fire
  on them.

### Changed

- **The import's record reconciliation check now warns on an overcount too, not
  only an undercount.** It verified that created + failed was not *less* than the
  total (a dropped record), but said nothing when created + failed came out
  *greater* than the total — a record counted as both created and failed, which
  hides a double-written or double-isolated record just as surely. The run now
  logs a reconciliation warning and records `overcounted_records` in that case.
- **`fluvo auditfile stage --import-worker N` now tunes the worker count per
  step.** Previously it wrote `worker: N` on every import step, including the tiny
  reference tables and the `account.move` step without grouping — so the moves
  contended on the journal sequence and the import warned. Now the small
  reference tables (`account.account`, `account.journal`) stay single-worker
  (parallelism there is pure overhead), the volume steps (partners, moves) get
  `worker: N`, and a parallel `account.move` (o2m) step also gets
  `groupby: journal_id/id` so each journal's moves stay on one worker — the
  measured safe path, which is also the condition under which the lock-contention
  warning stays silent. A single-worker stage writes no grouping.
- **`--o2m` can now bundle several parent records per `load()` call via `--size`,
  which counts parent records in `--o2m` mode.** An `--o2m` import sends one parent
  record (with its lines) per `load()`, which makes the per-record server
  round-trips the dominant cost. Passing `--size` now bundles that many **parent
  records** (e.g. journal entries) per call — a record is never split across calls
  — so a run issues far fewer, larger `load()` calls, cutting those round-trips.
  Bundling is **opt-in**: left without an explicit `--size`, an `--o2m` import
  still loads one parent per call (the 0.5.0 behaviour), because a bundle that
  spans several journals without `--groupby` was measured to fail and slow a real
  `account.move` import; that regression is under investigation. (A paired
  `--groupby`, as the stage generates for a parallel run, keeps each bundle to one
  journal.) Because `load()` is atomic, a batch that fails
  wholesale on a **content** error is split on record boundaries and retried until
  the bad record is isolated, so exactly that record lands in the fail file while
  every other record still imports (the fail message is unchanged). A **transient**
  failure (connection reset, timeout, server gone, `could not serialize access`)
  is not bad data, so it is retried whole with backoff rather than split, and only
  a persistent one sends the bundle to the fail file. Non-o2m batching is
  unchanged.
- **A batch that imports some records but not all now counts as progress, not a
  failure.** The guards that abort an import — the "too many consecutive failures"
  one and the end-of-pass "did anything import?" one — treated a batch with any
  rejected row as a failed batch. With `--o2m` bundling, a bundle where one bad
  record is isolated still imports the rest, so a run where each bundle has one bad
  record (but imports the other 99%) would wrongly abort with nothing kept. The
  guards now key on whether a batch imported anything: a partial batch counts as
  progress and does not trip them, while a batch that imports nothing still does.
  This also applies without `--o2m` (a batch partly salvaged by the per-record
  fallback now counts as progress) — an improvement, but a behaviour change.

### Fixed

- **The end-of-import summary no longer mixes records and rows in `--o2m`.** The
  "Partial import" panel reported `succeeded` as records (one id per parent move)
  but counted `failed` as fail-file rows, so a failed move's continuation lines
  inflated the failure figure against a records-based success figure (a 2-move
  failure reading as 5 failed). Failures are now counted in the same unit as
  succeeded — parent records in `--o2m` — with the continuation line rows reported
  separately (`N failed (M line row(s))`), matching how the throughput line and the
  internal record-reconciliation check (which already use records) read. Outside
  `--o2m` the count is unchanged.
- **`--groupby` with a column the file does not have no longer imports nothing
  and reports success.** The missing column was swallowed deep in batch creation,
  which yielded no batches, so the import "completed" with zero records and exit
  code 0 — a succeeding run that silently did nothing. The grouping columns are
  now validated against the CSV header before the import contacts the server: a
  column the file lacks ends the run with a clear error that lists the columns the
  file does have, and a non-zero exit (the invalid-input class). The check guards
  both the plain batcher and the `--o2m` group-affinity chain path.
- **Every `fluvo import` ran again.** The new `--fail-on-partial` flag (above)
  was left in the keyword arguments forwarded to the import worker, which does
  not accept it, so every `fluvo import` — with or without the flag — aborted
  with `run_import() got an unexpected keyword argument 'fail_on_partial'`
  before any work began. The flag is now consumed before the worker call. A new
  test drives the real import worker (no mock) so a future option that is not
  handled fails the suite, and a companion check guards every command that
  forwards its options to a worker this way. Only unreleased code was affected;
  no tagged release shipped the regression.
- **`--o2m` with `--groupby` no longer deadlocks on parallel writes within a
  group.** When a one-to-many load is grouped (e.g. by journal), every batch used
  to go into one shared worker pool, so two moves of the same journal could post
  at once and Odoo serialised them on the journal's number sequence — surfacing as
  `could not serialize access due to concurrent update` and, at higher worker
  counts, a large share of failed rows. Each group now gets its own chain on a
  single worker, run in source order, while different groups run in parallel up to
  `--worker`, so a group's writes never overlap themselves while groups still load
  concurrently. On a set spanning four journals this imported 2.0x faster at
  `--worker 2` and 4.4x faster at `--worker 4`, with no failed rows and no
  deadlocks; the ceiling is the number of worker processes the Odoo server runs.
  The scheduler is not o2m specific; extending the same isolation to all
  `--groupby` loads is left for a follow-up.

## [0.5.1] — 2026-12-31

### Fixed

- **The adaptive throttle no longer splits an import batch in a way that breaks
  it — a hard crash in the compiled wheel, silent data loss from source.** When
  the throttle recommended a smaller batch, the threaded pass re-chunked it by
  **row count** and labelled each sub-batch `"N.M"` (a string). This had two
  consequences, both present since the first tagged release:
  - **Compiled wheel (the PyPI build):** `import_threaded` is compiled with
    mypyc, which enforces the `batch_number: int` annotation at runtime. The
    string sub-batch label raised `TypeError: int object expected; got str` in
    `_execute_load_batch`, failing every batch of the pass — exit 1 with an empty
    fail file, and already-loaded records left behind. This hit **any** import
    (not only `--o2m`) as soon as the throttle reduced a batch: for `--o2m` even
    on a healthy server when `--size` was smaller than a record's line count, and
    for a plain import when a slow/degraded server pushed the throttle factor
    below one.
  - **Pure-Python source:** no runtime type check, so instead of crashing the
    row-based cut fell **inside** an `--o2m` record. One `load()` call got a
    parent with only some of its lines and the next got the orphan lines. On a
    balanced model (`account.move`) that failed loudly (unbalanced entry /
    missing journal); on a model without such constraints it silently lost lines
    or created extra nameless parent records.

  The sub-split now reduces by whole units — **whole parent records** in `--o2m`
  (via a shared "cut only on a parent boundary" helper), rows otherwise — and
  never cuts a record across two `load()` calls, and `batch_number` is typed
  `int | str` so the compiled build accepts the sub-batch label. A test drives
  the real import against a fake Odoo and asserts no `load()` ever receives a
  line without its parent, across the default, a small `--size`, `--groupby`, and
  a forced slow-server throttle; a property test covers the helper.

## [0.5.0] — 2026-12-30

### Added

- **A run's `--summary-json` records the mapping sets it loaded from.** Each
  distinct set used across the run is listed under `mapping_sets` with its label
  (`builtin:<name>` or the resolved file path), kind, `sha256` of the set's text
  (byte-order mark stripped, so the same content always hashes the same) and row
  count — so a migration pins down exactly which code tables fed it, and a later
  run can be shown to have used the same or a deliberately changed table.
- **A `substitute` rule can load its table from a reusable mapping set.** Instead
  of an inline `map:`, a column may name a `set:` — one or more CSV files, each a
  `builtin:` set shipped with fluvo or a sidecar `file:` resolved relative to the
  mapping — with `key:` and `value:` naming the columns. The delimiter is
  detected from the header (`;` or `,`, the Dutch-Excel default handled) and a
  byte-order mark is ignored. Every value is read as text (leading zeros
  survive); extra columns are annotation; a duplicate key is an error. Sources
  layer in order, so a client file can extend or override a built-in set.
  `match: longest_prefix` (default `exact`) classifies a hierarchical code by the
  longest key that is a prefix of it, so a deep RGS leaf (`BVorDebHad`) is typed
  by its group (`BVorDeb`); a more specific code in a later source wins. The first
  bundled set is `rgs_account_type` (Dutch RGS reference code → Odoo
  `account_type`, RGS 3.8), the same key the audit-file route writes into
  `account_map.csv`, so a code list keyed on a stable identifier is reused across
  mappings instead of being pasted into each. `mapcheck` validates the set — that
  it exists, parses, and (with `on_missing: error`) covers the source — and does
  so with `--offline` too. Inline `map:`/`table:` tables are unchanged.
- **`fluvo mapcheck` validates a mapping against its source and the target model
  before an import runs.** It checks three seams: the mapping's structure; its
  fit to the source (every referenced column exists, none is left neither mapped
  nor ignored, the id key is never empty, an `error` substitution covers every
  value); and its fit to the target (every field written exists and is writable,
  and required fields are either mapped or server-defaulted). An error exits
  non-zero; a warning (a required field with no rule and no default, or a stored
  read-only field) is printed but only fails with `--strict`, so a flow or CI
  step can gate on it. `--offline` checks structure and source fit only, without
  a connection, for a CI run where no Odoo is reachable. The model is read from
  the mapping's own `model:` key.
- **The audit-file `account_map.csv` now shows each account's `rgs_code` and
  `acc_tp`.** Staging writes the source RGS reference code (4.0 `RGScode`) and
  the balance/profit-and-loss letter (`B`/`P`) alongside each account's proposed
  type, so a consultant can review the typing against the RGS and build a
  reusable map keyed on the stable RGS code instead of the account number —
  without re-parsing the audit file. The columns are informational: extra
  columns are ignored when an edited map is read back, so older maps still load.
- **`fluvo mapgen` drafts a mapping from a source file and a target model.**
  It reads the source file's column headers and the model's field schema and
  proposes a `mapping:` rule per column deterministically from the names: a
  `copy` for a writable scalar field, an `xmlid` suggestion keyed as
  `<field>/id` for a many2one or many2many (you set the related external-id
  prefix, and Odoo resolves the external id rather than importing it as a name),
  and `ignore` (with a note) for a column with no match, a computed field with
  no inverse, or a one2many; a stored read-only field is copied with a note.
  Column and field names that YAML would misread (`No`, `123`, `null`, dates) are
  quoted so they survive as strings. It lists required fields that no column
  fills, split by whether the server supplies a default, and warns in the draft
  when it had to guess the id column. The output is valid mapping v1, so a flow
  `mapping:` step can read it directly. Without `-o` the mapping goes to stdout
  and the summary to stderr, so it can be redirected cleanly. This is a draft to
  review, not a finished mapping, and makes no value guesses (no AI).
- **Flow files accept `adopt` and `compare` steps.** A `flows.yml` step's `run:`
  may now be `adopt` or `compare` as well as `import`/`export`/`write`/`migrate`/
  `post`, so a whole domain — bind existing records with `adopt`, load with
  `import`, reconcile with `compare` — is one flow instead of shell glue around
  the CLI. A partial `adopt` (rows it cannot adopt land in `<stem>_adopt_fail.csv`)
  counts as not-`ok` and drives `on_error` and the run exit code exactly like a
  partial import, so a domain whose bindings went missing is never reported done.
  `compare` exits non-zero in a flow only when the step sets `--fail-on-difference`,
  which turns it into a reconciliation gate.
- **`--summary-json` writes a machine-readable summary of a flow run.** Point the
  flow runner at a path (`fluvo --flow-file flows.yml --summary-json run.json`)
  and it records each step's flow, id, command, status (`ok`/`partial`/`failed`),
  fail file and failed-row count, plus the run totals and overall verdict. The
  summary is written even when a step fails and the run aborts, so a
  reconciliation report has a per-step record to read instead of parsing the
  console output of a run that stopped early. A previous run's report is cleared
  before the runner starts and the file is written atomically, so a reader never
  sees a stale or half-written summary. The JSON carries a
  `"schema": "fluvo.flow-summary/1"` tag and the fluvo version that produced it.
- **`--list` and `--dry-run --json` make the flow plan machine-readable.**
  `fluvo --flow-file flows.yml --list` prints each flow with its step ids and
  commands and runs nothing, so a script can see which domains have a flow
  (an unknown `--run` name exits non-zero). `--dry-run --json` emits the fully
  resolved plan — variables, and per step its command and `with` options — as
  JSON instead of formatted text, and `--list --json` does the same for the
  list. The payloads carry a `"schema"` tag (`fluvo.flow-list/1` /
  `fluvo.flow-plan/1`) and the fluvo version.

### Changed

- **The audit-file route now documents where rejected rows land.** The generated
  `flows.yml` header, the `auditfile stage` help, and the audit-file guide all
  state the fail-file path (`<out>/<connection-stem>/<csv-stem>_<model>_fail.csv`)
  and point at the `--summary-json` `fail_file`/`fail_rows` fields, since a fail
  file is always written (header-only when nothing failed) and its mere presence
  means nothing. No behaviour changed beyond the generated header text.
- **`auditfile inspect --json` no longer reports a float artifact for money
  totals.** `total_debit` and `total_credit` are rounded to two decimals, so a
  file that declared `983263.42` is reported as `983263.42`, not
  `983263.4199999999` — a reader no longer has to round before comparing against
  the file's control totals. They stay JSON numbers, so a consumer that read
  them as numbers is unaffected. The object also gains a `schema` tag
  (`fluvo.ledger-summary/1`) so a later format change stays detectable.
- **BREAKING: the flow runner exits `3` when a step rejected rows and no command
  failed, where it exited `1` before.** Exit `0` still means every step
  converged. Exit `3` means no step's command failed but at least one step
  rejected rows to a fail file (a `partial`). Because `on_error` defaults to
  `abort`, such a run may have *stopped* at that step with later steps and flows
  never run — so `3` is **not** "everything loaded bar the rejects". Check
  `aborted` (and `totals.planned` vs `totals.steps`/`skipped`) in `--summary-json`
  before a next phase acts on the run. Exit `1` is reserved for a step whose
  command failed (a connection, structural or command error) and outranks a
  partial in the same run. The grade is also written to `--summary-json` as
  `exit_code`. This is the flow runner only (`fluvo --flow-file`); a single
  `fluvo import` or other command keeps its own exit code. A `!= 0` check is
  unaffected; a check that tests specifically for `1` should treat `3` as
  "stopped or finished with rejected rows".
- **The audit-file route now types accounts from the bundled RGS set, by longest
  group prefix.** Account typing loads the `rgs_account_type` mapping set (one
  source of truth, no second table in code) and matches an account's RGS code
  against the longest group code that prefixes it — so a deep leaf such as
  `BVorDebHad` is typed `asset_receivable` via its group `BVorDeb`, where before
  only a handful of exact leaf codes were recognised. `account_map.csv`'s
  `source` column now reads `rgs:<group>` (which group matched) instead of a bare
  `rgs`. This changes the proposed types in `account_map.csv` for existing files
  (more accounts typed via RGS, fewer via the numbering heuristic); it is not a
  breaking API change, but review a regenerated `account_map.csv` before loading.
  The audit-file reader now also reads the RGS code from a **3.x `leadReference`**
  — where real exports (e.g. Exact) carry it — not just 4.0's `RGScode`, so RGS
  typing now reaches 3.x files that previously always fell to the heuristic. It is
  taken only when the value has RGS shape (`B`/`W` + letter groups), so a generic
  lead scheme that fills `leadReference` with plain numbers (e.g. Banana) is
  ignored. The proposed type stays a proposal the consultant reviews: a source's
  own RGS linkage can be wrong (a VAT account filed under a receivable group), so
  it is flagged in preflight, not applied silently.
- **A mapping's `columns:` may now be empty (`{}`).** `parse_mapping` previously
  rejected an empty `columns` mapping; an id-only or just-generated draft is now
  structurally valid, and the import/validate step still reports any source
  column left neither mapped nor ignored. This lets `fluvo mapgen` emit a valid
  draft even when no column matched a field.
- **A flow file may now declare an empty `flows: []`.** A project with no fixed
  flows yet (for example an audit-file-only setup) still has a valid `flows.yml`;
  running it executes no step and exits 0. A missing or non-list `flows`, or a
  bare `flows:` (null), is still rejected.
- **The `--summary-json` `mapping_sets` entries are now self-describing and leak
  no absolute paths.** A sidecar set's `label` is the path *as written* in the
  mapping (relative stays relative), not the absolute resolved path, so a shared
  run summary does not expose a client directory. Each entry also carries the
  `key`/`value` columns and `match` mode, since the same file read on different
  columns or match mode is a different effective table (and is now listed
  separately, where before the content hash alone would collapse them). The block
  lists the sets *declared* by the selected steps — a step an abort kept from
  running still contributes its declared sets — so the docs say "declared", not
  "used".

### Fixed

- **`--groupby` no longer splits `--o2m` line rows away from their record.** A
  continuation row leaves the grouping column blank (an `account.move` line has
  no `journal_id`), so grouping on the raw value sorted every line into a single
  trailing "empty" group — detaching each line from its move and making every
  move fail as unbalanced. A line now inherits its parent's group value and stays
  with that move, so `--groupby journal_id` partitions whole moves instead of
  scattering their lines. (A whole group is not yet pinned to a single worker, so
  `--worker N --groupby journal_id` does not yet give conflict-free per-journal
  parallelism — that is a separate change.)
- **The import success line now says "processed", not "created".** `load()`
  upserts by external id, so a row whose xmlid already exists is updated, not
  created. Re-running an import on an already-populated database reported
  `Pass 1 complete: N records created` (and `Created: N` in the summary panels)
  even though nothing was created — every record was updated. The count is the
  number of records processed, so it is now labelled that way. Fluvo cannot tell
  created from updated apart without extra per-record server calls, so the two
  are not split.
- **`--o2m` with `--auto-defer` no longer plans a redundant Pass 2 for the inline
  one2many field.** In `--o2m` mode the one2many lines are supplied inline as
  continuation rows and loaded with their parent in Pass 1. Combined with
  `--auto-defer`, the planner also registered a `write_o2m_tuple` strategy for
  that field, which would re-process the lines in a Pass 2 that reads each line's
  external id as if it were a JSON list of child values and errors on every
  record. The o2m field is now skipped for strategy/deferral in `--o2m` mode (its
  lines are already loaded inline); other fields are unaffected.
- **`--skip-existing` and `--skip-unchanged` with `--o2m` could detach lines from
  their record.** An `--o2m` record is a parent row plus its continuation line
  rows (empty `id`). Both skip filters decided per row, so an already-imported (or
  unchanged) parent was dropped while its empty-`id` lines were kept — in versions
  `0.0.1` through `0.4.0` the kept lines of the skipped record attached to the
  preceding new record. On an o2m model with no integrity check of its own this
  produced a silently wrong record (no error, no fail file); on a model that
  rejects the result — such as `account.move`, which refuses an unbalanced move —
  the import failed hard instead. No line was lost, and the effect was never tied
  to how records are bundled into a `load()` call.
  `--skip-existing` now keeps or drops a whole move together (parent + its lines).
  `--skip-unchanged` cannot compare a move's line content without extra server
  calls, so in `--o2m` mode it now compares nothing and reloads every record,
  logging that once — never dropping a move whose lines may have changed and never
  orphaning lines. (Real per-line change detection for `--o2m` is future work.)
- **Four RGS reference codes in the audit-file type table were wrong and never
  matched.** `BVorHanDeb`, `BEivKap`, `WOmzNomGrp` and `WBedKanInd` are not real
  RGS codes, so receivables, equity, turnover and cost accounts carrying RGS
  codes silently fell through to the numbering heuristic. The typing now uses
  verified RGS group codes (version 3.8) from the bundled set, so those accounts
  are recognised.
- **`adopt` and `post` clear a stale fail file on a clean run.** Both write their
  fail file only when a row fails, rather than rewriting a header-only one every
  run as `import` and `write` do. A flow step counts the rows of whatever fail
  file it finds, so after a run left failures, fixing the source and re-running
  cleanly used to keep reading `partial` (and, under `on_error: abort`, exiting
  non-zero) until the old file was deleted by hand. A clean run now removes the
  stale file, and a dry-run step — which writes nothing — no longer has its fail
  file counted at all. (`post`'s gap predates the flow `adopt`/`compare` steps.)

## [0.4.0] — 2026-12-29

Adds `fluvo adopt --by-id`: when a scalar natural key cannot express the match —
a relational key, or a correspondence computed elsewhere (a `compare`, an
`export`, a map of your own) — the file states it directly with an `id` column
(the external id to add) and a `.id` column (the target database id), and Fluvo
adopts the exact record named. This is the escape hatch ADR 0004 deferred for
relational keys. The release also fixes two ways adopt-by-natural-key could lose
a row silently, both present since `fluvo adopt` shipped in 0.3.0 (and in 0.3.1).

### Added

- **`fluvo adopt --by-id` adopts the exact records named in the file.** When a
  match cannot be inferred from a scalar natural key — a relational key, or a
  correspondence computed elsewhere (for example from `compare` or `export`) —
  the file states it directly: an `id` column (the external id to add) beside a
  `.id` column (the target database id). This is the escape hatch for the
  relational-key case that `--adopt-by` still defers (ADR 0004 §3). It shares the
  natural-key path's guarantees — a target is adopted at most once, an external
  id appears on at most one row, an id that already points elsewhere (or at a
  record on a different model) is a conflict, and an external id under an
  installed module's name is refused — plus a new check that each `.id` is an
  integer that names an existing record; anything else goes to the fail file.
  `--dry-run`, the adoption log and the fail file work as they do for
  `--adopt-by`, with which `--by-id` is mutually exclusive.

### Fixed

- **`fluvo adopt --adopt-by` no longer silently drops a row when an external id
  appears twice, or collides when an id names another model.** The adopted map
  is keyed by external id, so two matched rows sharing an id would quietly
  collapse to one; and an id already used by a record on a different model was
  treated as new, so the write hit `ir.model.data`'s unique `(module, name)` key.
  Both are now conflicts, reported with a reason and written for neither row.
  Present since `fluvo adopt` shipped in 0.3.0 and in the 0.3.1 fix release.

## [0.3.1] — 2026-12-29

A fix release that makes `write` fail loudly. A `write` that was aborted, left
failed records, or never ran because its source was missing or malformed used to
finish green: a scripted pipeline and a flow step both saw success where there
was none, and an external id in the `id` column aborted a whole batch while
writing nothing to the fail file. `write` now reports these as failures.

> **Upgrade note — behaviour change: `fluvo write` and flow `write` steps now
> exit non-zero when a write is aborted, leaves failed records, or cannot run.**
> Previously `write` returned no status, so a wrapping flow step was always
> marked `ok` and a scripted `fluvo write` exited 0 even when the write was
> aborted or left failed rows, or when its source file was missing, unreadable,
> or had no `id` column (each was read as an empty no-op). All of those now end
> with a non-zero exit, and in a flow `on_error` drives the run as it already
> does for `import` and `post`.
>
> **Upgrade:** a pipeline or flow that depended on `write` always succeeding will
> now stop on a failure it used to swallow — that is the point; inspect the
> `<model>_write_fail.csv` the step now surfaces. A genuinely empty or
> header-only source is still a clean success, so a conditional no-op write is
> unaffected.

### Fixed

- **A flow `write` step whose write fails is no longer reported as done, and its
  fail file is surfaced.** `write` returned no status, so a flow step wrapping it
  was always marked `ok` even when the write was aborted or left failed records —
  the run finished green and a downstream check saw nothing. `write` now exits
  non-zero when the write is aborted or leaves failed records (an empty source or
  a no-op `--fail` run still succeeds), so a scripted pipeline and a flow step
  both see the failure; `on_error` drives the run as for `import` and `post`. The
  flow runner also now locates a `write` step's `<model>_write_fail.csv` next to
  its source, so its failed rows are counted and listed in the summary. A `write`
  whose source is missing, unreadable, or has no `id` column now fails too (it
  was read as an empty no-op and reported success); a genuinely empty or
  header-only source is still a clean no-op.
- **`fluvo write` no longer aborts the whole batch on an external id in the `id`
  column.** `write` addresses records by database id, so an external id there
  (`__import__.x_1`) raised a bare `invalid literal for int()` that failed the
  entire batch and wrote no rows to the fail file. Such a row is now routed to
  the `_write_fail.csv` on its own, with a clear reason — that `write` needs a
  database id and that `.id` / `<field>/.id`, or an `import`, resolves an
  external id — while the valid rows in the batch are still written.

## [0.3.0] — 2026-12-29

A feature release built around `fluvo adopt` — adopting existing target records
by a natural key so a re-run updates them instead of creating duplicates — with
a two-Odoo `compare` that decides relation fields on the external id, an
`--include-archived` opt-in for `export` and `compare`, and declarative
`mapping:` ergonomics. It also carries one breaking change to `export`.

> **Upgrade note — BREAKING: `export` no longer writes `__export__` ids on the
> instance it reads.** Exporting `id` or `<field>/id` fell to Odoo's
> `export_data`, which mints an `__export__` external id in `ir.model.data` for
> every record that has none — a write on the instance being read, which on a
> migration source is usually a production database. `export` now **aborts**
> before running when `id` / `<field>/id` is requested on that path.
>
> **Upgrade:** if a command or flow exported `id` / `<field>/id` and relied on
> the (previously silent) write — for example to seed external ids on a scratch
> database — add `--allow-export-xmlids` to keep that behaviour. To export the
> identity without writing, switch the column to `.id` / `<field>/.id` (the
> database id). Exports that already use `.id`, technical names, or no id column
> are unaffected.

### Added

- **`--include-archived` for `fluvo export` and the plain `fluvo compare`.** Both
  already read only **active** records (Odoo's default); the new flag opts into
  reading archived records too — a true replica check wants them, while on a
  re-implementation or clean-up they are usually old test data and best left out.
  It sets `active_test: False` in the context, on both sides for a compare, and
  leaves an `active_test` you set yourself in `--context` / `--against-context`
  untouched. No default changes. The same flag name as `fluvo adopt`. Two reads
  already include archived records and are unaffected: `compare --catalogue`
  (configuration models legitimately keep archived rows a settings compare must
  see) and the audit-file account match (an archived account still owns its code,
  so matching against it is what prevents a duplicate).
- **A relation that differs only on its external id is now explained and
  fixable.** In the difference report, two records that share a display name
  (`Sales` on both sides, but a different record) used to read as a baffling
  `Sales → Sales`; the report now shows the external id that differs
  (`Sales [mig.c_a] → Sales [mig.c_b]`). And `--write-fixes` writes the source's
  external id (`country_id/id`) for such a field instead of the label, so the fix
  actually repoints the relation on import — writing the label back would match
  the target's own record and change nothing. Records that exist only in the
  source are written the same way, by id. A field is written by id only when
  every row in the fix carries a real external id for it (an empty `field/id`
  would clear the relation), and a many2many only when every *member* carries
  one (writing fewer ids than members would drop the rest). Where that does not
  hold, a many2one keeps its label, but a many2many is left out of the fix for
  review — its value column holds raw source database ids that mean nothing in
  the target.
- **Declarative `mapping:` ergonomics: bare-string shorthand, `substitute`
  `table:` alias, and `on_missing: default`.** A column may now be written as a
  bare source-column name (`name: Name`) as shorthand for `name: {copy: Name}`.
  A `substitute` accepts its lookup under `table:` as an alias of `map:`, and a
  new `on_missing: default` policy (with a `default:` value) substitutes that
  value for any value not in the table. The deliberately-deferred primitives
  `relation`, `py` and `write` are now rejected with a message that names them
  as not-yet-supported and why, instead of a generic "unknown primitive".
- **`fluvo adopt`: adopt existing records by a natural key (ADR 0004, first
  increment).** When the target already holds records under a different identity
  — an older id convention, hand-typed records with no external id, or a module's
  own ids — a plain import finds no match and creates duplicates. `fluvo adopt
  --model M --file F --adopt-by <cols>` matches each row to an existing record by
  a declared scalar key and records the match by adding the file's external id to
  that record in `ir.model.data`; a following `import` then updates it instead of
  duplicating it. Fluvo never guesses: a key matching more than one record, two
  rows claiming the same record, or an id already pointing elsewhere go to a fail
  file. For `res.partner` only parentless records are matched (Odoo copies
  `vat`/`ref` to contacts); each target is adopted at most once; matching is
  company-scoped; `--dry-run` reports per-bucket counts and writes nothing; an
  adoption log lists every id added so the adoption can be undone. Refuses an
  external id under an installed module's name before writing. Archived records
  are excluded by default (on a re-implementation they are usually old test
  data); `--include-archived` matches them too, and any archived record sharing
  a key with a row is counted and reported so a silent duplicate or
  unique-constraint collision is avoided. Relational key columns and folding
  `--adopt-by` into `import` are deferred to a follow-up.
- **`compare` decides relation fields on the external id between two Odoo
  instances.** With `--against-connection`, a relation field is read with its
  external id alongside its label and compared on the id wherever both sides
  have one, so the same record under a different parent or after a rename is
  equal (counted as `Equal on external id`). Where both sides carry an id and the
  ids differ, the cell is a difference even if the labels match; where either
  side has no id, a many2one falls back to the label (and leaf) comparison. A
  many2many is matched on the *set* of its members' external ids, so a different
  ordering or different raw database ids across the two instances are not a
  difference, and different tags that merely share database ids are not a false
  equal. Because its raw database ids do not cross instances, a many2many is
  decided on identity only when every member on both sides carries an external
  id; where one does not, the cell is a difference rather than a guess from
  database ids (two empty sets stay equal). A synthetic `__export__` id — which
  names a record by its database id, not a stable identity — counts as no id, so
  it never turns two matching labels into a difference; a record carrying several
  xml-ids resolves to one deterministically (a real id over `__export__`, then
  the smallest), so two instances that share an id settle on the same one.
  `--no-relation-id-match` keeps the label-only comparison.
- **`fluvo review` turns a fail file into a reviewable `review/` directory** —
  one grouped summary plus the detail rows per owner bucket, with a
  `buckets.json` manifest. A partial import's fail file mixes several
  populations, each needing a different decision by a different person, and at
  tens of thousands of rows it is too large to read; the grouped summary is one
  row per distinct problem, so a bucket still fits on one screen, while the
  detail file keeps every row for the fix pass. The report is read-only (it
  never writes back to Odoo) and deterministic (re-running reproduces the same
  group ids), so the artifacts diff cleanly across runs. ([#299])

### Fixed

- **`fluvo export` now reads `--context` the same way as the rest of the CLI, and
  a bad context exits non-zero.** The export path parsed the context with
  `ast.literal_eval` only, so a JSON context (`{"tracking_disable": true}`) was
  rejected, and an invalid context showed a panel but exited `0` — so a scripted
  pipeline could not tell the export had failed. The context is now parsed with
  the shared JSON-or-Python parser (JSON first, Python-literal fallback) that
  every other command already uses, and an invalid one ends the command with a
  non-zero exit (#253).
- **`import` no longer rejects the standard Odoo `.id` column.** Odoo's `load()`
  accepts `.id` (update a record by its database id) and `<field>/.id` (a related
  record's database id) beside the external-id columns `id` and `<field>/id`, and
  the guide already documents `.id`, but preflight flagged both as invalid
  fields, so a valid Odoo load file could not be imported. Preflight now treats
  `.id` and `<field>/.id` as the reserved addressing columns they are. A `/id` or
  `/.id` suffix is accepted only on a relational field — `<scalar>/.id` (which
  would otherwise carry a foreign database id into the wrong record) is rejected —
  and a `.id` / `<field>/.id` column raises a warning that a database id is only
  valid on *this* database. A genuinely unknown column still fails.
- **A flow import step selected by `connection:` (a registry key) now finds its
  fail file.** The fail-file directory follows the connection's environment, but
  a step given a registry key rather than a `connection_file:` path resolved that
  directory from an empty path, so it looked in the wrong place and a step that
  left failed rows could be reported `ok` (#390). The fail-file lookup now
  resolves the connection exactly as the command does, for both forms.

### Changed

- **BREAKING: `export` refuses to write `__export__` ids on the source by
  default.** Exporting `id` or `<field>/id` via Odoo's `export_data` mints an
  `__export__` external id in `ir.model.data` for every record that has none — a
  write on the instance being read, which on a migration source is usually a
  production database (the same cause fixed for `compare` in #474). `export` now
  **aborts** before running when `id`/`<field>/id` is requested on that path,
  with an error pointing to `.id` / `<field>/.id` (which read the database id
  without writing). A new `--allow-export-xmlids` flag opts back in to the write.

  *Upgrade:* if a command or flow exported `id` / `<field>/id` and relied on the
  (previously silent) write — for example to seed external ids on a scratch
  database — add `--allow-export-xmlids` to keep that behaviour. To export the
  identity without writing, switch the column to `.id` / `<field>/.id` (the
  database id). Exports that already use `.id`, technical names, or no id column
  are unaffected.

## [0.2.2] — 2026-12-27

A correctness release for `compare` — it no longer writes to the Odoo instances
it reads — together with the import `--worker` guard and per-model throughput in
the summary panel.

> **Upgrade note — if you ran `compare` on 0.2.1 or earlier, it may have written
> to your Odoo.** Before this release, comparing with an `id` in the header (for
> example `--key id`) or a `field/id` fell to Odoo's `export_data`, which mints an
> external id in `ir.model.data` for every record that had none — for the instance
> being read, which with `--against-connection` is both the source and the target,
> and is usually a production database. The ids are harmless to Odoo but they are
> clutter you did not intend to create.
>
> **To check whether it happened:** open **Settings → Technical → Database
> Structure → External Identifiers** and filter the module to `__export__`, or
> count them directly — `env['ir.model.data'].search_count([('module', '=',
> '__export__')])`. Compare their **create date** against when you ran `compare`;
> ids created at that time are the ones this bug minted. (A record legitimately
> exported from the UI can also land in `__export__`, so use the date to tell them
> apart.)
>
> **Cleaning them up is your call.** They are safe to leave and safe to remove
> when nothing references them; Fluvo does not delete them for you. From 0.2.2,
> `compare` never writes to either instance.

### Added

- **The import summary panel shows measured throughput per model** — records,
  elapsed time and rows/s — not only the log. Imports are per model, so this is
  the figure to compare across models when planning a cut-over window; batching
  knobs tune a non-constraint on server-bound heavy models, so the real number
  is where the time goes. ([#471])
- **`compare` matches relation fields when one path is a rooted suffix of the
  other.** A many2one reduced to a hierarchical display name read as a difference
  when the same record sat under a shorter or differently-rooted path on the two
  sides (`Sales` against `Management / Sales`, or `Management / Sales` against
  `EMEA / Management / Sales`). Such cells are now treated as equal and counted
  separately as `Equal on leaf name`. Two full paths that merely share a last
  segment (`INV/2024/00001` against `BILL/2024/00001`, `WH/Stock` against
  `WH2/Stock`) are still a difference, as is a genuine change in the leaf (`Sales`
  against `Purchase`). `--no-leaf-name-match` restores the strict, full-label
  comparison. ([#468])
- **`--worker` guard.** Declare the Odoo server's worker count with a
  `server_workers` line in the connection's `[Connection]` section (or as a
  `server_workers` key on a named registry connection) and Fluvo warns before a
  run when `--worker` is higher; a `--protocol` override still reads the hint
  from the underlying file. During a run, connection/overload pressure (client
  connect/read timeouts, refused or dropped connections, an exhausted connection
  pool, "too many clients/connections", and 5xx/gateway replies) is tallied one
  event per batch — a single batch retried many times counts once, not once per
  attempt — and when more than one worker was used the run ends with a one-line
  warning naming `--worker` as the likely cause instead of leaving it to the fail
  file. Database-lock and statement timeouts, which are contention rather than
  worker pressure, are not counted, and a status code that only appears inside an
  id or amount (the "503" in `150300`) is not mistaken for a gateway error. A
  `--fail` retry uses a single connection, so it never raises either warning. A
  server registry reload mid-request (`dictionary changed size during iteration`)
  is retried as a transient error. The tally is taken on the first import pass's
  load batches; pressure during the second (relational) pass or an `--o2m` load
  is not counted toward the guard. ([#472])

### Fixed

- **`compare` no longer writes external ids into any instance it reads.** A
  compare only reads, but reading with an `id` in the header (for example
  `--key id`) or a `field/id` fell to Odoo's `export_data`, which mints and
  stores an `__export__` id in the instance's ir.model.data for every record that
  has none — a silent write to what is usually production. With
  `--against-connection` both the source and the target are now always read on
  the read path; and whatever the source (a file or a connection), a relation
  display sub-field such as `country_id/name`, or a nested path such as
  `parent_id/country_id/id` (which would otherwise be read silently as the wrong,
  one-step column), can ride only `export_data` and is now refused with a clear
  error rather than written or misread: compare the relation field itself (a
  many2one shows its display label; a many2many shows its members' database ids),
  or `field/id` for its external id. With `--key id`, a source record that has no
  external id is now reported under "Unkeyed rows in source Odoo" (it cannot be
  addressed by id) rather than "Only in source". ([#474])
- **Exporting a plain many2many or one2many field on the read path no longer
  crashes or drops ids.** When a `selection` or `binary` field (or
  `--technical-names`) switches an export to the read method, a many2many comes
  back as a list of database ids. The formatter read every list as a many2one
  `[id, name]` pair: a record with a single related id raised `IndexError` and
  failed the whole batch, and a record with two kept only the second id. Such a
  field is now emitted as a comma-separated list of its ids, matching the
  `field/.id` behaviour. ([#473])
- **`compare --map` onto a field that is already present, or named twice, is a
  clear error instead of a traceback.** Mapping a spreadsheet column onto a field
  the comparison already reads (or onto the same field from two columns) raised an
  internal error mid-run; it is now reported up front as a `CompareError` naming
  the clash. ([#466])

### Changed

- **The import fail file is named after both the input file and the model.** It
  used to be named after the model alone (`<model>_fail.csv`), so two files
  feeding one model overwrote each other's failures. A file that follows the
  usual convention (`res_partner.csv` for `res.partner`) keeps the familiar
  `res_partner_fail.csv`, so existing projects and `--fail` retries are
  unaffected; a file named differently from its model gets the model appended
  (`people.csv` into `res.users` → `people_res_users_fail.csv`), so neither two
  files into one model nor one file into two models can collide. When `--fail`
  does not find that file but a pre-upgrade `<model>_fail.csv` is present, it
  retries that one and prints a warning rather than reporting nothing to do — but
  only when the step's own fail file is absent, so a clean run's header-only file
  (or a later step) never pulls in a sibling step's `<model>_fail.csv`. A `--fail`
  retry rewrites its file in place only when that file is genuinely one of Fluvo's
  fail files (it carries an `_ERROR_REASON` column); a user's own data that merely
  ends in `_fail.csv` is read, never overwritten. ([#467])

### Internal

- Two latent type annotations a newer mypy flags are fixed; no behaviour change.
  ([#470])

## [0.2.1] — 2026-12-26

A performance release for the second import pass: files whose rows point at
records that already exist in the database (a parent, a partner, a category) now
load several times faster. No command, option or file format changed.

### Changed

- **Pass 2 looks up existing records in bulk** — references to records that were
  not created in the same run used to be looked up one at a time, one request per
  row. They are now looked up in groups of 1,000 before the writes start, and the
  import prints how many it found (`Resolved X/Y references to existing
  records`). On a test file of 5,000 rows, each pointing at a different existing
  partner (Odoo 18, 4 workers), the pass went from 456 s to 174 s. ([#457])
- **Pass 2 writes records in batches when each has its own value** — records that
  share a value were already written together, but a record with a value of its
  own cost one request each. Those now go to Odoo in batches. A batch that Odoo
  refuses is retried one record at a time, so one bad record still fails alone
  and is the only row in the fail file. The same test file went from 174 s to
  72 s. Binary and plain (non-relational) values still use single writes.
  ([#459])
- **A product import now says clearly when templates have no variant** — the
  check already existed, but as one log line that was easy to miss. The import
  now ends with a "Products without a variant" panel that gives the number and
  the command to create them: `fluvo workflow create-missing-variants`. ([#463])
- **`--company-id` help says what the option does** — it sets the company the
  import runs as; it does not write the `company_id` field. A model without a
  company default, such as `product.template`, still gets a record shared by all
  companies unless the file has a `company_id` column. The multi-company guide
  says the same. ([#463])

### Packaging

- **No compiled macOS wheels in this release** — GitHub has given this
  repository's macOS jobs no runner since 2026-12-21, which would stop the
  release from publishing at all. On macOS, `pip install fluvo` installs the
  pure-Python source distribution instead: the same behaviour, without the
  compiled speed-up. Linux and Windows wheels are unchanged.

### Internal

- The required `all-checks` gate now fails when any test job fails, is cancelled
  or never starts; before, a run could pass with a failed job. macOS test jobs
  are out of the matrix until runners return. ([#460])

## [0.2.0] — 2026-12-20

A large release: the ETL moves from a loader toward a migration tool. New
audit-file (XAF) import path, two-database compare with a configuration
catalogue, a named connection registry with secret resolution, an explicit
`account.move` post step, a headless core contract for embedding, and Odoo 20
support — alongside the data-safety breaking changes below.

### Breaking changes

- **Importing a company-specific model on a multi-company database now aborts by
  default** unless you choose a company. If the target model is company-specific
  (has `company_id` or company-dependent fields) and the database has more than
  one company, an import that does not pass `--company-id`, `--all-companies`, or
  `--allow-default-company` stops with a clear error instead of proceeding.

  **Why this is deliberate protection, not a regression.** Landing records under
  the wrong company is a *silent* failure: the import succeeds, reconciliation
  passes, and the data is simply attached to the wrong company in a way nobody
  notices for months. This has now been observed **multiple times in real
  migration work**, not hypothetically. Aborting by default turns a silent,
  long-latency data error into a loud, immediate one.

  **What to do:** pass `--company-id <id>` (a database id, or an XML id like
  `base.main_company`) to choose the company explicitly, `--all-companies` to load
  across all companies you can access, or `--allow-default-company` to keep the old
  behaviour (land under the connecting user's default company). Single-company
  databases are unaffected and proceed silently. If you run `fluvo import` from
  cron against a multi-company database, add one of these flags.

- **Python 3.9 is no longer supported** (`requires-python >= 3.10`). Dropping it
  was necessary to clear a set of security advisories whose fixed releases all
  require ≥ 3.10. `fluvo`'s RPC mode is otherwise decoupled from the Python
  version — only the interpreter floor moved.

### Added

- **Audit-file (XAF) import** — a compiler-not-loader path from a tax-authority
  audit file to posted Odoo entries: `inspect` the file, `stage` the canonical
  ledger (streaming reader), and `stage --post` to post. Accepts XAF 3.1 and 3.2,
  types accounts from file evidence, carries partner-less open items, and stages
  the KvK number into `additional_identifiers` on Odoo 20. ([#407], [#408],
  [#409], [#415], [#416])
- **Odoo-to-Odoo compare** — `fluvo compare` reports the differences between two
  live Odoo instances in one run, with `--write-fixes` (creates source-only
  records, never blanks a field) and `--company-map` to match a company named
  differently on each side. ([#350], [#428], [#430])
- **Configuration catalogue** — a catalogue of an instance's configuration and
  `compare --catalogue` batch mode, for promoting functional settings between
  databases. ([#429])
- **Named connection registry** — define connections in
  `fluvo-connections.toml` (or `[tool.fluvo.connections]`) and select one with
  `--connection <key>` on every command, including `compare --against-connection`.
  `connections list` / `connections show` print the registry as JSON and never
  reveal secrets; `password_cmd` / `api_key_cmd` fetch a connection's secret from
  an external command. ([#363], [#404], [#434], [#437], [#443])
- **Explicit `account.move` post step** — `import` refuses to load onto
  posted/cancelled moves before any write, a dedicated post step posts staged
  entries, and the audit-file path posts behind `stage --post`. ([#358])
- **Headless core contract** — a stable embedding surface
  (`RunResult` / `RunReporter` / `CancelToken` / a structured error taxonomy); logs
  are routed to stderr so stdout stays clean for the contract. ([#363])
- **Odoo 20 support** — added to the supported-version matrix (16–20). ([#365])
- **Multi-language import** — `field@lang` columns load translations of
  translatable fields (one write pass per language). ([#254])
- **Multi-language export** — `field@lang` columns / `--languages`, so
  export → import round-trips. ([#282])
- **Per-company import** — `field@company` columns write company-dependent field
  values per company. ([#255])
- **Flow runner** — `fluvo --flow-file flows.yml` runs declarative, versioned
  flows (named flows, `on_error`, `--run`, `--var`, `--dry-run`), with declarative
  column mapping on import steps. ([#251], [#352])
- **`fluvo assess`** — a source-migration report: entity inventory, volumes,
  field counts, and risk flags, as a table or JSON/Markdown handout, with
  `--profile` value-level profiling. For company-aware models it also audits the
  record distribution across companies, so wrong-company data already in the
  database is visible. ([#349])
- **Weekly-delta exports** — `export --since <timestamp>` sugar over `--domain`,
  for re-runnable delta pipelines paired with `import --skip-unchanged`.
- **Public Polars DataFrame API** — `fluvo.load_dataframe` / `fluvo.export_dataframe`
  for moving data to/from Odoo without the CLI. ([#288])
- **Parquet intermediate format** — `import --file x.parquet` reads (and coerces) a
  Parquet source, and `export --output x.parquet` writes Parquet — a typed handoff
  to/from a Polars-native transform step.
- **Fail-file owner buckets** — failed rows are classified into owner buckets in
  the fail file, so each failure lands with the party that can fix it. ([#299])

### Fixed

- **`--all-companies` on the json2 / json2s protocol** — it resolved the user's
  companies through a connection attribute the Odoo 19 bearer connection does not
  have, raising `AttributeError` on exactly the protocol Odoo 19 requires, then
  continuing with no company context (a silent wrong-company-load hazard). The
  user is now resolved protocol-agnostically, and a company flag that cannot be
  honoured aborts instead of continuing. ([#447])
- **Flow partial imports** — a partial import now fails the step and the run
  instead of a silent ok / exit 0. ([#390])
- **Export `id`** — kept as an external id when a selection field forces read
  mode, instead of leaking the database id. ([#339])
- **Preflight false alarms** — a stale `fields_get` cache self-heals instead of
  rejecting a valid field; reference pre-checks and self-referencing-hierarchy
  detection handle bare-name and suffixed many2one columns. ([#356], [#391],
  [#392])
- **json2 `create()`** — the argument list is flattened so installing languages
  works on Odoo 20. ([#370])

[#251]: https://github.com/GetFluvo/fluvo/issues/251
[#254]: https://github.com/GetFluvo/fluvo/issues/254
[#255]: https://github.com/GetFluvo/fluvo/issues/255
[#282]: https://github.com/GetFluvo/fluvo/issues/282
[#288]: https://github.com/GetFluvo/fluvo/issues/288
[#299]: https://github.com/GetFluvo/fluvo/issues/299
[#339]: https://github.com/GetFluvo/fluvo/issues/339
[#349]: https://github.com/GetFluvo/fluvo/issues/349
[#350]: https://github.com/GetFluvo/fluvo/issues/350
[#352]: https://github.com/GetFluvo/fluvo/issues/352
[#356]: https://github.com/GetFluvo/fluvo/issues/356
[#358]: https://github.com/GetFluvo/fluvo/issues/358
[#363]: https://github.com/GetFluvo/fluvo/issues/363
[#365]: https://github.com/GetFluvo/fluvo/issues/365
[#370]: https://github.com/GetFluvo/fluvo/issues/370
[#390]: https://github.com/GetFluvo/fluvo/issues/390
[#391]: https://github.com/GetFluvo/fluvo/issues/391
[#392]: https://github.com/GetFluvo/fluvo/issues/392
[#404]: https://github.com/GetFluvo/fluvo/issues/404
[#407]: https://github.com/GetFluvo/fluvo/issues/407
[#408]: https://github.com/GetFluvo/fluvo/issues/408
[#409]: https://github.com/GetFluvo/fluvo/issues/409
[#415]: https://github.com/GetFluvo/fluvo/issues/415
[#416]: https://github.com/GetFluvo/fluvo/issues/416
[#428]: https://github.com/GetFluvo/fluvo/issues/428
[#429]: https://github.com/GetFluvo/fluvo/issues/429
[#430]: https://github.com/GetFluvo/fluvo/issues/430
[#434]: https://github.com/GetFluvo/fluvo/issues/434
[#437]: https://github.com/GetFluvo/fluvo/issues/437
[#443]: https://github.com/GetFluvo/fluvo/issues/443
[#447]: https://github.com/GetFluvo/fluvo/issues/447
[#457]: https://github.com/GetFluvo/fluvo/issues/457
[#459]: https://github.com/GetFluvo/fluvo/issues/459
[#460]: https://github.com/GetFluvo/fluvo/issues/460
[#463]: https://github.com/GetFluvo/fluvo/issues/463
[#466]: https://github.com/GetFluvo/fluvo/issues/466
[#467]: https://github.com/GetFluvo/fluvo/issues/467
[#468]: https://github.com/GetFluvo/fluvo/issues/468
[#470]: https://github.com/GetFluvo/fluvo/issues/470
[#471]: https://github.com/GetFluvo/fluvo/issues/471
[#472]: https://github.com/GetFluvo/fluvo/issues/472
[#473]: https://github.com/GetFluvo/fluvo/issues/473
[#474]: https://github.com/GetFluvo/fluvo/issues/474
