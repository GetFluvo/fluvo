"""Adopt existing target records by a declared natural key (ADR 0004).

Fluvo decides *create* vs *update* on the file's external id alone. That is
wrong when the target already holds the records under a different identity (an
earlier load's convention, hand-typed records with no external id, or a module's
own ids): Fluvo finds no match and creates a parallel, duplicate set.

Adoption closes that gap. A row is matched to an existing record by a declared
natural key, and the match is recorded by giving the existing record the file's
external id — *in addition* to any id it already has. From then on a normal
import updates the record instead of duplicating it.

This module is the first increment of the ADR: **scalar key columns** on an
explicit ``fluvo adopt`` step. The engine (:func:`plan_adoption`) is pure and
decides every row; the thin RPC helpers read the target index, refuse an
external id under an installed module's name, and write the ``ir.model.data``
rows. ``--adopt-by`` folded into the ``import`` preflight is deliberately left
for a follow-up.

A relational key column (``field/id``) is still rejected on ``--adopt-by``: when
a match cannot be inferred from a scalar key, the ``--by-id`` mode
(:func:`plan_adoption_by_id` / :func:`run_adopt_by_id`) takes the correspondence
from the file instead — an ``id`` column (the external id to add) beside a
``.id`` column (the target database id), which the caller may compute however it
likes (for example from ``compare`` or ``export``). Both modes share the
conflict checks, the installed-module refusal, the adoption log and the fail
file.
"""

from __future__ import annotations

import contextlib
import csv
import os
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from ..logging_config import log
from .core import InputError

#: Max values per ``search_read`` domain when reading the target index.
_READ_CHUNK = 500

#: Decision buckets a row can fall into. ``adopt`` and ``create`` proceed;
#: the rest are reported and, except ``already``, written to the fail file.
ADOPT = "adopt"
CREATE = "create"
ALREADY = "already"
AMBIGUOUS = "ambiguous"
EMPTY_KEY = "empty_key"
CONFLICT = "conflict"
#: ``--by-id`` only: a row whose ``.id`` is missing, not an integer, or names no
#: existing record. These are reported and written to the fail file.
INVALID = "invalid"


@dataclass(frozen=True)
class TargetRecord:
    """One existing target record that can carry a key.

    Attributes:
        db_id: The record's database id.
        xmlids: The external ids the record already has.
    """

    db_id: int
    xmlids: frozenset[str] = frozenset()


@dataclass
class RowDecision:
    """The decision for one file row.

    Attributes:
        index: The row's 0-based position in the file.
        ext_id: The row's external id (its ``id`` column).
        key: The row's natural-key tuple, as stored strings.
        bucket: One of the module-level decision constants.
        db_id: The target database id to adopt (``adopt`` only).
        reason: A human-readable reason (fail buckets only).
    """

    index: int
    ext_id: str
    key: tuple[str, ...]
    bucket: str
    db_id: int | None = None
    reason: str = ""


@dataclass
class AdoptionPlan:
    """The outcome of planning adoption for a whole file.

    Attributes:
        decisions: One :class:`RowDecision` per file row, in file order.
    """

    decisions: list[RowDecision] = field(default_factory=list)

    def by_bucket(self, bucket: str) -> list[RowDecision]:
        """Return the decisions in one bucket.

        Args:
            bucket: One of the module-level decision constants.

        Returns:
            list[RowDecision]: The matching decisions, in file order.
        """
        return [d for d in self.decisions if d.bucket == bucket]

    @property
    def to_adopt(self) -> dict[str, int]:
        """Return the external-id -> database-id map to write.

        Returns:
            dict[str, int]: One entry per row that will be adopted.
        """
        return {
            d.ext_id: d.db_id
            for d in self.decisions
            if d.bucket == ADOPT and d.db_id is not None
        }

    def counts(self) -> dict[str, int]:
        """Return the number of rows in each bucket.

        Returns:
            dict[str, int]: Bucket name -> row count (missing buckets omitted).
        """
        out: dict[str, int] = defaultdict(int)
        for d in self.decisions:
            out[d.bucket] += 1
        return dict(out)


