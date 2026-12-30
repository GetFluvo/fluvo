"""Generate a `mapping:` skeleton from source columns and a target model.

`fluvo mapgen` reads the column names of a source file and the field schema of
the target Odoo model, and writes a first-draft mapping (the same v1 format the
flow `mapping:` block and :mod:`fluvo.lib.mapping` already use). It proposes, per
source column, a deterministic rule from the column name alone — no heuristics
that guess values, and no AI:

- a column whose name (or normalised name, or the field's label) matches a
  **writable scalar** field becomes a ``copy``;
- a match on a **many2one/many2many** field becomes an ``xmlid`` suggestion the
  author completes (the right external-id prefix);
- a computed/read-only field, or a one2many, is listed under ``ignore`` with a
  note (it is not a plain copy, and a one2many rarely maps from one column);
- a column with no match is listed under ``ignore`` with a note;
- the row's own external id (`id:` block) is taken from ``--id-from`` or a
  column whose name looks like an identifier (a visible warning is emitted when
  neither is available and the first column is used as a fallback).

The output is a draft to review, not a finished mapping: it names what matched
and what did not so the author sees the gaps (required fields with no source
column are listed, split by whether the server supplies a default). The
generated text parses with :func:`fluvo.lib.mapping.parse_mapping`, so
``fluvo mapcheck`` and a flow step can consume it directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .mapping import field_writability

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
#: Relational field types mapped by an external-id reference.
_XMLID_TYPES = frozenset({"many2one", "many2many"})
#: Normalised source-column names that make a good row external id.
_ID_LIKE = ("id", "ref", "reference", "number", "code", "external_id", "xml_id")
#: A column/field name YAML would read back as exactly this string when bare.
_SAFE_BARE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Lower-cased plain scalars the YAML 1.1 resolver reads as bool/null, not str.
_YAML_RESERVED = frozenset(
    {"y", "n", "yes", "no", "true", "false", "on", "off", "null", "none"}
)


@dataclass
class MapgenReport:
    """What :func:`generate_mapping` decided, for a human-readable summary.

    Attributes:
        id_from: The source column chosen for the row's external id.
        id_from_guessed: True when no ``--id-from`` and no id-like column was
            found, so the first column was used as a fallback.
        copied: ``(source column, target field)`` pairs mapped as a ``copy``.
        relational: ``(source column, target field)`` pairs mapped as an
            ``xmlid`` suggestion the author must complete.
        ignored: Source columns left under ``ignore`` (no match, computed/read
            only, or a one2many).
        missing_required: Required fields with no source column and (when known)
            no server default — the import would reject a row without them.
        required_with_default: Required fields with no source column that the
            server fills with a default; usually safe to leave unmapped.
        defaults_known: True when server defaults were supplied, so the two
            required-field lists are authoritative rather than a guess.
    """

    id_from: str
    id_from_guessed: bool = False
    copied: list[tuple[str, str]] = field(default_factory=list)
    relational: list[tuple[str, str]] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)
    required_with_default: list[str] = field(default_factory=list)
    defaults_known: bool = False


def _normalise(name: str) -> str:
    """Normalise a column or field name for matching.

    Args:
        name: The raw column or label text.

    Returns:
        str: Lower-cased, with runs of non-alphanumeric characters collapsed to a
        single underscore and surrounding underscores stripped.
    """
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _yaml_scalar(value: str) -> str:
    """Render a string as a YAML scalar that reads back as the same string.

    A bare word is kept only when it is a plain identifier and not a token the
    YAML 1.1 resolver would read as a bool, null, number or date; everything
    else is single-quoted. This never under-quotes (an ambiguous name is always
    quoted), so ``No``, ``123``, ``null`` or ``2020-01-01`` survive as strings.

    Args:
        value: The string to emit.

    Returns:
        str: The value bare, or single-quoted with embedded quotes doubled.
    """
    if _SAFE_BARE.match(value) and value.lower() not in _YAML_RESERVED:
        return value
    return "'" + value.replace("'", "''") + "'"


def _build_field_lookup(
    fields: dict[str, dict[str, object]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Index a model's fields by normalised name and by normalised label.

    Args:
        fields: The ``fields_get`` result (field name -> its attributes).

    Returns:
        tuple[dict[str, str], dict[str, str]]: ``(by_name, by_label)``, each
        mapping a normalised key to the real field name. A label shared by two
        fields is dropped as ambiguous.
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
        str | None: The matched field name, or None. A name match beats a label.
    """
    key = _normalise(column)
    if key in by_name:
        return by_name[key]
    return by_label.get(key)


