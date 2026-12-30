"""Tests for `fluvo mapgen` — the mapping-skeleton generator."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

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
    "image_1920": {"type": "binary", "string": "Image"},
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
    assert "{xmlid: {prefix: __import__, from: category_id}}" in text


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


def test_second_column_for_the_same_field_is_ignored() -> None:
    """Two columns matching one field: the first wins, the second is ignored."""
    fields: dict[str, dict[str, Any]] = {"name": {"type": "char", "string": "Name"}}
    _, report = mapgen.generate_mapping(
        ["ref", "name", "Name"], fields, model="res.partner"
    )
    assert len(report.copied) == 1
    assert report.ignored == ["Name"]


def test_required_fields_without_a_column_are_reported() -> None:
    """A required field no column fills is listed so the author can add a rule."""
    _, report = mapgen.generate_mapping(["ref", "email"], _FIELDS, model="res.partner")
    assert "name" in report.missing_required


def test_explicit_id_from_must_be_a_column() -> None:
    """An --id-from that is not a source column is rejected."""
    import pytest

    with pytest.raises(ValueError, match="id-from"):
        mapgen.generate_mapping(
            ["a", "b"], _FIELDS, model="res.partner", id_from="missing"
        )


def test_generated_mapping_parses_with_parse_mapping() -> None:
    """The generated text is a structurally valid mapping (round-trips)."""
    text, _ = mapgen.generate_mapping(
        ["ref", "name", "category_id", "legacy"], _FIELDS, model="res.partner"
    )
    spec = parse_mapping(yaml.safe_load(text), where="test")
    assert spec.model == "res.partner"
    assert spec.id_from == "ref"
    assert "name" in spec.columns and "category_id" in spec.columns
    assert "legacy" in spec.ignore


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_mapgen_cmd_writes_a_mapping_file(mock_conn_factory: MagicMock) -> None:
    """The command reads the header and model and writes a parseable mapping."""
    mock_model = MagicMock()
    mock_model.fields_get.return_value = _FIELDS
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
