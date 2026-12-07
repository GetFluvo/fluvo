"""fluvo connections list / show: describe the registry, never secrets (#437).

Synthetic registry only: no real hosts, databases or credentials.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from fluvo import __main__

CANARY = "canary-value-never-printed"  # synthetic value that must never be printed

REGISTRY = (
    "schema = 1\n\n"
    "[connections.test]\n"
    'hostname = "test.example.com"\n'
    'database = "test_db"\n'
    'login = "cfg@example.com"\n'
    'protocol = "jsonrpcs"\n'
    "port = 443\n"
    'password_env = "FLUVO_T_PW"\n\n'
    "[connections.prod]\n"
    'hostname = "prod.example.com"\n'
    'database = "prod_db"\n'
    'login = "cfg@example.com"\n'
    'api_key_env = "FLUVO_P_KEY"\n\n'
    "[connections.legacy]\n"
    'file = "legacy.conf"\n\n'
    "[connections.broken]\n"
    'hostname = "x.example.com"\n'
)
LEGACY = (
    "[Connection]\nhostname = legacy.example.com\ndatabase = legacy_db\n"
    f"login = admin\npassword = {CANARY}\nprotocol = jsonrpc\nport = 8069\n"
)


def _run(args: list[str], env: dict[str, str] | None = None) -> Any:
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("reg.toml").write_text(REGISTRY)
        Path("legacy.conf").write_text(LEGACY)
        return runner.invoke(
            __main__.cli,
            ["connections", *args, "--registry", "reg.toml"],
            env={"FLUVO_T_PW": CANARY, "COLUMNS": "250", **(env or {})},
        )


def test_list_json_describes_every_entry_without_secrets() -> None:
    """All keys in file order, resolved fields, source, secret readiness."""
    result = _run(["list", "--json"], env={"FLUVO_P_KEY": ""})
    assert result.exit_code == 0, result.output
    assert CANARY not in result.output
    rows = {r["key"]: r for r in json.loads(result.output)}
    assert list(rows) == ["test", "prod", "legacy", "broken"]

    test = rows["test"]
    assert test["hostname"] == "test.example.com"
    assert test["database"] == "test_db"
    assert test["protocol"] == "jsonrpcs"
    assert test["port"] == 443
    assert test["login"] == "cfg@example.com"
    assert test["secret_env"] == "FLUVO_T_PW"  # noqa: S105 - a variable name
    assert test["secret_set"] is True
    assert test["source"]["key"] == "test"
    assert test["source"]["registry"].endswith("reg.toml")
    assert "error" not in test

    assert rows["prod"]["secret_env"] == "FLUVO_P_KEY"  # noqa: S105 - a name
    assert rows["prod"]["secret_set"] is False

    legacy = rows["legacy"]
    assert legacy["hostname"] == "legacy.example.com"
    assert legacy["port"] == 8069
    assert legacy["source"]["file"].endswith("legacy.conf")
    assert legacy["secret_set"] is True
    assert "password" not in legacy

    assert "missing" in rows["broken"]["error"]


def test_show_json_one_key() -> None:
    """Show returns the same description for one key."""
    result = _run(["show", "legacy", "--json"])
    assert result.exit_code == 0, result.output
    assert CANARY not in result.output
    row = json.loads(result.output)
    assert row["key"] == "legacy" and row["database"] == "legacy_db"


def test_show_unknown_key_fails_with_the_defined_keys() -> None:
    """An unknown key is a clean error naming the keys that exist."""
    result = _run(["show", "uat"])
    assert result.exit_code != 0
    assert "'uat' is not defined" in result.output
    assert "prod" in result.output


@pytest.mark.parametrize("args", [["list"], ["show", "test"]])
def test_table_output_has_no_secret(args: list[str]) -> None:
    """The human table never shows a secret either."""
    result = _run(args)
    assert result.exit_code == 0, result.output
    assert CANARY not in result.output
    assert "FLUVO_T_PW" in result.output


def test_literal_secret_in_registry_is_flagged_not_echoed() -> None:
    """A registry that wrongly holds a password is reported, never printed."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("reg.toml").write_text(
            "schema = 1\n[connections.bad]\n"
            'hostname = "h"\ndatabase = "d"\nlogin = "l"\n'
            f'password = "{CANARY}"\n'
        )
        result = runner.invoke(
            __main__.cli,
            ["connections", "list", "--json", "--registry", "reg.toml"],
        )
    assert result.exit_code == 0, result.output
    assert CANARY not in result.output
    assert "literal secret" in json.loads(result.output)[0]["error"]


def test_every_branch_copy_reaches_every_environment(tmp_path: Path) -> None:
    """The registry is keyed by environment, not by the checked-out branch.

    A project whose test branch carries the same pyproject table as prod can
    still describe (and so address) prod by key.
    """
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'p'\n\n[tool.fluvo]\nschema = 1\n\n"
        "[tool.fluvo.connections.test]\n"
        'hostname = "t.example.com"\ndatabase = "t"\nlogin = "l"\n'
        'password_env = "T_PW"\n\n'
        "[tool.fluvo.connections.prod]\n"
        'hostname = "p.example.com"\ndatabase = "p"\nlogin = "l"\n'
        'password_env = "P_PW"\n'
    )
    runner = CliRunner()
    result = runner.invoke(
        __main__.cli,
        [
            "connections",
            "show",
            "prod",
            "--json",
            "--registry",
            str(tmp_path / "pyproject.toml"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["hostname"] == "p.example.com"


def test_no_registry_is_a_usage_error(tmp_path: Path, monkeypatch: Any) -> None:
    """Without any registry the command says where it looked."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUVO_REGISTRY", raising=False)
    result = CliRunner().invoke(__main__.cli, ["connections", "list"])
    assert result.exit_code != 0
    assert "No connection registry found" in result.output
