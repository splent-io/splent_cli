"""Tasks run at the same time unless one has to wait for another."""

import threading
import time

from splent_cli.utils import dag


def test_independent_tasks_overlap():
    both_running = threading.Barrier(2, timeout=5)

    def work(item):
        both_running.wait()
        return item

    assert dag.run(["a", "b"], {}, work) == {"a": "a", "b": "b"}


def test_a_task_waits_for_what_it_depends_on():
    log = []

    def work(item):
        log.append(f"start {item}")
        time.sleep(0.05)
        log.append(f"end {item}")
        return True

    dag.run(["b", "a"], {"b": {"a"}}, work)
    assert log.index("end a") < log.index("start b")


def test_on_done_runs_in_the_calling_thread_as_tasks_finish():
    caller = threading.get_ident()
    seen = []

    def on_done(item, result):
        seen.append((item, result, threading.get_ident() == caller))

    dag.run(["x", "y"], {"y": {"x"}}, lambda i: i * 2, on_done)
    assert seen == [("x", "xx", True), ("y", "yy", True)]


def test_a_failed_dependency_still_lets_the_rest_run():
    def work(item):
        return item != "a"

    assert dag.run(["a", "b"], {"b": {"a"}}, work) == {"a": False, "b": True}


def test_a_cycle_runs_in_the_given_order():
    order = []
    dag.run(["a", "b"], {"a": {"b"}, "b": {"a"}}, lambda i: order.append(i))
    assert order == ["a", "b"]


def test_restrict_follows_paths_through_items_left_out():
    deps = {"web": {"glue"}, "glue": {"cache"}, "cache": set()}
    assert dag.restrict(["web", "cache"], deps) == {"web": {"cache"}, "cache": set()}


def test_chain_runs_everything_in_order():
    assert dag.chain(["a", "b", "c"]) == {"a": set(), "b": {"a"}, "c": {"b"}}
