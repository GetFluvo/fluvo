"""The rate table is a prerequisite for dated orders too (#425, #427 follow-up).

``sale.order`` and ``purchase.order`` both store a ``currency_rate``, computed at
create (``precompute``) from ``res.currency.rate`` at the order's ``date_order``.
The compute depends only on ``(currency_id, date_order, company_id)`` — never on
``res.currency.rate`` — so rows loaded *after* an order is created do not
re-trigger it. This module proves, on a real Odoo:

* a foreign order imported after the rate series stores the rate of its order
  date (tested on both sides of a rate change), and its amounts stay in the
  order currency (not converted to company currency);
* an order imported *before* any rate for its currency exists falls back to
  ``1.0``, and loading the rate afterwards does **not** correct the stored
  ``currency_rate`` — only an order imported after the rate carries it. So the
  rates must be loaded first.

The sale order takes its currency from its pricelist (``currency_id`` is derived
from ``pricelist_id`` on 16-20; on 17+ it is a readonly computed field), so a
foreign-currency ``product.pricelist`` is created and set on the order. The
purchase order's ``currency_id`` is writable directly on every version, so it is
set on the order. Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from . import _runtime
from . import assertions as A
from . import generators as G

PREFIX = "fxorder425"

#: Rates for the shared foreign currency. An order dated after RATE_NEW stores
#: it; one dated between the two stores RATE_OLD.
RATE_OLD = ("2023-06-01", 1.25)
RATE_NEW = ("2024-02-01", 1.60)
DATE_AFTER_NEW = "2024-03-10"  # strictly after RATE_NEW -> RATE_NEW on 16-20
DATE_BETWEEN = "2023-09-01"  # after RATE_OLD, before RATE_NEW -> RATE_OLD
LATE_RATE = ("2023-09-01", 1.40)  # loaded late, for the second currency
PRICE = 100.0  # order-currency units on the single line


@pytest.fixture(scope="module")
def fx_orders(
    odoo_endpoint: dict[str, object], target_db: str, rpc: Any
) -> dict[str, Any]:
    """Install account+sale+purchase; make two foreign currencies, a product, etc.

    Args:
        odoo_endpoint: Managed Odoo endpoint details.
        target_db: The target database name.
        rpc: A connection to the target database.

    Returns:
        dict[str, Any]: ids/xmlids for the shared foreign currency and pricelist,
        a second rate-free foreign currency, a product, a partner and the
        company currency code.
    """
    if not odoo_endpoint["managed"]:
        pytest.skip("order currency-rate test installs sale/purchase; needs managed")
    _runtime.install_module(target_db, "account,sale,purchase")
    _runtime.restart_service("odoo")
    _runtime.wait_http_ready(str(odoo_endpoint["host"]), int(odoo_endpoint["port"]))

    company_currency = _company_currency_id(rpc)
    shared = _activate(rpc, exclude={company_currency})
    if shared is None:
        pytest.skip("no currency distinct from the company currency to activate")
    second = _activate(rpc, exclude={company_currency, shared[1]})
    if second is None:
        pytest.skip("no second foreign currency to activate for the no-rate case")

    product = rpc.get_model("product.product").create(
        {
            "name": f"{PREFIX} product",
            "sale_ok": True,
            "purchase_ok": True,
            "list_price": PRICE,
            "standard_price": PRICE,
        }
    )
    partner = rpc.get_model("res.partner").create({"name": f"{PREFIX} partner"})
    pricelist = rpc.get_model("product.pricelist").create(
        {"name": f"{PREFIX} foreign pricelist", "currency_id": shared[1]}
    )
    return {
        "currency_xmlid": shared[0],
        "currency_id": shared[1],
        "second_currency_id": second[1],
        "second_currency_xmlid": second[0],
        "pricelist": pricelist,
        "product": product,
        "partner": partner,
    }


@pytest.fixture(scope="module")
def loaded_order_rates(
    conn_config: dict[str, Any],
    rpc: Any,
    fx_orders: dict[str, Any],
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, Any]:
    """Load the rate series for the shared currency once, idempotently.

    Args:
        conn_config: Target connection config.
        rpc: A connection to the target database.
        fx_orders: The order fixture payload.
        tmp_path_factory: Session temp-dir factory.

    Returns:
        dict[str, Any]: The ``fx_orders`` payload, after the rates are loaded.
    """
    tmp = tmp_path_factory.mktemp("fxorderrates")
    rows = G.currency_rates(PREFIX, fx_orders["currency_xmlid"], [RATE_OLD, RATE_NEW])
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rows, tmp))
    domain = [
        ["currency_id", "=", fx_orders["currency_id"]],
        ["name", "=", RATE_NEW[0]],
    ]
    A.assert_db_count(rpc, "res.currency.rate", domain, 1)
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rows, tmp))
    A.assert_db_count(rpc, "res.currency.rate", domain, 1)
    return fx_orders


def _company_currency_id(rpc: Any) -> int:
    rows = rpc.get_model("res.company").search_read([], ["currency_id"], limit=1)
    return int(rows[0]["currency_id"][0])


def _activate(rpc: Any, *, exclude: set[int]) -> tuple[str, int] | None:
    """Activate the first candidate currency not in ``exclude``; return xmlid/id.

    Args:
        rpc: A connection to the target database.
        exclude: Currency ids to skip (company currency, already-picked ones).

    Returns:
        tuple[str, int] | None: ``(base.<CODE>, id)`` or None if none is free.
    """
    for code in ("EUR", "USD", "GBP", "CHF", "JPY", "AUD", "CAD"):
        rows = rpc.get_model("res.currency").search_read(
            [("name", "=", code)], ["id"], context={"active_test": False}
        )
        if rows and int(rows[0]["id"]) not in exclude:
            cid = int(rows[0]["id"])
            rpc.get_model("res.currency").write([cid], {"active": True})
            return f"base.{code}", cid
    return None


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


def _read_order(rpc: Any, model: str, oid: str) -> dict[str, Any]:
    """Read an imported order's currency fields by external id.

    Args:
        rpc: A connection to the target database.
        model: ``sale.order`` or ``purchase.order``.
        oid: The order's external id (without the ``__import__.`` prefix).

    Returns:
        dict[str, Any]: ``currency_id`` (db id), ``currency_rate``,
        ``amount_untaxed`` and ``amount_total``.
    """
    rid = A.xmlid_to_res_id(rpc, f"__import__.{oid}")
    assert rid, oid
    row = rpc.get_model(model).read(
        [rid], ["currency_id", "currency_rate", "amount_untaxed", "amount_total"]
    )[0]
    row["currency_id"] = int(row["currency_id"][0]) if row["currency_id"] else None
    return row


def _import_sale_order(
    conn: dict, rpc: Any, tmp: Path, fx: dict, *, oid: str, date: str, line: bool = True
) -> dict[str, Any]:
    """Import a foreign-currency sale order (currency via its pricelist).

    Args:
        conn: Target connection config.
        rpc: A connection to the target database.
        tmp: A temp dir for the CSVs.
        fx: The order fixture payload.
        oid: The order external id.
        date: ``date_order`` (date part; midnight is appended).
        line: Whether to add one order line priced in the order currency.

    Returns:
        dict[str, Any]: The read-back order (see :func:`_read_order`).
    """
    order = [
        {
            "id": oid,
            "date_order": f"{date} 00:00:00",
            "partner_id/.id": str(fx["partner"]),
            "pricelist_id/.id": str(fx["pricelist"]),
        }
    ]
    A.assert_reconciled(_load(conn, "sale.order", order, tmp, tag=oid))
    if line:
        rows = [
            {
                "id": f"{oid}_l",
                "order_id/id": oid,
                "product_id/.id": str(fx["product"]),
                "name": f"{PREFIX} line",
                "product_uom_qty": "1",
                "price_unit": repr(PRICE),
            }
        ]
        A.assert_reconciled(_load(conn, "sale.order.line", rows, tmp, tag=f"{oid}_l"))
    return _read_order(rpc, "sale.order", oid)


def _import_purchase_order(
    conn: dict,
    rpc: Any,
    tmp: Path,
    fx: dict,
    *,
    oid: str,
    date: str,
    currency_id: int,
    line: bool = True,
) -> dict[str, Any]:
    """Import a foreign-currency purchase order (currency set directly).

    Args:
        conn: Target connection config.
        rpc: A connection to the target database.
        tmp: A temp dir for the CSVs.
        fx: The order fixture payload.
        oid: The order external id.
        date: ``date_order`` (date part; midnight is appended).
        currency_id: The order currency's db id.
        line: Whether to add one order line priced in the order currency.

    Returns:
        dict[str, Any]: The read-back order (see :func:`_read_order`).
    """
    order = [
        {
            "id": oid,
            "date_order": f"{date} 00:00:00",
            "partner_id/.id": str(fx["partner"]),
            "currency_id/.id": str(currency_id),
        }
    ]
    A.assert_reconciled(_load(conn, "purchase.order", order, tmp, tag=oid))
    if line:
        rows = [
            {
                "id": f"{oid}_l",
                "order_id/id": oid,
                "product_id/.id": str(fx["product"]),
                "name": f"{PREFIX} line",
                "product_qty": "1",
                "price_unit": repr(PRICE),
                "date_planned": f"{date} 00:00:00",
            }
        ]
        A.assert_reconciled(
            _load(conn, "purchase.order.line", rows, tmp, tag=f"{oid}_l")
        )
    return _read_order(rpc, "purchase.order", oid)


def test_sale_order_rate_follows_order_date(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path, loaded_order_rates: dict
) -> None:
    """A sale order's stored currency_rate is the table rate of its order date."""
    fx = loaded_order_rates
    after = _import_sale_order(
        conn_config, rpc, tmp_path, fx, oid=f"{PREFIX}_so_new", date=DATE_AFTER_NEW
    )
    assert after["currency_id"] == fx["currency_id"], after
    assert abs(after["currency_rate"] - RATE_NEW[1]) < 1e-4, after
    # Amounts stay in the order currency: the untaxed total is the line price as
    # given (100), not converted (would be 100*rate=160 or 100/rate=62.5).
    assert abs(after["amount_untaxed"] - PRICE) < 1e-4, after

    between = _import_sale_order(
        conn_config, rpc, tmp_path, fx, oid=f"{PREFIX}_so_old", date=DATE_BETWEEN
    )
    assert between["currency_id"] == fx["currency_id"], between
    assert abs(between["currency_rate"] - RATE_OLD[1]) < 1e-4, between
    assert abs(between["currency_rate"] - RATE_NEW[1]) > 1e-4, between


