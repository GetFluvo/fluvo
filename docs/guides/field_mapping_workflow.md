# Guide: Creating a Migration Mapping with a Field Diff

One of the most time-consuming tasks in an Odoo-to-Odoo migration is identifying which fields have been added, removed, or renamed between your source and destination databases.

This guide provides a powerful, systematic workflow to quickly generate a complete list of all field differences, allowing you to build an accurate transformation mapping with confidence.

---

## The Goal

The objective is to produce two CSV files: one listing all the fields for a specific model from your **source** database, and another listing all the fields for the same model from your **destination** database. By comparing these two files, you can instantly see every change.

## The Workflow

The entire process is done using the `fluvo export` command, which we will use to query Odoo's internal data dictionary.

```{mermaid}
---
config:
  theme: redux
---
flowchart TD
 subgraph subGraph0["Source Database"]
        A[("Source Odoo DB")]
  end
 subgraph subGraph1["Destination Database"]
        B[("Destination Odoo DB")]
  end
 subgraph Analysis["Analysis"]
        G["Diff Tool<br>(e.g., VS Code)"]
        E["source_fields.csv"]
        F["destination_fields.csv"]
  end
 subgraph subGraph3["Developer's Local Machine"]
    direction LR
        C{"fluvo export<br>--model ir.model.fields"}
        D{"fluvo export<br>--model ir.model.fields"}
        Analysis
        H["Developer / LLM<br>(fa:fa-user-edit)"]
        I["transform.py<br>(mapping dictionary)"]
  end
    C --> A & E
    D --> B & F
    E --> G
    F --> G
    G -- List of<br>Renamed/Removed<br>Fields --> H
    H -- Writes the mapping logic --> I
    style A fill:#AA00FF
    style B fill:#C8E6C9,stroke:#388E3C
    style G fill:#FFE0B2
    style E fill:#FFF9C4
    style F fill:#FFF9C4
    style C fill:#BBDEFB
    style D fill:#BBDEFB
    style I fill:#E1F5FE
    style subGraph3 fill:transparent
    L_C_E_0@{ animation: slow }
    L_D_F_0@{ animation: slow }
```

### Step 1: Export Field Definitions from the Source Database

First, run the `export` command pointed at your **source** database configuration. This command targets the `ir.model.fields` model, which is Odoo's internal dictionary of all model fields.

* `--model ir.model.fields`: We are querying the model that holds field definitions.
* `--domain "[('model', '=', 'res.partner')]"`: This is the crucial filter. It tells Odoo to only return records where the `model` field is `res.partner`.
* `--fields "name,field_description,ttype"`: We export the technical name, the user-friendly label, and the field type, which is excellent information for comparison.

```bash
fluvo export \
  --config conf/source_db.conf \
  --model ir.model.fields \
  --domain "[('model', '=', 'res.partner')]" \
  --fields "name,field_description,ttype" \
  --output source_res_partner_fields.csv
```

### Step 2: Export Field Definitions from the Destination Database

Next, run the exact same command, but change the configuration to point to your **destination** database.

```bash
fluvo export \
  --config conf/destination_db.conf \
  --model ir.model.fields \
  --domain "[('model', '=', 'res.partner')]" \
  --fields "name,field_description,ttype" \
  --output destination_res_partner_fields.csv
```

### Step 3: Compare the Files with a Diff Tool

You will now have two CSV files:
* `source_res_partner_fields.csv`
* `destination_res_partner_fields.csv`

Open these two files in a visual "diff tool." Most modern code editors have a built-in file comparison feature (e.g., VS Code). You can also use dedicated tools like `Meld`, `Beyond Compare`, or `vimdiff`.

The diff tool will give you a clear, side-by-side view of every change.

---

## From Diff to Mapping: A Practical Example

With the comparison open, building your mapping becomes a simple task of "filling in the blanks."

Let's imagine your diff tool shows the following differences:

