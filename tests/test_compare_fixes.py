"""Fix files that create source-only records and never blank a field (#428).

Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from fluvo.importer import _review_to_temp_csv
from fluvo.lib.compare import (
    ACTION_COLUMN,
    APPLY_COLUMN,
    CompareOptions,
    FieldSpec,
    _create_xmlid,
    build_fix_frame,
    compare_frames,
    creates_path,
    split_fixes,
)

FIELDS = [
    FieldSpec("name"),
    FieldSpec("email"),
    FieldSpec("company_id", "relation"),
    FieldSpec("active", "boolean"),
]


def _run(source: pl.DataFrame, target: pl.DataFrame, **kw: object) -> pl.DataFrame:
    result = compare_frames(source, target, key="name", fields=FIELDS[1:])
    return build_fix_frame(
        result,
        target,
        source=source,
        key=["name"],
        fields=FIELDS,
        model="res.partner",
        options=CompareOptions(),
        **kw,  # type: ignore[arg-type]
    )


SOURCE = pl.DataFrame(
    {
        "name": ["Alpha", "Beta", "Gamma"],
        "email": ["a@new.test", "b@x.test", "g@x.test"],
        "company_id": ["(3, 'Prod Co')", "(3, 'Prod Co')", "(4, 'New Co')"],
        "active": ["True", "False", "True"],
    }
)
TARGET = pl.DataFrame(
    {
        "id": ["base.alpha", "base.beta"],
        "name": ["Alpha", "Beta"],
        "email": ["a@old.test", "b@x.test"],
        "company_id": ["(1, 'Prod Co')", "(1, 'Prod Co')"],
        "active": ["True", "True"],
    }
)


def test_updates_carry_every_compared_field_not_just_the_differing_one() -> None:
    """An empty cell would clear the field on import, so none are left empty."""
    fixes = _run(SOURCE, TARGET)
    rows = {r["name"]: r for r in fixes.to_dicts()}
    alpha = rows["Alpha"]  # only email differs
    assert alpha[ACTION_COLUMN] == "update"
    assert alpha["id"] == "base.alpha"
    assert alpha["email"] == "a@new.test"
    assert alpha["company_id"] == "Prod Co"  # label, not the source's db id 3
    assert alpha["active"] == "1"
    beta = rows["Beta"]  # only active differs
    assert beta["email"] == "b@x.test" and beta["active"] == "0"


def test_source_only_records_become_creates_with_a_stable_id() -> None:
    """Records only the source has are written as creates (#428)."""
    fixes = _run(SOURCE, TARGET)
    gamma = next(r for r in fixes.to_dicts() if r["name"] == "Gamma")
    assert gamma[ACTION_COLUMN] == "create"
    assert gamma[APPLY_COLUMN] == "1"
    assert gamma["company_id"] == "New Co"
    assert gamma["id"] == _create_xmlid("res.partner", ["Gamma"])
    assert gamma["id"].startswith("__import__.fluvo_res_partner_gamma_")
    # Deterministic: the same record always gets the same id.
    assert (
        _run(SOURCE, TARGET).filter(pl.col("name") == "Gamma")["id"][0] == (gamma["id"])
    )


def test_creates_can_be_left_out() -> None:
    """include_creates=False keeps the pre-#428 scope: updates only."""
    fixes = _run(SOURCE, TARGET, include_creates=False)
    assert set(fixes[ACTION_COLUMN]) == {"update"}


def test_case_insensitive_compare_does_not_casefold_written_values() -> None:
    """Casefolding is for matching; the file keeps the source spelling."""
    source = pl.DataFrame({"name": ["Alpha"], "email": ["A@New.Test"]})
    target = pl.DataFrame({"id": ["m.a"], "name": ["alpha"], "email": ["x@y.z"]})
    opts = CompareOptions(case_insensitive=True)
    result = compare_frames(source, target, key="name", fields=["email"], options=opts)
    fixes = build_fix_frame(
        result,
        target,
        source=source,
        key=["name"],
        fields=[FieldSpec("name"), FieldSpec("email")],
        options=opts,
    )
    assert fixes["email"].to_list() == ["A@New.Test"]


def test_source_database_ids_are_never_written() -> None:
    """A '.id' column means nothing in another database and is dropped."""
    source = pl.DataFrame({"name": ["N"], "x/.id": ["7"], "email": ["e"]})
    target = pl.DataFrame(
        {"id": ["m.n"], "name": ["N"], "x/.id": ["9"], "email": ["f"]}
    )
    result = compare_frames(source, target, key="name", fields=["email", "x/.id"])
    fixes = build_fix_frame(
        result,
        target,
        source=source,
        key=["name"],
        fields=[FieldSpec("name"), FieldSpec("email"), FieldSpec("x/.id")],
    )
    assert "x/.id" not in fixes.columns


def test_nothing_to_fix_is_an_empty_frame_with_the_review_columns() -> None:
    """Identical sides give an empty frame that still has a stable header."""
    fixes = _run(TARGET.drop("id"), TARGET)
    assert fixes.is_empty()
    assert fixes.columns[:3] == [ACTION_COLUMN, APPLY_COLUMN, "id"]


def test_import_honours_apply_and_drops_review_columns(tmp_path: Path) -> None:
    """Switched-off rows are left out; _ACTION and _APPLY never reach Odoo."""
    src = tmp_path / "fix.csv"
    src.write_text(
        "_ACTION;_APPLY;id;name\n"
        "update;1;m.a;A\n"
        "create;0;m.b;B\n"
        "create;;m.c;C\n"
        "update;No;m.d;D\n"
    )
    tmp = _review_to_temp_csv(str(src), ";", "utf-8")
    assert tmp is not None
    try:
        frame = pl.read_csv(tmp, separator=";", infer_schema_length=0)
        assert frame.columns == ["id", "name"]
        assert frame["id"].to_list() == ["m.a", "m.c"]  # empty counts as on
    finally:
        Path(tmp).unlink()


def test_import_without_review_columns_is_untouched(tmp_path: Path) -> None:
    """An ordinary file needs no temporary copy."""
    src = tmp_path / "plain.csv"
    src.write_text("id;name\nm.a;A\n")
    assert _review_to_temp_csv(str(src), ";", "utf-8") is None


def test_record_without_external_id_is_addressed_by_database_id() -> None:
    """A record created in the UI has no external id: use its database id.

    Leaving the row unaddressed would make the import try to create it again.
    Every update row then carries `.id` (an empty `.id` breaks Odoo 16/17), and
    creates move to a separate file without that column.
    """
    source = pl.DataFrame({"key": ["a", "b", "c", "n"], "value": ["1", "2", "3", "4"]})
    target = pl.DataFrame(
        {
            "id": ["base.a", "", None],
            ".id": ["11", "12", "13"],
            "key": ["a", "b", "c"],
            "value": ["x", "x", "x"],
        }
    )
    result = compare_frames(source, target, key="key", fields=["value"])
    fixes = build_fix_frame(
        result,
        target,
        source=source,
        key=["key"],
        fields=[FieldSpec("key"), FieldSpec("value")],
        model="ir.config_parameter",
    )
    assert fixes.columns[:4] == [ACTION_COLUMN, APPLY_COLUMN, "id", ".id"]
    main, creates = split_fixes(fixes)
    rows = {r["key"]: (r["id"], r[".id"]) for r in main.to_dicts()}
    assert rows == {"a": ("base.a", "11"), "b": ("", "12"), "c": ("", "13")}
    assert creates is not None and ".id" not in creates.columns
    assert creates["key"].to_list() == ["n"]
    expected = Path("d", "02_x_fixes_creates.csv")
    assert Path(creates_path(str(Path("d", "02_x_fixes.csv")))) == expected


def test_database_id_column_only_when_needed() -> None:
    """With external ids on every record the file keeps one id column."""
    source = pl.DataFrame({"key": ["a", "n"], "value": ["1", "2"]})
    target = pl.DataFrame(
        {"id": ["base.a"], ".id": ["11"], "key": ["a"], "value": ["x"]}
    )
    result = compare_frames(source, target, key="key", fields=["value"])
    fixes = build_fix_frame(
        result,
        target,
        source=source,
        key=["key"],
        fields=[FieldSpec("key"), FieldSpec("value")],
        model="x.y",
    )
    assert ".id" not in fixes.columns
    main, creates = split_fixes(fixes)
    assert creates is None and main.height == 2
