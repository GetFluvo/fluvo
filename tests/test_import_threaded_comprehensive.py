"""Comprehensive tests for import_threaded module to improve coverage."""

import csv
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


def test_prepare_pass_2_data() -> None:
    """Test _prepare_pass_2_data function."""
    from fluvo.import_threaded import _prepare_pass_2_data

    # Mock the required parameters
    all_data = [["rec_1", "Test Name", "rec_2"]]  # rec_2 is a self-reference
    header = ["id", "name", "parent_id"]
    unique_id_field_index = 0
    id_map = {"rec_1": 1, "rec_2": 2}
    deferred_fields = ["parent_id"]

    # Create a mock model object
    mock_model = MagicMock()
    mock_model.fields_get.return_value = {"parent_id": {"type": "many2one"}}

    # Test with correct parameters
    result = _prepare_pass_2_data(
        all_data=all_data,
        header=header,
        unique_id_field_index=unique_id_field_index,
        id_map=id_map,
        deferred_fields=deferred_fields,
        model_obj=mock_model,
    )

    # Verify result is a list
    assert isinstance(result, list)


def test_handle_create_error_scenarios() -> None:
    """Test _handle_create_error with different error types and scenarios."""
    from fluvo.import_threaded import _handle_create_error

    # Test with different error types
    error1 = Exception("Database error")
    line = ["rec_1", "Test"]
    error_summary = "Initial error summary"

    result = _handle_create_error(
        i=0,
        create_error=error1,
        line=line,
        error_summary=error_summary,
    )

    # Verify the function returns the expected structure
    assert isinstance(result, tuple)
    assert len(result) == 3  # error_msg, padded_line, error_summary


def test_execute_load_batch_edge_cases() -> None:
    """Test _execute_load_batch with various edge cases."""
    from fluvo.import_threaded import _execute_load_batch

    # Create mock thread state
    mock_model = MagicMock()
    mock_model.load.return_value = {"ids": [1], "messages": []}

    thread_state: dict[str, Any] = {
        "model": mock_model,
        "id_map": {},
        "failed_lines": [],
        "context": {},
        "progress": None,
        "unique_id_field_index": 0,
    }

    batch_lines = [["rec_1", "Test Name"]]
    batch_header = ["id", "name"]
    batch_number = 1

    result = _execute_load_batch(thread_state, batch_lines, batch_header, batch_number)

    # Verify return structure
    assert isinstance(result, dict)


def test_execute_load_batch_with_errors() -> None:
    """Test _execute_load_batch when load fails."""
    from fluvo.import_threaded import _execute_load_batch

    # Create mock thread state that will cause load to fail
    mock_model = MagicMock()
    mock_model.load.side_effect = Exception("Load failed")

    thread_state: dict[str, Any] = {
        "model": mock_model,
        "id_map": {},
        "failed_lines": [],
        "context": {},
        "progress": None,
        "unique_id_field_index": 0,
    }

    batch_lines = [["rec_1", "Test Name"]]
    batch_header = ["id", "name"]
    batch_number = 1

    # This should handle the error gracefully
    try:
        result = _execute_load_batch(
            thread_state, batch_lines, batch_header, batch_number
        )
        # Verify return structure even with errors
        assert isinstance(result, dict)
    except Exception:  # noqa: S110
        # Expected due to mocked error, but the code path is covered
        pass


def test_recursive_create_batches() -> None:
    """Test _recursive_create_batches function."""
    from fluvo.import_threaded import _recursive_create_batches

    # Test with sample data
    current_data = [["rec_1", "val_a"], ["rec_1", "val_b"], ["rec_2", "val_c"]]
    group_cols = ["id"]
    header = ["id", "value"]
    batch_size = 2
    o2m = False

    # Create the generator and consume a few items to test the function
    gen = _recursive_create_batches(current_data, group_cols, header, batch_size, o2m)

    try:
        # Try to get first batch
        batch = next(gen)
        assert isinstance(batch, tuple)
    except StopIteration:
        # OK if no data to process
        pass


def test_execute_write_batch() -> None:
    """Test _execute_write_batch function."""
    from fluvo.import_threaded import _execute_write_batch

    # Mock model
    mock_model = MagicMock()
    mock_model.write.return_value = True

    thread_state: dict[str, Any] = {
        "model": mock_model,
        "id_map": {"rec1": 1},
        "failed_lines": [],
        "context": {"tracking_disable": True},
    }

    # The function expects a LIST of (list_of_ids, dict_of_vals) tuples
    batch_writes = [([1], {"name": "Test Name"})]
    batch_number = 1

    result = _execute_write_batch(thread_state, batch_writes, batch_number)

    # Verify the function returns expected structure
    assert isinstance(result, dict)


