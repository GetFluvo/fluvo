"""Write thread.

This module contains the low-level, multi-threaded logic for performing
batch 'write' operations on an Odoo instance.
"""

import concurrent.futures
import csv
import sys
from collections import defaultdict
from time import time
from typing import Any

import httpx
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
)

from .lib import conf_lib, immutable
from .lib.core import FluvoError
from .lib.internal.rpc_thread import RpcThread
from .lib.internal.tools import batch  # FIX: Add missing import
from .logging_config import log, suppress_console_handler

try:
    csv.field_size_limit(sys.maxsize)
except OverflowError:
    csv.field_size_limit(2**30)


class RPCThreadWrite(RpcThread):
    """RPC Write Thread for handling batch updates."""

    def __init__(
        self,
        max_connection: int,
        model: Any,
        header: list[str],
        writer: Any | None = None,
        context: dict[str, Any] | None = None,
        progress: Progress | None = None,
        task_id: TaskID | None = None,
    ) -> None:
        """Initializes the write thread handler."""
        super().__init__(max_connection)
        self.model = model
        self.header = header
        self.writer = writer
        self.context = context or {}
        self.progress = progress
        self.task_id = task_id
        self.abort_flag = False

    def _group_updates(
        self, lines: list[list[Any]], id_index: int
    ) -> tuple[dict[frozenset[tuple[str, Any]], list[int]], int]:
        """Group rows with identical values by their database id.

        A row whose ``id`` is not a database id (an integer) is routed to the
        fail file on its own, with a clear reason, instead of a bare
        ``int()`` error aborting the whole batch (ops-odoo finding B).

        Args:
            lines: The batch's rows.
            id_index: The position of the ``id`` column in the header.

        Returns:
            tuple[dict[frozenset[tuple[str, Any]], list[int]], int]: the grouped
            updates (shared value-set -> database ids) and the count of rows
            refused for a non-integer id.
        """
        grouped_updates: dict[frozenset[tuple[str, Any]], list[int]] = defaultdict(list)
        bad_ids = 0
        for row in lines:
            raw_id = row[id_index]
            try:
                record_id = int(raw_id)
            except (ValueError, TypeError):
                reason = (
                    f"'id' must be a database id (an integer), got '{raw_id}'. "
                    "write identifies records by database id; use the '.id' / "
                    "'<field>/.id' columns, or import to resolve an external id."
                )
                log.error(f"Skipping row with id '{raw_id}': {reason}")
                bad_ids += 1
                if self.writer:
                    self.writer.writerow([raw_id, reason])
                continue
            values_dict = {
                self.header[i]: val
                for i, val in enumerate(row)
                if self.header[i] != "id"
            }
            grouped_updates[frozenset(values_dict.items())].append(record_id)
        return grouped_updates, bad_ids

    def _execute_batch(self, lines: list[list[Any]], num: Any) -> dict[str, Any]:
        """Executes the write operation for a single batch of records."""
        if self.abort_flag:
            return {
                "processed": 0,
                "success": 0,
                "failed": 0,
                "error_summary": "Aborted",
            }

        start_time = time()
        summary: dict[str, Any] = {
            "processed": len(lines),
            "success": 0,
            "failed": 0,
        }
        error_summary = None

        try:
            id_index = self.header.index("id")
            grouped_updates, bad_ids = self._group_updates(lines, id_index)
            summary["failed"] += bad_ids

            log.debug(
                f"Batch {num}: Grouped {len(lines)} updates into "
                f"{len(grouped_updates)} RPC calls."
            )

            for dict_items, record_ids in grouped_updates.items():
                values_to_write = dict(dict_items)
                try:
                    self.model.write(record_ids, values_to_write)
                    log.debug(
                        f"Successfully updated {len(record_ids)} "
                        f"records with: {values_to_write}"
                    )
                    summary["success"] += len(record_ids)
                except httpx.DecodingError:
                    error_summary = (
                        "Server returned invalid (non-JSON) response."
                        "Likely a proxy timeout."
                    )
                    log.error(f"Failed to process batch {num}. {error_summary}")
                    summary["failed"] += len(record_ids)
                except Exception as e:
                    error_summary = str(e)
                    log.error(f"Failed to update records {record_ids}: {error_summary}")
                    summary["failed"] += len(record_ids)
                    if self.writer:
                        for record_id in record_ids:
                            self.writer.writerow([record_id, error_summary])

        except Exception as e:
            error_summary = str(e)
            log.error(
                f"Batch {num} failed with an unexpected error: {e}",
                exc_info=True,
            )
            summary["failed"] = len(lines)

        log.info(
            f"Time for batch {num}: {time() - start_time:.2f}s. "
            f"Success: {summary['success']}, Failed: {summary['failed']}"
        )
        summary["error_summary"] = error_summary
        return summary

    def launch_batch(self, data_lines: list[list[Any]], batch_number: int) -> None:
        """Submits a batch of data lines to be written by a worker thread."""
        if self.abort_flag:
            return
        self.spawn_thread(self._execute_batch, [data_lines, batch_number])

    def wait(self) -> None:
        """Waits for tasks and updates the progress bar upon completion."""
        if not self.progress or self.task_id is None:
            super().wait()
            return

        shutdown_called = False
        for future in concurrent.futures.as_completed(self.futures):
            if self.abort_flag:
                if not shutdown_called:
                    self.executor.shutdown(wait=True, cancel_futures=True)
                    shutdown_called = True
                break
            try:
                result = future.result()
                if self.progress:
                    error_summary = result.get("error_summary")
                    if error_summary and len(error_summary) > 70:
                        error_summary = error_summary[:67] + "..."

                    self.progress.update(
                        self.task_id,
                        advance=result.get("processed", 0),
                        last_error=f"Last Error: {error_summary}"
                        if error_summary
                        else "",
                    )
            except Exception as e:
                log.error(f"A worker thread failed unexpectedly: {e}", exc_info=True)

        if not shutdown_called:
            self.executor.shutdown(wait=True)


