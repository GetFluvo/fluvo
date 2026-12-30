"""Main importer module.

This module contains the high-level logic for orchestrating the import process.
It handles file I/O, pre-flight checks, and the delegation of the core
import tasks to the multi-threaded `import_threaded` module.
"""

import csv
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, cast

import polars as pl
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress

from . import import_threaded
from .enums import PreflightMode
from .lib import buckets, cache, conf_lib, preflight, relational_import, sort
from .lib.internal.ui import _show_error_panel
from .logging_config import log, suppress_console_handler


def _count_lines(filepath: str) -> int:
    """Counts the number of lines in a file, returning 0 if it doesn't exist."""
    try:
        with open(filepath, encoding="utf-8") as f:
            return sum(1 for _ in f)
    except FileNotFoundError:
        return 0


def _count_csv_records(
    filepath: str, separator: str = ",", encoding: str = "utf-8"
) -> int:
    """Counts data records (rows minus header) in a CSV file.

    Unlike :func:`_count_lines`, this parses the CSV so a quoted field that
    contains hard newlines — common in Odoo error messages written to the fail
    file (``csv.QUOTE_ALL``) — counts as a single record, not one per physical
    line. Returns 0 if the file is missing or has only a header.

    Args:
        filepath: Path to the CSV file.
        separator: Field delimiter (row boundaries are quote-aware regardless,
            so this only affects within-row field splitting).
        encoding: File encoding.

    Returns:
        int: Number of data records, excluding the header row.
    """
    try:
        with open(filepath, newline="", encoding=encoding) as f:
            reader = csv.reader(f, delimiter=separator)
            return max(sum(1 for _ in reader) - 1, 0)
    except FileNotFoundError:
        return 0


def _count_fail_records(
    filepath: str, separator: str, encoding: str, o2m: bool
) -> tuple[int, int]:
    """Count fail-file failures in one unit: ``(records, line_rows)``.

    The end-of-import panel reports ``succeeded`` as records (``len(id_map)``,
    one id per parent), so ``failed`` must be records too or the two mix units.
    Outside ``--o2m`` every data row is a record. In ``--o2m`` mode a record is a
    parent row (non-empty ``id``); the continuation line rows (empty ``id``) that
    land in the fail file alongside a failed move are counted separately, so a
    failed group's line rows cannot inflate the failure count past its moves.

    Args:
        filepath: Path to the fail file (same layout as the input, plus a
            trailing reason column).
        separator: Field delimiter (row boundaries stay quote-aware).
        encoding: File encoding.
        o2m: Whether this was a one-to-many load.

    Returns:
        tuple[int, int]: ``(failed_records, failed_line_rows)``. Outside o2m (or
        when the file has no ``id`` column) ``failed_line_rows`` is 0 and
        ``failed_records`` is the data-row count.
    """
    try:
        with open(filepath, newline="", encoding=encoding) as f:
            rows = list(csv.reader(f, delimiter=separator))
    except FileNotFoundError:
        return 0, 0
    if len(rows) <= 1:
        return 0, 0
    header, data = rows[0], rows[1:]
    if not (o2m and "id" in header):
        return len(data), 0
    id_index = header.index("id")
    parents = sum(1 for r in data if len(r) > id_index and str(r[id_index]).strip())
    return parents, len(data) - parents


def _infer_model_from_filename(filename: str) -> str | None:
    """Tries to guess the Odoo model from a CSV filename."""
    basename = Path(filename).stem
    # Remove common suffixes like _fail, _transformed, etc.
    clean_name = re.sub(r"(_fail|_transformed|_\d+)$", "", basename)
    # Convert underscores to dots
    model_name = clean_name.replace("_", ".")
    if "." in model_name:
        return model_name
    return None


def _is_fail_file(filename: str) -> bool:
    """True when the path already names a fail file (``..._fail.csv``).

    Args:
        filename: The path to test.

    Returns:
        bool: Whether the base name ends in ``_fail.csv``.
    """
    return Path(filename).name.endswith("_fail.csv")


def _is_real_fail_file(
    filename: str, separator: str = ",", encoding: str = "utf-8"
) -> bool:
    """True only when the path is one of Fluvo's own fail files.

    A ``--fail`` retry rewrites the file it retries in place, so it must be sure
    the file really is a fail file and not a user's data that merely happens to
    end in ``_fail.csv`` (``audit_fail.csv``). Fluvo's fail files always carry an
    ``_ERROR_REASON`` column; a genuine input does not, and retrying it in place
    would overwrite it. The name test (:func:`_is_fail_file`) is kept as a cheap
    pre-check so a non-fail-named file is never even opened.

    Args:
        filename: The path to test.
        separator: The CSV delimiter to read the header with.
        encoding: The text encoding to read the header with.

    Returns:
        bool: Whether the file is a fail file Fluvo may rewrite in place.
    """
    if not _is_fail_file(filename):
        return False
    try:
        with open(filename, newline="", encoding=encoding) as handle:
            header = next(csv.reader(handle, delimiter=separator), [])
    except (OSError, UnicodeDecodeError):
        return False
    return "_ERROR_REASON" in header


def _legacy_fail_filename(model: str) -> str:
    """The model-based fail-file name Fluvo wrote before it keyed on the input.

    Args:
        model: The target Odoo model.

    Returns:
        str: ``<model>_fail.csv``, e.g. ``res_partner_fail.csv``.
    """
    return f"{model.replace('.', '_')}_fail.csv"


def _get_fail_filename(filename: str, model: str) -> str:
    """Generate the fail-file name for an import step, keyed on input *and* model.

    The name carries both the input file's stem and the model, so neither two
    files feeding one model nor one file feeding two models can collide on the
    same fail file. A file that follows the usual convention (``res_partner.csv``
    for ``res.partner``) still produces ``res_partner_fail.csv``, so existing
    projects and ``--fail`` retries are unchanged; only a file whose name does
    not already encode the model gets the model appended
    (``people.csv`` + ``res.users`` -> ``people_res_users_fail.csv``). The name
    is stable across runs — it overwrites rather than accumulating timestamped
    copies (#182).

    Args:
        filename: The source file being imported.
        model: The target Odoo model.

    Returns:
        str: The fail-file name, e.g. ``people_res_users_fail.csv``.
    """
    stem = Path(filename).stem
    if not stem:
        return _legacy_fail_filename(model)
    # When the input already names the model, keep the historical
    # ``<stem>_fail.csv`` (which equals ``<model>_fail.csv`` for a convention
    # file). Otherwise append the model so the two collision axes stay distinct.
    if _infer_model_from_filename(filename) == model:
        return f"{stem}_fail.csv"
    return f"{stem}_{model.replace('.', '_')}_fail.csv"


def _get_env_from_config(
    config: str | dict[str, Any] | None,
) -> str | None:
    """Extracts the environment name from a config file path.

    Supports patterns like:
    - test_connection.conf -> test
    - uat.conf -> uat
    - prod_connection.conf -> prod

    Args:
        config: Either a config file path (str), a config dict, or None.

    Returns:
        The environment name, or None if it cannot be determined.
    """
    if config is None:
        return None
    if isinstance(config, dict):
        # An inline registry connection names its own environment directly, so
        # the fail-file directory follows the connection key (#363).
        env_name = config.get("_env_name")
        if env_name:
            return str(env_name)
        # Config dict may have _config_file key
        config_file = config.get("_config_file", "")
    else:
        config_file = config

    if not config_file:
        return None

    # Get the filename without extension
    basename = Path(config_file).stem

    # Remove common suffixes like _connection, _conn
    env_name = re.sub(r"(_connection|_conn)$", "", basename, flags=re.IGNORECASE)

    return env_name if env_name else None


