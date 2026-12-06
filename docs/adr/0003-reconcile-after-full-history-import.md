# ADR 0003 — Reconciling receivable/payable lines after a full-history import

**Status:** Proposed (design + open choices for review; no code in this change)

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

**Not one public sample populates `matchKeyID`/`recRef`.** More decisive, on the
**reconcilable control accounts** (where reconcile would act), grouping by the
cutover key and netting yields **no multi-line group that nets to zero** in
exact32 (26 lines → 26 singleton groups), twinfield31 (80 → all singletons),
banana32 (5 → all singletons). osfinancials' only net-zero groups come from
grouping **empty-ref** lines together — a false pair that the step must exclude.

So on today's public corpus the reconcile step would correctly reconcile
**almost nothing**: these full-history files genuinely leave their control
accounts open (consistent with cutover finding 26 open-item invoices in exact32).
This is the right outcome, but it means **the public samples cannot exercise the
reconcile path** — the synthetic fixture must be extended (see below).

## Decision (design)

1. **Stage writes a reconcile file** (full-history only), `reconcile.csv`: one row
   per posted move line on a reconcilable account that belongs to a group the
   file gives evidence for, with its deterministic line external id
   (`<move_xmlid>_l<n>`) and a stable `group` key. Grouping reuses
   `transform._effective_ref()` and the existing netting helper — the only new
   code is selecting the columns and emitting rows. A group is **only** written
   when its key is non-empty **and** it has ≥2 lines (a singleton is not a
   reconcile). Empty-ref lines are never grouped. A group that does not net to
   zero is written as a **partial** group (see below).

2. **`fluvo reconcile` action + `run: reconcile` flow step**, emitted only behind
   a new `stage --reconcile` flag (like `--post`), and implying `--post` (it
   needs posted moves). Mirrors the post step: batches, per-group isolation on
   error, a fail file (`reconcile.csv` → `reconcile_fail.csv`), counted outcomes,
   and an **idempotent** re-run — before reconciling, read each line's
   `reconciled` flag and drop groups whose lines are already reconciled
   (`already_reconciled`, unaccounted), so a converged re-run exits 0. Always
   called with `{no_exchange_difference: True, no_cash_basis: True}`.

3. **Partial reconcile is performed, not refused.** A group whose lines do not net
   to zero is still what the source matched; `reconcile()` reconciles as much as
   possible and leaves the residual open. That is faithful to a source
   part-payment, so the step calls `reconcile()` on the group and records it under
   `partial` (counted as done, residual reported) rather than failing it. The
   alternative — refusing non-netting groups — would wrongly drop real
   part-payments and is rejected.

4. **The unit of reconciliation is the group.** `total` = groups the file gives
   evidence for; `created + failed + unaccounted == total` holds, exactly as
   moves are the unit for post (ADR 0001).

5. **Preflight findings** name the groups skipped and why, with counts and bounded
   samples: `account_not_reconcilable`, `mixed_accounts`, `mixed_partners` (if the
   partner-split option is taken), `no_match_key` (singleton / empty key).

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
| `mixed_company` | `failed` | lines span companies (Odoo forbids) |
| `line_not_found` | `failed` | a line external id did not resolve (import not run?) |
| `not_posted` | `failed` | a line's move is not posted |
| `reconcile_refused` | `failed` | Odoo raised on `reconcile()` |

Buckets map onto the owner taxonomy in `lib/buckets.py` as the post reasons do.

## Open choices (for review — not decided here)

1. **Which key gates a reconcile?** `match_ref` is **0%** on every public sample,
   so a `match_ref`-only reconcile is a no-op on the entire current corpus (zero
   false-positive risk, zero effect). The cutover key
   (`match_ref → invoice_ref → doc_ref`) is broader but risks pairing unrelated
   lines that happen to share an invoice/doc number. **Recommendation:** reuse the
   full cutover key for consistency, but (a) require a non-empty key and ≥2 lines,
   and (b) record per group which source field supplied the key, so an operator
   can audit invoice-/doc-ref-based reconciles. Final gating (strict `match_ref`
   vs. include fallbacks, perhaps per-dialect) is yours to set.

2. **Partner in the grouping key.** Cutover groups by `(account, partner, ref)`.
   Reconcile needs same *account* (hard Odoo rule) but **not** same partner, and a
   payment line on a control account is often partner-less while its invoice
   carries the partner — so `(account, partner, ref)` would never pair a
   partner-less payment with its invoice. **Recommendation:** group reconcile by
   `(account, ref)` (partner-independent), reusing `_effective_ref()` for the key.
   This is the one place reconcile's grouping columns differ from cutover's; flag
   if you'd rather keep them identical.

3. **No public sample exercises the path.** Since none carry a match key, the
   synthetic fixture in `tests/auditfile/xaf_fixtures.py` must be **extended** to
   emit `matchKeyID`/`recRef` pairs (an invoice + its settling payment on a
   control account) so the reconcile step and the tie-out are actually tested.
   Confirm this is the intended way to cover it (the standing rule is synthetic
   fixtures only; public samples are never committed).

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
