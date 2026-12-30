"""Tests for the declarative flow-file parser/validator (#251)."""

import os
from pathlib import Path

import pytest

from fluvo.lib.flow import (
    FlowError,
    parse_flow_file,
    select_flows,
)

# A representative valid file used across several tests.
VALID = """
version: 1
vars:
  env: uat
  conn: "conf/{{ vars.env }}_connection.conf"
flows:
  - name: partners
    steps:
      - run: import
        with:
          connection_file: "{{ vars.conn }}"
          file: data/partners.csv
          model: res.partner
  - name: products
    on_error: continue
    steps:
      - id: create-products
        run: import
        with:
          connection_file: "{{ vars.conn }}"
          file: data/products.csv
          model: product.template
      - run: write
        with:
          connection_file: "{{ vars.conn }}"
          file: data/costs.csv
          model: product.template
"""


def _write(tmp_path: Path, text: str) -> str:
    """Write a flow file and return its path."""
    path = tmp_path / "flows.yml"
    path.write_text(text)
    return str(path)


def _resolved(tmp_path: Path, rel: str) -> str:
    """The path a relative step option resolves to (against the flow's dir)."""
    return os.path.normpath(os.path.join(str(tmp_path), rel))


# An absolute path that stays absolute on every platform: POSIX `/abs/conn.conf`,
# Windows `C:/abs/conn.conf`. A bare `/abs/...` is drive-relative on Windows under
# Python 3.13+ (ntpath.isabs changed), so it must not be used as an "absolute"
# literal in a cross-platform test.
_ABS_CONN = os.path.abspath(os.path.join(os.sep, "abs", "conn.conf")).replace(
    os.sep, "/"
)


def test_parses_valid_file(tmp_path: Path) -> None:
    """A well-formed file parses, resolves vars, and inherits on_error."""
    ff = parse_flow_file(_write(tmp_path, VALID))
    assert ff.version == 1
    assert ff.vars["conn"] == "conf/uat_connection.conf"
    assert [f.name for f in ff.flows] == ["partners", "products"]

    partners, products = ff.flows
    assert partners.on_error == "abort"
    assert products.on_error == "continue"
    # Interpolation reached into the step's `with`. With the default `paths: cwd`
    # the value is left as written (resolved against the working directory at run
    # time), not rewritten here.
    assert partners.steps[0].with_["connection_file"] == "conf/uat_connection.conf"
    # Default vs explicit step id.
    assert partners.steps[0].id == "import-1"
    assert products.steps[0].id == "create-products"
    # Step inherits the flow's on_error default.
    assert products.steps[0].on_error == "continue"


def test_step_on_error_override(tmp_path: Path) -> None:
    """A step may override its flow's on_error."""
    text = """
version: 1
flows:
  - name: f
    on_error: continue
    steps:
      - run: import
        on_error: abort
        with: {model: res.partner}
"""
    ff = parse_flow_file(_write(tmp_path, text))
    assert ff.flows[0].steps[0].on_error == "abort"


# --- version ---------------------------------------------------------------

_ONE_STEP = "    steps:\n      - run: import\n        with: {model: x}\n"


@pytest.mark.parametrize(
    "version_line, message",
    [
        ("", "missing `version`"),
        ("version: 2", "unsupported version 2"),
        ("version: '1'", "`version` must be an integer"),
        ("version: true", "`version` must be an integer"),
    ],
)
def test_version_errors(tmp_path: Path, version_line: str, message: str) -> None:
    """Version must be present, integer, and supported."""
    text = f"{version_line}\nflows:\n  - name: f\n{_ONE_STEP}"
    with pytest.raises(FlowError, match=message):
        parse_flow_file(_write(tmp_path, text))


# --- top-level structure ---------------------------------------------------


def test_top_level_must_be_mapping(tmp_path: Path) -> None:
    """A non-mapping document is rejected."""
    with pytest.raises(FlowError, match="must be a mapping"):
        parse_flow_file(_write(tmp_path, "- just\n- a\n- list\n"))


def test_unknown_top_level_key(tmp_path: Path) -> None:
    """A typo'd top-level key (e.g. `flow:`) is caught."""
    text = "version: 1\nflow:\n  - name: f\n"
    with pytest.raises(FlowError, match="unknown top-level key"):
        parse_flow_file(_write(tmp_path, text))


