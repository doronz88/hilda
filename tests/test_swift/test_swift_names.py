"""
Finding Swift declarations by the names Swift gives them, and asking a type what it is made of.
"""

import pytest

from hilda.exceptions import SymbolAbsentError
from hilda.swift import SwiftFunction, SwiftMethodGroup, SwiftSymbol, abi


def test_global_function_by_name(swift):
    assert swift.function("probe.addInts")(3, 4) == 7
    # The module may be left out for a function of the program, and labels pick an overload.
    assert swift.function("addInts")(3, 4) == 7
    assert swift.function("probe.scale(_:by:)")((1.5, 2.0), 2.0).py() == {"x": 3.0, "y": 4.0}
    assert swift.function("throwing")(3) == "ok 3"
    assert swift.function("probe.describe")(77) == "value=77 type=Int"
    assert swift.function("Resil.takeFrozen")((1, 2)) == 102


def test_name_of_a_function(swift):
    function = swift.function("$s5probe5scale_2byAA5PointVAE_SdtF")
    assert isinstance(function, SwiftFunction)
    assert (function.path, function.labels) == (("probe", "scale"), ("_", "by"))
    assert function.decl_name == "probe.scale(_:by:)"
    assert swift.function("probe.scale") is function


def test_member_by_name(swift):
    counter = swift.function("probe.Counter.make")(3)
    assert isinstance(counter, SwiftSymbol)
    assert swift.function("Counter.greet").bind(counter)("me") == "hello me from made, count=3"
    assert [function.decl_name for function in swift.functions("probe.Counter.greet")] == ["probe.Counter.greet(_:)"]
    # An accessor of a property.
    assert swift.function("probe.Counter.count.getter").bind(counter)() == 3
    swift.function("probe.Counter.count.setter").bind(counter)(8)
    assert counter.count == 8


def test_overloads_by_name(swift):
    # A class has an allocating and a non-allocating symbol for each initializer: only the first is listed.
    names = [function.decl_name for function in swift.functions("probe.Counter.init")]
    assert sorted(names) == ["probe.Counter.init()", "probe.Counter.init(start:name:)"]
    initializers = swift.function("probe.Counter.init")
    assert isinstance(initializers, SwiftMethodGroup)
    assert initializers(start=5, name="x").count == 5
    assert initializers().count == 7
    assert swift.function("probe.Counter.init(start:name:)")(9, "y")["name"] == "y"


def test_member_an_extension_of_another_image_adds(swift):
    # Swift.String.init(contentsOf:encoding:) is declared by Foundation.
    function = swift.function("Swift.String.init(contentsOf:encoding:)")
    assert function.signature.module == "Foundation"
    assert swift.function("Swift.String.hasPrefix").bind("hello")("he") is True


def test_extension_images_apply_when_they_change(swift, monkeypatch):
    name = "Swift.String.init(contentsOf:encoding:)"
    monkeypatch.setattr(swift, "extension_images", [])
    with pytest.raises(SymbolAbsentError):
        swift.function(name)
    with pytest.raises(SymbolAbsentError):
        swift[name]
    # The type was looked at without Foundation: adding it is enough to look again.
    swift.extension_images.append("Foundation")
    assert swift.function(name).signature.module == "Foundation"
    assert swift[name].signature.module == "Foundation"


def test_resilience_applies_when_it_is_told_otherwise(swift):
    take = swift.function("Resil.takeFrozen")
    assert take((1, 2)) == 102
    # Without being told, a struct of a library built with library evolution is taken to be passed by address.
    swift.resilience.fixed.remove("Resil.FrozenPoint")
    try:
        with pytest.raises(TypeError, match=r"Resil\.FrozenPoint is passed by address"):
            take((1, 2))
    finally:
        swift.resilience.fixed.add("Resil.FrozenPoint")
    assert take((1, 2)) == 102


def test_argument_labels_are_optional(swift):
    # One function: by position, by label, or both.
    scale = swift["probe.scale"]
    assert scale((1.5, 2.0), 2.0).py() == scale((1.5, 2.0), by=2.0).py() == {"x": 3.0, "y": 4.0}
    with pytest.raises(TypeError, match="does not take the arguments times"):
        scale((1.5, 2.0), times=2.0)
    make = swift["probe.Counter.init(start:name:)"]
    assert make(5, "x").count == make(start=5, name="x").count == make(name="x", start=5).count == 5
    # Several functions: the labels, or the number of arguments, say which.
    counter_type = swift["probe.Counter"]
    assert counter_type(5, "x").count == counter_type(5, name="x").count == 5
    assert counter_type().count == 7
    with pytest.raises(TypeError, match="no init takes these arguments"):
        counter_type(5)
    pair = swift["probe.Pair"](a=1, b=2)
    assert pair.total(3) == pair.total(plus=3) == 6


