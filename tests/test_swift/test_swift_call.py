"""
The raw calling layer: the caller says how each value is passed.

Each test is one rule of the Swift calling convention, checked against the compiler's own code.
"""

import struct

import pytest

from hilda import swift as st
from hilda.exceptions import SwiftError
from hilda.swift.abi import C_DOUBLE
from hilda.swift.script import MAX_INLINE_BUFFER

COUNTER_METADATA = "$s5probe7CounterCN"
GLOBAL_COUNTER = "$s5probe13globalCounterAA0C0Cvp"
RES_POINT = st.Tuple(st.Int, st.Int)


def test_integers(swift_client):
    assert swift_client.swift_call("$s5probe7addIntsyS2i_SitF", 3, 4, ret=st.Int) == 7
    assert swift_client.symbols["$s5probe7addIntsyS2i_SitF"].swift_call(-3, 4, ret=st.Int) == 1


def test_arguments_past_the_registers_go_on_the_stack(swift_client):
    assert swift_client.swift_call("$s5probe8manyArgsyS2i_S9itF", *range(1, 11), ret=st.Int) == 385


def test_floats_and_small_integers(swift_client):
    function = "$s5probe6floatsySdSf_Sds5Int32VtF"
    assert swift_client.swift_call(function, st.Float(1.5), 2.5, st.Int32(3), ret=st.Double) == 7.0
    assert swift_client.swift_call("$s5probe4flipyS2bF", True, ret=st.Bool) is False


@pytest.mark.parametrize("name", ["bob", "héllo", "a name longer than fifteen bytes ✓", ""])
def test_string(swift_client, name: str):
    result = swift_client.swift_call("$s5probe12makeGreetingyS2SF", name, ret=st.String)
    assert result == f"hi, {name}! this is a long native string"


def test_struct_in_registers(swift_client):
    point = st.Tuple(st.Double, st.Double)
    assert swift_client.swift_call("$s5probe5scale_2byAA5PointVAE_SdtF", (1.5, 2.0), 2.0, ret=point) == (3.0, 4.0)


def test_integers_that_share_a_word_are_merged(swift_client):
    mixed = st.Tuple(st.Bool, st.Int8, st.Double, st.Int32)
    result = swift_client.swift_call("$s5probe5mixedyAA5MixedVADF", mixed((True, 5, 2.5, 7)), ret=mixed)
    assert result == (False, 6, 5.0, 8)


def test_four_registers_return_directly_and_five_do_not(swift_client):
    four = st.Tuple(st.Int, st.Double, st.Int, st.Double)
    assert swift_client.swift_call("$s5probe6tuple4ySi_SdSiSdtSiF", 5, ret=four) == (5, 1.5, 6, 2.5)
    five = st.Tuple(*[st.Int] * 5)
    assert swift_client.swift_call("$s5probe7makeBigyAA0C0VSiF", 5, ret=five) == (5, 6, 7, 8, 9)
    assert swift_client.swift_call("$s5probe7takeBigySiAA0C0V_SitF", (1, 2, 3, 4, 5), 2, ret=st.Int) == 30


def test_optional(swift_client):
    optional = st.Optional(st.Int)
    assert swift_client.swift_call("$s5probe6optIntySiSgACF", optional(5), ret=optional) == 6
    assert swift_client.swift_call("$s5probe6optIntySiSgACF", optional(None), ret=optional) is None


def test_optional_payload_travels_as_integers(swift_client):
    optional = st.Optional(st.Double)
    assert swift_client.swift_call("$s5probe9optDoubleySdSgACF", optional(1.25), ret=optional) == 2.5
    assert swift_client.swift_call("$s5probe9optDoubleySdSgACF", optional(None), ret=optional) is None


def test_self_of_a_class_is_the_context(swift_client, global_object):
    counter = st.Object.lift(swift_client.swift, (int(global_object(GLOBAL_COUNTER)),))
    count = swift_client.swift_call("$s5probe7CounterC5countSivg", context=counter, ret=st.Int)
    assert swift_client.swift_call("$s5probe7CounterC3addyS2iF", 5, context=counter, ret=st.Int) == count + 5
    greeting = swift_client.swift_call("$s5probe7CounterC5greetyS2SF", "hilda", context=counter, ret=st.String)
    assert greeting.startswith("hello hilda from ")
    swift_client.swift_call("$s5probe7CounterC5countSivs", count, context=counter, ret=None)


