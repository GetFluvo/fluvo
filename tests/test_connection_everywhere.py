"""--connection <key> on every command, and on compare --against-connection (#434).

Synthetic registry only: no real hosts, databases or credentials.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from fluvo import __main__

REGISTRY = (
    "schema = 1\n\n"
    "[connections.test]\n"
    'hostname = "test.example.com"\n'
    'database = "test_db"\n'
    'login = "cfg@example.com"\n'
    'password_env = "FLUVO_T_PW"\n\n'
    "[connections.prod]\n"
    'hostname = "prod.example.com"\n'
    'database = "prod_db"\n'
    'login = "cfg@example.com"\n'
    'password_env = "FLUVO_P_PW"\n\n'
    "[connections.legacy]\n"
    'file = "legacy.conf"\n'
)
ENV = {"FLUVO_T_PW": "t", "FLUVO_P_PW": "p"}


@pytest.fixture
def runner() -> CliRunner:
    """A click test runner.

    Returns:
        CliRunner: The runner.
    """
    return CliRunner()


def _invoke(runner: CliRunner, args: list[str]) -> Any:
    with open("reg.toml", "w") as f:
        f.write(REGISTRY)
    with open("legacy.conf", "w") as f:
        f.write("[Connection]\nhostname = legacy\n")
    with open("moves.csv", "w") as f:
        f.write("id\nm1\n")
    return runner.invoke(__main__.cli, [*args, "--registry", "reg.toml"], env=ENV)


# (command args, patch target, how the runner receives the config)
CASES = [
    (["module", "update-list"], "fluvo.__main__.run_update_module_list", "config"),
    (
        ["module", "install", "-m", "sale"],
        "fluvo.__main__.run_module_installation",
        "config",
    ),
    (
        ["module", "uninstall", "-m", "sale"],
        "fluvo.__main__.run_module_uninstallation",
        "config",
    ),
    (
        ["module", "install-languages", "-l", "nl_NL"],
        "fluvo.__main__.run_language_installation",
        "config",
    ),
    (
        ["workflow", "create-missing-variants"],
        "fluvo.__main__.run_create_missing_variants",
        "config",
    ),
    (["vat", "get-settings"], "fluvo.__main__.get_vat_validation_settings", "config"),
]


@pytest.mark.parametrize("args,target,kwarg", CASES)
def test_command_resolves_registry_key(
    args: list[str], target: str, kwarg: str, runner: CliRunner
) -> None:
    """Each command hands the resolved inline entry to its runner."""
    with runner.isolated_filesystem(), patch(target) as mock_run:
        mock_run.return_value = {}
        result = _invoke(runner, [*args, "--connection", "test"])
        assert mock_run.called, result.output
        config = mock_run.call_args.kwargs[kwarg]
        assert isinstance(config, dict)
        assert config["hostname"] == "test.example.com"
        assert config["password"] == "t"  # noqa: S105 - resolved from env


@pytest.mark.parametrize("args,target,kwarg", CASES[:1])
def test_file_entry_resolves_to_path(
    args: list[str], target: str, kwarg: str, runner: CliRunner
) -> None:
    """A ``file =`` registry entry resolves to the connection-file path."""
    with runner.isolated_filesystem(), patch(target) as mock_run:
        _invoke(runner, [*args, "--connection", "legacy"])
        assert str(mock_run.call_args.kwargs[kwarg]).endswith("legacy.conf")


@pytest.mark.parametrize(
    "args",
    [
        ["module", "update-list"],
        ["vat", "get-settings"],
        ["assess"],
        ["post", "--file", "moves.csv"],
        ["compare", "--model", "res.partner", "--file", "moves.csv", "--key", "id"],
    ],
)
def test_neither_or_both_is_a_usage_error(args: list[str], runner: CliRunner) -> None:
    """Exactly one of --connection / --connection-file is required."""
    with runner.isolated_filesystem():
        neither = _invoke(runner, args)
        both = _invoke(
            runner, [*args, "--connection", "test", "--connection-file", "legacy.conf"]
        )
    for result in (neither, both):
        assert result.exit_code != 0
        assert "exactly one of --connection" in result.output


def test_assess_key_with_protocol(runner: CliRunner) -> None:
    """Assess resolves a key and composes --protocol onto the inline entry."""
    with runner.isolated_filesystem(), patch("fluvo.lib.assess.run_assess") as run:
        result = _invoke(
            runner, ["assess", "--connection", "test", "--protocol", "jsonrpc"]
        )
        assert run.called, result.output
        config = run.call_args.kwargs["config"]
        assert config["hostname"] == "test.example.com"
        assert config["protocol"] == "jsonrpc"


def test_post_key(runner: CliRunner) -> None:
    """Post resolves a key."""
    with (
        runner.isolated_filesystem(),
        patch("fluvo.lib.actions.move_poster.run_post_moves") as run,
    ):
        run.return_value = MagicMock()
        _invoke(runner, ["post", "--connection", "prod", "--file", "moves.csv"])
        assert run.called
        config = run.call_args.kwargs.get("config", run.call_args.args[0])
        assert config["database"] == "prod_db"


def test_compare_both_sides_by_key(runner: CliRunner) -> None:
    """Compare takes registry keys for the target and --against-connection."""
    with (
        runner.isolated_filesystem(),
        patch("fluvo.lib.compare.run_compare") as run,
    ):
        run.side_effect = SystemExit(0)
        result = _invoke(
            runner,
            [
                "compare",
                "--connection",
                "test",
                "--against-connection",
                "prod",
                "--against-protocol",
                "xmlrpc",
                "--model",
                "res.partner",
                "--key",
                "name",
                "--fields",
                "email",
            ],
        )
        assert run.called, result.output
        kw = run.call_args.kwargs
        assert kw["config"]["database"] == "test_db"
        assert kw["against_connection"]["database"] == "prod_db"
        assert kw["against_connection"]["protocol"] == "xmlrpc"


def test_compare_against_connection_still_takes_a_path(runner: CliRunner) -> None:
    """An existing file path is used as a file, not looked up as a key."""
    with (
        runner.isolated_filesystem(),
        patch("fluvo.lib.compare.run_compare") as run,
    ):
        run.side_effect = SystemExit(0)
        _invoke(
            runner,
            [
                "compare",
                "--connection",
                "test",
                "--against-connection",
                "legacy.conf",
                "--model",
                "res.partner",
                "--key",
                "name",
                "--fields",
                "email",
            ],
        )
        assert run.call_args.kwargs["against_connection"] == "legacy.conf"


def test_compare_unknown_against_key_is_a_usage_error(runner: CliRunner) -> None:
    """A value that is neither a file nor a registry key fails clearly."""
    with runner.isolated_filesystem():
        result = _invoke(
            runner,
            [
                "compare",
                "--connection",
                "test",
                "--against-connection",
                "nope",
                "--model",
                "res.partner",
                "--key",
                "name",
                "--fields",
                "email",
            ],
        )
    assert result.exit_code != 0
    assert "nope" in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["module", "update-list"],
        ["module", "install", "-m", "sale"],
        ["module", "uninstall", "-m", "sale"],
        ["module", "install-languages", "-l", "nl_NL"],
    ],
)
def test_inline_entry_reaches_the_real_runner(
    args: list[str], runner: CliRunner
) -> None:
    """The resolved dict flows through the command *and* its runner unchanged.

    Only the network connection is mocked, so a runtime type checker sees the
    whole chain (callback -> runner -> conf_lib) receive a dict.
    """
    with (
        runner.isolated_filesystem(),
        patch("fluvo.lib.conf_lib.get_connection_from_config") as connect,
    ):
        connect.side_effect = ConnectionRefusedError("synthetic: no network")
        _invoke(runner, [*args, "--connection", "test"])
        assert connect.called
        config = connect.call_args.kwargs.get(
            "config_file", connect.call_args.args[0] if connect.call_args.args else None
        )
        assert isinstance(config, dict)
        assert config["database"] == "test_db"
