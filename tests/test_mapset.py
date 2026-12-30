"""Tests for ``substitute`` tables loaded from reusable mapping sets."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib.core import InputError
from fluvo.lib.flow import FlowError
from fluvo.lib.mapping import (
    MappingSpec,
    compile_mapping,
    parse_mapping,
    validate_against_source,
)


def _spec(columns: dict[str, Any], *, base_dir: str | None = None) -> MappingSpec:
    raw = {
        "version": 1,
        "model": "account.account",
        "id": {"prefix": "acc", "from": "code"},
        "columns": columns,
        "ignore": ["code", "rgs"],
    }
    return parse_mapping(raw, where="t", base_dir=base_dir)


def _sub(**extra: Any) -> dict[str, Any]:
    return {"account_type": {"substitute": {"from": "rgs", **extra}}}


# --- built-in sets ---------------------------------------------------------


def test_builtin_set_resolves_into_the_table() -> None:
    """A `builtin:` set is loaded into the column's substitution table."""
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}],
            key="rgs_code",
            value="account_type",
        )
    )
    table = spec.columns["account_type"].table
    assert table is not None
    assert table["BVorDeb"] == "asset_receivable"
    assert table["WOmz"] == "income"


def test_unknown_builtin_set_is_an_error() -> None:
    """Naming a set that is not bundled is a structural error."""
    with pytest.raises(FlowError, match="no built-in mapping set named 'nope'"):
        _spec(_sub(set=[{"builtin": "nope"}], key="rgs_code", value="account_type"))


def test_builtin_set_name_cannot_escape_the_package() -> None:
    """A built-in name is a plain token, so it cannot traverse the filesystem."""
    with pytest.raises(FlowError, match="is not a valid name"):
        _spec(
            _sub(
                set=[{"builtin": "../secrets"}],
                key="rgs_code",
                value="account_type",
            )
        )


# --- sidecar file sets -----------------------------------------------------


def test_file_set_resolves_relative_to_base_dir(tmp_path: Path) -> None:
    """A `file:` set is read relative to the mapping's own directory."""
    (tmp_path / "codes.csv").write_text(
        "rgs_code,account_type\nAAA,income\nBBB,expense\n", encoding="utf-8"
    )
    spec = _spec(
        _sub(set=[{"file": "codes.csv"}], key="rgs_code", value="account_type"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"AAA": "income", "BBB": "expense"}


def test_missing_file_set_is_an_error(tmp_path: Path) -> None:
    """A `file:` set that does not exist is a structural error."""
    with pytest.raises(FlowError, match="could not read mapping set 'gone.csv'"):
        _spec(
            _sub(set=[{"file": "gone.csv"}], key="rgs_code", value="account_type"),
            base_dir=str(tmp_path),
        )


def test_later_set_overrides_earlier(tmp_path: Path) -> None:
    """A sidecar file layered after a built-in overrides and extends it."""
    (tmp_path / "over.csv").write_text(
        "rgs_code,account_type\nBVorDeb,asset_current\nZZZ,other\n",
        encoding="utf-8",
    )
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}, {"file": "over.csv"}],
            key="rgs_code",
            value="account_type",
        ),
        base_dir=str(tmp_path),
    )
    table = spec.columns["account_type"].table
    assert table is not None
    assert table["BVorDeb"] == "asset_current"  # overridden by the sidecar
    assert table["ZZZ"] == "other"  # added by the sidecar
    assert table["WOmz"] == "income"  # untouched built-in entry


# --- CSV format ------------------------------------------------------------


