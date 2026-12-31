import logging
import os
import queue
import sys
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import Future
from threading import Thread
from typing import Any, Callable, Optional, TypeVar

from hilda.exceptions import LLDBError
from hilda.hilda_client import HildaClient
from hilda.lldb_importer import lldb

TIMEOUT = 1
# The type of the event that tells the thread which handles the events of the process that it has a request.
REQUEST_EVENT = 1

T = TypeVar("T")
lldb.hilda_client = None

logger = logging.getLogger(__name__)


def execute(cmd: str) -> int:
    logging.debug(f"executing: {cmd}")
    return os.system(cmd)


class LLDBListenerThread(Thread, ABC):
    def __init__(self):
        super().__init__()
        lldb.SBDebugger.Initialize()
        self.debugger: lldb.SBDebugger = lldb.SBDebugger.Create()
        self.listener: lldb.SBListener = self.debugger.GetListener()
        self.error: lldb.SBError = lldb.SBError()
        self.debugger.SetAsync(True)
        self.target: lldb.SBTarget = self._create_target()
        self.process: lldb.SBProcess = self._create_process()
        self._check_success()
        self.should_quit = False
        self._last_state = lldb.eStateStopped
        self._taking_event = False
        #: Called on this thread once the event of a stop that lasts is handled.
        self.on_stop: Optional[Callable[[], None]] = None
        # How many stops that last were handled.
        self._stops = 0

        # What other threads ask this one to do: see call(). The broadcaster wakes the thread up for it.
        self._requests: queue.SimpleQueue[tuple[Callable[[], Any], Future]] = queue.SimpleQueue()
        self._requests_closed = False
        self._requests_broadcaster = lldb.SBBroadcaster("hilda.requests")
        self._requests_broadcaster.AddListener(self.listener, REQUEST_EVENT)

    @abstractmethod
    def _create_target(self) -> lldb.SBTarget:
        pass

    @abstractmethod
    def _create_process(self) -> lldb.SBProcess:
        pass

    def _check_success(self) -> None:
        if self.error.Success():
            return
        raise LLDBError(self.error.description)

    def _process_stdout(self) -> None:
        stdout = self.process.GetSTDOUT(1024)
        while stdout:
            if lldb.hilda_client is not None and lldb.hilda_client.configs.enable_stdout_stderr:
                sys.stdout.write(stdout)
            stdout = self.process.GetSTDOUT(1024)

    def _process_stderr(self) -> None:
        stderr = self.process.GetSTDERR(1024)
        while stderr:
            if lldb.hilda_client is not None and lldb.hilda_client.configs.enable_stdout_stderr:
                sys.stderr.write(stderr)
            stderr = self.process.GetSTDERR(1024)

    def _get_stopped_threads(self, reason: Optional[int] = None) -> list[lldb.SBThread]:
        if reason is None:
            stop_reasons = [
                lldb.eStopReasonSignal,
                lldb.eStopReasonException,
                lldb.eStopReasonBreakpoint,
                lldb.eStopReasonWatchpoint,
                lldb.eStopReasonPlanComplete,
                lldb.eStopReasonTrace,
            ]
        else:
            stop_reasons = [reason]

        return [thread for thread in self.process if thread.GetStopReason() in stop_reasons]

    def _set_selected_thread_to_stopped_thread(self) -> None:
        stopped_threads = self._get_stopped_threads()
        if len(stopped_threads) < 1:
            return
        thread = stopped_threads[0]
        self.process.SetSelectedThread(thread)

    def run(self):
        event = lldb.SBEvent()
        try:
            while not self.should_quit:
                if self._take_event(event, TIMEOUT):
                    self._handle_event(event)

                self._serve_requests()
        finally:
            # Nobody is left waiting for a thread that is over: it says so before it serves what is left, and
            # whoever asks later, having seen that, serves its own request.
            self._requests_closed = True
            self._serve_requests()

    def call(self, function: Callable[[], T]) -> T:
        """
        Run a function on this thread, once the events of the process that are waiting are handled, and
        return what it returns.

        Taking the event of a stop off the listener is what makes the stop the state the process reports, and
        what runs the callback of the breakpoint that was hit, which usually resumes the process. That happens
        on this thread, so this is where the client resumes and stops the process and changes its breakpoints
        too: one thing is done at a time, and the client finds either a running process or a stop whose
        callback is over. Done from the thread of the user, the two may resume a process at the same moment,
        which leaves it stopped for good or crashes LLDB.

        A callback is on this thread already: what it asks for is done at once.
        """
        if threading.current_thread() is self:
            return function()

        request: Future = Future()
        self._requests.put((function, request))

        if self._requests_closed:
            self._serve_requests()
        else:
            self._requests_broadcaster.BroadcastEventByType(REQUEST_EVENT)

        return request.result()

    def handle_pending_events(self) -> None:
        """Handle the events of the process that are waiting, without waiting for one. For this thread only."""
        if self._taking_event:
            # Asked by a callback, which runs while its own event is taken.
            return

        event = lldb.SBEvent()
        while not self.should_quit and self._take_event(event):
            self._handle_event(event)

    def interrupt(self, timeout: float) -> bool:
        """
        Stop a process that runs, and handle its events until it has stopped. For this thread only.

        LLDB's own way to stop a process waits for a stop that follows its request. A process that had just
        stopped by itself, at a breakpoint, does not stop again, and LLDB gives up after a long time. Here
        whichever stop comes first is the one that is waited for, and its callback runs as for any other.

        :param timeout: how many seconds to wait for a stop
        :return: whether the process stopped
        """
        deadline = time.monotonic() + timeout
        event = lldb.SBEvent()
        stops = self._stops
        self.process.SendAsyncInterrupt()

        while self._stops == stops and not self.should_quit and time.monotonic() < deadline:
            if not self._take_event(event, TIMEOUT):
                # The process may have been about to resume when it was asked, which LLDB does not act on.
                self.process.SendAsyncInterrupt()
                continue

            self._handle_event(event)
            restarted = lldb.SBProcess.EventIsProcessEvent(event) and lldb.SBProcess.GetRestartedFromEvent(event)
            if restarted and self.process.GetStateFromEvent(event) == lldb.eStateStopped:
                # It stopped and went on by itself, as at a breakpoint whose condition does not hold.
                self.process.SendAsyncInterrupt()

        return self._stops != stops

    def _take_event(self, event: lldb.SBEvent, timeout: Optional[int] = None) -> bool:
        """
        Take an event off the listener, which is when the callback of a breakpoint that was hit runs.

        :param timeout: how many seconds to wait for an event; by default only one that is waiting is taken
        :return: whether there was an event
        """
        self._taking_event = True
        try:
            if timeout is None:
                return self.listener.GetNextEvent(event)

            return self.listener.WaitForEvent(timeout, event)
        finally:
            self._taking_event = False

    def _serve_requests(self) -> None:
        while True:
            try:
                function, request = self._requests.get_nowait()
            except queue.Empty:
                return

            try:
                self.handle_pending_events()
                request.set_result(function())
            except BaseException as error:
                request.set_exception(error)

    def _handle_event(self, event: lldb.SBEvent) -> None:
        if not lldb.SBProcess.EventIsProcessEvent(event):
            return

        event_type = event.GetType()
        if event_type & lldb.SBProcess.eBroadcastBitSTDOUT:
            self._process_stdout()
        if event_type & lldb.SBProcess.eBroadcastBitSTDERR:
            self._process_stderr()

        state = self.process.GetStateFromEvent(event)
        if state == lldb.eStateDetached:
            logger.debug("Process Detached")
            self.should_quit = True
        elif state == lldb.eStateExited:
            logger.info(f"Process Exited with status {self.process.GetExitStatus()}")
            self.should_quit = True
        elif state == lldb.eStateRunning and self._last_state == lldb.eStateStopped:
            logger.debug("Process Continued")
        elif state == lldb.eStateStopped and self._last_state == lldb.eStateRunning:
            logger.debug("Process Stopped")
            self._set_selected_thread_to_stopped_thread()

        self._last_state = state

        # A process that LLDB or a callback resumed while the event was handled did not stop.
        if state != lldb.eStateStopped or lldb.SBProcess.GetRestartedFromEvent(event):
            return

        self._stops += 1
        if self.on_stop is not None:
            try:
                self.on_stop()
            except Exception:
                # This thread goes on handling events whatever happens there.
                logger.exception("failed to handle a stop of the process")


