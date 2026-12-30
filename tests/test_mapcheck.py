"""Tests for `fluvo mapcheck` — validating a mapping against source and target."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib.mapping import parse_mapping, validate_against_target

_FIELDS: dict[str, dict[str, Any]] = {
    "name": {"type": "char", "string": "Name", "required": True},
    "email": {"type": "char", "string": "Email"},
    "company_id": {"type": "many2one", "string": "Company", "required": True},
    "parent_id": {"type": "many2one", "string": "Parent", "relation": "res.partner"},
    "display_name": {
        "type": "char",
        "string": "Display Name",
        "readonly": True,
        "store": False,
    },
    "standard_price": {  # computed with inverse — writable
        "type": "float",
        "string": "Cost",
        "readonly": False,
        "store": False,
    },
    "date_done": {  # stored read-only — writable via RPC (warn)
        "type": "datetime",
        "string": "Done",
        "readonly": True,
        "store": True,
    },
}


def _spec(columns: dict[str, Any]) -> Any:
    raw = {
        "version": 1,
        "model": "res.partner",
        "id": {"prefix": "__import__", "from": "ref"},
        "columns": columns,
    }
    return parse_mapping(raw, where="test")


def test_target_ok_when_fields_exist_and_writable() -> None:
    """A mapping writing existing writable fields has no target errors."""
    errors, _ = validate_against_target(_spec({"name": "name"}), _FIELDS)
    assert errors == []


def test_target_error_on_unknown_field() -> None:
    """Writing to a field the model lacks is a target error."""
    errors, _ = validate_against_target(_spec({"nonexistent": "x"}), _FIELDS)
    assert any("nonexistent" in e for e in errors)


def test_target_error_on_computed_without_inverse() -> None:
    """Writing to a computed field with no inverse is a target error."""
    errors, _ = validate_against_target(_spec({"display_name": "x"}), _FIELDS)
    assert any("display_name" in e and "inverse" in e for e in errors)


def test_computed_with_inverse_is_writable() -> None:
    """A non-stored field that is not read-only (an inverse) is importable."""
    errors, warnings = validate_against_target(
        _spec({"name": "name", "standard_price": "cost"}), _FIELDS
    )
    assert errors == []
    assert not any("standard_price" in w for w in warnings)


def test_stored_readonly_field_is_a_warning() -> None:
    """A stored read-only field warns (RPC can set it), it is not an error."""
    errors, warnings = validate_against_target(
        _spec({"name": "name", "date_done": "done"}), _FIELDS
    )
    assert errors == []
    assert any("date_done" in w for w in warnings)


def test_xmlid_rule_requires_the_slash_id_suffix() -> None:
    """An xmlid rule on a bare relation key (no /id) is an error."""
    spec = _spec({"parent_id": {"xmlid": {"prefix": "p", "from": "ref"}}})
    errors, _ = validate_against_target(spec, _FIELDS)
    assert any("parent_id" in e and "/id" in e for e in errors)


def test_xmlid_rule_with_slash_id_is_accepted() -> None:
    """An xmlid rule correctly keyed as `<field>/id` passes target validation."""
    spec = _spec({"parent_id/id": {"xmlid": {"prefix": "p", "from": "ref"}}})
    errors, _ = validate_against_target(spec, _FIELDS)
    assert errors == []


def test_slash_id_on_a_non_relation_is_an_error() -> None:
    """A `/id` column on a scalar field is an error (nothing to resolve)."""
    spec = _spec({"name/id": {"xmlid": {"prefix": "p", "from": "ref"}}})
    errors, _ = validate_against_target(spec, _FIELDS)
    assert any("name/id" in e and "not a relation" in e for e in errors)


def test_required_unmapped_is_a_warning() -> None:
    """A required field with no rule and no default warns, not errors."""
    errors, warnings = validate_against_target(_spec({"email": "email"}), _FIELDS)
    assert errors == []
    assert any("name" in w for w in warnings)
    assert any("company_id" in w for w in warnings)


def test_defaulted_required_field_is_not_warned() -> None:
    """A required field the server defaults is not warned about when unmapped."""
    _, warnings = validate_against_target(
        _spec({"name": "name"}), _FIELDS, defaulted=frozenset({"company_id"})
    )
    assert not any("company_id" in w for w in warnings)


def _write_pair(tmp: Path, mapping: str, source: str) -> tuple[Path, Path]:
    (tmp / "map.yml").write_text(mapping)
    (tmp / "src.csv").write_text(source)
    (tmp / "conn.conf").write_text("[Connection]\n")
    return tmp / "map.yml", tmp / "src.csv"


def _invoke(mapping_path: Path, source_path: Path, *extra: str) -> Any:
    return CliRunner().invoke(
        __main__.cli,
        [
            "mapcheck",
            "--connection-file",
            str(source_path.parent / "conn.conf"),
            "--mapping",
            str(mapping_path),
            "--file",
            str(source_path),
            *extra,
        ],
    )


_GOOD_MAPPING = (
    "version: 1\nmodel: res.partner\n"
    "id:\n  prefix: __import__\n  from: ref\n"
    "columns:\n  name: name\nignore:\n  - note\n"
)


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_mapcheck_passes_on_a_good_mapping(
    mock_factory: MagicMock, tmp_path: Path
) -> None:
    """A mapping that fits source and target exits 0."""
    model = MagicMock()
    model.fields_get.return_value = {"name": _FIELDS["name"]}
    model.default_get.return_value = {}
    conn = MagicMock()
    conn.get_model.return_value = model
    mock_factory.return_value = conn

    mp, sp = _write_pair(tmp_path, _GOOD_MAPPING, "ref;name;note\n1;A;x\n")
    result = _invoke(mp, sp)
    assert result.exit_code == 0, result.output
    assert "passed" in result.output


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_mapcheck_fails_on_missing_source_column(
    mock_factory: MagicMock, tmp_path: Path
) -> None:
    """A mapping referencing a column the source lacks exits non-zero."""
    model = MagicMock()
    model.fields_get.return_value = {"name": _FIELDS["name"]}
    model.default_get.return_value = {}
    conn = MagicMock()
    conn.get_model.return_value = model
    mock_factory.return_value = conn

    # Source has no `name` column, which the mapping's copy rule needs.
    mp, sp = _write_pair(tmp_path, _GOOD_MAPPING, "ref;note\n1;x\n")
    result = _invoke(mp, sp)
    assert result.exit_code == 1
    assert "error" in result.output


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_mapcheck_fails_on_unknown_target_field(
    mock_factory: MagicMock, tmp_path: Path
) -> None:
    """A mapping writing to a non-existent field exits non-zero."""
    model = MagicMock()
    model.fields_get.return_value = {"name": _FIELDS["name"]}
    model.default_get.return_value = {}
    conn = MagicMock()
    conn.get_model.return_value = model
    mock_factory.return_value = conn

    mapping = (
        "version: 1\nmodel: res.partner\n"
        "id:\n  prefix: __import__\n  from: ref\n"
        "columns:\n  no_such_field: name\n"
    )
    mp, sp = _write_pair(tmp_path, mapping, "ref;name\n1;A\n")
    result = _invoke(mp, sp)
    assert result.exit_code == 1
    assert "no_such_field" in result.output


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_mapcheck_strict_fails_on_a_warning(
    mock_factory: MagicMock, tmp_path: Path
) -> None:
    """--strict turns a required-field warning into a non-zero exit."""
    model = MagicMock()
    # `company_id` is required, unmapped, and has no default -> a warning.
    model.fields_get.return_value = {
        "name": _FIELDS["name"],
        "company_id": _FIELDS["company_id"],
    }
    model.default_get.return_value = {}
    conn = MagicMock()
    conn.get_model.return_value = model
    mock_factory.return_value = conn

    mp, sp = _write_pair(tmp_path, _GOOD_MAPPING, "ref;name;note\n1;A;x\n")
    assert _invoke(mp, sp).exit_code == 0  # warning only
    strict = _invoke(mp, sp, "--strict")
    assert strict.exit_code == 1
    assert "company_id" in strict.output


def test_mapcheck_offline_needs_no_connection(tmp_path: Path) -> None:
    """--offline checks structure and source fit without any connection."""
    mp, sp = _write_pair(tmp_path, _GOOD_MAPPING, "ref;name;note\n1;A;x\n")
    result = CliRunner().invoke(
        __main__.cli,
        ["mapcheck", "--mapping", str(mp), "--file", str(sp), "--offline"],
    )
    assert result.exit_code == 0, result.output
    assert "offline" in result.output


def test_mapcheck_offline_still_catches_a_source_problem(tmp_path: Path) -> None:
    """--offline still fails when the mapping does not fit the source."""
    mp, sp = _write_pair(tmp_path, _GOOD_MAPPING, "ref;note\n1;x\n")  # no `name`
    result = CliRunner().invoke(
        __main__.cli,
        ["mapcheck", "--mapping", str(mp), "--file", str(sp), "--offline"],
    )
    assert result.exit_code == 1
    assert "error" in result.output
