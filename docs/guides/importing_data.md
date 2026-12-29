# Guide: A Deep Dive into Importing

This guide expands on the import workflow, providing a detailed look at the `Processor` class and, most importantly, the requirements for your input data files.

## Command-Line Usage

The primary way to import data is through the `import` command. If your configuration file is in the default location and your CSV file is named after the Odoo model, the command is very simple:

```bash
fluvo import --file path/to/res_partner.csv
```

## Pre-flight Checks

To save time and prevent common errors, `fluvo` automatically runs a series of pre-flight checks before starting the import process. These checks validate your environment and data to catch systemic issues that would otherwise cause the entire import to fail record by record.

Currently, the following checks are performed by default:

* **Field Existence Check**: Verifies that every column in your CSV header corresponds to an actual field on the target Odoo model. This immediately catches typos or field name changes between Odoo versions.
* **Language Check**: For imports into `res.partner` or `res.users`, this check scans the `lang` column in your CSV. It then verifies that all required languages are installed and active on the target Odoo database.

### Managing Pre-flight Checks

* **Disabling Checks**: If you need to bypass these validations for any reason, you can use the `--no-preflight-checks` flag.

    ```bash
    fluvo import --file ... --no-preflight-checks
    ```

* **Headless Mode**: The language check may prompt you to install missing languages. To run the import in a non-interactive environment (like a CI/CD pipeline), use the `--headless` flag. This will automatically approve the installation of any missing languages.

    ```bash
    fluvo import --file ... --headless
    ```

### Key Options for `import`

* `--config`: **(Optional)** Path to your connection configuration file. **Defaults to `conf/connection.conf`**.
* `--file`: **(Required)** Path to the source CSV file you want to import.
* `--model`: **(Optional)** The target Odoo model (e.g., `res.partner`). If you omit this option, the tool will automatically infer the model name from your CSV filename. For example, a file named `res_partner.csv` will be imported into the `res.partner` model.
* `--worker`: Number of parallel threads to use for the import.
* `--fail`: Runs the import in "fail mode," retrying only the records from the corresponding `_fail.csv` file.
* `--skip`: The number of initial lines to skip in the source file before reading the header.
* `--sep`: The character separating columns. Defaults to a semicolon (`;`).

## Automatic Field Verification

To prevent common errors, `fluvo` automatically verifies that every column in your CSV header exists as a field on the target Odoo model. This is a core part of the pre-flight checks that run by default before any data is imported.

This powerful check allows you to "fail fast" with a clear error message, rather than waiting for a large import to fail midway through due to a single typo in a column name.

!!! note "Now Automatic"
    This behavior is now the default and runs automatically. The old `--verify-fields` flag has been removed and is no longer necessary.

## Understanding the fail file

When an import is only partially successful, the records that could not be
written are collected in a `<model>_fail.csv` file, alongside the reason each
one failed (`_ERROR_REASON`) and the bucket that owns the decision
(`_FLUVO_BUCKET`). The bucket sorts each failure by *who decides* what to do
about it, not by what is technically wrong:

* **`fluvo_fixable`** — the source value was damaged before Fluvo saw it
  (scientific notation, a lost leading zero); Fluvo can propose the correction.
* **`client_decision`** — nothing is technically wrong, but a person must choose
  (a posted entry that cannot be re-imported, a record missing a business
  prerequisite).
* **`blocked_missing_data`** — blocked on reference data that does not exist yet
  (an unresolved external id, a missing category or parent).
* **`unclassified`** — not yet recognised; the honest default. The taxonomy
  grows as real reasons are seen, never by guessing.

A `--fail` re-import ignores both meta columns, so you can feed the fail file
straight back in once you have addressed the failures.

### Making the fail file reviewable: `fluvo review`

A fail file with tens of thousands of rows is not something a person can read,
and mixing the buckets above makes it unusable as a client-facing artifact. The
`review` command turns a finished fail file into a `review/` directory that
splits each bucket into **two artifacts**:

* a **grouped summary** (`<bucket>.summary.csv`) — one row per distinct problem
  (failures that share a normalised reason), with a count and a representative
  reason, so a bucket of thousands of rows fits on one screen; and
* the **detail rows** (`<bucket>.detail.csv`) — every failed row of that bucket,
  with all the original columns, for the fix pass.

A `buckets.json` manifest names each bucket, its decision owner, and its row and
group counts.

