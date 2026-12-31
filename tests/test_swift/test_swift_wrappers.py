"""
The signature-aware layer: the mangled name of a function says how each value is passed, and instances of
classes, values and types look like Python objects.
"""

import gc
import struct
import time
from datetime import datetime, timezone

import pytest

from hilda.exceptions import SwiftError, SymbolAbsentError
from hilda.lldb_importer import lldb
from hilda.swift import (
    ArgumentError,
    Metadata,
    SwiftFunction,
    SwiftMethodGroup,
    SwiftSymbol,
    SwiftValue,
    UnsupportedSymbolError,
)
from hilda.swift.demangle import Node
from hilda.swift.script import MAX_INLINE_BUFFER
from hilda.swift.signature import parse_signature
from hilda.symbol import Symbol

STATE_TIMEOUT = 10


def strong_count(swift_client, obj) -> int:
    """The strong reference count of a native Swift object, from the word after its isa."""
    return ((swift_client.symbol(int(obj))[1] >> 33) & 0x3FFFFFFF) + 1


def wait_for_state(swift_client, state: int) -> None:
    """Wait until the client has heard that the process runs, or that it stopped."""
    deadline = time.time() + STATE_TIMEOUT
    while swift_client.process.GetState() != state:
        assert time.time() < deadline, "the process did not change state"
        time.sleep(0.05)


@pytest.fixture()
def counter(swift_client) -> SwiftSymbol:
    """A fresh instance for each test."""
    return swift_client.swift.get_type("probe.Counter")(start=7, name="counter")


def test_function_reads_its_signature(swift):
    function = swift.function("$s5probe7CounterC5start4nameACSi_SStcfC")
    signature = function.signature
    assert (signature.kind, function.labels, signature.is_class_member) == ("allocator", ("start", "name"), True)
    assert (
        function.demangled == "probe.Counter.__allocating_init(start: Swift.Int, name: Swift.String) -> probe.Counter"
    )
    assert swift.function("$s5probe7CounterC8mayThrowyS2iKF").signature.throws
    with pytest.raises(UnsupportedSymbolError):
        swift.function("$s5probe7CounterCMa")


def test_symbol_with_a_signature_of_an_unknown_shape_is_unsupported():
    # A function without the nodes of its context and its type.
    with pytest.raises(UnsupportedSymbolError, match="cannot be read"):
        parse_signature(Node("Global", children=[Node("Function")]))


def test_function_by_address(swift, swift_client):
    address = int(swift_client.symbols["$s5probe7addIntsyS2i_SitF"])
    assert swift.function(address)(3, 4) == 7


def test_scalars_and_strings(swift):
    assert swift.function("$s5probe7addIntsyS2i_SitF")(3, 4) == 7
    assert swift.function("$s5probe12makeGreetingyS2SF")("bob") == "hi, bob! this is a long native string"
    assert swift.function("$s5probe6floatsySdSf_Sds5Int32VtF")(1.5, 2.5, 3) == 7.0
    assert swift.function("$s5probe6optIntySiSgACF")(5) == 6
    assert swift.function("$s5probe6optIntySiSgACF")(None) is None
    assert swift.function("$s5probe9optDoubleySdSgACF")(1.25) == 2.5
    assert swift.function("$s5probe6tuple4ySi_SdSiSdtSiF")(5) == (5, 1.5, 6, 2.5)


def test_struct_is_a_value_hilda_holds(swift):
    point = swift.function("$s5probe5scale_2byAA5PointVAE_SdtF")((1.5, 2.0), 2.0)
    assert isinstance(point, SwiftValue) and point.address is None
    assert (point.x, point.y) == (3.0, 4.0)
    assert point.py() == {"x": 3.0, "y": 4.0}
    assert (repr(point), str(point)) == ("<SwiftValue probe.Point held>", "Point(x: 3.0, y: 4.0)")
    big = swift.function("$s5probe7makeBigyAA0C0VSiF")(5)
    assert big.py() == {"a": 5, "b": 6, "c": 7, "d": 8, "e": 9}
    assert swift.function("$s5probe7takeBigySiAA0C0V_SitF")(big, 2) == 70
    mixed = swift.function("$s5probe5mixedyAA5MixedVADF")({"flag": True, "small": 5, "value": 2.5, "count": 7})
    assert mixed.py() == {"flag": False, "small": 6, "value": 5.0, "count": 8}


def test_nested_struct_keeps_the_swift_offsets(swift):
    # The inner struct is aligned to 8 though its first field is a byte: C would lay the fields out differently.
    nested = swift.function("$s5probe6nestedyAA6NestedVADF")((1, (2, 3), 4))
    assert nested.py() == {"flag": 2, "inner": {"small": 3, "big": 4}, "tail": 5}
    assert (nested.inner.small, nested.inner.big) == (3, 4)


def test_enum_argument_given_as_bytes(swift):
    assert swift.function("$s5probe9colorNameySSAA5ColorOF")(b"\x02") == "blue"
    assert swift.function("$s5probe9shapeDescySSAA6Shape2OF")(struct.pack("<qqB", 3, 4, 1)) == "rect(3, 4)"


def test_generic_function_binds_from_the_arguments(swift):
    describe = swift.function("$s5probe8describeySSxlF")
    assert describe(77) == "value=77 type=Int"
    assert describe("a string value") == "value=a string value type=String"
    assert describe.generic("Sf")(1.5) == "value=1.5 type=Float"
    assert swift.function("$s5probe8identityyxxlF")(2.5) == 2.5
    equal = swift.function("$s5probe6hashOfySbx_xtSHRzlF")
    assert equal(5, 5) is True
    assert equal("a", "b") is False
    with pytest.raises(TypeError, match=r"does not conform to Swift\.Hashable"):
        equal(swift.value_at(swift.client.symbols["$s5probe9globalAnyypvp"], "yp"), 1)


def test_throws(swift):
    assert swift.function("$s5probe8throwingySSSiKF")(3) == "ok 3"
    with pytest.raises(SwiftError, match=r"MyError\.worse"):
        swift.function("$s5probe8throwingySSSiKF")(0)


def test_what_is_not_supported_says_so(swift):
    with pytest.raises(NotImplementedError, match="async"):
        swift.function("$s5probe8asyncAddyS2i_SitYaF")(1, 2)
    with pytest.raises(NotImplementedError, match="typed throws"):
        swift.function("$s5probe10typedThrowyS2iAA10SmallErrorOYKF")(1)
    with pytest.raises(TypeError, match="takes 2 arguments"):
        swift.function("$s5probe7addIntsyS2i_SitF")(1)


