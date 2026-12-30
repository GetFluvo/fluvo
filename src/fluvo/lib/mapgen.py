"""Generate a `mapping:` skeleton from source columns and a target model.

`fluvo mapgen` reads the column names of a source file and the field schema of
the target Odoo model, and writes a first-draft mapping (the same v1 format the
flow `mapping:` block and :mod:`fluvo.lib.mapping` already use). It proposes, per
source column, a deterministic rule from the column name alone — no heuristics
that guess values, and no AI:

- a column whose name (or normalised name, or the field's label) matches a
  **scalar** field becomes a ``copy``;
- a match on a **relational** field (many2one/one2many/many2many) becomes an
  ``xmlid`` suggestion the author completes (the right external-id prefix);
- a column with no match is listed under ``ignore`` with a note;
- the row's own external id (`id:` block) is taken from ``--id-from`` or a
  column whose name looks like an identifier.

The output is a draft to review, not a finished mapping: it names what matched
and what did not so the author sees the gaps (required fields with no source
column are listed as a comment). The generated text parses with
:func:`fluvo.lib.mapping.parse_mapping`, so ``fluvo mapcheck`` and a flow step
can consume it directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Odoo field types a plain ``copy`` can carry to the import unchanged.
_SCALAR_TYPES = frozenset(
    {
        "char",
        "text",
        "html",
        "integer",
        "float",
        "monetary",
        "boolean",
        "date",
        "datetime",
        "selection",
    }
)
#: Relational field types that need an external-id reference, not a raw value.
_RELATIONAL_TYPES = frozenset({"many2one", "one2many", "many2many"})
#: Normalised source-column names that make a good row external id.
_ID_LIKE = ("id", "ref", "reference", "number", "code", "external_id", "xml_id")


@dataclass
class MapgenReport:
    """What :func:`generate_mapping` decided, for a human-readable summary.

    Attributes:
        id_from: The source column chosen for the row's external id.
        copied: ``(source column, target field)`` pairs mapped as a ``copy``.
        relational: ``(source column, target field)`` pairs mapped as an
            ``xmlid`` suggestion the author must complete.
        ignored: Source columns with no matching field, left under ``ignore``.
        missing_required: Required fields on the model that no column produces.
    """

    id_from: str
    copied: list[tuple[str, str]] = field(default_factory=list)
    relational: list[tuple[str, str]] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)


def _normalise(name: str) -> str:
    """Normalise a column or field name for matching.

    Args:
        name: The raw column or label text.

    Returns:
        str: Lower-cased, with runs of non-alphanumeric characters collapsed to a
        single underscore and surrounding underscores stripped.
    """
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _build_field_lookup(
    fields: dict[str, dict[str, object]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Index a model's fields by normalised name and by normalised label.

    Args:
        fields: The ``fields_get`` result (field name -> its attributes).

    Returns:
        tuple[dict[str, str], dict[str, str]]: ``(by_name, by_label)``, each
        mapping a normalised key to the real field name. The by-name index wins
        on a clash; a label index entry is dropped when it is ambiguous.
    """
    by_name: dict[str, str] = {}
    label_counts: dict[str, int] = {}
    by_label: dict[str, str] = {}
    for fname, attrs in fields.items():
        by_name[_normalise(fname)] = fname
        label = attrs.get("string")
        if isinstance(label, str) and label:
            key = _normalise(label)
            label_counts[key] = label_counts.get(key, 0) + 1
            by_label[key] = fname
    # Drop ambiguous labels (two fields share a label): only a unique label maps.
    by_label = {k: v for k, v in by_label.items() if label_counts.get(k) == 1}
    return by_name, by_label


def _match_field(
    column: str, by_name: dict[str, str], by_label: dict[str, str]
) -> str | None:
    """Find the target field a source column most likely feeds.

    Args:
        column: The source column name.
        by_name: Normalised field name -> field name.
        by_label: Normalised, unambiguous field label -> field name.

    Returns:
        str | None: The matched field name, or None when nothing matches. A name
        match is preferred over a label match.
    """
    key = _normalise(column)
    if key in by_name:
        return by_name[key]
    return by_label.get(key)


def _choose_id_from(columns: list[str], id_from: str | None) -> str:
    """Decide which source column supplies the row's external id.

    Args:
        columns: The source columns, in file order.
        id_from: An explicit choice (``--id-from``), or None to infer one.

    Returns:
        str: The chosen column.

    Raises:
        ValueError: If ``id_from`` is given but not among the columns, or the
            source file has no columns at all.
    """
    if id_from is not None:
        if id_from not in columns:
            raise ValueError(
                f"--id-from '{id_from}' is not a column in the source file: {columns}"
            )
        return id_from
    if not columns:
        raise ValueError("the source file has no columns")
    for col in columns:
        if _normalise(col) in _ID_LIKE:
            return col
    return columns[0]


