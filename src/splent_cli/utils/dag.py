"""Run tasks at the same time while respecting the order between them.

A task starts as soon as every task it depends on has finished, so tasks
with no path between them overlap and a chain still runs one after another.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import TypeVar

T = TypeVar("T", bound=Hashable)
R = TypeVar("R")

DEFAULT_WORKERS = 8


def restrict(items: Iterable[T], deps: Mapping[T, Iterable[T]]) -> dict[T, set[T]]:
    """The dependencies of each item among *items* only.

    An item that depends on something outside *items*, which in turn depends
    on another item, still waits for that item: the path counts, not only the
    direct edge.
    """
    wanted = list(items)
    keep = set(wanted)
    result: dict[T, set[T]] = {}
    for item in wanted:
        found: set[T] = set()
        seen: set[T] = {item}
        stack = list(deps.get(item, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if node in keep:
                found.add(node)
            else:
                stack.extend(deps.get(node, ()))
        result[item] = found
    return result


def chain(items: Iterable[T]) -> dict[T, set[T]]:
    """Each item depends on the one before it: everything runs in order."""
    result: dict[T, set[T]] = {}
    previous = None
    for item in items:
        result[item] = {previous} if previous is not None else set()
        previous = item
    return result


def run(
    items: Iterable[T],
    deps: Mapping[T, Iterable[T]],
    work: Callable[[T], R],
    on_done: Callable[[T, R], None] | None = None,
    *,
    workers: int = DEFAULT_WORKERS,
) -> dict[T, R]:
    """Run ``work(item)`` for every item, each once its dependencies finished.

    A dependency counts as finished whether it succeeded or not; what a
    failure means is the caller's call. ``on_done`` runs in the calling
    thread, in the order the tasks finish, so it can print without
    interleaving. Dependencies outside *items* are ignored. If the remaining
    items wait on each other (a cycle), they run one at a time in the order
    given. An exception raised by ``work`` propagates once running tasks end.
    """
    order = list(items)
    pending = {item: set(deps.get(item, ())) & set(order) for item in order}
    results: dict[T, R] = {}
    if not order:
        return results

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(order)))) as pool:
        running: dict[Future, T] = {}

        def start_ready() -> None:
            ready = [i for i in order if i in pending and not pending[i]]
            if not ready and not running and pending:
                ready = [next(i for i in order if i in pending)]
            for item in ready:
                del pending[item]
                running[pool.submit(work, item)] = item

        start_ready()
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in [f for f in running if f in done]:
                item = running.pop(future)
                result = future.result()
                results[item] = result
                for waiting in pending.values():
                    waiting.discard(item)
                if on_done is not None:
                    on_done(item, result)
            start_ready()
    return results
