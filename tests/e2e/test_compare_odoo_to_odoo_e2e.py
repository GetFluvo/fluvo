"""`fluvo compare --against-connection` between two real Odoo databases (#350).

The unit suite stubs both exports, so what is unproven there is the part that
matters on a migration: two **live** instances, read over RPC in the same run,
with every value coming back in whatever representation each instance chose.

The bar is the same as #298's: the only differences reported are the ones that
are really there. A second test closes one of them with a fix file, which is the
whole "compare, then fix" loop running source-Odoo to target-Odoo.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl

from fluvo import load_dataframe
from fluvo.lib.compare import DUTCH, CompareOptions, run_compare

from . import assertions as A

MODEL = "res.partner"
PREFIX = "o2o"
_FIELDS = "name,active,color,partner_latitude,type"

# Four refs exist on both sides, one only on the source (not migrated), one only
# on the target (created after the cut-over).
_SHARED = ["0020", "0021", "0022", "0023"]
_SOURCE_ONLY = ["0024"]
_TARGET_ONLY = ["0025"]
#: A latitude whose dot a Dutch reading would take for a thousands separator,
#: turning 1.234 into one thousand two hundred and thirty-four. Both sides are
#: Odoo, so neither side may be read that way.
_TRAP_LATITUDE = 1.234
_COLORS = {"0020": 0, "0021": 3, "0022": 0, "0023": 7, "0024": 1, "0025": 2}
_ACTIVE = {"0020": True, "0021": False, "0022": True, "0023": True, "0024": False}
#: The one genuine difference: this partner was renamed in the target.
_RENAMED = "0022"


def _domain(refs: list[str]) -> list[Any]:
    """Scope a read to this test's partners, archived ones included."""
    return [["ref", "in", refs], ["active", "in", [True, False]]]


def _seed(
    config: dict[str, Any], refs: list[str], *, rename: str | None = None
) -> None:
    """Load one side's partners."""
    frame = pl.DataFrame(
        {
            "id": [f"{PREFIX}_{ref}" for ref in refs],
            "name": [
                f"{PREFIX} partner {ref}" + (" RENAMED" if ref == rename else "")
                for ref in refs
            ],
            "ref": refs,
            "active": [_ACTIVE.get(ref, True) for ref in refs],
            "type": ["contact"] * len(refs),
            "color": [_COLORS[ref] for ref in refs],
            "partner_latitude": [_TRAP_LATITUDE] * len(refs),
            "country_id/id": ["base.nl"] * len(refs),
        }
    )
    ok, stats = load_dataframe(frame, config, MODEL)
    assert ok, f"seeding failed: {stats}"


def _compare(
    source_config: dict[str, Any], target_config: dict[str, Any], **kwargs: Any
) -> Any:
    """Compare the two instances over this test's partners only."""
    all_refs = _SHARED + _SOURCE_ONLY + _TARGET_ONLY
    return run_compare(
        config=target_config,
        model=MODEL,
        file=None,
        key="ref",
        against_connection=source_config,
        fields=_FIELDS,
        domain=_domain(all_refs),
        # A caller may well pass the spreadsheet default; it must not be applied
        # to an Odoo source, or _TRAP_LATITUDE reads as 1234 on one side only.
        options=CompareOptions(locale=DUTCH, date_order="dmy"),
        fmt="table",
        **kwargs,
    )


def test_two_live_instances_report_only_the_real_drift(
    conn_config_source: dict[str, Any],
    conn_config: dict[str, Any],
    rpc_source: Any,
    rpc: Any,
) -> None:
    """The acceptance bar of #350, against two live Odoo databases."""
    _seed(conn_config_source, _SHARED + _SOURCE_ONLY)
    _seed(conn_config, _SHARED + _TARGET_ONLY, rename=_RENAMED)
    A.assert_db_count(
        rpc_source, MODEL, _domain(_SHARED + _SOURCE_ONLY), len(_SHARED) + 1
    )
    A.assert_db_count(rpc, MODEL, _domain(_SHARED + _TARGET_ONLY), len(_SHARED) + 1)

    result = _compare(conn_config_source, conn_config)

    # Every row of both sides lands in exactly one bucket.
    assert result.stats.matched_records == len(_SHARED)
    assert result.stats.only_in_source == len(_SOURCE_ONLY)
    assert result.stats.only_in_target == len(_TARGET_ONLY)
    assert result.stats.duplicate_source_keys == 0
    assert result.stats.duplicate_target_keys == 0
    assert result.stats.unkeyed_source_rows == 0
    assert result.stats.unkeyed_target_rows == 0

    # And of the matched records, exactly one cell really differs.
    assert result.stats.differing_records == 1
    assert result.stats.differing_cells == 1
    assert result.differences["field"].to_list() == ["name"]
    assert result.differences["ref"].to_list() == [_RENAMED]
    assert "RENAMED" in result.differences["target_value"].to_list()[0]
    assert result.stats.identical_records == len(_SHARED) - 1


