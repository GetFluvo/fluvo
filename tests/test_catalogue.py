"""Configuration catalogue batch compare (#429). Synthetic data only."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import polars as pl
import pytest
from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib import catalogue as cat
from fluvo.lib.compare import CompareError, compare_frames


def test_config_catalogue_is_in_load_order_with_companies_first() -> None:
    """Companies load before anything that references them."""
    models = [e.model for e in cat.get_catalogue("config")]
    assert models[0] == "res.company"
    assert models.index("res.groups") < models.index("ir.model.access")
    assert models.index("stock.warehouse") < models.index("stock.route")
    assert models.index("account.journal") < models.index("account.tax")


def test_unknown_catalogue_is_an_error() -> None:
    """A typo names the known catalogues."""
    with pytest.raises(CompareError, match="Known: config"):
        cat.get_catalogue("nope")


def test_plan_keeps_what_both_sides_have() -> None:
    """Fields missing on either side are dropped and reported."""
    entry = cat.CatalogueEntry(
        "x.model", (("name", "privilege_id"), ("name", "category_id")), ("a", "b", "c")
    )
    target: dict[str, Any] = {"name": {}, "category_id": {}, "a": {}, "b": {}}
    source: dict[str, Any] = {
        "name": {},
        "category_id": {},
        "privilege_id": {},
        "a": {},
        "c": {},
    }
    key, fields, dropped, reason = cat.plan_entry(entry, target, source)
    assert reason == ""
    assert key == ["name", "category_id"]  # privilege_id missing on the target
    assert fields == ["a"]
    assert dropped == ["b", "c"]


@pytest.mark.parametrize(
    "target,source,expect",
    [
        (None, {}, "target"),
        ({}, None, "source"),
        (None, None, "either side"),
    ],
)
def test_plan_skips_a_model_missing_on_a_side(
    target: Any, source: Any, expect: str
) -> None:
    """A model whose module is not installed is skipped with a reason."""
    entry = cat.CatalogueEntry("x.model", (("name",),), ("a",))
    *_, reason = cat.plan_entry(entry, target, source)
    assert "not installed" in reason and expect in reason


def test_plan_skips_without_a_shared_key() -> None:
    """No candidate key on both sides means no comparison."""
    entry = cat.CatalogueEntry("x.model", (("code",),), ("a",))
    *_, reason = cat.plan_entry(entry, {"name": {}}, {"name": {}})
    assert "no key" in reason


class _Conn:
    def __init__(self, models: dict[str, dict[str, Any]]) -> None:
        self.models = models
        self.user_id = 2

    def get_model(self, name: str) -> Any:
        m = MagicMock()
        if name == "res.users":
            m.search_read.return_value = [{"company_ids": [1, 5]}]
        elif name in self.models:
            m.fields_get.return_value = self.models[name]
        else:
            m.fields_get.side_effect = RuntimeError("Object doesn't exist")
        return m


def test_batch_writes_report_differences_and_numbered_fixes(tmp_path: Path) -> None:
    """One run: report.csv, differences.csv and a fix file per changed model."""
    company_fields: dict[str, Any] = {"name": {}, "email": {}, "phone": {}}
    param_fields: dict[str, Any] = {"key": {}, "value": {}}
    target = _Conn({"res.company": company_fields, "ir.config_parameter": param_fields})
    source = _Conn({"res.company": company_fields, "ir.config_parameter": param_fields})
    calls: list[dict[str, Any]] = []

    def fake_compare(**kw: Any) -> Any:
        calls.append(kw)
        if kw["model"] == "res.company":
            src = pl.DataFrame({"name": ["A"], "email": ["new@x.test"]})
            tgt = pl.DataFrame({"name": ["A"], "email": ["old@x.test"]})
            Path(kw["write_fixes"]).write_text(
                "_ACTION;_APPLY;id;name;email\nupdate;1;base.main_company;A;new@x.test\n"
            )
            return compare_frames(src, tgt, key="name", fields=["email"])
        frame = pl.DataFrame({"key": ["k"], "value": ["v"]})
        Path(kw["write_fixes"]).write_text("_ACTION;_APPLY;id;key;value\n")
        return compare_frames(frame, frame, key="key", fields=["value"])

    with (
        patch.object(cat, "get_connection_from_config", side_effect=[target, source]),
        patch.object(cat, "run_compare", side_effect=fake_compare),
    ):
        outcomes = cat.run_catalogue_compare(
            "t.conf", "s.conf", "config", output_dir=str(tmp_path)
        )

    by_model = {o.model: o for o in outcomes}
    assert by_model["res.company"].status == "compared"
    assert by_model["res.company"].updates == 1
    assert by_model["res.company"].fixes_file.endswith("01_res_company_fixes.csv")
    # identical model: empty fix file removed
    assert by_model["ir.config_parameter"].fixes_file == ""
    assert not (tmp_path / "02_ir_config_parameter_fixes.csv").exists()
    # models not installed on either side are skipped, not silently dropped
    assert by_model["mail.template"].status == "skipped"
    assert len(outcomes) == len(cat.CONFIG)
    # both sides read every company, archived records included
    company_call = calls[0]
    assert company_call["context"]["allowed_company_ids"] == [1, 5]
    assert company_call["against_context"]["active_test"] is False
    assert company_call["fields"] == "email,phone"
    assert calls[1]["domain"] == [("key", "not like", "database.%")]

    report = pl.read_csv(tmp_path / "report.csv", separator=";", infer_schema_length=0)
    assert report.height == len(cat.CONFIG)
    diffs = pl.read_csv(tmp_path / "differences.csv", separator=";")
    assert diffs.to_dicts() == [
        {
            "model": "res.company",
            "key": "A",
            "field": "email",
            "source_value": "new@x.test",
            "target_value": "old@x.test",
        }
    ]


def test_models_filter_keeps_catalogue_order(tmp_path: Path) -> None:
    """--models restricts the run; unknown names are refused."""
    with pytest.raises(CompareError, match="Not in catalogue"):
        cat.run_catalogue_compare(
            "t", "s", "config", output_dir=str(tmp_path), models=["res.partner"]
        )


@pytest.mark.parametrize(
    "extra,message",
    [
        ([], "--against-connection"),
        (["--against-connection", "s.conf"], "--output-dir"),
        (
            ["--against-connection", "s.conf", "--output-dir", "o", "--key", "x"],
            "--key does not apply",
        ),
    ],
)
def test_cli_catalogue_guards(extra: list[str], message: str) -> None:
    """The catalogue mode refuses options it would silently ignore."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        for name in ("t.conf", "s.conf"):
            Path(name).write_text("[Connection]\n")
        result = runner.invoke(
            __main__.cli,
            ["compare", "--connection-file", "t.conf", "--catalogue", "config", *extra],
        )
    assert result.exit_code != 0
    assert message in result.output


def test_cli_single_model_still_needs_model_and_key() -> None:
    """Without --catalogue, --model and --key stay required."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("t.conf").write_text("[Connection]\n")
        Path("f.csv").write_text("a\n1\n")
        result = runner.invoke(
            __main__.cli,
            ["compare", "--connection-file", "t.conf", "--file", "f.csv"],
        )
    assert result.exit_code != 0
    assert "--model and --key are required" in result.output
