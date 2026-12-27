"""Tests for comparing two Odoo instances — ``--against-connection`` (#350).

The comparator itself is covered in ``test_compare.py``; what is new here is the
second *source adapter*. So these tests are about the seam: which side is read
with which settings, what happens when the two instances disagree about a field,
and that the spreadsheet-only options are refused rather than quietly ignored.

No connection is ever opened: both exports and ``fields_get`` are stubbed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import polars as pl
import pytest

from fluvo.lib.compare import (
    ANGLO,
    CompareError,
    CompareOptions,
    CompareResult,
    read_source_odoo,
    run_compare,
    to_markdown,
)

_TARGET = "target.conf"
_SOURCE = "source.conf"


def _fields(**overrides: dict[str, Any]) -> dict[str, Any]:
    """A small ``fields_get`` stub, with per-test overrides."""
    base: dict[str, Any] = {
        "ref": {"type": "char"},
        "name": {"type": "char"},
        "credit_limit": {"type": "float"},
        "active": {"type": "boolean"},
        "type": {
            "type": "selection",
            "selection": [["contact", "Contact"], ["invoice", "Invoice Address"]],
        },
    }
    base.update(overrides)
    return base


@contextmanager
def _odoo(
    source: pl.DataFrame,
    target: pl.DataFrame,
    *,
    source_fields: dict[str, Any] | None = None,
    target_fields: dict[str, Any] | None = None,
) -> Iterator[MagicMock]:
    """Stub both instances: ``fields_get`` per side, and both exports.

    Yields:
        MagicMock: the patched ``export_dataframe``, so a test can assert on the
        domain and context each side was read with.
    """

    def _connect(config: Any) -> MagicMock:
        connection = MagicMock()
        wanted = source_fields if config == _SOURCE else target_fields
        connection.get_model.return_value.fields_get.return_value = (
            wanted if wanted is not None else _fields()
        )
        return connection

    def _export(config: Any, model: str, fields: list[str], **_: Any) -> pl.DataFrame:
        frame = source if config == _SOURCE else target
        return frame.select([c for c in frame.columns if c in fields])

    with (
        patch("fluvo.lib.compare._connect", side_effect=_connect),
        patch("fluvo.dataframe.export_dataframe", side_effect=_export) as export,
    ):
        yield export


def _run(**kwargs: Any) -> CompareResult:
    """``run_compare`` against the two stubbed instances."""
    kwargs.setdefault("config", _TARGET)
    kwargs.setdefault("model", "res.partner")
    kwargs.setdefault("file", None)
    kwargs.setdefault("key", "ref")
    kwargs.setdefault("against_connection", _SOURCE)
    return run_compare(**kwargs)


# ---------------------------------------------------------------------------
# Choosing a source
# ---------------------------------------------------------------------------


def test_exactly_one_source_is_required() -> None:
    """Neither source, or both, is a setup error rather than a guess."""
    with pytest.raises(CompareError, match="exactly one source"):
        run_compare(config=_TARGET, model="res.partner", file=None, key="ref")
    with pytest.raises(CompareError, match="exactly one source"):
        run_compare(
            config=_TARGET,
            model="res.partner",
            file="rows.csv",
            key="ref",
            against_connection=_SOURCE,
            fields="name",
        )


def test_fields_must_be_named_when_both_sides_are_odoo() -> None:
    """There are no file columns to infer from, and 'every field' is noise."""
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    with _odoo(frame, frame), pytest.raises(CompareError, match="--fields is required"):
        _run()


def test_column_map_is_refused_for_an_odoo_source() -> None:
    """--map renames spreadsheet headers; an Odoo source has field names."""
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    with _odoo(frame, frame), pytest.raises(CompareError, match="--map"):
        _run(fields="name", column_map={"Naam": "name"})


# ---------------------------------------------------------------------------
# Reading the two sides
# ---------------------------------------------------------------------------


def test_only_the_target_is_exported_with_an_addressing_column() -> None:
    """The source carries no ``id``: a fix file addresses records in the target.

    It is read with a ``.id`` lever so the read never falls to ``export_data``,
    which would write ``__export__`` ids back into the source; that lever is
    dropped before the comparison and is not the target's addressing ``id``.
    """
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"], "id": ["__e.a"]})
    with _odoo(frame, frame) as export:
        result = _run(fields="name")
    by_config = {call.args[0]: call.args[2] for call in export.call_args_list}
    assert by_config[_SOURCE] == ["ref", "name", ".id"]
    assert "id" not in by_config[_SOURCE]
    assert ".id" not in result.only_in_source.columns
    assert by_config[_TARGET][:2] == ["id", ".id"]


def test_relation_fields_are_read_and_compared_on_external_id() -> None:
    """A relation field's external id is read on both sides and decides equality."""
    relation = {"type": "many2one", "relation": "product.category"}
    src = pl.DataFrame(
        {
            "ref": ["A"],
            "categ_id": ["Management / Sales"],
            "categ_id/id": ["base.cat_sales"],
        }
    )
    tgt = pl.DataFrame(
        {
            "ref": ["A"],
            "categ_id": ["Operations / Sales"],
            "categ_id/id": ["base.cat_sales"],
            "id": ["__e.a"],
        }
    )
    with _odoo(
        src,
        tgt,
        source_fields=_fields(categ_id=relation),
        target_fields=_fields(categ_id=relation),
    ) as export:
        result = _run(fields="categ_id")
    by_config = {call.args[0]: call.args[2] for call in export.call_args_list}
    assert "categ_id/id" in by_config[_SOURCE]
    assert "categ_id/id" in by_config[_TARGET]
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1


