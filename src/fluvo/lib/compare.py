"""Compare an Odoo model against a spreadsheet — ``fluvo compare`` (issue #298).

The recurring client question is *"does what's in Odoo match this spreadsheet?"*.
A generic diff tool cannot answer it: it does not know that ``country_id``
**displays** ``"Netherlands"`` and **stores** ``166``, that a Dutch workbook writes
``WAAR`` where Odoo stores ``True``, or that Excel turned the account code ``007``
into ``7``. Run naively, a string comparison reports so many false differences
that the result is worse than useless.

So the diff itself is the easy part and **the normalisation is the product**. This
module is that normalisation layer plus a frame-to-frame comparator:

* :func:`compare_frames` — pure, ``DataFrame`` in / results out. No Odoo
  connection, no file I/O, so the whole trap table below is unit-testable offline.
* :func:`run_compare` — the thin connector: read the source, export the model,
  look up the field types, render.

The two sides are symmetric, so the source does not have to be a spreadsheet.
:func:`read_source_file` reads a workbook; :func:`read_source_odoo` reads a second
Odoo instance over RPC (``--against-connection``, issue #350), which is the
overlap check a migration needs — old instance against new, no intermediate file.
Same comparator either way; only the reader differs.

The traps it closes, each of which a naive ``str(a) == str(b)`` gets wrong:

===================  ===========================  ==========================
Trap                 Spreadsheet side             Odoo side
===================  ===========================  ==========================
Numerics             ``1.0``                      ``1``
Leading zeros        ``7`` (Excel ate the zeros)  ``007``
Booleans             ``WAAR`` / ``Ja`` / ``1``    ``True``
Dates                an Excel serial number       ``2024-01-05``
Datetimes            ``05-01-2024 10:00``         ``2024-01-05 10:00:00``
many2one             ``"Netherlands"``            ``166`` / ``base.nl``
Selection            the label ``"Confirmed"``    the key ``"sale"``
===================  ===========================  ==========================

Two deliberate design rules, both learned from :mod:`fluvo.lib.mangling`:

**Locale is a parameter, never a guess.** Whether the comma is a decimal or a
thousands separator changes what ``1,100`` means by three orders of magnitude, and
the failure is silent. Likewise ``05-01-2024`` is January 5th or May 1st depending
on :attr:`CompareOptions.date_order`. Callers state both.

**Read-only, by construction.** Nothing here imports the importer or the writer,
and no function opens a write path. ``compare`` may *emit* a Fluvo-loadable CSV of
the differences so that "compare, then fix" stays two explicit steps rather than
one dangerous one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl

from ..logging_config import log
from . import conf_lib
from .core import FluvoError, NullReporter, RunReporter
from .mangling import ANGLO, DUTCH, Locale

__all__ = [
    "ANGLO",
    "DUTCH",
    "CompareError",
    "CompareOptions",
    "CompareResult",
    "CompareStats",
    "FieldSpec",
    "Locale",
    "compare_frames",
    "run_compare",
]

# Excel's day 1 is 1900-01-01 but it also believes 1900 was a leap year, so the
# serial-number epoch that reproduces its arithmetic is 1899-12-30.
_EXCEL_EPOCH = datetime(1899, 12, 30)
# Excel's own ceiling: serial 2958465 is 9999-12-31. Anything above is not a date.
_EXCEL_SERIAL_MAX = 2958465

# Tokens a spreadsheet uses for a boolean, in the languages this actually meets.
# Anything outside these sets is left alone and will surface as a difference —
# guessing at an unknown token is how a comparison lies.
_TRUE_TOKENS = frozenset(
    {"1", "true", "t", "yes", "y", "waar", "ja", "j", "x", "wahr", "oui", "vrai"}
)
_FALSE_TOKENS = frozenset(
    {"", "0", "false", "f", "no", "n", "onwaar", "nee", "falsch", "non", "faux"}
)
# Odoo's RPC layer returns False for an empty value of any type; a CSV export of
# it therefore carries the literal "False". For a text field that could be real
# content, so this substitution is applied to typed kinds only.
_EMPTY_LITERALS = frozenset({"false", "none", "null"})

# Odoo field type -> the comparison kind that knows how to normalise it.
_KIND_BY_ODOO_TYPE = {
    "integer": "numeric",
    "float": "numeric",
    "monetary": "numeric",
    "boolean": "boolean",
    "date": "date",
    "datetime": "datetime",
    "selection": "selection",
    "many2one": "relation",
    "many2many": "relation",
    "one2many": "relation",
    "char": "text",
    "text": "text",
    "html": "text",
    "binary": "text",
}

# Kinds whose values are free-form enough that a spreadsheet may have silently
# turned them into a number ("007" -> 7, "1" -> 1.0). For these, two values that
# both parse as numbers and are numerically equal count as equal.
_COERCIBLE_KINDS = frozenset({"text", "relation", "selection"})

#: What Odoo itself emits: a dot decimal separator and no thousands grouping.
#: This is the default for the target side, because the locale question only
#: arises for data that passed through a spreadsheet.
ODOO_LOCALE = Locale(decimal_sep=".", thousands_sep=None)

_DATE_FORMATS = {
    "dmy": ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"),
    "mdy": ("%m-%d-%Y", "%m/%d/%Y", "%m.%d.%Y"),
    "iso": (),
}


class CompareError(FluvoError):
    """A comparison could not be set up or run.

    Part of the core error taxonomy (:class:`fluvo.lib.core.FluvoError`); it
    remains a :class:`RuntimeError` through that base, so existing handlers are
    unaffected.
    """


@dataclass(frozen=True)
class FieldSpec:
    """How one column should be normalised before it is compared.

    Attributes:
        name: The column name, identical on both frames.
        kind: One of ``text``, ``numeric``, ``boolean``, ``date``, ``datetime``,
            ``selection``, ``relation``. Unknown kinds fall back to ``text``.
        selection: For ``selection`` fields, a mapping of lower-cased label (and
            of the key itself) to the stored key, so a workbook holding the
            human-readable label compares equal to the database's key.
        id_field: For a ``relation`` field compared between two Odoo instances,
            the name of a companion column holding the record's external id
            (``country_id/id``). When both sides carry one, equality is decided
            on the id rather than the display label; see
            :attr:`CompareOptions.relation_id_match`.
        is_list: True for a many2many or one2many, whose value is a list of
            members. On the read path it is a list of raw database ids (not
            comparable across instances), so such a field is decided on external
            ids only when *every* member on both sides carries one.
    """

    name: str
    kind: str = "text"
    selection: dict[str, str] | None = None
    id_field: str | None = None
    is_list: bool = False


@dataclass(frozen=True)
class CompareOptions:
    """The decisions a comparison must not make on its own.

    Attributes:
        locale: Which of ``,`` and ``.`` is the decimal separator **on the source
            side**. Getting this wrong misreads ``1,100`` by a factor of a
            thousand, silently.
        target_locale: The same for the target side. Defaults to
            :data:`ODOO_LOCALE`, which is what an Odoo export always uses — set it
            only when the target is itself a spreadsheet.
        date_order: How to read an all-numeric date — ``dmy`` (the European
            default), ``mdy``, or ``iso`` to accept ISO dates only.
        numeric_coercion: When True (default), two text values that both parse as
            numbers and are numerically equal are treated as equal. This is what
            closes the leading-zero and ``1.0``/``1`` traps. Counted separately in
            :attr:`CompareStats.coerced_equal_cells` so it is never invisible.
        case_insensitive: Compare text and relation values ignoring case.
        float_decimals: Decimal places a numeric value is rounded to before
            comparison, absorbing float representation noise.
        datetime_granularity: ``second`` (default) or ``date`` to ignore the time
            part of a datetime field.
        leaf_name_match: When True (default), a relation field whose two sides
            differ only in the parent path of a hierarchical display name — the
            leaf after the last ``/`` is the same, e.g. ``Sales`` against
            ``Management / Sales`` — is treated as equal and counted separately in
            :attr:`CompareStats.leaf_equal_cells`, not as a difference. A genuine
            difference in the leaf (``Sales`` against ``Purchase``) is still a
            difference. Turn it off for a strict, full-label comparison.
        relation_id_match: When True (default), and only when comparing two Odoo
            instances, a relation field is decided on the record's external id
            where **both** sides carry one — so the same record read under a
            different parent path, or after a rename, is equal, and two different
            records that share a display name are a difference even though the
            labels match. A many2many is matched on the *set* of its members'
            external ids, so order and raw database ids do not matter; a synthetic
            ``__export__`` id (which names a record by database id, not stable
            identity) counts as no id. Because its raw database ids do not cross
            instances, a many2many is decided on identity only when every member
            on both sides carries a real external id; otherwise the cell is a
            difference (two empty sets stay equal). Cells rescued by an id match
            are counted in :attr:`CompareStats.id_equal_cells`. For a many2one,
            where a side has no real external id the comparison falls back to the
            display label (and :attr:`leaf_name_match`), and only there do
            identical labels stay equal.
    """

    locale: Locale = DUTCH
    target_locale: Locale = ODOO_LOCALE
    date_order: str = "dmy"
    numeric_coercion: bool = True
    case_insensitive: bool = False
    float_decimals: int = 6
    datetime_granularity: str = "second"
    leaf_name_match: bool = True
    relation_id_match: bool = True


@dataclass
class CompareStats:
    """Counts describing one comparison run."""

    source_rows: int = 0
    target_rows: int = 0
    matched_records: int = 0
    identical_records: int = 0
    differing_records: int = 0
    differing_cells: int = 0
    coerced_equal_cells: int = 0
    leaf_equal_cells: int = 0
    id_equal_cells: int = 0
    only_in_source: int = 0
    only_in_target: int = 0
    duplicate_source_keys: int = 0
    duplicate_target_keys: int = 0
    unkeyed_source_rows: int = 0
    unkeyed_target_rows: int = 0

    @property
    def clean(self) -> bool:
        """True when every row matched on both sides with no differences."""
        return (
            self.differing_records == 0
            and self.only_in_source == 0
            and self.only_in_target == 0
            and self.duplicate_source_keys == 0
            and self.duplicate_target_keys == 0
            and self.unkeyed_source_rows == 0
            and self.unkeyed_target_rows == 0
        )


@dataclass
class CompareResult:
    """The buckets a comparison produces.

    Every row of both inputs lands in exactly one bucket: nothing is silently
    dropped, which is the point of keeping the unkeyed and duplicate buckets
    rather than filtering them away.

    Attributes:
        differences: Long form — one row per differing *cell*, with the key
            columns plus ``field``, ``source_value`` and ``target_value``.
        only_in_source: Original source rows whose key is absent from the target.
        only_in_target: Original target rows whose key is absent from the source.
        duplicate_source_keys: Original source rows sharing a key with another
            source row. They cannot be compared unambiguously, so they are
            reported instead.
        duplicate_target_keys: The same, on the target side.
        unkeyed_source: Original source rows with an empty or partial key.
        unkeyed_target: The same, on the target side.
        stats: The counts.
        only_in_source_rows: The source-frame row indices behind
            ``only_in_source``. The reported frame has the external-id columns
            stripped (they are a comparison lever, not user-facing data), but
            the fix builder needs those columns to write a create's relations by
            id, so it re-reads these rows from the full source frame.
    """

    differences: pl.DataFrame
    only_in_source: pl.DataFrame
    only_in_target: pl.DataFrame
    duplicate_source_keys: pl.DataFrame
    duplicate_target_keys: pl.DataFrame
    unkeyed_source: pl.DataFrame
    unkeyed_target: pl.DataFrame
    stats: CompareStats = field(default_factory=CompareStats)
    only_in_source_rows: list[int] = field(default_factory=list)


# --------------------------------------------------------------------------
# Normalisation expressions
# --------------------------------------------------------------------------


def _raw(column: str) -> pl.Expr:
    """Read a column as a trimmed string, whatever its incoming dtype."""
    return pl.col(column).cast(pl.String, strict=False).str.strip_chars()


def _blank_typed(expr: pl.Expr) -> pl.Expr:
    """Map Odoo's empty markers (``False``/``None``/``null``) to the "" sentinel."""
    low = expr.str.to_lowercase()
    return (
        pl.when(expr.is_null() | low.is_in(list(_EMPTY_LITERALS)))
        .then(pl.lit(""))
        .otherwise(expr)
    )


