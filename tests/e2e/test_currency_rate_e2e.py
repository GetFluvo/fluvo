"""`res.currency.rate` as a loadable prerequisite, then dated FX entries (#425).

Historical multi-currency entries convert at the rate of the entry's date, so the
rate table must be loaded *before* that history — nothing else in the suite
touches ``res.currency.rate``. This covers:

* a synthetic rate series loads as its own step, idempotent on its external ids;
* **derived conversion** — a foreign line that carries only ``amount_currency``
  (no company amount) has its company ``balance`` derived by Odoo at the move
  date's rate (``_inverse_amount_currency``: ``balance = amount_currency /
  currency_rate``), so an entry dated on the later rate converts at it and one
  dated between the two rates converts at the earlier;
* **booked amount preserved** — a line that carries its own booked company amount
  (``debit``) alongside ``amount_currency``, at a rate that deviates from the
  table, is loaded as booked: Odoo keeps both and the move still balances. This is
  the audit-file case (XAF gives both ``amnt`` and ``curAmnt``).

Only the version-stable ``rate`` column is loaded (``company_rate`` /
``inverse_company_rate`` are compute/inverse fields; Odoo 20 even drops them when
``rate`` is given and enforces ``rate > 0``), and the rates are global (empty
``company_id``) so the fixture is company-agnostic across 16-20. Synthetic only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from . import _runtime
from . import assertions as A
from . import generators as G

PREFIX = "fxrate425"
LINE_CTX = {"check_move_validity": False, "tracking_disable": True}

#: Rates for the foreign currency. A move dated after RATE_NEW uses it; one dated
#: between the two uses RATE_OLD.
RATE_OLD = ("2023-06-01", 1.25)
RATE_NEW = ("2024-02-01", 1.60)
DATE_AFTER_NEW = "2024-03-10"  # -> RATE_NEW
DATE_BETWEEN = "2023-09-01"  # after RATE_OLD, before RATE_NEW -> RATE_OLD
AMOUNT_CURRENCY = 160.0  # foreign units


@pytest.fixture(scope="module")
def fx_accounting(odoo_endpoint: dict[str, object], target_db: str, rpc: Any) -> dict:
    """Install ``account``, activate a foreign currency, return journal + accounts.

    Args:
        odoo_endpoint: Managed Odoo endpoint details.
        target_db: The target database name.
        rpc: A connection to the target database.

    Returns:
        dict: ``journal`` id, two non-control ``account`` ids, the activated
        foreign ``currency_xmlid``/``currency_id`` and the ``company_currency_xmlid``.
    """
    if not odoo_endpoint["managed"]:
        pytest.skip("currency-rate test installs 'account'; needs the managed stack")
    _runtime.install_module(target_db, "account")
    _runtime.restart_service("odoo")
    _runtime.wait_http_ready(str(odoo_endpoint["host"]), int(odoo_endpoint["port"]))

    journals = rpc.get_model("account.journal").search([("type", "=", "general")])
    if not journals:
        _runtime.install_module(target_db, "l10n_generic_coa")
        _runtime.restart_service("odoo")
        _runtime.wait_http_ready(str(odoo_endpoint["host"]), int(odoo_endpoint["port"]))
        journals = rpc.get_model("account.journal").search([("type", "=", "general")])
    domain = (
        [("account_type", "not in", ["asset_receivable", "liability_payable"])]
        if "account_type"
        in rpc.get_model("account.account").fields_get(["account_type"])
        else []
    )
    accounts = rpc.get_model("account.account").search(domain, limit=2)
    if not journals or len(accounts) < 2:
        pytest.skip("no chart of accounts / general journal after installing account")

    currency_xmlid, currency_id = _activate_foreign_currency(rpc)
    if currency_id is None:
        pytest.skip("no currency distinct from the company currency to activate")
    company_currency_id = _company_currency_id(rpc)
    company_code = rpc.get_model("res.currency").read([company_currency_id], ["name"])[
        0
    ]["name"]
    return {
        "journal": journals[0],
        "foreign_account": accounts[0],
        "company_account": accounts[1],
        "currency_xmlid": currency_xmlid,
        "currency_id": currency_id,
        "company_currency_xmlid": f"base.{company_code}",
    }


@pytest.fixture(scope="module")
def loaded_rates(
    conn_config: dict[str, Any],
    rpc: Any,
    fx_accounting: dict,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict:
    """Load the rate series once (and prove the load is idempotent).

    Args:
        conn_config: Target connection config.
        rpc: A connection to the target database.
        fx_accounting: The accounting fixture (journal, accounts, currency).
        tmp_path_factory: Session temp-dir factory.

    Returns:
        dict: The ``fx_accounting`` payload, after the rate table is loaded.
    """
    tmp = tmp_path_factory.mktemp("fxrates")
    cx = fx_accounting["currency_xmlid"]
    rate_rows = G.currency_rates(PREFIX, cx, [RATE_OLD, RATE_NEW])
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rate_rows, tmp))
    domain = [
        ["currency_id", "=", fx_accounting["currency_id"]],
        ["name", "=", RATE_NEW[0]],
    ]
    A.assert_db_count(rpc, "res.currency.rate", domain, 1)
    # Re-loading the same series changes nothing (idempotent on the external ids).
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rate_rows, tmp))
    A.assert_db_count(rpc, "res.currency.rate", domain, 1)
    return fx_accounting


def _company_currency_id(rpc: Any) -> int:
    rows = rpc.get_model("res.company").search_read([], ["currency_id"], limit=1)
    return int(rows[0]["currency_id"][0])


def _activate_foreign_currency(rpc: Any) -> tuple[str, int | None]:
    """Activate a currency distinct from the company currency; return its xmlid/id.

    ``active`` is the single, version-stable activation lever on ``res.currency``
    (16-20). We prefer EUR, else USD, else another currency, skipping the
    company's own. Base currencies carry the stable ``base.<CODE>`` external id.
    """
    company_currency = _company_currency_id(rpc)
    for code in ("EUR", "USD", "GBP", "CHF", "JPY"):
        rows = rpc.get_model("res.currency").search_read(
            [("name", "=", code), ("id", "!=", company_currency)],
            ["id"],
            context={"active_test": False},
        )
        if rows:
            cid = int(rows[0]["id"])
            rpc.get_model("res.currency").write([cid], {"active": True})
            return f"base.{code}", cid
    return "", None


def _load(conn: dict, model: str, rows: list[dict], tmp: Path, **kw: Any) -> dict:
    tag = kw.pop("tag", "")
    stem = f"{model.replace('.', '_')}{('_' + tag) if tag else ''}"
    src = str(tmp / f"{stem}.csv")
    header = list({k: None for row in rows for k in row})
    G.write_csv(src, header, rows)
    fail = str(tmp / f"{stem}_fail.csv")
    ok, stats = A.import_with_stats(conn, model, src, fail, **kw)
    assert ok, stats
    return stats


def _load_entry(
    conn: dict,
    rpc: Any,
    tmp: Path,
    fx: dict,
    *,
    mid: str,
    date: str,
    foreign_cells: dict[str, str],
    company_cells: dict[str, str],
) -> dict:
    """Load a two-line move (one foreign line, one company line); return the lines.

    Args:
        conn: Target connection config.
        rpc: A connection to the target database.
        tmp: A temp dir for the CSVs.
        fx: The accounting fixture payload.
        mid: The move external id (also the CSV tag).
        date: The move's accounting date.
        foreign_cells: Extra cells on the foreign-currency line.
        company_cells: Extra cells on the company-currency balancing line.

    Returns:
        dict: ``l1`` and ``l2`` read dicts (foreign and company line) plus the
        move's ``line_ids`` balances, keyed ``l1``/``l2``/``lines``.
    """
    move = [{"id": mid, "ref": mid, "date": date, "journal_id/.id": str(fx["journal"])}]
    foreign = {
        "id": f"{mid}_l1",
        "move_id/id": mid,
        "name": "foreign",
        "account_id/.id": str(fx["foreign_account"]),
        "currency_id/id": fx["currency_xmlid"],
        **foreign_cells,
    }
    company = {
        "id": f"{mid}_l2",
        "move_id/id": mid,
        "name": "company",
        "account_id/.id": str(fx["company_account"]),
        "currency_id/id": fx["company_currency_xmlid"],
        **company_cells,
    }
    A.assert_reconciled(_load(conn, "account.move", move, tmp, tag=mid))
    # Each line in its own CSV: a line's header then holds only the columns it
    # sets, so the derived case carries no empty debit/credit (which Odoo would
    # read as 0 and so skip the amount-currency conversion).
    A.assert_reconciled(
        _load(
            conn, "account.move.line", [foreign], tmp, tag=f"{mid}_l1", context=LINE_CTX
        )
    )
    A.assert_reconciled(
        _load(
            conn, "account.move.line", [company], tmp, tag=f"{mid}_l2", context=LINE_CTX
        )
    )
    fields = ["debit", "credit", "balance", "amount_currency", "currency_rate"]
    l1_id = A.xmlid_to_res_id(rpc, f"__import__.{mid}_l1")
    l2_id = A.xmlid_to_res_id(rpc, f"__import__.{mid}_l2")
    assert l1_id and l2_id, (l1_id, l2_id)
    l1 = rpc.get_model("account.move.line").read([l1_id], fields)[0]
    l2 = rpc.get_model("account.move.line").read([l2_id], fields)[0]
    return {"l1": l1, "l2": l2, "lines": [l1, l2]}


def test_derived_conversion_uses_the_move_dates_rate(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path, loaded_rates: dict
) -> None:
    """A foreign line with only ``amount_currency`` derives its balance at the rate."""
    fx = loaded_rates
    # Dated after RATE_NEW: balance = amount_currency / RATE_NEW.
    after = _load_entry(
        conn_config,
        rpc,
        tmp_path,
        fx,
        mid=f"{PREFIX}_derivednew",
        date=DATE_AFTER_NEW,
        foreign_cells={"amount_currency": repr(AMOUNT_CURRENCY)},
        company_cells={
            "debit": "0",
            "credit": repr(round(AMOUNT_CURRENCY / RATE_NEW[1], 2)),
            "amount_currency": repr(-round(AMOUNT_CURRENCY / RATE_NEW[1], 2)),
        },
    )
    expected_new = round(AMOUNT_CURRENCY / RATE_NEW[1], 2)
    expected_old = round(AMOUNT_CURRENCY / RATE_OLD[1], 2)
    assert abs(after["l1"]["balance"] - expected_new) < 0.02, after["l1"]
    assert abs(after["l1"]["balance"] - expected_old) > 0.02, after["l1"]
    assert abs(after["l1"]["amount_currency"] - AMOUNT_CURRENCY) < 1e-6, after["l1"]
    assert abs(sum(line["balance"] for line in after["lines"])) < 0.02, after

    # Dated between the rates: balance = amount_currency / RATE_OLD.
    between = _load_entry(
        conn_config,
        rpc,
        tmp_path,
        fx,
        mid=f"{PREFIX}_derivedold",
        date=DATE_BETWEEN,
        foreign_cells={"amount_currency": repr(AMOUNT_CURRENCY)},
        company_cells={
            "debit": "0",
            "credit": repr(expected_old),
            "amount_currency": repr(-expected_old),
        },
    )
    assert abs(between["l1"]["balance"] - expected_old) < 0.02, between["l1"]
    assert abs(between["l1"]["balance"] - expected_new) > 0.02, between["l1"]


def test_booked_amount_is_preserved(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path, loaded_rates: dict
) -> None:
    """A line's own booked company amount is kept, even when it deviates from table."""
    fx = loaded_rates
    # The table implies 160/1.60 = 100.00; book it deliberately at a different rate.
    booked = 120.0
    assert abs(booked - AMOUNT_CURRENCY / RATE_NEW[1]) > 1.0  # genuinely deviates
    entry = _load_entry(
        conn_config,
        rpc,
        tmp_path,
        fx,
        mid=f"{PREFIX}_booked",
        date=DATE_AFTER_NEW,
        foreign_cells={
            "debit": repr(booked),
            "credit": "0",
            "amount_currency": repr(AMOUNT_CURRENCY),
        },
        company_cells={
            "debit": "0",
            "credit": repr(booked),
            "amount_currency": repr(-booked),
        },
    )
    # Odoo keeps the file's booked debit and foreign amount; the move still balances.
    assert abs(entry["l1"]["debit"] - booked) < 0.02, entry["l1"]
    assert abs(entry["l1"]["amount_currency"] - AMOUNT_CURRENCY) < 1e-6, entry["l1"]
    assert abs(sum(line["balance"] for line in entry["lines"])) < 0.02, entry