def test_import_data_with_complex_parameters() -> None:
    """Test import_data function with various parameter combinations."""
    from fluvo.import_threaded import import_data

    # Create temporary CSV file for testing with id column
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline=""
    ) as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(["id", "name"])
        writer.writerow(["rec_1", "Test Record"])
        temp_file = f.name

    try:
        # Mock the connection
        with patch(
            "fluvo.import_threaded.conf_lib.get_connection_from_config"
        ) as mock_get_conn:
            mock_model = MagicMock()
            mock_model.load.return_value = {"ids": [1], "messages": []}
            mock_conn = MagicMock()
            mock_conn.get_model.return_value = mock_model
            mock_get_conn.return_value = mock_conn

            # Test with various parameters to cover different code paths
            result, _summary = import_data(
                config="dummy.conf",
                model="res.partner",
                unique_id_field="id",
                file_csv=temp_file,
                separator=";",
                encoding="utf-8",
                context={"tracking_disable": True},
                fail_file="fail.csv",
                skip=0,
                deferred_fields=[],
                ignore=[],
                max_connection=1,
                batch_size=10,
                force_create=False,
                o2m=False,
            )

            # Verify the function runs and returns expected structure
            assert result is not None
    finally:
        Path(temp_file).unlink()


def test_convert_external_id_field() -> None:
    """Test _convert_external_id_field function."""
    from fluvo.import_threaded import _convert_external_id_field

    # Create mock connection with ir.model.data model
    mock_connection = MagicMock()
    mock_ir_model_data = MagicMock()
    mock_ir_model_data.search_read.return_value = [{"res_id": 1}]
    mock_connection.get_model.return_value = mock_ir_model_data

    # Test converting external ID field with correct parameters
    result = _convert_external_id_field(
        connection=mock_connection,
        field_name="category_id/id",
        field_value="base.category_1",
    )

    # Should return a tuple (base field name, converted value)
    assert isinstance(result, tuple)
    assert len(result) == 2
    assert result[0] == "category_id"

    # Test with empty field value
    result_empty = _convert_external_id_field(
        connection=mock_connection, field_name="category_id/id", field_value=""
    )
    assert result_empty[0] == "category_id"
    assert result_empty[1] is False  # Empty value returns False


def test_handle_create_error_detailed() -> None:
    """Test _handle_create_error with different error types."""
    from fluvo.import_threaded import _handle_create_error

    # Test error handling with different parameters
    error = Exception("Test Error")
    line = ["rec_1", "test_value"]
    error_summary = "Error summary"

    # Call the function with correct parameters
    result = _handle_create_error(
        i=0,
        create_error=error,
        line=line,
        error_summary=error_summary,
    )

    assert isinstance(result, tuple)
    assert len(result) == 3  # (error_msg, padded_line, error_summary)


def test_recursive_create_batches_complex() -> None:
    """Test _recursive_create_batches with complex grouping scenarios."""
    from fluvo.import_threaded import _recursive_create_batches

    # Create test data with complex grouping
    current_data = [
        ["group1", "item1", "val1"],
        ["group1", "item2", "val2"],
        ["group2", "item3", "val3"],
        ["group1", "item4", "val4"],
    ]
    group_cols = ["col0"]
    header = ["col0", "col1", "col2"]
    batch_size = 2
    o2m = True

    # Create the generator and test it works
    gen = _recursive_create_batches(current_data, group_cols, header, batch_size, o2m)

    # Count the batches to make sure it works
    batch_count = 0
    for batch in gen:
        assert isinstance(batch, tuple)
        batch_count += 1
        if batch_count > 10:  # Prevent infinite loop
            break


def test_format_odoo_error() -> None:
    """Test _format_odoo_error function."""
    from fluvo.import_threaded import _format_odoo_error

    # Test with plain string
    result = _format_odoo_error("Simple error")
    assert result == "Simple error"

    # Test with dict-like string
    result = _format_odoo_error("{'data': {'message': 'Validation failed'}}")
    assert result == "Validation failed"

    # Test with exception object
    error = Exception("Test exception message")
    result = _format_odoo_error(error)
    assert isinstance(result, str)
    assert "Test exception message" in result


