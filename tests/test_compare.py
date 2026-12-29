"""Tests for ``fluvo compare`` (#298).

The engine is pure, so the whole trap table is exercised offline. The bar the
issue sets is **zero false differences on identical data**: most of what follows
is the negative case — data that *looks* different because a spreadsheet mangled
it, and must not be reported.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from fluvo.lib.compare import (
    ANGLO,
    DUTCH,
    CompareError,
    CompareOptions,
    CompareResult,
    FieldSpec,
    apply_column_map,
    build_field_specs,
    build_fix_frame,
    compare_frames,
    read_source_file,
    to_json,
    to_markdown,
)

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _one(
    source_value: str, target_value: str, spec: FieldSpec, **options: Any
) -> CompareResult:
    """Compare a single cell and return the result."""
    source = pl.DataFrame({"k": ["1"], spec.name: [source_value]})
    target = pl.DataFrame({"k": ["1"], spec.name: [target_value]})
    return compare_frames(
        source,
        target,
        key="k",
        fields=[spec],
        options=CompareOptions(**options),
    )


def _differs(
    source_value: str, target_value: str, spec: FieldSpec, **options: Any
) -> bool:
    """True when the two values are reported as a difference."""
    return _one(source_value, target_value, spec, **options).stats.differing_cells == 1


# --------------------------------------------------------------------------
# The trap table — these must NOT be reported as differences
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("file_value", "odoo_value"),
    [
        ("1.0", "1"),  # Polars/Excel float repr vs an integer
        ("1", "1.0"),
        ("2,50", "2.5"),  # Dutch decimal comma
        ("1.234.567,89", "1234567.89"),  # Dutch thousands grouping
        ("-3,5", "-3.5"),
        ("0", "0.0"),
        ("", ""),
        ("3.0000001", "3"),  # below the rounding threshold
    ],
)
def test_numeric_traps_are_not_differences(file_value: str, odoo_value: str) -> None:
    """Equal numbers written differently are equal."""
    assert not _differs(file_value, odoo_value, FieldSpec("qty", "numeric"))


def test_dutch_decimal_is_not_read_as_thousands() -> None:
    """``1,5`` is one and a half in Dutch, not fifteen."""
    result = _one("1,5", "1.5", FieldSpec("qty", "numeric"), locale=DUTCH)
    assert result.stats.differing_cells == 0


def test_anglo_locale_reads_the_comma_as_thousands() -> None:
    """The same string means different things under the two locales."""
    assert not _differs("1,234", "1234", FieldSpec("qty", "numeric"), locale=ANGLO)
    # ...and under the Dutch reading the same string is a decimal, so it differs.
    assert _differs("1,234", "1234", FieldSpec("qty", "numeric"), locale=DUTCH)


@pytest.mark.parametrize(
    ("file_value", "odoo_value"),
    [
        ("007", "007"),
        ("7", "007"),  # Excel ate the leading zeros
        ("0012", "12"),
    ],
)
def test_leading_zero_traps_are_not_differences(
    file_value: str, odoo_value: str
) -> None:
    """A code Excel stripped to an integer still matches its padded form."""
    assert not _differs(file_value, odoo_value, FieldSpec("code", "text"))


def test_leading_zeros_are_reported_when_coercion_is_off() -> None:
    """Turning coercion off is how you *ask* for the mangling to be visible."""
    assert _differs("7", "007", FieldSpec("code", "text"), numeric_coercion=False)


@pytest.mark.parametrize(
    ("file_value", "odoo_value"),
    [
        ("WAAR", "True"),
        ("ONWAAR", "False"),
        ("Ja", "True"),
        ("Nee", "False"),
        ("Yes", "True"),
        ("1", "True"),
        ("0", "False"),
        ("", "False"),
        ("X", "True"),
    ],
)
def test_boolean_traps_are_not_differences(file_value: str, odoo_value: str) -> None:
    """Dutch, English and numeric booleans all reduce to the same value."""
    assert not _differs(file_value, odoo_value, FieldSpec("active", "boolean"))


def test_unknown_boolean_token_is_reported_not_guessed() -> None:
    """A token outside the known sets is surfaced, never assumed."""
    assert _differs("misschien", "True", FieldSpec("active", "boolean"))


@pytest.mark.parametrize(
    ("file_value", "odoo_value"),
    [
        ("2024-01-05", "2024-01-05"),
        ("05-01-2024", "2024-01-05"),  # day-month-year
        ("05/01/2024", "2024-01-05"),
        ("45000", "2023-03-15"),  # an Excel date serial
        ("2024-03-02", "2024-03-02 00:00:00"),  # datetime against a date
    ],
)
def test_date_traps_are_not_differences(file_value: str, odoo_value: str) -> None:
    """Every date shape these two sides use reduces to the same day."""
    assert not _differs(file_value, odoo_value, FieldSpec("date_start", "date"))


def test_date_order_is_a_parameter_not_a_guess() -> None:
    """``05-01-2024`` is 5 January or 1 May, and only the caller knows which."""
    spec = FieldSpec("date_start", "date")
    assert not _differs("05-01-2024", "2024-01-05", spec, date_order="dmy")
    assert not _differs("05-01-2024", "2024-05-01", spec, date_order="mdy")
    assert _differs("05-01-2024", "2024-01-05", spec, date_order="mdy")


def test_unparseable_date_keeps_its_raw_text_and_differs() -> None:
    """A malformed date must not quietly become null and match."""
    assert _differs("not a date", "2024-01-05", FieldSpec("date_start", "date"))


def test_datetime_granularity_can_ignore_the_time() -> None:
    """Comparing by day is opt-in, not the default."""
    spec = FieldSpec("write_date", "datetime")
    assert _differs("2024-01-05 10:00:00", "2024-01-05 11:30:00", spec)
    assert not _differs(
        "2024-01-05 10:00:00",
        "2024-01-05 11:30:00",
        spec,
        datetime_granularity="date",
    )


def test_many2one_tuple_compares_on_its_label() -> None:
    """A stringified RPC many2one is compared on the name the sheet holds."""
    assert not _differs(
        "Netherlands", "(166, 'Netherlands')", FieldSpec("country_id", "relation")
    )


def test_relation_leaf_name_matches_across_a_different_parent() -> None:
    """'Sales' and 'Management / Sales' are the same leaf, so not a difference."""
    spec = FieldSpec("categ_id", "relation")
    result = _one("Sales", "Management / Sales", spec)
    assert result.stats.differing_cells == 0
    assert result.stats.leaf_equal_cells == 1


def test_relation_with_a_different_leaf_still_differs() -> None:
    """A real difference in the leaf is still reported."""
    spec = FieldSpec("categ_id", "relation")
    result = _one("Management / Sales", "Management / Purchase", spec)
    assert result.stats.differing_cells == 1
    assert result.stats.leaf_equal_cells == 0


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("INV/2024/00001", "BILL/2024/00001"),  # different root, same number
        ("INV/2024/00001", "INV/2025/00001"),  # same root, different middle
        ("WH/Stock", "WH2/Stock"),  # sibling warehouses
        ("WH/IN/00007", "WH/OUT/00007"),  # different operation type
        ("Europe / Sales", "Asia / Sales"),  # different region, same team name
        ("km/h", "m/h"),  # units that merely share a denominator
        ("1/2", "3/2"),  # fractions that share a denominator
    ],
)
def test_two_full_paths_sharing_only_the_leaf_still_differ(
    left: str, right: str
) -> None:
    """A shared last segment is not enough; the path must be a rooted suffix."""
    spec = FieldSpec("categ_id", "relation")
    result = _one(left, right, spec)
    assert result.stats.differing_cells == 1
    assert result.stats.leaf_equal_cells == 0


def test_leaf_name_match_rescues_a_deeper_rooted_path() -> None:
    """A deeper path whose tail is the shorter one is the same node."""
    spec = FieldSpec("categ_id", "relation")
    result = _one("Management / Sales", "EMEA / Management / Sales", spec)
    assert result.stats.differing_cells == 0
    assert result.stats.leaf_equal_cells == 1


def test_leaf_name_match_rescues_the_same_path_with_different_spacing() -> None:
    """``A / B`` and ``A/B`` are one path written two ways."""
    spec = FieldSpec("categ_id", "relation")
    result = _one("Management / Sales", "Management/Sales", spec)
    assert result.stats.differing_cells == 0


def test_leaf_name_match_can_be_turned_off_for_a_strict_comparison() -> None:
    """With the option off, the full label must match."""
    spec = FieldSpec("categ_id", "relation")
    assert _differs("Sales", "Management / Sales", spec, leaf_name_match=False)


def test_identical_relation_label_is_not_counted_as_a_leaf_match() -> None:
    """An exact match stays exact; the leaf statistic counts only rescued cells."""
    spec = FieldSpec("categ_id", "relation")
    result = _one("Management / Sales", "Management / Sales", spec)
    assert result.stats.differing_cells == 0
    assert result.stats.leaf_equal_cells == 0


def test_leaf_name_match_does_not_apply_to_many2many_lists() -> None:
    """A comma-separated many2many is not leaf-split; it still differs."""
    spec = FieldSpec("tag_ids", "relation")
    assert _differs("A / Sales,B / Buyer", "Sales,Buyer", spec)


def test_leaf_name_match_does_not_rescue_a_plain_text_field() -> None:
    """Leaf splitting is only for relations, never arbitrary text with a slash."""
    spec = FieldSpec("ref", "text")
    assert _differs("a/b", "c/b", spec)


# --------------------------------------------------------------------------
# Relation external-id matching (Odoo-vs-Odoo, issue B3)
# --------------------------------------------------------------------------


def _one_with_ids(
    source_value: str,
    target_value: str,
    source_id: str,
    target_id: str,
    spec: FieldSpec,
    **options: Any,
) -> CompareResult:
    """Compare one relation cell that also carries an external id on each side."""
    id_col = f"{spec.name}/id"
    spec = replace(spec, id_field=id_col)
    source = pl.DataFrame({"k": ["1"], spec.name: [source_value], id_col: [source_id]})
    target = pl.DataFrame({"k": ["1"], spec.name: [target_value], id_col: [target_id]})
    return compare_frames(
        source, target, key="k", fields=[spec], options=CompareOptions(**options)
    )


def test_relation_equal_on_external_id_across_a_different_parent() -> None:
    """Same xmlid under a different parent name is equal, counted on the id."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids(
        "Management / Sales",
        "Operations / Sales",
        "base.cat_sales",
        "base.cat_sales",
        spec,
    )
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1
    assert result.stats.leaf_equal_cells == 0