def test_extra_columns_are_annotation_and_ignored(tmp_path: Path) -> None:
    """Columns other than the key and value are ignored."""
    (tmp_path / "c.csv").write_text(
        "rgs_code,account_type,note\nAAA,income,some gloss\n", encoding="utf-8"
    )
    spec = _spec(
        _sub(set=[{"file": "c.csv"}], key="rgs_code", value="account_type"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"AAA": "income"}


def test_values_are_read_as_text_so_leading_zeros_survive(tmp_path: Path) -> None:
    """A set is read as text, so a leading-zero code is not turned into a number."""
    (tmp_path / "c.csv").write_text("code,target\n007,0045\n", encoding="utf-8")
    spec = _spec(
        _sub(set=[{"file": "c.csv"}], key="code", value="target"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"007": "0045"}


def test_semicolon_separated_set_is_read(tmp_path: Path) -> None:
    """A Dutch-Excel `;`-separated set is parsed without an explicit sep."""
    (tmp_path / "c.csv").write_text(
        "rgs_code;account_type\nAAA;income\nBBB;expense\n", encoding="utf-8"
    )
    spec = _spec(
        _sub(set=[{"file": "c.csv"}], key="rgs_code", value="account_type"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"AAA": "income", "BBB": "expense"}


def test_bom_on_the_header_is_stripped(tmp_path: Path) -> None:
    """A UTF-8 BOM does not become part of the first column name."""
    (tmp_path / "c.csv").write_bytes("﻿rgs_code;account_type\nAAA;income\n".encode())
    spec = _spec(
        _sub(set=[{"file": "c.csv"}], key="rgs_code", value="account_type"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"AAA": "income"}


def test_quoted_value_with_the_delimiter_is_kept_whole(tmp_path: Path) -> None:
    """A quoted value containing the delimiter is not split."""
    (tmp_path / "c.csv").write_text(
        'rgs_code;account_type;note\nAAA;income;"a; b"\n', encoding="utf-8"
    )
    spec = _spec(
        _sub(set=[{"file": "c.csv"}], key="rgs_code", value="account_type"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"AAA": "income"}


def test_explicit_sep_overrides_detection(tmp_path: Path) -> None:
    """An explicit `sep:` forces the delimiter even against the heuristic."""
    # A comma file whose values contain semicolons: force ',' so it is correct.
    (tmp_path / "c.csv").write_text(
        "rgs_code,account_type\nA;A,income\n", encoding="utf-8"
    )
    spec = _spec(
        _sub(
            set=[{"file": "c.csv", "sep": ","}],
            key="rgs_code",
            value="account_type",
        ),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"A;A": "income"}


def test_header_and_key_are_trimmed_but_values_are_not(tmp_path: Path) -> None:
    """Surrounding spaces are stripped from header and key, kept in the value."""
    (tmp_path / "c.csv").write_text(
        " rgs_code ; account_type \n AAA ; income \n", encoding="utf-8"
    )
    spec = _spec(
        _sub(set=[{"file": "c.csv"}], key="rgs_code", value="account_type"),
        base_dir=str(tmp_path),
    )
    assert spec.columns["account_type"].table == {"AAA": " income "}


def test_bad_sep_is_an_error() -> None:
    """A `sep:` that is not a single character is rejected."""
    with pytest.raises(FlowError, match="`sep` must be a single character"):
        _spec(
            _sub(
                set=[{"builtin": "rgs_account_type", "sep": ";;"}],
                key="rgs_code",
                value="account_type",
            )
        )


def test_missing_key_or_value_column_is_an_error(tmp_path: Path) -> None:
    """A set that lacks the named key column is a structural error."""
    (tmp_path / "c.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(FlowError, match="has no 'rgs_code' column"):
        _spec(
            _sub(set=[{"file": "c.csv"}], key="rgs_code", value="b"),
            base_dir=str(tmp_path),
        )


def test_duplicate_key_in_a_set_is_an_error(tmp_path: Path) -> None:
    """The same key twice in one file is a structural error."""
    (tmp_path / "c.csv").write_text(
        "rgs_code,account_type\nAAA,income\nAAA,expense\n", encoding="utf-8"
    )
    with pytest.raises(FlowError, match="duplicate key 'AAA'"):
        _spec(
            _sub(set=[{"file": "c.csv"}], key="rgs_code", value="account_type"),
            base_dir=str(tmp_path),
        )


# --- schema validation -----------------------------------------------------


def test_set_and_map_together_is_an_error() -> None:
    """A column gives its table once — `set` and `map` together is an error."""
    with pytest.raises(FlowError, match="give the substitution table once"):
        _spec(
            _sub(
                set=[{"builtin": "rgs_account_type"}],
                key="rgs_code",
                value="account_type",
                map={"x": "y"},
            )
        )


def test_set_without_key_and_value_is_an_error() -> None:
    """A `set` needs `key:` and `value:` naming its columns."""
    with pytest.raises(FlowError, match="`set` needs `key:` and `value:`"):
        _spec(_sub(set=[{"builtin": "rgs_account_type"}]))


def test_key_value_without_set_is_an_error() -> None:
    """`key`/`value` belong to a `set`, not an inline `map`."""
    with pytest.raises(FlowError, match="`key`/`value` apply only to a `set`"):
        _spec(_sub(map={"x": "y"}, key="rgs_code", value="account_type"))


def test_set_source_needs_exactly_one_of_builtin_or_file() -> None:
    """Each `set` source names one of `builtin:` or `file:`, not both."""
    with pytest.raises(FlowError, match="exactly one of"):
        _spec(
            _sub(
                set=[{"builtin": "rgs_account_type", "file": "x.csv"}],
                key="rgs_code",
                value="account_type",
            )
        )


def test_single_source_mapping_is_accepted_without_a_list() -> None:
    """A lone source may be given directly, not only as a one-item list."""
    spec = _spec(
        _sub(
            set={"builtin": "rgs_account_type"},
            key="rgs_code",
            value="account_type",
        )
    )
    assert spec.columns["account_type"].table is not None


# --- non-breaking + source coverage ---------------------------------------


def test_inline_map_still_works() -> None:
    """An inline `map:` table is unchanged by the `set` feature."""
    spec = _spec(_sub(map={"BVorHanDeb": "asset_receivable"}, on_missing="keep"))
    assert spec.columns["account_type"].table == {"BVorHanDeb": "asset_receivable"}


def test_source_value_missing_from_the_set_is_caught_when_on_missing_error() -> None:
    """With `on_missing: error`, a source value not in the set fails validation."""
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}],
            key="rgs_code",
            value="account_type",
            on_missing="error",
        )
    )
    df = pl.DataFrame({"code": ["1"], "rgs": ["NOT_IN_SET"]})
    with pytest.raises(InputError, match="unmapped value"):
        validate_against_source(spec, df)


# --- longest-prefix matching ----------------------------------------------


def _compiled_rgs(match: str) -> Any:
    """Compile a one-column RGS substitution with the given match mode."""
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}],
            key="rgs_code",
            value="account_type",
            match=match,
            on_missing="keep",
        )
    )
    return compile_mapping(spec)["account_type"]


