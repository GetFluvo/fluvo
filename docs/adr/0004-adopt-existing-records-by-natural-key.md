# ADR 0004 — Adopt existing records by natural key

## Status

Accepted (2026-12-29). A first increment is implemented behind a standalone
command — see **Implementation status** below.

## Implementation status

The first increment ships the mechanism as a standalone `fluvo adopt` step
rather than folding `--adopt-by` into the `import` preflight. This keeps the
write-side feature off the main load path while the behaviour settles:

```text
fluvo adopt --connection-file t.conf --model res.partner --file partners.csv \
    --adopt-by vat --dry-run
fluvo adopt --connection-file t.conf --model res.partner --file partners.csv \
    --adopt-by vat
fluvo import --connection-file t.conf --file partners.csv --model res.partner
```

`adopt` computes the plan, refuses an external id under an installed module's
name before writing anything (§7), writes one `ir.model.data` row per adopted
record, and writes an adoption log and a fail file next to the input. `--dry-run`
reports the per-bucket counts and writes nothing (§8). The `res.partner`
parent-filter (§3 pitfall), the adopt-a-target-at-most-once rule (§5), the empty
-key policy (`--adopt-empty-key`, §5), and the company scope (§4) are all in.

A second increment adds `fluvo adopt --by-id`: instead of inferring the match
from a natural key, the file states it directly with an `id` column (the external
id to add) and a `.id` column (the target database id). This is the escape hatch
for the relational-key case below — the caller resolves the relation to a
database id however it likes (a `compare`, an `export`, a hand-built map) and
hands Fluvo the correspondence. It reuses the same engine shape (a pure
`plan_adoption_by_id`) and the same write-side machinery: the conflict checks of
§5, the installed-module refusal of §7, the adoption log and the fail file of §8.
A `.id` that is missing, not an integer, or names no existing record is reported
and sent to the fail file. `--by-id` is mutually exclusive with `--adopt-by`, and
the key-only options (`--adopt-empty-key`, `--include-archived`, the company
scope) do not apply to it. `--dry-run` reports and writes nothing.

