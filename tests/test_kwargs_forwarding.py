"""Guard against a command forwarding an unknown kwarg to its ``run_*`` worker.

A click command that gathers its options into ``**kwargs`` and then calls
``run_worker(**kwargs)`` breaks the instant someone adds an option that the
worker does not accept and the command forgets to pop it: *every* invocation
then dies with ``run_worker() got an unexpected keyword argument '...'`` before
any work happens. ``#518``'s ``--fail-on-partial`` did exactly that to
``fluvo import`` -- the option stayed in ``kwargs`` and ``run_import`` has no
such parameter, so every ``fluvo import`` aborted. The existing unit tests
missed it because they ``@patch`` ``run_import`` with a permissive mock that
swallows any keyword.

Two kinds of test guard against it here:

* a runtime test that drives ``fluvo import`` up to the *real* ``run_import``
  (never mocked, so Python binds ``**kwargs`` against its real signature) and
  stops it at the first network boundary; and
* a static test that, for every ``**kwargs``-forwarding command, checks that no
  option survives into the worker call without being a real worker parameter.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from typing import Any

import pytest
from click.testing import CliRunner

import fluvo.lib.conf_lib as conf_lib
from fluvo import __main__
from fluvo.converter import run_path_to_image, run_url_to_image
from fluvo.exporter import run_export
from fluvo.importer import run_import
from fluvo.migrator import run_migration
from fluvo.workflow_runner import run_invoice_v9_workflow
from fluvo.writer import run_write


class _StopBeforeNetworkError(Exception):
    """Raised in place of the first connection so a command stops early.

    Reaching this proves the worker was entered -- i.e. ``**kwargs`` bound
    cleanly against its real signature -- without needing a live Odoo.
    """


@pytest.fixture
def runner() -> CliRunner:
    """A click test runner."""
    return CliRunner()


@pytest.fixture
def stop_at_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the first connection attempt raise :class:`_StopBeforeNetworkError`.

    ``run_import`` reaches ``conf_lib.get_server_workers(config)`` before it
    touches the file or the network, so patching it stops a clean run right
    after argument binding -- the worker itself is never mocked.
    """

    def _stop(*_args: Any, **_kwargs: Any) -> Any:
        raise _StopBeforeNetworkError

    for name in (
        "get_server_workers",
        "get_connection_from_config",
        "get_connection_from_dict",
    ):
        monkeypatch.setattr(conf_lib, name, _stop)


def _assert_no_unexpected_kwarg(exc: BaseException | None) -> None:
    """Fail if ``exc`` is the "unexpected keyword argument" regression."""
    if isinstance(exc, TypeError) and "unexpected keyword argument" in str(exc):
        raise AssertionError(
            f"a command forwarded an unknown kwarg to its worker: {exc}"
        )


@pytest.mark.parametrize("extra", [[], ["--fail-on-partial"]])
def test_import_forwards_only_accepted_kwargs(
    runner: CliRunner, stop_at_network: None, extra: list[str]
) -> None:
    """``fluvo import`` must pass only real ``run_import`` kwargs.

    With the real ``run_import`` in place, an option left in ``kwargs`` that the
    function does not accept raises ``TypeError: unexpected keyword argument``
    at the call site -- before the patched network boundary. A clean forward
    instead reaches :class:`_StopBeforeNetworkError`. ``--fail-on-partial`` is the
    exact option #518 failed to pop; the no-flag case guards the base path
    (the option defaults into ``kwargs`` whether or not it is passed).
    """
    with runner.isolated_filesystem():
        with open("conn.conf", "w") as f:
            f.write("[Connection]")
        result = runner.invoke(
            __main__.cli,
            [
                "import",
                "--connection-file",
                "conn.conf",
                "--file",
                "my.csv",
                "--model",
                "res.partner",
                *extra,
            ],
        )
    _assert_no_unexpected_kwarg(result.exception)
    assert isinstance(result.exception, _StopBeforeNetworkError), (
        "expected to reach the real run_import body (stopped at the network "
        f"boundary), got: {result.exception!r}"
    )


# Each command that collects its options into **kwargs and forwards them to a
# worker: (click command path, the worker it calls as worker(**kwargs)). A path
# with a space is a subcommand under a group ("workflow invoice-v9").
_FORWARDING_COMMANDS: list[tuple[str, Callable[..., Any]]] = [
    ("import", run_import),
    ("write", run_write),
    ("export", run_export),
    ("migrate", run_migration),
    ("workflow invoice-v9", run_invoice_v9_workflow),
    ("path-to-image", run_path_to_image),
    ("url-to-image", run_url_to_image),
]


def _resolve_command(path: str) -> Any:
    """Walk ``cli`` down a space-separated command path to the leaf command."""
    node: Any = __main__.cli
    for part in path.split():
        node = node.commands[part]
    return node


@pytest.mark.parametrize("command_path,worker", _FORWARDING_COMMANDS)
def test_no_option_leaks_past_pops_into_worker(
    command_path: str, worker: Callable[..., Any]
) -> None:
    """No click option survives into ``worker(**kwargs)`` unless it is a param.

    For each forwarding command, every option name that the command does not
    pop out of ``kwargs`` (``kwargs.pop("name"...``) or rename
    (``kwargs["name"] =``) must be a real parameter of the worker. This is the
    static companion to the runtime test above: it catches a newly added option
    -- such as ``--accept-warning`` (#511) or the path options (#509) -- that
    neither the command handles nor the worker accepts, across every command at
    once, without a live Odoo.

    A worker that itself declares ``**kwargs`` absorbs any extra and so cannot
    hit this bug class; the check is a no-op for it.
    """
    command = _resolve_command(command_path)
    callback = command.callback
    assert callback is not None
    source = inspect.getsource(callback)

    params = inspect.signature(worker).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return  # worker swallows extra kwargs; the regression cannot occur

    # Names the command deliberately removes from or injects into kwargs before
    # the forward: popped keys never reach the worker, injected keys are the
    # command's own additions (e.g. "config", "resolve_relations").
    handled = set(re.findall(r'kwargs\.pop\(\s*["\'](\w+)["\']', source))
    handled |= set(re.findall(r'kwargs\[\s*["\'](\w+)["\']\s*\]\s*=', source))

    # The connection decorator removes these before the body runs (#363).
    handled |= {"connection", "registry", "protocol"}

    option_names = {
        p.name
        for p in command.params
        if p.name is not None and p.name != "connection_file"
    }

    leaked = option_names - handled - set(params)
    assert not leaked, (
        f"`fluvo {command_path}` forwards option(s) {sorted(leaked)} to "
        f"{worker.__name__}(**kwargs), but they are neither popped/renamed nor "
        f"parameters of {worker.__name__} -- every call will raise "
        f"'unexpected keyword argument'."
    )
