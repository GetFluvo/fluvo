"""This module contains common, reusable functions for interacting with Odoo."""

from typing import Any

import polars as pl
from polars import DataType

from ..logging_config import log

# Mapping of Odoo field types to Polars dtypes.
# We default to String for any complex or unknown types to ensure safe parsing.
ODOO_TO_POLARS_MAP: dict[str, type[DataType]] = {
    "boolean": pl.Boolean,
    "integer": pl.Int64,
    "float": pl.Float64,
    "decimal": pl.Float64,
    "char": pl.String,
    "text": pl.String,
    "html": pl.String,
    "selection": pl.String,
    "monetary": pl.Float64,
    "date": pl.String,  # Keep as string - Polars cast fails on Odoo date format
    "datetime": pl.String,  # Keep as string - Polars cast fails on Odoo datetime format
    "many2one": pl.String,
    "many2many": pl.String,
    "one2many": pl.String,
    "many2one_reference": pl.Int64,
    "binary": pl.String,
    "json": pl.String,
    "properties": pl.String,
    "properties_defenition": pl.String,
    "reference": pl.String,
}


def get_odoo_version(connection: Any) -> int:
    """Detects the major Odoo version from the server.

    This is useful for running version-specific logic.

    Args:
        connection: An active connection object to Odoo.

    Returns:
        The integer of the major Odoo version (e.g., 16, 17).
        Returns 14 as a fallback for legacy mode if detection fails.
    """
    try:
        ir_module = connection.get_model("ir.module.module")
        # The 'base' module version accurately reflects the core Odoo version.
        # Pass domain/fields as keywords, not positionally: the Odoo 19 ``json2``
        # connector introspects positional calls via a ``GET /doc-bearer/`` request
        # that a Cloudflare-fronted Odoo challenges (#213); keyword calls skip that
        # path and POST straight to the RPC endpoint. Version detection runs on every
        # connection, so keep it kwargs-only.
        base_module_data = ir_module.search_read(
            domain=[("name", "=", "base")], fields=["latest_version"], limit=1
        )
        if not base_module_data:
            raise Exception("Could not find the 'base' module.")

        # Version is usually formatted like "17.0.1.0.0"
        version_string = base_module_data[0]["latest_version"]
        major_version = int(version_string.split(".")[0])
        log.info(f"✅ Detected Odoo version: {major_version}")
        return major_version
    except Exception as e:
        log.warning(
            f"Could not detect Odoo version: {e}. Defaulting to legacy mode (<15)."
        )
        return 14


def current_uid(connection: Any) -> int:
    """Return the connected user's database id, across RPC protocols.

    The XML-RPC / JSON-RPC connection classes set ``user_id`` at login, but the
    Odoo 19 ``json2`` / ``json2s`` bearer connection does not — it authenticates
    with an API key and has no login step, so it carries no ``user_id`` attribute.
    For those, ask the server: ``res.users.context_get()`` returns the current
    ``uid`` on every version 16-20. The call takes no positional arguments, so it
    avoids the ``json2`` positional-introspection path that a Cloudflare-fronted
    Odoo challenges (see :func:`get_odoo_version`).

    Args:
        connection: An active Odoo connection object.

    Returns:
        int: The connecting user's ``res.users`` id.

    Raises:
        RuntimeError: If the user id cannot be determined.
    """
    uid = getattr(connection, "user_id", None)
    if uid:
        return int(uid)
    context = connection.get_model("res.users").context_get()
    uid = context.get("uid") if isinstance(context, dict) else None
    if not uid:
        raise RuntimeError(
            "Could not determine the connected user id (uid); the connection "
            "exposes no 'user_id' and res.users.context_get() returned none."
        )
    return int(uid)


def user_company_ids(connection: Any) -> list[int]:
    """Return the connecting user's allowed company ids (``res.users.company_ids``).

    Works across RPC protocols by resolving the uid with :func:`current_uid`
    first. Fields/domain are passed as keywords (the ``json2`` connector
    challenges positional calls behind Cloudflare, see :func:`get_odoo_version`).

    Args:
        connection: An active Odoo connection object.

    Returns:
        list[int]: The user's company ids, in Odoo's order; empty if none.
        Propagates :class:`RuntimeError` from :func:`current_uid` if the uid
        cannot be determined.
    """
    uid = current_uid(connection)
    rows = connection.get_model("res.users").search_read(
        domain=[("id", "=", uid)], fields=["company_ids"], limit=1
    )
    if not rows:
        return []
    return [int(c) for c in (rows[0].get("company_ids") or [])]


def build_polars_schema(connection: Any, model: str) -> dict[str, type[pl.DataType]]:
    """Builds a Polars schema by querying an Odoo model's fields.

    This function connects to Odoo, retrieves field definitions, and maps
    Odoo field types to their corresponding Polars dtypes. This avoids
    Polars' type inference errors during CSV reading.

    Args:
        connection: An active connection object to Odoo.
        model: The name of the Odoo model (e.g., 'res.partner').

    Returns:
        A dictionary suitable for Polars' 'schema_overrides' argument.
    """
    log.info(f"Building Polars schema from Odoo model: '{model}'")

    try:
        odoo_fields = connection.get_model(model).fields_get()
        schema_overrides: dict[str, type[DataType]] = {}
        for field_name, properties in odoo_fields.items():
            odoo_type = properties.get("type")
            # Use the mapping; fall back to pl.String if type is not in our map
            polars_type = ODOO_TO_POLARS_MAP.get(odoo_type, pl.String)
            schema_overrides[str(field_name)] = polars_type

        log.info("✅ Successfully built schema for Polars.")
        return schema_overrides

    except Exception as e:
        log.error(f"Could not build schema from Odoo: {e}. Returning empty schema.")
        return {}
