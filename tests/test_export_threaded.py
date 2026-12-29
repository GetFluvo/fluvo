"""Test the Export Handling mechanism."""

from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import polars as pl
import pytest
from polars.testing import assert_frame_equal

from fluvo.export_threaded import (
    RPCThreadExport,
    _clean_and_transform_batch,
    _clean_batch,
    _determine_export_strategy,
    _initialize_export,
    _process_export_batches,
    export_data,
)


@pytest.fixture
def mock_conf_lib() -> Generator[MagicMock, None, None]:
    """Fixture to mock conf_lib.get_connection_from_config."""
    with patch(
        "fluvo.export_threaded.conf_lib.get_connection_from_config"
    ) as mock_conn:
        mock_model_obj = MagicMock()
        mock_model_obj.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "is_company": {"type": "boolean"},
            "phone": {"type": "char"},
        }
        mock_connection = MagicMock()
        mock_connection.get_model.return_value = mock_model_obj
        mock_conn.return_value = mock_connection
        yield mock_conn


class TestInitializeExport:
    """Tests for the _initialize_export helper function."""

    @patch("fluvo.export_threaded._show_error_panel")
    @patch("fluvo.export_threaded.log")
    def test_initialize_export_aborts_for_non_existent_field(
        self,
        mock_log: MagicMock,
        mock_panel: MagicMock,
        mock_conf_lib: MagicMock,
    ) -> None:
        """A non-existent field aborts the export cleanly, naming it (#253).

        Previously it warned and created an empty column, which then crashed deep
        in the batch transform after reading every record. Now it fails fast.
        """
        # --- Arrange ---
        header = ["name", "non_existent_field"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # --- Act ---
        result = _initialize_export(
            config="dummy.conf",
            model_name="res.partner",
            header=header,
            technical_names=False,
        )

        # --- Assert ---
        assert result == (None, None, None)
        mock_panel.assert_called_once()
        assert mock_panel.call_args[0][0] == "Fields Not Found"
        assert "non_existent_field" in mock_panel.call_args[0][1]
        mock_log.warning.assert_not_called()

    @patch("fluvo.export_threaded.log")
    def test_initialize_export_does_not_warn_for_valid_and_special_fields(
        self, mock_log: MagicMock, mock_conf_lib: MagicMock
    ) -> None:
        """Test no warning for special fields export.

        Tests that no warning is logged for valid fields, including special
        and relational syntax.
        """
        # --- Arrange ---
        header = [".id", "id", "name", "parent_id/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "parent_id": {"type": "many2one"},
        }

        # --- Act ---
        _initialize_export(
            config="dummy.conf",
            model_name="res.partner",
            header=header,
            technical_names=False,
        )

        # --- Assert ---
        mock_log.warning.assert_not_called()


class TestDetermineExportStrategy:
    """The read/export-mode decision behind a relation + selection export."""

    def _fields(self) -> dict[str, dict[str, object]]:
        return {
            "id": {"type": "integer"},
            "ref": {"type": "char"},
            "type": {"type": "selection"},
            "categ_id": {"type": "many2one", "relation": "product.category"},
        }

    def test_field_id_with_a_selection_field_needs_the_read_lever(
        self, mock_conf_lib: MagicMock
    ) -> None:
        """A 'field/id' with a selection field (no '.id') is rejected in pure read.

        A selection field forces the read method; a bare 'field/id' then has no
        way to be enriched, so the strategy aborts. This is the crash a source
        export hit when it asked for 'categ_id/id' without '.id'.
        """
        mock_conf_lib.return_value.get_model.return_value.fields_get.return_value = (
            self._fields()
        )
        connection, _, _, force_read, is_hybrid, _ = _determine_export_strategy(
            "dummy.conf", "res.partner", ["ref", "type", "categ_id/id"], False
        )
        assert connection is None  # aborted: field/id cannot ride pure read mode

    def test_field_id_with_dot_id_is_hybrid_and_safe(
        self, mock_conf_lib: MagicMock
    ) -> None:
        """Adding '.id' turns the same export into the hybrid read+enrich mode."""
        mock_conf_lib.return_value.get_model.return_value.fields_get.return_value = (
            self._fields()
        )
        connection, _, _, force_read, is_hybrid, _ = _determine_export_strategy(
            "dummy.conf", "res.partner", [".id", "ref", "type", "categ_id/id"], False
        )
        assert connection is not None
        assert force_read is True
        assert is_hybrid is True


class TestRPCThreadExport:
    """Tests for the RPCThreadExport class."""

    def test_execute_batch_read_method(self) -> None:
        """Tests that model.read is called when use read method is True."""
        mock_model = MagicMock()
        mock_connection = MagicMock()
        fields_info = {"id": {"type": "integer"}}
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["id"],
            fields_info,
            technical_names=True,
        )
        thread._execute_batch([1], 1)
        # read() now receives the export context too, so 'lang' (and any other
        # context) is honoured on the technical/read path (#282).
        mock_model.read.assert_called_once_with([1], ["id"], context={})

    def test_read_mode_formats_a_plain_many2many_as_joined_ids(self) -> None:
        """A plain many2many read as a list of ids must not be read as [id, name]."""
        mock_model = MagicMock()
        mock_connection = MagicMock()
        mock_model.read.return_value = [{"id": 1, "tag_ids": [10, 20]}]
        fields_info = {
            "tag_ids": {"type": "many2many", "relation": "res.partner.category"}
        }
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["tag_ids"],
            fields_info,
            technical_names=True,
        )
        records, _ = thread._execute_batch([1], 1)
        assert records == [{"tag_ids": "10,20"}]

    def test_read_mode_handles_a_single_element_many2many(self) -> None:
        """A one-element many2many list must not raise IndexError on value[1]."""
        mock_model = MagicMock()
        mock_connection = MagicMock()
        mock_model.read.return_value = [{"id": 1, "tag_ids": [10]}]
        fields_info = {
            "tag_ids": {"type": "many2many", "relation": "res.partner.category"}
        }
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["tag_ids"],
            fields_info,
            technical_names=True,
        )
        records, _ = thread._execute_batch([1], 1)
        assert records == [{"tag_ids": "10"}]

    def test_read_mode_still_reads_a_many2one_as_its_display_name(self) -> None:
        """The many2one [id, name] shape keeps resolving to the name."""
        mock_model = MagicMock()
        mock_connection = MagicMock()
        mock_model.read.return_value = [{"id": 1, "country_id": [166, "Netherlands"]}]
        fields_info = {"country_id": {"type": "many2one", "relation": "res.country"}}
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["country_id"],
            fields_info,
            technical_names=True,
        )
        records, _ = thread._execute_batch([1], 1)
        assert records == [{"country_id": "Netherlands"}]

    def test_execute_batch_export_data(self: "TestRPCThreadExport") -> None:
        """Tests that model.export_data is called when use read method is False."""
        mock_model = MagicMock()
        mock_connection = MagicMock()
        mock_model.export_data.return_value = {"datas": [["Test"]]}
        fields_info = {"name": {"type": "char"}}
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["name"],
            fields_info,
            technical_names=False,
        )
        thread._execute_batch([1], 1)
        mock_model.export_data.assert_called_once()

    def test_execute_batch_handles_json_decode_error(self) -> None:
        """Test JSONDecodeError.

        Tests that a JSONDecodeError is handled gracefully during export.
        """
        # 1. Setup
        mock_model = MagicMock()
        mock_connection = MagicMock()
        mock_model.read.side_effect = httpx.DecodingError(
            "Expecting value", request=None
        )
        fields_info = {"id": {"type": "integer"}}
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["id"],
            fields_info,
            technical_names=True,
        )

        # 2. Action
        with patch("fluvo.export_threaded.log.error") as mock_log_error:
            result = thread._execute_batch([1], 1)

            # 3. Assert
            assert result == ([], [])  # Should return an empty list on failure
            mock_log_error.assert_called_once()
            assert "failed permanently" in mock_log_error.call_args[0][0]
            assert "network error" not in mock_log_error.call_args[0][0]

    def test_rpc_thread_export_memory_error(self) -> None:
        """Test for memory errors.

        Test that the RPCThreadExport class handles MemoryError and subsequent failures.
        """
        mock_model = MagicMock()
        mock_connection = MagicMock()
        mock_model.read.side_effect = [
            Exception({"data": {"name": "builtins.MemoryError"}}),
            [{"id": 1}],
            Exception("A permanent error"),
        ]
        fields_info = {"id": {"type": "integer"}}
        thread = RPCThreadExport(
            1,
            mock_connection,
            mock_model,
            ["id"],
            fields_info,
            technical_names=True,
        )
        result = thread._execute_batch([1, 2, 3], 1)
        assert result == ([{"id": 1}], [1])