def _numeric(expr: pl.Expr, options: CompareOptions) -> pl.Expr:
    """Parse a locale-formatted numeric string into a Float64 (null if it isn't one).

    The thousands separator is only stripped when the value is **actually
    grouped** -- ``1.234.567,89`` in Dutch, not ``1.0``. A spreadsheet cell that
    held a real number comes back from the reader as the Python repr ``1.0``
    whatever the workbook's locale, so blindly deleting every dot would read it
    as ten.

    Args:
        expr: A trimmed string expression.
        options: Supplies the locale.

    Returns:
        pl.Expr: A Float64 expression, null where the value is not a number.
    """
    cleaned = expr.str.replace_all(r"[\s\u00a0]", "")
    decimal_sep = options.locale.decimal_sep
    thousands_sep = options.locale.thousands_sep

    def _as_point(value: pl.Expr) -> pl.Expr:
        if decimal_sep == ".":
            return value
        return value.str.replace_all(decimal_sep, ".", literal=True)

    plain = _as_point(cleaned)
    if not thousands_sep:
        return plain.cast(pl.Float64, strict=False)
    group = re.escape(thousands_sep)
    point = re.escape(decimal_sep)
    is_grouped = cleaned.str.contains(
        rf"^[+-]?\d{{1,3}}({group}\d{{3}})+({point}\d+)?$"
    )
    ungrouped = _as_point(cleaned.str.replace_all(thousands_sep, "", literal=True))
    return (
        pl.when(is_grouped)
        .then(ungrouped)
        .otherwise(plain)
        .cast(pl.Float64, strict=False)
    )


def _numeric_canonical(expr: pl.Expr, options: CompareOptions) -> pl.Expr:
    """Canonical string for a number: rounded, with no trailing zeros ("1.0" -> "1").

    Args:
        expr: A trimmed string expression.
        options: Locale and rounding settings.

    Returns:
        pl.Expr: The canonical form, or null when the value is not numeric.
    """
    rounded = _numeric(expr, options).round(options.float_decimals)
    text = rounded.cast(pl.String, strict=False)
    # 1.0 -> 1, 1.2300 -> 1.23. Trim the fractional tail, then a bare ".".
    trimmed = text.str.replace(r"(\.\d*?)0+$", "${1}").str.replace(r"\.$", "")
    return pl.when(rounded.is_null()).then(None).otherwise(trimmed)


def _boolean_canonical(expr: pl.Expr) -> pl.Expr:
    """Canonical "1"/"0" for any known boolean token; unknown tokens pass through."""
    low = expr.fill_null("").str.to_lowercase()
    return (
        pl.when(low.is_in(list(_TRUE_TOKENS)))
        .then(pl.lit("1"))
        .when(low.is_in(list(_FALSE_TOKENS)))
        .then(pl.lit("0"))
        .otherwise(low)
    )


def _excel_serial(expr: pl.Expr) -> pl.Expr:
    """Read an Excel serial number as a datetime, or null when it is not one."""
    num = expr.cast(pl.Float64, strict=False)
    days = num.floor()
    seconds = ((num - days) * 86400).round(0).cast(pl.Int64, strict=False)
    moment = (
        pl.lit(_EXCEL_EPOCH, dtype=pl.Datetime("us"))
        + pl.duration(days=days.cast(pl.Int64, strict=False))
        + pl.duration(seconds=seconds)
    )
    valid = num.is_not_null() & (num >= 1) & (num <= _EXCEL_SERIAL_MAX)
    return pl.when(valid).then(moment).otherwise(None)


def _parsed_moment(expr: pl.Expr, options: CompareOptions) -> pl.Expr:
    """Parse a date/datetime written in any of the shapes these two sides use.

    Args:
        expr: A trimmed string expression.
        options: Supplies ``date_order`` for all-numeric dates.

    Returns:
        pl.Expr: A Datetime expression, null where nothing parsed.
    """
    # The ISO prefix covers "2024-01-05", "2024-01-05 10:00:00" and the "T" form
    # in one step, including fractional seconds Odoo sometimes emits.
    iso_date = expr.str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False)
    iso_time = (
        expr.str.replace("T", " ", literal=True)
        .str.slice(0, 19)
        .str.to_datetime("%Y-%m-%d %H:%M:%S", strict=False, time_unit="us")
    )
    candidates = [iso_time, iso_date.cast(pl.Datetime("us"))]
    for fmt in _DATE_FORMATS.get(options.date_order, ()):
        candidates.append(
            expr.str.to_datetime(f"{fmt} %H:%M:%S", strict=False, time_unit="us")
        )
        candidates.append(
            expr.str.to_datetime(f"{fmt} %H:%M", strict=False, time_unit="us")
        )
        candidates.append(expr.str.to_date(fmt, strict=False).cast(pl.Datetime("us")))
    candidates.append(_excel_serial(expr))
    return pl.coalesce(candidates)


def _moment_canonical(
    expr: pl.Expr, options: CompareOptions, *, with_time: bool
) -> pl.Expr:
    """Canonical ISO form for a date or datetime, falling back to the raw string.

    An unparseable value keeps its raw text rather than becoming null, so a
    genuinely malformed cell shows up as a difference instead of quietly matching
    another malformed cell.

    Args:
        expr: A trimmed string expression.
        options: Date order and datetime granularity.
        with_time: Include the time part.

    Returns:
        pl.Expr: The canonical string.
    """
    moment = _parsed_moment(expr, options)
    fmt = (
        "%Y-%m-%d %H:%M:%S"
        if with_time and options.datetime_granularity != "date"
        else "%Y-%m-%d"
    )
    return pl.coalesce([moment.dt.strftime(fmt), _blank_typed(expr)])


def _text_canonical(expr: pl.Expr, options: CompareOptions) -> pl.Expr:
    """Canonical text: a many2one tuple reduced to its label, optionally casefolded."""
    # An RPC many2one arrives as "(166, 'Netherlands')" once stringified; compare
    # on the label, which is what the workbook holds.
    label = expr.str.extract(r"^\(\s*\d+\s*,\s*['\"](.*)['\"]\s*\)$", 1)
    value = pl.coalesce([label, expr]).fill_null("")
    return value.str.to_lowercase() if options.case_insensitive else value


def _selection_canonical(
    expr: pl.Expr, spec: FieldSpec, options: CompareOptions
) -> pl.Expr:
    """Map a selection label to its stored key; keys and unknown labels pass through."""
    low = expr.fill_null("").str.to_lowercase()
    if not spec.selection:
        return _text_canonical(expr, options)
    mapped = low.replace_strict(
        dict(spec.selection), default=None, return_dtype=pl.String
    )
    return pl.coalesce([mapped, low])


def _key_canonical(expr: pl.Expr, spec: FieldSpec, options: CompareOptions) -> pl.Expr:
    """Canonical form for a *key* column.

    Keys get one extra repair the compared fields do not: an all-digit key that
    lost its leading zeros to a spreadsheet (``007`` -> ``7``) is de-zeroed on both
    sides, because account codes, postcodes and SKUs are exactly what people key
    on. It is deliberately narrower than the numeric coercion used for field
    values -- parsing the key as a number would make a text key containing a comma
    normalise differently on each side, and a key that fails to join is a far
    worse outcome than a value that reads as different.

    Args:
        expr: A trimmed string expression.
        spec: The key field's comparison kind.
        options: Comparison settings.

    Returns:
        pl.Expr: The canonical key part.
    """
    canonical = _canonical(expr, spec, options).fill_null("")
    if not options.numeric_coercion or spec.kind not in _COERCIBLE_KINDS:
        return canonical
    return (
        pl.when(canonical.str.contains(r"^0+\d+$"))
        .then(canonical.str.replace(r"^0+", ""))
        .otherwise(canonical)
    )


def _canonical(expr: pl.Expr, spec: FieldSpec, options: CompareOptions) -> pl.Expr:
    """Build the canonical-string expression for one field spec.

    Args:
        expr: A trimmed string expression for the column.
        spec: The field's comparison kind.
        options: Locale and comparison settings.

    Returns:
        pl.Expr: A non-null Utf8 expression; "" is the empty sentinel.
    """
    if spec.kind == "numeric":
        # Odoo has no "unset" number: an empty integer or float reads back as 0,
        # so an empty cell and a 0 are the same value and must not differ.
        blank = _blank_typed(expr)
        fallback = pl.when(blank == "").then(pl.lit("0")).otherwise(blank)
        return pl.coalesce([_numeric_canonical(expr, options), fallback])
    if spec.kind == "boolean":
        return _boolean_canonical(expr)
    if spec.kind == "date":
        return _moment_canonical(expr, options, with_time=False)
    if spec.kind == "datetime":
        return _moment_canonical(expr, options, with_time=True)
    if spec.kind == "selection":
        return _selection_canonical(expr, spec, options)
    return _text_canonical(expr, options)


# --------------------------------------------------------------------------
# Frame preparation and comparison
# --------------------------------------------------------------------------

_KEY_SEP = "\x1f"


