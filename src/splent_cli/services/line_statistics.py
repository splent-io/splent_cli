"""What a uniform sample of a product line says of the whole line.

Every product is as likely as any other to be in the sample, and none is in
it twice, so the failures in it follow a hypergeometric distribution. From
it come the products to test to find a failure that affects a part of the
line, and the part of the line that fails, with its margin. Nothing here is
approximated: in a line of thirty products, testing ten of them says more
than testing ten of a million.
"""

from __future__ import annotations

import math
from fractions import Fraction


def _none_of(total: int, bad: int, size: int) -> float:
    """The chance that SIZE products of TOTAL have none of the BAD ones."""
    if size > total - bad:
        return 0.0
    # Over the smaller of the two, which gives the same with fewer factors.
    few, many = sorted((size, bad))
    return math.exp(math.fsum(math.log1p(-many / (total - i)) for i in range(few)))


def _affected(total: int, share: float) -> int:
    """The products SHARE of the line is, at least one."""
    return max(1, math.ceil(Fraction(repr(share)) * total))


def size_to_find(total: int, share: float, confidence: float) -> int:
    """The products to test so that a failure in at least SHARE of the line
    shows in one of them, with CONFIDENCE. Both between 0 and 1."""
    bad = _affected(total, share)
    low, high = 1, total - bad + 1  # with these, one of the bad is in it
    if bad < total:
        # Taking the same product twice would need more, never fewer.
        repeated = math.log1p(-confidence) / math.log1p(-bad / total)
        high = min(high, math.ceil(repeated) + 1)
    while low < high:
        middle = (low + high) // 2
        if _none_of(total, bad, middle) <= 1 - confidence:
            high = middle
        else:
            low = middle + 1
    return low


def _at_most(total: int, bad: int, size: int, failed: int) -> float:
    """The chance of FAILED or fewer bad ones in the sample."""
    good = total - bad
    first, last = max(0, size - good), min(failed, size, bad)
    if first > last:
        return 0.0
    ways = _log_comb(bad, first) + _log_comb(good, size - first)
    ways -= _log_comb(total, size)
    chances = [math.exp(ways)]
    for x in range(first, last):
        ways += math.log((bad - x) * (size - x))
        ways -= math.log((x + 1) * (good - size + x + 1))
        chances.append(math.exp(ways))
    return min(math.fsum(chances), 1.0)


def _log_comb(n: int, k: int) -> float:
    k = min(k, n - k)
    # Factor by factor: with lgamma, a line of billions loses every digit.
    return math.fsum(math.log((n - i) / (i + 1)) for i in range(k))


def _most(total: int, size: int, failed: int, doubt: float) -> int:
    """The most bad products TOTAL can have for FAILED or fewer in the sample
    not to be rarer than DOUBT."""
    low, high = failed, total - (size - failed)
    while low < high:
        middle = (low + high + 1) // 2
        if _at_most(total, middle, size, failed) > doubt:
            low = middle
        else:
            high = middle - 1
    return low


def failing_products(
    total: int, size: int, failed: int, confidence: float
) -> tuple[int, int]:
    """Between how many and how many products of the line fail, when FAILED
    of the SIZE tested do. Without a failure, or with nothing else, only one
    end is in doubt and it takes it all."""
    doubt = 1 - confidence
    if 0 < failed < size:
        doubt /= 2
    most = _most(total, size, failed, doubt)
    # The products that pass, seen the same way, give the other end.
    fewest = total - _most(total, size, size - failed, doubt)
    return (0 if failed == 0 else fewest), (total if failed == size else most)