class TestCleanBatch:
    """Tests for the _clean_batch utility function."""

    def test_clean_batch_creates_dataframe(self) -> None:
        """Tests that a DataFrame is created correctly from a list of dicts."""
        # Arrange
        test_data = [
            {"id": 1, "name": "Test 1"},
            {"id": 2, "name": "Test 2"},
        ]

        # Act
        result_df = _clean_batch(test_data)

        # Assert
        assert isinstance(result_df, pl.DataFrame)
        assert len(result_df) == 2
        expected_df = pl.DataFrame(test_data)
        assert_frame_equal(result_df, expected_df)

    def test_clean_batch_empty_input(self) -> None:
        """Tests that an empty list is handled correctly."""
        # Act & Assert
        assert _clean_batch([]).is_empty()

    def test_clean_batch_with_boolean(self) -> None:
        """Test that _clean_batch handles boolean values correctly."""
        data = [{"id": 1, "active": True}, {"id": 2, "active": False}]
        # field_types = {"id": "integer", "active": "boolean"}
        df = _clean_batch(data)
        assert df.to_dicts() == data


class TestExportData:
    """Tests for the main export_data orchestrator function."""

    def test_export_in_memory_success(self, mock_conf_lib: MagicMock) -> None:
        """Tests the success path for a default in-memory export."""
        # --- Arrange ---
        header = ["id", "name", "active"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]

        # *** FIX ***: Mock 'export_data', not 'read', for this test case.
        # The return format is a dict with a 'datas' key containing a list of lists.
        mock_model.export_data.return_value = {
            "datas": [
                ["xml_id.1", "Test 1", True],
                ["xml_id.2", "Test 2", False],
            ]
        }

        # The fields_get mock is still correct.
        mock_model.fields_get.return_value = {
            "id": {"type": "char"},
            "name": {"type": "char"},
            "active": {"type": "boolean"},
        }

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=None,
            technical_names=False,  # This correctly invokes the export_data path
            allow_export_xmlids=True,  # exercising the minting path on purpose
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                "id": ["xml_id.1", "xml_id.2"],
                "name": ["Test 1", "Test 2"],
                "active": [True, False],
            }
        )
        assert_frame_equal(result_df, expected_df)

    def test_export_to_file_default_mode_success(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """Tests a file export using the default in-memory concat mode."""
        # --- Arrange ---
        header = ["id", "name"]
        output_file = tmp_path / "output.csv"
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]
        mock_model.read.return_value = [
            {"id": 1, "name": "Test 1"},
            {"id": 2, "name": "Test 2"},
        ]
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=str(output_file),
            technical_names=True,
            streaming=False,
        )

        # --- Assert ---
        assert output_file.exists()
        assert result_df is not None

        expected_df = pl.DataFrame(
            {
                "id": [1, 2],
                "name": ["Test 1", "Test 2"],
            }
        ).with_columns(pl.col("id").cast(pl.Int64))

        # Add separator and sort both frames
        on_disk_df = pl.read_csv(output_file, separator=";")
        assert_frame_equal(result_df.sort("id"), expected_df.sort("id"))
        assert_frame_equal(on_disk_df.sort("id"), expected_df.sort("id"))

    def test_export_to_file_streaming_success(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """Tests the success path where data is streamed to a CSV file."""
        # --- Arrange ---
        header = ["id", "name"]
        output_file = tmp_path / "output.csv"
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]
        mock_model.read.side_effect = [
            [{"id": 2, "name": "Test 2"}],  # Simulate out-of-order completion
            [{"id": 1, "name": "Test 1"}],
        ]
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # --- Act ---
        success, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=str(output_file),
            technical_names=True,
            streaming=True,
            batch_size=1,
        )

        # --- Assert ---
        assert success is True
        assert result_df is None
        assert output_file.exists()

        # Add separator and sort both frames
        on_disk_df = pl.read_csv(output_file, separator=";")
        expected_df = pl.DataFrame({"id": [1, 2], "name": ["Test 1", "Test 2"]})
        assert_frame_equal(on_disk_df.sort("id"), expected_df.sort("id"))

    def test_export_handles_connection_failure(self) -> None:
        """Tests that None is returned if the initial connection fails."""
        with patch(
            "fluvo.export_threaded.conf_lib.get_connection_from_config",
            side_effect=Exception("Connection Error"),
        ):
            success, _, _, result = export_data(
                config="bad.conf",
                model="res.partner",
                domain=[],
                header=["id"],
                output="fail.csv",
            )
        assert success is False
        assert result is None

    def test_export_handles_no_records_found(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """Tests behavior when no records match the domain."""
        output_file = tmp_path / "empty.csv"
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = []
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        success, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=["id", "name"],
            output=str(output_file),
            separator=",",
            allow_export_xmlids=True,  # exercising the minting path on purpose
        )

        assert success is True
        assert output_file.exists()

        with open(output_file) as f:
            assert f.read().strip() == "id,name"
        assert output_file.exists()
        assert result_df is not None
        assert result_df.is_empty()

    def test_export_handles_memory_error_fallback(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """Tests that the batch is split and retried on server MemoryError."""
        # --- Arrange ---
        output_file = tmp_path / "output.csv"
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2, 3, 4]

        # Simulate Odoo failing with MemoryError on the first large batch,
        # then succeeding on the two smaller retry batches.
        memory_error_response = Exception(
            {
                "code": 200,
                "message": "Odoo Server Error",
                "data": {"name": "builtins.MemoryError", "debug": "..."},
            }
        )
        mock_model.read.side_effect = [
            memory_error_response,
            [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],  # 1st retry
            [{"id": 3, "name": "C"}, {"id": 4, "name": "D"}],  # 2nd retry
        ]
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # --- Act ---
        success, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=["id", "name"],
            output=str(output_file),
            technical_names=True,
            streaming=True,
            batch_size=4,
        )

        # --- Assert ---
        assert success is True
        assert result_df is None
        assert output_file.exists()
        assert mock_model.read.call_count == 3  # 1 failure + 2 retries

        # Verify the final file has all data from the successful retries
        on_disk_df = pl.read_csv(output_file, separator=";")
        expected_df = pl.DataFrame({"id": [1, 2, 3, 4], "name": ["A", "B", "C", "D"]})
        assert_frame_equal(on_disk_df.sort("id"), expected_df.sort("id"))

    def test_export_handles_empty_batch_result(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """Tests that an empty result from a batch is handled gracefully."""
        # --- Arrange ---
        output_file = tmp_path / "output.csv"
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]
        # Simulate one batch succeeding and one returning no data
        mock_model.read.side_effect = [[{"id": 1, "name": "A"}], []]
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # --- Act ---
        export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=["id", "name"],
            output=str(output_file),
            technical_names=True,
            batch_size=1,
        )

        # --- Assert ---
        # The file should contain only the data from the successful batch
        on_disk_df = pl.read_csv(output_file, separator=";")
        assert len(on_disk_df) == 1
        assert on_disk_df["id"][0] == 1

    def test_export_handles_permanent_worker_failure(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """Tests that a non-MemoryError exception in a worker is survivable."""
        # --- Arrange ---
        output_file = tmp_path / "output.csv"
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]
        # Simulate one batch succeeding and one failing with a different error
        mock_model.read.side_effect = [
            [{"id": 1, "name": "A"}],
            ValueError("A permanent error"),
        ]
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # --- Act ---
        export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=["id", "name"],
            output=str(output_file),
            technical_names=True,
            batch_size=1,
        )

        # --- Assert ---
        # The export should complete with data from the successful batch
        assert output_file.exists()
        on_disk_df = pl.read_csv(output_file, separator=";")
        assert len(on_disk_df) == 1

    def test_initialize_export_connection_error(self, mock_conf_lib: MagicMock) -> None:
        """Tests that the function handles connection errors gracefully."""
        mock_conf_lib.side_effect = Exception("Connection Refused")

        # The function now returns three values
        connection, model_obj, fields_info = _initialize_export(
            "dummy.conf", "res.partner", ["name"], False
        )

        assert connection is None
        assert model_obj is None
        assert fields_info is None

    @patch("fluvo.export_threaded._determine_export_strategy")
    def test_export_data_streaming_no_output(
        self, mock_determine_export_strategy: MagicMock
    ) -> None:
        """Tests that streaming mode without an output path returns None."""
        mock_determine_export_strategy.return_value = (
            MagicMock(),
            MagicMock(),
            {"name": {"type": "char"}},
            False,
            False,
            False,
        )

        success, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=["name"],
            output=None,
            streaming=True,
        )
        assert success is False
        assert result_df is None

    @patch("concurrent.futures.as_completed")
    def test_process_export_batches_task_failure(
        self, mock_as_completed: MagicMock
    ) -> None:
        """Test that _process_export_batches handles a failing future."""
        mock_future = MagicMock()
        mock_future.result.side_effect = Exception("Task failed")
        mock_as_completed.return_value = [mock_future]
        mock_rpc_thread = MagicMock()
        mock_rpc_thread.futures = [mock_future]

        result = _process_export_batches(
            mock_rpc_thread,
            1,
            "res.partner",
            None,
            {},
            ";",
            False,
            None,
            False,
            "utf-8",
        )
        if result is not None:
            assert result.is_empty()

    @patch("concurrent.futures.as_completed")
    def test_process_export_batches_empty_result(
        self, mock_as_completed: MagicMock
    ) -> None:
        """Test that _process_export_batches handles an empty result from a future."""
        mock_future = MagicMock()
        mock_future.result.return_value = ([], [])
        mock_as_completed.return_value = [mock_future]
        mock_rpc_thread = MagicMock()
        mock_rpc_thread.futures = [mock_future]

        result = _process_export_batches(
            mock_rpc_thread,
            1,
            "res.partner",
            None,
            {},
            ";",
            False,
            None,
            False,
            "utf-8",
        )
        if result is not None:
            assert result.is_empty()

    def test_process_export_batches_no_dfs_with_output(self, tmp_path: Path) -> None:
        """Test _process_export_batches with no dataframes and an output file."""
        mock_rpc_thread = MagicMock()
        mock_rpc_thread.futures = []
        mock_rpc_thread.has_failures = False
        output_file = tmp_path / "output.csv"

        fields_info = {"id": {"type": "integer"}}

        with patch("polars.DataFrame.write_csv") as mock_write_csv:
            result = _process_export_batches(
                mock_rpc_thread,
                0,
                "res.partner",
                str(output_file),
                fields_info,
                ";",
                False,
                None,
                False,
                "utf-8",
            )
        assert result is not None
        assert result.is_empty()
        mock_write_csv.assert_called_once()

    def test_export_relational_raw_id_success(self, mock_conf_lib: MagicMock) -> None:
        """Test Relational Raw id.

        Tests that requesting a relational field with '/.id' triggers read mode
        and correctly returns an integer database ID.
        """
        # --- Arrange ---
        header = ["name", "parent_id/.id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [10, 20]

        # *** FIX ***: The read() mock must include the 'id' of the records being read.
        mock_model.read.return_value = [
            {
                "id": 10,
                "name": "Child Category",
                "parent_id": (5, "Parent Category"),
            },
            {"id": 20, "name": "Root Category", "parent_id": False},
        ]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "parent_id": {"type": "many2one"},
        }

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner.category",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                "name": ["Child Category", "Root Category"],
                "parent_id/.id": [5, None],
            }
        ).with_columns(pl.col("parent_id/.id").cast(pl.Int64))

        assert_frame_equal(result_df, expected_df)

    def test_export_many2many_raw_id_returns_all_ids(
        self, mock_conf_lib: MagicMock
    ) -> None:
        """Test many2many /.id export returns all IDs.

        Tests that requesting a many2many field with '/.id' returns all related
        database IDs as a comma-separated string, not just the first one.
        """
        # --- Arrange ---
        header = [".id", "value_ids/.id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [171]

        # Odoo read() returns list of IDs for many2many fields
        mock_model.read.return_value = [
            {
                "id": 171,
                "value_ids": [37, 8, 38, 10],  # 4 values
            },
        ]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "value_ids": {"type": "many2many", "relation": "product.attribute.value"},
        }

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="product.template.attribute.line",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                ".id": [171],
                "value_ids/.id": ["37,8,38,10"],  # All IDs, comma-separated
            },
            schema={".id": pl.Int64, "value_ids/.id": pl.String},
        )
        assert_frame_equal(result_df, expected_df)

    def test_export_hybrid_mode_success(self, mock_conf_lib: MagicMock) -> None:
        """Test the hybrid mode.

        Tests that the hybrid export mode correctly fetches raw IDs and
        enriches the data with related XML IDs.
        """
        # --- Arrange ---
        header = [".id", "parent_id/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [10]

        # 1. Mock the metadata call (_initialize_export)
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "parent_id": {
                "type": "many2one",
                "relation": "res.partner.category",
            },
        }

        # 2. Mock the primary read() call
        mock_model.read.return_value = [{"id": 10, "parent_id": (5, "Parent Category")}]

        # 3. Mock the secondary XML ID lookup on 'ir.model.data'
        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = [
            {"res_id": 5, "module": "base", "name": "cat_parent"}
        ]
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner.category",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {".id": [10], "parent_id/id": ["base.cat_parent"]},
            schema={".id": pl.Int64, "parent_id/id": pl.String},
        )
        assert_frame_equal(result_df, expected_df)

    def test_export_hybrid_mode_many2many_xml_ids(
        self, mock_conf_lib: MagicMock
    ) -> None:
        """Test hybrid mode with many2many field returns all XML IDs.

        Tests that the hybrid export mode correctly fetches and returns
        all XML IDs for a many2many field, comma-separated.
        """
        # --- Arrange ---
        header = [".id", "value_ids/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [171]

        # 1. Mock the metadata call (_initialize_export)
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "value_ids": {
                "type": "many2many",
                "relation": "product.attribute.value",
            },
        }

        # 2. Mock the primary read() call - many2many returns list of IDs
        mock_model.read.return_value = [{"id": 171, "value_ids": [37, 8, 38, 10]}]

        # 3. Mock the secondary XML ID lookup on 'ir.model.data'
        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = [
            {"res_id": 37, "module": "product", "name": "attr_val_red"},
            {"res_id": 8, "module": "product", "name": "attr_val_blue"},
            {"res_id": 38, "module": "product", "name": "attr_val_green"},
            {"res_id": 10, "module": "product", "name": "attr_val_yellow"},
        ]
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="product.template.attribute.line",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                ".id": [171],
                "value_ids/id": [
                    "product.attr_val_red,product.attr_val_blue,"
                    "product.attr_val_green,product.attr_val_yellow"
                ],
            },
            schema={".id": pl.Int64, "value_ids/id": pl.String},
        )
        assert_frame_equal(result_df, expected_df)

    def test_export_hybrid_mode_many2many_partial_xml_ids(
        self, mock_conf_lib: MagicMock
    ) -> None:
        """Test hybrid mode with many2many when some records lack XML IDs.

        Tests that the export correctly handles cases where some related
        records don't have XML IDs - only the ones with XML IDs are included.
        """
        # --- Arrange ---
        header = [".id", "tag_ids/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "tag_ids": {
                "type": "many2many",
                "relation": "res.partner.category",
            },
        }

        # many2many returns list of IDs
        mock_model.read.return_value = [
            {"id": 1, "tag_ids": [10, 20, 30]}  # 3 tags
        ]

        # Only 2 of 3 tags have XML IDs
        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = [
            {"res_id": 10, "module": "base", "name": "tag_customer"},
            {"res_id": 30, "module": "base", "name": "tag_supplier"},
            # Note: res_id 20 has no XML ID
        ]
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        # Only tags with XML IDs are included, in original order
        expected_df = pl.DataFrame(
            {
                ".id": [1],
                "tag_ids/id": ["base.tag_customer,base.tag_supplier"],
            },
            schema={".id": pl.Int64, "tag_ids/id": pl.String},
        )
        assert_frame_equal(result_df, expected_df)

    def test_export_hybrid_mode_many2many_empty(self, mock_conf_lib: MagicMock) -> None:
        """Test hybrid mode with empty many2many field returns None.

        Tests that an empty many2many field correctly returns None.
        """
        # --- Arrange ---
        header = [".id", "tag_ids/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "tag_ids": {
                "type": "many2many",
                "relation": "res.partner.category",
            },
        }

        # Empty many2many
        mock_model.read.return_value = [{"id": 1, "tag_ids": []}]

        # No XML ID lookup needed for empty list
        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = []
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                ".id": [1],
                "tag_ids/id": [None],
            },
            schema={".id": pl.Int64, "tag_ids/id": pl.String},
        )
        assert_frame_equal(result_df, expected_df)

    def test_export_id_in_export_data_mode(self, mock_conf_lib: MagicMock) -> None:
        """Test export id in export data.

        Tests that in export_data mode, the 'id' field correctly resolves
        to a string (for XML IDs).
        """
        # --- Arrange ---
        header = ["id", "name"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]
        mock_model.export_data.return_value = {
            "datas": [
                ["__export__.rec_1", "Record 1"],
                ["__export__.rec_2", "Record 2"],
            ]
        }
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},  # Odoo still says it's an integer
            "name": {"type": "char"},
        }

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=None,
            technical_names=False,  # Explicitly use export_data mode
            allow_export_xmlids=True,  # exercising the minting path on purpose
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                "id": ["__export__.rec_1", "__export__.rec_2"],
                "name": ["Record 1", "Record 2"],
            }
        )
        # Check that our logic correctly inferred the 'id' column should be a string
        assert result_df.schema["id"] == pl.String
        assert_frame_equal(result_df, expected_df)

    @patch("fluvo.export_threaded.concurrent.futures.as_completed")
    @patch("fluvo.export_threaded.RPCThreadExport")
    def test_export_auto_enables_read_mode_for_selection_field(
        self,
        mock_rpc_thread_class: MagicMock,
        mock_as_completed: MagicMock,
        mock_conf_lib: MagicMock,
    ) -> None:
        """Test read mode for selection fields.

        Tests that including a 'selection' field automatically triggers the
        'read' method to export the raw technical value.
        """
        # --- Arrange ---
        header = ["name", "state"]
        mock_connection = mock_conf_lib.return_value
        mock_model = mock_connection.get_model.return_value
        mock_model.search.return_value = [1]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "state": {"type": "selection"},
        }

        # FIX: Mock the result that the processing loop will receive
        mock_future = MagicMock()
        mock_future.result.return_value = (
            [{"name": "Test Record", "state": "done", "id": 1}],
            [1],
        )
        mock_as_completed.return_value = [mock_future]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="sale.order",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        _init_args, init_kwargs = mock_rpc_thread_class.call_args
        assert init_kwargs.get("technical_names") is True, "Read mode was not triggered"

        assert result_df is not None
        expected_df = pl.DataFrame({"name": ["Test Record"], "state": ["done"]})
        assert_frame_equal(result_df, expected_df, check_dtypes=False)

    @patch("fluvo.export_threaded.concurrent.futures.as_completed")
    @patch("fluvo.export_threaded.RPCThreadExport")
    def test_export_auto_enables_read_mode_for_binary_field(
        self,
        mock_rpc_thread_class: MagicMock,
        mock_as_completed: MagicMock,
        mock_conf_lib: MagicMock,
    ) -> None:
        """Test read mode for selection fields.

        Tests that including a 'binary' field automatically triggers the
        'read' method to export the base64 data.
        """
        # --- Arrange ---
        header = ["name", "datas"]
        mock_connection = mock_conf_lib.return_value
        mock_model = mock_connection.get_model.return_value
        mock_model.search.return_value = [1]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "datas": {"type": "binary"},
        }

        # FIX: Mock the result that the processing loop will receive
        mock_future = MagicMock()
        mock_future.result.return_value = (
            [{"name": "test.zip", "datas": "UEsDBAoAAAAA...", "id": 1}],
            [1],
        )
        mock_as_completed.return_value = [mock_future]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="ir.attachment",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        _init_args, init_kwargs = mock_rpc_thread_class.call_args
        assert init_kwargs.get("technical_names") is True, "Read mode was not triggered"

        assert result_df is not None
        expected_df = pl.DataFrame({"name": ["test.zip"], "datas": ["UEsDBAoAAAAA..."]})
        assert_frame_equal(result_df, expected_df)

    @patch("fluvo.export_threaded.concurrent.futures.as_completed")
    @patch("fluvo.export_threaded._clean_batch")
    @patch("fluvo.export_threaded.Progress")
    def test_process_export_batches_handles_inconsistent_schemas(
        self,
        mock_progress: MagicMock,
        mock_clean_batch: MagicMock,
        mock_as_completed: MagicMock,
    ) -> None:
        """Tests that batches with inconsistent schemas are correctly concatenated.

        This validates the fix for the `SchemaError` that occurred when one batch
        inferred a column as Boolean and another inferred it as String. The test
        ensures that the final concatenated DataFrame has a consistent, correct schema.
        """
        # --- Arrange ---
        mock_rpc_thread = MagicMock(spec=RPCThreadExport)
        mock_rpc_thread.has_failures = False
        future1, future2 = MagicMock(), MagicMock()
        future1.result.return_value = ([{"id": 1, "is_special": True}], [1])
        future2.result.return_value = ([{"id": 2, "is_special": "False"}], [2])
        mock_rpc_thread.futures = [future1, future2]
        mock_as_completed.return_value = [future1, future2]
        mock_rpc_thread.executor = MagicMock()
        mock_rpc_thread.executor.shutdown.return_value = None

        mock_clean_batch.side_effect = [
            pl.DataFrame({"id": [1], "is_special": [True]}),
            pl.DataFrame({"id": [2], "is_special": ["False"]}),
        ]

        fields_info = {
            "id": {"type": "integer"},
            "is_special": {"type": "boolean"},
        }
        total_ids = 2

        # --- Act ---
        final_df = _process_export_batches(
            rpc_thread=mock_rpc_thread,
            total_ids=total_ids,
            model_name="test.model",
            output=None,
            fields_info=fields_info,
            separator=",",
            streaming=False,
            session_dir=None,
            is_resuming=False,
            encoding="utf-8",
        )
        assert final_df is not None

        # --- Assert ---
        expected_schema = {"id": pl.Int64(), "is_special": pl.Boolean()}
        expected_df = pl.DataFrame(
            {"id": [1, 2], "is_special": [True, False]},
            schema=expected_schema,
        )
        final_df = final_df.sort("id")
        assert_frame_equal(final_df, expected_df)

    def test_export_main_record_xml_id_enrichment(
        self, mock_conf_lib: MagicMock
    ) -> None:
        """Test main record xml id.

        Tests that when '.id' and 'id' are requested, the 'id' column is
        enriched with the main record's XML ID.
        """
        # --- Arrange ---
        header = [".id", "id", "name"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1, 2]

        # 1. Mock the primary read() call which returns numeric IDs
        mock_model.read.return_value = [
            {"id": 1, "name": "Partner A"},
            {"id": 2, "name": "Partner B"},
        ]

        # 2. Mock the metadata call
        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            ".id": {"type": "integer"},
            "name": {"type": "char"},
        }

        # 3. Mock the secondary XML ID lookup on 'ir.model.data'
        # Note: Partner B (id=2) does not have an XML ID to test the null case.
        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = [
            {"res_id": 1, "module": "base", "name": "partner_a_xmlid"}
        ]

        # Make get_model return the main model first, then the ir.model.data mock
        # This needs to be reset for each test that uses it this way.
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        success, _, _, result_df = export_data(
            config="dummy.conf",
            model="res.partner",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert success is True
        assert result_df is not None

        # The '.id' column should be preserved, and 'id' should be the XML ID
        expected_df = pl.DataFrame(
            {
                ".id": [1, 2],
                "id": ["base.partner_a_xmlid", None],
                "name": ["Partner A", "Partner B"],
            },
            schema={".id": pl.Int64, "id": pl.String, "name": pl.String},
        )

        # Sort by name to ensure consistent order for comparison
        assert_frame_equal(result_df.sort("name"), expected_df.sort("name"))

    def test_export_many2many_xml_ids_to_file(
        self, mock_conf_lib: MagicMock, tmp_path: Path
    ) -> None:
        """E2E test: Export many2many XML IDs to CSV file.

        Tests the complete export flow including file writing for many2many
        fields with /id format, verifying all XML IDs are correctly exported
        as comma-separated values.
        """
        # --- Arrange ---
        output_file = tmp_path / "attribute_lines.csv"
        header = [".id", "name", "value_ids/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [171, 172]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "value_ids": {
                "type": "many2many",
                "relation": "product.attribute.value",
            },
        }

        # Two records with different numbers of related values
        mock_model.read.return_value = [
            {"id": 171, "name": "Color", "value_ids": [37, 8, 38]},
            {"id": 172, "name": "Size", "value_ids": [50, 51]},
        ]

        # XML IDs for all related values
        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = [
            {"res_id": 37, "module": "product", "name": "attr_red"},
            {"res_id": 8, "module": "product", "name": "attr_blue"},
            {"res_id": 38, "module": "product", "name": "attr_green"},
            {"res_id": 50, "module": "product", "name": "attr_small"},
            {"res_id": 51, "module": "product", "name": "attr_large"},
        ]
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        success, _, count, _ = export_data(
            config="dummy.conf",
            model="product.template.attribute.line",
            domain=[],
            header=header,
            output=str(output_file),
            separator=";",
        )

        # --- Assert ---
        assert success is True
        assert count == 2
        assert output_file.exists()

        # Read the file and verify contents
        on_disk_df = pl.read_csv(output_file, separator=";")
        expected_df = pl.DataFrame(
            {
                ".id": [171, 172],
                "name": ["Color", "Size"],
                "value_ids/id": [
                    "product.attr_red,product.attr_blue,product.attr_green",
                    "product.attr_small,product.attr_large",
                ],
            },
            schema={".id": pl.Int64, "name": pl.String, "value_ids/id": pl.String},
        )
        assert_frame_equal(on_disk_df.sort(".id"), expected_df.sort(".id"))

    def test_export_one2many_xml_ids(self, mock_conf_lib: MagicMock) -> None:
        """Test one2many field with /id format returns all XML IDs.

        Tests that one2many fields are handled the same as many2many,
        returning all related XML IDs comma-separated.
        """
        # --- Arrange ---
        header = [".id", "line_ids/id"]
        mock_model = mock_conf_lib.return_value.get_model.return_value
        mock_model.search.return_value = [1]

        mock_model.fields_get.return_value = {
            "id": {"type": "integer"},
            "line_ids": {
                "type": "one2many",
                "relation": "sale.order.line",
            },
        }

        # one2many returns list of IDs just like many2many
        mock_model.read.return_value = [{"id": 1, "line_ids": [100, 101, 102]}]

        mock_ir_model_data = MagicMock()
        mock_ir_model_data.search_read.return_value = [
            {"res_id": 100, "module": "sale", "name": "sol_001"},
            {"res_id": 101, "module": "sale", "name": "sol_002"},
            {"res_id": 102, "module": "sale", "name": "sol_003"},
        ]
        mock_conf_lib.return_value.get_model.side_effect = [
            mock_model,
            mock_ir_model_data,
        ]

        # --- Act ---
        _, _, _, result_df = export_data(
            config="dummy.conf",
            model="sale.order",
            domain=[],
            header=header,
            output=None,
        )

        # --- Assert ---
        assert result_df is not None
        expected_df = pl.DataFrame(
            {
                ".id": [1],
                "line_ids/id": ["sale.sol_001,sale.sol_002,sale.sol_003"],
            },
            schema={".id": pl.Int64, "line_ids/id": pl.String},
        )
        assert_frame_equal(result_df, expected_df)


