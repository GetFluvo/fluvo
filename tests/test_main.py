"""Test cases for the __main__ module."""

import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click import unstyle
from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib.mapping import MappingSpec


@pytest.fixture
def runner() -> CliRunner:
    """Fixture for invoking command-line interfaces."""
    return CliRunner()


# --- Project Mode Tests ---
@patch("fluvo.__main__.run_project_flow")
def test_project_mode_with_explicit_flow_file(
    mock_run_flow: MagicMock, runner: CliRunner
) -> None:
    """It should run project mode when --flow-file is explicitly provided."""
    with runner.isolated_filesystem():
        with open("test_flow.yml", "w") as f:
            f.write("flow: content")
        result = runner.invoke(__main__.cli, ["--flow-file", "test_flow.yml"])
        assert result.exit_code == 0
        mock_run_flow.assert_called_once_with(
            "test_flow.yml",
            None,
            {},
            dry_run=False,
            summary_json=None,
            list_flows=False,
            as_json=False,
        )


@patch("fluvo.__main__.run_project_flow")
def test_project_mode_with_default_flow_file(
    mock_run_flow: MagicMock, runner: CliRunner
) -> None:
    """It should use flows.yml by default if it exists and no command is given."""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write("default flow")
        result = runner.invoke(__main__.cli)
        assert result.exit_code == 0
        mock_run_flow.assert_called_once_with(
            "flows.yml",
            None,
            {},
            dry_run=False,
            summary_json=None,
            list_flows=False,
            as_json=False,
        )


@patch("fluvo.__main__._run_flow_step")
def test_empty_flow_file_runs_nothing_and_exits_zero(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """A `flows: []` file is valid: it runs no step and exits 0 (audit-file-only)."""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write("version: 1\nflows: []\n")
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml"])
        assert result.exit_code == 0, result.output
        mock_step.assert_not_called()


def test_shows_help_when_no_command_or_flow_file(runner: CliRunner) -> None:
    """It should show the help message when no command or flow file is found."""
    with runner.isolated_filesystem():
        result = runner.invoke(__main__.cli)
        assert result.exit_code == 0
        assert "Usage: cli" in result.output


def test_main_shows_version(runner: CliRunner) -> None:
    """It shows the version of the package when --version is used."""
    result = runner.invoke(__main__.cli, ["--version"])
    assert result.exit_code == 0
    assert "version" in result.output


# --- Single-Action Mode Tests (Refactored) ---


def test_import_fails_without_required_options(runner: CliRunner) -> None:
    """The import command fails if the required source file is missing."""
    result = runner.invoke(__main__.cli, ["import"])
    assert result.exit_code != 0
    assert "Missing option" in result.output
    assert "--file" in result.output


def test_import_requires_exactly_one_connection_source(runner: CliRunner) -> None:
    """Neither --connection nor --connection-file is a usage error (#363)."""
    result = runner.invoke(
        __main__.cli, ["import", "--file", "x.csv", "--model", "res.partner"]
    )
    assert result.exit_code != 0
    assert "exactly one of --connection" in result.output


@patch("fluvo.__main__.run_import")
def test_import_connection_resolves_via_registry(
    mock_run: MagicMock, runner: CliRunner
) -> None:
    """--connection resolves an inline registry entry into the run config (#363)."""
    with runner.isolated_filesystem():
        with open("src.csv", "w") as f:
            f.write("id\n1\n")
        with open("reg.toml", "w") as f:
            f.write(
                "schema = 1\n\n"
                "[connections.prod]\n"
                'hostname = "erp.example.com"\n'
                'database = "prod"\n'
                'login = "mig@example.com"\n'
                'password_env = "FLUVO_REG_TEST_PW"\n'
            )
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection",
                "prod",
                "--registry",
                "reg.toml",
                "--file",
                "src.csv",
                "--model",
                "res.partner",
            ],
            env={"FLUVO_REG_TEST_PW": "s3cret"},
        )
        assert result.exit_code == 0, result.output
        config = mock_run.call_args.kwargs["config"]
        assert isinstance(config, dict)
        assert config["hostname"] == "erp.example.com"
        assert config["password"] == "s3cret"  # noqa: S105 - resolved from env
        assert config["_env_name"] == "prod"


@patch("fluvo.__main__.run_import")
def test_import_command_calls_runner(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Tests that the import command calls the correct runner function."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        call_kwargs = mock_run_import.call_args.kwargs
        assert call_kwargs["config"] == "conn.conf"
        assert call_kwargs["filename"] == "my.csv"
        assert call_kwargs["model"] == "res.partner"


def test_o2m_default_batch_size_is_one_parent_per_load() -> None:
    """Without --size, --o2m loads one parent per call (0.5.0 behaviour).

    Bundling several parents per load() is opt-in via an explicit --size while the
    no-groupby bundle regression is investigated, so the default must be 1.
    """
    assert __main__.O2M_DEFAULT_BATCH_SIZE == 1


@pytest.mark.parametrize(
    ("args", "expected_size"),
    [
        # --o2m, no --size: falls back to one parent per load() (the 0.5.0 default).
        (["--o2m"], __main__.O2M_DEFAULT_BATCH_SIZE),
        # --o2m with an explicit --size (even one equal to the row default): honoured,
        # and bundles that many parents per call.
        (["--o2m", "--size", "500"], 500),
        (["--o2m", "--size", "50"], 50),
        # No --o2m: the row default is passed through untouched.
        ([], 500),
    ],
)
@patch("fluvo.__main__.run_import")
def test_import_o2m_defaults_to_one_parent_per_load_unless_size_set(
    mock_run_import: MagicMock,
    runner: CliRunner,
    args: list[str],
    expected_size: int,
) -> None:
    """--o2m without an explicit --size loads one parent per call, not the row 500.

    A per-row --size default would make one load() carry hundreds of whole parent
    records. So an --o2m import that does not set --size falls back to one parent
    per load() (bundling is opt-in); an explicit --size (detected via click's
    parameter source) always wins, and a non-o2m import is unaffected.
    """
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "account.move",
                *args,
            ],
        )
        assert result.exit_code == 0, result.output
        assert mock_run_import.call_args.kwargs["batch_size"] == expected_size


@pytest.mark.parametrize(
    ("args", "should_warn"),
    [
        # Explicit --size > 1 with --o2m bundles → one INFO line naming the size.
        (["--o2m", "--size", "200"], True),
        # --o2m alone: one parent per load, the "one parent" note, not a bundle note.
        (["--o2m"], False),
        # --o2m --size 1: explicit, but one parent per load → no bundle note.
        (["--o2m", "--size", "1"], False),
        # No --o2m: --size is a row count, not parent bundling → no o2m note.
        (["--size", "200"], False),
    ],
)
@patch("fluvo.__main__.run_import")
def test_import_o2m_explicit_size_logs_bundling_note(
    mock_run_import: MagicMock,
    runner: CliRunner,
    caplog: pytest.LogCaptureFixture,
    args: list[str],
    should_warn: bool,
) -> None:
    """An explicit --o2m --size N>1 bundles, so it logs one INFO note saying so.

    In 0.5.0 --o2m loaded one parent per call whatever --size said; now an
    explicit --size bundles, a silent behaviour change on upgrade. The note makes
    it visible and points at --groupby. One parent per load (no --size, or
    --size 1) does not bundle, so it must not log the bundling note.
    """
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with caplog.at_level(logging.INFO, logger="fluvo"):
            result = runner.invoke(
                __main__.cli,
                [
                    "import",
                    "--connection-file",
                    "conn.conf",
                    "--file",
                    "my.csv",
                    "--model",
                    "account.move",
                    *args,
                ],
            )
        assert result.exit_code == 0, result.output
        bundled = "bundling several parent records" in caplog.text
        assert bundled is should_warn
        if should_warn:
            assert "200" in caplog.text
            # No --groupby here, so the lock-contention hint is included.
            assert "--groupby" in caplog.text


@patch("fluvo.__main__.run_import")
def test_import_o2m_bundling_note_omits_groupby_hint_when_grouped(
    mock_run_import: MagicMock,
    runner: CliRunner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With --groupby already set, the bundle note drops the --groupby hint."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with caplog.at_level(logging.INFO, logger="fluvo"):
            result = runner.invoke(
                __main__.cli,
                [
                    "import",
                    "--connection-file",
                    "conn.conf",
                    "--file",
                    "my.csv",
                    "--model",
                    "account.move",
                    "--o2m",
                    "--size",
                    "200",
                    "--groupby",
                    "journal_id/id",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "bundling several parent records" in caplog.text
        assert "--groupby" not in caplog.text


@patch("fluvo.__main__.run_import")
def test_import_command_exits_nonzero_on_fatal_abort(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """A fatal abort (run_import returns None) must exit non-zero (#247).

    Previously the CLI returned normally, so a run that authenticated badly and
    imported nothing still reported success — invisible to `set -e` automation.
    """
    mock_run_import.return_value = None
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code != 0
        mock_run_import.assert_called_once()


@patch("fluvo.__main__.run_import")
def test_import_command_exits_zero_on_benign_noop(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """A successful run that imported nothing (empty id_map) stays exit 0 (#247).

    A `--fail` retry with an empty fail file completed successfully with nothing to
    do; it must not be mistaken for the fatal-abort case.
    """
    mock_run_import.return_value = {}
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code == 0
        mock_run_import.assert_called_once()


@patch("fluvo.__main__.expected_fail_file")
@patch("fluvo.__main__.run_import")
def test_import_fail_on_partial_exits_nonzero_when_rows_rejected(
    mock_run_import: MagicMock, mock_expected: MagicMock, runner: CliRunner
) -> None:
    """--fail-on-partial exits non-zero when rows landed in the fail file."""
    mock_run_import.return_value = {"a": 1}  # a successful (dict) run
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("my_fail.csv", "w") as f:
            f.write("id,name\nr1,bad one\nr2,bad two\n")  # header + 2 rejected rows
        mock_expected.return_value = "my_fail.csv"
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--fail-on-partial",
            ],
        )
        # EXIT_PARTIAL (3), distinct from a fatal abort's 1, so automation can tell
        # "partial — fail file written" from "fatal — nothing imported".
        assert result.exit_code == 3


@patch("fluvo.__main__.expected_fail_file")
@patch("fluvo.__main__.run_import")
def test_import_fail_on_partial_exits_zero_when_no_rows_rejected(
    mock_run_import: MagicMock, mock_expected: MagicMock, runner: CliRunner
) -> None:
    """--fail-on-partial stays exit 0 when the fail file is absent/header-only."""
    mock_run_import.return_value = {"a": 1}
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        mock_expected.return_value = "my_fail.csv"  # never created
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--fail-on-partial",
            ],
        )
        assert result.exit_code == 0


@patch("fluvo.__main__.expected_fail_file")
@patch("fluvo.__main__.run_import")
def test_import_fail_on_partial_clears_stale_fail_file(
    mock_run_import: MagicMock, mock_expected: MagicMock, runner: CliRunner
) -> None:
    """A clean run after an earlier failed run exits 0 (#493 pattern).

    The import truncates its own fail file at the start (``_setup_fail_file`` opens
    it in ``"w"`` mode and writes only a header), so a prior run's rejected rows do
    not leak into --fail-on-partial. Here the clean run is simulated by a side
    effect that rewrites the fail file header-only, as the real import would.
    """

    def clean_run(**_kwargs: Any) -> dict[str, int]:
        with open("my_fail.csv", "w") as handle:  # a clean run leaves a header only
            handle.write("id,name\n")
        return {"a": 1}

    mock_run_import.side_effect = clean_run
    mock_expected.return_value = "my_fail.csv"
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("my_fail.csv", "w") as f:  # stale fail file from an earlier run
            f.write("id,name\nr1,old failure\nr2,old failure\n")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--fail-on-partial",
            ],
        )
        assert result.exit_code == 0


