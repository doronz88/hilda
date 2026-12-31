"""
The callback of a breakpoint runs on the thread that handles the events of the process, while the test, as the
user does, works on another: the two must not resume or stop the process at the same moment.

These launch a program of their own, which calls a function at a steady pace.
"""

import contextlib
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from hilda.hilda_client import HildaClient
from hilda.launch_lldb import create_hilda_client_using_launch
from hilda.lldb_importer import lldb

TICKER = Path(__file__).parents[1] / "fixtures" / "ticker.c"
TIMEOUT = 10
# How long after a callback resumed the process the race with it shows best.
RESUME_IN_FLIGHT = 0.003


@pytest.fixture(scope="module")
def ticker(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the program, which calls tick() once every so many microseconds, and return its path."""
    if shutil.which("cc") is None:
        pytest.skip("cc is not installed")

    program = tmp_path_factory.mktemp("ticker") / "ticker"
    subprocess.run(["cc", "-g", "-O0", str(TICKER), "-o", str(program)], check=True)
    return program


@pytest.fixture()
def launch(ticker: Path) -> Callable[[int], HildaClient]:
    """Launch the program with a period, stopped at its entry point. It is killed once the test is over."""
    clients: list[tuple[HildaClient, int]] = []

    def launch_with(period: int) -> HildaClient:
        client = create_hilda_client_using_launch(str(ticker), argv=[str(period)])
        clients.append((client, client.process.GetProcessID()))
        return client

    yield launch_with

    for client, pid in clients:
        client.detach()
        # A program that is detached from while it sits at a breakpoint may not survive it.
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.time() + TIMEOUT
    while not condition():
        assert time.time() < deadline, what
        # As soon as it holds: a race with a callback that is just over is what these tests look for.
        time.sleep(0.0005)


def monitor_after_a_callback_resumed(client: HildaClient) -> None:
    tick = client.symbols.tick
    hits: list[int] = []
    logged: list[int] = []

    def callback(hilda: HildaClient, *_) -> None:
        hits.append(1)
        hilda.cont()

    breakpoint = tick.bp(callback)
    client.cont()
    wait_for(lambda: len(hits) >= 2, "the breakpoint was not hit twice")
    # The callback has just resumed the process, which is still where the breakpoint is.
    time.sleep(RESUME_IN_FLIGHT)
    breakpoint.remove()

    # The monitor is hit at once, and its callback resumes the process: so does the cont() that follows, on this
    # thread.
    monitor = tick.monitor(expr={"1": lambda hilda, value: logged.append(int(value)) or "1"})
    client.cont()
    wait_for(lambda: len(logged) >= 2, "the monitor did not log two calls")
    monitor.remove()


def test_monitor_added_after_a_callback_resumed(launch: Callable[[int], HildaClient], caplog: pytest.LogCaptureFixture):
    client = launch(50_000)

    for _ in range(10):
        monitor_after_a_callback_resumed(client)

    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.CRITICAL] == []


def test_breakpoint_removed_while_its_hit_waits(launch: Callable[[int], HildaClient], caplog: pytest.LogCaptureFixture):
    client = launch(100_000)
    tick, tock = client.symbols.tick, client.symbols.tock

    for _ in range(5):
        removed = threading.Event()
        on_tock = tock.bp(lambda hilda, *_: hilda.cont())

        def on_tick(hilda: HildaClient, *_) -> None:
            hilda.cont()
            # tock() is called right after tick() returns: by now the process has hit its breakpoint, and the
            # stop waits for this callback to be over.
            time.sleep(0.02)
            on_tock.remove()  # noqa: B023
            removed.set()  # noqa: B023

        on_tick = tick.bp(on_tick)
        client.cont()
        assert removed.wait(TIMEOUT), "tick() was not called"
        on_tick.remove()

        # For Hilda they are gone at once. LLDB deletes the one that was hit while it handles that hit, and the
        # process goes on.
        assert len(client.breakpoints) == 0
        wait_for(lambda: client.target.GetNumBreakpoints() == 0, "a removed breakpoint was not deleted")
        wait_for(lambda: client.process.GetState() == lldb.eStateRunning, "the process was left stopped")

    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.CRITICAL] == []


def test_stop_and_cont_while_a_monitor_fires(launch: Callable[[int], HildaClient], caplog: pytest.LogCaptureFixture):
    client = launch(1_000)
    logged: list[int] = []
    client.symbols.tick.monitor(expr={"1": lambda hilda, value: logged.append(int(value)) or "1"})
    client.cont()
    wait_for(lambda: len(logged) >= 2, "the monitor did not log two calls")

    for _ in range(40):
        client.stop()
        assert client.process.GetState() == lldb.eStateStopped
        client.cont()
        time.sleep(0.02)

    # The monitor goes on, and no callback failed to resume the process.
    seen = len(logged)
    wait_for(lambda: len(logged) > seen + 2, "the monitor stopped logging")
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.CRITICAL] == []
