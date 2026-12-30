"""Tests for the canonical-level preflight checks."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from fluvo.auditfile import preflight as preflight_mod
from fluvo.auditfile import read_auditfile
from fluvo.auditfile import stage as stage_mod
from fluvo.auditfile.canonical import SCHEMAS, CanonicalLedger
from fluvo.auditfile.preflight import (
    ALL_CODES,
    ERROR,
    ERROR_CODES,
    WARNING,
    WARNING_CODES,
    Finding,
    PreflightReport,
    run_preflight,
    validate_accepted_warning_codes,
)
from fluvo.auditfile.transform import MODE_CUTOVER, transform

from .xaf_fixtures import generate_xaf


def _frame(name: str, rows: list[dict[str, Any]]) -> pl.DataFrame:
    """Build a canonical frame from partial row dicts, filling absent columns."""
    schema = SCHEMAS[name]
    full = [{col: row.get(col) for col in schema} for row in rows]
    return pl.DataFrame(full, schema=schema)


def _ledger(
    *,
    accounts: list[dict[str, Any]] | None = None,
    partners: list[dict[str, Any]] | None = None,
    journals: list[dict[str, Any]] | None = None,
    moves: list[dict[str, Any]] | None = None,
    lines: list[dict[str, Any]] | None = None,
    opening_lines: list[dict[str, Any]] | None = None,
    anomalies: list[dict[str, Any]] | None = None,
    currency: str = "EUR",
    header_extra: dict[str, Any] | None = None,
) -> CanonicalLedger:
    """Build a small canonical ledger for a targeted preflight check."""
    header = _frame(
        "header",
        [
            {
                "source_format": "xaf",
                "source_version": "4.0",
                "currency": currency,
                **(header_extra or {}),
            }
        ],
    )
    return CanonicalLedger(
        header=header,
        accounts=_frame("accounts", accounts or []),
        partners=_frame("partners", partners or []),
        journals=_frame("journals", journals or []),
        moves=_frame("moves", moves or []),
        lines=_frame("lines", lines or []),
        opening_lines=_frame("opening_lines", opening_lines or []),
        vat_codes=_frame("vat_codes", []),
        anomalies=_frame("anomalies", anomalies or []),
    )


def _report(ledger: CanonicalLedger, mode: str = "full_history"):  # type: ignore[no-untyped-def]
    """Transform a ledger and run preflight over the pair."""
    return run_preflight(ledger, transform(ledger, mode=mode))


def _codes(report: Any) -> set[str]:
    """The set of finding codes in a report."""
    return {f.code for f in report.findings}


def test_clean_ledger_balanced_has_no_errors() -> None:
    """A balanced ledger with resolvable refs produces no errors."""
    ledger = _ledger(
        accounts=[
            {"account_id": "1300", "description": "Deb", "kind": "balance"},
            {"account_id": "8000", "description": "Omzet", "kind": "profit_loss"},
        ],
        journals=[{"journal_id": "S", "description": "Sales", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {
                "move_key": "S/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 100.0,
                "credit": 0.0,
            },
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "8000",
                "debit": 0.0,
                "credit": 100.0,
            },
        ],
    )
    assert not _report(ledger).errors


def test_unbalanced_move_is_error() -> None:
    """A move whose debit and credit differ is an error."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        lines=[
            {
                "move_key": "S/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 100.0,
                "credit": 0.0,
            },
        ],
    )
    report = _report(ledger)
    assert "unbalanced_move" in _codes(report)
    assert any(f.severity == ERROR for f in report.findings)


def test_unknown_account_ref_is_error() -> None:
    """A line referencing an account not in the chart is an error."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {
                "move_key": "S/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 50.0,
                "credit": 0.0,
            },
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "9999",
                "debit": 0.0,
                "credit": 50.0,
            },
        ],
    )
    assert "unknown_account" in _codes(_report(ledger))


def test_unknown_journal_ref_is_error() -> None:
    """A move referencing an undefined journal is an error."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        moves=[{"move_key": "X/1", "journal_id": "X", "number": "1"}],
        lines=[
            {
                "move_key": "X/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 1.0,
                "credit": 0.0,
            },
            {
                "move_key": "X/1",
                "line_number": 2,
                "account_id": "1300",
                "debit": 0.0,
                "credit": 1.0,
            },
        ],
    )
    assert "unknown_journal" in _codes(_report(ledger))