class TestCleanAndTransformBatchNewlineSanitization:
    """Tests for _clean_and_transform_batch with newline sanitization (#187)."""

    def test_sanitize_newlines_in_char_field(self) -> None:
        """Test that newlines in char fields are sanitized."""
        df = pl.DataFrame({"name": ["Line 1\nLine 2"], "count": [1]})
        field_types = {"name": "char", "count": "integer"}
        schema: dict[str, pl.DataType] = {"name": pl.String(), "count": pl.Int64()}

        result = _clean_and_transform_batch(
            df, field_types, schema, sanitize_newlines=" | "
        )

        assert result["name"][0] == "Line 1 | Line 2"
        assert result["count"][0] == 1

    def test_sanitize_newlines_in_text_field(self) -> None:
        """Test that newlines in text fields are sanitized."""
        df = pl.DataFrame({"description": ["First\r\nSecond\nThird"]})
        field_types = {"description": "text"}
        schema: dict[str, pl.DataType] = {"description": pl.String()}

        result = _clean_and_transform_batch(
            df, field_types, schema, sanitize_newlines=" - "
        )

        assert result["description"][0] == "First - Second - Third"

    def test_sanitize_newlines_in_html_field(self) -> None:
        """Test that newlines in html fields are sanitized."""
        df = pl.DataFrame({"body": ["<p>Line 1</p>\n<p>Line 2</p>"]})
        field_types = {"body": "html"}
        schema: dict[str, pl.DataType] = {"body": pl.String()}

        result = _clean_and_transform_batch(
            df, field_types, schema, sanitize_newlines=" "
        )

        assert result["body"][0] == "<p>Line 1</p> <p>Line 2</p>"

    def test_no_sanitization_when_none(self) -> None:
        """Test that no sanitization occurs when sanitize_newlines is None."""
        df = pl.DataFrame({"name": ["Line 1\nLine 2"]})
        field_types = {"name": "char"}
        schema: dict[str, pl.DataType] = {"name": pl.String()}

        result = _clean_and_transform_batch(
            df, field_types, schema, sanitize_newlines=None
        )

        assert result["name"][0] == "Line 1\nLine 2"

    def test_no_sanitization_for_non_string_fields(self) -> None:
        """Test that non-string fields are not affected by sanitization."""
        df = pl.DataFrame({"name": ["Test"], "count": [42], "active": [True]})
        field_types = {"name": "char", "count": "integer", "active": "boolean"}
        schema: dict[str, pl.DataType] = {
            "name": pl.String(),
            "count": pl.Int64(),
            "active": pl.Boolean(),
        }

        result = _clean_and_transform_batch(
            df, field_types, schema, sanitize_newlines=" | "
        )

        assert result["name"][0] == "Test"
        assert result["count"][0] == 42
        assert result["active"][0] is True

    def test_real_world_example_from_issue(self) -> None:
        """Test with the real-world example from issue #187."""
        text = "[1A06120023 / AK45] CMP Pad Conditioner\nCustomer GLOBALFOUNDRIES"
        df = pl.DataFrame({"order_line_name": [text]})
        field_types = {"order_line_name": "char"}
        schema: dict[str, pl.DataType] = {"order_line_name": pl.String()}

        result = _clean_and_transform_batch(
            df, field_types, schema, sanitize_newlines=" | "
        )

        expected = "[1A06120023 / AK45] CMP Pad Conditioner | Customer GLOBALFOUNDRIES"
        assert result["order_line_name"][0] == expected


