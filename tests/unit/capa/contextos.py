"""The decimal contexts in which a caller may read the snapshot: it must be the same in all of
them (02 §7.5.16, F5E5B-01)."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Context, Inexact, Rounded, localcontext

CONTEXTOS = tuple(
    itertools.product((3, 28, 60, 80), (ROUND_DOWN, ROUND_UP, ROUND_HALF_EVEN), (False, True))
)


@contextmanager
def contexto(precision: int, rounding: str, traps: bool) -> Iterator[None]:
    given = Context(prec=precision, rounding=rounding)
    given.traps[Inexact] = given.traps[Rounded] = traps
    with localcontext(given):
        yield
