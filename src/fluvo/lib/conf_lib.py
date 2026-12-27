"""Config File Handler.

This module handles creating Odoo connections from configuration,
supporting both file-based and dictionary-based setups.

Supported protocols (via odoolib):
- xmlrpc / xmlrpcs: XML-RPC (default, compatible with all Odoo versions)
- jsonrpc / jsonrpcs: JSON-RPC (recommended for Odoo 10+, ~30% faster)
- json2 / json2s: JSON-2 API (Odoo 19+, requires API key instead of password)
"""

import configparser
from typing import Any

import odoolib

from ..logging_config import log
from . import rpc_transport

# Replace odoo-client-lib's per-call httpx.post transport with a pooled client
# (one SSL context, keep-alive, generous timeout). Critical for large imports.
rpc_transport.install()

_connection_cache: dict[str, Any] = {}

# Parameters odoolib.get_connection() accepts. odoolib's parameter set is stable
# and well-defined, so we keep it explicit rather than inspecting the signature:
# some odoolib versions capture database/login/password via **kwargs, where dynamic
# inspection would *drop* those core keys and silently break the connection (#194).
# Used to ignore unknown [Connection] keys instead of crashing on them.
_ODOOLIB_PARAMS = frozenset(
    {"hostname", "protocol", "port", "database", "login", "password", "user_id"}
)


def _apply_api_key_alias(config_dict: dict[str, Any]) -> None:
    """Route an `api_key` entry to odoolib's `password` field, in place.

    Odoo 19 / json2 authenticates with an API key, which odoolib still carries
    in the `password` field — so a user who (reasonably) writes ``api_key = ...``
    in the connection would otherwise have it silently ignored and then hit a
    bare 401 that looks like missing rights. An explicit `password` wins.

    Args:
        config_dict: The connection config, mutated in place: ``api_key`` is
            removed and, when it is the only credential, copied to ``password``.
    """
    api_key = config_dict.pop("api_key", None)
    if not api_key:
        return
    existing = config_dict.get("password")
    if existing and existing != api_key:
        log.warning(
            "Both 'password' and 'api_key' are set in the connection config; "
            "using 'password' and ignoring 'api_key'."
        )
    else:
        config_dict["password"] = api_key


def get_connection_from_dict(config_dict: dict[str, Any]) -> Any:
    """Establishes a connection to Odoo from a dictionary.

    Args:
        config_dict: A dictionary with connection details.
            Required: hostname, database, login, password (or api_key, an alias
                for password — Odoo 19 / json2 authenticates with an API key)
            Optional: port, protocol (xmlrpc|jsonrpc|json2), uid

    Returns:
        An initialized and connected Odoo client object.
    """
    try:
        # Work on a copy so we never mutate the caller's dict (we pop/convert keys).
        config_dict = dict(config_dict)

        # Handle special _config_file key for protocol override
        config_file = config_dict.pop("_config_file", None)
        if config_file:
            # Load base config from file and merge with overrides
            file_config = _read_config_file(config_file)
            # Overrides from dict take precedence
            file_config.update(config_dict)
            config_dict = file_config

        _apply_api_key_alias(config_dict)

        # Explicitly check for required keys before proceeding.
        required_keys = ["hostname", "database", "login", "password"]
        for key in required_keys:
            if key not in config_dict:
                hint = " (or 'api_key')" if key == "password" else ""
                raise KeyError(f"Required key '{key}'{hint} not found in config dict.")

        # Ensure port and uid are integers if they exist
        if "port" in config_dict:
            config_dict["port"] = int(config_dict["port"])
        if "uid" in config_dict:
            # The OdooClient expects the user ID as 'user_id'
            config_dict["user_id"] = int(config_dict.pop("uid"))

        # Per-host User-Agent override (#193): WAFs such as Cloudflare challenge
        # the default client UA on the json2 endpoint. Registered per-host on the
        # pooled transport, not passed to odoolib.
        user_agent = config_dict.pop("user_agent", None)
        hostname = config_dict.get("hostname")
        if user_agent and hostname:
            rpc_transport.set_user_agent(str(hostname), str(user_agent))

        # Log protocol being used
        protocol = config_dict.get("protocol", "xmlrpc")
        log.info(
            f"Connecting to Odoo server at {config_dict.get('hostname')} "
            f"using {protocol} protocol..."
        )

        # odoolib.get_connection() raises TypeError on any unknown kwarg (#194).
        # Connection files naturally accumulate extra keys (inline notes, old
        # credentials kept for reference, settings for other tooling); keep only
        # the parameters odoolib accepts and ignore the rest.
        ignored = sorted(k for k in config_dict if k not in _ODOOLIB_PARAMS)
        if ignored:
            log.debug(f"Ignoring non-connection config keys: {ignored}")
        clean = {k: v for k, v in config_dict.items() if k in _ODOOLIB_PARAMS}

        # Use odoo-client-lib to establish the connection
        connection = odoolib.get_connection(**clean)
        return connection

    except (KeyError, ValueError) as e:
        log.error(f"Connection config dict is missing a key or has a bad value: {e}")
        raise
    except Exception as e:
        log.error(f"An unexpected error occurred while connecting to Odoo: {e}")
        raise