def resolve_key_columns(key_cols: list[str], header: list[str]) -> None:
    """Validate the declared key columns against the file header.

    Args:
        key_cols: The columns named by ``--adopt-by``.
        header: The file's column names.

    Raises:
        InputError: A key column is missing, duplicated, is the ``id`` column, or
            is a relational (``field/id`` / ``field/.id``) column, which this
            increment does not yet support.
    """
    if not key_cols:
        raise InputError("--adopt-by needs at least one column.")
    seen: set[str] = set()
    for col in key_cols:
        if col in seen:
            raise InputError(f"--adopt-by lists column '{col}' twice.")
        seen.add(col)
        if col == "id":
            raise InputError("--adopt-by cannot use the 'id' column as a key.")
        if "/" in col:
            raise InputError(
                f"--adopt-by column '{col}' is relational; matching a relational "
                "key by record is not supported yet. Use scalar key columns, or "
                "resolve the relation to a scalar column with a transform first."
            )
        if col not in header:
            raise InputError(
                f"--adopt-by column '{col}' is not in the file header {header}."
            )


def _key_of(row: dict[str, Any], key_cols: list[str]) -> tuple[str, ...]:
    """Build a row's key tuple as stored strings.

    Args:
        row: The file row.
        key_cols: The key columns.

    Returns:
        tuple[str, ...]: The key values, each as a string ("" for a missing cell).
    """
    out: list[str] = []
    for col in key_cols:
        value = row.get(col)
        out.append("" if value is None else str(value))
    return tuple(out)


def plan_adoption(
    rows: list[dict[str, Any]],
    key_cols: list[str],
    target_index: dict[tuple[str, ...], list[TargetRecord]],
    known_id_dbid: dict[str, int],
    empty_key_policy: str = "create",
    foreign_model_ids: dict[str, str] | None = None,
) -> AdoptionPlan:
    """Decide, for every file row, whether to adopt, create, skip or fail.

    The engine is pure: the caller supplies the target index (key -> existing
    records) and the external ids the target already holds. Matching rules follow
    ADR 0004: only rows whose id is unknown are adopted, a key must match exactly
    one record, each target is adopted at most once, and Fluvo never guesses.

    Args:
        rows: The file rows, in file order, each a column -> value mapping.
        key_cols: The natural-key columns.
        target_index: Key tuple -> the existing records that carry that key
            (already company-scoped and, for res.partner, parent-filtered).
        known_id_dbid: External id -> database id, for every file id the target
            already holds. A row whose id is here is a normal update, not a
            candidate for adoption.
        empty_key_policy: ``create`` (default) treats an empty key as a new
            record; ``fail`` sends it to the fail file.
        foreign_model_ids: External id -> the other model it already names, for
            file ids that exist in ``ir.model.data`` under a different model.
            Such a row is a conflict: ``ir.model.data``'s ``(module, name)`` is
            unique across models, so the id cannot be added here.

    Returns:
        AdoptionPlan: One decision per row.
    """
    foreign_model_ids = foreign_model_ids or {}
    decisions: list[RowDecision] = []
    # First pass: a tentative decision per row.
    for i, row in enumerate(rows):
        ext_id = str(row.get("id") or "")
        key = _key_of(row, key_cols)
        candidates = target_index.get(key, [])

        if ext_id == "":
            # A row with no external id has nothing to adopt with: there is no id
            # to point at the matched record, and two such rows would collide on
            # the empty key in ``to_adopt``. It can only create (the blank-id
            # behaviour the import already has), never adopt.
            decisions.append(RowDecision(i, ext_id, key, CREATE))
            continue

        if any(v == "" for v in key):
            bucket = CREATE if empty_key_policy == "create" else EMPTY_KEY
            reason = "" if bucket == CREATE else "empty value in a key column"
            decisions.append(RowDecision(i, ext_id, key, bucket, reason=reason))
            continue

        if ext_id in foreign_model_ids:
            decisions.append(
                RowDecision(
                    i,
                    ext_id,
                    key,
                    CONFLICT,
                    reason=_foreign_reason(ext_id, foreign_model_ids),
                )
            )
            continue

        if ext_id in known_id_dbid:
            # The id already exists: a normal update. Only flag the case where the
            # key points unambiguously at a *different* record than the id does.
            own = known_id_dbid[ext_id]
            if len(candidates) == 1 and candidates[0].db_id != own:
                decisions.append(
                    RowDecision(
                        i,
                        ext_id,
                        key,
                        CONFLICT,
                        reason=(
                            f"id '{ext_id}' already points at record {own}, but the "
                            f"key matches record {candidates[0].db_id}"
                        ),
                    )
                )
            else:
                decisions.append(RowDecision(i, ext_id, key, ALREADY, db_id=own))
            continue

        if not candidates:
            decisions.append(RowDecision(i, ext_id, key, CREATE))
        elif len(candidates) > 1:
            ids = ", ".join(_describe(c) for c in candidates)
            decisions.append(
                RowDecision(i, ext_id, key, AMBIGUOUS, reason=f"key matches {ids}")
            )
        else:
            decisions.append(
                RowDecision(i, ext_id, key, ADOPT, db_id=candidates[0].db_id)
            )

    _claim_each_id_once(decisions)
    _claim_each_target_once(decisions)
    return AdoptionPlan(decisions=decisions)