def test_empty_flows_list_is_allowed(tmp_path: Path) -> None:
    """`flows: []` is valid — a project with no fixed flows yet still parses."""
    parsed = parse_flow_file(_write(tmp_path, "version: 1\nflows: []\n"))
    assert parsed.flows == []


def test_flows_must_be_a_list(tmp_path: Path) -> None:
    """A bare `flows:` (null) or a non-list `flows` is still rejected."""
    with pytest.raises(FlowError, match="`flows` must be a list"):
        parse_flow_file(_write(tmp_path, "version: 1\nflows:\n"))


def test_invalid_yaml(tmp_path: Path) -> None:
    """A YAML syntax error is reported as a flow error."""
    with pytest.raises(FlowError, match="Invalid YAML"):
        parse_flow_file(_write(tmp_path, "version: 1\nflows: [unclosed\n"))


def test_missing_file() -> None:
    """A missing file yields a clear error, not a traceback."""
    with pytest.raises(FlowError, match="Could not read flow file"):
        parse_flow_file("/no/such/flows.yml")


# --- flows and steps -------------------------------------------------------


def test_duplicate_flow_name(tmp_path: Path) -> None:
    """Two flows may not share a name."""
    text = """
version: 1
flows:
  - name: dup
    steps: [{run: import, with: {model: x}}]
  - name: dup
    steps: [{run: import, with: {model: y}}]
"""
    with pytest.raises(FlowError, match="duplicate flow name 'dup'"):
        parse_flow_file(_write(tmp_path, text))


def test_flow_missing_name(tmp_path: Path) -> None:
    """A flow without a name is rejected."""
    text = """
version: 1
flows:
  - steps: [{run: import, with: {model: x}}]
"""
    with pytest.raises(FlowError, match="`name` must be a non-empty string"):
        parse_flow_file(_write(tmp_path, text))


def test_unknown_flow_key(tmp_path: Path) -> None:
    """A typo'd flow key (e.g. `step:`) is caught."""
    text = "version: 1\nflows:\n  - name: f\n    step: []\n"
    with pytest.raises(FlowError, match="unknown key"):
        parse_flow_file(_write(tmp_path, text))


def test_steps_must_be_non_empty(tmp_path: Path) -> None:
    """A flow needs at least one step."""
    text = "version: 1\nflows:\n  - name: f\n    steps: []\n"
    with pytest.raises(FlowError, match="`steps` must be a non-empty list"):
        parse_flow_file(_write(tmp_path, text))


def test_bad_run_command(tmp_path: Path) -> None:
    """`run` must be one of the supported commands."""
    text = """
version: 1
flows:
  - name: f
    steps: [{run: teleport, with: {}}]
"""
    with pytest.raises(FlowError, match="`run` must be one of"):
        parse_flow_file(_write(tmp_path, text))


def test_adopt_and_compare_are_valid_step_commands(tmp_path: Path) -> None:
    """`adopt` and `compare` are flow step types, so a domain is one flow."""
    text = """
version: 1
flows:
  - name: partners
    steps:
      - run: adopt
        with: {model: res.partner, filename: bind.csv, by_id: true}
      - run: import
        with: {model: res.partner, filename: partners.csv}
      - run: compare
        with: {model: res.partner, against_connection: target.conf}
"""
    ff = parse_flow_file(_write(tmp_path, text))
    assert [s.run for s in ff.flows[0].steps] == ["adopt", "import", "compare"]


def test_with_must_be_mapping(tmp_path: Path) -> None:
    """`with` must be a mapping."""
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: nope}]
"""
    with pytest.raises(FlowError, match="`with` must be a mapping"):
        parse_flow_file(_write(tmp_path, text))


def test_bad_on_error(tmp_path: Path) -> None:
    """on_error only accepts abort/continue."""
    text = """
version: 1
flows:
  - name: f
    on_error: maybe
    steps: [{run: import, with: {model: x}}]
"""
    with pytest.raises(FlowError, match="`on_error` must be one of"):
        parse_flow_file(_write(tmp_path, text))


def test_duplicate_step_id(tmp_path: Path) -> None:
    """Step ids must be unique within a flow."""
    text = """
version: 1
flows:
  - name: f
    steps:
      - id: same
        run: import
        with: {model: x}
      - id: same
        run: write
        with: {model: y}