def test_unknown_partner_ref_is_warning() -> None:
    """A line referencing an undefined partner is a warning."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {
                "move_key": "S/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 1.0,
                "credit": 0.0,
                "source_partner_id": "GHOST",
            },
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "1300",
                "debit": 0.0,
                "credit": 1.0,
            },
        ],
    )
    report = _report(ledger)
    assert "unknown_partner" in _codes(report)
    assert all(
        f.severity == WARNING for f in report.findings if f.code == "unknown_partner"
    )


def test_non_eur_currency_is_warning() -> None:
    """A non-EUR file currency is flagged for FX review."""
    ledger = _ledger(currency="USD")
    assert "non_eur_currency" in _codes(_report(ledger))


def test_proposed_types_are_warning(tmp_path: Path) -> None:
    """Heuristically-typed accounts raise a review warning."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="4.0")
    ledger = read_auditfile(str(path))
    assert "proposed_account_type" in _codes(_report(ledger))


def test_is_blocking_semantics() -> None:
    """Errors always block; warnings block only without allow_warnings."""
    ledger = _ledger(currency="USD")  # one warning, no error
    report = _report(ledger)
    assert report.is_blocking(allow_warnings=False) is True
    assert report.is_blocking(allow_warnings=True) is False


def test_accept_warning_lets_one_code_through() -> None:
    """--accept-warning CODE unblocks that code only; others still block."""
    ledger = _ledger(currency="USD")  # the one warning is non_eur_currency
    report = _report(ledger)
    assert report.warnings and not report.errors
    # Accepting the present code unblocks without accepting everything.
    assert (
        report.is_blocking(
            allow_warnings=False, accepted_warnings=frozenset({"non_eur_currency"})
        )
        is False
    )
    # Accepting an unrelated code leaves the real warning blocking.
    assert (
        report.is_blocking(
            allow_warnings=False, accepted_warnings=frozenset({"something_else"})
        )
        is True
    )


def test_finding_code_catalogue_matches_source() -> None:
    """ERROR_CODES/WARNING_CODES stay in step with the codes the source emits."""
    pos = re.compile(r'_?[Ff]inding\(\s*"([a-z_]+)"\s*,\s*(ERROR|WARNING|INFO)', re.S)
    kw = re.compile(r'code="([a-z_]+)",\s*severity=(ERROR|WARNING|INFO)', re.S)
    found: dict[str, set[str]] = {}
    for mod in (preflight_mod, stage_mod):
        assert mod.__file__ is not None
        src = Path(mod.__file__).read_text()
        for code, sev in pos.findall(src) + kw.findall(src):
            found.setdefault(code, set()).add(sev)
    # The regex captures the severity *constant name* as written in source
    # ("ERROR"/"WARNING"/"INFO"), not the constant's value. A code is an error
    # code iff any check can emit it at ERROR severity.
    expected_error = {c for c, sevs in found.items() if "ERROR" in sevs}
    expected_warning = {c for c, sevs in found.items() if "ERROR" not in sevs}
    assert ERROR_CODES == expected_error
    assert WARNING_CODES == expected_warning
    assert ALL_CODES == set(found)
    assert not (ERROR_CODES & WARNING_CODES)


def test_validate_accept_warning_rejects_unknown() -> None:
    """A typo'd code is a usage error naming the valid codes, not a silent no-op."""
    with pytest.raises(ValueError, match="unknown preflight warning code"):
        validate_accepted_warning_codes(["derived_due_dat"])


def test_validate_accept_warning_refuses_error_codes() -> None:
    """An error code cannot be accepted (errors always block)."""
    with pytest.raises(ValueError, match="cannot accept error code"):
        validate_accepted_warning_codes(["unknown_account"])


def test_validate_accept_warning_allows_known_warnings() -> None:
    """A known warning code (or several) validates without raising."""
    validate_accepted_warning_codes(["derived_due_date", "non_eur_currency"])


def test_accepted_records_what_was_let_through() -> None:
    """report.accepted() records each accepted warning's code, count and route."""
    report = PreflightReport(
        mode="full_history",
        findings=[
            Finding("non_eur_currency", WARNING, "w", 2),
            Finding("derived_due_date", WARNING, "d", 1),
        ],
    )
    en_masse = report.accepted(allow_warnings=True)
    assert {e["via"] for e in en_masse} == {"allow_warnings"} and len(en_masse) == 2
    one = report.accepted(
        allow_warnings=False, accepted_warnings=frozenset({"non_eur_currency"})
    )
    assert one == [{"code": "non_eur_currency", "count": 2, "via": "accept_warning"}]
    assert report.accepted(allow_warnings=False) == []