def _foreign_reason(ext_id: str, foreign_model_ids: dict[str, str]) -> str:
    """Build the fail-file reason for an id that already names another model.

    Args:
        ext_id: The external id.
        foreign_model_ids: External id -> the other model it already names.

    Returns:
        str: A one-line reason.
    """
    return (
        f"external id '{ext_id}' already names a record on model "
        f"'{foreign_model_ids[ext_id]}'; ir.model.data's (module, name) is unique "
        "across models, so it cannot be adopted here"
    )


def _claim_each_id_once(decisions: list[RowDecision]) -> None:
    """Demote to CONFLICT any ADOPT rows that share an external id.

    The adopted map is keyed by external id (and ``ir.model.data`` makes its
    ``(module, name)`` unique), so two rows adopting under the same external id
    would silently collapse to one — the second would overwrite the first, or
    the write would collide. Neither is written. Mutates the decisions in place.

    Args:
        decisions: The first-pass decisions, one per file row.
    """
    claimants: dict[str, list[RowDecision]] = defaultdict(list)
    for d in decisions:
        if d.bucket == ADOPT:
            claimants[d.ext_id].append(d)
    for ext_id, claims in claimants.items():
        if len(claims) > 1:
            targets = ", ".join(sorted(str(c.db_id) for c in claims))
            for d in claims:
                d.bucket = CONFLICT
                d.db_id = None
                d.reason = (
                    f"external id '{ext_id}' appears on more than one row "
                    f"(targets {targets}); an external id is adopted at most once"
                )


def _claim_each_target_once(decisions: list[RowDecision]) -> None:
    """Demote to CONFLICT any ADOPT rows that claim the same target record.

    A target may be adopted at most once. If two rows would adopt the same
    record (same or colliding keys, or the same explicit ``.id``), neither is
    written. Mutates the decisions in place.

    Args:
        decisions: The first-pass decisions, one per file row.
    """
    claimants: dict[int, list[RowDecision]] = defaultdict(list)
    for d in decisions:
        if d.bucket == ADOPT and d.db_id is not None:
            claimants[d.db_id].append(d)
    for db_id, claims in claimants.items():
        if len(claims) > 1:
            others = ", ".join(sorted(c.ext_id for c in claims))
            for d in claims:
                d.bucket = CONFLICT
                d.db_id = None
                d.reason = (
                    f"record {db_id} is claimed by more than one row ({others}); "
                    "a target is adopted at most once"
                )


def plan_adoption_by_id(
    rows: list[dict[str, Any]],
    known_id_dbid: dict[str, int],
    existing_db_ids: set[int],
    foreign_model_ids: dict[str, str] | None = None,
) -> AdoptionPlan:
    """Decide adoption for a file that names the target database id directly.

    This is the ``--by-id`` mode (ADR 0004, §3 escape hatch). Each row carries
    the external id to add (``id``) and the database id of the record to adopt
    (``.id``). Matching is not inferred from a natural key: the file states the
    correspondence, for the cases a scalar key cannot express — a relational key,
    or a map computed outside Fluvo (for example from ``compare`` or ``export``).

    The same guarantees as :func:`plan_adoption` hold: a row whose id already
    points at the named record is a no-op (``already``), one that points
    elsewhere is a ``conflict``, an external id appears on at most one row, and a
    target is adopted at most once. A ``.id`` that is missing, not an integer, or
    names no existing record is ``invalid``.

    Args:
        rows: The file rows, in file order, each a column -> value mapping.
        known_id_dbid: External id -> database id, for every file id the target
            already holds.
        existing_db_ids: The database ids, among those the file names, that exist
            in the target model.
        foreign_model_ids: External id -> the other model it already names, for
            file ids that exist in ``ir.model.data`` under a different model.
            Such a row is a conflict: ``ir.model.data``'s ``(module, name)`` is
            unique across models, so the id cannot be added here.

    Returns:
        AdoptionPlan: One decision per row.
    """
    foreign_model_ids = foreign_model_ids or {}
    decisions: list[RowDecision] = []
    for i, row in enumerate(rows):
        ext_id = str(row.get("id") or "").strip()
        raw = row.get(".id")
        raw_id = "" if raw is None else str(raw).strip()
        key = (raw_id,)

        if ext_id == "":
            decisions.append(
                RowDecision(i, ext_id, key, INVALID, reason="row has no 'id' to adopt")
            )
            continue
        if ext_id in foreign_model_ids:
            decisions.append(
                RowDecision(
                    i,
                    ext_id,
                    key,
                    CONFLICT,
                    reason=_foreign_reason(ext_id, foreign_model_ids),
                )
            )
            continue
        if raw_id == "":
            decisions.append(
                RowDecision(
                    i, ext_id, key, INVALID, reason="row has no '.id' (database id)"
                )
            )
            continue
        try:
            db_id = int(raw_id)
        except (ValueError, TypeError):
            decisions.append(
                RowDecision(
                    i,
                    ext_id,
                    key,
                    INVALID,
                    reason=f"'.id' must be a database id (an integer), got '{raw_id}'",
                )
            )
            continue
        if db_id not in existing_db_ids:
            decisions.append(
                RowDecision(
                    i,
                    ext_id,
                    key,
                    INVALID,
                    db_id=db_id,
                    reason=f"no target record has database id {db_id}",
                )
            )
            continue
        if ext_id in known_id_dbid:
            own = known_id_dbid[ext_id]
            if own != db_id:
                decisions.append(
                    RowDecision(
                        i,
                        ext_id,
                        key,
                        CONFLICT,
                        reason=(
                            f"id '{ext_id}' already points at record {own}, but the "
                            f"file names record {db_id}"
                        ),
                    )
                )
            else:
                decisions.append(RowDecision(i, ext_id, key, ALREADY, db_id=own))
            continue
        decisions.append(RowDecision(i, ext_id, key, ADOPT, db_id=db_id))

    _claim_each_id_once(decisions)
    _claim_each_target_once(decisions)
    return AdoptionPlan(decisions=decisions)


