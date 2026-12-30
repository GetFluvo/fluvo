"""Test the main importer orchestrator."""

import csv
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from fluvo.importer import (
    _count_csv_records,
    _count_fail_records,
    _count_lines,
    _get_env_from_config,
    _get_fail_filename,
    _infer_model_from_filename,
    expected_fail_file,
    run_import,
    run_import_for_migration,
)


class TestFilenameUtils:
    """Tests for filename and path utility functions."""

    def test_count_lines(self, tmp_path: Path) -> None:
        """Test that line counting works correctly."""
        file_path = tmp_path / "test.txt"
        file_path.write_text("line1\nline2\nline3")
        assert _count_lines(str(file_path)) == 3

    def test_infer_model_from_filename(self) -> None:
        """Test model name inference from various filename formats."""
        assert _infer_model_from_filename("res_partner.csv") == "res.partner"
        assert _infer_model_from_filename("sale_order_line.csv") == "sale.order.line"
        assert _infer_model_from_filename("x_custom_model.csv") == "x.custom.model"
        assert _infer_model_from_filename("res_partner_fail.csv") == "res.partner"
        assert _infer_model_from_filename("res_users_123.csv") == "res.users"

    def test_get_fail_filename_follows_the_convention(self) -> None:
        """A file named after the model keeps the historical name (#182)."""
        assert (
            _get_fail_filename("res_partner.csv", "res.partner")
            == "res_partner_fail.csv"
        )
        # Directory and absolute paths are stripped to the stem.
        assert (
            _get_fail_filename("/data/prod/res_partner.csv", "res.partner")
            == "res_partner_fail.csv"
        )

    def test_get_fail_filename_distinguishes_two_files_into_one_model(self) -> None:
        """Two files into one model get distinct fail files (no overwrite)."""
        a = _get_fail_filename("partners_a.csv", "res.partner")
        b = _get_fail_filename("partners_b.csv", "res.partner")
        assert a != b
        assert a == "partners_a_res_partner_fail.csv"
        assert b == "partners_b_res_partner_fail.csv"

    def test_get_fail_filename_distinguishes_one_file_into_two_models(self) -> None:
        """One file feeding two models must not share a single fail file."""
        partner = _get_fail_filename("people.csv", "res.partner")
        user = _get_fail_filename("people.csv", "res.users")
        assert partner != user
        assert partner == "people_res_partner_fail.csv"
        assert user == "people_res_users_fail.csv"

    def test_get_fail_filename_keeps_a_genuine_fail_input_distinct(self) -> None:
        """A normal import of a *_fail.csv input must not write back over it."""
        name = _get_fail_filename("partners_fail.csv", "res.partner")
        assert name != "partners_fail.csv"
        assert name == "partners_fail_res_partner_fail.csv"

    def test_get_fail_filename_falls_back_to_the_model(self) -> None:
        """With no usable stem, the model name still yields a fail file."""
        assert _get_fail_filename("", "res.partner") == "res_partner_fail.csv"

    def test_expected_fail_file_is_distinct_per_input(self, tmp_path: Path) -> None:
        """Two steps on one model report two fail-file paths, not one shared one."""
        a = tmp_path / "partners_a.csv"
        b = tmp_path / "partners_b.csv"
        a.touch()
        b.touch()
        path_a = expected_fail_file({}, "res.partner", str(a))
        path_b = expected_fail_file({}, "res.partner", str(b))
        assert path_a != path_b
        assert Path(path_a).name == "partners_a_res_partner_fail.csv"
        assert Path(path_b).name == "partners_b_res_partner_fail.csv"

    def test_expected_fail_file_of_a_retry_step_is_the_fail_file_itself(
        self, tmp_path: Path
    ) -> None:
        """A --fail step pointed at a real fail file rewrites it, not ``_fail_fail``."""
        fail_input = tmp_path / "people_fail.csv"
        fail_input.write_text("id,name,_ERROR_REASON\n1,Acme,boom\n")
        normal = expected_fail_file({}, "res.partner", str(fail_input))
        retry = expected_fail_file({}, "res.partner", str(fail_input), fail=True)
        assert Path(retry).name == "people_fail.csv"
        assert Path(retry) == fail_input.resolve()
        # A normal step on the same (genuinely named) input keeps them distinct.
        assert Path(normal).name == "people_fail_res_partner_fail.csv"

    def test_expected_fail_file_leaves_user_data_named_fail_untouched(
        self, tmp_path: Path
    ) -> None:
        """A user's data that only *looks* like a fail file is never rewritten.

        ``audit_fail.csv`` with no ``_ERROR_REASON`` column is genuine input; a
        --fail retry must not overwrite it, so its path is a distinct per-input
        fail file, not the file itself.
        """
        data = tmp_path / "audit_fail.csv"
        data.write_text("id,name\n1,Acme\n")
        retry = expected_fail_file({}, "x.audit", str(data), fail=True)
        assert Path(retry) != data.resolve()
        assert Path(retry).name == "audit_fail_x_audit_fail.csv"