def test_relation_equal_on_external_id_after_a_rename() -> None:
    """Same xmlid but a renamed leaf is still equal — the id is authoritative."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids("Sales", "Revenue", "base.cat_sales", "base.cat_sales", spec)
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1


def test_relation_different_external_id_is_a_difference() -> None:
    """Different xmlids differ, even when the leaf names coincide."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids(
        "Europe / Sales",
        "Asia / Sales",
        "base.cat_eu_sales",
        "base.cat_asia_sales",
        spec,
    )
    assert result.stats.differing_cells == 1
    assert result.stats.leaf_equal_cells == 0
    assert result.stats.id_equal_cells == 0


def test_relation_identical_label_with_different_ids_is_a_difference() -> None:
    """Two different records sharing a display name are not equal — the id decides."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids("Sales", "Sales", "base.cat_a", "base.cat_b", spec)
    assert result.stats.differing_cells == 1
    assert result.stats.id_equal_cells == 0
    assert result.stats.leaf_equal_cells == 0


def test_an_id_only_difference_shows_the_external_ids_in_the_report() -> None:
    """A "Sales -> Sales" row is baffling; show the ids that actually differ.

    When the labels read the same but the records differ, the reported values
    carry the external id so the reader can see why it is a difference at all.
    """
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids("Sales", "Sales", "base.cat_a", "base.cat_b", spec)
    row = result.differences.row(0, named=True)
    assert row["source_value"] == "Sales [base.cat_a]"
    assert row["target_value"] == "Sales [base.cat_b]"


def test_a_label_difference_is_not_annotated_with_the_id() -> None:
    """When the labels already differ, they explain themselves — leave them plain."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids("Sales", "Revenue", "base.cat_a", "base.cat_b", spec)
    row = result.differences.row(0, named=True)
    assert row["source_value"] == "Sales"
    assert row["target_value"] == "Revenue"