def _require_columns(df: pl.DataFrame, names: list[str], side: str) -> None:
    """Raise a clear error naming every column the frame is missing.

    Args:
        df: The frame to check.
        names: Columns that must exist.
        side: ``source`` or ``target``, for the message.

    Raises:
        CompareError: If any column is absent.
    """
    missing = [n for n in names if n not in df.columns]
    if missing:
        raise CompareError(
            f"The {side} data has no column(s) {missing}. "
            f"It has: {sorted(df.columns)}. "
            "Use --map to pair a differently-named spreadsheet column with an "
            "Odoo field."
        )


def _prepare(
    df: pl.DataFrame,
    specs: list[FieldSpec],
    key_specs: list[FieldSpec],
    options: CompareOptions,
    side: str,
) -> pl.DataFrame:
    """Reduce one frame to its comparison columns, prefixed per side.

    Args:
        df: The original frame.
        specs: Fields to compare.
        key_specs: Fields forming the match key.
        options: Comparison settings.
        side: ``s`` or ``t``; used as the column prefix.

    Returns:
        pl.DataFrame: ``__key``, ``__keyed``, ``{side}_row`` (index into ``df``),
        the canonical key parts, and per field the raw, canonical and (where the
        kind is coercible) numeric-canonical columns.
    """
    exprs: list[pl.Expr] = [
        pl.int_range(pl.len(), dtype=pl.UInt32).alias(f"{side}_row")
    ]

    key_parts: list[pl.Expr] = []
    key_filled: list[pl.Expr] = []
    for j, spec in enumerate(key_specs):
        raw_key = _raw(spec.name)
        canonical = _key_canonical(raw_key, spec, options)
        exprs.append(canonical.alias(f"__k{j}"))
        exprs.append(raw_key.fill_null("").alias(f"{side}_k{j}"))
        key_parts.append(canonical)
        # Whether a key is present is judged on the raw cell, never the canonical
        # one: an empty numeric canonicalises to "0", which is a value, not a key.
        key_filled.append(raw_key.fill_null("") != "")

    for i, spec in enumerate(specs):
        raw = _raw(spec.name)
        exprs.append(raw.alias(f"{side}_r{i}"))
        exprs.append(_canonical(raw, spec, options).fill_null("").alias(f"{side}_n{i}"))
        if options.numeric_coercion and spec.kind in _COERCIBLE_KINDS:
            exprs.append(_numeric_canonical(raw, options).alias(f"{side}_m{i}"))
        if spec.id_field is not None:
            # The record's external id, for deciding a relation on identity rather
            # than on its display label. Present on both frames for an Odoo-vs-Odoo
            # comparison; empty where the record has no stored external id.
            exprs.append(
                _raw(spec.id_field)
                .fill_null("")
                .str.strip_chars()
                .alias(f"{side}_x{i}")
            )

    exprs += [filled.alias(f"__kf{j}") for j, filled in enumerate(key_filled)]
    prepared = df.select(exprs)
    key_cols = [f"__k{j}" for j in range(len(key_specs))]
    filled_cols = [f"__kf{j}" for j in range(len(key_specs))]
    return prepared.with_columns(
        pl.concat_str([pl.col(c) for c in key_cols], separator=_KEY_SEP).alias("__key"),
        pl.all_horizontal([pl.col(c) for c in filled_cols]).alias("__keyed"),
    ).drop(filled_cols)


def _split_keys(
    prepared: pl.DataFrame, side: str
) -> tuple[pl.DataFrame, list[int], list[int]]:
    """Separate the uniquely-keyed rows from the unkeyed and duplicated ones.

    Args:
        prepared: Output of :func:`_prepare`.
        side: ``s`` or ``t``.

    Returns:
        tuple[pl.DataFrame, list[int], list[int]]: ``(unique_rows,
        unkeyed_row_indices, duplicate_row_indices)``.
    """
    unkeyed = prepared.filter(~pl.col("__keyed"))
    keyed = prepared.filter(pl.col("__keyed"))
    counts = keyed.group_by("__key").len()
    dup_keys = counts.filter(pl.col("len") > 1).select("__key")
    duplicated = keyed.join(dup_keys, on="__key", how="semi")
    unique = keyed.join(dup_keys, on="__key", how="anti")
    return (
        unique,
        unkeyed[f"{side}_row"].to_list(),
        duplicated[f"{side}_row"].to_list(),
    )


def _leaf(col: str) -> pl.Expr:
    """The last ``/``-separated segment of a hierarchical display name, trimmed.

    ``"Management / Sales"`` -> ``"sales"`` (already lower-cased upstream when the
    comparison is case-insensitive). A name with no ``/`` is its own leaf.

    Args:
        col: The normalised column to read.

    Returns:
        pl.Expr: The trimmed leaf segment.
    """
    return pl.col(col).str.split("/").list.last().str.strip_chars()


_PATH_SEP = "\x1f"
"""Sentinel joining the segments of a canonical path (never occurs in data)."""

_EXPORT_ID_PREFIX = "__export__."
"""Prefix of the synthetic ids Odoo's ``export_data`` mints; not stable identity."""


def _id_multiset(col: str) -> pl.Expr:
    """Canonicalise an external-id cell to a sorted, de-duplicated set of real ids.

    A many2many arrives as a comma-joined list of external ids; a many2one is a
    single id. Splitting, dropping blanks and the synthetic ``__export__`` ids
    (which name a record by its database id, not stable identity across two
    instances), de-duplicating and sorting yields a set on which order and
    raw database-id differences no longer matter: two sides are equal when their
    real external ids match, and a lone many2one is simply a one-element set.

    Args:
        col: The external-id column to read.

    Returns:
        pl.Expr: The sorted, de-duplicated list of real external ids.
    """
    element = pl.element().str.strip_chars()
    return (
        pl.col(col)
        .str.split(",")
        .list.eval(
            element.filter(
                (element != "") & ~element.str.starts_with(_EXPORT_ID_PREFIX)
            )
        )
        .list.unique()
        .list.sort()
    )


def _member_count(col: str) -> pl.Expr:
    """Count the members of a comma-joined list cell (a many2many's raw db ids).

    Compared with the real-external-id count from :func:`_id_multiset`, this says
    whether *every* member carries an external id: only then can a many2many be
    decided on identity rather than on database ids that do not cross instances.

    Args:
        col: The normalised list column to read.

    Returns:
        pl.Expr: The number of non-empty members.
    """
    element = pl.element().str.strip_chars()
    return (
        pl.col(col).str.split(",").list.eval(element.filter(element != "")).list.len()
    )


def _canonical_path(col: str) -> pl.Expr:
    """A hierarchical name with every segment trimmed and joined by a sentinel.

    ``"EMEA / Management / Sales"`` becomes its three segments trimmed and joined
    by a sentinel that never occurs in data. The sentinel makes a
    segment-boundary-aware suffix test possible: one path is a rooted suffix of
    another exactly when the longer canonical string ends with
    ``sentinel + shorter``.

    Args:
        col: The normalised column to read.

    Returns:
        pl.Expr: The sentinel-joined canonical path.
    """
    return (
        pl.col(col)
        .str.split("/")
        .list.eval(pl.element().str.strip_chars())
        .list.join(_PATH_SEP)
    )


def _equality_exprs(
    specs: list[FieldSpec], options: CompareOptions
) -> tuple[list[pl.Expr], list[pl.Expr], list[pl.Expr], list[pl.Expr]]:
    """Build the per-field "equal", "coerced", "leaf" and "external-id" tests.

    Args:
        specs: Fields being compared.
        options: Comparison settings.

    Returns:
        tuple[list[pl.Expr], list[pl.Expr], list[pl.Expr], list[pl.Expr]]:
        ``(equal_exprs, coerced_exprs, leaf_exprs, id_exprs)``, one entry per
        field. ``equal`` already folds in coercion, leaf-name and external-id
        equality, so none of those is a difference; ``coerced``, ``leaf`` and
        ``id`` flag *why* a non-exact cell is equal, for the separate statistics.
        A cell is counted under at most one of the three.
    """
    equal: list[pl.Expr] = []
    coerced: list[pl.Expr] = []
    leaf: list[pl.Expr] = []
    id_eq: list[pl.Expr] = []
    for i, spec in enumerate(specs):
        exact = pl.col(f"s_n{i}") == pl.col(f"t_n{i}")
        this_equal = exact
        this_coerced: pl.Expr = pl.lit(value=False)
        this_leaf: pl.Expr = pl.lit(value=False)
        this_id: pl.Expr = pl.lit(value=False)
        if options.numeric_coercion and spec.kind in _COERCIBLE_KINDS:
            numeric_equal = (
                pl.col(f"s_m{i}").is_not_null()
                & pl.col(f"t_m{i}").is_not_null()
                & (pl.col(f"s_m{i}") == pl.col(f"t_m{i}"))
            )
            this_equal = this_equal | numeric_equal
            this_coerced = ~exact & numeric_equal
        if spec.kind == "relation":
            # Only single relations: a many2many arrives as a comma-separated list
            # of labels, where a leaf split or an id match would be meaningless. A
            # many2one whose label legitimately contains a comma is conservatively
            # treated as a list and left to the exact comparison — a missed match,
            # never a false equal.
            single = ~pl.col(f"s_n{i}").str.contains(",", literal=True) & ~pl.col(
                f"t_n{i}"
            ).str.contains(",", literal=True)
            # A leaf match holds only when one label is a *rooted suffix* of the
            # other: a bare ``Sales`` matches ``Management / Sales``, and
            # ``Management / Sales`` matches ``EMEA / Management / Sales``. Two full
            # paths that merely share a last segment (``INV/.../00001`` vs
            # ``BILL/.../00001``, ``WH/Stock`` vs ``WH2/Stock``) are NOT equal. The
            # sentinel prefix forces the suffix onto a segment boundary; the ``==``
            # arm rescues the same path written with different spacing.
            canon_s = _canonical_path(f"s_n{i}")
            canon_t = _canonical_path(f"t_n{i}")
            sep = pl.lit(_PATH_SEP)
            rooted_suffix = (
                (canon_s == canon_t)
                | canon_t.str.ends_with(sep + canon_s)
                | canon_s.str.ends_with(sep + canon_t)
            )
            leaf_equal = single & rooted_suffix & (_leaf(f"s_n{i}") != "")
            if not options.leaf_name_match:
                leaf_equal = pl.lit(value=False)

            if options.relation_id_match and spec.id_field is not None:
                # Two Odoo instances: the external id is authoritative. Ids are
                # compared as a set (see :func:`_id_multiset`), so order and raw
                # database ids do not matter and a synthetic ``__export__`` id
                # counts as no id.
                s_ids = _id_multiset(f"s_x{i}")
                t_ids = _id_multiset(f"t_x{i}")
                id_equal = s_ids.list.join(_PATH_SEP) == t_ids.list.join(_PATH_SEP)
                if spec.is_list:
                    # A many2many comes back as raw database ids, which never line
                    # up across instances, so it can be decided only when *every*
                    # member on both sides carries a real external id — a single
                    # member without one makes the whole set untrustworthy. Two
                    # empty sets are equal; otherwise, lacking full ids, the cell
                    # is a difference rather than a guess from the database ids.
                    s_total = _member_count(f"s_n{i}")
                    t_total = _member_count(f"t_n{i}")
                    both_empty = (s_total == 0) & (t_total == 0)
                    fully = (
                        (s_ids.list.len() == s_total)
                        & (t_ids.list.len() == t_total)
                        & (s_total > 0)
                        & (t_total > 0)
                    )
                    this_equal = both_empty | (fully & id_equal)
                    this_id = fully & id_equal
                    this_leaf = pl.lit(value=False)
                else:
                    # A many2one carries a display label, so where a side has no
                    # real id the comparison still falls back to that label (and
                    # leaf) — which is also where a label with a comma lands. Equal
                    # ids rescue the same record under a renamed or re-parented
                    # label; differing ids make it a difference even when the
                    # labels match.
                    both_id = (s_ids.list.len() > 0) & (t_ids.list.len() > 0)
                    label_equal = this_equal | leaf_equal
                    this_equal = pl.when(both_id).then(id_equal).otherwise(label_equal)
                    this_id = both_id & ~exact & id_equal
                    this_leaf = ~both_id & ~exact & leaf_equal
            else:
                this_equal = this_equal | leaf_equal
                this_leaf = ~exact & leaf_equal
        # Each "why equal" flag counts only cells the comparison equates, and at
        # most one of the three: external id takes precedence over leaf name, and
        # leaf over numeric coercion, so a cell equal on its id is not also tallied
        # as a coincidental numeric or leaf match.
        this_id = this_id & this_equal
        this_leaf = this_leaf & this_equal & ~this_id
        this_coerced = this_coerced & this_equal & ~this_id & ~this_leaf
        equal.append(this_equal)
        coerced.append(this_coerced)
        leaf.append(this_leaf)
        id_eq.append(this_id)
    return equal, coerced, leaf, id_eq