def test_source_reads_relation_ids_through_the_read_lever() -> None:
    """The source requests '.id' so 'field/id' rides the read+enrich path (#B3).

    Without '.id' the source export falls to Odoo's ``export_data``, which mints
    ``__export__`` ids in the (usually production) source, and is rejected outright
    when a selection field forces the read method. '.id' is a mode lever only, so
    it must not survive into the compared frame.
    """
    relation = {"type": "many2one", "relation": "product.category"}
    src = pl.DataFrame(
        {
            "ref": ["A"],
            "type": ["contact"],
            "categ_id": ["Sales"],
            "categ_id/id": ["base.cat_sales"],
        }
    )
    tgt = pl.DataFrame(
        {
            "ref": ["A"],
            "type": ["contact"],
            "categ_id": ["Revenue"],  # renamed, but the same external id
            "categ_id/id": ["base.cat_sales"],
            "id": ["__e.a"],
        }
    )
    with _odoo(
        src,
        tgt,
        source_fields=_fields(categ_id=relation),
        target_fields=_fields(categ_id=relation),
    ) as export:
        result = _run(fields="type,categ_id")
    source_fields = {call.args[0]: call.args[2] for call in export.call_args_list}[
        _SOURCE
    ]
    assert ".id" in source_fields
    assert "categ_id/id" in source_fields
    # The lever is dropped before comparison; it is never a compared column.
    assert ".id" not in result.only_in_source.columns
    assert result.stats.id_equal_cells == 1


def test_a_named_subfield_disables_source_id_enrichment() -> None:
    """A non-xmlid sub-field the user named blocks enrichment, so id match is off."""
    relation = {"type": "many2one", "relation": "product.category"}
    src = pl.DataFrame({"ref": ["A"], "categ_id": ["Sales"], "parent_id/name": ["X"]})
    tgt = pl.DataFrame(
        {"ref": ["A"], "categ_id": ["Sales"], "parent_id/name": ["X"], "id": ["__e.a"]}
    )
    with _odoo(
        src,
        tgt,
        source_fields=_fields(categ_id=relation, parent_id={"type": "many2one"}),
        target_fields=_fields(categ_id=relation, parent_id={"type": "many2one"}),
    ) as export:
        _run(fields="categ_id,parent_id/name")
    source_fields = {call.args[0]: call.args[2] for call in export.call_args_list}[
        _SOURCE
    ]
    assert ".id" not in source_fields
    assert "categ_id/id" not in source_fields


def test_no_relation_id_match_does_not_read_the_external_id() -> None:
    """With the option off, the extra id column is not requested."""
    relation = {"type": "many2one", "relation": "product.category"}
    src = pl.DataFrame({"ref": ["A"], "categ_id": ["Sales"]})
    tgt = pl.DataFrame({"ref": ["A"], "categ_id": ["Sales"], "id": ["__e.a"]})
    with _odoo(
        src,
        tgt,
        source_fields=_fields(categ_id=relation),
        target_fields=_fields(categ_id=relation),
    ) as export:
        _run(fields="categ_id", options=CompareOptions(relation_id_match=False))
    by_config = {call.args[0]: call.args[2] for call in export.call_args_list}
    assert "categ_id/id" not in by_config[_SOURCE]
    assert "categ_id/id" not in by_config[_TARGET]


