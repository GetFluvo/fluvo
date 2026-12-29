# Comparing Odoo against a spreadsheet

`fluvo compare` answers a question that comes up on nearly every project:

> *Does what's in Odoo match this file?*

— and, with `--against-connection`, the same question about
[two live Odoo instances](#comparing-two-odoo-instances).

It is **read-only**. It never writes to Odoo. It can hand you a file that
`fluvo import` would load, but loading it stays a separate, deliberate step.

```bash
fluvo compare \
  --connection-file conf/connection.conf \
  --model res.partner \
  --file klanten.xlsx \
  --key vat \
  --fields name,street,city,country_id
```

## Why not a generic diff tool

Because a generic diff does not know Odoo. `country_id` *displays*
`Netherlands` and *stores* `166`. `active` is `True` in Odoo and `WAAR` in a
Dutch workbook. And the spreadsheet has usually damaged the data on its way out:
the account code `007` became `7`, the quantity `1` became `1.0`, the date became
the number `45000`.

Compared naively, every one of those is a difference, and a report that flags
everything tells you nothing. The diff is the easy part — **the normalisation is
the product.** `fluvo compare` reduces both sides to a canonical form first:

| Trap | The file | Odoo | Treated as |
|---|---|---|---|
| Numbers | `1.0`, `2,50`, `1.234.567,89` | `1`, `2.5`, `1234567.89` | equal |
| Leading zeros | `7` | `007` | equal |
| Booleans | `WAAR`, `Ja`, `1`, `X` | `True` | equal |
| Dates | `05-01-2024`, `45000` | `2024-01-05` | equal |
| many2one | `Netherlands` | `(166, 'Netherlands')` | equal |
| Selection | `Confirmed` | `sale` | equal |

## Two things it will not guess

**The locale.** Whether the comma is a decimal point or a thousands separator
changes what `1,100` means by a factor of a thousand, and the mistake is silent.
So you state it:

```bash
--locale dutch   # 1.234,56  (the default)
--locale anglo   # 1,234.56
```

The separator is only stripped where the number is genuinely grouped, so the
`1.0` a spreadsheet writes for the integer `1` is still read as one, not ten.

**The date order.** `05-01-2024` is the 5th of January or the 1st of May:

```bash
--date-order dmy   # the default
--date-order mdy
--date-order iso   # accept ISO dates only
```

The Odoo side is always read as Odoo writes it — dot decimals, ISO dates —
whatever you pass here.

## The key

`--key` is the business key both sides share: a VAT number, an SKU, an email, or
several columns together.

```bash
--key default_code
--key code,company_id      # composite
```

A key that Excel de-zeroed (`007` → `7`) still matches: the key goes through the
same repair as the values. A composite key matches only when **every** part is
filled on both sides; a row with a partial key is reported as unkeyed rather than
matched against the wrong record.

## Reading the result

Every row of both sides lands in exactly one bucket, so nothing disappears:

| Bucket | Meaning |
|---|---|
| Matched / identical | Found on both sides, same values |
| Differing | Found on both sides, at least one field differs |
| Only in file | No record in Odoo with that key |
| Only in Odoo | No row in the file with that key |
| Duplicate keys | The key is not unique on that side, so no comparison is possible |
| Unkeyed | The key is empty or partial |

The *differences* are reported one cell at a time — key, field, the file's value
and Odoo's value — so you can sort and filter them. The JSON output also carries
the two **normalised** values that were actually compared, which is what to look
at when you disagree with a verdict.

`Equal after numeric coercion` counts the cells that matched only because both
sides parsed as the same number — the `007`/`7` case. It is never hidden. If
leading zeros are meaningful to you and you want them reported, turn the
behaviour off:

```bash
--no-numeric-coercion
```

`Equal on leaf name` counts relation cells that matched only because one
hierarchical display name is a rooted suffix of the other — `Sales` against
`Management / Sales`, or `Management / Sales` against
`EMEA / Management / Sales`. A category or account that one side records with a
shorter or differently-rooted path is the same record, so this is reported
separately rather than as a difference. Two full paths that only share their
last segment (`INV/2024/00001` against `BILL/2024/00001`) stay a difference, and
so does a genuine change in the leaf itself (`Sales` against `Purchase`). For a
strict, full-label comparison, turn it off:

```bash
--no-leaf-name-match
```

## Mapping differently-named columns

When the sheet's headers are not Odoo field names:

```bash
--map "BTW nummer=vat" --map "Klantnaam=name"
```

With `--fields` omitted, every column of the file that the model declares as a
field is compared.

## Comparing two Odoo instances

A migration asks the same question with two live systems instead of a file: *did
everything arrive, and did it arrive unchanged?* You can always answer it with
`fluvo export` followed by `fluvo compare --file`, and `--against-connection`
removes the intermediate file:

```bash
fluvo compare \
  --connection-file conf/new.conf \
  --against-connection conf/old.conf \
  --model res.partner \
  --key ref \
  --fields name,street,city,vat,country_id
```

Both sides are read over RPC. The source instance is the one named by
`--against-connection`, so *only in source Odoo* means **not migrated**, and
*only in target Odoo* means **created in the new system**.

Three differences from the file case:

**`--fields` is required.** There are no file columns to infer from, and comparing
every field of a model reports churn — `write_date`, computed values, sequence
numbers — instead of drift.

**The locale options do not apply,** and passing them is an error rather than a
no-op. Odoo writes dot decimals and ISO dates whatever the user's language, so
both sides are read that way.

**Each side can have its own filter.** `--against-domain` and `--against-context`
default to `--domain` and `--context`, which is usually what you want; pass
`--against-domain "[]"` to leave the source unfiltered.

An older source often needs a different transport, which `--against-protocol`
covers:

```bash
fluvo compare ... --protocol jsonrpc --against-protocol xmlrpc
```

A field the source instance does not have is reported as a setup error rather
than compared against nothing — the two schemas differing is exactly what you are
trying to find out about. A field whose *type* differs between the instances is
compared as the target's type, with a warning.

A relation is compared by naming the field itself or its external id
(`country_id/id`). The bare field reads differently by kind: a many2one shows its
display label (`country_id`), a many2many shows its members' database ids — so
for a many2many, compare `tag_ids/id` to match on identity across instances. A
display sub-field such as `country_id/name`, and a nested path such as
`parent_id/country_id/id`, are refused: they can be read only through the
write-prone export path (a nested path would otherwise be read silently as the
wrong, one-step column), and `field/id` already gives a stable identity.

**Relation fields are decided on the external id.** When both instances are Odoo,
a relation field (`country_id`, `categ_id`, …) is read with its external id
alongside its label, and equality is decided on the id wherever both sides have
one. So the same record under a differently-named parent (`Management / Sales`
against `Operations / Sales`), or after a rename, is counted equal — reported as
`Equal on external id`, not as a difference — while two *different* records that
share a display name are a difference even though the labels match. Where either
side's record has no external id, the comparison falls back to the display label
(and the leaf-name match above), and only there do identical labels stay equal.
When two records share a display name but differ on their external id, the report
shows the id that differs (`Sales [mig.c_a] → Sales [mig.c_b]`) rather than a
baffling `Sales → Sales`, and the fix file (below) writes that id to repoint the
relation.

A many2many is matched on the *set* of its members' external ids, so a different
ordering or different raw database ids do not read as a difference, and a
synthetic `__export__` id (left by a past export) counts as no id. Because its
raw database ids do not cross instances, a many2many is decided on identity only
when **every** member on both sides carries an external id; where one does not,
the cell is reported as a difference rather than guessed from database ids (two
empty sets are still equal).

This can be a *false* difference: two sides may hold the very same tags and still
be flagged because a member has no external id to prove it (a record created in
the UI never got one). The safe direction is to never call unlike things equal,
so the difference is surfaced for you to judge. To resolve it, give the members
stable identities — assign external ids to the tags on both instances (or import
them from the source) — and compare `tag_ids/id`, which then matches on identity.
For a strict, label-only comparison:

```bash
--no-relation-id-match
```

## Archived records

By default a compare reads only **active** records on both sides. On a
re-implementation or clean-up, archived records are usually old test data and
pollution, so they would only add noise to the diff. To compare them too — for a
true replica check, where the new instance should hold the archived records as
well — pass `--include-archived`:

```bash
fluvo compare ... --include-archived
```

It sets `active_test: False` in the context on both sides. An `active_test` you
set yourself in `--context` or `--against-context` is left untouched.

`fluvo export` has the same `--include-archived` flag with the same default
(active-only). `compare --catalogue` is the one exception: it always reads
archived records, because configuration models legitimately keep archived rows
(a disabled journal, an archived tax) that a settings compare must still see.

## Then fixing

```bash
fluvo compare ... --write-fixes diff.csv
```

writes a loadable CSV that makes Odoo match the source. It has one row per
record to change:

- **`update`**: a record that differs. It is addressed by its external id and
  carries the source's values for *every* compared field, not only the ones
  that differ. An empty cell in an import clears the field, so none are left
  empty.
- **`create`**: a record that exists only in the source, such as a new
  company's journals when the source is another Odoo. It gets a deterministic
  external id (`__import__.fluvo_<model>_<key>_<hash>`), so loading the file
  twice updates the record instead of duplicating it. Pass `--no-creates` to
  leave these rows out.

Values are written in the form Odoo's import accepts:

- `1`/`0` for a boolean
- an ISO date
- the key of a selection field
- the label of a related record (a many2one is matched by name, not by
  database id)
- the external id (`country_id/id`) of a related record when the comparison
  decided it on that id — so a difference that is only on the id (same label,
  different record) is actually repointed, which writing the label back would
  not do. This is used only when every row in the fix has a real external id for
  the field — and, for a many2many, only when every *member* carries one, since
  writing fewer ids than the cell has members would drop the rest. Otherwise a
  many2one keeps its label; a many2many is left out of the fix altogether and
  its differences stay open for review (its value column holds raw database ids
  that mean nothing in the target). Give the records external ids to close them.

A database id from the source is never written, because it means nothing in
the target.

A target record created in the UI has no external id. When an update row needs
one, every update row also gets the target's database id in a `.id` column. If
the record has an external id as well, Odoo uses the external id. New records
have no database id, and Odoo 16 and 17 reject a file with an empty `.id`
cell, so in that case the `create` rows go to a separate file next to the fix
file, `diff_creates.csv`. Load it after `diff.csv`.

Two review columns come first. `_ACTION` says `update` or `create`. `_APPLY`
defaults to `1`; set it to `0` to skip that row. `fluvo import` drops both
columns and leaves out the rows you switched off.

**Review the file before loading it.** The spreadsheet is usually the side that
is wrong. Then run:

```bash
fluvo import --connection-file conf/connection.conf --model res.partner --file diff.csv
```

## Comparing configuration between two databases

To copy settings from one database to another without restoring one over the
other, compare a whole catalogue of configuration models in one run. Typical
cases are production and a test database that keeps its own users and data, or
production that gained a company the test database lacks.

```bash
fluvo compare --connection test --against-connection prod \
    --catalogue config --output-dir cfg-diff
```

`--connection` is the database to change, and `--against-connection` is the
reference. Both accept a registry name or a connection file. The `config`
catalogue covers these models, in load order (dependencies first):

1. `res.company`
2. `ir.config_parameter` (except the `database.*` parameters, which identify a
   database)
3. `res.groups`, `ir.model.access`, `ir.rule`
4. `mail.template`, `sale.order.template`
5. `stock.warehouse`, `stock.route`, `stock.rule`
6. `account.journal`, `account.tax`, `account.fiscal.position`

Each model has a natural key, such as `code` plus `company_id` for a journal,
and a set of fields to compare. A run keeps only the fields that both databases
have, so one catalogue works across Odoo 16–20. Fields it had to drop are listed
in the report. A model that is not installed on one side is reported as
`skipped`, never silently ignored. Both sides are read with every company the
user can access and with archived records, so a new company's records are not
invisible.

The run writes to `--output-dir`:

- `report.csv`: one row per model, with its status, key, counts and fix file.
- `differences.csv`: every differing value, for all models.
- `NN_<model>_fixes.csv`: one fix file per model that has something to change,
  numbered in load order (see [Then fixing](#then-fixing)).
- `NN_<model>_fixes_creates.csv`: the new records for that model, written to
  their own file when some existing records have no external id (records
  created in the UI). Those records are addressed by their database id in a
  `.id` column, and Odoo 16 and 17 cannot load new records from a file that
  has that column. Import this file right after the model's fix file.

Nothing is written to either database. Review each fix file, set `_APPLY` to
`0` on the rows you do not want, then import the files in their numbered order:

```bash
fluvo import --connection test --model res.company --file cfg-diff/01_res_company_fixes.csv
fluvo import --connection test --model ir.config_parameter --file cfg-diff/02_ir_config_parameter_fixes.csv
```

When the same company has a different name on each side, for example
`Prod Co` in production and `Test Co` in test, its records would all look
missing, because records are matched by their company's name. Map the names:

```bash
fluvo compare --connection test --against-connection prod \
    --catalogue config --output-dir cfg-diff \
    --company-map "Prod Co=Test Co"
```

The map renames companies on the reference side before matching. It applies
to every field that points to a company and, for `res.company` itself, to the
company name. The fix files then use the target's names. Repeat
`--company-map` for each company. It also works for a single-model compare.

`--models res.company,ir.config_parameter` limits a run to some models.
`--fail-on-difference` makes it usable as a drift check.

## In a pipeline

```bash
fluvo compare ... --fail-on-difference --format json --output report.json
```

exits `1` when anything at all does not line up, which makes the comparison
usable as a gate in CI or a nightly reconciliation check.

## Reading spreadsheets

`.csv` works out of the box. Reading `.xlsx` / `.ods` needs an engine:

```bash
pip install 'fluvo[excel]'
```

Every column is read as text on purpose. Letting a reader infer types would
re-apply the very mangling the comparison exists to see through.

## Related

- {doc}`assessing_a_source` — what is in the source Odoo before you migrate it.
- `fluvo.lib.mangling` — detectors and fixers for Excel-mangled reference
  columns, for when you want the damage *reported* rather than normalised away.
