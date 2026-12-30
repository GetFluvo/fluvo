"""Command-line interface for fluvo."""

import ast
import functools
import json
import os
import shlex
from collections.abc import Callable
from importlib.metadata import version as get_version
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import click

from .converter import run_path_to_image, run_url_to_image
from .exporter import run_export
from .importer import _infer_model_from_filename, expected_fail_file, run_import
from .lib import cache
from .lib.actions.language_installer import run_language_installation
from .lib.actions.module_manager import (
    run_module_installation,
    run_module_uninstallation,
    run_update_module_list,
)
from .lib.actions.variant_manager import run_create_missing_variants
from .lib.actions.vies_manager import (
    disable_vat_validation,
    get_vat_validation_settings,
    restore_vat_validation_settings,
    run_vies_validation,
)
from .lib.flow_runner import EXIT_PARTIAL, StepOutcome, StepResult

if TYPE_CHECKING:
    from .auditfile.match import MatchResult
    from .lib import mapgen
    from .lib.core import RunResult
    from .lib.flow import Flow, FlowFile
    from .lib.mapping import MappingSpec, SetSource
from .lib.validation import display_validation_results, validate_csv_data
from .logging_config import log, setup_logging
from .migrator import run_migration
from .workflow_runner import run_invoice_v9_workflow
from .writer import run_write

#: Parent records per ``load()`` for an ``--o2m`` import when ``--size`` is left at
#: its default: one, i.e. a single parent (with its lines) per call, the historical
#: 0.5.0 behaviour. Bundling several parents per load() is faster but, without
#: ``--groupby``, a bundle spanning several journals was measured to fail and slow a
#: real account.move import, so bundling is opt-in via an explicit ``--size`` while
#: that is investigated. The per-row ``--size`` default is far too many whole parent
#: records for one atomic load(), so it is never used as the o2m default.
O2M_DEFAULT_BATCH_SIZE = 1


def _parse_resolve_relation_specs(specs: tuple[str, ...]) -> list[dict[str, Any]]:
    """Parse --resolve-relation strings into resolve_relations specs.

    Each string is ``source_column:model:key_field:relation_field[:to]`` where
    ``to`` is ``xmlid`` (default) or ``dbid``.

    Args:
        specs: Raw --resolve-relation option values.

    Returns:
        list[dict[str, Any]]: Spec dicts for run_import's resolve_relations.

    Raises:
        click.BadParameter: If a spec string is malformed.
    """
    parsed: list[dict[str, Any]] = []
    for raw in specs:
        parts = [p.strip() for p in raw.split(":")]
        if len(parts) not in (4, 5) or not all(parts[:4]):
            raise click.BadParameter(
                f"--resolve-relation {raw!r}: expected "
                "'source_column:model:key_field:relation_field[:xmlid|dbid]' "
                "with non-empty fields."
            )
        spec: dict[str, Any] = {
            "source_column": parts[0],
            "model": parts[1],
            "key_field": parts[2],
            "relation_field": parts[3],
        }
        if len(parts) == 5:
            if parts[4] not in ("xmlid", "dbid"):
                raise click.BadParameter(
                    f"--resolve-relation {raw!r}: 'to' must be 'xmlid' or 'dbid'."
                )
            spec["to"] = parts[4]
        parsed.append(spec)
    return parsed


def _registry_options(command: Callable[..., Any]) -> Callable[..., Any]:
    """Add ``--connection`` and ``--registry`` to a command (#363).

    Args:
        command: The click command callback to decorate.

    Returns:
        Callable[..., Any]: The callback with both options attached.
    """
    command = click.option(
        "--registry",
        default=None,
        type=click.Path(exists=True, dir_okay=False),
        help="Path to the connection registry (TOML). Defaults to $FLUVO_REGISTRY, "
        "./fluvo-connections.toml, or [tool.fluvo.connections] in ./pyproject.toml.",
    )(command)
    return click.option(
        "--connection",
        default=None,
        help="Name of a connection defined in the registry (fluvo-connections.toml, "
        "or [tool.fluvo.connections] in pyproject.toml). "
        "Mutually exclusive with --connection-file.",
    )(command)


def _resolve_registry_key(key: str, registry: str | None) -> str | dict[str, Any]:
    """Resolve a registry key to a file path or an inline config dict (#363).

    Args:
        key: The registry key.
        registry: The explicit ``--registry`` path, if any.

    Returns:
        str | dict[str, Any]: A connection-file path or an inline config dict.

    Raises:
        click.UsageError: If no registry is found or the entry is invalid.
    """
    from .lib import registry as registry_lib
    from .lib.core import FluvoError

    registry_path = registry_lib.discover_registry(registry)
    if not registry_path:
        raise click.UsageError(
            f"connection '{key}' was given as a registry key but no registry was "
            "found; pass --registry, set $FLUVO_REGISTRY, add "
            "./fluvo-connections.toml, or define [tool.fluvo.connections] in "
            "./pyproject.toml."
        )
    try:
        return registry_lib.resolve_connection(key, registry_path)
    except FluvoError as exc:
        raise click.UsageError(str(exc)) from exc


def _against_config(value: str, registry: str | None) -> str | dict[str, Any]:
    """Resolve ``--against-connection``: an existing file path, else a registry key.

    Args:
        value: The option value.
        registry: The explicit ``--registry`` path, if any.

    Returns:
        str | dict[str, Any]: A connection-file path or an inline config dict.
    """
    if os.path.isfile(value):
        return value
    return _resolve_registry_key(value, registry)


def _compose_protocol(
    config: str | dict[str, Any], protocol: str | None
) -> str | dict[str, Any]:
    """Layer a ``--protocol`` override on a file path or config dict.

    Args:
        config: A connection-file path or a config dict.
        protocol: The override, if any.

    Returns:
        str | dict[str, Any]: The config with the protocol applied.
    """
    if not protocol:
        return config
    if isinstance(config, dict):
        return {**config, "protocol": protocol}
    return {"_config_file": config, "protocol": protocol}


def _resolve_config(
    connection: str | None,
    connection_file: str | None,
    registry: str | None,
    *,
    required: bool = True,
) -> str | dict[str, Any] | None:
    """Resolve ``--connection`` / ``--connection-file`` to one config.

    Args:
        connection: The ``--connection`` registry key, if any.
        connection_file: The ``--connection-file`` path, if any.
        registry: The explicit ``--registry`` path, if any.
        required: Whether one of the two must be given.

    Returns:
        str | dict[str, Any] | None: A file path, an inline config dict, or None
        when neither was given and none is required.

    Raises:
        click.UsageError: If both are given, or neither when one is required.
    """
    if connection and connection_file:
        raise click.UsageError(
            "provide exactly one of --connection <key> or --connection-file <path>."
        )
    if connection:
        return _resolve_registry_key(connection, registry)
    if connection_file:
        return connection_file
    if required:
        raise click.UsageError(
            "provide exactly one of --connection <key> or --connection-file <path>."
        )
    return None


def _effective_config(
    connection: str | None,
    connection_file: str | None,
    registry: str | None,
    protocol: str | None,
) -> str | dict[str, Any]:
    """Resolve the connection to a file path or an inline config dict (#363).

    Exactly one of ``--connection`` (a registry key) or ``--connection-file``
    must be given. A registry key is resolved against the discovered registry
    file; ``--protocol`` is composed on top of whichever form results.

    Args:
        connection: The ``--connection`` registry key, if any.
        connection_file: The ``--connection-file`` path, if any.
        registry: The explicit ``--registry`` path, if any.
        protocol: The ``--protocol`` override, if any.

    Returns:
        str | dict[str, Any]: A connection-file path, or an inline config dict,
        ready for the existing connection helpers.
    """
    config = cast(
        "str | dict[str, Any]",
        _resolve_config(connection, connection_file, registry, required=True),
    )
    return _compose_protocol(config, protocol)


