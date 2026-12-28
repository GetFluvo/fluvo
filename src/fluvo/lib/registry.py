"""Named connection registry: pick a connection by key, not a raw file (#363).

Today every command is handed a connection *file*. A registry lets a project
name its connections once, in a ``fluvo-connections.toml`` that is safe to commit
because it holds **no secrets** — an inline entry references an environment
variable by name (``password_env``), never an inline password. A run then selects
one with ``--connection <key>``.

The file is opt-in and versioned (``schema = 1``): nothing changes for a run that
keeps passing ``--connection-file``. Discovery is deliberately shallow — an
explicit ``--registry`` path, then ``$FLUVO_REGISTRY``, then
``./fluvo-connections.toml`` in the current directory — with **no** home- or
parent-directory search, so a stray file can never silently point a run at the
wrong database.

A project that already has a ``pyproject.toml`` can keep the registry there
instead, under ``[tool.fluvo]`` (same schema, one file less to maintain)::

    [tool.fluvo]
    schema = 1

    [tool.fluvo.connections.test]
    file = "conf/test.conf"

It is found only in the current directory, after ``./fluvo-connections.toml``.
Defining connections in both is an error rather than a silent precedence.

Example::

    schema = 1

    [connections.test]
    file = "conf/test.conf"            # a legacy connection file, reused as-is

    [connections.prod]
    hostname = "erp.example.com"
    database = "prod"
    login = "migration@example.com"
    port = 443
    protocol = "jsonrpcs"
    password_env = "FLUVO_PROD_PASSWORD"   # a reference; the secret stays in the env

Instead of ``*_env``, ``password_cmd`` / ``api_key_cmd`` give an argv that
prints the secret (#443), run without a shell, only for the connections a
command uses. That lets one run reach two environments whose secrets a
manager injects one environment at a time.
"""

import configparser
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from .core import ConnectError, InputError

if sys.version_info >= (3, 11):
    import tomllib
else:  # Python 3.10 has no stdlib tomllib; the tomli backport is pinned for it.
    import tomli as tomllib

REGISTRY_SCHEMA = 1
DEFAULT_REGISTRY_FILENAME = "fluvo-connections.toml"
PYPROJECT_FILENAME = "pyproject.toml"

# Keys an inline entry may carry. A secret is referenced by *_env (the name of an
# environment variable), never inlined.
_INLINE_OPTIONAL = {"port", "protocol", "user_agent", "server_workers"}
_INLINE_REQUIRED = {"hostname", "database", "login"}
_SECRET_ENV_KEYS = {"password_env", "api_key_env"}
# An argv list that prints the secret: one fetch per connection, for runs that
# address two environments whose secrets a manager injects one at a time (#443).
_SECRET_CMD_KEYS = {"password_cmd", "api_key_cmd"}
_SECRET_REF_KEYS = _SECRET_ENV_KEYS | _SECRET_CMD_KEYS
SECRET_CMD_TIMEOUT = 120  # seconds; long enough for an interactive unlock
# One fetch per command per process: resolving a connection twice in one run
# must not prompt twice. Lives only as long as the process.
_SECRET_CACHE: dict[tuple[str, ...], str] = {}
_INLINE_KEYS = _INLINE_REQUIRED | _INLINE_OPTIONAL | _SECRET_REF_KEYS
# A literal secret must never appear in a committed registry.
_FORBIDDEN_INLINE = {"password", "api_key"}


def _load_toml(path: str) -> dict[str, Any]:
    """Parse a TOML file, using stdlib ``tomllib`` or the ``tomli`` backport.

    Args:
        path: The registry file path.

    Returns:
        dict[str, Any]: The parsed document.

    Raises:
        InputError: If the file cannot be read or is not valid TOML.
    """
    try:
        with open(path, "rb") as handle:
            # A typed local keeps both targets happy: tomli.load is Any on 3.10
            # (so no "Returning Any"), tomllib.load is dict on 3.11+ (so no
            # "redundant cast").
            data: dict[str, Any] = tomllib.load(handle)
            return data
    except OSError as exc:
        raise InputError(f"could not read connection registry '{path}': {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise InputError(
            f"invalid TOML in connection registry '{path}': {exc}"
        ) from exc


def _is_pyproject(path: str) -> bool:
    """Tell whether a registry path is a ``pyproject.toml``.

    Args:
        path: The registry file path.

    Returns:
        bool: True when the registry lives under ``[tool.fluvo]`` in that file.
    """
    return Path(path).name == PYPROJECT_FILENAME


