"""Write a transform result to a stage directory the flow runner can load.

``fluvo auditfile stage`` turns an audit file into a self-contained directory:

* ``partners.csv``, ``accounts.csv``, ``journals.csv``, ``moves.csv`` — the
  Odoo-shaped data, upsert-keyed on deterministic external ids.
* ``partner_receivable.csv`` / ``partner_payable.csv`` — in cutover, a res.partner
  update setting the control-account property for the partners that carry an open
  item of that kind (so no other partner's company default is overwritten);
  omitted when empty.
* ``partner_banks.csv`` — ``res.partner.bank`` rows (one per partner that
  carries a bank account); its load step is omitted when there are none.
* ``open_invoices.csv`` — in cutover, one draft invoice/bill per open AR/AP item
  on the clearing account (``invoice_line_ids/...`` shape); omitted when none.
* ``account_map.csv`` — the editable account-typing proposals. Each row also
  carries the source ``rgs_code`` (the 4.0 RGS reference) and ``acc_tp`` (``B``
  balance / ``P`` profit-and-loss) for review and for keying a reusable map on a
  stable code rather than the account number. Edit it and pass ``--account-map``
  on a re-stage to override the mapper chain; extra columns are ignored on read.
* ``account_matches.csv`` — in a ``--match-accounts`` run, the reviewable pairing
  of each source account with the existing target account it was referenced onto.
* ``partner_aliases.csv`` — every source customer/supplier id mapped to the
  surviving ``res.partner`` external id (dedup is lossless and auditable).
* ``open_items.csv`` — the per-partner open AR/AP breakdown (cutover).
* ``preflight.json`` — the structured preflight report.
* ``flows.yml`` — a generated flow that loads the CSVs in dependency order
  (partners → accounts → journals → moves) against the given connection, run
  with ``fluvo --flow-file <dir>/flows.yml``.

Staging never touches Odoo. Preflight is fail-fast: a blocking report writes the
data and ``preflight.json`` for inspection but **not** ``flows.yml``, and the
caller is told it blocked so the CLI can exit non-zero.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import polars as pl

from ..lib.core import InputError
from .canonical import CanonicalLedger
from .match import (
    PARTNER_BANK_NUMBER_FIELD,
    PARTNER_IDENTIFIERS_FIELD,
    PARTNER_REGISTRY_FIELD,
    MatchResult,
)
from .preflight import WARNING, Finding, PreflightReport, run_preflight
from .transform import (
    _DEFAULT_PAYMENT_DAYS as DEFAULT_PAYMENT_DAYS,
)
from .transform import (
    MODE_FULL_HISTORY,
    TransformResult,
    transform,
)

#: The model each staged CSV loads into, in dependency order. Accounts and
#: journals come before partners, because a partner's receivable/payable
#: property (set in cutover) references an account. The partner-bank and
#: open-invoice steps are included only when their CSV has rows.
_STEPS: tuple[tuple[str, str, str, bool], ...] = (
    # (step id, csv basename, odoo model, is_o2m)
    ("accounts", "accounts.csv", "account.account", False),
    ("journals", "journals.csv", "account.journal", False),
    ("partners", "partners.csv", "res.partner", False),
    # Re-opens res.partner only to set the company-dependent control-account
    # property, and only for the partners that carry an open item of that kind —
    # so no other partner's company default is overwritten.
    ("partner_receivable", "partner_receivable.csv", "res.partner", False),
    ("partner_payable", "partner_payable.csv", "res.partner", False),
    ("partner_banks", "partner_banks.csv", "res.partner.bank", False),
    ("moves", "moves.csv", "account.move", True),
    ("open_invoices", "open_invoices.csv", "account.move", True),
)

#: Steps dropped from the generated flow when their CSV has no data rows.
_OPTIONAL_STEPS = frozenset(
    {"partner_receivable", "partner_payable", "partner_banks", "open_invoices"}
)

#: Models loaded as small reference tables: a chart of accounts or a handful of
#: journals is a few dozen rows, so a parallel load is pure worker-spawn overhead
#: (and the later steps depend on them). These stay single-worker even when
#: ``--import-worker`` asks for more; the volume steps (partners, moves) get it.
_SINGLE_WORKER_MODELS = frozenset({"account.account", "account.journal"})

#: The journal column the staged ``account.move`` rows carry. A parallel move load
#: is grouped by it so each journal's moves stay on one worker and do not contend
#: on the journal sequence — the measured safe path (and the one that silences the
#: lock-contention warning).
_MOVE_JOURNAL_GROUPBY = "journal_id/id"

#: Placeholder written into flows.yml when no connection file is supplied.
_CONNECTION_PLACEHOLDER = "connection.conf"

#: CSV delimiter for the staged files. Matches ``fluvo import``'s default
#: separator, so the generated flow (and a manual ``fluvo import``) read them
#: without a ``--sep`` override.
_CSV_SEP = ";"


@dataclass(frozen=True)
class StageResult:
    """The outcome of a stage.

    Attributes:
        out_dir: The directory written to.
        report: The preflight report.
        blocked: True when preflight blocked and no ``flows.yml`` was written.
        files: Artifact name → absolute path for everything written.
        flows_path: The ``flows.yml`` path, or None when blocked.
        matched_accounts: Account ids referenced onto an existing Odoo account
            (not created).
    """

    out_dir: str
    report: PreflightReport
    blocked: bool
    files: dict[str, str]
    flows_path: str | None
    matched_accounts: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccountOverrides:
    """An edited ``account_map.csv`` parsed into override maps.

    Attributes:
        types: ``account_id`` → ``account_type`` to force.
        reconcile: ``account_id`` → whether the account must be reconcilable,
            for the rows that set the column explicitly.
        matches: ``account_id`` → existing Odoo external id, for accounts the
            ``target_xmlid`` column pins onto a record already in the chart.
    """

    types: dict[str, str] = field(default_factory=dict)
    reconcile: dict[str, bool] = field(default_factory=dict)
    matches: dict[str, str] = field(default_factory=dict)


def load_account_overrides(path: str) -> AccountOverrides:
    """Read an edited ``account_map.csv`` into override maps.

    Every column is read as text, so an account code like ``0100`` keeps its
    leading zeros instead of being inferred as the integer ``100`` (which would
    never match). The ``reconcile`` column is honoured when present.

    Args:
        path: Path to a CSV with at least ``account_id`` and ``account_type``.

    Returns:
        AccountOverrides: The type and reconcile overrides for non-empty rows.

    Raises:
        InputError: If the file cannot be read or lacks the needed columns.
    """
    try:
        # infer_schema_length=0 reads every column as a string, preserving
        # leading zeros in account codes.
        frame = pl.read_csv(path, separator=_CSV_SEP, infer_schema_length=0)
    except (OSError, pl.exceptions.PolarsError) as exc:
        raise InputError(f"could not read account map '{path}': {exc}") from exc
    if "account_id" not in frame.columns or "account_type" not in frame.columns:
        raise InputError(
            f"account map '{path}' must have 'account_id' and 'account_type' columns."
        )
    has_reconcile = "reconcile" in frame.columns
    has_target = "target_xmlid" in frame.columns
    types: dict[str, str] = {}
    reconcile: dict[str, bool] = {}
    matches: dict[str, str] = {}
    for row in frame.to_dicts():
        account_id = row.get("account_id")
        if not account_id:
            continue
        key = str(account_id)
        if has_target and (target := str(row.get("target_xmlid") or "").strip()):
            matches[key] = target
        account_type = row.get("account_type")
        if not account_type:
            continue
        types[key] = str(account_type)
        if has_reconcile:
            flag = _parse_bool(row.get("reconcile"))
            if flag is not None:
                reconcile[key] = flag
    return AccountOverrides(types=types, reconcile=reconcile, matches=matches)


def _parse_bool(value: object) -> bool | None:
    """Parse a CSV truthy/falsey cell, or None when it says neither.

    Args:
        value: The raw cell value.

    Returns:
        bool | None: True/False for a recognised token, else None.
    """
    raw = str(value or "").strip().lower()
    if raw in ("true", "1", "yes"):
        return True
    if raw in ("false", "0", "no"):
        return False
    return None


def _yaml_quote(value: str) -> str:
    """Return a double-quoted, escaped YAML scalar.

    Args:
        value: The raw string.

    Returns:
        str: A YAML-safe double-quoted scalar.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _fwd(path: str) -> str:
    """Write a path with forward slashes, so the flow is portable across OSes.

    Python's ``os.path`` accepts forward slashes on Windows too, so a generated
    flow carrying ``data/x.csv`` loads on either platform (and the YAML needs no
    backslash escaping).

    Args:
        path: A filesystem path, possibly with the native separator.

    Returns:
        str: The path with every ``os.sep`` turned into ``/``.
    """
    return path.replace(os.sep, "/")