def test_collection_is_a_value_hilda_holds(swift):
    array = swift.function("$s5probe9makeArrayySaySiGSiF")(5)
    assert isinstance(array, SwiftValue) and array.address is None
    assert (array.count, array.py(), str(array)) == (5, [0, 1, 2, 3, 4], "[0, 1, 2, 3, 4]")
    # It is passed back as it is; a list or a dict makes one.
    assert swift.function("$s5probe8sumArrayySiSaySiGF")(array) == 10
    assert swift.function("$s5probe8sumArrayySiSaySiGF")([1, 2, 3, 4]) == 10
    assert swift.function("$s5probe8makeDictSDySSSiGyF")().py() == {"one": 1, "two": 2}
    assert swift.function("$s5probe11joinStringsySSSaySSG_SDySSSiGtF")(["a", "b"], {"k": 1}) == "a,b:1"


def test_resilient_struct_is_a_value_hilda_holds(swift):
    point = swift.function("$s5Resil7makeResyAA0C5PointVSiF")(7)
    assert isinstance(point, SwiftValue) and point.address is None
    assert (point.type_name, point.x, point.y, str(point)) == ("Resil.ResPoint", 7, 8, "ResPoint(x: 7, y: 8)")
    assert point.py() == {"x": 7, "y": 8}
    assert swift.function("$s5Resil7takeResySiAA0C5PointVF")(point) == 708
    assert swift.function("$s5Resil8ResPointV3sumSiyF").bind(point)() == 15
    # FrozenPoint is declared fixed in conftest.py.
    assert swift.function("$s5Resil11FrozenPointV3sumSiyF").bind((1, 2))() == 3


def test_struct_in_registers_given_as_one_passed_by_address_is(swift, swift_client):
    scale = swift["probe.scale"]
    point = swift["probe.Point"](x=1.0, y=2.0)
    assert scale(point.peek(), 2.0).py() == {"x": 2.0, "y": 4.0}
    with swift_client.safe_malloc(16) as storage:
        storage.poke(struct.pack("<dd", 3.0, 4.0))
        assert scale(storage, 2.0).py() == {"x": 6.0, "y": 8.0}
    with pytest.raises(TypeError, match=r"probe\.Point is 16 bytes, got 8"):
        scale(bytes(8), 2.0)


def test_struct_given_with_other_fields_than_it_has_is_refused(swift):
    scale = swift["probe.scale"]
    with pytest.raises(TypeError, match=r"probe\.Point takes a tuple or a dict of its fields x, y"):
        scale((1.0,), 2.0)
    with pytest.raises(TypeError, match=r"probe\.Point has the fields x, y, got x, z"):
        scale({"x": 1.0, "z": 2.0}, 2.0)


def test_describing_a_value_does_not_destroy_it(swift):
    # String(describing:) consumes its argument: it has to be given a copy.
    holder = swift.function("$s5Resil10makeHolderyAA03ResC0VSiF")(5)
    for _ in range(3):
        assert str(holder).startswith("ResHolder(base: Resil.ResBase")
    assert swift.function("$s5Resil9ResHolderV5valueSiyF").bind(holder)() == 5
    assert holder.label == "a label long enough to be allocated"


def test_consuming_parameters_get_their_own_reference(swift, swift_client, counter):
    before = strong_count(swift_client, counter)
    owner = swift.get_type("probe.Owner")(child=counter)
    assert strong_count(swift_client, counter) == before + 1
    # A setter consumes the new value and releases the old one.
    owner.child = counter
    assert strong_count(swift_client, counter) == before + 1
    assert owner.child.count == 7


def test_consuming_parameters_of_an_optional_and_of_a_protocol_type(swift, swift_client):
    kennel = swift["probe.Kennel"]()
    dog = kennel.dog()
    before = strong_count(swift_client, dog)
    kennel.stored = dog
    assert strong_count(swift_client, dog) == before + 1
    kennel.animal = dog
    assert strong_count(swift_client, dog) == before + 2
    assert (kennel.stored.tag, kennel.animal.tag) == (1, 1)
    # Storing nil releases what was there.
    kennel.stored = None
    assert kennel.stored is None and strong_count(swift_client, dog) == before + 1


def test_object_written_in_memory_gets_a_reference(swift, swift_client):
    kennel = swift["probe.Kennel"]()
    dog = kennel.dog()
    before = strong_count(swift_client, dog)
    offset, optional_dog = kennel.fields["empty"]
    swift.write(kennel + offset, optional_dog, dog)
    assert kennel.empty.tag == 1 and strong_count(swift_client, dog) == before + 1
    # A protocol type is the object and its witness table.
    with swift_client.safe_malloc(16) as storage:
        swift.write(storage, kennel.fields["animal"][1], dog)
        assert strong_count(swift_client, dog) == before + 2
        assert swift.read(storage, kennel.fields["animal"][1]).speak() == "woof 1"
        swift.destroy(storage, kennel.fields["animal"][1])
    assert strong_count(swift_client, dog) == before + 1


def test_struct_that_refers_to_something_given_to_a_consuming_parameter(swift):
    garden = swift["probe.Garden"]()
    named = swift["probe.makeNamed"](3)
    # The setter consumes a copy: the object keeps it once Hilda has released its own.
    garden.keeper = named
    del named
    gc.collect()
    assert garden.keeperName() == "a name long enough to be allocated 3"
    assert garden.keeper.label() == "a name long enough to be allocated 3#3"


def test_destroy_releases_what_a_value_in_memory_refers_to(swift, swift_client):
    holder = swift.function("$s5Resil10makeHolderyAA03ResC0VSiF")(5)
    base = holder.base
    before = strong_count(swift_client, base)
    with swift_client.safe_malloc(holder.metadata.stride) as storage:
        # The memory gets a copy with references of its own.
        swift.write(storage, holder.metadata, holder)
        assert strong_count(swift_client, base) == before + 1
        swift.destroy(storage, holder.metadata)
        assert strong_count(swift_client, base) == before


def test_held_copy_is_released_at_the_next_call(swift, swift_client):
    holder = swift.function("$s5Resil10makeHolderyAA03ResC0VSiF")(5)
    base = holder.base
    before = strong_count(swift_client, base)
    with swift_client.safe_malloc(holder.metadata.stride) as storage:
        storage.poke(holder.peek())
        copy = swift.copy(storage, holder.metadata)
        assert strong_count(swift_client, base) == before + 1
        assert str(copy) == str(holder)
        # What a value Hilda holds refers to is released once nothing refers to the value, at the next call.
        del copy
        gc.collect()
        assert str(holder).startswith("ResHolder(base: ")
        assert strong_count(swift_client, base) == before