def _build_differences(
    matched: pl.DataFrame,
    specs: list[FieldSpec],
    key_names: list[str],
    equal: list[pl.Expr],
) -> pl.DataFrame:
    """Melt the per-field mismatches into one long frame.

    Args:
        matched: The joined, uniquely-keyed rows.
        specs: Fields being compared.
        key_names: Display names of the key columns.
        equal: Per-field equality expressions.

    Returns:
        pl.DataFrame: Key columns plus ``field``, the two raw values, the two
        normalised values actually compared (so a disputed result can be
        explained), and ``target_row`` / ``source_row`` -- the 0-based rows of
        the record in each frame, which is how a fix file finds its external id
        and its source values again.
    """
    schema: dict[str, Any] = {name: pl.String for name in key_names}
    schema |= {
        "field": pl.String,
        "source_value": pl.String,
        "target_value": pl.String,
        "source_normalised": pl.String,
        "target_normalised": pl.String,
        "target_row": pl.UInt32,
        "source_row": pl.UInt32,
    }
    parts: list[pl.DataFrame] = []
    for i, spec in enumerate(specs):
        hits = matched.filter(~equal[i])
        if hits.is_empty():
            continue
        source_value: pl.Expr = pl.col(f"s_r{i}")
        target_value: pl.Expr = pl.col(f"t_r{i}")
        if spec.id_field is not None:
            # A relation can differ on identity while its labels read the same
            # (two distinct records both shown as "Sales"). Reported as the bare
            # labels that is a baffling "Sales -> Sales"; so where the labels match
            # and an external id is present, show the id that actually differs.
            same_label = pl.col(f"s_r{i}") == pl.col(f"t_r{i}")
            s_id, t_id = pl.col(f"s_x{i}"), pl.col(f"t_x{i}")
            source_value = (
                pl.when(same_label & (s_id.fill_null("") != ""))
                .then(pl.col(f"s_r{i}") + pl.lit(" [") + s_id + pl.lit("]"))
                .otherwise(pl.col(f"s_r{i}"))
            )
            target_value = (
                pl.when(same_label & (t_id.fill_null("") != ""))
                .then(pl.col(f"t_r{i}") + pl.lit(" [") + t_id + pl.lit("]"))
                .otherwise(pl.col(f"t_r{i}"))
            )
        parts.append(
            hits.select(
                *[pl.col(f"s_k{j}").alias(name) for j, name in enumerate(key_names)],
                pl.lit(spec.name).alias("field"),
                source_value.alias("source_value"),
                target_value.alias("target_value"),
                pl.col(f"s_n{i}").alias("source_normalised"),
                pl.col(f"t_n{i}").alias("target_normalised"),
                pl.col("t_row").alias("target_row"),
                pl.col("s_row").alias("source_row"),
            )
        )
    if not parts:
        return pl.DataFrame(schema=schema)
    return pl.concat(parts, how="vertical")


def compare_frames(
    source: pl.DataFrame,
    target: pl.DataFrame,
    *,
    key: list[str] | str,
    fields: list[FieldSpec] | list[str],
    key_specs: list[FieldSpec] | None = None,
    options: CompareOptions | None = None,
) -> CompareResult:
    """Compare two frames on a business key, with Odoo-aware normalisation.

    Pure: no connection, no I/O. ``source`` is conventionally the spreadsheet and
    ``target`` the Odoo export, but the comparison is symmetric, which is what
    makes an Odoo-to-Odoo comparison a later change of caller rather than of
    engine.

    Args:
        source: The left frame (typically the workbook).
        target: The right frame (typically the Odoo export).
        key: Column name, or list of names, forming the match key. A composite key
            matches only when every part is non-empty on both sides.
        fields: Fields to compare, as :class:`FieldSpec` objects or bare names
            (which default to ``text``).
        key_specs: Optional normalisation specs for the key columns themselves, so
            a key mangled by Excel still matches. Defaults to ``text``.
        options: Locale and comparison settings. Defaults to
            :class:`CompareOptions` (Dutch locale, day-month-year, coercion on).

    Returns:
        CompareResult: The buckets and the counts.

    Raises:
        CompareError: If a key or compared column is missing from either frame.
    """
    options = options or CompareOptions()
    key_names = [key] if isinstance(key, str) else list(key)
    if not key_names:
        raise CompareError("A comparison needs at least one --key column.")
    specs = [FieldSpec(f) if isinstance(f, str) else f for f in fields]
    ks = key_specs or [FieldSpec(name) for name in key_names]

    # An external-id column is optional: a relation falls back to its label where
    # the id is missing. Drop the ``id_field`` from any spec whose column is not
    # on both frames, so a partial id export cannot crash the preparation.
    both_cols = set(source.columns) & set(target.columns)
    specs = [
        replace(spec, id_field=None)
        if spec.id_field is not None and spec.id_field not in both_cols
        else spec
        for spec in specs
    ]

    needed = key_names + [s.name for s in specs]
    _require_columns(source, needed, "source")
    _require_columns(target, needed, "target")

    src = _prepare(source, specs, ks, options, "s")
    tgt = _prepare(
        target, specs, ks, replace(options, locale=options.target_locale), "t"
    )
    src_unique, src_unkeyed, src_dup = _split_keys(src, "s")
    tgt_unique, tgt_unkeyed, tgt_dup = _split_keys(tgt, "t")

    joined = src_unique.drop("__keyed").join(
        tgt_unique.drop("__keyed", *[f"__k{j}" for j in range(len(ks))]),
        on="__key",
        how="full",
        coalesce=True,
    )
    only_source = joined.filter(pl.col("t_row").is_null())["s_row"].to_list()
    only_target = joined.filter(pl.col("s_row").is_null())["t_row"].to_list()
    matched = joined.filter(
        pl.col("s_row").is_not_null() & pl.col("t_row").is_not_null()
    )

    equal, coerced, leaf, id_eq = _equality_exprs(specs, options)
    stats = CompareStats(
        source_rows=source.height,
        target_rows=target.height,
        matched_records=matched.height,
        only_in_source=len(only_source),
        only_in_target=len(only_target),
        duplicate_source_keys=len(src_dup),
        duplicate_target_keys=len(tgt_dup),
        unkeyed_source_rows=len(src_unkeyed),
        unkeyed_target_rows=len(tgt_unkeyed),
    )
    if specs and matched.height:
        flags = matched.select(
            pl.any_horizontal([~e for e in equal]).alias("__differs"),
            pl.sum_horizontal([(~e).cast(pl.Int64) for e in equal]).alias("__cells"),
            pl.sum_horizontal([c.cast(pl.Int64) for c in coerced]).alias("__coerced"),
            pl.sum_horizontal([lf.cast(pl.Int64) for lf in leaf]).alias("__leaf"),
            pl.sum_horizontal([x.cast(pl.Int64) for x in id_eq]).alias("__id"),
        )
        stats.differing_records = int(flags["__differs"].sum())
        stats.differing_cells = int(flags["__cells"].sum())
        stats.coerced_equal_cells = int(flags["__coerced"].sum())
        stats.leaf_equal_cells = int(flags["__leaf"].sum())
        stats.id_equal_cells = int(flags["__id"].sum())
    stats.identical_records = stats.matched_records - stats.differing_records

    differences = _build_differences(matched, specs, key_names, equal)
    # The external-id columns are a comparison lever, not user-facing data, so
    # keep them out of the reported row sets and the JSON.
    id_cols = [s.id_field for s in specs if s.id_field is not None]

    def _shown(df: pl.DataFrame, rows: list[int]) -> pl.DataFrame:
        return df[rows].drop(id_cols, strict=False)

    return CompareResult(
        differences=differences,
        only_in_source=_shown(source, only_source),
        only_in_target=_shown(target, only_target),
        duplicate_source_keys=_shown(source, src_dup),
        duplicate_target_keys=_shown(target, tgt_dup),
        unkeyed_source=_shown(source, src_unkeyed),
        unkeyed_target=_shown(target, tgt_unkeyed),
        stats=stats,
        only_in_source_rows=only_source,
    )


# --------------------------------------------------------------------------
# Odoo-side metadata
# --------------------------------------------------------------------------