def _yaml_scalar(value: str) -> str:
    """Quote a value for YAML only when it would otherwise be misread.

    Args:
        value: The string to emit.

    Returns:
        str: The value, single-quoted when it is empty or contains a character
        that YAML would treat specially.
    """
    if value and not re.search(r"""[:#\-?,\[\]{}&*!|>'"%@`\t]|^\s|\s$""", value):
        return value
    return "'" + value.replace("'", "''") + "'"


def generate_mapping(
    source_columns: list[str],
    fields: dict[str, dict[str, object]],
    *,
    model: str,
    id_prefix: str = "__import__",
    id_from: str | None = None,
) -> tuple[str, MapgenReport]:
    """Generate a draft mapping and a report of what matched.

    Args:
        source_columns: The source file's column names, in file order.
        fields: The target model's ``fields_get`` result.
        model: The target Odoo model name.
        id_prefix: The external-id prefix for the row's own id and for relations.
        id_from: The source column for the row's external id, or None to infer.

    Propagates :class:`ValueError` from :func:`_choose_id_from` when ``id_from``
    is not a source column or the source has no columns.

    Returns:
        tuple[str, MapgenReport]: The mapping YAML text (parseable by
        :func:`fluvo.lib.mapping.parse_mapping`) and a report of the decisions.
    """
    chosen_id = _choose_id_from(source_columns, id_from)
    by_name, by_label = _build_field_lookup(fields)
    report = MapgenReport(id_from=chosen_id)

    claimed_fields: set[str] = set()
    column_lines: list[str] = []
    ignore_lines: list[str] = []

    for col in source_columns:
        if col == chosen_id:
            continue  # consumed by the id: block
        match = _match_field(col, by_name, by_label)
        if match is None:
            ignore_lines.append(
                f"  - {_yaml_scalar(col)}  # no field matches on {model}"
            )
            report.ignored.append(col)
            continue
        if match in claimed_fields:
            ignore_lines.append(
                f"  - {_yaml_scalar(col)}  # '{match}' already mapped from "
                "another column"
            )
            report.ignored.append(col)
            continue
        ftype = str(fields[match].get("type", ""))
        if ftype in _RELATIONAL_TYPES:
            relation = str(fields[match].get("relation", "") or "")
            note = f"{ftype} -> {relation}; set the prefix of the related external ids"
            column_lines.append(
                f"  {match}: {{xmlid: {{prefix: {id_prefix}, "
                f"from: {_yaml_scalar(col)}}}}}  # {note}"
            )
            report.relational.append((col, match))
        elif ftype in _SCALAR_TYPES:
            column_lines.append(f"  {match}: {_yaml_scalar(col)}  # copy ({ftype})")
            report.copied.append((col, match))
        else:
            # binary, reference, and the like need a dedicated rule; leave them
            # out rather than emit a copy that would import the wrong thing.
            ignore_lines.append(
                f"  - {_yaml_scalar(col)}  # field '{match}' is {ftype}; needs a "
                "dedicated rule, not a plain copy"
            )
            report.ignored.append(col)
        claimed_fields.add(match)

    report.missing_required = sorted(
        fname
        for fname, attrs in fields.items()
        if attrs.get("required")
        and fname not in claimed_fields
        and fname not in ("id",)
    )

    text = _render_yaml(
        model=model,
        id_prefix=id_prefix,
        id_from=chosen_id,
        column_lines=column_lines,
        ignore_lines=ignore_lines,
        report=report,
        fields=fields,
    )
    return text, report


def _render_yaml(
    *,
    model: str,
    id_prefix: str,
    id_from: str,
    column_lines: list[str],
    ignore_lines: list[str],
    report: MapgenReport,
    fields: dict[str, dict[str, object]],
) -> str:
    """Assemble the mapping YAML text with guiding comments.

    Args:
        model: The target model name.
        id_prefix: The external-id prefix.
        id_from: The source column for the row external id.
        column_lines: Rendered ``columns:`` entries.
        ignore_lines: Rendered ``ignore:`` entries.
        report: The decisions, for the missing-required comment.
        fields: The model schema, to label missing required fields.

    Returns:
        str: The complete mapping document, ending with a newline.
    """
    out: list[str] = [
        f"# Draft mapping for '{model}', generated by `fluvo mapgen`.",
        "# Review every line: rules are proposed from column names, not verified.",
        "# Relations are suggestions — set the prefix of the related external ids.",
        "version: 1",
        f"model: {model}",
        "id:",
        f"  prefix: {id_prefix}",
        f"  from: {_yaml_scalar(id_from)}",
    ]
    out.append("columns:")
    if column_lines:
        out.extend(column_lines)
    else:
        out.append("  # no source column matched a field; add rules by hand.")
    if ignore_lines:
        out.append("ignore:")
        out.extend(ignore_lines)
    if report.missing_required:
        out.append("# Required fields on this model with no source column — add a")
        out.append("# rule (e.g. a `const:`) or the import will reject the row:")
        for fname in report.missing_required:
            label = fields.get(fname, {}).get("string")
            suffix = f" ({label})" if isinstance(label, str) and label else ""
            out.append(f"#   - {fname}{suffix}")
    return "\n".join(out) + "\n"