| Source Field (`source_res_partner_fields.csv`) | Destination Field (`destination_res_partner_fields.csv`) | Analysis |
| :--- | :--- | :--- |
| `name` | `name` | No change. A direct 1-to-1 mapping. |
| `street2` | (missing) | This field was removed in the new version. |
| (missing) | `street_two` | A new field was added. It looks like `street2` was renamed. |
| `ref` | `partner_ref` | The `ref` field was renamed to `partner_ref`. |
| `customer` | (missing) | This old boolean field was replaced. |
| (missing) | `customer_rank` | A new integer field `customer_rank` was added to replace `customer`. |
| `some_legacy_field` | (missing) | This custom field from the old system is no longer needed. |

### Building the Python Mapping

Based on this analysis, you can now construct your mapping dictionary in your `transform.py` script.

```python
from fluvo.lib import mapper

partner_migration_mapping = {
    # Direct 1-to-1 mapping for unchanged fields
    'id': mapper.m2o_map('mig_partner_', 'name'),
    'name': mapper.val('name'),
    'city': mapper.val('city'), # Assuming city was unchanged

    # Handle renamed fields: map the old name to the new name
    'street_two': mapper.val('street2'),
    'partner_ref': mapper.val('ref'),

    # Handle changed logic: convert the old boolean to the new rank
    # If the old 'customer' field was '1' (True), set rank to 1, else 0.
    'customer_rank': mapper.val('customer', postprocess=lambda x: 1 if x == '1' else 0),

    # Fields to ignore: simply omit 'some_legacy_field' from the mapping.
    # It will not be included in the output file.
}
```

### Tools to Accelerate the Process

* **Diff Tools:** As mentioned, a visual diff tool is your most valuable asset in this process. It makes spotting changes effortless.

* **AI Assistants (like Gemini, ChatGPT, etc.):** You can significantly speed up the creation of the final mapping dictionary by using an AI assistant.
    1.  Copy the full content of `source_res_partner_fields.csv`.
    2.  Copy the full content of `destination_res_partner_fields.csv`.
    3.  Use a prompt like the following:

    > "I am migrating data between two Odoo databases. Below are two CSV files listing the field definitions for the `res.partner` model from the source and destination databases.
    >
    > Compare these two files and generate a Python dictionary for the `fluvo` library that maps the source fields to the destination fields.
    >
    > -   For fields that have the same name, create a direct `mapper.val()` mapping.
    > -   For fields that appear to have been renamed (e.g., based on the description), map the old name to the new one.
    > -   For fields that only exist in the source, add a Python comment indicating they have been removed.
    >
    > **Source Fields:**
    > ```text
    > [Paste content of source_res_partner_fields.csv here]
    > ```
    >
    > **Destination Fields:**
    > ```text
    > [Paste content of destination_res_partner_fields.csv here]
    > ```"

The AI can generate a nearly complete mapping dictionary for you in seconds, which you can then review and refine. This combination of automated export and AI-assisted mapping can reduce the time it takes to create a migration plan from hours to minutes.

---

## Scaffolding a mapping with `fluvo mapgen`

`fluvo mapgen` drafts a `mapping:` skeleton directly from a source file's columns and the target model's field schema, so you start from a reviewed draft instead of a blank file. It proposes a rule per column from the names alone — deterministic, no guessing at values:

```bash
fluvo mapgen --connection-file conf/dest.conf --model res.partner \
  --file data/partners.csv -o mapping/partners.yml
```

For each source column it decides:

- a **scalar** field (text, number, date, selection, …) with a matching name or label becomes a `copy`;
- a **relational** field (`many2one`/`many2many`/`one2many`) becomes an `xmlid` suggestion — you set the prefix of the related external ids;
- a column with no matching field is listed under `ignore` with a note;
- the row's own external id comes from `--id-from`, or an id-like column name when omitted.

The draft is a starting point, not a finished mapping: review every line, complete each relation's prefix, and add rules for the required fields it lists as having no source column. The output is valid mapping v1, so a flow `mapping:` step can read it as-is. Without `-o` the mapping goes to stdout (and the summary to stderr), so you can redirect it into a file or a pipeline.