def _describe(record: TargetRecord) -> str:
    """Describe a candidate record for a fail-file reason.

    Args:
        record: The candidate.

    Returns:
        str: ``db_id`` plus its external ids, if any.
    """
    if record.xmlids:
        return f"record {record.db_id} ({', '.join(sorted(record.xmlids))})"
    return f"record {record.db_id}"


def split_module_prefix(ext_id: str) -> tuple[str, str]:
    """Split an external id into its module prefix and name.

    Args:
        ext_id: The external id, e.g. ``__import__.src1_res_partner_42``.

    Returns:
        tuple[str, str]: ``(module, name)``; the module is "" when there is no dot.
    """
    if "." in ext_id:
        module, name = ext_id.split(".", 1)
        return module, name
    return "", ext_id


def _as_str(value: Any) -> str:
    """Normalise a read field value to a comparable string.

    Args:
        value: A value from ``search_read`` (``False`` means unset in Odoo).

    Returns:
        str: The value as a string; ``False``/``None`` become "".
    """
    if value is False or value is None:
        return ""
    return str(value)


def _chunked(values: list[str], size: int = _READ_CHUNK) -> list[list[str]]:
    """Split a list into chunks for bounded ``search_read`` domains.

    Args:
        values: The values to chunk.
        size: The chunk size.

    Returns:
        list[list[str]]: The chunks.
    """
    return [values[i : i + size] for i in range(0, len(values), size)]


def _warn_archived_matches(
    archived: list[dict[str, Any]],
    key_cols: list[str],
    rows: list[dict[str, Any]],
) -> None:
    """Warn about archived records that share an adoption key with a file row.

    These are excluded from matching by default, so their rows become CREATEs:
    naming the count points at a possible unique-constraint collision or
    duplicate before it happens, and at the option that would adopt them.

    Args:
        archived: The archived candidate records (with their key columns).
        key_cols: The scalar key columns.
        rows: The file rows.
    """
    file_keys = {tuple(_as_str(r.get(col)) for col in key_cols) for r in rows}
    file_keys.discard(tuple("" for _ in key_cols))
    colliding = sum(
        1
        for rec in archived
        if tuple(_as_str(rec.get(col)) for col in key_cols) in file_keys
    )
    if colliding:
        log.warning(
            "%d archived record(s) match the adoption key but are excluded by "
            "default; those rows will be created as new records, which can hit a "
            "unique constraint or make a duplicate. Pass --include-archived to "
            "adopt the archived records instead.",
            colliding,
        )