def test_relation_falls_back_to_leaf_when_an_id_is_missing() -> None:
    """With one side lacking an external id, the leaf-name match still applies."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids("Sales", "Management / Sales", "base.cat_sales", "", spec)
    assert result.stats.differing_cells == 0
    assert result.stats.leaf_equal_cells == 1
    assert result.stats.id_equal_cells == 0


def test_relation_exact_label_with_ids_is_not_counted_as_id_match() -> None:
    """An exact label match stays exact; the id statistic counts only rescues."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids("Sales", "Sales", "base.cat_sales", "base.cat_sales", spec)
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 0


def test_relation_synthetic_export_id_counts_as_no_id() -> None:
    """A source ``__export__`` id is not identity: identical labels stay equal.

    ``export_data`` mints an ``__export__`` id that names a record by its database
    id, so it must never make two matching labels read as different records.
    """
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids(
        "Sales",
        "Sales",
        "__export__.product_category_5_ab12cd34",
        "mig.c_sales",
        spec,
    )
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 0  # decided on the label, not the id


def test_relation_prefers_a_real_id_over_a_synthetic_one() -> None:
    """With a real id alongside the ``__export__`` one, the real id decides."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids(
        "Sales",
        "Revenue",  # renamed, so only the id can rescue it
        "__export__.product_category_5_ab12cd34,mig.c_sales",
        "mig.c_sales",
        spec,
    )
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1


_M2M = FieldSpec("tag_ids", "relation", is_list=True)


def test_many2many_matches_on_the_set_of_external_ids() -> None:
    """Same tags in a different order / with different db ids are equal."""
    result = _one_with_ids(
        "3,4",
        "8,9",  # the read path shows raw db ids, which differ across instances
        "mig.t_vip,mig.t_b2b",
        "mig.t_b2b,mig.t_vip",
        _M2M,
    )
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1


def test_many2many_with_different_tags_sharing_db_ids_is_a_difference() -> None:
    """Different tags that happen to share raw db ids are not a false equal."""
    result = _one_with_ids(
        "3,4",
        "3,4",  # same db ids on both sides …
        "mig.t_vip,mig.t_b2b",
        "mig.t_other,mig.t_other2",  # … but different records
        _M2M,
    )
    assert result.stats.differing_cells == 1
    assert result.stats.id_equal_cells == 0


def test_many2many_with_a_member_lacking_an_id_is_not_a_false_equal() -> None:
    """A member without an external id makes the set untrustworthy, so not equal.

    Dropping the unidentified member would make ``{VIP, Gold}`` look like the
    target's ``{VIP}`` — a false equal that hides a real difference. The read path
    gives only raw database ids for the member Gold has no id for, and those do
    not cross instances, so the cell is a difference, decided on nothing it cannot
    trust.
    """
    result = _one_with_ids(
        "3,4",  # two members: VIP and Gold
        "8",  # one member: VIP
        "mig.t_vip",  # only VIP carries an id; Gold has none
        "mig.t_vip",
        _M2M,
    )
    assert result.stats.differing_cells == 1
    assert result.stats.id_equal_cells == 0


def test_many2many_with_equal_sets_where_a_member_lacks_an_id_is_not_equated() -> None:
    """Even same-looking tags are not equated when any member lacks an id.

    Source ``{VIP, Gold}`` with Gold unidentified vs target ``{VIP, Silver}`` with
    Silver unidentified would both collapse to ``{VIP}`` and read as equal. They
    must not: the unidentified members are unknown, so the cell is a difference.
    """
    result = _one_with_ids(
        "3,4",
        "8,9",
        "mig.t_vip",  # Gold has no id
        "mig.t_vip",  # Silver has no id
        _M2M,
    )
    assert result.stats.differing_cells == 1
    assert result.stats.id_equal_cells == 0


def test_two_empty_many2many_cells_are_equal() -> None:
    """No members on either side is equal, not an unverifiable difference."""
    result = _one_with_ids("", "", "", "", _M2M)
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 0


def test_many2one_with_two_external_ids_matches_on_the_shared_one() -> None:
    """A record exported with the same two xml-ids on each side is equal.

    The export resolves a multi-id record deterministically, so both sides offer
    the same id and the set comparison equates them despite the raw order.
    """
    spec = FieldSpec("country_id", "relation")  # a many2one: is_list is False
    result = _one_with_ids(
        "Netherlands",
        "Nederland",  # a different label, so only the shared id can equate them
        "base.nl",  # the deterministic pick from {base.nl, mig.c_nl}
        "base.nl",
        spec,
    )
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1


def test_relation_id_field_absent_on_a_frame_falls_back_to_label() -> None:
    """A spec id_field missing from a frame must not crash compare_frames."""
    spec = replace(FieldSpec("categ_id", "relation"), id_field="categ_id/id")
    source = pl.DataFrame(
        {"k": ["1"], "categ_id": ["Sales"], "categ_id/id": ["base.cat_sales"]}
    )
    target = pl.DataFrame({"k": ["1"], "categ_id": ["Sales"]})  # no id column
    result = compare_frames(source, target, key="k", fields=[spec])
    assert result.stats.differing_cells == 0


def test_external_id_column_is_kept_out_of_the_reported_rows() -> None:
    """The ``field/id`` lever must not leak into only-in / duplicate row sets."""
    spec = replace(FieldSpec("categ_id", "relation"), id_field="categ_id/id")
    source = pl.DataFrame(
        {
            "k": ["1", "2"],
            "categ_id": ["Sales", "Only here"],
            "categ_id/id": ["base.cat_sales", "base.cat_x"],
        }
    )
    target = pl.DataFrame(
        {"k": ["1"], "categ_id": ["Sales"], "categ_id/id": ["base.cat_sales"]}
    )
    result = compare_frames(source, target, key="k", fields=[spec])
    assert result.stats.only_in_source == 1
    assert "categ_id/id" not in result.only_in_source.columns
    assert "categ_id" in result.only_in_source.columns


def test_relation_id_match_can_be_turned_off() -> None:
    """With the option off, a renamed record (same id) is a difference again."""
    spec = FieldSpec("categ_id", "relation")
    result = _one_with_ids(
        "Sales",
        "Revenue",
        "base.cat_sales",
        "base.cat_sales",
        spec,
        relation_id_match=False,
    )
    assert result.stats.differing_cells == 1
    assert result.stats.id_equal_cells == 0


def test_selection_label_matches_the_stored_key() -> None:
    """The workbook's label and the database's key are the same value."""
    spec = FieldSpec("state", "selection", {"sale": "sale", "confirmed": "sale"})
    assert not _differs("Confirmed", "sale", spec)
    assert _differs("Draft", "sale", spec)


def test_case_insensitive_is_opt_in() -> None:
    """Case is significant unless the caller says otherwise."""
    spec = FieldSpec("name", "text")
    assert _differs("acme", "Acme", spec)
    assert not _differs("acme", "Acme", spec, case_insensitive=True)


def test_an_empty_number_is_zero_because_odoo_has_no_unset_number() -> None:
    """Odoo reads an empty integer or float back as 0, so the two are one value."""
    assert not _differs("", "0", FieldSpec("color", "numeric"))
    assert not _differs("0.0", "", FieldSpec("color", "numeric"))
    assert _differs("", "1", FieldSpec("color", "numeric"))


def test_an_empty_numeric_key_is_unkeyed_not_zero() -> None:
    """The 0-for-empty rule must not turn a missing key into a joinable one."""
    source = pl.DataFrame({"code": ["", "1"], "name": ["ghost", "real"]})
    target = pl.DataFrame({"code": ["0", "1"], "name": ["zero", "real"]})
    result = compare_frames(
        source,
        target,
        key="code",
        fields=["name"],
        key_specs=[FieldSpec("code", "numeric")],
    )
    assert result.stats.unkeyed_source_rows == 1
    assert result.stats.matched_records == 1
    assert result.stats.differing_records == 0


def test_odoo_false_literal_is_empty_for_typed_fields_but_not_for_text() -> None:
    """'False' is Odoo's empty marker for a number, but possible content for a char."""
    assert not _differs("", "False", FieldSpec("qty", "numeric"))
    # A char field may legitimately contain the word "False", so it is not erased.
    assert _differs("", "False", FieldSpec("name", "text"))