def test_accept_warning_never_masks_an_error() -> None:
    """Accepting a warning (or even allow_warnings) never lets an error through."""
    report = PreflightReport(
        mode="full_history",
        findings=[
            Finding("unknown_account", ERROR, "e", 1),
            Finding("non_eur_currency", WARNING, "w", 1),
        ],
    )
    assert (
        report.is_blocking(
            allow_warnings=True,
            accepted_warnings=frozenset({"unknown_account", "non_eur_currency"}),
        )
        is True
    )


def test_derived_due_date_severity_follows_explicit_payment_days(
    tmp_path: Path,
) -> None:
    """derived_due_date is a warning by default, info once payment-days is set."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="3.2")
    ledger = read_auditfile(str(path))
    result = transform(ledger, mode=MODE_CUTOVER)
    assert result.derived_due_dates > 0  # XAF carries no due date → derived

    warned = run_preflight(ledger, result)
    noted = run_preflight(ledger, result, default_payment_days_explicit=True)
    warn = next(f for f in warned.findings if f.code == "derived_due_date")
    note = next(f for f in noted.findings if f.code == "derived_due_date")
    assert warn.severity == WARNING
    assert note.severity == "info"
    # The informational form carries an info count and never blocks by itself.
    assert noted.to_dict()["info"] >= 1
    only_info = PreflightReport(mode="full_history", findings=[note])
    assert only_info.is_blocking(allow_warnings=False) is False


def test_report_serialises(tmp_path: Path) -> None:
    """to_dict and summary_lines render without error."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="3.2")
    report = _report(read_auditfile(str(path)))
    data = report.to_dict()
    assert data["mode"] == "full_history"
    assert isinstance(data["findings"], list)
    assert report.summary_lines()[0].startswith("Preflight:")


def test_open_item_tie_out_warns_on_mismatch() -> None:
    """Cutover flags a subledger that does not tie to its GL opening balance."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance", "lead_code": "BVorDebHad"}],
        opening_lines=[
            {"account_id": "1300", "debit": 500.0, "credit": 0.0},  # GL control
            {  # subledger item short of the control balance by 200
                "account_id": "1300",
                "source_partner_id": "C1",
                "debit": 300.0,
                "credit": 0.0,
                "invoice_ref": "INV1",
            },
        ],
    )
    report = run_preflight(ledger, transform(ledger, mode=MODE_CUTOVER))
    assert "open_item_tie_out" in _codes(report)


def test_open_item_tie_out_passes_when_consistent(tmp_path: Path) -> None:
    """A valid 3.2 file whose subledger ties to its GL control does not warn."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="3.2")
    ledger = read_auditfile(str(path))
    report = run_preflight(ledger, transform(ledger, mode=MODE_CUTOVER))
    assert "open_item_tie_out" not in _codes(report)


def test_partnerless_open_item_is_flagged() -> None:
    """Cutover flags a control-account amount that carries no partner."""
    ledger = _ledger(
        accounts=[
            {"account_id": "1300", "kind": "balance", "lead_code": "BVorDebHad"},
            {"account_id": "8000", "kind": "profit_loss"},
        ],
        partners=[{"source_id": "C1", "role": "customer", "name": "Klant"}],
        journals=[
            {"journal_id": "VK", "kind": "sale"},
            {"journal_id": "MEMO", "kind": "general"},
        ],
        moves=[
            {"move_key": "VK/1", "journal_id": "VK", "number": "1"},
            {"move_key": "MEMO/9", "journal_id": "MEMO", "number": "9"},
        ],
        lines=[
            {
                "move_key": "VK/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 100.0,
                "source_partner_id": "C1",
                "invoice_ref": "INV1",
            },
            {
                "move_key": "VK/1",
                "line_number": 2,
                "account_id": "8000",
                "credit": 100.0,
            },
            {
                "move_key": "MEMO/9",
                "line_number": 1,
                "account_id": "1300",
                "credit": 30.0,
                "doc_ref": "COR-1",
            },
            {
                "move_key": "MEMO/9",
                "line_number": 2,
                "account_id": "8000",
                "debit": 30.0,
            },
        ],
    )
    report = run_preflight(ledger, transform(ledger, mode=MODE_CUTOVER))
    assert "partnerless_open_item" in _codes(report)
    assert all(
        f.severity == WARNING
        for f in report.findings
        if f.code == "partnerless_open_item"
    )


