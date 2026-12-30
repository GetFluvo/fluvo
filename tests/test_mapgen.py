"""Tests for `fluvo mapgen` — the mapping-skeleton generator."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib import mapgen
from fluvo.lib.mapping import parse_mapping

_FIELDS: dict[str, dict[str, Any]] = {
    "name": {"type": "char", "string": "Name", "required": True},
    "email": {"type": "char", "string": "Email Address"},
    "customer_rank": {"type": "integer", "string": "Customer Rank"},
    "category_id": {
        "type": "many2many",
        "string": "Tags",
        "relation": "res.partner.category",
    },
    "parent_id": {
        "type": "many2one",
        "string": "Related Company",
        "relation": "res.partner",
    },
    "company_id": {
        "type": "many2one",
        "string": "Company",
        "relation": "res.company",
        "required": True,
    },
    "image_1920": {"type": "binary", "string": "Image"},
    "display_name": {
        "type": "char",
        "string": "Display Name",
        "readonly": True,
        "store": False,
    },
    # Computed WITH an inverse (store False, readonly False) — importable.
    "standard_price": {
        "type": "float",
        "string": "Cost",
        "readonly": False,
        "store": False,
    },
    # Stored but read-only (store True, readonly True) — importable via RPC.
    "date_done": {
        "type": "datetime",
        "string": "Done",
        "readonly": True,
        "store": True,
    },
    "child_ids": {"type": "one2many", "string": "Contacts", "relation": "res.partner"},
}


def test_copies_scalars_and_suggests_relations() -> None:
    """A scalar column becomes a copy; a relational one an xmlid suggestion."""
    text, report = mapgen.generate_mapping(
        ["ref", "name", "email", "customer_rank", "category_id"],
        _FIELDS,
        model="res.partner",
    )
    assert report.id_from == "ref"
    assert ("name", "name") in report.copied
    assert ("customer_rank", "customer_rank") in report.copied
    assert ("category_id", "category_id") in report.relational
    # The relation column must be `<field>/id` so Odoo resolves the external id.
    assert "category_id/id: {xmlid: {prefix: __import__, from: category_id}}" in text


def test_matches_a_column_to_a_field_label() -> None:
    """A column matching a field's label (not its name) is mapped to that field."""
    _, report = mapgen.generate_mapping(
        ["ref", "Email Address"], _FIELDS, model="res.partner"
    )
    assert ("Email Address", "email") in report.copied


def test_unmatched_column_is_ignored() -> None:
    """A column with no matching field lands under ignore, not a wrong copy."""
    text, report = mapgen.generate_mapping(
        ["ref", "legacy_note"], _FIELDS, model="res.partner"
    )
    assert "legacy_note" in report.ignored
    assert "legacy_note" in text


def test_binary_field_is_not_auto_copied() -> None:
    """A binary field needs a dedicated rule, so the column is ignored, not copied."""
    _, report = mapgen.generate_mapping(
        ["ref", "image_1920"], _FIELDS, model="res.partner"
    )
    assert "image_1920" in report.ignored
    assert all(f != "image_1920" for _, f in report.copied)


def test_computed_without_inverse_is_ignored_not_copied() -> None:
    """A computed field with no inverse (display_name) is ignored with a note."""
    text, report = mapgen.generate_mapping(
        ["ref", "display_name"], _FIELDS, model="res.partner"
    )
    assert "display_name" in report.ignored
    assert all(f != "display_name" for _, f in report.copied)
    assert "no inverse" in text


def test_computed_with_inverse_is_copied() -> None:
    """A non-stored field that is not read-only (an inverse) is importable."""
    text, report = mapgen.generate_mapping(
        ["ref", "standard_price"], _FIELDS, model="product.template"
    )
    assert ("standard_price", "standard_price") in report.copied
    assert "standard_price" not in report.ignored
    assert "standard_price: standard_price" in text


def test_stored_readonly_field_is_copied_with_a_warning_note() -> None:
    """A stored read-only field is importable via RPC, so copied with a note."""
    text, report = mapgen.generate_mapping(
        ["ref", "date_done"], _FIELDS, model="stock.move"
    )
    assert ("date_done", "date_done") in report.copied
    assert "read-only but stored" in text


def test_one2many_is_ignored_not_an_xmlid() -> None:
    """A one2many rarely maps from one column, so it is ignored with a note."""
    text, report = mapgen.generate_mapping(
        ["ref", "child_ids"], _FIELDS, model="res.partner"
    )
    assert "child_ids" in report.ignored
    assert all(f != "child_ids" for _, f in report.relational)
    assert "one2many" in text


def test_second_column_for_the_same_field_is_ignored() -> None:
    """Two columns matching one field: the first wins, the second is ignored."""
    fields: dict[str, dict[str, Any]] = {"name": {"type": "char", "string": "Name"}}
    _, report = mapgen.generate_mapping(
        ["ref", "name", "Name"], fields, model="res.partner"
    )
    assert len(report.copied) == 1
    assert report.ignored == ["Name"]


def test_required_fields_split_by_server_default() -> None:
    """With defaults known, a defaulted required field is not flagged as hard."""
    _, report = mapgen.generate_mapping(
        ["ref", "email"],
        _FIELDS,
        model="res.partner",
        defaults={"company_id": 1},
    )
    assert report.defaults_known is True
    assert "name" in report.missing_required  # required, no default
    assert "company_id" not in report.missing_required
    assert "company_id" in report.required_with_default