# --------------------------------------------------------------------------
# Real differences must still be found
# --------------------------------------------------------------------------


def test_real_differences_are_reported_with_both_values() -> None:
    """Normalisation must not swallow a genuine difference."""
    source = pl.DataFrame({"vat": ["A1"], "name": ["Beta BV"]})
    target = pl.DataFrame({"vat": ["A1"], "name": ["Beta B.V."]})
    result = compare_frames(source, target, key="vat", fields=["name"])
    assert result.stats.differing_records == 1
    row = result.differences.row(0, named=True)
    assert row["vat"] == "A1"
    assert row["field"] == "name"
    assert row["source_value"] == "Beta BV"
    assert row["target_value"] == "Beta B.V."


def test_differences_expose_what_was_actually_compared() -> None:
    """A disputed result has to be explainable, so the normalised values travel."""
    source = pl.DataFrame({"k": ["1"], "active": ["ONWAAR"]})
    target = pl.DataFrame({"k": ["1"], "active": ["True"]})
    result = compare_frames(
        source, target, key="k", fields=[FieldSpec("active", "boolean")]
    )
    row = result.differences.row(0, named=True)
    assert (row["source_normalised"], row["target_normalised"]) == ("0", "1")


def test_coerced_matches_are_counted_not_hidden() -> None:
    """Coercion is visible in the stats, so it can be questioned."""
    source = pl.DataFrame({"k": ["1"], "code": ["7"]})
    target = pl.DataFrame({"k": ["1"], "code": ["007"]})
    result = compare_frames(source, target, key="k", fields=["code"])
    assert result.stats.differing_cells == 0
    assert result.stats.coerced_equal_cells == 1


