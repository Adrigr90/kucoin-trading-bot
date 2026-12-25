"""Which settled funding rates to ask for, and when (02 §7.6.3).

The settled rate of a T_k appears in KuCoin's public history about a minute after it. The
simulator needs it to book the funding, and until then an exit near T_k leaves the account
without entries. So each T_k that the predicted rate announces is asked for from ``FIRST``
after it, every ``EVERY``, until it comes; after ``LIMIT`` only the hourly sweep goes on.
A pure library: the recorder asks and writes.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

FIRST = timedelta(seconds=50)
EVERY = timedelta(seconds=10)
LIMIT = timedelta(minutes=30)


class TasasEsperadas:
    """The T_k whose settled rate is still to come."""

    def __init__(self) -> None:
        self._next: dict[tuple[str, datetime], datetime] = {}  # when to ask for each one
        self._last: dict[str, datetime] = {}  # the last T_k of each contract that came

    def anunciada(self, symbol: str, funding_time: datetime) -> None:
        """The predicted rate says when the next settlement of ``symbol`` is."""
        if funding_time > self._last.get(symbol, datetime.min.replace(tzinfo=funding_time.tzinfo)):
            self._next.setdefault((symbol, funding_time), funding_time + FIRST)

    def llegada(self, symbol: str, funding_time: datetime) -> None:
        """Its settled rate came, from here or from the sweep. The ones before it are of the
        sweep: a contract settles in order."""
        self._last[symbol] = max(funding_time, self._last.get(symbol, funding_time))
        for key in [k for k in self._next if k[0] == symbol and k[1] <= funding_time]:
            del self._next[key]

    def pedir(
        self, now: datetime, symbols: Collection[str], most: int
    ) -> list[tuple[str, datetime]]:
        """What to ask for at ``now``, at most ``most``, the one waiting longest first. Each
        one is not asked again before ``EVERY``. One past its ``LIMIT``, or of a contract that
        is not one of ``symbols`` any more, is let go."""
        for key in [k for k in self._next if k[0] not in symbols or now >= k[1] + LIMIT]:
            del self._next[key]
        due = sorted((when, *key) for key, when in self._next.items() if when <= now)[:most]
        for _, symbol, funding_time in due:
            self._next[(symbol, funding_time)] = now + EVERY
        return [(symbol, funding_time) for _, symbol, funding_time in due]


__all__ = ["EVERY", "FIRST", "LIMIT", "TasasEsperadas"]
