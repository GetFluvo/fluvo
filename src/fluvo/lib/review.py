"""Turn a finished fail file into a reviewable ``review/`` directory (#299).

A flat fail file mixes several distinct populations, each needing a different
decision by a different person, and it is too large to read: on a real migration
the duplicate-reference detail ran to tens of thousands of rows. :mod:`buckets`
already sorts each failed row by *who decides* (the ``_FLUVO_BUCKET`` column).
This module takes that annotated fail file and writes, per bucket, **two
artifacts instead of one**:

- a **grouped summary** — one row per distinct problem (failures that share a
  normalised error reason), human-sized, so a bucket of tens of thousands of
  rows still fits on one screen; and
- the **detail rows** behind it — every failed row of that bucket, with all of
  the fail file's columns, for the eventual fix pass.

Plus a ``buckets.json`` manifest naming each bucket, its decision owner, its row
and group counts, and the two files. This is a **read-only, post-hoc** read over
a finished fail file — it never touches the import's reconciliation counters or
its write path, exactly like :func:`buckets.bucket_counts_from_fail_file`.

Grouping and the manifest are **deterministic**: the same fail file always
yields the same group ids and the same ``buckets.json``, so a bucket can be
tracked across re-runs of the same migration and the artifacts diff cleanly.
Applying a decision is a separate, explicit step; nothing here changes data.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from collections import Counter, OrderedDict
from dataclasses import asdict, dataclass

from . import buckets
from .core import InputError

#: Characters allowed in a bucket name used as a filename stem. Any other
#: character is replaced, so a hand-edited ``_FLUVO_BUCKET`` cell holding ``/``
#: or ``..`` cannot steer a write outside the review directory.
_UNSAFE_STEM = re.compile(r"[^A-Za-z0-9_-]")

#: Human title and decision owner for each bucket, in the order they appear in
#: the manifest. The owner is the whole point (#299): a client is only ever
#: shown the rows they must decide on, never the ones Fluvo can fix itself.
_BUCKET_META: OrderedDict[str, tuple[str, str]] = OrderedDict(
    (
        (buckets.FLUVO_FIXABLE, ("Fluvo can fix", "fluvo")),
        (buckets.CLIENT_DECISION, ("The client must decide", "client")),
        (
            buckets.BLOCKED_MISSING_DATA,
            ("Blocked on missing reference data", "blocked"),
        ),
        (buckets.UNCLASSIFIED, ("Not yet classified", "unknown")),
    )
)

_QUOTED = re.compile(r"""(['"]).*?\1""")
_NUMBERISH = re.compile(r"\b\d[\w.:/-]*")
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class BucketReport:
    """One bucket's entry in the review manifest.

    Attributes:
        id: The stable bucket id (the ``_FLUVO_BUCKET`` value).
        title: A human-readable name for the bucket.
        owner: Who decides — ``fluvo``, ``client``, ``blocked`` or ``unknown``.
        row_count: Failed rows in the bucket.
        group_count: Distinct problems (summary rows) in the bucket.
        detail: The detail file's path, relative to the review directory.
        summary: The grouped-summary file's path, relative to the directory.
    """

    id: str
    title: str
    owner: str
    row_count: int
    group_count: int
    detail: str
    summary: str


def _normalise_reason(reason: str | None) -> str:
    """Reduce an error reason to a stable grouping key.

    Strips the record-specific parts — quoted literals and digit-bearing tokens
    (ids, codes, counts) — so that the *same kind* of failure groups together
    however the particular record differs. Conservative on purpose: it only
    blanks tokens that are clearly per-record, never whole phrases.

    Args:
        reason: The row's ``_ERROR_REASON`` text.

    Returns:
        str: The normalised key, or ``"(no reason)"`` when the reason is empty.
    """
    text = reason or ""
    text = _QUOTED.sub("'…'", text)
    text = _NUMBERISH.sub("N", text)
    text = _WS.sub(" ", text).strip().lower()
    return text or "(no reason)"


def _group_id(bucket: str, normalised: str) -> str:
    """Return a stable id for one group within a bucket.

    The id depends only on the bucket and the normalised reason, so re-running
    the same migration reproduces the same ids and the summary diffs cleanly.

    Args:
        bucket: The bucket the group belongs to.
        normalised: The group's normalised reason (from :func:`_normalise_reason`).

    Returns:
        str: ``<bucket>-<12 hex chars>``.
    """
    # A plain content digest for a stable, diffable label — not a security use.
    digest = hashlib.blake2b(f"{bucket}\x00{normalised}".encode(), digest_size=6)
    return f"{bucket}-{digest.hexdigest()}"


def _read_fail_file(
    fail_file: str, separator: str, encoding: str
) -> tuple[list[str], list[list[str]]]:
    """Read a fail file into its header and rows.

    Args:
        fail_file: Path to the fail file.
        separator: The field separator it was written with.
        encoding: Its text encoding.

    Returns:
        tuple[list[str], list[list[str]]]: The header and the data rows. Both
        are empty when the file has no header.
    """
    with open(fail_file, encoding=encoding, newline="") as handle:
        reader = csv.reader(handle, delimiter=separator)
        header = next(reader, None)
        if not header:
            return [], []
        return header, [row for row in reader]


def _safe_stem(bucket: str) -> str:
    """Return a filename-safe stem for a bucket, never a path.

    Canonical bucket ids are already safe and pass through unchanged. Any other
    value — only possible from a hand-edited ``_FLUVO_BUCKET`` cell — has its
    unsafe characters replaced and a short digest of the original appended, so
    two different unsafe names cannot collide and none can contain ``/`` or
    ``..`` to escape the review directory.

    Args:
        bucket: The bucket id (the ``_FLUVO_BUCKET`` value).

    Returns:
        str: A stem matching ``[A-Za-z0-9_-]+``.
    """
    slug = _UNSAFE_STEM.sub("_", bucket)
    if slug == bucket and slug not in ("", ".", ".."):
        return slug
    digest = hashlib.blake2b(bucket.encode(), digest_size=4).hexdigest()
    return f"{slug or 'bucket'}-{digest}"


def _bucket_of(row: list[str], bucket_idx: int, reason_idx: int) -> str:
    """Return a row's bucket, classifying its reason if not already stored.

    Mirrors :func:`buckets.bucket_counts_from_fail_file`: trust the stored
    ``_FLUVO_BUCKET`` cell when present, else classify ``_ERROR_REASON``.

    Args:
        row: The failed row.
        bucket_idx: Index of the ``_FLUVO_BUCKET`` column, or ``-1``.
        reason_idx: Index of the ``_ERROR_REASON`` column, or ``-1``.

    Returns:
        str: The row's bucket.
    """
    if bucket_idx != -1 and bucket_idx < len(row) and row[bucket_idx]:
        return row[bucket_idx]
    if reason_idx != -1 and reason_idx < len(row):
        return buckets.classify_failure(row[reason_idx])
    return buckets.UNCLASSIFIED


def write_review(
    fail_file: str,
    out_dir: str,
    separator: str = ";",
    encoding: str = "utf-8",
) -> list[BucketReport]:
    """Write a ``review/`` directory from a finished fail file.

    For every bucket that occurs, writes a detail file (all of its failed rows,
    with the fail file's columns) and a grouped-summary file (one row per
    distinct normalised reason, with a count and a representative reason and
    key), then a ``buckets.json`` manifest over them. Deterministic: the same
    fail file always yields the same files.

    Reading is post-hoc and decoupled — it never touches the import's counters.

    Args:
        fail_file: Path to the ``_FLUVO_BUCKET``-annotated fail file.
        out_dir: The directory to write the review artifacts into; created if
            it does not exist.
        separator: The fail file's field separator.
        encoding: The fail file's text encoding.

    Returns:
        list[BucketReport]: One report per bucket written, in manifest order.
        Empty when the fail file is present and readable but has no data rows;
        nothing is written in that case.

    Raises:
        InputError: The fail file is missing or unreadable — a mistyped path
            must fail, not look like a clean "nothing to review" result.
    """
    try:
        header, rows = _read_fail_file(fail_file, separator, encoding)
    except (OSError, csv.Error) as exc:
        raise InputError(f"Cannot read the fail file '{fail_file}': {exc}") from exc
    if not header or not rows:
        return []

    bucket_idx = (
        header.index(buckets.BUCKET_COLUMN) if buckets.BUCKET_COLUMN in header else -1
    )
    reason_idx = header.index("_ERROR_REASON") if "_ERROR_REASON" in header else -1

    # Partition rows by bucket, preserving order within each bucket.
    by_bucket: OrderedDict[str, list[list[str]]] = OrderedDict()
    for row in rows:
        by_bucket.setdefault(_bucket_of(row, bucket_idx, reason_idx), []).append(row)

    os.makedirs(out_dir, exist_ok=True)
    reports: list[BucketReport] = []

    # Walk buckets in canonical order first, then any unexpected bucket name, so
    # the manifest order is stable regardless of which rows happened to fail.
    ordered = [b for b in _BUCKET_META if b in by_bucket]
    ordered += [b for b in by_bucket if b not in _BUCKET_META]

    for bucket in ordered:
        bucket_rows = by_bucket[bucket]
        title, owner = _BUCKET_META.get(bucket, (bucket, "unknown"))
        stem = _safe_stem(bucket)
        detail_name = f"{stem}.detail.csv"
        summary_name = f"{stem}.summary.csv"

        _write_detail(
            os.path.join(out_dir, detail_name), header, bucket_rows, separator, encoding
        )
        group_count = _write_summary(
            os.path.join(out_dir, summary_name),
            bucket,
            bucket_rows,
            reason_idx,
            separator,
            encoding,
        )

        reports.append(
            BucketReport(
                id=bucket,
                title=title,
                owner=owner,
                row_count=len(bucket_rows),
                group_count=group_count,
                detail=detail_name,
                summary=summary_name,
            )
        )

    manifest = {
        "fail_file": os.path.basename(fail_file),
        "buckets": [asdict(r) for r in reports],
    }
    with open(
        os.path.join(out_dir, "buckets.json"), "w", encoding=encoding, newline=""
    ) as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)
        handle.write("\n")

    return reports


def _write_detail(
    path: str, header: list[str], rows: list[list[str]], separator: str, encoding: str
) -> None:
    """Write every failed row of a bucket, with the fail file's columns.

    Args:
        path: The detail file to write.
        header: The fail file's header.
        rows: The bucket's rows.
        separator: The field separator to write with.
        encoding: The text encoding to write with.
    """
    with open(path, "w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle, delimiter=separator, quoting=csv.QUOTE_ALL)
        writer.writerow(header)
        writer.writerows(rows)


def _write_summary(
    path: str,
    bucket: str,
    rows: list[list[str]],
    reason_idx: int,
    separator: str,
    encoding: str,
) -> int:
    """Write one grouped-summary row per distinct normalised reason.

    Groups the bucket's rows on the normalised reason, then writes a row per
    group: its stable id, how many rows it covers, a representative (first-seen)
    reason, and a representative key (the first cell of its first row — usually
    the record's id or reference). Groups are ordered by descending count then
    id, so the summary is deterministic and the biggest problem is on top.

    Args:
        path: The summary file to write.
        bucket: The bucket these rows belong to.
        rows: The bucket's rows.
        reason_idx: Index of the ``_ERROR_REASON`` column, or ``-1``.
        separator: The field separator to write with.
        encoding: The text encoding to write with.

    Returns:
        int: The number of groups written.
    """
    counts: Counter[str] = Counter()
    example_reason: dict[str, str] = {}
    example_key: dict[str, str] = {}
    for row in rows:
        reason = row[reason_idx] if reason_idx != -1 and reason_idx < len(row) else ""
        key = _group_id(bucket, _normalise_reason(reason))
        counts[key] += 1
        if key not in example_reason:
            example_reason[key] = reason
            example_key[key] = row[0] if row else ""

    ordered = sorted(counts, key=lambda k: (-counts[k], k))
    with open(path, "w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle, delimiter=separator, quoting=csv.QUOTE_ALL)
        writer.writerow(["group_id", "count", "example_key", "reason"])
        for key in ordered:
            writer.writerow([key, counts[key], example_key[key], example_reason[key]])
    return len(ordered)
