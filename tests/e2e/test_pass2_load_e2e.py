"""Pass 2 for records that each point at a different existing record.

Such records share no value, so Pass 2 cannot group them into one ``write``.
They are sent as rows of a ``load`` call addressed by database id; when Odoo
refuses a batch, its records are written one by one. Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import assertions as A
from . import generators as G

HEADER = ["id", "name", "email", "is_company"]


def _load_parents(conn: dict[str, Any], tmp: Path, prefix: str, n: int) -> None:
    src = G.write_csv(str(tmp / "parents.csv"), HEADER, G.partners(n, prefix))
    ok, stats = A.import_with_stats(
        conn, "res.partner", src, str(tmp / "parents_fail.csv"), batch_size=50
    )
    assert ok, stats


def test_each_record_links_to_its_own_existing_parent(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path
) -> None:
    """Every child ends up under the parent its row names, and no other."""
    n = 120
    _load_parents(conn_config, tmp_path, "p2lpar", n)
    rows = G.partners(n, "p2lkid", is_company=False)
    for i, row in enumerate(rows):
        row["parent_id/id"] = f"__import__.p2lpar_p{i}"
    src = G.write_csv(str(tmp_path / "kids.csv"), [*HEADER, "parent_id/id"], rows)

    ok, stats = A.import_with_stats(
        conn_config,
        "res.partner",
        src,
        str(tmp_path / "kids_fail.csv"),
        worker=2,
        batch_size=50,
        deferred_fields=["parent_id"],
    )

    assert ok, stats
    assert stats["updated_relations"] == n
    kids = rpc.get_model("res.partner").search_read(
        G.name_domain("p2lkid"), ["name", "parent_id"]
    )
    assert len(kids) == n
    for kid in kids:
        number = kid["name"].rsplit(" ", 1)[1]
        assert kid["parent_id"], kid
        assert kid["parent_id"][1].startswith(f"p2lpar Partner {number}"), kid


def test_one_refused_record_does_not_fail_its_batch(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path
) -> None:
    """A record Odoo refuses is named in the fail file; its neighbours are linked."""
    n = 30
    _load_parents(conn_config, tmp_path, "p2rpar", n)
    rows = G.partners(n, "p2rkid", is_company=False)
    for i, row in enumerate(rows):
        row["parent_id/id"] = f"__import__.p2rpar_p{i}"
    rows[7]["parent_id/id"] = rows[7]["id"]  # its own parent: a recursion
    src = G.write_csv(str(tmp_path / "kids.csv"), [*HEADER, "parent_id/id"], rows)
    fail = tmp_path / "kids_fail.csv"

    ok, stats = A.import_with_stats(
        conn_config,
        "res.partner",
        src,
        str(fail),
        batch_size=30,
        deferred_fields=["parent_id"],
    )

    assert not ok
    assert stats["updated_relations"] == n - 1
    linked = rpc.get_model("res.partner").search_count(
        [*G.name_domain("p2rkid"), ["parent_id", "!=", False]]
    )
    assert linked == n - 1
    failed = fail.read_text().splitlines()[1:]
    assert len(failed) == 1 and "p2rkid_p7" in failed[0]
