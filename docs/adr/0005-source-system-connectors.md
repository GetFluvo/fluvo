# ADR 0005 — Source-system connectors: read the live system, compile the same stage

## Status

Proposed. Not implemented. No code accompanies this ADR.

## Context

[ADR 0002](0002-audit-file-connectors.md) established the audit-file route: a
connector is **a compiler, not a loader**. It turns a tax-authority audit file
into a *canonical ledger*, then into a *stage directory* (Odoo-shaped CSVs plus a
generated `flows.yml`) that the existing flow runner loads. The connector never
writes to Odoo, and every guarantee downstream — upsert on external id, fail
files, the `created + failed + unaccounted == total` reconciliation identity — is
inherited, not re-implemented.

Audit files are the highest-fidelity source, but they are not the only starting
point, and often not the most current one. Many migrations begin from the
company's **live source accounting system** — e-Boekhouden, Exact Online, and
others — where the data sits behind an API rather than in a mandated export.
We want to read from those systems **without** giving up the compiler model, the
canonical seam, or the trust properties a migration tool must have when it
touches someone else's books and credentials.

A design that reads an API and writes to Odoo directly would repeat the mistake
ADR 0002 already rejected: it would couple each source to the Odoo write path and
duplicate the import engine. It would also put us, the vendor, in the middle of
the customer's source-system credentials — a position we do not want to be in.

This ADR covers **how raw data is acquired** from a live source and handed to the
existing pipeline. It does not change the canonical model, the transform, or the
stage; those are the stable seam from ADR 0002 and are reused unchanged.

## Decision

**A source-system connector is still a compiler, not a loader.** It produces the
same canonical ledger as an audit-file reader, then reuses the same transform →
preflight → stage pipeline. The only new layer is **acquisition**: how the
canonical ledger is obtained before the pipeline runs.

```text
                       ┌─ route A: live read (customer-enabled connection) ─┐
source accounting ─────┤                                                     ├─▶ canonical ledger ─▶ transform ─▶ stage ─▶ fluvo --flow-file
 system (per vendor)   └─ route B: supplied export / audit file ─────────────┘        (ADR 0002's seam, reused unchanged)
```

### 1. Two routes per source, one intermediate format

Every source offers up to two acquisition routes, both landing on the **same
canonical ledger** so everything after the seam is identical:

- **Route A — a connection the customer turns on.** The customer authorises a
  **read-only** connection in their own source system (their API token or OAuth
  grant, held in their environment) and the connector reads through the source's
  **official API**.
- **Route B — a supplied export or audit file.** The customer exports from the
  source system, or hands over an audit file, and the connector compiles that
  file. For audit files this is exactly ADR 0002; for a vendor's own export
  format it is a new reader onto the canonical columns.

A migration can use either route, or start with B and move to A — the downstream
stage is the same, so the choice is operational, not architectural.

### 2. Read-only, always

A source connector **never writes to the source system**. It reads the chart of
accounts, parties, journals, transactions and open items, and nothing else. This
mirrors ADR 0002's `--match-accounts`, where the only live connection `stage`
makes is a read.

### 3. The customer can run the extraction without us seeing credentials

The extraction tool runs **in the customer's environment** and emits the
intermediate format locally. Source credentials never reach us. This is both a
trust property and a legal one: the vendor is not a processor of the source
system's login secrets, and the customer stays in control of their own access.
It also aligns with Fluvo's standing rule that user and project data are never
sent to an outside service without explicit consent. A hosted extraction that we
run on the customer's behalf is possible later, but only as an explicit,
opt-in arrangement — never the default, and out of scope for this ADR.

### 4. No browser automation

Acquisition uses **official APIs or official exports only**. The connector never
drives a headless browser, scrapes a logged-in web UI, or automates a login
form. A source that offers no API and no export is reached through route B (the
customer produces the export by hand), not by automating its front end. This
keeps us on supported, contractually clean integration surfaces and off brittle,
terms-of-service-violating scraping.

### 5. Rate limiting and resumable extraction

A live read is **throttled to the source's published limits** and is
**resumable**: the extraction checkpoints its progress (per entity, per period)
so a long run survives an interruption, a rate-limit pause, or a token refresh,
and can continue rather than restart. Extraction granularity follows the
source's own natural paging (per entity, then per period).

### 6. A log of what was read

Every extraction emits a **log of exactly what it read** — the endpoints or
entities, the date ranges, the record counts and the timestamps — and that log
travels with the intermediate format. This is the acquisition-side counterpart
of the run summary's provenance: it lets a migration show not only *which code
tables fed it* but *which slice of the source it was built from*, so an
extraction is reproducible and auditable.

### 7. Packaging mirrors ADR 0002

Source connectors ship behind an **entry-point group** (parallel to
`fluvo.auditfile_formats`), so a proprietary or country-specific connector can
ship **out of tree** without a change to the core, exactly as readers already do.
Connectors are the primary place we want community contributions.