def build_target_index(
    connection: Any,
    model: str,
    key_cols: list[str],
    rows: list[dict[str, Any]],
    companies: list[int] | None,
    include_archived: bool = False,
) -> tuple[dict[tuple[str, ...], list[TargetRecord]], dict[str, int]]:
    """Read candidate records and the file ids the target already holds.

    Only records whose first key column holds a value present in the file are
    read (bounded by the file's footprint, not the whole model). For
    ``res.partner`` only records without a parent are read, because Odoo copies
    ``vat``/``ref`` from the commercial entity down to its contacts. When
    ``companies`` is given and the model is company-aware, the read is scoped to
    those companies plus records shared across companies.

    Archived records are **excluded** from the index by default: on a
    re-implementation or clean-up they are usually old test rows and clutter, so
    adopting them would be wrong. ``include_archived`` keeps them in (for a
    faithful replica). Either way both states are read, so that when archived
    records are excluded any that share an adoption key with a file row are
    counted and reported — a silent collision on a unique rule or a duplicate
    would otherwise be the first sign of them.

    Args:
        connection: The Odoo connection.
        model: The target model.
        key_cols: The scalar key columns.
        rows: The file rows.
        companies: The chosen company database ids, or None for no scoping.
        include_archived: Match archived (``active = False``) records too.

    Returns:
        tuple[dict[tuple[str, ...], list[TargetRecord]], dict[str, int]]:
        ``(target_index, known_id_dbid)`` — the key tuple -> candidate records
        map, and the file external id -> database id map for ids the target
        already holds.
    """
    model_obj = connection.get_model(model)
    fields_meta = model_obj.fields_get([*key_cols, "company_id", "active"], ["type"])
    company_aware = "company_id" in fields_meta
    has_active = "active" in fields_meta

    first = key_cols[0]
    first_values = sorted(
        {_as_str(r.get(first)) for r in rows if _as_str(r.get(first)) != ""}
    )

    base_domain: list[Any] = []
    # Read both active and archived states (Odoo's search hides archived by
    # default); the policy below decides which are indexed and reports the rest.
    if has_active:
        base_domain.append(("active", "in", [True, False]))
    if model == "res.partner":
        base_domain.append(("parent_id", "=", False))
    if companies and company_aware:
        base_domain += [
            "|",
            ("company_id", "=", False),
            ("company_id", "in", companies),
        ]

    read_fields = ["id", *key_cols] + (["active"] if has_active else [])
    records: list[dict[str, Any]] = []
    for chunk in _chunked(first_values):
        domain = [*base_domain, (first, "in", chunk)]
        records += model_obj.search_read(domain, read_fields)

    def _is_archived(rec: dict[str, Any]) -> bool:
        return has_active and rec.get("active") is False

    if not include_archived:
        _warn_archived_matches([r for r in records if _is_archived(r)], key_cols, rows)

    # Index by full key tuple; a candidate's external ids are filled in below.
    index: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for rec in records:
        if _is_archived(rec) and not include_archived:
            continue
        key = tuple(_as_str(rec.get(col)) for col in key_cols)
        index[key].append(int(rec["id"]))

    candidate_ids = sorted({db_id for ids in index.values() for db_id in ids})
    xmlids_of = _read_xmlids_for(connection, model, candidate_ids)
    target_index: dict[tuple[str, ...], list[TargetRecord]] = {
        key: [TargetRecord(db_id, xmlids_of.get(db_id, frozenset())) for db_id in ids]
        for key, ids in index.items()
    }

    file_ext_ids = sorted({str(r.get("id") or "") for r in rows if r.get("id")})
    known_id_dbid = _read_known_ids(connection, model, file_ext_ids)
    return target_index, known_id_dbid


def _read_xmlids_for(
    connection: Any, model: str, db_ids: list[int]
) -> dict[int, frozenset[str]]:
    """Read the external ids of the given target records, for fail-file reasons.

    Args:
        connection: The Odoo connection.
        model: The target model.
        db_ids: The candidate database ids.

    Returns:
        dict[int, frozenset[str]]: Database id -> its external ids.
    """
    if not db_ids:
        return {}
    imd = connection.get_model("ir.model.data")
    out: dict[int, set[str]] = defaultdict(set)
    for chunk in _chunked([str(i) for i in db_ids]):
        rows = imd.search_read(
            [("model", "=", model), ("res_id", "in", [int(i) for i in chunk])],
            ["module", "name", "res_id"],
        )
        for r in rows:
            out[int(r["res_id"])].add(f"{r['module']}.{r['name']}")
    return {k: frozenset(v) for k, v in out.items()}