def _registry_document(path: str) -> dict[str, Any]:
    """Load the registry tables from a standalone file or a ``pyproject.toml``.

    Args:
        path: The registry file path.

    Returns:
        dict[str, Any]: The document holding ``schema`` and ``connections``: the
        whole file, or its ``[tool.fluvo]`` table for a ``pyproject.toml``
        (empty when that table is absent).
    """
    doc = _load_toml(path)
    if not _is_pyproject(path):
        return doc
    tool = doc.get("tool")
    section = tool.get("fluvo") if isinstance(tool, dict) else None
    return section if isinstance(section, dict) else {}


def discover_registry(explicit: str | None) -> str | None:
    """Find the registry file to use, by shallow, explicit precedence.

    Args:
        explicit: The path given with ``--registry``, if any.

    Returns:
        str | None: ``explicit`` if given, else ``$FLUVO_REGISTRY`` if set, else
        ``./fluvo-connections.toml`` if it exists, else ``./pyproject.toml`` if
        it defines ``[tool.fluvo.connections]``, else ``None``.

    Raises:
        InputError: If the current directory defines connections both in
            ``fluvo-connections.toml`` and in ``pyproject.toml``.
    """
    if explicit:
        return explicit
    env = os.environ.get("FLUVO_REGISTRY")
    if env:
        return env
    default = Path.cwd() / DEFAULT_REGISTRY_FILENAME
    pyproject = Path.cwd() / PYPROJECT_FILENAME
    in_pyproject = pyproject.is_file() and "connections" in _registry_document(
        str(pyproject)
    )
    if default.is_file() and in_pyproject:
        raise InputError(
            f"connections are defined in both '{DEFAULT_REGISTRY_FILENAME}' and "
            f"'{PYPROJECT_FILENAME}' ([tool.fluvo.connections]). Keep one, or "
            "choose explicitly with --registry."
        )
    if default.is_file():
        return str(default)
    return str(pyproject) if in_pyproject else None


def _secret_argv(key: str, ref_key: str, entry: dict[str, Any]) -> list[str]:
    """Validate a ``*_cmd`` value: a non-empty list of strings.

    Args:
        key: The connection key.
        ref_key: ``password_cmd`` or ``api_key_cmd``.
        entry: The ``[connections.<key>]`` table.

    Returns:
        list[str]: The argv.

    Raises:
        InputError: When the value is not a non-empty list of strings. A plain
            string is refused on purpose: it would need a shell to split.
    """
    argv = entry[ref_key]
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) and a for a in argv)
    ):
        raise InputError(
            f"connection '{key}': `{ref_key}` must be a list of strings (an argv, "
            'e.g. ["pass", "show", "odoo/prod"]); it is never run through a shell.'
        )
    return argv