# --------------------------------------------------------------------------
# Row accounting: nothing is silently dropped
# --------------------------------------------------------------------------


def test_every_row_lands_in_exactly_one_bucket() -> None:
    """Nothing is silently dropped, which is the point of the extra buckets."""
    source = pl.DataFrame(
        {
            "vat": ["A1", "A2", "A3", "A3", ""],
            "name": ["Acme", "Beta", "Gamma", "Gamma2", "Ghost"],
        }
    )
    target = pl.DataFrame({"vat": ["A1", "A9"], "name": ["Acme", "Zeta"]})
    result = compare_frames(source, target, key="vat", fields=["name"])
    s = result.stats
    assert s.matched_records == 1
    assert s.only_in_source == 1  # A2
    assert s.only_in_target == 1  # A9
    assert s.duplicate_source_keys == 2  # both A3 rows
    assert s.unkeyed_source_rows == 1  # the blank key
    accounted = (
        s.matched_records
        + s.only_in_source
        + s.duplicate_source_keys
        + s.unkeyed_source_rows
    )
    assert accounted == source.height


def test_bucket_frames_carry_the_original_rows() -> None:
    """A bucket hands back the whole source row, not a projection of it."""
    source = pl.DataFrame({"vat": ["A1"], "name": ["Acme"], "note": ["keep me"]})
    target = pl.DataFrame({"vat": ["A9"], "name": ["Zeta"]})
    result = compare_frames(source, target, key="vat", fields=["name"])
    assert result.only_in_source.to_dicts() == [
        {"vat": "A1", "name": "Acme", "note": "keep me"}
    ]


def test_composite_key_needs_every_part() -> None:
    """A partial composite key is unkeyed, not a wildcard match."""
    source = pl.DataFrame(
        {
            "code": ["X", "X", "Y"],
            "company": ["1", "2", ""],
            "name": ["a", "b", "c"],
        }
    )
    target = pl.DataFrame(
        {"code": ["X", "X"], "company": ["1", "2"], "name": ["a", "B"]}
    )
    result = compare_frames(source, target, key=["code", "company"], fields=["name"])
    assert result.stats.matched_records == 2
    assert result.stats.differing_records == 1
    assert result.stats.unkeyed_source_rows == 1  # Y has no company


def test_a_mangled_key_still_matches() -> None:
    """The key goes through the same normalisation as the fields."""
    source = pl.DataFrame({"code": ["7"], "name": ["Acme"]})
    target = pl.DataFrame({"code": ["007"], "name": ["Acme"]})
    result = compare_frames(source, target, key="code", fields=["name"])
    assert result.stats.matched_records == 1
    assert result.stats.differing_records == 0


def test_clean_is_true_only_when_everything_lines_up() -> None:
    """The one-line verdict used by --fail-on-difference."""
    frame = pl.DataFrame({"k": ["1"], "name": ["a"]})
    assert compare_frames(frame, frame, key="k", fields=["name"]).stats.clean
    other = pl.DataFrame({"k": ["2"], "name": ["a"]})
    assert not compare_frames(frame, other, key="k", fields=["name"]).stats.clean


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


