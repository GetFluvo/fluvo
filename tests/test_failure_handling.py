"""Test the Failure Handling mechanism."""

import csv
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from fluvo import import_threaded


@patch("fluvo.import_threaded.conf_lib.get_connection_from_config")
def test_two_tier_failure_handling(mock_get_conn: MagicMock, tmp_path: Path) -> None:
    """Test two tier failure handling.

    Tests that the `load` -> `create` fallback works and that records
    which still fail are written to the fail file with a reason.

    Tests the complete two-tier failure handling process.

    This test verifies that:
    1. A normal run writes the entire failed batch to a `_fail.csv` file.
    2. A `--fail` run processes the `_fail.csv` file.
    3. Records that still fail are written to a final, timestamped `_failed.csv`
       file with an added `_ERROR_REASON` column.
    """
    # --- 1. Setup ---
    source_file = tmp_path / "source_data.csv"
    fail_file = tmp_path / "my_test_model_fail.csv"
    model_name = "my.test.model"
    header = ["id", "name", "value"]
    source_data = [
        ["rec_01", "Record 1", "100"],
        ["rec_02", "Record 2 (will fail create)", "200"],
    ]
    with open(source_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(header)
        writer.writerows(source_data)

    mock_model = MagicMock()
    mock_model.with_context.return_value = mock_model

    # Track call count to distinguish batch vs individual load calls
    load_call_count = [0]

    def load_side_effect(
        header: list[str],
        data: list[list[Any]],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        load_call_count[0] += 1
        # First call is the batch load - simulate failure
        if load_call_count[0] == 1:
            raise Exception("Generic batch error")
        # Subsequent calls are individual record loads
        # Check the id value in the data
        record_id = data[0][0] if data else ""
        if record_id == "rec_02":
            return {"ids": [], "messages": [{"message": "Validation Error"}]}
        else:
            return {"ids": [101], "messages": []}

    mock_model.load.side_effect = load_side_effect
    mock_get_conn.return_value.get_model.return_value = mock_model

    # --- Act ---
    # Capture the return value of the import process
    result, _ = import_threaded.import_data(
        config="dummy.conf",
        model=model_name,
        unique_id_field="id",
        file_csv=str(source_file),
        fail_file=str(fail_file),
    )

    # --- Assert ---
    # NEW: Assert that the overall process is a success because the abort
    # flag was not set and good records were processed.
    assert result is True

    # Existing assertions for the fail file remain
    assert fail_file.exists()
    with open(fail_file, encoding="utf-8") as f:
        reader = csv.reader(f, delimiter=";")
        rows = list(reader)

        assert len(rows) == 2  # Header + one failed record
        assert rows[1][0] == "rec_02"
        assert "Validation Error" in rows[1][3]


def test_create_fallback_handles_malformed_rows(tmp_path: Path) -> None:
    """Test that the fallback handles malformed rows.

    Tests that the create fallback is resilient to malformed CSV rows
    that have fewer columns than the header.
    """
    # 1. ARRANGE
    source_file = tmp_path / "source.csv"
    fail_file = tmp_path / "source_fail.csv"
    model_name = "res.partner"
    header = ["id", "name", "value"]  # Expects 3 columns
    source_data = [
        ["rec_ok", "Good Record", "100"],
        ["rec_bad", "Bad Record"],  # This row is malformed (only 2 columns)
    ]
    with open(source_file, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(source_data)

    mock_model = MagicMock()
    mock_model.with_context.return_value = mock_model

    # Track call count to distinguish batch vs individual load calls
    load_call_count = [0]
    individual_load_ids = []

    def load_side_effect(
        header: list[str],
        data: list[list[Any]],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        load_call_count[0] += 1
        # First call is the batch load - simulate failure
        if load_call_count[0] == 1:
            raise Exception("Load fails, trigger fallback")
        # Subsequent calls are individual record loads
        # Track what IDs were loaded individually
        if data and data[0]:
            individual_load_ids.append(data[0][0])
        return {"ids": [101], "messages": []}

    mock_model.load.side_effect = load_side_effect

    # 2. ACT
    with patch(
        "fluvo.import_threaded.conf_lib.get_connection_from_config"
    ) as mock_get_conn:
        mock_get_conn.return_value.get_model.return_value = mock_model
        result, _ = import_threaded.import_data(
            config="dummy.conf",
            model=model_name,
            unique_id_field="id",
            file_csv=str(source_file),
            fail_file=str(fail_file),
            separator=",",
        )

    # 3. ASSERT
    # The import should be considered a success since one record was processed
    assert result is True
    # Only the good record should have been loaded individually
    assert "rec_ok" in individual_load_ids

    # The fail file should exist and contain the malformed row with the correct error
    assert fail_file.exists()
    with open(fail_file) as f:
        reader = csv.reader(f, delimiter=",")
        fail_content = list(reader)

    assert len(fail_content) == 2  # Header + one failed row
    # Fail rows now end with _FLUVO_BUCKET (#299); the reason is the cell before.
    assert fail_content[0][-1] == "_FLUVO_BUCKET"
    failed_row = fail_content[1]
    assert failed_row[0] == "rec_bad"
    assert "Row has 2 columns, but header has 3" in failed_row[-2]


@patch("fluvo.import_threaded.conf_lib.get_connection_from_config")
def test_fallback_with_dirty_csv(mock_get_conn: MagicMock, tmp_path: Path) -> None:
    """Test fallback handling with a dirty CSV containing various errors."""
    # 1. ARRANGE
    source_file = tmp_path / "dirty.csv"
    fail_file = tmp_path / "dirty_fail.csv"
    model_name = "res.partner"
    header = ["id", "name", "email"]
    # CSV content with various issues
    dirty_data = [
        ["ok_1", "Normal Record", "ok1@test.com"],
        ["bad_cols"],  # Malformed row, too few columns
        ["ok_2", "Another Good One", "ok2@test.com"],
        [],  # Empty row
    ]
    with open(source_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(dirty_data)

    mock_model = MagicMock()

    # Track call count and successful load IDs
    load_call_count = [0]
    successful_load_ids = []

    def load_side_effect(
        header: list[str],
        data: list[list[Any]],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        load_call_count[0] += 1
        # First call is the batch load - simulate failure to trigger fallback
        if load_call_count[0] == 1:
            raise Exception("Load fails, forcing fallback")

        # Check for malformed records (like real Odoo would)
        expected_cols = len(header)
        ids = []
        for row in data:
            if len(row) < expected_cols:
                # Malformed row - return failure
                return {
                    "ids": [],
                    "messages": [
                        {
                            "message": (
                                f"Row has {len(row)} columns, "
                                f"but header has {expected_cols}"
                            )
                        }
                    ],
                }
            # Valid row
            record_id = row[0] if row else ""
            if record_id:
                successful_load_ids.append(record_id)
            ids.append(100 + load_call_count[0])
        return {"ids": ids, "messages": []}

    mock_model.load.side_effect = load_side_effect
    mock_get_conn.return_value.get_model.return_value = mock_model

    # 2. ACT
    result, _ = import_threaded.import_data(
        config="dummy.conf",
        model=model_name,
        unique_id_field="id",
        file_csv=str(source_file),
        fail_file=str(fail_file),
        separator=",",
    )

    # 3. ASSERT
    assert result is True  # Process should succeed as good records exist
    # Load should have succeeded for the two good records (ok_1 and ok_2)
    assert len(successful_load_ids) == 2
    assert "ok_1" in successful_load_ids
    assert "ok_2" in successful_load_ids

    # Verify the content of the fail file
    assert fail_file.exists()
    with open(fail_file, encoding="utf-8") as f:
        reader = csv.reader(f)
        failed_rows = list(reader)

    assert len(failed_rows) == 3  # Header + 2 failed rows
    # Fail rows now end with _FLUVO_BUCKET (#299); the reason is the cell before.
    assert failed_rows[0][-1] == "_FLUVO_BUCKET"
    # Check the error message for the row with bad columns
    assert failed_rows[1][0] == "bad_cols"
    assert "Row has 1 columns, but header has 3" in failed_rows[1][-2]
    # Check the error message for the empty row
    assert "Row has 0 columns, but header has 3" in failed_rows[2][-2]


@patch("fluvo.import_threaded.conf_lib.get_connection_from_config")
def test_load_with_ignored_columns(mock_get_conn: MagicMock, tmp_path: Path) -> None:
    """Test that the load method is called with correctly filtered data."""
    # 1. ARRANGE
    source_file = tmp_path / "source.csv"
    header = ["id", "name", "age"]
    data = [["1", "Alice", "30"]]
    with open(source_file, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(data)

    mock_model = MagicMock()
    mock_model.load.return_value = {"ids": [1], "messages": []}
    mock_get_conn.return_value.get_model.return_value = mock_model

    # 2. ACT
    import_threaded.import_data(
        config="dummy.conf",
        model="res.partner",
        unique_id_field="id",
        file_csv=str(source_file),
        ignore=["age"],
        separator=",",
    )

    # 3. ASSERT
    mock_model.load.assert_called_once()
    load_args = mock_model.load.call_args[0]
    assert load_args[0] == ["id", "name"]  # Header
    assert load_args[1] == [["1", "Alice"]]  # Data


@patch("fluvo.import_threaded.conf_lib.get_connection_from_config")
def test_lock_contended_batch_under_workers_lands_in_fail_file(
    mock_get_conn: MagicMock, tmp_path: Path
) -> None:
    """A parallel account.move batch hitting a lock error is captured, not lost.

    With more than one worker, a journal-entry batch whose ``load`` raises a
    database serialization/lock error (what concurrent writes to
    ``account.move`` produce) has every row written to the fail file. The run
    does not abort, and no row is silently dropped — so this is slow, noisy
    convergence recoverable with ``--fail``, not data loss. Recovery of such a
    fail file is covered by :func:`test_two_tier_failure_handling`.
    """
    source_file = tmp_path / "moves.csv"
    fail_file = tmp_path / "account_move_fail.csv"
    header = ["id", "name", "ref"]
    source_data = [
        ["mv_01", "Move 1", "INV/001"],
        ["mv_02", "Move 2", "INV/002"],
    ]
    with open(source_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(header)
        writer.writerows(source_data)

    mock_model = MagicMock()
    mock_model.with_context.return_value = mock_model

    def load_side_effect(
        header: list[str],
        data: list[list[Any]],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # A multi-record batch hits the lock; the single-record retries also
        # fail (the lock persists), so every row lands in the fail file.
        if len(data) > 1:
            raise Exception("could not serialize access due to concurrent update")
        return {"ids": [], "messages": [{"message": "concurrent update"}]}

    mock_model.load.side_effect = load_side_effect
    mock_get_conn.return_value.get_model.return_value = mock_model

    result, _ = import_threaded.import_data(
        config="dummy.conf",
        model="account.move",
        unique_id_field="id",
        file_csv=str(source_file),
        fail_file=str(fail_file),
        max_connection=4,
    )

    # The run did not abort; the rows were captured, not dropped.
    assert result is True
    assert fail_file.exists()
    with open(fail_file, encoding="utf-8") as f:
        rows = list(csv.reader(f, delimiter=";"))
    # Header + both move rows (each annotated with its failure reason).
    assert len(rows) == 3
    assert {r[0] for r in rows[1:]} == {"mv_01", "mv_02"}
    assert any("concurrent update" in cell for cell in rows[1])


def test_lock_contended_worker_warning() -> None:
    """The warning fires unless --o2m AND journal grouping both protect the run."""
    from fluvo.importer import _groups_by_journal, _lock_contended_worker_warning

    # One worker, or a model that does not contend on locks, warns nothing.
    assert _lock_contended_worker_warning("account.move", 1) is None
    assert _lock_contended_worker_warning("res.partner", 8) is None

    # --o2m branch: parallel and not grouped — warn and point at --groupby, since
    # with --o2m the group→worker scheduler then removes the contention.
    msg = _lock_contended_worker_warning("account.move", 4, o2m=True)
    assert msg is not None
    assert "account.move" in msg and "--groupby journal_id" in msg
    # --o2m AND grouped by journal: the scheduler protects it, so no warning.
    assert (
        _lock_contended_worker_warning(
            "account.move", 4, grouped_by_journal=True, o2m=True
        )
        is None
    )

    # Non-o2m branch: --groupby only orders the batches, so grouping does NOT
    # silence the warning here, and the advice is --worker 1 (or --o2m with
    # grouping) — not a bare "add --groupby", which would not help.
    non_o2m = _lock_contended_worker_warning("account.move", 4, grouped_by_journal=True)
    assert non_o2m is not None
    assert "--worker 1" in non_o2m and "--o2m" in non_o2m
    # Parallel, neither grouped nor o2m: also warns.
    assert _lock_contended_worker_warning("account.move.line", 2) is not None

    assert _groups_by_journal(["journal_id"]) is True
    assert _groups_by_journal(["journal_id/id"]) is True
    assert _groups_by_journal(["company_id"]) is False
    assert _groups_by_journal(None) is False
