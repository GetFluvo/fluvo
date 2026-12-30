# Guide: Importing from an audit file (XAF)

A tax-authority **audit file** is a complete, standardised export of a company's
financial year — the chart of accounts, every customer and supplier, the
journals, and every transaction. Many jurisdictions mandate it, so it is
reliably available, and it is the highest-fidelity source for migrating a
company's history into Odoo.

Fluvo imports the Dutch **XAF** (*XML Auditfile Financieel*), versions **3.2**
and **4.0**, today. The design generalises to the wider SAF-T family (see
[Adding a new format](#adding-a-new-format-for-contributors)).

## The idea: a compiler, not a loader

Fluvo treats an audit file as something to **compile**, not to load directly:

```text
audit file ──reader──▶ canonical ledger ──transform──▶ stage dir ──▶ fluvo --flow-file
 (per format)           (format-neutral)   (Odoo-shaped)   CSVs + flows.yml
```

The connector produces a **stage directory** of ordinary Odoo-shaped CSVs plus a
generated `flows.yml`. Loading is then the flow runner you already use, so the
reconciliation contract — upsert on external id, fail files, and
`created + failed + unaccounted == total` — comes from the existing engine
unchanged. There is no new write path to Odoo.

This also means every step is inspectable: you can read the staged CSVs, edit the
account mapping, and re-run, all before a single record reaches Odoo.

## Step 1 — inspect (no Odoo needed)

Start by looking at the file. `inspect` is read-only and needs no connection:

```bash
fluvo auditfile inspect company-2024.xaf
```

It reports the format and version, the producing software, the reporting period
and currency, the entity counts, and whether the file balances. Add `--json` for
a machine-readable summary.

## Step 2 — stage

`stage` compiles the file into a directory of CSVs and a `flows.yml`:

```bash
fluvo auditfile stage company-2024.xaf --out ./stage --connection-file prod.conf
```

This writes, into `./stage`:

| File | What it is |
|------|------------|
| `partners.csv` | `res.partner` rows (deduplicated) |
| `partner_receivable.csv` / `partner_payable.csv` | the control-account property for the partners with an open item (cutover) |
| `partner_banks.csv` | `res.partner.bank` rows (one per partner with a bank) |
| `accounts.csv` | `account.account` rows (only those to **create**) |
| `journals.csv` | `account.journal` rows |
| `moves.csv` | `account.move` rows (draft), with their lines |
| `account_map.csv` | the **editable** account-typing proposals |
| `account_matches.csv` | the reviewable source↔target account pairing (`--match-accounts`) |
| `partner_aliases.csv` | every source id → surviving partner external id |
| `open_invoices.csv` | one draft invoice/bill per open AR/AP item (cutover) |
| `open_items.csv` | the netted open-item breakdown, for audit (cutover) |
| `preflight.json` | the structured preflight report |
| `flows.yml` | the generated flow that loads the CSVs in order |

Nothing is written to Odoo. Staging is deterministic: the same file always
produces an identical stage.

### Running the flow, and its exit codes

Loading is the flow runner you already use:

```bash
fluvo --flow-file ./stage/flows.yml --summary-json ./stage/run.json
```

The run's **exit code** tells automation (CI, cron) *what kind* of outcome it
was, so "some rows were rejected" is not mistaken for "the tool broke":

| Exit code | Meaning |
|-----------|---------|
| `0` | Every step converged — nothing was rejected. |
| `3` | No step's command failed, but at least one step rejected rows to a fail file (a `partial`). This does **not** mean every step ran: with the default `on_error: abort`, the run stops at the first partial, so later steps and flows may not have run. Read the fail files (fix and re-run, or recover them with `fluvo review ... --fail`), and check `aborted` / `totals.skipped` in the summary. |
| `1` | A step's command failed — a connection, structural or command error, distinct from rejected rows. |

A hard failure (`1`) outranks rejected rows (`3`) in the same run. The same
grade is written to `--summary-json` as `exit_code`, alongside `aborted` and
`totals` (`planned`, `steps`, `skipped`) so a caller can tell how far the run
got. This grading is **only** the flow runner; a single `fluvo import` (or other
command) keeps its own exit code.

**Where the rejected rows land.** Each import step writes its fail file next to
the staged CSVs, under a subdirectory named for the connection file's stem:

```
./stage/<connection-stem>/<csv-stem>_<model>_fail.csv
# e.g. ./stage/target_sandbox/moves_account_move_fail.csv
```

A fail file is *always* written and is header-only when nothing failed, so its
mere presence tells you nothing. Rather than open each CSV and count rows, read
the `--summary-json`: every step carries its `fail_file` path and its `fail_rows`
count, and `totals.fail_rows` sums them across the run.

> **Changed in a recent release (breaking for scripts that test `== 1`):** a run
> that rejected rows now exits `3`, where it previously exited `1`. Because the
> default `on_error` is `abort`, exit `3` may mean the run *stopped* at the first
> partial — treat it as "stopped or finished with rejected rows", not "finished".
> A check of `!= 0` ("anything went wrong") is unaffected; a check that tests
> specifically for `1` should be updated to also handle `3`.

### Preflight is fail-fast

Before writing `flows.yml`, `stage` runs a preflight over both the source data
and the **generated moves** and prints a summary.

**Errors** always block — Odoo would reject the import, or the data is wrong:

- a source transaction, or a *generated* move (opening or history), that does
  not balance;
- a line referencing an account or journal not in the file;
- a duplicate move or move-line external id (two records collapsed onto one id);
- a **parse anomaly** — a source amount or date that was present but could not
  be parsed. It is recorded, never silently coerced to zero, and listed with the
  offending value so you can fix the file or the export;
- the file's own declared control totals not matching what was parsed — a
  completeness check: the file may be truncated or mis-parsed. This has its own
  `--allow-control-total-mismatch` override (so `--allow-warnings` cannot quietly
  let a short file through); use it only once you have confirmed the file is
  whole;
- with `--match-accounts`, a matched receivable/payable account the target
  cannot reconcile (or that is the wrong type), or a code that exists in the
  target but could not be matched (so re-creating it would duplicate the code).

**Warnings** block by default too (so you see them); review, then re-run with
`--allow-warnings` to let them all through, or `--accept-warning CODE`
(repeatable) to let one code through while the rest keep blocking — the block
message names a blocking code to copy. Each warning carries a stable `code` (see
`preflight.json`), e.g. `--accept-warning derived_due_date`. A typo'd or unknown
code is rejected with the list of valid codes, and an error code cannot be
accepted. Whatever you accept is recorded under `accepted` in `preflight.json`
(code, count, and whether via `--accept-warning` or `--allow-warnings`), so it is
always visible afterwards what was deliberately let through:

- a referenced customer/supplier that is not defined;
- a non-EUR file currency, or an individual line in a foreign currency, needing
  an FX review (only the base amount is staged);
- account types that came from the numbering heuristic, or an account whose type
  contradicts the source's balance/P&L kind;
- with `--match-accounts`, a matched account whose target type differs from the
  source typing;
- transactions that share a journal/number with no distinguishing period, so
  their external id depends on file order;
- in cutover, a control account whose opening subledger does not tie to its GL
  opening balance, a derived due date, or a reversed-sign open item staged as a
  refund.

Setting `--default-payment-days` explicitly downgrades the derived-due-date
warning to an informational note (`info` severity): deriving the due date from
the invoice date plus that number of days is then your deliberate choice, so it
no longer blocks.

When preflight blocks, the data and `preflight.json` are still written for
inspection — only `flows.yml` is withheld, and a stale one from an earlier,
passing run is removed so nothing looks runnable that is not.

### Account typing and `account_map.csv`

Fluvo proposes an Odoo `account_type` for every account through a chain, most
authoritative first:

1. **Your override** — an edited `account_map.csv` (see below). Always wins.
2. **RGS** — the bundled `rgs_account_type` mapping set maps an account's RGS
   reference code to a type by the longest group code that is a prefix of it (so a
   deep leaf such as `BVorDebHad` is typed via its group `BVorDeb`). The `source`
   column then reads `rgs:<group>`. The code is read from 4.0's `RGScode`, and
   from a 3.x `leadReference` where real exports (e.g. Exact) carry it — but only
   when the value has RGS shape (`B`/`W` + letter groups), so a generic lead
   scheme that fills `leadReference` with plain numbers (e.g. Banana) is ignored
   and the account falls to the heuristic. Even an RGS match is a **proposal**:
   the source's own RGS linkage can be wrong (e.g. a VAT account filed under a
   receivable group), so review the `account_type` column before loading.
3. **The Dutch numbering heuristic** — e.g. `13xx` → receivable, `16xx` →
   payable, `10xx–12xx` → bank/cash, `8xxx` → revenue.

Heuristic and fallback results are **proposals**, never applied silently: they
are written to `account_map.csv` with a `source` column, and flagged in
preflight. To correct them, edit the `account_type` column of `account_map.csv`
and re-stage with it:

```bash
fluvo auditfile stage company-2024.xaf --out ./stage \
    --connection-file prod.conf --account-map ./stage/account_map.csv
```

Accounts typed receivable or payable are set `reconcile = True` automatically.

### Partner deduplication

Dutch source systems often hold one company as both a customer and a supplier,
as two records. Fluvo merges records that share a normalised Chamber-of-Commerce
(KvK) number or VAT number into a single `res.partner` carrying both
`customer_rank` and `supplier_rank`. Matching is **transitive**: a record known
only by KvK and one known only by VAT still merge when a third record ties the
two together. The merge is lossless and auditable: `partner_aliases.csv` records
every source id and the surviving partner it maps to, and transaction lines
resolve through it. Pass `--no-dedup` to keep every source record as its own
partner.

The KvK number is written to `company_registry` on Odoo 16–19. Odoo 20 keeps
partner identifiers in the `additional_identifiers` JSON instead, so there it is
staged as `{"NL_KVK": "<8 digits>"}` — the value Odoo uses for Peppol/NLCIUS
(scheme `0106`). Odoo 20 accepts only 8-digit KvK numbers: any other value is
left out and named in the `partner_registry_not_staged` preflight warning.
Odoo replaces that JSON as a whole on write, so `stage` (given a connection)
reads the identifiers the partners already carry and merges the KvK number into
them. Re-stage before a re-import: loading an old stage directory again would
undo identifier changes made in Odoo since it was staged.

The partner **country** is staged (resolved to its Odoo external id, e.g.
`base.nl`), and a partner **bank account** becomes a `res.partner.bank` row
(`partner_banks.csv`), loaded as its own step after the partners. The bank step
is omitted when no partner carries an account.

## Step 3 — choose a mode

`--mode` controls what the transaction history becomes:

- **`full_history`** (default) — every transaction becomes a draft
  `account.move`, plus one opening-balance move carrying the GL opening balances
  as-is. Use it to carry the complete ledger across.
- **`cutover`** — the **closing position at the end of the period**: each
  account's opening balance plus the year's movement. Each open AR/AP item
  becomes a **real draft invoice or bill** (`out_invoice` / `in_invoice`, or
  `out_refund` / `in_refund` for a credit note or an unallocated payment), one
  per item, carrying the **residual** open amount as a single tax-free line on a
  dedicated **clearing account**, with the original invoice date, derived due
  date and partner. The **accounting date** is the cutover date (so the entry
  lands in the open period, not the original invoice's likely-locked one), and
  the invoice posts to a dedicated opening sale/purchase journal. The source
  document number — invoice or supplier bill — is kept in `ref`, and Odoo numbers
  the move from the opening journal's sequence (forcing the historical number as
  the `name` would clash with the cutover date — Odoo ties a move's sequence to
  its date and rejects, for example, a `2023-…` number dated at a 2024 period
  end, strictly so on Odoo 16). On **customer invoices and refunds** the number
  is also written to `payment_reference`, the communication a customer pays with,
  so dunning reminders and bank-statement matching keep recognising the migrated
  document; vendor bills carry it in `ref` only. The receivable/payable line lands
  on the
  **source control account** — the connector stages the partner's
  receivable/payable property to force it, rather than Odoo's default, and does
  so only for the partners that have an open item (in a separate update file),
  so no other partner's default is touched — and when `--match-accounts` shows the
  source control is already the company's default receivable/payable account, the
  property is left unset so Odoo falls back to that same account. The one opening move then carries each
  account's closing balance, with the clearing account holding the counter-amount
  of all those invoices (so it nets to zero) instead of the AR/AP totals. Open
  items are the prior-year opening subledger plus this year's lines, matched on
  an explicit reconciliation key, else the invoice reference, else the document
  reference, so a settled invoice drops out and a payment never leaves a phantom
  entry. Use it to start fresh in Odoo while keeping the open invoices as
  invoices — so they show in the aged balance and can be reconciled against
  incoming payments.

  The invoices land **draft**, like the moves: reminders and follow-up only see
  them once they are posted (ADR 0001). The original total is not reconstructed —
  only the residual — so do not expect a payment history on them. Because XAF
  carries no due date, each is derived from the invoice date plus
  `--default-payment-days` (30 by default) and preflight reports the count.

  Profit-and-loss accounts carry their closing balance by default. Pass
  `--result-account <code>` to close them into one result/equity account instead,
  for a clean balance-sheet-only opening. Pass `--clearing-account <code>` to
  choose the clearing account (a synthetic one is created otherwise), and
  `--open-sale-journal` / `--open-purchase-journal` to post the invoices to an
  existing journal instead of the staged dedicated ones. Every staged move
  balances, and preflight errors if the clearing account does not net to zero.

## Step 4 — load

Loading is the ordinary flow runner, pointed at the generated flow:

```bash
fluvo --flow-file ./stage/flows.yml
```

The flow loads **accounts → journals → partners → partner receivable/payable →
partner banks → moves → open invoices** in that order (accounts before partners,
because a partner's receivable/payable property references an account; the
property-update, bank and open-invoice steps appear only when they have rows).
The moves and open-invoice steps use
Odoo's one-to-many load format (`--o2m`) so each move/invoice and its lines are
created together. Because every record carries a deterministic external id, a
second run **updates** rather than duplicates — re-running a failed load
converges.

### Tuning the load (`--import-worker`, `--import-batch-size`)

By default each import step runs single-worker. To tune the generated flow
without hand-editing it, stage with `--import-worker N` and/or
`--import-batch-size N` — they write `worker: N` / `batch_size: N` onto every
import step:

```bash
fluvo auditfile stage file.xaf --out ./stage --connection-file odoo.conf \
  --import-worker 2 --import-batch-size 500
```

A parallel `account.move` load can contend on database locks (a batch that hits
a lock sends its rows to the step's fail file, recoverable with a `--fail`
re-run); the import command warns when a worker count above one is asked for.
Measure before raising the worker count, and prefer the single-worker default
for the move steps unless a measurement shows a gain.

### Posting the entries (`stage --post`)

By default the load lands everything as **draft** and stops there. To also post
the journal entries, stage with `--post`:

```bash
fluvo auditfile stage file.xaf --out ./stage --connection-file odoo.conf --post
fluvo --flow-file ./stage/flows.yml
```

`--post` adds a `post` step to the generated `flows.yml` for each `account.move`
file — the opening entry and, in cutover, the open-item invoices — running
**after every import**, in that order, so the clearing account is only
momentarily non-zero. Posting is **one-way** (unlike the load, it does not
converge on re-run), which is why it is opt-in. It is still **safe to re-run**: a
move already posted — by an earlier run or by someone in Odoo — is left untouched
and counted, never posted twice. A move Odoo would silently re-date past a lock
date, or otherwise refuse, is **not posted**; it lands in a `_post_fail.csv` with
a named reason and aborts the flow, so a partial post is a reported state you
resolve and re-run, not a silent half-finished cutover. The semantics are in
[ADR 0001](../adr/0001-account-move-load-and-post.md).

### Multi-currency and the rate table

Odoo stores exchange rates in `res.currency.rate` and reads the rate **of an
entry's own date** — the most recent rate dated on or before the move
(`res.currency._get_rates`: `name <= date`). How much that matters on load
depends on what a line carries:

- **A line that carries its own booked company amount** (a `debit`/`credit`) is
  loaded **as booked** — Odoo keeps that amount and the foreign `amount_currency`
  as given, even when their implied rate differs from the table, and the move
  still balances (verified on Odoo 16–20). The rate table does not change what
  lands; it matters for what comes **after** the load — currency revaluation,
  the exchange differences a later reconcile may compute, and multi-currency
  reports.
- **A line that carries only a foreign `amount_currency`** (no company amount)
  has its company balance **derived by Odoo at the move date's rate**
  (`balance = amount_currency / rate`, verified on Odoo 16–20). Here the rate for
  that date **must already be in the table** — an entry dated after a rate
  converts at it, one dated before falls back to the nearest earlier rate (or
  1.0). So for this kind of history, load the rates **before** the moves.

**What the audit-file stage emits:** the staged move lines carry `debit`/`credit`
only — no `currency_id` or `amount_currency` (`transform._MOVE_COLUMNS`). An
audit-file import is therefore the **booked** case above: amounts land in the
company currency as the file booked them, and the load itself does no conversion.
Load currencies and rates yourself if you need revaluation or reporting on top.

When you do load rates — for the derived case, or to prepare revaluation — load
them as their own step, before the entries that use them, with the same idempotent
loader. The mechanics (which column to load, global vs. company rates, activating
the currency) are the same for every monetary import, so they live in one place:
see [Currencies and rates come first](#currencies-and-rates-come-first).
That rule applies to sale and purchase orders too — they are not audit-file
imports, but they store a dated `currency_rate` the same way.

## What lands, and what is deferred

Without `--post` everything lands as **draft** — the moves, and the cutover
open-item invoices. Posting is the separate, explicit, deliberately
non-idempotent step above (see
[ADR 0001](../adr/0001-account-move-load-and-post.md)); **auto-reconciliation is
not performed** by this connector yet. **Reminders and follow-up only see the
open-item invoices once they are posted.** The staged data is built so that the
post step — and a later reconcile step — slot in without reshaping anything.

**`full_history` lands plain journal entries, not invoices.** It creates
`account.move` records with lines, not `account.move` *invoices*: no invoice/bill
documents, no `payment_state`, no customer/vendor invoice lists. VAT codes are
read and surfaced, but the staged lines carry **no taxes or tax tags**, so Odoo's
VAT/tax reports are empty for imported history — the figures live in the ledger
balances, not the tax engine. (The `cutover` open-item invoices *are* real
invoices, but they too carry a single tax-free residual line, not the original
tax detail.) Recreating prior-period tax reports or full invoice documents is a
separate, heavier mapping this connector does not attempt.

**Money is handled as floating-point** throughout, compared with a fixed `0.01`
tolerance (the same tolerance the import engine and [ADR
0001](../adr/0001-account-move-load-and-post.md) use). Balances therefore tie out
to the cent, not to exact integer minor units; a file whose own rounding differs
by more than a cent per move is surfaced by preflight rather than absorbed.

## Targeting a company that already has a chart of accounts

By default the connector **creates** the accounts it finds, keyed by code. That
fits a company set up empty. On a target that already has a localisation chart
(for example `l10n_nl`), you instead want the file's accounts **matched** onto
the accounts already there, not re-created. Two ways, which combine:

- **`--match-accounts`** reads the target chart over `--connection-file` and, for
  each file account whose code already exists, references the existing account
  instead of creating one:

  ```bash
  fluvo auditfile stage company-2024.xaf --out ./stage \
      --connection-file prod.conf --company base.main_company --match-accounts
  ```

  The read is **scoped to `--company`** (a code is unique only within a company)
  and captures each account's type and reconcile flag, not just its code. It
  reads **active and archived** accounts alike: an archived account still owns
  its code, so matching against it is what stops `stage` from re-creating a
  duplicate code. (This is deliberately unlike `fluvo export` and the plain
  `fluvo compare`, which read active records only unless you pass
  `--include-archived`.) Only codes that are **unique** in the target and already
  carry an external id are matched; matched accounts are **referenced, never
  modified** — the connector does not touch the name, type or any other field of
  an account that already exists. The reads are the only time `stage` talks to
  Odoo, and it only reads.

  The match is then **verified**: a matched pair whose target type differs from
  the source typing is a warning, and a matched receivable/payable account the
  target cannot reconcile is an error. A code that exists in the target but could
  not be matched (ambiguous, or no external id) is also an error — re-creating it
  would duplicate the code; give that account an external id or pin it by hand.
  Every pairing is written to `account_matches.csv` for review.

- **`target_xmlid` in `account_map.csv`** pins an account onto an existing
  external id by hand, with no live connection — useful to review or override
  the matches in the file you already edit. A filled `target_xmlid` wins.

Matched accounts are left out of `accounts.csv` (nothing to create) and every
move and opening line references the existing account's external id. `stage`
reports how many accounts were matched versus created.

## What XAF cannot give you

Verified against the official Belastingdienst XSDs, XAF (3.2 and 4.0) carries **no
fixed-asset register** — no purchase value, depreciation method, or depreciation
history. Asset book values appear only as ordinary ledger balances. Transferring
those alone yields a correct balance sheet but an incorrect depreciation state,
so a faithful asset migration needs a **separate source** (for example a fixed
-asset export from the source system); it cannot come from the audit file.

## Adding a new format (for contributors)

The canonical model is SAF-T–shaped on purpose, so a second format reader is
thin. A reader is any object with:

```python
class MyReader:
    format_name = "fec"  # the --format value

    def detect(self, path: str) -> bool:
        """Cheaply sniff whether this reader recognises the file."""
        ...

    def read(self, path: str) -> CanonicalLedger:
        """Parse the file into the canonical frames."""
        ...
```

`read` returns a
{py:class}`~fluvo.auditfile.canonical.CanonicalLedger` — the frames `header`,
`accounts`, `partners`, `journals`, `moves`, `lines`, `opening_lines`,
`vat_codes` and `anomalies`, each with the fixed schema documented in
{py:mod}`fluvo.auditfile.canonical`. Map your format's own element names onto
those columns and normalise its code sets onto the canonical vocabularies
(partner role, account kind, journal kind); record a present-but-unparseable
cell in `anomalies` rather than dropping it; the transform, preflight and stage
layers then work unchanged.

For large files, stream the parse (don't build a DOM) and flush rows in chunks —
see {py:mod}`fluvo.auditfile.formats.xaf` for the pattern.

Register a built-in reader in the format registry, or ship one **out of tree**:
advertise the entry-point group `fluvo.auditfile_formats` from your own
distribution and Fluvo loads it on first use. See the
[roadmap](../ROADMAP.md) for the formats we want next (FEC, the SAF-T family,
DATEV).