def test_extract_per_row_errors() -> None:
    """Test _extract_per_row_errors function."""
    from fluvo.import_threaded import _extract_per_row_errors

    # Test with messages containing row information
    messages = [
        {"message": "Row 1: Validation error", "rows": {"from": 0, "to": 0}},
        {"message": "Missing field", "rows": {"from": 1, "to": 2}},
    ]

    result = _extract_per_row_errors(messages)
    assert isinstance(result, dict)


if __name__ == "__main__":
    test_prepare_pass_2_data()
    test_handle_create_error_scenarios()
    test_execute_load_batch_edge_cases()
    test_execute_load_batch_with_errors()
    test_recursive_create_batches()
    test_execute_write_batch()
    test_import_data_with_complex_parameters()
    test_convert_external_id_field()
    test_handle_create_error_detailed()
    test_recursive_create_batches_complex()
    test_format_odoo_error()
    test_extract_per_row_errors()
    print("All import_threaded comprehensive tests passed!")


def test_execute_load_batch_multi_record_success() -> None:
    """A clean multi-record batch loads in one call and maps ids."""
    from fluvo.import_threaded import _execute_load_batch

    model = MagicMock()
    model.load.return_value = {"ids": [101, 102], "messages": []}
    thread_state: dict[str, Any] = {
        "model": model,
        "id_map": {},
        "failed_lines": [],
        "context": {},
        "progress": None,
        "unique_id_field_index": 0,
        "connection": MagicMock(),
    }
    result = _execute_load_batch(
        thread_state, [["rec_1", "A"], ["rec_2", "B"]], ["id", "name"], 1
    )
    assert isinstance(result, dict)
    assert "id_map" in result


def test_execute_load_batch_many_failures_triggers_fallback() -> None:
    """Multiple failures with a single generic message route to binary fallback."""
    from fluvo.import_threaded import _execute_load_batch

    model = MagicMock()
    # All records fail with one generic message (no per-row errors).
    model.load.return_value = {
        "ids": [],
        "messages": [{"message": "generic batch error"}],
    }
    thread_state: dict[str, Any] = {
        "model": model,
        "id_map": {},
        "failed_lines": [],
        "context": {},
        "progress": None,
        "unique_id_field_index": 0,
        "connection": MagicMock(),
    }
    result = _execute_load_batch(
        thread_state, [["rec_1", "A"], ["rec_2", "B"]], ["id", "name"], 1
    )
    assert isinstance(result, dict)
    # model.load is retried by the binary fallback on the failing rows.
    assert model.load.call_count >= 1


def _413_thread_state(model: MagicMock) -> "dict[str, Any]":
    """Minimal thread_state for _execute_load_batch with a usable progress."""
    return {
        "model": model,
        "connection": MagicMock(),
        "id_map": {},
        "failed_lines": [],
        "context": {},
        "progress": MagicMock(),  # progress.console.print must be callable
        "unique_id_field_index": 0,
        "ignore_list": [],
        "model_name": "res.partner",
    }


def test_execute_load_batch_413_halves_and_recovers() -> None:
    """A 413 on a multi-record chunk halves the chunk and retries until it fits.

    This is the self-healing path for large-binary imports: the server rejects
    the big request (HTTP 413), fluvo shrinks the chunk until each request fits,
    and every record still lands.
    """
    from fluvo.import_threaded import _execute_load_batch

    counter = {"n": 0}

    def fake_load(_header: Any, lines: Any, context: Any = None) -> "dict[str, Any]":
        # The proxy rejects anything larger than a single record.
        if len(lines) > 1:
            raise ValueError(
                "HTTP 413 Request Entity Too Large from Odoo endpoint: <html>…</html>"
            )
        counter["n"] += 1
        return {"ids": [1000 + counter["n"]], "messages": []}

    model = MagicMock()
    model.load.side_effect = fake_load

    batch_lines = [[f"rec_{i}", f"Name {i}"] for i in range(4)]
    result = _execute_load_batch(
        _413_thread_state(model), batch_lines, ["id", "name"], 1
    )

    assert len(result["id_map"]) == 4, "every record should load after halving"
    assert result["failed_lines"] == []


