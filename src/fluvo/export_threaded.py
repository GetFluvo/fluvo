"""Export thread.

This module contains the low-level, multi-threaded logic for exporting
data from an Odoo instance.
"""

import concurrent.futures
import csv
import json
import shutil
import sys
from pathlib import Path
from time import time
from typing import Any, cast

import httpx
import polars as pl
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
)

from .lib import cache, conf_lib
from .lib.clean_expr import sanitize_newlines as sanitize_newlines_expr
from .lib.internal.rpc_thread import RpcThread
from .lib.internal.tools import batch
from .lib.internal.ui import _show_error_panel
from .lib.odoo_lib import ODOO_TO_POLARS_MAP
from .logging_config import log, suppress_console_handler

# --- Fix for csv.field_size_limit OverflowError ---
max_int = sys.maxsize
decrement = True
while decrement:  # pragma: no cover
    decrement = False
    try:
        csv.field_size_limit(max_int)
    except OverflowError:
        max_int = int(max_int / 10)
        decrement = True


_EXPORT_ID_PREFIX = "__export__."
"""Prefix of the synthetic ids Odoo's ``export_data`` mints; not stable identity."""


def _preferred_xml_id(existing: str | None, candidate: str) -> str:
    """Choose one xml-id for a record that has several, deterministically.

    ``ir.model.data`` may hold more than one xml-id per record and does not return
    them in a guaranteed order. A real id is preferred over the synthetic
    ``__export__`` id a past export left behind; among ids of the same kind the
    lexicographically smallest wins. The choice is a pure function of the ids, so
    two instances that share an id settle on the same one and a read-path compare
    matches them instead of reporting a false difference.

    Args:
        existing: The id chosen so far, or ``None`` if this is the first seen.
        candidate: Another xml-id for the same record.

    Returns:
        str: The preferred of the two.
    """
    if existing is None:
        return candidate
    existing_synthetic = existing.startswith(_EXPORT_ID_PREFIX)
    candidate_synthetic = candidate.startswith(_EXPORT_ID_PREFIX)
    if existing_synthetic != candidate_synthetic:
        return existing if candidate_synthetic else candidate
    return min(existing, candidate)


