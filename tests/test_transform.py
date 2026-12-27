"""Test the core Processor class and its subclasses."""

import inspect
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import polars as pl
import pytest
from polars.exceptions import ColumnNotFoundError
from polars.testing import assert_frame_equal

from fluvo.lib import mapper
from fluvo.lib.internal.exceptions import SkippingError
from fluvo.lib.transform import (
    MapperRepr,
    Processor,
    ProductProcessor,
    ProductProcessorV9,
    ProductProcessorV10,
)


def test_mapper_repr_and_call() -> None:
    """Tests the __repr__ and __call__ methods of the MapperRepr class."""
    mapper_repr = MapperRepr("mapper.val('test')", lambda x, _: x.upper())
    assert repr(mapper_repr) == "mapper.val('test')"
    # Mappers are now called with (row, state), so we pass two args
    assert mapper_repr("hello", {}) == "HELLO"


def test_processor_init_fails_without_source() -> None:
    """Tests that the Processor raises a ValueError if initialized without a source."""
    with pytest.raises(
        ValueError,
        match="must be initialized with either a 'source_filename' or a 'dataframe'",
    ):
        Processor(mapping={})


@patch("fluvo.lib.transform.build_polars_schema")
@patch("fluvo.lib.transform.pl.read_csv")
def test_processor_init_with_connection_and_model(
    mock_read_csv: MagicMock, mock_build_schema: MagicMock
) -> None:
    """Tests that __init__ calls the schema builder when a connection is passed."""
    mock_conn = MagicMock()
    mock_build_schema.return_value = {"name": pl.String}
    Processor(
        mapping={},
        source_filename="file.csv",
        connection=mock_conn,
        model="res.partner",
    )
    mock_build_schema.assert_called_once_with(mock_conn, "res.partner")
    assert mock_read_csv.call_args.kwargs["schema_overrides"] == {"name": pl.String}


def test_processor_init_with_typed_mapping() -> None:
    """Tests that __init__ correctly parses a typed mapping."""
    typed_mapping = {
        "active": (pl.Boolean, mapper.val("active")),
        "city": mapper.val("city"),
    }
    processor = Processor(mapping=typed_mapping, dataframe=pl.DataFrame())
    assert processor.schema_overrides == {"active": pl.Boolean()}
    assert "active" in processor.logic_mapping
    assert "city" in processor.logic_mapping
    assert callable(processor.logic_mapping["active"])


def test_processor_init_with_schema_overrides() -> None:
    """Tests that Processor initialization correctly applies schema_overrides."""
    df = pl.DataFrame({"col1": [1, 2]})
    schema_overrides = {"col1": cast(pl.DataType, pl.Utf8())}
    processor = Processor(mapping={}, dataframe=df, schema_overrides=schema_overrides)
    assert processor.schema_overrides == {"col1": pl.Utf8()}


def test_get_o2o_mapping() -> None:
    """Tests the one-to-one mapping generation."""
    df = pl.DataFrame({"id": [1], "name": ["Test"], "city": ["Drunen"]})
    processor = Processor(mapping={}, dataframe=df)
    o2o_map = processor.get_o2o_mapping()
    assert list(o2o_map.keys()) == ["id", "name", "city"]
    assert o2o_map["name"]({"name": "Test Name"}, {}) == "Test Name"


def test_split() -> None:
    """Tests splitting a Processor into multiple based on a key."""
    df = pl.DataFrame(
        {"country": ["NL", "BE", "NL"], "name": ["Alice", "Bob", "Charlie"]}
    )
    processor = Processor(mapping={"name": mapper.val("name")}, dataframe=df)

    def split_by_country(row: dict[str, Any], _: Any) -> str:
        return str(row["country"])

    split_processors = processor.split(split_by_country)

    assert isinstance(split_processors, dict)
    assert set(split_processors.keys()) == {"NL", "BE"}
    assert isinstance(split_processors["NL"], Processor)
    assert len(split_processors["NL"].dataframe) == 2
    assert len(split_processors["BE"].dataframe) == 1
    assert "Alice" in split_processors["NL"].dataframe["name"].to_list()
    assert "Bob" in split_processors["BE"].dataframe["name"].to_list()