def test_missing_column_names_the_side_and_what_is_available() -> None:
    """An error has to say which side is missing what."""
    source = pl.DataFrame({"k": ["1"], "name": ["a"]})
    target = pl.DataFrame({"k": ["1"]})
    with pytest.raises(CompareError, match="target"):
        compare_frames(source, target, key="k", fields=["name"])


def test_an_empty_key_is_refused() -> None:
    """There is no meaningful comparison without a key."""
    frame = pl.DataFrame({"k": ["1"]})
    with pytest.raises(CompareError, match="at least one"):
        compare_frames(frame, frame, key=[], fields=[])


def test_apply_column_map_reports_an_unknown_column() -> None:
    """--map renames, and complains about a column the file lacks."""
    frame = pl.DataFrame({"BTW nummer": ["NL1"]})
    assert apply_column_map(frame, {"BTW nummer": "vat"}).columns == ["vat"]
    with pytest.raises(CompareError, match="Klantnaam"):
        apply_column_map(frame, {"Klantnaam": "name"})


def test_apply_column_map_rejects_target_that_is_already_a_column() -> None:
    """Mapping onto a name the file already has is a CompareError, not a crash."""
    frame = pl.DataFrame({"ref": ["A1"], "name": ["Acme"], "Customer name": ["Acme"]})
    with pytest.raises(CompareError, match="two columns called 'name'"):
        apply_column_map(frame, {"Customer name": "name"})


def test_apply_column_map_rejects_two_sources_mapped_to_one_field() -> None:
    """Two --map options at one field is a CompareError, not a crash."""
    frame = pl.DataFrame({"A": ["x"], "B": ["y"]})
    with pytest.raises(CompareError, match="same field 'name'"):
        apply_column_map(frame, {"A": "name", "B": "name"})


def test_apply_column_map_allows_swapping_a_name_that_is_renamed_away() -> None:
    """No clash when the colliding column is itself renamed to something else."""
    frame = pl.DataFrame({"name": ["old"], "Customer name": ["Acme"]})
    out = apply_column_map(frame, {"name": "legacy_name", "Customer name": "name"})
    assert set(out.columns) == {"legacy_name", "name"}
    assert out["name"].to_list() == ["Acme"]


# --------------------------------------------------------------------------
# Field specs from Odoo metadata
# --------------------------------------------------------------------------


def test_build_field_specs_maps_odoo_types_to_comparison_kinds() -> None:
    """fields_get metadata decides how each column is normalised."""
    odoo_fields = {
        "name": {"type": "char"},
        "qty": {"type": "float"},
        "active": {"type": "boolean"},
        "date_start": {"type": "date"},
        "country_id": {"type": "many2one"},
        "state": {"type": "selection", "selection": [("sale", "Confirmed")]},
    }
    specs = {
        s.name: s
        for s in build_field_specs([*odoo_fields, "country_id/id"], odoo_fields)
    }
    assert specs["name"].kind == "text"
    assert specs["qty"].kind == "numeric"
    assert specs["active"].kind == "boolean"
    assert specs["date_start"].kind == "date"
    assert specs["country_id"].kind == "relation"
    assert specs["state"].kind == "selection"
    assert specs["state"].selection == {"sale": "sale", "confirmed": "sale"}
    # An external-id specifier holds an xmlid, not a label.
    assert specs["country_id/id"].kind == "text"


def test_build_field_specs_falls_back_to_text_for_an_unknown_field() -> None:
    """A column Odoo does not declare is still comparable as text."""
    assert build_field_specs(["computed"], {})[0].kind == "text"


# --------------------------------------------------------------------------
# Reporting and the fix file
# --------------------------------------------------------------------------


def test_fix_frame_holds_normalised_source_values_keyed_by_external_id() -> None:
    """The fix file has to be loadable, so it carries canonical values."""
    source = pl.DataFrame({"vat": ["A1"], "active": ["ONWAAR"]})
    target = pl.DataFrame({"id": ["mod.a1"], "vat": ["A1"], "active": ["True"]})
    result = compare_frames(
        source, target, key="vat", fields=[FieldSpec("active", "boolean")]
    )
    fixes = build_fix_frame(result, target)
    # "0", not "ONWAAR": the file has to be loadable by `fluvo import`.
    assert fixes.to_dicts() == [{"id": "mod.a1", "active": "0"}]


def test_fix_frame_is_empty_when_nothing_differs() -> None:
    """Nothing to fix means an empty frame, not a crash."""
    frame = pl.DataFrame({"id": ["mod.a1"], "vat": ["A1"], "name": ["Acme"]})
    result = compare_frames(frame, frame, key="vat", fields=["name"])
    assert build_fix_frame(result, frame).is_empty()