def test_self_of_a_small_struct_follows_the_arguments(swift_client):
    assert swift_client.swift_call("$s5probe4PairV5total4plusS2i_tF", 10, (3, 4), ret=st.Int) == 17
    assert swift_client.swift_call("$s5probe5PointV7length2SdyF", (3.0, 4.0), ret=st.Double) == 25.0


def test_self_by_address_is_the_context(swift_client):
    big = struct.pack("<5q", 1, 2, 3, 4, 5)
    assert swift_client.swift_call("$s5probe3BigV5totalSiyF", context=big, ret=st.Int) == 15
    with swift_client.safe_malloc(16) as point:
        point.poke(struct.pack("<dd", 1.0, 2.0))
        swift_client.swift_call("$s5probe5PointV4move2dxySd_tF", 10.0, context=point, ret=None)
        assert struct.unpack("<dd", point.peek(16)) == (11.0, 2.0)


def test_bytes_a_call_may_change_come_back_with_what_it_left(swift_client):
    point = st.InOut(struct.pack("<dd", 1.0, 2.0))
    swift_client.swift_call("$s5probe5PointV4move2dxySd_tF", 10.0, context=point, ret=None)
    assert struct.unpack("<dd", point.data) == (11.0, 2.0)
    value = st.InOut(struct.pack("<q", 10))
    swift_client.swift_call("$s5probe9bumpInoutyySizF", value, ret=None)
    assert struct.unpack("<q", value.data) == (15,)


def test_metatype_of_a_class_is_the_context(swift_client):
    metadata = swift_client.symbols[COUNTER_METADATA]
    made = swift_client.swift_call("$s5probe7CounterC4makeyACSiFZ", 11, context=metadata, ret=st.Object)
    assert swift_client.swift_call("$s5probe7CounterC5countSivg", context=made, ret=st.Int) == 11
    created = swift_client.swift_call(
        "$s5probe7CounterC5start4nameACSi_SStcfC", 50, "created by hilda, with a long name", context=metadata
    )
    name = swift_client.swift_call("$s5probe7CounterC4nameSSvg", context=created, ret=st.String)
    assert name == "created by hilda, with a long name"
    # The metatype of a struct has no representation: nothing is passed.
    unit = swift_client.swift_call("$s5probe5PointV4unitACyFZ", ret=st.Tuple(st.Double, st.Double))
    assert unit == (1.0, 1.0)


def test_throws(swift_client, global_object):
    counter = global_object(GLOBAL_COUNTER)
    function = "$s5probe7CounterC8mayThrowyS2iKF"
    assert swift_client.swift_call(function, 4, context=counter, throws=True, ret=st.Int) == 8
    with pytest.raises(SwiftError, match=r"MyError\.bad\(-4\)") as error:
        swift_client.swift_call(function, -4, context=counter, throws=True, ret=st.Int)
    assert error.value.error != 0
    # A function that is no method still needs the context slot, which the call fills.
    assert swift_client.swift_call("$s5probe8throwingySSSiKF", 3, throws=True, ret=st.String) == "ok 3"
    with pytest.raises(SwiftError, match=r"MyError\.worse"):
        swift_client.swift_call("$s5probe8throwingySSSiKF", 0, throws=True, ret=st.String)


def test_typed_throws_flag_the_error_register(swift_client):
    function = "$s5probe10typedThrowyS2iAA10SmallErrorOYKF"
    assert swift_client.swift_call(function, 1, throws=True, ret=st.Int) == 2
    with pytest.raises(SwiftError) as error:
        swift_client.swift_call(function, -1, throws=True, ret=st.Int)
    # The register only says that it threw; the error itself comes back where the result would.
    assert error.value.error == 1


def test_generic_function_takes_values_by_address_and_metadata(swift, swift_client):
    int_metadata = swift.metadata("Si")
    described = swift_client.swift_call("$s5probe8describeySSxlF", st.Indirect(st.Int)(77), int_metadata, ret=st.String)
    assert described == "value=77 type=Int"
    identity = "$s5probe8identityyxxlF"
    assert swift_client.swift_call(identity, st.Indirect(st.Int)(78), int_metadata, ret=st.Indirect(st.Int)) == 78
    text = "a generic string of some length"
    string = st.Indirect(st.String)
    assert swift_client.swift_call(identity, string(text), swift.metadata("SS"), ret=string) == text