def expected_fail_file(
    config: str | dict[str, Any],
    model: str,
    filename: str,
    *,
    fail: bool = False,
    separator: str = ",",
    encoding: str = "utf-8",
) -> str:
    """Return the fail-file path an import step would write.

    Mirrors the path logic in :func:`run_import` exactly, so the flow runner can
    report where a step's failed rows landed without guessing. A ``--fail`` retry
    step that already points ``--file`` at a genuine fail file rewrites that same
    file, so its name must not be computed a second time (which is what made a
    failing retry step read as ``ok`` in a flow summary).

    Args:
        config: Connection config path or dict (used to derive the env directory).
        model: The target Odoo model.
        filename: The source CSV path.
        fail: Whether this is a ``--fail`` retry step.
        separator: The CSV delimiter, used to tell a real fail file from data.
        encoding: The text encoding, used to tell a real fail file from data.

    Returns:
        str: The absolute path of the fail file this import would write.
    """
    if fail and _is_real_fail_file(filename, separator, encoding):
        return str(Path(filename).resolve())
    env_name = _get_env_from_config(config)
    input_file_dir = Path(filename).resolve().parent
    if env_name and input_file_dir.name != env_name:
        env_output_dir = input_file_dir / env_name
    else:
        env_output_dir = input_file_dir
    return str(env_output_dir / _get_fail_filename(filename, model))


def _rm_temp(path: str | None) -> None:
    """Best-effort removal of a temporary file (a no-op if None/absent)."""
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:  # pragma: no cover - cleanup is best-effort
            pass


def _parquet_to_temp_csv(parquet_path: str, separator: str) -> str:
    """Convert a Parquet import source to a sibling temporary CSV (PLAN 4.8).

    Values are coerced to import-ready strings with the same rules as the public
    DataFrame API (bool -> 1/0, dates -> ISO, nulls -> empty, unsupported dtypes
    rejected). The CSV is written next to the Parquet file so fail files and the
    environment output directory resolve relative to the user's data, not the
    system temp dir. The caller is responsible for removing it.

    Args:
        parquet_path: Path to the ``.parquet`` source.
        separator: Field delimiter for the temporary CSV.

    Returns:
        str: The path of the temporary CSV (UTF-8).
    """
    from .dataframe import _coerce_for_odoo

    frame = _coerce_for_odoo(pl.read_parquet(parquet_path))
    parent = str(Path(parquet_path).resolve().parent)
    fd, tmp = tempfile.mkstemp(prefix=".fluvo_parquet_", suffix=".csv", dir=parent)
    os.close(fd)
    frame.write_csv(tmp, separator=separator)
    return tmp


#: Review columns written by ``compare --write-fixes`` (#428).
REVIEW_COLUMNS = ("_ACTION", "_APPLY")
_SWITCHED_OFF = {"0", "false", "no", "n", "off"}


def _review_to_temp_csv(path: str, separator: str, encoding: str) -> str | None:
    """Honour a fix file's review columns before the load (#428).

    Rows whose ``_APPLY`` is switched off (``0``, ``false``, ``no``, ``n``,
    ``off``; an empty cell counts as on) are left out, and the ``_ACTION`` /
    ``_APPLY`` columns are dropped, since neither is an Odoo field. Written as
    a sibling temporary CSV, like a Parquet source; the caller removes it.

    Args:
        path: The source CSV.
        separator: Field delimiter.
        encoding: File encoding.

    Returns:
        str | None: The temporary CSV, or None when the file has no review
        columns (it is then loaded as is).
    """
    with open(path, encoding=encoding, newline="") as handle:
        header = next(csv.reader(handle, delimiter=separator), [])
    present = [c for c in REVIEW_COLUMNS if c in header]
    if not present:
        return None
    frame = pl.read_csv(
        path,
        separator=separator,
        encoding="utf8" if encoding.lower().replace("-", "") == "utf8" else encoding,
        infer_schema_length=0,
    )
    total = frame.height
    if "_APPLY" in frame.columns:
        frame = frame.filter(
            ~pl.col("_APPLY")
            .fill_null("")
            .str.strip_chars()
            .str.to_lowercase()
            .is_in(list(_SWITCHED_OFF))
        )
    skipped = total - frame.height
    if skipped:
        log.info(f"{skipped} row(s) switched off with _APPLY are not loaded.")
    parent = str(Path(path).resolve().parent)
    fd, tmp = tempfile.mkstemp(prefix=".fluvo_review_", suffix=".csv", dir=parent)
    os.close(fd)
    frame.drop(present).write_csv(tmp, separator=separator)
    return tmp


def _run_translation_passes(
    config: str | dict[str, Any],
    model: str,
    translations: dict[str, list[str]],
    source_df: "pl.DataFrame",
    id_map: dict[str, int],
    id_column: str,
    base_context: dict[str, Any],
    max_conn: int,
    batch_size: int,
    separator: str,
    encoding: str,
    output_dir: Path,
) -> list[dict[str, Any]]:
    """Write ``field@lang`` columns as one update pass per language (#254).

    For each language, a temporary CSV holding the external id plus the renamed
    ``field@lang`` -> ``field`` columns is imported with ``context={'lang': ...}``
    and ``force_create=False``, so only already-imported records are updated. Rows
    absent from ``id_map`` (never imported) and rows whose translation values are
    all blank are dropped, so no empty writes are issued.

    Args:
        config: Connection config path or dict.
        model: The target Odoo model.
        translations: Mapping of language code to the base field names to translate.
        source_df: The original source rows (all columns read as strings).
        id_map: External-id -> database-id map of records imported in Pass 1.
        id_column: The column holding the external id (the unique id field).
        base_context: The import's context; the language is merged onto a copy.
        max_conn: Worker connection count.
        batch_size: Load batch size.
        separator: Field delimiter for the temp CSV.
        encoding: Encoding for the temp CSV.
        output_dir: Directory for per-language fail files.

    Returns:
        list[dict[str, Any]]: One reconciliation summary per language with keys
        ``lang``, ``fields``, ``attempted``, ``written``, ``failed`` and
        ``fail_file``.
    """
    summaries: list[dict[str, Any]] = []
    if id_column not in source_df.columns:
        log.warning(
            f"Translation passes need the id column '{id_column}', which is not in "
            f"the source; skipping translations."
        )
        return summaries

    model_us = model.replace(".", "_")
    imported_ids = set(id_map)
    for lang in sorted(translations):
        present_cols = [
            f"{field}@{lang}"
            for field in translations[lang]
            if f"{field}@{lang}" in source_df.columns
        ]
        if not present_cols:
            continue

        sub = source_df.select([id_column, *present_cols]).filter(
            pl.col(id_column).is_in(list(imported_ids))
        )
        # Drop rows with no translation value at all (nothing to write).
        keep = pl.lit(value=False)  # polars boolean expr seed
        for col in present_cols:
            keep = keep | (
                pl.col(col).is_not_null() & (pl.col(col).str.strip_chars() != "")
            )
        sub = sub.filter(keep)

        rename_map = {f"{field}@{lang}": field for field in translations[lang]}
        sub = sub.rename({c: rename_map[c] for c in present_cols})

        attempted = sub.height
        if attempted == 0:
            summaries.append(
                {
                    "lang": lang,
                    "fields": [rename_map[c] for c in present_cols],
                    "attempted": 0,
                    "written": 0,
                    "failed": 0,
                    "unaccounted": 0,
                    "fail_file": "",
                }
            )
            continue

        fail_file = str(output_dir / f"{model_us}_{lang}_translations_fail.csv")
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=f"_{lang}.csv",
            delete=False,
            encoding=encoding,
            newline="",
        ) as tmp:
            tmp_path = tmp.name
        try:
            sub.write_csv(tmp_path, separator=separator)
            success, stats = import_threaded.import_data(
                config=config,
                model=model,
                unique_id_field=id_column,
                file_csv=tmp_path,
                context={**base_context, "lang": lang},
                fail_file=fail_file,
                encoding=encoding,
                separator=separator,
                max_connection=max_conn,
                batch_size=batch_size,
                force_create=False,
            )
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        # Count the fail file itself (quote-aware): it is the artifact the user
        # is pointed at, and it holds BOTH passes' failures, whereas
        # stats["failed_records"] is pass-1 only. QUOTE_ALL means an error with
        # hard newlines spans several physical lines, so a line count overcounts.
        failed = _count_csv_records(fail_file, separator, encoding)
        written = int(stats.get("created_records", 0)) if success else 0
        if failed:
            log.warning(
                f"{failed} '{lang}' translation row(s) failed to write; see "
                f"{fail_file}."
            )
        # Reconcile each language pass the same way the base import does: every
        # attempted row must be accounted for as written or failed, never dropped.
        unaccounted = attempted - written - failed
        if unaccounted:
            log.warning(
                f"Translation reconciliation ('{lang}'): {unaccounted} of "
                f"{attempted} row(s) are unaccounted for "
                f"(written={written}, failed={failed}). This can indicate rows "
                f"silently skipped by Odoo (e.g. duplicate ids)."
            )
        summaries.append(
            {
                "lang": lang,
                "fields": [rename_map[c] for c in present_cols],
                "attempted": attempted,
                "written": written,
                "failed": failed,
                "unaccounted": unaccounted,
                "fail_file": fail_file if failed else "",
            }
        )
    return summaries