def test_longest_prefix_classifies_a_deep_code_by_its_group() -> None:
    """A deep RGS leaf is mapped by the longest group code that prefixes it."""
    fn = _compiled_rgs("longest_prefix")
    assert fn({"rgs": "BVorDebHad"}, {}) == "asset_receivable"  # via BVorDeb
    assert fn({"rgs": "BLimBanRba"}, {}) == "asset_cash"  # via BLimBan
    assert fn({"rgs": "WKprInk"}, {}) == "expense_direct_cost"  # via WKpr


def test_exact_is_the_default_and_a_deep_code_does_not_match() -> None:
    """Without longest_prefix a deep code is unmapped (on_missing keeps it)."""
    fn = _compiled_rgs("exact")
    assert fn({"rgs": "BVorDebHad"}, {}) == "BVorDebHad"  # kept, not classified
    assert fn({"rgs": "BVorDeb"}, {}) == "asset_receivable"  # exact group hit


def test_longest_prefix_prefers_the_more_specific_key(tmp_path: Path) -> None:
    """A longer (more specific) key wins over a shorter group prefix."""
    (tmp_path / "over.csv").write_text(
        "rgs_code,account_type\nBVorDebHad,asset_current\n", encoding="utf-8"
    )
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}, {"file": "over.csv"}],
            key="rgs_code",
            value="account_type",
            match="longest_prefix",
            on_missing="keep",
        ),
        base_dir=str(tmp_path),
    )
    fn = compile_mapping(spec)["account_type"]
    assert fn({"rgs": "BVorDebHad"}, {}) == "asset_current"  # the leaf wins
    assert fn({"rgs": "BVorDebXyz"}, {}) == "asset_receivable"  # falls to BVorDeb


def test_longest_prefix_coverage_accepts_a_prefixed_value() -> None:
    """Under on_missing error a value covered by a prefix is not reported."""
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}],
            key="rgs_code",
            value="account_type",
            match="longest_prefix",
            on_missing="error",
        )
    )
    df = pl.DataFrame({"code": ["1"], "rgs": ["BVorDebHad"]})
    validate_against_source(spec, df)  # BVorDeb prefixes it, so it is covered