```bash
fluvo review res_partner_fail.csv
# writes ./review/ next to the fail file; pass --out to choose another directory
```

The report is **read-only** — it only reads the fail file and writes nothing
back to Odoo — and **deterministic**: re-running the same migration reproduces
the same group ids, so the summaries diff cleanly across runs.

## The "Upsert" Strategy: How External IDs Work

A core feature of `fluvo` is its ability to safely handle both creating new records and updating existing ones in a single process. This is often called an "upsert" (update or insert) operation, and it is the default behavior of the tool.

This makes your data imports **idempotent**, meaning you can run the same import script multiple times without creating duplicate records.

### The Role of the External ID (`id` column)

This entire feature is powered by the mandatory `id` column in your CSV file. This column holds a unique **External ID** for every record.

When you run an import, Odoo's `load` method performs the following logic for each row:

1. **Check for External ID:** It looks at the value in the `id` column.

2. **If the ID Exists:** If a record with that same external ID is found in the database, Odoo **updates** that existing record with the new values from your file.

3. **If the ID Does Not Exist:** If no record with that external ID is found, Odoo **creates** a new record and assigns it that external ID.

This built-in upsert logic is essential for incremental data loads and for re-running scripts to correct or enrich data that has already been imported.

```{admonition} External IDs must be unique *after* sanitization
:class: warning

Fluvo sanitizes each `id` for Odoo by replacing spaces, commas, pipes and
newlines with `_`. Two **different** source IDs can therefore collapse to the
**same** external ID — e.g. `a b` and `a,b` both become `a_b`. Because Odoo
upserts on the external ID, such rows would be **silently merged into one
record** (the later row overwrites the earlier). A pre-flight check detects this
and **aborts before anything is written**, listing the offending IDs. Fix the
source IDs (don't mix separators like spaces and commas), or pass
`--allow-xmlid-collisions` to proceed anyway.

Rows with a **blank** `id` are fine — each is created as an independent record —
but they can't be linked to relational (Pass 2) data, so fluvo warns if a blank-id
row also carries many2many / one2many values.
```

### Adopting existing records by a natural key (`fluvo adopt`)

The upsert above decides *create* vs *update* on the external id alone. That is
wrong when the target **already holds the records under a different identity** —
an earlier load's id convention, records typed in by hand with no external id, or
records a module created under its own ids. The import then finds no match and
creates a **duplicate** set.

`fluvo adopt` closes that gap *before* the import. It matches each row to an
existing record by a declared natural key and records the match by adding the
file's external id to that record (in `ir.model.data`), leaving any id the record
already has untouched. A following `import` then updates it:

```bash
# Report the plan without writing anything.
fluvo adopt --connection-file conf/target.conf --model res.partner \
    --file partners.csv --adopt-by vat --dry-run

# Add the file's external ids to the matched records.
fluvo adopt --connection-file conf/target.conf --model res.partner \
    --file partners.csv --adopt-by vat

# Now the normal import updates them instead of duplicating.
fluvo import --connection-file conf/target.conf --file partners.csv --model res.partner
```

Fluvo never guesses. A key that matches more than one record, two rows that claim
the same record, or an id that already points at a different record are all sent
to an `<file>_adopt_fail.csv` next to the input, and nothing is written for them.
An `<file>_adopt_log.csv` lists every external id added, so deleting those
`ir.model.data` rows undoes the adoption.

#### Adopting by database id (`--by-id`)

When a scalar natural key cannot express the match — a relational key, or a
correspondence you have computed elsewhere (a `compare`, an `export`, a map of
your own) — state it directly instead. Give `fluvo adopt --by-id` a file with an
`id` column (the external id to add) and a `.id` column (the target database id):

```csv
id;.id
mig.partner_12;4087
mig.partner_13;4091
```

```bash
fluvo adopt --connection-file conf/target.conf --model res.partner \
    --file adopt_map.csv --by-id --dry-run
fluvo adopt --connection-file conf/target.conf --model res.partner \
    --file adopt_map.csv --by-id
```

The conflict checks, the installed-module refusal, the adoption log and the fail
file are the same as for `--adopt-by`. A `.id` that is empty, is not an integer,
or names no existing record is sent to the fail file with a reason. `--by-id` is
mutually exclusive with `--adopt-by`, and the key-only options
(`--adopt-empty-key`, `--include-archived`, `--company-id`) do not apply to it,
because it names the exact record.

Notes:

- **Scalar keys only** for `--adopt-by` in this release. A relational key column
  (`parent_id/id`) is rejected; resolve the relation to a scalar column with a
  transform first, or resolve it to a database id and use `--by-id`.
- For `res.partner`, only records **without a parent** are matched, because Odoo
  copies `vat`/`ref` from the commercial entity down to its contacts.
- On a multi-company database, pass `--company-id` (or `--all-companies`) for a
  company-specific model, so matching stays inside the right company.
- A row with an empty key value is created by default; `--adopt-empty-key fail`
  sends it to the fail file instead.
- **Archived records are excluded by default.** On a re-implementation or a
  clean-up they are usually old test rows, so matching them would adopt the
  wrong record. Pass `--include-archived` to match them too (for a faithful
  replica). Either way, any archived record that shares a key with a row is
  counted and reported, so a later unique-constraint collision or a silent
  duplicate is not the first sign of them.

See [ADR 0004](../adr/0004-adopt-existing-records-by-natural-key.md) for the full
design.

## Automatic Handling of Relational Data

The `import` command is now "smart." It automatically detects complex relationships in your data and uses the best strategy to import it.

When you import a file with self-referential fields (like `parent_id` on partners) or `many2many` fields, the importer will:
1.  **Automatically detect** these fields during a pre-flight check.
2.  **Automatically switch** to a robust, two-pass import strategy.
3.  **Automatically use** the `id` column as the unique identifier to map relationships.

This means for most standard cases, the import will work without any extra flags.

```bash
# If your file has an 'id' column, this is all you need.
fluvo import --file path/to/res_partner_with_parents.csv --model res.partner
```

```{admonition} many2many write mode: `--m2m-mode`
:class: note

By default (`--m2m-mode replace`) fluvo treats the file as the **single source of
truth** for a many2many field: each record's set becomes exactly the values in the
file (a `(6, 0, ids)` command), so links not in the file are removed. Pass
`--m2m-mode add` to instead **only add** the file's links (`(4, id)`), leaving any
pre-existing links intact — useful for enriching records incrementally or
re-importing a partial file without wiping existing relations. `add` is idempotent
(re-linking an existing relation is a no-op).
```

If your unique identifier column is named something else (e.g., external_id), you must specify it using the --unique-id-field option.

```bash
# Use this if your unique ID column is not named 'id'.
fluvo import \
    --file path/to/my_data.csv \
    --unique-id-field "external_id"
    --model res.partner
```

You can also manually force the two-pass strategy by providing the --deferred-fields option.

!!! note
The two-pass strategy is not compatible with `--fail` mode.


## Input File Requirements

For a successful import into Odoo, the clean CSV file you generate (the `filename_out` in your script) must follow some important rules.

* **Encoding**: The file must be in `UTF-8` encoding.
* **One Model per File**: Each CSV file should only contain data for a single Odoo model (e.g., all `res.partner` records).
* **Header Row**: The first line of the file must be the header row. All column names must be the technical field names from the Odoo model (e.g., `name`, `parent_id`, `list_price`).
* **External ID**: All rows must have an `id` column containing a unique External ID (also known as an XML ID). This is essential for the "upsert" logic described above.
* **Field Separator**: The character separating columns can be defined with the `--separator` command-line option. The default is a semicolon (`;`). **Crucially, if a field's value contains the separator character, the entire field value must be enclosed in double quotes (`"`).**
* **Skipping Lines**: If your source file contains introductory lines before the header, you can use the `--skip` option to ignore them during the import process.

### Parquet sources