def test_fix_frame_refuses_without_any_way_to_address_the_record() -> None:
    """Without an id there is no way to address the record."""
    source = pl.DataFrame({"vat": ["A1"], "name": ["a"]})
    target = pl.DataFrame({"vat": ["A1"], "name": ["b"]})
    result = compare_frames(source, target, key="vat", fields=["name"])
    with pytest.raises(CompareError, match="cannot be addressed"):
        build_fix_frame(result, target)


def test_fix_frame_falls_back_to_the_database_id() -> None:
    """A read-based export puts the database id in 'id'; that must not be loaded.

    Taking it at face value would make `fluvo import` read "10" as a new external
    id and create a duplicate, so the unambiguous '.id' is used instead.
    """
    source = pl.DataFrame({"vat": ["A1"], "name": ["a"]})
    target = pl.DataFrame({"id": ["10"], ".id": ["10"], "vat": ["A1"], "name": ["b"]})
    result = compare_frames(source, target, key="vat", fields=["name"])
    fixes = build_fix_frame(result, target)
    assert fixes.columns == [".id", "name"]
    assert fixes.to_dicts() == [{".id": "10", "name": "a"}]


def _rel_fix(
    source: pl.DataFrame, target: pl.DataFrame, spec: FieldSpec
) -> pl.DataFrame:
    """A full-signature fix frame for one relation field compared on its id.

    ``source`` and ``target`` are keyed on ``ref``; ``target`` also carries ``id``
    (the xmlid the fix addresses the record by).
    """
    spec = replace(spec, id_field=f"{spec.name}/id")
    result = compare_frames(source, target, key="ref", fields=[spec])
    return build_fix_frame(
        result,
        target,
        source=source,
        key=["ref"],
        fields=[spec],
        model="res.partner",
    )


def test_the_fix_writes_the_source_external_id_for_a_relation_id_difference() -> None:
    """An id-only difference is closed by writing field/id, not the label.

    Writing the label ``Sales`` back would make Odoo match the target's own
    ``Sales`` and change nothing, leaving the difference open. The source's stable
    xmlid in ``country_id/id`` is what actually repoints the relation.
    """
    source = pl.DataFrame(
        {"ref": ["A"], "country_id": ["Sales"], "country_id/id": ["mig.c_a"]}
    )
    target = pl.DataFrame(
        {
            "id": ["p.a"],
            "ref": ["A"],
            "country_id": ["Sales"],
            "country_id/id": ["mig.c_b"],
        }
    )
    fixes = _rel_fix(source, target, FieldSpec("country_id", "relation"))
    assert "country_id" not in fixes.columns  # the label column is not written
    assert fixes.select("id", "ref", "country_id/id").to_dicts() == [
        {"id": "p.a", "ref": "A", "country_id/id": "mig.c_a"}
    ]


def test_the_fix_keeps_the_label_when_a_written_row_lacks_an_external_id() -> None:
    """An empty field/id would clear the relation, so there the label is kept.

    One record has no xmlid for its relation; switching the whole column to
    ``country_id/id`` would write a blank for it and clear the field on import. So
    the fix falls back to the label column for the field as a whole.
    """
    source = pl.DataFrame(
        {
            "ref": ["A", "B"],
            "country_id": ["Sales", "Europe"],
            "country_id/id": ["mig.c_a", ""],  # B has no external id
        }
    )
    target = pl.DataFrame(
        {
            "id": ["p.a", "p.b"],
            "ref": ["A", "B"],
            "country_id": ["Revenue", "Asia"],
            "country_id/id": ["mig.c_b", ""],
        }
    )
    fixes = _rel_fix(source, target, FieldSpec("country_id", "relation"))
    assert "country_id" in fixes.columns
    assert "country_id/id" not in fixes.columns


def test_the_fix_does_not_write_a_synthetic_export_id() -> None:
    """A ``__export__`` id names a record by database id, so it is not written."""
    source = pl.DataFrame(
        {
            "ref": ["A"],
            "country_id": ["Sales"],
            "country_id/id": ["__export__.res_country_7"],
        }
    )
    target = pl.DataFrame(
        {
            "id": ["p.a"],
            "ref": ["A"],
            "country_id": ["Revenue"],
            "country_id/id": ["mig.c_b"],
        }
    )
    fixes = _rel_fix(source, target, FieldSpec("country_id", "relation"))
    assert "country_id" in fixes.columns
    assert "country_id/id" not in fixes.columns


def test_a_relation_update_and_a_create_together_do_not_crash() -> None:
    """An id-field relation with both an update and a create builds one frame.

    The update rows carry the ``field/id`` column; the create rows are read from
    the source (not the id-stripped ``only_in_source``), so the two parts share a
    schema and the concat cannot raise ``schema lengths differ``.
    """
    source = pl.DataFrame(
        {
            "ref": ["A", "B"],
            "team_id": ["Sales", "Sales"],
            "team_id/id": ["x.sales1", "x.sales1"],
        }
    )
    target = pl.DataFrame(
        {
            "id": ["p.a"],
            "ref": ["A"],
            "team_id": ["Sales"],
            "team_id/id": ["x.sales2"],  # A differs on the id → an update
        }
    )
    fixes = _rel_fix(source, target, FieldSpec("team_id", "relation"))
    assert fixes["_ACTION"].to_list() == ["update", "create"]
    assert "team_id/id" in fixes.columns  # written by id, every row has a real one
    assert "team_id" not in fixes.columns