def test_generic_constraint_takes_a_witness_table(swift, swift_client):
    int_metadata = swift.metadata("Si")
    hashable = swift.conformance(int_metadata, "$sSHMp")
    assert hashable is not None
    function = "$s5probe6hashOfySbx_xtSHRzlF"
    five, six = st.Indirect(st.Int)(5), st.Indirect(st.Int)(6)
    assert swift_client.swift_call(function, five, five, int_metadata, hashable, ret=st.Bool) is True
    assert swift_client.swift_call(function, five, six, int_metadata, hashable, ret=st.Bool) is False
    assert swift.conformance(swift.metadata("yp"), "$sSHMp") is None


def test_two_generic_results_are_plain_leading_pointers(swift, swift_client):
    with swift_client.safe_malloc(32) as out:
        swift_client.swift_call(
            "$s5probe11twoGenericsyx_q_tx_q_tr0_lF",
            st.Pointer(out), st.Pointer(out + 8), st.Indirect(st.Int)(1), st.Indirect(st.Double)(2.5),
            swift.metadata("Si"), swift.metadata("Sd"), ret=None,
        )  # fmt: skip
        assert struct.unpack("<qd", out.peek(16)) == (1, 2.5)
        # A generic result next to a direct one: the pointer leads, the direct one returns in a register.
        seven = swift_client.swift_call(
            "$s5probe14genericPlusIntyx_SitxlF",
            st.Pointer(out),
            st.Indirect(st.Int)(9),
            swift.metadata("Si"),
            ret=st.Int,
        )
        assert (seven, struct.unpack("<q", out.peek(8))[0]) == (7, 9)


def test_method_of_a_generic_struct_takes_the_metadata_of_self(swift, swift_client):
    box = swift_client.symbols["$s5probe9globalBoxAA0C0VySiGvp"]
    metadata = swift.metadata("5probe3BoxVySiG")
    assert swift_client.swift_call("$s5probe3BoxV8describeSSyF", metadata, context=box, ret=st.String) == "Box(99)"
    assert swift_client.swift_call("$s5probe3BoxV3getxyF", metadata, context=box, ret=st.Indirect(st.Int)) == 99


def test_resilient_struct_is_passed_by_address(swift_client):
    indirect = st.Indirect(RES_POINT)
    assert swift_client.swift_call("$s5Resil7takeResySiAA0C5PointVF", indirect((1, 2)), ret=st.Int) == 102
    assert swift_client.swift_call("$s5Resil7makeResyAA0C5PointVSiF", 7, ret=indirect) == (7, 8)
    raw = swift_client.swift_call("$s5Resil7makeResyAA0C5PointVSiF", 7, ret=st.Indirect(size=16))
    assert struct.unpack("<qq", raw.peek(16)) == (7, 8)
    swift_client.symbols.free(raw)
    context = struct.pack("<qq", 1, 2)
    assert swift_client.swift_call("$s5Resil8ResPointV3sumSiyF", context=context, ret=st.Int) == 3
    # Its @frozen twin is passed in registers.
    assert swift_client.swift_call("$s5Resil10takeFrozenySiAA0C5PointVF", (1, 2), ret=st.Int) == 102


def test_block_of_a_result_by_address_is_freed_unless_it_is_the_result(swift, swift_client, calls):
    function = swift["Resil.makeResOrThrow"].mangled_name
    raw = swift_client.swift_call(function, 7, throws=True, ret=st.Indirect(size=16))
    # The block is one of malloc, for the caller to free.
    assert swift_client.symbols.malloc_size(raw) >= 16
    swift_client.symbols.free(raw)
    # A result that is converted is in the expression: nothing is allocated for it.
    calls.evaluations.clear()
    assert swift_client.swift_call(function, 7, throws=True, ret=st.Indirect(RES_POINT)) == (7, 7)
    with pytest.raises(SwiftError, match="ResError"):
        swift_client.swift_call(function, -1, throws=True, ret=st.Indirect(RES_POINT))
    assert calls.evaluated("calloc") == []
    # The expression that allocates the block frees it when the function throws.
    with pytest.raises(SwiftError, match="ResError"):
        swift_client.swift_call(function, -1, throws=True, ret=st.Indirect(size=16))
    (thrown,) = calls.evaluated("calloc")
    assert [thrown] == calls.evaluated("free")


