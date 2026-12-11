"""Configuration catalogue: compare a whole set of settings models in one run (#429).

Copying configuration from one database to another (production to a test
database that must keep its own users and data, or the other way round) is a
per-model comparison repeated over a known set of models, each with its own
natural key and the fields that matter. This module holds that knowledge as
data, and runs :func:`fluvo.lib.compare.run_compare` once per model, in load
order, against a second Odoo.

Version differences (Odoo 16-20) are handled at run time rather than with
per-version tables: an entry lists *candidate* keys and fields, and a run keeps
only what both instances actually have, reporting what it dropped. A model
that is missing on either side (its module is not installed) is skipped and
reported, never silently ignored.

Both sides are read with every company the connecting user may access and with
archived records included. Without that, an RPC read sees only the user's
default company, and a new company's records would look missing.
"""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from typing import Any

import polars as pl

from ..logging_config import log
from .compare import (
    ACTION_COLUMN,
    CompareError,
    CompareOptions,
    CompareResult,
    creates_path,
    run_compare,
)
from .conf_lib import get_connection_from_config
from .core import NullReporter, RunReporter


@dataclass(frozen=True)
class CatalogueEntry:
    """One model in a catalogue.

    Attributes:
        model: The technical model name.
        keys: Candidate natural keys, best first. The first whose fields exist
            on both sides is used.
        fields: Candidate fields to compare; those missing on either side are
            dropped and reported.
        domain: A domain applied on both sides.
        note: Why the entry looks the way it does, for the report.
    """

    model: str
    keys: tuple[tuple[str, ...], ...]
    fields: tuple[str, ...]
    domain: tuple[Any, ...] = ()
    note: str = ""


_PERMS = ("perm_read", "perm_write", "perm_create", "perm_unlink")

#: Settings and configuration, in load order (a record's dependencies first).
CONFIG: tuple[CatalogueEntry, ...] = (
    CatalogueEntry(
        "res.company",
        (("name",),),
        (
            "email",
            "phone",
            "website",
            "vat",
            "company_registry",
            "currency_id",
            "country_id",
            "street",
            "street2",
            "zip",
            "city",
            "report_header",
            "report_footer",
        ),
        note="parent_id is left out: Odoo refuses to change a company's hierarchy",
    ),
    CatalogueEntry(
        "ir.config_parameter",
        (("key",),),
        ("value",),
        domain=(("key", "not like", "database.%"),),
        note="database.* parameters identify a database and are never copied",
    ),
    CatalogueEntry(
        "res.groups",
        (("name", "privilege_id"), ("name", "category_id"), ("name",)),
        ("implied_ids", "comment"),
    ),
    CatalogueEntry(
        "ir.model.access",
        (("model_id", "group_id", "name"),),
        (*_PERMS, "active"),
    ),
    CatalogueEntry(
        "ir.rule",
        (("name", "model_id"),),
        ("domain_force", "groups", *_PERMS, "active"),
    ),
    CatalogueEntry(
        "mail.template",
        (("name", "model_id"),),
        (
            "subject",
            "email_from",
            "email_to",
            "email_cc",
            "partner_to",
            "reply_to",
            "lang",
            "auto_delete",
            "body_html",
            "active",
        ),
        note="name is not unique on its own; it is keyed with its model",
    ),
    CatalogueEntry(
        "sale.order.template",
        (("name", "company_id"),),
        (
            "number_of_days",
            "require_signature",
            "require_payment",
            "prepayment_percent",
            "note",
            "active",
        ),
    ),
    CatalogueEntry(
        "stock.warehouse",
        (("code", "company_id"),),
        ("name", "reception_steps", "delivery_steps", "partner_id", "active"),
    ),
    CatalogueEntry(
        "stock.route",
        (("name", "company_id"),),
        (
            "sequence",
            "product_selectable",
            "product_categ_selectable",
            "warehouse_selectable",
            "sale_selectable",
            "warehouse_ids",
            "active",
        ),
    ),
    CatalogueEntry(
        "stock.rule",
        (("name", "route_id", "company_id"),),
        (
            "action",
            "picking_type_id",
            "location_src_id",
            "location_dest_id",
            "location_id",
            "procure_method",
            "delay",
            "sequence",
            "active",
        ),
    ),
    CatalogueEntry(
        "account.journal",
        (("code", "company_id"),),
        ("name", "type", "currency_id", "default_account_id", "sequence", "active"),
    ),
    CatalogueEntry(
        "account.tax",
        (("name", "company_id", "type_tax_use"),),
        (
            "amount",
            "amount_type",
            "description",
            "price_include",
            "price_include_override",
            "include_base_amount",
            "tax_group_id",
            "country_id",
            "sequence",
            "active",
        ),
    ),
    CatalogueEntry(
        "account.fiscal.position",
        (("name", "company_id"),),
        ("auto_apply", "vat_required", "country_id", "sequence", "note", "active"),
    ),
)