def build_field_specs(
    names: list[str], odoo_fields: dict[str, Any], *, lang_labels: bool = True
) -> list[FieldSpec]:
    """Turn ``fields_get`` metadata into comparison specs.

    Args:
        names: The field specifiers being compared, in Fluvo's export syntax
            (``name``, ``country_id/id``, ``country_id/.id``).
        odoo_fields: ``fields_get()`` output for the model.
        lang_labels: Include the selection labels, so a workbook holding the
            label matches the database's key.

    Returns:
        list[FieldSpec]: One spec per name, defaulting to ``text`` for a field the
        model does not declare (a computed column added by the consultant, say).
    """
    specs: list[FieldSpec] = []
    for name in names:
        base = name.split("/")[0]
        meta = odoo_fields.get(base, {})
        odoo_type = str(meta.get("type", ""))
        kind = _KIND_BY_ODOO_TYPE.get(odoo_type, "text")
        is_list = odoo_type in ("many2many", "one2many")
        # "country_id/id" exports an external id, not a label: compare as text.
        if "/" in name:
            kind = "text"
        selection = None
        if kind == "selection" and lang_labels:
            selection = {}
            for entry in meta.get("selection") or []:
                if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                    continue
                key, label = str(entry[0]), str(entry[1])
                selection[key.lower()] = key
                selection[label.lower()] = key
        specs.append(
            FieldSpec(
                name=name, kind=kind, selection=selection or None, is_list=is_list
            )
        )
    return specs


def _connect(config: str | dict[str, Any]) -> Any:
    """Open an Odoo connection from a config path or dict."""
    if isinstance(config, dict):
        return conf_lib.get_connection_from_dict(config)
    return conf_lib.get_connection_from_config(config_file=config)


def read_source_file(
    path: str, *, delimiter: str = ";", sheet: str | None = None
) -> pl.DataFrame:
    """Read a workbook or CSV with every column as text.

    Reading as text matters: letting a CSV reader infer types would re-apply the
    very mangling this module exists to see through (``007`` becoming ``7`` a
    second time).

    Args:
        path: Path to a ``.xlsx``/``.xls``/``.xlsm`` workbook, or a delimited file.
        delimiter: Field separator for the delimited case.
        sheet: Worksheet name; defaults to the first sheet.

    Returns:
        pl.DataFrame: All columns as ``String``.

    Raises:
        CompareError: If an Excel file is given but the ``excel`` extra is not
            installed, or the file cannot be read.
    """
    lowered = path.lower()
    try:
        if lowered.endswith(".ods"):
            frame = pl.read_ods(path, sheet_name=sheet, infer_schema_length=0)
        elif lowered.endswith((".xlsx", ".xlsm", ".xls")):
            frame = pl.read_excel(path, sheet_name=sheet, infer_schema_length=0)
        else:
            frame = pl.read_csv(
                path,
                separator=delimiter,
                infer_schema_length=0,
                truncate_ragged_lines=True,
            )
    except (ImportError, ModuleNotFoundError) as exc:
        raise CompareError(
            f"Reading '{path}' needs the spreadsheet extra. "
            "Install it with: pip install 'fluvo[excel]'"
        ) from exc
    except Exception as exc:
        raise CompareError(f"Could not read '{path}': {exc}") from exc
    typed: pl.DataFrame = frame
    return typed.select(pl.all().cast(pl.String, strict=False))


def _export_frame(
    config: str | dict[str, Any],
    model: str,
    fields: list[str],
    *,
    domain: list[Any] | None = None,
    context: dict[str, Any] | None = None,
    side: str = "Odoo",
) -> pl.DataFrame:
    """Export one Odoo model into an all-text frame.

    Everything is cast to ``String`` because the comparator canonicalises text:
    the typed values :func:`~fluvo.dataframe.export_dataframe` returns would make
    each kind need its own code path for no gain.

    Args:
        config: A connection config file path, or a config dict.
        model: The Odoo model to export.
        fields: Field specifiers, in Fluvo's export syntax.
        domain: An Odoo search domain.
        context: An Odoo context.
        side: Named in the error message, so a failure says *which* Odoo failed.

    Returns:
        pl.DataFrame: All columns as ``String``.

    Raises:
        CompareError: If the export fails.
    """
    from ..dataframe import FluvoError, export_dataframe

    try:
        frame = export_dataframe(
            config, model, fields, domain=domain or [], context=context or {}
        )
    except FluvoError as exc:
        raise CompareError(f"{side}: {exc}") from exc
    return frame.select(pl.all().cast(pl.String, strict=False))


def read_source_odoo(
    config: str | dict[str, Any],
    model: str,
    fields: list[str],
    *,
    domain: list[Any] | None = None,
    context: dict[str, Any] | None = None,
) -> pl.DataFrame:
    """Read the comparison's source side from a second Odoo instance.

    The spreadsheet adapter's counterpart (issue #350). Comparing two live
    instances was always possible — ``fluvo export`` one side, then compare the
    file — and this only removes the intermediate file.

    One thing it is **not** is a locale question. Odoo writes dot decimals and ISO
    dates whatever the user's language, so a caller comparing two Odoo instances
    wants :data:`ODOO_LOCALE` on *both* sides; :func:`run_compare` sets that.

    A failing export propagates :exc:`CompareError` from :func:`_export_frame`,
    naming the source side so it is clear which of the two instances failed.

    Args:
        config: Connection config path or dict for the **source** instance.
        model: The model to read, same name as on the target.
        fields: The key and compared field specifiers.
        domain: An Odoo search domain limiting the source records.
        context: An Odoo context for the source read.

    Returns:
        pl.DataFrame: All columns as ``String``.
    """
    fields = list(dict.fromkeys(fields))
    # A compare only reads the source, so it must never fall to Odoo's
    # ``export_data``: with an ``id`` (e.g. ``--key id``) or a ``field/id`` in the
    # header, ``export_data`` *creates and stores* ``__export__`` ids in the
    # source's ir.model.data, which is usually production. Requesting ``.id``
    # forces the read path, which enriches any external id read-only; it is a mode
    # lever only and is dropped again. Display sub-fields that cannot ride the read
    # path are refused up front by :func:`run_compare`, so the lever is always
    # safe to add here.
    added_id = ".id" not in fields
    frame = _export_frame(
        config,
        model,
        [*fields, ".id"] if added_id else fields,
        domain=domain,
        context=context,
        side="source Odoo",
    )
    if added_id and ".id" in frame.columns:
        frame = frame.drop(".id")
    return frame


def apply_company_map(
    df: pl.DataFrame,
    mapping: dict[str, str],
    model: str,
    odoo_fields: dict[str, Any],
) -> pl.DataFrame:
    """Rename companies in the source before matching (#430).

    Records match across databases by the *label* of their company, so when a
    company is named differently on each side (``Prod Co`` / ``Test Co``) its
    records would all look missing. This rewrites, in the source frame, every
    column that refers to a company -- many2one and many2many fields related to
    ``res.company`` -- and, when comparing ``res.company`` itself, its ``name``.
    Fix files then carry the target's company names.

    A many2one may arrive as ``(3, 'Prod Co')``; it is reduced to its label
    first. A many2many is a comma-separated list of labels.

    Args:
        df: The source frame.
        mapping: Source company name -> target company name.
        model: The compared model.
        odoo_fields: The target's ``fields_get``.

    Returns:
        pl.DataFrame: The frame with company names mapped.
    """
    if not mapping:
        return df
    columns = [
        c
        for c in df.columns
        if odoo_fields.get(c, {}).get("relation") == "res.company"
        or (model == "res.company" and c == "name")
    ]
    if not columns:
        return df

    def remapper(multi: bool) -> Any:
        def remap(value: str | None) -> str | None:
            if value is None:
                return None
            label = re.match(r"^\(\s*\d+\s*,\s*['\"](.*)['\"]\s*\)$", value.strip())
            text = label.group(1) if label else value.strip()
            if not multi:  # a single label may itself contain a comma
                return mapping.get(text, text)
            return ",".join(mapping.get(p.strip(), p.strip()) for p in text.split(","))

        return remap

    return df.with_columns(
        pl.col(c)
        .cast(pl.String, strict=False)
        .map_elements(
            remapper(odoo_fields.get(c, {}).get("type") == "many2many"),
            return_dtype=pl.String,
        )
        .alias(c)
        for c in columns
    )


def apply_column_map(df: pl.DataFrame, mapping: dict[str, str]) -> pl.DataFrame:
    """Rename spreadsheet columns to the Odoo field names they correspond to.

    Args:
        df: The source frame.
        mapping: ``{spreadsheet_column: odoo_field}``.

    Returns:
        pl.DataFrame: The renamed frame.

    Raises:
        CompareError: If a mapped column is not present, if two columns are
            mapped to one field, or if a target field collides with a column the
            file already has (both of which would make ``rename`` fail with an
            opaque ``polars`` ``DuplicateError``).
    """
    missing = [c for c in mapping if c not in df.columns]
    if missing:
        raise CompareError(
            f"--map refers to column(s) {missing}, which the file does not have. "
            f"It has: {sorted(df.columns)}."
        )

    # Two sources mapped to one field: rename would create duplicate columns.
    by_target: dict[str, list[str]] = {}
    for source, target in mapping.items():
        by_target.setdefault(target, []).append(source)
    collisions = {t: s for t, s in by_target.items() if len(s) > 1}
    if collisions:
        target, sources = next(iter(collisions.items()))
        quoted = ", ".join(f"'{s}'" for s in sources)
        raise CompareError(
            f"--map points two columns ({quoted}) at the same field '{target}'. "
            f"Map only one column to each field."
        )

    # A target field that is already a column the file keeps (i.e. not itself
    # renamed away) would collide with it after the rename.
    renamed_away = set(mapping)
    for source, target in mapping.items():
        if target != source and target in df.columns and target not in renamed_away:
            raise CompareError(
                f"--map would produce two columns called '{target}' "
                f"('{target}' and '{source}'). Drop one of them from the file, "
                f"or map only one column to each field."
            )

    return df.rename(mapping)


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _stat_rows(
    result: CompareResult, source_label: str, target_label: str
) -> list[tuple[str, str]]:
    """Build the ordered (label, value) pairs shown in every output format."""
    s = result.stats
    return [
        (f"Rows in {source_label}", str(s.source_rows)),
        (f"Rows in {target_label}", str(s.target_rows)),
        ("Matched on key", str(s.matched_records)),
        ("Identical", str(s.identical_records)),
        ("Differing records", str(s.differing_records)),
        ("Differing cells", str(s.differing_cells)),
        ("Equal after numeric coercion", str(s.coerced_equal_cells)),
        ("Equal on leaf name", str(s.leaf_equal_cells)),
        ("Equal on external id", str(s.id_equal_cells)),
        (f"Only in {source_label}", str(s.only_in_source)),
        (f"Only in {target_label}", str(s.only_in_target)),
        (f"Duplicate keys in {source_label}", str(s.duplicate_source_keys)),
        (f"Duplicate keys in {target_label}", str(s.duplicate_target_keys)),
        (f"Unkeyed rows in {source_label}", str(s.unkeyed_source_rows)),
        (f"Unkeyed rows in {target_label}", str(s.unkeyed_target_rows)),
    ]


#: Columns kept for machine consumption but dropped from a rendered table.
_INTERNAL_DIFF_COLUMNS = (
    "source_normalised",
    "target_normalised",
    "target_row",
    "source_row",
)