def _all_export_ids(rpc_side: Any) -> int:
    """Count every ``__export__`` ir.model.data row — a compare must mint none."""
    return A.count(rpc_side, "ir.model.data", [["module", "=", "__export__"]])


def test_a_compare_mints_no_export_ids_in_the_source(
    conn_config_source: dict[str, Any],
    conn_config: dict[str, Any],
    rpc_source: Any,
    rpc: Any,
) -> None:
    """A compare only reads, so it must never write ids into either instance.

    Odoo's ``export_data`` mints and stores an ``__export__`` id in ir.model.data
    for every exported record that has none — a silent write to what is usually
    production. With ``--key id`` the records are matched on that external id,
    which is exactly where ``export_data`` would be reached, on the source and the
    target alike. Both reads are forced onto the read path instead, so neither
    instance's ir.model.data row count moves.
    """
    orphans = ["o2o_orphan_1", "o2o_orphan_2", "o2o_orphan_3"]
    for rpc_side in (rpc_source, rpc):
        partner = rpc_side.get_model(MODEL)
        for ref in orphans:
            # A direct create, unlike a load, leaves the record without an xml-id.
            partner.create({"name": f"{PREFIX} {ref}", "ref": ref})

    before_src = _all_export_ids(rpc_source)
    before_tgt = _all_export_ids(rpc)
    run_compare(
        config=conn_config,
        model=MODEL,
        file=None,
        key="id",
        against_connection=conn_config_source,
        fields="name",
        domain=[["ref", "in", orphans]],
        options=CompareOptions(locale=DUTCH, date_order="dmy"),
        fmt="table",
    )
    assert _all_export_ids(rpc_source) == before_src, "the source was written to"
    assert _all_export_ids(rpc) == before_tgt, "the target was written to"


def test_comparing_a_relation_id_mints_no_ids_for_the_related_records(
    conn_config_source: dict[str, Any],
    conn_config: dict[str, Any],
    rpc_source: Any,
    rpc: Any,
) -> None:
    """A ``field/id`` compare must not mint ids for the *related* records either.

    Reading ``category_id/id`` with ``export_data`` would mint an ``__export__``
    id for every related tag that has none — here a tag created directly on the
    source, with no xml-id. The read path enriches external ids read-only, so the
    tag is left without one rather than written.
    """
    tags = rpc_source.get_model("res.partner.category")
    tag = tags.create({"name": f"{PREFIX} idtag"})
    rpc_source.get_model(MODEL).create(
        {"name": f"{PREFIX} 0040", "ref": "0040", "category_id": [(6, 0, [tag])]}
    )
    rpc.get_model(MODEL).create({"name": f"{PREFIX} 0040", "ref": "0040"})

    before_src = _all_export_ids(rpc_source)
    before_tgt = _all_export_ids(rpc)
    run_compare(
        config=conn_config,
        model=MODEL,
        file=None,
        key="ref",
        against_connection=conn_config_source,
        fields="category_id/id",
        domain=[["ref", "=", "0040"]],
        options=CompareOptions(locale=DUTCH, date_order="dmy"),
        fmt="table",
    )
    assert _all_export_ids(rpc_source) == before_src, "a related id was minted"
    assert _all_export_ids(rpc) == before_tgt, "a related id was minted in the target"


def test_reading_a_relation_leaves_no_export_ids_in_the_source(
    conn_config_source: dict[str, Any],
    conn_config: dict[str, Any],
    rpc_source: Any,
    rpc: Any,
) -> None:
    """A compare must never describe the source database it only reads.

    A relation field's external id is read on both sides. Odoo's ``export_data``
    would *mint and store* ``__export__`` ids in the (usually production) source.
    The source is instead read in the same read+enrich mode as the target, so that
    never happens, even beside a plain field or a selection field.
    """
    _seed(conn_config_source, _SHARED)
    _seed(conn_config, _SHARED, rename=_RENAMED)

    before = _all_export_ids(rpc_source)

    # A relation field read beside a plain field: the export_data trap.
    plain = run_compare(
        config=conn_config,
        model=MODEL,
        file=None,
        key="ref",
        against_connection=conn_config_source,
        fields="name,country_id",
        domain=_domain(_SHARED),
        options=CompareOptions(locale=DUTCH, date_order="dmy"),
        fmt="table",
    )
    assert plain.stats.matched_records == len(_SHARED)
    assert _all_export_ids(rpc_source) == before, "the source was written to"

    # A relation field read beside a selection field: the read-method trap.
    mixed = run_compare(
        config=conn_config,
        model=MODEL,
        file=None,
        key="ref",
        against_connection=conn_config_source,
        fields="type,country_id",
        domain=_domain(_SHARED),
        options=CompareOptions(locale=DUTCH, date_order="dmy"),
        fmt="table",
    )
    assert mixed.stats.matched_records == len(_SHARED)
    assert _all_export_ids(rpc_source) == before