def test_a_create_writes_the_relation_by_its_source_external_id() -> None:
    """A created record's relation is written by id, not its label.

    The create rows now carry the id columns, so a create is written exactly like
    an update — ``team_id/id`` repoints the relation instead of the label
    ``Sales`` matching the target's own record and changing nothing.
    """
    source = pl.DataFrame(
        {
            "ref": ["A", "B"],
            "team_id": ["Sales", "Sales"],
            "team_id/id": ["x.sales1", "x.sales1"],
        }
    )
    target = pl.DataFrame(
        {"id": ["p.a"], "ref": ["A"], "team_id": ["Sales"], "team_id/id": ["x.sales2"]}
    )
    fixes = _rel_fix(source, target, FieldSpec("team_id", "relation"))
    created = fixes.filter(pl.col("_ACTION") == "create")
    assert created["team_id/id"].to_list() == ["x.sales1"]


def test_a_many2many_missing_a_member_id_is_left_open_for_review() -> None:
    """A many2many with fewer ids than members is written neither way.

    The source names three members but carries only two external ids. Writing
    ``tag_ids/id`` with those two would drop the third member on import, and the
    value column ``tag_ids`` holds the source's raw database ids (which mean
    nothing in the target), so neither is written: the field is left out of the
    fix, open for review.
    """
    source = pl.DataFrame(
        {
            "ref": ["A"],
            "tag_ids": ["11,12,13"],  # three members, raw source database ids
            "tag_ids/id": ["t.one,t.two"],  # only two external ids
        }
    )
    target = pl.DataFrame(
        {
            "id": ["p.a"],
            "ref": ["A"],
            "tag_ids": ["21,22"],
            "tag_ids/id": ["t.one,t.three"],
        }
    )
    fixes = _rel_fix(source, target, FieldSpec("tag_ids", "relation", is_list=True))
    assert "tag_ids/id" not in fixes.columns  # the lossy id set is not written
    assert "tag_ids" not in fixes.columns  # nor the raw source database ids


def test_a_many2many_with_every_member_id_is_written_by_id() -> None:
    """When every member carries an external id, the many2many is written by id."""
    source = pl.DataFrame(
        {
            "ref": ["A"],
            "tag_ids": ["11,12"],
            "tag_ids/id": ["t.one,t.two"],  # one id per member
        }
    )
    target = pl.DataFrame(
        {
            "id": ["p.a"],
            "ref": ["A"],
            "tag_ids": ["21,22"],
            "tag_ids/id": ["t.one,t.three"],
        }
    )
    fixes = _rel_fix(source, target, FieldSpec("tag_ids", "relation", is_list=True))
    assert "tag_ids/id" in fixes.columns
    assert "tag_ids" not in fixes.columns


def test_reports_render_and_hide_the_machine_facing_columns() -> None:
    """Humans see the four columns that matter; machines still get the rest."""
    source = pl.DataFrame({"vat": ["A1"], "name": ["a"]})
    target = pl.DataFrame({"vat": ["A1"], "name": ["b"]})
    result = compare_frames(source, target, key="vat", fields=["name"])
    markdown = to_markdown(result, "res.partner")
    assert "| vat | field | source_value | target_value |" in markdown
    assert "target_row" not in markdown
    payload = to_json(result, "res.partner")
    assert '"clean": false' in payload
    assert "target_row" in payload  # still there for machines


def test_markdown_says_so_when_there_is_nothing_to_report() -> None:
    """A clean comparison still produces a readable report."""
    frame = pl.DataFrame({"vat": ["A1"], "name": ["a"]})
    result = compare_frames(frame, frame, key="vat", fields=["name"])
    assert "None on the compared fields." in to_markdown(result, "res.partner")


# --------------------------------------------------------------------------
# Reading the source file
# --------------------------------------------------------------------------


def test_csv_is_read_as_text_so_nothing_is_mangled_twice(tmp_path: Path) -> None:
    """Type inference on read would re-apply the mangling being looked for."""
    path = tmp_path / "rows.csv"
    path.write_text("code;qty\n007;1,50\n", encoding="utf-8")
    frame = read_source_file(str(path))
    assert frame.dtypes == [pl.String, pl.String]
    assert frame.row(0) == ("007", "1,50")


def test_excel_round_trip(tmp_path: Path) -> None:
    """A workbook reads back as text, leading zeros intact."""
    pytest.importorskip("fastexcel")
    pytest.importorskip("xlsxwriter")
    path = tmp_path / "rows.xlsx"
    pl.DataFrame({"code": ["007"], "qty": [1.5]}).write_excel(str(path))
    frame = read_source_file(str(path))
    assert frame.dtypes == [pl.String, pl.String]
    assert frame.row(0)[0] == "007"


def test_unreadable_file_is_reported_with_its_path(tmp_path: Path) -> None:
    """A read failure names the file."""
    with pytest.raises(CompareError, match="Could not read"):
        read_source_file(str(tmp_path / "missing.csv"))