def _connection_ref(connection_file: str | None, out_dir: str) -> tuple[str, list[str]]:
    """Render the ``connection_file`` value for the generated flow.

    When a connection file is given it is always referenced through a
    ``{{ vars.conf }}`` variable, so a different environment can be selected at
    load time with ``--var conf=...``. The variable's default is a path relative
    to the stage when the file lives under it (so it travels with the stage), or
    the absolute path otherwise — never a fragile ``../../..`` relative path to a
    sibling ``conf/`` directory. With ``paths: flow_dir`` the runner resolves a
    relative default against the flow file, so either form is portable. None
    given keeps the fill-me-in placeholder (no variable).

    Args:
        connection_file: The connection file path given to ``stage``, or None.
        out_dir: The stage directory the flow file is written to.

    Returns:
        tuple[str, list[str]]: The YAML value to place after ``connection_file:``,
        and any top-level ``vars:`` lines to declare (empty when none are needed).
    """
    if not connection_file:
        return _yaml_quote(_CONNECTION_PLACEHOLDER), []
    abs_conn = Path(connection_file).resolve()
    rel = os.path.relpath(abs_conn, Path(out_dir).resolve())
    default = _fwd(rel) if not rel.startswith("..") else _fwd(str(abs_conn))
    return '"{{ vars.conf }}"', ["vars:", f"  conf: {_yaml_quote(default)}"]