def test_the_source_domain_defaults_to_the_target_domain() -> None:
    """One --domain covers both sides, which is the usual migration case."""
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    domain = [["active", "in", [True, False]]]
    with _odoo(frame, frame) as export:
        _run(fields="name", domain=domain)
    for call in export.call_args_list:
        assert call.kwargs["domain"] == domain


def test_the_source_domain_can_be_set_independently() -> None:
    """Including to empty, so 'no filter on the source' is expressible."""
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    with _odoo(frame, frame) as export:
        _run(
            fields="name",
            domain=[["active", "=", True]],
            against_domain=[],
            against_context={"lang": "nl_NL"},
        )
    calls = {call.args[0]: call.kwargs for call in export.call_args_list}
    assert calls[_SOURCE]["domain"] == []
    assert calls[_SOURCE]["context"] == {"lang": "nl_NL"}
    assert calls[_TARGET]["domain"] == [["active", "=", True]]


def test_read_source_odoo_deduplicates_and_casts_to_text() -> None:
    """A field named twice is exported once, and everything comes back String.

    A ``.id`` lever is appended so the read never falls to ``export_data``.
    """
    frame = pl.DataFrame({"ref": ["A"], "credit_limit": [1.0]})
    with patch("fluvo.dataframe.export_dataframe", return_value=frame) as export:
        out = read_source_odoo(_SOURCE, "res.partner", ["ref", "credit_limit", "ref"])
    assert export.call_args.args[2] == ["ref", "credit_limit", ".id"]
    assert out.dtypes == [pl.String, pl.String]


def test_read_source_odoo_always_adds_the_read_path_lever() -> None:
    """The ``.id`` lever is added unconditionally, so the read is never export_data.

    Shapes that cannot ride the read path are refused earlier by
    :func:`run_compare`, so there is no case here where the lever must be left off.
    """
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    with patch("fluvo.dataframe.export_dataframe", return_value=frame) as export:
        read_source_odoo(_SOURCE, "res.partner", ["ref", "name"])
    assert export.call_args.args[2] == ["ref", "name", ".id"]


def test_a_failing_source_export_says_which_side_failed() -> None:
    """Two connections means 'the export failed' is no longer enough."""
    from fluvo.dataframe import FluvoError

    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})

    def _export(config: Any, *args: Any, **kwargs: Any) -> pl.DataFrame:
        if config == _SOURCE:
            raise FluvoError("boom")
        return frame

    connection = MagicMock()
    connection.get_model.return_value.fields_get.return_value = _fields()
    with (
        patch("fluvo.lib.compare._connect", return_value=connection),
        patch("fluvo.dataframe.export_dataframe", side_effect=_export),
        pytest.raises(CompareError, match="source Odoo: boom"),
    ):
        _run(fields="name")


# ---------------------------------------------------------------------------
# A compare never writes to either instance
# ---------------------------------------------------------------------------


def _rel_fields() -> dict[str, Any]:
    """The ``fields_get`` stub plus ``id`` and a many2one and many2many relation."""
    fields = _fields()
    fields["id"] = {"type": "integer"}
    fields["country_id"] = {"type": "many2one", "relation": "res.country"}
    fields["category_id"] = {"type": "many2many", "relation": "res.partner.category"}
    fields["parent_id"] = {"type": "many2one", "relation": "res.partner"}
    return fields


# Every column any shape below might read, so the stubbed export can serve it.
_ALL_COLUMNS = pl.DataFrame(
    {
        "ref": ["A", "B"],
        "name": ["Acme", "Beta"],
        "id": ["x.a", "x.b"],
        ".id": ["1", "2"],
        "type": ["contact", "contact"],
        "country_id": ["NL", "BE"],
        "country_id/id": ["c.nl", "c.be"],
        "category_id": ["1,2", "1"],
        "category_id/id": ["t.v,t.g", "t.v"],
    }
)