def _run_secret_cmd(key: str, ref_key: str, argv: list[str]) -> str:
    """Run a ``*_cmd`` argv and return its trimmed stdout as the secret (#443).

    stdin and stderr stay on the terminal so a manager can prompt for an
    unlock. The output is never included in an error message.

    Args:
        key: The connection key.
        ref_key: ``password_cmd`` or ``api_key_cmd``.
        argv: The command to run.

    Returns:
        str: The secret.

    Raises:
        ConnectError: On a missing executable, a timeout, a non-zero exit or
            empty output, before any network call is made.
    """
    cached = _SECRET_CACHE.get(tuple(argv))
    if cached:
        return cached
    where = f"connection '{key}': `{ref_key}` ({argv[0]})"
    try:
        done = subprocess.run(  # noqa: S603 - argv from the registry, no shell
            argv,
            stdout=subprocess.PIPE,
            text=True,
            timeout=SECRET_CMD_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ConnectError(f"{where}: command not found.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ConnectError(f"{where}: no answer within {SECRET_CMD_TIMEOUT}s.") from exc
    except OSError as exc:
        raise ConnectError(f"{where}: could not run ({exc.strerror}).") from exc
    if done.returncode != 0:
        raise ConnectError(f"{where}: exited with status {done.returncode}.")
    secret = (done.stdout or "").strip()
    if not secret:
        raise ConnectError(f"{where}: printed nothing.")
    _SECRET_CACHE[tuple(argv)] = secret
    return secret


def _resolve_inline(key: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Resolve an inline connection entry into a connection dict.

    Args:
        key: The connection key (used as the fail-file environment name).
        entry: The ``[connections.<key>]`` table.

    Returns:
        dict[str, Any]: A config dict for ``get_connection_from_dict`` with the
        secret resolved from its environment variable and ``_env_name`` set.

    Raises:
        InputError: On a forbidden inline secret, a missing required field, the
            wrong number of secret references, or an unknown key.
        ConnectError: If the referenced environment variable is unset or empty,
            or the ``*_cmd`` command fails.
    """
    forbidden = _FORBIDDEN_INLINE & set(entry)
    if forbidden:
        raise InputError(
            f"connection '{key}': a literal {sorted(forbidden)[0]!r} is not allowed "
            "in the registry; reference an environment variable with "
            "`password_env` / `api_key_env` instead."
        )
    unknown = set(entry) - _INLINE_KEYS
    if unknown:
        raise InputError(f"connection '{key}': unknown key '{sorted(unknown)[0]}'.")
    missing = _INLINE_REQUIRED - set(entry)
    if missing:
        raise InputError(
            f"connection '{key}': missing required field(s) {sorted(missing)}."
        )
    secret_refs = _SECRET_REF_KEYS & set(entry)
    if len(secret_refs) != 1:
        raise InputError(
            f"connection '{key}': needs exactly one of `password_env`, "
            f"`api_key_env`, `password_cmd` or `api_key_cmd`, got "
            f"{sorted(secret_refs)}."
        )

    config: dict[str, Any] = {
        k: entry[k] for k in (_INLINE_REQUIRED | _INLINE_OPTIONAL) & set(entry)
    }
    ref_key = secret_refs.pop()
    if ref_key in _SECRET_CMD_KEYS:
        secret = _run_secret_cmd(key, ref_key, _secret_argv(key, ref_key, entry))
    else:
        env_var = str(entry[ref_key])
        secret = os.environ.get(env_var) or ""
        if not secret:
            raise ConnectError(
                f"connection '{key}': environment variable '{env_var}' "
                f"(from `{ref_key}`) is unset or empty."
            )
    # Both password and api_key map to odoolib's password field downstream.
    config["password"] = secret
    # The fail-file environment directory follows the connection key, not a file.
    config["_env_name"] = key
    return config


def resolve_connection(key: str, registry_path: str) -> str | dict[str, Any]:
    """Resolve a connection key against a registry into a usable config.

    Args:
        key: The connection key requested with ``--connection``.
        registry_path: The registry file to read.

    Returns:
        str | dict[str, Any]: A connection-file path (for a ``file =`` entry) or a
        connection dict (for an inline entry), ready for the existing connection
        helpers. An inline entry's secret is resolved by :func:`_resolve_inline`,
        which raises ``ConnectError`` if the referenced environment variable is
        unset.

    Raises:
        InputError: On a bad schema, an unknown key, or an entry that mixes
            ``file`` with inline fields.
    """
    connections = _registry_connections(registry_path)
    entry = connections.get(key)
    if not isinstance(entry, dict):
        raise InputError(
            f"connection '{key}' is not defined in '{registry_path}'. "
            f"Defined: {sorted(connections)}."
        )
    if "file" in entry:
        if set(entry) != {"file"}:
            raise InputError(
                f"connection '{key}': `file` cannot be combined with inline "
                f"fields {sorted(set(entry) - {'file'})}."
            )
        return str(entry["file"])
    return _resolve_inline(key, entry)


def fail_file_env_hint(key: str, registry_path: str) -> str | dict[str, Any]:
    """Name the fail-file environment for a key without resolving its secret.

    :func:`resolve_connection` resolves an inline entry's secret (running a
    ``*_cmd`` or requiring a ``*_env``). Naming the fail-file directory must not
    trigger that side effect, so this returns only what the directory needs: the
    connection file's path for a ``file =`` entry (the env follows its stem, as a
    real run does), or ``{"_env_name": key}`` for an inline entry (the env is the
    key). Any problem reading the registry falls back to the key.

    Args:
        key: The connection key given with ``connection:`` in a flow step.
        registry_path: The registry file to read.

    Returns:
        str | dict[str, Any]: A connection-file path, or ``{"_env_name": key}``.
    """
    try:
        connections = _registry_connections(registry_path)
        entry = connections.get(key)
    except (InputError, OSError):
        return {"_env_name": key}
    if isinstance(entry, dict) and set(entry) == {"file"}:
        return str(entry["file"])
    return {"_env_name": key}


def _registry_connections(registry_path: str) -> dict[str, Any]:
    """The validated ``connections`` table of a registry.

    Args:
        registry_path: The registry file to read.

    Returns:
        dict[str, Any]: Key -> entry table.

    Raises:
        InputError: On a bad schema or a missing ``connections`` table.
    """
    doc = _registry_document(registry_path)
    schema = doc.get("schema")
    if schema != REGISTRY_SCHEMA:
        raise InputError(
            f"connection registry '{registry_path}': `schema` must be "
            f"{REGISTRY_SCHEMA}, got {schema!r}."
        )
    connections = doc.get("connections")
    if not isinstance(connections, dict):
        raise InputError(
            f"connection registry '{registry_path}': a `[connections.<key>]` "
            "table is required (`[tool.fluvo.connections.<key>]` in a "
            "pyproject.toml)."
        )
    return connections


_DESCRIBED = ("hostname", "port", "database", "protocol", "login")


def _describe_file_entry(entry: dict[str, Any], out: dict[str, Any]) -> None:
    """Fill a description from a ``file =`` entry's connection file.

    Args:
        entry: The ``[connections.<key>]`` table.
        out: The description to fill in place; its ``source`` gains ``file``.
    """
    path = Path(str(entry["file"]))
    out["source"]["file"] = str(path.resolve())
    if set(entry) != {"file"}:
        out["error"] = "`file` cannot be combined with inline fields"
        return
    parser = configparser.ConfigParser()
    if not parser.read(path) or "Connection" not in parser:
        out["error"] = f"connection file not found or has no [Connection]: {path}"
        return
    conf = parser["Connection"]
    for name in _DESCRIBED:
        out[name] = conf.get(name)
    out["login"] = out["login"] or conf.get("username")
    out["secret_set"] = bool(conf.get("password") or conf.get("api_key"))


def _describe_inline_entry(entry: dict[str, Any], out: dict[str, Any]) -> None:
    """Fill a description from an inline entry, naming its secret reference.

    Args:
        entry: The ``[connections.<key>]`` table.
        out: The description to fill in place.
    """
    for name in _DESCRIBED:
        out[name] = entry.get(name)
    refs = sorted(_SECRET_REF_KEYS & set(entry))
    if refs and refs[0] in _SECRET_CMD_KEYS:
        # Never run here: describing must not fetch a secret or prompt.
        out["secret_cmd"] = entry[refs[0]]
        out["secret_set"] = None
    elif refs:
        env_var = str(entry[refs[0]])
        out["secret_env"] = env_var
        out["secret_set"] = bool(os.environ.get(env_var))
    problems = []
    if _FORBIDDEN_INLINE & set(entry):
        problems.append("a literal secret is not allowed in the registry")
    if set(entry) - _INLINE_KEYS:
        problems.append(f"unknown key(s) {sorted(set(entry) - _INLINE_KEYS)}")
    if _INLINE_REQUIRED - set(entry):
        problems.append(f"missing {sorted(_INLINE_REQUIRED - set(entry))}")
    if len(refs) != 1:
        problems.append(
            "needs exactly one of `password_env`, `api_key_env`, `password_cmd` "
            "or `api_key_cmd`"
        )
    if problems:
        out["error"] = "; ".join(problems)


def _describe_entry(key: str, entry: Any, registry_path: str) -> dict[str, Any]:
    """Describe one registry entry without resolving or returning any secret.

    Args:
        key: The connection key.
        entry: Its ``[connections.<key>]`` table.
        registry_path: The registry file, reported as the source.

    Returns:
        dict[str, Any]: ``key``, the connection fields, ``source`` and either
        the secret reference's name and whether it is set, or an ``error``.
    """
    out: dict[str, Any] = {"key": key, **dict.fromkeys(_DESCRIBED)}
    out["source"] = {"registry": str(Path(registry_path).resolve()), "key": key}
    if not isinstance(entry, dict):
        out["error"] = "not a table"
    elif "file" in entry:
        _describe_file_entry(entry, out)
    else:
        _describe_inline_entry(entry, out)
    if isinstance(out["port"], str) and out["port"].isdigit():
        out["port"] = int(out["port"])
    return out


def describe_connections(registry_path: str) -> list[dict[str, Any]]:
    """Describe every connection in a registry, never returning a secret (#437).

    Nothing here depends on the current directory's git branch: a project that
    keeps one registry per environment branch carries every environment's key
    in each copy, and any branch can address any environment by key.

    Args:
        registry_path: The registry file to read.

    Returns:
        list[dict[str, Any]]: One description per key, in file order. A
        malformed entry carries an ``error`` instead of failing the listing.
    """
    connections = _registry_connections(registry_path)
    return [_describe_entry(k, v, registry_path) for k, v in connections.items()]


def describe_connection(key: str, registry_path: str) -> dict[str, Any]:
    """Describe one connection, never returning a secret (#437).

    Args:
        key: The connection key.
        registry_path: The registry file to read.

    Returns:
        dict[str, Any]: The description, as in :func:`describe_connections`.

    Raises:
        InputError: If the key is not defined.
    """
    connections = _registry_connections(registry_path)
    if key not in connections:
        raise InputError(
            f"connection '{key}' is not defined in '{registry_path}'. "
            f"Defined: {sorted(connections)}."
        )
    return _describe_entry(key, connections[key], registry_path)