def test_purchase_order_rate_follows_order_date(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path, loaded_order_rates: dict
) -> None:
    """A purchase order's stored currency_rate is the table rate of its order date."""
    fx = loaded_order_rates
    after = _import_purchase_order(
        conn_config,
        rpc,
        tmp_path,
        fx,
        oid=f"{PREFIX}_po_new",
        date=DATE_AFTER_NEW,
        currency_id=fx["currency_id"],
    )
    assert after["currency_id"] == fx["currency_id"], after
    assert abs(after["currency_rate"] - RATE_NEW[1]) < 1e-4, after
    assert abs(after["amount_untaxed"] - PRICE) < 1e-4, after

    between = _import_purchase_order(
        conn_config,
        rpc,
        tmp_path,
        fx,
        oid=f"{PREFIX}_po_old",
        date=DATE_BETWEEN,
        currency_id=fx["currency_id"],
    )
    assert between["currency_id"] == fx["currency_id"], between
    assert abs(between["currency_rate"] - RATE_OLD[1]) < 1e-4, between
    assert abs(between["currency_rate"] - RATE_NEW[1]) > 1e-4, between


def test_order_imported_before_its_rate_is_not_corrected_later(
    conn_config: dict[str, Any], rpc: Any, tmp_path: Path, fx_orders: dict
) -> None:
    """Before any rate: currency_rate falls back to 1.0; loading it later is stale.

    Uses the second currency, which has no rates until this test loads one, so it
    is independent of the shared-currency tests. Reports the actual behaviour: the
    stored rate stays what it was at create; only a fresh order picks up the rate.
    """
    fx = fx_orders
    cur2 = fx["second_currency_id"]
    # 1. No rate exists for cur2 yet -> currency_rate falls back to 1.0.
    before = _import_purchase_order(
        conn_config,
        rpc,
        tmp_path,
        fx,
        oid=f"{PREFIX}_po_norate",
        date=DATE_BETWEEN,
        currency_id=cur2,
        line=False,
    )
    assert abs(before["currency_rate"] - 1.0) < 1e-4, before

    # 2. Load a rate for cur2 at that date, then re-read the SAME order.
    rows = G.currency_rates(f"{PREFIX}_late", fx["second_currency_xmlid"], [LATE_RATE])
    A.assert_reconciled(_load(conn_config, "res.currency.rate", rows, tmp_path))
    after = _read_order(rpc, "purchase.order", f"{PREFIX}_po_norate")
    # Not corrected: the stored rate is unchanged (compute never re-ran).
    assert abs(after["currency_rate"] - before["currency_rate"]) < 1e-9, (before, after)

    # 3. A fresh order on the same date now carries the loaded rate.
    fresh = _import_purchase_order(
        conn_config,
        rpc,
        tmp_path,
        fx,
        oid=f"{PREFIX}_po_afterrate",
        date=DATE_BETWEEN,
        currency_id=cur2,
        line=False,
    )
    assert abs(fresh["currency_rate"] - LATE_RATE[1]) < 1e-4, fresh
