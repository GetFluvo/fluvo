"""End-to-end adoption by a natural key against a real Odoo (ADR 0004).

These prove the behaviour the unit tests mock: a record that already exists in
Odoo under a different identity is given the file's external id by ``fluvo
adopt``, and a following import then *updates* it instead of creating a
duplicate. The commercial-entity ``vat`` pitfall, the ambiguous-key fail file,
and the second-run no-op are each exercised against the live database.
"""

from __future__ import annotations

from typing import Any

from fluvo.lib import adopt

from . import assertions as A
from . import generators as G


def _scope(rpc: Any) -> dict[str, Any]:
    """Scope adoption to the first company, dodging the multi-company guard.

    A stray second company from another session-scoped test would otherwise make
    the company-aware guard refuse an unscoped run.

    Args:
        rpc: The target Odoo connection.

    Returns:
        dict[str, Any]: A context with ``allowed_company_ids`` set.
    """
    company_id = rpc.get_model("res.company").search([])[0]
    return {"allowed_company_ids": [company_id]}


def _vat_domain(vat: str) -> list[Any]:
    """A search domain matching partners with this vat."""
    return [["vat", "=", vat]]


def test_adopt_then_import_updates_without_duplicating(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Any
) -> None:
    """Scenario: a pre-existing record is adopted, then updated — no duplicate.

    A partner is created directly in Odoo (so it has no fluvo external id), then
    a file carrying a *different* external id but the same ``vat`` is adopted and
    imported. The database must still hold exactly one partner for that vat, now
    reachable by the file's external id.
    """
    vat = "E2EADOPT_one"
    existing = rpc.get_model("res.partner").create(
        {"name": "E2E adopt original", "vat": vat, "is_company": True}
    )
    assert A.count(rpc, "res.partner", _vat_domain(vat)) == 1

    ext_id = "__import__.e2e_adopt_one"
    rows = [{"id": ext_id, "name": "E2E adopt original", "vat": vat}]
    header = ["id", "name", "vat"]

    result = adopt.run_adopt(
        rpc,
        "res.partner",
        rows,
        header,
        ["vat"],
        context=_scope(rpc),
        fail_file=str(tmp_path / "adopt_fail.csv"),
        log_file=str(tmp_path / "adopt_log.csv"),
    )
    assert result == {ext_id: existing}
    assert A.xmlid_to_res_id(rpc, ext_id) == existing

    # The import now finds the id and updates in place.
    csv_path = G.write_csv(str(tmp_path / "load.csv"), header, rows)
    success, stats = A.import_with_stats(
        conn_config, "res.partner", csv_path, str(tmp_path / "import_fail.csv")
    )
    assert success
    A.assert_reconciled(stats)
    assert A.count(rpc, "res.partner", _vat_domain(vat)) == 1


def test_a_contact_sharing_the_company_vat_is_not_a_second_match(
    rpc: Any, tmp_path: Any
) -> None:
    """Scenario: only the parentless company is adopted, not its contact.

    Odoo copies ``vat`` from the commercial entity to its contacts, so a key on
    ``vat`` would otherwise match the company *and* each contact. Adoption reads
    only parentless records, so the key stays unambiguous and the company is
    adopted exactly once.
    """
    vat = "E2EADOPT_contact"
    company = rpc.get_model("res.partner").create(
        {"name": "E2E adopt company", "vat": vat, "is_company": True}
    )
    rpc.get_model("res.partner").create(
        {"name": "E2E adopt contact", "vat": vat, "parent_id": company}
    )
    assert A.count(rpc, "res.partner", _vat_domain(vat)) == 2

    ext_id = "__import__.e2e_adopt_company"
    rows = [{"id": ext_id, "name": "E2E adopt company", "vat": vat}]
    result = adopt.run_adopt(
        rpc,
        "res.partner",
        rows,
        ["id", "name", "vat"],
        ["vat"],
        context=_scope(rpc),
        fail_file=str(tmp_path / "adopt_fail.csv"),
        log_file=str(tmp_path / "adopt_log.csv"),
    )
    assert result == {ext_id: company}
    assert A.xmlid_to_res_id(rpc, ext_id) == company