def _display_differences(result: CompareResult) -> pl.DataFrame:
    """Drop the machine-facing columns before a human reads the differences."""
    return result.differences.drop(*_INTERNAL_DIFF_COLUMNS, strict=False)


def render_table(
    result: CompareResult,
    model: str,
    *,
    source_label: str = "file",
    target_label: str = "Odoo",
    sample: int = 20,
) -> None:
    """Print the summary and a sample of differences to the console.

    Args:
        result: The comparison result.
        model: The Odoo model compared, for the titles.
        source_label: Name for the left side.
        target_label: Name for the right side.
        sample: How many difference rows to show.
    """
    from rich.console import Console
    from rich.table import Table

    console = Console()
    summary = Table(title=f"fluvo compare — {model}", show_lines=False)
    summary.add_column("Metric", style="cyan")
    summary.add_column("Count", justify="right")
    for label, value in _stat_rows(result, source_label, target_label):
        summary.add_row(label, value)
    console.print(summary)

    if result.differences.is_empty():
        console.print("[green]No differences on the compared fields.[/green]")
        return
    shown = _display_differences(result)
    detail = Table(
        title=f"Differences (showing {min(sample, shown.height)} of {shown.height})"
    )
    for column in shown.columns:
        detail.add_column(column, overflow="fold")
    for row in shown.head(sample).iter_rows():
        detail.add_row(*["" if v is None else str(v) for v in row])
    console.print(detail)


def to_json(
    result: CompareResult,
    model: str,
    *,
    source_label: str = "file",
    target_label: str = "Odoo",
) -> str:
    """Serialise the whole result — every bucket, not just the summary.

    Args:
        result: The comparison result.
        model: The Odoo model compared.
        source_label: Name for the left side.
        target_label: Name for the right side.

    Returns:
        str: Indented JSON.
    """
    payload = {
        "model": model,
        "source": source_label,
        "target": target_label,
        "stats": vars(result.stats) | {"clean": result.stats.clean},
        "differences": result.differences.to_dicts(),
        "only_in_source": result.only_in_source.to_dicts(),
        "only_in_target": result.only_in_target.to_dicts(),
        "duplicate_source_keys": result.duplicate_source_keys.to_dicts(),
        "duplicate_target_keys": result.duplicate_target_keys.to_dicts(),
        "unkeyed_source": result.unkeyed_source.to_dicts(),
        "unkeyed_target": result.unkeyed_target.to_dicts(),
    }
    return json.dumps(payload, indent=2, default=str)


def to_markdown(
    result: CompareResult,
    model: str,
    *,
    source_label: str = "file",
    target_label: str = "Odoo",
    sample: int = 50,
) -> str:
    """Render the summary and a sample of differences as Markdown.

    Args:
        result: The comparison result.
        model: The Odoo model compared.
        source_label: Name for the left side.
        target_label: Name for the right side.
        sample: How many difference rows to include.

    Returns:
        str: A Markdown document.
    """
    lines = [f"# Comparison — `{model}`", "", "| Metric | Count |", "|---|---:|"]
    lines += [
        f"| {label} | {value} |"
        for label, value in _stat_rows(result, source_label, target_label)
    ]
    lines += ["", "## Differences", ""]
    if result.differences.is_empty():
        lines.append("None on the compared fields.")
        return "\n".join(lines) + "\n"
    shown = _display_differences(result)
    columns = shown.columns
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("|" + "---|" * len(columns))
    for row in shown.head(sample).iter_rows():
        cells = ["" if v is None else str(v).replace("|", "\\|") for v in row]
        lines.append("| " + " | ".join(cells) + " |")
    if result.differences.height > sample:
        lines.append("")
        lines.append(f"_{result.differences.height - sample} further rows omitted._")
    return "\n".join(lines) + "\n"


def _addressing_column(target: pl.DataFrame, id_column: str) -> str:
    """Pick the column that can address an existing Odoo record.

    Prefers the external id, because it is portable and readable. Falls back to
    ``.id`` (the database id) when the export could not produce external ids --
    an unusable address is the one thing a fix file must never carry, since
    ``fluvo import`` would read it as a new external id and create duplicates.

    Args:
        target: The Odoo-side frame.
        id_column: The external-id column to prefer.

    Returns:
        str: ``id_column`` or ``".id"``.

    Raises:
        CompareError: If neither column is usable.
    """
    if id_column in target.columns:
        values = target[id_column].cast(pl.String, strict=False).drop_nulls()
        # An external id always carries its module prefix; a bare number is the
        # database id that Fluvo's read-based export puts in this column.
        if values.len() and values.str.contains(r"^[^.]+\.").any():
            return id_column
    if ".id" in target.columns:
        return ".id"
    raise CompareError(
        "Cannot build a fix file: the Odoo export produced neither usable external "
        "ids nor database ids, so the differing records cannot be addressed. "
        "Include 'id' in --fields (or leave --fields off)."
    )


#: Review columns in a fix file. ``fluvo import`` drops them before loading and
#: skips rows whose ``_APPLY`` is switched off (``0``, ``false``, ``no``, ``n``).
ACTION_COLUMN = "_ACTION"
APPLY_COLUMN = "_APPLY"


def _fix_value(expr: pl.Expr, spec: FieldSpec, options: CompareOptions) -> pl.Expr:
    """The value to *write* for one field: what Odoo's import accepts.

    Text and relations keep their original spelling (a many2one reduced to its
    label, never casefolded, so the import's name lookup finds it); every other
    kind uses the comparator's canonical form (``1``/``0``, ISO dates, selection
    keys, plain numbers).

    Args:
        expr: The raw source column.
        spec: The field's comparison kind.
        options: Comparison settings (for numbers and dates).

    Returns:
        pl.Expr: The value to write.
    """
    trimmed = expr.cast(pl.String, strict=False).str.strip_chars()
    if spec.kind in ("text", "relation"):
        label = trimmed.str.extract(r"^\(\s*\d+\s*,\s*['\"](.*)['\"]\s*\)$", 1)
        return pl.coalesce([label, trimmed]).fill_null("")
    return _canonical(trimmed, spec, options).fill_null("")


def _create_xmlid(model: str, key_values: list[str]) -> str:
    """A deterministic external id for a record the fix file creates.

    Re-importing the same fix file then updates instead of duplicating.

    Args:
        model: The model name.
        key_values: The record's key values, in key order.

    Returns:
        str: ``__import__.fluvo_<model>_<slug>_<hash>``.
    """
    import hashlib
    import re

    joined = "\x1f".join(key_values)
    slug = re.sub(r"[^a-z0-9]+", "_", joined.lower()).strip("_")[:40]
    digest = hashlib.sha1(joined.encode("utf-8")).hexdigest()[:8]  # noqa: S324
    return f"__import__.fluvo_{model.replace('.', '_')}_{slug}_{digest}"


def _fixable_relation_ids(
    written: pl.DataFrame, specs: list[FieldSpec]
) -> dict[str, str]:
    """Which relation fields the fix writes by external id, mapped name -> id col.

    A relation compared on its external id is written as ``field/id`` (the
    source's stable xmlid) rather than its label: an id-only difference (same
    label, different record) cannot be closed by writing the label back — Odoo
    would match the label to the target's own record and change nothing. But an
    empty ``field/id`` would *clear* the relation, so a field is written by id
    only when every row the fix writes carries a real xmlid for it (not blank, not
    a synthetic ``__export__``/``__import__`` id); otherwise the label is kept and
    that field's id-only differences stay open for review. For a many2many every
    *member* must carry one too: writing ``field/id`` with fewer ids than the
    cell has members would silently drop the members that lack an external id.

    Args:
        written: The source rows the fix will write (updates and creates).
        specs: The compared field specs.

    Returns:
        dict[str, str]: For each field written by id, its name mapped to its
        ``field/id`` column; fields kept on the label are absent.
    """
    id_for: dict[str, str] = {}
    for s in specs:
        if s.id_field and s.id_field in written.columns and written.height:
            col = written[s.id_field].cast(pl.String, strict=False).fill_null("")
            real = (col != "") & ~col.str.contains(r"__export__\.|__import__\.")
            ok = real
            if s.is_list and s.name in written.columns:
                # A many2many is a set of members. Writing ``field/id`` with fewer
                # ids than the cell has members would drop the members that lack
                # an external id (silent data loss on import), so a many2many is
                # written by id only when *every* member carries one — the same
                # "fully" condition the comparison uses (#469). Rows passing
                # ``real`` carry no synthetic id, so the real-id count is just the
                # id column's member count.
                members = written.select(_member_count(s.name)).to_series()
                ids = written.select(_member_count(s.id_field)).to_series()
                ok = ok & (members == ids)
            if bool(ok.all()):
                id_for[s.name] = s.id_field
    return id_for