def _render_translation_summary(summaries: list[dict[str, Any]]) -> None:
    """Print a per-language reconciliation panel for the translation passes (#254).

    Args:
        summaries: The summaries returned by :func:`_run_translation_passes`.
    """
    if not summaries:
        return
    lines = []
    any_failed = False
    for s in summaries:
        fields = ", ".join(s["fields"])
        line = (
            f"[cyan]{s['lang']}[/cyan] ({fields}): "
            f"{s['written']} written, {s['attempted']} attempted"
        )
        if s["failed"]:
            any_failed = True
            line += f", [red]{s['failed']} failed[/red] -> {s['fail_file']}"
        lines.append(line)
    border = "yellow" if any_failed else "green"
    title = "Translations" + (" (with failures)" if any_failed else "")
    Console().print(
        Panel("\n".join(lines), title=f"[bold {border}]{title}[/bold {border}]")
    )


def _run_company_passes(
    config: str | dict[str, Any],
    model: str,
    company_column_map: dict[str, int],
    source_df: "pl.DataFrame",
    id_map: dict[str, int],
    id_column: str,
    base_context: dict[str, Any],
    max_conn: int,
    batch_size: int,
    separator: str,
    encoding: str,
    output_dir: Path,
) -> list[dict[str, Any]]:
    """Write ``field@company`` columns as one update pass per company (#255 part 2).

    Company-dependent fields hold a separate value per company. For each company,
    a temporary CSV with the external id plus the renamed ``field@company`` ->
    ``field`` columns is imported with the company set in the context and
    ``force_create=False``, so only already-imported records are updated. Rows
    absent from ``id_map`` and rows whose values are all blank are dropped.

    Args:
        config: Connection config path or dict.
        model: The target Odoo model.
        company_column_map: Mapping of source ``field@company`` column to the
            resolved company database id.
        source_df: The original source rows (all columns read as strings).
        id_map: External-id -> database-id map of records imported in Pass 1.
        id_column: The column holding the external id (the unique id field).
        base_context: The import's context; the company keys are merged onto a copy.
        max_conn: Worker connection count.
        batch_size: Load batch size.
        separator: Field delimiter for the temp CSV.
        encoding: Encoding for the temp CSV.
        output_dir: Directory for per-company fail files.

    Returns:
        list[dict[str, Any]]: One reconciliation summary per company with keys
        ``company``, ``fields``, ``attempted``, ``written``, ``failed``,
        ``unaccounted`` and ``fail_file``.
    """
    summaries: list[dict[str, Any]] = []
    if id_column not in source_df.columns:
        log.warning(
            f"Company passes need the id column '{id_column}', which is not in "
            f"the source; skipping company fields."
        )
        return summaries

    # Group the source columns by their target company.
    by_company: dict[int, list[str]] = {}
    for col, cid in company_column_map.items():
        by_company.setdefault(cid, []).append(col)

    model_us = model.replace(".", "_")
    imported_ids = set(id_map)
    for cid in sorted(by_company):
        present_cols = [c for c in by_company[cid] if c in source_df.columns]
        if not present_cols:
            continue
        rename_map = {c: preflight._base_field_name(c) for c in present_cols}

        sub = source_df.select([id_column, *present_cols]).filter(
            pl.col(id_column).is_in(list(imported_ids))
        )
        keep = pl.lit(value=False)  # polars boolean expr seed
        for col in present_cols:
            keep = keep | (
                pl.col(col).is_not_null() & (pl.col(col).str.strip_chars() != "")
            )
        sub = sub.filter(keep).rename(rename_map)

        fields = sorted(rename_map[c] for c in present_cols)
        attempted = sub.height
        if attempted == 0:
            summaries.append(
                {
                    "company": cid,
                    "fields": fields,
                    "attempted": 0,
                    "written": 0,
                    "failed": 0,
                    "unaccounted": 0,
                    "fail_file": "",
                }
            )
            continue

        fail_file = str(output_dir / f"{model_us}_company_{cid}_fail.csv")
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=f"_company_{cid}.csv",
            delete=False,
            encoding=encoding,
            newline="",
        ) as tmp:
            tmp_path = tmp.name
        try:
            sub.write_csv(tmp_path, separator=separator)
            # Set the target company every way Odoo reads it across versions: the
            # env company (``company_id`` / ``allowed_company_ids``) for 17+ and
            # ``force_company`` for <=16. Unknown keys are ignored by the server.
            company_context = {
                **base_context,
                "company_id": cid,
                "allowed_company_ids": [cid],
                "force_company": cid,
            }
            success, stats = import_threaded.import_data(
                config=config,
                model=model,
                unique_id_field=id_column,
                file_csv=tmp_path,
                context=company_context,
                fail_file=fail_file,
                encoding=encoding,
                separator=separator,
                max_connection=max_conn,
                batch_size=batch_size,
                force_create=False,
            )
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        # Count the fail file itself, quote-aware (see translation pass).
        failed = _count_csv_records(fail_file, separator, encoding)
        written = int(stats.get("created_records", 0)) if success else 0
        if failed:
            log.warning(
                f"{failed} company-{cid} row(s) failed to write; see {fail_file}."
            )
        unaccounted = attempted - written - failed
        if unaccounted:
            log.warning(
                f"Company reconciliation (company {cid}): {unaccounted} of "
                f"{attempted} row(s) are unaccounted for "
                f"(written={written}, failed={failed})."
            )
        summaries.append(
            {
                "company": cid,
                "fields": fields,
                "attempted": attempted,
                "written": written,
                "failed": failed,
                "unaccounted": unaccounted,
                "fail_file": fail_file if failed else "",
            }
        )
    return summaries