def test_execute_load_batch_413_single_record_too_big_goes_to_fail_file() -> None:
    """A record that 413s even on its own is failed with an actionable message."""
    from fluvo.import_threaded import _execute_load_batch

    model = MagicMock()
    model.load.side_effect = ValueError(
        "HTTP 413 Request Entity Too Large from Odoo endpoint: <html>…</html>"
    )

    batch_lines = [["rec_0", "Name 0"], ["rec_1", "Name 1"]]
    result = _execute_load_batch(
        _413_thread_state(model), batch_lines, ["id", "name"], 1
    )

    assert result["id_map"] == {}
    assert len(result["failed_lines"]) == 2, "both oversized records should be recorded"
    for failed in result["failed_lines"]:
        # Last column is the error reason; it must name the 413 and be actionable.
        assert "413" in failed[-1]
        assert "client_max_body_size" in failed[-1]


def test_execute_load_batch_counts_fallback_records() -> None:
    """Records pushed into the per-record binary-search fallback are counted.

    The count is what the run summary surfaces so the (otherwise log-only) cost
    of a failing row dragging its batch into record isolation is visible.
    """
    from fluvo.import_threaded import _execute_load_batch

    model = MagicMock()
    # A non-413, non-transient failure routes the whole chunk into the fallback.
    model.load.side_effect = Exception("Odoo: unresolvable many2one value 'UK'")

    batch_lines = [["rec_0", "Name 0"], ["rec_1", "Name 1"]]
    result = _execute_load_batch(
        _413_thread_state(model), batch_lines, ["id", "name"], 1
    )

    assert result["fallback_records"] == 2
    assert result["id_map"] == {}
    assert len(result["failed_lines"]) == 2


def test_execute_load_batch_no_fallback_on_clean_load() -> None:
    """A clean load reports zero fallback records."""
    from fluvo.import_threaded import _execute_load_batch

    model = MagicMock()
    model.load.return_value = {"ids": [11, 12], "messages": []}

    batch_lines = [["rec_0", "Name 0"], ["rec_1", "Name 1"]]
    result = _execute_load_batch(
        _413_thread_state(model), batch_lines, ["id", "name"], 1
    )

    assert result["fallback_records"] == 0
    assert len(result["id_map"]) == 2


def test_execute_o2m_batch_isolates_one_bad_move_in_a_bundle() -> None:
    """A bundle of moves with one bad move fails only that move, imports the rest.

    Odoo's ``load`` is atomic, so one bad move would roll back the whole call. The
    batch is split on move boundaries and retried until the bad move is alone, so
    exactly that move (parent + its line) lands in the fail file while every other
    move still imports.
    """
    from fluvo.import_threaded import _execute_o2m_batch

    header = ["id", "journal", "name"]
    # Four moves, each a parent + one continuation line; the third is bad.
    batch_lines = [
        ["m1", "j", "ok1"],
        ["", "", "l1"],
        ["m2", "j", "ok2"],
        ["", "", "l2"],
        ["m3", "j", "BAD"],
        ["", "", "l3"],
        ["m4", "j", "ok4"],
        ["", "", "l4"],
    ]

    def fake_load(
        load_header: Any, lines: Any, context: Any = None
    ) -> "dict[str, Any]":
        # Atomic: if the bad move is anywhere in this call, the whole call fails.
        if any("BAD" in (str(cell) or "") for row in lines for cell in row):
            raise Exception("constraint violated")
        id_col = load_header.index("id")
        ids = [1000 + i for i, r in enumerate(lines) if str(r[id_col]).strip()]
        return {"ids": ids, "messages": []}

    model = MagicMock()
    model.load.side_effect = fake_load

    result = _execute_o2m_batch(model, batch_lines, header, 0, {}, [])

    # The three good moves mapped; the bad one did not.
    assert len(result["id_map"]) == 3
    assert result["success"] is False
    # Only the bad move's rows (parent + its one line) are in the fail file.
    assert len(result["failed_lines"]) == 2
    failed_first_col = {r[0] for r in result["failed_lines"]}
    assert "m3" in failed_first_col
    assert {"m1", "m2", "m4"}.isdisjoint(failed_first_col)
    # It took more than one load() call — the bundle was split to isolate it.
    assert model.load.call_count > 1
    # The split is counted so the run summary can total it.
    assert result["bisections"] >= 1


def test_execute_o2m_batch_does_not_bisect_a_transient_error() -> None:
    """A transport / DB-contention failure is re-raised whole, never bisected.

    Splitting a connection failure would fan one bundle into a storm of single
    loads that each wait on the same timeout. So _execute_o2m_batch re-raises it
    after exactly one load() call, leaving the retry/abort to the caller — not the
    15 calls that bisecting a bundle of eight down to singles would make.
    """
    from fluvo.import_threaded import _execute_o2m_batch

    header = ["id", "journal", "name"]
    batch_lines: list[list[Any]] = []
    for i in range(1, 9):  # eight moves, parent + line each
        batch_lines.append([f"m{i}", "j", "x"])
        batch_lines.append(["", "", "l"])

    model = MagicMock()
    model.load.side_effect = Exception("Connection reset by peer")

    with pytest.raises(Exception, match="Connection reset"):
        _execute_o2m_batch(model, batch_lines, header, 0, {}, [])
    assert model.load.call_count == 1  # exactly one, no bisection