CATALOGUES: dict[str, tuple[CatalogueEntry, ...]] = {"config": CONFIG}


@dataclass
class ModelOutcome:
    """What a catalogue run did for one model.

    Attributes:
        order: 1-based load order.
        model: The model.
        status: ``compared``, ``skipped`` or ``failed``.
        key: The key used.
        fields: The fields compared.
        dropped_fields: Catalogue fields missing on either side.
        reason: Why a model was skipped or failed.
        result: The comparison result, when compared.
        fixes_file: The fix file written, if it has rows.
        creates_file: The separate create file, when the fix file addresses
            records by database id (see :func:`fluvo.lib.compare.split_fixes`).
        updates: Update rows written.
        creates: Create rows written.
    """

    order: int
    model: str
    status: str
    key: list[str] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)
    dropped_fields: list[str] = field(default_factory=list)
    reason: str = ""
    result: CompareResult | None = None
    fixes_file: str = ""
    creates_file: str = ""
    updates: int = 0
    creates: int = 0


def get_catalogue(name: str) -> tuple[CatalogueEntry, ...]:
    """Return a catalogue by name.

    Args:
        name: The catalogue name.

    Returns:
        tuple[CatalogueEntry, ...]: Its entries, in load order.

    Raises:
        CompareError: For an unknown name.
    """
    try:
        return CATALOGUES[name]
    except KeyError:
        known = ", ".join(sorted(CATALOGUES))
        raise CompareError(f"Unknown catalogue '{name}'. Known: {known}.") from None


def _fields_of(connection: Any, model: str) -> dict[str, Any] | None:
    """Return a model's fields, or None when the model does not exist there.

    Args:
        connection: An Odoo connection.
        model: The model.

    Returns:
        dict[str, Any] | None: ``fields_get`` output, or None.
    """
    try:
        return dict(connection.get_model(model).fields_get())
    except Exception as exc:  # the model's module is not installed
        log.debug(f"{model}: not readable ({exc})")
        return None


def _all_companies_context(connection: Any) -> dict[str, Any]:
    """A read context that sees every company the user may access, archived too.

    Args:
        connection: An Odoo connection.

    Returns:
        dict[str, Any]: The context.
    """
    from .odoo_lib import user_company_ids

    context: dict[str, Any] = {"active_test": False}
    try:
        # user_company_ids resolves the uid protocol-agnostically — conn.user_id
        # is absent on the Odoo 19 json2 bearer connection.
        company_ids = user_company_ids(connection)
        if company_ids:
            context["allowed_company_ids"] = company_ids
    except Exception as exc:  # pragma: no cover - fall back to the default company
        log.warning(f"Could not read the user's companies ({exc}); reading default.")
    return context


def plan_entry(
    entry: CatalogueEntry,
    target_fields: dict[str, Any] | None,
    source_fields: dict[str, Any] | None,
) -> tuple[list[str], list[str], list[str], str]:
    """Decide the key and fields for one entry from what both sides have.

    Args:
        entry: The catalogue entry.
        target_fields: The target's ``fields_get``, or None if absent.
        source_fields: The source's ``fields_get``, or None if absent.

    Returns:
        tuple[list[str], list[str], list[str], str]: ``(key, fields, dropped,
        reason)``; ``reason`` is non-empty when the model must be skipped.
    """
    if target_fields is None or source_fields is None:
        side = "target" if target_fields is None else "source"
        neither = target_fields is None and source_fields is None
        where = "either side" if neither else f"the {side}"
        return [], [], [], f"model not installed on {where}"
    both = set(target_fields) & set(source_fields)
    key = next((list(k) for k in entry.keys if set(k) <= both), None)
    if key is None:
        return [], [], [], f"no key available on both sides (tried {entry.keys})"
    fields = [f for f in entry.fields if f in both and f not in key]
    dropped = [f for f in entry.fields if f not in both]
    return key, fields, dropped, ""