def _render_company_summary(summaries: list[dict[str, Any]]) -> None:
    """Print a per-company reconciliation panel for the company passes (#255 pt2).

    Args:
        summaries: The summaries returned by :func:`_run_company_passes`.
    """
    if not summaries:
        return
    lines = []
    any_failed = False
    for s in summaries:
        fields = ", ".join(s["fields"])
        line = (
            f"[cyan]company {s['company']}[/cyan] ({fields}): "
            f"{s['written']} written, {s['attempted']} attempted"
        )
        if s["failed"]:
            any_failed = True
            line += f", [red]{s['failed']} failed[/red] -> {s['fail_file']}"
        lines.append(line)
    border = "yellow" if any_failed else "green"
    title = "Company fields" + (" (with failures)" if any_failed else "")
    Console().print(
        Panel("\n".join(lines), title=f"[bold {border}]{title}[/bold {border}]")
    )


def _run_preflight_checks(
    preflight_mode: PreflightMode, import_plan: dict[str, Any], **kwargs: Any
) -> bool:
    """Iterates through and runs all registered pre-flight checks.

    Args:
        preflight_mode (PreflightMode): The current mode (NORMAL or FAIL_MODE).
        import_plan (dict[str, Any]): A dictionary that checks can populate
            with strategy details (e.g., detected deferred fields).
        **kwargs (Any): A dictionary of arguments to pass to each check.

    Returns:
        bool: True if all checks pass, False otherwise.
    """
    for check_func in preflight.PREFLIGHT_CHECKS:
        if not check_func(
            preflight_mode=preflight_mode, import_plan=import_plan, **kwargs
        ):
            return False
    return True


#: Journal-entry models whose rows contend on database locks under concurrent
#: writes, so a parallel import tends to bounce a large share of rows to the fail
#: file (recoverable with --fail, but slow and noisy). The --worker guard warns.
_LOCK_CONTENDED_MODELS = {"account.move", "account.move.line"}


def _groups_by_journal(groupby: list[str] | None) -> bool:
    """True when the import partitions batches by ``journal_id``.

    With ``--o2m``, grouping by journal lets the group→worker scheduler keep each
    journal's moves on one worker, so their writes do not contend on the same
    locks. Without ``--o2m`` grouping only orders the batches and does not prevent
    the contention. ``journal_id`` and ``journal_id/id`` both count.

    Args:
        groupby: The effective grouping columns (explicit or auto-detected).

    Returns:
        bool: Whether a journal column is among them.
    """
    return any(g.split("/")[0] == "journal_id" for g in (groupby or []))


def _lock_contended_worker_warning(
    model: str,
    effective_worker: int,
    grouped_by_journal: bool = False,
    o2m: bool = False,
) -> str | None:
    """Warn when a lock-contended model is imported in parallel without protection.

    Journal-entry models contend on database locks under concurrent writes, so a
    parallel import of them tends to bounce a large share of rows to the fail file.
    Those rows are not lost — they are written to the fail file and recoverable
    with ``--fail`` — but the run is slow and noisy, so this names the fix.

    The group→worker scheduler keeps a journal's moves on one worker only with
    ``--o2m`` *and* ``--groupby journal_id``; without ``--o2m``, ``--groupby`` only
    orders the batches, so same-journal writes still overlap. The warning is
    therefore silent only when both hold, and otherwise names the fix that works
    for the case: with ``--o2m`` set, adding the grouping; without it, dropping to
    ``--worker 1`` (or importing with ``--o2m`` and the grouping when the source
    has parent and line rows). Returns ``None`` when no warning applies.

    Args:
        model: The target Odoo model.
        effective_worker: The worker count actually in play (1 under ``--fail``).
        grouped_by_journal: Whether the import partitions batches by journal.
        o2m: Whether ``--o2m`` is in effect (required for group→worker affinity).

    Returns:
        str | None: The warning text, or ``None`` when it does not apply.
    """
    if model not in _LOCK_CONTENDED_MODELS or effective_worker <= 1:
        return None
    if grouped_by_journal and o2m:
        return None
    lead = (
        f"--worker is {effective_worker} for {model}. Concurrent writes to journal "
        f"entries contend on database locks, so many rows tend to fail and land in "
        f"the fail file (recover them with --fail)."
    )
    if o2m:
        # --o2m is set but not grouped by journal: grouping turns on the
        # group→worker affinity that removes the contention.
        return (
            f"{lead} Add --groupby journal_id (or journal_id/id), which with --o2m "
            f"keeps each journal's moves on one worker so their writes do not "
            f"contend, or use --worker 1 for {model}."
        )
    # Not --o2m: --groupby only orders the batches here, so it does not help even
    # when present; name the fixes that do.
    return (
        f"{lead} Use --worker 1 for {model}, or import with --o2m and "
        f"--groupby journal_id if the source has parent and line rows."
    )