def test_process_with_polars_expression() -> None:
    """Tests that the process method can handle a direct Polars expression."""
    df = pl.DataFrame({"value": [10, 20]})
    mapping = {"doubled": pl.col("value") * 2}
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")
    assert result["doubled"].to_list() == [20, 40]


def test_process_m2m() -> None:
    """Tests that process(m2m=True) unnivots data correctly."""
    # 1. Setup: Create a "wide" DataFrame, similar to product attributes.
    wide_df = pl.DataFrame(
        {
            "ref": ["P1", "P2"],
            "Color": ["Blue", "Red"],
            "Size": ["L", "M"],
        }
    )

    # Define a simple mapping that will operate on the "long" data
    # after the internal unpivot is done.
    simple_mapping = {
        "product_ref": mapper.val("ref"),
        "attribute": mapper.val("m2m_source_column"),
        "value": mapper.val("m2m_source_value"),
    }

    processor = Processor(mapping=simple_mapping, dataframe=wide_df)

    # 2. Action: Call process with m2m=True and specify the columns to unpivot.
    result_df = processor.process(
        filename_out="",
        m2m=True,
        m2m_columns=["Color", "Size"],
        dry_run=True,  # Use dry_run to get the DataFrame back without writing files
    )

    # 3. Assertions
    # The result should have 4 rows (2 products * 2 attributes)
    assert result_df.shape == (4, 3)
    assert list(result_df.columns) == ["product_ref", "attribute", "value"]

    # Check the contents for correctness
    expected_data = [
        ("P1", "Color", "Blue"),
        ("P1", "Size", "L"),
        ("P2", "Color", "Red"),
        ("P2", "Size", "M"),
    ]
    # Convert result to a set of tuples for easy, order-independent comparison
    actual_data = {tuple(row) for row in result_df.iter_rows()}
    assert actual_data == set(expected_data)


@patch("fluvo.lib.transform.etree")
def test_read_file_xml_generic_exception(mock_etree: MagicMock, tmp_path: Path) -> None:
    """Tests that a generic exception during XML reading is handled."""
    mock_etree.parse.side_effect = RuntimeError("Generic XML read error")
    xml_file = tmp_path / "any.xml"
    xml_file.write_text("<root><item>data</item></root>")
    processor = Processor(
        mapping={},
        source_filename=str(xml_file),
        xml_root_tag="./item",
    )
    assert processor.dataframe.is_empty()


@patch("fluvo.lib.transform.pl.read_csv")
def test_read_file_csv_generic_exception(
    mock_read_csv: MagicMock, tmp_path: Path
) -> None:
    """Tests that a generic exception during CSV reading is handled."""
    mock_read_csv.side_effect = Exception("Generic CSV read error")
    csv_file = tmp_path / "any.csv"
    csv_file.touch()
    processor = Processor(mapping={}, source_filename=str(csv_file))
    assert processor.dataframe.is_empty()


@patch("fluvo.lib.transform.log.warning")
def test_check_failure(mock_log_warning: MagicMock) -> None:
    """Tests that the check method logs a warning when a check fails."""
    processor = Processor(mapping={}, dataframe=pl.DataFrame())
    result = processor.check(lambda df: False, message="Custom fail message")
    assert result is False
    mock_log_warning.assert_called_once()


def test_join_file_missing_key(tmp_path: Path) -> None:
    """Tests that join_file handles a missing join key gracefully."""
    master_file = tmp_path / "master.csv"
    master_file.write_text("id,name\n1,master_record")
    child_file = tmp_path / "child.csv"
    child_file.write_text("child_id,value\n1,child_value")
    processor = Processor(mapping={}, source_filename=str(master_file), separator=",")
    with pytest.raises(ColumnNotFoundError):
        processor.join_file(
            str(child_file),
            master_key="non_existent_key",
            child_key="child_id",
            separator=",",
        )