def test_struct_methods(swift, swift_client):
    assert swift.function("$s5probe4PairV5total4plusS2i_tF").bind((3, 4))(10) == 17
    assert swift.function("$sSS9hasPrefixySbSSF").bind("hello")("he") is True
    with swift_client.safe_malloc(16) as storage:
        storage.poke(struct.pack("<dd", 3.0, 4.0))
        point = swift.value_at(storage, "5probe5PointV")
        assert swift.function("$s5probe5PointV7length2SdyF").bind(point)() == 25.0
        swift.function("$s5probe5PointV4move2dxySd_tF").bind(point)(1.0)
        assert point.py() == {"x": 4.0, "y": 4.0}
    # A value Hilda holds is given to the method as a copy, and what the method left of it is read back.
    held = swift["probe.Point"](x=3.0, y=4.0)
    held.move(dx=2.0)
    assert held.py() == {"x": 5.0, "y": 4.0}
    held.x = 7.0
    assert (held.x, held.length2()) == (7.0, 65.0)


def test_generic_struct(swift, swift_client):
    box = swift.value_at(swift_client.symbols["$s5probe9globalBoxAA0C0VySiGvp"], "5probe3BoxVySiG")
    assert box.type_name == "probe.Box<Swift.Int>"
    assert box.value == 99
    # Code written for Box<T> takes self by address, though a Box<Int> would fit in a register.
    assert swift.function("$s5probe3BoxV8describeSSyF").bind(box)() == "Box(99)"
    assert swift.function("$s5probe3BoxV3getxyF").bind(box)() == 99


def test_values_in_memory(swift, swift_client):
    assert (
        swift.read(swift_client.symbols["$s5probe12globalStringSSvp"], "SS")
        == "a global swift string that is long enough"
    )
    assert swift.read(swift_client.symbols["$s5probe9globalOptSSSgvp"], "SSSg") == "some"
    assert swift.value_at(swift_client.symbols["$s5probe11globalArraySaySiGvp"], "SaySiG").py() == [10, 20, 30]
    assert swift.value_at(swift_client.symbols["$s5probe10globalDictSDyS2SGvp"], "SDyS2SG").py() == {"k": "v"}
    any_value = swift.value_at(swift_client.symbols["$s5probe9globalAnyypvp"], "yp")
    assert str(any_value) == "Pair(a: 1, b: 2)"
    assert swift.function("$s5probe7anyDescySSypF")(any_value) == "any:Pair(a: 1, b: 2)"
    shape = swift.value_at(swift_client.symbols["$s5probe11globalShape5Resil0C0_pvp"], "5Resil5Shape_p")
    assert str(shape) == "Square(side: 3.0)"


def test_object_fields(counter):
    assert repr(counter).endswith("probe.Counter>") and counter.type_name == "probe.Counter"
    assert [metadata.name for metadata in counter.classes] == ["probe.Counter"]
    assert list(counter.fields) == ["count", "name", "opt"]
    assert (counter.count, counter["name"], counter.opt) == (7, "counter", None)
    counter.count = 100
    counter["name"] = "renamed to something longer than fifteen bytes"
    assert (counter.count, counter["name"]) == (100, "renamed to something longer than fifteen bytes")


def test_objc_runtime_lists_stored_properties_as_untyped_ivars(counter):
    ivars = {ivar.name: ivar.type_ for ivar in counter.objc_symbol.ivars}
    assert {"count", "name", "opt"} <= set(ivars)
    assert ivars["count"] == "unknown_type_t"


def test_object_methods(counter):
    assert counter.add(5) == 12
    assert counter.greet("hilda") == "hello hilda from counter, count=12"
    assert counter.mayThrow(4) == 8
    with pytest.raises(SwiftError, match=r"MyError\.bad\(-1\)"):
        counter.mayThrow(-1)
    assert counter.point(1.5).py() == {"x": 1.5, "y": 12.0}
    with pytest.raises(AttributeError, match=r"probe\.Counter has no member 'no_such_member'"):
        counter.no_such_member
    with pytest.raises(TypeError, match="no add takes these arguments"):
        counter.add(1, 2)


def test_overrides_and_inheritance(global_object):
    sub = global_object("$s5probe9globalSubAA7CounterCvp")
    assert [metadata.name for metadata in sub.classes] == ["probe.SubCounter", "probe.Counter"]
    before = sub.count
    # SubCounter.add adds twice; greet is inherited.
    assert sub.add(1) == before + 2
    assert sub.greet("s").startswith("hello s from ")


def test_resilient_class_goes_through_the_dispatch_thunk(global_object):
    derived = global_object("$s5probe9globalRes5Resil0C4BaseCvp")
    assert [metadata.name for metadata in derived.classes] == ["Resil.ResDerived", "Resil.ResBase"]
    assert (derived.value, derived.describe(), derived.twice()) == (5, "ResDerived(5)", 10)


def test_class_with_an_objc_superclass(global_object):
    backed = global_object("$s5probe10globalObjCAA0C7CBackedCvp")
    assert (backed.tag, backed.title, backed.swiftOnly(1)) == (42, "objc-backed", 43)
    assert backed.objc_call("visible").po() == "visible"


def test_an_object_always_comes_back_wrapped(swift):
    kennel = swift["probe.Kennel"]()
    # Whatever the declaration calls it: the class, an optional, a protocol type, AnyObject.
    for dog, tag in (
        (kennel.dog(), 1),
        (kennel.maybeDog(True), 2),
        (kennel.someAnimal(), 3),
        (kennel.anyObject(), 4),
        (kennel.stored, 7),
        (kennel.animal, 8),
    ):
        assert isinstance(dog, SwiftSymbol) and dog.tag == tag and dog.speak() == f"woof {tag}"
    assert kennel.maybeDog(False) is None and kennel.empty is None
    # An instance of an Objective-C class is a Symbol, as it is everywhere in Hilda.
    string = kennel.nsString()
    assert not isinstance(string, SwiftSymbol) and string.po() == "an objective-c string that is not tagged"
    # A collection of objects converts to the wrappers.
    assert [dog.tag for dog in kennel.dogs().py()] == [5, 6]
    named = kennel.named().py()
    assert list(named) == ["a"] and named["a"].tag == 9
    # And an object is taken for a protocol type.
    assert kennel.hear(kennel.dog()) == "woof 1"
    assert kennel.hear(kennel.someAnimal()) == "woof 3"
    assert kennel.tagOf(kennel.anyObject()) == 4
    with pytest.raises(TypeError, match="does not conform to"):
        kennel.hear(kennel)


def test_generic_throwing_method_of_a_framework_class(swift):
    encoder = swift["Foundation.JSONEncoder"]()
    assert isinstance(encoder, SwiftSymbol)
    # The method is called through the dispatch thunk of a resilient class, with a witness table for its constraint.
    data = encoder.encode(1234)
    assert isinstance(data, SwiftValue) and (data.type_name, data.count) == ("Foundation.Data", 4)
    assert swift["Swift.String.init(data:encoding:)"](data, struct.pack("<Q", 4)) == "1234"


