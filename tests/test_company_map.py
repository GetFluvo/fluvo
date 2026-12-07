"""--company-map: match records whose company is named differently (#430).

Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path

import click
import polars as pl
import pytest
from click.testing import CliRunner

from fluvo import __main__
from fluvo.__main__ import _parse_company_map
from fluvo.lib.compare import (
    FieldSpec,
    apply_company_map,
    build_fix_frame,
    compare_frames,
)

FIELDS = {
    "company_id": {"type": "many2one", "relation": "res.company"},
    "company_ids": {"type": "many2many", "relation": "res.company"},
    "partner_id": {"type": "many2one", "relation": "res.partner"},
    "name": {"type": "char"},
}
MAP = {"Prod Co": "Test Co", "Extra, Inc.": "Extra Test"}


def test_maps_company_relations_only() -> None:
    """Company fields are renamed; other relations and text are not."""
    df = pl.DataFrame(
        {
            "name": ["Prod Co"],
            "company_id": ["(3, 'Prod Co')"],
            "company_ids": ["Prod Co,Other Co"],
            "partner_id": ["(9, 'Prod Co')"],
        }
    )
    out = apply_company_map(df, MAP, "account.journal", FIELDS).to_dicts()[0]
    assert out["company_id"] == "Test Co"
    assert out["company_ids"] == "Test Co,Other Co"
    assert out["partner_id"] == "(9, 'Prod Co')"
    assert out["name"] == "Prod Co"  # not a company model


def test_maps_the_name_of_res_company_itself() -> None:
    """Comparing companies, the key is the company's own name."""
    df = pl.DataFrame({"name": ["Prod Co", "Kept"]})
    out = apply_company_map(df, MAP, "res.company", FIELDS)
    assert out["name"].to_list() == ["Test Co", "Kept"]


def test_a_single_label_with_a_comma_is_not_split() -> None:
    """Only many2many values are lists; a many2one label may contain a comma."""
    df = pl.DataFrame({"company_id": ["(4, 'Extra, Inc.')"]})
    out = apply_company_map(df, MAP, "account.tax", FIELDS)
    assert out["company_id"].to_list() == ["Extra Test"]


def test_mapped_records_match_and_fixes_use_the_target_name() -> None:
    """With the map, a renamed company's journals match instead of going missing."""
    source = pl.DataFrame(
        {
            "code": ["BNK1", "MISC"],
            "company_id": ["(1, 'Prod Co')"] * 2,
            "name": ["Bank", "Misc ops"],
        }
    )
    target = pl.DataFrame(
        {
            "id": ["a.b", "a.m"],
            "code": ["BNK1", "MISC"],
            "company_id": ["(1, 'Test Co')"] * 2,
            "name": ["Bank", "Misc"],
        }
    )
    key = ["code", "company_id"]
    unmapped = compare_frames(source, target, key=key, fields=["name"])
    assert unmapped.stats.only_in_source == 2

    mapped_source = apply_company_map(source, MAP, "account.journal", FIELDS)
    result = compare_frames(mapped_source, target, key=key, fields=["name"])
    assert result.stats.matched_records == 2
    assert result.stats.differing_records == 1
    fixes = build_fix_frame(
        result,
        target,
        source=mapped_source,
        key=key,
        fields=[
            FieldSpec("code"),
            FieldSpec("company_id", "relation"),
            FieldSpec("name"),
        ],
    )
    assert fixes["company_id"].to_list() == ["Test Co"]


def test_no_map_is_a_noop() -> None:
    """An empty map returns the frame untouched."""
    df = pl.DataFrame({"company_id": ["(3, 'Prod Co')"]})
    assert apply_company_map(df, {}, "x", FIELDS).equals(df)


@pytest.mark.parametrize("bad", ["Prod Co", "=Test", "Prod="])
def test_parse_rejects_malformed_pairs(bad: str) -> None:
    """Both sides of the '=' are required."""
    with pytest.raises(click.BadParameter):
        _parse_company_map((bad,))


def test_parse_accepts_repeated_pairs() -> None:
    """Repeatable, whitespace-tolerant."""
    assert _parse_company_map(("Prod Co = Test Co", "A=B")) == {
        "Prod Co": "Test Co",
        "A": "B",
    }


def test_cli_rejects_a_malformed_map() -> None:
    """The CLI surfaces a malformed --company-map as a usage error."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("t.conf").write_text("[Connection]\n")
        Path("f.csv").write_text("code\n1\n")
        result = runner.invoke(
            __main__.cli,
            [
                "compare",
                "--connection-file",
                "t.conf",
                "--file",
                "f.csv",
                "--model",
                "account.journal",
                "--key",
                "code",
                "--company-map",
                "nope",
            ],
        )
    assert result.exit_code != 0
    assert "Source Co=Target Co" in result.output
