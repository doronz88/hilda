"""
The examples of the Swift guide, on the program the guide gives its reader.

docs/hilda-swift-support.md shows docs/examples/MyApp.swift and how to build it. These tests build it the
same way and run what the guide runs, in the order of the guide, so the two stay in step.
"""

import logging
import re
import time
from pathlib import Path

import pytest

from hilda import swift
from hilda.hilda_client import HildaClient
from hilda.swift import SwiftNominal, SwiftSymbol
from tests.test_swift.conftest import LAUNCH_TIMEOUT, continue_to_breakpoint, kill, launch

COUNTER = "$s5MyApp7counterAA7CounterCvp"
ORIGIN = "$s5MyApp6originAA5PointVvp"
GREET = "$s5MyApp7CounterC5greetyS2SF"

SHAPE = """\
enum MyApp.Shape {  // size 17, stride 24, alignment 8
    case circle(Swift.Double)
    case rect((Swift.Int, Swift.Int))
    case none
}
"""


@pytest.fixture(scope="module")
def p(swift_example: Path) -> HildaClient:
    client = launch(swift_example)
    yield client
    kill(client)


@pytest.fixture(scope="module")
def counter(p: HildaClient) -> SwiftSymbol:
    """The counter of the program, from the address the program prints."""
    return p.symbol(int(p.symbols[COUNTER][0])).swift_symbol


def test_finding_types_and_functions(p: HildaClient):
    assert isinstance(p.swift["MyApp.Counter"], SwiftNominal)
    assert p.swift["Counter"].name == "MyApp.Counter"

    greet = p.swift["MyApp.Counter.greet"]
    assert int(greet.symbol) == int(p.symbols[GREET])
    assert int(p.swift[GREET].symbol) == int(greet.symbol)
    assert p.swift["MyApp.Counter.count.getter"].demangled == "MyApp.Counter.count.getter : Swift.Int"
    assert p.swift["URL"].name == "Foundation.URL"
    assert p.swift["URL.init(fileURLWithPath:)"].demangled.startswith("Foundation.URL.init(fileURLWithPath:")

    assert p.swift["5MyApp3BoxVySiG"].name == "MyApp.Box<Swift.Int>"
    assert p.swift.types() == ["MyApp.Box", "MyApp.Counter", "MyApp.Garden", "MyApp.Point", "MyApp.Shape"]
    assert len(p.swift.functions("Foundation.URL.init")) > 1


def test_calling(p: HildaClient):
    Counter = p.swift["MyApp.Counter"]
    assert p.swift["MyApp.addInts"](3, 4) == 7

    counter = Counter(start=5, name="x")
    assert Counter(5, "x").count == 5
    assert counter.greet("me") == "hello me from x, count=5"
    assert p.swift["MyApp.Counter.greet"].bind(counter)("me") == "hello me from x, count=5"

    describe = p.swift["MyApp.describe"]
    assert describe(77) == "value=77 type=Int"
    assert describe.generic("Sf")(1.5) == "value=1.5 type=Float"


def test_overloads(p: HildaClient):
    URL = p.swift["Foundation.URL"]

    with pytest.raises(TypeError, match="give the labels of one"):
        URL("/tmp/a")

    assert repr(URL(fileURLWithPath="/tmp/a")) == "<SwiftValue Foundation.URL held>"


def test_objects(p: HildaClient, counter: SwiftSymbol, capsys: pytest.CaptureFixture[str]):
    counter.show()
    assert "as ['name']" in capsys.readouterr().out

    counter.count = 6
    assert counter.count == 6
    assert counter.greet("me") == "hello me from main, count=6"

    counter["name"] = "y"
    assert counter["name"] == "y"
    assert p.swift["MyApp.Counter"].kind() == "Counter"


def test_structs_and_enums(p: HildaClient):
    url = p.swift["Foundation.URL"](fileURLWithPath="/tmp/some/file.txt")
    assert url.pathExtension == "txt"
    assert str(url.appendingPathComponent("x.bin")).endswith("/tmp/some/file.txt/x.bin")

    point = p.swift["MyApp.Point"](x=1.0, y=2.0)
    point.x = 3.0
    point.move(dx=1.0)
    assert str(point) == "Point(x: 4.0, y: 2.0)"
    assert point.py() == {"x": 4.0, "y": 2.0}
    assert repr(point) == "<SwiftValue MyApp.Point held>"

    garden = p.swift["MyApp.Garden"]()
    assert garden.bed.case == "circle"
    garden.spot.x = 5.0
    assert garden.spot.py() == {"x": 5.0, "y": 2.0}

    origin = p.symbols[ORIGIN]
    point = p.swift.value_at(origin, "5MyApp5PointV")
    point.x = 5.0
    assert repr(point) == f"<SwiftValue MyApp.Point at {int(origin):#x}>"
    assert p.swift.value_at(origin, "5MyApp5PointV").py() == {"x": 5.0, "y": 0.0}


def test_looking_at_a_type(p: HildaClient, capsys: pytest.CaptureFixture[str]):
    p.swift["MyApp.Shape"].show()
    assert capsys.readouterr().out == SHAPE


def test_calling_with_an_explicit_convention(p: HildaClient):
    counter = p.swift["MyApp.Counter"](start=5, name="x")
    point = swift.Tuple(swift.Double, swift.Double)

    assert p.swift_call("$s5MyApp7addIntsyS2i_SitF", 3, 4, ret=swift.Int) == 7
    assert p.symbols[GREET].swift_call("me", context=counter, ret=swift.String) == "hello me from x, count=5"
    assert p.swift_call("$s5MyApp5scale_2byAA5PointVAE_SdtF", (1.5, 2.0), 2.0, ret=point) == (3.0, 4.0)

    value, metadata = swift.Indirect(swift.Int)(77), p.swift.metadata("Si")
    assert p.swift_call("$s5MyApp8describeySSxlF", value, metadata, ret=swift.String) == "value=77 type=Int"


def test_breakpoints(p: HildaClient, counter: SwiftSymbol, caplog: pytest.LogCaptureFixture):
    """Last: it resumes the program, and leaves it stopped inside addInts."""
    add, greet = p.swift["MyApp.addInts"].symbol, p.swift["MyApp.Counter.greet"].symbol

    stop = greet.bp()
    continue_to_breakpoint(p)
    assert int(p.registers.x20) == int(counter)
    assert p.registers.x20.swift_symbol.count == counter.count
    p.breakpoints.remove(stop)

    caplog.set_level(logging.INFO)
    monitors = [
        add.monitor(regs={"x0": "x", "x1": "x"}, retval="x"),
        greet.monitor(regs={"x20": lambda hilda, value: value.swift_symbol.count}),
    ]
    p.cont()
    deadline = time.time() + LAUNCH_TIMEOUT

    while not ("returned:" in caplog.text and "x20 = " in caplog.text):
        assert time.time() < deadline, "the monitors did not log a call of each function"
        time.sleep(0.1)

    for monitor in monitors:
        p.breakpoints.remove(monitor)

    call = re.search(r"x0 = (0x[0-9a-f]+)\n\tx1 = 0x1\nreturned: (0x[0-9a-f]+)", caplog.text)
    count = int(call[2], 16)
    assert count == int(call[1], 16) + 1
    assert re.search(r"x20 = \d+", caplog.text)

    # The program goes on counting while this runs: a call it has not made yet
    add.bp(condition=f"$x0 == {count + 3}")
    continue_to_breakpoint(p)
    assert int(p.registers.x0) == count + 3