def test_types(swift):
    counter_type = swift.get_type("probe.Counter")
    assert {name: (offset, type_.name) for name, (offset, type_) in counter_type.fields.items()} == {
        "count": (0x10, "Swift.Int"),
        "name": (0x18, "Swift.String"),
        "opt": (0x28, "Swift.Optional<Swift.Int>"),
    }
    # A type, an instance of it and a value of it say what they are made of the same way.
    assert counter_type().fields == counter_type.fields
    made = counter_type.make(3)
    assert (made.count, made["name"], counter_type.kind()) == (3, "made", "Counter")
    assert counter_type().count == 7
    point_type = swift.get_type("probe.Point")
    assert point_type(x=1.0, y=2.0).py() == {"x": 1.0, "y": 2.0}
    assert point_type(x=1.0, y=2.0).fields == point_type.fields
    assert [(name, offset) for name, (offset, _) in point_type.fields.items()] == [("x", 0), ("y", 8)]
    assert point_type.unit().py() == {"x": 1.0, "y": 1.0}
    assert swift.get_type("5probe3BoxVySiG").name == "probe.Box<Swift.Int>"
    with pytest.raises(SymbolAbsentError, match="no Swift class, struct or enum"):
        swift.get_type("probe.NoSuchType")


def test_initializer_of_a_generic_type(swift):
    box = swift["5probe3BoxVySiG"](value=5)
    assert isinstance(box, SwiftValue) and box.type_name == "probe.Box<Swift.Int>"
    assert (box.value, box.get(), box.describe()) == (5, 5, "Box(5)")
    text = "a string long enough to be allocated"
    assert swift["5probe3BoxVySSG"](value=text).describe() == f"Box({text})"


def test_enum_is_a_value_hilda_holds(swift):
    shape = swift["probe.makeShape"](2)
    assert isinstance(shape, SwiftValue) and shape.address is None
    assert (shape.case, shape.py(), str(shape)) == ("rect", "rect", "rect(2, 2)")
    assert [swift["probe.makeShape"](n).case for n in (0, 1)] == ["none", "circle"]
    # It is passed back as it is; so are its bytes.
    assert swift["probe.shapeDesc"](shape) == "rect(2, 2)"
    assert swift["probe.shapeDesc"](shape.peek()) == "rect(2, 2)"
    color = swift["probe.makeColor"](1)
    assert (color.case, swift["probe.colorName"](color)) == ("green", "green")


def test_case_of_an_enum_value(swift, swift_client):
    optional = swift.value_at(swift_client.symbols["$s5probe9globalOptSSSgvp"], "SSSg")
    assert optional.case == "some"
    assert swift.from_python([1], "SaySiG").case is None
    with swift_client.safe_malloc(32) as buffer:
        # Shape2 is two words of payload and a byte that says which case: circle, rect, none.
        for tag, name in enumerate(["circle", "rect", "none"]):
            swift_client.poke(buffer, bytes(16) + bytes([tag]))
            assert swift.value_at(buffer, "5probe6Shape2O").case == name
        # Int? is a word and a byte that is 1 for nil.
        swift_client.poke(buffer, bytes(8) + b"\x01")
        assert swift.enum_case(buffer, "SiSg") == "none"
        swift_client.poke(buffer, bytes(9))
        assert swift.enum_case(buffer, "SiSg") == "some"
    # The bytes of a value stand for where it is.
    assert swift.enum_case(bytes(8) + b"\x01", "SiSg") == "none"
    assert swift.enum_case(bytes(16) + b"\x01", "5probe6Shape2O") == "rect"


def test_optional_and_tuple_of_structs(swift):
    point = swift["probe.maybePoint"](True)
    assert isinstance(point, SwiftValue) and point.py() == {"x": 1.0, "y": 2.0}
    assert swift["probe.maybePoint"](False) is None
    count, point = swift["probe.countAndPoint"]()
    assert count == 3 and point.type_name == "probe.Point" and point.length2() == 41.0


def test_struct_that_refers_to_something(swift):
    named = swift["probe.makeNamed"](7)
    assert (named.id, named["name"]) == (7, "a name long enough to be allocated 7")
    assert named.label() == "a name long enough to be allocated 7#7"
    assert named.py() == {"name": "a name long enough to be allocated 7", "id": 7}
    # A setter is a call that changes the value Hilda holds.
    named["name"] = "another name, long enough to be allocated too"
    named.id = 9
    assert named.py() == {"name": "another name, long enough to be allocated too", "id": 9}
    # What it is made of makes another one like it.
    assert swift["probe.Named"](name=named["name"], id=named.id).py() == named.py()
    assert named.label() == "another name, long enough to be allocated too#9"


def test_struct_stored_in_an_object_is_the_one_of_the_program(swift):
    garden = swift["probe.Garden"]()
    spot = garden.spot
    assert spot.address == garden + garden.fields["spot"][0] and repr(spot).startswith("<SwiftValue probe.Point at 0x")
    spot.x = 5.0
    garden.spot.y = 6.0
    assert (garden.spotX(), garden.spot.py()) == (5.0, {"x": 5.0, "y": 6.0})
    garden.keeper["name"] = "a new keeper, with a name that is allocated"
    assert garden.keeperName() == "a new keeper, with a name that is allocated"
    # A value can be stored as a whole.
    garden.spot = swift["probe.Point"](x=8.0, y=9.0)
    assert garden.spotX() == 8.0


def test_members_of_a_value_passed_by_address(swift):
    point = swift.function("Resil.makeRes")(4)
    assert isinstance(point, SwiftValue)
    # Stored properties, a method, and a mutating method.
    assert (point.x, point.y, point.sum()) == (4, 5, 9)
    point.bump()
    assert (point.x, point.y) == (5, 6)
    point.x = 50
    assert point.sum() == 56
    assert {"x", "y", "sum", "bump"} <= set(dir(point))
    with pytest.raises(AttributeError, match="no member 'nothing'"):
        point.nothing


def test_computed_properties_of_a_framework_value(swift):
    url = swift.function("Foundation.URL.init(fileURLWithPath:)")("/tmp/some/file.txt")
    assert (url.path, url.lastPathComponent, url.pathExtension) == ("/tmp/some/file.txt", "file.txt", "txt")
    assert str(url.deletingLastPathComponent()) == "file:///tmp/some/"
    assert str(url.appendingPathComponent("x.bin")) == "file:///tmp/some/file.txt/x.bin"
    assert url.description == url["description"] == "file:///tmp/some/file.txt"


def test_members_of_a_value_a_static_method_returned(swift):
    point = swift.get_type("Point").unit()
    assert isinstance(point, SwiftValue) and (point.x, point.length2()) == (1.0, 2.0)
    with pytest.raises(AttributeError):
        point.nothing