def run_import(  # noqa: C901
    config: str | dict[str, Any],
    filename: str,
    model: str | None,
    deferred_fields: list[str] | None,
    auto_defer: bool,
    unique_id_field: str | None,
    no_preflight_checks: bool,
    headless: bool,
    worker: int,
    batch_size: int,
    skip: int,
    fail: bool,
    separator: str,
    ignore: list[str] | None,
    context: Any,  # Accept Any type for robustness
    encoding: str,
    o2m: bool,
    groupby: list[str] | None,
    auto_create_refs: bool = False,
    auto_groupby: bool = False,
    set_empty_on_missing: bool = False,
    batch_delay: float = 0.0,
    stream: bool = False,
    resume: bool = True,
    no_checkpoint: bool = False,
    check_refs: str = "warn",
    skip_unchanged: bool = False,
    skip_existing: bool = False,
    adaptive_throttle: bool = True,
    max_batch_bytes: int = 5 * 1024 * 1024,
    resolve_relations: list[dict[str, Any]] | None = None,
    auto_clean: bool = False,
    fix_missing_variants: bool = False,
    allow_xmlid_collisions: bool = False,
    m2m_mode: str = "replace",
    allow_default_company: bool = False,
) -> dict[str, int] | None:
    """Main entry point for the import command, handling all orchestration.

    Returns:
        dict[str, int]: Mapping of external IDs to database IDs for all
            successfully imported records, or None if the import failed.
    """
    log.info("Starting data import process from file...")

    parsed_context: dict[str, Any]
    if isinstance(context, str):
        try:
            parsed_context_raw: Any = json.loads(context)
            if not isinstance(parsed_context_raw, dict):
                raise TypeError
            parsed_context = parsed_context_raw
        except (json.JSONDecodeError, TypeError):
            _show_error_panel(
                "Invalid Context",
                "The --context argument must be a valid JSON dictionary string.",
            )
            return None
    elif isinstance(context, dict):
        parsed_context = context
    else:
        _show_error_panel(
            "Invalid Context", "The context must be a dictionary or a JSON string."
        )
        return None

    if not model:
        model = _infer_model_from_filename(filename)
        if not model:
            _show_error_panel(
                "Model Not Found",
                "Could not infer model from filename. Please use the --model option.",
            )
            return None

    # --worker guard, part 1 (#H7): if the connection declares how many workers the
    # Odoo server runs (``server_workers``), warn before the run when --worker asks
    # for more. More client workers than the server can serve queues requests until
    # they time out and come back as failed writes — better said up front than left
    # to the fail file. --fail mode forces a single connection, so the user's
    # --worker is not in play then.
    effective_worker = 1 if fail else worker
    server_workers = conf_lib.get_server_workers(config)
    if server_workers is not None and effective_worker > server_workers:
        log.warning(
            f"--worker is {effective_worker}, but the connection says the server "
            f"runs {server_workers} worker(s) (server_workers). More client workers "
            f"than the server can serve tends to produce timeouts and failed writes; "
            f"consider --worker {server_workers} or lower."
        )

    # The fail file is named after the *user's* input, not the internal temp CSV
    # that a .parquet or reviewed-fix source is converted to below. Capture the
    # original filename now, before those reassignments, so a .parquet source
    # writes ``data_fail.csv`` (matching ``expected_fail_file``) rather than a
    # hidden, randomly-named ``.fluvo_parquet_<rand>_fail.csv``.
    original_filename = filename

    # Parquet source support (PLAN 4.8): a transform step (e.g. Flowfile) can hand
    # off a .parquet file. Convert it to a sibling temp CSV up front, so the whole
    # pipeline — preflight, two-pass load, translation/company passes — runs
    # unchanged. Skipped in --fail mode (that reads the CSV fail file).
    parquet_temp: str | None = None
    if not fail and str(filename).lower().endswith(".parquet"):
        try:
            parquet_temp = _parquet_to_temp_csv(filename, separator)
        except Exception as e:
            _show_error_panel(
                "Invalid Parquet source",
                f"Could not read the Parquet file '{filename}'.\nError: {e}",
            )
            return None
        filename = parquet_temp

    # A reviewed fix file from `compare --write-fixes` (#428): drop the rows a
    # reviewer switched off and the review columns themselves.
    review_temp: str | None = None
    if not fail:
        try:
            review_temp = _review_to_temp_csv(filename, separator, encoding)
        except (OSError, pl.exceptions.PolarsError) as e:
            log.debug(f"Review-column check skipped: {e}")
        if review_temp:
            filename = review_temp

    file_to_process = filename
    # Determine environment-specific output directory from config file name
    env_name = _get_env_from_config(config)
    input_file_dir = Path(filename).resolve().parent
    if env_name:
        # Avoid nested directories if input is already in env directory
        # e.g., data/prod/file.csv with env="prod" -> data/prod/ not data/prod/prod/
        if input_file_dir.name == env_name:
            env_output_dir = input_file_dir
        else:
            env_output_dir = input_file_dir / env_name
    else:
        env_output_dir = input_file_dir

    if fail:
        # Resolve which file --fail should retry:
        #  - if --file already points at one of Fluvo's own fail files (it ends
        #    in ``_fail.csv`` *and* carries an ``_ERROR_REASON`` column), retry
        #    that file in place; a user's data that merely ends in ``_fail.csv``
        #    is never rewritten, which would destroy it;
        #  - otherwise look for the input's fail file in the env directory, and
        #    only when that file does not exist fall back (with a warning) to the
        #    pre-upgrade ``<model>_fail.csv`` so a fail file from an older Fluvo is
        #    never silently ignored. A clean run leaves a header-only fail file,
        #    so an existing (even empty) own file means "this step ran, nothing to
        #    retry" and must not pull in a sibling step's ``<model>_fail.csv``.
        if _is_real_fail_file(original_filename, separator, encoding):
            fail_path = Path(original_filename).resolve()
        else:
            fail_path = env_output_dir / _get_fail_filename(original_filename, model)
            if not fail_path.exists():
                legacy_path = env_output_dir / _legacy_fail_filename(model)
                if legacy_path != fail_path and (
                    _count_csv_records(str(legacy_path), separator, encoding) >= 1
                ):
                    log.warning(
                        f"Retrying the model-named fail file '{legacy_path.name}' "
                        f"left by an earlier version; new runs write "
                        f"'{fail_path.name}'."
                    )
                    fail_path = legacy_path
        # Quote-aware record count: error messages with hard newlines in the
        # QUOTE_ALL fail file must not inflate the "records to retry" number.
        record_count = _count_csv_records(str(fail_path), separator, encoding)
        if record_count < 1:
            Console().print(
                Panel(
                    f"No records to retry in '{fail_path}'.",
                    title="[bold green]No Recovery Needed[/bold green]",
                )
            )
            # An empty id_map, NOT None: a --fail run with nothing to retry
            # *completed successfully* (there was nothing to do). The CLI treats a
            # None return as a fatal abort and exits non-zero (#247), so this
            # benign no-op must stay distinguishable from a real failure.
            return {}
        log.info(
            f"Running in --fail mode. Retrying {record_count} records from: {fail_path}"
        )
        file_to_process = str(fail_path)
        if ignore is None:
            ignore = []
        for meta_col in ("_ERROR_REASON", buckets.BUCKET_COLUMN):
            if meta_col not in ignore:
                log.info(f"Ignoring the internal '{meta_col}' column for re-import.")
                ignore.append(meta_col)

    import_plan: dict[str, Any] = {}
    if not no_preflight_checks:
        validation_filename = filename if fail else file_to_process
        if not _run_preflight_checks(
            preflight_mode=PreflightMode.FAIL_MODE if fail else PreflightMode.NORMAL,
            import_plan=import_plan,
            model=model,
            filename=file_to_process,
            validation_filename=validation_filename,
            config=config,
            headless=headless,
            separator=separator,
            unique_id_field=unique_id_field,
            ignore=ignore or [],
            o2m=o2m,
            auto_defer=auto_defer,
            auto_groupby=auto_groupby,
            groupby=groupby,
            check_refs=check_refs,
            encoding=encoding,
            allow_xmlid_collisions=allow_xmlid_collisions,
            context=parsed_context,
            allow_default_company=allow_default_company,
        ):
            _rm_temp(parquet_temp)
            _rm_temp(review_temp)
            return None

    # Translation columns (field@lang, #254) are written in dedicated per-language
    # passes after Pass 2, not in the base create — so drop them from the base pass.
    # Leaving them in would send 'name@nl_NL' to load(), which Odoo rejects.
    translation_columns = import_plan.get("translation_columns") or []
    if translation_columns:
        ignore = list(ignore or [])
        for col in translation_columns:
            if col not in ignore:
                ignore.append(col)

    # Company columns (field@company, #255 part 2) are likewise written in
    # dedicated per-company passes after Pass 2, so drop them from the base create.
    company_columns = import_plan.get("company_columns") or []
    if company_columns:
        ignore = list(ignore or [])
        for col in company_columns:
            if col not in ignore:
                ignore.append(col)

    # Apply an auto-detected groupby column when the user enabled --auto-groupby
    # and did not pass an explicit --groupby (deadlock avoidance).
    if auto_groupby and not groupby:
        groupby = import_plan.get("groupby") or None
        if groupby:
            log.info(f"Auto-groupby active: grouping by {', '.join(groupby)}.")

    # --worker guard, part 4: journal-entry models contend on database locks under
    # concurrent writes, UNLESS the import partitions by journal AND runs in --o2m
    # (only then does the group→worker scheduler keep a journal on one worker).
    # Checked here — after any auto-groupby is resolved — so the effective grouping
    # is known. Rows are never lost (they land in the fail file, recoverable with
    # --fail), so this warns rather than refuses. --fail mode is single-connection,
    # so effective_worker is 1 then.
    lock_warning = _lock_contended_worker_warning(
        model,
        effective_worker,
        grouped_by_journal=_groups_by_journal(groupby),
        o2m=o2m,
    )
    if lock_warning:
        log.warning(lock_warning)

    # --- Strategy Execution ---
    sorted_temp_file = None
    if import_plan.get("strategy") == "sort_and_one_pass_load":
        log.info("Executing 'Sort & One-Pass Load' strategy.")
        sorted_temp_file = sort.sort_for_self_referencing(
            file_to_process,
            id_column=import_plan["id_column"],
            parent_column=import_plan["parent_column"],
            encoding=encoding,
            separator=separator,
        )
        if isinstance(sorted_temp_file, str):
            file_to_process = sorted_temp_file
            # Disable deferred fields for this strategy
            deferred_fields = []

    # Only use auto-detected deferred fields if:
    # 1. User explicitly specified deferred_fields, OR
    # 2. User enabled auto_defer flag
    # This prevents automatic deferral of m2m/o2m fields without user consent
    if deferred_fields:
        final_deferred = deferred_fields
    elif auto_defer:
        final_deferred = import_plan.get("deferred_fields", [])
    else:
        # Check for self-referencing fields only (like parent_id)
        # These are the only fields that MUST be deferred for correctness
        detected = import_plan.get("deferred_fields", [])
        # Filter to only include self-referencing fields detected by preflight
        # For now, we'll only auto-defer if explicitly requested
        final_deferred = []
        if detected:
            log.debug(
                f"Deferrable fields detected but not applied (use --auto-defer "
                f"or --deferred-fields to enable): {detected}"
            )
    # Safeguard: never defer a required relational field. Deferring it would run
    # the Pass-1 create without the value and fail with 'Missing required value'.
    required_relational = import_plan.get("required_relational_fields", [])
    if final_deferred and required_relational:
        blocked = [f for f in final_deferred if f in required_relational]
        if blocked:
            log.warning(
                f"Ignoring deferral of required relational field(s) {blocked}: "
                f"required fields must be set in Pass 1. They will be imported "
                f"normally to avoid 'Missing required value' errors."
            )
            final_deferred = [f for f in final_deferred if f not in blocked]

    # Guard against --groupby on a deferred field (#185/#186). A deferred field is
    # not written in Pass 1, so partitioning Pass-1 batches by it is meaningless and
    # silently breaks Pass-2 relation resolution. Drop the conflicting column(s)
    # from groupby with a warning rather than producing undefined behavior.
    if groupby and final_deferred:

        def _base(field: str) -> str:
            return field.replace("/.id", "").replace("/id", "")

        deferred_bases = {_base(f) for f in final_deferred}
        conflicting = [g for g in groupby if _base(g) in deferred_bases]
        if conflicting:
            log.warning(
                f"Field(s) {conflicting} are in both --groupby and the deferred set. "
                f"A deferred field is not imported in Pass 1, so it cannot be grouped "
                f"on; removing it from --groupby. It is still resolved in Pass 2."
            )
            groupby = [g for g in groupby if g not in conflicting] or None

    final_uid_field = unique_id_field or import_plan.get("unique_id_field") or "id"
    # Create environment-specific directory if it doesn't exist
    if env_name and not env_output_dir.exists():
        env_output_dir.mkdir(parents=True, exist_ok=True)
        log.info(f"Created environment directory: {env_output_dir}")
    # A --fail retry rewrites the very file it is retrying (``fail_path`` above),
    # so remaining failures overwrite it in place. A normal import names the fail
    # file after the user's original input (not the parquet/review temp CSV),
    # keyed on input and model so two steps never share one fail file.
    if fail:
        fail_output_file = str(fail_path)
    else:
        fail_output_file = str(
            env_output_dir / _get_fail_filename(original_filename, model)
        )

    if fail:
        log.info("Single-record batching enabled for this import strategy.")
        max_conn = 1
        batch_size_run = 1
        force_create = True
    else:
        max_conn = worker
        batch_size_run = batch_size
        force_create = False

    start_time = time.time()
    try:
        success, stats = import_threaded.import_data(
            config=config,
            model=model,
            unique_id_field=final_uid_field,
            file_csv=file_to_process,
            deferred_fields=final_deferred,
            context=parsed_context,
            fail_file=fail_output_file,
            encoding=encoding,
            separator=separator,
            ignore=ignore or [],
            max_connection=max_conn,
            batch_size=batch_size_run,
            batch_delay=batch_delay,
            skip=skip,
            force_create=force_create,
            o2m=o2m,
            split_by_cols=groupby,
            stream=stream,
            resume=resume,
            enable_checkpoint=not no_checkpoint,
            skip_unchanged=skip_unchanged,
            skip_existing=skip_existing,
            adaptive_throttle=adaptive_throttle,
            max_batch_bytes=max_batch_bytes,
            resolve_relations=resolve_relations,
            auto_clean=auto_clean,
        )
    finally:
        if (
            sorted_temp_file
            and sorted_temp_file is not True
            and os.path.exists(sorted_temp_file)
        ):
            os.remove(sorted_temp_file)

    elapsed = time.time() - start_time

    fail_file_was_created = _count_lines(fail_output_file) > 1
    is_truly_successful = success and not fail_file_was_created

    id_map = cast(dict[str, int], stats.get("id_map", {}))

    if not success:
        # Critical failure - the import process itself failed
        _show_error_panel(
            "Import Failed",
            "The import process failed. Check logs for details.",
        )
        _rm_temp(parquet_temp)
        _rm_temp(review_temp)
        return None

    if id_map:
        if isinstance(config, str):
            cache.save_id_map(config, model, id_map)

    # --- Pass 2: Relational Strategies ---
    # Run whenever records were imported and relational strategies were planned —
    # including a *partially* successful import and a --fail retry. Each strategy
    # looks every row up in id_map and skips anything not imported, so this only
    # ever writes relations for records that actually exist. Previously this
    # required a fully-clean import AND non-fail mode, so a single failed row left
    # every *other* record's m2m/o2m fields unpopulated, and the recommended
    # "run, then retry the fail file" flow never populated relations at all (#8).
    # source_df is read from the original ``filename``; id_map scopes the writes to
    # the imported subset.
    source_df: pl.DataFrame | None = None
    if id_map and import_plan.get("strategies"):
        try:
            source_df = pl.read_csv(
                filename,
                separator=separator,
                truncate_ragged_lines=True,
                infer_schema_length=0,  # Read all columns as strings
            )
        except Exception as e:
            # Never crash Pass 2 (Pass 1 already committed): if the source can't be
            # re-read (e.g. an empty or missing original file on a --fail retry),
            # log and skip relational population rather than aborting.
            log.warning(
                f"Could not read '{filename}' for relational Pass 2; "
                f"skipping relational fields. Error: {e}"
            )

    if source_df is not None and import_plan.get("strategies"):
        with suppress_console_handler(), Progress() as progress:
            task_id = progress.add_task(
                "Pass 2/2: Relational fields",
                total=len(import_plan["strategies"]),
            )
            for field, strategy_info in import_plan["strategies"].items():
                if strategy_info["strategy"] == "direct_relational_import":
                    import_details = relational_import.run_direct_relational_import(
                        config,
                        model,
                        field,
                        strategy_info,
                        source_df,
                        id_map,
                        max_conn,
                        batch_size_run,
                        progress,
                        task_id,
                        filename,
                    )
                    if import_details:
                        import_threaded.import_data(
                            config=config,
                            model=import_details["model"],
                            unique_id_field=import_details["unique_id_field"],
                            file_csv=import_details["file_csv"],
                            max_connection=max_conn,
                            batch_size=batch_size_run,
                        )
                        Path(import_details["file_csv"]).unlink()
                elif strategy_info["strategy"] == "write_tuple":
                    result = relational_import.run_write_tuple_import(
                        config,
                        model,
                        field,
                        strategy_info,
                        source_df,
                        id_map,
                        max_conn,
                        batch_size_run,
                        progress,
                        task_id,
                        filename,
                        m2m_mode,
                    )
                    if not result:
                        log.warning(
                            f"Write tuple import failed for field '{field}'. "
                            "Check logs for details."
                        )
                elif strategy_info["strategy"] == "write_o2m_tuple":
                    result = relational_import.run_write_o2m_tuple_import(
                        config,
                        model,
                        field,
                        strategy_info,
                        source_df,
                        id_map,
                        max_conn,
                        batch_size_run,
                        progress,
                        task_id,
                        filename,
                    )
                    if not result:
                        log.warning(
                            f"Write O2M tuple import failed for field '{field}'. "
                            "Check logs for details."
                        )
                progress.update(task_id, advance=1)

    # --- Translation passes (#254): one write-pass per language ---
    # Translated fields are a jsonb column keyed by language, so each field@lang
    # column is written in a separate pass with context={'lang': ...}. This runs
    # after Pass 2 so the records exist; it matches on the external id and never
    # creates, so it only touches records that were actually imported.
    translation_summaries: list[dict[str, Any]] = []
    if id_map and import_plan.get("translations"):
        translation_source = source_df
        if translation_source is None:
            try:
                translation_source = pl.read_csv(
                    filename,
                    separator=separator,
                    truncate_ragged_lines=True,
                    infer_schema_length=0,
                )
            except Exception as e:
                log.warning(
                    f"Could not read '{filename}' for translation passes; "
                    f"skipping translations. Error: {e}"
                )
                translation_source = None
        if translation_source is not None:
            translation_summaries = _run_translation_passes(
                config=config,
                model=model,
                translations=import_plan["translations"],
                source_df=translation_source,
                id_map=id_map,
                id_column=final_uid_field,
                base_context=parsed_context,
                max_conn=max_conn,
                batch_size=batch_size_run,
                separator=separator,
                encoding=encoding,
                output_dir=env_output_dir,
            )

    # --- Company passes (#255 part 2): one write-pass per company ---
    # Company-dependent fields store a separate value per company, so each
    # field@company column is written with that company set in the context. Runs
    # after Pass 2 for the same reason as translations: the records must exist,
    # and it matches on the external id and never creates.
    company_summaries: list[dict[str, Any]] = []
    if id_map and import_plan.get("company_fields"):
        company_source = source_df
        if company_source is None:
            try:
                company_source = pl.read_csv(
                    filename,
                    separator=separator,
                    truncate_ragged_lines=True,
                    infer_schema_length=0,
                )
            except Exception as e:
                log.warning(
                    f"Could not read '{filename}' for company passes; "
                    f"skipping company fields. Error: {e}"
                )
                company_source = None
        if company_source is not None:
            company_summaries = _run_company_passes(
                config=config,
                model=model,
                company_column_map=import_plan["company_column_map"],
                source_df=company_source,
                id_map=id_map,
                id_column=final_uid_field,
                base_context=parsed_context,
                max_conn=max_conn,
                batch_size=batch_size_run,
                separator=separator,
                encoding=encoding,
                output_dir=env_output_dir,
            )

    total_processed = stats.get("total_records", 0)
    # Measured throughput for THIS model. Imports are per-model, so this is the
    # rows/s a user can compare across models — batching knobs (--size,
    # --adaptive-throttle) tune a non-constraint on server-bound heavy models, so
    # the real figure is where the time actually goes.
    rows_per_s = (total_processed / elapsed) if elapsed > 0 else 0.0
    # In o2m mode `total_records` counts parent records; the continuation line
    # rows are reported alongside so the figure stays a records story.
    line_rows = stats.get("line_rows", 0)
    line_suffix = f" ({line_rows} line row(s))" if line_rows else ""
    log.info(
        f"{total_processed} records{line_suffix} processed for '{model}' in "
        f"{elapsed:.2f}s ({rows_per_s:.1f} rows/s)."
    )
    # The same measured throughput, for the end-of-import summary panel (#L9): a
    # user planning a cut-over window reads the panel, not the log. Per model,
    # because imports are per model; rows/s is the figure to compare across them.
    throughput_line = (
        f"Throughput: {total_processed} records{line_suffix} in "
        f"{elapsed:.2f}s ({rows_per_s:.1f} rows/s)"
    )

    # Make the per-record binary-search fallback visible: a few unresolvable
    # values (e.g. a bad many2one) can quietly push many rows into record-by-record
    # isolation, which is slow but otherwise only shows up if you read the log.
    fallback_records = stats.get("fallback_records", 0)
    if fallback_records:
        log.info(
            f"{fallback_records} record(s) required the per-record fallback "
            f"(a failing row in their batch); see the fail file for the offenders."
        )

    # Make the o2m bundle fault-isolation visible: splitting a bundle to isolate a
    # bad record, and retrying a whole bundle after a transient error, each only
    # showed up if you read the log line by line. Total them here.
    bisections = stats.get("bisections", 0)
    if bisections:
        log.info(
            f"{bisections} o2m bundle(s) were split to isolate a failing record; "
            f"the other records in each bundle still imported. See the fail file "
            f"for the offenders."
        )
    transient_retries = stats.get("transient_retries", 0)
    if transient_retries:
        log.info(
            f"{transient_retries} o2m bundle retry(ies) after a transient error "
            f"(the whole bundle was re-sent with backoff, not split)."
        )

    # --worker guard, part 3 (#H7): repeated connection/overload pressure with more
    # than one worker usually means --worker is higher than the server can serve.
    # Name it, rather than leaving a run of timeouts and failed writes to the fail
    # file. Threshold: at least one pressure event per worker, floor of 3, so a
    # stray blip on a small run stays quiet. (A sensible default; tune at review.)
    connection_errors = stats.get("connection_errors", 0)
    if effective_worker > 1 and connection_errors >= max(3, effective_worker):
        log.warning(
            f"{connection_errors} connection/overload error(s) (timeouts, refused "
            f"connections, server overload) during an import with --worker "
            f"{effective_worker}. "
            f"This usually means --worker is higher than the Odoo server can serve; "
            f"a lower --worker is often faster overall. The affected rows were "
            f"retried and, where they still failed, written to the fail file."
        )

    _render_translation_summary(translation_summaries)
    _render_company_summary(company_summaries)

    # Rows the immutable guard (#358) refused before the load: a re-run onto a
    # posted/cancelled move. They are counted as failures and written to the
    # fail file; surface them so a re-run's "failures" are not read as data bugs.
    _guarded = stats.get("immutable_guarded")
    immutable_guarded: dict[str, int] = _guarded if isinstance(_guarded, dict) else {}
    if immutable_guarded:
        total_guarded = sum(immutable_guarded.values())
        log.warning(
            f"{total_guarded} row(s) targeted an already posted/cancelled move "
            f"and were refused before any write (counted as failed; see the fail "
            f"file): {dict(immutable_guarded)}. Nothing on those moves was changed."
        )

    # Check for unaccounted records and warn the user
    unaccounted = stats.get("unaccounted_records", 0)
    if unaccounted > 0:
        Console(stderr=True).print(
            Panel(
                f"[yellow]Warning:[/yellow] {unaccounted} records were not accounted "
                f"for in the import results.\n"
                f"This may indicate records with duplicate IDs (expected) or "
                f"records dropped due to malformed data or transient errors.\n"
                f"Total: {stats.get('total_records', 0)}, "
                f"Processed: {stats.get('created_records', 0)}, "
                f"Failed: {stats.get('failed_records', 0)}",
                title="[bold yellow]Record Reconciliation Warning[/bold yellow]",
                border_style="yellow",
            )
        )

    # On-the-record echo of which company the records landed in (#255). Set by the
    # company_context_check preflight for company-specific models; blank otherwise.
    company_ctx = import_plan.get("company_context") or {}
    company_suffix = f"\n{company_ctx['line']}" if company_ctx.get("line") else ""

    # A clean base import whose secondary (translation / per-company) passes failed
    # must not read as an unqualified success: mirror the base partial-import
    # treatment (yellow banner + pointer to the fail file). Exit stays 0, consistent
    # with the documented partial-import policy — a partial write is not a hard error.
    translations_failed = any(s.get("failed") for s in translation_summaries)
    company_failed = any(s.get("failed") for s in company_summaries)
    if translations_failed:
        failed_langs = ", ".join(
            s["lang"] for s in translation_summaries if s.get("failed")
        )
        company_suffix += (
            f"\n[yellow]Warning:[/yellow] some translations failed to write "
            f"({failed_langs}); see the [bold]*_translations_fail.csv[/bold] "
            f"file(s) above."
        )
    if company_failed:
        failed_companies = ", ".join(
            str(s["company"]) for s in company_summaries if s.get("failed")
        )
        company_suffix += (
            f"\n[yellow]Warning:[/yellow] some company-dependent values failed to "
            f"write (company {failed_companies}); see the "
            f"[bold]*_company_*_fail.csv[/bold] file(s) above."
        )
    secondary_failed = translations_failed or company_failed
    failure_kinds = ", ".join(
        k
        for k, f in (("translation", translations_failed), ("company", company_failed))
        if f
    )
    banner_border = "yellow" if secondary_failed else "green"

    if is_truly_successful:
        if final_deferred:  # It was a two-pass import
            summary = (
                f"Records: {stats.get('total_records', 0)}, "
                f"Processed: {stats.get('created_records', 0)}, "
                f"Updated relations: {stats.get('updated_relations', 0)}"
                f"\n{throughput_line}"
            )
            head = "Import Complete" + (
                f" (with {failure_kinds} failures)" if secondary_failed else ""
            )
            title = (
                f"[bold {banner_border}]{head} for "
                f"[cyan]{model}[/cyan][/bold {banner_border}]"
            )
            Console().print(
                Panel(
                    summary + company_suffix,
                    title=title,
                    border_style=banner_border,
                    expand=False,
                )
            )
        else:  # Single pass
            head = "Import Complete" + (
                f" (with {failure_kinds} failures)" if secondary_failed else ""
            )
            Console().print(
                Panel(
                    f"Import for [cyan]{model}[/cyan] finished successfully."
                    f"\n{throughput_line}" + company_suffix,
                    title=f"[bold {banner_border}]{head}[/bold {banner_border}]",
                    border_style=banner_border,
                )
            )
    else:
        num_imported = len(id_map)
        # Count the fail file (quote-aware): it is what this message points at and
        # it holds BOTH passes' failures. stats["failed_records"] is pass-1 only,
        # so a clean pass 1 + failing pass 2 would wrongly read as 0. QUOTE_ALL
        # means an error with hard newlines spans several physical lines, so the
        # old `_count_lines - 1` overcounted. Count in the SAME unit as
        # `num_imported` (records): in o2m `len(id_map)` is one id per parent, so
        # failures must be parent records too — the continuation line rows are
        # reported separately, never folded into the failure count.
        num_failed, fail_line_rows = _count_fail_records(
            fail_output_file, separator, encoding, o2m
        )
        fail_line_suffix = f" ({fail_line_rows} line row(s))" if fail_line_rows else ""
        # Group the failures by *who decides* (#299), read back from the fail
        # file — a decoupled, post-hoc tally that never touches the counters.
        bucket_counts = buckets.bucket_counts_from_fail_file(
            fail_output_file, separator, encoding
        )
        bucket_suffix = ""
        if bucket_counts:
            parts = ", ".join(
                f"{name}: {count}"
                for name, count in sorted(
                    bucket_counts.items(), key=lambda kv: (-kv[1], kv[0])
                )
            )
            bucket_suffix = f"\nBy bucket — {parts}."
        Console().print(
            Panel(
                f"Partial import for [cyan]{model}[/cyan]: "
                f"[green]{num_imported}[/green] succeeded, "
                f"[red]{num_failed}[/red] failed{fail_line_suffix}. "
                f"See {fail_output_file} for failed records."
                f"\n{throughput_line}" + bucket_suffix + company_suffix,
                title="[bold yellow]Import Partially Complete[/bold yellow]",
            )
        )

    # Guardrail (#188): Odoo's load() does not auto-create default variants, so a
    # product.template import can silently leave templates unusable. Warn (or fix
    # with --fix-missing-variants) for the just-imported templates. Runs whenever
    # any records were imported (id_map), including partially-successful imports.
    if model == "product.template" and id_map:
        from .lib.actions.variant_manager import check_missing_variants_after_import

        check_missing_variants_after_import(
            config, model, id_map, fix=fix_missing_variants
        )

    _rm_temp(parquet_temp)
    _rm_temp(review_temp)
    return id_map