class LLDBRemote(LLDBListenerThread):
    def __init__(self, address: str, port: int = 1234):
        self.url_connect = f"connect://{address}:{port}"
        super().__init__()

    def _create_target(self) -> lldb.SBTarget:
        return self.debugger.CreateTarget("")

    def _create_process(self) -> lldb.SBProcess:
        logger.debug(f'Connecting to "{self.url_connect}"')
        return self.target.ConnectRemote(self.listener, self.url_connect, None, self.error)


class LLDBAttachPid(LLDBListenerThread):
    def __init__(self, pid: int):
        self.pid = pid
        super().__init__()

    def _create_target(self) -> lldb.SBTarget:
        return self.debugger.CreateTargetWithFileAndArch(None, None)

    def _create_process(self) -> lldb.SBProcess:
        logger.debug(f"Attaching to {self.pid}")
        return self.target.AttachToProcessWithID(self.listener, self.pid, self.error)


class LLDBAttachName(LLDBListenerThread):
    def __init__(self, proc_name: str, wait_for: bool = False):
        self.proc_name = proc_name
        self.wait_for = wait_for
        super().__init__()

    def _create_target(self) -> lldb.SBTarget:
        return self.debugger.CreateTargetWithFileAndArch(None, None)

    def _create_process(self) -> lldb.SBProcess:
        logger.debug(f"Attaching to {self.proc_name}")
        return self.target.AttachToProcessWithName(self.listener, self.proc_name, self.wait_for, self.error)


