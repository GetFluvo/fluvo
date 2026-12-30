"""Every o2m split must cut only on a parent (move) boundary.

These tests drive the *real* import_data orchestration against an in-memory fake
Odoo that records the rows of every load() call. A one2many batch is a parent
(move) row followed by its id-less line rows; a split that cuts between a move's
rows sends an unbalanced move to one load() and an orphan line (which Odoo glues
to the next move, failing on the missing journal) to another. The invariant
asserted here is: no load() call ever receives a line row without the parent it
belongs to.

The bug this guards against lived in _run_threaded_pass, where the adaptive-
throttle sub-split chunked by ROW count; in o2m mode batch_size and the throttle
recommendation count parents, so a row-based cut split moves. It bit the default
path after o2m bundling landed, and a small explicit --size or a throttled
(slow-server) recommendation well before that.
"""

import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from fluvo.import_threaded import import_data
from fluvo.lib import throttle as throttle_lib
from fluvo.lib.internal.tools import batch_on_parent_boundary


class _RecordingModel:
    """Fake account.move: records load() payloads, returns one id per parent."""

    def __init__(self, name: str, calls: list[list[list[Any]]]) -> None:
        self.model_name = name
        self._calls = calls
        self.connection: Any = None

    def load(
        self, header: list[str], rows: list[list[Any]], context: Any = None
    ) -> dict[str, Any]:
        self._calls.append([list(r) for r in rows])
        id_col = header.index("id") if "id" in header else 0
        ids = [n for n, r in enumerate(rows, 1) if str(r[id_col]).strip()]
        return {"ids": ids, "messages": []}

    def search(self, *a: Any, **k: Any) -> list[Any]:
        return []

    def search_read(self, *a: Any, **k: Any) -> list[Any]:
        return []

    def read(self, *a: Any, **k: Any) -> list[Any]:
        return []

    def fields_get(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}


class _RecordingConnection:
    def __init__(self, calls: list[list[list[Any]]]) -> None:
        self._calls = calls

    def get_model(self, name: str) -> _RecordingModel:
        model = _RecordingModel(name, self._calls)
        model.connection = self
        return model


class _ForcedThrottle(throttle_lib.ThrottleController):
    """A real controller whose recommendation is pinned to a fixed factor.

    Keeps every other behaviour (delays, stats, health) real while simulating a
    slow server that asks for a reduced batch size.
    """

    def __init__(self, factor: float) -> None:
        super().__init__()
        self._factor = factor
        self.current_health = SimpleNamespace(name="OVERLOADED")  # type: ignore[assignment]

    def get_batch_size(self, original_batch_size: int) -> int:
        return max(1, int(original_batch_size * self._factor))


# Two moves: one with two lines, one with three. Parent rows carry an id; the
# line rows that follow do not. 'journal_id/id' is empty on line rows, so a move
# split onto two load() calls yields exactly the real failure pair (an unbalanced
# move and a line that misses its journal).
_O2M_CSV = (
    "id,journal_id/id,line_ids/account_id/id,line_ids/debit\n"
    "move_1,j_sales,acc_400,100\n"
    ",,acc_700,-100\n"
    "move_2,j_sales,acc_400,50\n"
    ",,acc_701,-30\n"
    ",,acc_702,-20\n"
)


def _run_o2m(
    tmp_path: Path,
    csv_text: str = _O2M_CSV,
    throttle: throttle_lib.ThrottleController | None = None,
    **kwargs: Any,
) -> list[list[list[Any]]]:
    """Run import_data on account.move (o2m) and return the recorded load() calls."""
    src = tmp_path / "moves.csv"
    src.write_text(csv_text)
    calls: list[list[list[Any]]] = []
    patches = [
        patch(
            "fluvo.import_threaded.conf_lib.get_connection_from_config",
            return_value=_RecordingConnection(calls),
        )
    ]
    if throttle is not None:
        patches.append(
            patch(
                "fluvo.import_threaded.throttle_lib.create_throttle_controller",
                return_value=throttle,
            )
        )
    for p in patches:
        p.start()
    try:
        import_data(
            config="conn.conf",
            model="account.move",
            unique_id_field="id",
            file_csv=str(src),
            separator=",",
            max_connection=1,
            fail_file=str(tmp_path / "fail.csv"),
            o2m=True,
            **kwargs,
        )
    finally:
        for p in patches:
            p.stop()
    return calls


def _assert_no_orphan_line(calls: list[list[list[Any]]]) -> None:
    """No load() call may hold a line row (empty id) without a preceding parent."""
    assert calls, "expected at least one load() call"
    for rows in calls:
        seen_parent = False
        for row in rows:
            if str(row[0]).strip():
                seen_parent = True
            else:
                assert seen_parent, (
                    f"load() received an orphan line with no parent: "
                    f"call={[r[0] or '.' for r in rows]}"
                )


def test_o2m_one_parent_per_load_never_splits_a_move(tmp_path: Path) -> None:
    """One parent per load (the CLI's o2m default) keeps each move whole.

    The CLI applies O2M_DEFAULT_BATCH_SIZE (one parent) when --size is not given;
    a row-based sub-split turned that into one *row* per load, splitting every
    multi-line move.
    """
    calls = _run_o2m(tmp_path, batch_size=1)
    _assert_no_orphan_line(calls)


def test_o2m_small_explicit_size_never_splits_a_move(tmp_path: Path) -> None:
    """An explicit --size smaller than a move's row count still cuts on moves."""
    calls = _run_o2m(tmp_path, batch_size=2)
    _assert_no_orphan_line(calls)


def test_o2m_with_groupby_never_splits_a_move(tmp_path: Path) -> None:
    """The group-affinity path (--groupby) also keeps moves whole."""
    calls = _run_o2m(tmp_path, split_by_cols=["journal_id/id"])
    _assert_no_orphan_line(calls)


def test_o2m_throttled_recommendation_cuts_on_parents(tmp_path: Path) -> None:
    """A slow-server throttle recommendation reduces whole parents, not rows."""
    calls = _run_o2m(tmp_path, batch_size=2, throttle=_ForcedThrottle(0.1))
    _assert_no_orphan_line(calls)


# --- property test for the shared cut-on-parent-boundary helper ---


@pytest.mark.parametrize("size", [1, 2, 3, 5, 50])
def test_batch_on_parent_boundary_never_splits_a_record(size: int) -> None:
    """For any size and line shape, a chunk holds only whole parent records."""
    rng = random.Random(size * 991)  # noqa: S311 - test fixtures, not crypto
    for _ in range(300):
        rows: list[list[Any]] = []
        expected: dict[str, int] = {}
        for m in range(rng.randint(1, 40)):
            mid = f"m{m}"
            n_lines = rng.randint(0, 6)
            rows.append([mid, "x"])
            rows.extend([["", "x"] for _ in range(n_lines)])
            expected[mid] = 1 + n_lines
        chunks = list(batch_on_parent_boundary(rows, size, 0))
        # No chunk starts with a line row (orphan), and at most `size` parents each.
        seen: dict[str, int] = {}
        for ch in chunks:
            assert str(ch[0][0]).strip(), "chunk started with an orphan line"
            assert sum(1 for r in ch if str(r[0]).strip()) <= size
            cur = None
            for r in ch:
                if str(r[0]).strip():
                    cur = r[0]
                assert cur is not None
                seen[cur] = seen.get(cur, 0) + 1
        # Every record appears exactly once, with all its rows.
        assert seen == expected