def test_an_ambiguous_key_goes_to_the_fail_file(rpc: Any, tmp_path: Any) -> None:
    """Scenario: two parentless records share the key — nothing is adopted.

    The row lands in the fail file with a reason, and the file's external id is
    not written anywhere.
    """
    vat = "E2EADOPT_ambi"
    rpc.get_model("res.partner").create(
        {"name": "E2E adopt ambi A", "vat": vat, "is_company": True}
    )
    rpc.get_model("res.partner").create(
        {"name": "E2E adopt ambi B", "vat": vat, "is_company": True}
    )

    ext_id = "__import__.e2e_adopt_ambi"
    rows = [{"id": ext_id, "name": "E2E adopt ambi", "vat": vat}]
    fail_file = tmp_path / "adopt_fail.csv"
    result = adopt.run_adopt(
        rpc,
        "res.partner",
        rows,
        ["id", "name", "vat"],
        ["vat"],
        context=_scope(rpc),
        fail_file=str(fail_file),
        log_file=str(tmp_path / "adopt_log.csv"),
    )
    assert result == {}
    assert A.xmlid_to_res_id(rpc, ext_id) is None
    failed = A.read_fail_file(str(fail_file))
    assert len(failed) == 1 and failed[0]["id"] == ext_id
    assert "_ADOPT_REASON" in failed[0]


def test_an_archived_record_is_excluded_by_default_included_on_opt_in(
    rpc: Any, tmp_path: Any
) -> None:
    """Scenario: archived records are excluded by default, opt-in to include (§3).

    On a re-implementation an archived record is usually old test data, so by
    default it is not matched (the row stays a create). ``include_archived``
    opts in and adopts it, without creating a live duplicate.
    """
    vat = "E2EADOPT_arch"
    archived = rpc.get_model("res.partner").create(
        {"name": "E2E adopt archived", "vat": vat, "is_company": True, "active": False}
    )
    # Invisible to a default search; present when archived records are included.
    assert A.count(rpc, "res.partner", _vat_domain(vat)) == 0
    assert (
        A.count(
            rpc, "res.partner", [*_vat_domain(vat), ["active", "in", [True, False]]]
        )
        == 1
    )

    ext_id = "__import__.e2e_adopt_arch"
    rows = [{"id": ext_id, "name": "E2E adopt archived", "vat": vat}]

    # Default: the archived record is not matched, so nothing is adopted for it.
    default_result = adopt.run_adopt(
        rpc,
        "res.partner",
        rows,
        ["id", "name", "vat"],
        ["vat"],
        context=_scope(rpc),
        fail_file=str(tmp_path / "adopt_fail.csv"),
        log_file=str(tmp_path / "adopt_log.csv"),
    )
    assert ext_id not in default_result

    # Opt in: the archived record is matched and adopted; no live duplicate.
    result = adopt.run_adopt(
        rpc,
        "res.partner",
        rows,
        ["id", "name", "vat"],
        ["vat"],
        context=_scope(rpc),
        include_archived=True,
        fail_file=str(tmp_path / "adopt_fail.csv"),
        log_file=str(tmp_path / "adopt_log.csv"),
    )
    assert result == {ext_id: archived}
    assert A.xmlid_to_res_id(rpc, ext_id) == archived
    assert A.count(rpc, "res.partner", _vat_domain(vat)) == 0


def test_a_second_adopt_run_is_a_no_op(rpc: Any, tmp_path: Any) -> None:
    """Scenario: once an id is adopted, re-running adopt writes nothing more.

    The id is now known to the target, so the row is a plain update, not an
    adoption; no further ir.model.data row is created.
    """
    vat = "E2EADOPT_noop"
    existing = rpc.get_model("res.partner").create(
        {"name": "E2E adopt noop", "vat": vat, "is_company": True}
    )
    ext_id = "__import__.e2e_adopt_noop"
    rows = [{"id": ext_id, "name": "E2E adopt noop", "vat": vat}]
    kwargs: dict[str, Any] = {
        "context": _scope(rpc),
        "fail_file": str(tmp_path / "adopt_fail.csv"),
        "log_file": str(tmp_path / "adopt_log.csv"),
    }

    first = adopt.run_adopt(
        rpc, "res.partner", rows, ["id", "name", "vat"], ["vat"], **kwargs
    )
    assert first == {ext_id: existing}

    before = A.count(rpc, "ir.model.data", [["name", "=", "e2e_adopt_noop"]])
    second = adopt.run_adopt(
        rpc, "res.partner", rows, ["id", "name", "vat"], ["vat"], **kwargs
    )
    after = A.count(rpc, "ir.model.data", [["name", "=", "e2e_adopt_noop"]])
    assert second == {}
    assert before == after == 1
