"""Trying upgrades on a product, and telling apart the ones that break it.

feature:upgrade tries a planned set of upgrades against product:validate,
product:upgrade against everything the running product can prove. Both
try the whole set first. When it fails, :func:`largest_passing` keeps as
many upgrades as pass together, splitting the set in halves the way delta
debugging does: a half that passes is kept whole in one try, and only a
half that fails is split again. One culprit among n costs about 2·log₂(n)
tries instead of n.

The order is the dependency order of the contracts, so a feature is tried
after the features it requires, at the versions already kept. Within that
order the suspects go last: the upgrades of the features whose tests
failed, and of the features that require them. The halves without them
then pass whole.

Every set tried is remembered, so none is tried twice: the last upgrade of
a set that failed whole, after all the others passed, is known to be the
one without trying it again.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import Protocol, TypeVar


class _Upgrade(Protocol):
    @property
    def feature(self): ...

    requires: tuple[str, ...]


U = TypeVar("U", bound=_Upgrade)


def dependency_order(upgrades: Sequence[U], *, last: Iterable[str] = ()) -> list[U]:
    """*upgrades*, each after the upgrades whose features it requires.

    Among the upgrades ready at each point, those whose feature is in
    *last* (short names) go after the others. Ties keep the order given. A
    cycle is broken in that order too, so every upgrade comes out once.
    """
    late = set(last)
    pending = list(upgrades)
    shorts = {u.feature.short for u in pending}
    done: set[str] = set()
    ordered: list[U] = []
    while pending:
        ready = [
            u for u in pending if all(r in done or r not in shorts for r in u.requires)
        ] or pending[:1]
        early = [u for u in ready if u.feature.short not in late]
        upgrade = (early or ready)[0]
        ordered.append(upgrade)
        done.add(upgrade.feature.short)
        pending.remove(upgrade)
    return ordered


def suspects(upgrades: Sequence[U], failing_features: Iterable[str]) -> set[str]:
    """Short names of the upgrades a failure in *failing_features* points at:
    those features themselves, and every upgrade that requires one of them,
    directly or not."""
    found = set(failing_features)
    changed = True
    while changed:
        changed = False
        for u in upgrades:
            if u.feature.short not in found and found & set(u.requires):
                found.add(u.feature.short)
                changed = True
    return found & {u.feature.short for u in upgrades}


class Tries:
    """``passes(candidate)``, asked at most once per set of upgrades."""

    def __init__(self, passes: Callable[[list[U]], bool]):
        self._passes = passes
        self.known: dict[frozenset[str], bool] = {}
        self.asked = 0

    @staticmethod
    def key(candidate: Sequence[U]) -> frozenset[str]:
        return frozenset(u.feature.name for u in candidate)

    def remember(self, candidate: Sequence[U], ok: bool) -> None:
        self.known[self.key(candidate)] = ok

    def __call__(self, candidate: list[U]) -> bool:
        key = self.key(candidate)
        if key not in self.known:
            self.asked += 1
            self.known[key] = self._passes(candidate)
        return self.known[key]


def largest_passing(
    upgrades: Sequence[U],
    tries: Tries,
    *,
    kept: Sequence[U] = (),
    on_step: Callable[[list[U], bool, list[U]], None] | None = None,
) -> tuple[list[U], list[U]]:
    """As many of *upgrades* as pass on top of *kept*, and the ones left out.

    ``on_step(group, ok, candidate)`` hears of every group tried, with the
    whole set it was tried in.

    *upgrades* come in the order to try them. A group is added whole when
    the product passes with it; otherwise it is split in halves, the first
    half tried before the second, until each upgrade that fails is alone.
    """
    accepted = list(kept)
    left: list[U] = []

    def add(group: list[U]) -> None:
        if not group:
            return
        candidate = accepted + group
        ok = tries(candidate)
        if on_step:
            on_step(group, ok, candidate)
        if ok:
            accepted.extend(group)
            return
        if len(group) == 1:
            left.append(group[0])
            return
        middle = (len(group) + 1) // 2
        add(group[:middle])
        add(group[middle:])

    add(list(upgrades))
    return accepted[len(kept) :], left


def accumulate(
    upgrades: Sequence[U],
    passes: Callable[[list[U]], bool],
    *,
    on_step: Callable[[U, bool], None] | None = None,
) -> tuple[list[U], list[U]]:
    """The upgrades kept and the ones left out, trying them one at a time.

    ``passes(candidate)`` tries the product with *candidate* applied on top
    of what it pins now. The caller has already seen the whole set fail.
    """
    kept: list[U] = []
    left: list[U] = []
    for upgrade in dependency_order(upgrades):
        ok = passes(kept + [upgrade])
        (kept if ok else left).append(upgrade)
        if on_step:
            on_step(upgrade, ok)
    return kept, left