def _step_worker_and_groupby(
    model: str, is_o2m: bool, import_worker: int | None
) -> tuple[int | None, str | None]:
    """Decide the ``worker`` and ``groupby`` for one generated import step.

    Small reference tables stay single-worker (parallelism there is pure
    overhead); the volume steps get the requested count; and a parallel
    ``account.move`` (o2m) step is grouped by journal so each journal's moves stay
    on one worker instead of contending on the journal sequence.

    Args:
        model: The step's target Odoo model.
        is_o2m: Whether the step loads an o2m (parent + line) CSV.
        import_worker: The ``--import-worker`` value, or None when not set.

    Returns:
        tuple[int | None, str | None]: The step's ``worker`` (None to omit) and
        its ``groupby`` column (None to omit).
    """
    if import_worker is None:
        return None, None
    step_worker = 1 if model in _SINGLE_WORKER_MODELS else import_worker
    groupby = _MOVE_JOURNAL_GROUPBY if is_o2m and step_worker > 1 else None
    return step_worker, groupby


def _flows_yaml(  # noqa: C901
    steps: list[tuple[str, str, str, bool]],
    connection_file: str | None,
    company: str | None,
    out_dir: str,
    post: bool = False,
    import_worker: int | None = None,
    import_batch_size: int | None = None,
) -> str:
    """Render the generated ``flows.yml`` for the staged CSVs.

    Paths are written relative to the flow file (the stage directory), so the
    stage can be moved or run from any working directory; the flow runner
    resolves them against the flow file's location.

    Args:
        steps: ``(step id, absolute csv path, model, is_o2m)`` in load order.
        connection_file: The connection file path given to ``stage``, or None.
        company: A company id or external id to target (``company_id`` on every
            step), or None to leave it to the import command's default handling.
        out_dir: The stage directory the flow file is written to (paths are made
            relative to it).
        post: When True, append a `post` step for each ``account.move`` file so
            the generated flow also posts the loaded entries (#358). The default
            stays draft: loading never posts unless this is asked for.
        import_worker: When set, the volume steps carry ``worker: N`` so the
            generated flow loads them with that parallelism; the small reference
            tables (accounts, journals) stay single-worker, and a parallel
            ``account.move`` (o2m) step also gets ``groupby: journal_id/id`` so its
            workers do not contend on the journal sequence. None leaves the import
            command's default (single worker) on every step.
        import_batch_size: When set, every import step carries ``batch_size: N``;
            None leaves the import command's default.

    Returns:
        str: The YAML document.
    """
    conn_value, vars_lines = _connection_ref(connection_file, out_dir)
    out_base = Path(out_dir).resolve()

    def _rel(csv_path: str) -> str:
        return _yaml_quote(_fwd(os.path.relpath(Path(csv_path).resolve(), out_base)))

    lines = [
        "# Generated by `fluvo auditfile stage`. Review preflight.json first.",
        "# Load with: fluvo --flow-file <this-dir>/flows.yml",
        "#",
        "# Rejected rows go to a fail file next to each staged CSV, under a",
        "# subdirectory named for the connection file's stem:",
        "#   <this-dir>/<connection-stem>/<csv-stem>_<model>_fail.csv",
        "# (e.g. target_sandbox/moves_account_move_fail.csv). A fail file is",
        "# always written and is header-only when nothing failed, so its mere",
        "# presence means nothing -- read the per-step `fail_file` and `fail_rows`",
        "# from `fluvo --flow-file <this-dir>/flows.yml --summary-json run.json`",
        "# rather than counting CSV rows by hand.",
        "# `paths: flow_dir` makes every relative path option below resolve against",
        "# THIS file, so the stage can be moved or run from any working directory.",
        "# A `--var` that supplies a path is resolved the same way: pass an absolute",
        "# path, or one relative to this file. NOTE: an older fluvo (before the",
        "# `paths` key existed) will refuse this file — load it with this version.",
        "version: 1",
        "paths: flow_dir",
        *vars_lines,
        "flows:",
        "  - name: auditfile-import",
        "    on_error: abort",
        "    steps:",
    ]
    for step_id, csv_path, model, is_o2m in steps:
        lines.append("      - run: import")
        lines.append(f"        id: {step_id}")
        lines.append("        with:")
        lines.append(f"          connection_file: {conn_value}")
        lines.append(f"          filename: {_rel(csv_path)}")
        lines.append(f"          model: {model}")
        if company:
            lines.append(f"          company_id: {_yaml_quote(company)}")
        step_worker, groupby = _step_worker_and_groupby(model, is_o2m, import_worker)
        if step_worker is not None:
            lines.append(f"          worker: {step_worker}")
        if import_batch_size is not None:
            lines.append(f"          batch_size: {import_batch_size}")
        if is_o2m:
            lines.append("          o2m: true")
        if groupby is not None:
            lines.append(f"          groupby: {groupby}")
    if post:
        # Post the loaded entries, after every import. Each account.move file
        # gets its own post step; they run in load order (opening entry, then
        # open invoices) so the clearing account is only momentarily non-zero.
        # A partial post is a reported state (its fail file aborts the flow) and
        # a re-run converges (already-posted entries are left alone). Posting is
        # one-way: this is why it is only emitted behind `stage --post`.
        lines.append("      # --- posting (one-way; added by `stage --post`) ---")
        for step_id, csv_path, model, _is_o2m in steps:
            if model != "account.move":
                continue
            lines.append("      - run: post")
            lines.append(f"        id: post_{step_id}")
            lines.append("        with:")
            lines.append(f"          connection_file: {conn_value}")
            lines.append(f"          file: {_rel(csv_path)}")
    return "\n".join(lines) + "\n"