def test_resume_existing_session_filters_completed(tmp_path: Path) -> None:
    """_resume_existing_session returns only not-yet-completed ids + total count."""
    import json as _json

    from fluvo.export_threaded import _resume_existing_session

    (tmp_path / "all_ids.json").write_text(_json.dumps([1, 2, 3, 4]))
    (tmp_path / "completed_ids.txt").write_text("1\n2\n")
    ids, total = _resume_existing_session(tmp_path, "sess1")
    assert total == 4
    assert sorted(ids) == [3, 4]


def test_resume_existing_session_missing_file(tmp_path: Path) -> None:
    """Missing all_ids.json returns empty + zero (cannot resume)."""
    from fluvo.export_threaded import _resume_existing_session

    ids, total = _resume_existing_session(tmp_path, "sess1")
    assert ids == []
    assert total == 0


def test_create_new_session_writes_ids(tmp_path: Path) -> None:
    """_create_new_session searches, persists all_ids.json, and touches completed."""
    import json as _json

    from fluvo.export_threaded import _create_new_session

    model = MagicMock()
    model.model_name = "res.partner"
    model.search.return_value = [10, 20, 30]
    ids, total = _create_new_session(model, [], None, "sess1", tmp_path)
    assert ids == [10, 20, 30]
    assert total == 3
    assert _json.loads((tmp_path / "all_ids.json").read_text()) == [10, 20, 30]
    assert (tmp_path / "completed_ids.txt").exists()
    model.search.assert_called_once()