def _connection_options(
    required: bool = True, pass_registry: bool = False
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Give a command ``--connection-file``, ``--connection`` and ``--registry``.

    The wrapped callback still receives a single ``connection_file`` argument,
    now holding the *resolved* config: a file path, or an inline config dict
    from the registry (#434). Every connection helper accepts both forms, so
    command bodies need no change.

    Args:
        required: Whether a connection must be given.
        pass_registry: Also pass ``registry`` on to the callback, for a command
            that resolves a second connection (``compare --against-connection``).

    Returns:
        Callable[[Callable[..., Any]], Callable[..., Any]]: The decorator.
    """

    def decorate(command: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(command)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            registry = kwargs.pop("registry", None)
            kwargs["connection_file"] = _resolve_config(
                kwargs.pop("connection", None),
                kwargs.get("connection_file"),
                registry,
                required=required,
            )
            if pass_registry:
                kwargs["registry"] = registry
            return command(*args, **kwargs)

        wrapped = _registry_options(wrapper)
        return click.option(
            "--connection-file",
            default=None,
            type=click.Path(exists=True, dir_okay=False),
            help="Path to the Odoo connection file. Mutually exclusive with "
            "--connection.",
        )(wrapped)

    return decorate


def _run_dry_run_validation(config: str | dict[str, Any], **kwargs: Any) -> None:
    """Run dry-run validation mode without importing."""
    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict
    from .lib.internal.ui import _show_error_panel

    filename = kwargs.get("filename")
    model = kwargs.get("model")
    separator = kwargs.get("separator", ";")
    encoding = kwargs.get("encoding", "utf-8")
    ignore = kwargs.get("ignore")

    if not filename:
        _show_error_panel("Dry Run Error", "No file specified for validation.")
        return

    # Infer model if not provided
    if not model:
        model = _infer_model_from_filename(filename)
        if not model:
            _show_error_panel(
                "Model Not Found",
                "Could not infer model from filename. Please use the --model option.",
            )
            return

    # Parse ignore list
    ignore_list: list[str] = []
    if ignore:
        ignore_list = [col.strip() for col in ignore.split(",") if col.strip()]

    log.info(f"Starting dry-run validation for {model}...")

    try:
        # The config is already resolved (file path or inline dict) with any
        # --protocol composed in by _effective_config.
        if isinstance(config, dict):
            conn = get_connection_from_dict(config)
        else:
            conn = get_connection_from_config(config)

        # Get model fields info
        model_obj = conn.get_model(model)
        fields_info = model_obj.fields_get()

        # Run validation
        result = validate_csv_data(
            file_path=filename,
            model=model,
            fields_info=fields_info,
            connection=conn,
            separator=separator,
            encoding=encoding,
            ignore=ignore_list,
        )

        # Display results
        display_validation_results(result, model)

    except Exception as e:
        _show_error_panel("Validation Error", f"Failed to validate data: {e}")


def _execute_post_action(
    config: Any,
    model: str | None,
    action_name: str,
    id_map: dict[str, int],
    context: dict[str, Any],
    timeout: int = 600,
) -> bool:
    """Execute a method on all successfully imported records.

    Args:
        config: Connection configuration (file path or dict).
        model: The Odoo model name.
        action_name: The method name to call on the records.
        id_map: Mapping of external IDs to database IDs.
        context: Odoo context to use for the method call.
        timeout: Timeout in seconds for the RPC call (default: 600 = 10 minutes).

    Returns:
        True if the action completed successfully or timed out (server may have
        completed), False if it definitively failed.
    """
    import socket

    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict

    if not model:
        log.error("Cannot execute post-action: model name is required.")
        return False

    if not id_map:
        log.warning("No records were imported, skipping post-action.")
        return False

    # Get all database IDs from the id_map
    db_ids = list(id_map.values())
    if not db_ids:
        log.warning("No record IDs available for post-action.")
        return False

    log.info(
        f"Executing post-action '{action_name}' on {len(db_ids)} "
        f"records of model '{model}' (timeout: {timeout}s)..."
    )

    try:
        # Get connection
        if isinstance(config, dict):
            conn = get_connection_from_dict(config)
        else:
            conn = get_connection_from_config(config)

        # Set a longer timeout for the post-action
        # This helps with large inventory adjustments
        original_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(timeout)

        try:
            # Get the model and call the method
            model_obj = conn.get_model(model)

            # Check if the method exists
            if not hasattr(model_obj, action_name):
                log.error(
                    f"Method '{action_name}' not found on model '{model}'. "
                    f"Make sure the method exists and is accessible via RPC."
                )
                return False

            # Call the method with the record IDs
            # Most Odoo methods accept a list of IDs as the first argument
            method = getattr(model_obj, action_name)
            result = method(db_ids, context=context)

            log.info(
                f"Post-action '{action_name}' completed successfully on "
                f"{len(db_ids)} records."
            )
            if result:
                log.debug(f"Post-action result: {result}")
            return True

        finally:
            # Restore original timeout
            socket.setdefaulttimeout(original_timeout)

    except (TimeoutError, ConnectionError) as e:
        log.warning(f"Post-action '{action_name}' timed out or connection lost: {e}")
        log.warning(
            "The operation may have completed on the server. "
            "Proceeding with subsequent steps..."
        )
        # Return True to allow move date update to proceed
        # The server likely completed the operation
        return True

    except Exception as e:
        log.error(f"Failed to execute post-action '{action_name}': {e}")
        log.error(
            "The import was successful, but the post-action failed. "
            "You may need to run the action manually."
        )
        return False


def _get_product_ids_from_quants(
    config: Any,
    quant_ids: list[int],
) -> list[int]:
    """Extract product IDs from a list of quant IDs.

    Args:
        config: Connection configuration (file path or dict).
        quant_ids: List of stock.quant database IDs.

    Returns:
        List of unique product IDs from the quants.
    """
    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict

    if not quant_ids:
        return []

    try:
        if isinstance(config, dict):
            conn = get_connection_from_dict(config)
        else:
            conn = get_connection_from_config(config)

        quant_model = conn.get_model("stock.quant")
        quant_data = quant_model.read(quant_ids, ["product_id"])
        product_ids = list(
            set(q["product_id"][0] for q in quant_data if q.get("product_id"))
        )
        log.debug(
            f"Extracted {len(product_ids)} product IDs from {len(quant_ids)} quants"
        )
        return product_ids

    except Exception as e:
        log.error(f"Failed to extract product IDs from quants: {e}")
        return []


def _update_inventory_move_dates(
    config: Any,
    move_date: str,
    context: dict[str, Any],
    product_ids: list[int],
    time_window_hours: float = 2.0,
) -> None:
    """Update stock move dates for inventory adjustment moves.

    After action_apply_inventory creates stock moves with today's date,
    this function updates them to the specified date.

    Args:
        config: Connection configuration (file path or dict).
        move_date: Target date in YYYY-MM-DD or YYYY-MM-DD HH:MM:SS format.
        context: Odoo context to use.
        product_ids: List of product IDs to filter moves by.
        time_window_hours: How far back to look for moves (default: 2 hours).
            This handles cases where the post-action timed out but completed
            on the server.
    """
    from datetime import datetime, timedelta, timezone

    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict

    # Parse the move_date
    try:
        if " " in move_date:
            # Full datetime format
            dt = datetime.strptime(move_date, "%Y-%m-%d %H:%M:%S")
        else:
            # Date only - set to start of day
            dt = datetime.strptime(move_date, "%Y-%m-%d")
        move_date_str = dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError as e:
        log.error(f"Invalid --move-date format: {e}")
        log.error("Expected format: YYYY-MM-DD or YYYY-MM-DD HH:MM:SS")
        return

    if not product_ids:
        log.warning("No product IDs available for move date update.")
        return

    log.info(
        f"Updating inventory move dates to {move_date_str} "
        f"for {len(product_ids)} product(s)..."
    )

    # Get connection
    try:
        if isinstance(config, dict):
            conn = get_connection_from_dict(config)
        else:
            conn = get_connection_from_config(config)

        # Find inventory adjustment location
        location_model = conn.get_model("stock.location")
        inv_adj_locs = location_model.search([("usage", "=", "inventory")])

        if not inv_adj_locs:
            log.error("Could not find inventory adjustment location.")
            return

        # Calculate the time window cutoff
        # Use a generous window to handle timeout scenarios where the server
        # completed the operation but we lost the connection
        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=time_window_hours)
        cutoff_str = cutoff_time.strftime("%Y-%m-%d %H:%M:%S")

        log.debug(
            f"Searching for moves created after {cutoff_str} "
            f"(time window: {time_window_hours} hours)"
        )

        # Build the search domain
        # - From or to inventory adjustment location
        # - For the products we imported
        # - State = done (action_apply_inventory completes them)
        # - Created within the time window
        domain: list[Any] = [
            "|",
            ("location_id", "in", inv_adj_locs),
            ("location_dest_id", "in", inv_adj_locs),
            ("product_id", "in", product_ids),
            ("state", "=", "done"),
            ("create_date", ">=", cutoff_str),
        ]

        # Find stock moves
        move_model = conn.get_model("stock.move")
        move_ids = move_model.search(domain)

        if not move_ids:
            log.warning(
                "No stock moves found to update. "
                "The inventory adjustment may not have created any moves yet, "
                "or the moves may be older than the time window."
            )
            return

        # Update the date on these moves
        move_model.write(move_ids, {"date": move_date_str}, context=context)

        log.info(f"Updated date to {move_date_str} on {len(move_ids)} stock move(s).")

    except Exception as e:
        log.error(f"Failed to update stock move dates: {e}")
        log.error(
            "The import and inventory adjustment succeeded, but move dates "
            "could not be updated. You may need to update them manually."
        )


def _command_option_specs(command: click.Command) -> dict[str, tuple[str, bool, bool]]:
    """Map each option of a command to ``(long flag, is_flag, multiple)``.

    Args:
        command: The Click command to introspect.

    Returns:
        dict[str, tuple[str, bool, bool]]: Param name -> its primary ``--long``
        option, whether it is a boolean flag, and whether it is repeatable.
    """
    specs: dict[str, tuple[str, bool, bool]] = {}
    for param in command.params:
        if isinstance(param, click.Option) and param.name:
            long_opt = next(
                (o for o in param.opts if o.startswith("--")),
                param.opts[0] if param.opts else "",
            )
            if long_opt:
                specs[param.name] = (
                    long_opt,
                    bool(param.is_flag),
                    bool(param.multiple),
                )
    return specs


def _flow_path_options() -> dict[str, set[str]]:
    """Map each flow command to the ``with:`` keys that are filesystem paths.

    Derived from each command's own option types (``click.Path`` / ``click.File``)
    rather than a hand-kept list, so under ``paths: flow_dir`` every path option is
    resolved against the flow file and a newly-added path option is covered
    automatically. A registry ``connection`` key is a name, not a path type, so it
    is correctly excluded.

    Returns:
        dict[str, set[str]]: Command name -> its path-typed option keys.
    """
    from .lib.flow import VALID_COMMANDS

    return {
        name: {
            param.name
            for param in cli.commands[name].params
            if param.name and isinstance(param.type, (click.Path, click.File))
        }
        for name in VALID_COMMANDS
    }


def _step_flag_set(with_: dict[str, Any], name: str) -> bool:
    """Whether a step's ``with`` sets a boolean flag, matching the argv builder.

    Args:
        with_: The step's resolved options.
        name: The flag's parameter name (e.g. ``dry_run``).

    Returns:
        bool: True when the flag would be passed to the command, using the same
        truthiness :func:`_build_step_argv` applies (YAML ``true`` or the strings
        ``true``/``1``/``yes``).
    """
    value = with_.get(name)
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


def _build_step_argv(
    with_: dict[str, Any], specs: dict[str, tuple[str, bool, bool]]
) -> list[str]:
    """Turn a step's ``with`` mapping into CLI argv for its command.

    Args:
        with_: The step's options (keys are the command's flags, underscored).
        specs: Option specs from :func:`_command_option_specs`.

    Returns:
        list[str]: The argv to pass to the command.
    """
    argv: list[str] = []
    for key, value in with_.items():
        spec = specs.get(key)
        if spec is None:
            continue  # validated in preflight; ignore defensively
        long_opt, is_flag, multiple = spec
        if is_flag:
            if value is True or str(value).strip().lower() in ("true", "1", "yes"):
                argv.append(long_opt)
        elif multiple:
            for item in value if isinstance(value, list) else [value]:
                argv.extend([long_opt, str(item)])
        else:
            argv.extend([long_opt, str(value)])
    return argv


def _materialise_mapping(spec: "MappingSpec", with_: dict[str, Any]) -> str:
    """Transform the step's source through a declarative mapping, return the path.

    Compiles the mapping, validates it against the source rows, runs the existing
    :class:`~fluvo.lib.transform.Processor` to produce a transformed sibling file,
    and rewrites ``with_`` to import that file as the mapping's model. No new
    execution path: the import command runs unchanged over the transformed file.

    Args:
        spec: The step's compiled mapping.
        with_: The step's options (mutated: ``filename`` and ``model`` are set).

    Returns:
        str: Path to the temporary transformed file, for the caller to clean up.

    Raises:
        InputError: If the mapping does not match the source rows.
    """
    import tempfile

    import polars as pl

    from .lib import mapping as mapping_lib
    from .lib.core import InputError
    from .lib.transform import Processor

    src = with_.get("filename")
    if not src:
        raise InputError("a `mapping` step needs a `filename` (the source to map).")
    sep = str(with_.get("separator", ";"))
    source_df = pl.read_csv(
        src, separator=sep, infer_schema_length=0, truncate_ragged_lines=True
    )
    mapping_lib.validate_against_source(spec, source_df)
    compiled = mapping_lib.compile_mapping(spec)

    src_dir = os.path.dirname(os.path.abspath(src))
    fd, tmp = tempfile.mkstemp(prefix=".fluvo_mapped_", suffix=".csv", dir=src_dir)
    os.close(fd)
    result_df = Processor(dataframe=source_df, mapping=compiled, separator=sep).process(
        filename_out=tmp
    )
    result_df.write_csv(tmp, separator=sep)

    with_["filename"] = tmp
    with_["model"] = spec.model
    return tmp


def _run_flow_step(
    command: str, with_: dict[str, Any], mapping: "MappingSpec | None" = None
) -> StepOutcome:
    """Execute one flow step by invoking its fluvo command (one code path).

    Args:
        command: The command name (import/export/write/migrate).
        with_: The step's resolved options.
        mapping: The step's compiled ``mapping:`` block, or None. When present,
            the source is transformed through it first and the import runs over
            the result.

    Returns:
        StepOutcome: Whether the step succeeded and any fail file it produced.
    """
    with_ = dict(with_)
    mapped_tmp: str | None = None
    if mapping is not None:
        from .lib.core import FluvoError

        try:
            mapped_tmp = _materialise_mapping(mapping, with_)
        except FluvoError as exc:
            return StepOutcome(ok=False, error=str(exc))
        except Exception as exc:  # a malformed source, a polars error, etc.
            return StepOutcome(ok=False, error=f"mapping failed: {exc}")
    try:
        return _invoke_step_command(command, with_)
    finally:
        if mapped_tmp and os.path.exists(mapped_tmp):
            try:
                os.remove(mapped_tmp)
            except OSError as exc:  # pragma: no cover - cleanup is best-effort
                log.debug(f"Could not remove temp mapped file {mapped_tmp}: {exc}")


def _invoke_step_command(command: str, with_: dict[str, Any]) -> StepOutcome:
    """Invoke one command for a flow step and capture its outcome.

    Args:
        command: The command name (import/export/write/migrate).
        with_: The step's options (already mapping-transformed if applicable).

    Returns:
        StepOutcome: The command's outcome plus any fail file it produced.
    """
    cmd = cli.commands[command]
    argv = _build_step_argv(with_, _command_option_specs(cmd))
    ok = True
    error: str | None = None
    try:
        cmd.main(argv, standalone_mode=False, prog_name=f"fluvo {command}")
    except SystemExit as exc:
        ok = exc.code in (0, None)
        error = None if ok else f"exited with code {exc.code}"
    except click.exceptions.Exit as exc:
        ok = exc.exit_code == 0
    except click.exceptions.Abort:
        ok, error = False, "aborted"
    except click.ClickException as exc:
        exc.show()
        ok, error = False, exc.format_message()
    except Exception as exc:  # unexpected: surface it, don't crash the whole run
        log.error(f"Step '{command}' raised an unexpected error: {exc}")
        ok, error = False, str(exc)

    # A dry-run step writes nothing (adopt and post return before their fail
    # file), so any `<stem>_fail.csv` present is stale from an earlier real run;
    # a preview must never drive on_error or the exit code, so its fail file is
    # not inspected.
    if _step_flag_set(with_, "dry_run"):
        return StepOutcome(ok=ok, error=error)

    fail_file: str | None = None
    fail_rows = 0
    # A partial step (command exited zero but left failed rows) must not read as
    # `ok` in a flow (#390): find the step's fail file and count its rows, so a
    # partial import OR post drives on_error and the run exit code. The import
    # source is the `filename` option; the post source is the `file` option.
    try:
        path = _step_fail_file(command, with_)
        rows = _count_fail_file_rows(path) if path else 0
        if rows > 0:
            fail_file, fail_rows = path, rows
    except Exception as exc:  # pragma: no cover - reporting is best-effort
        log.debug(f"Could not inspect fail file for step '{command}': {exc}")

    return StepOutcome(ok=ok, fail_file=fail_file, fail_rows=fail_rows, error=error)


def _fail_file_config_hint(
    connection: str | None, connection_file: str | None, registry: str | None
) -> str | dict[str, Any]:
    """Return just enough config to name a step's fail-file directory (#390).

    Never resolves a connection's secret: an inline registry entry's ``*_cmd``
    would run, or its ``*_env`` would be required, merely to name a directory.

    Args:
        connection: The step's ``connection:`` registry key, if any.
        connection_file: The step's ``connection_file:`` path, if any.
        registry: The step's ``registry:`` path, if any.

    Returns:
        str | dict[str, Any]: A path (env follows its stem) or ``_env_name`` hint.
    """
    if connection:
        from .lib import registry as registry_lib

        registry_path = registry_lib.discover_registry(registry)
        if not registry_path:
            return {"_env_name": connection}
        return registry_lib.fail_file_env_hint(connection, registry_path)
    if connection_file:
        return connection_file
    return ""


def _count_fail_file_rows(path: str | None) -> int:
    """Count the data rows (excluding the header) in a fail file.

    This is the single definition of a "partial" outcome's size, shared by the
    flow runner and ``fluvo import --fail-on-partial`` so the word means one thing:
    rows that Odoo rejected and that were written to the fail file.

    Args:
        path: The fail-file path, or None.

    Returns:
        int: The number of failed data rows, or 0 when the file is absent or holds
        only a header.
    """
    if not path or not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as handle:
        rows = sum(1 for _ in handle) - 1
    return max(rows, 0)


def _step_fail_file(command: str, with_: dict[str, Any]) -> str | None:
    """Return the fail-file path a step would write, or None if not applicable.

    Args:
        command: The step command (``import`` / ``post`` / ...).
        with_: The step's resolved options.

    Returns:
        str | None: The expected fail-file path, or None when the command has no
        fail file or the options needed to locate it are missing.
    """
    # `filename` is the --file flag's param name (reading "file" missed it, #402).
    if command == "import" and with_.get("model") and with_.get("filename"):
        # Name the fail-file directory the same way the import does, so a failing
        # step is not reported `ok`. A step that gives `connection:` (a registry
        # key) rather than `connection_file:` lands the fail file under an env
        # subfolder named after the key; reading `connection_file` alone saw an
        # empty path, found no env, and looked in the wrong directory (#390).
        #
        # Only the env NAME is needed — never the resolved connection: resolving
        # an inline registry entry would run its secret `*_cmd` or require a
        # `*_env` just to name a directory (HQ review). `fail_file_env_hint`
        # derives the env without that side effect.
        config = _fail_file_config_hint(
            with_.get("connection"),
            with_.get("connection_file"),
            with_.get("registry"),
        )
        return expected_fail_file(
            config,
            with_["model"],
            with_["filename"],
            fail=bool(with_.get("fail")),
            separator=with_.get("separator", ","),
            encoding=with_.get("encoding", "utf-8"),
        )
    if command == "write" and with_.get("model") and with_.get("filename"):
        # `write` always lands its fail file next to the source file as
        # `<model>_write_fail.csv` (writer.run_write), with no env/connection
        # subfolder — so a failing `write` step surfaces its fail rows in the
        # flow summary and drives on_error, like import and post (finding C).
        model_filename = str(with_["model"]).replace(".", "_")
        return str(Path(with_["filename"]).parent / f"{model_filename}_write_fail.csv")
    if command == "adopt" and with_.get("filename"):
        # `adopt` writes `<stem>_adopt_fail.csv` next to the source (adopt_cmd),
        # where the stem is the source file without its extension. Rows it cannot
        # adopt — an ambiguous key, a double claim, an id that already points
        # elsewhere — land there, so a partial adopt drives on_error and the run
        # exit code exactly like a partial import (#390), rather than reading `ok`
        # while a domain's bindings silently went missing.
        stem = os.path.splitext(str(with_["filename"]))[0]
        return f"{stem}_adopt_fail.csv"
    if command == "post" and with_.get("file"):
        from .lib.actions.move_poster import post_fail_file_for

        return post_fail_file_for(with_["file"])
    return None


def _render_flow_summary(results: list[StepResult], aborted: bool) -> None:
    """Print the per-step and whole-run summary, listing fail files together.

    Args:
        results: The step results from the run.
        aborted: Whether an ``on_error: abort`` stopped the run early.
    """
    from rich.console import Console
    from rich.panel import Panel

    marks = {
        "ok": "[green]ok[/green]",
        "partial": "[yellow]PARTIAL[/yellow]",
        "failed": "[red]FAILED[/red]",
    }
    lines = []
    for result in results:
        mark = marks[result.outcome.status]
        extra = (
            f"  ([red]{result.outcome.fail_rows}[/red] failed rows)"
            if result.outcome.fail_rows
            else ""
        )
        lines.append(
            f"  {mark}  {result.flow}:{result.step_id} ({result.command}){extra}"
        )
    body = "\n".join(lines) if lines else "  (no steps ran)"

    with_fail_files = [r for r in results if r.outcome.fail_file]
    if with_fail_files:
        body += "\n\n[bold yellow]Fail files written:[/bold yellow]"
        for result in with_fail_files:
            body += (
                f"\n  {result.flow}:{result.step_id} -> "
                f"{result.outcome.fail_file} ({result.outcome.fail_rows} rows)"
            )

    failed = [r for r in results if not r.outcome.ok]
    partial = [r for r in results if r.outcome.status == "partial"]
    if failed:
        title = "[bold red]Flow run failed[/bold red]"
        border = "red"
        body += f"\n\n[bold red]{len(failed)} step(s) failed.[/bold red]"
        if aborted:
            body += " Run aborted at the first failure (on_error: abort)."
    elif partial:
        # No command failed, but rows were rejected — this exits 3, and under the
        # default on_error: abort the run stopped at the first partial, so say so
        # rather than imply everything after it ran.
        title = "[bold yellow]Flow run: rows rejected[/bold yellow]"
        border = "yellow"
        body += (
            f"\n\n[bold yellow]{len(partial)} step(s) rejected rows "
            "(no command failed) — exit code 3.[/bold yellow]"
        )
        if aborted:
            body += (
                " Run aborted at the first partial step (on_error: abort); "
                "later steps did not run."
            )
    else:
        title = "[bold green]Flow run complete[/bold green]"
        border = "green"

    Console().print(Panel(body, title=title, border_style=border, expand=False))


def _render_dry_run(flow_file: "FlowFile", flows: "list[Flow]") -> None:
    """Print the fully-resolved plan without executing anything (--dry-run, #251).

    Shows the resolved variables and, for each step, the exact command line that
    *would* run — built from the same argv logic the executor uses, so the plan
    can't drift from reality. Connections are shown as file paths only; no secret
    is read or printed.

    Args:
        flow_file: The parsed flow file (for its resolved variables).
        flows: The selected flows to describe.
    """
    from rich.console import Console
    from rich.panel import Panel

    lines: list[str] = []
    if flow_file.vars:
        lines.append("[bold]Variables (resolved):[/bold]")
        for name, value in flow_file.vars.items():
            lines.append(f"  {name} = {value}")
        lines.append("")

    for flow in flows:
        lines.append(
            f"[bold cyan]Flow: {flow.name}[/bold cyan]  (on_error: {flow.on_error})"
        )
        for step in flow.steps:
            argv = _build_step_argv(
                step.with_, _command_option_specs(cli.commands[step.run])
            )
            cmdline = "fluvo " + step.run
            if argv:
                cmdline += " " + " ".join(shlex.quote(arg) for arg in argv)
            override = (
                ""
                if step.on_error == flow.on_error
                else f"  (on_error: {step.on_error})"
            )
            lines.append(f"  [bold]{step.id}[/bold]{override}")
            lines.append(f"    {cmdline}")
        lines.append("")

    body = "\n".join(lines).rstrip() or "(no steps)"
    Console().print(
        Panel(
            body,
            title="[bold]Flow plan — dry run (nothing executed)[/bold]",
            border_style="blue",
            expand=False,
        )
    )


def _collect_mapping_sets(flows: "list[Flow]") -> "list[SetSource]":
    """Collect the distinct mapping sets the selected flows' mappings declare.

    Deduplicated across every step by label, content hash, key/value columns and
    match mode, in first-seen order. These are the sets *declared* by the selected
    steps' mappings — a step an abort kept from running still contributes its
    declared sets.

    Args:
        flows: The selected flows (each step's ``mapping`` is read, if any).

    Returns:
        list[SetSource]: The distinct set sources declared across the run.
    """
    from .lib.mapping import SetSource, _set_fingerprint, mapping_set_sources

    seen: set[tuple[str, str, str, str, str]] = set()
    out: list[SetSource] = []
    for flow in flows:
        for step in flow.steps:
            if step.mapping is None:
                continue
            for src in mapping_set_sources(step.mapping):
                fingerprint = _set_fingerprint(src)
                if fingerprint not in seen:
                    seen.add(fingerprint)
                    out.append(src)
    return out


def _write_run_summary_json(
    path: str,
    results: list[StepResult],
    aborted: bool,
    planned: int | None = None,
    mapping_sets: "list[SetSource] | None" = None,
) -> None:
    """Write a machine-readable JSON summary of a flow run.

    The summary is written even when the run aborts, so a reconciliation report
    always has a per-step record (rows that failed, and where) rather than having
    to parse the console output of a run that stopped early. When the run aborted,
    ``totals.planned`` and ``totals.skipped`` expose how many steps never ran, so
    a caller does not mistake an exit code of ``3`` for "every step ran".

    Args:
        path: Destination path for the JSON file.
        results: The step results from the run.
        aborted: Whether an ``on_error: abort`` stopped the run early.
        planned: Total steps selected for the run (executed plus skipped). When
            omitted, it defaults to the number that ran (nothing skipped).
        mapping_sets: The distinct mapping sets the run's mappings declare,
            recorded under ``mapping_sets`` by label, kind, content hash, row
            count, and the key/value columns and match mode, for audit and
            reproducibility.
    """
    import tempfile

    from .lib.flow_runner import run_exit_code

    steps = [
        {
            "flow": r.flow,
            "step": r.step_id,
            "command": r.command,
            "status": r.outcome.status,
            "fail_file": r.outcome.fail_file,
            "fail_rows": r.outcome.fail_rows,
            "error": r.outcome.error,
        }
        for r in results
    ]
    planned_steps = planned if planned is not None else len(results)
    totals = {
        "planned": planned_steps,
        "steps": len(results),
        "skipped": max(planned_steps - len(results), 0),
        "ok": sum(1 for r in results if r.outcome.status == "ok"),
        "partial": sum(1 for r in results if r.outcome.status == "partial"),
        "failed": sum(1 for r in results if r.outcome.status == "failed"),
        "fail_rows": sum(r.outcome.fail_rows for r in results),
    }
    summary = {
        "schema": "fluvo.flow-summary/1",
        "fluvo_version": get_version("fluvo"),
        "ok": not any(not r.outcome.succeeded for r in results),
        "exit_code": run_exit_code(results),
        "aborted": aborted,
        "totals": totals,
        "mapping_sets": [
            {
                "label": s.label,
                "kind": s.kind,
                "sha256": s.sha256,
                "rows": s.rows,
                "key": s.key,
                "value": s.value,
                "match": s.match,
            }
            for s in (mapping_sets or [])
        ],
        "steps": steps,
    }
    # Write to a sibling temp file and rename, so a reader (a reconciliation step)
    # never sees a half-written summary.
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".fluvo_summary_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        # A successful replace renamed tmp away; anything left is a failed write.
        if os.path.exists(tmp):
            os.remove(tmp)


def _flow_plan_payload(flow_file: "FlowFile", flows: "list[Flow]") -> dict[str, Any]:
    """Build the machine-readable plan for ``--dry-run --json`` and ``--list``.

    Args:
        flow_file: The parsed flow file (for its resolved variables).
        flows: The selected flows to describe.

    Returns:
        dict[str, Any]: The plan — resolved variables and, per flow, its steps
        with their command and resolved ``with`` options.
    """
    return {
        "fluvo_version": get_version("fluvo"),
        "vars": dict(flow_file.vars),
        "flows": [
            {
                "name": flow.name,
                "on_error": flow.on_error,
                "steps": [
                    {
                        "id": step.id,
                        "command": step.run,
                        "on_error": step.on_error,
                        "with": step.with_,
                    }
                    for step in flow.steps
                ],
            }
            for flow in flows
        ],
    }


def _render_flow_list(
    flow_file: "FlowFile", flows: "list[Flow]", as_json: bool
) -> None:
    """List the selected flows and their steps, as text or JSON (``--list``).

    Args:
        flow_file: The parsed flow file.
        flows: The selected flows.
        as_json: When True, emit JSON; otherwise a short human-readable list.
    """
    if as_json:
        payload = {
            "schema": "fluvo.flow-list/1",
            **_flow_plan_payload(flow_file, flows),
        }
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    from rich.console import Console

    console = Console()
    if not flows:
        console.print("(no flows)")
        return
    for flow in flows:
        steps = ", ".join(f"{s.id} ({s.run})" for s in flow.steps)
        console.print(f"[bold]{flow.name}[/bold]: {steps}")


def run_project_flow(
    flow_file: str,
    flow_names: list[str] | None,
    cli_vars: dict[str, str],
    dry_run: bool = False,
    summary_json: str | None = None,
    list_flows: bool = False,
    as_json: bool = False,
) -> None:
    """Parse, validate, and execute a ``flows.yml`` (#251).

    Args:
        flow_file: Path to the flow file.
        flow_names: Flow names to run (from ``--run``), or ``None`` for all.
        cli_vars: Variable overrides from ``--var``.
        dry_run: When True, print the resolved plan and execute nothing.
        summary_json: When given, write a machine-readable JSON run summary to
            this path, even when the run aborts (``--summary-json``).
        list_flows: When True, list the flows and exit without running anything.
        as_json: When True, render ``--list`` / ``--dry-run`` as JSON.

    Raises:
        SystemExit: with code 1 if the file is invalid or a step's command
            failed, or code 3 if the run finished but a step rejected rows to a
            fail file (see :func:`~fluvo.lib.flow_runner.run_exit_code`).
        click.UsageError: if ``--json`` is given without ``--list``/``--dry-run``.
    """
    from .lib.flow import VALID_COMMANDS, FlowError, parse_flow_file, select_flows
    from .lib.flow_runner import run_exit_code, run_flows
    from .lib.internal.ui import _show_error_panel

    # `--json` is an OUTPUT FORMAT for --list / --dry-run, never a run modifier.
    # Without one of them it would otherwise fall through to a real run, so
    # someone passing --json to preview the plan would instead write to the
    # target database. Reject the combination up front (exit 2), before parsing
    # or running anything.
    if as_json and not (list_flows or dry_run):
        raise click.UsageError(
            "--json only formats the output of --list or --dry-run; on its own it "
            "does not run the flow. Add --list or --dry-run, or drop --json to run."
        )

    # Source the set from flow.VALID_COMMANDS so a new command (e.g. `post`,
    # #358) cannot be added there yet forgotten here, leaving its `with:`
    # parameters unvalidated.
    known_options = {
        name: set(_command_option_specs(cli.commands[name])) for name in VALID_COMMANDS
    }
    # Which `with:` keys are filesystem paths, derived from each command's own
    # option types — so `paths: flow_dir` resolves every path option (not a fixed
    # subset) and a new path option is covered without touching the flow runner.
    path_options = _flow_path_options()
    try:
        parsed = parse_flow_file(
            flow_file,
            cli_vars=cli_vars,
            known_options=known_options,
            path_options=path_options,
        )
        flows = select_flows(parsed, flow_names)
    except FlowError as exc:
        _show_error_panel("Invalid flow file", str(exc))
        raise SystemExit(1) from exc

    if list_flows:
        _render_flow_list(parsed, flows, as_json)
        return

    if dry_run:
        if as_json:
            payload = {
                "schema": "fluvo.flow-plan/1",
                **_flow_plan_payload(parsed, flows),
            }
            click.echo(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _render_dry_run(parsed, flows)
        return

    log.info(
        f"Running {len(flows)} flow(s) from '{flow_file}': "
        f"{', '.join(f.name for f in flows)}"
    )
    planned = sum(len(f.steps) for f in flows)
    results, aborted = run_flows(flows, _run_flow_step)
    _render_flow_summary(results, aborted)
    if summary_json:
        _write_run_summary_json(
            summary_json, results, aborted, planned, _collect_mapping_sets(flows)
        )
    code = run_exit_code(results)
    if code:
        raise SystemExit(code)


@click.group(
    context_settings=dict(help_option_names=["-h", "--help"]),
    invoke_without_command=True,
)
@click.version_option(version=get_version("fluvo"))
@click.option(
    "-v", "--verbose", is_flag=True, help="Enable verbose, debug-level logging."
)
@click.option(
    "--log-file",
    default=None,
    type=click.Path(),
    help="Path to a file to write logs to, in addition to the console.",
)
@click.option(
    "--flow-file",
    type=click.Path(exists=True, dir_okay=False),
    help="Path to the YAML flow file. Defaults to 'flows.yml' in current directory.",
)
@click.option(
    "--run",
    "flow_name",
    help="Run only these flows from the file (comma-separated names); "
    "default runs every flow in file order.",
)
@click.option(
    "--var",
    "cli_vars",
    multiple=True,
    metavar="NAME=VALUE",
    help="Override a flow variable (repeatable). Highest precedence: "
    "--var > env.* > the file's vars block. If the value is a path and the "
    "flow uses `paths: flow_dir`, a relative value resolves against the flow "
    "file, not your working directory — pass an absolute path (or one relative "
    "to the flow file) to be sure.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print the fully-resolved flow plan (the exact command per step) and "
    "exit without executing anything. Variables appear verbatim in the plan, so "
    "keep secrets out of vars (reference connection files by path).",
)
@click.option(
    "--summary-json",
    type=click.Path(dir_okay=False),
    default=None,
    help="Write a machine-readable JSON summary of the run (per-step status, "
    "fail files and row counts, and the overall verdict) to this path. It is "
    "written even when the run aborts, so a reconciliation report always has it.",
)
@click.option(
    "--list",
    "list_flows",
    is_flag=True,
    default=False,
    help="List the flows in the file (name, step ids and commands) and exit "
    "without running anything. An unknown --run name exits non-zero.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="With --list or --dry-run, emit machine-readable JSON instead of "
    "formatted text, so a script can decide what to run.",
)
@click.pass_context
def cli(
    ctx: click.Context,
    verbose: bool,
    log_file: str | None,
    flow_file: str | None,
    flow_name: str | None,
    cli_vars: tuple[str, ...],
    dry_run: bool,
    summary_json: str | None,
    list_flows: bool,
    as_json: bool,
) -> None:
    """Fluvo: A tool for importing, exporting, and processing data."""
    setup_logging(verbose, log_file)

    # If a subcommand is invoked, it's Single-Action mode. Let it proceed.
    if ctx.invoked_subcommand is not None:
        return

    # Clear any summary file from a previous run up front, so an early exit — an
    # invalid flow file, a bad --var, an unknown --run, or --dry-run — never
    # leaves a stale `ok: true` report for a reconciliation step to misread. A
    # real run writes a fresh one at the end.
    if summary_json and os.path.exists(summary_json):
        try:
            os.remove(summary_json)
        except OSError as exc:  # pragma: no cover - best-effort cleanup
            log.debug(f"Could not remove stale summary file {summary_json}: {exc}")

    # --- Project Mode Logic ---
    effective_flow_file = flow_file
    if not effective_flow_file:
        default_flow_file = Path("flows.yml")
        if default_flow_file.exists():
            log.info("No --flow-file specified, using default 'flows.yml'.")
            effective_flow_file = str(default_flow_file)
        else:
            # No subcommand, no --flow-file, and no default flows.yml -> show help.
            click.echo(ctx.get_help())
            return

    from .lib.internal.ui import _show_error_panel

    parsed_vars: dict[str, str] = {}
    for item in cli_vars:
        if "=" not in item:
            _show_error_panel(
                "Invalid --var",
                f"--var must be NAME=VALUE, got '{item}'.",
            )
            raise SystemExit(1)
        name, value = item.split("=", 1)
        parsed_vars[name.strip()] = value

    flow_names = (
        [n.strip() for n in flow_name.split(",") if n.strip()] if flow_name else None
    )
    run_project_flow(
        effective_flow_file,
        flow_names,
        parsed_vars,
        dry_run=dry_run,
        summary_json=summary_json,
        list_flows=list_flows,
        as_json=as_json,
    )


# --- Module Management Command Group ---
@cli.group(name="connections")
def connections_group() -> None:
    """Describe the connections a registry defines, never their secrets (#437)."""


_REGISTRY_ARG = click.option(
    "--registry",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to the connection registry (TOML). Defaults to $FLUVO_REGISTRY, "
    "./fluvo-connections.toml, or [tool.fluvo.connections] in ./pyproject.toml.",
)
_JSON_ARG = click.option(
    "--json", "as_json", is_flag=True, help="Print JSON for other tools to read."
)


def _registry_or_fail(registry: str | None) -> str:
    """The registry to describe, or a usage error when there is none.

    Args:
        registry: The explicit ``--registry`` path, if any.

    Returns:
        str: The registry path.

    Raises:
        click.UsageError: When no registry is found, or discovery is ambiguous.
    """
    from .lib.core import InputError
    from .lib.registry import discover_registry

    try:
        path = discover_registry(registry)
    except InputError as exc:
        raise click.UsageError(str(exc)) from exc
    if not path:
        raise click.UsageError(
            "No connection registry found: pass --registry, set $FLUVO_REGISTRY, "
            "or add ./fluvo-connections.toml or [tool.fluvo.connections] to "
            "./pyproject.toml."
        )
    return path


def _print_connections(rows: list[dict[str, Any]]) -> None:
    """Print connection descriptions as a table.

    Args:
        rows: Descriptions from the registry.
    """
    from rich.console import Console
    from rich.table import Table

    table = Table()
    for col in ("key", "hostname", "port", "database", "protocol", "login"):
        table.add_column(col)
    table.add_column("secret")
    table.add_column("source")
    for r in rows:
        if "secret_cmd" in r:
            secret = f"command: {' '.join(r['secret_cmd'])}"
        elif "secret_env" in r:
            secret = f"${r['secret_env']} ({'set' if r.get('secret_set') else 'unset'})"
        else:
            secret = "in file" if r.get("secret_set") else ""
        source = r["source"].get("file") or f"{r['source']['registry']} [{r['key']}]"
        table.add_row(
            r["key"],
            *(
                "" if r.get(c) is None else str(r[c])
                for c in ("hostname", "port", "database", "protocol", "login")
            ),
            f"[red]error: {r['error']}[/red]" if r.get("error") else secret,
            source,
        )
    Console().print(table)


@connections_group.command(name="list")
@_REGISTRY_ARG
@_JSON_ARG
def connections_list_cmd(registry: str | None, as_json: bool) -> None:
    """List every connection in the registry, without secrets.

    Args:
        registry: The explicit ``--registry`` path, if any.
        as_json: Print JSON instead of a table.

    Raises:
        click.ClickException: When the registry cannot be read.
    """
    from .lib.core import InputError
    from .lib.registry import describe_connections

    path = _registry_or_fail(registry)
    try:
        rows = describe_connections(path)
    except (InputError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(rows, indent=2))
    else:
        _print_connections(rows)


@connections_group.command(name="show")
@click.argument("key")
@_REGISTRY_ARG
@_JSON_ARG
def connections_show_cmd(key: str, registry: str | None, as_json: bool) -> None:
    """Show one connection from the registry, without secrets.

    Args:
        key: The connection key.
        registry: The explicit ``--registry`` path, if any.
        as_json: Print JSON instead of a table.

    Raises:
        click.ClickException: When the registry cannot be read or the key is
            not defined.
    """
    from .lib.core import InputError
    from .lib.registry import describe_connection

    path = _registry_or_fail(registry)
    try:
        row = describe_connection(key, path)
    except (InputError, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(row, indent=2))
    else:
        _print_connections([row])


@cli.group(name="module")
def module_group() -> None:
    """Commands for managing Odoo modules."""
    pass


@module_group.command(name="update-list")
@_connection_options()
def update_module_list_cmd(connection_file: str | dict[str, Any]) -> None:
    """Scans the addons path and updates the list of available modules."""
    run_update_module_list(config=connection_file)


@module_group.command(name="install")
@_connection_options()
@click.option(
    "-m",
    "--modules",
    "modules_str",
    required=True,
    help="A comma-separated list of module names to install or upgrade.",
)
def install_modules_cmd(
    connection_file: str | dict[str, Any], modules_str: str
) -> None:
    """Installs or upgrades a list of Odoo modules."""
    modules_list = [mod.strip() for mod in modules_str.split(",") if mod.strip()]
    run_module_installation(config=connection_file, modules=modules_list)


@module_group.command(name="uninstall")
@_connection_options()
@click.option(
    "-m",
    "--modules",
    "modules_str",
    required=True,
    help="A comma-separated list of module names to uninstall.",
)
def uninstall_modules_cmd(
    connection_file: str | dict[str, Any], modules_str: str
) -> None:
    """Uninstalls a list of Odoo modules."""
    modules_list = [mod.strip() for mod in modules_str.split(",")]
    run_module_uninstallation(config=connection_file, modules=modules_list)


@module_group.command(name="install-languages")
@_connection_options()
@click.option(
    "-l",
    "--languages",
    "languages_str",
    required=True,
    help="A comma-separated list of language codes to install (e.g., 'nl_BE,fr_FR').",
)
def install_languages_cmd(
    connection_file: str | dict[str, Any], languages_str: str
) -> None:
    """Installs one or more languages in the Odoo database."""
    languages_list = [lang.strip() for lang in languages_str.split(",")]
    run_language_installation(config=connection_file, languages=languages_list)


# --- Workflow Command Group ---
@cli.group(name="workflow")
def workflow_group() -> None:
    """Run legacy or complex post-import processing workflows."""
    pass


# --- Create Missing Variants Sub-command (#188) ---
@workflow_group.command(name="create-missing-variants")
@_connection_options()
@click.option(
    "--domain",
    default=None,
    help="Optional Odoo domain (Python list literal) to scope which product "
    "templates are checked, e.g. \"[('categ_id', '=', 5)]\".",
)
@click.option(
    "--batch-size",
    default=200,
    show_default=True,
    type=int,
    help="Number of variants to create per RPC call.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Only report how many templates lack variants; create nothing.",
)
def create_missing_variants_cmd(
    connection_file: str | dict[str, Any],
    domain: str | None,
    batch_size: int,
    dry_run: bool,
) -> None:
    """Create default variants for product.template records that have none.

    Odoo auto-creates a default variant on ORM create, but the ``load()`` import
    API does not, so templates can import with no variants (#188). This finds
    them and creates the missing default variant.
    """
    parsed_domain: list[Any] | None = _literal_option(domain, "--domain", list)
    success = run_create_missing_variants(
        config=connection_file,
        domain=parsed_domain,
        batch_size=batch_size,
        dry_run=dry_run,
    )
    if not success:
        raise SystemExit(1)


# --- Invoice v9 Workflow Sub-command ---
@workflow_group.command(name="invoice-v9")
@_connection_options()
@click.option(
    "--action",
    "actions",
    multiple=True,
    type=click.Choice(
        ["tax", "validate", "pay", "proforma", "rename", "all"],
        case_sensitive=False,
    ),
    default=["all"],
    help="Workflow action to run. Can be specified multiple times. Defaults to 'all'.",
)
@click.option(
    "--field",
    required=True,
    help="The source field containing the legacy invoice status.",
)
@click.option(
    "--status-map",
    "status_map_str",
    required=True,
    help="Dictionary string mapping Odoo states to legacy states. "
    "e.g., \"{'open': ['OP']}\"",
)
@click.option(
    "--paid-date-field",
    required=True,
    help="The source field containing the payment date.",
)
@click.option(
    "--payment-journal",
    required=True,
    type=int,
    help="The database ID of the payment journal.",
)
@click.option(
    "--max-connection", default=4, type=int, help="Number of parallel threads."
)
def invoice_v9_cmd(connection_file: str | dict[str, Any], **kwargs: Any) -> None:
    """Runs the legacy Odoo v9 invoice processing workflow."""
    kwargs["config"] = connection_file
    run_invoice_v9_workflow(**kwargs)


# --- Audit-file source connectors (XAF first; FEC, SAF-T, DATEV later) ---
@cli.group(name="auditfile")
def auditfile_group() -> None:
    """Import a company's finances from a tax-authority audit file."""
    pass


@auditfile_group.command(name="inspect")
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--format",
    "fmt",
    default=None,
    help="Force the audit-file format (e.g. 'xaf') instead of auto-detecting.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit the overview as JSON instead of the rendered summary.",
)
def auditfile_inspect_cmd(file: str, fmt: str | None, as_json: bool) -> None:
    """Report an audit file's format, period, entity counts and balance.

    No Odoo connection is needed and nothing is written: this is a read-only
    overview of the source file.
    """
    from .auditfile.inspect import run_inspect
    from .lib.core import FluvoError
    from .lib.internal.ui import _show_error_panel

    try:
        run_inspect(file, fmt=fmt, as_json=as_json)
    except FluvoError as exc:
        _show_error_panel("Audit file", str(exc))
        raise SystemExit(exc.exit_code) from exc


def _auditfile_account_matches(
    match_accounts: bool, connection_file: str | None, company: str | None
) -> "MatchResult | None":
    """Resolve existing-chart account matches over RPC, when requested.

    Args:
        match_accounts: Whether ``--match-accounts`` was passed.
        connection_file: The Odoo connection file (required when matching).
        company: The target company to scope the chart read to (a code is only
            unique within a company).

    Returns:
        MatchResult | None: The resolved matches and present-but-unmatchable
        codes, or None when matching was not requested.

    Raises:
        InputError: If ``--match-accounts`` is given without a connection file.
    """
    if not match_accounts:
        return None
    from .auditfile.match import resolve_account_matches
    from .lib.conf_lib import get_connection_from_config
    from .lib.core import InputError

    if not connection_file:
        raise InputError("--match-accounts requires --connection-file.")
    connection = get_connection_from_config(config_file=connection_file)
    return resolve_account_matches(connection, company=company)


def _auditfile_target_fields(
    connection_file: str | None, prefix: str = ""
) -> dict[str, Any]:
    """Probe the target for version-dependent partner field names, best effort.

    Odoo 20 dropped ``res.partner.company_registry`` and renamed
    ``res.partner.bank.acc_number`` to ``account_number``; staging the 16-19
    names there fails the load on an unknown field.

    Args:
        connection_file: The Odoo connection file, if one was given.
        prefix: The external-id prefix the partners are staged under; on Odoo
            20 their existing identifiers are read so a re-import keeps them.

    Returns:
        dict[str, Any]: Keyword arguments for ``stage``. Empty (the 16-19
        defaults apply) when no connection is given or the target cannot be
        reached, so staging stays usable offline.
    """
    if not connection_file:
        return {}
    from .auditfile.match import (
        PARTNER_IDENTIFIERS_FIELD,
        existing_partner_identifiers,
        partner_bank_number_field,
        partner_registry_field,
    )
    from .lib.conf_lib import get_connection_from_config

    try:
        connection = get_connection_from_config(config_file=connection_file)
        fields: dict[str, Any] = {
            "partner_registry_field": partner_registry_field(connection),
            "partner_bank_number_field": partner_bank_number_field(connection),
        }
        if fields["partner_registry_field"] == PARTNER_IDENTIFIERS_FIELD and prefix:
            fields["partner_identifiers"] = existing_partner_identifiers(
                connection, prefix
            )
        return fields
    except Exception as exc:
        log.debug(f"Could not probe the target's partner fields ({exc}).")
        return {}


@auditfile_group.command(name="stage")
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--out",
    "out_dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory to write the stage (CSVs, maps, preflight.json, flows.yml).",
)
@click.option(
    "--mode",
    type=click.Choice(["full_history", "cutover"], case_sensitive=False),
    default="full_history",
    help="full_history: every transaction as a draft move. "
    "cutover: opening balance only, AR/AP broken out per open item.",
)
@click.option(
    "--connection-file",
    default=None,
    type=click.Path(dir_okay=False),
    help="Odoo connection file to embed in the generated flows.yml.",
)
@click.option(
    "--account-map",
    "account_map",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="An edited account_map.csv whose account_type values override the "
    "mapper chain.",
)
@click.option(
    "--prefix", default="xaf", help="External-id prefix for the staged records."
)
@click.option(
    "--company",
    default=None,
    help="Company id or external id (e.g. 'base.main_company') to load into; "
    "required when the target Odoo has more than one company.",
)
@click.option(
    "--no-dedup",
    "no_dedup",
    is_flag=True,
    default=False,
    help="Do not merge customer/supplier records sharing a KvK/VAT number.",
)
@click.option(
    "--result-account",
    default=None,
    help="In cutover, a source account code to close the profit-and-loss "
    "accounts into (for a clean balance sheet); omit to carry each P&L balance.",
)
@click.option(
    "--clearing-account",
    default=None,
    help="In cutover, the account code for the open-item clearing account "
    "(a synthetic one is created when omitted).",
)
@click.option(
    "--default-payment-days",
    type=int,
    default=30,
    show_default=True,
    help="Days after the invoice date used to derive an open-item due date "
    "(XAF carries none).",
)
@click.option(
    "--open-sale-journal",
    default=None,
    help="In cutover, a source journal code to post sale open-item invoices to "
    "(a dedicated sale journal is created when omitted).",
)
@click.option(
    "--open-purchase-journal",
    default=None,
    help="In cutover, a source journal code for the open-item bills "
    "(a dedicated purchase journal is created when omitted).",
)
@click.option(
    "--allow-control-total-mismatch",
    is_flag=True,
    default=False,
    help="Stage even when the file's declared control totals do not match the "
    "parse (otherwise an error). Use only after confirming the file is complete.",
)
@click.option(
    "--match-accounts",
    "match_accounts",
    is_flag=True,
    default=False,
    help="Read the target chart over --connection-file and reference accounts "
    "whose code already exists instead of creating them (for a pre-charted "
    "company, e.g. l10n_nl). Matched accounts are never modified.",
)
@click.option(
    "--allow-warnings",
    is_flag=True,
    default=False,
    help="Stage even when preflight has warnings (errors always block).",
)
@click.option(
    "--accept-warning",
    "accept_warning",
    multiple=True,
    metavar="CODE",
    help="Accept one preflight warning code (e.g. 'derived_due_date') so it no "
    "longer blocks, while other warnings still do. Repeatable. Unlike "
    "--allow-warnings, this is targeted: only the named code(s) are let through.",
)
@click.option(
    "--format",
    "fmt",
    default=None,
    help="Force the audit-file format (e.g. 'xaf') instead of auto-detecting.",
)
@click.option(
    "--post",
    is_flag=True,
    default=False,
    help="Also emit a post step in the generated flows.yml, so loading the "
    "stage posts the journal entries too. Posting is one-way; the default "
    "stays draft (load only).",
)
@click.option(
    "--import-worker",
    "import_worker",
    type=int,
    default=None,
    help="Load the volume steps of the generated flows.yml with worker: N "
    "parallelism (default: single worker). Small reference tables (accounts, "
    "journals) stay single-worker, and a parallel account.move step also gets "
    "groupby: journal_id/id so its workers keep each journal on one worker "
    "instead of contending on the journal sequence.",
)
@click.option(
    "--import-batch-size",
    "import_batch_size",
    type=int,
    default=None,
    help="Write batch_size: N on every import step of the generated flows.yml "
    "(default: the import command's own batch size).",
)
def auditfile_stage_cmd(
    file: str,
    out_dir: str,
    mode: str,
    connection_file: str | None,
    account_map: str | None,
    prefix: str,
    company: str | None,
    no_dedup: bool,
    result_account: str | None,
    clearing_account: str | None,
    default_payment_days: int,
    open_sale_journal: str | None,
    open_purchase_journal: str | None,
    allow_control_total_mismatch: bool,
    match_accounts: bool,
    allow_warnings: bool,
    accept_warning: tuple[str, ...],
    fmt: str | None,
    post: bool,
    import_worker: int | None,
    import_batch_size: int | None,
) -> None:
    """Compile an audit file into a loadable stage directory.

    Reads FILE, writes Odoo-shaped CSVs plus a generated flows.yml to --out, and
    runs preflight. Load the result with ``fluvo --flow-file <out>/flows.yml``.
    Nothing is *written* to Odoo; ``--match-accounts`` only *reads* the target
    chart to reference accounts that already exist, and ``--post`` only changes
    what the *generated* flow will do (the load stays draft unless asked).

    When the load rejects rows, each step's fail file lands next to the staged
    CSVs, under a subdirectory named for the connection file's stem:
    ``<out>/<connection-stem>/<csv-stem>_<model>_fail.csv``. A fail file is always
    written and is header-only when nothing failed, so run the load with
    ``--summary-json <path>`` and read each step's ``fail_file`` and ``fail_rows``
    rather than relying on a fail file's mere presence.
    """
    from rich.console import Console

    from .auditfile import read_auditfile
    from .auditfile.stage import load_account_overrides, stage
    from .lib.core import FluvoError
    from .lib.internal.ui import _show_error_panel

    # Whether the operator set --default-payment-days on purpose (vs the default):
    # an explicit value downgrades the derived_due_date finding to informational.
    days_source = click.get_current_context().get_parameter_source(
        "default_payment_days"
    )
    days_explicit = days_source is not None and days_source.name != "DEFAULT"

    from .auditfile.preflight import validate_accepted_warning_codes

    # Catch a typo'd or non-acceptable --accept-warning code up front, as a usage
    # error — otherwise an unknown code is silently ignored and the user cannot
    # tell why staging still blocked.
    try:
        validate_accepted_warning_codes(accept_warning)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--accept-warning") from exc

    console = Console()
    try:
        ledger = read_auditfile(file, fmt=fmt)
        overrides = load_account_overrides(account_map) if account_map else None
        matches = _auditfile_account_matches(match_accounts, connection_file, company)
        result = stage(
            ledger,
            out_dir,
            mode=mode.lower(),
            prefix=prefix,
            connection_file=connection_file,
            account_overrides=overrides,
            account_matches=matches,
            allow_warnings=allow_warnings,
            accepted_warnings=frozenset(accept_warning),
            allow_control_total_mismatch=allow_control_total_mismatch,
            company=company,
            dedup=not no_dedup,
            result_account=result_account,
            clearing_account=clearing_account,
            default_payment_days=default_payment_days,
            default_payment_days_explicit=days_explicit,
            open_sale_journal=open_sale_journal,
            open_purchase_journal=open_purchase_journal,
            post=post,
            import_worker=import_worker,
            import_batch_size=import_batch_size,
            **_auditfile_target_fields(connection_file, prefix),
        )
    except FluvoError as exc:
        _show_error_panel("Audit file", str(exc))
        raise SystemExit(exc.exit_code) from exc
    if result.matched_accounts:
        console.print(
            f"[cyan]Matched[/cyan] {len(result.matched_accounts)} account(s) "
            "onto the existing chart (referenced, not created)."
        )

    for line in result.report.summary_lines():
        console.print(line)
    if result.blocked:
        blocking_warnings = sorted(
            {f.code for f in result.report.warnings if f.code not in accept_warning}
        )
        hint = "Fix the findings (or pass --allow-warnings"
        if blocking_warnings:
            hint += f", or accept one with --accept-warning {blocking_warnings[0]}"
        hint += ")"
        console.print(
            f"[yellow]Blocked:[/yellow] wrote data + preflight.json to "
            f"{result.out_dir}, but no flows.yml. {hint} and re-run."
        )
        raise SystemExit(1)
    console.print(
        f"[green]Staged[/green] {result.out_dir}\n"
        f"Load with: fluvo --flow-file {result.flows_path}"
    )


# --- VAT Validation Command Group ---
@cli.group(name="vat")
def vat_group() -> None:
    """Commands for managing VAT/VIES validation settings."""
    pass


@vat_group.command(name="get-settings")
@_connection_options()
@click.option(
    "--company-ids",
    default=None,
    help="Comma-separated list of company IDs to check. If not specified, checks all.",
)
@click.option(
    "--include-stdnum/--no-stdnum",
    default=True,
    help="Include stdnum validation settings. Default: True.",
)
def vat_get_settings_cmd(
    connection_file: str | dict[str, Any],
    company_ids: str | None,
    include_stdnum: bool,
) -> None:
    """Get current VAT validation settings for all companies."""
    from rich.console import Console
    from rich.table import Table

    company_id_list: list[int] | None = None
    if company_ids:
        company_id_list = [int(c.strip()) for c in company_ids.split(",") if c.strip()]

    settings = get_vat_validation_settings(
        config=connection_file,
        company_ids=company_id_list,
        include_stdnum=include_stdnum,
    )

    if not settings:
        Console().print("[red]Failed to retrieve VAT settings.[/red]")
        return

    console = Console()
    table = Table(title="VAT Validation Settings")
    table.add_column("Company ID", style="cyan")
    table.add_column("VIES Check", style="green")

    for company_id, vies_enabled in sorted(settings.vies_settings.items()):
        table.add_row(str(company_id), "✓ Enabled" if vies_enabled else "✗ Disabled")

    console.print(table)

    if include_stdnum and settings.stdnum_settings:
        console.print("\n[bold]stdnum Settings (ir.config_parameter):[/bold]")
        for key, value in settings.stdnum_settings.items():
            console.print(f"  {key}: {value}")


@vat_group.command(name="disable")
@_connection_options()
@click.option(
    "--company-ids",
    default=None,
    help="Comma-separated list of company IDs. If not specified, disables for all.",
)
@click.option(
    "--vies/--no-vies",
    default=True,
    help="Disable VIES online check. Default: True.",
)
@click.option(
    "--stdnum/--no-stdnum",
    default=True,
    help="Disable stdnum format validation. Default: True.",
)
@click.option(
    "--save-settings",
    is_flag=True,
    default=True,
    help="Save current settings for later restoration. Default: True.",
)
@click.option(
    "--output",
    default=None,
    type=click.Path(dir_okay=False),
    help="Save settings to a JSON file for later restoration.",
)
def vat_disable_cmd(
    connection_file: str | dict[str, Any],
    company_ids: str | None,
    vies: bool,
    stdnum: bool,
    save_settings: bool,
    output: str | None,
) -> None:
    """Disable VAT validation (VIES and/or stdnum) for companies."""
    import json

    from rich.console import Console

    console = Console()

    company_id_list: list[int] | None = None
    if company_ids:
        company_id_list = [int(c.strip()) for c in company_ids.split(",") if c.strip()]

    settings = disable_vat_validation(
        config=connection_file,
        company_ids=company_id_list,
        disable_vies=vies,
        disable_stdnum=stdnum,
        save_settings=save_settings,
    )

    if not settings:
        console.print("[red]Failed to disable VAT validation.[/red]")
        return

    console.print("[green]VAT validation disabled successfully.[/green]")

    if output:
        settings_dict = {
            "vies_settings": settings.vies_settings,
            "stdnum_settings": settings.stdnum_settings,
            "timestamp": settings.timestamp,
        }
        with open(output, "w") as f:
            json.dump(settings_dict, f, indent=2)
        console.print(f"Settings saved to: {output}")
    elif save_settings:
        console.print(
            "[dim]Settings stored in memory. Use 'vat restore' to restore them.[/dim]"
        )


@vat_group.command(name="restore")
@_connection_options()
@click.option(
    "--input",
    "input_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Restore settings from a JSON file saved by 'vat disable --output'.",
)
def vat_restore_cmd(
    connection_file: str | dict[str, Any],
    input_file: str | None,
) -> None:
    """Restore VAT validation settings to their original state."""
    import json

    from rich.console import Console

    from .lib.actions.vies_manager import VatValidationSettings

    console = Console()

    if input_file:
        with open(input_file) as f:
            data = json.load(f)
        # Convert string keys back to int for company IDs
        vies_settings = {int(k): v for k, v in data.get("vies_settings", {}).items()}
        settings = VatValidationSettings(
            vies_settings=vies_settings,
            stdnum_settings=data.get("stdnum_settings", {}),
            timestamp=data.get("timestamp", 0),
        )
    else:
        console.print(
            "[red]No settings file provided. "
            "Use --input to specify a settings file.[/red]"
        )
        console.print(
            "[dim]Tip: Use 'vat disable --output settings.json' to save settings.[/dim]"
        )
        return

    success = restore_vat_validation_settings(
        config=connection_file,
        settings=settings,
    )

    if success:
        console.print("[green]VAT validation settings restored successfully.[/green]")
    else:
        console.print("[red]Failed to restore VAT validation settings.[/red]")


@vat_group.command(name="validate")
@_connection_options()
@click.option(
    "--batch-size",
    default=50,
    type=int,
    help="Number of records to validate per batch. Default: 50.",
)
@click.option(
    "--delay",
    default=1.0,
    type=float,
    help="Delay between batches in seconds. Default: 1.0.",
)
@click.option(
    "--notify-users",
    default=None,
    help="Comma-separated list of user IDs to notify on failures.",
)
@click.option(
    "--domain",
    default=None,
    help="Odoo domain filter as a list string. "
    "Example: \"[('is_company', '=', True)]\"",
)
@click.option(
    "--max-records",
    default=None,
    type=int,
    help="Maximum number of records to validate.",
)
def vat_validate_cmd(
    connection_file: str | dict[str, Any],
    batch_size: int,
    delay: float,
    notify_users: str | None,
    domain: str | None,
    max_records: int | None,
) -> None:
    """Validate VAT numbers against VIES in batches with optional notifications."""
    from rich.console import Console
    from rich.table import Table

    console = Console()

    notify_user_ids: list[int] | None = None
    if notify_users:
        notify_user_ids = [int(u.strip()) for u in notify_users.split(",") if u.strip()]

    parsed_domain: list[Any] | None = _literal_option(domain, "--domain", list)

    console.print(f"Starting VIES validation (batch size: {batch_size})...")

    result = run_vies_validation(
        config=connection_file,
        batch_size=batch_size,
        delay_between_batches=delay,
        notify_user_ids=notify_user_ids,
        domain=parsed_domain,
        max_records=max_records,
    )

    # Display results
    table = Table(title="VIES Validation Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="green")

    table.add_row("Total Checked", str(result.total_checked))
    table.add_row("Valid", str(result.valid_count))
    table.add_row("Invalid", str(result.invalid_count))
    table.add_row("Errors", str(result.error_count))

    console.print(table)

    if result.invalid_partners:
        console.print("\n[bold red]Invalid VAT Numbers:[/bold red]")
        for partner in result.invalid_partners[:20]:
            console.print(
                f"  Partner {partner['id']}: {partner['vat']} - {partner['name']}"
            )
        if len(result.invalid_partners) > 20:
            console.print(f"  ... and {len(result.invalid_partners) - 20} more")

    if result.error_partners:
        console.print("\n[bold yellow]Errors:[/bold yellow]")
        for partner in result.error_partners[:10]:
            console.print(
                f"  Partner {partner['id']}: {partner['vat']} - {partner['error']}"
            )
        if len(result.error_partners) > 10:
            console.print(f"  ... and {len(result.error_partners) - 10} more")


# --- Import Command ---
@cli.command(name="import")
@click.option(
    "--connection-file",
    required=False,
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to the Odoo connection file. Mutually exclusive with --connection.",
)
@_registry_options
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Options: xmlrpc (default for Odoo 8-9), "
    "jsonrpc (recommended for Odoo 10-18, ~30%% faster), "
    "json2 (Odoo 19+, requires API key). "
    "If not specified, uses protocol from config file or defaults to xmlrpc.",
)
@click.option(
    "--file",
    "filename",
    required=True,
    type=click.Path(dir_okay=False),
    help="File to import — a .csv, or a .parquet source (read + type-coerced).",
)
@click.option(
    "--model",
    default=None,
    help="Odoo model to import into. If not provided, it's inferred from the filename.",
)
# --- ADDED: New options for the deferred import strategy ---
@click.option(
    "--deferred-fields",
    default=None,
    help="Comma-separated list of fields to defer to a second pass "
    "(enables two-pass import).",
)
@click.option(
    "--auto-defer",
    is_flag=True,
    default=False,
    help="Automatically defer all non-required many2one fields. "
    "Enables progressive import where records are created first, "
    "then relational fields are populated in Pass 2.",
)
@click.option(
    "--unique-id-field",
    default=None,
    help="The column that uniquely identifies records (e.g., 'xml_id'). "
    "Required for deferred imports.",
)
# --- END ADDED ---
@click.option(
    "--no-preflight-checks",
    is_flag=True,
    default=False,
    help="Skip all pre-flight checks before starting the import.",
)
@click.option(
    "--check-refs",
    type=click.Choice(["fail", "warn", "skip"], case_sensitive=False),
    default="warn",
    help="Action for pre-import reference check: "
    "fail (abort if missing), warn (continue with warning), skip (no check). "
    "Default: warn.",
)
@click.option(
    "--worker", default=1, type=int, help="Number of simultaneous connections."
)
@click.option(
    "--size",
    "batch_size",
    default=500,
    type=int,
    help="Records per load() call. With --o2m this counts parent records (e.g. "
    "journal entries), keeping each parent's lines with it; without --o2m it "
    "counts rows. Left unset with --o2m, one parent is loaded per call; pass a "
    "value to bundle several parents per call.",
)
@click.option(
    "--delay",
    "batch_delay",
    default=0.0,
    type=float,
    help="Delay in seconds between batches to reduce server load. "
    "Use 0.5-2.0 for busy servers. Default: 0 (no delay).",
)
@click.option(
    "--max-batch-bytes",
    default=5 * 1024 * 1024,
    type=int,
    help="Maximum estimated payload size per batch in bytes. "
    "When a batch exceeds this size, it is split regardless of record count. "
    "Useful for imports with large binary fields like images. "
    "Default: 5242880 (5MB). Set to 0 to disable size-based batching.",
)
@click.option("--skip", default=0, type=int, help="Number of initial lines to skip.")
@click.option(
    "--fail",
    is_flag=True,
    default=False,
    help="Run in fail mode, retrying records from the _fail.csv file.",
)
@click.option(
    "--fail-on-partial",
    is_flag=True,
    default=False,
    help="Exit non-zero when Odoo rejects rows to the fail file (a partial "
    "import). Off by default: a partial import still exits 0 and the fail file "
    "is the signal. Same 'partial' meaning as a flow run.",
)
@click.option(
    "--headless",
    is_flag=True,
    default=False,
    help="Run in headless mode, auto-confirming any prompts "
    "(e.g., installing languages).",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option(
    "--groupby",
    default=None,
    help="Comma-separated list of columns to group data by to prevent deadlocks."
    "Records with empty values for the first column are processed first, then grouped "
    "by that column. This process repeats for subsequent columns.",
)
@click.option(
    "--auto-groupby",
    is_flag=True,
    default=False,
    help="Automatically pick a many2one column to group by (deadlock avoidance) "
    "when --groupby is not given. Chooses the relation with the most shared "
    "targets. Off by default.",
)
@click.option(
    "--ignore", default=None, help="Comma-separated list of columns to ignore."
)
@click.option(
    "--context",
    default="{'tracking_disable': True}",
    help="Odoo context as a JSON string e.g., '{\"key\": true}'.",
)
@click.option(
    "--company-id",
    default=None,
    type=str,
    help="Company to run the import as: a database ID (e.g., '1') or an XML ID "
    "(e.g., 'base.main_company'). Sets the allowed_company_ids context, so "
    "company-dependent values (e.g. standard_price) are stored for this company "
    "and models that default their company take it. It does NOT write the "
    "company_id field: a model without such a default (e.g. product.template) "
    "still gets an empty company_id, i.e. a record shared by all companies. To "
    "assign a record to a company, add a company_id column to the file.",
)
@click.option(
    "--all-companies",
    is_flag=True,
    default=False,
    help="Automatically set allowed_company_ids to all companies the user has "
    "access to. This mimics the behavior of the Odoo web interface and enables "
    "importing records that reference data across multiple companies.",
)
@click.option(
    "--allow-default-company",
    is_flag=True,
    default=False,
    help="For company-specific models on a multi-company database, proceed under "
    "the connecting user's default company instead of aborting. By default such "
    "an import aborts unless --company-id or --all-companies is given, to prevent "
    "the most common silent migration error (wrong-company assignment). No effect "
    "on single-company databases.",
)
@click.option(
    "--o2m",
    is_flag=True,
    default=False,
    help="Special handling for one-to-many imports.",
)
# --- Import behavior options ---
@click.option(
    "--on-missing-ref",
    default=None,
    help="Action for missing references: field:action pairs. "
    "Actions: create (auto-create), skip (skip row), empty (set to False). "
    "Example: 'country_id:create,user_id:skip,category_id:empty'",
)
@click.option(
    "--auto-create-refs",
    is_flag=True,
    default=False,
    help="Automatically create missing related records for all many2one fields. "
    "Uses Odoo's name_create to create records with just the name.",
)
@click.option(
    "--set-empty-on-missing",
    is_flag=True,
    default=False,
    help="Set relational fields to empty (False) when reference not found, "
    "instead of failing the row. Useful for capturing incomplete data.",
)
@click.option(
    "--fallback-values",
    default=None,
    help="Default values for invalid selection/boolean fields: field:value pairs. "
    "Example: 'state:draft,active:true'",
)
@click.option(
    "--tracking-disable/--tracking-enable",
    default=True,
    help="Disable/enable mail tracking during import. Disabled by default.",
)
@click.option(
    "--auto-clean",
    is_flag=True,
    default=False,
    help="Apply safe, type-aware coercions before load (strip whitespace, "
    "normalize null tokens, canonicalize booleans). Off by default.",
)
@click.option(
    "--resolve-relation",
    "resolve_relation_specs",
    multiple=True,
    help="Pre-resolve a relation column in Polars before load, so Odoo performs "
    "no name_search for it. Format "
    "'source_column:model:key_field:relation_field[:xmlid|dbid]'. Repeatable. "
    "Example: --resolve-relation country:res.country:code:country_id",
)
@click.option(
    "--fix-missing-variants",
    is_flag=True,
    default=False,
    help="For product.template imports: create default variants for any imported "
    "templates that end up with none (Odoo's load() does not auto-create them). "
    "Without this flag, fluvo only warns about them.",
)
@click.option(
    "--allow-xmlid-collisions",
    is_flag=True,
    default=False,
    help="Proceed even when distinct source ids sanitize to the same Odoo external "
    "id (e.g. 'a b' and 'a,b' both become 'a_b'). By default fluvo aborts, because "
    "Odoo's load() would silently merge such rows into one record.",
)
@click.option(
    "--m2m-mode",
    type=click.Choice(["replace", "add"]),
    default="replace",
    show_default=True,
    help="How many2many fields are written in Pass 2. 'replace' makes each record's "
    "set exactly the values in the file (single source of truth); 'add' only links "
    "the file's values, leaving any pre-existing links intact.",
)
@click.option(
    "--no-cache",
    is_flag=True,
    default=False,
    help="Disable the on-disk id-map cache for this run (read and write). Use it "
    "after restoring/rebuilding the target database, when cached natural-key -> id "
    "mappings from a previous run may no longer be valid.",
)
@click.option(
    "--defer-parent-store",
    is_flag=True,
    default=False,
    help="Defer parent_left/parent_right computation for hierarchical models. "
    "Improves performance for large imports of nested structures.",
)
@click.option("--encoding", default="utf-8", help="Encoding of the data file.")
@click.option(
    "--stream",
    is_flag=True,
    default=False,
    help="Stream CSV data without loading entire file into memory. "
    "Ideal for very large files. Not compatible with --o2m, --groupby, "
    "--defer, or --fail options.",
)
@click.option(
    "--resume/--no-resume",
    default=True,
    help="Resume from checkpoint if available. Enabled by default. "
    "When enabled, imports can be resumed after crashes or interruptions.",
)
@click.option(
    "--no-checkpoint",
    is_flag=True,
    default=False,
    help="Disable checkpoint saving during import. Use for small imports "
    "where checkpointing overhead is not needed.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Validate data without importing. Checks required fields, "
    "selection values, and reference existence.",
)
@click.option(
    "--skip-unchanged",
    is_flag=True,
    default=False,
    help="Skip records that already exist with identical values. "
    "Makes imports idempotent by comparing field values before importing.",
)
@click.option(
    "--skip-existing",
    is_flag=True,
    default=False,
    help="Skip records whose external ID already exists in Odoo. "
    "Makes imports safely re-runnable without update errors. "
    "Ideal for stock.quant and other models with update restrictions.",
)
@click.option(
    "--adaptive-throttle/--no-adaptive-throttle",
    default=True,
    help="Health-aware throttling that automatically adjusts batch sizes "
    "and delays based on server response times. Enabled by default to prevent "
    "server overload. Use --no-adaptive-throttle to disable for maximum speed.",
)
@click.option(
    "--sudo",
    is_flag=True,
    default=False,
    help="Temporarily disable record rules for the model during import. "
    "Requires admin rights. Use with --all-companies to import all records "
    "across companies regardless of restrictive record rules.",
)
@click.option(
    "--post-action",
    default=None,
    help="Method to call on imported records after successful import. "
    "Example: 'action_apply_inventory' for stock.quant to apply stock adjustments. "
    "The method is called with all successfully imported record IDs.",
)
@click.option(
    "--move-date",
    default=None,
    help="Set the date on stock moves created by inventory adjustment. "
    "Use with --post-action action_apply_inventory for opening inventory imports. "
    "Format: YYYY-MM-DD or YYYY-MM-DD HH:MM:SS. "
    "Example: --move-date 2026-01-01",
)
def import_cmd(connection_file: str | None = None, **kwargs: Any) -> None:  # noqa: C901
    """Runs the data import process."""
    # Resolve the connection: a registry key (--connection) or a file
    # (--connection-file), with --protocol composed in (#363).
    connection = kwargs.pop("connection", None)
    registry = kwargs.pop("registry", None)
    protocol = kwargs.pop("protocol", None)
    config = _effective_config(connection, connection_file, registry, protocol)

    # Handle dry-run mode early
    dry_run = kwargs.pop("dry_run", False)
    if dry_run:
        _run_dry_run_validation(config, **kwargs)
        return

    # --no-cache disables the on-disk id-map cache process-wide for this run.
    cache.set_cache_enabled(not kwargs.pop("no_cache", False))

    if protocol:
        log.info(f"Using {protocol} protocol for RPC communication")
    kwargs["config"] = config

    kwargs["context"] = _literal_option(kwargs.get("context"), "--context", dict) or {}

    context = kwargs.get("context", {})

    # Handle multicompany context
    company_id = kwargs.pop("company_id", None)
    all_companies = kwargs.pop("all_companies", False)

    if all_companies:
        # Fetch all companies the user has access to. A company flag that cannot
        # be honoured must ABORT, not warn and continue: if it quietly carried on,
        # ``allowed_company_ids`` would be unset, the company preflight would see
        # no explicit company and report that none was given, and a following
        # --allow-default-company would land every record under the API user's
        # default company — the exact silent wrong-company load the preflight
        # exists to prevent. (conn.user_id is absent on the Odoo 19 json2 bearer
        # connection; odoo_lib.user_company_ids resolves the uid protocol-agnostically.)
        from .lib.conf_lib import get_connection_from_config, get_connection_from_dict
        from .lib.odoo_lib import user_company_ids

        try:
            if isinstance(kwargs["config"], dict):
                conn = get_connection_from_dict(kwargs["config"])
            else:
                conn = get_connection_from_config(kwargs["config"])
            company_ids = user_company_ids(conn)
        except Exception as e:
            raise click.UsageError(
                f"--all-companies was given but the connecting user's companies "
                f"could not be resolved: {e}. Aborting rather than importing into "
                f"an unintended company. Pass --company-id <id> to choose one "
                f"explicitly."
            ) from e

        if not company_ids:
            raise click.UsageError(
                "--all-companies was given but the connecting user has access to "
                "no companies. Aborting rather than importing into an unintended "
                "company."
            )
        context["allowed_company_ids"] = company_ids
        log.info(
            f"All-companies mode: enabled access to {len(company_ids)} "
            f"companies: {company_ids}"
        )

    elif company_id is not None:
        # Resolve company_id (can be database ID or XML ID)
        resolved_company_id: int | None = None

        if company_id.isdigit():
            # It's a database ID
            resolved_company_id = int(company_id)
        else:
            # It's an XML ID - resolve it
            from .lib.conf_lib import (
                get_connection_from_config,
                get_connection_from_dict,
            )

            try:
                if isinstance(kwargs["config"], dict):
                    conn = get_connection_from_dict(kwargs["config"])
                else:
                    conn = get_connection_from_config(kwargs["config"])

                ir_model_data = conn.get_model("ir.model.data")

                # Parse the XML ID (module.name format)
                if "." in company_id:
                    module, name = company_id.split(".", 1)
                else:
                    module, name = "base", company_id

                found = ir_model_data.search(
                    [
                        ("module", "=", module),
                        ("name", "=", name),
                        ("model", "=", "res.company"),
                    ]
                )

                if found:
                    data = ir_model_data.read(found[0], ["res_id"])
                    resolved_company_id = data["res_id"]
                    log.info(
                        f"Resolved company XML ID '{company_id}' "
                        f"to database ID {resolved_company_id}"
                    )
                else:
                    raise click.UsageError(
                        f"Company XML ID '{company_id}' not found. Make sure the "
                        "external ID exists for a res.company record. Aborting "
                        "rather than importing into an unintended company."
                    )
            except click.UsageError:
                raise
            except Exception as e:
                raise click.UsageError(
                    f"Failed to resolve company XML ID '{company_id}': {e}. "
                    "Aborting rather than importing into an unintended company."
                ) from e

        if resolved_company_id is not None:
            # Set allowed_company_ids to enable cross-company access
            # Note: force_company is deprecated in Odoo 18+ and causes warnings
            context["allowed_company_ids"] = [resolved_company_id]
            log.info(f"Multicompany mode enabled for company ID: {resolved_company_id}")

    # Handle tracking_disable option
    tracking_disable = kwargs.pop("tracking_disable", True)
    context["tracking_disable"] = tracking_disable
    if tracking_disable:
        # Additional context keys to fully suppress mail/chatter messages
        # These prevent tracking on related records (e.g., res.partner when
        # importing res.partner.bank)
        context["mail_create_nolog"] = True  # Don't log record creation
        context["mail_notrack"] = True  # Don't track field changes
        context["mail_activity_automation_skip"] = True  # Skip activity automation
    else:
        log.info("Mail tracking enabled for this import")

    # Handle defer_parent_store option
    defer_parent_store = kwargs.pop("defer_parent_store", False)
    if defer_parent_store:
        context["defer_parent_store_computation"] = True
        log.info("Parent store computation will be deferred")

    # Handle --on-missing-ref option: parse field:action pairs
    on_missing_ref = kwargs.pop("on_missing_ref", None)
    name_create_enabled_fields: dict[str, bool] = {}
    import_set_empty_fields: list[str] = []

    if on_missing_ref:
        for pair in on_missing_ref.split(","):
            if ":" not in pair:
                log.warning(
                    f"Invalid --on-missing-ref format: '{pair}'. "
                    "Expected 'field:action'"
                )
                continue
            field, action = pair.split(":", 1)
            field = field.strip()
            action = action.strip().lower()
            if action == "create":
                name_create_enabled_fields[field] = True
                log.info(f"Field '{field}': will auto-create missing references")
            elif action == "empty":
                import_set_empty_fields.append(field)
                log.info(f"Field '{field}': will set to empty if reference not found")
            elif action == "skip":
                # Skip is the default behavior (row goes to fail file)
                log.info(f"Field '{field}': will skip row if reference not found")
            else:
                log.warning(
                    f"Unknown action '{action}' for field '{field}'. "
                    "Use 'create', 'skip', or 'empty'"
                )

    # Handle --auto-create-refs option
    auto_create_refs = kwargs.pop("auto_create_refs", False)
    if auto_create_refs:
        # This will be handled in the importer to enable name_create for all m2o fields
        kwargs["auto_create_refs"] = True
        log.info("Auto-create enabled for all many2one fields")

    # Handle --set-empty-on-missing option
    set_empty_on_missing = kwargs.pop("set_empty_on_missing", False)
    if set_empty_on_missing:
        kwargs["set_empty_on_missing"] = True
        log.info("Fields will be set to empty when references not found")

    # Handle --fallback-values option: parse field:value pairs
    fallback_values_str = kwargs.pop("fallback_values", None)
    fallback_values: dict[str, str] = {}
    if fallback_values_str:
        for pair in fallback_values_str.split(","):
            if ":" not in pair:
                log.warning(
                    f"Invalid --fallback-values format: '{pair}'. "
                    "Expected 'field:value'"
                )
                continue
            field, value = pair.split(":", 1)
            fallback_values[field.strip()] = value.strip()
            log.info(f"Fallback value for '{field.strip()}': '{value.strip()}'")

    # Add import options to context
    if name_create_enabled_fields:
        context["name_create_enabled_fields"] = name_create_enabled_fields
    if import_set_empty_fields:
        context["import_set_empty_fields"] = import_set_empty_fields
    if fallback_values:
        context["fallback_values"] = fallback_values

    kwargs["context"] = context
    resolve_relation_specs = kwargs.pop("resolve_relation_specs", ())
    if resolve_relation_specs:
        kwargs["resolve_relations"] = _parse_resolve_relation_specs(
            resolve_relation_specs
        )

    # Handle groupby option
    groupby = kwargs.get("groupby")
    if groupby is not None:
        kwargs["groupby"] = [col.strip() for col in groupby.split(",") if col.strip()]

    # Convert deferred_fields from comma-separated string to list
    deferred = kwargs.get("deferred_fields")
    if deferred is not None:
        kwargs["deferred_fields"] = [
            f.strip() for f in deferred.split(",") if f.strip()
        ]

    # Convert ignore from comma-separated string to list
    ignore = kwargs.get("ignore")
    if ignore is not None:
        kwargs["ignore"] = [col.strip() for col in ignore.split(",") if col.strip()]

    # Handle --post-action flag
    post_action = kwargs.pop("post_action", None)

    # Handle --move-date flag (for opening inventory)
    move_date = kwargs.pop("move_date", None)
    if move_date and not post_action:
        log.warning(
            "--move-date is only useful with --post-action action_apply_inventory. "
            "The option will be ignored."
        )
        move_date = None

    # Pop --fail-on-partial out of kwargs before the run_import(**kwargs) calls
    # below: it is a CLI-only strict-exit flag that run_import does not accept, so
    # leaving it in kwargs makes every `fluvo import` raise "unexpected keyword
    # argument 'fail_on_partial'". It is consumed once, after the import, below.
    fail_on_partial = kwargs.pop("fail_on_partial", False)

    # --size is a per-row default; an --o2m import loads whole parent records, so
    # that default would make one load() carry hundreds of parents. When --o2m is
    # set and --size was left at its default, fall back to one parent per load()
    # (O2M_DEFAULT_BATCH_SIZE), the historical 0.5.0 behaviour: bundling several
    # parents per call is opt-in via an explicit --size while the no-groupby bundle
    # regression is investigated. An explicit --size always wins (detected via
    # click's parameter source, so a value equal to the default typed on purpose is
    # still honoured and does bundle).
    if kwargs.get("o2m"):
        ctx = click.get_current_context(silent=True)
        source = ctx.get_parameter_source("batch_size") if ctx is not None else None
        if source == click.core.ParameterSource.DEFAULT:
            kwargs["batch_size"] = O2M_DEFAULT_BATCH_SIZE
            log.info(
                "--o2m without an explicit --size: loading one parent record per "
                "load(). Pass --size to bundle several parents per call."
            )
        elif kwargs.get("batch_size", 0) > 1:
            # An explicit --size greater than one bundles several parent records
            # per load() — new behaviour. In 0.5.0 --o2m loaded one move per call
            # whatever --size said, so an existing `--o2m --size N` script now
            # bundles where it used to not. Say so once, and point at --groupby,
            # which keeps each journal's moves on one worker so wide bundles do not
            # contend on database locks (the no-groupby bundle is the path that
            # regressed and stays slower on lock-contended models like
            # account.move).
            msg = (
                f"--o2m with --size {kwargs['batch_size']}: bundling several parent "
                "records per load(). This bundles where --o2m alone (or 0.5.0) "
                "loaded one record per call; measure the throughput."
            )
            if not kwargs.get("groupby"):
                msg += (
                    " For lock-contended models (e.g. account.move), add --groupby "
                    "journal_id/id so the bundle does not contend on locks."
                )
            log.info(msg)

    # Handle --sudo flag: temporarily disable record rules for the model
    sudo = kwargs.pop("sudo", False)
    import_result: dict[str, int] | None = None
    if sudo:
        from .lib.conf_lib import get_connection_from_config, get_connection_from_dict

        model = kwargs.get("model")
        disabled_rule_ids: list[int] = []
        ir_rule = None

        try:
            # Get connection
            if isinstance(kwargs["config"], dict):
                conn = get_connection_from_dict(kwargs["config"])
            else:
                conn = get_connection_from_config(kwargs["config"])

            # Find and disable record rules for this model
            ir_model = conn.get_model("ir.model")
            ir_rule = conn.get_model("ir.rule")

            model_ids = ir_model.search([("model", "=", model)])
            if model_ids:
                # Find active record rules for this model
                rule_ids = ir_rule.search(
                    [
                        ("model_id", "=", model_ids[0]),
                        ("active", "=", True),
                    ]
                )
                if rule_ids:
                    # Disable the rules
                    ir_rule.write(rule_ids, {"active": False})
                    disabled_rule_ids = rule_ids
                    log.info(
                        f"Sudo mode: temporarily disabled {len(rule_ids)} "
                        f"record rule(s) for model '{model}'"
                    )

            # Run import with rules disabled
            import_result = run_import(**kwargs)

            # Execute post-action if specified and any records were imported
            if post_action and import_result is not None:
                # Extract product IDs BEFORE post-action while connection is reliable
                # This is needed for --move-date to find the correct moves
                product_ids_for_move_update: list[int] = []
                if move_date and import_result:
                    quant_ids = list(import_result.values())
                    log.info(
                        f"Extracting product IDs from {len(quant_ids)} imported quants "
                        f"for --move-date update..."
                    )
                    product_ids_for_move_update = _get_product_ids_from_quants(
                        kwargs["config"], quant_ids
                    )
                    num_products = len(product_ids_for_move_update)
                    log.info(f"Extracted {num_products} unique product IDs")

                # Execute the post-action (with longer timeout)
                post_action_ok = _execute_post_action(
                    kwargs["config"], model, post_action, import_result, context
                )

                # Update move dates if requested (for opening inventory)
                # Proceed even if post-action timed out (server may have completed)
                if move_date:
                    if not product_ids_for_move_update:
                        log.warning(
                            "--move-date: No product IDs extracted from quants. "
                            "Move date update will be skipped."
                        )
                    elif not post_action_ok:
                        log.warning(
                            "--move-date: Post-action failed. "
                            "Move date update will be skipped."
                        )
                    else:
                        log.info(
                            f"--move-date: Updating move dates to {move_date} "
                            f"for {len(product_ids_for_move_update)} products..."
                        )
                        _update_inventory_move_dates(
                            kwargs["config"],
                            move_date,
                            context,
                            product_ids_for_move_update,
                        )

        finally:
            # Re-enable the rules
            if disabled_rule_ids and ir_rule:
                try:
                    ir_rule.write(disabled_rule_ids, {"active": True})
                    log.info(
                        f"Sudo mode: re-enabled {len(disabled_rule_ids)} "
                        f"record rule(s) for model '{model}'"
                    )
                except Exception as e:
                    log.error(f"Failed to re-enable record rules: {e}")
                    log.error(
                        f"IMPORTANT: Record rules {disabled_rule_ids} for model "
                        f"'{model}' may still be disabled! Please re-enable them "
                        "manually in Odoo."
                    )
    else:
        import_result = run_import(**kwargs)

        # Execute post-action if specified and any records were imported
        if post_action and import_result is not None:
            # Extract product IDs BEFORE post-action while connection is reliable
            # This is needed for --move-date to find the correct moves
            product_ids_for_move_update = []
            if move_date and import_result:
                quant_ids = list(import_result.values())
                log.info(
                    f"Extracting product IDs from {len(quant_ids)} imported quants "
                    f"for --move-date update..."
                )
                product_ids_for_move_update = _get_product_ids_from_quants(
                    kwargs["config"], quant_ids
                )
                log.info(
                    f"Extracted {len(product_ids_for_move_update)} unique product IDs"
                )

            # Execute the post-action (with longer timeout)
            post_action_ok = _execute_post_action(
                kwargs["config"],
                kwargs.get("model"),
                post_action,
                import_result,
                context,
            )

            # Update move dates if requested (for opening inventory)
            # Proceed even if post-action timed out (server may have completed)
            if move_date:
                if not product_ids_for_move_update:
                    log.warning(
                        "--move-date: No product IDs extracted from quants. "
                        "Move date update will be skipped."
                    )
                elif not post_action_ok:
                    log.warning(
                        "--move-date: Post-action failed. "
                        "Move date update will be skipped."
                    )
                else:
                    log.info(
                        f"--move-date: Updating move dates to {move_date} "
                        f"for {len(product_ids_for_move_update)} products..."
                    )
                    _update_inventory_move_dates(
                        kwargs["config"],
                        move_date,
                        context,
                        product_ids_for_move_update,
                    )

    # #247: a None return means the run aborted fatally (bad credentials,
    # unreachable model, invalid input) and imported nothing — the error panel is
    # already rendered above. Propagate a non-zero exit so automation (set -e / $?)
    # sees the failure instead of a false success. A successful import — including a
    # partial one (fail file written) or a --fail run with nothing to retry — returns
    # a dict (possibly empty) and keeps exit 0.
    if import_result is None:
        raise SystemExit(1)

    # Opt-in strict exit: by default a partial import (Odoo rejected some rows to
    # the fail file) keeps exit 0 and the fail file is the signal (#247). With
    # --fail-on-partial, surface a partial with the flow runner's EXIT_PARTIAL (3) —
    # distinct from a fatal abort's 1 — using the same fail-row count as a flow run
    # so "partial" means one thing. A clean run truncates its own fail file to a
    # header first (_setup_fail_file opens it "w"), so a stale file from an earlier
    # failed run never counts here.
    if fail_on_partial:
        # Resolve the model the same way run_import does (explicit or inferred from
        # the filename) so the fail-file path matches the one the import wrote. We
        # only reach here when the import returned a dict, so the model resolved.
        resolved_model = kwargs.get("model") or _infer_model_from_filename(
            kwargs["filename"]
        )
        fail_path = expected_fail_file(
            kwargs["config"],
            resolved_model or "",
            kwargs["filename"],
            fail=bool(kwargs.get("fail")),
            separator=kwargs.get("separator", ";"),
            encoding=kwargs.get("encoding", "utf-8"),
        )
        fail_rows = _count_fail_file_rows(fail_path)
        if fail_rows > 0:
            log.warning(
                f"--fail-on-partial: {fail_rows} row(s) were rejected to "
                f"{fail_path}; exiting {EXIT_PARTIAL} (partial)."
            )
            raise SystemExit(EXIT_PARTIAL)


@cli.command(name="adopt")
@_connection_options(pass_registry=True)
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Defaults to the config file's, or xmlrpc.",
)
@click.option("--model", required=True, help="The Odoo model to adopt records in.")
@click.option(
    "--file",
    "filename",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="The delimited file whose external ids should be adopted.",
)
@click.option(
    "--adopt-by",
    "adopt_by",
    default=None,
    help="The natural-key column(s), comma-separated for a composite key "
    "(e.g. 'vat' or 'default_code,company_id'). Scalar columns only. Required "
    "unless --by-id is given.",
)
@click.option(
    "--by-id",
    "by_id",
    is_flag=True,
    default=False,
    help="Adopt the exact records named in the file's '.id' column instead of "
    "matching on a natural key. The file needs an 'id' column (the external id "
    "to add) and a '.id' column (the target database id). Use this when a "
    "scalar key cannot express the match (a relational key, or a map computed "
    "elsewhere). Mutually exclusive with --adopt-by; the key-matching options "
    "(--adopt-empty-key, --company-id, --all-companies, --include-archived) do "
    "not apply with --by-id and are refused if combined with it.",
)
@click.option(
    "--adopt-empty-key",
    type=click.Choice(["create", "fail"], case_sensitive=False),
    default="create",
    help="A row with an empty key value is left to create (default) or sent to "
    "the fail file ('fail'). Does not apply with --by-id.",
)
@click.option(
    "--company-id",
    default=None,
    help="Scope matching to this company (database id or XML id). Required on a "
    "multi-company database for a company-specific model. Does not apply with "
    "--by-id.",
)
@click.option(
    "--all-companies",
    is_flag=True,
    default=False,
    help="Scope matching to every company the connecting user can access. Does "
    "not apply with --by-id.",
)
@click.option(
    "--include-archived",
    is_flag=True,
    default=False,
    help="Match archived records too. By default only active records are "
    "matched (archived records are usually old test data on a "
    "re-implementation); any archived record sharing a key with a row is "
    "reported so a silent duplicate or unique-constraint error is avoided. Does "
    "not apply with --by-id.",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option("--encoding", default="utf-8", help="File encoding (default utf-8).")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Report the plan (adopt/create/ambiguous/…) and write nothing.",
)
def adopt_cmd(**kwargs: Any) -> None:
    """Give existing records the file's external ids, matched by a natural key.

    When the target already holds records under a different identity — an older
    id convention, hand-typed records with no external id, or a module's own ids —
    a plain import finds no match and creates duplicates. ``adopt`` matches each
    row to an existing record by a declared key (``--adopt-by``) and records the
    match by adding the file's external id to that record. A following ``import``
    then updates it instead of duplicating it.

    Fluvo never guesses: a key that matches more than one record, two rows that
    claim the same record, or an id that already points elsewhere all go to a
    fail file, and nothing is written for them.

    When a scalar key cannot express the match — a relational key, or a map
    computed elsewhere — ``--by-id`` takes the correspondence from the file
    instead: an ``id`` column (the external id to add) beside a ``.id`` column
    (the target database id). The conflict checks, the installed-module refusal,
    the log and the fail file are the same.
    """
    import csv as _csv

    from .lib import adopt as adopt_lib
    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict
    from .lib.core import InputError
    from .lib.internal.ui import _show_error_panel

    by_id = kwargs["by_id"]
    _check_adopt_mode(kwargs, by_id)

    config = _compose_protocol(kwargs["connection_file"], kwargs["protocol"])
    context = (
        {}
        if by_id
        else _resolve_adopt_companies(
            config, kwargs.get("company_id"), kwargs["all_companies"]
        )
    )

    filename = kwargs["filename"]
    separator = kwargs["separator"]
    with open(filename, encoding=kwargs["encoding"], newline="") as fh:
        reader = _csv.DictReader(fh, delimiter=separator)
        header = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]

    stem = os.path.splitext(filename)[0]
    fail_file = f"{stem}_adopt_fail.csv"
    log_file = f"{stem}_adopt_log.csv"

    conn = (
        get_connection_from_dict(config)
        if isinstance(config, dict)
        else get_connection_from_config(config)
    )

    try:
        if by_id:
            result = adopt_lib.run_adopt_by_id(
                conn,
                kwargs["model"],
                rows,
                header,
                dry_run=kwargs["dry_run"],
                fail_file=fail_file,
                log_file=log_file,
            )
        else:
            key_cols = [c.strip() for c in kwargs["adopt_by"].split(",") if c.strip()]
            result = adopt_lib.run_adopt(
                conn,
                kwargs["model"],
                rows,
                header,
                key_cols,
                context=context,
                empty_key_policy=kwargs["adopt_empty_key"].lower(),
                include_archived=kwargs["include_archived"],
                dry_run=kwargs["dry_run"],
                fail_file=fail_file,
                log_file=log_file,
            )
    except InputError as e:
        _show_error_panel("Adoption refused", str(e))
        raise SystemExit(1) from e

    if result is None:
        raise SystemExit(1)


def _check_adopt_mode(kwargs: dict[str, Any], by_id: bool) -> None:
    """Validate the --by-id / --adopt-by argument combination.

    Args:
        kwargs: The command options.
        by_id: Whether --by-id was given.

    Raises:
        click.UsageError: Neither mode was chosen, both were, or an option that
            only applies to natural-key matching was given with --by-id.
    """
    if not by_id:
        if not kwargs.get("adopt_by"):
            raise click.UsageError(
                "adopt needs --adopt-by (a natural key) or --by-id (a file with "
                "'id' and '.id' columns)."
            )
        return
    conflicting = []
    if kwargs.get("adopt_by"):
        conflicting.append("--adopt-by")
    if kwargs["include_archived"]:
        conflicting.append("--include-archived")
    if kwargs["all_companies"]:
        conflicting.append("--all-companies")
    if kwargs.get("company_id"):
        conflicting.append("--company-id")
    if kwargs["adopt_empty_key"].lower() != "create":
        conflicting.append("--adopt-empty-key")
    if conflicting:
        raise click.UsageError(
            f"--by-id adopts the exact record named in the '.id' column, so "
            f"{', '.join(conflicting)} do not apply."
        )


def _resolve_adopt_companies(
    config: str | dict[str, Any], company_id: str | None, all_companies: bool
) -> dict[str, Any]:
    """Build the context that scopes adoption to the chosen company or companies.

    Args:
        config: The resolved connection config.
        company_id: The ``--company-id`` value (database id or XML id), if any.
        all_companies: Whether ``--all-companies`` was given.

    Returns:
        dict[str, Any]: A context with ``allowed_company_ids`` set when a company
        choice was made, otherwise empty.

    Raises:
        click.UsageError: A company choice could not be resolved.
    """
    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict

    if not all_companies and company_id is None:
        return {}

    conn = (
        get_connection_from_dict(config)
        if isinstance(config, dict)
        else get_connection_from_config(config)
    )
    if all_companies:
        from .lib.odoo_lib import user_company_ids

        try:
            ids = user_company_ids(conn)
        except Exception as e:
            raise click.UsageError(
                f"--all-companies was given but the user's companies could not be "
                f"resolved: {e}."
            ) from e
        if not ids:
            raise click.UsageError("--all-companies: the user can access no company.")
        return {"allowed_company_ids": ids}

    if company_id is None:  # defensive: guarded above
        return {}
    if company_id.isdigit():
        return {"allowed_company_ids": [int(company_id)]}
    module, name = (
        company_id.split(".", 1) if "." in company_id else ("base", company_id)
    )
    imd = conn.get_model("ir.model.data")
    found = imd.search(
        [("module", "=", module), ("name", "=", name), ("model", "=", "res.company")]
    )
    if not found:
        raise click.UsageError(f"Could not resolve company XML id '{company_id}'.")
    data = imd.read(found[0], ["res_id"])
    return {"allowed_company_ids": [int(data["res_id"])]}


@cli.command(name="mapgen")
@_connection_options()
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Defaults to the config file's, or xmlrpc.",
)
@click.option("--model", required=True, help="The target Odoo model to map onto.")
@click.option(
    "--file",
    "filename",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="The source file whose column headers seed the mapping.",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option("--encoding", default="utf-8", help="Encoding of the source file.")
@click.option(
    "-o",
    "--output",
    default=None,
    type=click.Path(dir_okay=False),
    help="Write the mapping to this file. Without it, the mapping goes to stdout "
    "and the summary to stderr, so the mapping can be redirected cleanly.",
)
@click.option(
    "--id-prefix",
    default="__import__",
    help="External-id prefix for the row's own id and for relation suggestions.",
)
@click.option(
    "--id-from",
    default=None,
    help="Source column for the row's external id. Inferred from an id-like "
    "column name when omitted.",
)
def mapgen_cmd(connection_file: Any = None, **kwargs: Any) -> None:
    """Draft a `mapping:` skeleton from a source file and a target model.

    Reads the source file's column headers and the model's field schema, and
    proposes a rule per column from the names alone: a ``copy`` for a scalar
    field, an ``xmlid`` suggestion for a relation, and ``ignore`` for a column
    with no match. The result is a draft to review — it also lists required
    fields that no column fills — not a finished mapping. The output parses with
    the flow `mapping:` block, so `fluvo mapcheck` and a flow step can read it.
    """
    import csv as _csv

    from .lib import mapgen as mapgen_lib
    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict
    from .lib.internal.ui import _show_error_panel

    config = _compose_protocol(connection_file, kwargs["protocol"])
    model = kwargs["model"]

    with open(kwargs["filename"], encoding=kwargs["encoding"], newline="") as handle:
        reader = _csv.reader(handle, delimiter=kwargs["separator"])
        columns = next(reader, [])
    if not columns:
        _show_error_panel(
            "No columns", f"The source file '{kwargs['filename']}' has no header row."
        )
        raise SystemExit(1)

    conn = (
        get_connection_from_dict(config)
        if isinstance(config, dict)
        else get_connection_from_config(config)
    )
    try:
        fields = cast("dict[str, dict[str, Any]]", conn.get_model(model).fields_get())
    except Exception as exc:  # model missing, connection error, etc.
        _show_error_panel(
            "Could not read the model",
            f"Could not read fields for model '{model}': {exc}",
        )
        raise SystemExit(1) from exc

    # Ask the server which required fields it fills with a default, so the draft
    # does not claim a defaulted field (company_id and the like) will reject the
    # row. If the call is unsupported, leave defaults unknown (phrased as "may").
    required = [f for f, a in fields.items() if a.get("required") and f != "id"]
    defaults: dict[str, Any] | None = None
    if required:
        try:
            defaults = cast(
                "dict[str, Any]", conn.get_model(model).default_get(required)
            )
        except Exception:  # default_get unsupported or errored: treat as unknown
            defaults = None

    try:
        text, report = mapgen_lib.generate_mapping(
            columns,
            fields,
            model=model,
            id_prefix=kwargs["id_prefix"],
            id_from=kwargs["id_from"],
            defaults=defaults,
        )
    except ValueError as exc:
        _show_error_panel("Cannot generate a mapping", str(exc))
        raise SystemExit(1) from exc

    output = kwargs["output"]
    if output:
        with open(output, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        click.echo(text, nl=False)

    _report_mapgen(report, model, output, to_stderr=not output)


def _report_mapgen(
    report: "mapgen.MapgenReport", model: str, output: str | None, *, to_stderr: bool
) -> None:
    """Print a short human-readable summary of what mapgen decided.

    Args:
        report: The decisions from :func:`fluvo.lib.mapgen.generate_mapping`.
        model: The target model (for the summary line).
        output: The output path, or None when the mapping went to stdout.
        to_stderr: When True, print to stderr (so stdout stays pure YAML).
    """
    from rich.console import Console

    console = Console(stderr=to_stderr)
    where = f" to {output}" if output else ""
    console.print(
        f"[bold]mapgen[/bold] drafted a mapping for [bold]{model}[/bold]{where}: "
        f"{len(report.copied)} copied, {len(report.relational)} relation(s) to "
        f"complete, {len(report.ignored)} ignored, id from "
        f"'{report.id_from}'."
    )
    if report.id_from_guessed:
        console.print(
            f"[yellow]No id-like column found; guessed '{report.id_from}' (the "
            "first column) as the external-id key. Set --id-from if that is "
            "wrong.[/yellow]"
        )
    if report.relational:
        console.print(
            "[yellow]Set the external-id prefix on each relation before you load "
            "it.[/yellow]"
        )
    if report.missing_required:
        qualifier = "" if report.defaults_known else " (defaults not checked)"
        console.print(
            f"[yellow]{len(report.missing_required)} required field(s) have no "
            f"source column and no default{qualifier}:[/yellow] "
            f"{', '.join(report.missing_required)}"
        )


@cli.command(name="mapcheck")
@_connection_options(required=False)
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Defaults to the config file's, or xmlrpc.",
)
@click.option(
    "--mapping",
    "mapping_file",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="The mapping file to validate (the v1 `mapping:` format).",
)
@click.option(
    "--file",
    "filename",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="The source file to validate the mapping against.",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option("--encoding", default="utf-8", help="Encoding of the source file.")
@click.option(
    "--strict",
    is_flag=True,
    default=False,
    help="Treat warnings as errors (exit non-zero), for a CI gate.",
)
@click.option(
    "--offline",
    is_flag=True,
    default=False,
    help="Check structure and source fit only, without a connection to the "
    "target model. Useful in CI where no Odoo is reachable.",
)
def mapcheck_cmd(connection_file: Any = None, **kwargs: Any) -> None:
    """Validate a mapping against its source file and the target model.

    Checks the three seams before an import touches the database: the mapping's
    own structure; its fit to the source (every referenced column exists, no
    column is left neither mapped nor ignored, the id key is never empty, an
    `error` substitution covers every value); and its fit to the target model
    (every field written exists and is writable, and required fields are either
    mapped or server-defaulted). `--offline` skips the target seam so no
    connection is needed. Exits non-zero on any error — or, with `--strict`, on
    any warning too — so a flow or CI step can gate on it.
    """
    import polars as pl

    from .lib.core import InputError
    from .lib.flow import FlowError, _load_mapping_file
    from .lib.internal.ui import _show_error_panel
    from .lib.mapping import parse_mapping, validate_against_source

    try:
        raw = _load_mapping_file(kwargs["mapping_file"], "mapcheck")
        spec = parse_mapping(
            raw,
            where="mapcheck",
            base_dir=os.path.dirname(os.path.abspath(kwargs["mapping_file"])),
        )
    except FlowError as exc:
        _show_error_panel("Invalid mapping", str(exc))
        raise SystemExit(1) from exc

    try:
        source = pl.read_csv(
            kwargs["filename"],
            separator=kwargs["separator"],
            encoding=kwargs["encoding"],
            infer_schema_length=0,  # every column as text, like the importer
        )
    except (OSError, pl.exceptions.PolarsError) as exc:
        _show_error_panel("Could not read the source", str(exc))
        raise SystemExit(1) from exc

    errors: list[str] = []
    warnings: list[str] = []
    try:
        validate_against_source(spec, source)
    except InputError as exc:
        errors.append(str(exc))

    if kwargs["offline"]:
        _report_mapcheck(spec.model, errors, warnings, offline=True)
        if errors or (warnings and kwargs["strict"]):
            raise SystemExit(1)
        return

    if connection_file is None:
        raise click.UsageError(
            "mapcheck needs a connection to check the target model. Pass "
            "--connection-file/--connection, or --offline to skip that seam."
        )
    target_errors, target_warnings = _mapcheck_target(
        connection_file, kwargs["protocol"], spec
    )
    errors.extend(target_errors)
    warnings.extend(target_warnings)

    _report_mapcheck(spec.model, errors, warnings)
    if errors or (warnings and kwargs["strict"]):
        raise SystemExit(1)


def _mapcheck_target(
    connection_file: Any, protocol: str | None, spec: "MappingSpec"
) -> tuple[list[str], list[str]]:
    """Validate a mapping against the target model over a connection.

    Args:
        connection_file: The resolved connection config (path or dict).
        protocol: The ``--protocol`` override, if any.
        spec: The parsed mapping.

    Returns:
        tuple[list[str], list[str]]: The target errors and warnings.

    Raises:
        SystemExit: If the model's fields cannot be read over the connection.
    """
    from .lib.conf_lib import get_connection_from_config, get_connection_from_dict
    from .lib.internal.ui import _show_error_panel
    from .lib.mapping import validate_against_target

    config = _compose_protocol(connection_file, protocol)
    conn = (
        get_connection_from_dict(config)
        if isinstance(config, dict)
        else get_connection_from_config(config)
    )
    try:
        fields = cast(
            "dict[str, dict[str, Any]]", conn.get_model(spec.model).fields_get()
        )
    except Exception as exc:  # model missing, connection error, etc.
        _show_error_panel(
            "Could not read the model",
            f"Could not read fields for model '{spec.model}': {exc}",
        )
        raise SystemExit(1) from exc

    required = [f for f, a in fields.items() if a.get("required") and f != "id"]
    defaulted: frozenset[str] = frozenset()
    if required:
        try:
            defaulted = frozenset(conn.get_model(spec.model).default_get(required))
        except Exception:  # default_get unsupported: warn about every required
            defaulted = frozenset()

    return validate_against_target(spec, fields, defaulted=defaulted)


def _report_mapcheck(
    model: str, errors: list[str], warnings: list[str], *, offline: bool = False
) -> None:
    """Print the mapcheck result: errors, warnings, and a verdict line.

    Args:
        model: The target model (for the verdict line).
        errors: Fatal problems (empty means the mapping can be imported).
        warnings: Non-fatal problems worth a look.
        offline: Whether the target seam was skipped (no connection).
    """
    from rich.console import Console

    console = Console()
    for warning in warnings:
        console.print(f"[yellow]warning:[/yellow] {warning}")
    for error in errors:
        console.print(f"[red]error:[/red] {error}")
    scope = " (offline: structure and source only)" if offline else ""
    if errors:
        console.print(
            f"[bold red]mapcheck failed[/bold red] for '{model}'{scope}: "
            f"{len(errors)} error(s), {len(warnings)} warning(s)."
        )
    else:
        console.print(
            f"[bold green]mapcheck passed[/bold green] for '{model}'{scope}"
            + (f" with {len(warnings)} warning(s)." if warnings else ".")
        )


# --- Write Command (New) ---
@cli.command(name="write")
@click.option(
    "--connection-file",
    required=False,
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to the Odoo connection file. Mutually exclusive with --connection.",
)
@_registry_options
@click.option(
    "--file",
    "filename",
    required=True,
    type=click.Path(dir_okay=False),
    help="File with records to update.",
)
@click.option("--model", required=True, help="Odoo model to write to.")
@click.option(
    "--worker", default=1, type=int, help="Number of simultaneous connections."
)
@click.option(
    "--size",
    "batch_size",
    default=1000,
    type=int,
    help="Number of records to process per batch. With --o2m this counts parent "
    "moves per load() call (a move is never split); a batch that fails wholesale "
    "is split and retried so only the bad move is rejected.",
)
@click.option(
    "--fail",
    is_flag=True,
    default=False,
    help="Run in fail mode, retrying records from the _write_fail.csv file.",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option(
    "--context",
    default="{'tracking_disable': True}",
    help="Odoo context as a dictionary string.",
)
@click.option("--encoding", default="utf-8", help="Encoding of the data file.")
def write_cmd(connection_file: str | None = None, **kwargs: Any) -> None:
    """Runs the batch update (write) process."""
    kwargs["config"] = _effective_config(
        kwargs.pop("connection", None),
        connection_file,
        kwargs.pop("registry", None),
        None,
    )
    kwargs["context"] = _literal_option(kwargs.get("context"), "--context", dict) or {}

    # Add extra mail tracking suppression flags if tracking_disable is set
    context = kwargs.get("context", {})
    if context.get("tracking_disable", False):
        context["mail_create_nolog"] = True
        context["mail_notrack"] = True
        context["mail_activity_automation_skip"] = True
        kwargs["context"] = context

    # Exit non-zero when the write was aborted or left failed records, so a
    # scripted pipeline — and a flow `write` step — sees the failure instead of
    # the command reporting success (ops-odoo finding C).
    if not run_write(**kwargs):
        raise SystemExit(1)


# --- Post Command ---
@cli.command(name="post")
@_connection_options()
@click.option(
    "--file",
    "file",
    required=True,
    type=click.Path(dir_okay=False),
    help="The source CSV the account.move records were imported from; its ids "
    "select which moves to post.",
)
@click.option(
    "--size", "batch_size", default=100, type=int, help="Moves posted per RPC call."
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option("--encoding", default="utf-8", help="Encoding of the data file.")
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    default=False,
    help="Report what would post and what is blocked, without writing.",
)
@click.option(
    "--quiet", is_flag=True, default=False, help="Suppress phase/progress lines."
)
def post_cmd(
    connection_file: str | dict[str, Any],
    file: str,
    batch_size: int,
    separator: str,
    encoding: str,
    dry_run: bool,
    quiet: bool,
) -> None:
    """Post imported draft journal entries (the explicit, one-way step).

    Exit code follows ``fluvo import``: a run that could not start or posted
    nothing (``FAILED``), or was cancelled, exits non-zero; a partial run (some
    posted, some refused) exits 0 but writes a ``_post_fail.csv`` and prints a
    PARTIAL summary. In a flow a partial run is never ``ok`` — its fail file
    drives ``on_error`` and the run's exit code (#390), so an unposted move is
    never hidden.
    """
    from .lib.actions.move_poster import run_post_moves
    from .lib.core import RunStatus
    from .lib.internal.reporter import ConsoleReporter

    result = run_post_moves(
        connection_file,
        file,
        batch_size=batch_size,
        separator=separator,
        encoding=encoding,
        dry_run=dry_run,
        reporter=ConsoleReporter(quiet=quiet),
    )
    _render_post_result(result)
    if result.status in (RunStatus.FAILED, RunStatus.CANCELLED):
        raise SystemExit(1)


def _render_post_result(result: "RunResult") -> None:
    """Print a one-line reconciliation summary of a post run.

    Args:
        result: The :class:`RunResult` from :func:`run_post_moves`.
    """
    from rich.console import Console

    st = result.stats
    console = Console(stderr=True)
    reasons = ", ".join(f"{k}={v}" for k, v in sorted(st.reasons.items()))
    console.print(
        f"[bold]post[/bold] {result.status.value}: "
        f"{st.created} posted, {st.failed} failed, {st.unaccounted} unaccounted "
        f"of {st.total}" + (f" ({reasons})" if reasons else "")
    )
    for err in result.errors:
        console.print(f"[yellow]{err.kind}[/yellow]: {err.message}")
    if fail := result.artifacts.get("fail_file"):
        console.print(f"[dim]fail file: {fail}[/dim]")


# --- Export Command ---
@cli.command(name="assess")
@_connection_options()
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Defaults to the config file's, or xmlrpc.",
)
@click.option(
    "--models",
    default=None,
    help="Comma-separated models to assess (e.g. 'res.partner,product.template'). "
    "Omit to assess a curated default set of common migration models that exist "
    "on the database.",
)
@click.option(
    "--output",
    default=None,
    type=click.Path(dir_okay=False),
    help="Also write the report to this file (JSON, or Markdown with "
    "--format markdown) — a handout for a migration scoping conversation.",
)
@click.option(
    "--format",
    "report_format",
    type=click.Choice(["table", "json", "markdown"], case_sensitive=False),
    default="table",
    show_default=True,
    help="Report format for the console (and --output).",
)
@click.option(
    "--profile",
    is_flag=True,
    default=False,
    help=(
        "Also read a sample of rows and profile the VALUES: fill rates, "
        "order-of-magnitude populations (mixed units), date-format drift, "
        "dirty enumerations, and unqualified value fields."
    ),
)
@click.option(
    "--group-by",
    default=None,
    help=(
        "With --profile: repeat the numeric population test within each value "
        "of this field, where the model has it (e.g. categ_id)."
    ),
)
@click.option(
    "--profile-limit",
    type=int,
    default=None,
    show_default="10000",
    help="With --profile: maximum rows read per model.",
)
@click.option(
    "--decimal-comma",
    is_flag=True,
    default=False,
    help=(
        "With --profile: the data uses comma as the decimal separator. "
        "Never guessed, because an inverted guess changes every numeric finding."
    ),
)
def assess_cmd(
    connection_file: str | dict[str, Any],
    protocol: str | None,
    models: str | None,
    output: str | None,
    report_format: str,
    profile: bool,
    group_by: str | None,
    profile_limit: int | None,
    decimal_comma: bool,
) -> None:
    """Assess a source Odoo for migration: inventory, volumes, and risk flags."""
    from .lib.assess import DEFAULT_PROFILE_LIMIT, run_assess
    from .lib.core import ConnectError, FluvoError, NothingToDoError
    from .lib.internal.reporter import ConsoleReporter
    from .lib.internal.ui import _show_error_panel
    from .lib.mangling import ANGLO, DUTCH

    config = _compose_protocol(connection_file, protocol)
    model_list = [m.strip() for m in models.split(",") if m.strip()] if models else None
    # Map a typed core error to its panel title; the core no longer knows about
    # panels or exit codes — this CLI adapter owns that presentation (#363).
    titles = {
        ConnectError: "Odoo Connection Error",
        NothingToDoError: "Nothing to assess",
    }
    try:
        run_assess(
            config=config,
            models=model_list,
            output=output,
            fmt=report_format.lower(),
            profile=profile,
            group_by=group_by,
            profile_limit=(
                profile_limit if profile_limit is not None else DEFAULT_PROFILE_LIMIT
            ),
            locale=DUTCH if decimal_comma else ANGLO,
            reporter=ConsoleReporter(),
        )
    except FluvoError as exc:
        _show_error_panel(titles.get(type(exc), "Error"), str(exc))
        raise SystemExit(exc.exit_code) from exc


def _literal_option(raw: str | None, option: str, expected: type) -> Any:
    """Parse a JSON-or-Python-literal CLI option, failing before any connection.

    Accepts both JSON (``{"active_test": false}``) and Python literals
    (``{'active_test': False}``): JSON is tried first so the documented "JSON
    string" form works (#382), with an ``ast.literal_eval`` fallback for the
    Python-dict/tuple form used throughout the examples and docs. A malformed
    value raises ``click.BadParameter`` — a non-zero exit the flow runner records
    as a failed step — rather than being silently ignored (#381).

    Args:
        raw: The option's raw string value, or None if it was not given.
        option: The option name, for the error message.
        expected: ``list`` for a domain, ``dict`` for a context.

    Returns:
        Any: The parsed literal, or None if ``raw`` was None.

    Raises:
        click.BadParameter: If the value is not a literal of that type.
    """
    from .lib.core import InputError, parse_literal_arg

    if raw is None:
        return None
    kind = "an Odoo domain list literal" if expected is list else "a dict literal"
    msg = f"{option} must be {kind} (JSON or Python), got '{raw}'."
    try:
        return parse_literal_arg(raw, expected)
    except InputError as exc:
        raise click.BadParameter(msg) from exc


def _apply_include_archived(
    context: dict[str, Any], against_context: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Fold ``active_test: False`` into the compare contexts for --include-archived.

    Reading with ``active_test: False`` makes an Odoo search return archived
    records too. An ``active_test`` the caller set in the context is left
    untouched, so an explicit value always wins over the flag.

    Args:
        context: The target-side context (never None; defaults to ``{}``).
        against_context: The source-side context, or None when --against-context
            was not given — the source side then reuses ``context``, so there is
            nothing to fold in on its own.

    Returns:
        tuple[dict[str, Any], dict[str, Any] | None]: The two contexts, each with
        ``active_test: False`` added where it was not already set.
    """
    if "active_test" not in context:
        context = {**context, "active_test": False}
    if against_context is not None and "active_test" not in against_context:
        against_context = {**against_context, "active_test": False}
    return context, against_context


@cli.command(name="compare")
@_connection_options(pass_registry=True)
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Defaults to the config file's, or xmlrpc.",
)
@click.option(
    "--model",
    default=None,
    help="The Odoo model to compare against. Required unless --catalogue is given.",
)
@click.option(
    "--catalogue",
    default=None,
    help="Compare a whole catalogue of models against --against-connection in "
    "load order, e.g. 'config' for settings and configuration. Writes report.csv, "
    "differences.csv and one numbered fix file per model to --output-dir.",
)
@click.option(
    "--output-dir",
    default=None,
    type=click.Path(file_okay=False),
    help="With --catalogue: the directory for the report and fix files.",
)
@click.option(
    "--models",
    "catalogue_models",
    default=None,
    help="With --catalogue: only these models (comma-separated), in catalogue order.",
)
@click.option(
    "--file",
    "source_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="The spreadsheet (.xlsx/.ods) or delimited file to compare. Give this or "
    "--against-connection, not both.",
)
@click.option(
    "--against-connection",
    default=None,
    help="Compare against a second Odoo instance instead of a file: a connection "
    "registry key, or the path to its connection file. Both sides are read over "
    "RPC, with no intermediate export. --fields is required in this mode.",
)
@click.option(
    "--against-protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol for --against-connection. Older Odoo instances often need "
    "xmlrpc where the target takes jsonrpc.",
)
@click.option(
    "--against-domain",
    default=None,
    help="Odoo domain filter for the source instance. Defaults to --domain, so "
    "one filter covers both sides; pass '[]' for no filter on the source.",
)
@click.option(
    "--against-context",
    default=None,
    help="Odoo context for the source instance. Defaults to --context.",
)
@click.option("--sheet", default=None, help="Worksheet name (default: the first).")
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option(
    "--key",
    default=None,
    help="Business key column(s), comma-separated for a composite key. Must be "
    "present on both sides (e.g. 'vat' or 'default_code,company_id'). Required "
    "unless --catalogue is given.",
)
@click.option(
    "--fields",
    default=None,
    help="Comma-separated fields to compare. Defaults to the file's columns that "
    "exist as fields on the model; required with --against-connection.",
)
@click.option(
    "--map",
    "column_map",
    multiple=True,
    help="Rename a spreadsheet column to the Odoo field it holds, as "
    "'Sheet Column=odoo_field'. Repeatable.",
)
@click.option("--domain", default="[]", help="Odoo domain filter as a list string.")
@click.option(
    "--context",
    default="{}",
    help="Odoo context as a dictionary string, e.g. \"{'lang': 'nl_NL'}\".",
)
@click.option(
    "--include-archived",
    is_flag=True,
    default=False,
    help="Compare archived records too. By default only active records are read "
    "on both sides (archived records are usually old test data on a "
    "re-implementation). Sets 'active_test': False in the context and "
    "--against-context unless one already sets it.",
)
@click.option(
    "--locale",
    type=click.Choice(["dutch", "anglo"], case_sensitive=False),
    default=None,
    help="How the FILE writes numbers: 'dutch' (1.234,56, the default) or 'anglo' "
    "(1,234.56). Never guessed -- an inverted guess misreads values by a factor "
    "of a thousand. Does not apply to --against-connection.",
)
@click.option(
    "--date-order",
    type=click.Choice(["dmy", "mdy", "iso"], case_sensitive=False),
    default=None,
    help="How to read an all-numeric date in the file: 05-01-2024 as 5 January "
    "(dmy, the default), 1 May (mdy), or ISO dates only. Does not apply to "
    "--against-connection.",
)
@click.option(
    "--numeric-coercion/--no-numeric-coercion",
    default=True,
    show_default=True,
    help="Treat two text values that both parse as the same number as equal. This "
    "is what stops Excel's '007' -> 7 mangling producing false differences; turn "
    "it off when leading zeros are meaningful and you want them reported.",
)
@click.option(
    "--case-insensitive",
    is_flag=True,
    default=False,
    help="Ignore case when comparing text and relation values.",
)
@click.option(
    "--leaf-name-match/--no-leaf-name-match",
    default=True,
    show_default=True,
    help="For a relation field, treat a hierarchical display name that differs "
    "only in its parent path as equal (counted as 'Equal on leaf name'), e.g. "
    "'Sales' against 'Management / Sales'. Turn it off for a strict, full-label "
    "comparison.",
)
@click.option(
    "--relation-id-match/--no-relation-id-match",
    default=True,
    show_default=True,
    help="When comparing two Odoo instances (--against-connection), decide a "
    "relation field on the record's external id where both sides have one "
    "(counted as 'Equal on external id'), so the same record under a different "
    "parent or after a rename is equal and two different records with the same "
    "name are not. Falls back to the label where an id is missing. No effect "
    "when comparing against a file.",
)
@click.option(
    "--float-decimals",
    default=6,
    show_default=True,
    type=int,
    help="Decimal places a numeric value is rounded to before comparison.",
)
@click.option(
    "--datetime-granularity",
    type=click.Choice(["second", "date"], case_sensitive=False),
    default="second",
    show_default=True,
    help="Compare datetimes to the second, or only by their date.",
)
@click.option(
    "--format",
    "report_format",
    type=click.Choice(["table", "json", "markdown"], case_sensitive=False),
    default="table",
    show_default=True,
    help="Report format for the console (and --output).",
)
@click.option(
    "--output",
    default=None,
    type=click.Path(dir_okay=False),
    help="Also write the report to this file (JSON, or Markdown with "
    "--format markdown).",
)
@click.option(
    "--write-fixes",
    default=None,
    type=click.Path(dir_okay=False),
    help="Write a Fluvo-loadable CSV that makes Odoo match the source: an update "
    "row per differing record and a create row per record only the source has. "
    "Set _APPLY to 0 on a row to skip it, then load the file with `fluvo import` "
    "-- compare itself never writes to Odoo.",
)
@click.option(
    "--company-map",
    "company_map",
    multiple=True,
    help="'Source Co=Target Co': treat a company named differently on each side "
    "as the same company when matching (repeatable). Fix files then use the "
    "target's name.",
)
@click.option(
    "--no-creates",
    is_flag=True,
    default=False,
    help="With --write-fixes: leave out records that exist only in the source.",
)
@click.option(
    "--fail-on-difference",
    is_flag=True,
    default=False,
    help="Exit with status 1 when anything differs. For CI and nightly checks.",
)
def compare_cmd(**kwargs: Any) -> None:
    """Compare an Odoo model against a spreadsheet or a second Odoo (read-only).

    Answers "does what's in Odoo match this file?" without the false differences a
    generic diff produces: numbers, leading zeros Excel ate, Dutch booleans, Excel
    date serials, many2one labels and selection labels are all normalised first.

    With --against-connection the source is a second Odoo instance instead of a
    file, which is the overlap check a migration wants: old instance against new,
    over RPC, with no intermediate export.
    """
    from .lib.compare import ANGLO, DUTCH, CompareError, CompareOptions, run_compare
    from .lib.internal.reporter import ConsoleReporter
    from .lib.internal.ui import _show_error_panel

    against = kwargs["against_connection"]
    if kwargs["catalogue"]:
        _compare_catalogue(kwargs)
        return
    if not kwargs["model"] or not kwargs["key"]:
        raise click.UsageError("--model and --key are required without --catalogue.")
    if (kwargs["source_file"] is None) == (against is None):
        raise click.UsageError(
            "Give exactly one source: --file for a spreadsheet, or "
            "--against-connection for a second Odoo instance."
        )
    if against and (kwargs["locale"] or kwargs["date_order"]):
        raise click.UsageError(
            "--locale and --date-order say how a spreadsheet writes values. Both "
            "sides are Odoo here, and Odoo writes dot decimals and ISO dates "
            "whatever the user's language, so neither applies."
        )

    config = _compose_protocol(kwargs["connection_file"], kwargs["protocol"])
    against_config = (
        _compose_protocol(
            _against_config(against, kwargs.get("registry")),
            kwargs["against_protocol"],
        )
        if against
        else None
    )

    column_map: dict[str, str] = {}
    for pair in kwargs["column_map"]:
        if "=" not in pair:
            raise click.BadParameter(
                f"--map expects 'Sheet Column=odoo_field', got '{pair}'."
            )
        source_column, odoo_field = pair.split("=", 1)
        column_map[source_column.strip()] = odoo_field.strip()

    domain = _literal_option(kwargs["domain"], "--domain", list)
    context = _literal_option(kwargs["context"], "--context", dict)
    against_domain = _literal_option(kwargs["against_domain"], "--against-domain", list)
    against_context = _literal_option(
        kwargs["against_context"], "--against-context", dict
    )

    # --include-archived reads archived records too, on both sides. The default
    # stays active-only. An explicit active_test in --context / --against-context
    # wins over the flag.
    if kwargs["include_archived"]:
        context, against_context = _apply_include_archived(context, against_context)

    locale_name = (kwargs["locale"] or "dutch").lower()
    options = CompareOptions(
        locale=ANGLO if locale_name == "anglo" else DUTCH,
        date_order=(kwargs["date_order"] or "dmy").lower(),
        numeric_coercion=kwargs["numeric_coercion"],
        case_insensitive=kwargs["case_insensitive"],
        float_decimals=kwargs["float_decimals"],
        datetime_granularity=kwargs["datetime_granularity"].lower(),
        leaf_name_match=kwargs["leaf_name_match"],
        relation_id_match=kwargs["relation_id_match"],
    )

    try:
        result = run_compare(
            config=config,
            model=kwargs["model"],
            file=kwargs["source_file"],
            key=kwargs["key"],
            against_connection=against_config,
            against_domain=against_domain,
            against_context=against_context,
            fields=kwargs["fields"],
            column_map=column_map or None,
            domain=domain,
            context=context,
            delimiter=kwargs["separator"],
            sheet=kwargs["sheet"],
            options=options,
            fmt=kwargs["report_format"].lower(),
            output=kwargs["output"],
            write_fixes=kwargs["write_fixes"],
            include_creates=not kwargs["no_creates"],
            company_map=_parse_company_map(kwargs["company_map"]),
            reporter=ConsoleReporter(),
        )
    except CompareError as exc:
        _show_error_panel("Comparison failed", str(exc))
        raise SystemExit(1) from exc

    if kwargs["fail_on_difference"] and not result.stats.clean:
        raise SystemExit(1)


def _parse_company_map(pairs: tuple[str, ...]) -> dict[str, str]:
    """Parse repeated ``--company-map 'Source Co=Target Co'`` values (#430).

    Args:
        pairs: The raw option values.

    Returns:
        dict[str, str]: Source name -> target name.

    Raises:
        click.BadParameter: On a value without ``=`` or with an empty side.
    """
    mapping: dict[str, str] = {}
    for pair in pairs:
        source, sep, target = pair.partition("=")
        if not sep or not source.strip() or not target.strip():
            raise click.BadParameter(
                f"--company-map expects 'Source Co=Target Co', got '{pair}'."
            )
        mapping[source.strip()] = target.strip()
    return mapping


def _compare_catalogue(kwargs: dict[str, Any]) -> None:
    """Run ``compare --catalogue`` and print the per-model summary (#429).

    Args:
        kwargs: The compare command's parsed options.

    Raises:
        click.UsageError: On options that do not apply to a catalogue run.
        SystemExit: 1 when the run fails, or with --fail-on-difference.
    """
    from rich.console import Console
    from rich.table import Table

    from .lib.catalogue import run_catalogue_compare
    from .lib.compare import CompareError, CompareOptions
    from .lib.internal.reporter import ConsoleReporter
    from .lib.internal.ui import _show_error_panel

    against = kwargs["against_connection"]
    if not against or kwargs["source_file"]:
        raise click.UsageError(
            "--catalogue compares two Odoo instances: give --against-connection "
            "(the reference) and no --file."
        )
    if not kwargs["output_dir"]:
        raise click.UsageError("--catalogue needs --output-dir for its files.")
    for name in ("model", "key", "fields", "domain", "against_domain", "output"):
        if kwargs.get(name) and kwargs[name] != "[]":
            raise click.UsageError(
                f"--{name.replace('_', '-')} does not apply to --catalogue: the "
                "catalogue sets the model, key, fields and domain per model."
            )
    models = (
        [m.strip() for m in kwargs["catalogue_models"].split(",") if m.strip()]
        if kwargs["catalogue_models"]
        else None
    )
    try:
        outcomes = run_catalogue_compare(
            _compose_protocol(kwargs["connection_file"], kwargs["protocol"]),
            _compose_protocol(
                _against_config(against, kwargs.get("registry")),
                kwargs["against_protocol"],
            ),
            kwargs["catalogue"],
            output_dir=kwargs["output_dir"],
            models=models,
            options=CompareOptions(
                case_insensitive=kwargs["case_insensitive"],
                float_decimals=kwargs["float_decimals"],
                datetime_granularity=kwargs["datetime_granularity"].lower(),
            ),
            include_creates=not kwargs["no_creates"],
            company_map=_parse_company_map(kwargs["company_map"]),
            separator=kwargs["separator"],
            reporter=ConsoleReporter(),
        )
    except CompareError as exc:
        _show_error_panel("Comparison failed", str(exc))
        raise SystemExit(1) from exc

    table = Table(title=f"Catalogue '{kwargs['catalogue']}' (source -> target)")
    for col in ("#", "model", "status", "differ", "only source", "only target"):
        table.add_column(col)
    table.add_column("fix file (update/create)")
    dirty = False
    for o in outcomes:
        s = o.result.stats if o.result else None
        dirty |= bool(s and not s.clean)
        table.add_row(
            str(o.order),
            o.model,
            o.status if not o.reason else f"{o.status}: {o.reason}",
            str(s.differing_records) if s else "",
            str(s.only_in_source) if s else "",
            str(s.only_in_target) if s else "",
            "\n".join(f for f in (o.fixes_file, o.creates_file) if f)
            + (f" ({o.updates}/{o.creates})" if o.updates or o.creates else ""),
        )
    console = Console()
    console.print(table)
    console.print(
        f"Report: {kwargs['output_dir']}/report.csv, cell differences: "
        f"{kwargs['output_dir']}/differences.csv. Review each fix file (set _APPLY "
        "to 0 to skip a row), then import them in the numbered order (a model's "
        "_creates file right after its fix file) with "
        "`fluvo import --model <model> --file <fix file>`. Nothing was written to "
        "either database."
    )
    if any(o.status == "failed" for o in outcomes) or (
        kwargs["fail_on_difference"] and dirty
    ):
        raise SystemExit(1)


@cli.command(name="export")
@click.option(
    "--connection-file",
    required=False,
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to the Odoo connection file. Mutually exclusive with --connection.",
)
@_registry_options
@click.option(
    "--protocol",
    type=click.Choice(
        ["xmlrpc", "xmlrpcs", "jsonrpc", "jsonrpcs", "json2", "json2s"],
        case_sensitive=False,
    ),
    default=None,
    help="RPC protocol to use. Options: xmlrpc (default for Odoo 8-9), "
    "jsonrpc (recommended for Odoo 10-18, ~30%% faster), "
    "json2 (Odoo 19+, requires API key). "
    "If not specified, uses protocol from config file or defaults to xmlrpc.",
)
@click.option(
    "--output",
    required=True,
    type=click.Path(dir_okay=False),
    help="Output file path. A .parquet suffix writes Parquet; otherwise CSV.",
)
@click.option("--model", required=True, help="Odoo model to export from.")
@click.option(
    "--fields",
    required=True,
    help="""Comma-separated list of fields to export.
    Special specifiers are available for IDs:
    '.id' for raw database ID; 'field/.id' for related raw ID;
    'id' for XML ID; 'field/id' for related XML ID.
    The tool automatically uses the best export method based on the fields requested.
    """,
)
@click.option("--domain", default="[]", help="Odoo domain filter as a list string.")
@click.option(
    "--worker", default=1, type=int, help="Number of simultaneous connections."
)
@click.option(
    "--size",
    "batch_size",
    default=4000,
    type=int,
    help="Number of records to process per batch.",
)
@click.option(
    "--streaming",
    is_flag=True,
    help="""Enable streaming to write data batch-by-batch.
    Use for very large datasets.""",
)
@click.option(
    "--resume-session",
    default=None,
    help="Resume a previously failed export session using its ID.",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option(
    "--context",
    default="{'tracking_disable': True}",
    help="Odoo context as a dictionary string.",
)
@click.option("--encoding", default="utf-8", help="Encoding of the data file.")
@click.option(
    "--technical-names",
    is_flag=True,
    default=False,
    help="""Force the use of the high-performance raw export mode.
    This is often enabled automatically if you request raw IDs or technical field types
    like 'selection' or 'binary'.
    """,
)
@click.option(
    "--allow-export-xmlids",
    is_flag=True,
    default=False,
    help="Opt in to exporting 'id' or '<field>/id' even though it creates "
    "__export__ external ids in ir.model.data on the instance being read (a "
    "write on the source). Without this, such an export is refused. Prefer "
    "'.id' / '<field>/.id' to read the database id without writing.",
)
@click.option(
    "--include-archived",
    is_flag=True,
    default=False,
    help="Export archived records too. By default only active records are "
    "exported (archived records are usually old test data on a "
    "re-implementation). Sets 'active_test': False in the context unless the "
    "context already sets it.",
)
@click.option(
    "--all-companies",
    is_flag=True,
    default=False,
    help="Automatically set allowed_company_ids to all companies the user has "
    "access to. This enables exporting records across multiple companies.",
)
@click.option(
    "--sudo",
    is_flag=True,
    default=False,
    help="Temporarily disable record rules for the model during export. "
    "Requires admin rights. Use with --all-companies to export all records "
    "across companies regardless of restrictive record rules.",
)
@click.option(
    "--sanitize-newlines",
    default=None,
    help="Replace embedded newlines in text fields with this string. "
    'Default: None (no sanitization). Recommended: " | " to prevent '
    "CSV corruption from embedded newlines in text/char/html fields.",
)
@click.option(
    "--languages",
    default=None,
    help="Comma-separated language codes (e.g. 'nl_NL,fr_FR') to export "
    "translations for. Every translatable field in --fields is emitted as an "
    "extra 'field@lang' column per language, alongside explicit 'field@lang' "
    "tokens. Requires an 'id' (or '.id') column in --fields. Round-trips with "
    "'fluvo import' (#282).",
)
@click.option(
    "--since",
    default=None,
    metavar="TIMESTAMP",
    help="Weekly-delta: export only records changed since this timestamp "
    "(e.g. '2026-08-01' or '2026-08-01 09:00:00'). Sugar that ANDs "
    "(write_date >= TIMESTAMP) onto --domain. Pair with 'import "
    "--skip-unchanged' for a re-runnable delta pipeline.",
)
@click.option(
    "--since-field",
    default="write_date",
    show_default=True,
    help="The datetime field --since filters on (e.g. 'create_date').",
)
def export_cmd(connection_file: str | None = None, **kwargs: Any) -> None:  # noqa: C901
    """Runs the data export process."""
    # Resolve the connection: a registry key (--connection) or a file
    # (--connection-file), with --protocol composed in (#363).
    protocol = kwargs.pop("protocol", None)
    kwargs["config"] = _effective_config(
        kwargs.pop("connection", None),
        connection_file,
        kwargs.pop("registry", None),
        protocol,
    )
    if protocol:
        log.info(f"Using {protocol} protocol for RPC communication")

    # Handle --all-companies flag
    all_companies = kwargs.pop("all_companies", False)
    if all_companies:
        from .lib.conf_lib import get_connection_from_config, get_connection_from_dict
        from .lib.odoo_lib import user_company_ids

        # Parse the existing context string
        context_str = kwargs.get("context", "{}")
        try:
            context = ast.literal_eval(context_str)
            if not isinstance(context, dict):
                context = {}
        except (ValueError, SyntaxError):
            context = {}

        # Parse the existing domain string
        domain_str = kwargs.get("domain", "[]")
        try:
            domain = ast.literal_eval(domain_str)
            if not isinstance(domain, list):
                domain = []
        except (ValueError, SyntaxError):
            domain = []

        try:
            if isinstance(kwargs["config"], dict):
                conn = get_connection_from_dict(kwargs["config"])
            else:
                conn = get_connection_from_config(kwargs["config"])

            # conn.user_id is absent on the Odoo 19 json2 bearer connection;
            # user_company_ids resolves the uid protocol-agnostically. Export is
            # read-only, so an unresolved flag warns and continues (an incomplete
            # export is visible); the import path aborts instead.
            company_ids = user_company_ids(conn)

            if company_ids:
                context["allowed_company_ids"] = company_ids
                log.info(
                    f"All-companies mode: enabled access to {len(company_ids)} "
                    f"companies: {company_ids}"
                )

                # Check if model has company_id field before adding domain filter
                model = kwargs.get("model")
                model_obj = conn.get_model(model)
                fields = model_obj.fields_get(["company_id"])
                if "company_id" in fields:
                    # Add domain filter to include records from all companies
                    # This handles models where company_id can be False (shared)
                    company_domain = [
                        "|",
                        ("company_id", "=", False),
                        ("company_id", "in", company_ids),
                    ]
                    # Combine with existing domain
                    if domain:
                        domain = company_domain + domain
                    else:
                        domain = company_domain
                    kwargs["domain"] = str(domain)
                    log.info(f"Added company_id domain filter for model '{model}'")
                else:
                    log.info(
                        f"Model '{model}' has no company_id field, "
                        "skipping domain filter"
                    )
            else:
                log.warning(
                    "No company access found for user. "
                    "Continuing without setting allowed_company_ids."
                )
        except Exception as e:
            log.error(f"Failed to fetch user companies: {e}")
            log.warning("Continuing without setting allowed_company_ids.")

        # Pass context as dict (run_export will handle both str and dict)
        kwargs["context"] = context

    # --include-archived exports archived records too by setting active_test:
    # False in the context. The default stays active-only. An explicit
    # active_test already in --context wins over the flag. Pop the flag either
    # way so it never reaches run_export, which does not accept it. The context
    # is parsed with the shared JSON-or-Python helper, so a JSON context (with
    # true/false/null) is accepted and an invalid one is a hard error — never
    # silently dropped.
    if kwargs.pop("include_archived", False):
        ctx = kwargs.get("context", "{}")
        if isinstance(ctx, str):
            ctx = _literal_option(ctx, "--context", dict) or {}
        if "active_test" not in ctx:
            ctx = {**ctx, "active_test": False}
        kwargs["context"] = ctx

    # Handle --sudo flag: temporarily disable record rules for the model
    sudo = kwargs.pop("sudo", False)
    if sudo:
        from .lib.conf_lib import get_connection_from_config, get_connection_from_dict

        model = kwargs.get("model")
        if model is None:
            raise click.BadParameter("--model is required when using --sudo")
        fields = kwargs.get("fields", "")
        disabled_rule_ids: list[int] = []
        ir_rule = None

        try:
            # Get connection
            if isinstance(kwargs["config"], dict):
                conn = get_connection_from_dict(kwargs["config"])
            else:
                conn = get_connection_from_config(kwargs["config"])

            ir_model = conn.get_model("ir.model")
            ir_rule = conn.get_model("ir.rule")

            # Collect all models to disable rules for (main + related)
            models_to_disable: set[str] = {model}

            # Find related models from the fields being exported
            model_obj = conn.get_model(model)
            field_names = [
                f.split("/")[0].replace(".id", "") for f in fields.split(",")
            ]
            field_names = [f for f in field_names if f and f != "id"]
            if field_names:
                fields_meta = model_obj.fields_get(field_names)
                for _field_name, meta in fields_meta.items():
                    if meta.get("relation"):
                        models_to_disable.add(meta["relation"])

            # Find and disable record rules for all models
            for model_name in models_to_disable:
                model_ids = ir_model.search([("model", "=", model_name)])
                if model_ids:
                    rule_ids = ir_rule.search(
                        [
                            ("model_id", "=", model_ids[0]),
                            ("active", "=", True),
                        ]
                    )
                    if rule_ids:
                        ir_rule.write(rule_ids, {"active": False})
                        disabled_rule_ids.extend(rule_ids)
                        log.info(
                            f"Sudo mode: disabled {len(rule_ids)} rule(s) "
                            f"for '{model_name}'"
                        )

            if disabled_rule_ids:
                log.info(
                    f"Sudo mode: temporarily disabled {len(disabled_rule_ids)} "
                    f"record rule(s) total across {len(models_to_disable)} model(s)"
                )

            # Run export with rules disabled
            run_export(**kwargs)

        finally:
            # Re-enable the rules
            if disabled_rule_ids and ir_rule:
                try:
                    ir_rule.write(disabled_rule_ids, {"active": True})
                    log.info(
                        f"Sudo mode: re-enabled {len(disabled_rule_ids)} record rule(s)"
                    )
                except Exception as e:
                    log.error(f"Failed to re-enable record rules: {e}")
                    log.error(
                        f"IMPORTANT: Record rules {disabled_rule_ids} may still "
                        "be disabled! Please re-enable them manually in Odoo."
                    )
    else:
        run_export(**kwargs)


# --- Path-to-Image Command ---
@cli.command(name="path-to-image")
@click.argument("file")
@click.option(
    "-f",
    "--fields",
    required=True,
    help="""Comma-separated list of fields to export.
        Special specifiers are available for IDs:
        '.id' for the raw database ID of the record.
        'field/.id' for the raw database ID of a related record.
        'id' for the XML/External ID of the record.
        'field/id' for the XML/External ID of a related record.
        Using '.id' or '/.id' will automatically enable a faster, raw export mode.
        """,
)
@click.option(
    "--path",
    default=None,
    help="Image path prefix. Defaults to the current working directory.",
)
@click.option("--out", default="out.csv", help="Name of the resulting output file.")
def path_to_image_cmd(**kwargs: Any) -> None:
    """Converts columns with local file paths into base64 strings."""
    run_path_to_image(**kwargs)


# --- URL-to-Image Command ---
@cli.command(name="url-to-image")
@click.argument("file")
@click.option(
    "-f",
    "--fields",
    required=True,
    help="Comma-separated list of fields with URLs to convert to base64.",
)
@click.option("--out", default="out.csv", help="Name of the resulting output file.")
def url_to_image_cmd(**kwargs: Any) -> None:
    """Downloads content from URLs in columns and converts to base64."""
    run_url_to_image(**kwargs)


# --- Migrate Command ---
@cli.command(name="migrate")
@click.option(
    "--config-export",
    required=True,
    help="Path to the source Odoo connection config.",
)
@click.option(
    "--config-import",
    required=True,
    help="Path to the destination Odoo connection config.",
)
@click.option("--model", required=True, help="The Odoo model to migrate.")
@click.option(
    "--domain", default="[]", help="Domain filter to select records for export."
)
@click.option(
    "--fields", required=True, help="Comma-separated list of fields to migrate."
)
@click.option(
    "--mapping",
    default=None,
    help="A dictionary string defining the transformation mapping.",
)
@click.option(
    "--export-worker",
    default=1,
    type=int,
    help="Number of workers for the export phase.",
)
@click.option(
    "--export-batch-size",
    default=2000,
    type=int,
    help="Batch size for the export phase.",
)
@click.option(
    "--import-worker",
    default=1,
    type=int,
    help="Number of workers for the import phase.",
)
@click.option(
    "--import-batch-size",
    default=200,
    type=int,
    help="Batch size for the import phase.",
)
def migrate_cmd(**kwargs: Any) -> None:
    """Performs a direct server-to-server data migration."""
    if kwargs.get("mapping"):
        try:
            parsed_mapping = ast.literal_eval(kwargs["mapping"])
            if not isinstance(parsed_mapping, dict):
                raise TypeError("Mapping must be a dictionary.")
            kwargs["mapping"] = parsed_mapping
        except (ValueError, TypeError, SyntaxError) as e:
            print(
                "Error: Invalid mapping provided. "
                f"Must be a valid Python dictionary string. Error: {e}"
            )
            return
    migration_ok = run_migration(**kwargs)
    # Exit non-zero when any record failed so the migration failure is visible to
    # callers/CI instead of being masked by a success exit code.
    if not migration_ok:
        raise SystemExit(1)


# --- Review Command ---
@cli.command(name="review")
@click.argument("fail_file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--out",
    "out_dir",
    default=None,
    help="Directory for the review artifacts. Defaults to a 'review' directory "
    "next to the fail file.",
)
@click.option("-s", "--sep", "separator", default=";", help="CSV separator character.")
@click.option("--encoding", default="utf-8", help="Encoding of the fail file.")
def review_cmd(
    fail_file: str, out_dir: str | None, separator: str, encoding: str
) -> None:
    """Turn a fail file into a reviewable review/ directory (#299).

    Sorts the failed rows by *who decides* and, per bucket, writes a grouped
    summary (one row per distinct problem, human-sized) beside the detail rows,
    plus a ``buckets.json`` manifest. A read-only, post-hoc report: it reads the
    fail file and writes nothing back to Odoo. Deterministic, so re-running the
    same migration reproduces the same group ids.
    """
    from rich.console import Console
    from rich.table import Table

    from .lib import review
    from .lib.core import InputError
    from .lib.internal.ui import _show_error_panel

    if out_dir is None:
        out_dir = os.path.join(os.path.dirname(fail_file) or ".", "review")

    try:
        reports = review.write_review(fail_file, out_dir, separator, encoding)
    except InputError as exc:
        _show_error_panel("Review failed", str(exc))
        raise SystemExit(1) from exc
    console = Console(stderr=True)
    if not reports:
        console.print(
            f"[yellow]review[/yellow]: no failed rows found in {fail_file}; "
            "nothing to review."
        )
        return

    table = Table(title=f"review — {out_dir}")
    table.add_column("bucket")
    table.add_column("owner")
    table.add_column("rows", justify="right")
    table.add_column("groups", justify="right")
    for report in reports:
        table.add_row(
            report.title, report.owner, str(report.row_count), str(report.group_count)
        )
    console.print(table)
    console.print(f"[dim]manifest: {os.path.join(out_dir, 'buckets.json')}[/dim]")


if __name__ == "__main__":
    cli()
