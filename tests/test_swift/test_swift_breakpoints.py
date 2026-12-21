"""
Breakpoints in Swift code that has debug information.

There LLDB takes an expression for Swift, the language of the frame, unless it is told otherwise: a condition
or the expression of a monitor that names a register, such as `$x0`, does not compile as Swift.
"""

import logging
import time
from pathlib import Path

import pytest

from hilda.hilda_client import HildaClient
from hilda.lldb_importer import lldb
from hilda.symbol import Symbol
from tests.test_swift.conftest import continue_to_breakpoint, kill, launch, wait_for_stop

TIMEOUT = 10


@pytest.fixture(scope="module")
def p(swift_probe: Path) -> HildaClient:
    """A client of its own: these tests resume the program, and the others expect it where it first stopped."""
    client = launch(swift_probe)
    yield client
    kill(client)


@pytest.fixture()
def tick(p: HildaClient) -> Symbol:
    """
    The function the program calls once a second, with the number of calls so far. No breakpoint outlives a test.

    A test leaves the process stopped: removing a breakpoint while its callback runs, on the thread that listens
    to the process, is a race in Hilda that can leave the process stopped for good.
    """
    yield p.swift["probe.tick"].symbol

    assert p.process.GetState() == lldb.eStateStopped
    for breakpoint in [breakpoint for breakpoint in p.breakpoints if not breakpoint.guarded]:
        p.breakpoints.remove(breakpoint)


def test_breakpoint_stops_in_a_swift_frame(p: HildaClient, tick: Symbol):
    tick.bp()
    continue_to_breakpoint(p)

    assert p.frame.GuessLanguage() == lldb.eLanguageTypeSwift
    assert int(p.frame.addr.GetLoadAddress(p.target)) == int(tick)


def test_evaluate_expression_in_a_language(p: HildaClient, tick: Symbol):
    tick.bp()
    continue_to_breakpoint(p)

    assert p.evaluate_expression("$x0", "objective-c++") == p.registers.x0
    with pytest.raises(ValueError, match="no language named"):
        p.evaluate_expression("$x0", "klingon")


def test_condition(p: HildaClient, tick: Symbol):
    first = tick.bp()
    continue_to_breakpoint(p)
    calls = int(p.registers.x0)
    p.breakpoints.remove(first)

    # A condition LLDB cannot compile stops at the next call: this one is false for it, and true for the one after.
    # The quotes in it have to reach LLDB as they are.
    condition = f"""$x0 == {calls + 2} && 'a' == 97 && sizeof("a\\"b") == 4"""
    breakpoint = tick.bp(condition=condition)
    continue_to_breakpoint(p)

    assert breakpoint.condition == condition
    assert int(p.registers.x0) == calls + 2


def test_callback_calls_swift(p: HildaClient, tick: Symbol):
    seen: list[tuple[int, int]] = []

    def callback(hilda: HildaClient, *_) -> None:
        seen.append((int(hilda.registers.x0), hilda.swift["probe.addInts"](3, 4)))
        # The second call leaves the process stopped.
        if len(seen) < 2:
            hilda.cont()

    stops = p.process.GetStopID()
    tick.bp(callback)
    p.cont()
    deadline = time.time() + TIMEOUT

    while len(seen) < 2:
        assert time.time() < deadline, "the breakpoint was not hit twice"
        time.sleep(0.1)

    wait_for_stop(p, stops)
    assert seen[1] == (seen[0][0] + 1, 7)


def test_monitor(p: HildaClient, tick: Symbol, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)
    stops = p.process.GetStopID()
    # It stops at the call it logs, which is one its condition holds for.
    tick.monitor(condition="$x0 % 2 == 0", regs={"x0": "x"}, expr={"$x0 + 1": "x"}, retval="x", stop=True)
    p.cont()
    deadline = time.time() + TIMEOUT

    while "returned:" not in caplog.text:
        assert time.time() < deadline, "the monitor did not log a call"
        time.sleep(0.1)

    # Where the function returned to, which is where the monitor took the process to read what it returned.
    wait_for_stop(p, stops, at_breakpoint=False)
    logged = next(record.getMessage() for record in caplog.records if "returned:" in record.getMessage())
    calls = int(logged.split("x0 = ")[1].split()[0], 16)

    assert calls % 2 == 0
    assert f"$x0 + 1 = {calls + 1:#x}" in logged
    assert f"returned: {calls + 1:#x}" in logged