def run_import_for_migration(
    config: str | dict[str, Any],
    model: str,
    header: list[str],
    data: list[list[Any]],
    worker: int = 1,
    batch_size: int = 10,
    fail_file: str | None = None,
) -> tuple[bool, dict[str, int]]:
    """Orchestrates the data import process from in-memory data.

    This function adapts in-memory data to the file-based import engine by
    writing the data to a temporary file. This allows it to leverage all the
    robust features of the main importer.

    Args:
        config (str): Path to the connection configuration file.
        model (str): The Odoo model to import data into.
        header (list[str]): A list of strings representing the column headers.
        data (list[list[Any]]): A list of lists representing the data rows.
        worker (int): The number of simultaneous connections to use.
        batch_size (int): The number of records to process in each batch.
        fail_file (Optional[str]): Path to write rows that fail to import, so a
            migration never silently drops data. When None, no fail file is written.

    Returns:
        tuple[bool, dict[str, int]]: ``(overall_success, stats)`` from the import
        engine, so the caller can detect (and report) partial failures.
    """
    log.info("Starting data import from in-memory data...")
    tmp_path = ""
    success: bool = False
    stats: dict[str, int] = {}
    try:
        with tempfile.NamedTemporaryFile(
            mode="w+", delete=False, suffix=".csv", newline=""
        ) as tmp:
            writer = csv.writer(tmp)
            writer.writerow(header)
            writer.writerows(data)
            tmp_path = tmp.name
        log.info(f"In-memory data written to temporary file: {tmp_path}")
        success, stats = import_threaded.import_data(
            config=config,
            model=model,
            unique_id_field="id",  # Migration import assumes 'id'
            file_csv=tmp_path,
            fail_file=fail_file,
            # The temp file is written with csv.writer (comma-delimited); import_data
            # defaults to ';', so the separator must be set explicitly or the header
            # parses as a single column (#192).
            separator=",",
            context={
                "tracking_disable": True,
                "mail_create_nolog": True,
                "mail_notrack": True,
                "mail_activity_automation_skip": True,
            },
            max_connection=int(worker),
            batch_size=int(batch_size),
        )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    log.info("In-memory import process finished.")
    return success, stats