class RPCThreadExport(RpcThread):
    """Export Thread handler with automatic batch resizing on MemoryError.

    This class manages worker threads for exporting data from Odoo. It includes
    a fallback mechanism that automatically splits and retries batches if the
    Odoo server runs out of memory processing a large request.
    """

    def __init__(
        self,
        max_connection: int,
        connection: Any,
        model: Any,
        header: list[str],
        fields_info: dict[str, dict[str, Any]],
        context: dict[str, Any] | None = None,
        technical_names: bool = False,
        is_hybrid: bool = False,
    ) -> None:
        """Initializes the export thread handler.

        Args:
            max_connection: The maximum number of concurrent connections.
            connection: The odoolib connection object.
            model: The odoolib model object for making RPC calls.
            header: A list of field names to export.
            fields_info: A dictionary containing type and relation metadata.
            context: The Odoo context to use for the export.
            technical_names: If True, uses `model.read()` for raw database
                values.
            is_hybrid: If True, enables enrichment of `read` data with XML IDs.
        """
        super().__init__(max_connection)
        self.connection = connection
        self.model = model
        self.header = header
        self.fields_info = fields_info
        self.context = context or {}
        self.technical_names = technical_names
        self.is_hybrid = is_hybrid
        self.has_failures = False
        self.failed_ids: list[int] = []

    def _enrich_with_xml_ids(  # noqa: C901
        self,
        raw_data: list[dict[str, Any]],
        enrichment_tasks: list[dict[str, Any]],
    ) -> None:
        """Fetch XML IDs for related fields and enrich the raw_data in-place.

        Handles both many2one and many2many/one2many fields:
        - many2one: Returns a single XML ID string
        - many2many/one2many: Returns comma-separated XML IDs for all related records
        """
        ir_model_data = self.connection.get_model("ir.model.data")
        for task in enrichment_tasks:
            relation_model = task["relation"]
            source_field = task["source_field"]
            relation_type = task.get("relation_type", "many2one")
            if not relation_model or not isinstance(source_field, str):
                continue

            # Collect all related IDs based on field type
            related_ids: set[int] = set()
            for rec in raw_data:
                val = rec.get(source_field)
                if not val:
                    continue
                if relation_type in ("many2many", "one2many"):
                    # many2many/one2many: list of IDs [id1, id2, ...]
                    if isinstance(val, list):
                        related_ids.update(val)
                else:
                    # many2one: tuple (id, display_name)
                    if isinstance(val, (list, tuple)) and val:
                        related_ids.add(val[0])

            if not related_ids:
                continue

            xml_id_data = ir_model_data.search_read(
                [("model", "=", relation_model), ("res_id", "in", list(related_ids))],
                ["res_id", "module", "name"],
            )
            # Build the mapping. search_read order is not guaranteed, so a record
            # with more than one xml-id is resolved deterministically (see
            # :func:`_preferred_xml_id`): a real id over a synthetic ``__export__``
            # one, and among equals the smallest — so two instances that share an
            # id settle on the same one and a compare matches.
            db_id_to_xml_id: dict[int, str] = {}
            for item in xml_id_data:
                res_id = item["res_id"]
                candidate = f"{item['module']}.{item['name']}"
                db_id_to_xml_id[res_id] = _preferred_xml_id(
                    db_id_to_xml_id.get(res_id), candidate
                )

            # Assign XML IDs to records
            for record in raw_data:
                related_val = record.get(source_field)
                if relation_type in ("many2many", "one2many"):
                    # many2many/one2many: join all XML IDs with comma
                    if isinstance(related_val, list) and related_val:
                        xml_ids = [
                            db_id_to_xml_id[rid]
                            for rid in related_val
                            if rid in db_id_to_xml_id
                        ]
                        record[task["target_field"]] = (
                            ",".join(xml_ids) if xml_ids else None
                        )
                    else:
                        record[task["target_field"]] = None
                else:
                    # many2one: single XML ID
                    xml_id = None
                    if isinstance(related_val, (list, tuple)) and related_val:
                        xml_id = db_id_to_xml_id.get(related_val[0])
                    record[task["target_field"]] = xml_id

    def _format_batch_results(
        self, raw_data: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Format the raw/enriched data to match the requested header."""
        processed_data = []
        for record in raw_data:
            new_record: dict[str, Any] = {}
            for field in self.header:
                if field in record:
                    value = record[field]
                    if isinstance(value, (list, tuple)) and value:
                        # A many2one reads back as [id, display_name]; take the
                        # name. A many2many/one2many reads back as a list of ids
                        # ([id1, id2, ...]) — joining them with a comma, as the
                        # '/.id' branch below does, avoids an IndexError on a
                        # single id and silently picking the second on two.
                        if (
                            len(value) == 2
                            and isinstance(value[0], int)
                            and isinstance(value[1], str)
                        ):
                            new_record[field] = value[1]
                        else:
                            new_record[field] = ",".join(str(v) for v in value)
                    else:
                        new_record[field] = value
                else:
                    base_field = field.split("/")[0].replace(".id", "id")
                    value = record.get(base_field)
                    if field == ".id":
                        new_record[".id"] = record.get("id")
                    elif field.endswith("/.id"):
                        # Handle different relational field types:
                        # - many2one: returns [id, name] list - take first element
                        # - many2many/one2many: returns [id1, id2, ...] list - join all
                        if isinstance(value, (list, tuple)) and value:
                            # Check if it's many2one: [id, display_name] format
                            # many2one has exactly 2 elements with second being str
                            if (
                                len(value) == 2
                                and isinstance(value[0], int)
                                and isinstance(value[1], str)
                            ):
                                # many2one: extract just the ID
                                new_record[field] = value[0]
                            else:
                                # many2many/one2many: list of IDs - join with comma
                                new_record[field] = ",".join(str(v) for v in value)
                        else:
                            new_record[field] = value if value else None
                    else:
                        new_record[field] = None
            processed_data.append(new_record)
        return processed_data

    def _execute_batch_with_retry(
        self, ids_to_export: list[int], num: int | str, e: Exception
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """Splits the batch and recursively retries on network errors."""
        if len(ids_to_export) > 1:
            log.warning(
                f"Batch {num} failed with a network error ({e}). This is "
                "often a server timeout on large batches. Automatically "
                "splitting the batch and retrying."
            )
            mid_point = len(ids_to_export) // 2
            results_a, ids_a = self._execute_batch(
                ids_to_export[:mid_point], f"{num}-a"
            )
            results_b, ids_b = self._execute_batch(
                ids_to_export[mid_point:], f"{num}-b"
            )
            return results_a + results_b, ids_a + ids_b
        else:
            log.error(
                f"Export for record ID {ids_to_export[0]} in batch {num} "
                f"failed permanently after a network error: {e}",
                exc_info=True,
            )
            self.has_failures = True
            self.failed_ids.append(ids_to_export[0])
            return [], []

    def _execute_batch(
        self, ids_to_export: list[int], num: int | str
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """Executes the export for a single batch of IDs.

        This method attempts to fetch data for the given IDs. If it detects a
        network or memory error from the Odoo server, it splits the batch in
        half and calls itself recursively on the smaller sub-batches.

        Args:
            ids_to_export: A list of Odoo record IDs to export.
            num: The batch number, used for logging.

        Returns:
            A tuple containing:
            - A list of dictionaries representing the exported records.
            - A list of the database IDs that were successfully processed.
            Returns an empty list if the batch fails permanently.
        """
        start_time = time()
        log.debug(f"Exporting batch {num} with {len(ids_to_export)} records...")
        try:
            # Determine the fields to read and if enrichment is needed
            read_fields, enrichment_tasks = set(), []
            if not self.technical_names and not self.is_hybrid:
                # Use export_data for simple cases
                exported_data = self.model.export_data(
                    ids_to_export, self.header, context=self.context
                ).get("datas", [])
                return [
                    dict(zip(self.header, row, strict=False)) for row in exported_data
                ], ids_to_export

            for field in self.header:
                base_field = field.split("/")[0].replace(".id", "id")
                read_fields.add(base_field)
                if self.is_hybrid and "/" in field and not field.endswith("/.id"):
                    enrichment_tasks.append(
                        {
                            "source_field": base_field,
                            "target_field": field,
                            "relation": self.fields_info[field].get("relation"),
                            "relation_type": self.fields_info[field].get(
                                "relation_type", "many2one"
                            ),
                        }
                    )
            # Ensure 'id' is always present for session tracking
            read_fields.add("id")

            # Fetch the raw data using the read method. Pass the context so this
            # path honours it too (e.g. 'lang' for translated fields, #282) — the
            # export_data path above already does, and dropping it here silently
            # returned default-language values for technical/hybrid exports.
            raw_data = cast(
                list[dict[str, Any]],
                self.model.read(ids_to_export, list(read_fields), context=self.context),
            )
            if not raw_data:
                return [], []

            # Enrich with XML IDs if in hybrid mode
            if enrichment_tasks:
                self._enrich_with_xml_ids(raw_data, enrichment_tasks)

            processed_ids = [
                rec["id"] for rec in raw_data if isinstance(rec.get("id"), int)
            ]
            return self._format_batch_results(raw_data), processed_ids

        except (
            httpx.ReadError,
            httpx.ReadTimeout,
        ) as e:
            # --- Resilient network error handling ---
            return self._execute_batch_with_retry(ids_to_export, num, e)

        except Exception as e:
            # --- MemoryError handling ---
            error_data = (
                e.args[0].get("data", {})
                if e.args and isinstance(e.args[0], dict)
                else {}
            )
            is_memory_error = error_data.get("name") == "builtins.MemoryError"
            if is_memory_error and len(ids_to_export) > 1:
                log.warning(
                    f"Batch {num} ({len(ids_to_export)} records) failed with "
                    f"MemoryError. Splitting and retrying..."
                )
                mid_point = len(ids_to_export) // 2
                results_a, ids_a = self._execute_batch(
                    ids_to_export[:mid_point], f"{num}-a"
                )
                results_b, ids_b = self._execute_batch(
                    ids_to_export[mid_point:], f"{num}-b"
                )
                return results_a + results_b, ids_a + ids_b
            else:
                log.error(
                    f"Export for batch {num} ({len(ids_to_export)} records) "
                    f"failed permanently: {e}",
                    exc_info=True,
                )
                self.has_failures = True
                self.failed_ids.extend(ids_to_export)
                return [], []
        finally:
            log.debug(f"Batch {num} finished in {time() - start_time:.2f}s.")

    def launch_batch(self, data_ids: list[int], batch_number: int) -> None:
        """Submits a batch of IDs to be exported by a worker thread.

        Args:
            data_ids: The list of record IDs to process in this batch.
            batch_number: The sequential number of this batch.
        """
        self.spawn_thread(self._execute_batch, [data_ids, batch_number])


def _initialize_export(  # noqa: C901
    config: str | dict[str, Any],
    model_name: str,
    header: list[str],
    technical_names: bool,
) -> tuple[Any | None, Any | None, dict[str, dict[str, Any]] | None]:
    """Connects to Odoo and fetches field metadata, including relations."""
    log.debug("Starting metadata initialization.")
    try:
        if isinstance(config, dict):
            connection = conf_lib.get_connection_from_dict(config)
        else:
            connection = conf_lib.get_connection_from_config(config)
        model_obj = connection.get_model(model_name)
        fields_for_metadata = sorted(
            list(
                {f.split("/")[0].replace(".id", "id") for f in header if f != ".id"}
                | {"id"}
            )
        )
        field_metadata = model_obj.fields_get(fields_for_metadata)
        fields_info = {}
        missing_fields: list[str] = []
        for original_field in header:
            base_field = original_field.split("/")[0]
            meta = field_metadata.get(base_field)

            if not meta and original_field != ".id":
                # Fail fast (#253): previously this warned and created an empty
                # column, which then crashed deep in the batch transform ("cannot
                # cast List type ... to String") after fetching every record. Collect
                # the bad fields and abort cleanly below, before any records are read.
                missing_fields.append(original_field)

            field_type = "char"
            if meta:
                field_type = meta["type"]
            if original_field == ".id":
                field_type = "integer"
            elif original_field.endswith("/.id"):
                # For many2many/one2many, /.id returns comma-separated IDs (string)
                # For many2one, /.id returns a single integer
                if meta and meta.get("type") in ("many2many", "one2many"):
                    field_type = "char"
                else:
                    field_type = "integer"
            elif original_field == "id":
                field_type = "integer" if technical_names else "char"
            fields_info[original_field] = {"type": field_type}
            if meta and meta.get("relation"):
                fields_info[original_field]["relation"] = meta["relation"]
            # Store the original relation type for proper handling in enrichment
            if meta and meta.get("type") in ("many2one", "many2many", "one2many"):
                fields_info[original_field]["relation_type"] = meta["type"]
        if missing_fields:
            _show_error_panel(
                "Fields Not Found",
                f"These fields do not exist on model '{model_name}':\n"
                + "\n".join(f"  - {f}" for f in missing_fields)
                + "\n\nExport aborted — nothing was written. Fix the field list "
                "(check the names, and that the module providing them is installed), "
                "then re-run.",
            )
            log.error(
                f"Export aborted: fields not found on '{model_name}': {missing_fields}"
            )
            return None, None, None

        log.debug(f"Successfully initialized metadata. Fields info: {fields_info}")
        return connection, model_obj, fields_info
    except Exception as e:
        log.error(f"Failed during metadata initialization. Error: {e}", exc_info=True)
        return None, None, None


def _clean_batch(batch_data: list[dict[str, Any]]) -> pl.DataFrame:
    """Converts a batch of data to a DataFrame without complex cleaning."""
    if not batch_data:
        return pl.DataFrame()
    return pl.DataFrame(batch_data, infer_schema_length=None)


def _clean_and_transform_batch(  # noqa: C901
    df: pl.DataFrame,
    field_types: dict[str, str],
    polars_schema: dict[str, pl.DataType],
    sanitize_newlines: str | None = None,
) -> pl.DataFrame:
    """Runs a multi-stage cleaning and transformation pipeline on a DataFrame.

    Args:
        df: The DataFrame to clean and transform.
        field_types: Mapping of field names to Odoo field types.
        polars_schema: Target Polars schema for the DataFrame.
        sanitize_newlines: If provided, replace newlines in string columns with
            this string (e.g., " | "). Prevents CSV corruption from embedded
            newlines in text fields. Default: None (no sanitization).
    """
    # Step 1: Convert any list-type or object-type columns to strings FIRST.
    transform_exprs = []
    for col_name in df.columns:
        if df[col_name].dtype in (pl.List, pl.Object):
            transform_exprs.append(pl.col(col_name).cast(pl.String))
    if transform_exprs:
        df = df.with_columns(transform_exprs)

    # Step 1.5: Sanitize newlines in string columns if requested (#187)
    if sanitize_newlines is not None:
        string_field_types = {"char", "text", "html", "selection"}
        sanitize_exprs = []
        for field_name, field_type in field_types.items():
            if field_name in df.columns and field_type in string_field_types:
                sanitize_exprs.append(
                    sanitize_newlines_expr(field_name, sanitize_newlines).alias(
                        field_name
                    )
                )
        if sanitize_exprs:
            df = df.with_columns(sanitize_exprs)

    # Step 2: Now that lists are gone, it's safe to clean up 'False' values.
    false_cleaning_exprs = []
    for field_name, field_type in field_types.items():
        if field_name in df.columns and field_type != "boolean":
            false_cleaning_exprs.append(
                pl.when(pl.col(field_name) == False)  # noqa: E712
                .then(None)
                .otherwise(pl.col(field_name))
                .alias(field_name)
            )
    if false_cleaning_exprs:
        df = df.with_columns(false_cleaning_exprs)

    # Step 3: Handle boolean string conversions.
    bool_cols_to_convert = [
        k
        for k, v in polars_schema.items()
        if v.base_type() == pl.Boolean and k in df.columns and df[k].dtype != pl.Boolean
    ]
    if bool_cols_to_convert:
        conversion_exprs = [
            pl.when(
                pl.col(c)
                .cast(pl.String, strict=False)
                .str.to_lowercase()
                .is_in(["true", "1", "t", "yes"])
            )
            .then(True)
            .otherwise(False)
            .alias(c)
            for c in bool_cols_to_convert
        ]
        df = df.with_columns(conversion_exprs)

    # Step 4: Ensure all schema columns exist before the final cast.
    for col_name in polars_schema:
        if col_name not in df.columns:
            df = df.with_columns(
                pl.lit(None, dtype=polars_schema[col_name]).alias(col_name)
            )

    # Step 5: Final cast to the target schema.
    casted_df = df.cast(polars_schema, strict=False)  # type: ignore[arg-type]
    return casted_df.select(list(polars_schema.keys()))


#: Temporary join column, so enrichment never depends on the source column's dtype.
_RES_ID_COLUMN = "__fluvo_res_id"


def _enrich_main_df_with_xml_ids(
    df: pl.DataFrame, connection: Any, model_name: str
) -> pl.DataFrame:
    """Replace the batch's numeric record ids with their external ids.

    The database ids are read from ``.id`` when the caller asked for that
    column, and from ``id`` itself otherwise — the latter is the case the read
    path reaches when nothing but a ``selection`` or ``binary`` field in the
    header forced it (#339), where ``id`` would otherwise be emitted as a
    database id and silently create duplicates on re-import.

    Args:
        df: The Polars DataFrame to enrich. Must contain ``.id`` or ``id``.
        connection: The active Odoo connection object.
        model_name: The name of the Odoo model being exported.

    Returns:
        pl.DataFrame: The enriched frame -- ``id`` holds external ids, and no
        column is added or removed. ``.id``, when present, is preserved.
    """
    source_column = ".id" if ".id" in df.columns else "id"
    if source_column not in df.columns:
        log.warning(
            "Neither '.id' nor 'id' is present; cannot perform main XML ID enrichment."
        )
        return df

    ids = df.get_column(source_column).cast(pl.Int64, strict=False)
    db_ids = ids.unique().drop_nulls().to_list()
    if not db_ids:
        log.debug("No database IDs found to enrich; ensuring 'id' is empty.")
        return df.with_columns(pl.lit(None, dtype=pl.String).alias("id"))

    log.info(f"Fetching XML IDs for {len(db_ids)} main records...")
    ir_model_data = connection.get_model("ir.model.data")
    xml_id_data = ir_model_data.search_read(
        [("model", "=", model_name), ("res_id", "in", db_ids)],
        ["res_id", "module", "name"],
        context={"active_test": False},
    )

    if not xml_id_data:
        log.warning(
            f"No XML IDs found for the exported {model_name} records. Their 'id' "
            "column is empty: re-importing those rows creates new records rather "
            "than updating them."
        )
        return df.with_columns(pl.lit(None, dtype=pl.String).alias("id"))

    # Resolve a record that has several xml-ids deterministically, the same way
    # as the relation enrichment (see :func:`_preferred_xml_id`): a real id before
    # a synthetic ``__export__`` one, and the smallest among equals. Sorting on
    # that key and keeping the first makes the choice independent of the
    # (unordered) search_read, so two instances that share an id agree on it.
    df_xml_ids = (
        pl.from_dicts(xml_id_data)
        .with_columns(
            pl.format("{}.{}", pl.col("module"), pl.col("name")).alias("xml_id")
        )
        .select(pl.col("res_id").cast(pl.Int64), "xml_id")
        .with_columns(pl.col("xml_id").str.starts_with(_EXPORT_ID_PREFIX).alias("_syn"))
        .sort(["res_id", "_syn", "xml_id"])
        .unique(subset=["res_id"], keep="first", maintain_order=True)
        .drop("_syn")
    )

    # Join on a temporary column so 'id' can be the source and the target.
    df_enriched = (
        df.with_columns(ids.alias(_RES_ID_COLUMN))
        .join(df_xml_ids, left_on=_RES_ID_COLUMN, right_on="res_id", how="left")
        .with_columns(pl.col("xml_id").alias("id"))
        .drop("xml_id", _RES_ID_COLUMN, strict=False)
        .select(df.columns)
    )
    missing = df_enriched.get_column("id").null_count()
    if missing:
        log.warning(
            f"{missing} record(s) in this batch have no external id, so their "
            "'id' column is empty. Re-importing those rows creates new records "
            "rather than updating them."
        )
    return df_enriched


def _process_export_batches(  # noqa: C901, D417
    rpc_thread: "RPCThreadExport",
    total_ids: int,
    model_name: str,
    output: str | None,
    fields_info: dict[str, dict[str, Any]],
    separator: str,
    streaming: bool,
    session_dir: Path | None,
    is_resuming: bool,
    encoding: str,
    enrich_main_xml_id: bool = False,
    sanitize_newlines: str | None = None,
) -> pl.DataFrame | None:
    """Processes exported batches.

    Uses streaming for large files if requested,
    otherwise concatenates in memory for best performance.

    Args:
        sanitize_newlines: If provided, replace newlines in string columns with
            this string (e.g., " | "). Prevents CSV corruption from embedded
            newlines in text fields.
    """
    field_types = {k: v.get("type", "char") for k, v in fields_info.items()}
    polars_schema: dict[str, pl.DataType] = {
        field: ODOO_TO_POLARS_MAP.get(odoo_type, pl.String)()
        for field, odoo_type in field_types.items()
    }
    if polars_schema:
        polars_schema = {
            k: v() if isinstance(v, type) and issubclass(v, pl.DataType) else v
            for k, v in polars_schema.items()
        }

    all_cleaned_dfs: list[pl.DataFrame] = []
    header_written = False
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}", justify="right"),
        BarColumn(bar_width=None),
        "[progress.percentage]{task.percentage:>3.0f}%",
        TextColumn("•"),
        TextColumn("[green]{task.completed} of {task.total} records"),
        TextColumn("•"),
        TimeRemainingColumn(),
    )
    try:
        with suppress_console_handler(), progress:
            task = progress.add_task(
                f"[cyan]Exporting {model_name}...", total=total_ids
            )
            for future in concurrent.futures.as_completed(rpc_thread.futures):
                try:
                    batch_result, completed_ids = future.result()
                    if not batch_result:
                        continue

                    # --- Session State Update ---
                    if session_dir and completed_ids:
                        with (session_dir / "completed_ids.txt").open("a") as f:
                            for record_id in completed_ids:
                                f.write(f"{record_id}\n")
                    # --- End Session State Update ---

                    df = _clean_batch(batch_result)
                    if df.is_empty():
                        continue

                    final_batch_df = _clean_and_transform_batch(
                        df, field_types, polars_schema, sanitize_newlines
                    )

                    if enrich_main_xml_id:
                        final_batch_df = _enrich_main_df_with_xml_ids(
                            final_batch_df, rpc_thread.connection, model_name
                        )

                    if output and streaming:
                        if not header_written:
                            if is_resuming:
                                with open(
                                    output, "a", newline="", encoding=encoding
                                ) as f:
                                    final_batch_df.write_csv(
                                        f,
                                        separator=separator,
                                        include_header=False,
                                    )
                            else:
                                final_batch_df.write_csv(
                                    output,
                                    separator=separator,
                                    include_header=True,
                                )
                            header_written = True
                        else:
                            with open(output, "a", newline="", encoding=encoding) as f:
                                final_batch_df.write_csv(
                                    f, separator=separator, include_header=False
                                )
                    else:
                        all_cleaned_dfs.append(final_batch_df)
                    progress.update(task, advance=len(batch_result))
                except Exception as e:
                    log.error(f"A task in a worker thread failed: {e}", exc_info=True)
                    rpc_thread.has_failures = True
    except KeyboardInterrupt:  # pragma: no cover
        log.warning("\nExport process interrupted by user. Shutting down workers...")
        rpc_thread.executor.shutdown(wait=True, cancel_futures=True)
        log.error("Export aborted.")
        return None

    rpc_thread.executor.shutdown(wait=True)

    if rpc_thread.has_failures:
        failed_count = len(rpc_thread.failed_ids)
        log.error(
            f"Export finished with errors. {failed_count} record(s) could not "
            "be exported. Check the logs above for details."
        )
        if rpc_thread.failed_ids:
            # Show first 20 failed IDs to avoid flooding the log
            sample_ids = rpc_thread.failed_ids[:20]
            log.error(f"Failed record IDs (first 20): {sample_ids}")
            if failed_count > 20:
                log.error(f"... and {failed_count - 20} more failed records.")
    if output and streaming:
        log.info(f"Streaming export complete. Data written to {output}")
        return None
    if not all_cleaned_dfs:
        log.warning("No data was returned from the export.")
        # Adjust schema for empty DataFrame if enrichment was active
        if enrich_main_xml_id:
            # The .id column is correctly typed as Int64. The id column, which
            # would also be Int64, needs its type changed to String for the header.
            polars_schema["id"] = pl.String()
        empty_df = pl.DataFrame(schema=polars_schema)
        if output:
            if is_resuming:
                with open(output, "a", newline="", encoding=encoding) as f:
                    empty_df.write_csv(f, separator=separator, include_header=False)
            else:
                empty_df.write_csv(output, separator=separator)
        return empty_df

    final_df = pl.concat(all_cleaned_dfs)
    if output:
        log.info(f"Writing {len(final_df)} records to {output}...")
        if is_resuming:
            with open(output, "a", newline="", encoding=encoding) as f:
                final_df.write_csv(f, separator=separator, include_header=False)
        else:
            final_df.write_csv(output, separator=separator)

        if not rpc_thread.has_failures:
            log.info("Export complete.")
    else:
        log.info("In-memory export complete.")
    return final_df


def _determine_export_strategy(
    config: str | dict[str, Any],
    model: str,
    header: list[str],
    technical_names: bool,
    allow_export_xmlids: bool = False,
) -> tuple[
    Any | None,
    Any | None,
    dict[str, dict[str, Any]] | None,
    bool,
    bool,
    bool,
]:
    """Perform pre-flight checks and determine the best export strategy."""
    preliminary_read_mode = technical_names or any(
        f.endswith("/.id") or f == ".id" for f in header
    )
    connection, model_obj, fields_info = _initialize_export(
        config, model, header, preliminary_read_mode
    )

    if not model_obj or not fields_info:
        return None, None, None, False, False, False

    has_read_specifiers = any(f.endswith("/.id") or f == ".id" for f in header)
    has_xml_id_specifiers = any(f.endswith("/id") for f in header)
    has_other_subfield_specifiers = any(
        "/" in f and not f.endswith("/id") and not f.endswith("/.id") for f in header
    )

    if has_read_specifiers and has_other_subfield_specifiers:
        invalid_fields = [
            f
            for f in header
            if "/" in f and not f.endswith("/id") and not f.endswith("/.id")
        ]
        log.error(
            "Mixing raw ID specifiers (e.g., '.id') with relational sub-fields "
            f"(e.g., {invalid_fields}) is not supported in hybrid mode. "
            "Only 'field/id' is allowed for enrichment."
        )
        return None, None, None, False, False, False

    technical_types = {"selection", "binary"}
    technical_fields = [
        name
        for name, info in fields_info.items()
        if info.get("type") in technical_types
    ]
    has_technical_fields = bool(technical_fields)
    is_hybrid = has_read_specifiers and has_xml_id_specifiers
    force_read_method = (
        technical_names or has_read_specifiers or is_hybrid or has_technical_fields
    )

    # --- Main record XML ID enrichment ---
    # 'id' must come back as an *external* id whenever the caller asked for 'id'
    # and the read path is in play, because the read path returns the database id
    # (#339). Before, this was gated on '.id' also being in the header, which
    # left the common case silent: a 'selection' or 'binary' field anywhere in
    # the header forces the read path on its own, so `--fields id,...,state`
    # emitted database ids, and re-importing that file created duplicates instead
    # of updating. --technical-names is the one case where raw database values
    # are the explicit request, so it keeps the old behaviour.
    enrich_main_xml_id = (
        "id" in header
        and force_read_method
        and (".id" in header or not technical_names)
    )

    if enrich_main_xml_id:
        source = ".id" if ".id" in header else "id"
        reason = (
            f"field(s) {technical_fields} force the read method"
            if has_technical_fields and not technical_names and not has_read_specifiers
            else "the read method is in use"
        )
        log.info(
            f"Main record XML ID enrichment activated ({reason}): '{source}' will "
            "be used to fetch and populate 'id' with external ids."
        )
    elif is_hybrid:
        log.info("Hybrid export mode activated. Using 'read' with XML ID enrichment.")
    elif has_technical_fields:
        log.info(
            f"Read method auto-enabled for 'selection' or 'binary' field(s) "
            f"{technical_fields}."
        )
    elif force_read_method:
        log.info("Exporting using 'read' method for raw database values.")
    else:
        log.info("Exporting using 'export_data' method for human-readable values.")
        # The export_data path is the only one that writes: Odoo mints an
        # ``__export__`` external id in ir.model.data for every record that has
        # none, for each ``id`` / ``<field>/id`` column. On a migration source —
        # usually a production database you are only meant to read — that is an
        # unintended write (the same cause #474 fixed for ``compare``). Refuse by
        # default; ``.id`` / ``<field>/.id`` read the database id without writing,
        # and ``--allow-export-xmlids`` is the explicit opt-in to the write.
        mints = [f for f in header if f == "id" or f.endswith("/id")]
        if mints and not allow_export_xmlids:
            fields = ", ".join(repr(f) for f in mints)
            _show_error_panel(
                "Export would write to the instance being read",
                f"Exporting {fields} uses Odoo's 'export_data', which creates an "
                "__export__ external id in ir.model.data for every record that "
                "has none — a write on the instance being read (usually a "
                "production source).\n\nExport aborted — nothing was written. To "
                "read the database id without writing, export '.id' / "
                "'<field>/.id' instead. If you really intend this write (for "
                "example exporting from a scratch database), pass "
                "--allow-export-xmlids.",
            )
            log.error(
                "Export aborted: %s would mint __export__ ids on the source; "
                "use '.id'/'<field>/.id' or pass --allow-export-xmlids.",
                fields,
            )
            return None, None, None, False, False, False

    if force_read_method and not is_hybrid:
        invalid_fields = [f for f in header if "/" in f and not f.endswith("/.id")]
        if invalid_fields:
            log.error(
                f"Mixing export-style specifiers {invalid_fields} "
                f"is not supported in pure 'read' mode."
            )
            return None, None, None, False, False, False

    return (
        connection,
        model_obj,
        fields_info,
        force_read_method,
        is_hybrid,
        enrich_main_xml_id,
    )


def _resume_existing_session(
    session_dir: Path, session_id: str
) -> tuple[list[int], int]:
    """Resumes an existing export session by loading completed IDs."""
    log.info(f"Resuming export session: {session_id}")
    all_ids_file = session_dir / "all_ids.json"
    if not all_ids_file.exists():
        log.error(
            f"Session file 'all_ids.json' not found in {session_dir}. "
            "Cannot resume. Please start a new export."
        )
        return [], 0

    with all_ids_file.open("r") as f:
        all_ids = set(json.load(f))

    completed_ids_file = session_dir / "completed_ids.txt"
    completed_ids: set[int] = set()
    if completed_ids_file.exists():
        with completed_ids_file.open("r") as f:
            completed_ids = {int(line.strip()) for line in f if line.strip()}

    ids_to_export = list(all_ids - completed_ids)
    total_record_count = len(all_ids)

    log.info(
        f"{len(completed_ids)} of {total_record_count} records already "
        f"exported. Fetching remaining {len(ids_to_export)} records."
    )
    return ids_to_export, total_record_count


def _create_new_session(
    model_obj: Any,
    domain: list[Any],
    context: dict[str, Any] | None,
    session_id: str,
    session_dir: Path,
) -> tuple[list[int], int]:
    """Creates a new export session and fetches initial record IDs."""
    log.info(f"Starting new export session: {session_id}")
    log.info(f"Searching for records to export in model '{model_obj.model_name}'...")
    ids = model_obj.search(domain, context=context)
    total_record_count = len(ids)

    all_ids_file = session_dir / "all_ids.json"
    with all_ids_file.open("w") as f:
        json.dump(ids, f)
    (session_dir / "completed_ids.txt").touch()

    return ids, total_record_count


def export_data(  # noqa: D417
    config: str | dict[str, Any],
    model: str,
    domain: list[Any],
    header: list[str],
    output: str | None,
    context: dict[str, Any] | None = None,
    max_connection: int = 1,
    batch_size: int = 1000,
    separator: str = ";",
    encoding: str = "utf-8",
    technical_names: bool = False,
    streaming: bool = False,
    resume_session: str | None = None,
    sanitize_newlines: str | None = None,
    allow_export_xmlids: bool = False,
) -> tuple[bool, str | None, int, pl.DataFrame | None]:
    """Exports data from an Odoo model, with support for resumable sessions.

    Args:
        sanitize_newlines: If provided, replace newlines in text fields with this
            string (e.g., " | "). Prevents CSV corruption from embedded newlines.
        allow_export_xmlids: Opt in to exporting ``id`` / ``<field>/id`` even
            though the ``export_data`` method then mints ``__export__`` external
            ids on the instance being read. Without it, such an export is refused.
    """
    session_id = resume_session or cache.generate_session_id(model, domain, header)
    session_dir = cache.get_session_dir(session_id)
    if not session_dir:
        return False, session_id, 0, None

    (
        connection,
        model_obj,
        fields_info,
        force_read_method,
        is_hybrid,
        enrich_main_xml_id,
    ) = _determine_export_strategy(
        config, model, header, technical_names, allow_export_xmlids
    )
    if not connection or not model_obj or not fields_info:
        return False, session_id, 0, None

    if streaming and not output:
        log.error("Streaming mode requires an output file path. Aborting.")
        return False, session_id, 0, None

    is_resuming = bool(resume_session)
    if is_resuming:
        ids_to_export, total_record_count = _resume_existing_session(
            session_dir, session_id
        )
    else:
        ids_to_export, total_record_count = _create_new_session(
            model_obj, domain, context, session_id, session_dir
        )

    if not ids_to_export:
        log.info("All records have already been exported. Nothing to do.")
        if output and not Path(output).exists():
            pl.DataFrame(schema=header).write_csv(output, separator=separator)
        if not is_resuming:
            shutil.rmtree(session_dir)
        return True, session_id, total_record_count, pl.DataFrame(schema=header)

    log.info(f"Processing {len(ids_to_export)} records in batches of {batch_size}.")
    id_batches = list(batch(ids_to_export, batch_size))

    rpc_thread = RPCThreadExport(
        max_connection=max_connection,
        connection=connection,
        model=model_obj,
        header=header,
        fields_info=fields_info,
        context=context,
        technical_names=force_read_method,
        is_hybrid=is_hybrid,
    )
    for i, id_batch in enumerate(id_batches):
        rpc_thread.launch_batch(list(id_batch), i)

    final_df = _process_export_batches(
        rpc_thread,
        total_ids=total_record_count,
        model_name=model,
        output=output,
        fields_info=fields_info,
        separator=separator,
        streaming=streaming,
        session_dir=session_dir,
        is_resuming=is_resuming,
        encoding=encoding,
        enrich_main_xml_id=enrich_main_xml_id,
        sanitize_newlines=sanitize_newlines,
    )

    # --- Finalization and Cleanup ---
    success = not rpc_thread.has_failures
    if success:
        log.info("Export complete, cleaning up session directory.")
        shutil.rmtree(session_dir)
    else:
        log.error(f"Export failed. Session data retained in: {session_dir}")

    return success, session_id, total_record_count, final_df