def test_write_flow_file_emits_runner_valid_step(tmp_path: Path) -> None:
    """write_flow_file emits a flows.yml the real flow parser accepts (#373)."""
    from fluvo.__main__ import _command_option_specs, cli
    from fluvo.lib.flow import parse_flow_file

    src = tmp_path / "src.csv"
    src.write_text("SKU,Name\nA1,Widget\n")
    out = tmp_path / "product.product.csv"
    flow = tmp_path / "flows.yml"
    mapping = {"id": mapper.m2o("product", "SKU"), "name": mapper.val("Name")}
    processor = Processor(
        mapping, source_filename=str(src), separator=",", config_file="conn.conf"
    )
    processor.process(
        str(out), {"model": "product.product", "worker": 2, "batch_size": 50}
    )
    processor.write_flow_file(str(flow), flow_name="products")

    # Parse back through the runner's own validation (keys = click param names).
    known = {
        c: set(_command_option_specs(cli.commands[c]))
        for c in ("import", "export", "write", "migrate")
    }
    parsed = parse_flow_file(str(flow), known_options=known)
    step = parsed.flows[0].steps[0]
    assert parsed.flows[0].name == "products"
    assert step.run == "import"
    assert step.with_["model"] == "product.product"
    assert step.with_["filename"].endswith("product.product.csv")
    assert step.with_["connection_file"] == "conn.conf"
    assert step.with_["batch_size"] == 50


def test_join_file_how_left_keeps_unmatched(tmp_path: Path) -> None:
    """how='left' keeps master rows with no child match (child cols null) (#376)."""
    master_df = pl.DataFrame({"id": ["a", "b"], "name": ["x", "y"]})
    processor = Processor(mapping={}, dataframe=master_df)
    child_file = tmp_path / "child.csv"
    child_file.write_text("child_id,value\na,10")  # no row for 'b'
    processor.join_file(
        str(child_file),
        master_key="id",
        child_key="child_id",
        header_prefix="c",
        separator=",",
        how="left",
    )
    rows = {r["id"]: r["c_value"] for r in processor.dataframe.to_dicts()}
    assert rows == {"a": 10, "b": None}  # 'b' kept, not dropped


def test_join_file_inner_drops_unmatched(tmp_path: Path) -> None:
    """Default inner join still drops master rows with no child match (#376)."""
    master_df = pl.DataFrame({"id": ["a", "b"], "name": ["x", "y"]})
    processor = Processor(mapping={}, dataframe=master_df)
    child_file = tmp_path / "child.csv"
    child_file.write_text("child_id,value\na,10")
    processor.join_file(
        str(child_file), master_key="id", child_key="child_id", separator=","
    )
    assert [r["id"] for r in processor.dataframe.to_dicts()] == ["a"]


def test_join_file_on_missing_error_raises(tmp_path: Path) -> None:
    """on_missing='error' raises listing the unmatched keys (#376)."""
    master_df = pl.DataFrame({"id": ["a", "b", "c"], "name": ["x", "y", "z"]})
    processor = Processor(mapping={}, dataframe=master_df)
    child_file = tmp_path / "child.csv"
    child_file.write_text("child_id,value\na,10")  # b and c unmatched
    with pytest.raises(ValueError, match=r"2 key\(s\).*no match"):
        processor.join_file(
            str(child_file),
            master_key="id",
            child_key="child_id",
            separator=",",
            on_missing="error",
        )


@patch("fluvo.lib.transform.Console")
def test_join_file_dry_run(mock_console_class: MagicMock, tmp_path: Path) -> None:
    """Tests that join_file in dry_run mode does not modify data."""
    master_df = pl.DataFrame({"id": [1], "name": ["master_record"]})
    processor = Processor(mapping={}, dataframe=master_df)
    original_df = processor.dataframe.clone()
    child_file = tmp_path / "child.csv"
    child_file.write_text("child_id,value\n1,child_value")
    processor.join_file(
        str(child_file),
        master_key="id",
        child_key="child_id",
        separator=",",
        dry_run=True,
    )
    assert str(original_df) == str(processor.dataframe)
    mock_console_class.return_value.print.assert_called_once()