Deferred to a follow-up increment: relational key columns folded into
`--adopt-by` itself (`field/id`, §3 "compare by record" — still rejected there
with a clear message that points at `--by-id`), `--adopt-by`/`adopt_by` folded
into the `import` command and its preflight ordering (§6), and the
reading-strategy measurement in the open point (the increment reads only the
keys present in the file, bounded by the file's footprint).

## Context

Fluvo decides between *create* and *update* on one thing only: the external id
in the file's `id` column. That is correct when Fluvo loaded the target itself.
It is wrong when the target already holds the records under a different
identity:

- an earlier load used another naming convention for its external ids;
- the records were typed in by hand and have no external id at all;
- a module or a previous integrator created them under its own ids.

In each case Fluvo finds no match for the file's id and creates a second,
parallel set of records. Where a unique constraint exists the rows fail with a
duplicate-key error; where none exists the duplicates are created silently.

This is not a corner case. One production migration hand-built four separate
maps (partners, brands, product templates, vendor price lines) from natural key
to existing external id to work around it. Before those maps existed, one run
produced 21,505 duplicate-key failures; another created 33,843 vendor price
lines and left 6,226 duplicated `(product, vendor, code)` groups. A hand-built
map also belongs to one database: a map built on a test copy points at ids that
do not exist on production, and nothing in the map says so.

`--resolve-relation` already matches on natural keys, but for a different
question: which record a *relational cell* points to. It does not decide the
identity of the row itself.

## Decision

**A row may be matched to an existing record by a declared natural key. A match
is recorded by giving the existing record the file's external id, in addition
to any id it already has. From then on the row is an ordinary update.**

### 1. Declared on the import, built from the target at run time

```text
fluvo import --model res.partner --file partners.csv --adopt-by vat
fluvo import --model product.supplierinfo --file prices.csv \
    --adopt-by product_tmpl_id,partner_id,product_code
```

`--adopt-by` takes one or more columns of the file. Together they form the key.
The same setting is available per flow as `adopt_by` in a flow file.

Fluvo reads the key fields of the existing records from the target at the start
of the run and matches in memory. There is no map file to keep, so a map can
neither go stale nor be used against the wrong database. The lookup is not
written to the id-map cache.

### 2. Adopting adds an external id; it never replaces one

For each matched row Fluvo creates one `ir.model.data` record that points the
file's external id at the existing record. External ids the record already has
are left untouched, so everything that still refers to the old id keeps
working.

This also covers records that have no external id at all, which a "rewrite the
file's id to the existing id" design cannot.

After adoption the row goes through the normal load path as an update. A later
run finds the file's id directly and needs no `--adopt-by`.

### 3. Matching rules

- **Rows whose id already exists are not matched.** Adoption only looks at rows
  whose external id is unknown to the target.
- **Exact comparison.** A value matches when it equals the stored value. Text is
  compared as stored; no trimming, case folding or fuzzy matching. Cleaning the
  key is a transform step, before the import.
- **Relational key columns compare by record.** A key column such as
  `partner_id` is resolved to the record it refers to first. If that reference
  cannot be resolved, the row is not adopted and fails as it does today.
  Inferring this from `--adopt-by` is still deferred; until then, resolve the
  relation to a database id outside Fluvo and adopt with `--by-id` (a file of
  `id` and `.id`), which states the match directly rather than inferring it.
- **Archived records are excluded by default; `--include-archived` opts in.**
  On a re-implementation or a clean-up — the projects adoption is for — archived
  records are usually old test rows and clutter, so matching them would adopt
  the wrong record. Only active records are matched by default; a faithful
  replica that must keep archived records too passes `--include-archived`.
  Either way, when archived records are excluded, any that share an adoption key
  with a file row are counted and reported, so a later collision on a unique
  rule or a silent duplicate is not the first sign of them. Adoption never
  changes a record's `active` state; the file decides that.

### 4. Company boundary

For a company-specific model, matching stays inside the company or companies
chosen with `--company-id` / `--all-companies`, plus records shared across
companies (`company_id` empty). A record that belongs to another company is
never adopted, even when its key matches. The dry run reports how many keys
exist only in another company, because that usually means the wrong company was
chosen.

### 5. Fluvo never chooses

Each of these sends the row to the fail file with a reason, and nothing is
written for it:

| Situation | Reason in the fail file |
| --- | --- |
| The key matches more than one existing record | the candidates, by database id and external id |
| Two rows in the file have the same key and neither id exists yet | the other row |
| The file's external id already points at a different record than the key does | both records |

A row with an empty value in any key column is not adopted. By default it is
created as a new record; `--adopt-empty-key fail` sends it to the fail file
instead.

### 6. Nothing is written before preflight passes

Adoption runs in two steps. The match is computed first, and the external ids
that will exist after adoption are handed to the preflight reference check as
present. The `ir.model.data` records are written only after preflight has
passed. A run that preflight stops leaves the target untouched.

### 7. External ids under an installed module's name are refused

The file's external id is added as given, including its module prefix
(`__import__.x`, `my_migration.x`). If that prefix is the name of a module
installed on the target, the run stops with an error before anything is
written. Odoo treats external ids under a module's name as that module's data
and can delete the records they point at when the module is updated. Adopted
master data must not be exposed to that.

### 8. Report before writing, log after

`--dry-run` with `--adopt-by` writes nothing and reports, per run: rows whose id
already exists, rows to adopt, rows to create, ambiguous rows, rows with an
empty key, and keys found only in another company.

A real run writes an adoption log next to the fail file: key, database id,
external ids the record already had, external id added. Deleting the listed
`ir.model.data` records undoes the adoption.

The run summary gains an `adopted` count. An adopted row is loaded like any
other row, so the reconciliation identity
`created + failed + unaccounted == total` is unchanged; `adopted` is reported
beside it, not added to it.

## Consequences

- The four hand-built maps, and the code that builds them, are replaced by one
  option. The class of silent duplication they guard against is closed for any
  model with a usable key.
- An adopted record carries two or more external ids. Odoo allows this. An
  export that asks for the external id returns one of them, and not necessarily
  the one the file used.
- The first run on a large model reads the key fields of every candidate record
  before loading. That cost is paid once per database; later runs match on id.
- Adoption depends on the quality of the key. A key that is not unique in the
  target produces fail-file rows, not wrong matches. That is the intended
  outcome, and it puts the cleanup where it belongs: in the source data or the
  target, before the load.
- `--adopt-by` on a company-specific model without a company choice is refused
  on a multi-company database, by the existing company check.

## Out of scope

- Merging duplicates that already exist in the target.
- Fuzzy or normalised matching.
- Adopting the line records of a one2many import.
- Removing or renaming the external ids a record already has.

## Open point

**Reading strategy for large targets.** Read every key of the model in pages, or
query only the keys present in the file. The choice depends on the ratio of file
rows to target records. It is settled by measurement during implementation, not
here.