def write_data(
    config_file: str | dict[str, Any],
    model: str,
    header: list[str],
    data: list[list[Any]],
    fail_file: str,
    max_connection: int = 1,
    batch_size: int = 1000,
    is_fail_run: bool = False,
    context: dict[str, Any] | None = None,
    ignore: list[str] | None = None,
    check: bool = False,
) -> bool:
    """Orchestrates the entire threaded write process.

    Args:
        config_file: Path to the connection configuration file, or a
            resolved connection dict (a registry entry).
        model: The Odoo model to write data to.
        header: A list of strings for the header row.
        data: A list of lists representing the data rows.
        fail_file: Path to write failed records to.
        max_connection: The number of simultaneous connections to use.
        batch_size: The number of records to process in each batch.
        context: A dictionary for the Odoo context.
        ignore: A list of column names to ignore during the write.
        check: If True, enables additional checks (currently a placeholder).
        is_fail_run: If True, indicates a run to re-process failed records.

    Returns:
        True if the write process completed without any failed records,
        False otherwise.
    """
    try:
        connection = (
            conf_lib.get_connection_from_dict(config_file)
            if isinstance(config_file, dict)
            else conf_lib.get_connection_from_config(config_file)
        )
        model_obj = connection.get_model(model)
    except Exception as e:
        log.error(f"Failed to connect to Odoo: {e}")
        return False

    # Immutable-record guard (#413 review item 1). `write` is a second write
    # path: a plain `write` to a posted move's fields mutates it (and un-posts
    # it on 18/19) just as `load` would, so the same rule registry applies here.
    try:
        data, guarded_rows = _guard_write(connection, model, header, data)
    except FluvoError as e:
        log.error(f"Immutable-record check failed; nothing written. {e}")
        return False

    fail_file_writer, fail_file_handle = _open_write_fail_file(
        fail_file, header, guarded_rows
    )
    if fail_file and fail_file_handle is None:
        return False

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}", justify="right"),
        BarColumn(bar_width=None),
        "[progress.percentage]{task.percentage:>3.0f}%",
        TextColumn("•"),
        TextColumn("[green]{task.completed} of {task.total} records"),
        TextColumn("•"),
        TimeRemainingColumn(),
        TextColumn("[bold red]{task.fields[last_error]}", justify="left"),
    )

    rpc_thread = None
    total_failed = 0
    try:
        with suppress_console_handler(), progress:
            task_id = progress.add_task(
                f"Writing to [bold]{model}[/bold]",
                total=len(data),
                last_error="",
            )
            rpc_thread = RPCThreadWrite(
                max_connection,
                model_obj,
                header,
                fail_file_writer,
                context,
                progress,
                task_id,
            )
            for i, lines_batch in enumerate(batch(data, batch_size)):
                rpc_thread.launch_batch(list(lines_batch), i)

            rpc_thread.wait()

    except KeyboardInterrupt:  # pragma: no cover
        log.warning("\nProcess interrupted by user. Shutting down workers...")
        if rpc_thread:
            rpc_thread.abort_flag = True
            rpc_thread.executor.shutdown(wait=True, cancel_futures=True)
        log.error("Write process aborted.")
        return False
    finally:
        if fail_file_handle:
            fail_file_handle.close()
        if rpc_thread:
            rpc_thread.executor.shutdown(wait=True)

    if rpc_thread and rpc_thread.futures:
        total_failed = sum(
            f.result().get("failed", 0)
            for f in rpc_thread.futures
            if f.done() and not f.cancelled()
        )

    # Rows refused by the guard are failures too (written to the fail file
    # above): a write that skipped posted moves must not report success.
    _log_guarded(model, guarded_rows)
    return total_failed == 0 and not guarded_rows