def test_tuple_of_another_length_is_refused(swift_client):
    with pytest.raises(TypeError, match=r"\(Int, Int\) takes a tuple of 2 values"):
        swift_client.swift_call("$s5Resil10takeFrozenySiAA0C5PointVF", RES_POINT((1, 2, 3)), ret=st.Int)


def test_dispatch_thunk_finds_the_override(swift_client, global_object):
    derived = global_object("$s5probe9globalRes5Resil0C4BaseCvp")
    thunk = "$s5Resil7ResBaseC8describeSSyFTj"
    assert swift_client.swift_call(thunk, context=derived, ret=st.String) == "ResDerived(5)"


def test_protocol_method_takes_self_metadata_and_witness_table(swift, swift_client):
    square = swift.metadata("5Resil6SquareV")
    shape = swift.conformance(square, "$s5Resil5ShapeMp")
    value = struct.pack("<d", 3.0)
    # A method of a protocol extension, then a requirement through its dispatch thunk.
    doubled = swift_client.swift_call(
        "$s5Resil5ShapePAAE11doubledAreaSdyF", square, shape, context=value, ret=st.Double
    )
    assert doubled == 18.0
    area = swift_client.swift_call("$s5Resil5ShapeP4areaSdyFTj", square, shape, context=value, ret=st.Double)
    assert area == 9.0


def test_closure_is_a_function_and_a_context(swift_client):
    closure = st.Tuple(st.Pointer, st.Object)
    function, context = swift_client.swift_call("$s5probe9makeAdderyS2icSiF", 10, ret=closure)
    assert swift_client.swift_call(function, 5, context=context, ret=st.Int) == 15
    twice = swift_client.swift_call("$s5probe10applyTwiceyS3iXE_SitF", closure((function, context)), 1, ret=st.Int)
    assert twice == 21


def test_enum_is_its_bytes(swift_client):
    color = swift_client.swift_call("$s5probe9colorNameySSAA5ColorOF", st.UInt8(2), ret=st.String)
    assert color == "blue"
    shape = st.Tuple(st.UInt64, st.UInt64, st.UInt8)
    assert swift_client.swift_call("$s5probe9shapeDescySSAA6Shape2OF", shape((3, 4, 1)), ret=st.String) == "rect(3, 4)"


def test_inout_and_any_are_addresses(swift, swift_client):
    with swift_client.safe_malloc(8) as value:
        value[0] = 10
        swift_client.swift_call("$s5probe9bumpInoutyySizF", st.Pointer(value), ret=None)
        assert value[0] == 15
    any_value = swift_client.symbols["$s5probe9globalAnyypvp"]
    assert (
        swift_client.swift_call("$s5probe7anyDescySSypF", st.Pointer(any_value), ret=st.String)
        == "any:Pair(a: 1, b: 2)"
    )


def test_strings(swift, swift_client):
    assert (
        swift_client.symbols["$s5probe12globalStringSSvp"].peek_swift_str()
        == "a global swift string that is long enough"
    )
    assert swift_client.symbols["$s5probe11globalSmallSSvp"].peek_swift_str() == "tiny"
    assert swift.decode_string(*swift.new_string("small")) == "small"
    words = swift.new_string("with a \0 inside, and long enough")
    assert swift.take_string(*words) == "with a \0 inside, and long enough"
    optional = st.Optional(st.String)
    assert optional.lower(swift, None) == (0, 0)
    assert optional.lift(swift, swift.new_string("hey")) == "hey"


def test_nsstring_is_read_in_one_evaluation(swift, swift_client, calls):
    text = "an Objective-C string that is not tagged: ünïcödé"
    nsstring = swift_client.ns(text)
    calls.evaluations.clear()

    assert swift._read_nsstring(nsstring) == text
    assert len(calls.evaluations) == 1
    assert swift._read_nsstring(swift_client.ns("")) == ""