def run_catalogue_compare(
    config: str | dict[str, Any],
    against_connection: str | dict[str, Any],
    catalogue: str = "config",
    *,
    output_dir: str,
    models: list[str] | None = None,
    options: CompareOptions | None = None,
    include_creates: bool = True,
    company_map: dict[str, str] | None = None,
    separator: str = ";",
    reporter: RunReporter | None = None,
) -> list[ModelOutcome]:
    """Compare every model of a catalogue between two Odoo instances.

    Writes, in ``output_dir``:

    * ``report.csv`` -- one row per model: status, key, counts, fix file;
    * ``differences.csv`` -- every differing cell, all models, long format;
    * ``NN_<model>_fixes.csv`` -- a reviewed-then-imported fix file per model
      that has something to change, numbered in load order.

    Nothing is written to either Odoo.

    Args:
        config: The **target** connection (the database to change).
        against_connection: The **source** connection (the reference).
        catalogue: The catalogue name.
        output_dir: Where to write the report and fix files.
        models: Restrict the run to these models (catalogue order is kept).
        options: Comparison settings.
        include_creates: Write source-only records as creates.
        company_map: Source company name -> target company name, applied to
            the source before matching (#430).
        separator: CSV delimiter for the files written.
        reporter: Progress sink.

    Returns:
        list[ModelOutcome]: One outcome per catalogue model, in load order.

    Raises:
        CompareError: For an unknown catalogue or a model not in it.
    """
    reporter = reporter or NullReporter()
    entries = get_catalogue(catalogue)
    if models:
        unknown = sorted(set(models) - {e.model for e in entries})
        if unknown:
            raise CompareError(
                f"Not in catalogue '{catalogue}': {unknown}. "
                f"Known: {[e.model for e in entries]}."
            )
        entries = tuple(e for e in entries if e.model in models)
    os.makedirs(output_dir, exist_ok=True)

    reporter.on_phase("connecting")
    target = get_connection_from_config(config)
    source = get_connection_from_config(against_connection)
    target_ctx = _all_companies_context(target)
    source_ctx = _all_companies_context(source)

    outcomes: list[ModelOutcome] = []
    diff_parts: list[pl.DataFrame] = []
    for order, entry in enumerate(entries, start=1):
        reporter.on_phase(f"comparing {entry.model}")
        key, fields, dropped, reason = plan_entry(
            entry, _fields_of(target, entry.model), _fields_of(source, entry.model)
        )
        outcome = ModelOutcome(order, entry.model, "skipped", key, fields, dropped)
        if reason:
            outcome.reason = reason
            outcomes.append(outcome)
            continue
        fixes = os.path.join(
            output_dir, f"{order:02d}_{entry.model.replace('.', '_')}_fixes.csv"
        )
        try:
            result = run_compare(
                config=config,
                model=entry.model,
                file=None,
                key=",".join(key),
                against_connection=against_connection,
                against_domain=list(entry.domain),
                against_context=source_ctx,
                fields=",".join(fields),
                domain=list(entry.domain),
                context=target_ctx,
                delimiter=separator,
                options=options,
                fmt="none",
                write_fixes=fixes,
                include_creates=include_creates,
                company_map=company_map,
            )
        except CompareError as exc:
            outcome.status, outcome.reason = "failed", str(exc)
            outcomes.append(outcome)
            continue
        outcome.status, outcome.result = "compared", result
        for path, attr in (
            (fixes, "fixes_file"),
            (creates_path(fixes), "creates_file"),
        ):
            if not os.path.exists(path):
                continue
            written = pl.read_csv(path, separator=separator, infer_schema_length=0)
            if not written.height:
                os.remove(path)
                continue
            setattr(outcome, attr, path)
            actions = written[ACTION_COLUMN].to_list()
            outcome.updates += actions.count("update")
            outcome.creates += actions.count("create")
        if not result.differences.is_empty():
            diff_parts.append(
                result.differences.select(
                    pl.lit(entry.model).alias("model"),
                    pl.concat_str(
                        [pl.col(k).cast(pl.String).fill_null("") for k in key],
                        separator=" | ",
                    ).alias("key"),
                    "field",
                    "source_value",
                    "target_value",
                )
            )
        outcomes.append(outcome)

    _write_report(os.path.join(output_dir, "report.csv"), outcomes, separator)
    diff_schema = {
        c: pl.String for c in ("model", "key", "field", "source_value", "target_value")
    }
    differences = (
        pl.concat(diff_parts, how="vertical")
        if diff_parts
        else pl.DataFrame(schema=diff_schema)
    )
    differences.write_csv(
        os.path.join(output_dir, "differences.csv"), separator=separator
    )
    return outcomes


def _write_report(path: str, outcomes: list[ModelOutcome], separator: str) -> None:
    """Write the one-row-per-model summary.

    Args:
        path: Destination.
        outcomes: The run's outcomes.
        separator: CSV delimiter.
    """
    header = [
        "order",
        "model",
        "status",
        "key",
        "fields",
        "matched",
        "identical",
        "differing_records",
        "only_in_source",
        "only_in_target",
        "duplicate_keys",
        "updates",
        "creates",
        "fixes_file",
        "creates_file",
        "dropped_fields",
        "reason",
    ]
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=separator)
        writer.writerow(header)
        for o in outcomes:
            s = o.result.stats if o.result else None
            writer.writerow(
                [
                    o.order,
                    o.model,
                    o.status,
                    ",".join(o.key),
                    ",".join(o.fields),
                    s.matched_records if s else "",
                    s.identical_records if s else "",
                    s.differing_records if s else "",
                    s.only_in_source if s else "",
                    s.only_in_target if s else "",
                    (s.duplicate_source_keys + s.duplicate_target_keys) if s else "",
                    o.updates,
                    o.creates,
                    o.fixes_file,
                    o.creates_file,
                    ",".join(o.dropped_fields),
                    o.reason,
                ]
            )