@patch("fluvo.lib.transform.Console")
def test_process_dry_run(mock_console_class: MagicMock) -> None:
    """Tests that dry_run mode prints a table and does not write files."""
    df = pl.DataFrame({"col1": ["A"]})
    mapping = {"new_col": mapper.val("col1")}
    processor = Processor(mapping=mapping, dataframe=df)
    mock_console_instance = mock_console_class.return_value
    processor.process(filename_out="file.csv", dry_run=True)
    assert not processor.file_to_write
    mock_console_instance.print.assert_called_once()


def test_v9_extract_attribute_value_data_malformed_mapping() -> None:
    """Tests that _extract_attribute_value_data handles a malformed mapping."""
    df = pl.DataFrame([{"col1": "val1"}])
    processor = ProductProcessorV9(mapping={}, dataframe=df)
    malformed_mapping: dict[str, Callable[..., Any]] = {
        "name": mapper.val("col1"),
        "attribute_id/id": cast(
            "Callable[..., Any]", lambda line, state=None: "some_id"
        ),
    }
    result = processor._extract_attribute_value_data(malformed_mapping, ["col1"])
    assert not result.is_empty()


def test_processor_with_callable_in_concat() -> None:
    """Tests that Processor handles mappers with callable arguments."""
    df = pl.DataFrame({"col1": ["A"], "col2": ["B"]})

    def custom_mapper(line: dict[str, Any], state: dict[str, Any]) -> str:
        return str(line["col2"])

    mapping = {"concatenated": mapper.concat("-", "col1", custom_mapper)}
    processor = Processor(mapping=mapping, dataframe=df)
    result_df = processor.process(filename_out="")
    assert result_df["concatenated"].to_list() == ["A-B"]


def test_processor_val_postprocess_type_error_fallback() -> None:
    """Tests that Processor.val handles TypeError in postprocess."""
    df = pl.DataFrame({"value": ["test"]})

    # This postprocess function will fail if called with two arguments (the state dict)
    # but will succeed if called with just one (the value).
    def fallback_postprocess(val: str, state: dict[str, Any] | None = None) -> str:
        if state is not None:
            raise TypeError(
                "This function should have been called with only one argument"
            )
        return val.upper()

    # Patch inspect.signature to simulate a function that *looks* like it takes 2 args
    # but actually raises TypeError when called with 2 args. This forces the fallback.
    with patch("inspect.signature") as mock_signature:
        mock_signature.return_value.parameters = {
            "arg1": MagicMock(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD),
            "arg2": MagicMock(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD),
        }
        # Assign the fallback_postprocess to the mapper. The code should initially
        # try to call it with two arguments, hit the TypeError, and then
        # successfully call it with one argument.
        mapping = {"processed": mapper.val("value", postprocess=fallback_postprocess)}
        processor = Processor(mapping=mapping, dataframe=df)
        result_df = processor.process(filename_out="")

        # The actual result should come from the successful 1-arg fallback call.
        assert result_df["processed"].to_list() == ["TEST"]


def test_read_file_unsupported_type(tmp_path: Path) -> None:
    """Tests that reading an unsupported file type returns an empty DataFrame."""
    unsupported_file = tmp_path / "data.unsupported"
    unsupported_file.touch()
    processor = Processor(mapping={}, source_filename=str(unsupported_file))
    assert processor.dataframe.is_empty()


def test_read_file_xml_no_nodes(tmp_path: Path) -> None:
    """Test malformed xml file.

    Tests that reading an XML file with no matching nodes returns
    an empty DataFrame.
    """
    xml_file = tmp_path / "test.xml"
    xml_file.write_text("<root><item>a</item></root>")
    processor = Processor(
        mapping={},
        source_filename=str(xml_file),
        xml_root_tag="./nonexistent",
    )
    assert processor.dataframe.is_empty()