def test_members_of_a_generic_value(swift, swift_client):
    box = swift.value_at(swift_client.symbols["$s5probe9globalBoxAA0C0VySiGvp"], "5probe3BoxVySiG")
    assert (box.get(), box.describe(), box["value"]) == (99, "Box(99)", 99)
    array = swift.value_at(swift_client.symbols["$s5probe11globalArraySaySiGvp"], "SaySiG")
    assert array.count == 3


def test_optional_result_passed_by_address(swift):
    url_type = swift.get_type("Foundation.URL")
    url = url_type(string="https://example.com/a/b?q=1")
    # The optional is unwrapped: the value, or None.
    assert isinstance(url, SwiftValue) and url.type_name == "Foundation.URL"
    assert (url.host, url.query) == ("example.com", "q=1")
    assert url_type(string="") is None


def test_a_member_named_like_an_attribute_of_hilda(swift, capsys):
    clash = swift["probe.Clash"]()
    assert clash.plain == clash["plain"] == 1
    # The attribute is what the name gives, and the member is reached by subscript.
    assert isinstance(clash.fields, dict) and clash["fields"] == 11
    assert clash["name"] == "swift name" and clash["id"] == 7
    assert clash["show"]() == "swift show"
    # Setting goes the same way as reading.
    with pytest.raises(AttributeError):
        clash.fields = 5
    assert clash["fields"] == 11
    clash["fields"] = 5
    clash["name"] = "renamed"
    clash.plain = 2
    assert (clash["fields"], clash["name"], clash.plain) == (5, "renamed", 2)
    # show() says which members are hidden.
    clash.show()
    shown = capsys.readouterr().out
    assert "var fields: Swift.Int = 5  // 0x" in shown and ", as ['fields']" in shown
    assert ", as ['name']" in shown and ", as ['show']" in shown and ", as ['plain']" not in shown
    assert "an attribute of Hilda's has that name" in shown
    # Only what the subscript gives is marked: clash['name'] is not the static property.
    lines = {line.split("  //")[0].strip(): line for line in shown.splitlines()}
    assert lines["probe.Clash.name.getter : Swift.String"].endswith(", as ['name']")
    assert "as [" not in lines["static probe.Clash.name.getter : Swift.String"]
    # The static members of a type follow the same rule.
    clash_type = swift["probe.Clash"]
    assert clash_type.name == "probe.Clash" and clash_type["name"] == "static name"
    clash_type.show()
    lines = {line.split("  //")[0].strip(): line for line in capsys.readouterr().out.splitlines()}
    assert lines["static probe.Clash.name.getter : Swift.String"].endswith(", as ['name']")
    assert "as [" not in lines["probe.Clash.name.getter : Swift.String"]
    assert "as [" not in lines["var name: Swift.String"] and "as [" not in lines["var fields: Swift.Int"]


def test_member_of_a_value_named_like_an_attribute_of_hilda(swift, capsys):
    contact = swift["probe.makeContact"]()
    # value and description are not names Hilda uses.
    assert (contact.value, contact.description) == (5, "a contact")
    # address is: Hilda holds this value, so it has none.
    assert contact.address is None and contact["address"] == "1 Main St"
    # Setting goes the same way as reading.
    with pytest.raises(AttributeError):
        contact.address = "3 Back St"
    assert contact["address"] == "1 Main St"
    contact["address"] = "2 Side St"
    contact.value = 6
    assert contact.summary() == "2 Side St/6/a contact"
    contact.show()
    shown = capsys.readouterr().out
    assert shown.startswith("struct probe.Contact {  // held by Hilda")
    assert "var address: Swift.String = 2 Side St  // 0x0, as ['address']" in shown
    assert "var value: Swift.Int = 6  // 0x10\n" in shown and "probe.Contact.summary() -> Swift.String" in shown


def test_what_a_call_changes_in_a_held_value_is_read_back(swift):
    # An inout parameter.
    point = swift["probe.Point"](x=1.0, y=2.0)
    swift["probe.growPoint"](point)
    assert point.py() == {"x": 2.0, "y": 2.0}
    # A mutating method of a struct passed by address.
    resilient = swift["Resil.ResPoint"].origin()
    assert resilient.address is None
    resilient.bump()
    assert (resilient.x, resilient.y, resilient.sum()) == (1, 1, 2)
    # A part of a held value: what the setter left of the part is put back in the whole value.
    nested = swift.function("$s5probe6nestedyAA6NestedVADF")((1, (2, 3), 4))
    nested.inner.big = 9
    assert nested.py() == {"flag": 2, "inner": {"small": 3, "big": 9}, "tail": 5}


def test_mutating_method_of_a_held_value(swift):
    # The name of a method does not say whether it is mutating: both kinds are called the same way.
    point = swift["probe.Point"](x=3.0, y=4.0)
    assert point.address is None
    point.move(dx=2.0)
    assert point.py() == {"x": 5.0, "y": 4.0}
    # A method that is not mutating leaves the value as it is.
    assert point.length2() == 41.0
    assert point.py() == {"x": 5.0, "y": 4.0}
    # A tuple is nothing a method could change: a mutating method is given a temporary.
    move = swift.function("$s5probe5PointV4move2dxySd_tF")
    assert move.bind((3.0, 4.0))(1.0) is None
    assert move.bind(point.peek())(1.0) is None
    assert point.py() == {"x": 5.0, "y": 4.0}


def test_mutating_method_of_a_value_at_an_address(swift, swift_client):
    with swift_client.safe_malloc(16) as storage:
        storage.poke(struct.pack("<dd", 3.0, 4.0))
        point = swift.value_at(storage, "5probe5PointV")
        point.move(dx=1.0)
        assert struct.unpack("<dd", storage.peek(16)) == (4.0, 4.0)
        assert point.length2() == 32.0
        assert struct.unpack("<dd", storage.peek(16)) == (4.0, 4.0)
        # The address alone stands for the value as well.
        swift.function("$s5probe5PointV4move2dxySd_tF").bind(int(storage))(1.0)
        assert struct.unpack("<dd", storage.peek(16)) == (5.0, 4.0)
    # A struct that is stored in an object.
    garden = swift["probe.Garden"]()
    garden.spot.move(dx=4.0)
    assert (garden.spotX(), garden.spot.length2(), garden.spotX()) == (5.0, 29.0, 5.0)


def test_mutating_method_of_a_part_of_a_held_value(swift):
    segment = swift["probe.makeSegment"]()
    assert segment.address is None and segment.end.address is None
    segment.end.move(dx=2.0)
    moved = {"start": {"x": 0.0, "y": 0.0}, "end": {"x": 5.0, "y": 4.0}}
    assert segment.py() == moved
    assert (segment.end.length2(), segment.width()) == (41.0, 5.0)
    assert segment.py() == moved


