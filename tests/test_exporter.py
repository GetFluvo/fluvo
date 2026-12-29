"""Test the high-level export orchestrator."""

from unittest.mock import MagicMock, patch

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from fluvo.exporter import (
    _show_error_panel,
    _show_success_panel,
    run_export,
    run_export_for_migration,
)


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_success(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests the main `run_export` function in a success scenario."""
    # 1. Setup
    mock_export_data.return_value = (
        True,
        "session-123",
        2,
        pl.DataFrame({"id": [1, 2]}),
    )

    # 2. Action
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output="partners.csv",
        domain="[('is_company', '=', True)]",
        context="{'lang': 'en_US'}",
    )

    # 3. Assertions
    mock_export_data.assert_called_once()
    call_kwargs = mock_export_data.call_args.kwargs
    assert call_kwargs["config"] == "dummy.conf"
    assert call_kwargs["model"] == "res.partner"
    assert call_kwargs["header"] == ["id", "name"]
    assert call_kwargs["domain"] == [("is_company", "=", True)]
    assert call_kwargs["output"] == "partners.csv"
    assert call_kwargs["context"] == {"lang": "en_US"}
    mock_show_success.assert_called_once()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_since_injects_write_date_term(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """--since ANDs a (write_date >= ...) term onto an empty domain (PLAN 2.4)."""
    mock_export_data.return_value = (True, "s", 0, pl.DataFrame({"id": []}))
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id",
        output=None,
        since="2026-08-01",
    )
    domain = mock_export_data.call_args.kwargs["domain"]
    assert domain == [("write_date", ">=", "2026-08-01")]


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_since_composes_with_existing_domain(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """--since is appended to (AND-ed with) an existing --domain."""
    mock_export_data.return_value = (True, "s", 0, pl.DataFrame({"id": []}))
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id",
        output=None,
        domain="[('is_company', '=', True)]",
        since="2026-08-01 09:00:00",
        since_field="create_date",
    )
    domain = mock_export_data.call_args.kwargs["domain"]
    assert domain == [
        ("is_company", "=", True),
        ("create_date", ">=", "2026-08-01 09:00:00"),
    ]


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_without_since_leaves_domain_untouched(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """No --since means no injected term."""
    mock_export_data.return_value = (True, "s", 0, pl.DataFrame({"id": []}))
    run_export(config="dummy.conf", model="res.partner", fields="id", output=None)
    assert mock_export_data.call_args.kwargs["domain"] == []


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_error_panel")
def test_run_export_bad_domain(
    mock_show_error_panel: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests that `run_export` handles a bad domain string."""
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id",
        output="dummy.csv",
        domain="this-is-not-a-list",
    )
    mock_show_error_panel.assert_called_once()
    assert "Invalid Domain" in mock_show_error_panel.call_args.args[0]
    mock_export_data.assert_not_called()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_error_panel")
def test_run_export_bad_context_exits_nonzero(
    mock_show_error_panel: MagicMock, mock_export_data: MagicMock
) -> None:
    """A bad context panels AND exits non-zero, not a success exit code (#253)."""
    with pytest.raises(SystemExit) as exc:
        run_export(
            config="dummy.conf",
            model="res.partner",
            fields="id",
            output="dummy.csv",
            context="this-is-not-a-dict",
        )
    assert exc.value.code != 0
    mock_show_error_panel.assert_called_once()
    assert "Invalid Context" in mock_show_error_panel.call_args.args[0]
    mock_export_data.assert_not_called()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_accepts_a_json_context(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """A JSON context with true/false is parsed, not rejected (#253)."""
    mock_export_data.return_value = (True, "s", 0, pl.DataFrame({"id": []}))
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id",
        output=None,
        context='{"tracking_disable": true, "lang": "nl_NL"}',
    )
    ctx = mock_export_data.call_args.kwargs["context"]
    assert ctx == {"tracking_disable": True, "lang": "nl_NL"}