@pytest.mark.parametrize("key", ["id", "ref", "name", "country_id"])
@pytest.mark.parametrize(
    "fields",
    [
        "name",
        "country_id",
        "category_id",
        "type",
        "type,country_id",
        "country_id/id",
        "category_id/id",
        "country_id,country_id/id",
        "id,name",
    ],
)
def test_no_readable_shape_can_reach_export_data(key: str, fields: str) -> None:
    """Every readable shape forces Fluvo's read path on both sides.

    Odoo's ``export_data`` mints and stores ``__export__`` ids in the instance;
    Fluvo falls to it only when no ``.id`` lever (and no technical field) forces
    the read method. The stubbed export fails unless that lever is in the header,
    so any shape that would reach ``export_data`` — on the source or the target —
    fails this test.
    """
    seen: list[Any] = []

    def _guard(config: Any, model: str, header: list[str], **_: Any) -> pl.DataFrame:
        seen.append(config)
        assert ".id" in header, f"{config} would reach export_data: {header}"
        return _ALL_COLUMNS.select([c for c in _ALL_COLUMNS.columns if c in header])

    def _connect(config: Any) -> MagicMock:
        connection = MagicMock()
        connection.get_model.return_value.fields_get.return_value = _rel_fields()
        return connection

    with (
        patch("fluvo.lib.compare._connect", side_effect=_connect),
        patch("fluvo.dataframe.export_dataframe", side_effect=_guard),
    ):
        _run(key=key, fields=fields, options=CompareOptions())
    assert set(seen) == {_SOURCE, _TARGET}  # both sides really were read


@pytest.mark.parametrize("key", ["id", "ref"])
@pytest.mark.parametrize(
    "fields",
    [
        "country_id/name",
        "category_id/name",
        "country_id/name,country_id/id",
        "country_id/name,type",
    ],
)
def test_a_display_subfield_is_refused_rather_than_written(
    key: str, fields: str
) -> None:
    """A display sub-field can ride only ``export_data``, so it is refused up front.

    The read path gives a relation's label from the bare field and its id from
    ``field/id``; ``country_id/name`` needs ``export_data``, which writes
    ``__export__`` ids. run_compare refuses it before any read, source and target
    alike, rather than silently writing to either instance.
    """
    frame = _ALL_COLUMNS
    with (
        patch("fluvo.lib.compare._connect", side_effect=_mock_connect(_rel_fields())),
        patch("fluvo.dataframe.export_dataframe", return_value=frame) as export,
        pytest.raises(CompareError, match="read-only and cannot resolve"),
    ):
        _run(key=key, fields=fields)
    export.assert_not_called()  # refused before either side was read


@pytest.mark.parametrize(
    "fields",
    [
        "parent_id/country_id/id",
        "parent_id/country_id/.id",
        "parent_id/country_id/name",
    ],
)
def test_a_nested_relation_path_is_refused_not_read_as_the_wrong_column(
    fields: str,
) -> None:
    """A two-step path would be read as the one-step ``parent_id/id`` — refuse it.

    ``parent_id/country_id/id`` is neither the parent's id nor the country's: the
    read path cannot follow the chain, and silently reading it as ``parent_id/id``
    answers a different question. It is refused before any read rather than
    returning a wrong comparison.
    """
    with (
        patch("fluvo.lib.compare._connect", side_effect=_mock_connect(_rel_fields())),
        patch("fluvo.dataframe.export_dataframe", return_value=_ALL_COLUMNS) as export,
        pytest.raises(CompareError, match="nested relation path"),
    ):
        _run(key="ref", fields=fields)
    export.assert_not_called()


def test_a_subfield_used_as_both_key_and_field_is_named_once_in_the_error() -> None:
    """A column given as both the key and a field must not be listed twice."""
    with (
        patch("fluvo.lib.compare._connect", side_effect=_mock_connect(_rel_fields())),
        patch("fluvo.dataframe.export_dataframe", return_value=_ALL_COLUMNS),
        pytest.raises(CompareError) as excinfo,
    ):
        _run(key="country_id/name", fields="country_id/name")
    message = str(excinfo.value)
    assert message.count("country_id/name") == 1


def _mock_connect(fields: dict[str, Any]) -> Any:
    """A ``_connect`` side effect whose ``fields_get`` returns ``fields``."""

    def _connect(config: Any) -> MagicMock:
        connection = MagicMock()
        connection.get_model.return_value.fields_get.return_value = fields
        return connection

    return _connect


# ---------------------------------------------------------------------------
# Where the two instances disagree
# ---------------------------------------------------------------------------