"""
    with pytest.raises(FlowError, match="duplicate step id 'same'"):
        parse_flow_file(_write(tmp_path, text))


def test_unknown_option_rejected_when_known_options_given(tmp_path: Path) -> None:
    """With a known-options map, an unknown `with` key is rejected."""
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {bogus_flag: 1}}]
"""
    known = {"import": {"model", "file", "connection_file"}}
    with pytest.raises(FlowError, match="unknown option 'bogus_flag'"):
        parse_flow_file(_write(tmp_path, text), known_options=known)


def test_known_options_accepts_valid_keys(tmp_path: Path) -> None:
    """Valid `with` keys pass option validation."""
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {model: res.partner}}]
"""
    known = {"import": {"model", "file"}}
    ff = parse_flow_file(_write(tmp_path, text), known_options=known)
    assert ff.flows[0].steps[0].with_["model"] == "res.partner"


# --- variables & interpolation ---------------------------------------------


def test_var_in_var_resolution(tmp_path: Path) -> None:
    """Vars may reference other vars, resolved to a fixed point."""
    text = """
version: 1
vars:
  a: base
  b: "{{ vars.a }}/mid"
  c: "{{ vars.b }}/leaf"
flows:
  - name: f
    steps: [{run: import, with: {file: "{{ vars.c }}"}}]
"""
    ff = parse_flow_file(_write(tmp_path, text))
    assert ff.flows[0].steps[0].with_["file"] == "base/mid/leaf"


def test_var_cycle_detected(tmp_path: Path) -> None:
    """A reference cycle among vars is reported, naming the cycle."""
    text = """
version: 1
vars:
  a: "{{ vars.b }}"
  b: "{{ vars.a }}"
flows:
  - name: f
    steps: [{run: import, with: {model: x}}]
"""
    with pytest.raises(FlowError, match="cycle detected"):
        parse_flow_file(_write(tmp_path, text))


def test_undefined_var_reference(tmp_path: Path) -> None:
    """Referencing an undefined var aborts, never silently empty."""
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {file: "{{ vars.missing }}"}}]
"""
    with pytest.raises(FlowError, match="undefined variable"):
        parse_flow_file(_write(tmp_path, text))


def test_env_interpolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """{{ env.X }} reads an OS environment variable."""
    monkeypatch.setenv("FLUVO_TEST_DIR", "/data/prod")
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {file: "{{ env.FLUVO_TEST_DIR }}/x.csv"}}]
"""
    ff = parse_flow_file(_write(tmp_path, text))
    assert ff.flows[0].steps[0].with_["file"] == "/data/prod/x.csv"


def test_undefined_env_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Referencing an unset env var aborts with a clear message."""
    monkeypatch.delenv("FLUVO_NOPE", raising=False)
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {file: "{{ env.FLUVO_NOPE }}"}}]
"""
    with pytest.raises(FlowError, match="undefined environment variable"):
        parse_flow_file(_write(tmp_path, text))


def test_var_precedence_cli_over_env_over_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Precedence is --var > env.* > vars block, scoped to declared names."""
    text = """
version: 1
vars:
  env: block
flows:
  - name: f
    steps: [{run: import, with: {file: "{{ vars.env }}"}}]
"""
    path = _write(tmp_path, text)

    # block only
    monkeypatch.delenv("env", raising=False)
    assert parse_flow_file(path).flows[0].steps[0].with_["file"] == "block"

    # env overrides block
    monkeypatch.setenv("env", "from_env")
    assert parse_flow_file(path).flows[0].steps[0].with_["file"] == "from_env"

    # --var overrides both
    ff = parse_flow_file(path, cli_vars={"env": "from_cli"})
    assert ff.flows[0].steps[0].with_["file"] == "from_cli"


def test_cli_var_not_declared_in_block(tmp_path: Path) -> None:
    """--var can introduce a variable not present in the vars block."""
    text = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {file: "{{ vars.extra }}"}}]
"""
    ff = parse_flow_file(_write(tmp_path, text), cli_vars={"extra": "value"})
    assert ff.flows[0].steps[0].with_["file"] == "value"


_PATHS_STEP = """
version: 1
paths: {mode}
flows:
  - name: f
    steps:
      - run: import
        with:
          filename: data/partners.csv
          connection_file: "{conn}"
          model: res.partner
