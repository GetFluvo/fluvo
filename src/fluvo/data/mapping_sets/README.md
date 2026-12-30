# Built-in mapping sets

Each `<name>.csv` is a reusable substitution table a mapping can reference with
`set: {builtin: <name>}`. Files have a header row and are read as text (leading
zeros survive). A mapping names the `key` and `value` columns it uses; any
further columns are annotation and ignored. The delimiter is detected from the
header (`;` or `,`); a byte-order mark is ignored. Header names and keys are
trimmed; values are kept verbatim.

## `rgs_account_type.csv`

Maps a Dutch **RGS** (Referentie Grootboekschema) reference code to an Odoo
`account.account` `account_type`.

- **Columns:** `rgs_code` (key), `account_type` (value), `description`
  (annotation only).
- **Intended matching:** `match: longest_prefix`. The RGS is hierarchical and an
  account's code is usually a deep leaf (e.g. `BVorDebHad`); the longest group
  code that is a prefix of it decides the type (`BVorDebHad` → `BVorDeb` →
  `asset_receivable`). Under plain `exact` matching only an account whose code is
  exactly one of these groups matches.
- **Scope (deliberately small, so every entry is unambiguous):** only groups
  where the whole group is one Odoo type — trade receivables/payables, bank and
  cash, net turnover, and the clearly-expense cost groups (cost of sales,
  personnel, depreciation, other operating costs). A client file layered after
  this set (a later source) extends or overrides it; a more specific (longer)
  code there wins over a group here.
- **Not included:** equity (`BEiv`) is left out because the current-year result
  belongs to Odoo `equity_unaffected`, which needs a verified longer exception;
  other-income, financial result and tax W-groups are left out as well. Accounts
  those cover fall back to the route's own heuristic instead of being mistyped.

### Provenance

- **RGS version:** 3.8 (2025).
- **Source of truth:** the official RGS publication (scheme owner: Logius),
  <https://www.referentiegrootboekschema.nl>, which publishes the machine-readable
  code list. The codes here are fluvo's own small curated code→type mapping, not
  a copy of the RGS taxonomy; only the referenced group codes appear, as public
  identifiers. Codes were cross-checked against a public RGS mirror
  (boekhoudplaza.nl) where the official download was not opened directly; confirm
  against the official list before bundling a larger RGS-derived table.