def _read_config_file(config_file: str) -> dict[str, Any]:
    """Reads a config file and returns its contents as a dictionary.

    Args:
        config_file: The path to the connection.conf file.

    Returns:
        A dictionary with the connection details from the file.
    """
    config = configparser.ConfigParser()
    if not config.read(config_file):
        log.error(f"Configuration file not found or is empty: {config_file}")
        raise FileNotFoundError(f"Configuration file not found: {config_file}")

    return dict(config["Connection"])


def get_server_workers(config: str | dict[str, Any]) -> int | None:
    """Read the optional ``server_workers`` hint from a connection config.

    This is a Fluvo-only hint (how many worker processes the Odoo server runs),
    not an odoolib connection parameter, so it is ignored when opening the
    connection; it lets the importer warn when ``--worker`` is set higher than
    the server can serve. It lives in the ``[Connection]`` section of a config
    file, or as a key of an inline config dict.

    Args:
        config: The connection config file path, or a resolved config dict.

    Returns:
        int | None: The positive worker count, or None when the hint is absent,
        empty or not a positive integer (a bad value is ignored, not fatal).
    """
    try:
        if isinstance(config, dict):
            raw = config.get("server_workers")
            # A --protocol override wraps the path as {"_config_file": path,
            # "protocol": ...} without copying the hint, so fall back to the file.
            if raw in (None, "") and config.get("_config_file"):
                return get_server_workers(str(config["_config_file"]))
        else:
            section = configparser.ConfigParser()
            if not section.read(config):
                return None
            raw = section["Connection"].get("server_workers")
    except (configparser.Error, KeyError):
        return None
    if raw in (None, ""):
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        log.warning(
            f"Ignoring non-integer 'server_workers' in the connection: {raw!r}."
        )
        return None
    return value if value > 0 else None


def get_connection_from_config(config_file: str | dict[str, Any]) -> Any:
    """Reads a config file and returns an Odoo connection.

    It caches connections based on the file path to reuse them. An already
    resolved config dict (an inline registry entry, #434) is accepted too and
    handed to :func:`get_connection_from_dict`, so every command can take a
    ``--connection <key>`` without each call site branching on the type.

    Args:
        config_file: The path to the connection.conf file, or a config dict.

    Returns:
        An initialized and connected Odoo client object.

    Raises:
        FileNotFoundError: If the file is missing or empty.
    """
    if isinstance(config_file, dict):
        return get_connection_from_dict(config_file)
    if config_file in _connection_cache:
        log.debug(f"Reusing cached connection for {config_file}")
        return _connection_cache[config_file]

    config = configparser.ConfigParser()
    if not config.read(config_file):
        log.error(f"Configuration file not found or is empty: {config_file}")
        raise FileNotFoundError(f"Configuration file not found: {config_file}")

    conn_details: dict[str, Any] = dict(config["Connection"])

    # The core logic is now in get_connection_from_dict
    connection = get_connection_from_dict(conn_details)

    _connection_cache[config_file] = connection
    return connection