@patch("fluvo.exporter.export_threaded.export_data")
def test_run_export_for_migration(mock_export_data: MagicMock) -> None:
    """Tests the `run_export_for_migration` function."""
    # 1. Setup
    mock_export_data.return_value = (
        True,
        "session-123",
        1,
        pl.DataFrame({"id": [1], "name": ["Test Partner"]}),
    )
    fields_list = ["id", "name"]

    # 2. Action
    header, data = run_export_for_migration(
        config="conf/test.conf",
        model="res.partner",
        fields=fields_list,
    )

    # 3. Assertions
    mock_export_data.assert_called_once()
    call_kwargs = mock_export_data.call_args.kwargs
    assert call_kwargs["config"] == "conf/test.conf"
    assert call_kwargs["model"] == "res.partner"
    assert call_kwargs["header"] == fields_list
    assert call_kwargs["output"] is None  # Ensures in-memory operation

    assert header == ["id", "name"]
    assert data == [[1, "Test Partner"]]


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter.log.warning")
def test_run_export_for_migration_bad_domain(
    mock_log_warning: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests that `run_export_for_migration` handles a bad domain string."""
    mock_export_data.return_value = (True, "session-123", 0, pl.DataFrame())
    run_export_for_migration(
        config="dummy.conf",
        model="res.partner",
        fields=["id"],
        domain="bad-domain",
    )
    mock_log_warning.assert_called_once()
    assert "Invalid domain string" in mock_log_warning.call_args[0][0]
    assert mock_export_data.call_args.kwargs["domain"] == []


@patch("fluvo.exporter.export_threaded.export_data")
def test_run_export_for_migration_no_data(mock_export_data: MagicMock) -> None:
    """Tests `run_export_for_migration` when no data is returned."""
    mock_export_data.return_value = (
        True,
        "session-123",
        0,
        pl.DataFrame({"id": [], "name": []}),
    )
    header, data = run_export_for_migration(
        config="dummy.conf", model="res.partner", fields=["id", "name"]
    )
    assert header == ["id", "name"]
    assert data == []


@patch("fluvo.exporter.Console")
def test_show_error_panel(mock_console: MagicMock) -> None:
    """Test that the error panel is shown correctly."""
    mock_print = MagicMock()
    mock_console.return_value = MagicMock(print=mock_print)
    _show_error_panel("Test Title", "Test Message")
    mock_print.assert_called_once()


def test_export_pre_casting_handles_string_booleans() -> None:
    """Test Export casting.

    Tests that the export pre-casting logic correctly converts
    string columns to boolean.
    """
    # 1. Setup: Mimic problematic data and a schema with INSTANCES
    cleaned_df = pl.DataFrame(
        {
            "id": [1, 2, 3],
            "name": ["Company A", "Individual", "Company B"],
            "is_company": ["True", "False", "True"],
        }
    )
    # FIX: Use instances of DataTypes (e.g., pl.Boolean()), not the classes.
    polars_schema = {
        "id": pl.Int64(),
        "name": pl.String(),
        "is_company": pl.Boolean(),
    }

    # 2. Action: This logic is a stand-in for the logic inside your export script
    bool_cols_to_convert = [
        k
        for k, v in polars_schema.items()
        if isinstance(v, pl.Boolean)
        and k in cleaned_df.columns
        and cleaned_df[k].dtype == pl.String
    ]

    if bool_cols_to_convert:
        conversion_exprs = [
            pl.when(pl.col(c).str.to_lowercase().is_in(["true", "1", "t", "yes"]))
            .then(True)
            .otherwise(False)
            .alias(c)
            for c in bool_cols_to_convert
        ]
        cleaned_df = cleaned_df.with_columns(conversion_exprs)

    casted_df = cleaned_df.cast(polars_schema, strict=False)  # type: ignore[arg-type]

    # 3. Assertion: Verify the final DataFrame has the correct data and type.
    expected = pl.DataFrame(
        {
            "id": [1, 2, 3],
            "name": ["Company A", "Individual", "Company B"],
            "is_company": [True, False, True],
        },
        schema=polars_schema,
    )

    assert_frame_equal(casted_df, expected)


@patch("fluvo.exporter.Console")
def test_show_success_panel(mock_console: MagicMock) -> None:
    """Test that the success panel is shown correctly."""
    mock_print = MagicMock()
    mock_console.return_value = MagicMock(print=mock_print)
    _show_success_panel("Test Message")
    mock_print.assert_called_once()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_error_panel")
def test_run_export_failure(
    mock_show_error_panel: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests the main `run_export` function in a failure scenario.

    A failed export renders the error panel (with the resume hint) and exits
    non-zero, so automation doesn't mistake it for success (#253).
    """
    mock_export_data.return_value = (False, "session-failed", 0, None)
    with pytest.raises(SystemExit) as exc_info:
        run_export(
            config="dummy.conf",
            model="res.partner",
            fields="id,name",
            output="partners.csv",
        )
    assert exc_info.value.code != 0
    mock_show_error_panel.assert_called_once()
    assert "Export Failed" in mock_show_error_panel.call_args.args[0]
    assert "session-failed" in mock_show_error_panel.call_args.args[1]


@patch("fluvo.exporter.export_threaded.export_data")
def test_run_export_for_migration_bad_context(
    mock_export_data: MagicMock,
) -> None:
    """Tests `run_export_for_migration` with a bad context."""
    mock_export_data.return_value = (True, "session-123", 0, pl.DataFrame())
    run_export_for_migration(
        config="dummy.conf",
        model="res.partner",
        fields=["id"],
        context="bad-context",
    )
    assert mock_export_data.call_args.kwargs["context"] == {}


@patch("fluvo.exporter.export_threaded.export_data")
def test_run_export_for_migration_none_df(mock_export_data: MagicMock) -> None:
    """Tests `run_export_for_migration` when the dataframe is None."""
    mock_export_data.return_value = (False, "session-123", 0, None)
    header, data = run_export_for_migration(
        config="dummy.conf",
        model="res.partner",
        fields=["id"],
    )
    assert header == ["id"]
    assert data is None


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_success_with_dataframe(
    mock_show_success_panel: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests the main `run_export` function in a success scenario with a dataframe."""
    mock_export_data.return_value = (
        True,
        "session-123",
        2,
        pl.DataFrame({"id": [1, 2]}),
    )
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output="partners.csv",
    )
    mock_show_success_panel.assert_called_once()


@patch("fluvo.exporter.pl.read_csv")
@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_shows_verified_count(
    mock_show_success: MagicMock, mock_export_data: MagicMock, mock_read_csv: MagicMock
) -> None:
    """Tests that the success panel shows a verified count when counts match."""
    # --- Arrange ---
    # The export returns 2 records.
    mock_export_data.return_value = (True, "session-123", 2, None)
    # The CSV reader also finds 2 records.
    mock_read_csv.return_value = pl.DataFrame({"id": [1, 2]})

    # --- Act ---
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output="partners.csv",
    )

    # --- Assert ---
    mock_show_success.assert_called_once()
    success_message = mock_show_success.call_args.args[0]
    assert "Record count verified" in success_message


@patch("fluvo.exporter.pl.read_csv")
@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_error_panel")
def test_run_export_shows_warning_on_count_mismatch(
    mock_show_error: MagicMock, mock_export_data: MagicMock, mock_read_csv: MagicMock
) -> None:
    """Tests that a warning is shown if the final record count mismatches."""
    # --- Arrange ---
    # The export returns 2 records.
    mock_export_data.return_value = (True, "session-123", 2, None)
    # The CSV reader finds only 1 record.
    mock_read_csv.return_value = pl.DataFrame({"id": [1]})

    # --- Act ---
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output="partners.csv",
    )

    # --- Assert ---
    mock_show_error.assert_called_once()
    error_title = mock_show_error.call_args.args[0]
    error_message = mock_show_error.call_args.args[1]
    assert "Count Validation Warning" in error_title
    assert "Record count mismatch" in error_message
    assert "Expected: 2" in error_message
    assert "Found:    1" in error_message


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_with_empty_dataframe(
    mock_show_success_panel: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests the main `run_export` function with an empty dataframe."""
    mock_export_data.return_value = (True, "session-123", 0, pl.DataFrame())
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output="partners.csv",
    )
    mock_show_success_panel.assert_called_once()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_with_context_as_dict(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests that run_export accepts context as a dict (for --all-companies)."""
    mock_export_data.return_value = (
        True,
        "session-123",
        2,
        pl.DataFrame({"id": [1, 2]}),
    )

    # Pass context as a dict instead of a string
    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output="partners.csv",
        context={"allowed_company_ids": [1, 2, 3], "tracking_disable": True},
    )

    mock_export_data.assert_called_once()
    call_kwargs = mock_export_data.call_args.kwargs
    assert call_kwargs["context"] == {
        "allowed_company_ids": [1, 2, 3],
        "tracking_disable": True,
    }
    mock_show_success.assert_called_once()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_error_panel")
def test_run_export_context_valid_literal_but_not_dict(
    mock_show_error_panel: MagicMock, mock_export_data: MagicMock
) -> None:
    """A valid literal that is not a dict panels and exits non-zero (#253)."""
    with pytest.raises(SystemExit) as exc:
        run_export(
            config="dummy.conf",
            model="res.partner",
            fields="id",
            output="dummy.csv",
            context="['a', 'b', 'c']",  # Valid Python literal but not a dict
        )
    assert exc.value.code != 0
    mock_show_error_panel.assert_called_once()
    assert "Invalid Context" in mock_show_error_panel.call_args.args[0]
    mock_export_data.assert_not_called()


@patch("fluvo.exporter.export_threaded.export_data")
@patch("fluvo.exporter._show_success_panel")
def test_run_export_no_output_file(
    mock_show_success: MagicMock, mock_export_data: MagicMock
) -> None:
    """Tests run_export without output file shows success without validation."""
    mock_export_data.return_value = (
        True,
        "session-123",
        2,
        pl.DataFrame({"id": [1, 2]}),
    )

    run_export(
        config="dummy.conf",
        model="res.partner",
        fields="id,name",
        output=None,  # No output file - will skip validation
    )

    mock_export_data.assert_called_once()
    mock_show_success.assert_called_once()
    # The message should NOT contain "verified" since there's no file to verify
    success_message = mock_show_success.call_args.args[0]
    assert "verified" not in success_message.lower()
