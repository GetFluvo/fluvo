"""Pass 2 sends records with a value of their own as rows of one load()."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from rich.progress import Progress

from fluvo.import_threaded import (
    PASS_2_LOAD_MAX_GROUP,
    _execute_write_batch,
    _orchestrate_pass_2,
    _Pass2LoadRow,
    _pass_2_load_cell,
    _pass_2_loadable,
)


class FakeModel:
    """Records the load and write calls Pass 2 makes."""

    def __init__(self, *, load_error: str = "", bad_ids: tuple[int, ...] = ()) -> None:
        self.loads: list[tuple[list[str], list[list[str]]]] = []
        self.writes: list[tuple[list[int], dict[str, Any]]] = []
        self.load_error = load_error
        self.bad_ids = bad_ids
        self.connection = MagicMock()
        self.connection.model.return_value.search_read.return_value = []

    def fields_get(self, names: list[str]) -> dict[str, Any]:
        """Report ``tag_ids`` as many2many, anything else as many2one."""
        return {
            n: {"type": "many2many" if n == "tag_ids" else "many2one"} for n in names
        }

    def load(self, header: list[str], lines: list[list[str]], **_kw: Any) -> Any:
        """Accept the batch, or refuse it whole when told to."""
        self.loads.append((header, lines))
        if self.load_error == "raise":
            raise RuntimeError("server went away")
        if self.load_error:
            return {"ids": False, "messages": [{"type": "error", "message": "bad"}]}
        return {"ids": [int(line[0]) for line in lines], "messages": []}

    def write(self, ids: list[int], vals: dict[str, Any], **_kw: Any) -> bool:
        """Write, failing for the ids marked bad."""
        self.writes.append((ids, vals))
        if any(i in self.bad_ids for i in ids):
            raise ValueError("record is locked")
        return True


def _run(model: FakeModel, data: list[list[str]], header: list[str]) -> Any:
    id_map = {row[0]: n for n, row in enumerate(data, 1)}
    id_map.update({f"parent{i}": 1000 + i for i in range(50)})
    with Progress() as progress:
        return _orchestrate_pass_2(
            progress,
            model,
            "res.partner",
            header,
            data,
            "id",
            id_map,
            [h for h in header if h != "id"],
            {"tracking_disable": True},
            None,
            None,
            2,
            10,
        )


def test_cells() -> None:
    """A many2one id and a many2many set render as ``/.id`` cells."""
    assert _pass_2_load_cell(7) == "7"
    assert _pass_2_load_cell([[6, 0, [3, 4]]]) == "3,4"
    assert _pass_2_load_cell("iVBORw0KGgo=") is None
    assert _pass_2_load_cell(True) is None
    assert _pass_2_loadable({"parent_id": 7, "tag_ids": [[6, 0, [3]]]})
    assert not _pass_2_loadable({"parent_id": 7, "image_1920": "iVBORw0KGgo="})


def test_distinct_values_go_in_load_batches_not_single_writes() -> None:
    """25 records, each with its own parent: 3 load calls, no write."""
    model = FakeModel()
    data = [[f"c{i}", f"parent{i}"] for i in range(25)]

    ok, updated = _run(model, data, ["id", "parent_id"])

    assert (ok, updated) == (True, 25)
    assert model.writes == []
    # Two workers: the order the batches arrive in is not fixed.
    assert sorted(len(lines) for _h, lines in model.loads) == [5, 10, 10]
    assert {tuple(header) for header, _l in model.loads} == {(".id", "parent_id/.id")}
    sent = sorted((line for _h, lines in model.loads for line in lines), key=str)
    assert sent == sorted(([str(i + 1), str(1000 + i)] for i in range(25)), key=str)


def test_a_widely_shared_value_stays_one_write() -> None:
    """Records sharing a value are still written together."""
    model = FakeModel()
    data = [[f"c{i}", "parent0"] for i in range(PASS_2_LOAD_MAX_GROUP)]

    ok, updated = _run(model, data, ["id", "parent_id"])

    assert (ok, updated) == (True, PASS_2_LOAD_MAX_GROUP)
    assert model.loads == []
    assert model.writes == [([1, 2, 3, 4, 5], {"parent_id": 1000})]


def test_rows_setting_different_fields_do_not_share_a_load() -> None:
    """A record without a value for a field is not sent an empty cell for it."""
    model = FakeModel()
    data = [["a", "parent1", "parent2"], ["b", "parent3", ""], ["c", "", "parent4"]]

    ok, updated = _run(model, data, ["id", "parent_id", "tag_ids"])

    assert (ok, updated) == (True, 3)
    assert sorted(model.loads) == [
        ([".id", "parent_id/.id"], [["2", "1003"]]),
        ([".id", "parent_id/.id", "tag_ids/.id"], [["1", "1001", "1002"]]),
        ([".id", "tag_ids/.id"], [["3", "1004"]]),
    ]


def test_a_refused_load_falls_back_to_single_writes() -> None:
    """Odoo refusing the batch isolates the one bad record; the rest write."""
    for mode in ("refuse", "raise"):
        model = FakeModel(load_error=mode, bad_ids=(2,))
        rows = [_Pass2LoadRow(i, {"parent_id": 1000 + i}) for i in (1, 2, 3)]

        result = _execute_write_batch({"model": model, "context": {}}, rows, 1)

        assert result["successful_writes"] == 2
        assert [(i, msg) for i, _v, msg in result["failed_writes"]] == [
            (2, "record is locked")
        ]
        assert [ids for ids, _v in model.writes] == [[1], [2], [3]]
