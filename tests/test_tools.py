"""Tests for the tools module."""

from fluvo.lib.internal.tools import (
    AttributeLineDict,
    batch,
    batch_on_parent_boundary,
    to_m2m,
    to_m2o,
    to_xmlid,
)


def test_to_xmlid() -> None:
    """Test the to_xmlid function."""
    assert to_xmlid("A.B,C\nD|E F") == "A.B_C_D_E_F"
    assert (
        to_xmlid("  leading and trailing spaces  ") == "__leading_and_trailing_spaces__"
    )
    assert to_xmlid("no_special_chars") == "no_special_chars"
    assert to_xmlid("") == ""


def test_to_m2o() -> None:
    """Test the to_m2o function."""
    assert to_m2o("prefix", "value") == "prefix.value"
    assert to_m2o("prefix.", "value") == "prefix.value"
    assert to_m2o("prefix", " a value with spaces ") == "prefix._a_value_with_spaces_"
    assert to_m2o("prefix", "") == ""
    assert to_m2o("prefix", "", default="default_value") == "default_value"


def test_to_m2m() -> None:
    """Test the to_m2m function."""
    assert to_m2m("prefix", "val1,val2,val3") == "prefix.val1,prefix.val2,prefix.val3"
    assert to_m2m("prefix", " val1 , val2 ") == "prefix.val1,prefix.val2"
    assert to_m2m("prefix", "") == ""
    assert to_m2m("prefix", "val1") == "prefix.val1"


def test_batch() -> None:
    """Test the batch function."""
    assert list(batch(range(10), 4)) == [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]
    assert list(batch(range(5), 5)) == [[0, 1, 2, 3, 4]]
    assert list(batch(range(3), 5)) == [[0, 1, 2]]
    assert list(batch([], 5)) == []


def test_batch_on_parent_boundary() -> None:
    """Chunks hold whole parent records (a parent row plus its id-less lines)."""
    # id in column 0; "" marks a continuation line. Two parents, 2 and 3 rows.
    rows = [
        ["p1", "a"],
        ["", "b"],
        ["p2", "c"],
        ["", "d"],
        ["", "e"],
    ]
    # size counts parents: 1 parent per chunk keeps each move whole.
    assert list(batch_on_parent_boundary(rows, 1, 0)) == [
        [["p1", "a"], ["", "b"]],
        [["p2", "c"], ["", "d"], ["", "e"]],
    ]
    # size 2 fits both parents in one chunk.
    assert list(batch_on_parent_boundary(rows, 2, 0)) == [rows]
    # size 0 is clamped to 1 (never an empty or line-splitting chunk).
    assert list(batch_on_parent_boundary(rows, 0, 0)) == list(
        batch_on_parent_boundary(rows, 1, 0)
    )
    # leading id-less rows stay with the first chunk rather than being dropped.
    assert list(batch_on_parent_boundary([["", "x"], ["p1", "y"]], 1, 0)) == [
        [["", "x"], ["p1", "y"]]
    ]
    assert list(batch_on_parent_boundary([], 3, 0)) == []


def test_attribute_line_dict() -> None:
    """Test the AttributeLineDict class."""

    # - Arrange
    def id_gen_fun(template_id: str, attributes: dict[str, list[str]]) -> str:
        return f"id_{template_id}_{next(iter(attributes.keys()))}"

    attribute_list_ids = [
        ["att_id_1", "att_name_1"],
        ["att_id_2", "att_name_2"],
    ]
    aggregator = AttributeLineDict(attribute_list_ids, id_gen_fun)
    header = ["product_tmpl_id/id", "attribute_id/id", "value_ids/id"]
    line1 = [
        "template_1",
        {"att_name_1": "att_id_1"},
        {"att_name_1": "val_1"},
    ]
    line2 = [
        "template_1",
        {"att_name_2": "att_id_2"},
        {"att_name_2": "val_2"},
    ]
    line3 = [
        "template_2",
        {"att_name_1": "att_id_1"},
        {"att_name_1": "val_3"},
    ]

    # Act
    aggregator.add_line(line1, header)
    aggregator.add_line(line2, header)
    aggregator.add_line(line3, header)
    lines_header, lines_out = aggregator.generate_line()

    # Assert
    assert lines_header == [
        "id",
        "product_tmpl_id/id",
        "attribute_id/id",
        "value_ids/id",
    ]
    assert lines_out == [
        [
            "id_template_1_att_id_1",
            "template_1",
            "att_id_1",
            "val_1",
        ],
        [
            "id_template_1_att_id_1",
            "template_1",
            "att_id_2",
            "val_2",
        ],
        [
            "id_template_2_att_id_1",
            "template_2",
            "att_id_1",
            "val_3",
        ],
    ]


def test_attribute_line_dict_no_template_id() -> None:
    """Test add_line when product_tmpl_id/id is missing (covers line 140)."""

    def id_gen_fun(template_id: str, attributes: dict[str, list[str]]) -> str:
        return f"id_{template_id}"

    attribute_list_ids = [["att_id_1", "att_name_1"]]
    aggregator = AttributeLineDict(attribute_list_ids, id_gen_fun)
    header = ["name", "attribute_id/id", "value_ids/id"]  # No product_tmpl_id/id
    line = [
        "Product Name",
        {"att_name_1": "att_id_1"},
        {"att_name_1": "val_1"},
    ]

    aggregator.add_line(line, header)

    # Should have early return, no data added
    assert aggregator.data == {}


def test_attribute_line_dict_duplicate_value() -> None:
    """Test add_line with duplicate value for same attribute (covers line 150)."""

    def id_gen_fun(template_id: str, attributes: dict[str, list[str]]) -> str:
        return f"id_{template_id}"

    attribute_list_ids = [["att_id_1", "att_name_1"]]
    aggregator = AttributeLineDict(attribute_list_ids, id_gen_fun)
    header = ["product_tmpl_id/id", "attribute_id/id", "value_ids/id"]

    # Add first line
    line1 = ["template_1", {"att_name_1": "att_id_1"}, {"att_name_1": "val_1"}]
    aggregator.add_line(line1, header)

    # Add same template with same value - should not duplicate
    line2 = ["template_1", {"att_name_1": "att_id_1"}, {"att_name_1": "val_1"}]
    aggregator.add_line(line2, header)

    # Value should appear only once
    assert len(aggregator.data["template_1"]["att_id_1"]) == 1
    assert aggregator.data["template_1"]["att_id_1"] == ["val_1"]


def test_attribute_line_dict_empty_template_in_data() -> None:
    """Test generate_line skips empty template_id (covers line 175)."""

    def id_gen_fun(template_id: str, attributes: dict[str, list[str]]) -> str:
        return f"id_{template_id}"

    attribute_list_ids = [["att_id_1", "att_name_1"]]
    aggregator = AttributeLineDict(attribute_list_ids, id_gen_fun)

    # Manually add empty template_id and valid template_id
    aggregator.data[""] = {"att_id_1": ["val_empty"]}
    aggregator.data["template_1"] = {"att_id_1": ["val_1"]}

    _lines_header, lines_out = aggregator.generate_line()

    # Should only have one line (for template_1), empty template_id should be skipped
    assert len(lines_out) == 1
    assert lines_out[0][1] == "template_1"
