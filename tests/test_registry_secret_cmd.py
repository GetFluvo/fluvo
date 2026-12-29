"""password_cmd / api_key_cmd: fetch a connection's secret per connection (#443).

Synthetic only: the "secret manager" is the test's own Python interpreter.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib import registry
from fluvo.lib.core import ConnectError, InputError

SECRET = "k3y-from-command"  # noqa: S105 - synthetic


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _reg(tmp_path: Path, secret_line: str, key: str = "prod") -> str:
    path = tmp_path / "reg.toml"
    path.write_text(
        f"schema = 1\n[connections.{key}]\n"
        'hostname = "prod.example.com"\ndatabase = "prod"\nlogin = "l"\n'
        f"{secret_line}\n"
    )
    return str(path)


def _argv_toml(argv: list[str]) -> str:
    return json.dumps(argv)  # a JSON string list is a valid TOML array


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    registry._SECRET_CACHE.clear()


def test_fail_file_env_hint_does_not_run_the_secret_cmd(tmp_path: Path) -> None:
    """Naming a fail-file directory must not resolve an inline entry's secret.

    The hint returns ``_env_name`` for an inline entry without running the
    ``*_cmd``; a command that writes a sentinel would run if the secret were
    resolved, so the sentinel's absence proves it was not.
    """
    sentinel = tmp_path / "ran"
    argv = _py(f"open({str(sentinel)!r}, 'w').close()")
    reg = _reg(tmp_path, f"password_cmd = {_argv_toml(argv)}", key="staging")
    hint = registry.fail_file_env_hint("staging", reg)
    assert hint == {"_env_name": "staging"}
    assert not sentinel.exists()


def test_fail_file_env_hint_returns_the_file_for_a_file_entry(tmp_path: Path) -> None:
    """A ``file =`` entry hint is the file path, so the env follows its stem."""
    conf = tmp_path / "legacy.conf"
    conf.write_text("[Connection]\nhostname = h\n")
    reg = tmp_path / "reg.toml"
    # A TOML *literal* (single-quoted) string: a Windows path's backslashes are
    # not escape sequences there, so the registry parses on every OS.
    reg.write_text(f"schema = 1\n[connections.legacy]\nfile = '{conf}'\n")
    hint = registry.fail_file_env_hint("legacy", str(reg))
    assert hint == str(conf)


def test_api_key_cmd_stdout_is_trimmed_and_used(tmp_path: Path) -> None:
    """The command's trimmed stdout becomes the password field."""
    argv = _py(f"print('  {SECRET}  ')")
    cfg = registry.resolve_connection(
        "prod", _reg(tmp_path, f"api_key_cmd = {_argv_toml(argv)}")
    )
    assert isinstance(cfg, dict) and cfg["password"] == SECRET


def test_password_cmd_works_too(tmp_path: Path) -> None:
    """password_cmd is the same route for a password."""
    argv = _py(f"print('{SECRET}')")
    cfg = registry.resolve_connection(
        "prod", _reg(tmp_path, f"password_cmd = {_argv_toml(argv)}")
    )
    assert isinstance(cfg, dict) and cfg["password"] == SECRET


def test_never_runs_through_a_shell(tmp_path: Path) -> None:
    """Shell syntax in an argument stays a literal argument."""
    marker = tmp_path / "pwned"
    argv = [*_py("import sys; print(sys.argv[1])"), f"x; touch {marker}"]
    cfg = registry.resolve_connection(
        "prod", _reg(tmp_path, f"api_key_cmd = {_argv_toml(argv)}")
    )
    assert isinstance(cfg, dict) and cfg["password"] == f"x; touch {marker}"
    assert not marker.exists()


