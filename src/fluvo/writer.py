"""Main writer module.

This module contains the high-level logic for orchestrating the 'write' process.
"""

import csv
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel

from . import write_threaded
from .lib.core import InputError
from .logging_config import log


def _read_data_file(
    file_path: str, separator: str, encoding: str
) -> tuple[list[str], list[list[Any]]]:
    """Reads a CSV file and returns its header and data.

    This function reads the specified CSV file, validates that it contains an 'id'
    column, and returns the header and data rows. It handles potential BOM
    characters at the start of the file.

    A completely empty file returns ``([], [])`` — there is simply nothing to
    write, which is not an error. The genuine problems — the file is missing,
    cannot be read, or has no ``id`` column — raise :class:`InputError` so the
    caller can report the failure instead of treating it as an empty no-op
    (ops-odoo follow-up to finding C).

    Args:
        file_path: The full path to the CSV file.
        separator: The delimiter character used in the CSV file.
        encoding: The file encoding to use when reading.

    Returns:
        tuple[list[str], list[list[Any]]]: The header columns and the data rows.
        ``([], [])`` only when the file is completely empty.

    Raises:
        InputError: The file is not found, cannot be read, or has no ``id``
            column.
    """
    log.info(f"Reading data from file: {file_path}")
    try:
        with open(file_path, encoding=encoding, newline="") as f:
            reader = csv.reader(f, delimiter=separator)
            try:
                # Read and clean the header in one step
                raw_header = next(reader)
            except StopIteration:
                # A completely empty file: nothing to write, not an error.
                return [], []
            header = [h.strip() for h in raw_header]
            data = [row for row in reader]
    except FileNotFoundError as exc:
        raise InputError(f"Source file not found: {file_path}") from exc
    except Exception as exc:
        raise InputError(f"Failed to read file {file_path}: {exc}") from exc

    # The single, definitive check for the 'id' column (raised outside the read
    # so it is not re-wrapped as a generic read error).
    if "id" not in header:
        raise InputError(
            f"Source file '{file_path}' for writing must contain an 'id' column."
        )
    return header, data


def run_write(
    config: str | dict[str, Any],
    filename: str,
    model: str,
    fail: bool,
    **kwargs: Any,
) -> bool:
    """Orchestrates the entire batch write process from a CSV file.

    This function serves as the main entry point for the 'write' command. It
    handles the `--fail` mode logic, reads the source data file, and delegates
    the core multi-threaded write operations to the `write_threaded` module.

    Args:
        config: Path to the connection configuration file, or a resolved
            connection dict (a registry entry).
        filename: Path to the source CSV file containing records to update.
        model: The Odoo model to write data to.
        fail: If True, runs in fail mode, retrying records from the
              corresponding `_write_fail.csv` file.
        **kwargs: A dictionary of additional keyword arguments passed from the
                  CLI, such as 'separator', 'encoding', 'worker', 'batch_size',
                  and 'context'.

    Returns:
        bool: True if the write completed with no failed records (an empty source
        or a no-op `--fail` run counts as success); False if the write was aborted
        or left failed records, so the caller — the CLI or a flow step — can
        signal the failure instead of reporting the write as done.
    """
    log.info("Starting data write process from file...")

    source_file = filename

    if fail:
        model_filename = model.replace(".", "_")
        fail_file_path = Path(filename).parent / f"{model_filename}_write_fail.csv"

        file_has_records = False
        if fail_file_path.exists():
            with open(fail_file_path, encoding="utf-8") as f:
                reader = csv.reader(f)
                try:
                    next(reader)  # Skip header
                    next(reader)  # Check for first data row
                    file_has_records = True
                except StopIteration:
                    pass

        if not file_has_records:
            console = Console()
            console.print(
                Panel(
                    f"No records found in '{fail_file_path}'. Nothing to retry.",
                    title="[bold green]No Recovery Needed[/bold green]",
                    border_style="green",
                )
            )
            return True

        log.info(f"Running in --fail mode. Retrying records from: {fail_file_path}")
        source_file = str(fail_file_path)

    try:
        header, data = _read_data_file(
            source_file,
            kwargs.get("separator", ";"),
            kwargs.get("encoding", "utf-8"),
        )
    except InputError as exc:
        # A missing path, an unreadable file, or a file with no 'id' column is a
        # real failure — not an empty no-op — so the CLI exits non-zero and a
        # flow step is not reported as done (ops-odoo follow-up to finding C).
        log.error(str(exc))
        Console().print(
            Panel(
                str(exc),
                title="[bold red]Write Failed[/bold red]",
                border_style="red",
            )
        )
        return False

    if not data:
        log.warning("No data rows found in the source file. Nothing to write.")
        return True

    model_filename = model.replace(".", "_")
    # Always use the same fail file name so it gets overwritten instead of
    # accumulating timestamped copies (#182)
    fail_output_file = Path(filename).parent / f"{model_filename}_write_fail.csv"

    log.info(f"Target model: {model}")
    log.info(
        f"Workers: {kwargs.get('worker', 1)}, Batch Size: "
        f"{kwargs.get('batch_size', 1000)}"
    )
    log.info(f"Failed records will be saved to: {fail_output_file}")

    success = write_threaded.write_data(
        config_file=config,
        model=model,
        header=header,
        data=data,
        fail_file=str(fail_output_file),
        is_fail_run=fail,
        max_connection=kwargs.get("worker", 1),
        batch_size=kwargs.get("batch_size", 1000),
        context=kwargs.get("context"),
    )

    if success:
        console = Console()
        console.print(
            Panel(
                f"Write process for model [bold]{model}[/bold] finished successfully.",
                title="[bold green]Write Complete[/bold green]",
                border_style="green",
            )
        )
    else:
        console = Console()
        console.print(
            Panel(
                "The write process was aborted or failed. "
                "Please check the logs and the failed file for details.",
                title="[bold red]Write Failed[/bold red]",
                border_style="red",
            )
        )
    return success
