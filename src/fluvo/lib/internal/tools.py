"""Internal fluvo Tools.

This module provides low-level utility functions for data formatting
and iteration,
primarily used by the mapper and processor modules.
"""

from collections.abc import Callable, Iterable, Iterator
from functools import lru_cache
from itertools import islice
from typing import Any

# Cache for XML ID sanitization - significantly speeds up repeated sanitizations
# Max size of 100,000 should cover most imports while keeping memory bounded
_XMLID_CACHE_SIZE = 100_000


def batch(iterable: Iterable[Any], size: int) -> Iterator[list[Any]]:
    """Splits an iterable into batches of a specified size.

    Args:
        iterable: The iterable to process.
        size: The desired size of each batch.

    Yields:
        A list containing the next batch of items.
    """
    source_iterator = iter(iterable)
    while True:
        batch_iterator = islice(source_iterator, size)
        # Get the first item to check if the iterator is exhausted
        try:
            first_item = next(batch_iterator)
        except StopIteration:
            return

        # Chain the first item back with the rest of the batch iterator
        # and yield the complete batch as a list.
        yield [first_item, *list(batch_iterator)]


def batch_on_parent_boundary(
    rows: list[list[Any]], size: int, uid_index: int
) -> Iterator[list[list[Any]]]:
    """Chunk one2many rows into groups of at most ``size`` parent records.

    The shared "cut only on a parent boundary" splitter for ``--o2m`` mode: a
    parent (move) row carries a non-empty cell at ``uid_index``; the id-less
    rows after it are its continuation lines and must travel in the same chunk.
    A chunk is never cut in the middle of a record, whatever ``size`` is — so no
    ``load()`` call ever receives a line without its parent (an unbalanced move)
    or an orphan line glued to the next record (a missing-journal error).

    ``size`` counts parent records, not rows: a chunk holds up to ``size`` whole
    parents with all their lines, and always at least one whole parent. Leading
    id-less rows (no parent seen yet) stay with the first chunk rather than
    being dropped.

    Args:
        rows: The o2m rows, parents interleaved with their line rows in order.
        size: The maximum number of parent records per chunk (at least 1).
        uid_index: The column index of a row's own external id.

    Yields:
        list[list[Any]]: Lists of rows, each holding whole parent records only.
    """
    size = max(1, size)
    chunk: list[list[Any]] = []
    parents = 0
    for row in rows:
        is_parent = uid_index < len(row) and str(row[uid_index]).strip()
        if is_parent and parents >= size and chunk:
            yield chunk
            chunk = []
            parents = 0
        if is_parent:
            parents += 1
        chunk.append(row)
    if chunk:
        yield chunk


# --- Data Formatting Tools ---


@lru_cache(maxsize=_XMLID_CACHE_SIZE)
def to_xmlid(name: str) -> str:
    """Create valid xmlid.

    Sanitizes a string to make it a valid XML ID, replacing only characters
    that are invalid in XML IDs. Preserves the required '.' separator between
    module name and identifier in Odoo XML IDs (e.g., 'module.identifier').

    This function is cached with LRU caching for performance, as the same
    XML IDs are often sanitized multiple times during import operations.
    """
    # A mapping of characters to replace.
    # NOTE: Do NOT replace '.' as it's required to separate module.name in Odoo XML IDs
    # Only replace characters that are actually invalid in XML IDs:
    # - Spaces, commas, newlines, and pipe characters are invalid
    # - Keep dots as they are required for module.identifier format
    translation_table = str.maketrans({",": "_", "\n": "_", "|": "_", " ": "_"})
    result = name.translate(translation_table)
    return result.strip()


def to_m2o(prefix: str, value: Any, default: str = "") -> str:
    """Creates a full external ID for a Many2one relationship.

    Creates a full external ID for a Many2one relationship by combining
    a prefix and a sanitized value.

    Args:
        prefix: The XML ID prefix (e.g., 'my_module').
        value: The value to be sanitized and appended to the prefix.
        default: The value to return if the input value is empty.

    Return:
        The formatted external ID (e.g., 'my_module.sanitized_value').
    """
    if not value:
        return default

    # Ensure the prefix ends with a dot,
    # but don't add one if it's already there.
    if not prefix.endswith("."):
        prefix += "."

    return f"{prefix}{to_xmlid(str(value))}"


def to_m2m(prefix: str, value: str) -> str:
    """Creates a comma-separated list of external IDs .

    Creates a comma-separated list of external IDs for a Many2many relationship.
    It takes a string of comma-separated values, sanitizes each one, and
    prepends the prefix.

    Args:
        prefix: The XML ID prefix to apply to each value.
        value: A single string containing one or more values,
        separated by commas.

    Return:
        A comma-separated string of formatted external IDs.
    """
    if not value:
        return ""

    ids = [to_m2o(prefix, val.strip()) for val in value.split(",") if val.strip()]
    return ",".join(ids)


class AttributeLineDict:
    """Aggregates attribute line data for product templates."""

    def __init__(
        self,
        attribute_list_ids: list[list[str]],
        id_gen_fun: Callable[..., str],
    ) -> None:
        """Initializes the aggregator."""
        self.data: dict[str, dict[str, list[str]]] = {}
        self.att_list: list[list[str]] = attribute_list_ids
        self.id_gen: Callable[..., str] = id_gen_fun

    def add_line(self, line: list[Any], header: list[str]) -> None:
        """Add line.

        Processes a single line of attribute data and aggregates it
        by product template ID.

        `line` is expected to contain:
         - 'product_tmpl_id/id': The template's external ID.
         - 'attribute_id/id': A dict mapping attribute name to its ID.
         - 'value_ids/id': A dict mapping attribute name to the value's ID.
        """
        line_dict = dict(zip(header, line, strict=False))
        template_id = line_dict.get("product_tmpl_id/id")
        if not template_id:
            return

        if self.data.get(template_id):
            # Template already exists, add new attribute values
            template_info = self.data[template_id]
            for att_id, att_name in self.att_list:
                # Check if the current line contains this attribute
                if line_dict.get("attribute_id/id", {}).get(att_name):
                    value = line_dict["value_ids/id"][att_name]
                    # Ensure value is unique before adding
                    if value not in template_info.setdefault(att_id, []):
                        template_info[att_id].append(value)
        else:
            # This is a new template
            d: dict[str, list[str]] = {}
            for att_id, att_name in self.att_list:
                if line_dict.get("attribute_id/id", {}).get(att_name):
                    d[att_id] = [line_dict["value_ids/id"][att_name]]
            self.data[template_id] = d

    def generate_line(self) -> tuple[list[str], list[list[str]]]:
        """Generate line.

        Generates the final list of attribute lines for the CSV file,
        one line per attribute per product template.
        """
        lines_header = [
            "id",
            "product_tmpl_id/id",
            "attribute_id/id",
            "value_ids/id",
        ]
        lines_out: list[list[str]] = []
        for template_id, attributes in self.data.items():
            if not template_id:
                continue
            # Create a unique line for each attribute associated with the template
            for attribute_id, values in attributes.items():
                line = [
                    self.id_gen(template_id, attributes),
                    template_id,
                    attribute_id,
                    ",".join(values),  # Odoo m2m/o2m often use comma-separated IDs
                ]
                lines_out.append(line)
        return lines_header, lines_out