def test_bad_match_value_is_an_error() -> None:
    """An unknown `match` mode is rejected."""
    with pytest.raises(FlowError, match="substitute.match must be"):
        _spec(_sub(map={"a": "b"}, match="fuzzy"))


# --- mapcheck integration (R3: the set is validated end to end) ------------

_SET_MAPPING = (
    "version: 1\nmodel: account.account\n"
    "id:\n  prefix: acc\n  from: code\n"
    "columns:\n"
    "  account_type:\n"
    "    substitute:\n"
    "      from: rgs\n"
    "      set:\n"
    "        - builtin: rgs_account_type\n"
    "      key: rgs_code\n"
    "      value: account_type\n"
    "      match: longest_prefix\n"
    "      on_missing: keep\n"
    "ignore:\n  - code\n  - rgs\n"
)


def test_mapcheck_offline_passes_with_a_builtin_set(tmp_path: Path) -> None:
    """Mapcheck resolves and validates a built-in set with no connection."""
    (tmp_path / "map.yml").write_text(_SET_MAPPING, encoding="utf-8")
    # A deep RGS leaf is classified by its group under longest_prefix.
    (tmp_path / "src.csv").write_text("code;rgs\n1300;BVorDebHad\n", encoding="utf-8")
    result = CliRunner().invoke(
        __main__.cli,
        [
            "mapcheck",
            "--mapping",
            str(tmp_path / "map.yml"),
            "--file",
            str(tmp_path / "src.csv"),
            "--offline",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "passed" in result.output


def test_mapcheck_reports_a_missing_sidecar_set(tmp_path: Path) -> None:
    """Mapcheck surfaces a set file that cannot be read as a mapping error."""
    mapping = _SET_MAPPING.replace(
        "        - builtin: rgs_account_type\n",
        "        - builtin: rgs_account_type\n        - file: gone.csv\n",
    )
    (tmp_path / "map.yml").write_text(mapping, encoding="utf-8")
    (tmp_path / "src.csv").write_text("code;rgs\n1300;BVorDebHad\n", encoding="utf-8")
    result = CliRunner().invoke(
        __main__.cli,
        [
            "mapcheck",
            "--mapping",
            str(tmp_path / "map.yml"),
            "--file",
            str(tmp_path / "src.csv"),
            "--offline",
        ],
    )
    assert result.exit_code == 1
    assert "could not read mapping set 'gone.csv'" in result.output


# --- set provenance (filename + content hash) in the run summary -----------


def test_file_set_records_provenance_label_hash_and_rows(tmp_path: Path) -> None:
    """A `file:` set records the path as written (not absolute), hash and rows."""
    import hashlib

    text = "rgs_code,account_type\nAAA,income\nBBB,expense\n"
    (tmp_path / "codes.csv").write_text(text, encoding="utf-8")
    spec = _spec(
        _sub(
            set=[{"file": "codes.csv"}],
            key="rgs_code",
            value="account_type",
            match="exact",
        ),
        base_dir=str(tmp_path),
    )
    sources = spec.columns["account_type"].set_sources
    assert len(sources) == 1
    src = sources[0]
    assert src.kind == "file"
    # The label is the path as written, not the absolute resolved path — so a
    # shared run summary does not leak an absolute client directory.
    assert src.label == "codes.csv"
    assert src.rows == 2
    assert src.sha256 == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert (src.key, src.value, src.match) == ("rgs_code", "account_type", "exact")


def test_builtin_set_records_provenance(tmp_path: Path) -> None:
    """A `builtin:` set records a `builtin:<name>` label and a stable hash."""
    from fluvo.lib.mapping import load_builtin_set

    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}],
            key="rgs_code",
            value="account_type",
        )
    )
    (src,) = spec.columns["account_type"].set_sources
    assert src.kind == "builtin"
    assert src.label == "builtin:rgs_account_type"
    assert src.rows == len(
        load_builtin_set("rgs_account_type", "rgs_code", "account_type")
    )
    assert len(src.sha256) == 64  # hex sha-256