def test_process_with_empty_mapping() -> None:
    """Tests that processing with an empty mapping returns the original DataFrame."""
    df = pl.DataFrame({"col1": [1, 2]})
    processor = Processor(mapping={}, dataframe=df)
    result_df = processor.process(filename_out="")
    assert result_df.is_empty()


def test_process_m2m_no_columns() -> None:
    """Tests that calling process with m2m=True and no m2m_columns raises ValueError."""
    processor = Processor(mapping={}, dataframe=pl.DataFrame())
    with pytest.raises(ValueError):
        processor.process(filename_out="", m2m=True)


def test_process_m2m_method() -> None:
    """Tests the dedicated process_m2m method."""
    df = pl.DataFrame({"id": [1], "tags": ["a,b,c"]})
    mapping = {"id": mapper.val("id"), "tag": mapper.val("tags")}
    processor = Processor(mapping=mapping, dataframe=df)
    processor.process_m2m(id_column="id", m2m_columns=["tags"], filename_out="out.csv")
    assert "out.csv" in processor.file_to_write
    result_df = processor.file_to_write["out.csv"]["dataframe"]
    assert result_df.shape == (3, 2)
    assert sorted(result_df["tag"].to_list()) == ["a", "b", "c"]


def test_product_processor_v10() -> None:
    """Tests the ProductProcessor methods."""
    df = pl.DataFrame({"Color": ["Blue"], "Size": ["L"]})
    processor = ProductProcessor(mapping={}, dataframe=df)
    processor.process_attribute_data(
        attributes_list=["Color", "Size"],
        attribute_prefix="pa",
        filename_out="attrib.csv",
        import_args={},
    )
    processor.process_attribute_value_data(
        attribute_list=["Color", "Size"],
        attribute_prefix="pa",
        attribute_value_prefix="pav",
        filename_out="values.csv",
        import_args={},
    )
    assert "attrib.csv" in processor.file_to_write
    assert "values.csv" in processor.file_to_write


def test_product_processor_v9() -> None:
    """Tests the ProductProcessorV9 methods."""
    df = pl.DataFrame({"Color": ["Blue"], "Size": ["L"]})
    mapping = {"name": mapper.val("attribute_value_name")}
    line_mapping = {"product_id": mapper.val("id")}
    processor = ProductProcessorV9(mapping=mapping, dataframe=df)
    processor.process_attribute_mapping(
        mapping=mapping,
        line_mapping=line_mapping,
        attributes_list=["Color", "Size"],
        attribute_prefix="pa",
        path="",
        import_args={},
    )
    assert "product.attribute.csv" in processor.file_to_write
    assert "product.attribute.value.csv" in processor.file_to_write
    assert "product.attribute.line.csv" in processor.file_to_write


def test_process_with_mixed_mapping_types() -> None:
    """Tests that a mapping with both Polars expressions and callables works correctly.

    This validates the fix for the bug where one type of expression was being
    dropped during processing.
    """
    df = pl.DataFrame({"value_a": [10, 20], "value_b": ["x", "y"]})

    # Use a lambda for the callable part to avoid depending on a specific
    # mapper function that may not exist (like 'static' or 'const').
    mapping = {
        "doubled": pl.col("value_a") * 2,
        "prefixed": lambda row: "prefix_" + row["value_b"],
    }
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")

    expected = pl.DataFrame({"doubled": [20, 40], "prefixed": ["prefix_x", "prefix_y"]})
    # Sort columns for reliable comparison
    result = result.select(sorted(result.columns))
    expected = expected.select(sorted(expected.columns))

    assert_frame_equal(result, expected)