def test_staged_move_balance_is_checked() -> None:
    """An unbalanced source move is flagged on the staged output too."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {"move_key": "S/1", "line_number": 1, "account_id": "1300", "debit": 100.0},
            {"move_key": "S/1", "line_number": 2, "account_id": "1300", "credit": 90.0},
        ],
    )
    codes = _codes(_report(ledger))
    assert "unbalanced_staged_move" in codes


def test_duplicate_line_ids_are_error() -> None:
    """Two transactions collapsed onto one move key yield duplicate line ids."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[
            {"move_key": "S/1", "journal_id": "S", "number": "1"},
            {"move_key": "S/1", "journal_id": "S", "number": "1"},
        ],
        lines=[
            {"move_key": "S/1", "line_number": 1, "account_id": "1300", "debit": 100.0},
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "1300",
                "credit": 100.0,
            },
            {"move_key": "S/1", "line_number": 1, "account_id": "1300", "debit": 50.0},
            {"move_key": "S/1", "line_number": 2, "account_id": "1300", "credit": 50.0},
        ],
    )
    report = _report(ledger)
    assert "duplicate_line_id" in _codes(report)
    assert report.is_blocking(allow_warnings=True) is True  # it is an error


def test_parse_anomaly_is_error() -> None:
    """A recorded parse anomaly blocks with an error finding."""
    ledger = _ledger(
        anomalies=[
            {"kind": "amount", "location": "trLine X line 1 amnt", "raw_value": "1,5"}
        ]
    )
    report = _report(ledger)
    assert "parse_anomaly" in _codes(report)
    assert report.is_blocking(allow_warnings=True) is True


def _control_total_mismatch_ledger() -> CanonicalLedger:
    """A ledger whose declared transaction totals do not match the parse."""
    return _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {"move_key": "S/1", "line_number": 1, "account_id": "1300", "debit": 100.0},
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "1300",
                "credit": 100.0,
            },
        ],
        header_extra={"declared_tx_debit": 999.0, "declared_tx_credit": 999.0},
    )


def _tx_count_mismatch_ledger(software: str) -> CanonicalLedger:
    """A ledger whose declared transaction-line count is wrong for its parse."""
    return _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {"move_key": "S/1", "line_number": 1, "account_id": "1300", "debit": 100.0},
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "1300",
                "credit": 100.0,
            },
        ],
        # The file declares one transaction, but the parse finds two lines.
        header_extra={"software": software, "declared_tx_count": 1},
    )


def test_banana_tx_count_mismatch_names_the_dialect_but_still_blocks() -> None:
    """Banana's linesCount quirk is named in the message, but it still errors."""
    report = _report(_tx_count_mismatch_ledger("Banana Accounting"))
    finding = next(f for f in report.findings if f.code == "control_total_mismatch")
    assert finding.severity == ERROR
    assert "Banana" in finding.message
    # Still blocks by default — it is not auto-allowed.
    assert report.is_blocking(allow_warnings=True) is True


def test_non_banana_tx_count_mismatch_has_no_dialect_note() -> None:
    """A non-Banana producer gets the mismatch error without the Banana note."""
    report = _report(_tx_count_mismatch_ledger("Some Other Package"))
    finding = next(f for f in report.findings if f.code == "control_total_mismatch")
    assert finding.severity == ERROR
    assert "Banana" not in finding.message


def test_control_total_mismatch_is_error() -> None:
    """A declared total not matching the parse is an error, not a warning.

    A first run needs --allow-warnings for the account proposals, so a warning
    would slip a truncated or mis-parsed file through; it must block by default.
    """
    report = _report(_control_total_mismatch_ledger())
    assert "control_total_mismatch" in _codes(report)
    mismatch = next(f for f in report.findings if f.code == "control_total_mismatch")
    assert mismatch.severity == ERROR
    # Even with warnings allowed, the error still blocks...
    assert report.is_blocking(allow_warnings=True) is True
    # ...unless its own explicit override is given.
    assert (
        report.is_blocking(
            allow_warnings=True, allowed_errors=frozenset({"control_total_mismatch"})
        )
        is False
    )


def test_account_kind_conflict_is_warning() -> None:
    """An account typed against its source balance/P&L kind is flagged."""
    # Code 1300 is heuristically receivable (a balance type), but the source
    # marks it profit_loss -> a conflict to review.
    ledger = _ledger(accounts=[{"account_id": "1300", "kind": "profit_loss"}])
    assert "account_kind_conflict" in _codes(_report(ledger))


def test_foreign_currency_line_is_warning() -> None:
    """A line in a currency other than the file's is flagged for FX review."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {
                "move_key": "S/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 100.0,
                "currency": "USD",
            },
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "1300",
                "credit": 100.0,
            },
        ],
    )
    assert "foreign_currency_line" in _codes(_report(ledger))


def test_cutover_clearing_nets_zero_and_no_error(tmp_path: Path) -> None:
    """A clean cutover's clearing account nets to zero — no clearing error."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="3.2")
    ledger = read_auditfile(str(path))
    report = run_preflight(ledger, transform(ledger, mode=MODE_CUTOVER))
    assert "clearing_not_zero" not in _codes(report)