def test_overload_by_the_type_of_the_argument(swift):
    pick = swift["probe.pick"]
    assert isinstance(pick, SwiftMethodGroup)
    assert pick(1) == "Int 1"
    assert pick(1.5) == "Double 1.5"
    assert pick("s") == "String s"
    assert pick(True) == "Bool true"
    assert pick([1, 2]) == "[Int] [1, 2]"
    assert pick(None) == "Int32? nil"
    # A struct, as the tuple of its fields or as what a call returned; and an object.
    assert pick((1.0, 2.0)) == "Point 1.0 2.0"
    assert pick(swift["probe.Point"](x=3.0, y=4.0)) == "Point 3.0 4.0"
    assert pick(swift["probe.Counter"](start=5, name="x")) == "Counter 5"
    # A tagged value says its type.
    assert pick(abi.Int32(7)) == "Int32? Optional(7)"
    # A label picks the function that has it; without one, the function that has none.
    assert pick(named="s") == "named s"
    with pytest.raises(TypeError, match=r"no probe\.pick takes these arguments"):
        pick(1, 2)


def test_overload_by_label_only(swift):
    by_label = swift["probe.byLabel"]
    assert by_label(path="a") == "path a"
    assert by_label(name="a") == "name a"
    # Only one of them takes an Int.
    assert by_label(3) == "count 3"
    # Two of them take a String: nothing but the label tells them apart.
    with pytest.raises(TypeError, match=r"several probe\.byLabel take these arguments") as error:
        by_label("a")
    assert "path" in str(error.value) and "name" in str(error.value) and "count" not in str(error.value)


def test_an_argument_of_another_type_is_refused(swift):
    add = swift["probe.addInts"]
    assert add(3, 4) == 7
    assert add(True, 4) == 5
    for wrong in ("3", 3.5, [3], None):
        with pytest.raises(TypeError, match=r"takes a Swift\.Int as argument 1"):
            add(wrong, 4)
    with pytest.raises(TypeError, match=r"takes a Swift\.String as argument 1"):
        swift["probe.Counter.greet"].bind(swift["probe.Counter"]())(5)


def test_a_keyword_is_always_a_label(swift):
    # Labels are labels whatever they are called, also when Python or Hilda has a use for the name.
    options = swift["probe.Options"]()
    assert options.take(mutating=True, generics=2) == "mutating=true generics=2"
    assert options.take(True, 2) == "mutating=true generics=2"
    assert options.labelled(self=3) == "self=3"
    assert swift["probe.Options.labelled"].bind(options)(self=4) == "self=4"
    # A mutating method that has a label of that name.
    tally = swift.value_at(swift.client.symbols["$s5probe11globalTallyAA0C0Vvp"], "5probe5TallyV")
    before = tally.total
    tally.add(mutating=5)
    assert tally.total == before + 5


def test_absent_names(swift):
    with pytest.raises(SymbolAbsentError):
        swift.function("probe.noSuchFunction")
    with pytest.raises(SymbolAbsentError):
        swift.get_type("probe.NoSuchType")
    with pytest.raises(SymbolAbsentError):
        swift.types("NoSuchImage")


def test_subscript(swift, swift_client):
    # A type, by the names get_type() takes.
    assert swift["probe.Counter"].name == swift["Counter"].name == "probe.Counter"
    assert swift["Foundation.URL"].type_kind == "struct"
    assert swift["SaySiG"].name == "Swift.Array<Swift.Int>"
    assert swift["probe.Counter"](start=5, name="x").greet("me") == "hello me from x, count=5"
    # A function, by the names function() takes.
    assert swift["probe.addInts"](3, 4) == swift["addInts"](3, 4) == 7
    assert swift["probe.addInts"] is swift.function("$s5probe7addIntsyS2i_SitF")
    assert swift["$s5probe7addIntsyS2i_SitF"](1, 2) == 3
    assert swift[swift_client.symbols["$s5probe7addIntsyS2i_SitF"]](1, 2) == 3
    assert swift["Foundation.URL.init(fileURLWithPath:)"].labels == ("fileURLWithPath",)
    assert swift["probe.Counter.count.getter"].signature.kind == "getter"
    assert isinstance(swift["probe.Counter.init"], SwiftMethodGroup)
    assert swift["Swift.String.hasPrefix"].bind("hello")("he") is True
    with pytest.raises(SymbolAbsentError, match=r"no Swift function is named probe\.noSuch, and no Swift class"):
        swift["probe.noSuch"]
    # The name of a generic type is right: what it lacks is the arguments.
    with pytest.raises(TypeError, match=r"probe\.Box is generic"):
        swift["Box"]


def test_symbol_of_a_function(swift, swift_client):
    function = swift["probe.Counter.greet"]
    assert function.symbol == function.address == swift_client.symbols["$s5probe7CounterC5greetyS2SF"]
    assert hasattr(function.symbol, "bp") and hasattr(function.symbol, "monitor")