def _read_known_ids(connection: Any, model: str, ext_ids: list[str]) -> dict[str, int]:
    """Read which of the file's external ids the target already holds.

    Args:
        connection: The Odoo connection.
        model: The target model.
        ext_ids: The file's external ids.

    Returns:
        dict[str, int]: External id -> database id, for ids that exist.
    """
    if not ext_ids:
        return {}
    imd = connection.get_model("ir.model.data")
    by_module: dict[str, list[str]] = defaultdict(list)
    for ext_id in ext_ids:
        module, name = split_module_prefix(ext_id)
        by_module[module].append(name)
    out: dict[str, int] = {}
    for module, names in by_module.items():
        for chunk in _chunked(names):
            rows = imd.search_read(
                [("model", "=", model), ("module", "=", module), ("name", "in", chunk)],
                ["module", "name", "res_id"],
            )
            for r in rows:
                out[f"{r['module']}.{r['name']}"] = int(r["res_id"])
    return out


def _read_foreign_model_ids(
    connection: Any, model: str, ext_ids: list[str]
) -> dict[str, str]:
    """Map each file external id that already names a record on another model.

    ``ir.model.data``'s ``(module, name)`` is unique across models, so an external
    id already used by a different model cannot be added here — the write would
    collide on that unique key. Such ids are reported as conflicts instead.

    Args:
        connection: The Odoo connection.
        model: The target model.
        ext_ids: The file's external ids.

    Returns:
        dict[str, str]: External id -> the other model it already names.
    """
    if not ext_ids:
        return {}
    imd = connection.get_model("ir.model.data")
    by_module: dict[str, list[str]] = defaultdict(list)
    for ext_id in ext_ids:
        module, name = split_module_prefix(ext_id)
        by_module[module].append(name)
    out: dict[str, str] = {}
    for module, names in by_module.items():
        for chunk in _chunked(names):
            rows = imd.search_read(
                [("module", "=", module), ("name", "in", chunk)],
                ["module", "name", "model"],
            )
            for r in rows:
                if r["model"] != model:
                    out[f"{r['module']}.{r['name']}"] = str(r["model"])
    return out


def _read_existing_db_ids(connection: Any, model: str, db_ids: list[int]) -> set[int]:
    """Return which of the given database ids exist in the model.

    Archived records are included: ``--by-id`` names an exact record, so whether
    it exists must not depend on its ``active`` state.

    Args:
        connection: The Odoo connection.
        model: The target model.
        db_ids: The database ids the file names.

    Returns:
        set[int]: The ids among ``db_ids`` that exist in the model.
    """
    if not db_ids:
        return set()
    model_obj = connection.get_model(model)
    has_active = "active" in model_obj.fields_get(["active"], ["type"])
    base: list[Any] = [("active", "in", [True, False])] if has_active else []
    found: set[int] = set()
    for chunk in _chunked([str(i) for i in db_ids]):
        recs = model_obj.search_read(
            [*base, ("id", "in", [int(i) for i in chunk])], ["id"]
        )
        found.update(int(r["id"]) for r in recs)
    return found


def installed_module_prefixes(connection: Any, ext_ids: list[str]) -> list[str]:
    """Return the module prefixes among the ids that name an installed module.

    Odoo treats external ids under a module's name as that module's data and can
    delete the records they point at when the module is updated. Adopted master
    data must never be exposed to that (ADR 0004 §7).

    Args:
        connection: The Odoo connection.
        ext_ids: The external ids to adopt.

    Returns:
        list[str]: The offending module prefixes, sorted and unique.
    """
    prefixes = sorted(
        {split_module_prefix(e)[0] for e in ext_ids if split_module_prefix(e)[0]}
    )
    if not prefixes:
        return []
    module_obj = connection.get_model("ir.module.module")
    found = module_obj.search_read(
        [("name", "in", prefixes), ("state", "=", "installed")], ["name"]
    )
    return sorted({r["name"] for r in found})


def write_adoptions(connection: Any, model: str, to_adopt: dict[str, int]) -> int:
    """Create the ``ir.model.data`` rows that point the file ids at the records.

    Args:
        connection: The Odoo connection.
        model: The target model.
        to_adopt: External id -> target database id.

    Returns:
        int: The number of external ids written.
    """
    imd = connection.get_model("ir.model.data")
    written = 0
    for ext_id, db_id in to_adopt.items():
        module, name = split_module_prefix(ext_id)
        imd.create(
            {"module": module, "name": name, "model": model, "res_id": int(db_id)}
        )
        written += 1
    return written


def write_adoption_log(
    path: str, model: str, key_cols: list[str], plan: AdoptionPlan
) -> None:
    """Write an adoption log next to the fail file (ADR 0004 §8).

    Deleting the listed ``ir.model.data`` records undoes the adoption.

    Args:
        path: The log file path.
        model: The target model.
        key_cols: The key columns (recorded in the header).
        plan: The planned adoption.
    """
    adopted = plan.by_bucket(ADOPT)
    if not adopted:
        return
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["model", "key", "db_id", "external_id_added"])
        for d in adopted:
            writer.writerow([model, "|".join(d.key), d.db_id, d.ext_id])
    log.info(f"Adoption log written to {path} ({len(adopted)} record(s)).")