class LLDBLaunch(LLDBListenerThread):
    def __init__(
        self,
        exec_path: str,
        argv: Optional[list[str]] = None,
        envp: Optional[list[str]] = None,
        stdin: Optional[str] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        wd: Optional[str] = None,
        flags: Optional[int] = 0,
    ):
        self.exec_path = exec_path
        self.stdout = stdout
        self.stdin = stdin
        self.stderr = stderr
        self.flags = flags
        self.argv = argv
        self.envp = envp
        self.working_directory = wd
        super().__init__()

    def _create_target(self) -> lldb.SBTarget:
        return self.debugger.CreateTargetWithFileAndArch(self.exec_path, lldb.LLDB_ARCH_DEFAULT)

    def _create_process(self) -> lldb.SBProcess:
        # Launch(SBTarget self, SBListener listener, char const ** argv, char const ** envp,
        # char const * stdin_path, char const * stdout_path, char const * stderr_path, char const * working_directory,
        # uint32_t launch_flags, bool stop_at_entry, SBError error) -> SBProcess
        logger.debug(f"Launching process  {self.exec_path}")
        return self.target.Launch(
            self.listener,
            self.argv,
            self.envp,
            self.stdin,
            self.stdout,
            self.stderr,
            self.working_directory,
            self.flags,
            True,
            self.error,
        )


def _get_hilda_client(listener: LLDBListenerThread) -> HildaClient:
    hilda_client = HildaClient(listener.debugger, listener)
    lldb.hilda_client = hilda_client
    hilda_client.init_dynamic_environment()
    return hilda_client


def create_hilda_client_using_remote_attach(hostname: str, port: int) -> HildaClient:
    lldb_t = LLDBRemote(hostname, port)
    lldb_t.start()
    return _get_hilda_client(lldb_t)


def create_hilda_client_using_launch(
    exec_path: str,
    argv: Optional[list] = None,
    envp: Optional[list] = None,
    stdin: Optional[str] = None,
    stdout: Optional[str] = None,
    stderr: Optional[str] = None,
    wd: Optional[str] = None,
    flags: Optional[int] = 0,
) -> HildaClient:
    lldb_t = LLDBLaunch(exec_path, argv, envp, stdin, stdout, stderr, wd, flags)
    lldb_t.start()
    return _get_hilda_client(lldb_t)


def create_hilda_client_using_attach_by_pid(pid: Optional[int] = None) -> HildaClient:
    lldb_t = LLDBAttachPid(pid)
    lldb_t.start()
    return _get_hilda_client(lldb_t)


def create_hilda_client_using_attach_by_name(name: Optional[str] = None, wait_for: bool = False) -> HildaClient:
    lldb_t = LLDBAttachName(name, wait_for)
    lldb_t.start()
    return _get_hilda_client(lldb_t)