def _open_write_fail_file(
    fail_file: str, header: list[str], guarded_rows: list[tuple[list[Any], str]]
) -> tuple[Any | None, Any | None]:
    """Open the write fail file and write any guard-refused rows up front.

    Args:
        fail_file: The fail-file path (falsy to skip).
        header: The source column names.
        guarded_rows: ``(row, reason)`` pairs the guard refused.

    Returns:
        tuple[Any | None, Any | None]: ``(writer, handle)``; ``(None, None)``
        when no fail file is wanted, and ``(None, None)`` on an open error so
        the caller can abort.
    """
    if not fail_file:
        return None, None
    try:
        handle = open(fail_file, "w", newline="", encoding="utf-8")
        writer = csv.writer(handle, delimiter=",", quoting=csv.QUOTE_ALL)
        writer.writerow(["id", "_ERROR_REASON"])
        _write_guarded_rows(writer, header, guarded_rows)
        return writer, handle
    except OSError as e:
        log.error(f"Could not open fail file for writing: {fail_file}. Error: {e}")
        return None, None


def _log_guarded(model: str, guarded_rows: list[tuple[list[Any], str]]) -> None:
    """Warn about rows the immutable guard refused, grouped by reason."""
    if not guarded_rows:
        return
    by_reason: dict[str, int] = {}
    for _row, reason in guarded_rows:
        by_reason[reason] = by_reason.get(reason, 0) + 1
    log.warning(
        f"{len(guarded_rows)} row(s) targeted an already posted/cancelled "
        f"'{model}' and were refused before any write: {by_reason}."
    )


def _guard_write(
    connection: Any, model: str, header: list[str], data: list[list[Any]]
) -> tuple[list[list[Any]], list[tuple[list[Any], str]]]:
    """Refuse writes onto posted/cancelled records before any write (#413).

    The write path identifies records by database id in the ``id`` column, so
    the guard is told the id column holds database ids.

    Args:
        connection: An Odoo connection.
        model: The target model.
        header: The source column names.
        data: The source rows.

    Returns:
        tuple[list[list[Any]], list[tuple[list[Any], str]]]: ``(kept, guarded)``
        — rows safe to write, and ``(row, reason)`` pairs refused (which raises
        ``SourceReadError`` if target state cannot be read). A no-op
        ``(data, [])`` for an unguarded model.
    """
    if not data or immutable.rule_for(model) is None:
        return data, []
    return immutable.guard_rows(connection, model, header, data, "id", id_is_dbid=True)


def _write_guarded_rows(
    writer: Any, header: list[str], guarded_rows: list[tuple[list[Any], str]]
) -> None:
    """Write guard-refused rows to the write fail file as ``id, reason``.

    Args:
        writer: The fail-file csv writer (header ``id,_ERROR_REASON``).
        header: The source column names.
        guarded_rows: ``(row, reason)`` pairs the guard refused.
    """
    if not guarded_rows or "id" not in header:
        return
    idx = header.index("id")
    for row, reason in guarded_rows:
        writer.writerow([row[idx] if idx < len(row) else "", reason])