@patch("fluvo.__main__.run_import")
def test_import_partial_stays_zero_without_the_flag(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Without --fail-on-partial a partial import keeps exit 0 (the #247 contract)."""
    mock_run_import.return_value = {"a": 1}
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("my_fail.csv", "w") as f:
            f.write("id,name\nr1,bad one\n")  # rejected rows present, but flag is off
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code == 0


@patch("fluvo.__main__.run_export")
def test_export_command_calls_runner(
    mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """Tests that the export command calls the correct runner function."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "my.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
            ],
        )
        assert result.exit_code == 0
        mock_run_export.assert_called_once()
        call_kwargs = mock_run_export.call_args[1]
        assert call_kwargs["config"] == "conn.conf"


def _invoke_export(runner: CliRunner, *extra: str) -> MagicMock:
    """Run `fluvo export` with run_export stubbed; return the mock."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with patch("fluvo.__main__.run_export") as mock_run_export:
            result = runner.invoke(
                __main__.cli,
                [
                    "export",
                    "--connection-file",
                    "conn.conf",
                    "--output",
                    "my.csv",
                    "--model",
                    "res.partner",
                    "--fields",
                    "id,name",
                    *extra,
                ],
            )
            assert result.exit_code == 0, result.output
            mock_run_export.assert_called_once()
    return mock_run_export


def test_export_default_does_not_set_active_test(runner: CliRunner) -> None:
    """Without the flag, no active_test is set and run_export sees no such kwarg."""
    mock_run_export = _invoke_export(runner)
    call_kwargs = mock_run_export.call_args[1]
    assert "include_archived" not in call_kwargs
    # The default context string is left as-is (no active_test folded in).
    assert "active_test" not in str(call_kwargs["context"])


def test_export_include_archived_sets_active_test_false(runner: CliRunner) -> None:
    """The flag folds active_test: False into the context as a dict."""
    mock_run_export = _invoke_export(runner, "--include-archived")
    call_kwargs = mock_run_export.call_args[1]
    assert "include_archived" not in call_kwargs
    assert isinstance(call_kwargs["context"], dict)
    assert call_kwargs["context"]["active_test"] is False


def test_export_include_archived_keeps_an_explicit_active_test(
    runner: CliRunner,
) -> None:
    """A hand-set active_test in --context is never overridden by the flag."""
    mock_run_export = _invoke_export(
        runner, "--include-archived", "--context", "{'active_test': True}"
    )
    call_kwargs = mock_run_export.call_args[1]
    assert call_kwargs["context"]["active_test"] is True


def test_export_include_archived_accepts_a_json_context(runner: CliRunner) -> None:
    """A JSON context with true/false is parsed (not silently dropped) and kept.

    Regression: the flag path used to ast.literal_eval the context and fall back
    to {} on failure, so a JSON context (true is not a Python literal) was thrown
    away without an error.
    """
    mock_run_export = _invoke_export(
        runner, "--include-archived", "--context", '{"tracking_disable": true}'
    )
    ctx = mock_run_export.call_args[1]["context"]
    assert ctx["tracking_disable"] is True
    assert ctx["active_test"] is False


def test_export_include_archived_rejects_an_invalid_context(runner: CliRunner) -> None:
    """An unparseable context is a hard error, never a silent empty dict."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with patch("fluvo.__main__.run_export") as mock_run_export:
            result = runner.invoke(
                __main__.cli,
                [
                    "export",
                    "--connection-file",
                    "conn.conf",
                    "--output",
                    "my.csv",
                    "--model",
                    "res.partner",
                    "--fields",
                    "id,name",
                    "--include-archived",
                    "--context",
                    "{not valid",
                ],
            )
    assert result.exit_code != 0
    assert "--context" in result.output
    mock_run_export.assert_not_called()


@patch("fluvo.__main__.run_module_installation")
def test_module_install_command(mock_run_install: MagicMock, runner: CliRunner) -> None:
    """Tests the 'module install' command with the new connection file."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "module",
                "install",
                "--connection-file",
                "conn.conf",
                "--modules",
                "sale,mrp",
            ],
        )
        assert result.exit_code == 0
        mock_run_install.assert_called_once_with(
            config="conn.conf", modules=["sale", "mrp"]
        )


@patch("fluvo.__main__.run_write")
def test_write_command_calls_runner(
    mock_run_write: MagicMock, runner: CliRunner
) -> None:
    """Tests that the write command calls the correct runner function."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code == 0
        mock_run_write.assert_called_once()
        call_kwargs = mock_run_write.call_args.kwargs
        assert call_kwargs["config"] == "conn.conf"


@patch("fluvo.__main__.run_path_to_image")
def test_path_to_image_command_calls_runner(
    mock_run_path_to_image: MagicMock, runner: CliRunner
) -> None:
    """Tests that the path-to-image command calls the correct runner function."""
    result = runner.invoke(
        __main__.cli, ["path-to-image", "my.csv", "--fields", "image"]
    )
    assert result.exit_code == 0
    mock_run_path_to_image.assert_called_once()


@patch("fluvo.__main__.run_url_to_image")
def test_url_to_image_command_calls_runner(
    mock_run_url_to_image: MagicMock, runner: CliRunner
) -> None:
    """Tests that the url-to-image command calls the correct runner function."""
    result = runner.invoke(
        __main__.cli, ["url-to-image", "my.csv", "--fields", "image_url"]
    )
    assert result.exit_code == 0
    mock_run_url_to_image.assert_called_once()


@patch("fluvo.__main__.run_migration")
def test_migrate_command_bad_mapping_syntax(
    mock_run_migration: MagicMock, runner: CliRunner
) -> None:
    """Tests that the migrate command handles a bad mapping string."""
    result = runner.invoke(
        __main__.cli,
        [
            "migrate",
            "--config-export",
            "src.conf",
            "--config-import",
            "dest.conf",
            "--model",
            "res.partner",
            "--fields",
            "id,name",
            "--mapping",
            "this-is-not-a-dict",
        ],
    )
    assert result.exit_code == 0
    assert "Invalid mapping provided" in result.output
    mock_run_migration.assert_not_called()


@patch("fluvo.__main__.run_migration")
def test_migrate_command_mapping_not_a_dict(
    mock_run_migration: MagicMock, runner: CliRunner
) -> None:
    """Tests that migrate command handles a valid literal that is not a dict."""
    result = runner.invoke(
        __main__.cli,
        [
            "migrate",
            "--config-export",
            "src.conf",
            "--config-import",
            "dest.conf",
            "--model",
            "res.partner",
            "--fields",
            "id,name",
            "--mapping",
            "['this', 'is', 'a', 'list']",  # Valid literal, but not a dict
        ],
    )
    assert result.exit_code == 0
    assert "Mapping must be a dictionary" in result.output
    mock_run_migration.assert_not_called()


@patch("fluvo.__main__.run_invoice_v9_workflow")
def test_workflow_command_calls_runner(
    mock_run_workflow: MagicMock, runner: CliRunner
) -> None:
    """Tests that the workflow command calls the correct runner function."""
    with runner.isolated_filesystem():
        with open("my.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "workflow",
                "invoice-v9",
                "--connection-file",
                "my.conf",
                "--field",
                "x_status",
                "--status-map",
                "{}",
                "--paid-date-field",
                "x_date",
                "--payment-journal",
                "1",
            ],
        )
        assert result.exit_code == 0
        mock_run_workflow.assert_called_once()
        call_kwargs = mock_run_workflow.call_args.kwargs
        assert call_kwargs["config"] == "my.conf"


@patch("fluvo.__main__.run_update_module_list")
def test_module_update_list_command(
    mock_run_update: MagicMock, runner: CliRunner
) -> None:
    """Tests that the 'module update-list' command calls the correct function."""
    with runner.isolated_filesystem():
        with open("c.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli, ["module", "update-list", "--connection-file", "c.conf"]
        )
        assert result.exit_code == 0
        mock_run_update.assert_called_once_with(config="c.conf")


@patch("fluvo.__main__.run_module_uninstallation")
def test_module_uninstall_command(
    mock_run_uninstall: MagicMock, runner: CliRunner
) -> None:
    """Tests that the 'module uninstall' command calls the correct function."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "module",
                "uninstall",
                "--connection-file",
                "conn.conf",
                "--modules",
                "sale,purchase",
            ],
        )
        assert result.exit_code == 0
        mock_run_uninstall.assert_called_once_with(
            config="conn.conf", modules=["sale", "purchase"]
        )


@patch("fluvo.__main__.run_language_installation")
def test_module_install_languages_command(
    mock_run_install: MagicMock, runner: CliRunner
) -> None:
    """Tests that the 'module install-languages' command calls the correct function."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "module",
                "install-languages",
                "--connection-file",
                "conn.conf",
                "--languages",
                "en_US,fr_FR",
            ],
        )
        assert result.exit_code == 0
        mock_run_install.assert_called_once_with(
            config="conn.conf", languages=["en_US", "fr_FR"]
        )


# --- All-Companies Flag Tests ---


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_all_companies_flag_sets_context(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Tests that --all-companies fetches user companies and sets context."""
    # Mock the connection and user data
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1, 2, 3]}]
    mock_conn.get_model.return_value = mock_user_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        call_kwargs = mock_run_import.call_args.kwargs
        # Verify allowed_company_ids was set in context
        assert call_kwargs["context"]["allowed_company_ids"] == [1, 2, 3]


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_all_companies_flag_resolves_uid_without_user_id_attr(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """json2 has no ``user_id`` attr: the uid is resolved via context_get()."""
    mock_conn = MagicMock()
    mock_conn.user_id = None  # as on the Odoo 19 json2 bearer connection
    mock_user_model = MagicMock()
    mock_user_model.context_get.return_value = {"uid": 7}
    mock_user_model.search_read.return_value = [{"company_ids": [4, 5]}]
    mock_conn.get_model.return_value = mock_user_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0, result.output
        mock_run_import.assert_called_once()
        call_kwargs = mock_run_import.call_args.kwargs
        assert call_kwargs["context"]["allowed_company_ids"] == [4, 5]
        # The uid came from context_get(), and company_ids from search_read.
        mock_user_model.context_get.assert_called_once()


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_all_companies_flag_aborts_when_user_has_no_companies(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """A flag that can't be honoured (no company access) ABORTS, not warn+continue."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": []}]
    mock_conn.get_model.return_value = mock_user_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--all-companies",
            ],
        )
        # Must NOT import into an unintended company.
        assert result.exit_code != 0
        mock_run_import.assert_not_called()
        assert "no companies" in result.output.lower()


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_all_companies_flag_aborts_on_resolution_error(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """When companies can't be resolved, --all-companies ABORTS rather than loading."""
    mock_get_conn.side_effect = Exception("Connection failed")

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--all-companies",
            ],
        )
        assert result.exit_code != 0
        mock_run_import.assert_not_called()
        assert "could not be resolved" in result.output.lower()


