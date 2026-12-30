"""Compile a declarative ``mapping:`` block into a ``dict[str, MapperFunc]`` (#352).

Most columns in a real migration are boring: copy this one, default that one,
re-key this relation. This module lets a ``flows.yml`` import step declare those
columns in YAML instead of a Python transform script, and compiles them to the
*same* ``mapper`` calls the hand-written scripts already use. It adds no
transformation logic and no new execution path: the compiled mapping is fed to
the existing :class:`~fluvo.lib.transform.Processor`, which writes a transformed
file the import then loads.

This first increment supports four primitives — ``copy``, ``const``, ``xmlid``
and ``substitute`` — on ``import`` steps only. A bare string is shorthand for
``copy`` (``name: Name`` ≡ ``name: {copy: Name}``). ``substitute`` accepts its
table under either ``map`` or ``table``, and an ``on_missing: default`` with a
``default:`` value. ``relation`` (needs a live connection), ``py:`` (code
execution from YAML needs its own opt-in design) and ``write`` are deliberately
deferred and rejected with a message saying so, not implemented here.

Validation happens in two phases so a mistake is caught early and precisely:

- **Structural** (:func:`parse_mapping`, at flow load) — the mapping's own shape:
  version, model, the ``id:`` block, one primitive per column, known keys. Raises
  :class:`~fluvo.lib.flow.FlowError`.
- **Against the source** (:func:`validate_against_source`, at step start, before
  any RPC) — columns the mapping names must exist, every source column must be
  mapped or explicitly ignored, ``id`` keys must be present, and an ``error``
  substitution must cover every value seen. Raises
  :class:`~fluvo.lib.core.InputError`.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import polars as pl

from . import mapper
from .core import InputError

MapperFunc = Callable[..., Any]

_PRIMITIVES = ("copy", "const", "xmlid", "substitute")
_ON_MISSING = ("error", "blank", "keep", "default")
#: Primitives named in the spec but deliberately not implemented yet, with why.
_DEFERRED = {
    "relation": "needs a live connection; use an `xmlid`/`.id` column for now",
    "py": "running code from YAML needs its own opt-in design",
    "write": "not implemented yet",
}
_TOP_KEYS = {"version", "model", "id", "columns", "ignore"}


@dataclass(frozen=True)
class ColumnRule:
    """One compiled column directive: exactly one primitive and its arguments.

    Attributes:
        kind: The primitive — ``copy``, ``const``, ``xmlid`` or ``substitute``.
        source: The source column the rule reads (all but ``const``).
        value: The constant value (``const`` only).
        prefix: The external-id prefix (``xmlid`` only).
        table: The value→value substitution table (``substitute`` only).
        on_missing: How ``substitute`` treats an unmapped value
            (``error``/``blank``/``keep``/``default``).
        default: The fallback value for ``on_missing: default`` (``substitute``).
    """

    kind: str
    source: str | None = None
    value: Any = None
    prefix: str | None = None
    table: dict[str, str] | None = None
    on_missing: str | None = None
    default: str | None = None


@dataclass(frozen=True)
class MappingSpec:
    """A parsed, structurally-valid ``mapping:`` block.

    Attributes:
        model: The Odoo model the mapped file targets.
        id_prefix: The external-id prefix for the row's own id.
        id_from: The source column the row's external id is built from.
        columns: Output column name -> its :class:`ColumnRule`, in declared order.
        ignore: Source columns deliberately dropped (not an error to omit them).
    """

    model: str
    id_prefix: str
    id_from: str
    columns: dict[str, ColumnRule] = field(default_factory=dict)
    ignore: tuple[str, ...] = ()


def _fail(where: str, message: str) -> None:
    """Raise a :class:`~fluvo.lib.flow.FlowError` with a located message.

    Args:
        where: Human-readable context (flow, step) prefixed to the message.
        message: The specific problem.

    Raises:
        FlowError: Always.
    """
    from .flow import FlowError

    raise FlowError(f"{where}: {message}")


def _parse_column(col: str, raw: Any, where: str) -> ColumnRule:  # noqa: C901
    """Validate one column directive into a :class:`ColumnRule`.

    Args:
        col: The output column name.
        raw: The raw directive mapping (e.g. ``{"copy": "Name"}``).
        where: Context for error messages.

    Returns:
        ColumnRule: The validated rule.
    """
    if col == "id":
        _fail(where, "column 'id' is reserved; use the `id:` block.")
    # Bare-string shorthand: `name: Name` means copy the `Name` source column.
    if isinstance(raw, str):
        if not raw:
            _fail(where, f"column '{col}': an empty value is not a source column.")
        return ColumnRule(kind="copy", source=raw)
    if not isinstance(raw, dict):
        _fail(
            where,
            f"column '{col}': must be a source column name or a mapping with one "
            "primitive.",
        )
    present = [k for k in raw if k in _PRIMITIVES]
    unknown = [k for k in raw if k not in _PRIMITIVES]
    if unknown:
        bad = unknown[0]
        if bad in _DEFERRED:
            _fail(
                where,
                f"column '{col}': `{bad}` is not supported yet ({_DEFERRED[bad]}).",
            )
        _fail(where, f"column '{col}': unknown primitive '{bad}'.")
    if len(present) != 1:
        _fail(
            where,
            f"column '{col}': exactly one primitive required, got {sorted(raw)}.",
        )
    kind = present[0]
    arg = raw[kind]
    if kind == "copy":
        if not isinstance(arg, str) or not arg:
            _fail(where, f"column '{col}': `copy` takes a source column name.")
        return ColumnRule(kind="copy", source=arg)
    if kind == "const":
        if isinstance(arg, (dict, list)):
            _fail(where, f"column '{col}': `const` takes a scalar value.")
        return ColumnRule(kind="const", value=arg)
    if kind == "xmlid":
        if not isinstance(arg, dict) or set(arg) != {"prefix", "from"}:
            _fail(where, f"column '{col}': `xmlid` needs `prefix` and `from`.")
        return ColumnRule(
            kind="xmlid", prefix=str(arg["prefix"]), source=str(arg["from"])
        )
    # substitute
    if not isinstance(arg, dict):
        _fail(where, f"column '{col}': `substitute` needs `from` and `map`/`table`.")
    unknown_sub = set(arg) - {"from", "map", "table", "on_missing", "default"}
    if unknown_sub:
        _fail(
            where, f"column '{col}': substitute unknown key '{sorted(unknown_sub)[0]}'."
        )
    # The substitution table is given under `map` (or its alias `table`), one of them.
    if "map" in arg and "table" in arg:
        _fail(where, f"column '{col}': give the substitution table once, as `map`.")
    table_key = "map" if "map" in arg else "table"
    if "from" not in arg or table_key not in arg:
        _fail(where, f"column '{col}': `substitute` needs `from` and `map`/`table`.")
    if not isinstance(arg[table_key], dict):
        _fail(where, f"column '{col}': substitute `{table_key}` must be a value table.")
    on_missing = arg.get("on_missing", "error")
    if on_missing not in _ON_MISSING:
        _fail(
            where,
            f"column '{col}': substitute.on_missing must be {'|'.join(_ON_MISSING)}.",
        )
    # `on_missing: default` and a `default:` value go together.
    if on_missing == "default" and "default" not in arg:
        _fail(
            where,
            f"column '{col}': substitute `on_missing: default` needs a `default:`.",
        )
    if "default" in arg and on_missing != "default":
        _fail(
            where,
            f"column '{col}': substitute `default:` needs `on_missing: default`.",
        )
    table = {str(k): str(v) for k, v in arg[table_key].items()}
    default = str(arg["default"]) if "default" in arg else None
    return ColumnRule(
        kind="substitute",
        source=str(arg["from"]),
        table=table,
        on_missing=on_missing,
        default=default,
    )


def parse_mapping(raw: Any, *, where: str) -> MappingSpec:
    """Validate a mapping block's own structure into a :class:`MappingSpec`.

    Args:
        raw: The mapping body (from a sidecar file or an ``inline:`` block).
        where: Context (flow, step) prefixed to every error message.

    Returns:
        MappingSpec: The structurally-valid mapping. On any structural problem a
        :class:`~fluvo.lib.flow.FlowError` is raised (via :func:`_fail`), naming
        the flow, step and column.
    """
    if not isinstance(raw, dict):
        _fail(where, "mapping must be a mapping with `version`, `model` and `columns`.")
    unknown = set(raw) - _TOP_KEYS
    if unknown:
        _fail(where, f"mapping: unknown key '{sorted(unknown)[0]}'.")
    if raw.get("version") != 1:
        _fail(where, "mapping version must be 1.")
    model = raw.get("model")
    if not isinstance(model, str) or not model:
        _fail(where, "mapping: `model` is required.")
    id_block = raw.get("id")
    if not isinstance(id_block, dict) or set(id_block) != {"prefix", "from"}:
        _fail(where, "mapping: `id` needs `prefix` and `from`.")
    columns_raw = raw.get("columns")
    # An empty `columns: {}` is allowed (a draft, or an id-only mapping); the
    # import/validate step reports an empty mapping that leaves source columns
    # unaccounted. A missing or non-mapping `columns` is still rejected here.
    if not isinstance(columns_raw, dict):
        _fail(where, "mapping: `columns` must be a mapping (it may be empty: `{}`).")
    ignore_raw = raw.get("ignore", [])
    if not isinstance(ignore_raw, list) or not all(
        isinstance(c, str) for c in ignore_raw
    ):
        _fail(where, "mapping: `ignore` must be a list of source column names.")
    columns = {
        col: _parse_column(col, spec, where) for col, spec in columns_raw.items()
    }
    return MappingSpec(
        model=str(model),
        id_prefix=str(id_block["prefix"]),
        id_from=str(id_block["from"]),
        columns=columns,
        ignore=tuple(ignore_raw),
    )


def _consumed_source_columns(spec: MappingSpec) -> set[str]:
    """Return the source columns the mapping reads.

    Args:
        spec: The mapping.

    Returns:
        set[str]: Every source column named by the ``id:`` block or a rule.
    """
    consumed = {spec.id_from}
    for rule in spec.columns.values():
        if rule.source:
            consumed.add(rule.source)
    return consumed


def validate_against_source(spec: MappingSpec, source: pl.DataFrame) -> None:
    """Check a mapping against the actual source rows, before any RPC.

    Args:
        spec: The structurally-valid mapping.
        source: The source rows (all columns read as strings).

    Raises:
        InputError: If the mapping names a missing column, leaves a source
            column neither mapped nor ignored, has empty ``id`` keys, or an
            ``error`` substitution does not cover every value seen.
    """
    source_cols = set(source.columns)
    consumed = _consumed_source_columns(spec)

    missing = consumed - source_cols
    if missing:
        raise InputError(
            f"mapping references source column(s) not in the file: {sorted(missing)}"
        )

    unaccounted = source_cols - consumed - set(spec.ignore)
    if unaccounted:
        raise InputError(
            "source column(s) neither mapped nor ignored: "
            f"{sorted(unaccounted)} (map them or add to `ignore`)"
        )

    id_col = source.get_column(spec.id_from)
    empty_mask = id_col.is_null() | (id_col.cast(pl.String).str.strip_chars() == "")
    empty_count = int(empty_mask.sum())
    if empty_count:
        sample = (
            source.filter(empty_mask).head(5).select(source.columns[0]).to_series()
        ).to_list()
        raise InputError(
            f"id: empty `{spec.id_from}` on {empty_count} row(s); first keys "
            f"(first source column): {sample}"
        )

    for col, rule in spec.columns.items():
        if rule.kind != "substitute" or rule.on_missing != "error":
            continue
        table = cast("dict[str, str]", rule.table)
        seen = (
            source.get_column(cast(str, rule.source))
            .cast(pl.String)
            .drop_nulls()
            .unique()
            .to_list()
        )
        unmapped = sorted({v for v in seen if v != "" and v not in table})
        if unmapped:
            raise InputError(
                f"substitute '{col}': unmapped value(s) {unmapped[:10]}"
                + (f" (+{len(unmapped) - 10} more)" if len(unmapped) > 10 else "")
            )


#: Field types that accept a relation reference (an ``<field>/id`` column).
_RELATIONAL_TYPES = frozenset({"many2one", "many2many", "one2many"})


def field_writability(attrs: dict[str, Any]) -> str:
    """Classify whether an import can set a field, from its ``fields_get`` attrs.

    Odoo's ``store``/``readonly`` pair, not ``readonly`` alone, decides this:

    - **blocked** — ``readonly`` and not ``store``: a computed field with no
      inverse. There is nothing to write to; the import cannot set it.
    - **readonly_warn** — ``readonly`` and ``store``: a stored read-only field
      (for example a historical ``date_done``). The form blocks it, but an RPC
      write can set it, so it is importable — worth a second look.
    - **writable** — everything else, including a non-stored field that is *not*
      read-only: a computed field *with* an inverse (``standard_price``,
      ``barcode``), which an import sets through the inverse.

    Args:
        attrs: One field's ``fields_get`` attributes.

    Returns:
        str: ``"blocked"``, ``"readonly_warn"`` or ``"writable"``.
    """
    readonly = attrs.get("readonly") is True
    stored = attrs.get("store", True) is not False
    if readonly and not stored:
        return "blocked"
    if readonly and stored:
        return "readonly_warn"
    return "writable"


def validate_against_target(
    spec: MappingSpec,
    fields: dict[str, dict[str, Any]],
    *,
    defaulted: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Check a mapping against the target model's field schema.

    This is the target-side counterpart to :func:`validate_against_source`: it
    does not touch the source rows, only the mapping and the model's
    ``fields_get``. An error means the import would fail or misbook; a warning is
    worth a look but not fatal.

    A relation column is written as ``<field>/id`` (an external-id reference) or
    ``<field>/.id`` (a database id), and an o2m subfield as ``<field>/<sub>``;
    only the first segment is a field name, so it is the part validated. An
    ``xmlid`` rule must target ``<field>/id`` — without that suffix Odoo would
    load the id string as a plain value (a name), so that is flagged.

    Args:
        spec: The structurally-valid mapping.
        fields: The target model's ``fields_get`` result (field -> attributes).
        defaulted: Required fields the server fills with a default (from
            ``default_get``); they are not warned about when left unmapped.

    Returns:
        tuple[list[str], list[str]]: ``(errors, warnings)``. Errors: a field that
        does not exist, a blocked (computed, no-inverse) field, or an ``xmlid``
        rule whose column lacks the ``/id`` suffix. Warnings: a stored read-only
        field, or a required field with no rule and no server default.
    """
    errors: list[str] = []
    warnings: list[str] = []
    for out_field, rule in spec.columns.items():
        base = out_field.split("/", 1)[0]
        attrs = fields.get(base)
        if attrs is None:
            errors.append(
                f"mapping writes to '{out_field}', but '{base}' is not a field on "
                f"'{spec.model}'"
            )
            continue
        _check_relation_key(out_field, base, rule, attrs, spec.model, errors)
        state = field_writability(attrs)
        if state == "blocked":
            errors.append(
                f"field '{base}' on '{spec.model}' is computed with no inverse; "
                "the import cannot set it"
            )
        elif state == "readonly_warn":
            warnings.append(
                f"field '{base}' on '{spec.model}' is read-only but stored; an "
                "import can set it via RPC — confirm that is intended"
            )
    produced = {out_field.split("/", 1)[0] for out_field in spec.columns}
    warnings.extend(
        f"required field '{fname}' has no rule and no server default; a row "
        "without it may be rejected"
        for fname, attrs in fields.items()
        if attrs.get("required")
        and fname not in produced
        and fname != "id"
        and fname not in defaulted
    )
    return errors, warnings