def test_process_with_datatype_in_mapping_tuple() -> None:
    """Tests with providing a DataType class.

    Tests that providing a DataType class in a mapping tuple correctly sets the
    output column's dtype.

    This validates the type resolution logic (isinstance, cast) and the
    explicit type casting fix in the wrapper function.

    """
    df = pl.DataFrame({"code": ["001", "002", "bad", None]})

    # The mapping provides a Polars DataType class, not an instance.
    mapping = {"code_as_int": (pl.Int16, mapper.val("code"))}
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")

    # Assert that the resulting column has the correct integer data type
    # and that uncastable values become null.
    assert result["code_as_int"].dtype == pl.Int16
    assert result["code_as_int"].to_list() == [1, 2, None, None]


def test_process_with_datatype_class_in_mapping() -> None:
    """Tests that providing a DataType class in a mapping tuple covers line 594."""
    df = pl.DataFrame({"col1": ["hello"]})
    mapping = {"new_col": (pl.String, lambda row: row["col1"])}
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")
    assert result["new_col"].to_list() == ["hello"]
    assert result["new_col"].dtype == pl.String


def test_process_with_boolean_type_in_mapping() -> None:
    """Tests that boolean casting correctly handles various string inputs.

    This validates that the UDF wrapper correctly converts common string
    representations of booleans ("true", "1", "yes", etc.) into actual
    boolean values when the target column is specified as `pl.Boolean`.
    """
    df = pl.DataFrame(
        {
            "is_active_str": [
                "True",
                "false",
                "1",
                "0",
                "t",
                "yes",
                "NO",
                "other",
            ],
        }
    )

    # The mapping provides a Polars Boolean DataType class.
    mapping = {"is_active": (pl.Boolean, lambda row: row["is_active_str"])}
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")

    expected = pl.DataFrame(
        {
            "is_active": [
                True,
                False,
                True,
                False,
                True,
                True,
                False,
                False,
            ],
        },
        schema={"is_active": pl.Boolean},
    )

    assert_frame_equal(result, expected)


@patch("fluvo.lib.transform.write_file")
def test_write_to_file_uses_default_config(mock_write_file: MagicMock) -> None:
    """Test write file default conifg.

    Tests that write_to_file uses the processor's default config_file when
    no config is specified in the import parameters.
    """
    df = pl.DataFrame({"col1": ["A"]})
    processor = Processor(mapping={}, dataframe=df, config_file="default.conf")
    processor.process(filename_out="output.csv", params={"model": "res.partner"})
    processor.write_to_file(script_filename="import.sh")

    mock_write_file.assert_called_once()
    call_kwargs = mock_write_file.call_args.kwargs
    assert call_kwargs["conf_file"] == "default.conf"


def test_process_with_integer_and_float_casting() -> None:
    """Tests that casting to integer and float works correctly."""
    df = pl.DataFrame({"val_str": ["123", "45.6", "bad", None, "True"]})
    mapping = {
        "as_int": (pl.Int32, mapper.val("val_str")),
        "as_float": (pl.Float64, mapper.val("val_str")),
    }
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")
    assert result["as_int"].to_list() == [123, None, None, None, None]
    assert result["as_float"].to_list() == [123.0, 45.6, None, None, None]
    assert result["as_int"].dtype == pl.Int32
    assert result["as_float"].dtype == pl.Float64


def test_process_with_mapper_returning_none() -> None:
    """Tests that a mapper returning None results in a null value."""
    df = pl.DataFrame({"value": [1, 2]})
    mapping = {"new_col": (pl.String, lambda row: None)}
    processor = Processor(mapping=mapping, dataframe=df)
    result = processor.process(filename_out="")
    assert result["new_col"].is_null().all()


def test_process_with_default_null_values_and_params() -> None:
    """Test process with default null values.

    Tests that process method correctly handles default null_values and params.
    """
    df = pl.DataFrame({"col1": ["NULL", "value"]})
    mapping = {"col1": mapper.val("col1")}
    processor = Processor(mapping=mapping, dataframe=df)
    # Call process without providing null_values or params
    result_df = processor.process(filename_out="output.csv")
    assert result_df["col1"].to_list() == [None, "value"]
    assert "output.csv" in processor.file_to_write