def _write_csv(frame: pl.DataFrame, path: Path) -> None:
    """Write a frame to CSV deterministically.

    Args:
        frame: The frame to write.
        path: The destination path.
    """
    frame.write_csv(path, separator=_CSV_SEP)


#: Odoo 20's key for the Dutch Chamber-of-Commerce number, and its format.
KVK_IDENTIFIER_KEY = "NL_KVK"
_KVK_DIGITS = 8


def _kvk_identifiers(
    value: str | None, existing: Mapping[str, Any] | None = None
) -> str:
    """Return the ``additional_identifiers`` JSON for a KvK number, or ``""``.

    Odoo 20 refuses the whole partner on a malformed identifier, so anything
    that is not 8 digits once separators are stripped is left out. Writing the
    field replaces the whole JSON, so the identifiers the partner already has
    in Odoo are carried along.

    Args:
        value: The Chamber-of-Commerce number as the audit file gives it.
        existing: The identifiers the partner already carries in the target.

    Returns:
        str: The JSON to stage (``{"NL_KVK": "<8 digits>"}`` merged into
        ``existing``), or ``""`` when there is nothing to write.
    """
    identifiers = dict(existing or {})
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == _KVK_DIGITS:
        identifiers[KVK_IDENTIFIER_KEY] = digits
    return json.dumps(identifiers, sort_keys=True) if identifiers else ""


