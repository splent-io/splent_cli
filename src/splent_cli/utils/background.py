"""Start work that mostly waits, such as on another process, and take its
result later, while the command does something else.

The thread is a daemon: a command interrupted, or one that ends without
asking for the result, does not wait for it.
"""

import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import TypeVar

R = TypeVar("R")


def start(work: Callable[..., R], *args, **kwargs) -> "Future[R]":
    """Run ``work(*args, **kwargs)`` now in a thread. ``result()`` gives what
    it returned, or raises what it raised."""
    future: Future[R] = Future()

    def run() -> None:
        try:
            future.set_result(work(*args, **kwargs))
        except BaseException as e:  # noqa: BLE001 - handed to whoever asks
            future.set_exception(e)

    threading.Thread(target=run, daemon=True, name=f"splent-{work.__name__}").start()
    return future