### 8. Reference implementation and design touchstone

- **e-Boekhouden is the first reference implementation.** It is the concrete
  target that proves the acquisition layer end to end on a real Dutch SME source.
- **Exact Online is the design touchstone.** Its API shape (OAuth, division
  scoping, bulk vs. REST endpoints, stricter rate limits) is deliberately
  different from e-Boekhouden's, so designing the abstraction against both at
  once keeps it honest and prevents a one-source-shaped interface.
- **The Visma API is out of scope** for this ADR.

### 9. Design givens carried in from recent work

- **RGS is the stable mapping key.** Where a source carries Dutch RGS reference
  codes, account typing keys off RGS through the reusable **mapping sets** with
  **longest-prefix** matching (the `rgs_account_type` set and the `substitute`
  `set:` mechanism), the same key the audit-file route already writes. A source
  connector maps onto RGS where it can rather than inventing a per-source typing
  heuristic.
- **Traceability lands in the run summary.** The extraction log (§6) and the
  mapping-set provenance already recorded in `--summary-json` together make a run
  self-describing: which source slice, which code tables, which versions.
- **The booking-throughput limit is a design given.** Heavy `account.move` loads
  are server-bound and a parallel move load contends on database locks; the
  loader, not the connector, is the bottleneck. Acquisition should therefore not
  over-optimise for a volume the load cannot absorb — the connector's job is a
  complete, correct, resumable read, not the fastest possible one.

### 10. Open-core / premium line (unchanged from ADR 0002)

The connectors and preflight are **open core** — getting data in and validating
it is the core promise. The line to a paid **assurance profile** is the
per-source, sign-off-grade reconciliation report: tying the extracted data out to
the source's own totals and proving the migrated trial balance. The connector
gets the data in and flags what needs a human; the assurance profile proves, to
an auditor's standard, that it landed right.

## Consequences

- A new live source is an **acquisition module plus a mapping onto the canonical
  columns**; the transform, preflight, stage and the entire Odoo write path are
  reused, as with audit-file readers. Out-of-tree connectors are supported.
- The reconciliation identity, idempotency and fail-file semantics are inherited
  from the flow runner — there is one write path to reason about.
- Every migration remains **inspectable and deterministic at the stage seam**: the
  staged CSVs can be reviewed and edited before anything reaches Odoo, regardless
  of whether the data came from an audit file or a live read.
- The vendor never holds the customer's source credentials, and never automates a
  browser — two properties that are easy to keep now and expensive to retrofit.
- Live APIs expose what they expose. A source that omits an entity (e.g. a
  fixed-asset register, or original tax detail on historical lines) is reported,
  not faked — the same honesty constraint as ADR 0002.
- An extraction can be slow by design (rate limits, resume). That is accepted: a
  correct, resumable, auditable read beats a fast one, and the load is the real
  throughput ceiling anyway.

## Open choices (for bosd), with a recommendation each

1. **Hand-off format for route A/B when the customer runs the extraction.**
   The customer-run tool could emit the **canonical ledger** (a documented,
   format-neutral columnar dump) or the finished **stage directory**.
   *Recommendation: emit the canonical ledger.* It is the checked seam from
   ADR 0002, keeps our transform/dedup/typing authoritative on our side, is
   smaller and cleaner than a raw API dump, and still lets us offer
   `--emit stage` for a customer who wants a ready-to-load directory.

2. **Where route A runs and how credentials are held.**
   Customer-run CLI in their environment, or a hosted connector we operate.
   *Recommendation: customer-run only, for now.* It is the only option that keeps
   §3 true (we never see credentials). A hosted option is a later, explicit,
   consent-gated convenience, not the default.

3. **First-connector scope.**
   Mirror the audit-file entities (accounts, parties, journals, moves, open
   items) in both `full_history` and `cutover`, or start narrower.
   *Recommendation: mirror the audit-file entities and both modes*, so the entire
   downstream (transform, preflight, stage, reconcile) is reused with no new
   shapes to validate.

4. **How much of the acquisition layer is open core.**
   *Recommendation: the connectors are open (consistent with ADR 0002 and the
   monetisation line); the per-source assurance/reconciliation profile is the paid
   edge.* Keep the credential-handling and extraction-log code open so customers
   can audit exactly what the tool reads.

5. **e-Boekhouden auth surface.**
   Its API has more than one access path (legacy SOAP vs. the newer REST, with
   different tokens and limits). *Recommendation: target the newer REST surface
   for the reference implementation* and record the dated caveat in the PR, since
   API surfaces shift; fall back to the legacy path only if a needed entity is
   missing from REST.

6. **Visma.** Confirmed out of scope here. *Recommendation: revisit only after
   e-Boekhouden and the Exact Online design pass are both proven*, so the
   abstraction is settled before a third, differently-shaped API is added.