def test_types_of_an_image(swift):
    types = swift.types()
    assert {"probe.Counter", "probe.Nested.Inner", "probe.Box", "Resil.ResPoint"} <= set(types)
    assert types == sorted(types)
    assert "Resil.ResBase" in swift.types("Resil") and "probe.Counter" not in swift.types("Resil")
    assert "Foundation.JSONEncoder" in swift.types("Foundation")
    assert swift.protocols("Resil") == ["Resil.Shape"]


def test_type_by_unqualified_name(swift):
    assert swift.get_type("Counter").name == "probe.Counter"
    assert swift.get_type("Nested.Inner").name == "probe.Nested.Inner"
    assert swift.get_type("ResPoint").name == "Resil.ResPoint"
    with pytest.raises(TypeError, match="generic"):
        swift.get_type("Box")


def test_type_of_a_system_image_by_unqualified_name(swift, monkeypatch):
    # After the program: the standard library, and the images of extension_images.
    assert swift["URL"].name == swift.get_type("URL").name == "Foundation.URL"
    assert swift["String"].name == "Swift.String"
    assert swift["Locale.Language"].name == "Foundation.Locale.Language"
    # The type itself, and not the ones other types nest under its name.
    assert swift["Data"].name == "Foundation.Data"

    assert str(swift["URL"](fileURLWithPath="/tmp/a.txt")) == "file:///tmp/a.txt"
    assert swift["URL.init(fileURLWithPath:)"].labels == ("fileURLWithPath",)

    monkeypatch.setattr(swift, "extension_images", [])
    with pytest.raises(SymbolAbsentError):
        swift["URL"]
    assert swift["String"].name == "Swift.String"


def test_what_a_type_is(swift):
    counter = swift.get_type("probe.Counter")
    sub_counter = swift.get_type("probe.SubCounter")
    assert (counter.type_kind, counter.superclass) == ("class", None)
    assert [superclass.name for superclass in sub_counter.iter_supers()] == ["probe.Counter"]
    assert swift.get_type("probe.Bank").type_kind == "actor"
    assert swift.get_type("probe.Point").type_kind == "struct"

    shape = swift.get_type("probe.Shape2")
    assert shape.type_kind == "enum"
    cases = {name: payload.name if payload is not None else None for name, payload in shape.cases.items()}
    assert cases == {"circle": "Swift.Double", "rect": "(Swift.Int, Swift.Int)", "none": None}
    assert list(swift.get_type("probe.Color").cases) == ["red", "green", "blue"]


def test_protocols_of_a_type(swift):
    assert swift.get_type("Resil.Square").protocols == ["Resil.Shape"]
    assert swift.get_type("probe.MyError").protocols == ["Swift.Error"]
    assert set(swift.get_type("probe.Color").protocols) == {
        "Swift.Equatable",
        "Swift.Hashable",
        "Swift.RawRepresentable",
    }
    assert "Swift.Hashable" in swift.get_type("Foundation.URL").protocols
    assert swift.get_type("probe.Counter").protocols == []
    # A value and an instance of a class are asked for their type.
    assert swift.conformances(swift["Resil.Square"](side=1.0)) == ["Resil.Shape"]
    assert swift.conformances(swift["probe.Dog"](1)) == ["probe.Animal"]


def test_vtable(swift):
    vtable = swift.get_type("Resil.ResBase").vtable
    assert [(method.kind, method.is_instance, name) for method, name in vtable] == [
        ("getter", True, "Resil.ResBase.value.getter : Swift.Int"),
        ("setter", True, "Resil.ResBase.value.setter : Swift.Int"),
        ("modify", True, "Resil.ResBase.value.modify : Swift.Int"),
        ("init", False, "Resil.ResBase.__allocating_init(value: Swift.Int) -> Resil.ResBase"),
        ("method", True, "Resil.ResBase.describe() -> Swift.String"),
        ("method", True, "Resil.ResBase.twice() -> Swift.Int"),
    ]
    # A vtable entry is the function itself: it can be called.
    base = swift.function("Resil.makeDerived")(4)
    twice = vtable[-1][0].address
    assert swift.function(twice).bind(base)() == 8
    # What a subclass only overrides is not an entry of its own.
    assert swift.get_type("Resil.ResDerived").vtable == []
    assert swift.get_type("probe.Point").vtable == []


def test_show_a_type(swift, capsys):
    swift.get_type("probe.Shape2").show()
    shown = capsys.readouterr().out
    assert shown.startswith("enum probe.Shape2 {  // size 17, stride 24, alignment 8")
    assert "    case circle(Swift.Double)" in shown and "    case none" in shown

    swift.get_type("Resil.Square").show()
    shown = capsys.readouterr().out
    assert shown.startswith("struct Resil.Square: Resil.Shape {")
    assert "    var side: Swift.Double  // 0x0" in shown
    assert "Resil.Square.area() -> Swift.Double" in shown

    swift.get_type("probe.SubCounter").show()
    assert capsys.readouterr().out.startswith("class probe.SubCounter: probe.Counter {")