def write_fail_file(
    path: str, plan: AdoptionPlan, rows: list[dict[str, Any]], header: list[str]
) -> int:
    """Write the rows Fluvo refused to adopt to a fail file, with a reason.

    Args:
        path: The fail file path.
        plan: The planned adoption.
        rows: The original file rows.
        header: The file header (column order).

    Returns:
        int: The number of rows written.
    """
    failed = [
        d
        for d in plan.decisions
        if d.bucket in (AMBIGUOUS, EMPTY_KEY, CONFLICT, INVALID)
    ]
    if not failed:
        # Nothing failed this run: remove any fail file an earlier run left, so a
        # clean re-run does not inherit stale rows. A flow step counts the rows of
        # whatever `<stem>_adopt_fail.csv` it finds; import and write rewrite a
        # header-only file every run, but adopt writes one only when a row fails,
        # so without this a fixed-and-rerun domain would read `partial` forever.
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        return 0
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([*header, "_ADOPT_REASON"])
        for d in failed:
            row = rows[d.index]
            writer.writerow([*(row.get(c, "") for c in header), d.reason])
    log.warning(f"{len(failed)} row(s) could not be adopted; see {path}.")
    return len(failed)


def report_counts(plan: AdoptionPlan) -> str:
    """Render the per-run counts for the console and the dry-run report.

    Args:
        plan: The planned adoption.

    Returns:
        str: A one-line-per-bucket summary.
    """
    counts = plan.counts()
    order = [
        (ALREADY, "id already exists (normal update)"),
        (ADOPT, "to adopt"),
        (CREATE, "to create"),
        (AMBIGUOUS, "ambiguous (fail)"),
        (CONFLICT, "conflict (fail)"),
        (EMPTY_KEY, "empty key (fail)"),
        (INVALID, "invalid .id (fail)"),
    ]
    lines = [
        f"  {label}: {counts.get(bucket, 0)}"
        for bucket, label in order
        if bucket != INVALID or counts.get(INVALID, 0)
    ]
    return "\n".join(lines)


def _companies_for_scope(
    connection: Any, context: dict[str, Any], model: str
) -> list[int] | None:
    """Resolve the companies adoption must stay inside.

    Refuses an unscoped multi-company run on a company-aware model.

    Args:
        connection: The Odoo connection.
        context: The import context (``allowed_company_ids`` when a company was
            chosen).
        model: The target model.

    Returns:
        list[int] | None: The company ids to scope to, or None when the model is
        not company-aware.

    Raises:
        InputError: The model is company-aware, the database has more than one
            company, and no company was chosen.
    """
    model_obj = connection.get_model(model)
    if "company_id" not in model_obj.fields_get(["company_id"], ["type"]):
        return None
    chosen = context.get("allowed_company_ids")
    if chosen:
        return [int(c) for c in chosen]
    company_count = connection.get_model("res.company").search_count([])
    if company_count > 1:
        raise InputError(
            f"'{model}' is company-specific and the database has {company_count} "
            "companies, but no company was chosen. Pass --company-id or "
            "--all-companies so adoption stays inside the right company."
        )
    return None


def run_adopt(
    connection: Any,
    model: str,
    rows: list[dict[str, Any]],
    header: list[str],
    key_cols: list[str],
    *,
    context: dict[str, Any] | None = None,
    empty_key_policy: str = "create",
    include_archived: bool = False,
    dry_run: bool = False,
    fail_file: str,
    log_file: str,
) -> dict[str, int] | None:
    """Plan and (unless dry-run) apply adoption for a file against a target.

    Args:
        connection: The Odoo connection.
        model: The target model.
        rows: The file rows, in file order.
        header: The file header.
        key_cols: The ``--adopt-by`` columns.
        context: The import context (for the company scope).
        empty_key_policy: ``create`` or ``fail``.
        include_archived: Match archived records too (default: active only).
        dry_run: Report only; write nothing.
        fail_file: Where to write rows that cannot be adopted.
        log_file: Where to write the adoption log.

    Returns:
        dict[str, int] | None: The external id -> database id map that was (or
        would be) written, or None if the run was refused before any write.

    An ``InputError`` from a step below (an invalid key column, a missing company
    scope, or an id under an installed module's name) stops the run before any
    write.
    """
    resolve_key_columns(key_cols, header)
    companies = _companies_for_scope(connection, context or {}, model)
    target_index, known_id_dbid = build_target_index(
        connection, model, key_cols, rows, companies, include_archived
    )
    file_ext_ids = sorted({e for r in rows if (e := str(r.get("id") or "").strip())})
    foreign_model_ids = _read_foreign_model_ids(connection, model, file_ext_ids)
    plan = plan_adoption(
        rows,
        key_cols,
        target_index,
        known_id_dbid,
        empty_key_policy,
        foreign_model_ids,
    )

    log.info(f"Adoption plan for '{model}' on key {key_cols}:\n{report_counts(plan)}")
    to_adopt = plan.to_adopt

    _refuse_installed_module_prefixes(connection, to_adopt)

    if dry_run:
        log.info("Dry run: nothing was written.")
        return to_adopt

    write_fail_file(fail_file, plan, rows, header)
    written = write_adoptions(connection, model, to_adopt)
    write_adoption_log(log_file, model, key_cols, plan)
    log.info(f"Adopted {written} record(s). Re-run the import to update them.")
    return to_adopt


