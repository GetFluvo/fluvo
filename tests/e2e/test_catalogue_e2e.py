"""Copy selected settings from one live Odoo to another (#428, #429, #434).

The scenario: the reference database (here the e2e *source* DB) gained an extra
company and a changed system parameter; the other database (the *target*) has
its own data and must not be restored over. Everything runs through the CLI,
with both connections chosen by registry key:

1. ``compare --catalogue config`` writes a report and numbered fix files;
2. a reviewer switches one row off (``_APPLY = 0``);
3. ``fluvo import`` loads the fix files in order;
4. a second compare is clean for what was applied, and the switched-off row
   is still reported.

Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from click.testing import CliRunner

from fluvo import __main__
from fluvo.importer import _get_fail_filename

from . import assertions as A

EXTRA_CO = "Cfg E2E Extra Co"
PARAM = "fluvo.e2e.cfg_param"
SKIPPED_PARAM = "fluvo.e2e.cfg_param_skipped"
MODELS = "res.company,ir.config_parameter"


def _registry(path: Path, target: dict[str, Any], source: dict[str, Any]) -> None:
    def entry(name: str, cfg: dict[str, Any]) -> str:
        return (
            f"[connections.{name}]\n"
            f'hostname = "{cfg["hostname"]}"\n'
            f'database = "{cfg["database"]}"\n'
            f'login = "{cfg["login"]}"\n'
            f"port = {cfg['port']}\n"
            f'protocol = "{cfg["protocol"]}"\n'
            'password_env = "FLUVO_E2E_CFG_PW"\n\n'
        )

    path.write_text("schema = 1\n\n" + entry("test", target) + entry("prod", source))


def _set_param(rpc: Any, key: str, value: str) -> None:
    params = rpc.get_model("ir.config_parameter")
    found = params.search([("key", "=", key)])
    if found:
        params.write(found, {"value": value})
    else:
        params.create({"key": key, "value": value})


def _param(rpc: Any, key: str) -> str | None:
    rows = rpc.get_model("ir.config_parameter").search_read(
        [("key", "=", key)], ["value"]
    )
    return rows[0]["value"] if rows else None


def _compare(runner: CliRunner, reg: Path, out: Path, env: dict[str, str]) -> Any:
    result = runner.invoke(
        __main__.cli,
        [
            "compare",
            "--connection",
            "test",
            "--against-connection",
            "prod",
            "--registry",
            str(reg),
            "--catalogue",
            "config",
            "--models",
            MODELS,
            "--output-dir",
            str(out),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    return pl.read_csv(out / "report.csv", separator=";", infer_schema_length=0)


def test_catalogue_compare_review_and_import(
    conn_config: dict[str, Any],
    conn_config_source: dict[str, Any],
    rpc: Any,
    rpc_source: Any,
    tmp_path: Path,
) -> None:
    """Prod gained a company and changed parameters; copy them, minus one."""
    # Reference side: a new company (the admin may use it) and two parameters.
    companies = rpc_source.get_model("res.company")
    if not companies.search([("name", "=", EXTRA_CO)]):
        cid = companies.create({"name": EXTRA_CO, "email": "extra@example.test"})
        rpc_source.get_model("res.users").write([2], {"company_ids": [(4, cid)]})
    _set_param(rpc_source, PARAM, "prod-value")
    _set_param(rpc_source, SKIPPED_PARAM, "prod-only")
    _set_param(rpc, PARAM, "test-value")

    reg = tmp_path / "fluvo-connections.toml"
    _registry(reg, conn_config, conn_config_source)
    env = {"FLUVO_E2E_CFG_PW": str(conn_config["password"])}
    runner = CliRunner()

    report = _compare(runner, reg, tmp_path / "run1", env)
    rows = {r["model"]: r for r in report.to_dicts()}
    assert rows["res.company"]["status"] == "compared", rows["res.company"]
    assert int(rows["res.company"]["creates"]) >= 1
    assert rows["ir.config_parameter"]["status"] == "compared"
    assert int(rows["ir.config_parameter"]["updates"]) >= 1
    assert int(rows["ir.config_parameter"]["creates"]) >= 1
    # database.* parameters are never part of the comparison.
    diffs = pl.read_csv(tmp_path / "run1" / "differences.csv", separator=";")
    assert not diffs.filter(pl.col("key").str.starts_with("database.")).height

    # Parameters have no external ids, so updates are addressed by database id
    # and the creates sit in their own file (an empty .id breaks Odoo 16/17).
    params = rows["ir.config_parameter"]
    assert params["fixes_file"] and params["creates_file"]
    assert ".id" in pl.read_csv(params["fixes_file"], separator=";").columns

    # Review: switch the second parameter off.
    params_fix = Path(params["creates_file"])
    fix = pl.read_csv(params_fix, separator=";", infer_schema_length=0)
    assert set(fix["_ACTION"]) == {"create"}
    fix = fix.with_columns(
        pl.when(pl.col("key") == SKIPPED_PARAM)
        .then(pl.lit("0"))
        .otherwise(pl.col("_APPLY"))
        .alias("_APPLY")
    )
    fix.write_csv(params_fix, separator=";")

    # Apply in the numbered order, through the import CLI, twice (idempotent).
    files = [
        (model, rows[model][column])
        for model in ("res.company", "ir.config_parameter")
        for column in ("fixes_file", "creates_file")
        if rows[model][column]
    ]
    for _ in range(2):
        for model, path in files:
            result = runner.invoke(
                __main__.cli,
                [
                    "import",
                    "--connection",
                    "test",
                    "--registry",
                    str(reg),
                    "--model",
                    model,
                    "--file",
                    path,
                    "--no-preflight-checks",
                ],
                env=env,
            )
            assert result.exit_code == 0, result.output
            # A partial import still exits 0 by policy, so check the fail file.
            # Its name follows the importer's own rule (input + model), not a
            # bare ``<model>_fail.csv`` that no longer exists.
            fail = Path(path).parent / "test" / _get_fail_filename(path, model)
            failed = fail.read_text().splitlines()[1:] if fail.exists() else []
            assert not failed, failed

    A.assert_db_count(rpc, "res.company", [("name", "=", EXTRA_CO)], 1)
    assert _param(rpc, PARAM) == "prod-value"
    A.assert_db_count(rpc, "ir.config_parameter", [("key", "=", PARAM)], 1)
    assert _param(rpc, SKIPPED_PARAM) is None  # the reviewer switched it off

    report = _compare(runner, reg, tmp_path / "run2", env)
    rows = {r["model"]: r for r in report.to_dicts()}
    assert rows["res.company"]["only_in_source"] == "0", rows["res.company"]
    assert rows["ir.config_parameter"]["only_in_source"] == "1"  # the skipped one
    after = pl.read_csv(tmp_path / "run2" / "differences.csv", separator=";")
    assert not after.filter(pl.col("key") == PARAM).height


@pytest.mark.parametrize("model", ["mail.template"])
def test_catalogue_skips_models_that_are_not_installed(
    conn_config: dict[str, Any],
    conn_config_source: dict[str, Any],
    rpc: Any,
    tmp_path: Path,
    model: str,
) -> None:
    """A model whose module is missing is reported as skipped, not dropped."""
    if rpc.get_model("ir.model").search_count([("model", "=", model)]):
        pytest.skip(f"{model} is installed in this database")
    reg = tmp_path / "fluvo-connections.toml"
    _registry(reg, conn_config, conn_config_source)
    env = {"FLUVO_E2E_CFG_PW": str(conn_config["password"])}
    result = CliRunner().invoke(
        __main__.cli,
        [
            "compare",
            "--connection",
            "test",
            "--against-connection",
            "prod",
            "--registry",
            str(reg),
            "--catalogue",
            "config",
            "--models",
            model,
            "--output-dir",
            str(tmp_path / "out"),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    report = pl.read_csv(tmp_path / "out" / "report.csv", separator=";")
    assert report["status"].to_list() == ["skipped"]
    assert "not installed" in report["reason"][0]


def _ensure_company(rpc: Any, name: str, email: str) -> int:
    companies = rpc.get_model("res.company")
    found = companies.search([("name", "=", name)])
    cid = found[0] if found else companies.create({"name": name})
    companies.write([cid], {"email": email})
    rpc.get_model("res.users").write([2], {"company_ids": [(4, cid)]})
    return int(cid)


def test_company_map_matches_a_company_named_differently(
    conn_config: dict[str, Any],
    conn_config_source: dict[str, Any],
    rpc: Any,
    rpc_source: Any,
    tmp_path: Path,
) -> None:
    """Without the map the company looks new; with it, it is an update (#430)."""
    from fluvo.lib.compare import run_compare

    src_cid = _ensure_company(rpc_source, "Cfg Map Prod Co", "prod@map.test")
    tgt_cid = _ensure_company(rpc, "Cfg Map Test Co", "test@map.test")
    for conn, cid in ((rpc_source, src_cid), (rpc, tgt_cid)):
        partners = conn.get_model("res.partner")
        if not partners.search([("ref", "=", "cfgmap1")]):
            partners.create(
                {"name": "Cfg Map Partner", "ref": "cfgmap1", "company_id": cid}
            )

    reg = tmp_path / "fluvo-connections.toml"
    _registry(reg, conn_config, conn_config_source)
    env = {"FLUVO_E2E_CFG_PW": str(conn_config["password"])}
    args = [
        "compare",
        "--connection",
        "test",
        "--against-connection",
        "prod",
        "--registry",
        str(reg),
        "--catalogue",
        "config",
        "--models",
        "res.company",
    ]
    runner = CliRunner()
    plain = runner.invoke(
        __main__.cli, [*args, "--output-dir", str(tmp_path / "plain")], env=env
    )
    assert plain.exit_code == 0, plain.output
    mapped = runner.invoke(
        __main__.cli,
        [
            *args,
            "--output-dir",
            str(tmp_path / "mapped"),
            "--company-map",
            "Cfg Map Prod Co=Cfg Map Test Co",
        ],
        env=env,
    )
    assert mapped.exit_code == 0, mapped.output

    def fixes_for(out: str) -> pl.DataFrame:
        report = pl.read_csv(
            tmp_path / out / "report.csv", separator=";", infer_schema_length=0
        )
        frames = [
            pl.read_csv(p, separator=";", infer_schema_length=0).drop(
                ".id", strict=False
            )
            for p in (report["fixes_file"][0], report["creates_file"][0])
            if p
        ]
        frame = pl.concat(frames, how="diagonal")
        return frame.filter(pl.col("name").str.starts_with("Cfg Map"))

    plain_rows = fixes_for("plain")
    assert plain_rows["_ACTION"].to_list() == ["create"]  # looks like a new company
    mapped_rows = fixes_for("mapped")
    assert mapped_rows.select("_ACTION", "name", "email").to_dicts() == [
        {"_ACTION": "update", "name": "Cfg Map Test Co", "email": "prod@map.test"}
    ]

    # A company-keyed record matches across the renamed company too.
    ctx = {"active_test": False, "allowed_company_ids": [src_cid]}
    result = run_compare(
        config=conn_config,
        model="res.partner",
        file=None,
        key="ref,company_id",
        against_connection=conn_config_source,
        against_domain=[("ref", "=", "cfgmap1")],
        against_context=ctx,
        fields="name",
        domain=[("ref", "=", "cfgmap1")],
        context={"active_test": False, "allowed_company_ids": [tgt_cid]},
        fmt="none",
        company_map={"Cfg Map Prod Co": "Cfg Map Test Co"},
    )
    assert result.stats.matched_records == 1
    assert result.stats.only_in_source == 0