def _choose_id_from(columns: list[str], id_from: str | None) -> tuple[str, bool]:
    """Decide which source column supplies the row's external id.

    Args:
        columns: The source columns, in file order.
        id_from: An explicit choice (``--id-from``), or None to infer one.

    Returns:
        tuple[str, bool]: The chosen column and whether it was a blind fallback
        to the first column (no explicit choice and no id-like column name).

    Raises:
        ValueError: If ``id_from`` is given but not among the columns, or the
            source file has no columns at all.
    """
    if id_from is not None:
        if id_from not in columns:
            raise ValueError(
                f"--id-from '{id_from}' is not a column in the source file: {columns}"
            )
        return id_from, False
    if not columns:
        raise ValueError("the source file has no columns")
    for col in columns:
        if _normalise(col) in _ID_LIKE:
            return col, False
    return columns[0], True


def _classify_match(
    col: str, match: str, attrs: dict[str, object], id_prefix: str
) -> tuple[str, str]:
    """Decide the rule for a source column matched to a field.

    A relation is written as ``<field>/id`` (not ``<field>``), so Odoo resolves
    the value as an external id rather than importing it as a name. A field that
    is read-only but stored is still importable (via RPC); only a computed field
    with no inverse is dropped.

    Args:
        col: The source column name.
        match: The matched target field name.
        attrs: The field's ``fields_get`` attributes.
        id_prefix: The external-id prefix for a relation suggestion.

    Returns:
        tuple[str, str]: ``(kind, payload)`` where kind is ``copy`` or ``xmlid``
        (payload is the rendered ``columns:`` line) or ``ignore`` (payload is the
        note explaining why).
    """
    ftype = str(attrs.get("type", ""))
    state = field_writability(attrs)
    if state == "blocked":
        return "ignore", f"field '{match}' is computed with no inverse; not writable"
    warn = (
        "; read-only but stored (importable via RPC)"
        if state == "readonly_warn"
        else ""
    )
    if ftype in _XMLID_TYPES:
        relation = str(attrs.get("relation", "") or "")
        note = f"{ftype} -> {relation}; set the prefix of the related external ids"
        line = (
            f"  {match}/id: {{xmlid: {{prefix: {id_prefix}, "
            f"from: {_yaml_scalar(col)}}}}}  # {note}{warn}"
        )
        return "xmlid", line
    if ftype == "one2many":
        return "ignore", f"field '{match}' is one2many; rarely maps from one column"
    if ftype in _SCALAR_TYPES:
        return (
            "copy",
            f"  {_yaml_scalar(match)}: {_yaml_scalar(col)}  # copy ({ftype}){warn}",
        )
    return "ignore", f"field '{match}' is {ftype}; needs a dedicated rule"