def _check_relation_key(
    out_field: str,
    base: str,
    rule: ColumnRule,
    attrs: dict[str, Any],
    model: str,
    errors: list[str],
) -> None:
    """Flag a mismatch between a column's ``/id`` suffix and its rule/field type.

    Args:
        out_field: The full column key (possibly ``<field>/id``).
        base: Its first segment (the field name).
        rule: The column's rule.
        attrs: The base field's ``fields_get`` attributes.
        model: The target model (for the message).
        errors: The error list to append to.
    """
    is_relational = str(attrs.get("type", "")) in _RELATIONAL_TYPES
    targets_xmlid = out_field.endswith("/id") and not out_field.endswith("/.id")
    if rule.kind == "xmlid" and not targets_xmlid:
        errors.append(
            f"column '{out_field}' resolves an external id but is not named "
            f"'{base}/id'; Odoo would import the id as a plain value — "
            f"use '{base}/id'"
        )
    if targets_xmlid and not is_relational:
        errors.append(
            f"column '{out_field}' uses '/id' but '{base}' on '{model}' is not a "
            "relation field"
        )


def _substitute(
    table: dict[str, str], source: str, on_missing: str, default: str | None = None
) -> MapperFunc:
    """Build a substitution mapper honouring ``on_missing``.

    Args:
        table: The value→value lookup.
        source: The source column to read.
        on_missing: ``error`` (raise), ``blank`` (empty), ``keep`` (original) or
            ``default`` (the ``default`` argument).
        default: The fallback value for ``on_missing: default``.

    Returns:
        MapperFunc: The substitution mapper.
    """
    key = mapper.val(source)
    fallback = default or ""

    def substitute_fun(line: dict[str, Any], state: dict[str, Any]) -> Any:
        raw = key(line, state)
        value = "" if raw is None else str(raw)
        if value in table:
            return table[value]
        if on_missing == "blank" or value == "":
            return ""
        if on_missing == "keep":
            return value
        if on_missing == "default":
            return fallback
        # on_missing == "error": validation should have caught this, but never
        # emit a silently wrong value if a row slips through.
        raise InputError(f"substitute: unmapped value '{value}' in column '{source}'")

    return substitute_fun


def compile_mapping(spec: MappingSpec) -> dict[str, MapperFunc]:
    """Compile a validated mapping into ``output column -> MapperFunc``.

    Args:
        spec: The mapping, already validated against its source.

    Returns:
        dict[str, MapperFunc]: The mapper dict for a
        :class:`~fluvo.lib.transform.Processor`, with ``id`` first.
    """
    out: dict[str, MapperFunc] = {"id": mapper.m2o(spec.id_prefix, spec.id_from)}
    for col, rule in spec.columns.items():
        if rule.kind == "copy":
            out[col] = mapper.val(cast(str, rule.source))
        elif rule.kind == "const":
            out[col] = mapper.const(rule.value)
        elif rule.kind == "xmlid":
            out[col] = mapper.m2o(cast(str, rule.prefix), cast(str, rule.source))
        else:  # substitute
            out[col] = _substitute(
                cast("dict[str, str]", rule.table),
                cast(str, rule.source),
                rule.on_missing or "error",
                rule.default,
            )
    return out