def test_cast_result_for_polars_float_error() -> None:
    """Tests _cast_result_for_polars handles float conversion errors."""
    processor = Processor(mapping={}, dataframe=pl.DataFrame())
    result = processor._cast_result_for_polars("not_a_float", pl.Float64())
    assert result is None


def test_cast_result_for_polars_boolean_non_string() -> None:
    """Test the boolean casting.

    Tests _cast_result_for_polars returns bool(result) for non-string values
    when dtype is pl.Boolean.
    """
    processor = Processor(mapping={}, dataframe=pl.DataFrame())
    result = processor._cast_result_for_polars(1, pl.Boolean())
    assert result is True
    result = processor._cast_result_for_polars(0, pl.Boolean())
    assert result is False
    result = processor._cast_result_for_polars([], pl.Boolean())
    assert result is False
    result = processor._cast_result_for_polars([1], pl.Boolean())
    assert result is True


def test_cast_result_for_polars_boolean_other_string() -> None:
    """Test cast result polars bool to others.

    Tests _cast_result_for_polars returns False for non-boolean strings when
    dtype is pl.Boolean.
    """
    processor = Processor(mapping={}, dataframe=pl.DataFrame())
    result = processor._cast_result_for_polars("some_other_string", pl.Boolean())
    assert result is False


def test_cast_result_for_polars_unhandled_dtype() -> None:
    """Tests _cast_result_for_polars returns original result for unhandled dtypes."""
    processor = Processor(mapping={}, dataframe=pl.DataFrame())
    # Test with pl.Date
    import datetime

    date_obj = datetime.date(2023, 1, 1)
    result = processor._cast_result_for_polars(date_obj, pl.Date())
    assert result == date_obj

    # Test with pl.Datetime
    datetime_obj = datetime.datetime(2023, 1, 1, 10, 30, 0)
    result = processor._cast_result_for_polars(datetime_obj, pl.Datetime())
    assert result == datetime_obj


def test_create_wrapper_mapper_returns_none() -> None:
    """Tests that _create_wrapper handles mapper functions returning None."""
    df = pl.DataFrame({"col1": [1, 2]})

    def none_mapper(row: dict[str, Any], state: dict[str, Any]) -> None:
        return None

    mapping = {"new_col": (pl.Int32, none_mapper)}
    processor = Processor(mapping=mapping, dataframe=df)
    result_df = processor.process(filename_out="")
    assert result_df["new_col"].is_null().all()


def test_create_wrapper_mapper_raises_skipping_error() -> None:
    """Tests that _create_wrapper handles mapper functions raising SkippingError."""
    df = pl.DataFrame({"col1": [1, 2]})

    def skipping_mapper(row: dict[str, Any], state: dict[str, Any]) -> None:
        raise SkippingError("Skipping this row")

    mapping = {"new_col": (pl.Int32, skipping_mapper)}
    processor = Processor(mapping=mapping, dataframe=df)
    result_df = processor.process(filename_out="")
    assert result_df["new_col"].is_null().all()


# --- Date Format Parsing Tests ---


def test_date_formats_european_format() -> None:
    """Test parsing dates in European DD/MM/YYYY format."""
    from datetime import date

    df = pl.DataFrame(
        {
            "name": ["Alice", "Bob"],
            "birth_date": ["25/12/1990", "01/06/1985"],
        }
    )

    processor = Processor(
        mapping={},
        dataframe=df,
        date_formats={"birth_date": "%d/%m/%Y"},
    )

    assert processor.dataframe["birth_date"].dtype == pl.Date
    assert processor.dataframe["birth_date"][0] == date(1990, 12, 25)
    assert processor.dataframe["birth_date"][1] == date(1985, 6, 1)


def test_date_formats_us_format() -> None:
    """Test parsing dates in US MM-DD-YYYY format."""
    from datetime import date

    df = pl.DataFrame(
        {
            "name": ["Alice"],
            "start_date": ["12-25-1990"],
        }
    )

    processor = Processor(
        mapping={},
        dataframe=df,
        date_formats={"start_date": "%m-%d-%Y"},
    )

    assert processor.dataframe["start_date"].dtype == pl.Date
    # December 25, 1990
    assert processor.dataframe["start_date"][0] == date(1990, 12, 25)