def build_fix_frame(
    result: CompareResult,
    target: pl.DataFrame,
    *,
    source: pl.DataFrame | None = None,
    key: list[str] | None = None,
    fields: list[FieldSpec] | None = None,
    model: str = "",
    options: CompareOptions | None = None,
    id_column: str = "id",
    include_creates: bool = True,
) -> pl.DataFrame:
    """Build a Fluvo-loadable frame that makes the target match the source.

    This is the explicit second step: ``compare`` never writes to Odoo, but it can
    hand you a file that ``fluvo import`` would. Review it first.

    One row per record to change, carrying the source's values for **every**
    compared field -- not only the differing ones, because an empty cell in an
    import means "clear this field".

    * ``update`` rows address the existing target record by its external id
      (or ``.id`` when the export could produce none).
    * ``create`` rows are the records only the source has (#428). They carry a
      deterministic external id (see :func:`_create_xmlid`) so re-importing the
      file updates rather than duplicates. Their key columns are written too,
      since a new record needs them.
    * A source database id is never written: ``.id``-style columns are dropped,
      because an id from one database means nothing in another.
    * A relation compared on its external id is written as ``field/id`` (the
      source's xmlid), not its label, so an id-only difference actually updates on
      import — but only when every written row has a real xmlid for it, since an
      empty ``field/id`` would clear the relation. Otherwise a many2one keeps its
      label; a many2many is left out of the fix for review, because its value
      column holds raw source database ids that mean nothing in the target.

    ``_ACTION`` says which kind each row is; ``_APPLY`` (default ``1``) lets a
    reviewer switch a row off. ``fluvo import`` honours and drops both.

    When the target export has both ``id`` and ``.id``, both are written: an
    existing record without an external id (created in the UI) is addressed by
    its database id instead.

    Args:
        result: The comparison result.
        target: The Odoo-side frame, which must carry an addressing column.
        source: The source frame. Without it only differing cells are known, so
            only those are written (the pre-#428 behaviour, kept for callers
            that pass no source).
        key: The key column names.
        fields: The compared field specs.
        model: The model, used to name created records' external ids.
        options: Comparison settings, for value canonicalisation.
        id_column: The external-id column to prefer in ``target``.
        include_creates: Also write records that exist only in the source.

    Returns:
        pl.DataFrame: ``_ACTION``, ``_APPLY``, the addressing column, then the
        key and field columns, all as text. Empty when there is nothing to fix.
    """
    column = _addressing_column(target, id_column)
    options = options or CompareOptions()
    if source is None or key is None or fields is None:
        return _legacy_fix_frame(result, target, column)
    # A record created in the UI has no external id. Addressed by `id` alone its
    # row would be unaddressed and the import would try to create it again, so
    # when any update row lacks one, every update row also carries its database
    # id in `.id` (Odoo prefers the external id when both are filled).
    both = column == id_column and ".id" in target.columns

    specs = [f for f in fields if not f.name.endswith("/.id") and f.name != ".id"]
    key_names = [k for k in key if not k.endswith("/.id") and k != ".id"]
    key_specs = {s.name: s for s in fields}

    rows = (
        result.differences.select("target_row", "source_row").unique(
            subset=["target_row"], keep="first", maintain_order=True
        )
        if not result.differences.is_empty()
        else None
    )
    src_rows = rows["source_row"].to_list() if rows is not None else []
    # Creates are read from the full source frame, not result.only_in_source,
    # which has the external-id columns stripped for reporting. Reading them here
    # keeps the create part's schema identical to the update part's (so the
    # concat below cannot raise on differing lengths) and lets a create's
    # relations be written by id, exactly like an update's.
    create_rows = result.only_in_source_rows if include_creates else []
    create_src = source[create_rows] if create_rows else source.head(0)

    written_parts = [source[src_rows]] if src_rows else []
    if create_rows:
        written_parts.append(create_src)
    written = (
        pl.concat(written_parts, how="vertical_relaxed")
        if written_parts
        else source.head(0)
    )
    id_for = _fixable_relation_ids(written, specs)

    # A many2many compared on its external id that cannot be written by id (not
    # every member carries an xmlid) is left out of the fix entirely, open for
    # review. Its value column holds the source's raw database ids on the read
    # path (``11,12,13`` — see #469/#473), which mean nothing in the target and
    # which the fix never writes; the label fallback that a many2one uses is not
    # available, because a many2many has no display label to fall back to.
    omit = {
        s.name
        for s in specs
        if s.is_list and s.id_field is not None and s.name not in id_for
    }

    value_cols = list(
        dict.fromkeys(
            key_names
            + [id_for.get(s.name, s.name) for s in specs if s.name not in omit]
        )
    )

    def values() -> list[pl.Expr]:
        out = []
        for name in value_cols:
            spec = key_specs.get(name, FieldSpec(name))
            out.append(_fix_value(pl.col(name), spec, options).alias(name))
        return out

    parts: list[pl.DataFrame] = []
    if rows is not None:
        tgt_rows = rows["target_row"].to_list()
        addr = _address_rows(target[tgt_rows], column, both)
        upd = source[src_rows].select(values())
        parts.append(
            pl.concat([addr, upd], how="horizontal").with_columns(
                pl.lit("update").alias(ACTION_COLUMN)
            )
        )
    if create_rows:
        new = create_src.select(values())
        raw_keys = create_src.select(
            [pl.col(k).cast(pl.String, strict=False).fill_null("") for k in key]
        ).rows()
        ids = (
            [_create_xmlid(model, list(r)) for r in raw_keys]
            if column == id_column
            else [""] * new.height
        )
        parts.append(
            new.with_columns(
                pl.Series(column, ids, dtype=pl.String),
                *([pl.lit("").alias(".id")] if both else []),  # see split_fixes
                pl.lit("create").alias(ACTION_COLUMN),
            )
        )
    if both and parts and parts[0][ACTION_COLUMN][0] == "update":
        both = bool((parts[0][column] == "").any())
    else:
        both = False
    parts = [p.drop(".id") if not both and ".id" in p.columns else p for p in parts]
    order = [ACTION_COLUMN, APPLY_COLUMN, column, *([".id"] if both else [])]
    order += value_cols
    if not parts:
        return pl.DataFrame(schema={c: pl.String for c in order})
    return (
        pl.concat(parts, how="diagonal")
        .with_columns(pl.lit("1").alias(APPLY_COLUMN))
        .select(order)
    )


def _address_rows(rows: pl.DataFrame, column: str, both: bool) -> pl.DataFrame:
    """The addressing cells for existing target records.

    Args:
        rows: The target rows to address.
        column: The addressing column picked for the file.
        both: Whether to also write each record's database id in ``.id``.

    Returns:
        pl.DataFrame: ``column`` (and ``.id`` when ``both``).
    """
    xid = pl.col(column).cast(pl.String, strict=False).fill_null("")
    if not both:
        return rows.select(xid.alias(column))
    has_xid = xid.str.contains(r"^[^.]+\.")
    return rows.select(
        pl.when(has_xid).then(xid).otherwise(pl.lit("")).alias(column),
        pl.col(".id").cast(pl.String, strict=False).fill_null("").alias(".id"),
    )


def split_fixes(fixes: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame | None]:
    """Separate the create rows when the fix file addresses by database id.

    Odoo 16 and 17 read an empty ``.id`` cell as a database id and fail the
    whole batch, so create rows (which have none) cannot share a file with a
    ``.id`` column. They go to their own file, without that column.

    Args:
        fixes: A frame from :func:`build_fix_frame`.

    Returns:
        tuple[pl.DataFrame, pl.DataFrame | None]: The rows for the fix file,
        and the create rows for a separate file (``None`` when not needed).
    """
    if ".id" not in fixes.columns or not fixes.height:
        return fixes, None
    is_create = pl.col(ACTION_COLUMN) == "create"
    creates = fixes.filter(is_create).drop(".id")
    return fixes.filter(~is_create), (creates if creates.height else None)


def creates_path(path: str) -> str:
    """The sibling file that holds separated create rows.

    Args:
        path: The fix file path.

    Returns:
        str: ``<stem>_creates<suffix>`` next to it.
    """
    p = Path(path)
    return str(p.with_name(f"{p.stem}_creates{p.suffix}"))


def _legacy_fix_frame(
    result: CompareResult, target: pl.DataFrame, column: str
) -> pl.DataFrame:
    """Differing cells only, pivoted per record (no source frame available).

    Args:
        result: The comparison result.
        target: The Odoo-side frame.
        column: The addressing column.

    Returns:
        pl.DataFrame: The addressing column plus one column per differing field.
    """
    if result.differences.is_empty():
        return pl.DataFrame(schema={column: pl.String})
    ids = target.select(
        pl.col(column).cast(pl.String, strict=False).alias(column)
    ).with_row_index("target_row")
    joined = result.differences.join(ids, on="target_row", how="left")
    return joined.pivot(
        on="field",
        index=column,
        values="source_normalised",
        aggregate_function="first",
    )


# --------------------------------------------------------------------------
# The connector
# --------------------------------------------------------------------------


def _resolve_fields(
    requested: str | None,
    source_columns: list[str],
    key_names: list[str],
    odoo_fields: dict[str, Any],
) -> list[str]:
    """Decide which fields to compare.

    Args:
        requested: The ``--fields`` value, or None to infer.
        source_columns: Columns the file actually has.
        key_names: The key columns, which are matched on rather than compared.
        odoo_fields: ``fields_get()`` output, used to drop columns Odoo has no
            field for when inferring.

    Returns:
        list[str]: The field specifiers to compare.

    Raises:
        CompareError: If nothing is left to compare.
    """
    if requested:
        names = [f.strip() for f in requested.split(",") if f.strip()]
    else:
        names = [
            c
            for c in source_columns
            if c not in key_names and c.split("/")[0] in odoo_fields
        ]
    at_columns = [n for n in names if "@" in n]
    if at_columns:
        raise CompareError(
            f"Columns {at_columns} use the '@' (translation / per-company) "
            "convention, which compare does not support yet. Export one language "
            "or company at a time and compare those."
        )
    if not names:
        raise CompareError(
            "No fields to compare. Pass --fields, or name the file's columns after "
            "the Odoo fields they hold."
        )
    return names


def _source_fields_check(
    config: str | dict[str, Any],
    model: str,
    names: list[str],
    target_fields: dict[str, Any],
) -> None:
    """Check the source Odoo declares what is being compared, and agrees on types.

    A migration's whole point is that the two instances differ, so a field missing
    on the source is a normal, reportable situation rather than a crash — and a
    field that is an integer on one side and a char on the other is exactly the
    kind of thing a comparison should say out loud before producing numbers.

    Args:
        config: Connection config for the source instance.
        model: The model being compared.
        names: Key and field specifiers.
        target_fields: ``fields_get()`` of the target, for the type cross-check.

    Raises:
        CompareError: If the source model cannot be read, or lacks a field.
    """
    try:
        source_fields = _connect(config).get_model(model).fields_get()
    except Exception as exc:
        raise CompareError(
            f"Could not read the fields of '{model}' on the source Odoo: {exc}"
        ) from exc

    bases = list(dict.fromkeys(n.split("/")[0] for n in names))
    missing = [b for b in bases if b not in source_fields]
    if missing:
        raise CompareError(
            f"The source Odoo's '{model}' has no field(s) {missing}. The two "
            "instances differ there, so there is nothing to compare: drop them "
            "from --key/--fields, or compare the instances' own field names with "
            "two separate runs."
        )
    for base in bases:
        here = str(source_fields[base].get("type", ""))
        there = str(target_fields.get(base, {}).get("type", ""))
        if there and here != there:
            log.warning(
                f"Field '{base}' is '{here}' on the source Odoo and '{there}' on "
                f"the target. Comparing it as the target's type."
            )


