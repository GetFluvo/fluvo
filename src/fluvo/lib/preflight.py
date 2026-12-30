"""This module provides a registry and functions for pre-flight checks.

These checks are run before the main import process to catch common,
systemic errors early (e.g., missing languages, incorrect configuration).
"""

import ast
import csv
import json
import re
from collections.abc import Callable
from typing import Any, cast

import polars as pl
from polars.exceptions import ColumnNotFoundError
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm

from fluvo.enums import PreflightMode

from ..logging_config import log
from . import cache, conf_lib, sort
from .actions import language_installer
from .internal.tools import to_xmlid
from .internal.ui import _show_error_panel, _show_warning_panel

# A registry to hold all pre-flight check functions
PREFLIGHT_CHECKS: list[Callable[..., bool]] = []

# Max ids per ``search``/``search_read`` domain when verifying references.
# One giant domain (e.g. 5 leaves per id OR-ed for ~149k ids) does not survive
# the RPC round-trip; chunking keeps every call small and resilient.
_REFERENCE_LOOKUP_CHUNK = 2000


def _handle_m2m_field(
    field_name: str,
    clean_field_name: str,
    field_info: dict[str, Any],
    df: pl.DataFrame,
) -> tuple[bool, dict[str, Any]]:
    """Handle many2many field processing and strategy selection."""
    # Check if required keys exist for many2many fields
    relation_table = field_info.get("relation_table")
    relation_field = field_info.get("relation_field")
    relation = field_info.get("relation")

    strategy_details = {}
    if relation_table and relation_field:
        # Always use write_tuple for many2many. The former
        # "direct_relational_import" path (selected at >= 500 links) could not
        # work: it wrote the temp CSV comma-delimited but re-imported it with the
        # ';' default, produced no id column, and targeted the SQL relation table
        # name instead of an Odoo model — so it raised mid-Pass-2 after Pass 1 had
        # committed. write_tuple handles any link count via batched (6,0) writes.
        strategy_details = {
            "strategy": "write_tuple",
            "relation_table": relation_table,
            "relation_field": relation_field,
            "relation": relation,
        }
    else:
        # Log a warning when relation information is incomplete
        log.warning(
            f"Field '{clean_field_name}' is missing relation_table or relation_field "
            f"in Odoo metadata. This may cause issues with relational import."
        )
        # Fallback strategy when relation information is incomplete
        # Fallback to 'write_tuple' strategy. The import process will later
        # attempt to derive the missing relational information.
        strategy_details = {
            "strategy": "write_tuple",
            "relation_table": relation_table,
            "relation_field": relation_field,
            "relation": relation,
        }

    return True, strategy_details


def register_check(func: Callable[..., bool]) -> Callable[..., bool]:
    """A decorator to register a new pre-flight check function."""
    PREFLIGHT_CHECKS.append(func)
    return func


@register_check
def connection_check(
    preflight_mode: "PreflightMode", config: str | dict[str, Any], **kwargs: Any
) -> bool:
    """Pre-flight check to verify connection to Odoo."""
    log.info("Running pre-flight check: Verifying Odoo connection...")
    try:
        if isinstance(config, dict):
            conf_lib.get_connection_from_dict(config)
        else:
            conf_lib.get_connection_from_config(config_file=config)
        log.info("Connection to Odoo successful.")
        return True
    except Exception as e:
        _show_error_panel(
            "Odoo Connection Error",
            f"Could not establish connection to Odoo. "
            f"Please check your configuration.\nError: {e}",
        )
        return False


def _preflight_connection(config: str | dict[str, Any]) -> Any:
    """Open an Odoo connection from a config path or dict.

    Args:
        config: Connection config path or dict.

    Returns:
        Any: An Odoo connection object.
    """
    if isinstance(config, dict):
        return conf_lib.get_connection_from_dict(config)
    return conf_lib.get_connection_from_config(config_file=config)


def _model_is_company_aware(header: list[str], odoo_fields: dict[str, Any]) -> bool:
    """True if the model has a ``company_id`` field or any company-dependent column.

    Args:
        header: The source CSV header.
        odoo_fields: ``fields_get`` metadata for the target model.

    Returns:
        bool: Whether this import can land records under a specific company.
    """
    if "company_id" in odoo_fields:
        return True
    return any(
        odoo_fields.get(col.split("/")[0], {}).get("company_dependent", False)
        for col in header
    )


def _count_data_rows(filename: str, separator: str, encoding: str) -> int:
    """Count data rows (excluding the header) in a CSV, quote-aware.

    Args:
        filename: Path to the CSV.
        separator: Field delimiter.
        encoding: File encoding.

    Returns:
        int: The number of data rows, or 0 if the file cannot be read. Best-effort;
            it only feeds a human-readable warning.
    """
    try:
        with open(filename, encoding=encoding, newline="") as f:
            reader = csv.reader(f, delimiter=separator)
            next(reader, None)  # header
            return sum(1 for _ in reader)
    except Exception:  # pragma: no cover - counting is best-effort for the message
        return 0


def _fmt_company(company_id: int, names: dict[int, str | None]) -> str:
    """Format a company as ``id "Name"`` (or just the id if the name is unknown).

    Args:
        company_id: The company database id.
        names: Mapping of company id to display name.

    Returns:
        str: The formatted company label.
    """
    name = names.get(company_id)
    return f'{company_id} "{name}"' if name else str(company_id)


def _resolve_company_names(
    config: str | dict[str, Any], ids: list[int]
) -> dict[int, str | None]:
    """Resolve ``res.company`` display names for the given ids (best-effort).

    Args:
        config: Connection config path or dict.
        ids: Company database ids to resolve.

    Returns:
        dict[int, Optional[str]]: Mapping of company id to name (empty on failure).
    """
    try:
        conn = _preflight_connection(config)
        recs = conn.get_model("res.company").read(list(ids), ["name"])
        if isinstance(recs, dict):
            recs = [recs]
        return {int(r["id"]): r.get("name") for r in recs}
    except Exception as e:  # pragma: no cover - names only enrich the message
        log.debug(f"Could not resolve company names: {e}")
        return {}


def _resolve_default_company(
    config: str | dict[str, Any],
) -> tuple[int | None, str | None]:
    """Resolve the connecting user's default company as ``(id, name)``.

    Args:
        config: Connection config path or dict.

    Returns:
        tuple[Optional[int], Optional[str]]: The default company id and display
            name, or ``(None, None)`` if it can't be resolved.
    """
    try:
        from .odoo_lib import current_uid

        conn = _preflight_connection(config)
        # current_uid works across protocols — conn.user_id is absent on json2.
        data = conn.get_model("res.users").read(current_uid(conn), ["company_id"])
        rec = data[0] if isinstance(data, list) else data
        company = rec.get("company_id")
        if isinstance(company, (list, tuple)) and company:
            name = str(company[1]) if len(company) > 1 else None
            return int(company[0]), name
        if isinstance(company, int):
            return company, None
    except Exception as e:  # pragma: no cover - resolution is best-effort
        log.debug(f"Could not resolve default company: {e}")
    return None, None


def _count_companies(config: str | dict[str, Any]) -> int | None:
    """Count the companies in the target database (best-effort).

    Args:
        config: Connection config path or dict.

    Returns:
        Optional[int]: The number of ``res.company`` records, or ``None`` if it
            can't be determined — in which case callers err on the safe side and
            treat the database as multi-company.
    """
    try:
        conn = _preflight_connection(config)
        return int(conn.get_model("res.company").search_count([]))
    except Exception as e:  # pragma: no cover - best-effort
        log.debug(f"Could not count companies: {e}")
        return None