def test_datetime_formats() -> None:
    """Test parsing datetimes with custom format."""
    df = pl.DataFrame(
        {
            "name": ["Alice"],
            "created_at": ["25/12/2023 14:30:00"],
        }
    )

    processor = Processor(
        mapping={},
        dataframe=df,
        datetime_formats={"created_at": "%d/%m/%Y %H:%M:%S"},
    )

    assert processor.dataframe["created_at"].dtype == pl.Datetime


def test_date_formats_multiple_columns() -> None:
    """Test parsing multiple date columns with different formats."""
    df = pl.DataFrame(
        {
            "name": ["Alice"],
            "birth_date": ["25/12/1990"],  # European
            "start_date": ["12-25-2020"],  # US
        }
    )

    processor = Processor(
        mapping={},
        dataframe=df,
        date_formats={
            "birth_date": "%d/%m/%Y",
            "start_date": "%m-%d-%Y",
        },
    )

    assert processor.dataframe["birth_date"].dtype == pl.Date
    assert processor.dataframe["start_date"].dtype == pl.Date


def test_date_formats_missing_column_warns(caplog: pytest.LogCaptureFixture) -> None:
    """Test that a warning is logged for non-existent columns."""
    df = pl.DataFrame({"name": ["Alice"]})

    Processor(
        mapping={},
        dataframe=df,
        date_formats={"nonexistent_column": "%d/%m/%Y"},
    )

    assert "column not found" in caplog.text.lower()


def test_date_formats_with_null_values() -> None:
    """Test that null/empty values are handled gracefully."""
    df = pl.DataFrame(
        {
            "name": ["Alice", "Bob", "Charlie"],
            "birth_date": ["25/12/1990", None, ""],
        }
    )

    processor = Processor(
        mapping={},
        dataframe=df,
        date_formats={"birth_date": "%d/%m/%Y"},
    )

    assert processor.dataframe["birth_date"].dtype == pl.Date
    assert processor.dataframe["birth_date"][0] is not None
    assert processor.dataframe["birth_date"][1] is None


def test_no_date_formats_passthrough() -> None:
    """Test that no conversion happens when date_formats is not provided."""
    df = pl.DataFrame(
        {
            "name": ["Alice"],
            "some_date": ["25/12/1990"],
        }
    )

    processor = Processor(mapping={}, dataframe=df)

    # Without date_formats, column stays as string
    assert processor.dataframe["some_date"].dtype == pl.String


def test_write_to_file_writes_data_csv(tmp_path: Path) -> None:
    """write_to_file must write the transformed data CSV, not just load.sh.

    Regression: _add_data queued the dataframe but write_file expected
    header/data, so the referenced CSV was never written (only the load script).
    """
    src = tmp_path / "src.csv"
    src.write_text("SKU,Name\nA1,Widget\nB2,Gadget\n")
    out = tmp_path / "out.csv"
    load = tmp_path / "load.sh"

    mapping = {"id": mapper.m2o("product", "SKU"), "name": mapper.val("Name")}
    processor = Processor(mapping, source_filename=str(src), separator=",")
    processor.process(str(out), {"model": "product.product"})
    processor.write_to_file(str(load))

    assert out.exists(), "the transformed data CSV must be written"
    content = out.read_text()
    assert "name" in content and "Widget" in content and "Gadget" in content
    assert load.exists()
    assert "fluvo import" in load.read_text()


def test_product_processor_v10_is_deprecated_alias() -> None:
    """ProductProcessorV10 still works but warns and is-a ProductProcessor (#371)."""
    with pytest.warns(DeprecationWarning, match="use ProductProcessor"):
        processor = ProductProcessorV10(mapping={}, dataframe=pl.DataFrame())
    assert isinstance(processor, ProductProcessor)