---

## Validating a mapping with `fluvo mapcheck`

Before an import runs, `fluvo mapcheck` validates a mapping against both its source file and the target model — the problems that would otherwise surface only mid-load:

```bash
fluvo mapcheck --connection-file conf/dest.conf \
  --mapping mapping/partners.yml --file data/partners.csv
```

It checks three seams:

- **Structure** — the mapping is well-formed (the same check the flow `mapping:` block runs).
- **Source fit** — every column the mapping references exists in the file, no column is left neither mapped nor ignored, the id key is never empty, and an `error` substitution covers every value present.
- **Target fit** — every field the mapping writes exists on the model and is writable (not computed/read-only), and every required field is either mapped or filled by a server default.

An **error** (a missing column, an unknown field, a computed field with no inverse, or an `xmlid` rule whose column is not named `<field>/id`) exits non-zero; a **warning** (a required field with no rule and no default, or a stored read-only field) is printed but does not fail the check unless you pass `--strict`, which treats warnings as errors — useful as a CI or flow gate. Pass `--offline` to check structure and source fit only, without a connection, in a CI run where no Odoo is reachable. The model is read from the mapping's own `model:` key, so you only point `mapcheck` at the mapping and the source.

## Reusing a substitution table with a mapping set

A `substitute` rule normally carries its table inline under `map`. When the same table recurs across clients — a code list keyed on a stable identifier, not on client-specific account numbers — put it in a **mapping set** instead and reference it under `set`:

```yaml
columns:
  account_type:
    substitute:
      from: rgs_code
      set:
        - builtin: rgs_account_type        # a table that ships with fluvo
        - file: rgs_overrides.csv          # layered on top, optional
      key: rgs_code                        # the set's key column
      value: account_type                  # the set's value column
      match: longest_prefix                # optional; default is exact
      on_missing: keep
```

`match: longest_prefix` (default `exact`) suits a hierarchical code: the longest key that is a prefix of the source value wins, so a deep RGS leaf such as `BVorDebHad` is classified by its group `BVorDeb`. When sets are layered, a more specific (longer) code in a later source beats a group in an earlier one.

- A set file is a CSV with a header row, read entirely as text (leading zeros survive). `key` and `value` name the two columns used; any further columns are annotation and ignored. A key that appears twice in one file is an error. The delimiter is detected from the header (`;` — the Dutch-Excel default — or `,`); a leading byte-order mark is ignored, and a source may force the delimiter with `sep: ";"`. Header names and keys are trimmed of surrounding whitespace; values are kept verbatim.
- `builtin: <name>` is a set bundled with fluvo (so the mapping does not depend on a path in your checkout); `file: <path>` is your own file, resolved relative to the mapping file (or the flow file for an inline mapping). List several sources to layer them: a later source overrides a key from an earlier one, so a sidecar file can extend or correct a built-in set.
- `mapcheck` validates the set too — that it exists, parses, and (with `on_missing: error`) covers every value in the source — and `--offline` does so without a connection.

The first bundled set is `rgs_account_type` (Dutch RGS reference code → Odoo `account_type`), the same key the audit-file route writes into `account_map.csv`. See `src/fluvo/data/mapping_sets/README.md` for its provenance.

Every set the selected steps declare is recorded in the run's `--summary-json` under `mapping_sets` — each with its `label` (`builtin:<name>`, or the sidecar path *as written*, so a relative set does not leak an absolute client directory), `kind`, `sha256` (of the set's text, with any byte-order mark stripped, so the same content always hashes the same), `rows`, and the `key`/`value` columns and `match` mode that turn the file into a lookup. These are the sets *declared* by the selected steps (a step an abort kept from running still contributes its declared sets). The same file read with different columns or match mode is listed separately, since it is a different effective table. This pins down exactly which code tables a migration drew on, so a later run can be shown to have drawn on the same — or a deliberately changed — table.