@pytest.mark.parametrize(
    "argv,message",
    [
        (_py("import sys; print('leak'); sys.exit(3)"), "exited with status 3"),
        (_py("pass"), "printed nothing"),
        (["/nonexistent/secret-manager"], "command not found"),
    ],
)
def test_failures_are_connect_errors_without_output(
    tmp_path: Path, argv: list[str], message: str
) -> None:
    """A failing fetch stops before any network call and leaks nothing."""
    with pytest.raises(ConnectError, match=message) as info:
        registry.resolve_connection(
            "prod", _reg(tmp_path, f"api_key_cmd = {_argv_toml(argv)}")
        )
    assert "leak" not in str(info.value)


def test_timeout_is_a_connect_error(tmp_path: Path, monkeypatch: Any) -> None:
    """A command that hangs fails after the timeout."""
    monkeypatch.setattr(registry, "SECRET_CMD_TIMEOUT", 0.5)
    argv = _py("import time; time.sleep(5)")
    with pytest.raises(ConnectError, match="no answer"):
        registry.resolve_connection(
            "prod", _reg(tmp_path, f"api_key_cmd = {_argv_toml(argv)}")
        )


@pytest.mark.parametrize(
    "line",
    [
        'api_key_cmd = "pass show odoo/prod"',
        "api_key_cmd = []",
        'api_key_cmd = ["pass", 3]',
    ],
)
def test_value_must_be_an_argv_list(tmp_path: Path, line: str) -> None:
    """A plain string would need a shell to split: refused."""
    with pytest.raises(InputError, match="list of strings"):
        registry.resolve_connection("prod", _reg(tmp_path, line))


def test_exactly_one_secret_source(tmp_path: Path) -> None:
    """An env reference and a command together are ambiguous."""
    line = f'password_env = "X"\napi_key_cmd = {_argv_toml(_py("print(1)"))}'
    with pytest.raises(InputError, match="exactly one of"):
        registry.resolve_connection("prod", _reg(tmp_path, line))


def test_only_the_used_connection_is_fetched(tmp_path: Path) -> None:
    """Resolving one key never runs another key's command."""
    marker = tmp_path / "ran"
    path = tmp_path / "reg.toml"
    path.write_text(
        "schema = 1\n"
        "[connections.test]\n"
        'hostname = "t.example.com"\ndatabase = "t"\nlogin = "l"\n'
        f"api_key_cmd = {_argv_toml(_py('print(1)'))}\n"
        "[connections.prod]\n"
        'hostname = "p.example.com"\ndatabase = "p"\nlogin = "l"\n'
        "api_key_cmd = "
        + _argv_toml(_py(f"open({str(marker)!r}, 'w'); print(2)"))
        + "\n"
    )
    registry.resolve_connection("test", str(path))
    assert not marker.exists()


def test_fetched_once_per_process(tmp_path: Path) -> None:
    """Resolving the same connection twice runs the command once."""
    count = tmp_path / "count"
    argv = _py(f"f = open({str(count)!r}, 'a'); f.write('x'); print('s')")
    reg = _reg(tmp_path, f"api_key_cmd = {_argv_toml(argv)}")
    registry.resolve_connection("prod", reg)
    registry.resolve_connection("prod", reg)
    assert count.read_text() == "x"


def test_list_and_show_never_run_the_command(tmp_path: Path) -> None:
    """Describing a connection reports the command without running it."""
    marker = tmp_path / "ran"
    half = len(SECRET) // 2
    code = f"open({str(marker)!r}, 'w'); print({SECRET[:half]!r} + {SECRET[half:]!r})"
    argv = _py(code)
    reg = _reg(tmp_path, f"api_key_cmd = {_argv_toml(argv)}")
    runner = CliRunner()
    for args in (["list", "--json"], ["show", "prod", "--json"], ["list"]):
        result = runner.invoke(
            __main__.cli,
            ["connections", *args, "--registry", reg],
            env={"COLUMNS": "250"},
        )
        assert result.exit_code == 0, result.output
        assert SECRET not in result.output
    assert not marker.exists()
    row = json.loads(
        runner.invoke(
            __main__.cli, ["connections", "show", "prod", "--json", "--registry", reg]
        ).output
    )
    assert row["secret_cmd"] == argv
    assert row["secret_set"] is None
    assert "error" not in row