def test_mutating_method_of_an_enum(swift):
    light = swift["probe.makeLight"](3)
    assert light.address is None
    assert (light.level(), light.case, light.level()) == (3, "on", 3)
    light.toggle()
    assert (light.case, light.level()) == ("off", 0)
    light.toggle()
    assert (light.case, light.level()) == ("on", 1)


def test_mutating_method_of_a_resilient_struct(swift, swift_client):
    # It is passed by address, held or not.
    held = swift["Resil.makeRes"](4)
    assert held.address is None
    held.bump()
    assert held.py() == {"x": 5, "y": 6}
    assert (held.sum(), held.py()) == (11, {"x": 5, "y": 6})
    with swift_client.safe_malloc(16) as storage:
        storage.poke(struct.pack("<qq", 1, 2))
        located = swift.value_at(storage, "5Resil8ResPointV")
        located.bump()
        assert struct.unpack("<qq", storage.peek(16)) == (2, 3)
        assert located.sum() == 5
        assert struct.unpack("<qq", storage.peek(16)) == (2, 3)


def test_mutating_method_that_throws_leaves_what_it_changed(swift):
    point = swift["probe.Point"](x=1.0, y=2.0)
    point.moveOrThrow(dx=1.0)
    assert point.x == 2.0
    with pytest.raises(SwiftError, match="worse"):
        point.moveOrThrow(dx=-0.5)
    assert point.py() == {"x": 1.5, "y": 2.0}
    # A struct passed by address.
    resilient = swift["Resil.makeRes"](4)
    with pytest.raises(SwiftError, match="ResError"):
        resilient.bumpOrThrow()
    assert resilient.py() == {"x": 5, "y": 6}


def test_call_on_a_held_value_is_one_evaluation(swift, calls):
    point = swift["probe.Point"](x=1.0, y=2.0)
    resilient = swift["Resil.makeRes"](4)
    shape = swift["probe.makeShape"](2)
    grow = swift["probe.growPoint"]
    on_held = [
        lambda: point.move(dx=1.0),
        lambda: point.moveOrThrow(dx=1.0),
        lambda: point.length2(),
        lambda: resilient.bump(),
        lambda: resilient.sum(),
        lambda: grow(point),
        lambda: shape.case,
    ]
    for call in on_held:
        # What is found once, such as the functions of the type, is found by the first call.
        call()
        before = len(calls.evaluations)
        call()
        assert len(calls.evaluations) == before + 1

    # The copy the call is given is in the expression, and so is what the call left of it.
    assert calls.pokes == [] and calls.evaluated("calloc") == []
    assert (point.py(), resilient.py()) == ({"x": 7.0, "y": 2.0}, {"x": 6, "y": 7})


def test_held_value_too_long_for_the_expression_goes_through_memory(swift, calls):
    grid = swift["probe.makeGrid"]()
    assert grid.address is None and grid.metadata.size > MAX_INLINE_BUFFER
    grid.fill(3)
    assert (grid.r0.a, grid.r8.h, grid.corners()) == (3, 3, 6)
    with pytest.raises(SwiftError, match="worse"):
        grid.fillOrThrow(4)
    assert grid.corners() == 8
    # An inout parameter.
    swift["probe.fillGrid"](grid, 5)
    assert grid.corners() == 10
    # Each call was given a copy in memory that LLDB allocates, which takes no evaluation.
    assert {size for _, size in calls.pokes} == {grid.metadata.size} and calls.evaluated("calloc") == []
    before = len(calls.evaluations)
    grid.fill(6)
    assert len(calls.evaluations) == before + 1 and grid.corners() == 12


def test_values_that_are_gone_are_released_in_one_evaluation(swift, calls):
    arrays = [swift.from_python([index], "SaySiG") for index in range(3)]
    assert swift["probe.addInts"](1, 2) == 3
    del arrays
    gc.collect()
    calls.evaluations.clear()
    assert swift["probe.addInts"](1, 2) == 3
    # The three releases, then the call.
    released, _ = calls.evaluations
    assert released.count(f"0x{swift.metadata('SaySiG'):x}") == 3


def test_value_that_cannot_be_moved_is_held_where_it_was_returned(swift, counter, calls):
    # A weak reference is registered by its address.
    watcher = swift["probe.makeWatcher"](counter, 3)
    assert isinstance(watcher, SwiftValue) and watcher.address is not None
    assert repr(watcher) == f"<SwiftValue probe.Watcher held at 0x{int(watcher):x}>"
    assert watcher.id == 3
    block = int(watcher)
    assert swift.client.symbols.malloc_size(block) >= watcher.metadata.size
    # The block goes with the value, at the next call.
    del watcher
    gc.collect()
    calls.evaluations.clear()
    assert swift["probe.addInts"](1, 2) == 3
    (released,) = calls.evaluated("free")
    assert f"0x{block:x}" in released


def test_py_of_a_struct_does_not_depend_on_how_it_is_passed(swift, swift_client):
    # A struct passed by address, and one that refers to an object and to a string.
    assert swift["Resil.ResPoint"].origin().py() == {"x": 0, "y": 0}
    holder = swift.function("$s5Resil10makeHolderyAA03ResC0VSiF")(5)
    converted = holder.py()
    assert list(converted) == ["base", "label"] and converted["label"] == "a label long enough to be allocated"
    assert isinstance(converted["base"], SwiftSymbol) and converted["base"].value == 5
    # A value that has no Objective-C counterpart, and is neither a struct nor an enum.
    any_value = swift.value_at(swift_client.symbols["$s5probe9globalAnyypvp"], "yp")
    with pytest.raises(TypeError, match=r"Any has no Python equivalent$"):
        any_value.py()


def test_py_of_a_type_with_an_objective_c_counterpart_goes_through_it(swift, calls):
    # The stored properties of these are how they are made, and not what they mean.
    date = swift["Foundation.Date"](timeIntervalSince1970=86400.0)
    assert isinstance(date, SwiftValue) and date.py() == datetime(1970, 1, 2, tzinfo=timezone.utc)
    data = swift.get_type("Foundation.JSONEncoder")().encode(1234)
    assert isinstance(data, SwiftValue) and data.py() == b"1234"
    # The runtime is asked once whether a type has a counterpart.
    asked = len(calls.results("swift_conformsToProtocol"))
    assert (date.py().year, data.py()) == (1970, b"1234")
    assert len(calls.results("swift_conformsToProtocol")) == asked
    # A counterpart Hilda does not convert.
    url = swift["Foundation.URL"](fileURLWithPath="/no/such/file/for/hilda")
    with pytest.raises(TypeError, match=r"Foundation\.URL has no Python equivalent: in Objective-C it is a NSURL"):
        url.py()