def generate_mapping(
    source_columns: list[str],
    fields: dict[str, dict[str, object]],
    *,
    model: str,
    id_prefix: str = "__import__",
    id_from: str | None = None,
    defaults: dict[str, object] | None = None,
) -> tuple[str, MapgenReport]:
    """Generate a draft mapping and a report of what matched.

    Args:
        source_columns: The source file's column names, in file order.
        fields: The target model's ``fields_get`` result.
        model: The target Odoo model name.
        id_prefix: The external-id prefix for the row's own id and for relations.
        id_from: The source column for the row's external id, or None to infer.
        defaults: The model's ``default_get`` result for its required fields
            (field -> default), or None when server defaults are unknown. Used
            only to split the required-but-unmapped fields into those the server
            fills and those it does not.

    Propagates :class:`ValueError` from :func:`_choose_id_from` when ``id_from``
    is not a source column or the source has no columns.

    Returns:
        tuple[str, MapgenReport]: The mapping YAML text (parseable by
        :func:`fluvo.lib.mapping.parse_mapping`) and a report of the decisions.
    """
    chosen_id, guessed = _choose_id_from(source_columns, id_from)
    by_name, by_label = _build_field_lookup(fields)
    report = MapgenReport(id_from=chosen_id, id_from_guessed=guessed)

    claimed_fields: set[str] = set()
    column_lines: list[str] = []
    ignore_lines: list[str] = []

    def ignore(col: str, why: str) -> None:
        ignore_lines.append(f"  - {_yaml_scalar(col)}  # {why}")
        report.ignored.append(col)

    for col in source_columns:
        if col == chosen_id:
            continue  # consumed by the id: block
        match = _match_field(col, by_name, by_label)
        if match is None:
            ignore(col, f"no field matches on {model}")
            continue
        if match in claimed_fields:
            ignore(col, f"'{match}' already mapped from another column")
            continue
        claimed_fields.add(match)
        kind, payload = _classify_match(col, match, fields[match], id_prefix)
        if kind == "copy":
            column_lines.append(payload)
            report.copied.append((col, match))
        elif kind == "xmlid":
            column_lines.append(payload)
            report.relational.append((col, match))
        else:  # ignore
            ignore(col, payload)

    required_unclaimed = sorted(
        fname
        for fname, attrs in fields.items()
        if attrs.get("required") and fname not in claimed_fields and fname != "id"
    )
    if defaults is None:
        report.missing_required = required_unclaimed
    else:
        report.defaults_known = True
        report.missing_required = [f for f in required_unclaimed if f not in defaults]
        report.required_with_default = [f for f in required_unclaimed if f in defaults]

    text = _render_yaml(
        model=model,
        id_prefix=id_prefix,
        column_lines=column_lines,
        ignore_lines=ignore_lines,
        report=report,
        fields=fields,
    )
    return text, report


def _required_comment(
    report: MapgenReport, fields: dict[str, dict[str, object]]
) -> list[str]:
    """Build the trailing comment about required fields with no source column.

    Args:
        report: The decisions, holding the required-field lists.
        fields: The model schema, to label each field.

    Returns:
        list[str]: Comment lines (possibly empty).
    """

    def labelled(fname: str) -> str:
        label = fields.get(fname, {}).get("string")
        suffix = f" ({label})" if isinstance(label, str) and label else ""
        return f"#   - {fname}{suffix}"

    out: list[str] = []
    if report.missing_required:
        if report.defaults_known:
            out.append("# Required fields with no source column and no server default")
            out.append(
                "# — add a rule (e.g. a `const:`) or the import rejects the row:"
            )
        else:
            out.append("# Required fields with no source column — map them unless the")
            out.append("# server fills a default (defaults were not checked):")
        out.extend(labelled(f) for f in report.missing_required)
    if report.required_with_default:
        out.append("# Required fields with no source column but a server default")
        out.append("# (usually filled automatically; map only to override):")
        out.extend(labelled(f) for f in report.required_with_default)
    return out


def _render_yaml(
    *,
    model: str,
    id_prefix: str,
    column_lines: list[str],
    ignore_lines: list[str],
    report: MapgenReport,
    fields: dict[str, dict[str, object]],
) -> str:
    """Assemble the mapping YAML text with guiding comments.

    Args:
        model: The target model name.
        id_prefix: The external-id prefix.
        column_lines: Rendered ``columns:`` entries.
        ignore_lines: Rendered ``ignore:`` entries.
        report: The decisions, for the id-guess warning and required comment.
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
        f"  from: {_yaml_scalar(report.id_from)}",
    ]
    if report.id_from_guessed:
        out.append(
            f"  # WARNING: no id-like column found; '{report.id_from}' (the first "
            "column) is a guess. Set `from:` to the real key column."
        )
    if column_lines:
        out.append("columns:")
        out.extend(column_lines)
    else:
        out.append("columns: {}  # no column matched a field; add rules by hand.")
    if ignore_lines:
        out.append("ignore:")
        out.extend(ignore_lines)
    out.extend(_required_comment(report, fields))
    return "\n".join(out) + "\n"