def test_a_fix_file_from_the_source_instance_closes_the_difference(
    conn_config_source: dict[str, Any],
    conn_config: dict[str, Any],
    rpc: Any,
) -> None:
    """The compare-review-import loop, with the source values coming from an Odoo."""
    fixes = Path(__file__).parent / "_o2o_fixes.csv"
    try:
        result = _compare(conn_config_source, conn_config, write_fixes=str(fixes))
        assert result.stats.differing_records == 1
        assert fixes.exists(), "no fix file was written"

        frame = pl.read_csv(fixes, separator=";", infer_schema_length=0)
        # One update for the renamed partner and, since #428, one create for the
        # partner only the source has.
        assert sorted(frame["_ACTION"].to_list()) == ["create", "update"]
        assert set(frame["_APPLY"].to_list()) == {"1"}
        ok, stats = load_dataframe(frame, conn_config, MODEL)
        assert ok, f"loading the fix file failed: {stats}"

        after = _compare(conn_config_source, conn_config)
        assert after.stats.differing_cells == 0
        assert after.stats.only_in_source == 0
        assert after.stats.identical_records == len(_SHARED) + len(_SOURCE_ONLY)

        # Loading the same file again updates; it never duplicates the create.
        ok, _ = load_dataframe(frame, conn_config, MODEL)
        assert ok
        A.assert_db_count(rpc, MODEL, _domain(_SOURCE_ONLY), len(_SOURCE_ONLY))
    finally:
        fixes.unlink(missing_ok=True)


_TAG_MODEL = "res.partner.category"


def _seed_tagged_partner(config: dict[str, Any], *, filler: bool) -> None:
    """Seed two tags (by xml-id) and a partner that carries both.

    ``filler`` loads a throwaway tag first, so the two shared tags land on
    different database ids than they do on the other instance — the condition a
    cross-instance many2many comparison must survive.
    """
    tag_ids = (["o2o_tag_filler"] if filler else []) + ["o2o_tag_vip", "o2o_tag_b2b"]
    tags = pl.DataFrame({"id": tag_ids, "name": [f"{PREFIX} tag {t}" for t in tag_ids]})
    ok, stats = load_dataframe(tags, config, _TAG_MODEL)
    assert ok, f"seeding tags failed: {stats}"
    partner = pl.DataFrame(
        {
            "id": [f"{PREFIX}_0030"],
            "name": [f"{PREFIX} partner 0030"],
            "ref": ["0030"],
            # Odoo's load reads a many2many as a comma-separated list of xml-ids.
            "category_id/id": ["o2o_tag_vip,o2o_tag_b2b"],
        }
    )
    ok, stats = load_dataframe(partner, config, MODEL)
    assert ok, f"seeding the tagged partner failed: {stats}"


def test_a_many2many_matches_on_its_members_not_their_database_ids(
    conn_config_source: dict[str, Any],
    conn_config: dict[str, Any],
    rpc_source: Any,
    rpc: Any,
) -> None:
    """The same tags on two instances are equal though their db ids differ.

    A many2many comes back from each instance as its own raw database ids, which
    never line up across a migration. Compared on the set of the members' external
    ids, the two sides are equal; the filler tag on one side forces the ids apart
    so a database-id comparison would wrongly report a difference.
    """
    _seed_tagged_partner(conn_config_source, filler=False)
    _seed_tagged_partner(conn_config, filler=True)

    result = run_compare(
        config=conn_config,
        model=MODEL,
        file=None,
        key="ref",
        against_connection=conn_config_source,
        fields="category_id",
        domain=[["ref", "=", "0030"]],
        options=CompareOptions(locale=DUTCH, date_order="dmy"),
        fmt="table",
    )
    assert result.stats.matched_records == 1
    assert result.stats.differing_cells == 0
    assert result.stats.id_equal_cells == 1
