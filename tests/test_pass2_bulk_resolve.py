"""Pass 2 resolves references to existing records in bulk, not one per row."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from fluvo.import_threaded import (
    _bulk_resolve_external_ids,
    _pass_2_external_refs,
    _prepare_pass_2_data,
    _resolve_external_id_for_pass2,
)


class FakeModelData:
    """An ``ir.model.data`` stand-in that evaluates the domains Pass 2 sends."""

    def __init__(self, rows: dict[tuple[str, str], int]) -> None:
        self.rows = rows
        self.calls: list[list[Any]] = []
        self.fail_bulk = False

    def search_read(self, domain: list[Any], fields: list[str]) -> list[dict[str, Any]]:
        """Return the rows matching ``domain`` (``=`` and ``in`` only)."""
        self.calls.append(domain)
        if self.fail_bulk and any(op == "in" for _, op, _ in domain):
            raise RuntimeError("server went away")
        found = []
        for (module, name), res_id in self.rows.items():
            record = {"module": module, "name": name}
            if all(
                record[field] in value if op == "in" else record[field] == value
                for field, op, value in domain
            ):
                found.append({"id": res_id, "name": name, "res_id": res_id})
        return found


ROWS = {
    ("__import__", "p1"): 11,
    ("__import__", "p2"): 12,
    ("mymod", "lower"): 21,
    ("__export__", "res_users_7"): 31,
    ("base", "user_admin"): 2,
    ("other", "full.name.here"): 41,
}
REFS = [
    "__import__.p1",
    "__import__.p2",
    "MyMod.lower",
    "RES_USERS.7",
    "nomodule.user_admin",
    "full.name.here",
    "missing.one",
]


def test_bulk_gives_the_same_answer_as_one_lookup_per_reference() -> None:
    """Every variation and the full-name fallback resolve as they did singly."""
    single = {r: _resolve_external_id_for_pass2(FakeModelData(ROWS), r) for r in REFS}
    assert _bulk_resolve_external_ids(FakeModelData(ROWS), REFS) == single
    assert single["missing.one"] is None
    assert single["full.name.here"] == 41


def test_bulk_asks_per_chunk_not_per_reference() -> None:
    """2,500 references in one module cost three queries, not 2,500."""
    rows = {("__import__", f"p{i}"): i + 1 for i in range(2500)}
    proxy = FakeModelData(rows)
    refs = [f"__import__.p{i}" for i in range(2500)]

    resolved = _bulk_resolve_external_ids(proxy, refs)

    assert resolved == {f"__import__.p{i}": i + 1 for i in range(2500)}
    assert len(proxy.calls) == 3


def test_bulk_ignores_values_that_are_not_external_ids() -> None:
    """A value without a module is not looked up and resolves to nothing."""
    proxy = FakeModelData(ROWS)
    assert _bulk_resolve_external_ids(proxy, ["plain"]) == {"plain": None}
    assert proxy.calls == []


def test_a_failed_bulk_query_falls_back_to_single_lookups() -> None:
    """A chunk whose query fails still resolves, one reference at a time."""
    proxy = FakeModelData(ROWS)
    proxy.fail_bulk = True
    resolved = _bulk_resolve_external_ids(proxy, ["__import__.p1", "missing.one"])
    assert resolved == {"__import__.p1": 11, "missing.one": None}


def test_refs_to_look_up_skip_what_pass_1_created() -> None:
    """Only references outside this file, on rows Pass 2 writes, are collected."""
    data = [
        ["a", "b", "__import__.p1,__import__.p2"],  # parent created in pass 1
        ["b", "__import__.p1", ""],
        ["c", "__import__.p1", "base.user_admin"],
        ["not_loaded", "__import__.zzz", ""],  # row failed pass 1
    ]
    indices = {"parent_id": (1, True, False), "tag_ids": (2, True, True)}
    id_map = {"a": 1, "b": 2, "c": 3}

    assert _pass_2_external_refs(data, 0, id_map, indices) == [
        "__import__.p1",
        "__import__.p2",
        "base.user_admin",
    ]


@pytest.mark.parametrize("rows", [10, 3000])
def test_prepare_resolves_every_row_without_a_call_per_row(rows: int) -> None:
    """Pass 2 prep links each row to its own existing record in bulk."""
    proxy = FakeModelData({("__import__", f"p{i}"): 1000 + i for i in range(rows)})
    model = MagicMock()
    model.fields_get.return_value = {"parent_id": {"type": "many2one"}}
    model.connection.model.return_value = proxy
    data = [[f"c{i}", f"__import__.p{i}"] for i in range(rows)]
    id_map = {f"c{i}": i + 1 for i in range(rows)}

    result = _prepare_pass_2_data(
        data, ["id", "parent_id/id"], 0, id_map, ["parent_id"], model
    )

    assert result == [(i + 1, {"parent_id": 1000 + i}) for i in range(rows)]
    assert len(proxy.calls) == -(-rows // 1000)