def test_layered_sets_record_each_source_in_order(tmp_path: Path) -> None:
    """Layered sets each get a provenance record, in application order."""
    (tmp_path / "over.csv").write_text(
        "rgs_code,account_type\nBVorDeb,asset_current\n", encoding="utf-8"
    )
    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}, {"file": "over.csv"}],
            key="rgs_code",
            value="account_type",
        ),
        base_dir=str(tmp_path),
    )
    sources = spec.columns["account_type"].set_sources
    assert [s.kind for s in sources] == ["builtin", "file"]
    assert sources[1].rows == 1


def test_inline_map_has_no_set_sources() -> None:
    """An inline `map:` table records no set provenance."""
    spec = _spec(_sub(map={"A": "income"}))
    assert spec.columns["account_type"].set_sources == ()


def test_mapping_set_sources_dedups_across_columns(tmp_path: Path) -> None:
    """The same set used by two columns is listed once, in first-seen order."""
    from fluvo.lib.mapping import mapping_set_sources

    (tmp_path / "codes.csv").write_text(
        "rgs_code,account_type\nAAA,income\n", encoding="utf-8"
    )
    spec = _spec(
        {
            "account_type": {
                "substitute": {
                    "from": "rgs",
                    "set": [{"file": "codes.csv"}],
                    "key": "rgs_code",
                    "value": "account_type",
                }
            },
            "x_type": {
                "substitute": {
                    "from": "rgs",
                    "set": [{"file": "codes.csv"}],
                    "key": "rgs_code",
                    "value": "account_type",
                }
            },
        },
        base_dir=str(tmp_path),
    )
    distinct = mapping_set_sources(spec)
    assert len(distinct) == 1
    assert distinct[0].label == "codes.csv"


def test_same_file_with_different_columns_is_distinct(tmp_path: Path) -> None:
    """The same file read with different key/value columns is not deduplicated.

    Identical content read on different columns is a different effective table,
    so the provenance lists both (the hash alone would wrongly collapse them).
    """
    from fluvo.lib.mapping import mapping_set_sources

    (tmp_path / "codes.csv").write_text("a,b\nAAA,income\n", encoding="utf-8")
    spec = _spec(
        {
            "account_type": {
                "substitute": {
                    "from": "rgs",
                    "set": [{"file": "codes.csv"}],
                    "key": "a",
                    "value": "b",
                }
            },
            "x_type": {
                "substitute": {
                    "from": "rgs",
                    "set": [{"file": "codes.csv"}],
                    "key": "b",
                    "value": "a",
                }
            },
        },
        base_dir=str(tmp_path),
    )
    distinct = mapping_set_sources(spec)
    assert len(distinct) == 2
    assert {(s.key, s.value) for s in distinct} == {("a", "b"), ("b", "a")}
    assert {s.sha256 for s in distinct} == {distinct[0].sha256}  # same content


def test_run_summary_json_lists_mapping_sets(tmp_path: Path) -> None:
    """A run's --summary-json records the distinct mapping sets, by hash."""
    import json

    from fluvo.lib.flow import Flow, Step
    from fluvo.lib.flow_runner import StepOutcome, StepResult

    spec = _spec(
        _sub(
            set=[{"builtin": "rgs_account_type"}],
            key="rgs_code",
            value="account_type",
        )
    )
    flow = Flow(
        name="f",
        on_error="abort",
        steps=[Step(run="import", with_={}, id="s", on_error="abort", mapping=spec)],
    )
    collected = __main__._collect_mapping_sets([flow])
    assert [s.label for s in collected] == ["builtin:rgs_account_type"]

    out = tmp_path / "run.json"
    results = [StepResult("f", "s", "import", StepOutcome(ok=True))]
    __main__._write_run_summary_json(
        str(out), results, aborted=False, planned=1, mapping_sets=collected
    )
    data = json.loads(out.read_text())
    assert len(data["mapping_sets"]) == 1
    entry = data["mapping_sets"][0]
    assert entry["label"] == "builtin:rgs_account_type"
    assert entry["kind"] == "builtin"
    assert len(entry["sha256"]) == 64
    assert entry["rows"] > 0
    assert entry["key"] == "rgs_code"
    assert entry["value"] == "account_type"
    assert entry["match"] == "exact"