def test_a_field_missing_on_the_source_is_explained_not_crashed() -> None:
    """The instances differing is the normal case, so say so clearly."""
    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    without = _fields()
    del without["credit_limit"]
    with (
        _odoo(frame, frame, source_fields=without),
        pytest.raises(CompareError, match="source Odoo's 'res.partner' has no field"),
    ):
        _run(fields="name,credit_limit")


def test_a_type_mismatch_warns_and_uses_the_targets_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An integer here and a char there is worth saying out loud."""
    source = pl.DataFrame({"ref": ["A"], "credit_limit": ["1000"]})
    target = pl.DataFrame({"ref": ["A"], "credit_limit": ["1000.0"]})
    mismatched = _fields(credit_limit={"type": "char"})
    with _odoo(source, target, source_fields=mismatched), caplog.at_level("WARNING"):
        result = _run(fields="credit_limit")
    assert "credit_limit" in caplog.text
    assert "'char'" in caplog.text
    # The target says float, so 1000 and 1000.0 are the same number.
    assert result.stats.differing_cells == 0


# ---------------------------------------------------------------------------
# The locale question does not apply
# ---------------------------------------------------------------------------


def test_both_sides_are_read_as_odoo_writes_whatever_the_options_say() -> None:
    """Odoo writes dot decimals and ISO dates in every language.

    A caller that passes a spreadsheet locale anyway must not have it applied to
    an Odoo source: under the Dutch rule the dot in ``1.000`` is a thousands
    separator, which would read Odoo's one-point-nought as a thousand.
    """
    source = pl.DataFrame({"ref": ["A"], "credit_limit": ["1.000"]})
    target = pl.DataFrame({"ref": ["A"], "credit_limit": ["1.0"]})
    with _odoo(source, target):
        result = _run(
            fields="credit_limit",
            options=CompareOptions(locale=ANGLO, date_order="mdy"),
        )
    assert result.stats.differing_cells == 0


def test_the_report_names_the_two_instances_not_a_file() -> None:
    """'Only in file' would be a lie when the source is an Odoo."""
    source = pl.DataFrame({"ref": ["A", "B"], "name": ["Acme", "Beta"]})
    target = pl.DataFrame({"ref": ["A"], "name": ["Acme"]})
    with _odoo(source, target):
        result = _run(fields="name", fmt="markdown")
    report = to_markdown(
        result, "res.partner", source_label="source Odoo", target_label="target Odoo"
    )
    assert "Only in source Odoo | 1" in report
    assert "file" not in report


# ---------------------------------------------------------------------------
# The whole point
# ---------------------------------------------------------------------------


def test_version_drift_between_two_instances_is_not_a_difference() -> None:
    """The acceptance bar: only the one real edit is reported.

    Every cell below is written differently by the two instances -- a float that
    gained a decimal, a boolean rendered as a word, a selection rendered as its
    label -- and exactly one value genuinely changed.
    """
    source = pl.DataFrame(
        {
            "ref": ["0010", "0011", "0012"],
            "name": ["Acme", "Beta", "Gamma"],
            "credit_limit": ["1000", "0", "2.5"],
            "active": ["True", "False", "1"],
            "type": ["Contact", "contact", "Invoice Address"],
        }
    )
    target = pl.DataFrame(
        {
            "id": ["__e.a", "__e.b", "__e.c"],
            "ref": ["10", "0011", "0012"],
            "name": ["Acme", "Beta", "Gamma BV"],
            "credit_limit": ["1000.0", "", "2.50"],
            "active": ["1", "0", "True"],
            "type": ["contact", "Contact", "invoice"],
        }
    )
    with _odoo(source, target):
        result = _run(fields="name,credit_limit,active,type")
    assert result.stats.matched_records == 3
    assert result.stats.differing_cells == 1
    assert result.differences["field"].to_list() == ["name"]
    assert result.differences["target_value"].to_list() == ["Gamma BV"]


def test_run_compare_reports_phases() -> None:
    """run_compare drives the reporter through its phases in order (#363)."""
    from unittest.mock import MagicMock

    frame = pl.DataFrame({"ref": ["A"], "name": ["Acme"], "id": ["__e.a"]})
    reporter = MagicMock()
    with _odoo(frame, frame):
        _run(fields="name", reporter=reporter)
    phases = [c.args[0] for c in reporter.on_phase.call_args_list]
    assert phases == ["connecting", "reading source", "reading target", "comparing"]
