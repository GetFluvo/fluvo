"""Workflow to create default variants for product templates that have none.

Odoo's ORM auto-creates a default variant when a ``product.template`` is created,
but the ``load()`` import API does not. Templates imported (or migrated) without
attribute lines can therefore end up with ``product_variant_count == 0``, which
makes them unusable in sales/purchase orders, BoMs, etc. (issue #188).

This workflow finds those templates and creates the missing default variant by
creating a ``product.product`` linked to each one. ``_create_variant_ids`` is a
private method and cannot be invoked over RPC, but creating the variant record
directly achieves the same result for attribute-less templates.
"""

from typing import Any

from rich.console import Console
from rich.panel import Panel

from ...lib import conf_lib
from ...logging_config import log


def _create_default_variants(
    product_obj: Any, template_ids: list[int], batch_size: int = 200
) -> tuple[int, int]:
    """Create one default product.product per template id, in batches.

    Args:
        product_obj: The ``product.product`` model proxy.
        template_ids: Template ids to give a default variant.
        batch_size: Variants to create per RPC call.

    Returns:
        tuple[int, int]: ``(created, failed)`` counts.
    """
    created = 0
    failed = 0
    for start in range(0, len(template_ids), batch_size):
        batch = template_ids[start : start + batch_size]
        try:
            # Batch create works on Odoo >= 14. Older Odoo rejects a list of
            # dicts, so fall back to one-by-one creation if the batch call fails.
            product_obj.create([{"product_tmpl_id": tid} for tid in batch])
            created += len(batch)
        except Exception as batch_err:
            log.warning(
                f"Batch variant creation failed ({batch_err}); "
                "falling back to individual creation."
            )
            for tid in batch:
                try:
                    product_obj.create({"product_tmpl_id": tid})
                    created += 1
                except Exception as item_err:
                    failed += 1
                    log.error(
                        f"Failed to create variant for template {tid}: {item_err}"
                    )
    return created, failed


def run_create_missing_variants(
    config: str | dict[str, Any],
    domain: list[Any] | None = None,
    batch_size: int = 200,
    dry_run: bool = False,
) -> bool:
    """Create a default variant for every product template that has none.

    Args:
        config: Connection config — a ``.conf`` file path or a connection dict.
        domain: Optional extra Odoo domain to scope which templates are checked
            (combined with the no-variant filter).
        batch_size: How many variants to create per RPC ``create`` call.
        dry_run: If True, only report how many templates would be fixed.

    Returns:
        bool: True on success (including when there is nothing to do); False if
        the connection fails or any create batch fails.
    """
    log.info("--- Starting Create Missing Variants Workflow ---")
    try:
        if isinstance(config, dict):
            connection: Any = conf_lib.get_connection_from_dict(config)
        else:
            connection = conf_lib.get_connection_from_config(config_file=config)
        template_obj = connection.get_model("product.template")
        product_obj = connection.get_model("product.product")
    except Exception as e:
        log.error(f"Failed to connect to Odoo: {e}")
        return False

    search_domain: list[Any] = list(domain) if domain else []
    # Filter on the ``product_variant_ids`` relation, not ``product_variant_count``:
    # the count is a non-stored computed field and Odoo 19 rejects it in a search
    # domain ("Cannot convert ... to SQL because it is not stored"). The one2many is
    # a real relational field, so "no variants" is expressible across all versions.
    search_domain.append(("product_variant_ids", "=", False))

    try:
        orphan_ids = template_obj.search(search_domain)
    except Exception as e:
        log.error(f"Failed to search for templates without variants: {e}")
        return False

    if not orphan_ids:
        log.info("No product templates without variants found. Nothing to do.")
        return True

    log.info(f"Found {len(orphan_ids)} product template(s) without variants.")
    if dry_run:
        log.info("Dry run: no variants will be created.")
        return True

    created, failed = _create_default_variants(product_obj, orphan_ids, batch_size)
    log.info(
        f"--- Create Missing Variants Finished: {created} created, {failed} failed ---"
    )
    return failed == 0


def missing_variants_message(count: int) -> str:
    """Build the on-screen warning for imported templates that have no variant.

    Args:
        count: The number of imported templates without a variant.

    Returns:
        str: The warning text, naming the command that creates the variants.
    """
    return (
        f"{count} imported product template(s) have no variant yet. Odoo creates "
        "the default variant when a product is made in the interface, but not on "
        "import, so these products cannot be used on sales orders, purchase "
        "orders or bills of materials until one exists.\n\n"
        "Create them with: [bold cyan]fluvo workflow create-missing-variants"
        "[/bold cyan] (same connection options as this import),\n"
        "or re-run the import with [bold cyan]--fix-missing-variants[/bold cyan]."
    )


def check_missing_variants_after_import(
    config: str | dict[str, Any],
    model: str | None,
    id_map: dict[str, int],
    fix: bool = False,
) -> int:
    """Post-import guardrail: warn (or fix) when imported templates lack variants.

    Odoo's ``load()`` does not auto-create default variants, so a
    ``product.template`` import can silently leave templates with no variants
    (#188). This checks the *just-imported* templates and warns; with ``fix=True``
    it creates the missing default variants inline. A no-op for other models.

    Args:
        config: Connection config — a ``.conf`` file path or a connection dict.
        model: The model that was just imported.
        id_map: Mapping of external IDs to database IDs from the import.
        fix: If True, create the missing variants; otherwise only warn.

    Returns:
        int: The number of imported templates found without a variant.
    """
    if model != "product.template" or not id_map:
        return 0

    db_ids = list(set(id_map.values()))
    try:
        if isinstance(config, dict):
            connection: Any = conf_lib.get_connection_from_dict(config)
        else:
            connection = conf_lib.get_connection_from_config(config_file=config)
        template_obj = connection.get_model("product.template")
        product_obj = connection.get_model("product.product")
        # Batch the search: a large import can yield tens of thousands of ids,
        # and a single "in" query risks oversized RPC payloads / slow SQL.
        orphan_ids: list[int] = []
        for i in range(0, len(db_ids), 2000):
            orphan_ids.extend(
                template_obj.search(
                    [
                        ("id", "in", db_ids[i : i + 2000]),
                        # See run_create_missing_variants: search the relation, not
                        # the non-stored product_variant_count (unsearchable on 19).
                        ("product_variant_ids", "=", False),
                    ]
                )
            )
    except Exception as e:
        log.warning(f"Could not check imported templates for missing variants: {e}")
        return 0

    if not orphan_ids:
        return 0

    if fix:
        log.warning(
            f"{len(orphan_ids)} imported product template(s) have no variants; "
            "creating the missing default variants (--fix-missing-variants)."
        )
        # Create directly from the ids already found (no re-search), with the
        # shared helper's internal batching.
        _create_default_variants(product_obj, orphan_ids)
    else:
        log.warning(
            f"{len(orphan_ids)} imported product template(s) have NO variants and "
            "are unusable in sales/purchase orders and BoMs (Odoo's load() does not "
            "auto-create them). Fix with 'fluvo workflow create-missing-variants', "
            "or re-run the import with --fix-missing-variants."
        )
        # The log line above is easy to miss under the import summary, and the
        # consequence only shows up later (the product cannot be picked on an
        # order), so repeat it as the last thing on screen.
        Console().print(
            Panel(
                missing_variants_message(len(orphan_ids)),
                title="[bold yellow]Products without a variant[/bold yellow]",
            )
        )
    return len(orphan_ids)