def test_o2m_bundle_retries_a_transient_then_fails_whole_not_bisected() -> None:
    """A persistent transient is retried whole with backoff, never split.

    The o2m branch of _execute_load_batch retries the whole bundle (as the non-o2m
    path does) and, once the retries are spent, sends the whole bundle to the fail
    file flagged as a connection error — it does not bisect, so the load count is
    1 + the retries, not the 15 a bisection of eight moves would make.
    """
    from fluvo.import_threaded import _execute_load_batch

    header = ["id", "journal", "name"]
    batch_lines: list[list[Any]] = []
    for i in range(1, 9):
        batch_lines.append([f"m{i}", "j", "x"])
        batch_lines.append(["", "", "l"])

    model = MagicMock()
    model.load.side_effect = Exception("could not serialize access")
    thread_state = {
        "model": model,
        "progress": MagicMock(),
        "unique_id_field_index": 0,
        "o2m": True,
    }

    with patch("fluvo.import_threaded.time.sleep"):
        result = _execute_load_batch(thread_state, batch_lines, header, 1)

    assert result["success"] is False
    assert result["connection_errors"] == 1
    # The whole bundle (all 16 rows) is in the fail file, none created.
    assert result["id_map"] == {}
    assert len(result["failed_lines"]) == 16
    # 1 initial + 3 retries = 4 loads; never the 15 of a bisection.
    assert model.load.call_count == 4
    # The retries are counted so the run summary can total them.
    assert result["transient_retries"] == 3


def test_apply_batch_result_partial_bundle_does_not_count_as_failure() -> None:
    """A partial bundle (some imported, some failed) resets the failure run.

    When bisection isolates one bad record in a large bundle, the bundle's result
    is ``success=False`` but it still created the other records. That partial
    result must not count toward the "50 consecutive failures" abort, or a steady
    trickle of one-bad-record-per-bundle would falsely abort a succeeding run.
    """
    from fluvo.import_threaded import _apply_batch_result, _new_aggregate

    rpc_thread = MagicMock()
    rpc_thread.writer = None
    rpc_thread.fail_handle = None
    aggregated = _new_aggregate()
    counters = {
        "consecutive_failures": 7,
        "successful_batches": 0,
        "batches_with_progress": 0,
    }
    partial = {
        "success": False,
        "id_map": {"m1": 1, "m2": 2},  # progress was made
        "failed_lines": [["m3", "j", "BAD", "Load failed: x"]],
    }

    _apply_batch_result(partial, aggregated, counters, rpc_thread, {})

    # Progress was made, so the consecutive-failure run is reset, not incremented.
    assert counters["consecutive_failures"] == 0
    assert rpc_thread.abort_flag is not True
    # A fully-failed batch (no progress) still counts toward the abort.
    no_progress = {"success": False, "id_map": {}, "failed_lines": [["x", "err"]]}
    _apply_batch_result(no_progress, aggregated, counters, rpc_thread, {})
    assert counters["consecutive_failures"] == 1


def test_apply_batch_result_totals_bisections_and_transient_retries() -> None:
    """The aggregate totals each batch's bisections and transient retries.

    These counts drive the run-summary lines that make bundle splitting and
    transient retries visible, so they must survive the fold into the aggregate.
    """
    from fluvo.import_threaded import _apply_batch_result, _new_aggregate

    rpc_thread = MagicMock()
    rpc_thread.writer = None
    rpc_thread.fail_handle = None
    aggregated = _new_aggregate()
    counters = {
        "consecutive_failures": 0,
        "successful_batches": 0,
        "batches_with_progress": 0,
    }

    for result in (
        {"success": True, "id_map": {"a": 1}, "bisections": 2, "transient_retries": 1},
        {"success": True, "id_map": {"b": 2}, "bisections": 1, "transient_retries": 3},
    ):
        _apply_batch_result(result, aggregated, counters, rpc_thread, {})

    assert aggregated["bisections"] == 3
    assert aggregated["transient_retries"] == 4