class TestEnvFromConfig:
    """Tests for environment name extraction from config files."""

    def test_get_env_from_config_with_connection_suffix(self) -> None:
        """Test extracting env name from config with _connection suffix."""
        assert _get_env_from_config("test_connection.conf") == "test"
        assert _get_env_from_config("uat_connection.conf") == "uat"
        assert _get_env_from_config("prod_connection.conf") == "prod"

    def test_get_env_from_config_without_suffix(self) -> None:
        """Test extracting env name from config without suffix."""
        assert _get_env_from_config("test.conf") == "test"
        assert _get_env_from_config("uat.conf") == "uat"

    def test_get_env_from_config_with_path(self) -> None:
        """Test extracting env name from full path."""
        assert _get_env_from_config("/path/to/test_connection.conf") == "test"
        assert _get_env_from_config("configs/uat.conf") == "uat"

    def test_get_env_from_config_dict(self) -> None:
        """Test extracting env name from config dict."""
        assert _get_env_from_config({"_config_file": "test_connection.conf"}) == "test"
        assert _get_env_from_config({"_config_file": "uat.conf"}) == "uat"

    def test_get_env_from_config_dict_without_file(self) -> None:
        """Test that config dict without _config_file returns None."""
        assert _get_env_from_config({"hostname": "localhost"}) is None

    def test_get_env_from_config_none(self) -> None:
        """Test that None config returns None."""
        assert _get_env_from_config(None) is None


