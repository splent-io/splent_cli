"""product:resolve clones the missing pinned features several at once."""

import threading
import time
from unittest.mock import patch

import click

from splent_cli.commands.product import product_resolve


def _run(missing, fake_clone):
    @click.command()
    @click.pass_context
    def caller(ctx):
        caller.codes = product_resolve._clone_missing(ctx, missing)

    with patch.object(product_resolve, "feature_clone", fake_clone):
        caller.main([], standalone_mode=False)
    return caller.codes


def test_clones_overlap_up_to_the_cap_and_keep_their_codes():
    lock = threading.Lock()
    running = {"now": 0, "peak": 0}

    @click.command("feature:clone")
    @click.argument("full_name")
    def fake_clone(full_name):
        with lock:
            running["now"] += 1
            running["peak"] = max(running["peak"], running["now"])
        time.sleep(0.1)
        with lock:
            running["now"] -= 1
        if full_name.endswith("bad@v1"):
            raise SystemExit(1)

    missing = [(f"/cache/f{i}", f"ns/f{i}@v1") for i in range(6)]
    missing.append(("/cache/bad", "ns/bad@v1"))

    codes = _run(missing, fake_clone)

    assert running["peak"] == product_resolve.MAX_PARALLEL_CLONES
    assert codes["/cache/bad"] == 1
    assert all(codes[f"/cache/f{i}"] == 0 for i in range(6))


def test_a_clone_that_exits_without_a_code_counts_as_failed():
    @click.command("feature:clone")
    @click.argument("full_name")
    def fake_clone(full_name):
        raise SystemExit("could not reach the forge")

    assert _run([("/cache/x", "ns/x@v1")], fake_clone) == {"/cache/x": 1}