def _has_kvk(value: str) -> bool:
    """Tell whether a staged identifiers JSON carries a KvK number.

    Args:
        value: A cell of the staged ``additional_identifiers`` column.

    Returns:
        bool: True when it holds an ``NL_KVK`` key.
    """
    return bool(value) and KVK_IDENTIFIER_KEY in json.loads(value)


def _stage_partner_registry(
    partners: pl.DataFrame,
    target: str | None,
    existing: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[pl.DataFrame, Finding | None]:
    """Shape the Chamber-of-Commerce column for the target's partner model.

    Args:
        partners: The transformed partners, with a ``company_registry`` column.
        target: The target field: ``company_registry`` (Odoo 16-19),
            ``additional_identifiers`` (Odoo 20) or None (neither).
        existing: On Odoo 20, the identifiers already on the target's partners,
            keyed by external id; the KvK number is merged into them.

    Returns:
        tuple[pl.DataFrame, Finding | None]: The partners to stage, and a
        warning naming the partners whose number could not be staged.
    """
    if (
        target == PARTNER_REGISTRY_FIELD
        or PARTNER_REGISTRY_FIELD not in partners.columns
    ):
        return partners, None
    has_number = pl.col(PARTNER_REGISTRY_FIELD).fill_null("").str.strip_chars() != ""
    if target == PARTNER_IDENTIFIERS_FIELD:
        known = existing or {}
        partners = partners.with_columns(
            pl.struct("id", PARTNER_REGISTRY_FIELD)
            .map_elements(
                lambda row: _kvk_identifiers(
                    row[PARTNER_REGISTRY_FIELD], known.get(str(row["id"]))
                ),
                return_dtype=pl.String,
            )
            .alias(PARTNER_IDENTIFIERS_FIELD)
        )
        staged_kvk = pl.col(PARTNER_IDENTIFIERS_FIELD).map_elements(
            _has_kvk, return_dtype=pl.Boolean
        )
        skipped = partners.filter(has_number & ~staged_kvk)
        why = (
            f"is not a valid KvK number ({_KVK_DIGITS} digits), which Odoo 20 "
            f"requires for {PARTNER_IDENTIFIERS_FIELD}.{KVK_IDENTIFIER_KEY}"
        )
        columns = [
            PARTNER_IDENTIFIERS_FIELD if c == PARTNER_REGISTRY_FIELD else c
            for c in partners.columns
            if c != PARTNER_IDENTIFIERS_FIELD
        ]
        partners = partners.select(columns)
    else:
        skipped = partners.filter(has_number)
        why = (
            f"has no target field: this Odoo has neither "
            f"res.partner.{PARTNER_REGISTRY_FIELD} nor {PARTNER_IDENTIFIERS_FIELD}"
        )
        partners = partners.drop(PARTNER_REGISTRY_FIELD)
    if not skipped.height:
        return partners, None
    keys = sorted(str(k) for k in skipped.get_column("id").to_list())
    return partners, Finding(
        code="partner_registry_not_staged",
        severity=WARNING,
        message=(
            f"{len(keys)} partner(s) carry a Chamber-of-Commerce number that was "
            f"not staged: it {why}. Set them after the load."
        ),
        count=len(keys),
        sample=tuple(keys[:10]),
    )


def stage(
    ledger: CanonicalLedger,
    out_dir: str,
    *,
    mode: str = MODE_FULL_HISTORY,
    prefix: str = "xaf",
    connection_file: str | None = None,
    account_overrides: AccountOverrides | None = None,
    account_matches: MatchResult | None = None,
    allow_warnings: bool = False,
    accepted_warnings: frozenset[str] = frozenset(),
    allow_control_total_mismatch: bool = False,
    company: str | None = None,
    dedup: bool = True,
    result_account: str | None = None,
    clearing_account: str | None = None,
    default_payment_days: int = DEFAULT_PAYMENT_DAYS,
    default_payment_days_explicit: bool = False,
    open_sale_journal: str | None = None,
    open_purchase_journal: str | None = None,
    post: bool = False,
    partner_registry_field: str | None = PARTNER_REGISTRY_FIELD,
    partner_bank_number_field: str = PARTNER_BANK_NUMBER_FIELD,
    partner_identifiers: Mapping[str, Mapping[str, Any]] | None = None,
    import_worker: int | None = None,
    import_batch_size: int | None = None,
) -> StageResult:
    """Transform a ledger and write a loadable stage directory.

    Args:
        ledger: The canonical ledger to stage.
        out_dir: The directory to write to (created if missing).
        mode: ``full_history`` or ``cutover``.
        prefix: The external-id prefix.
        connection_file: The Odoo connection file to embed in ``flows.yml``; a
            placeholder is written when omitted.
        account_overrides: Parsed overrides from an edited ``account_map.csv``.
        account_matches: The RPC match result from ``--match-accounts`` (its
            external ids are merged over the map's ``target_xmlid`` pins, and its
            metadata drives the match review and checks).
        allow_warnings: When True, warnings do not block staging.
        accepted_warnings: Warning codes to accept individually (each no longer
            blocks even without ``allow_warnings``); other warnings still block.
        allow_control_total_mismatch: When True, a ``control_total_mismatch``
            error does not block (its own explicit override).
        company: A company id or external id to target, embedded as
            ``company_id`` on every flow step (required when the target Odoo has
            more than one company).
        dedup: Merge customer/supplier records sharing a KvK/VAT (default on).
        result_account: In cutover, a source account id to close the
            profit-and-loss accounts into; None carries each P&L balance.
        clearing_account: In cutover, the open-item clearing account id; a
            synthetic default is used (and staged) when omitted.
        default_payment_days: Days after the invoice date for a derived due date.
        default_payment_days_explicit: When True, the operator set
            ``--default-payment-days`` on purpose, so the ``derived_due_date``
            finding is informational (never blocks) rather than a warning.
        open_sale_journal: In cutover, a source journal id for sale open-item
            invoices; a dedicated sale journal is staged when omitted.
        open_purchase_journal: In cutover, a source journal id for the bills; a
            dedicated purchase journal is staged when omitted.
        post: When True, the generated ``flows.yml`` also posts the loaded
            ``account.move`` entries (a one-way step); the default stays draft.
        partner_registry_field: The target's ``res.partner`` field for the
            Chamber-of-Commerce number. ``additional_identifiers`` (Odoo 20)
            stages it as ``{"NL_KVK": ...}``; None (no such field) leaves the
            column out of ``partners.csv``. Either way preflight names the
            partners whose number was not staged.
        partner_bank_number_field: The target's ``res.partner.bank``
            account-number field (``acc_number`` on Odoo 16-19,
            ``account_number`` on Odoo 20); the staged column is named after it.
        partner_identifiers: On Odoo 20, the identifiers the target's partners
            already carry, keyed by external id. Odoo replaces the whole JSON
            on write, so the KvK number is merged into these.
        import_worker: When set, every generated import step carries
            ``worker: N`` so the flow loads with that parallelism; None leaves
            the import command's single-worker default. A parallel
            ``account.move`` load can contend on database locks — the import
            command warns when that is asked for.
        import_batch_size: When set, every generated import step carries
            ``batch_size: N``; None leaves the import command's default.

    Returns:
        StageResult: What was written and the preflight report.
    """
    overrides = account_overrides or AccountOverrides()
    rpc_matches = account_matches or MatchResult()
    match_xmlids = {code: m.xmlid for code, m in rpc_matches.matches.items()}
    matches = {**overrides.matches, **match_xmlids}
    result: TransformResult = transform(
        ledger,
        prefix=prefix,
        mode=mode,
        account_overrides=overrides.types,
        reconcile_overrides=overrides.reconcile,
        account_matches=matches,
        match_meta=rpc_matches.matches,
        match_collisions=rpc_matches.unmatched_present,
        dedup=dedup,
        result_account=result_account,
        clearing_account=clearing_account,
        default_payment_days=default_payment_days,
        open_sale_journal=open_sale_journal,
        open_purchase_journal=open_purchase_journal,
        default_receivable=rpc_matches.default_receivable,
        default_payable=rpc_matches.default_payable,
    )
    report = run_preflight(ledger, result, default_payment_days_explicit)
    partners, registry_finding = _stage_partner_registry(
        result.partners, partner_registry_field, partner_identifiers
    )
    if registry_finding is not None:
        report.findings.append(registry_finding)

    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}

    def _emit(name: str, frame: pl.DataFrame) -> None:
        path = directory / name
        _write_csv(frame, path)
        files[name] = str(path.resolve())

    _emit("partners.csv", partners)
    _emit("partner_receivable.csv", result.partner_receivable)
    _emit("partner_payable.csv", result.partner_payable)
    banks = result.partner_banks
    if (
        partner_bank_number_field != PARTNER_BANK_NUMBER_FIELD
        and PARTNER_BANK_NUMBER_FIELD in banks.columns
    ):
        banks = banks.rename({PARTNER_BANK_NUMBER_FIELD: partner_bank_number_field})
    _emit("partner_banks.csv", banks)
    _emit("accounts.csv", result.accounts)
    _emit("journals.csv", result.journals)
    _emit("moves.csv", result.moves)
    _emit("open_invoices.csv", result.open_invoices)
    _emit("account_map.csv", result.account_map)
    _emit("account_matches.csv", result.account_matches)
    _emit("partner_aliases.csv", result.alias_map)
    _emit("open_items.csv", result.open_items)

    preflight_path = directory / "preflight.json"
    report_dict = report.to_dict()
    # Record which warnings were deliberately accepted (and how), so a later
    # sign-off can show what was waved through — not just that staging passed.
    report_dict["accepted"] = report.accepted(
        allow_warnings=allow_warnings, accepted_warnings=accepted_warnings
    )
    preflight_path.write_text(
        json.dumps(report_dict, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    files["preflight.json"] = str(preflight_path.resolve())

    allowed_errors = (
        frozenset({"control_total_mismatch"})
        if allow_control_total_mismatch
        else frozenset()
    )
    blocked = report.is_blocking(
        allow_warnings=allow_warnings,
        allowed_errors=allowed_errors,
        accepted_warnings=accepted_warnings,
    )
    flows = directory / "flows.yml"
    flows_path: str | None = None
    if blocked:
        # Never leave a stale, loadable flows.yml next to data that failed
        # preflight — a re-stage that now blocks must not look runnable.
        flows.unlink(missing_ok=True)
    else:
        empty = {
            "partner_receivable.csv": result.partner_receivable.height == 0,
            "partner_payable.csv": result.partner_payable.height == 0,
            "partner_banks.csv": result.partner_banks.height == 0,
            "open_invoices.csv": result.open_invoices.height == 0,
        }
        steps = [
            (step_id, files[csv], model, is_o2m)
            for step_id, csv, model, is_o2m in _STEPS
            if not (step_id in _OPTIONAL_STEPS and empty.get(csv, False))
        ]
        flows.write_text(
            _flows_yaml(
                steps,
                connection_file,
                company,
                str(directory.resolve()),
                post=post,
                import_worker=import_worker,
                import_batch_size=import_batch_size,
            ),
            encoding="utf-8",
        )
        flows_path = str(flows.resolve())
        files["flows.yml"] = flows_path

    return StageResult(
        out_dir=str(directory.resolve()),
        report=report,
        blocked=blocked,
        files=files,
        flows_path=flows_path,
        matched_accounts=result.matched_accounts,
    )