def test_py_of_a_type_without_an_objective_c_counterpart(swift):
    point = swift["probe.Point"](x=1.0, y=2.0)
    assert not swift.is_bridged(point.metadata) and point.py() == {"x": 1.0, "y": 2.0}
    resilient = swift["Resil.makeRes"](4)
    assert not swift.is_bridged(resilient.metadata) and resilient.py() == {"x": 4, "y": 5}
    assert swift["probe.makeSegment"]().py() == {"start": {"x": 0.0, "y": 0.0}, "end": {"x": 3.0, "y": 4.0}}
    # An enum is the name of its case, with a payload or without.
    assert [swift["probe.makeLight"](level).py() for level in (0, 2)] == ["off", "on"]
    assert swift["probe.makeColor"](2).py() == "blue"


def test_py_releases_the_objective_c_counterpart(swift, calls):
    array = swift.function("$s5probe9makeArrayySaySiGSiF")(4)
    assert array.py() == [0, 1, 2, 3]
    assert len(calls.results("swift_unknownObjectRelease")) == 1


def test_any_and_protocol_types_take_a_value_of_another_type(swift, counter):
    point = swift["probe.Point"](x=1.0, y=2.0)
    assert swift["probe.anyDesc"](point) == "any:Point(x: 1.0, y: 2.0)"
    assert swift["probe.anyDesc"](counter) == "any:probe.Counter"
    square = swift["Resil.Square"](side=2.0)
    assert swift["Resil.shapeArea"](square) == 4.0
    with pytest.raises(TypeError, match=r"a probe\.Point cannot be a Resil\.Shape"):
        swift["Resil.shapeArea"](point)
    # The box can be made beforehand.
    boxed = swift.cast(point, "yp")
    assert (boxed.type_name, str(boxed), swift["probe.anyDesc"](boxed)) == (
        "Any",
        "Point(x: 1.0, y: 2.0)",
        "any:Point(x: 1.0, y: 2.0)",
    )


def test_function_values(swift, counter):
    # A function value is the code and its context.
    adder = swift["probe.makeAdder"](10)
    assert isinstance(adder, tuple) and len(adder) == 2
    assert swift["probe.applyTwice"](adder, 1) == 21
    assert counter.apply(adder) == 17


def test_bind_and_generic_are_refused_where_they_do_not_apply(swift, counter):
    add = swift["probe.addInts"]
    with pytest.raises(TypeError, match="is not a member of a type"):
        add.bind(counter)(1, 2)
    with pytest.raises(TypeError, match="has no generic parameters"):
        add.generic("Si")(1, 2)
    with pytest.raises(TypeError, match="has no generic parameters"):
        counter.add.generic("Si")(1)


def test_static_members_are_those_of_the_type(swift, counter):
    counter_type, sub_type = swift["probe.Counter"], swift["probe.SubCounter"]
    # An instance gives the members of an instance only.
    for name in ("kind", "make", "limit"):
        with pytest.raises(AttributeError, match=f"no member '{name}'"):
            counter.member(name)
    with pytest.raises(AttributeError, match="no member 'unit'"):
        swift["probe.Point"](x=1.0, y=2.0).unit
    # A class gives what it inherits as well, and a class method is called on the class that was asked.
    assert (counter_type.typeName(), sub_type.typeName(), sub_type.kind()) == ("Counter", "SubCounter", "Counter")
    assert sub_type.make(3).count == 3
    with pytest.raises(AttributeError, match="no static member 'count'"):
        counter_type.count


def test_static_properties_are_set_through_the_type(swift):
    counter_type, sub_type = swift["probe.Counter"], swift["probe.SubCounter"]
    assert sub_type.limit == 10
    sub_type.limit = 5
    assert counter_type.limit == 5
    counter_type["limit"] = 10
    assert sub_type["limit"] == 10
    settings = swift["probe.Settings"]
    assert (settings.volume, settings.title) == (3, "settings")
    settings.volume = 7
    assert settings.volume == 7
    settings["volume"] = 3
    with pytest.raises(AttributeError, match="no settable static member 'title'"):
        settings.title = "other"


def test_assigning_a_name_that_is_no_member_is_refused(swift, counter):
    with pytest.raises(AttributeError, match=r"probe\.Counter has no settable member 'cuont'"):
        counter.cuont = 5
    with pytest.raises(AttributeError, match=r"probe\.Point has no settable member 'z'"):
        swift["probe.Point"](x=1.0, y=2.0).z = 3.0
    with pytest.raises(AttributeError, match=r"probe\.Point has no settable static member 'z'"):
        swift["probe.Point"].z = 3.0
    assert "cuont" not in vars(counter) and "z" not in vars(swift["probe.Point"])
    # An attribute of Hilda's is set as one.
    counter.item_size = 4
    assert vars(counter)["item_size"] == 4


def test_dir_lists_the_members_a_name_gives(swift, counter):
    names = set(dir(counter))
    assert {"count", "greet", "add", "peek", "fields"} <= names and not {"init", "kind", "make", "limit"} & names
    point = swift["probe.Point"](x=1.0, y=2.0)
    assert {"x", "y", "length2", "move", "py"} <= set(dir(point)) and "unit" not in dir(point)
    point_type = swift["probe.Point"]
    assert {"unit", "fields"} <= set(dir(point_type)) and not {"x", "length2", "init"} & set(dir(point_type))
    assert {"kind", "make", "limit", "typeName"} <= set(dir(swift["probe.SubCounter"]))


def test_stored_property_of_a_type_that_cannot_be_read(swift, swift_client, counter, monkeypatch, capsys):
    held = swift["probe.Point"](x=1.0, y=2.0)
    located = swift.value_at(swift_client.symbols["$s5probe11globalPointAA0C0Vvp"], "5probe5PointV")
    monkeypatch.setattr(Metadata, "field_type", lambda self, field: None)
    # An instance and a value that is in the process give where the stored property is.
    name = counter["name"]
    assert type(name) is Symbol and name == counter + 0x18
    assert name.peek_swift_str() == "counter"
    y = located.y
    assert type(y) is Symbol and y == located.address + 8
    # A value Hilda holds is nowhere.
    with pytest.raises(AttributeError, match=r"the type of probe\.Point\.y is unknown"):
        held.y
    assert "y" in dir(located) and "y" not in dir(held)
    counter.show()
    assert "    var count: ?  // 0x10\n" in capsys.readouterr().out