"""


def test_paths_flow_dir_resolves_relative_options(tmp_path: Path) -> None:
    """`paths: flow_dir` resolves a relative path option against the flow file."""
    text = _PATHS_STEP.format(mode="flow_dir", conn=_ABS_CONN)
    step = parse_flow_file(_write(tmp_path, text)).flows[0].steps[0]
    # A relative path option resolves against the flow file's directory, so a
    # moved stage and a run from any working directory both find the file.
    assert step.with_["filename"] == _resolved(tmp_path, "data/partners.csv")
    # An absolute path option is left exactly as written.
    assert step.with_["connection_file"] == _ABS_CONN
    # A non-path option is never path-resolved, even with no separator.
    assert step.with_["model"] == "res.partner"


def test_paths_flow_dir_resolves_every_command_path_option(tmp_path: Path) -> None:
    """With path_options, flow_dir resolves all of a command's path options."""
    text = """
version: 1
paths: flow_dir
flows:
  - name: f
    steps:
      - run: compare
        with:
          connection_file: conf/a.conf
          source_file: data/b.csv
          output_dir: out
          model: res.partner
"""
    # The executor passes this, derived from the command's click.Path options.
    path_options = {"compare": {"connection_file", "source_file", "output_dir"}}
    step = (
        parse_flow_file(_write(tmp_path, text), path_options=path_options)
        .flows[0]
        .steps[0]
    )
    assert step.with_["connection_file"] == _resolved(tmp_path, "conf/a.conf")
    assert step.with_["source_file"] == _resolved(tmp_path, "data/b.csv")
    assert step.with_["output_dir"] == _resolved(tmp_path, "out")
    # A non-path option is never resolved.
    assert step.with_["model"] == "res.partner"


def test_paths_cwd_is_the_default_and_leaves_paths_untouched(tmp_path: Path) -> None:
    """The default `paths: cwd` leaves every relative option as written."""
    default = parse_flow_file(
        _write(tmp_path, _PATHS_STEP.format(mode="cwd", conn=_ABS_CONN))
    )
    assert default.paths == "cwd"
    step = default.flows[0].steps[0]
    assert step.with_["filename"] == "data/partners.csv"
    # Omitting the key entirely is the same as `cwd`.
    no_key = """
version: 1
flows:
  - name: f
    steps: [{run: import, with: {filename: data/partners.csv, model: x}}]
"""
    parsed = parse_flow_file(_write(tmp_path, no_key))
    assert parsed.paths == "cwd"
    assert parsed.flows[0].steps[0].with_["filename"] == "data/partners.csv"


def test_invalid_paths_mode_is_rejected(tmp_path: Path) -> None:
    """An unknown `paths` value is a clear error, not silently ignored."""
    text = """
version: 1
paths: wherever
flows:
  - name: f
    steps: [{run: import, with: {model: x}}]
"""
    with pytest.raises(FlowError, match="`paths` must be one of"):
        parse_flow_file(_write(tmp_path, text))


def test_bad_var_name(tmp_path: Path) -> None:
    """Variable names must be identifier-like."""
    text = """
version: 1
vars:
  "has space": x
flows:
  - name: f
    steps: [{run: import, with: {model: x}}]
"""
    with pytest.raises(FlowError, match="Invalid variable name"):
        parse_flow_file(_write(tmp_path, text))


# --- select_flows ----------------------------------------------------------


def test_select_all_by_default(tmp_path: Path) -> None:
    """No --run selects every flow in file order."""
    ff = parse_flow_file(_write(tmp_path, VALID))
    assert [f.name for f in select_flows(ff, None)] == ["partners", "products"]


def test_select_subset_preserves_file_order(tmp_path: Path) -> None:
    """--run selects the named flows, keeping file order (not argument order)."""
    ff = parse_flow_file(_write(tmp_path, VALID))
    selected = select_flows(ff, ["products", "partners"])
    assert [f.name for f in selected] == ["partners", "products"]


def test_select_unknown_flow(tmp_path: Path) -> None:
    """--run with an unknown name errors, listing what's available."""
    ff = parse_flow_file(_write(tmp_path, VALID))
    with pytest.raises(FlowError, match="no such flow"):
        select_flows(ff, ["nope"])


