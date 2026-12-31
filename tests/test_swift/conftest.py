import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

import pytest

from hilda.hilda_client import HildaClient
from hilda.launch_lldb import create_hilda_client_using_launch
from hilda.lldb_importer import lldb
from hilda.swift import SwiftSymbol

FIXTURES = Path(__file__).parent / "fixtures"
#: The program the Swift guide shows to its reader.
EXAMPLE = Path(__file__).parents[2] / "docs" / "examples" / "MyApp.swift"
LAUNCH_TIMEOUT = 30


@pytest.fixture(scope="session")
def swift_probe(tmp_path_factory) -> Path:
    """Build the test program and the resilient library it links, and return the path of the program."""
    if shutil.which("swiftc") is None:
        pytest.skip("swiftc is not installed")
    build = tmp_path_factory.mktemp("swift")
    library = [
        "swiftc", "-Onone", "-g", "-enable-library-evolution", "-emit-module", "-emit-library",
        "-module-name", "Resil", str(FIXTURES / "Resil.swift"), "-o", str(build / "libResil.dylib"),
        "-emit-module-path", str(build / "Resil.swiftmodule"),
        "-Xlinker", "-install_name", "-Xlinker", "@rpath/libResil.dylib",
    ]  # fmt: skip
    program = [
        "swiftc", "-Onone", "-g", "-suppress-warnings", "-module-name", "probe", "-I", str(build), "-L", str(build),
        "-lResil", str(FIXTURES / "probe.swift"), "-o", str(build / "probe"),
        "-Xlinker", "-rpath", "-Xlinker", "@executable_path",
    ]  # fmt: skip
    subprocess.run(library, check=True, cwd=build)
    subprocess.run(program, check=True, cwd=build)
    return build / "probe"


@pytest.fixture(scope="session")
def swift_example(tmp_path_factory) -> Path:
    """Build the program of the Swift guide, with the command the guide gives, and return its path."""
    if shutil.which("swiftc") is None:
        pytest.skip("swiftc is not installed")

    build = tmp_path_factory.mktemp("example")
    subprocess.run(["swiftc", str(EXAMPLE), "-o", str(build / "MyApp")], check=True, cwd=build)
    return build / "MyApp"


def _stopped_at_breakpoint(client: HildaClient) -> bool:
    process = client.process
    if process.GetState() != lldb.eStateStopped:
        return False

    return any(thread.GetStopReason() == lldb.eStopReasonBreakpoint for thread in process)


def wait_for_stop(client: HildaClient, since: int, at_breakpoint: bool = True) -> None:
    """
    Wait until the process has stopped and stays so.

    :param since: the stop ID the process had before it was resumed
    :param at_breakpoint: whether the stop to wait for is one at a breakpoint
    """
    settled = since
    deadline = time.time() + LAUNCH_TIMEOUT

    # The process is reported stopped where it was until the event of its resuming arrives, and for a moment
    # at each hit of a breakpoint that then does not stop: wait for a new stop that lasts.
    while True:
        assert time.time() < deadline, "the program did not stop"
        time.sleep(0.1)
        seen, settled = settled, client.process.GetStopID()
        stopped = _stopped_at_breakpoint(client) if at_breakpoint else client.process.GetState() == lldb.eStateStopped

        if settled != since and settled == seen and stopped:
            return


def continue_to_breakpoint(client: HildaClient) -> None:
    """Resume the process and wait until it stops at a breakpoint."""
    stops = client.process.GetStopID()
    client.cont()
    wait_for_stop(client, stops)


def launch(program: Path) -> HildaClient:
    """Launch a program and stop it at its first call of sleep(), after it has initialized its globals."""
    client = create_hilda_client_using_launch(str(program))
    breakpoint = client.bp("sleep")
    continue_to_breakpoint(client)
    client.breakpoints.remove(breakpoint)
    return client


def kill(client: HildaClient) -> None:
    """End a program that was launched."""
    # Detach, then kill: killing through LLDB races with the thread that listens to the events of the process.
    pid = client.process.GetProcessID()
    client.detach()
    os.kill(pid, signal.SIGKILL)


@pytest.fixture(scope="session")
def swift_client(swift_probe: Path) -> HildaClient:
    """A client stopped in the test program, after it has initialized its globals."""
    client = launch(swift_probe)
    # Nothing in the binary says FrozenPoint is @frozen: a library outside the SDK has no interface to read.
    client.swift.resilience.fixed.add("Resil.FrozenPoint")
    yield client
    kill(client)


@pytest.fixture(scope="session")
def swift(swift_client: HildaClient):
    return swift_client.swift


@pytest.fixture(scope="session")
def global_object(swift_client: HildaClient) -> Callable[[str], SwiftSymbol]:
    """Get the instance of a class that a global variable of the test program refers to, by the symbol of the variable."""

    def get(name: str) -> SwiftSymbol:
        return swift_client.symbols[name][0].swift_symbol

    return get


class CallRecorder:
    """What a client called in the process, to check that what was allocated or retained was given back."""

    def __init__(self, client: HildaClient) -> None:
        self.client = client
        #: (address of the function, arguments, result) of each call
        self.calls: list[tuple[int, tuple[Any, ...], Any]] = []
        #: each expression the process evaluated: a call, a message, or anything else
        self.evaluations: list[str] = []
        #: (address, size) of each read of the memory of the process
        self.peeks: list[tuple[int, int]] = []
        #: (address, size) of each write to the memory of the process
        self.pokes: list[tuple[int, int]] = []

    def results(self, function: str) -> list[int]:
        """What each call of a C function returned."""
        address = int(self.client.symbols[function])
        return [int(result) for called, _, result in self.calls if called == address]

    def evaluated(self, function: str) -> list[str]:
        """The expressions that call a C function."""
        address = re.compile(rf"0x{int(self.client.symbols[function]):x}\b")
        return [expression for expression in self.evaluations if address.search(expression)]


@pytest.fixture()
def calls(swift_client: HildaClient, monkeypatch: pytest.MonkeyPatch) -> CallRecorder:
    """A record of what the client calls in the process during a test."""
    recorder = CallRecorder(swift_client)
    call = swift_client.call
    evaluate, peek, poke = swift_client._evaluate_expression_value, swift_client.peek, swift_client.poke

    def recording_call(address: int, argv: Optional[list] = None) -> Any:
        result = call(address, argv)
        recorder.calls.append((int(address), tuple(argv or ()), result))
        return result

    def recording_evaluate(expression: str, language: Optional[int] = None) -> Any:
        recorder.evaluations.append(expression)
        return evaluate(expression, language)

    def recording_peek(address: int, size: int) -> bytes:
        recorder.peeks.append((int(address), int(size)))
        return peek(address, size)

    def recording_poke(address: int, buf: bytes) -> Any:
        recorder.pokes.append((int(address), len(buf)))
        return poke(address, buf)

    monkeypatch.setattr(swift_client, "call", recording_call)
    monkeypatch.setattr(swift_client, "_evaluate_expression_value", recording_evaluate)
    monkeypatch.setattr(swift_client, "peek", recording_peek)
    monkeypatch.setattr(swift_client, "poke", recording_poke)
    return recorder
