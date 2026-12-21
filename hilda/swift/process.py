"""
Running a piece of Swift support with the debugged process stopped.
"""

import functools
import operator
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar, cast

from hilda.lldb_importer import lldb

if TYPE_CHECKING:
    from hilda.hilda_client import HildaClient

__all__ = ["while_stopped"]

# How long to wait for the client to hear that the process runs again, in seconds.
RESUME_TIMEOUT = 2.0
RESUME_POLL_INTERVAL = 0.01

Method = TypeVar("Method", bound=Callable[..., Any])


def while_stopped(client: str) -> Callable[[Method], Method]:
    """
    Make a method run with the process stopped, the way ``p.call()`` does. The memory of a running process
    cannot be read, and what a method reads in several steps has to be of one moment anyway.

    A process that was running goes on when the method returns. Methods that call each other stop it once.

    :param client: where the object of the method keeps its Hilda client: the name of an attribute, or a
        dotted path to one, such as ``'_swift.client'``
    """
    get_client = operator.attrgetter(client)

    def decorate(method: Method) -> Method:
        @functools.wraps(method)
        def wrapper(self: Any, /, *args: Any, **kwargs: Any) -> Any:
            hilda: HildaClient = get_client(self)
            process: Any = hilda.process
            if process.GetState() != lldb.eStateRunning:
                return method(self, *args, **kwargs)

            hilda.stop()
            try:
                return method(self, *args, **kwargs)
            finally:
                _resume(hilda)

        return cast(Method, wrapper)

    return decorate


def _resume(client: "HildaClient") -> None:
    """
    Let the process go on, and wait until the client has heard that it does. The state a client reports
    follows the process with a delay: a method called right away would take a running process for a stopped
    one.
    """
    process: Any = client.process
    stop_id: int = process.GetStopID()
    client.cont()
    deadline = time.monotonic() + RESUME_TIMEOUT

    # A process that already stopped again, at a breakpoint, has another stop ID.
    while process.GetState() != lldb.eStateRunning and process.GetStopID() == stop_id:
        if time.monotonic() > deadline:
            break

        time.sleep(RESUME_POLL_INTERVAL)