def test_missing_pyyaml_gives_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without PyYAML (the optional fluvo[flows] extra), parsing fails clearly."""
    import builtins
    from typing import Any

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "yaml" or name.startswith("yaml."):
            raise ImportError("No module named 'yaml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(FlowError, match=r"fluvo\[flows\]"):
        parse_flow_file(_write(tmp_path, VALID))


# --- declarative mapping on a step (#352) -----------------------------------

_INLINE_MAPPING_FLOW = """
version: 1
flows:
  - name: partners
    steps:
      - run: import
        with:
          connection_file: c.conf
          filename: data/partners.csv
        mapping:
          inline:
            version: 1
            model: res.partner
            id: {prefix: mig, from: legacy_id}
            columns:
              name: {copy: Name}
"""


def test_step_inline_mapping_parses(tmp_path: Path) -> None:
    """An inline mapping block parses into a MappingSpec on the step."""
    ff = parse_flow_file(_write(tmp_path, _INLINE_MAPPING_FLOW))
    step = ff.flows[0].steps[0]
    assert step.mapping is not None
    assert step.mapping.model == "res.partner"
    assert list(step.mapping.columns) == ["name"]


def test_step_file_mapping_parses(tmp_path: Path) -> None:
    """A sidecar `file:` mapping is read and parsed at flow-load time."""
    mapfile = tmp_path / "partner_map.yml"
    mapfile.write_text(
        "version: 1\n"
        "model: res.partner\n"
        "id: {prefix: mig, from: legacy_id}\n"
        "columns:\n"
        "  name: {copy: Name}\n"
    )
    flow = (
        "version: 1\n"
        "flows:\n"
        "  - name: p\n"
        "    steps:\n"
        "      - run: import\n"
        "        with:\n"
        "          connection_file: c.conf\n"
        "          filename: data/partners.csv\n"
        f"        mapping:\n          file: {mapfile}\n"
    )
    ff = parse_flow_file(_write(tmp_path, flow))
    spec = ff.flows[0].steps[0].mapping
    assert spec is not None
    assert spec.model == "res.partner"


def test_mapping_only_valid_on_import(tmp_path: Path) -> None:
    """A mapping on a non-import step is rejected."""
    flow = _INLINE_MAPPING_FLOW.replace("run: import", "run: export")
    with pytest.raises(FlowError, match="only valid on `import`"):
        parse_flow_file(_write(tmp_path, flow))


def test_mapping_needs_exactly_one_of_file_or_inline(tmp_path: Path) -> None:
    """A mapping block with neither file nor inline is rejected."""
    flow = (
        "version: 1\n"
        "flows:\n"
        "  - name: p\n"
        "    steps:\n"
        "      - run: import\n"
        "        with: {connection_file: c.conf, filename: x.csv}\n"
        "        mapping: {}\n"
    )
    with pytest.raises(FlowError, match="exactly one of `file` or `inline`"):
        parse_flow_file(_write(tmp_path, flow))


def test_mapping_and_with_model_conflict(tmp_path: Path) -> None:
    """Setting the model in both the mapping and `with` is rejected."""
    flow = _INLINE_MAPPING_FLOW.replace(
        "          filename: data/partners.csv",
        "          filename: data/partners.csv\n          model: res.partner",
    )
    with pytest.raises(FlowError, match="both `mapping.model` and `with.model`"):
        parse_flow_file(_write(tmp_path, flow))


def test_post_command_is_valid_and_wired(tmp_path: Path) -> None:
    """`run: post` parses, its options come from the real command, and it dispatches.

    Guards #414 review item 9: `post` must be in VALID_COMMANDS and the flow
    option validator must derive its known options from the registered `post`
    command (so a `with:` typo is caught and a valid step dispatches).
    """
    from fluvo.__main__ import _command_option_specs, cli
    from fluvo.lib.flow import VALID_COMMANDS

    assert "post" in VALID_COMMANDS
    assert "post" in cli.commands  # the dispatch target exists
    known = {n: set(_command_option_specs(cli.commands[n])) for n in VALID_COMMANDS}
    assert {"connection_file", "file"} <= known["post"]

    good = """
version: 1
flows:
  - name: cutover
    steps:
      - run: post
        with: {connection_file: c.conf, file: moves.csv}
"""
    ff = parse_flow_file(_write(tmp_path, good), known_options=known)
    assert ff.flows[0].steps[0].run == "post"

    bad = """
version: 1
flows:
  - name: f
    steps: [{run: post, with: {bogus_flag: 1}}]
"""
    with pytest.raises(FlowError, match="unknown option 'bogus_flag'"):
        parse_flow_file(_write(tmp_path, bad), known_options=known)