def test_clearing_not_zero_is_error(tmp_path: Path) -> None:
    """If the open-item invoices and the opening counter disagree, it errors."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="3.2")
    ledger = read_auditfile(str(path))
    result = transform(ledger, mode=MODE_CUTOVER)
    # Tamper one invoice residual so the clearing account no longer nets to zero.
    broken = result.open_invoices.with_columns(
        pl.when(pl.col("ref") == "2023-900")
        .then(pl.lit("999.99"))
        .otherwise(pl.col("invoice_line_ids/price_unit"))
        .alias("invoice_line_ids/price_unit")
    )
    import dataclasses

    tampered = dataclasses.replace(result, open_invoices=broken)
    report = run_preflight(ledger, tampered)
    assert "clearing_not_zero" in _codes(report)
    assert report.is_blocking(allow_warnings=True) is True


def test_derived_due_date_warning(tmp_path: Path) -> None:
    """Deriving open-item due dates raises a review warning."""
    path = tmp_path / "f.xaf"
    generate_xaf(path, version="3.2")
    ledger = read_auditfile(str(path))
    report = run_preflight(ledger, transform(ledger, mode=MODE_CUTOVER))
    assert "derived_due_date" in _codes(report)


def test_match_collision_is_error() -> None:
    """A code present in the target but unmatchable blocks (duplicate-code)."""
    ledger = _ledger(accounts=[{"account_id": "1300", "kind": "balance"}])
    result = transform(ledger, match_collisions={"1300": "no external id"})
    report = run_preflight(ledger, result)
    assert "match_collision" in _codes(report)
    assert report.is_blocking(allow_warnings=True) is True


def test_matched_control_mismatch_is_error() -> None:
    """A receivable matched onto a non-reconcilable target blocks."""
    from fluvo.auditfile.match import AccountMatch

    ledger = _ledger(
        accounts=[
            {"account_id": "1300", "description": "Debiteuren", "kind": "balance"}
        ]
    )
    meta = {"1300": AccountMatch("1300", "l10n.x", "X", "asset_current", False)}
    result = transform(ledger, account_matches={"1300": "l10n.x"}, match_meta=meta)
    report = run_preflight(ledger, result)
    assert "matched_control_mismatch" in _codes(report)
    assert report.is_blocking(allow_warnings=True) is True


def test_matched_type_mismatch_is_warning() -> None:
    """A non-control account matched onto a different type warns (not blocks)."""
    from fluvo.auditfile.match import AccountMatch

    ledger = _ledger(accounts=[{"account_id": "8000", "kind": "profit_loss"}])
    meta = {"8000": AccountMatch("8000", "l10n.y", "Y", "expense", False)}
    result = transform(ledger, account_matches={"8000": "l10n.y"}, match_meta=meta)
    report = run_preflight(ledger, result)
    assert "matched_type_mismatch" in _codes(report)
    assert all(
        f.severity == WARNING
        for f in report.findings
        if f.code == "matched_type_mismatch"
    )


def test_duplicate_tx_number_is_warning() -> None:
    """A move keyed by parse order (duplicate number, no period) is flagged."""
    ledger = _ledger(
        accounts=[{"account_id": "1300", "kind": "balance"}],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1#3", "journal_id": "S", "number": "1"}],
        lines=[
            {
                "move_key": "S/1#3",
                "line_number": 1,
                "account_id": "1300",
                "debit": 1.0,
            },
            {
                "move_key": "S/1#3",
                "line_number": 2,
                "account_id": "1300",
                "credit": 1.0,
            },
        ],
    )
    report = _report(ledger)
    assert "duplicate_tx_number" in _codes(report)


def test_empty_summary() -> None:
    """A report with no findings summarises as 'no findings'."""
    ledger = _ledger(
        accounts=[
            {"account_id": "1300", "kind": "balance", "lead_code": "BVorDebHad"},
            {"account_id": "8000", "kind": "profit_loss", "lead_code": "WOmzNoh"},
        ],
        journals=[{"journal_id": "S", "kind": "sale"}],
        moves=[{"move_key": "S/1", "journal_id": "S", "number": "1"}],
        lines=[
            {
                "move_key": "S/1",
                "line_number": 1,
                "account_id": "1300",
                "debit": 1.0,
                "credit": 0.0,
            },
            {
                "move_key": "S/1",
                "line_number": 2,
                "account_id": "8000",
                "debit": 0.0,
                "credit": 1.0,
            },
        ],
    )
    report = _report(ledger)
    assert report.summary_lines() == ["Preflight: no findings."]