def test_show_a_value(swift, swift_client, capsys):
    swift["probe.makeShape"](2).show()
    assert capsys.readouterr().out.startswith("enum probe.Shape2 {  // held by Hilda\n    case rect\n")
    swift["probe.maybePoint"](True).show()
    assert capsys.readouterr().out.startswith(
        "struct probe.Point {  // held by Hilda\n    var x: Swift.Double = 1.0  // 0x0\n"
    )
    # A type that is neither a struct nor an enum.
    any_value = swift.value_at(swift_client.symbols["$s5probe9globalAnyypvp"], "yp")
    any_value.show()
    assert capsys.readouterr().out == f"type Any {{  // at 0x{int(any_value):x}\n}}\n"


def test_int_of_a_value_is_its_address(swift, swift_client):
    address = swift_client.symbols["$s5probe11globalPointAA0C0Vvp"]
    assert int(swift.value_at(address, "5probe5PointV")) == address
    with pytest.raises(TypeError, match=r"Hilda holds this probe\.Point"):
        int(swift["probe.Point"](x=1.0, y=2.0))


def test_result_is_released_once_it_is_dropped(swift, swift_client):
    dog = swift["probe.Kennel"]().dog()
    before = strong_count(swift_client, dog)
    leash = swift["probe.makeLeash"](dog, 3)
    assert isinstance(leash, SwiftValue) and leash.length == 3
    assert strong_count(swift_client, dog) == before + 1
    # What the value refers to is released at the next call.
    del leash
    gc.collect()
    assert swift["probe.addInts"](1, 2) == 3
    assert strong_count(swift_client, dog) == before


def test_property_without_a_setter_is_written_in_memory(swift, swift_client):
    kennel = swift["probe.Kennel"]()
    collar = swift["probe.Collar"](dog=kennel.dog(), size=2)
    assert not swift.functions("probe.Collar.size.setter")
    collar.size = 5
    assert collar.size == 5
    # The memory gets a reference of its own to an object.
    dog = kennel.maybeDog(True)
    before = strong_count(swift_client, dog)
    collar.dog = dog
    assert collar.dog.tag == 2 and strong_count(swift_client, dog) == before + 1


def test_bind_and_generic_of_a_function_and_of_a_group(swift):
    labeler, other = swift["probe.Labeler"](prefix="a"), swift["probe.Labeler"](prefix="b")
    # A function: the instance and the types are given in any order.
    label = swift["probe.Labeler.label"]
    assert isinstance(label, SwiftFunction)
    assert label.bind(labeler)(1) == "a:1 as Int"
    assert label.bind(labeler).generic("Sf")(1.5) == label.generic("Sf").bind(labeler)(1.5) == "a:1.5 as Float"
    assert label.bind(labeler).bind(other)(1) == "b:1 as Int"
    # The overloads of a name, and a method of an instance.
    pick = swift["probe.Labeler.pick"]
    assert isinstance(pick, SwiftMethodGroup)
    assert (pick.bind(labeler)(1), pick.bind(other)("s")) == ("a Int 1", "b String s")
    assert (labeler.pick(1), labeler.pick.bind(other)(1)) == ("a Int 1", "b Int 1")
    assert labeler.label.generic("Sf")(1.5) == labeler.label.generic("Sf").bind(other).bind(labeler)(1.5)
    assert labeler.label.generic("Sf")(1.5) == "a:1.5 as Float"


def test_reload_forgets_what_was_read(swift, counter, calls):
    function = swift["probe.addInts"]
    date = swift["Foundation.Date"](timeIntervalSince1970=0.0)
    assert swift["probe.addInts"] is function and swift.is_bridged(date.metadata)
    asked = len(calls.results("swift_conformsToProtocol"))
    swift.reload()
    assert swift["probe.addInts"] is not function and swift["probe.addInts"](1, 2) == 3
    assert swift.is_bridged(date.metadata) and len(calls.results("swift_conformsToProtocol")) == asked + 1
    # What was told is kept.
    assert swift["Resil.takeFrozen"]((1, 2)) == 102
    # An instance forgets what it read about its class when it is asked to.
    fields = counter.fields
    assert counter.fields is fields
    counter.reload()
    assert counter.fields is not fields and counter.fields == fields


class FakeFunction:
    """Stands for a SwiftFunction in a group: it takes any one argument, and raises what it is told to."""

    labels = ("_",)
    demangled = "fake(_:)"

    def __init__(self, error=None) -> None:
        self.error = error
        self.calls = 0

    def arguments(self, args, labelled):
        return list(args)

    def fit(self, args) -> int:
        return 1

    def invoke(self, args, labelled, instance, generics):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return "called"


def test_group_moves_on_only_from_arguments_that_do_not_fit():
    refusing, taking = FakeFunction(ArgumentError("not this one")), FakeFunction()
    assert SwiftMethodGroup("fake", [refusing, taking], None)(1) == "called"
    assert (refusing.calls, taking.calls) == (1, 1)
    # Any other error may come from a function that already ran: nothing else is called.
    failing, never = FakeFunction(TypeError("something else")), FakeFunction()
    with pytest.raises(TypeError, match="something else"):
        SwiftMethodGroup("fake", [failing, never], None)(1)
    assert (failing.calls, never.calls) == (1, 0)


def test_result_by_address_comes_back_with_the_call(swift, calls):
    make = swift["Resil.makeResOrThrow"]
    assert make(3).py() == {"x": 3, "y": 3}
    before = len(calls.evaluations)
    assert make(4).py() == {"x": 4, "y": 4}
    assert len(calls.evaluations) == before + 1
    with pytest.raises(SwiftError, match="ResError"):
        make(-1)
    # It is written in the expression: nothing is allocated for it, so nothing is left when the function throws.
    assert calls.evaluated("calloc") == []


def test_a_running_process_is_stopped_for_as_long_as_it_takes(swift, swift_client):
    swift_client.cont()
    try:
        wait_for_state(swift_client, lldb.eStateRunning)
        assert swift["probe.addInts"](3, 4) == 7
        # What only asks the runtime something goes on as well, and the next call finds the process running.
        swift.reload()
        for ask in (lambda: swift.metadata("Sd"), lambda: swift.conformance("Si", "$sSHMp")):
            assert ask() != 0
            assert swift_client.process.GetState() == lldb.eStateRunning
        swift.reload()
        point = swift.value_at(swift_client.symbols["$s5probe11globalPointAA0C0Vvp"], "5probe5PointV")
        assert (point.y, point.py()["y"], str(point).startswith("Point(x: ")) == (4.0, 4.0, True)
        assert list(swift["probe.Big"].fields) == ["a", "b", "c", "d", "e"]
        made = swift["probe.Counter"](start=1, name="made while running")
        assert made.greet("me") == "hello me from made while running, count=1"
        # The process goes on afterwards.
        assert swift_client.process.GetState() == lldb.eStateRunning
    finally:
        swift_client.stop()

    assert swift["probe.addInts"](3, 4) == 7
