# ADR 0003 — Reconciling receivable/payable lines after a full-history import

**Status:** Deferred — the design and the choices below are settled, but the step
is **not implemented**. On the public corpus it would reconcile nothing (see the
coverage numbers), so it is parked until a real file with `recRef`/`matchKeyID`
coverage is available to test against (PR #426).

**Follows:** [ADR 0001](0001-account-move-load-and-post.md) (load + post),
[ADR 0002](0002-audit-file-connectors.md) (the audit-file connectors)

## Context

`fluvo auditfile stage --mode full_history` lands every source transaction as a
draft `account.move`; `--post` posts them. After that, **every line on a
receivable/payable control account is open** — Odoo has matched no payment to any
invoice, because the audit file is a flat journal and nothing told Odoo which
credit settles which debit. The imported books are arithmetically correct but
operationally wrong: the aged-balance and "paid/unpaid" views show everything
outstanding.

The source system *did* know the matches. XAF carries them as a per-line key
(`matchKeyID` in 4.0, `recRef` in 3.2/3.1), already read onto canonical lines as
`match_ref` (`auditfile/canonical.py`, `auditfile/formats/xaf.py`). **Cutover**
mode already groups and nets open items on that key, falling back to the invoice
reference then the document reference (`transform._effective_ref`,
`transform._open_items`). This ADR adds a **reconcile** step to full-history mode
that reuses that same key derivation — not a second one — to tell Odoo which
posted lines the source had matched, so the imported ledger shows the *same* open
items the source had, and nothing more.

There is no reconcile action anywhere yet. The post step
(`lib/actions/move_poster.py`, `fluvo post`, `run: post`, ADR 0001) is the
pattern this follows: named refusal reasons, a fail file, counted outcomes, an
idempotent re-run.

## What the Odoo source says (16–20)

Read from the local images (`ghcr.io/oca/oca-ci/py3.1x-odoo{16..20}.0`,
`odoo/addons/account/models/account_move_line.py`, `odoo/odoo/models.py`). These
are **source-verified, not yet exercised on a running instance** — ADR 0001's
split of decision (#358) from on-real-Odoo verification (#359) applies here too;
the points below become a verification checklist for the implementation PR.

### Reconcile over RPC

`account.move.line.reconcile()` is a plain public method on a recordset on every
version (16: a long body; 18–20: `return self._reconcile_plan([self])`), with no
`@api.model`/private decorator. So it is callable over the external API exactly
as the post step calls `action_post`: `get_model("account.move.line").reconcile(
ids, context=…)`, one call per group of lines to reconcile together. Its
preconditions (identical 16–20, as `UserError`) shape the grouping:

- **every line's move must be `posted`** → reconcile *requires* post (so the flow
  step implies/requires `--post`);
- **all lines must be on the same account**, and that account must have
  `reconcile = True` (control accounts already do: transform sets it);
- **all lines must be in the same company**;
- **a line already reconciled raises** → the re-run must *pre-filter* reconciled
  lines, never re-send them (this is where idempotency lives).

### Do lines get a usable external id through the o2m load?

**Yes.** `moves.csv` loads o2m into `account.move`; transform writes
`line_ids/id = <move_xmlid>_l<n>` for every line (`transform._move_row`). Odoo's
`load()` extracts one2many sub-records with their `id` sub-field recursively
(`models._extract_records`) and registers each in `ir.model.data`
(`__ensure_xml_id`), so the line xmlids persist. The reconcile step therefore
addresses lines by that deterministic external id, resolved in batches through
the **existing** `immutable.resolve_records(conn, "account.move.line", …)` — the
same resolver the load guard already uses (`lib/immutable.py` has an
`account.move.line` rule). No new addressing scheme is needed, and no heuristic
line-matching fallback.

### Lock dates, exchange differences, cash-basis entries

`reconcile()` can **auto-create journal entries** that would break the file's
debit = credit tie-out:

- **exchange-difference** moves (when currency residuals differ), and
- **tax cash-basis** moves (when `company.tax_exigibility` is on and the account
  is receivable/payable).

Both are gated by context on every version (16 `reconcile`; 18/20
`_reconcile_plan_with_sync` / `is_cash_basis_needed`): passing
**`no_exchange_difference=True` and `no_cash_basis=True`** suppresses them. Odoo
itself uses exactly this pair internally (e.g. 18 `aml.py:3267`, 20
`aml.py:3536`), so it is the sanctioned lever, not a hack.

**Decision: always reconcile with `{no_exchange_difference: True, no_cash_basis:
True}`.** With both off, reconcile creates **no `account.move`** — only
`account.partial.reconcile` / `account.full.reconcile` rows, which are not
journal entries — so:

- the file's debit = credit balance is untouched (nothing new is posted);
- **lock dates do not apply** (they gate posting moves; reconcile posts none).
  Un-suppressed, an exchange/cash-basis move dated in a locked period would raise
  or silently shift exactly as ADR 0001 found for posting — suppression removes
  that failure mode entirely.

A currency residual that would have become an exchange-difference write-off
instead remains as a partial reconcile (small open residual). That is acceptable
and is covered by the partial-reconcile decision below.

## How much do the public samples actually carry?

Measured with the real reader over the public samples
(`xaf-demo/`, re-downloadable per `real-xaf-findings.md`). **Per-line key
coverage, all lines:**

| sample (XAF ver) | lines | `match_ref` | `invoice_ref` | `doc_ref` | any |
|---|--:|--:|--:|--:|--:|
| exact32 (3.2) | 167 | **0%** | 68.3% | 7.8% | 68.3% |
| twinfield31 (3.1) | 181 | **0%** | 59.7% | 100% | 100% |
| banana32 (3.2) | 121 | **0%** | 0% | 100% | 100% |
| osfinancials (3.2) | 10 | **0%** | 0% | 0% | 0% |
| xaf40_test (4.0) | 2 | **0%** | 100% | 100% | 100% |

(`match_ref` is the reader's per-transaction-line view.) The public corpus
carries **almost no match key**: four of the five files have **zero**
`matchKeyID`/`recRef`, and the Twinfield file has exactly **one** — `recRef=12`,
1 of 181 lines — and even that one sits on an **opening-balance subledger line**
(`sbLine`), not a transaction line, so the reader surfaces **0** onto the
transaction-line `match_ref` reconcile would act on. More decisive, on the
**reconcilable control accounts** (where reconcile would act), grouping by the
cutover key and netting yields **no multi-line group that nets to zero** in
exact32 (26 lines → 26 singleton groups), twinfield31 (80 → all singletons),
banana32 (5 → all singletons). osfinancials' only net-zero groups come from
grouping **empty-ref** lines together — a false pair that the step must exclude.

So on today's public corpus the reconcile step would correctly reconcile
**nothing**: these full-history files genuinely leave their control accounts open
(consistent with cutover finding 26 open-item invoices in exact32). This is the
right outcome, but it means **the public samples cannot exercise the reconcile
path** — which is why the step is **deferred** until a file with real match-key
coverage exists, and why the synthetic fixture must be extended (see below) to
test it in the meantime.

## Decision (design)

1. **Stage writes a reconcile file** (full-history only), `reconcile.csv`: one row
   per posted move line on a reconcilable account that belongs to a group the
   file gives evidence for, with its deterministic line external id
   (`<move_xmlid>_l<n>`) and a stable `group` key.

   **The default trigger is the explicit match key only** (`match_ref`, i.e.
   `matchKeyID`/`recRef`): a wrong reconcile on posted books is costly to undo, a
   missed one changes nothing, so the safe default never guesses. The
   invoice-/document-number fallback (the rest of `transform._effective_ref()`) is
   a **separate opt-in** flag, off by default (resolved choice 1).

   **Grouping key is `(account, ref)`** — partner-independent, so a partner-less
   payment line pairs with its invoice — reusing `_effective_ref()` for the key
   and the existing netting helper. A group that **mixes two different non-empty
   partners is refused** (`mixed_partners`): supplier invoice numbers collide
   across suppliers, so a shared ref across two partners is not evidence of a
   match (resolved choice 2). A group is **only** written when its key is
   non-empty **and** it has ≥2 lines (a singleton is not a reconcile); empty-ref
   lines are never grouped. A group that does not net to zero is written as a
   **partial** group (see below).

2. **`fluvo reconcile` action + `run: reconcile` flow step**, emitted only behind
   a new `stage --reconcile` flag (like `--post`), and implying `--post` (it
   needs posted moves). Mirrors the post step: batches, per-group isolation on
   error, a fail file (`reconcile.csv` → `reconcile_fail.csv`), counted outcomes,
   and an **idempotent** re-run (`already_reconciled`, unaccounted), so a
   converged re-run exits 0. Always called with `{no_exchange_difference: True,
   no_cash_basis: True}`.

   **Re-run detection must handle part-paid groups.** A fully-reconciled line has
   `reconciled = True`, so dropping groups whose lines are all reconciled covers
   the full case. But a **partial** reconcile leaves its lines `reconciled =
   False` with existing `account.partial.reconcile` links — so a naive
   `reconciled`-flag check would re-send it and Odoo would raise "already
   reconciled" on the partial. The re-run therefore reads each line's
   `matched_debit_ids`/`matched_credit_ids` (or `amount_residual` vs the line
   amount) as well as `reconciled`: a group whose lines already carry partials for
   one another is treated as **already done**, not re-sent. This is the one place
   the re-run logic is more than a boolean flag.

3. **Partial reconcile is performed, not refused.** A group whose lines do not net
   to zero is still what the source matched; `reconcile()` reconciles as much as
   possible and leaves the residual open. That is faithful to a source
   part-payment, so the step calls `reconcile()` on the group and records it under
   `partial` (counted as done, residual reported) rather than failing it. The
   alternative — refusing non-netting groups — would wrongly drop real
   part-payments and is rejected. Note the re-run consequence above: a partial
   group's lines stay `reconciled = False`, so convergence is judged by the
   existing partials, not the flag.

4. **The unit of reconciliation is the group.** `total` = groups the file gives
   evidence for; `created + failed + unaccounted == total` holds, exactly as
   moves are the unit for post (ADR 0001).

5. **Preflight findings** name the groups skipped and why, with counts and bounded
   samples: `account_not_reconcilable`, `mixed_accounts`, `mixed_partners` (a
   shared ref across two different partners), `no_match_key` (singleton / empty
   key / fallback-only when the fallback is off).

6. **Tie-out, asserted in e2e:** after reconcile, the residual open AR/AP **per
   control account** must equal the **cutover-mode open-item total** for the same
   file. Cutover computes the open items by netting the same key; full-history +
   reconcile must leave exactly those open. This is the correctness anchor and is
   added to the e2e suite on 18 and 20 (`A.assert_reconciled` already guards the
   count identity; this adds the *balance* identity).

### Reconciliation categories introduced

| Reason | Counts as | Meaning |
|---|---|---|
| `reconciled` | `created` | group fully reconciled by this run |
| `partial` | `created` | group reconciled; a residual remains open (source part-payment) |
| `already_reconciled` | `unaccounted` | re-run; lines already reconciled |
| `would_reconcile` | `unaccounted` | `--dry-run` |
| `cancelled` | `unaccounted` | stopped via the cancel token |
| `mixed_accounts` | `failed` | lines span accounts (Odoo forbids) |
| `mixed_partners` | `failed` | shared ref across two different non-empty partners |
| `mixed_company` | `failed` | lines span companies (Odoo forbids) |
| `line_not_found` | `failed` | a line external id did not resolve (import not run?) |
| `not_posted` | `failed` | a line's move is not posted |
| `reconcile_refused` | `failed` | Odoo raised on `reconcile()` |

Buckets map onto the owner taxonomy in `lib/buckets.py` as the post reasons do.

## Resolved choices (settled on PR #426, for the eventual implementation)

1. **The default trigger is the explicit match key only** (`matchKeyID`/`recRef`).
   A wrong reconcile on posted books is costly to undo; a missed one changes
   nothing — so the default never guesses. The invoice-/document-number fallback
   (the rest of `transform._effective_ref()`) is a **separate opt-in** flag, off
   by default. (On the current corpus this makes the step a no-op, which is why it
   is deferred rather than shipped inert.)

2. **Group by `(account, ref)`** so a partner-less payment pairs with its invoice,
   **but refuse a group that mixes two different non-empty partners**
   (`mixed_partners`) — supplier invoice numbers collide across suppliers, so a
   shared ref across two partners is not evidence of a match. This is the one
   place reconcile's grouping differs from cutover's `(account, partner, ref)`.

3. **Extend the synthetic generator** (`tests/auditfile/xaf_fixtures.py`) with
   matched pairs (an invoice + its settling payment carrying a shared
   `matchKeyID`/`recRef` on a control account) to exercise the step and the
   tie-out. Public samples are never committed.

## Consequences

- Full-history imports can show the same open items the source had, closing the
  "everything looks unpaid" gap, without a second grouping implementation.
- Reconcile creates no journal entries (auto-entries suppressed), so it is
  balance-neutral and lock-date-safe by construction.
- Reconcile is opt-in (`--reconcile`), implies post, and re-runs idempotently.
- The design is source-verified against Odoo 16–20; the implementation PR must
  verify on a running instance (18 and 20 at least) that: the o2m load persists
  line xmlids, `reconcile()` over RPC with the suppression context creates no
  move, and the per-account residual tie-out matches cutover.
- The reconcile path is untested by the public corpus; the synthetic fixture
  gains match-key pairs to exercise it.