@register_check
def company_context_check(
    preflight_mode: "PreflightMode",
    model: str,
    filename: str,
    config: str | dict[str, Any],
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Guard against silently importing into the wrong company (#255).

    Running a multi-company import without choosing a company is the single most
    damaging silent failure in the tool: every record lands under the connecting
    user's default company, the import succeeds, reconciliation passes, and the
    data is wrong in a way that is expensive to unpick. This check makes the
    company an explicit, on-the-record decision for any model with a ``company_id``
    field or company-dependent columns.

    Behaviour when the target is company-specific and no company was chosen:

    - **single-company database** (the risk doesn't exist): proceed quietly;
    - **multiple companies**: abort with a clear error by default, naming the
      default company that *would* be used and the record count — unless
      ``--allow-default-company`` was passed, in which case warn loudly and
      proceed.

    When a company was chosen (``--company-id`` / ``--all-companies``), it is
    recorded in the run summary and the import continues. The resolved company is
    always stored in ``import_plan['company_context']`` for the summary echo.

    Args:
        preflight_mode: The current pre-flight mode.
        model: The target Odoo model.
        filename: Path to the source CSV.
        config: Connection config path or dict.
        import_plan: Shared plan; the resolved company is stored under
            ``company_context`` so the importer can echo it in the summary.
        **kwargs: separator, encoding, context, allow_default_company.

    Returns:
        bool: ``False`` only when the database is multi-company, no company was
        chosen, and ``--allow-default-company`` was not passed (abort); ``True``
        otherwise.
    """
    separator = kwargs.get("separator", ";")
    encoding = kwargs.get("encoding", "utf-8")
    context = kwargs.get("context") or {}
    allow_default = kwargs.get("allow_default_company", False)

    header = _get_csv_header(filename, separator)
    if not header:
        return True  # header problems are reported by other checks
    odoo_fields = _fields_for_header(config, model, header)
    if not odoo_fields:
        return True  # connection / field errors are reported by other checks

    if not _model_is_company_aware(header, odoo_fields):
        return True

    n_rows = _count_data_rows(filename, separator, encoding)
    company_explicit = bool(context.get("allowed_company_ids"))

    if company_explicit:
        ids = [int(i) for i in context["allowed_company_ids"]]
        names = _resolve_company_names(config, ids)
        shown = ", ".join(_fmt_company(i, names) for i in ids)
        label = "Company" if len(ids) == 1 else "Companies"
        line = f"{label}: {shown} (explicit)"
        log.info(f"{line}; {n_rows} record(s).")
        import_plan["company_context"] = {"line": line, "explicit": True}
        return True

    # No company chosen. Resolve the default that WOULD be used.
    default_id, default_name = _resolve_default_company(config)
    if default_id is None:
        who = "the connecting user's default company"
    elif default_name:
        who = f'company {default_id} "{default_name}"'
    else:
        who = f"company {default_id}"

    # The wrong-company risk only exists with more than one company. Single-company
    # databases are unambiguous, so proceed quietly there. If the count can't be
    # determined, err on the safe side and treat it as multi-company.
    company_count = _count_companies(config)
    if company_count is not None and company_count <= 1:
        import_plan["company_context"] = {
            "line": f"Company: {who} (only company)",
            "explicit": False,
        }
        log.info(f"Single-company database; {n_rows} record(s) under {who}.")
        return True

    count_str = f"{company_count} companies" if company_count else "multiple companies"
    import_plan["company_context"] = {
        "line": f"Company: {who} (default — no --company-id given)",
        "explicit": False,
    }

    if allow_default:
        _show_warning_panel(
            "Using the default company",
            f"'{model}' is company-specific, this database has {count_str}, and no "
            "[bold]--company-id[/bold] / [bold]--all-companies[/bold] was given.\n\n"
            f"[bold red]{n_rows} record(s) will be created under {who}.[/bold red]"
            "\n\nProceeding because [bold]--allow-default-company[/bold] was set.",
        )
        log.warning(
            f"--allow-default-company: {n_rows} record(s) under {who} "
            f"({count_str} in the database)."
        )
        return True

    _show_error_panel(
        "Company required",
        f"'{model}' is company-specific and this database has {count_str}, but no "
        "[bold]--company-id[/bold] / [bold]--all-companies[/bold] was given. "
        f"[bold red]{n_rows} record(s) would be created under {who}[/bold red] — "
        "the most common silent migration error.\n\n"
        "Choose the company: [bold cyan]--company-id <id>[/bold cyan] (a database "
        "id or an XML id like 'base.main_company') or "
        "[bold cyan]--all-companies[/bold cyan].\n"
        "To deliberately use the default, pass "
        "[bold]--allow-default-company[/bold].",
    )
    return False


def _resolve_hierarchy_columns(filename: str, separator: str) -> tuple[str, str]:
    """Resolve the conventional ``id`` / ``parent_id`` columns from the header.

    A hierarchy file commonly addresses the parent via a relational suffix —
    ``parent_id/id`` (external id) or ``parent_id/.id`` (db id) — rather than a
    bare ``parent_id``. Matching only the bare name missed those columns, so a
    file whose children precede their parents was reported as having no
    hierarchy and the child rows failed at load (#391). Match by base field
    name (the part before ``/``), preferring the bare form, and fall back to the
    conventional names when the header cannot be read so existing behaviour and
    the "column absent → no hierarchy" guard in ``sort`` are preserved.

    Args:
        filename: Path to the source CSV file.
        separator: The field separator used in the CSV file.

    Returns:
        tuple[str, str]: The resolved ``(id_column, parent_column)`` header names.
    """

    def _match(header: list[str], base: str) -> str:
        bare = [c for c in header if c == base]
        if bare:
            return bare[0]
        suffixed = [c for c in header if c.split("/")[0] == base]
        return suffixed[0] if suffixed else base

    try:
        with open(filename, encoding="utf-8", newline="") as f:
            header = next(csv.reader(f, delimiter=separator))
    except (OSError, StopIteration, csv.Error):
        return "id", "parent_id"
    return _match(header, "id"), _match(header, "parent_id")


@register_check
def self_referencing_check(
    preflight_mode: "PreflightMode",
    filename: str,
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Detects self-referencing hierarchies and plans the sorting strategy."""
    if kwargs.get("o2m"):
        return True  # Skip this check if o2m is enabled

    log.info("Running pre-flight check: Detecting self-referencing hierarchy...")
    separator = kwargs.get("separator", ";")
    # Resolve the id / parent columns, tolerating relational suffixes such as
    # 'parent_id/id' (#391). 'id'/'parent_id' remain the conventional names.
    id_column, parent_column = _resolve_hierarchy_columns(filename, separator)
    result = sort.sort_for_self_referencing(
        filename,
        id_column=id_column,
        parent_column=parent_column,
        separator=separator,
    )
    if result is False:
        # This means there was an error in sort_for_self_referencing
        # The error would have been displayed by the function itself
        return False
    elif result:
        # This means sorting was performed and we have a file path
        log.info(
            "Detected self-referencing hierarchy on column '%s'. "
            "Planning one-pass sort strategy.",
            parent_column,
        )
        import_plan["strategy"] = "sort_and_one_pass_load"
        import_plan["id_column"] = id_column
        import_plan["parent_column"] = parent_column
        return True
    else:
        # result is None, meaning no hierarchy detected
        log.info("No self-referencing hierarchy detected.")
        return True


def _get_installed_languages(config: str | dict[str, Any]) -> set[str] | None:
    """Connects to Odoo and returns the set of installed language codes."""
    try:
        if isinstance(config, dict):
            connection = conf_lib.get_connection_from_dict(config)
        else:
            connection = conf_lib.get_connection_from_config(config)

        lang_obj = connection.get_model("res.lang")
        installed_langs_data = lang_obj.search_read([("active", "=", True)], ["code"])
        return {lang["code"] for lang in installed_langs_data}
    except Exception as e:
        error_message = str(e)
        title = "Odoo Connection Error"
        friendly_message = (
            "Could not fetch installed languages from Odoo. This usually means "
            "the connection details in your configuration file are incorrect.\n\n"
            "Please verify the following:\n"
            "  - [bold]hostname[/bold] is correct\n"
            "  - [bold]database[/bold] name is correct\n"
            "  - [bold]login[/bold] (username) is correct\n"
            "  - [bold]password[/bold] is correct\n\n"
            f"[bold]Original Error:[/bold] {error_message}"
        )
        _show_error_panel(title, friendly_message)
        return None


def _get_required_languages(filename: str, separator: str) -> list[str] | None:
    """Extracts the list of required languages from the source file."""
    try:
        lang_series = (
            pl.read_csv(
                filename,
                separator=separator,
                truncate_ragged_lines=True,
                infer_schema_length=0,  # Read all columns as strings
            )
            .get_column("lang")
            .unique()
            .drop_nulls()
        )
        # Filter out empty strings (polars Series filter takes a boolean mask)
        return lang_series.filter(lang_series != "").to_list()
    except ColumnNotFoundError:
        log.debug("No 'lang' column found in source file. Skipping language check.")
        return []
    except Exception as e:
        log.warning(
            f"Could not read languages from source file. Skipping check. Error: {e}"
        )
        return None


def _handle_missing_languages(
    config: str | dict[str, Any],
    missing_languages: set[str],
    headless: bool,
) -> bool:
    """Handles the process of installing missing languages."""
    console = Console(stderr=True, style="bold yellow")
    message = (
        "The following required languages are not installed in the target "
        f"database:\n\n"
        f"[bold red]{', '.join(sorted(list(missing_languages)))}[/bold red]"
        f"\n\nThis is likely to cause the import to fail."
    )
    console.print(
        Panel(
            message,
            title="Missing Languages Detected",
            border_style="yellow",
        )
    )

    if headless:
        log.info("--headless mode detected. Auto-confirming language installation.")
        if isinstance(config, dict):
            log.error("Language installation from a dict config is not supported.")
            return False
        return language_installer.run_language_installation(
            config, list(missing_languages)
        )

    if not Confirm.ask("Do you want to install them now?", default=True):
        log.warning("Language installation cancelled by user. Aborting import.")
        return False

    if isinstance(config, dict):
        log.error("Language installation from a dict config is not supported.")
        return False
    return language_installer.run_language_installation(config, list(missing_languages))


@register_check
def language_check(
    preflight_mode: PreflightMode,
    model: str,
    filename: str,
    config: str | dict[str, Any],
    headless: bool,
    **kwargs: Any,
) -> bool:
    """Pre-flight check to verify that all required languages are installed."""
    if preflight_mode == PreflightMode.FAIL_MODE or model not in (
        "res.partner",
        "res.users",
    ):
        log.debug("Skipping language pre-flight check.")
        return True

    log.info("Running pre-flight check: Verifying required languages...")

    required_languages = _get_required_languages(filename, kwargs.get("separator", ";"))
    if required_languages is None or not required_languages:
        return True

    installed_languages = _get_installed_languages(config)
    if installed_languages is None:
        return False

    missing_languages = set(required_languages) - installed_languages
    if not missing_languages:
        log.info("All required languages are installed.")
        return True

    return _handle_missing_languages(config, missing_languages, headless)


def _extract_odoo_error_message(error: Exception) -> str:
    """Pull the human-readable message out of an Odoo RPC error.

    Odoo RPC faults arrive as a deeply-nested structure whose ``str()`` is a full
    server-side traceback — useless to show a user in a panel. The one useful line
    is the fault's ``message``. Return that when it can be found, otherwise a
    trimmed first line.

    Args:
        error: The exception raised by the RPC call.

    Returns:
        str: A concise, human-readable error message.
    """
    # odoo-client-lib faults often carry the fault dict as the first arg.
    candidates = [error.args[0] if error.args else None, error]
    for candidate in candidates:
        if isinstance(candidate, dict):
            msg = candidate.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()

    text = str(error)
    # Fall back: pull "'message': '...'" out of a stringified fault dict.
    match = re.search(r"'message':\s*\"([^\"]+)\"", text) or re.search(
        r"'message':\s*'([^']+)'", text
    )
    if match:
        return match.group(1)

    first_line = text.strip().splitlines()[0] if text.strip() else text
    return first_line[:300]


def _get_odoo_fields(
    config: str | dict[str, Any],
    model: str,
    expected_fields: list[str] | None = None,
) -> dict[str, Any] | None:
    """Fetches the field schema for a given model from Odoo.

    Args:
        config: The path to the connection configuration file or a config dict.
        model: The target Odoo model name.
        expected_fields: Base field names the caller is about to validate against
            this schema. A cached schema that is missing one of them is treated as
            stale (a module providing the field was installed after the cache was
            written) and refetched once, rather than used to reject a field that
            exists on the live model (#356).

    Returns:
        A dictionary of the model's fields, or None on failure.
    """
    # 1. Try to load from cache first
    if isinstance(config, str):
        cached_fields = cache.load_fields_get_cache(config, model)
        if cached_fields:
            # Self-heal a stale cache. The fields cache has no server-side
            # invalidation, so a module installed after the file was written is
            # invisible to it forever. If a field the caller needs is absent from
            # the cached schema, the cache is stale — not the field — so refetch
            # once (overwriting the cache below) instead of hard-stopping the
            # import on a field that fields_get returns perfectly well (#356).
            stale = (
                [f for f in expected_fields if f not in cached_fields]
                if expected_fields
                else []
            )
            if not stale:
                return cached_fields
            log.info(
                f"Cached fields for '{model}' are missing {stale!r}; the schema "
                "predates a module install. Refetching from Odoo to self-heal."
            )

    # 2. If cache miss (or a stale-cache refetch), fetch from Odoo
    log.info(f"Cache miss for '{model}' fields, fetching from Odoo...")
    try:
        connection_obj: Any
        if isinstance(config, dict):
            connection_obj = conf_lib.get_connection_from_dict(config)
        else:
            connection_obj = conf_lib.get_connection_from_config(config_file=config)
        model_obj = connection_obj.get_model(model)
        odoo_fields = cast(dict[str, Any], model_obj.fields_get())

        # 3. Save the result to the cache for next time
        if isinstance(config, str):
            cache.save_fields_get_cache(config, model, odoo_fields)
        return odoo_fields
    except Exception as e:
        msg = _extract_odoo_error_message(e)
        if "doesn't exist" in msg or "does not exist" in msg:
            _show_error_panel(
                "Model Not Found",
                f"The model '[bold]{model}[/bold]' does not exist on this Odoo "
                f"database.\n\n{msg}\n\n"
                "Check the model name, and that the module providing it is "
                "installed.",
            )
        else:
            _show_error_panel(
                "Odoo Connection Error",
                f"Could not get fields for model '[bold]{model}[/bold]'.\n\n"
                f"Error: {msg}",
            )
        return None


def _fields_for_header(
    config: str | dict[str, Any], model: str, header: list[str]
) -> dict[str, Any] | None:
    """Fetch a model's schema, self-healing a cache that predates its fields.

    Every preflight check reads the CSV header, then decides per column whether
    that column is a field on the model. A ``fields_get`` cache written before a
    module install cannot see the new field, so without this the check would act
    on a stale schema (#356). Passing the header's base field names lets
    :func:`_get_odoo_fields` refetch once when the cache is missing one of them,
    which heals every caller uniformly instead of one code path at a time.

    Args:
        config: Connection config path or dict.
        model: The target Odoo model name.
        header: The source CSV header (raw column names).

    Returns:
        dict[str, Any] | None: The model's fields, or None on failure.
    """
    return _get_odoo_fields(
        config, model, expected_fields=[_base_field_name(h) for h in header]
    )


def _get_csv_header(filename: str, separator: str) -> list[str] | None:
    """Reads the header from a CSV file.

    Args:
        filename: The path to the source CSV file.
        separator: The delimiter used in the CSV file.

    Returns:
        A list of strings representing the header, or None on failure.
    """
    try:
        return pl.read_csv(
            filename,
            separator=separator,
            n_rows=0,
            infer_schema_length=0,  # Avoid type inference errors on header-only read
        ).columns
    except Exception as e:
        _show_error_panel("File Read Error", f"Could not read CSV header. Error: {e}")
        return None


def _base_field_name(column: str) -> str:
    """Return the underlying Odoo field name for a source column.

    Strips the two suffix conventions Fluvo layers on top of a field name: the
    relational ``/id`` / ``/.id`` (e.g. ``parent_id/id``) and the per-key ``@``
    qualifier used for translations (``name@nl_NL``, #254) and company-dependent
    values (``standard_price@2``, #255).

    Args:
        column: The source CSV column name.

    Returns:
        str: The base Odoo field name.
    """
    return column.split("/", 1)[0].split("@", 1)[0]


#: Odoo field types a ``<field>/id`` / ``<field>/.id`` suffix can address.
_RELATIONAL_TYPES = {"many2one", "one2many", "many2many"}


def _is_addressing_column(column: str) -> bool:
    """Whether a column addresses a record by its own database id.

    Odoo's ``load()`` accepts ``.id`` — the record's own database id — alongside
    the external-id column ``id``. No field named ``.id`` exists on any model, so
    the bare ``.id`` must be recognised as the reserved addressing column it is
    rather than validated against the model's fields. A ``<field>/.id`` is not
    handled here: its ``<field>`` is validated, and required to be relational, in
    :func:`_validate_header`.

    Args:
        column: The source CSV column name.

    Returns:
        bool: True only for the bare ``.id`` column.
    """
    return column == ".id"


def _relational_suffix_error(column: str, odoo_fields: dict[str, Any]) -> bool:
    """Whether a ``/id`` / ``/.id`` column names a non-relational base field.

    A suffix such as ``/id`` or ``/.id`` addresses a *related* record, so it is
    meaningful only on a relational field. On a scalar field it is nonsense —
    and a ``<scalar>/.id`` carrying a foreign database id would otherwise sail
    through and link to whatever record happens to hold that id.

    Args:
        column: The source CSV column name.
        odoo_fields: ``fields_get`` metadata for the target model.

    Returns:
        bool: True when the column has a relational suffix but its base field
        exists and is not relational.
    """
    if "/" not in column:
        return False
    base = _base_field_name(column)
    info = odoo_fields.get(base)
    if info is None:
        return False  # a missing base field is reported separately
    return info.get("type") not in _RELATIONAL_TYPES


def _validate_header(  # noqa: C901
    csv_header: list[str], odoo_fields: dict[str, Any], model: str
) -> bool:
    """Validates that all CSV columns exist as fields on the Odoo model."""
    odoo_field_names = set(odoo_fields.keys())
    missing_fields = [
        field
        for field in csv_header
        if not _is_addressing_column(field)
        and _base_field_name(field) not in odoo_field_names
    ]
    non_relational_suffix = [
        field for field in csv_header if _relational_suffix_error(field, odoo_fields)
    ]

    if missing_fields or non_relational_suffix:
        error_message = "The following columns do not exist on the Odoo model:\n"
        for field in missing_fields:
            error_message += f"  - '{field}' is not a valid field on model '{model}'\n"
        for field in non_relational_suffix:
            base = _base_field_name(field)
            error_message += (
                f"  - '{field}' uses a relational id suffix, but '{base}' is a "
                f"'{odoo_fields[base].get('type')}' field, not a relation\n"
            )
        if missing_fields:
            error_message += (
                "\nIf a field does exist in Odoo, the module providing it is not "
                "installed on this database."
            )
        _show_error_panel("Invalid Fields Found", error_message)
        return False

    # A `.id` / `<field>/.id` column carries a raw database id, which is only
    # meaningful on THIS database. Say so once, so a file carrying ids minted on
    # another instance is not trusted to address the right records here.
    db_id_columns = [f for f in csv_header if f == ".id" or f.endswith("/.id")]
    if db_id_columns:
        log.warning(
            "Column(s) %s address records by raw database id (`.id`). A database "
            "id is only valid on THIS database; ids exported from another "
            "instance will point at different records here. Use the external id "
            "(`id` / `<field>/id`) to move records between databases.",
            ", ".join(repr(c) for c in db_id_columns),
        )

    # Check for readonly fields that will be silently ignored
    readonly_fields = []
    for field in csv_header:
        clean_field = field.split("/")[
            0
        ]  # Handle external ID fields like 'parent_id/id'
        # Skip 'id' field - it's always mandatory for imports as external ID
        if clean_field == "id":
            continue
        if clean_field in odoo_fields:
            field_info = odoo_fields[clean_field]
            is_readonly = field_info.get("readonly", False)
            is_stored = field_info.get(
                "store", True
            )  # Default to True for stored fields

            if is_readonly:
                readonly_fields.append(
                    {
                        "field": field,
                        "stored": is_stored,
                        "type": field_info.get("type", "unknown"),
                    }
                )

    # Warn about readonly fields, especially non-stored ones
    if readonly_fields:
        warning_message = (
            "The following readonly fields will be silently ignored during import:\n"
        )
        non_stored_count = 0
        for field_info in readonly_fields:
            storage_status = "non-stored" if not field_info["stored"] else "stored"
            if not field_info["stored"]:
                non_stored_count += 1
            warning_message += (
                f"  - '{field_info['field']}' "
                f"({storage_status} readonly {field_info['type']})\n"
            )

        if non_stored_count > 0:
            warning_message += (
                f"\n⚠️  {non_stored_count} non-stored readonly "
                f"fields will be completely ignored!\n"
            )
        warning_message += (
            "\nValues for these fields will be silently discarded during import."
        )
        _show_warning_panel("ReadOnly Fields Detected", warning_message)

    # Check for company-dependent fields that require special handling
    company_dependent_fields = []
    for field in csv_header:
        clean_field = field.split("/")[0]
        if clean_field == "id":
            continue
        if clean_field in odoo_fields:
            field_info = odoo_fields[clean_field]
            is_company_dependent = field_info.get("company_dependent", False)

            if is_company_dependent:
                company_dependent_fields.append(
                    {
                        "field": field,
                        "type": field_info.get("type", "unknown"),
                    }
                )

    # Warn about company-dependent fields
    if company_dependent_fields:
        warning_message = "The following fields are [bold]company-dependent[/bold]:\n"
        for field_info in company_dependent_fields:
            warning_message += f"  - '{field_info['field']}' ({field_info['type']})\n"
        warning_message += (
            "\n[bold]Important:[/bold] These fields store separate values per "
            "company.\nWithout --company-id, values will only be set for the first "
            "company\n"
            "in allowed_company_ids (usually company 1).\n\n"
            "[bold]Recommended workflow:[/bold]\n"
            "  1. Import products WITHOUT these fields (or --ignore them)\n"
            "  2. Import these fields separately per company using --company-id X\n\n"
            "Example:\n"
            "  fluvo import --file costs.csv --company-id 1\n"
            "  fluvo import --file costs.csv --company-id 2"
        )
        _show_warning_panel("Company-Dependent Fields Detected", warning_message)

    return True


def _detect_groupby_column(
    df: "pl.DataFrame",
    header: list[str],
    odoo_fields: dict[str, Any],
    model: str,
) -> str | None:
    """Pick a many2one column to group by, to reduce concurrent-write contention.

    Records that write to the same related record (e.g. a shared company/category)
    can deadlock when imported in parallel. Grouping such records into the same
    partition serializes those writes without losing cross-group parallelism.

    Returns the header column name of the non-self many2one with the highest
    duplication (most shared targets) that still yields more than one group, or
    None when no column would meaningfully help.

    Args:
        df: The source data (string columns).
        header: The source header.
        odoo_fields: fields_get metadata for the model.
        model: The target model (self-references are skipped; handled by deferral).

    Returns:
        The chosen header column name, or None.
    """
    n_rows = df.height
    if n_rows < 2:
        return None
    best: str | None = None
    best_n_unique = 0
    for field_name in header:
        # Strip any relational suffix: handles 'x_id/id', 'x_id/.id' and 'x_id'.
        clean = field_name.split("/", 1)[0]
        info = odoo_fields.get(clean)
        if not info or info.get("type") != "many2one":
            continue
        if info.get("relation") == model:
            continue  # self-references handled by two-pass deferral / sort
        if field_name not in df.columns:
            continue
        col = df.get_column(field_name)
        non_null = col.drop_nulls()
        # Only string columns carry empty-string "blanks"; guard the filter so a
        # non-string column can't raise a Polars ComputeError.
        if non_null.dtype == pl.Utf8:
            non_null = non_null.filter(non_null != "")
        if non_null.len() < 2:
            continue
        n_unique = non_null.n_unique()
        # Need >1 group (else no parallelism) and not all-unique (else no contention).
        if n_unique < 2 or n_unique >= non_null.len():
            continue
        dup = non_null.len() / n_unique
        # Among columns with at least *some* real duplication, pick the one with the
        # HIGHEST cardinality. Selecting the highest *duplication* instead would
        # favour low-cardinality columns (e.g. a 2-value country), which collapse the
        # import into a couple of huge serial partitions, killing parallelism and
        # prolonging lock contention (see performance_tuning.md). Highest cardinality
        # maximizes parallel partitions while still grouping contended writes.
        # The threshold is deliberately low (~10% duplicates): a high-cardinality
        # column with modest duplication still groups the few contended writes while
        # keeping most records parallel, so it shouldn't be disqualified.
        if dup >= 1.1 and n_unique > best_n_unique:
            best_n_unique, best = n_unique, field_name
    return best


def _plan_deferrals_and_strategies(  # noqa: C901
    header: list[str],
    odoo_fields: dict[str, Any],
    model: str,
    filename: str,
    separator: str,
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Analyzes fields to plan deferrals and select import strategies.

    When auto_defer is enabled, all non-required many2one fields are automatically
    deferred to Pass 2, enabling progressive import where records are created first
    and relational fields are populated afterwards.
    """
    auto_defer = kwargs.get("auto_defer", False)
    deferrable_fields = []
    required_relational_fields = []
    strategies = {}
    df = pl.read_csv(
        filename,
        separator=separator,
        truncate_ragged_lines=True,
        infer_schema_length=0,  # Read all columns as strings to avoid type errors
    )

    for field_name in header:
        clean_field_name = field_name.replace("/id", "")
        if clean_field_name in odoo_fields:
            field_info = odoo_fields[clean_field_name]
            field_type = field_info.get("type")
            is_required = field_info.get("required", False)

            is_m2o_self = (
                field_type == "many2one" and field_info.get("relation") == model
            )
            is_m2o_other = (
                field_type == "many2one" and field_info.get("relation") != model
            )
            is_m2m = field_type == "many2many"
            is_o2m = field_type == "one2many"

            # Record required relational fields so the importer can refuse to
            # defer them: deferring a required relation makes the Pass-1 create
            # fail with 'Missing required value'.
            if is_required and (is_m2o_self or is_m2o_other or is_m2m or is_o2m):
                required_relational_fields.append(clean_field_name)

            # Auto-defer: defer all non-required m2o fields
            if auto_defer and is_m2o_other and not is_required:
                deferrable_fields.append(clean_field_name)
                log.debug(
                    f"Auto-deferring many2one field '{clean_field_name}' "
                    f"(relation: {field_info.get('relation')})"
                )
            elif is_m2o_self:
                deferrable_fields.append(clean_field_name)
            elif is_m2m:
                deferrable_fields.append(clean_field_name)
                success, strategy_details = _handle_m2m_field(
                    field_name, clean_field_name, field_info, df
                )
                if success:
                    strategies[clean_field_name] = strategy_details
            elif is_o2m and not kwargs.get("o2m"):
                deferrable_fields.append(clean_field_name)
                strategies[clean_field_name] = {"strategy": "write_o2m_tuple"}
            elif is_o2m:
                # In --o2m mode the one2many lines are supplied inline as
                # continuation rows and loaded with their parent in Pass 1, so this
                # field must NOT also get a write_o2m_tuple strategy or be deferred.
                # Doing both would re-process the lines in a redundant Pass 2 that,
                # for the continuation-row shape, reads the line's external id as if
                # it were a JSON list of child values and errors on every move.
                log.debug(
                    f"Skipping write_o2m_tuple strategy for '{clean_field_name}' in "
                    f"--o2m mode: its lines are loaded inline in Pass 1."
                )

    # Always expose required relational fields so the importer can guard against
    # an explicit --deferred-fields that would otherwise break Pass 1.
    import_plan["required_relational_fields"] = required_relational_fields

    # Auto-groupby: pick a many2one column to partition by, reducing concurrent
    # writes to shared related records (deadlock avoidance). Only when enabled and
    # the user did not pass an explicit --groupby.
    if kwargs.get("auto_groupby") and not kwargs.get("groupby"):
        groupby_col = _detect_groupby_column(df, header, odoo_fields, model)
        if groupby_col:
            import_plan["groupby"] = [groupby_col]
            log.info(
                f"Auto-groupby: partitioning by '{groupby_col}' to reduce "
                f"concurrent-write contention."
            )
        else:
            log.info("Auto-groupby: no column with enough duplication to help.")

    if deferrable_fields:
        if auto_defer:
            # Auto-defer mode: actually defer these fields to Pass 2
            log.info(
                f"Auto-defer enabled. Deferring {len(deferrable_fields)} fields to "
                f"Pass 2: {deferrable_fields}"
            )
            unique_id_field = kwargs.get("unique_id_field")
            if not unique_id_field and "id" in header:
                log.info("Automatically using 'id' column as the unique identifier.")
                import_plan["unique_id_field"] = "id"
            elif not unique_id_field:
                _show_error_panel(
                    "Action Required for Two-Pass Import",
                    "Deferrable fields were detected, but no 'id' column was found.\n"
                    "Please specify the unique ID column using the "
                    "[bold cyan]--unique-id-field[/bold cyan] option.",
                )
                return False

            import_plan["deferred_fields"] = deferrable_fields
            import_plan["strategies"] = strategies
        else:
            # Not auto-deferring: just log at debug level for informational purposes
            log.debug(
                f"Deferrable fields detected but not applied (use --auto-defer to "
                f"enable): {deferrable_fields}"
            )
    return True


@register_check
def deferral_and_strategy_check(
    preflight_mode: "PreflightMode",
    model: str,
    filename: str,
    config: str | dict[str, Any],
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Verifies fields, detects deferrals, and plans import strategies."""
    log.info(f"Running pre-flight check: Verifying fields for model '{model}'...")
    separator = kwargs.get("separator", ";")
    csv_header = _get_csv_header(filename, separator)
    if not csv_header:
        return False

    ignore_list = kwargs.get("ignore", [])
    header_to_validate = [h for h in csv_header if h not in ignore_list]

    # Self-heal a cache written before a module install, instead of falsely
    # rejecting a field that exists (#356).
    odoo_fields = _fields_for_header(config, model, header_to_validate)
    if not odoo_fields:
        return False

    if not _validate_header(header_to_validate, odoo_fields, model):
        return False

    if preflight_mode == PreflightMode.FAIL_MODE:
        log.debug("Skipping deferral and strategy check in fail mode.")
        return True

    kwargs.pop("separator", None)
    if not _plan_deferrals_and_strategies(
        header_to_validate,
        odoo_fields,
        model,
        filename,
        separator,
        import_plan,
        **kwargs,
    ):
        return False

    log.info("Pre-flight Check Successful: All columns are valid fields on the model.")
    return True


@register_check
def xmlid_collision_check(  # noqa: C901
    preflight_mode: "PreflightMode",
    filename: str,
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Fail fast when distinct source IDs sanitize to the same Odoo external ID.

    ``to_xmlid`` maps spaces/commas/pipes/newlines to ``_``, so two different
    source IDs (e.g. ``"a b"`` and ``"a,b"``) can collapse to one xmlid. Because
    Odoo's ``load()`` upserts on the xmlid, that silently *merges* the two rows
    into a single record (the later one overwrites the earlier). Detect it here,
    before anything is written, and abort — unless the caller passed
    ``allow_xmlid_collisions``. Also warn about blank-id rows that carry
    relational data, which Pass 2 cannot link to any record.

    Args:
        preflight_mode: The current pre-flight mode.
        filename: Path to the CSV being validated.
        import_plan: The shared import plan (read for relational field names).
        **kwargs: separator, encoding, unique_id_field, allow_xmlid_collisions.

    Returns:
        bool: False (abort) only on unopted-in collisions; True otherwise.
    """
    separator = kwargs.get("separator", ";")
    encoding = kwargs.get("encoding", "utf-8")
    unique_id_field = kwargs.get("unique_id_field") or "id"
    allow_collisions = kwargs.get("allow_xmlid_collisions", False)

    header = _get_csv_header(filename, separator)
    if not header:
        return True  # header issues are reported by other checks

    id_index = next(
        (i for i, c in enumerate(header) if c.lower() == unique_id_field.lower()),
        -1,
    )
    if id_index < 0:
        return True  # no id column -> nothing can collide

    # Pass-2 (relational/deferred) columns, matched by base field name.
    relational_bases = {
        f.split("/")[0]
        for f in list(import_plan.get("strategies", {}).keys())
        + list(import_plan.get("deferred_fields", []))
    }
    relational_indices = [
        i for i, c in enumerate(header) if c.split("/")[0] in relational_bases
    ]

    xmlid_to_raw: dict[str, set[str]] = {}
    blank_id_with_relations = 0
    try:
        with open(filename, encoding=encoding, newline="") as f:
            reader = csv.reader(f, delimiter=separator)
            next(reader, None)  # skip header
            for row in reader:
                if id_index >= len(row):
                    continue
                raw = row[id_index].strip()
                if not raw:
                    # Blank id is legal (a plain create) but can't be linked in
                    # Pass 2; only a concern if the row actually carries relations.
                    if any(i < len(row) and row[i].strip() for i in relational_indices):
                        blank_id_with_relations += 1
                    continue
                xmlid_to_raw.setdefault(to_xmlid(raw), set()).add(raw)
    except Exception as e:
        log.warning(f"Could not scan IDs for xmlid collisions: {e}")
        return True

    if blank_id_with_relations:
        log.warning(
            f"{blank_id_with_relations} row(s) have a blank '{unique_id_field}' but "
            "carry relational data. Pass 2 cannot link relations to a record without "
            "an external id; give those rows an id if their relations must be set."
        )

    collisions = {k: v for k, v in xmlid_to_raw.items() if len(v) > 1}
    if not collisions:
        return True

    sample = list(collisions.items())[:10]
    detail = "\n".join(f"  {sorted(raws)} -> '{xmlid}'" for xmlid, raws in sample)
    more = "" if len(collisions) <= 10 else f"\n  (+{len(collisions) - 10} more)"
    message = (
        f"{len(collisions)} external-id collision(s): distinct source ids collapse "
        "to the same Odoo xmlid via to_xmlid(), which would silently merge those "
        f"rows into one record.\n{detail}{more}\n"
        "Fix the ids (e.g. avoid mixing separators like ' ' and ','), or re-run "
        "with --allow-xmlid-collisions to proceed anyway."
    )

    if allow_collisions:
        log.warning(f"Proceeding despite external-id collisions.\n{message}")
        return True

    _show_error_panel("External ID collision", message)
    return False


def _extract_ids_from_csv(
    filename: str,
    header: list[str],
    separator: str = ";",
    encoding: str = "utf-8",
) -> set[str]:
    """Extract all IDs defined in the 'id' column of the CSV.

    These are records that will be created by this import, so references
    to them should not be flagged as missing.

    Returns set of external IDs defined in the file.
    """
    defined_ids: set[str] = set()

    # Find the 'id' column
    id_index = -1
    for i, col in enumerate(header):
        if col.lower() == "id":
            id_index = i
            break

    if id_index < 0:
        return defined_ids

    try:
        with open(filename, encoding=encoding, newline="") as f:
            reader = csv.reader(f, delimiter=separator)
            next(reader)  # Skip header

            for row in reader:
                if id_index < len(row):
                    value = row[id_index].strip()
                    if value:
                        defined_ids.add(value)
    except Exception as e:
        log.warning(f"Error extracting IDs from CSV: {e}")

    return defined_ids


def _extract_references_from_csv(  # noqa: C901
    filename: str,
    header: list[str],
    odoo_fields: dict[str, Any],
    separator: str = ";",
    encoding: str = "utf-8",
    ignore: list[str] | None = None,
) -> dict[str, dict[str, set[str]]]:
    """Extract all unique references from relational columns in CSV.

    Returns dict mapping model name to dict of column name to set of references.
    """
    ignore = ignore or []
    references: dict[str, dict[str, set[str]]] = {}

    # Identify relational columns
    relational_cols: dict[int, tuple[str, str, str]] = {}  # index -> (col, model, type)
    for i, col in enumerate(header):
        if col in ignore or not col:
            continue
        # Only columns carrying external-id (``/id``) or db-id (``/.id``)
        # semantics are reference lookups we can verify. A bare m2o/m2m column
        # (no suffix) holds display names resolved server-side by ``name_search``
        # at load time; pre-checking it against ir.model.data/ids reports a false
        # "missing reference" for names Odoo resolves fine (#392). Skip those.
        if "/" not in col:
            continue
        base_field = col.split("/")[0]
        field_info = odoo_fields.get(base_field, {})
        field_type = field_info.get("type", "")
        relation = field_info.get("relation", "")

        if field_type in ("many2one", "many2many") and relation:
            relational_cols[i] = (col, relation, field_type)
            if relation not in references:
                references[relation] = {}
            if col not in references[relation]:
                references[relation][col] = set()

    if not relational_cols:
        return references

    # Scan CSV and collect all references
    try:
        with open(filename, encoding=encoding, newline="") as f:
            reader = csv.reader(f, delimiter=separator)
            next(reader)  # Skip header

            for row in reader:
                for idx, (col, relation, field_type) in relational_cols.items():
                    if idx >= len(row):
                        continue
                    value = row[idx].strip()
                    if not value:
                        continue

                    # Handle multiple values for m2m
                    if field_type == "many2many":
                        values = [v.strip() for v in value.split(",") if v.strip()]
                    else:
                        values = [value]

                    for ref in values:
                        references[relation][col].add(ref)
    except Exception as e:
        log.warning(f"Error scanning CSV for references: {e}")

    return references


def _check_references_exist(  # noqa: C901
    connection: Any,
    references: dict[str, dict[str, set[str]]],
) -> tuple[dict[str, dict[str, set[str]]], dict[str, dict[str, set[str]]]]:
    """Check which references exist in Odoo.

    Returns a ``(missing, unverified)`` pair, each shaped model -> column ->
    set of refs. ``missing`` are refs confirmed absent in Odoo; ``unverified``
    are refs the lookup could not check (an RPC that errored). Keeping the two
    apart is deliberate: an unverifiable check must never masquerade as "all
    present" nor as "all missing".
    """
    missing: dict[str, dict[str, set[str]]] = {}
    unverified: dict[str, dict[str, set[str]]] = {}

    for model, columns in references.items():
        # Collect all unique refs for this model
        all_refs: set[str] = set()
        for refs in columns.values():
            all_refs.update(refs)

        if not all_refs:
            continue

        # Separate external IDs from database IDs
        external_ids: set[str] = set()
        db_ids: set[int] = set()
        invalid_refs: set[str] = set()

        for ref in all_refs:
            if "." in ref:
                external_ids.add(ref)
            else:
                try:
                    db_ids.add(int(ref))
                except ValueError:
                    invalid_refs.add(ref)

        # A lookup RPC that cannot run leaves those refs *unknown*, not missing.
        # Reporting every ref as missing (the old behaviour: one oversized domain
        # that died, exception swallowed at debug) is a false alarm that can block
        # a valid import. Failures are tracked per chunk, so refs that WERE
        # positively resolved in surviving chunks are still classified normally.
        unverified_external: set[str] = set()
        unverified_db: set[int] = set()
        last_external_error: Exception | None = None
        last_db_error: Exception | None = None

        # Check external IDs. Group by module and query
        # [('model','=',model),('module','=',module),('name','in',chunk)] in
        # small chunks — one tiny domain per chunk instead of 5 leaves per id.
        existing_external: set[str] = set()
        if external_ids:
            by_module: dict[str, list[str]] = {}
            for ext_id in external_ids:
                module, name = ext_id.split(".", 1)
                by_module.setdefault(module, []).append(name)
            try:
                ir_model_data = connection.get_model("ir.model.data")
            except Exception as e:  # cannot even get the model: all unverified
                last_external_error = e
                ir_model_data = None
                unverified_external = set(external_ids)
            if ir_model_data is not None:
                for module, names in by_module.items():
                    for i in range(0, len(names), _REFERENCE_LOOKUP_CHUNK):
                        chunk = names[i : i + _REFERENCE_LOOKUP_CHUNK]
                        try:
                            results = ir_model_data.search_read(
                                [
                                    ("model", "=", model),
                                    ("module", "=", module),
                                    ("name", "in", chunk),
                                ],
                                ["module", "name"],
                            )
                        except Exception as e:  # only THIS chunk is unknown
                            last_external_error = e
                            unverified_external.update(f"{module}.{n}" for n in chunk)
                            continue
                        for r in results:
                            existing_external.add(f"{r['module']}.{r['name']}")
            if unverified_external:
                log.warning(
                    f"Reference check could NOT verify "
                    f"{len(unverified_external)} of {len(external_ids)} external "
                    f"id(s) for '{model}': {last_external_error}. Treating them "
                    f"as unverified, not missing."
                )

        # Check database IDs, chunked for the same reason.
        existing_db: set[int] = set()
        if db_ids:
            db_id_list = list(db_ids)
            try:
                model_obj = connection.get_model(model)
            except Exception as e:
                last_db_error = e
                model_obj = None
                unverified_db = set(db_ids)
            if model_obj is not None:
                for i in range(0, len(db_id_list), _REFERENCE_LOOKUP_CHUNK):
                    chunk_ids = db_id_list[i : i + _REFERENCE_LOOKUP_CHUNK]
                    try:
                        existing_db.update(model_obj.search([("id", "in", chunk_ids)]))
                    except Exception as e:
                        last_db_error = e
                        unverified_db.update(chunk_ids)
            if unverified_db:
                log.warning(
                    f"Reference check could NOT verify {len(unverified_db)} of "
                    f"{len(db_ids)} database id(s) for '{model}': {last_db_error}. "
                    f"Treating them as unverified, not missing."
                )

        # Classify. A ref is missing only if it was actually checked and absent;
        # unverified refs (failed chunks) are set aside. Invalid-format refs are
        # always real failures.
        missing_external = external_ids - existing_external - unverified_external
        missing_db = db_ids - existing_db - unverified_db
        all_missing = missing_external | {str(i) for i in missing_db} | invalid_refs
        all_unverified = unverified_external | {str(i) for i in unverified_db}

        if all_unverified:
            for col, refs in columns.items():
                col_unverified = refs & all_unverified
                if col_unverified:
                    unverified.setdefault(model, {}).setdefault(col, set()).update(
                        col_unverified
                    )

        if all_missing:
            for col, refs in columns.items():
                col_missing = refs & all_missing
                if col_missing:
                    if model not in missing:
                        missing[model] = {}
                    if col not in missing[model]:
                        missing[model][col] = set()
                    missing[model][col].update(col_missing)

    return missing, unverified


def _display_missing_references(
    missing: dict[str, dict[str, set[str]]],
) -> None:
    """Display missing references in a formatted panel."""
    console = Console()
    lines = []

    total_missing = sum(
        len(refs) for cols in missing.values() for refs in cols.values()
    )
    lines.append(f"[red]✗[/red] Found {total_missing} missing references\n")

    for model, columns in missing.items():
        lines.append(f"[bold]Model: {model}[/bold]")
        for col, refs in columns.items():
            lines.append(f"  • Column '{col}': {len(refs)} missing")
            # Show first few examples
            examples = sorted(refs)[:5]
            lines.append(f"    Examples: {', '.join(examples)}")
            if len(refs) > 5:
                lines.append(f"    ... and {len(refs) - 5} more")
        lines.append("")

    console.print(
        Panel(
            "\n".join(lines),
            title="[bold red]Missing References Detected[/bold red]",
            expand=False,
        )
    )


@register_check
def reference_check(  # noqa: C901
    preflight_mode: "PreflightMode",
    model: str,
    filename: str,
    config: str | dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Pre-flight check to verify all relational references exist."""
    check_refs = kwargs.get("check_refs", "warn")
    if check_refs == "skip":
        log.debug("Skipping reference pre-flight check (--check-refs=skip).")
        return True

    if preflight_mode == PreflightMode.FAIL_MODE:
        log.debug("Skipping reference pre-flight check in fail mode.")
        return True

    log.info("Running pre-flight check: Verifying relational references...")

    separator = kwargs.get("separator", ";")
    encoding = kwargs.get("encoding", "utf-8")
    ignore = kwargs.get("ignore", [])

    # Get CSV header
    csv_header = _get_csv_header(filename, separator)
    if not csv_header:
        return bool(check_refs != "fail")

    # Get Odoo fields
    odoo_fields = _fields_for_header(config, model, csv_header)
    if not odoo_fields:
        return bool(check_refs != "fail")

    # Extract all references from CSV
    references = _extract_references_from_csv(
        filename, csv_header, odoo_fields, separator, encoding, ignore
    )

    if not any(refs for cols in references.values() for refs in cols.values()):
        log.info("No relational references found to check.")
        return True

    # Extract IDs defined in this file (records being created)
    # These should not be flagged as missing for self-referencing fields
    defined_ids = _extract_ids_from_csv(filename, csv_header, separator, encoding)

    # Get connection for checking
    try:
        if isinstance(config, dict):
            connection = conf_lib.get_connection_from_dict(config)
        else:
            connection = conf_lib.get_connection_from_config(config)
    except Exception as e:
        log.warning(f"Could not connect to check references: {e}")
        return bool(check_refs != "fail")

    # Check which references exist
    missing, unverified = _check_references_exist(connection, references)

    # Exclude self-references (IDs defined in this same file) from both buckets.
    # This applies to the model being imported (e.g., parent_id on res.partner).
    for bucket in (missing, unverified):
        if model in bucket and defined_ids:
            for col in list(bucket[model].keys()):
                bucket[model][col] -= defined_ids
                if not bucket[model][col]:
                    del bucket[model][col]
            if not bucket[model]:
                del bucket[model]

    unverified_count = sum(
        len(refs) for cols in unverified.values() for refs in cols.values()
    )

    if not missing and not unverified:
        total_refs = sum(
            len(refs) for cols in references.values() for refs in cols.values()
        )
        log.info(f"All {total_refs} relational references verified successfully.")
        return True

    # Surface missing references (confirmed absent).
    if missing:
        _display_missing_references(missing)

    # An unverifiable check is honest about being incomplete — it must not read
    # as success. Under --check-refs=fail we fail closed: the user asked us to
    # confirm references and we could not, so we do not wave the import through.
    if check_refs == "fail":
        if missing:
            _show_error_panel(
                "Reference Check Failed",
                "Import aborted due to missing references. "
                "Use --check-refs=warn to continue anyway.",
            )
        else:
            _show_error_panel(
                "Reference Check Incomplete",
                f"Could not verify {unverified_count} reference(s) against Odoo "
                "(the lookup errored; see the warnings above). Aborting because "
                "--check-refs=fail requires confirmation. "
                "Use --check-refs=warn to continue anyway.",
            )
        return False

    # check_refs == "warn"
    if missing:
        log.warning(
            "Continuing with import despite missing references. "
            "Some records may fail to import."
        )
    if unverified_count:
        log.warning(
            f"Continuing: {unverified_count} reference(s) could not be verified "
            "(the check could not reach Odoo for them, not that they are absent)."
        )
    return True


def _parse_structured(value: str) -> Any | None:
    """Return the parsed dict/list if a string is a dict/list literal, else None.

    Recognises both Python-repr dicts/lists (what ``str({...})`` produces, e.g. a
    mapper that returned a dict) and JSON objects/arrays (a raw source column that
    already holds a dict-shaped string). The cheap prefix test keeps this from
    parsing every ordinary cell.

    Args:
        value: The raw cell value.

    Returns:
        Optional[Any]: The parsed ``dict``/``list``, or ``None`` if the value is
            not a structured literal.
    """
    stripped = value.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    for parse in (ast.literal_eval, json.loads):
        try:
            parsed = parse(stripped)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(parsed, (dict, list)):
            return parsed
    return None


def _reject_structured_value(
    column: str, translated: bool, row_number: int, value: str
) -> bool:
    """Show the #274 error panel for a structured value and return ``False``.

    Args:
        column: The offending source column.
        translated: Whether the target field is a translated field.
        row_number: The 1-based CSV row number (including the header row).
        value: The offending cell value.

    Returns:
        bool: Always ``False`` (abort the import).
    """
    shown = value if len(value) <= 120 else value[:117] + "..."
    if translated:
        message = (
            f"Column '[bold]{column}[/bold]' maps to a [bold]translated[/bold] "
            f"field, but row {row_number} contains a dict/list value:\n\n"
            f"  {shown}\n\n"
            "Fluvo cannot write multiple languages in one pass — a dict written to "
            "a translated field is silently stringified by Odoo (stored as its "
            "literal text), so this is rejected here instead of corrupting the "
            "record.\n\n"
            "Put the base-language value in this column and load the other "
            "languages in a separate pass. See "
            "https://github.com/GetFluvo/fluvo/issues/254."
        )
    else:
        message = (
            f"Column '[bold]{column}[/bold]' (row {row_number}) contains a dict/list "
            f"value where a plain text field is expected:\n\n  {shown}\n\n"
            "Odoo would silently store the literal text of the structure. Provide a "
            "plain string value instead."
        )
    _show_error_panel("Invalid structured value", message)
    return False


@register_check
def structured_value_check(  # noqa: C901
    preflight_mode: "PreflightMode",
    model: str,
    filename: str,
    config: str | dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Reject dict/list values written to plain-text fields (#274).

    A dict such as ``{'en_US': 'Chair', 'nl_NL': 'Stoel'}`` written to a ``char``,
    ``text`` or ``html`` field is not rejected by Odoo — it is stringified and
    stored as literal text, so the import succeeds, reconciliation passes, and the
    record is silently corrupt. This is exactly the failure class Fluvo exists to
    prevent, so we fail fast, naming the field, the row, and the value. Translated
    fields get a targeted message because the intent (multi-language) is guessable
    — but the fix is a separate per-language pass (#254), never accepting the dict.

    Args:
        preflight_mode: The current pre-flight mode.
        model: The target Odoo model.
        filename: Path to the source CSV.
        config: Connection config path or dict.
        **kwargs: separator, encoding, ignore.

    Returns:
        bool: ``False`` on the first offending cell (abort); ``True`` otherwise.
    """
    separator = kwargs.get("separator", ";")
    encoding = kwargs.get("encoding", "utf-8")
    ignore = kwargs.get("ignore", []) or []

    header = _get_csv_header(filename, separator)
    if not header:
        return True  # header problems are reported by other checks
    odoo_fields = _fields_for_header(config, model, header)
    if not odoo_fields:
        return True  # connection / field errors are reported by other checks

    string_types = {"char", "text", "html"}
    targets: dict[int, tuple[str, bool]] = {}
    for index, column in enumerate(header):
        if column in ignore:
            continue
        info = odoo_fields.get(column.split("/")[0])
        if info and info.get("type") in string_types:
            targets[index] = (column, bool(info.get("translate")))

    if not targets:
        return True

    try:
        with open(filename, encoding=encoding, newline="") as handle:
            reader = csv.reader(handle, delimiter=separator)
            next(reader, None)  # header row
            for row_number, row in enumerate(reader, start=2):
                for index, (column, translated) in targets.items():
                    if index >= len(row):
                        continue
                    if _parse_structured(row[index]) is not None:
                        return _reject_structured_value(
                            column, translated, row_number, row[index]
                        )
    except Exception as e:  # pragma: no cover - scanning is best-effort
        log.warning(f"Could not scan for structured values: {e}")
        return True

    return True


@register_check
def translation_columns_check(  # noqa: C901
    preflight_mode: "PreflightMode",
    model: str,
    filename: str,
    config: str | dict[str, Any],
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Detect and validate ``field@lang`` translation columns (#254).

    Multi-language import is done as extra passes: the base pass writes the plain
    ``field`` values, then one pass per language writes the ``field@lang`` columns
    with ``context={'lang': ...}`` (translated fields are a jsonb column keyed by
    language, so the passes merge). This check finds those columns, confirms the
    field is actually translatable and the language is installed, and records the
    plan in ``import_plan`` so the importer can run the passes and exclude the
    columns from the base create.

    Args:
        preflight_mode: The current pre-flight mode.
        model: The target Odoo model.
        filename: Path to the source CSV.
        config: Connection config path or dict.
        import_plan: Shared plan; ``translations`` (lang -> fields) and
            ``translation_columns`` are stored here.
        **kwargs: separator.

    Returns:
        bool: ``False`` on an invalid ``@`` column or an uninstalled language;
        ``True`` otherwise.
    """
    separator = kwargs.get("separator", ";")
    header = _get_csv_header(filename, separator)
    if not header:
        return True
    at_columns = [c for c in header if "@" in c]
    if not at_columns:
        return True
    odoo_fields = _fields_for_header(config, model, header)
    if not odoo_fields:
        return True

    translations: dict[str, list[str]] = {}
    translation_columns: list[str] = []
    for col in at_columns:
        base = _base_field_name(col)
        lang = col.split("@", 1)[1]
        info = odoo_fields.get(base, {})
        # TODO(#255): a field that is BOTH translate and company_dependent is
        # classified here as a translation (the qualifier is read as a lang). When
        # per-company import lands, disambiguate by the qualifier format (lang code
        # vs company id/xmlid) instead of by field-attribute precedence.
        if info.get("translate"):
            if not lang:
                _show_error_panel(
                    "Invalid translation column",
                    f"Column '{col}' is missing a language after '@' "
                    f"(expected e.g. '{base}@nl_NL').",
                )
                return False
            translations.setdefault(lang, []).append(base)
            translation_columns.append(col)
        elif info.get("company_dependent"):
            # 'field@company' on a company-dependent field is owned by
            # company_columns_check (#255 part 2), not this translation check.
            continue
        else:
            _show_error_panel(
                "Invalid '@' column",
                f"Column '{col}' uses the '@' qualifier, but '{base}' is not a "
                "translatable field. The 'field@lang' convention is only for "
                "translated fields — see "
                "https://github.com/GetFluvo/fluvo/issues/254.",
            )
            return False

    if not translations:
        return True

    installed = _get_installed_languages(config)
    if installed is not None:
        missing = sorted(lang for lang in translations if lang not in installed)
        if missing:
            _show_error_panel(
                "Language not installed",
                f"These languages are used in field@lang columns but are not "
                f"installed on the database: {missing}\n\n"
                "Install them first (in Odoo, or with fluvo's language installer), "
                "then re-run.",
            )
            return False

    import_plan["translations"] = {
        lang: sorted(set(fields)) for lang, fields in translations.items()
    }
    import_plan["translation_columns"] = translation_columns
    log.info(
        f"Detected translation columns for {sorted(translations)}: "
        f"{import_plan['translations']}"
    )
    return True


def _resolve_company_ref(conn: Any, ref: str) -> tuple[int | None, str | None]:
    """Resolve a company reference to ``(company_id, name)``.

    The reference is either a database id (all digits) or an external id
    (``module.name`` pointing at a ``res.company`` record).

    Args:
        conn: An open Odoo connection.
        ref: The company reference from a ``field@company`` column.

    Returns:
        tuple[int | None, str | None]: The resolved company id and name, or
        ``(None, None)`` if it does not resolve to an existing company.
    """
    company_model = conn.get_model("res.company")
    company_id: int | None = None
    if ref.isdigit():
        company_id = int(ref)
    elif "." in ref:
        module, _, name = ref.partition(".")
        rows = conn.get_model("ir.model.data").search_read(
            [
                ("module", "=", module),
                ("name", "=", name),
                ("model", "=", "res.company"),
            ],
            ["res_id"],
        )
        if rows:
            company_id = int(rows[0]["res_id"])
    if company_id is None:
        return None, None
    recs = company_model.read([company_id], ["name"])
    if isinstance(recs, dict):
        recs = [recs]
    if not recs:
        return None, None
    return company_id, recs[0].get("name")


@register_check
def company_columns_check(  # noqa: C901
    preflight_mode: "PreflightMode",
    model: str,
    filename: str,
    config: str | dict[str, Any],
    import_plan: dict[str, Any],
    **kwargs: Any,
) -> bool:
    """Detect and validate ``field@company`` per-company columns (#255 part 2).

    Company-dependent fields store a separate value per company. This check finds
    ``field@company`` columns (the qualifier is a company database id or external
    id), confirms the base field is actually company-dependent and each referenced
    company exists, and records the plan so the importer can write one pass per
    company. Translation columns (``field@lang`` on a translatable field) are owned
    by :func:`translation_columns_check`; a field that is both is treated as a
    translation.

    Args:
        preflight_mode: The current pre-flight mode.
        model: The target Odoo model.
        filename: Path to the source CSV.
        config: Connection config path or dict.
        import_plan: Shared plan; ``company_fields`` (company id -> fields),
            ``company_columns`` and ``company_column_map`` (column -> company id)
            are stored here.
        **kwargs: separator.

    Returns:
        bool: ``False`` on an invalid ``@`` column or an unknown company;
        ``True`` otherwise.
    """
    separator = kwargs.get("separator", ";")
    header = _get_csv_header(filename, separator)
    if not header:
        return True
    at_columns = [c for c in header if "@" in c]
    if not at_columns:
        return True
    odoo_fields = _fields_for_header(config, model, header)
    if not odoo_fields:
        return True

    company_cols: dict[str, list[str]] = {}
    columns: list[str] = []
    for col in at_columns:
        base = _base_field_name(col)
        ref = col.split("@", 1)[1]
        info = odoo_fields.get(base, {})
        if info.get("translate"):
            continue  # a translation column (owned by translation_columns_check)
        if not info.get("company_dependent"):
            continue  # not company-dependent; translation_columns_check reports it
        if not ref:
            _show_error_panel(
                "Invalid company column",
                f"Column '{col}' is missing a company after '@' "
                f"(expected e.g. '{base}@2' or '{base}@base.company_xyz').",
            )
            return False
        company_cols.setdefault(ref, []).append(base)
        columns.append(col)

    if not company_cols:
        return True

    try:
        conn = _preflight_connection(config)
    except Exception as e:
        _show_error_panel(
            "Odoo Connection Error",
            f"Could not connect to resolve the companies in field@company "
            f"columns.\nError: {e}",
        )
        return False

    resolved: dict[str, int] = {}
    unknown: list[str] = []
    for ref in company_cols:
        company_id, _name = _resolve_company_ref(conn, ref)
        if company_id is None:
            unknown.append(ref)
        else:
            resolved[ref] = company_id
    if unknown:
        _show_error_panel(
            "Company not found",
            f"These company references in field@company columns do not resolve to "
            f"an existing res.company: {sorted(unknown)}\n\n"
            "Use the company's database id (e.g. '2') or its external id "
            "(e.g. 'base.company_xyz').",
        )
        return False

    company_fields: dict[int, list[str]] = {}
    for ref, fields in company_cols.items():
        company_fields.setdefault(resolved[ref], []).extend(fields)
    import_plan["company_fields"] = {
        cid: sorted(set(fs)) for cid, fs in company_fields.items()
    }
    import_plan["company_columns"] = columns
    import_plan["company_column_map"] = {
        col: resolved[col.split("@", 1)[1]] for col in columns
    }
    log.info(
        f"Detected company columns for companies "
        f"{sorted(import_plan['company_fields'])}: {import_plan['company_fields']}"
    )
    return True