class TestExportXmlIdMintRefusal:
    """Exporting `id`/`<field>/id` is refused by default (#gap3).

    The `export_data` method writes an `__export__` external id into
    ir.model.data for every record that has none — a write on the instance being
    read. The strategy step aborts before the export runs, pointing to `.id`,
    unless the caller opts in with ``--allow-export-xmlids``.
    """

    @patch("fluvo.export_threaded._show_error_panel")
    def test_refuses_exporting_id_via_export_data(
        self, mock_panel: MagicMock, mock_conf_lib: MagicMock
    ) -> None:
        """A bare `id` on the export_data path aborts, naming the write."""
        result = _determine_export_strategy(
            "dummy.conf", "res.partner", ["id", "name"], False
        )
        assert result == (None, None, None, False, False, False)
        message = mock_panel.call_args[0][1]
        assert "__export__" in message and "--allow-export-xmlids" in message

    @patch("fluvo.export_threaded._show_error_panel")
    def test_allow_flag_permits_the_export(
        self, mock_panel: MagicMock, mock_conf_lib: MagicMock
    ) -> None:
        """--allow-export-xmlids (the last arg) opts in and the export proceeds."""
        result = _determine_export_strategy(
            "dummy.conf", "res.partner", ["id", "name"], False, True
        )
        assert result[0] is not None  # a connection, not the abort tuple
        mock_panel.assert_not_called()

    @patch("fluvo.export_threaded._show_error_panel")
    def test_read_path_is_not_refused(
        self, mock_panel: MagicMock, mock_conf_lib: MagicMock
    ) -> None:
        """`.id` reads the database id (read path), so nothing is minted."""
        result = _determine_export_strategy(
            "dummy.conf", "res.partner", [".id", "name"], False
        )
        assert result[0] is not None
        mock_panel.assert_not_called()

    @patch("fluvo.export_threaded._show_error_panel")
    def test_refuses_a_relation_field_id(
        self, mock_panel: MagicMock, mock_conf_lib: MagicMock
    ) -> None:
        """A `<field>/id` relation column on the export_data path also aborts."""
        mock_conf_lib.return_value.get_model.return_value.fields_get.return_value = {
            "id": {"type": "integer"},
            "name": {"type": "char"},
            "parent_id": {"type": "many2one", "relation": "res.partner"},
        }
        result = _determine_export_strategy(
            "dummy.conf", "res.partner", ["name", "parent_id/id"], False
        )
        assert result == (None, None, None, False, False, False)