def test_collection_of_objects_is_converted_in_a_fixed_number_of_evaluations(swift, calls):
    kennel = swift["probe.Kennel"]()
    dogs, named = kennel.dogs(), kennel.named()
    # What is read once about the types is read here.
    dogs.py(), named.py()

    for collection, tags in ((dogs, [5, 6]), (named, [9])):
        calls.evaluations.clear()
        converted = collection.py()

        # Bridge it, copy the pointers of its objects, free the copy, release what it bridged to.
        assert len(calls.evaluations) == 4
        objects = converted.values() if isinstance(converted, dict) else converted
        assert [dog.tag for dog in objects] == tags


def test_string_is_made_in_one_evaluation_whatever_its_bytes(swift, swift_client, calls):
    # What earlier values left to release is released by the first.
    swift.take_string(*swift.new_string("not small: sixteen bytes or more"))

    for text in ("sixteen bytes ok", "with a \0 inside, and long enough", "ünïcödé, 日本語 and 🙂" * 100):
        calls.evaluations.clear()
        words = swift.new_string(text)
        assert len(calls.evaluations) == 1
        # The caller owns the String.
        assert swift_client.symbols.swift_retainCount(words[1] & 0x0FFF_FFFF_FFFF_FFFF) == 1
        assert swift.take_string(*words) == text


def test_types(swift, swift_client, global_object):
    counter = global_object("$s5probe9globalSubAA7CounterCvp")
    assert swift.type_name(swift.metadata("Si")) == "Swift.Int"
    # Metadata is given as its address, as a Metadata or as the mangled name of the type.
    assert swift.type_name("Si") == swift.type_name(swift.value_at(0, "Si").metadata) == "Swift.Int"
    assert swift.conformance("Si", "$sSHMp") == swift.conformance(swift.metadata("Si"), "$sSHMp")
    assert swift.holds_object("5probe7CounterCSg") and not swift.holds_object("SiSg")
    assert swift.type_name(swift.metadata("SaySSG"), qualified=False) == "Array<String>"
    assert swift.type_name(swift.dynamic_type(counter)) == "probe.SubCounter"
    assert swift.demangle("$s5probe7CounterC8mayThrowyS2iKF") == "probe.Counter.mayThrow(Swift.Int) throws -> Swift.Int"
    point = swift_client.symbols["$s5probe11globalPointAA0C0Vvp"]
    assert swift.describe(point, swift.metadata("5probe5PointV")).startswith("Point(x: ")
    any_value = swift_client.symbols["$s5probe9globalAnyypvp"]
    assert swift.describe(any_value, swift.metadata("yp"), reflecting=True) == "probe.Pair(a: 1, b: 2)"


def test_script_gives_what_its_statements_left(swift, calls):
    long = bytes(range(256)) * 4
    assert len(long) > MAX_INLINE_BUFFER
    script = swift._script()
    short_buffer = script.buffer(b"a short buffer", read_back=True)
    long_buffer = script.buffer(long, read_back=True)
    number = script.variable(script.call("atoi", script.buffer(b"5\0")))
    script.do(f"{short_buffer}[0] = 'A';")
    script.do(f"{long_buffer}[{len(long) - 1}] = {long_buffer}[1] + 6;")
    script.word(number)
    script.scalar(f"{number} / 2.0", C_DOUBLE)

    (word, half), (short_left, long_left) = script.run()
    assert (word, half) == (5, 2.5)
    assert short_left == b"A short buffer" and long_left == long[:-1] + b"\x07"
    # One evaluation, and no call in the process for the memory of the long buffer.
    assert len(calls.evaluations) == 1 and calls.calls == []


def test_expression_calls_nothing_but_the_function(swift_client, calls):
    # LLDB cannot always resolve memset and memcpy in the process, which an initializer or a copy of a
    # struct or a buffer compiles to: the expression stores and copies them itself.
    point = st.Tuple(st.Double, st.Double)
    # A struct in registers, a result that is one, and bytes the call may change.
    swift_client.swift_call("$s5probe5scale_2byAA5PointVAE_SdtF", (1.5, 2.0), 2.0, ret=point)
    swift_client.swift_call("$s5probe5PointV4move2dxySd_tF", 1.0, context=st.InOut(struct.pack("<dd", 1.0, 2.0)))
    assert len(calls.evaluations) == 2
    for expression in calls.evaluations:
        for call in ("memset", "memcpy", "= {"):
            assert call not in expression