def test_required_fields_without_defaults_info_are_tentative() -> None:
    """Without defaults, every unmapped required field is listed (phrased "may")."""
    text, report = mapgen.generate_mapping(
        ["ref", "email"], _FIELDS, model="res.partner"
    )
    assert report.defaults_known is False
    assert "name" in report.missing_required
    assert "company_id" in report.missing_required
    assert "defaults were not checked" in text


def test_guessed_id_emits_a_warning() -> None:
    """With no --id-from and no id-like column, the fallback is flagged, not silent."""
    text, report = mapgen.generate_mapping(
        ["name", "email"], _FIELDS, model="res.partner"
    )
    assert report.id_from == "name"
    assert report.id_from_guessed is True
    assert "WARNING" in text


def test_explicit_id_from_must_be_a_column() -> None:
    """An --id-from that is not a source column is rejected."""
    with pytest.raises(ValueError, match="id-from"):
        mapgen.generate_mapping(
            ["a", "b"], _FIELDS, model="res.partner", id_from="missing"
        )


def test_no_matches_emits_an_empty_columns_mapping() -> None:
    """Zero matches emit `columns: {}` (valid YAML), not a bare comment (null)."""
    text, _ = mapgen.generate_mapping(["ref"], _FIELDS, model="res.partner")
    loaded = yaml.safe_load(text)
    assert loaded["columns"] == {}
    spec = parse_mapping(loaded, where="test")
    assert spec.columns == {}


def test_generated_mapping_parses_with_parse_mapping() -> None:
    """The generated text is a structurally valid mapping (round-trips)."""
    text, _ = mapgen.generate_mapping(
        ["ref", "name", "category_id", "legacy"], _FIELDS, model="res.partner"
    )
    spec = parse_mapping(yaml.safe_load(text), where="test")
    assert spec.model == "res.partner"
    assert spec.id_from == "ref"
    assert "name" in spec.columns and "category_id/id" in spec.columns
    assert "legacy" in spec.ignore


def test_relation_compiles_to_an_external_id_column() -> None:
    """A relation compiles to a `<field>/id` output column holding the xml id."""
    from fluvo.lib.mapping import compile_mapping

    text, _ = mapgen.generate_mapping(
        ["ref", "category_id"], _FIELDS, model="res.partner"
    )
    spec = parse_mapping(yaml.safe_load(text), where="test")
    compiled = compile_mapping(spec)
    assert "category_id/id" in compiled  # named for Odoo to resolve the id
    value = compiled["category_id/id"]({"category_id": "7"}, {})
    assert value == "__import__.7"  # the external id, not the raw "7"


# Names YAML would read back as a non-string (bool/null/number/date) if bare,
# plus names with quotes/spaces — all must survive as the exact source string.
_TRICKY = [
    "No",
    "no",
    "Yes",
    "N",
    "Y",
    "on",
    "off",
    "true",
    "false",
    "null",
    "~",
    "123",
    "0x1F",
    "1.5",
    "2020-01-01",
    "10:30",
    "col with spaces",
    "weird'quote",
    "Nr.",
]


@pytest.mark.parametrize("colname", _TRICKY)
def test_ambiguous_names_round_trip_as_strings(colname: str) -> None:
    """A tricky column name survives YAML as the exact string, as key and value."""
    fields: dict[str, dict[str, Any]] = {
        "ref": {"type": "char", "string": "Ref"},
        colname: {"type": "char", "string": f"Label {colname}"},
    }
    text, _ = mapgen.generate_mapping(
        ["ref", colname], fields, model="res.partner", id_from="ref"
    )
    loaded = yaml.safe_load(text)
    # The source column name is read back verbatim, as a mapping key (when it is
    # also the field name it matched) or as an ignore entry.
    in_columns = colname in loaded["columns"]
    in_ignore = colname in loaded.get("ignore", [])
    assert in_columns or in_ignore
    parse_mapping(loaded, where="test")  # never raises on a well-formed draft


def test_yaml_scalar_quotes_ambiguous_keeps_plain() -> None:
    """The quoter leaves a plain identifier bare and quotes anything ambiguous."""
    assert mapgen._yaml_scalar("customer_rank") == "customer_rank"
    assert mapgen._yaml_scalar("No") == "'No'"
    assert mapgen._yaml_scalar("123") == "'123'"
    assert mapgen._yaml_scalar("a'b") == "'a''b'"
    assert mapgen._yaml_scalar("") == "''"


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_mapgen_cmd_writes_a_mapping_file(mock_conn_factory: MagicMock) -> None:
    """The command reads the header and model and writes a parseable mapping."""
    mock_model = MagicMock()
    mock_model.fields_get.return_value = _FIELDS
    mock_model.default_get.return_value = {"company_id": 1}
    mock_conn = MagicMock()
    mock_conn.get_model.return_value = mock_model
    mock_conn_factory.return_value = mock_conn

    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("conn.conf").write_text("[Connection]\n")
        Path("src.csv").write_text("ref;name;email;category_id;legacy\n1;A;a@x;5;z\n")
        result = runner.invoke(
            __main__.cli,
            [
                "mapgen",
                "--connection-file",
                "conn.conf",
                "--model",
                "res.partner",
                "--file",
                "src.csv",
                "-o",
                "map.yml",
            ],
        )
        assert result.exit_code == 0, result.output
        spec = parse_mapping(yaml.safe_load(Path("map.yml").read_text()), where="t")
    assert spec.model == "res.partner"
    assert "name" in spec.columns
    assert "legacy" in spec.ignore