def _refuse_installed_module_prefixes(
    connection: Any, to_adopt: dict[str, int]
) -> None:
    """Stop the run if an id to adopt sits under an installed module's name (§7).

    Odoo treats external ids under a module's name as that module's data and can
    delete the records they point at when the module is updated. This check runs
    before anything is written.

    Args:
        connection: The Odoo connection.
        to_adopt: The external id -> database id map about to be written.

    Raises:
        InputError: An external id prefix names an installed module.
    """
    if not to_adopt:
        return
    offenders = installed_module_prefixes(connection, list(to_adopt))
    if offenders:
        raise InputError(
            f"These external id prefixes name installed modules: {offenders}. "
            "Odoo would treat the adopted records as that module's data and "
            "could delete them on a module update. Use a prefix that is not an "
            "installed module (e.g. __import__ or a dedicated migration name)."
        )


def run_adopt_by_id(
    connection: Any,
    model: str,
    rows: list[dict[str, Any]],
    header: list[str],
    *,
    dry_run: bool = False,
    fail_file: str,
    log_file: str,
) -> dict[str, int] | None:
    """Plan and (unless dry-run) apply adoption from an explicit ``id``/``.id`` file.

    The ``--by-id`` mode: the file names the target database id directly in a
    ``.id`` column beside the ``id`` to add, for the cases a scalar natural key
    cannot express (a relational key, or a correspondence computed outside
    Fluvo). It shares the conflict checks, the installed-module refusal (§7), the
    adoption log and the fail file with the natural-key path.

    Args:
        connection: The Odoo connection.
        model: The target model.
        rows: The file rows, in file order.
        header: The file header.
        dry_run: Report only; write nothing.
        fail_file: Where to write rows that cannot be adopted.
        log_file: Where to write the adoption log.

    Returns:
        dict[str, int] | None: The external id -> database id map that was (or
        would be) written, or None if the run was refused before any write.

    Raises:
        InputError: The file lacks an ``id`` or ``.id`` column, or an id names an
            installed module.
    """
    if "id" not in header or ".id" not in header:
        raise InputError(
            "--by-id needs a file with an 'id' column (the external id to add) "
            "and a '.id' column (the target database id). The file header is "
            f"{header}."
        )

    requested: set[int] = set()
    for row in rows:
        raw = row.get(".id")
        raw_id = "" if raw is None else str(raw).strip()
        try:
            requested.add(int(raw_id))
        except (ValueError, TypeError):
            continue
    existing_db_ids = _read_existing_db_ids(connection, model, sorted(requested))

    file_ext_ids = sorted({e for r in rows if (e := str(r.get("id") or "").strip())})
    known_id_dbid = _read_known_ids(connection, model, file_ext_ids)
    foreign_model_ids = _read_foreign_model_ids(connection, model, file_ext_ids)
    plan = plan_adoption_by_id(rows, known_id_dbid, existing_db_ids, foreign_model_ids)

    log.info(
        f"Adoption plan for '{model}' by explicit database id:\n{report_counts(plan)}"
    )
    to_adopt = plan.to_adopt

    _refuse_installed_module_prefixes(connection, to_adopt)

    if dry_run:
        log.info("Dry run: nothing was written.")
        return to_adopt

    write_fail_file(fail_file, plan, rows, header)
    written = write_adoptions(connection, model, to_adopt)
    write_adoption_log(log_file, model, [".id"], plan)
    log.info(f"Adopted {written} record(s). Re-run the import to update them.")
    return to_adopt