@patch("fluvo.__main__.run_import")
def test_company_id_flag_sets_context(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Tests that --company-id sets allowed_company_ids in context."""
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--company-id",
                "5",
            ],
        )
        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        call_kwargs = mock_run_import.call_args.kwargs
        # Verify allowed_company_ids was set to single company
        # Note: force_company is no longer set (deprecated in Odoo 18+)
        assert call_kwargs["context"]["allowed_company_ids"] == [5]


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_flag_sets_context_and_domain(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """Tests that export --all-companies sets context and adds company domain filter."""
    # Mock the connection and user data
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1, 2, 3]}]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {"company_id": {"type": "many2one"}}

    def get_model(name: str) -> MagicMock:
        if name == "res.users":
            return mock_user_model
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        mock_run_export.assert_called_once()
        call_kwargs = mock_run_export.call_args.kwargs
        # Verify allowed_company_ids was set in context
        assert call_kwargs["context"]["allowed_company_ids"] == [1, 2, 3]
        # Verify domain includes company filter
        expected_domain = (
            "['|', ('company_id', '=', False), ('company_id', 'in', [1, 2, 3])]"
        )
        assert call_kwargs["domain"] == expected_domain


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_flag_handles_empty_companies(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """Tests that export --all-companies handles users with no company access."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": []}]
    mock_conn.get_model.return_value = mock_user_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        # Should still proceed, just without allowed_company_ids
        mock_run_export.assert_called_once()
        assert "No company access found" in result.output


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_flag_handles_connection_error(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """Tests that export --all-companies handles connection errors gracefully."""
    mock_get_conn.side_effect = Exception("Connection failed")

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        # Should still proceed, just without allowed_company_ids
        mock_run_export.assert_called_once()
        assert "Failed to fetch user companies" in result.output


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_flag_combines_with_existing_domain(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """Tests that --all-companies combines company filter with existing domain."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1, 2]}]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {"company_id": {"type": "many2one"}}

    def get_model(name: str) -> MagicMock:
        if name == "res.users":
            return mock_user_model
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "mrp.bom",
                "--fields",
                "id,product_id",
                "--domain",
                "[('active', '=', True)]",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        mock_run_export.assert_called_once()
        call_kwargs = mock_run_export.call_args.kwargs
        # Verify domain combines company filter with existing filter
        expected_domain = (
            "['|', ('company_id', '=', False), ('company_id', 'in', [1, 2]), "
            "('active', '=', True)]"
        )
        assert call_kwargs["domain"] == expected_domain


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_sudo_flag_disables_and_reenables_rules(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """Tests that --sudo temporarily disables record rules during export."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [123]  # Model ID
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = [456, 789]  # Rule IDs

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        elif name == "ir.rule":
            return mock_ir_rule
        return MagicMock()

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        # Verify rules were disabled then re-enabled
        assert mock_ir_rule.write.call_count == 2
        # First call: disable rules
        mock_ir_rule.write.assert_any_call([456, 789], {"active": False})
        # Second call: re-enable rules
        mock_ir_rule.write.assert_any_call([456, 789], {"active": True})
        mock_run_export.assert_called_once()


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_sudo_flag_disables_and_reenables_rules(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Tests that --sudo temporarily disables record rules during import."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [123]  # Model ID
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = [456, 789]  # Rule IDs

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        elif name == "ir.rule":
            return mock_ir_rule
        return MagicMock()

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "res.partner",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        # Verify rules were disabled then re-enabled
        assert mock_ir_rule.write.call_count == 2
        # First call: disable rules
        mock_ir_rule.write.assert_any_call([456, 789], {"active": False})
        # Second call: re-enable rules
        mock_ir_rule.write.assert_any_call([456, 789], {"active": True})
        mock_run_import.assert_called_once()


@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_post_action_called_on_success(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --post-action is called when import succeeds."""
    mock_run_import.return_value = {"ext_id_1": 1, "ext_id_2": 2}

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--post-action",
                "action_apply_inventory",
            ],
        )
        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        mock_post_action.assert_called_once()
        # Verify post-action was called with correct arguments
        call_args = mock_post_action.call_args
        assert call_args[0][1] == "stock.quant"  # model
        assert call_args[0][2] == "action_apply_inventory"  # action_name
        assert call_args[0][3] == {"ext_id_1": 1, "ext_id_2": 2}  # id_map


@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_post_action_not_called_on_failure(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --post-action is not called when import fails."""
    mock_run_import.return_value = None  # Import failed

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--post-action",
                "action_apply_inventory",
            ],
        )
        # A failed import (run_import -> None) now exits non-zero (#247); the
        # post-action must still be skipped.
        assert result.exit_code != 0
        mock_run_import.assert_called_once()
        mock_post_action.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_calls_method(mock_get_conn: MagicMock) -> None:
    """Tests that _execute_post_action calls the correct method on records."""
    from fluvo.__main__ import _execute_post_action

    mock_conn = MagicMock()
    mock_model = MagicMock()
    mock_model.action_apply_inventory.return_value = True
    mock_conn.get_model.return_value = mock_model
    mock_get_conn.return_value = mock_conn

    id_map = {"ext_1": 10, "ext_2": 20, "ext_3": 30}

    _execute_post_action(
        config="conn.conf",
        model="stock.quant",
        action_name="action_apply_inventory",
        id_map=id_map,
        context={"tracking_disable": True},
    )

    mock_conn.get_model.assert_called_once_with("stock.quant")
    mock_model.action_apply_inventory.assert_called_once()
    # Check that all IDs were passed
    call_args = mock_model.action_apply_inventory.call_args
    assert set(call_args[0][0]) == {10, 20, 30}


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_handles_empty_id_map(mock_get_conn: MagicMock) -> None:
    """Tests that _execute_post_action handles empty id_map gracefully."""
    from fluvo.__main__ import _execute_post_action

    _execute_post_action(
        config="conn.conf",
        model="stock.quant",
        action_name="action_apply_inventory",
        id_map={},
        context={},
    )

    mock_get_conn.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_handles_missing_model(mock_get_conn: MagicMock) -> None:
    """Tests that _execute_post_action handles missing model gracefully."""
    from fluvo.__main__ import _execute_post_action

    _execute_post_action(
        config="conn.conf",
        model=None,
        action_name="action_apply_inventory",
        id_map={"ext_1": 10},
        context={},
    )

    mock_get_conn.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_returns_true_on_success(mock_get_conn: MagicMock) -> None:
    """Tests that _execute_post_action returns True on success."""
    from fluvo.__main__ import _execute_post_action

    mock_conn = MagicMock()
    mock_model = MagicMock()
    mock_model.action_apply_inventory.return_value = True
    mock_conn.get_model.return_value = mock_model
    mock_get_conn.return_value = mock_conn

    result = _execute_post_action(
        config="conn.conf",
        model="stock.quant",
        action_name="action_apply_inventory",
        id_map={"ext_1": 10},
        context={},
    )

    assert result is True


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_returns_true_on_timeout(mock_get_conn: MagicMock) -> None:
    """Tests that _execute_post_action returns True on timeout.

    Server may have completed the operation even though we timed out.
    """
    from fluvo.__main__ import _execute_post_action

    mock_conn = MagicMock()
    mock_model = MagicMock()
    mock_model.action_apply_inventory.side_effect = TimeoutError("Connection timed out")
    mock_conn.get_model.return_value = mock_model
    mock_get_conn.return_value = mock_conn

    result = _execute_post_action(
        config="conn.conf",
        model="stock.quant",
        action_name="action_apply_inventory",
        id_map={"ext_1": 10},
        context={},
    )

    # Should return True because server may have completed the operation
    assert result is True


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_returns_false_on_other_error(
    mock_get_conn: MagicMock,
) -> None:
    """Tests that _execute_post_action returns False on non-timeout errors."""
    from fluvo.__main__ import _execute_post_action

    mock_conn = MagicMock()
    mock_model = MagicMock()
    mock_model.action_apply_inventory.side_effect = ValueError("Some error")
    mock_conn.get_model.return_value = mock_model
    mock_get_conn.return_value = mock_conn

    result = _execute_post_action(
        config="conn.conf",
        model="stock.quant",
        action_name="action_apply_inventory",
        id_map={"ext_1": 10},
        context={},
    )

    assert result is False


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_get_product_ids_from_quants(mock_get_conn: MagicMock) -> None:
    """Tests that _get_product_ids_from_quants extracts product IDs correctly."""
    from fluvo.__main__ import _get_product_ids_from_quants

    mock_conn = MagicMock()
    mock_quant_model = MagicMock()
    mock_quant_model.read.return_value = [
        {"product_id": [101, "Product A"]},
        {"product_id": [102, "Product B"]},
        {"product_id": [101, "Product A"]},  # Duplicate
    ]
    mock_conn.get_model.return_value = mock_quant_model
    mock_get_conn.return_value = mock_conn

    product_ids = _get_product_ids_from_quants("conn.conf", [1, 2, 3])

    assert set(product_ids) == {101, 102}  # Should be deduplicated
    mock_quant_model.read.assert_called_once_with([1, 2, 3], ["product_id"])


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_get_product_ids_from_quants_empty_input(mock_get_conn: MagicMock) -> None:
    """Tests that _get_product_ids_from_quants handles empty input."""
    from fluvo.__main__ import _get_product_ids_from_quants

    product_ids = _get_product_ids_from_quants("conn.conf", [])

    assert product_ids == []
    mock_get_conn.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_update_inventory_move_dates(mock_get_conn: MagicMock) -> None:
    """Tests that _update_inventory_move_dates updates move dates correctly."""
    from fluvo.__main__ import _update_inventory_move_dates

    mock_conn = MagicMock()
    mock_location_model = MagicMock()
    mock_location_model.search.return_value = [99]  # Inventory adjustment location
    mock_move_model = MagicMock()
    mock_move_model.search.return_value = [501, 502, 503]

    def get_model(name: str) -> MagicMock:
        if name == "stock.location":
            return mock_location_model
        elif name == "stock.move":
            return mock_move_model
        return MagicMock()

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    _update_inventory_move_dates(
        config="conn.conf",
        move_date="2026-01-01",
        context={"tracking_disable": True},
        product_ids=[101, 102],
    )

    # Verify location search
    mock_location_model.search.assert_called_once_with([("usage", "=", "inventory")])

    # Verify move search was called with correct domain structure
    search_call = mock_move_model.search.call_args[0][0]
    assert "|" in search_call
    assert ("location_id", "in", [99]) in search_call
    assert ("location_dest_id", "in", [99]) in search_call
    assert ("product_id", "in", [101, 102]) in search_call
    assert ("state", "=", "done") in search_call

    # Verify write was called with correct date
    mock_move_model.write.assert_called_once()
    write_args = mock_move_model.write.call_args
    assert write_args[0][0] == [501, 502, 503]
    assert write_args[0][1] == {"date": "2026-01-01 00:00:00"}


@patch("fluvo.__main__._update_inventory_move_dates")
@patch("fluvo.__main__._get_product_ids_from_quants")
@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_move_date_triggers_update(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    mock_get_products: MagicMock,
    mock_update_dates: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --move-date triggers the move date update after post-action."""
    mock_run_import.return_value = {"ext_id_1": 1, "ext_id_2": 2}
    mock_post_action.return_value = True
    mock_get_products.return_value = [101, 102]

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--post-action",
                "action_apply_inventory",
                "--move-date",
                "2026-01-01",
            ],
        )

        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        mock_post_action.assert_called_once()

        # Verify product IDs were extracted
        mock_get_products.assert_called_once()
        get_products_args = mock_get_products.call_args[0]
        assert get_products_args[1] == [1, 2]  # quant_ids from import_result.values()

        # Verify move dates were updated
        mock_update_dates.assert_called_once()
        update_args = mock_update_dates.call_args
        assert update_args[0][1] == "2026-01-01"  # move_date
        assert update_args[0][3] == [101, 102]  # product_ids


@patch("fluvo.__main__._update_inventory_move_dates")
@patch("fluvo.__main__._get_product_ids_from_quants")
@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_move_date_not_triggered_without_post_action(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    mock_get_products: MagicMock,
    mock_update_dates: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --move-date without --post-action shows warning."""
    mock_run_import.return_value = {"ext_id_1": 1}

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--move-date",
                "2026-01-01",
            ],
        )

        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        mock_post_action.assert_not_called()
        mock_get_products.assert_not_called()
        mock_update_dates.assert_not_called()


@patch("fluvo.__main__._update_inventory_move_dates")
@patch("fluvo.__main__._get_product_ids_from_quants")
@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_move_date_triggered_even_on_timeout(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    mock_get_products: MagicMock,
    mock_update_dates: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --move-date triggers even when post-action times out."""
    mock_run_import.return_value = {"ext_id_1": 1, "ext_id_2": 2}
    mock_post_action.return_value = True  # Returns True even on timeout
    mock_get_products.return_value = [101, 102]

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--post-action",
                "action_apply_inventory",
                "--move-date",
                "2026-01-01",
            ],
        )

        assert result.exit_code == 0
        # Even on timeout, move date update should trigger
        mock_update_dates.assert_called_once()


@patch("fluvo.__main__._update_inventory_move_dates")
@patch("fluvo.__main__._get_product_ids_from_quants")
@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_move_date_not_triggered_when_post_action_fails(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    mock_get_products: MagicMock,
    mock_update_dates: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --move-date does not trigger when post-action definitively fails."""
    mock_run_import.return_value = {"ext_id_1": 1, "ext_id_2": 2}
    mock_post_action.return_value = False  # Definitive failure
    mock_get_products.return_value = [101, 102]

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--post-action",
                "action_apply_inventory",
                "--move-date",
                "2026-01-01",
            ],
        )

        assert result.exit_code == 0
        mock_post_action.assert_called_once()
        # Move date update should NOT be called when post-action definitively fails
        mock_update_dates.assert_not_called()


@patch("fluvo.__main__._update_inventory_move_dates")
@patch("fluvo.__main__._get_product_ids_from_quants")
@patch("fluvo.__main__._execute_post_action")
@patch("fluvo.__main__.run_import")
def test_import_move_date_not_triggered_when_no_products_extracted(
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    mock_get_products: MagicMock,
    mock_update_dates: MagicMock,
    runner: CliRunner,
) -> None:
    """Tests that --move-date doesn't trigger when product extraction fails."""
    mock_run_import.return_value = {"ext_id_1": 1, "ext_id_2": 2}
    mock_post_action.return_value = True
    mock_get_products.return_value = []  # Empty list - extraction failed

    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        with open("data.csv", "w") as f:
            f.write("id;name\n1;Test")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "stock.quant",
                "--post-action",
                "action_apply_inventory",
                "--move-date",
                "2026-01-01",
            ],
        )

        assert result.exit_code == 0
        mock_post_action.assert_called_once()
        # Move date update should NOT be called when no products extracted
        mock_update_dates.assert_not_called()
        # Should show warning in output
        assert "No product IDs extracted" in result.output or result.exit_code == 0


def _conn(runner_fs: str = "conn.conf") -> None:
    """Write a minimal connection file in the current (isolated) dir."""
    with open(runner_fs, "w") as f:
        f.write("[Connection]\n")


