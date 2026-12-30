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
``copy`` (``name: Name`` ≡ ``name: {copy: Name}``). ``substitute`` takes its
table inline under ``map`` (alias ``table``), or from one or more external
mapping *sets* under ``set`` — a built-in CSV (``builtin: rgs_account_type``) or
a sidecar file (``file: overrides.csv``), keyed on a stable code so the same
table is reused across mappings; ``key``/``value`` name the columns, later sets
override earlier ones, and ``on_missing: default`` takes a ``default:`` value.
``match: longest_prefix`` (default ``exact``) classifies a hierarchical code by
the longest key that is a prefix of it (an RGS leaf by its group).
``relation`` (needs a live connection), ``py:`` (code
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

import csv
import hashlib
import io
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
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
class SetSource:
    """Provenance of one mapping set a ``substitute`` rule loaded its table from.

    Recorded so a run's ``--summary-json`` can show exactly which code tables were
    declared — by name, content hash, and the columns and match mode that turn the
    file into a lookup — for audit and reproducibility. The same file read with a
    different ``key``/``value`` column or ``match`` mode is a different effective
    table, so those are part of the identity, not just the content hash.

    Attributes:
        label: ``builtin:<name>`` for a bundled set, or the sidecar path **as
            written** in the mapping (relative paths are kept relative, so a run
            summary does not leak an absolute client directory).
        kind: ``builtin`` or ``file``.
        sha256: Hex SHA-256 of the set's CSV text (decoded, byte-order mark
            stripped), so the same content hashes the same regardless of a BOM.
        rows: Number of key→value entries parsed from this source.
        key: The header name of the key column read from the set.
        value: The header name of the value column read from the set.
        match: How the resulting table is matched against a source value —
            ``exact`` or ``longest_prefix``.
    """

    label: str
    kind: str
    sha256: str
    rows: int
    key: str
    value: str
    match: str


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
        match: How a ``substitute`` key is matched against a source value —
            ``exact`` (the default) or ``longest_prefix`` (the longest key that
            is a prefix of the value wins, for a hierarchical code like RGS).
        set_sources: Provenance of the mapping sets the table was loaded from
            (empty for an inline ``map:``/``table:`` or a non-``substitute`` rule).
    """

    kind: str
    source: str | None = None
    value: Any = None
    prefix: str | None = None
    table: dict[str, str] | None = None
    on_missing: str | None = None
    default: str | None = None
    match: str = "exact"
    set_sources: tuple[SetSource, ...] = ()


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


#: Keys a `substitute` directive accepts.
_SUB_KEYS = {
    "from",
    "map",
    "table",
    "on_missing",
    "default",
    "set",
    "key",
    "value",
    "match",
}
#: How a `substitute` key is matched against a source value.
_MATCH = ("exact", "longest_prefix")
#: A bundled mapping-set name: a plain token, so it can never escape the package.
_SET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
#: The package that ships the built-in mapping sets.
_BUILTIN_SETS_PKG = "fluvo.data.mapping_sets"


def _builtin_set_text(name: str, where: str, col: str) -> tuple[str, str]:
    """Read a bundled mapping set by name.

    Args:
        name: The set name (without extension), e.g. ``rgs_account_type``.
        where: Context for error messages.
        col: The output column the set feeds (for error messages).

    Returns:
        tuple[str, str]: ``(label, csv_text)`` — a ``builtin:<name>`` label for
        messages and the file's text.

    Raises:
        FlowError: If the name is invalid or no such set is bundled.
    """
    from .flow import FlowError

    if not _SET_NAME.fullmatch(name or ""):
        _fail(where, f"column '{col}': builtin set name '{name}' is not a valid name.")
    try:
        text = (
            resources.files(_BUILTIN_SETS_PKG)
            .joinpath(f"{name}.csv")
            .read_text("utf-8-sig")
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
        raise FlowError(
            f"{where}: column '{col}': no built-in mapping set named '{name}'."
        ) from exc
    return f"builtin:{name}", text


def _file_set_text(
    path: str, base_dir: str | None, where: str, col: str
) -> tuple[str, str]:
    """Read a mapping-set file, relative to the mapping file's directory.

    Args:
        path: The set path as written in the mapping (relative or absolute).
        base_dir: Directory to resolve a relative ``path`` against (the mapping
            file's own directory), or ``None`` to resolve against the cwd.
        where: Context for error messages.
        col: The output column the set feeds (for error messages).

    Returns:
        tuple[str, str]: ``(label, csv_text)`` — the resolved path and its text.

    Raises:
        FlowError: If the file cannot be read.
    """
    from .flow import FlowError

    full = path
    if base_dir is not None and not os.path.isabs(path):
        full = os.path.join(base_dir, path)
    try:
        with open(full, encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError as exc:
        raise FlowError(
            f"{where}: column '{col}': could not read mapping set '{path}': {exc}"
        ) from exc
    return full, text


def _detect_delimiter(text: str) -> str:
    """Pick the delimiter of a CSV from its header line.

    A set a consultant maintains in (Dutch) Excel is usually ``;``-separated; a
    hand-written or exported one is often ``,``. The header line decides: ``;``
    wins when it appears at least as often as ``,`` (so a Dutch file is read
    correctly), otherwise ``,``.

    Args:
        text: The CSV text (already BOM-stripped).

    Returns:
        str: ``";"`` or ``","``.
    """
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    if first.count(";") >= 1 and first.count(";") >= first.count(","):
        return ";"
    return ","


def _parse_set_csv(
    label: str,
    text: str,
    key: str,
    value: str,
    where: str,
    col: str,
    sep: str | None = None,
) -> dict[str, str]:
    """Parse one mapping-set CSV into a ``key -> value`` table.

    The file has a header row; ``key`` and ``value`` name the two columns used
    (further columns are allowed as annotation and ignored). The delimiter is
    ``sep`` when given, otherwise detected from the header (``;`` or ``,``), and
    a leading byte-order mark has already been stripped. Header names and keys
    are trimmed of surrounding whitespace; values are kept verbatim, so they are
    read as text and leading zeros survive. A key that appears twice is an error.

    Args:
        label: The set's label (``builtin:<name>`` or a path) for messages.
        text: The CSV text.
        key: The header name of the key column.
        value: The header name of the value column.
        where: Context for error messages.
        col: The output column the set feeds (for error messages).
        sep: An explicit one-character delimiter, or ``None`` to detect it.

    Returns:
        dict[str, str]: The parsed table.
    """
    delimiter = sep or _detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = [cell.strip() for cell in next(reader, [])]
    if not any(header):
        _fail(where, f"column '{col}': mapping set {label} has no header row.")
    for needed in (key, value):
        if needed not in header:
            _fail(
                where,
                f"column '{col}': mapping set {label} has no '{needed}' column "
                f"(columns: {sorted(header)}).",
            )
    key_idx, value_idx = header.index(key), header.index(value)
    table: dict[str, str] = {}
    for row in reader:
        k = row[key_idx].strip() if key_idx < len(row) else ""
        if not k:
            continue
        if k in table:
            _fail(
                where,
                f"column '{col}': mapping set {label} has a duplicate key '{k}'.",
            )
        table[k] = row[value_idx] if value_idx < len(row) else ""
    return table


def _resolve_set_table(
    arg: dict[str, Any], base_dir: str | None, where: str, col: str
) -> tuple[dict[str, str], tuple[SetSource, ...]]:
    """Build a substitution table from one or more mapping sets.

    ``set`` is a single source or a list of them, each ``{builtin: <name>}`` or
    ``{file: <path>}`` (optionally with ``sep`` to force the delimiter). Sources
    are applied in order; a later source overrides a key from an earlier one, so
    a client file can extend or override a bundled set. ``key`` and ``value``
    name the columns used in every source.

    Args:
        arg: The ``substitute`` argument mapping.
        base_dir: Directory for relative ``file:`` sets (the mapping's own dir).
        where: Context for error messages.
        col: The output column the set feeds (for error messages).

    Returns:
        tuple[dict[str, str], tuple[SetSource, ...]]: The merged table and, in
        source order, the provenance (label, kind, content hash, rows, and the
        key/value columns and match mode) of each set it was built from.
    """
    if "key" not in arg or "value" not in arg:
        _fail(
            where,
            f"column '{col}': `set` needs `key:` and `value:` naming the columns.",
        )
    key, value = str(arg["key"]), str(arg["value"])
    # The match mode is validated in _parse_substitute; read it here only to
    # record it as part of each set's provenance identity.
    match = str(arg.get("match", "exact"))
    set_raw = arg["set"]
    sources = set_raw if isinstance(set_raw, list) else [set_raw]
    if not sources:
        _fail(where, f"column '{col}': `set` needs at least one source.")
    table: dict[str, str] = {}
    provenance: list[SetSource] = []
    for src in sources:
        if (
            not isinstance(src, dict)
            or len([k for k in src if k in ("builtin", "file")]) != 1
            or set(src) - {"builtin", "file", "sep"}
        ):
            _fail(
                where,
                f"column '{col}': each `set` source needs exactly one of "
                "`builtin:` or `file:` (optionally with `sep:`).",
            )
        sep = src.get("sep")
        if sep is not None and (not isinstance(sep, str) or len(sep) != 1):
            _fail(
                where,
                f"column '{col}': `set` source `sep` must be a single character.",
            )
        if "builtin" in src:
            kind = "builtin"
            label, text = _builtin_set_text(str(src["builtin"]), where, col)
            prov_label = label
        else:
            kind = "file"
            written = str(src["file"])
            # Error messages use the resolved path; provenance keeps the path as
            # written, so a relative set does not leak an absolute client dir.
            label, text = _file_set_text(written, base_dir, where, col)
            prov_label = written
        parsed = _parse_set_csv(label, text, key, value, where, col, sep)
        provenance.append(
            SetSource(
                label=prov_label,
                kind=kind,
                sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                rows=len(parsed),
                key=key,
                value=value,
                match=match,
            )
        )
        table.update(parsed)
    return table, tuple(provenance)


def load_builtin_set(name: str, key: str, value: str) -> dict[str, str]:
    """Load a bundled mapping set into a ``key -> value`` table.

    For reuse outside a ``mapping:`` block (e.g. the audit-file route classifying
    accounts on RGS), so the shipped set is the single source of truth for the
    table rather than a second copy in code.

    Args:
        name: The built-in set name (without extension), e.g. ``rgs_account_type``.
        key: The header name of the key column.
        value: The header name of the value column.

    Returns:
        dict[str, str]: The parsed table.
    """
    label, text = _builtin_set_text(name, "built-in mapping set", name)
    return _parse_set_csv(label, text, key, value, "built-in mapping set", name)


def _set_fingerprint(src: SetSource) -> tuple[str, str, str, str, str]:
    """A set source's identity for deduplication.

    Includes the key/value columns and match mode, not only the content hash:
    the same file read with different columns or a different match mode is a
    different effective table.

    Args:
        src: A set source.

    Returns:
        tuple[str, str, str, str, str]: ``(label, sha256, key, value, match)``.
    """
    return (src.label, src.sha256, src.key, src.value, src.match)


def mapping_set_sources(spec: MappingSpec) -> list[SetSource]:
    """Return the distinct mapping sets a spec's ``substitute`` rules declare.

    Deduplicated by :func:`_set_fingerprint` (label, hash, key/value columns and
    match mode) and kept in first-seen order, so a run summary lists each distinct
    code table — including the columns and match mode that make it a lookup — once.

    Args:
        spec: A parsed mapping.

    Returns:
        list[SetSource]: The distinct set sources, in first-seen order.
    """
    seen: set[tuple[str, str, str, str, str]] = set()
    out: list[SetSource] = []
    for rule in spec.columns.values():
        for src in rule.set_sources:
            fingerprint = _set_fingerprint(src)
            if fingerprint not in seen:
                seen.add(fingerprint)
                out.append(src)
    return out


def _parse_substitute(  # noqa: C901
    col: str, arg: Any, where: str, base_dir: str | None
) -> ColumnRule:
    """Validate a ``substitute`` directive into a :class:`ColumnRule`.

    The table comes from one of ``map`` (alias ``table``), an inline value table,
    or ``set``, an external mapping set (one or more CSV files, built-in or a
    sidecar), keyed on a stable code so it is reusable across mappings.

    Args:
        col: The output column name.
        arg: The raw ``substitute`` argument.
        where: Context for error messages.
        base_dir: Directory for relative ``file:`` sets.

    Returns:
        ColumnRule: The validated ``substitute`` rule.
    """
    if not isinstance(arg, dict):
        _fail(where, f"column '{col}': `substitute` needs `from` and `map`/`set`.")
    unknown_sub = set(arg) - _SUB_KEYS
    if unknown_sub:
        _fail(
            where, f"column '{col}': substitute unknown key '{sorted(unknown_sub)[0]}'."
        )
    # The table is given once: inline as `map` (alias `table`), or as a `set`.
    table_keys = [k for k in ("map", "table", "set") if k in arg]
    if len(table_keys) > 1:
        _fail(
            where,
            f"column '{col}': give the substitution table once, as `map` or `set`.",
        )
    if "from" not in arg or not table_keys:
        _fail(where, f"column '{col}': `substitute` needs `from` and `map`/`set`.")
    if ("key" in arg or "value" in arg) and "set" not in arg:
        _fail(where, f"column '{col}': `key`/`value` apply only to a `set`.")
    source_key = table_keys[0]
    set_sources: tuple[SetSource, ...] = ()
    if source_key == "set":
        table, set_sources = _resolve_set_table(arg, base_dir, where, col)
    else:
        if not isinstance(arg[source_key], dict):
            _fail(
                where,
                f"column '{col}': substitute `{source_key}` must be a value table.",
            )
        table = {str(k): str(v) for k, v in arg[source_key].items()}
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
    default = str(arg["default"]) if "default" in arg else None
    match = arg.get("match", "exact")
    if match not in _MATCH:
        _fail(
            where,
            f"column '{col}': substitute.match must be {'|'.join(_MATCH)}.",
        )
    return ColumnRule(
        kind="substitute",
        source=str(arg["from"]),
        table=table,
        on_missing=on_missing,
        default=default,
        match=match,
        set_sources=set_sources,
    )


def _parse_column(  # noqa: C901
    col: str, raw: Any, where: str, base_dir: str | None = None
) -> ColumnRule:
    """Validate one column directive into a :class:`ColumnRule`.

    Args:
        col: The output column name.
        raw: The raw directive mapping (e.g. ``{"copy": "Name"}``).
        where: Context for error messages.
        base_dir: Directory to resolve a ``substitute`` ``set:`` file against
            (the mapping file's own directory), or ``None``.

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
    return _parse_substitute(col, arg, where, base_dir)


def parse_mapping(raw: Any, *, where: str, base_dir: str | None = None) -> MappingSpec:
    """Validate a mapping block's own structure into a :class:`MappingSpec`.

    Args:
        raw: The mapping body (from a sidecar file or an ``inline:`` block).
        where: Context (flow, step) prefixed to every error message.
        base_dir: Directory to resolve a ``substitute`` ``set:`` file against —
            the directory of the mapping file, or the flow file for an inline
            mapping. Built-in sets need no ``base_dir``.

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
        col: _parse_column(col, spec, where, base_dir)
        for col, spec in columns_raw.items()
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
        lookup = _make_lookup(table, rule.match)
        seen = (
            source.get_column(cast(str, rule.source))
            .cast(pl.String)
            .drop_nulls()
            .unique()
            .to_list()
        )
        unmapped = sorted({v for v in seen if v != "" and lookup(v) is None})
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


def _make_lookup(table: dict[str, str], match: str) -> "Callable[[str], str | None]":
    """Build a value→mapped-value lookup for a substitution table.

    For ``exact`` this is a plain dict lookup. For ``longest_prefix`` the longest
    key that is a prefix of the value wins, which lets a hierarchical code (RGS)
    be classified by its group: ``BVorDebHad`` matches a ``BVorDeb`` key. When
    two sources supplied the same key the later one already won at merge time, so
    here only key *length* breaks ties (a longer, more specific key first).

    Args:
        table: The merged value→value lookup.
        match: ``exact`` or ``longest_prefix``.

    Returns:
        Callable[[str], str | None]: Maps a source value to its substitution, or
        ``None`` when nothing matches.
    """
    if match == "longest_prefix":
        keys = sorted(table, key=len, reverse=True)

        def prefix_lookup(value: str) -> str | None:
            for k in keys:
                if value.startswith(k):
                    return table[k]
            return None

        return prefix_lookup
    return table.get


def _substitute(
    table: dict[str, str],
    source: str,
    on_missing: str,
    default: str | None = None,
    match: str = "exact",
) -> MapperFunc:
    """Build a substitution mapper honouring ``on_missing`` and ``match``.

    Args:
        table: The value→value lookup.
        source: The source column to read.
        on_missing: ``error`` (raise), ``blank`` (empty), ``keep`` (original) or
            ``default`` (the ``default`` argument).
        default: The fallback value for ``on_missing: default``.
        match: ``exact`` or ``longest_prefix`` (see :func:`_make_lookup`).

    Returns:
        MapperFunc: The substitution mapper.
    """
    key = mapper.val(source)
    fallback = default or ""
    lookup = _make_lookup(table, match)

    def substitute_fun(line: dict[str, Any], state: dict[str, Any]) -> Any:
        raw = key(line, state)
        value = "" if raw is None else str(raw)
        hit = lookup(value)
        if hit is not None:
            return hit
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
                rule.match,
            )
    return out