def run_compare(  # noqa: C901
    config: str | dict[str, Any],
    model: str,
    file: str | None,
    key: str,
    *,
    against_connection: str | dict[str, Any] | None = None,
    against_domain: list[Any] | None = None,
    against_context: dict[str, Any] | None = None,
    fields: str | None = None,
    column_map: dict[str, str] | None = None,
    domain: list[Any] | None = None,
    context: dict[str, Any] | None = None,
    delimiter: str = ";",
    sheet: str | None = None,
    options: CompareOptions | None = None,
    fmt: str = "table",
    output: str | None = None,
    write_fixes: str | None = None,
    include_creates: bool = True,
    company_map: dict[str, str] | None = None,
    reporter: RunReporter | None = None,
) -> CompareResult:
    """Compare one Odoo model against a spreadsheet or a second Odoo, and report.

    Exactly one source must be given: ``file`` for a workbook or delimited file,
    or ``against_connection`` for a second Odoo instance (issue #350).

    When the source is an Odoo instance, both sides are read with
    :data:`ODOO_LOCALE` and ISO dates regardless of ``options`` — Odoo writes dot
    decimals and ISO dates whatever the user's language, so a spreadsheet locale
    would be the wrong question to ask.

    Args:
        config: A connection config file path, or a config dict, for the target.
        model: The Odoo model to compare against, on both sides.
        file: Path to the workbook or delimited source file, or None when
            ``against_connection`` names a source Odoo instead.
        key: Comma-separated business key column(s) present on both sides.
        against_connection: Connection config path or dict for a source **Odoo**
            instance, instead of ``file``.
        against_domain: Odoo search domain for the source read. Defaults to
            ``domain``, so one filter covers both sides; pass ``[]`` for no
            filter on the source.
        against_context: Odoo context for the source read. Defaults to ``context``.
        fields: Comma-separated fields to compare. Defaults to the file's columns
            that the model declares as fields, and is **required** with
            ``against_connection``, where there are no file columns to infer from.
        column_map: ``{spreadsheet_column: odoo_field}`` renames applied first.
            Not applicable to an Odoo source, which already uses field names.
        domain: Odoo search domain limiting the target records.
        context: Odoo context for the target export (e.g. ``{"lang": "nl_NL"}``).
        delimiter: Field separator, for a delimited source file.
        sheet: Worksheet name, for a workbook.
        options: Locale and comparison settings.
        fmt: ``table``, ``json``, ``markdown``, or ``none`` for no console
            output (a batch caller renders its own summary).
        output: Also write the report to this path.
        write_fixes: Write a Fluvo-loadable CSV that makes the target match the
            source to this path: updates for differing records and, unless
            ``include_creates`` is off, creates for source-only records.
        include_creates: Include source-only records in ``write_fixes``.
        company_map: Source company name -> target company name, applied to
            the source before matching (#430).
        reporter: A :class:`RunReporter` the comparison reports progress through
            (phases: reading source, connecting, reading target, comparing).
            Defaults to a null reporter, so the CLI behaviour is unchanged (#363).

    Returns:
        CompareResult: The buckets and the counts.

    Raises:
        CompareError: If no source or both sources are given, if the model has no
            such fields, or if either export fails.
    """
    from rich.console import Console

    from .internal.ui import _show_error_panel

    if (file is None) == (against_connection is None):
        raise CompareError(
            "Give exactly one source: a file to compare against, or "
            "--against-connection for a second Odoo instance."
        )

    reporter = reporter or NullReporter()
    options = options or CompareOptions()
    key_names = [k.strip() for k in key.split(",") if k.strip()]
    if not key_names:
        raise CompareError("--key needs at least one column name.")

    source_label = "file" if file is not None else "source Odoo"
    target_label = "Odoo" if file is not None else "target Odoo"

    source: pl.DataFrame | None = None
    if file is not None:
        reporter.on_phase("reading source")
        source = read_source_file(file, delimiter=delimiter, sheet=sheet)
        if column_map:
            source = apply_column_map(source, column_map)
    elif column_map:
        raise CompareError(
            "--map renames spreadsheet columns, and an Odoo source already uses "
            "field names. Drop --map, or name the fields in --fields."
        )

    reporter.on_phase("connecting")
    connection = _connect(config)
    try:
        odoo_fields = connection.get_model(model).fields_get()
    except Exception as exc:
        raise CompareError(f"Could not read the fields of '{model}': {exc}") from exc

    if source is None and not fields:
        raise CompareError(
            "--fields is required when comparing two Odoo instances: there are no "
            "file columns to infer from, and comparing every field of a model "
            "reports churn (write_date, computed values) rather than drift."
        )
    field_names = _resolve_fields(
        fields, source.columns if source is not None else [], key_names, odoo_fields
    )
    unknown = [n for n in key_names + field_names if n.split("/")[0] not in odoo_fields]
    if unknown:
        raise CompareError(
            f"Model '{model}' has no field(s) {unknown}. Check the spelling, or use "
            "--map to pair the spreadsheet's column with the Odoo field."
        )
    # A compare only ever reads Odoo. The read path resolves a relation's display
    # label from the bare field and its external id from ``field/id``; anything
    # else about a relation can ride only Odoo's ``export_data``, which mints and
    # stores ``__export__`` ids in the instance. Refuse those shapes up front — for
    # a file source, a source connection and the target alike — so no comparison
    # path can write to either database. ``requested`` is de-duplicated so a column
    # used as both a key and a field is named once, not twice, in the error.
    requested = list(dict.fromkeys(key_names + field_names))
    # A nested path such as ``parent_id/country_id/id`` would otherwise be read
    # silently as the one-step ``parent_id/id`` — a wrong answer, not a write — so
    # refuse it rather than compare the wrong column.
    nested_subfields = [n for n in requested if n.count("/") >= 2]
    if nested_subfields:
        raise CompareError(
            f"compare reads Odoo read-only and cannot resolve the nested relation "
            f"path(s) {nested_subfields}: only a single-step external id such as "
            f"'{nested_subfields[0].split('/')[0]}/id' can be read without writing "
            f"to the instance. Compare the top-level relation field instead."
        )
    # A display sub-field such as ``country_id/name`` (and, for a many2many, the
    # bare field only yields database ids — ``field/id`` yields the external ids).
    display_subfields = [
        n
        for n in requested
        if "/" in n and not n.endswith("/id") and not n.endswith("/.id")
    ]
    if display_subfields:
        raise CompareError(
            f"compare reads Odoo read-only and cannot resolve the relation "
            f"sub-field(s) {display_subfields} without writing export ids to the "
            f"instance. Compare the relation field itself (a many2one shows its "
            f"display label; a many2many shows its members' database ids), or "
            f"'{display_subfields[0].split('/')[0]}/id' for its external id."
        )

    # Odoo-vs-Odoo only: read each relation field's external id alongside its
    # label, so equality can be decided on identity (see
    # ``CompareOptions.relation_id_match``). A sub-field like ``country_id/id``
    # the user already named is left as plain external-id text.
    relation_id_fields: dict[str, str] = {}
    if against_connection is not None and options.relation_id_match:
        for name in field_names:
            if "/" in name:
                continue
            meta = odoo_fields.get(name, {})
            if _KIND_BY_ODOO_TYPE.get(str(meta.get("type", "")), "text") == "relation":
                relation_id_fields[name] = f"{name}/id"

    if against_connection is not None:
        _source_fields_check(
            against_connection, model, key_names + field_names, odoo_fields
        )
        # The relation external ids (``field/id``) ride the source read's
        # read-plus-enrichment path (see :func:`read_source_odoo`, which forces it
        # read-only). Display sub-fields that cannot ride that path are refused up
        # front, so the external ids are always safe to request.
        reporter.on_phase("reading source")
        source = read_source_odoo(
            against_connection,
            model,
            [*key_names, *field_names, *relation_id_fields.values()],
            domain=against_domain if against_domain is not None else domain,
            context=against_context if against_context is not None else context,
        )
        # Both sides now speak Odoo, so the spreadsheet locale is the wrong
        # question: a dot is a decimal point and a date is ISO, on both sides.
        options = replace(options, locale=ODOO_LOCALE, date_order="iso")
    if source is None:  # pragma: no cover - the XOR check above rules this out
        raise CompareError("No source side to compare.")
    source = apply_company_map(source, company_map or {}, model, odoo_fields)

    # 'id' is exported alongside so a fix file can address each record, even when
    # the user did not ask for it, and '.id' with it: '.id' forces Fluvo's
    # read-based export, which never writes to the target (Odoo's 'export_data'
    # would mint '__export__' ids), and triggers the xml-id enrichment that keeps
    # 'id' an external id rather than the database id a fix file must not carry.
    # Display sub-fields that cannot ride the read path are refused up front, so
    # '.id' is always safe to add. The relation external ids are xml-id sub-fields
    # (``.../id``), so they ride along with that same enrichment.
    export_fields = ["id", ".id", *key_names, *field_names]
    export_fields += list(relation_id_fields.values())
    export_fields = list(dict.fromkeys(export_fields))
    reporter.on_phase("reading target")
    target = _export_frame(
        config,
        model,
        export_fields,
        domain=domain,
        context=context,
        side=target_label,
    )

    reporter.on_phase("comparing")
    specs = build_field_specs(field_names, odoo_fields)
    if relation_id_fields:
        # Attach the external-id column to each relation spec, but only where the
        # column actually came back on both sides, so a field with no id export
        # simply falls back to the label.
        both_cols = set(source.columns) & set(target.columns)
        specs = [
            replace(spec, id_field=idf)
            if (idf := relation_id_fields.get(spec.name)) and idf in both_cols
            else spec
            for spec in specs
        ]
    key_specs = build_field_specs(key_names, odoo_fields)
    result = compare_frames(
        source,
        target,
        key=key_names,
        fields=specs,
        key_specs=key_specs,
        options=options,
    )

    fmt = fmt.lower()
    if fmt == "none":  # a batch caller (the catalogue) renders its own summary
        pass
    elif fmt == "json":
        Console().print_json(
            to_json(result, model, source_label=source_label, target_label=target_label)
        )
    elif fmt == "markdown":
        Console().print(
            to_markdown(
                result, model, source_label=source_label, target_label=target_label
            )
        )
    else:
        render_table(
            result, model, source_label=source_label, target_label=target_label
        )
    if output:
        text = (
            to_markdown(
                result, model, source_label=source_label, target_label=target_label
            )
            if fmt == "markdown"
            else to_json(
                result, model, source_label=source_label, target_label=target_label
            )
        )
        with open(output, "w", encoding="utf-8") as handle:
            handle.write(text)
        log.info(f"Comparison report written to {output}")

    if write_fixes:
        try:
            fixes = build_fix_frame(
                result,
                target,
                source=source,
                key=key_names,
                fields=key_specs + specs,
                model=model,
                options=options,
                include_creates=include_creates,
            )
        except CompareError as exc:
            _show_error_panel("Fix file", str(exc))
        else:
            main, creates = split_fixes(fixes)
            main.write_csv(write_fixes, separator=delimiter)
            actions = fixes[ACTION_COLUMN].value_counts() if fixes.height else None
            counts = dict(actions.iter_rows()) if actions is not None else {}
            files = write_fixes
            if creates is not None:
                files = f"{write_fixes} then {creates_path(write_fixes)}"
                creates.write_csv(creates_path(write_fixes), separator=delimiter)
            log.info(
                f"{counts.get('update', 0)} update(s) and {counts.get('create', 0)} "
                f"create(s) written to {files}. Review (set {APPLY_COLUMN} to 0 to "
                f"skip a row), then load with: fluvo import --model {model} --file "
                "<file>"
            )
    return result
