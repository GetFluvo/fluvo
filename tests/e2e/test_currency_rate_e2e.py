"""`res.currency.rate` as a loadable prerequisite, then a dated FX entry (#425).

Historical multi-currency entries convert at the rate of the entry's date, so the
rate table must be loaded *before* that history — nothing else in the suite
touches ``res.currency.rate``. This covers the smallest meaningful slice:

* a synthetic rate series loads as its own step (idempotent on its external ids);
* a journal entry dated on the later rate carries a foreign-currency line, and
  Odoo computes that line's ``currency_rate`` from the **move date** against the
  loaded table — so the entry converts at the date's rate, not another date's.

Only the version-stable ``rate`` column is loaded (``company_rate`` /
``inverse_company_rate`` are compute/inverse fields; Odoo 20 even drops them when
``rate`` is given), and the rates are global (empty ``company_id``) so the fixture
is company-agnostic across 16-20. Synthetic data only.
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

#: Two rates for the foreign currency; the move is dated on the later one.
RATE_OLD = ("2023-06-01", 1.25)
RATE_NEW = ("2024-02-01", 1.60)
MOVE_DATE = "2024-03-10"  # after RATE_NEW, before any later rate -> uses RATE_NEW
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
    src = str(tmp / f"{model.replace('.', '_')}.csv")
    header = list({k: None for row in rows for k in row})
    G.write_csv(src, header, rows)
    fail = str(tmp / f"{model.replace('.', '_')}_fail.csv")
    ok, stats = A.import_with_stats(conn, model, src, fail, **kw)
    assert ok, stats
    return stats


def test_rate_series_loads_and_dated_entry_converts_at_its_date(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path, fx_accounting: dict
) -> None:
    """Load the rate table, then a dated FX entry that converts at the date's rate."""
    cx = fx_accounting["currency_xmlid"]

    # Step 1 — the rate table loads as its own prerequisite step.
    rate_rows = G.currency_rates(PREFIX, cx, [RATE_OLD, RATE_NEW])
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rate_rows, tmp_path))
    A.assert_db_count(
        rpc,
        "res.currency.rate",
        [
            ["currency_id", "=", fx_accounting["currency_id"]],
            ["name", "=", RATE_NEW[0]],
        ],
        1,
    )

    # Re-loading the same series is a no-op (idempotent on the external ids).
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rate_rows, tmp_path))
    A.assert_db_count(
        rpc,
        "res.currency.rate",
        [
            ["currency_id", "=", fx_accounting["currency_id"]],
            ["name", "=", RATE_NEW[0]],
        ],
        1,
    )

    # Step 2 — a dated multi-currency entry. Odoo derives its currency_rate from
    # the move date (MOVE_DATE is after RATE_NEW), i.e. the later rate.
    company_amount = round(AMOUNT_CURRENCY / RATE_NEW[1], 2)
    moves, lines = G.multicurrency_move_lines(
        PREFIX,
        date=MOVE_DATE,
        journal_id=fx_accounting["journal"],
        foreign_account_id=fx_accounting["foreign_account"],
        company_account_id=fx_accounting["company_account"],
        currency_xmlid=cx,
        company_currency_xmlid=fx_accounting["company_currency_xmlid"],
        amount_currency=AMOUNT_CURRENCY,
        company_amount=company_amount,
    )
    A.assert_reconciled(_load(conn_config, "account.move", moves, tmp_path))
    A.assert_reconciled(
        _load(conn_config, "account.move.line", lines, tmp_path, context=LINE_CTX)
    )
    # Both lines must land (the balancing line carries the company currency, so no
    # "missing required currency_id"), and the entry balances in company currency.
    move_id = A.xmlid_to_res_id(rpc, f"__import__.{PREFIX}_mcmove")
    assert move_id, "move not loaded"
    move_lines = rpc.get_model("account.move.line").search_read(
        [["move_id", "=", move_id]], ["balance"]
    )
    assert len(move_lines) == 2, move_lines
    assert abs(sum(line["balance"] for line in move_lines)) < 0.02, move_lines

    line_id = A.xmlid_to_res_id(rpc, f"__import__.{PREFIX}_mcmove_l1")
    assert line_id, "foreign line not loaded"
    rec = rpc.get_model("account.move.line").read(
        [line_id], ["currency_rate", "amount_currency", "balance", "currency_id"]
    )[0]

    # currency_rate = company-currency -> document-currency, taken at the move
    # date. It must equal the rate we loaded for RATE_NEW, and differ from RATE_OLD.
    assert abs(rec["currency_rate"] - RATE_NEW[1]) < 1e-4, rec
    assert abs(rec["currency_rate"] - RATE_OLD[1]) > 1e-4, rec
    # The foreign amount reconciles with the company balance at that rate.
    assert abs(rec["amount_currency"] - AMOUNT_CURRENCY) < 1e-6, rec
    assert abs(rec["balance"] * rec["currency_rate"] - rec["amount_currency"]) < 0.02, (
        rec
    )
    assert int(rec["currency_id"][0]) == fx_accounting["currency_id"], rec