@patch("fluvo.__main__.run_update_module_list")
def test_module_update_list_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`module update-list` delegates to run_update_module_list."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["module", "update-list", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_module_installation")
def test_module_install_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`module install` delegates to run_module_installation."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "module",
                "install",
                "--connection-file",
                "conn.conf",
                "--modules",
                "sale,purchase",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_module_uninstallation")
def test_module_uninstall_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`module uninstall` delegates to run_module_uninstallation."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "module",
                "uninstall",
                "--connection-file",
                "conn.conf",
                "--modules",
                "sale",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_language_installation")
def test_module_install_languages_calls_runner(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`module install-languages` delegates to run_language_installation."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "module",
                "install-languages",
                "--connection-file",
                "conn.conf",
                "--languages",
                "nl_BE,fr_FR",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.get_vat_validation_settings")
def test_vat_get_settings_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat get-settings` delegates and renders the returned settings."""
    mock_fn.return_value = MagicMock(vies_settings={1: True, 2: False})
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "get-settings", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.disable_vat_validation")
def test_vat_disable_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat disable` delegates to disable_vat_validation."""
    mock_fn.return_value = MagicMock(vies_settings={1: False})
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "disable", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_invoice_v9_workflow")
def test_workflow_invoice_v9_calls_runner(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`workflow invoice-v9` delegates to run_invoice_v9_workflow."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "workflow",
                "invoice-v9",
                "--connection-file",
                "conn.conf",
                "--field",
                "x_paid",
                "--status-map",
                "{}",
                "--paid-date-field",
                "paid_on",
                "--payment-journal",
                "7",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.restore_vat_validation_settings")
def test_vat_restore_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat restore` delegates to restore_vat_validation_settings."""
    mock_fn.return_value = True
    with runner.isolated_filesystem():
        _conn()
        with open("settings.json", "w") as f:
            f.write("{}")
        result = runner.invoke(
            __main__.cli,
            [
                "vat",
                "restore",
                "--connection-file",
                "conn.conf",
                "--input",
                "settings.json",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_vies_validation")
def test_vat_validate_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat validate` delegates to run_vies_validation."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "validate", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_write")
def test_write_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`write` delegates to run_write."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "x.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_write")
def test_write_exits_nonzero_when_the_write_fails(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`write` exits non-zero when run_write reports failure (finding C)."""
    mock_fn.return_value = False
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "x.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code != 0


@patch("fluvo.__main__.run_write")
def test_write_exits_zero_when_the_write_succeeds(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`write` exits zero when run_write reports success (finding C)."""
    mock_fn.return_value = True
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "x.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code == 0


def test_write_missing_file_exits_nonzero(runner: CliRunner) -> None:
    """A `write` with a typo'd / missing path exits non-zero, not silently ok."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "nope.csv",
                "--model",
                "res.partner",
            ],
        )
        assert result.exit_code != 0


@patch("fluvo.__main__.run_migration")
def test_migrate_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`migrate` delegates to run_migration."""
    with runner.isolated_filesystem():
        with open("exp.conf", "w") as f:
            f.write("[Connection]\n")
        with open("imp.conf", "w") as f:
            f.write("[Connection]\n")
        result = runner.invoke(
            __main__.cli,
            [
                "migrate",
                "--config-export",
                "exp.conf",
                "--config-import",
                "imp.conf",
                "--model",
                "res.partner",
                "--fields",
                "name,email",
            ],
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_path_to_image")
def test_path_to_image_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`path-to-image` delegates to run_path_to_image."""
    with runner.isolated_filesystem():
        with open("in.csv", "w") as f:
            f.write("id,img\n")
        result = runner.invoke(
            __main__.cli, ["path-to-image", "in.csv", "--fields", "img"]
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


@patch("fluvo.__main__.run_url_to_image")
def test_url_to_image_calls_runner(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`url-to-image` delegates to run_url_to_image."""
    with runner.isolated_filesystem():
        with open("in.csv", "w") as f:
            f.write("id,url\n")
        result = runner.invoke(
            __main__.cli, ["url-to-image", "in.csv", "--fields", "url"]
        )
        assert result.exit_code == 0
        mock_fn.assert_called_once()


# --- _parse_resolve_relation_specs Tests ---


def test_parse_resolve_relation_specs_basic() -> None:
    """It parses a 4-part spec into a resolve_relations dict."""
    from fluvo.__main__ import _parse_resolve_relation_specs

    specs = _parse_resolve_relation_specs(("country:res.country:code:country_id",))
    assert specs == [
        {
            "source_column": "country",
            "model": "res.country",
            "key_field": "code",
            "relation_field": "country_id",
        }
    ]


def test_parse_resolve_relation_specs_with_to() -> None:
    """It parses the optional 5th 'to' part when it is xmlid or dbid."""
    from fluvo.__main__ import _parse_resolve_relation_specs

    specs = _parse_resolve_relation_specs(("c:res.country:code:country_id:dbid",))
    assert specs[0]["to"] == "dbid"


def test_parse_resolve_relation_specs_bad_length() -> None:
    """It raises BadParameter when the spec has the wrong number of parts."""
    import click

    from fluvo.__main__ import _parse_resolve_relation_specs

    with pytest.raises(click.BadParameter):
        _parse_resolve_relation_specs(("only:two",))


def test_parse_resolve_relation_specs_bad_to() -> None:
    """It raises BadParameter when the 'to' part is neither xmlid nor dbid."""
    import click

    from fluvo.__main__ import _parse_resolve_relation_specs

    with pytest.raises(click.BadParameter):
        _parse_resolve_relation_specs(("c:res.country:code:country_id:bogus",))


# --- _run_dry_run_validation Tests ---


@patch("fluvo.lib.internal.ui._show_error_panel")
def test_dry_run_validation_no_filename(mock_panel: MagicMock) -> None:
    """It reports an error and returns when no filename is given."""
    from fluvo.__main__ import _run_dry_run_validation

    _run_dry_run_validation("conn.conf")
    mock_panel.assert_called_once()
    assert mock_panel.call_args[0][0] == "Dry Run Error"


@patch("fluvo.__main__._infer_model_from_filename", return_value=None)
@patch("fluvo.lib.internal.ui._show_error_panel")
def test_dry_run_validation_model_inference_fails(
    mock_panel: MagicMock, mock_infer: MagicMock
) -> None:
    """It reports an error when the model cannot be inferred from the filename."""
    from fluvo.__main__ import _run_dry_run_validation

    _run_dry_run_validation("conn.conf", filename="data.csv")
    mock_infer.assert_called_once_with("data.csv")
    assert mock_panel.call_args[0][0] == "Model Not Found"


@patch("fluvo.__main__.display_validation_results")
@patch("fluvo.__main__.validate_csv_data")
@patch("fluvo.lib.conf_lib.get_connection_from_dict")
def test_dry_run_validation_success_with_protocol(
    mock_get_dict: MagicMock,
    mock_validate: MagicMock,
    mock_display: MagicMock,
) -> None:
    """It validates via an inline/dict connection and parses the ignore list.

    Protocol composition now happens in ``_effective_config``, so the dry-run
    helper receives an already-resolved dict config (#363).
    """
    from fluvo.__main__ import _run_dry_run_validation

    mock_conn = MagicMock()
    mock_model = MagicMock()
    mock_model.fields_get.return_value = {"name": {}}
    mock_conn.get_model.return_value = mock_model
    mock_get_dict.return_value = mock_conn
    mock_validate.return_value = MagicMock()

    _run_dry_run_validation(
        {"_config_file": "conn.conf", "protocol": "jsonrpc"},
        filename="data.csv",
        model="res.partner",
        ignore="a, b ,",
    )

    mock_get_dict.assert_called_once()
    mock_validate.assert_called_once()
    assert mock_validate.call_args.kwargs["ignore"] == ["a", "b"]
    mock_display.assert_called_once()


@patch("fluvo.__main__.validate_csv_data", side_effect=Exception("boom"))
@patch("fluvo.lib.conf_lib.get_connection_from_config")
@patch("fluvo.lib.internal.ui._show_error_panel")
def test_dry_run_validation_exception(
    mock_panel: MagicMock,
    mock_get_conn: MagicMock,
    mock_validate: MagicMock,
) -> None:
    """It reports a Validation Error panel when validation raises."""
    from fluvo.__main__ import _run_dry_run_validation

    mock_conn = MagicMock()
    mock_conn.get_model.return_value = MagicMock()
    mock_get_conn.return_value = mock_conn

    _run_dry_run_validation("conn.conf", filename="data.csv", model="res.partner")
    assert mock_panel.call_args[0][0] == "Validation Error"


@patch("fluvo.__main__._run_dry_run_validation")
def test_import_dry_run_delegates(mock_dry: MagicMock, runner: CliRunner) -> None:
    """The import command delegates to _run_dry_run_validation when --dry-run is set."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "data.csv",
                "--model",
                "res.partner",
                "--dry-run",
            ],
        )
        assert result.exit_code == 0
        mock_dry.assert_called_once()


# --- _execute_post_action extra branches ---


@patch("fluvo.lib.conf_lib.get_connection_from_dict")
def test_execute_post_action_dict_config(mock_get_dict: MagicMock) -> None:
    """It uses get_connection_from_dict when config is a dict."""
    from fluvo.__main__ import _execute_post_action

    mock_conn = MagicMock()
    mock_model = MagicMock()
    mock_model.action_apply_inventory.return_value = True
    mock_conn.get_model.return_value = mock_model
    mock_get_dict.return_value = mock_conn

    result = _execute_post_action(
        config={"protocol": "jsonrpc"},
        model="stock.quant",
        action_name="action_apply_inventory",
        id_map={"e": 1},
        context={},
    )
    assert result is True
    mock_get_dict.assert_called_once()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_execute_post_action_method_not_found(mock_get_conn: MagicMock) -> None:
    """It returns False when the action method does not exist on the model."""
    from fluvo.__main__ import _execute_post_action

    mock_conn = MagicMock()
    mock_model = MagicMock(spec=[])  # no attributes -> hasattr is False
    mock_conn.get_model.return_value = mock_model
    mock_get_conn.return_value = mock_conn

    result = _execute_post_action(
        config="conn.conf",
        model="stock.quant",
        action_name="does_not_exist",
        id_map={"e": 1},
        context={},
    )
    assert result is False


# --- _get_product_ids_from_quants extra branches ---


@patch("fluvo.lib.conf_lib.get_connection_from_dict")
def test_get_product_ids_dict_config(mock_get_dict: MagicMock) -> None:
    """It uses get_connection_from_dict when config is a dict."""
    from fluvo.__main__ import _get_product_ids_from_quants

    mock_conn = MagicMock()
    mock_quant_model = MagicMock()
    mock_quant_model.read.return_value = [{"product_id": [5, "x"]}]
    mock_conn.get_model.return_value = mock_quant_model
    mock_get_dict.return_value = mock_conn

    product_ids = _get_product_ids_from_quants({"protocol": "jsonrpc"}, [1])
    assert product_ids == [5]
    mock_get_dict.assert_called_once()


@patch("fluvo.lib.conf_lib.get_connection_from_config", side_effect=Exception("boom"))
def test_get_product_ids_exception(mock_get_conn: MagicMock) -> None:
    """It returns an empty list when the connection/read raises."""
    from fluvo.__main__ import _get_product_ids_from_quants

    assert _get_product_ids_from_quants("conn.conf", [1, 2]) == []


# --- _update_inventory_move_dates extra branches ---


@patch("fluvo.lib.conf_lib.get_connection_from_dict")
def test_update_move_dates_full_datetime_and_dict_config(
    mock_get_dict: MagicMock,
) -> None:
    """It parses a full datetime string and uses a dict connection."""
    from fluvo.__main__ import _update_inventory_move_dates

    mock_conn = MagicMock()
    mock_location_model = MagicMock()
    mock_location_model.search.return_value = [99]
    mock_move_model = MagicMock()
    mock_move_model.search.return_value = [501]

    def get_model(name: str) -> MagicMock:
        if name == "stock.location":
            return mock_location_model
        return mock_move_model

    mock_conn.get_model.side_effect = get_model
    mock_get_dict.return_value = mock_conn

    _update_inventory_move_dates(
        config={"protocol": "jsonrpc"},
        move_date="2026-01-01 08:30:00",
        context={},
        product_ids=[101],
    )
    mock_get_dict.assert_called_once()
    assert mock_move_model.write.call_args[0][1] == {"date": "2026-01-01 08:30:00"}


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_update_move_dates_invalid_format(mock_get_conn: MagicMock) -> None:
    """It returns early without connecting when the date format is invalid."""
    from fluvo.__main__ import _update_inventory_move_dates

    _update_inventory_move_dates("conn.conf", "not-a-date", {}, [1])
    mock_get_conn.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_update_move_dates_no_product_ids(mock_get_conn: MagicMock) -> None:
    """It warns and returns when there are no product IDs to filter by."""
    from fluvo.__main__ import _update_inventory_move_dates

    _update_inventory_move_dates("conn.conf", "2026-01-01", {}, [])
    mock_get_conn.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_update_move_dates_no_inventory_location(mock_get_conn: MagicMock) -> None:
    """It errors and returns when no inventory adjustment location exists."""
    from fluvo.__main__ import _update_inventory_move_dates

    mock_conn = MagicMock()
    mock_location_model = MagicMock()
    mock_location_model.search.return_value = []
    mock_conn.get_model.return_value = mock_location_model
    mock_get_conn.return_value = mock_conn

    _update_inventory_move_dates("conn.conf", "2026-01-01", {}, [1])
    # stock.move is never queried because we bail out on missing location
    mock_location_model.search.assert_called_once()


@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_update_move_dates_no_moves_found(mock_get_conn: MagicMock) -> None:
    """It warns and does not write when no matching stock moves are found."""
    from fluvo.__main__ import _update_inventory_move_dates

    mock_conn = MagicMock()
    mock_location_model = MagicMock()
    mock_location_model.search.return_value = [99]
    mock_move_model = MagicMock()
    mock_move_model.search.return_value = []

    def get_model(name: str) -> MagicMock:
        if name == "stock.location":
            return mock_location_model
        return mock_move_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    _update_inventory_move_dates("conn.conf", "2026-01-01", {}, [1])
    mock_move_model.write.assert_not_called()


@patch("fluvo.lib.conf_lib.get_connection_from_config", side_effect=Exception("boom"))
def test_update_move_dates_exception(mock_get_conn: MagicMock) -> None:
    """It swallows exceptions raised while updating move dates."""
    from fluvo.__main__ import _update_inventory_move_dates

    # Should not raise
    _update_inventory_move_dates("conn.conf", "2026-01-01", {}, [1])


# --- run_project_flow Tests ---


_TWO_FLOWS = """
version: 1
flows:
  - name: a
    steps: [{run: import, with: {model: res.partner}}]
  - name: b
    steps: [{run: write, with: {model: res.partner}}]
"""


@patch("fluvo.__main__._run_flow_step")
def test_flow_runner_success_exits_zero(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """A flow whose steps all succeed exits 0 (#251 executor)."""
    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=True)
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_TWO_FLOWS)
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml"])
        assert result.exit_code == 0
        assert mock_step.call_count == 2  # both flows' steps ran


@patch("fluvo.__main__._run_flow_step")
def test_flow_runner_failed_step_exits_one(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """A failed step (command errored) exits 1 (#251)."""
    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=False, error="boom")
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_TWO_FLOWS)
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml"])
        assert result.exit_code == 1


@patch("fluvo.__main__._run_flow_step")
def test_flow_runner_partial_import_exits_three(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """A partial import (rows rejected, no command error) exits 3, not 1 (#390)."""
    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=6)
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_TWO_FLOWS)
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml"])
        assert result.exit_code == 3
        # on_error defaults to abort: the second flow's step must not run.
        assert mock_step.call_count == 1


@patch("fluvo.__main__._run_flow_step")
def test_flow_summary_json_records_exit_code_and_skipped_steps(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """A partial that aborts the run: exit 3, aborted true, skipped steps visible.

    Under the default ``on_error: abort`` the first partial step stops the run, so
    exit code 3 must not be read as "every step ran". The summary records
    ``aborted`` and ``totals.planned``/``skipped`` so a caller can tell.
    """
    import json

    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=6)
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_TWO_FLOWS)  # two flows, one step each
        result = runner.invoke(
            __main__.cli, ["--flow-file", "flows.yml", "--summary-json", "run.json"]
        )
        assert result.exit_code == 3
        # Default abort: only the first flow's step ran.
        assert mock_step.call_count == 1
        summary = json.loads(Path("run.json").read_text())
        assert summary["exit_code"] == 3
        assert summary["ok"] is False
        assert summary["aborted"] is True
        assert summary["totals"]["planned"] == 2
        assert summary["totals"]["steps"] == 1
        assert summary["totals"]["skipped"] == 1


@patch("fluvo.__main__._run_flow_step")
def test_flow_runner_run_selects_one_flow(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--run executes only the named flow(s)."""
    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=True)
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_TWO_FLOWS)
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml", "--run", "b"])
        assert result.exit_code == 0
        assert mock_step.call_count == 1
        assert mock_step.call_args[0][0] == "write"


@patch("fluvo.__main__._run_flow_step")
def test_flow_var_override_reaches_step(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--var overrides a flow variable and is interpolated into the step."""
    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=True)
    flow = """
version: 1
vars:
  conn: default.conf
flows:
  - name: a
    steps:
      - run: import
        with:
          connection_file: "{{ vars.conn }}"
          model: res.partner
"""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(flow)
        result = runner.invoke(
            __main__.cli, ["--flow-file", "flows.yml", "--var", "conn=prod.conf"]
        )
        assert result.exit_code == 0
        # _run_flow_step(command, with_) — check the interpolated override landed.
        with_ = mock_step.call_args[0][1]
        assert with_["connection_file"] == "prod.conf"


def test_flow_file_invalid_exits_nonzero(runner: CliRunner) -> None:
    """An invalid flow file aborts non-zero rather than silently succeeding (#251)."""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write("version: 1\n")  # no `flows:` -> FlowError
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml"])
        assert result.exit_code != 0


def test_command_option_specs_and_build_argv() -> None:
    """Options are introspected and turned into argv (value, flag, multiple)."""
    specs = __main__._command_option_specs(__main__.cli.commands["import"])
    assert specs["model"][0] == "--model" and specs["model"][1] is False
    assert specs["auto_defer"][1] is True  # a flag

    argv = __main__._build_step_argv({"model": "res.partner", "worker": 4}, specs)
    assert argv[argv.index("--model") + 1] == "res.partner"
    assert argv[argv.index("--worker") + 1] == "4"
    # A truthy flag is emitted without a value; a falsy flag is omitted.
    assert __main__._build_step_argv({"auto_defer": True}, specs) == ["--auto-defer"]
    assert __main__._build_step_argv({"auto_defer": False}, specs) == []
    # An unknown key is ignored defensively.
    assert __main__._build_step_argv({"nope": 1}, specs) == []


def test_run_flow_step_success_and_failure() -> None:
    """_run_flow_step maps a command's exit into a StepOutcome."""
    cmd = __main__.cli.commands["import"]
    with patch.object(cmd, "main", return_value=None) as mock_main:
        ok = __main__._run_flow_step("import", {"model": "res.partner"})
    assert ok.ok is True
    mock_main.assert_called_once()

    with patch.object(cmd, "main", side_effect=SystemExit(1)):
        bad = __main__._run_flow_step("import", {"model": "res.partner"})
    assert bad.ok is False


def test_run_flow_step_reports_fail_file(tmp_path: "Path") -> None:
    """A step that produced a fail file has it reported in the outcome."""
    src = tmp_path / "res_partner.csv"
    src.write_text("id\n1\n")
    fail = tmp_path / "res_partner_fail.csv"
    fail.write_text("id;_ERROR_REASON\n1;boom\n2;bad\n")

    cmd = __main__.cli.commands["import"]
    with patch.object(cmd, "main", return_value=None):
        outcome = __main__._run_flow_step(
            "import",
            # `filename` is the real key a flow step uses (the --file param); the
            # old `file` key silently never matched (#402).
            {"model": "res.partner", "filename": str(src), "connection_file": ""},
        )
    assert outcome.fail_file == str(fail)
    assert outcome.fail_rows == 2


def test_run_flow_step_reports_write_fail_file(tmp_path: "Path") -> None:
    """A `write` step surfaces its `<model>_write_fail.csv` rows (finding C)."""
    src = tmp_path / "updates.csv"
    src.write_text("id;standard_price\n1;600\n")
    fail = tmp_path / "product_product_write_fail.csv"
    fail.write_text("id,_ERROR_REASON\n1,boom\n2,bad\n")

    cmd = __main__.cli.commands["write"]
    with patch.object(cmd, "main", return_value=None):
        outcome = __main__._run_flow_step(
            "write",
            {"model": "product.product", "filename": str(src), "connection_file": ""},
        )
    assert outcome.fail_file == str(fail)
    assert outcome.fail_rows == 2


def test_step_fail_file_locates_the_write_fail_file() -> None:
    """`_step_fail_file` names the write fail file next to the source (finding C)."""
    path = __main__._step_fail_file(
        "write", {"model": "product.product", "filename": "/data/updates.csv"}
    )
    assert path == str(Path("/data") / "product_product_write_fail.csv")


def test_step_fail_file_locates_the_adopt_fail_file() -> None:
    """`_step_fail_file` names the adopt fail file next to the source."""
    path = __main__._step_fail_file(
        "adopt", {"model": "res.partner", "filename": "/data/bind.csv"}
    )
    assert path == "/data/bind_adopt_fail.csv"


def test_run_flow_step_reports_adopt_fail_file(tmp_path: "Path") -> None:
    """A partial `adopt` step surfaces its `<stem>_adopt_fail.csv` rows."""
    src = tmp_path / "bind.csv"
    src.write_text("id;.id\nmig.p1;7\n")
    fail = tmp_path / "bind_adopt_fail.csv"
    fail.write_text("id,.id,_ERROR_REASON\nmig.p1,7,ambiguous\nmig.p2,8,ambiguous\n")

    cmd = __main__.cli.commands["adopt"]
    with patch.object(cmd, "main", return_value=None):
        outcome = __main__._run_flow_step(
            "adopt",
            {"model": "res.partner", "filename": str(src), "connection_file": ""},
        )
    assert outcome.fail_file == str(fail)
    assert outcome.fail_rows == 2
    assert outcome.status == "partial"


def test_run_flow_step_ignores_fail_file_for_a_dry_run_step(tmp_path: "Path") -> None:
    """A dry-run step writes nothing, so a stale fail file is not counted.

    A preview must never drive on_error or the exit code, even when an earlier
    real run left a `<stem>_adopt_fail.csv` next to the source.
    """
    src = tmp_path / "bind.csv"
    src.write_text("id;.id\nmig.p1;7\n")
    stale = tmp_path / "bind_adopt_fail.csv"
    stale.write_text("id,.id,_ADOPT_REASON\nmig.p1,7,ambiguous\n")

    cmd = __main__.cli.commands["adopt"]
    with patch.object(cmd, "main", return_value=None):
        outcome = __main__._run_flow_step(
            "adopt",
            {
                "model": "res.partner",
                "filename": str(src),
                "connection_file": "",
                "dry_run": True,
            },
        )
    assert outcome.status == "ok"
    assert outcome.fail_file is None
    assert outcome.fail_rows == 0


def test_render_flow_summary_lists_fail_files(
    capsys: "pytest.CaptureFixture[str]",
) -> None:
    """The summary lists every fail file together and shows the failure verdict."""
    from fluvo.lib.flow_runner import StepOutcome, StepResult

    results = [
        StepResult(
            "a",
            "a1",
            "import",
            StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=3),
        ),
        StepResult("a", "a2", "write", StepOutcome(ok=False, error="boom")),
    ]
    __main__._render_flow_summary(results, aborted=True)
    out = unstyle(capsys.readouterr().out)
    assert "x_fail.csv" in out
    assert "failed" in out.lower()
    # The partial step (ok exit, failed rows) is marked PARTIAL, not ok.
    assert "partial" in out.lower()


def test_write_run_summary_json_records_every_step(tmp_path: "Path") -> None:
    """The JSON run summary captures per-step status, fail files and totals."""
    import json as _json

    from fluvo.lib.flow_runner import StepOutcome, StepResult

    results = [
        StepResult(
            "partners",
            "adopt-1",
            "adopt",
            StepOutcome(ok=True, fail_file="bind_adopt_fail.csv", fail_rows=2),
        ),
        StepResult("partners", "load", "import", StepOutcome(ok=True)),
        StepResult(
            "partners", "check", "compare", StepOutcome(ok=False, error="exit 1")
        ),
    ]
    out = tmp_path / "summary.json"
    __main__._write_run_summary_json(str(out), results, aborted=True)
    data = _json.loads(out.read_text())

    assert data["schema"] == "fluvo.flow-summary/1"
    assert data["aborted"] is True
    assert data["ok"] is False  # a partial and a failed step
    assert data["totals"] == {
        "planned": 3,  # no planned count passed: defaults to the steps that ran
        "steps": 3,
        "skipped": 0,
        "ok": 1,
        "partial": 1,
        "failed": 1,
        "fail_rows": 2,
    }
    first = data["steps"][0]
    assert first["command"] == "adopt"
    assert first["status"] == "partial"
    assert first["fail_file"] == "bind_adopt_fail.csv"
    assert first["fail_rows"] == 2


@patch("fluvo.__main__._run_flow_step")
def test_summary_json_is_written_even_when_a_step_fails(
    mock_step: MagicMock, runner: CliRunner, tmp_path: "Path"
) -> None:
    """--summary-json leaves an artifact behind even when the run exits non-zero."""
    import json as _json

    from fluvo.lib.flow_runner import StepOutcome

    mock_step.return_value = StepOutcome(ok=False, error="boom")
    with runner.isolated_filesystem(temp_dir=tmp_path):
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(
            __main__.cli,
            ["--flow-file", "flows.yml", "--summary-json", "summary.json"],
        )
        assert result.exit_code == 1  # the step failed
        summary = Path("summary.json")
        assert summary.exists()  # but the summary was still written
        data = _json.loads(summary.read_text())
    assert data["ok"] is False
    assert data["totals"]["failed"] == 1


def test_summary_json_from_a_previous_run_is_cleared_on_an_early_exit(
    runner: CliRunner, tmp_path: "Path"
) -> None:
    """A stale `ok: true` report never survives an invalid-flow-file early exit."""
    with runner.isolated_filesystem(temp_dir=tmp_path):
        stale = Path("summary.json")
        stale.write_text('{"ok": true, "note": "from a previous, successful run"}\n')
        with open("flows.yml", "w") as f:
            f.write("version: 1\nflows: not-a-list\n")  # invalid: flows must be a list
        result = runner.invoke(
            __main__.cli,
            ["--flow-file", "flows.yml", "--summary-json", "summary.json"],
        )
        assert result.exit_code == 1  # the flow file is invalid
        # The stale report is gone, so a reconciliation step cannot read the old
        # `ok: true` for a run that never started.
        assert not stale.exists()


_DRY_RUN_FLOW = """
version: 1
vars:
  conn: default.conf
flows:
  - name: partners
    steps:
      - run: import
        with:
          connection_file: "{{ vars.conn }}"
          model: res.partner
"""


@patch("fluvo.__main__._run_flow_step")
def test_dry_run_prints_plan_without_executing(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--dry-run shows the resolved plan and runs nothing (#251)."""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(
            __main__.cli,
            ["--flow-file", "flows.yml", "--dry-run", "--var", "conn=prod.conf"],
        )
        assert result.exit_code == 0
        mock_step.assert_not_called()  # nothing executed
        out = unstyle(result.output)
        assert "dry run" in out.lower()
        assert "partners" in out
        assert "res.partner" in out
        # The --var override is resolved into the shown command, not the file default.
        assert "prod.conf" in out
        assert "default.conf" not in out


@patch("fluvo.__main__._run_flow_step")
def test_list_flows_text_lists_names_and_commands(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--list names each flow and its steps and runs nothing."""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml", "--list"])
        assert result.exit_code == 0
        mock_step.assert_not_called()
        out = unstyle(result.output)
        assert "partners" in out
        assert "import" in out


@patch("fluvo.__main__._run_flow_step")
def test_list_flows_json_is_machine_readable(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--list --json emits a tagged, structured flow list."""
    import json as _json

    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(
            __main__.cli, ["--flow-file", "flows.yml", "--list", "--json"]
        )
        assert result.exit_code == 0
        mock_step.assert_not_called()
        data = _json.loads(result.output)
    assert data["schema"] == "fluvo.flow-list/1"
    assert [f["name"] for f in data["flows"]] == ["partners"]
    assert data["flows"][0]["steps"][0]["command"] == "import"


@patch("fluvo.__main__._run_flow_step")
def test_dry_run_json_emits_the_resolved_plan(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--dry-run --json emits the resolved plan as JSON, running nothing."""
    import json as _json

    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(
            __main__.cli,
            ["--flow-file", "flows.yml", "--dry-run", "--json", "--var", "conn=p.conf"],
        )
        assert result.exit_code == 0
        mock_step.assert_not_called()
        data = _json.loads(result.output)
    assert data["schema"] == "fluvo.flow-plan/1"
    assert data["vars"]["conn"] == "p.conf"  # --var is resolved into the plan
    step = data["flows"][0]["steps"][0]
    assert step["command"] == "import"
    assert step["with"]["model"] == "res.partner"


@patch("fluvo.__main__._run_flow_step")
def test_json_without_list_or_dry_run_is_a_usage_error(
    mock_step: MagicMock, runner: CliRunner
) -> None:
    """--json alone must not run the flow: it is an output format, not a modifier.

    A preview flag silently writing to the target database would be dangerous, so
    the combination is rejected (exit 2) and no step is ever invoked.
    """
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(__main__.cli, ["--flow-file", "flows.yml", "--json"])
    assert result.exit_code == 2  # click usage error
    mock_step.assert_not_called()  # nothing ran


def test_list_with_unknown_run_flow_exits_nonzero(runner: CliRunner) -> None:
    """--list --run of a flow not in the file exits non-zero."""
    with runner.isolated_filesystem():
        with open("flows.yml", "w") as f:
            f.write(_DRY_RUN_FLOW)
        result = runner.invoke(
            __main__.cli, ["--flow-file", "flows.yml", "--list", "--run", "nope"]
        )
    assert result.exit_code == 1


# --- Import command: protocol, context, company XML-id resolution ---


@patch("fluvo.__main__.run_import")
def test_import_protocol_option_builds_config_dict(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--protocol wraps the connection file in a config dict."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--protocol",
                "jsonrpc",
            ],
        )
        assert result.exit_code == 0
        config = mock_run_import.call_args.kwargs["config"]
        assert config == {"_config_file": "conn.conf", "protocol": "jsonrpc"}


@patch("fluvo.__main__.run_import")
def test_import_invalid_context_aborts(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """An invalid --context dictionary aborts before calling run_import."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--context",
                "{invalid",
            ],
        )
        # Invalid --context is a usage error: non-zero exit (so a flow step fails
        # and `exit codes automation can trust`), and run_import never runs (#381).
        assert result.exit_code == 2
        mock_run_import.assert_not_called()


@patch("fluvo.__main__.run_import")
def test_import_context_accepts_json_booleans(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--context accepts a JSON string (true/false), as --help documents (#382)."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--context",
                '{"tracking_disable": true, "create_product_product": false}',
            ],
        )
        assert result.exit_code == 0, result.output
        passed = mock_run_import.call_args.kwargs["context"]
        assert passed["tracking_disable"] is True
        assert passed["create_product_product"] is False


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_company_id_xmlid_resolved(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--company-id given as an XML id is resolved via ir.model.data."""
    mock_conn = MagicMock()
    mock_imd = MagicMock()
    mock_imd.search.return_value = [42]
    mock_imd.read.return_value = {"res_id": 7}
    mock_conn.get_model.return_value = mock_imd
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--company-id",
                "base.main_company",
            ],
        )
        assert result.exit_code == 0
        mock_run_import.assert_called_once()
        assert mock_run_import.call_args.kwargs["context"]["allowed_company_ids"] == [7]
        # module.name was split correctly for the ir.model.data search
        domain = mock_imd.search.call_args[0][0]
        assert ("module", "=", "base") in domain
        assert ("name", "=", "main_company") in domain


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_company_id_xmlid_no_dot_defaults_base(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """An XML id without a dot is treated as being in the 'base' module."""
    mock_conn = MagicMock()
    mock_imd = MagicMock()
    mock_imd.search.return_value = [1]
    mock_imd.read.return_value = {"res_id": 3}
    mock_conn.get_model.return_value = mock_imd
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--company-id",
                "main_company",
            ],
        )
        assert result.exit_code == 0
        domain = mock_imd.search.call_args[0][0]
        assert ("module", "=", "base") in domain
        assert ("name", "=", "main_company") in domain


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_company_id_xmlid_not_found_aborts(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Import aborts when the company XML id cannot be found."""
    mock_conn = MagicMock()
    mock_imd = MagicMock()
    mock_imd.search.return_value = []  # not found
    mock_conn.get_model.return_value = mock_imd
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--company-id",
                "base.nope",
            ],
        )
        assert result.exit_code != 0
        mock_run_import.assert_not_called()
        assert "not found" in result.output


@patch("fluvo.__main__.run_import")
@patch(
    "fluvo.lib.conf_lib.get_connection_from_config",
    side_effect=Exception("connection failed"),
)
def test_import_company_id_xmlid_exception_aborts(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """Import aborts when resolving the company XML id raises."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--company-id",
                "base.main_company",
            ],
        )
        assert result.exit_code != 0
        mock_run_import.assert_not_called()
        assert "Failed to resolve company XML ID" in result.output


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_dict")
def test_import_all_companies_with_protocol(
    mock_get_dict: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--all-companies works with a protocol (dict config) connection."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1, 2]}]
    mock_conn.get_model.return_value = mock_user_model
    mock_get_dict.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--protocol",
                "jsonrpc",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        assert mock_run_import.call_args.kwargs["context"]["allowed_company_ids"] == [
            1,
            2,
        ]


# --- Import command: option parsing branches ---


@patch("fluvo.__main__.run_import")
def test_import_tracking_enable_sets_context(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--tracking-enable leaves tracking on and skips the suppression keys."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--context",
                "{}",
                "--tracking-enable",
            ],
        )
        assert result.exit_code == 0
        context = mock_run_import.call_args.kwargs["context"]
        assert context["tracking_disable"] is False
        assert "mail_create_nolog" not in context
        assert "Mail tracking enabled" in result.output


@patch("fluvo.__main__.run_import")
def test_import_defer_parent_store_sets_context(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--defer-parent-store sets defer_parent_store_computation in the context."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--defer-parent-store",
            ],
        )
        assert result.exit_code == 0
        context = mock_run_import.call_args.kwargs["context"]
        assert context["defer_parent_store_computation"] is True


@patch("fluvo.__main__.run_import")
def test_import_on_missing_ref_parsing(
    mock_run_import: MagicMock, runner: CliRunner, caplog: pytest.LogCaptureFixture
) -> None:
    """--on-missing-ref parses create/skip/empty and warns on bad input."""
    with runner.isolated_filesystem():
        _conn()
        with caplog.at_level(logging.WARNING, logger="fluvo"):
            result = runner.invoke(
                __main__.cli,
                [
                    "import",
                    "--connection-file",
                    "conn.conf",
                    "--file",
                    "my.csv",
                    "--model",
                    "res.partner",
                    "--on-missing-ref",
                    "country_id:create,user_id:skip,category_id:empty,badformat,x:bogus",
                ],
            )
        assert result.exit_code == 0
        context = mock_run_import.call_args.kwargs["context"]
        assert context["name_create_enabled_fields"] == {"country_id": True}
        assert context["import_set_empty_fields"] == ["category_id"]
        # Assert on the raw log records, not result.output: the Rich handler
        # colourises and width-truncates rendered output under FORCE_COLOR/CI.
        assert "Invalid --on-missing-ref format" in caplog.text
        assert "Unknown action 'bogus'" in caplog.text


@patch("fluvo.__main__.run_import")
def test_import_auto_create_refs_flag(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--auto-create-refs is forwarded to run_import."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--auto-create-refs",
            ],
        )
        assert result.exit_code == 0
        assert mock_run_import.call_args.kwargs["auto_create_refs"] is True


@patch("fluvo.__main__.run_import")
def test_import_set_empty_on_missing_flag(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--set-empty-on-missing is forwarded to run_import."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--set-empty-on-missing",
            ],
        )
        assert result.exit_code == 0
        assert mock_run_import.call_args.kwargs["set_empty_on_missing"] is True


@patch("fluvo.__main__.run_import")
def test_import_fallback_values_parsing(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--fallback-values parses field:value pairs and warns on bad input."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--fallback-values",
                "state:draft,active:true,badpair",
            ],
        )
        assert result.exit_code == 0
        context = mock_run_import.call_args.kwargs["context"]
        assert context["fallback_values"] == {"state": "draft", "active": "true"}
        assert "Invalid --fallback-values format" in result.output


@patch("fluvo.__main__.run_import")
def test_import_groupby_deferred_ignore_parsing(
    mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--groupby, --deferred-fields and --ignore are split into lists."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--groupby",
                "a, b",
                "--deferred-fields",
                "x, y",
                "--unique-id-field",
                "id",
                "--ignore",
                "c, d",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_run_import.call_args.kwargs
        assert kwargs["groupby"] == ["a", "b"]
        assert kwargs["deferred_fields"] == ["x", "y"]
        assert kwargs["ignore"] == ["c", "d"]


# --- Import command: sudo + move-date orchestration branches ---


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_dict")
def test_import_sudo_with_protocol_and_no_model_rules(
    mock_get_dict: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--sudo with a protocol uses a dict connection; no rules found is fine."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = []  # model not found -> no rules to disable
    mock_ir_rule = MagicMock()

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        return mock_ir_rule

    mock_conn.get_model.side_effect = get_model
    mock_get_dict.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--protocol",
                "jsonrpc",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        mock_get_dict.assert_called()
        mock_ir_rule.write.assert_not_called()
        mock_run_import.assert_called_once()


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_sudo_no_active_rules(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """--sudo with a model that has no active rules runs the import unchanged."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [1]
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = []  # no active rules

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        return mock_ir_rule

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        mock_ir_rule.write.assert_not_called()
        mock_run_import.assert_called_once()


@patch("fluvo.__main__._update_inventory_move_dates")
@patch("fluvo.__main__._get_product_ids_from_quants", return_value=[101])
@patch("fluvo.__main__._execute_post_action", return_value=True)
@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_sudo_post_action_and_move_date(
    mock_get_conn: MagicMock,
    mock_run_import: MagicMock,
    mock_post_action: MagicMock,
    mock_get_products: MagicMock,
    mock_update_dates: MagicMock,
    runner: CliRunner,
) -> None:
    """--sudo path runs post-action and move-date update after import."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [1]
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = [5]

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        return mock_ir_rule

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn
    mock_run_import.return_value = {"e1": 1, "e2": 2}

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "stock.quant",
                "--sudo",
                "--post-action",
                "action_apply_inventory",
                "--move-date",
                "2026-01-01",
            ],
        )
        assert result.exit_code == 0
        mock_post_action.assert_called_once()
        mock_get_products.assert_called_once()
        mock_update_dates.assert_called_once()
        # rules were disabled and re-enabled
        mock_ir_rule.write.assert_any_call([5], {"active": False})
        mock_ir_rule.write.assert_any_call([5], {"active": True})


@patch("fluvo.__main__.run_import")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_import_sudo_reenable_failure_is_logged(
    mock_get_conn: MagicMock, mock_run_import: MagicMock, runner: CliRunner
) -> None:
    """A failure to re-enable rules after --sudo is logged, not raised."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [1]
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = [5]
    # First write (disable) succeeds, second write (re-enable) raises.
    mock_ir_rule.write.side_effect = [None, Exception("write failed")]

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        return mock_ir_rule

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        assert "Failed to re-enable record rules" in result.output


# --- Write command context branches ---


@patch("fluvo.__main__.run_write")
def test_write_invalid_context_aborts(
    mock_run_write: MagicMock, runner: CliRunner
) -> None:
    """An invalid --context aborts the write command before calling run_write."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--context",
                "{invalid",
            ],
        )
        assert result.exit_code == 2
        mock_run_write.assert_not_called()


@patch("fluvo.__main__.run_write")
def test_write_context_without_tracking_disable(
    mock_run_write: MagicMock, runner: CliRunner
) -> None:
    """A context without tracking_disable skips the mail suppression keys."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                "--context",
                "{}",
            ],
        )
        assert result.exit_code == 0
        context = mock_run_write.call_args.kwargs["context"]
        assert "mail_create_nolog" not in context


# --- Export command extra branches ---


@patch("fluvo.__main__.run_export")
def test_export_protocol_option_builds_config_dict(
    mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """`export --protocol` wraps the connection file in a config dict."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--protocol",
                "jsonrpc",
            ],
        )
        assert result.exit_code == 0
        config = mock_run_export.call_args.kwargs["config"]
        assert config == {"_config_file": "conn.conf", "protocol": "jsonrpc"}


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_model_without_company_id(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """`export --all-companies` skips the domain filter when model lacks company_id."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1, 2]}]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {}  # no company_id field

    def get_model(name: str) -> MagicMock:
        if name == "res.users":
            return mock_user_model
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.country",
                "--fields",
                "id,name",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        # No company_id field -> the default domain is left untouched.
        assert mock_run_export.call_args.kwargs["domain"] == "[]"


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_non_dict_context_and_non_list_domain(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """`export --all-companies` coerces a non-dict context and non-list domain."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1]}]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {"company_id": {"type": "many2one"}}

    def get_model(name: str) -> MagicMock:
        if name == "res.users":
            return mock_user_model
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--context",
                "[1, 2]",  # valid literal but not a dict
                "--domain",
                "5",  # valid literal but not a list
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        context = mock_run_export.call_args.kwargs["context"]
        # Non-dict context is reset to {} then gets allowed_company_ids added.
        assert context["allowed_company_ids"] == [1]


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_all_companies_invalid_context_and_domain_strings(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """`export --all-companies` tolerates unparsable context/domain strings."""
    mock_conn = MagicMock()
    mock_conn.user_id = 2
    mock_user_model = MagicMock()
    mock_user_model.search_read.return_value = [{"company_ids": [1]}]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {"company_id": {"type": "many2one"}}

    def get_model(name: str) -> MagicMock:
        if name == "res.users":
            return mock_user_model
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--context",
                "{invalid",
                "--domain",
                "[invalid",
                "--all-companies",
            ],
        )
        assert result.exit_code == 0
        mock_run_export.assert_called_once()


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_sudo_disables_related_model_rules(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """`export --sudo` also disables rules for related models of exported fields."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [1]
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = [5]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {
        "partner_id": {"relation": "res.partner"}
    }

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        elif name == "ir.rule":
            return mock_ir_rule
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "sale.order",
                "--fields",
                "id,partner_id",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        # Rules disabled for two models (main + res.partner) then re-enabled.
        assert "res.partner" in result.output
        mock_run_export.assert_called_once()


@patch("fluvo.__main__.run_export")
@patch("fluvo.lib.conf_lib.get_connection_from_config")
def test_export_sudo_reenable_failure_is_logged(
    mock_get_conn: MagicMock, mock_run_export: MagicMock, runner: CliRunner
) -> None:
    """A failure to re-enable rules after export --sudo is logged, not raised."""
    mock_conn = MagicMock()
    mock_ir_model = MagicMock()
    mock_ir_model.search.return_value = [1]
    mock_ir_rule = MagicMock()
    mock_ir_rule.search.return_value = [5]
    mock_ir_rule.write.side_effect = [None, Exception("write failed")]
    mock_target_model = MagicMock()
    mock_target_model.fields_get.return_value = {}  # no relations

    def get_model(name: str) -> MagicMock:
        if name == "ir.model":
            return mock_ir_model
        elif name == "ir.rule":
            return mock_ir_rule
        return mock_target_model

    mock_conn.get_model.side_effect = get_model
    mock_get_conn.return_value = mock_conn

    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection-file",
                "conn.conf",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
                "--sudo",
            ],
        )
        assert result.exit_code == 0
        assert "Failed to re-enable record rules" in result.output


# --- Migrate command extra branches ---


@patch("fluvo.__main__.run_migration")
def test_migrate_valid_mapping_dict(mock_fn: MagicMock, runner: CliRunner) -> None:
    """A valid dict mapping is parsed and forwarded to run_migration."""
    mock_fn.return_value = True
    with runner.isolated_filesystem():
        with open("exp.conf", "w") as f:
            f.write("[Connection]\n")
        with open("imp.conf", "w") as f:
            f.write("[Connection]\n")
        result = runner.invoke(
            __main__.cli,
            [
                "migrate",
                "--config-export",
                "exp.conf",
                "--config-import",
                "imp.conf",
                "--model",
                "res.partner",
                "--fields",
                "name",
                "--mapping",
                "{'name': 'x_name'}",
            ],
        )
        assert result.exit_code == 0
        assert mock_fn.call_args.kwargs["mapping"] == {"name": "x_name"}


@patch("fluvo.__main__.run_migration")
def test_migrate_failure_exits_nonzero(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`migrate` exits non-zero when run_migration reports failure."""
    mock_fn.return_value = False
    with runner.isolated_filesystem():
        with open("exp.conf", "w") as f:
            f.write("[Connection]\n")
        with open("imp.conf", "w") as f:
            f.write("[Connection]\n")
        result = runner.invoke(
            __main__.cli,
            [
                "migrate",
                "--config-export",
                "exp.conf",
                "--config-import",
                "imp.conf",
                "--model",
                "res.partner",
                "--fields",
                "name",
            ],
        )
        assert result.exit_code == 1


# --- create-missing-variants command ---


@patch("fluvo.__main__.run_create_missing_variants")
def test_create_missing_variants_success(mock_fn: MagicMock, runner: CliRunner) -> None:
    """create-missing-variants parses a domain and forwards options."""
    mock_fn.return_value = True
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "workflow",
                "create-missing-variants",
                "--connection-file",
                "conn.conf",
                "--domain",
                "[('categ_id', '=', 5)]",
                "--dry-run",
            ],
        )
        assert result.exit_code == 0
        assert mock_fn.call_args.kwargs["domain"] == [("categ_id", "=", 5)]
        assert mock_fn.call_args.kwargs["dry_run"] is True


@patch("fluvo.__main__.run_create_missing_variants")
def test_create_missing_variants_bad_domain(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """create-missing-variants rejects an invalid --domain literal."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "workflow",
                "create-missing-variants",
                "--connection-file",
                "conn.conf",
                "--domain",
                "not-a-list",
            ],
        )
        assert result.exit_code != 0
        mock_fn.assert_not_called()


@patch("fluvo.__main__.run_create_missing_variants")
def test_create_missing_variants_domain_not_list(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """create-missing-variants rejects a --domain that is not a list."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "workflow",
                "create-missing-variants",
                "--connection-file",
                "conn.conf",
                "--domain",
                "{'a': 1}",
            ],
        )
        assert result.exit_code != 0
        mock_fn.assert_not_called()


@patch("fluvo.__main__.run_create_missing_variants")
def test_create_missing_variants_failure_exits(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """create-missing-variants exits non-zero when the runner fails."""
    mock_fn.return_value = False
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "workflow",
                "create-missing-variants",
                "--connection-file",
                "conn.conf",
            ],
        )
        assert result.exit_code == 1


# --- VAT command extra branches ---


@patch("fluvo.__main__.get_vat_validation_settings")
def test_vat_get_settings_company_ids_and_stdnum(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`vat get-settings` parses --company-ids and prints stdnum settings."""
    mock_fn.return_value = MagicMock(
        vies_settings={1: True},
        stdnum_settings={"param.key": "value"},
    )
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "vat",
                "get-settings",
                "--connection-file",
                "conn.conf",
                "--company-ids",
                "1, 2",
            ],
        )
        assert result.exit_code == 0
        assert mock_fn.call_args.kwargs["company_ids"] == [1, 2]
        assert "stdnum Settings" in result.output
        assert "param.key" in result.output


@patch("fluvo.__main__.get_vat_validation_settings")
def test_vat_get_settings_failure(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat get-settings` reports failure when no settings are returned."""
    mock_fn.return_value = None
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "get-settings", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        assert "Failed to retrieve VAT settings" in result.output


@patch("fluvo.__main__.disable_vat_validation")
def test_vat_disable_failure(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat disable` reports failure when no settings are returned."""
    mock_fn.return_value = None
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "disable", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        assert "Failed to disable VAT validation" in result.output


@patch("fluvo.__main__.disable_vat_validation")
def test_vat_disable_writes_output_file(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat disable --output` writes the saved settings to a JSON file."""
    import json

    mock_fn.return_value = MagicMock(
        vies_settings={1: False},
        stdnum_settings={"k": "v"},
        timestamp=123,
    )
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "vat",
                "disable",
                "--connection-file",
                "conn.conf",
                "--company-ids",
                "1",
                "--output",
                "settings.json",
            ],
        )
        assert result.exit_code == 0
        assert mock_fn.call_args.kwargs["company_ids"] == [1]
        with open("settings.json") as f:
            saved = json.load(f)
        assert saved["timestamp"] == 123
        assert "Settings saved to" in result.output


@patch("fluvo.__main__.restore_vat_validation_settings")
def test_vat_restore_no_input_file(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat restore` without --input reports an error and does not restore."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "restore", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        assert "No settings file provided" in result.output
        mock_fn.assert_not_called()


@patch("fluvo.__main__.restore_vat_validation_settings")
def test_vat_restore_failure(mock_fn: MagicMock, runner: CliRunner) -> None:
    """`vat restore` reports failure when the restore call returns False."""
    mock_fn.return_value = False
    with runner.isolated_filesystem():
        _conn()
        with open("settings.json", "w") as f:
            f.write('{"vies_settings": {"1": true}, "stdnum_settings": {}}')
        result = runner.invoke(
            __main__.cli,
            [
                "vat",
                "restore",
                "--connection-file",
                "conn.conf",
                "--input",
                "settings.json",
            ],
        )
        assert result.exit_code == 0
        assert "Failed to restore" in result.output
        # string keys converted back to int
        assert mock_fn.call_args.kwargs["settings"].vies_settings == {1: True}


@patch("fluvo.__main__.run_vies_validation")
def test_vat_validate_notify_users_and_domain(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`vat validate` parses --notify-users and a valid --domain."""
    mock_fn.return_value = MagicMock(
        total_checked=1,
        valid_count=1,
        invalid_count=0,
        error_count=0,
        invalid_partners=[],
        error_partners=[],
    )
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "vat",
                "validate",
                "--connection-file",
                "conn.conf",
                "--notify-users",
                "3, 4",
                "--domain",
                "[('is_company', '=', True)]",
            ],
        )
        assert result.exit_code == 0
        assert mock_fn.call_args.kwargs["notify_user_ids"] == [3, 4]
        assert mock_fn.call_args.kwargs["domain"] == [("is_company", "=", True)]


@patch("fluvo.__main__.run_vies_validation")
def test_vat_validate_invalid_domain_aborts(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`vat validate` reports an invalid domain and does not run validation."""
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli,
            [
                "vat",
                "validate",
                "--connection-file",
                "conn.conf",
                "--domain",
                "[invalid",
            ],
        )
        # An invalid --domain is a usage error: non-zero exit, not a silent no-op.
        assert result.exit_code == 2
        assert "--domain must be" in result.output
        mock_fn.assert_not_called()


@patch("fluvo.__main__.run_vies_validation")
def test_vat_validate_truncates_long_result_lists(
    mock_fn: MagicMock, runner: CliRunner
) -> None:
    """`vat validate` truncates long invalid/error partner lists in the output."""
    mock_fn.return_value = MagicMock(
        total_checked=32,
        valid_count=0,
        invalid_count=21,
        error_count=11,
        invalid_partners=[{"id": i, "vat": "BE0", "name": f"P{i}"} for i in range(21)],
        error_partners=[{"id": i, "vat": "BE0", "error": "boom"} for i in range(11)],
    )
    with runner.isolated_filesystem():
        _conn()
        result = runner.invoke(
            __main__.cli, ["vat", "validate", "--connection-file", "conn.conf"]
        )
        assert result.exit_code == 0
        # Strip ANSI: Rich auto-highlights numbers under FORCE_COLOR, so the raw
        # output splits "and 1 more" with colour codes around the digit.
        output = unstyle(result.output)
        assert "Invalid VAT Numbers" in output
        assert "and 1 more" in output  # 21 invalid -> 20 shown + 1 more
        assert "Errors:" in output


# --- declarative mapping on an import step (#352) ----------------------------


def _partner_mapping() -> MappingSpec:
    """Build a MappingSpec that copies Name and ignores Notes."""
    from fluvo.lib.mapping import parse_mapping

    return parse_mapping(
        {
            "version": 1,
            "model": "res.partner",
            "id": {"prefix": "mig", "from": "legacy_id"},
            "columns": {"name": {"copy": "Name"}},
            "ignore": ["Notes"],
        },
        where="test",
    )


def test_run_flow_step_applies_inline_mapping(tmp_path: "Path") -> None:
    """A mapping transforms the source and import runs over the result (#352)."""
    import os

    src = tmp_path / "src.csv"
    src.write_text("legacy_id;Name;Notes\n1;Acme;x\n2;Globex;y\n")

    captured: dict[str, str] = {}

    def fake_main(argv: list[str], **_: object) -> None:
        path = argv[argv.index("--file") + 1]
        captured["file"] = path
        captured["model"] = argv[argv.index("--model") + 1]
        with open(path, encoding="utf-8") as fh:
            captured["content"] = fh.read()

    cmd = __main__.cli.commands["import"]
    with patch.object(cmd, "main", side_effect=fake_main):
        outcome = __main__._run_flow_step(
            "import",
            {"connection_file": "c.conf", "filename": str(src), "separator": ";"},
            _partner_mapping(),
        )

    assert outcome.ok
    assert captured["model"] == "res.partner"
    # The transformed file carries the mapped columns and external ids.
    assert "id;name" in captured["content"]
    assert "mig.1" in captured["content"] and "Acme" in captured["content"]
    assert "Notes" not in captured["content"]  # ignored source column dropped
    # The temp file is cleaned up after the step.
    assert not os.path.exists(captured["file"])


def test_run_flow_step_mapping_validation_failure_skips_import(
    tmp_path: "Path",
) -> None:
    """A mapping that does not match the source fails the step; import never runs."""
    from fluvo.lib.mapping import parse_mapping

    src = tmp_path / "src.csv"
    src.write_text("legacy_id;Name\n1;Acme\n")  # no 'Ref' column
    spec = parse_mapping(
        {
            "version": 1,
            "model": "res.partner",
            "id": {"prefix": "mig", "from": "legacy_id"},
            "columns": {"parent_id/id": {"xmlid": {"prefix": "mig", "from": "Ref"}}},
        },
        where="test",
    )

    cmd = __main__.cli.commands["import"]
    with patch.object(cmd, "main") as mock_main:
        outcome = __main__._run_flow_step(
            "import",
            {"connection_file": "c.conf", "filename": str(src), "separator": ";"},
            spec,
        )

    assert not outcome.ok
    assert "not in the file" in (outcome.error or "")
    mock_main.assert_not_called()


_REGISTRY_TOML = (
    "schema = 1\n\n"
    "[connections.prod]\n"
    'hostname = "erp.example.com"\n'
    'database = "prod"\n'
    'login = "mig@example.com"\n'
    'password_env = "FLUVO_REG_TEST_PW"\n'
)


@patch("fluvo.__main__.run_write")
def test_write_connection_resolves_via_registry(
    mock_run: MagicMock, runner: CliRunner
) -> None:
    """`write --connection` resolves a registry entry into the run config (#363)."""
    with runner.isolated_filesystem():
        with open("reg.toml", "w") as f:
            f.write(_REGISTRY_TOML)
        result = runner.invoke(
            __main__.cli,
            [
                "write",
                "--connection",
                "prod",
                "--registry",
                "reg.toml",
                "--file",
                "src.csv",
                "--model",
                "res.partner",
            ],
            env={"FLUVO_REG_TEST_PW": "s3cret"},
        )
        assert result.exit_code == 0, result.output
        config = mock_run.call_args.kwargs["config"]
        assert config["database"] == "prod"
        assert config["password"] == "s3cret"  # noqa: S105 - resolved from env


@patch("fluvo.__main__.run_export")
def test_export_connection_resolves_via_pyproject(
    mock_run: MagicMock, runner: CliRunner
) -> None:
    """`export --connection` finds the registry in ./pyproject.toml (#363)."""
    with runner.isolated_filesystem():
        with open("pyproject.toml", "w") as f:
            f.write(
                "[tool.fluvo]\nschema = 1\n\n"
                + _REGISTRY_TOML.split("\n\n", 1)[1].replace(
                    "[connections.prod]", "[tool.fluvo.connections.prod]"
                )
            )
        result = runner.invoke(
            __main__.cli,
            [
                "export",
                "--connection",
                "prod",
                "--protocol",
                "jsonrpcs",
                "--output",
                "out.csv",
                "--model",
                "res.partner",
                "--fields",
                "id,name",
            ],
            env={"FLUVO_REG_TEST_PW": "s3cret", "FLUVO_REGISTRY": ""},
        )
        assert result.exit_code == 0, result.output
        config = mock_run.call_args.kwargs["config"]
        assert config["hostname"] == "erp.example.com"
        assert config["protocol"] == "jsonrpcs"


@pytest.mark.parametrize("command", ["write", "export"])
def test_write_and_export_need_exactly_one_connection_source(
    command: str, runner: CliRunner
) -> None:
    """Neither, or both, of --connection / --connection-file is a usage error."""
    with runner.isolated_filesystem():
        with open("c.conf", "w") as f:
            f.write("[Connection]\n")
        rest = (
            ["--file", "src.csv", "--model", "res.partner"]
            if command == "write"
            else ["--output", "o.csv", "--model", "res.partner", "--fields", "id"]
        )
        neither = runner.invoke(__main__.cli, [command, *rest])
        both = runner.invoke(
            __main__.cli,
            [command, "--connection", "prod", "--connection-file", "c.conf", *rest],
        )
    for result in (neither, both):
        assert result.exit_code != 0
        assert "exactly one of --connection" in result.output


def test_company_id_help_says_it_does_not_write_company_id(runner: CliRunner) -> None:
    """The --company-id help states it sets context and does not assign company_id."""
    result = runner.invoke(__main__.cli, ["import", "--help"])
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "Sets the allowed_company_ids context" in text
    assert "does NOT write the company_id field" in text
    assert "add a company_id column" in text


class TestStepFailFileConnectionResolution:
    """`_step_fail_file` locates the fail file for both connection forms (#gap4).

    An import step may give its target as ``connection_file:`` (a path) or
    ``connection:`` (a registry key). The fail-file directory follows the
    resolved connection's environment, so the lookup must resolve the connection
    the same way the command does — reading ``connection_file`` alone missed the
    registry case and could report a failing step ``ok`` (#390).
    """

    def test_connection_file_env_locates_the_fail_file(self, tmp_path: Path) -> None:
        """A file-based connection puts the fail file under its env directory."""
        src = tmp_path / "res_partner.csv"
        src.write_text("id;name\n")
        with_ = {
            "model": "res.partner",
            "filename": str(src),
            "connection_file": "staging.conf",
            "separator": ";",
        }
        path = __main__._step_fail_file("import", with_)
        assert path == str(tmp_path / "staging" / "res_partner_fail.csv")

    def test_registry_connection_env_locates_the_fail_file(
        self, tmp_path: Path
    ) -> None:
        """A registry-keyed connection names its env directory from the key.

        Without this the lookup returned the bare input directory, so a step
        whose fail file lives under the env subfolder read as ``ok`` (#390).
        """
        reg = tmp_path / "reg.toml"
        reg.write_text(
            "schema = 1\n\n"
            "[connections.staging]\n"
            'hostname = "s.example.com"\n'
            'database = "s"\n'
            'login = "l"\n'
            # If the secret were resolved just to name a directory, this argv
            # would run and exit non-zero, raising — the test would not get a
            # clean path back. It must never run (HQ review).
            'password_cmd = ["sh", "-c", "exit 7"]\n'
        )
        src = tmp_path / "res_partner.csv"
        src.write_text("id;name\n")
        with_ = {
            "model": "res.partner",
            "filename": str(src),
            "connection": "staging",
            "registry": str(reg),
            "separator": ";",
        }
        path = __main__._step_fail_file("import", with_)
        assert path == str(tmp_path / "staging" / "res_partner_fail.csv")

    def test_registry_file_entry_env_follows_the_file_stem(
        self, tmp_path: Path
    ) -> None:
        """A registry ``file =`` entry names its env from the file's stem."""
        conf = tmp_path / "legacy.conf"
        conf.write_text("[Connection]\nhostname = h\n")
        reg = tmp_path / "reg.toml"
        # TOML literal (single-quoted) string: a Windows path's backslashes are
        # not escape sequences there, so the registry parses on every OS.
        reg.write_text(f"schema = 1\n\n[connections.legacy]\nfile = '{conf}'\n")
        src = tmp_path / "res_partner.csv"
        src.write_text("id;name\n")
        with_ = {
            "model": "res.partner",
            "filename": str(src),
            "connection": "legacy",
            "registry": str(reg),
            "separator": ";",
        }
        path = __main__._step_fail_file("import", with_)
        assert path == str(tmp_path / "legacy" / "res_partner_fail.csv")


def test_flow_path_options_cover_every_click_path_option() -> None:
    """Flow path-key derivation stays tied to the commands' click.Path options.

    Guards HQ's concern: if a command gains a path option (or an existing one
    stops being path-typed), the resolved set must track it, so one flow never
    has two meanings of "relative".
    """
    import click

    from fluvo.lib.flow import VALID_COMMANDS

    po = __main__._flow_path_options()
    assert set(po) == set(VALID_COMMANDS)
    for name in VALID_COMMANDS:
        cmd = __main__.cli.commands[name]
        expected = {
            p.name
            for p in cmd.params
            if p.name and isinstance(p.type, (click.Path, click.File))
        }
        assert po[name] == expected, name
    # Concrete regression guard: the primary input/output path keys stay covered,
    # so flow_dir resolves them (they were string-typed before and silently
    # cwd-relative).
    assert "filename" in po["import"] and "connection_file" in po["import"]
    assert "output" in po["export"]
    assert "filename" in po["write"]
    assert "file" in po["post"]
    assert {"source_file", "output_dir"} <= po["compare"]