class TestFailFilePath:
    """Tests for fail file path resolution with environment-specific folders."""

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_fail_file_uses_env_folder(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that fail file is placed in environment-specific folder."""
        # Create data directory with source file
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True)
        source_file = data_dir / "res_partner.csv"
        source_file.write_text("id,name\n1,Test\n")

        mock_preflight.return_value = True
        mock_import_data.return_value = (True, {"total_records": 1})

        # Run import with uat_connection.conf - should place fail file in data/uat/
        run_import(
            config="uat_connection.conf",
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=False,
            worker=1,
            batch_size=10,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context="{}",
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Verify the fail_file path is in the uat subfolder
        call_args = mock_import_data.call_args
        fail_file_arg = call_args.kwargs.get("fail_file") or call_args[1].get(
            "fail_file"
        )
        assert fail_file_arg is not None
        fail_path = Path(fail_file_arg)
        assert fail_path.is_absolute()
        # Should be in data/uat/ folder
        assert fail_path.parent == data_dir / "uat"
        assert fail_path.name == "res_partner_fail.csv"

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks", return_value=True)
    def test_fail_mode_falls_back_to_the_legacy_model_fail_file(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A --fail retry must not silently ignore a pre-upgrade fail file.

        Older Fluvo named every fail file after the model. Re-running
        ``--fail --file customers.csv --model res.partner`` now looks for
        ``customers_res_partner_fail.csv`` first, but when that is absent and the
        legacy ``res_partner_fail.csv`` holds rows, it retries that with a warning
        instead of reporting nothing to do.
        """
        source = tmp_path / "customers.csv"
        source.write_text("id;name\n1;Test\n")
        legacy = tmp_path / "res_partner_fail.csv"
        legacy.write_text("id;name;_ERROR_REASON\nx;Test;boom\n")
        mock_import_data.return_value = (True, {"total_records": 1})

        with caplog.at_level("WARNING"):
            run_import(
                config={},
                filename=str(source),
                model="res.partner",
                deferred_fields=None,
                auto_defer=False,
                unique_id_field=None,
                no_preflight_checks=False,
                headless=True,
                worker=1,
                batch_size=10,
                skip=0,
                fail=True,
                separator=";",
                ignore=None,
                context={},
                encoding="utf-8",
                o2m=False,
                groupby=None,
            )

        assert mock_import_data.called, "the legacy fail file should have been retried"
        assert Path(mock_import_data.call_args.kwargs["file_csv"]) == legacy.resolve()
        assert any("earlier version" in r.message for r in caplog.records)

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks", return_value=True)
    def test_fail_mode_does_not_steal_a_sibling_steps_legacy_named_file(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """An existing own fail file means "this step ran", so never pull a sibling's.

        A clean run leaves a header-only ``enrich_res_partner_fail.csv``. Retrying
        ``--fail --file enrich.csv`` must retry that (nothing to do), not the
        ``res_partner_fail.csv`` another step wrote — whose name merely matches the
        legacy pattern.
        """
        enrich = tmp_path / "enrich.csv"
        enrich.write_text("id;name\n1;Test\n")
        own = tmp_path / "enrich_res_partner_fail.csv"
        own.write_text("id;name;_ERROR_REASON\n")  # header only: a clean prior run
        sibling = tmp_path / "res_partner_fail.csv"
        sibling.write_text("id;name;_ERROR_REASON\nx;Test;boom\n")

        result = run_import(
            config={},
            filename=str(enrich),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=10,
            skip=0,
            fail=True,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        assert result == {}, "a header-only own fail file means nothing to retry"
        assert not mock_import_data.called, "the sibling's fail file was stolen"

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_groupby_deferred_conflict_is_stripped(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """A field in both --groupby and --deferred-fields is dropped from groupby.

        Regression for #185/#186: grouping Pass-1 batches by a deferred field is
        meaningless and silently breaks Pass-2 resolution.
        """
        source = tmp_path / "res_partner.csv"
        source.write_text("id;name;parent_id/id\n1;Test;\n")
        mock_preflight.return_value = True
        mock_import_data.return_value = (True, {"total_records": 1})

        run_import(
            config="test.conf",
            filename=str(source),
            model="res.partner",
            deferred_fields=["parent_id/id"],
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=False,
            worker=1,
            batch_size=10,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context="{}",
            encoding="utf-8",
            o2m=False,
            groupby=["parent_id/id"],
        )

        # The conflicting deferred field must have been removed from groupby.
        split = mock_import_data.call_args.kwargs.get("split_by_cols")
        assert split is None

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_auto_groupby_applies_detected_column(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """--auto-groupby passes the preflight-detected column to the import."""
        source = tmp_path / "res_partner.csv"
        source.write_text("id;name;country_id/id\n1;Test;be\n")

        def _set_groupby(
            preflight_mode: object, import_plan: dict[str, Any], **kwargs: Any
        ) -> bool:
            # Mimic the preflight detector populating the plan.
            import_plan["groupby"] = ["country_id/id"]
            return True

        mock_preflight.side_effect = _set_groupby
        mock_import_data.return_value = (True, {"total_records": 1})

        run_import(
            config="test.conf",
            filename=str(source),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=False,
            worker=4,
            batch_size=10,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context="{}",
            encoding="utf-8",
            o2m=False,
            groupby=None,
            auto_groupby=True,
        )

        # The auto-detected column reached the import as split_by_cols.
        assert mock_import_data.call_args.kwargs.get("split_by_cols") == [
            "country_id/id"
        ]

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_fail_file_no_env_uses_same_dir(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that fail file stays in same dir when no env can be extracted."""
        # Create data directory with source file
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True)
        source_file = data_dir / "res_partner.csv"
        source_file.write_text("id,name\n1,Test\n")

        mock_preflight.return_value = True
        mock_import_data.return_value = (True, {"total_records": 1})

        # Run import with config dict without _config_file
        run_import(
            config={
                "hostname": "localhost",
                "database": "db",
                "login": "a",
                "password": "b",
            },
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=False,
            worker=1,
            batch_size=10,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context="{}",
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Verify the fail_file path is in same directory as input file
        call_args = mock_import_data.call_args
        fail_file_arg = call_args.kwargs.get("fail_file") or call_args[1].get(
            "fail_file"
        )
        assert fail_file_arg is not None
        fail_path = Path(fail_file_arg)
        assert fail_path.parent == data_dir


class TestRunImport:
    """Tests for the main run_import orchestrator function."""

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_success_path(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test the successful execution path of run_import."""
        # Arrange
        source_file = tmp_path / "source.csv"
        source_file.touch()
        mock_preflight.return_value = True
        mock_import_data.return_value = (True, {"total_records": 1})

        # Act
        run_import(
            config="dummy.conf",
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Assert
        mock_preflight.assert_called_once()
        mock_import_data.assert_called_once()

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_refuses_to_defer_required_relational_field(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Required relational fields are stripped from explicit deferral.

        Deferring a required relation would make the Pass-1 create fail with
        'Missing required value', so run_import must drop it (and keep the rest).
        """
        source_file = tmp_path / "states.csv"
        source_file.write_text("id,name,country_id/id,user_id/id\n")

        def _populate_plan(*_args: object, **kwargs: object) -> bool:
            # Preflight reports country_id as a required relational field.
            plan = kwargs["import_plan"]
            plan["required_relational_fields"] = ["country_id"]  # type: ignore[index]
            return True

        mock_preflight.side_effect = _populate_plan
        mock_import_data.return_value = (True, {"total_records": 0})

        run_import(
            config="dummy.conf",
            filename=str(source_file),
            model="res.country.state",
            deferred_fields=["country_id", "user_id"],
            auto_defer=False,
            unique_id_field="id",
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=",",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        passed_deferred = mock_import_data.call_args.kwargs["deferred_fields"]
        assert "country_id" not in passed_deferred, (
            "Required relational field was not stripped from deferral."
        )
        assert "user_id" in passed_deferred, (
            "Non-required deferred field was wrongly dropped."
        )

    @patch("fluvo.importer._infer_model_from_filename")
    @patch("fluvo.importer._show_error_panel")
    def test_run_import_fails_if_model_not_found(
        self,
        mock_show_error: MagicMock,
        mock_infer_model: MagicMock,
    ) -> None:
        """Test that the import aborts if no model can be determined."""
        # Arrange
        mock_infer_model.return_value = None

        # Act
        run_import(
            config="dummy.conf",
            filename="no_model.csv",
            model=None,  # No model provided
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Assert
        mock_show_error.assert_called_once()
        assert "Model Not Found" in mock_show_error.call_args[0]

    @patch("fluvo.importer.import_threaded.import_data")
    def test_import_data_simple_success(
        self,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Tests a simple, successful import with no failures."""
        source_file = tmp_path / "source.csv"
        source_file.touch()
        mock_import_data.return_value = (True, {"created_records": 2})

        run_import(
            config=str(source_file),
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field="id",
            no_preflight_checks=True,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=[],
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )
        mock_import_data.assert_called_once()

    @patch("fluvo.importer.import_threaded.import_data")
    def test_import_data_two_pass_success(
        self,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Tests a successful two-pass import with deferred fields."""
        source_file = tmp_path / "source.csv"
        source_file.touch()
        mock_import_data.return_value = (True, {"created_records": 2})

        run_import(
            config=str(source_file),
            filename=str(source_file),
            model="res.partner",
            deferred_fields=["parent_id"],
            auto_defer=False,
            unique_id_field="id",
            no_preflight_checks=True,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=[],
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )
        mock_import_data.assert_called_once()


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=False)
def test_run_import_preflight_fails(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
) -> None:
    """Test that the import aborts if preflight checks fail."""
    source_file = tmp_path / "source.csv"
    source_file.touch()
    run_import(
        config="dummy.conf",
        filename=str(source_file),
        model="res.partner",
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        fail=False,
        separator=";",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    mock_import_data.assert_not_called()


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_fail_mode(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
) -> None:
    """Test the fail mode logic with environment-specific folders."""
    source_file = tmp_path / "source.csv"
    source_file.touch()
    # Create fail file in environment-specific folder (uat from uat_connection.conf)
    env_dir = tmp_path / "uat"
    env_dir.mkdir(parents=True)
    # The fail file is named after the input and model (source_res_partner_fail.csv).
    fail_file = env_dir / "source_res_partner_fail.csv"
    fail_file.write_text("id,name\n1,test")
    mock_import_data.return_value = (True, {"total_records": 1})

    run_import(
        config="uat_connection.conf",
        filename=str(source_file),
        model="res.partner",
        fail=True,
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        separator=";",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    assert mock_import_data.call_args.kwargs["file_csv"] == str(fail_file)


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._review_to_temp_csv", return_value=None)
@patch("fluvo.importer._parquet_to_temp_csv")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_names_fail_file_after_the_original_not_the_temp(
    mock_preflight: MagicMock,
    mock_parquet: MagicMock,
    mock_review: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
) -> None:
    """A .parquet source names its fail file after the input, not the temp CSV.

    The source is converted to a hidden, randomly-named sibling temp CSV; the
    fail file must still be named after the input (what ``expected_fail_file``
    reports), not ``.fluvo_parquet_<rand>_fail.csv``.
    """
    source = tmp_path / "data.parquet"
    source.touch()
    temp_csv = tmp_path / ".fluvo_parquet_abc123.csv"
    temp_csv.touch()
    mock_parquet.return_value = str(temp_csv)
    mock_import_data.return_value = (True, {"total_records": 1})

    run_import(
        config="dummy.conf",
        filename=str(source),
        model="res.partner",
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        fail=False,
        separator=";",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    fail_file = mock_import_data.call_args.kwargs["fail_file"]
    assert Path(fail_file).name == "data_res_partner_fail.csv"
    assert ".fluvo_parquet" not in Path(fail_file).name
    assert (
        Path(fail_file).name
        == Path(expected_fail_file({}, "res.partner", str(source))).name
    )


@patch("fluvo.importer.sort.sort_for_self_referencing")
@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks")
def test_run_import_sort_strategy(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    mock_sort: MagicMock,
    tmp_path: Path,
) -> None:
    """Test the sort and one pass load strategy."""
    source_file = tmp_path / "source.csv"
    source_file.touch()
    sorted_file = tmp_path / "sorted.csv"
    mock_sort.return_value = str(sorted_file)

    def preflight_side_effect(*args: Any, **kwargs: Any) -> bool:
        kwargs["import_plan"]["strategy"] = "sort_and_one_pass_load"
        kwargs["import_plan"]["id_column"] = "id"
        kwargs["import_plan"]["parent_column"] = "parent_id"
        return True

    mock_preflight.side_effect = preflight_side_effect
    mock_import_data.return_value = (True, {"total_records": 1})

    run_import(
        config="dummy.conf",
        filename=str(source_file),
        model="res.partner",
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        fail=False,
        separator=";",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    mock_sort.assert_called_once()
    assert mock_import_data.call_args.kwargs["file_csv"] == str(sorted_file)


def _run_import_basic(tmp_path: Path, config: str, worker: int) -> None:
    """Drive run_import's success path with everything downstream mocked."""
    source_file = tmp_path / "source.csv"
    source_file.touch()
    run_import(
        config=config,
        filename=str(source_file),
        model="res.partner",
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=worker,
        batch_size=100,
        skip=0,
        fail=False,
        separator=";",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_warns_when_worker_exceeds_server_workers(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
    caplog: Any,
) -> None:
    """A connection declaring server_workers warns before a higher --worker run."""
    conf = tmp_path / "prod.conf"
    conf.write_text("[Connection]\nhostname = h\nserver_workers = 2\n")
    mock_import_data.return_value = (True, {"total_records": 1})

    with caplog.at_level("WARNING"):
        _run_import_basic(tmp_path, str(conf), worker=8)
    assert any(
        "server runs 2 worker" in r.message and "--worker" in r.message
        for r in caplog.records
    )


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_no_worker_warning_within_server_capacity(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
    caplog: Any,
) -> None:
    """No pre-run warning when --worker is within the declared server capacity."""
    conf = tmp_path / "prod.conf"
    conf.write_text("[Connection]\nhostname = h\nserver_workers = 8\n")
    mock_import_data.return_value = (True, {"total_records": 1})

    with caplog.at_level("WARNING"):
        _run_import_basic(tmp_path, str(conf), worker=4)
    assert not any("server_workers" in r.message for r in caplog.records)


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_warns_on_repeated_connection_errors(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
    caplog: Any,
) -> None:
    """Repeated connection/overload errors with >1 worker name --worker as cause."""
    mock_import_data.return_value = (
        True,
        {"total_records": 100, "connection_errors": 9},
    )
    with caplog.at_level("WARNING"):
        _run_import_basic(tmp_path, "dummy.conf", worker=4)
    assert any(
        "--worker" in r.message and "connection/overload" in r.message
        for r in caplog.records
    )


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_no_connection_warning_for_a_single_worker(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
    caplog: Any,
) -> None:
    """A single-worker run never blames --worker, however many blips occur."""
    mock_import_data.return_value = (
        True,
        {"total_records": 100, "connection_errors": 50},
    )
    with caplog.at_level("WARNING"):
        _run_import_basic(tmp_path, "dummy.conf", worker=1)
    assert not any("connection/overload" in r.message for r in caplog.records)


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_fail_mode_never_blames_worker_count(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
    caplog: Any,
) -> None:
    """--fail forces one connection, so neither guard may blame --worker (#H7)."""
    source = tmp_path / "source.csv"
    source.write_text("id;name\n1;x\n")
    fail_file = tmp_path / "source_res_partner_fail.csv"
    fail_file.write_text("id;name;_ERROR_REASON\n1;x;boom\n")
    mock_import_data.return_value = (
        True,
        {"total_records": 1, "connection_errors": 50},
    )

    with caplog.at_level("WARNING"):
        run_import(
            config={"server_workers": 2},
            filename=str(source),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=8,
            batch_size=100,
            skip=0,
            fail=True,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )
    assert not any("server runs 2 worker" in r.message for r in caplog.records)
    assert not any("connection/overload" in r.message for r in caplog.records)


def test_is_worker_pressure_separates_pressure_from_contention() -> None:
    """Connection/overload counts as pressure; DB contention never does."""
    from fluvo.import_threaded import _is_worker_pressure

    pressure = [
        "[errno 111] connection refused",
        "503 service unavailable",
        "502 bad gateway",
        "504 gateway timeout",
        "[errno 110] connection timed out",
        "connection to x timed out. (connect timeout=60)",
        "the read operation timed out",
        "fatal: sorry, too many clients already",
        "poolerror: the connection pool is full",
        "too many connections",
    ]
    for msg in pressure:
        assert _is_worker_pressure(msg), msg

    not_pressure = [
        "lock wait timeout exceeded; try restarting transaction",
        "canceling statement due to statement timeout",
        "could not serialize access due to concurrent update",
        "invalid value for account 150300 on journal",  # "503" is inside 150300
        "dictionary changed size during iteration",
    ]
    for msg in not_pressure:
        assert not _is_worker_pressure(msg), msg


@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks", return_value=True)
def test_run_import_summary_reports_throughput(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    tmp_path: Path,
    capsys: Any,
) -> None:
    """The success panel carries the measured per-model rows/s, not just the log."""
    source_file = tmp_path / "source.csv"
    source_file.touch()
    mock_import_data.return_value = (
        True,
        {"total_records": 5, "created_records": 5},
    )

    run_import(
        config="dummy.conf",
        filename=str(source_file),
        model="res.partner",
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        fail=False,
        separator=";",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    out = " ".join(capsys.readouterr().out.split())
    assert "Throughput:" in out
    assert "rows/s" in out


@patch("fluvo.importer.import_threaded.import_data")
def test_run_import_for_migration(mock_import_data: MagicMock) -> None:
    """Test the run_import_for_migration function."""
    mock_import_data.return_value = (True, {})
    run_import_for_migration(
        config="dummy.conf",
        model="res.partner",
        header=["id", "name"],
        data=[[1, "test"]],
    )
    mock_import_data.assert_called_once()


@patch("fluvo.importer._show_error_panel")
def test_run_import_invalid_context(mock_show_error: MagicMock) -> None:
    """Test that run_import handles invalid context."""
    run_import(
        config="dummy.conf",
        filename="dummy.csv",
        model="res.partner",
        context="not a dict",
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=True,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        fail=False,
        separator=";",
        ignore=None,
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    mock_show_error.assert_called_once()


@patch("fluvo.importer.relational_import.run_write_tuple_import")
@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks")
def test_run_import_fail_mode_runs_strategies(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    mock_write_tuple: MagicMock,
    tmp_path: Path,
) -> None:
    """Relational strategies now run in --fail mode for the retried records (#8).

    Previously they were skipped, so records that only imported on the fail retry
    never got their m2m/o2m fields populated.
    """
    # The original source still exists on a --fail retry; Pass 2 reads it (the
    # fail file only holds rows that failed *again*, not the retried successes).
    source_file = tmp_path / "source.csv"
    source_file.write_text("id,name,tag_ids\n1,test,t1\n")
    # Fail file in the environment-specific folder (test from test_connection.conf).
    env_dir = tmp_path / "test"
    env_dir.mkdir(parents=True)
    fail_file = env_dir / "source_res_partner_fail.csv"
    fail_file.write_text("id,name,tag_ids,_ERROR_REASON\n1,test,t1,boom\n")

    def preflight_side_effect(*_args: Any, **kwargs: Any) -> bool:
        kwargs["import_plan"]["strategies"] = {"tag_ids": {"strategy": "write_tuple"}}
        return True

    mock_preflight.side_effect = preflight_side_effect
    mock_import_data.return_value = (True, {"total_records": 1, "id_map": {"1": 1}})

    run_import(
        config="test_connection.conf",
        filename=str(source_file),
        model="res.partner",
        fail=True,
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        separator=",",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    mock_import_data.assert_called_once()
    # The strategy runs for the retried records (id_map is non-empty).
    mock_write_tuple.assert_called_once()


@patch("fluvo.importer.relational_import.run_write_tuple_import")
@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks")
def test_run_import_partial_success_runs_strategies(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    mock_write_tuple: MagicMock,
    tmp_path: Path,
) -> None:
    """A partially-failed import still populates relations for imported rows (#8).

    Previously a single failed row skipped Pass 2 for every record; now Pass 2
    runs for the records in id_map.
    """
    source_file = tmp_path / "source.csv"
    source_file.write_text("id,name,tag_ids\n1,a,t1\n2,b,t2\n")
    # A fail file with >1 line marks a partial failure (fail_file_was_created).
    env_dir = tmp_path / "test"
    env_dir.mkdir(parents=True)
    (env_dir / "res_partner_fail.csv").write_text(
        "id,name,tag_ids,_ERROR_REASON\n2,b,t2,boom\n"
    )

    def preflight_side_effect(*_args: Any, **kwargs: Any) -> bool:
        kwargs["import_plan"]["strategies"] = {"tag_ids": {"strategy": "write_tuple"}}
        return True

    mock_preflight.side_effect = preflight_side_effect
    # Overall success, but only record "1" imported ("2" is in the fail file).
    mock_import_data.return_value = (True, {"total_records": 2, "id_map": {"1": 1}})

    run_import(
        config="test_connection.conf",
        filename=str(source_file),
        model="res.partner",
        fail=False,
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        separator=",",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    # Pass 2 ran despite the partial failure.
    mock_write_tuple.assert_called_once()


@patch("fluvo.importer.relational_import.run_write_tuple_import")
@patch("fluvo.importer.import_threaded.import_data")
@patch("fluvo.importer._run_preflight_checks")
def test_run_import_pass2_skips_when_source_unreadable(
    mock_preflight: MagicMock,
    mock_import_data: MagicMock,
    mock_write_tuple: MagicMock,
    tmp_path: Path,
) -> None:
    """Pass 2 skips (no crash) when the source can't be re-read (#8).

    Pass 1 has already committed, so an unreadable/empty source on the relational
    pass logs a warning and skips relational population rather than aborting.
    """
    # Empty source file -> pl.read_csv raises -> Pass 2 is skipped gracefully.
    source_file = tmp_path / "source.csv"
    source_file.touch()

    def preflight_side_effect(*_args: Any, **kwargs: Any) -> bool:
        kwargs["import_plan"]["strategies"] = {"tag_ids": {"strategy": "write_tuple"}}
        return True

    mock_preflight.side_effect = preflight_side_effect
    mock_import_data.return_value = (True, {"total_records": 1, "id_map": {"1": 1}})

    run_import(
        config="test_connection.conf",
        filename=str(source_file),
        model="res.partner",
        fail=False,
        deferred_fields=None,
        auto_defer=False,
        unique_id_field=None,
        no_preflight_checks=False,
        headless=True,
        worker=1,
        batch_size=100,
        skip=0,
        separator=",",
        ignore=None,
        context={},
        encoding="utf-8",
        o2m=False,
        groupby=None,
    )
    # No crash, and the strategy is not attempted without source data.
    mock_write_tuple.assert_not_called()


class TestImporterEdgeCases:
    """Additional edge case tests for importer module."""

    def test_infer_model_from_filename_no_dot(self) -> None:
        """Test model inference from filename without dots."""
        # Single word filename without underscore - should return None
        assert _infer_model_from_filename("nomodel.csv") is None

    def test_count_lines_file_not_found(self) -> None:
        """Test line count returns 0 for non-existent file."""
        assert _count_lines("/nonexistent/file.csv") == 0

    def test_count_csv_records_file_not_found(self) -> None:
        """Record count returns 0 for a non-existent file."""
        assert _count_csv_records("/nonexistent/file.csv") == 0

    def test_count_csv_records_header_only(self, tmp_path: Path) -> None:
        """A header-only fail file has zero data records."""
        file_path = tmp_path / "res_partner_fail.csv"
        file_path.write_text('"id","name","_ERROR_REASON"\n')
        assert _count_csv_records(str(file_path)) == 0

    def test_count_csv_records_ignores_embedded_newlines(self, tmp_path: Path) -> None:
        """Error messages with hard newlines must not inflate the count.

        This is the exact failure a user reported: three failed records whose
        QUOTE_ALL error column carried hard newlines were counted as seven by a
        physical-line count. The quote-aware record count must return three.
        """
        file_path = tmp_path / "res_partner_fail.csv"
        with open(file_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
            writer.writerow(["id", "name", "_ERROR_REASON"])
            writer.writerow(["r1", "A", "ValidationError:\nline two\nline three"])
            writer.writerow(["r2", "B", "psycopg2 error:\ndetail line"])
            writer.writerow(["r3", "C", "single line error"])
        # Physical lines would be 7 (1 header + 3+2+1 wrapped); records are 3.
        assert _count_lines(str(file_path)) > 3  # the buggy signal
        assert _count_csv_records(str(file_path)) == 3

    def test_count_csv_records_respects_separator(self, tmp_path: Path) -> None:
        """A semicolon-delimited fail file counts records correctly."""
        file_path = tmp_path / "res_partner_fail.csv"
        with open(file_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, delimiter=";", quoting=csv.QUOTE_ALL)
            writer.writerow(["id", "name", "_ERROR_REASON"])
            writer.writerow(["r1", "A", "err;with;semicolons\nand newline"])
            writer.writerow(["r2", "B", "ok"])
        assert _count_csv_records(str(file_path), separator=";") == 2

    def test_count_fail_records_non_o2m_counts_rows(self, tmp_path: Path) -> None:
        """Outside o2m every data row is a record; no line rows reported."""
        file_path = tmp_path / "res_partner_fail.csv"
        with open(file_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
            writer.writerow(["id", "name", "_ERROR_REASON"])
            writer.writerow(["r1", "A", "err"])
            writer.writerow(["r2", "B", "err"])
        assert _count_fail_records(str(file_path), ",", "utf-8", o2m=False) == (2, 0)

    def test_count_fail_records_o2m_counts_parents_not_rows(
        self, tmp_path: Path
    ) -> None:
        """In o2m a failed move is one record; its line rows are reported apart.

        Two failed moves (a 2-row and a 3-row) write 5 rows to the fail file.
        Counted as rows that reads as 5 failed next to a record-counted
        ``succeeded`` — the mix this fixes. The record count is 2, with 3 line
        rows separate.
        """
        file_path = tmp_path / "account_move_fail.csv"
        with open(file_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
            writer.writerow(["id", "journal_id/id", "line_ids/debit", "_ERROR_REASON"])
            writer.writerow(["move_1", "j", "100", "not balanced"])
            writer.writerow(["", "", "-100", "not balanced"])
            writer.writerow(["move_2", "j", "50", "not balanced"])
            writer.writerow(["", "", "-30", "not balanced"])
            writer.writerow(["", "", "-20", "not balanced"])
        assert _count_fail_records(str(file_path), ",", "utf-8", o2m=True) == (2, 3)

    def test_count_fail_records_missing_file(self) -> None:
        """A missing fail file is zero failures, zero line rows."""
        assert _count_fail_records("/nonexistent/fail.csv", ",", "utf-8", o2m=True) == (
            0,
            0,
        )

    def test_count_fail_records_o2m_without_id_column(self, tmp_path: Path) -> None:
        """o2m is requested but the fail file has no 'id' column: count rows."""
        file_path = tmp_path / "fail.csv"
        with open(file_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
            writer.writerow(["name", "_ERROR_REASON"])
            writer.writerow(["A", "err"])
        assert _count_fail_records(str(file_path), ",", "utf-8", o2m=True) == (1, 0)

    @patch("fluvo.importer._show_error_panel")
    def test_run_import_context_type_error(self, mock_show_error: MagicMock) -> None:
        """Test run_import handles context that parses to non-dict."""
        result = run_import(
            config="dummy.conf",
            filename="dummy.csv",
            model="res.partner",
            context="[1, 2, 3]",  # Valid JSON but not a dict
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=True,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )
        assert result is None
        mock_show_error.assert_called_once()

    @patch("fluvo.importer._show_error_panel")
    def test_run_import_context_non_string_non_dict(
        self, mock_show_error: MagicMock
    ) -> None:
        """Test run_import handles context that is neither string nor dict."""
        result = run_import(
            config="dummy.conf",
            filename="dummy.csv",
            model="res.partner",
            context=12345,  # Neither string nor dict
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=True,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )
        assert result is None
        mock_show_error.assert_called_once()

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_fail_mode_no_records(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test fail mode when fail file has only header (no records)."""
        source_file = tmp_path / "source.csv"
        source_file.write_text("id;name\n1;test\n")

        # Create empty fail file (only header)
        env_dir = tmp_path / "test"
        env_dir.mkdir(parents=True)
        fail_file = env_dir / "res_partner_fail.csv"
        fail_file.write_text("id;name\n")  # Only header

        result = run_import(
            config="test_connection.conf",
            filename=str(source_file),
            model="res.partner",
            fail=True,
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=True,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # A --fail run with nothing to retry is a benign no-op, NOT a failure: it
        # returns an empty id_map (not None) so the CLI keeps exit 0 (#247).
        assert result == {}
        mock_import_data.assert_not_called()

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_fail_mode_adds_error_reason_ignore(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that _ERROR_REASON is added to ignore list in fail mode."""
        source_file = tmp_path / "source.csv"
        source_file.write_text("id;name\n1;test\n")

        env_dir = tmp_path / "test"
        env_dir.mkdir(parents=True)
        fail_file = env_dir / "source_res_partner_fail.csv"
        fail_file.write_text("id;name;_ERROR_REASON\n1;test;error\n")

        mock_preflight.return_value = True
        mock_import_data.return_value = (True, {"total_records": 1})

        run_import(
            config="test_connection.conf",
            filename=str(source_file),
            model="res.partner",
            fail=True,
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            separator=";",
            ignore=None,  # Start with None
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Verify both internal meta columns are ignored on re-import (#299):
        # the fail file now also carries _FLUVO_BUCKET next to _ERROR_REASON.
        call_kwargs = mock_import_data.call_args.kwargs
        ignore = call_kwargs.get("ignore", [])
        assert "_ERROR_REASON" in ignore
        assert "_FLUVO_BUCKET" in ignore

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_auto_defer_uses_detected_fields(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that auto_defer uses deferred fields from preflight."""
        source_file = tmp_path / "source.csv"
        source_file.write_text("id;name\n1;test\n")

        def preflight_side_effect(*_args: Any, **kwargs: Any) -> bool:
            kwargs["import_plan"]["deferred_fields"] = ["parent_id", "user_id"]
            return True

        mock_preflight.side_effect = preflight_side_effect
        mock_import_data.return_value = (True, {"total_records": 1})

        run_import(
            config="test.conf",
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=True,  # Enable auto_defer
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        call_kwargs = mock_import_data.call_args.kwargs
        assert call_kwargs["deferred_fields"] == ["parent_id", "user_id"]

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_deferred_fields_logs_when_detected(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that detected deferred fields are logged when not applied."""
        source_file = tmp_path / "source.csv"
        source_file.write_text("id;name\n1;test\n")

        def preflight_side_effect(*_args: Any, **kwargs: Any) -> bool:
            kwargs["import_plan"]["deferred_fields"] = ["parent_id"]
            return True

        mock_preflight.side_effect = preflight_side_effect
        mock_import_data.return_value = (True, {"total_records": 1})

        run_import(
            config="test.conf",
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,  # Not using auto_defer
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Should still work but with empty deferred_fields
        call_kwargs = mock_import_data.call_args.kwargs
        assert call_kwargs["deferred_fields"] == []

    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._show_error_panel")
    def test_run_import_returns_none_on_failure(
        self,
        mock_show_error: MagicMock,
        mock_import_data: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that run_import returns None and shows error on import failure."""
        source_file = tmp_path / "source.csv"
        source_file.write_text("id;name\n1;test\n")

        mock_import_data.return_value = (False, {})  # Import failed

        result = run_import(
            config="test.conf",
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=True,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        assert result is None
        mock_show_error.assert_called_once()

    @patch("fluvo.importer.os.remove")
    @patch("fluvo.importer.os.path.exists", return_value=True)
    @patch("fluvo.importer.sort.sort_for_self_referencing")
    @patch("fluvo.importer.import_threaded.import_data")
    @patch("fluvo.importer._run_preflight_checks")
    def test_run_import_cleans_up_sorted_temp_file(
        self,
        mock_preflight: MagicMock,
        mock_import_data: MagicMock,
        mock_sort: MagicMock,
        mock_exists: MagicMock,
        mock_remove: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that sorted temp file is cleaned up after import."""
        source_file = tmp_path / "source.csv"
        source_file.write_text("id;name\n1;test\n")

        sorted_file = str(tmp_path / "sorted_temp.csv")
        mock_sort.return_value = sorted_file

        def preflight_side_effect(*_args: Any, **kwargs: Any) -> bool:
            kwargs["import_plan"]["strategy"] = "sort_and_one_pass_load"
            kwargs["import_plan"]["id_column"] = "id"
            kwargs["import_plan"]["parent_column"] = "parent_id"
            return True

        mock_preflight.side_effect = preflight_side_effect
        mock_import_data.return_value = (True, {"total_records": 1})

        run_import(
            config="test.conf",
            filename=str(source_file),
            model="res.partner",
            deferred_fields=None,
            auto_defer=False,
            unique_id_field=None,
            no_preflight_checks=False,
            headless=True,
            worker=1,
            batch_size=100,
            skip=0,
            fail=False,
            separator=";",
            ignore=None,
            context={},
            encoding="utf-8",
            o2m=False,
            groupby=None,
        )

        # Verify temp file was removed
        mock_remove.assert_called_once_with(sorted_file)