`--file` also accepts a **`.parquet`** file, so a Polars-native transform tool (e.g. [Flowfile](https://github.com/edwardvaneechoud/Flowfile)) can hand off a typed intermediate to the load step. Fluvo reads it, coerces its typed values to import-ready strings (booleans → `1`/`0`, dates → ISO, nulls → empty — the same rules as the [DataFrame API](dataframe_api.md)), and runs the identical pipeline (pre-flight, two-pass relational load, `field@lang` / `field@company` passes). The column-naming rules above apply unchanged.

### Special Field Naming Conventions

To handle relational data and updates by database ID, the tool uses special column headers:

* **`/id` Suffix (for External IDs)**: When mapping to a `Many2one` or `Many2many` field, you must append `/id` to the field name (e.g., `partner_id/id`). This tells Odoo to look up the related record using the provided External ID.

* **`.id` Field Name (for Database IDs)**: To update a record using its existing database ID (an integer, not an external ID), use the special field name `.id` (or `<field>/.id` for a related record). When you use this, you should also provide an empty `id` column to tell Odoo you are updating, not creating a new record.

  ```{warning}
  A database ID is only meaningful on the database it came from. A `.id` value
  exported from another instance points at a *different* record here, so moving
  records between databases must use the external ID (`id` / `<field>/id`), not
  `.id`. Preflight warns when a file carries `.id` columns, and a `/.id` suffix
  is only accepted on a relational field.
  ```

* **`@<lang>` Suffix (for translations)**: To import a translation of a translatable field, append `@` and the language code (e.g. `name@nl_NL`, `description@fr_FR`). You can mix the untranslated column and any number of translated columns in the same file:

  ```csv
  id,name,name@nl_NL,name@fr_FR
  product_a,Chair,Stoel,Chaise
  product_b,Table,Tafel,
  ```

  How it works and what to expect:

  * The base column (`name`) is written during the normal create/update pass. Each `name@<lang>` column is then written in its own pass with the Odoo context set to that language, so the passes merge into the field's per-language storage instead of overwriting each other.
  * A pre-flight check validates every `@<lang>` column *before* any data is written: the base field must be translatable, and the language must be installed and active on the target database (install it first, e.g. via Odoo's *Settings → Translations*). An unknown language or a non-translatable field aborts the import rather than silently dropping the values.
  * Blank translation cells are skipped (the `name@fr_FR` for `product_b` above writes nothing), and only records that were actually imported are updated — a translation is never written to a record that failed its base import.
  * Any translation rows that fail are written to a per-language fail file (`<model>_<lang>_translations_fail.csv`) and reported in the summary, so partial translation failures are never hidden.

* **`@<company>` Suffix (for company-dependent fields)**: Some fields (e.g. a product's cost, `standard_price`) store a separate value per company. To set them per company in one file, append `@` and the company reference — a database id or an external id:

  ```csv
  id,name,standard_price@1,standard_price@base.company_de
  product_a,Widget,10.00,12.50
  product_b,Gadget,20.00,
  ```

  How it works and what to expect:

  * Each `field@company` column is written in its own pass with that company set in the Odoo context, so each company's value lands independently. The passes match on the external id and never create, so only already-imported records are touched.
  * A pre-flight check validates every `@<company>` column *before* any data is written: the base field must be company-dependent, and each referenced company must resolve to an existing `res.company` (by database id or external id). An unknown company or a non-company-dependent field aborts the import.
  * The `@<company>` columns only set the per-company **values**; the base record itself still lands under one company. On a multi-company database you must still choose that company (`--company-id`, `--all-companies`, or `--allow-default-company`) — see the company guard above.
  * Blank cells are skipped, and any rows that fail are written to a per-company fail file (`<model>_company_<id>_fail.csv`) and reported in the summary.

### Field Formatting Rules

Odoo's `load` method expects data for certain field types to be in a specific format.

* **Boolean**: Must be `1` for True and `0` for False. The `mapper.bool_val` can help with this.
* **Binary**: Must be a base64 encoded string. The `mapper.binary` and `mapper.binary_url_to_base64` functions handle this automatically.
* **Date & Datetime**: The format depends on the user's language settings in Odoo, but the standard, safe formats are `YYYY-MM-DD` for dates and `YYYY-MM-DD HH:MM:SS` for datetimes.
* **Float**: The decimal separator must be a dot (`.`). The `mapper.num` function handles converting comma separators automatically.
* **Selection**: Must contain the internal value for the selection, not the human-readable label (e.g., `'draft'` instead of `'Draft'`).
* **Many2one**: The column header must be suffixed with `/id`, and the value should be the external ID of the related record.
* **Many2many**: The column header must be suffixed with `/id`, and the value should be a comma-separated list of external IDs for the related records.

### Important: Do Not Import into Computed Fields

A common mistake is to try to import data directly into a field that is **computed** by Odoo (i.e., a field whose value is calculated automatically based on other fields). This will not work as expected.

**The Rule:** Always import the raw "ingredient" fields and let Odoo perform the calculation.

Even if an import into a computed field appears to succeed, the value will be overwritten the next time the record is saved or its source fields are changed. Most computed fields are also marked as `readonly`, which will cause the import to fail outright.

#### Example: `price_subtotal` on a Sales Order Line

The `price_subtotal` on a sales order line is calculated automatically from the quantity, unit price, and discount.

**Incorrect Mapping (This will fail or be overwritten):**
```python
order_line_mapping = {
    # ... other fields
    # Incorrectly trying to write directly to the computed field
    'price_subtotal': mapper.num('SubtotalFromSourceFile'),
}
```

**Correct Mapping (Import the source fields):**
```python
order_line_mapping = {
    # ... other fields
    # Import the raw ingredients and let Odoo do the calculation
    'product_uom_qty': mapper.num('Quantity'),
    'price_unit': mapper.num('UnitPrice'),
    'discount': mapper.num('DiscountPercent'),
}
```

By importing the source fields, you ensure that Odoo's business logic is triggered correctly and your data remains consistent.

---

(currencies-and-rates-come-first)=
## Currencies and rates come first

When you import dated records in a foreign currency — journal entries, sale
orders, purchase orders, invoices — activate the currency and load its exchange
rates **before** those records. Odoo fixes each record's currency conversion **at
creation time** from the rate of the record's own date, and it does not revisit
that decision when you load rates later.

Two things are fixed when the record is created:

- **The stored `currency_rate`.** A `sale.order` and a `purchase.order` each store
  a `currency_rate`, computed once at creation from the `res.currency.rate` rate
  of its `date_order`. An order dated after a rate change stores the newer rate,
  one dated before it stores the earlier one (verified on Odoo 16–20). The order's
  own amounts stay in the order currency — the rate is metadata for later
  conversion, not applied to the stored totals.
- **A company amount Odoo derives.** A journal-entry line that carries only a
  foreign `amount_currency` (no company amount) has its company balance derived at
  the move date's rate (`balance = amount_currency / rate`). A line that already
  carries its booked company amount is kept as booked — see the audit-file guide
  for that split.

Because these computes depend only on the record's currency, date and company —
never on the `res.currency.rate` table — loading a rate **after** a record exists
does **not** retro-correct it. An order imported before any rate for its currency
exists falls back to `currency_rate = 1.0`, and loading that date's rate afterwards
leaves the already-imported order at `1.0`; only a record imported after the rate
carries it (verified on Odoo 16–20). If you loaded rates too late, re-import the
affected records.

So the order of steps is: **activate the currency → load the rate series → import
the dated records.**

Load the rate table as its own step, with the same idempotent loader (keyed by a
deterministic external id so a re-run updates rather than duplicates):

```text
id,currency_id/id,name,rate
rates_EUR_2024-01-01,base.EUR,2024-01-01,1.0894
rates_EUR_2024-02-01,base.EUR,2024-02-01,1.0831
```

- Load the **`rate`** column (the "Technical Rate"). It is the one writable,
  version-stable rate field across Odoo 16–20; `company_rate` /
  `inverse_company_rate` are convenience fields computed from it (and Odoo 20
  discards them when `rate` is also given). Odoo 20 enforces `rate > 0`.
- Leave **`company_id` empty** for a rate that applies to every company; set it
  only when a company keeps its own rate series. Conversion reads global and
  company-specific rates together, preferring the company's own.
- The currency must be **active** (`res.currency.active = True`) before it can be
  used on a record.

---

## The `Processor` Class

The `Processor` is the central component of the transform phase. It handles reading the source file, applying the mapping, and generating the output files required for the load phase.

### Initialization

You initialize the processor by providing the path to your source data file and optional formatting parameters.

```python
from fluvo.lib.transform import Processor

processor = Processor(
    'origin/my_data.csv',      # Path to the source file
    separator=';',             # The character used to separate columns
)
```

The constructor takes the following arguments:

* **`filename` (str)**: The path to the CSV or XML file you want to transform.
* **`config_file` (str, optional)**: Path to the Odoo connection configuration file. This is used for operations that need to read metadata from the source database.
* **`separator` (str, optional)**: The column separator for CSV files. Defaults to `;`.
* **`preprocess` (function, optional)**: A function to modify the raw data _before_ mapping begins. See the [Data Transformations Guide](./data_transformations.md) for details.
* **`xml_root_tag` (str, optional)**: Required argument for processing XML files. See the [Advanced usage Guide](./advanced_usage.md) for details.


## The `process()` Method

This is the main method that executes the transformation. It takes your mapping dictionary and applies it to each row of the source file, writing the output to a new target file.

```python
processor.process(
    mapping=my_mapping_dict,
    filename_out='data/clean_data.csv',
    params=import_params_dict
)
```

The method takes these key arguments:

* **`mapping` (dict)**: **Required**. The mapping dictionary that defines the transformation rules for each column.
* **`filename_out` (str)**: **Required**. The path where the clean, transformed CSV file will be saved.
* **`params` (dict, optional)**: A crucial dictionary that holds the configuration for the `fluvo import` command. These parameters will be used when generating the `load.sh` script.

### Testing Your Mapping with a Dry Run

A crucial part of developing a transformation script is verifying that your mapping logic is correct without running a full import or writing files to disk. The `process` method includes a `dry_run=True` option for exactly this purpose.

When you use this option, the `Processor` will:
1.  Perform the complete data transformation in memory.
2.  **Not** write any CSV files or add any commands to the `write_to_file` queue.
3.  Print a beautifully formatted table to your console showing a sample of the first 10 rows of the transformed data.

This allows you to quickly inspect the output and debug your mappers.

**Example Usage:**
```python
# In your transform.py script

# ... (define your mapping and processor) ...

print("--- Running transformation in dry-run mode ---")
processor.process(
    mapping=my_mapping_dict,
    filename_out='data/clean_data.csv',
    params=import_params_dict,
    dry_run=True  # This is the key argument
)

# You can comment out the write_to_file call during a dry run
# processor.write_to_file("load_my_data.sh")
```

This will produce a table in your console, making it easy to see if your `concat`, `map_val`, or other mappers are producing the expected results.

### Configuring the Import Client with `params`

The `params` dictionary allows you to control the behavior of the import client without ever leaving your Python script. The keys in this dictionary map directly to the command-line options of the `fluvo import` command.

| `params` Key | `fluvo import` Option | Description                                                                                                       |
| ------------ | ------------------------------ | ----------------------------------------------------------------------------------------------------------------- |
| `config`     | `--config`                     | **For Migrations**. Path to the destination config file. Overrides the `config_file` from the Processor for the final import script. |
| `model`      | `--model`                      | **Optional**. The technical name of the Odoo model (e.g., `sale.order`). If you omit this, the tool infers it from the filename. |
| `context`    | `--context`                    | An Odoo context dictionary string. Essential for disabling mail threads, etc. (e.g., `"{'tracking_disable': True}"`) |
| `worker`     | `--worker`                     | The number of parallel processes to use for the import.                                                           |
| `size`       | `--size`                       | The number of records to process in a single Odoo transaction.                                                    |
| `ignore`     | `--ignore`                     | A comma-separated string of fields to completely exclude from the import process.                                 |
| `skip`       | `--skip`                       | The number of initial lines to skip in the source file before reading the header.                                 |                            |

## Generating the Script with `write_to_file()`

After calling `process()`, you can generate the final shell script that will be used in the load phase.

```python
processor.write_to_file("load_my_data.sh")
```

This method takes a single argument: the path where the `load.sh` script should be saved. It automatically uses the `filename_out` and `params` you provided to the `process()` method to construct the correct commands.

## Full Example for a Data Migration

Here is a complete `transform.py` script that ties everything together.

```{code-block} python
:caption: transform.py
from fluvo.lib.transform import Processor
from fluvo.lib import mapper
from files import * # Imports source_config_file and destination_config_file

# 1. Define the mapping rules
sales_order_mapping = {
    'id': mapper.m2o_map('import_so_', 'OrderRef'),
    'partner_id/id': mapper.m2o_map('main_customers_', 'CustomerCode'),
    'name': mapper.val('OrderRef'),
    # ... other fields
}

# 2. Define the parameters for the load script
#    Note that we specify the destination config file here.
import_params = {
    'model': 'sale.order',
    'config': destination_config_file, # <-- USES DESTINATION CONFIG
    'context': "{'tracking_disable': True, 'mail_notrack': True}",
    'worker': 4,
    'size': 500
}

# 3. Initialize the processor using the SOURCE config file
processor = Processor(
    filename=src_sales_orders.csv,
    config_file=source_config_file, # <-- USES SOURCE CONFIG
    separator=','
)

# 4. Run the transformation
processor.process(
    mapping=sales_order_mapping,
    filename_out='data/sale_order.csv',
    params=import_params
)

# 5. Generate the final script. This will now use the destination config.
processor.write_to_file("load_sales_orders.sh")

print("Transformation complete.")
