"""The order of the events of a position, its components and their branches (02 §7.2.6).

The order of two events is known only:

* in one channel with a continuous sequence, by the sequence (a ``secuencia`` is given only
  when it is continuous);
* by the convention of §7.1, declared and not proved: two events whose instants, widened by
  ±δ, fall in different minutes are taken in the order of their minutes. An instant whose
  widening crosses a minute touches two minutes; it is ordered by minutes with another event
  only if every minute it touches comes before (or after) every minute the other touches;
* by the causal order, which no branch breaks (``antes``: the events that come first).

The order between different channels with the four conditions of §3.6 is never available
today. The known orders are closed transitively; two events whose order is still unknown may
compete, and the pairs that may compete join their events into components. The branches of a
component are all the orderings of its events that respect the known orders; those that only
swap two neighbours that do not compete are the same branch. ``B_ramas`` is a limit of the
computation: a component with more branches is not enumerated nor trimmed, it stays unbounded
(None). Two rules that disagree on a pair, or known orders that close into a cycle, are
inconsistent data and raise ``OrdenError``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta


class OrdenError(ValueError):
    """Events whose known orders contradict each other."""


@dataclass(frozen=True, slots=True)
class Suceso:
    id: str
    instante: datetime  # t_eco: the τ of the observation, or t_x
    canal: str | None = None
    secuencia: int | None = None  # only within a continuous sequence of its channel
    antes: frozenset[str] = field(default_factory=frozenset)  # causal predecessors


def _minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _minutes_of_widened(moment: datetime, delta: timedelta) -> tuple[datetime, datetime]:
    """The first and the last minute that the instant, widened by ±δ, touches."""
    return _minute(moment - delta), _minute(moment + delta)


def compite_hasta(moment: datetime, delta: timedelta) -> datetime:
    """The last instant that is not known to come after ``moment``: an event there still touches
    a minute that ``moment`` touches, each widened by ±δ (``orden_directo``)."""
    return _minute(moment + delta) + timedelta(minutes=1) + delta - timedelta(microseconds=1)


def compite_desde(moment: datetime, delta: timedelta) -> datetime:
    """The first instant that is not known to come before ``moment``: the other end of
    ``compite_hasta``."""
    return _minute(moment - delta) - delta


def orden_directo(a: Suceso, b: Suceso, delta: timedelta) -> int | None:
    """-1 if ``a`` comes first, 1 if ``b`` does, None if no rule says it (before closure).

    Two rules that both apply and disagree are inconsistent data, not a choice."""
    verdicts: set[int] = set()
    if a.id in b.antes:
        verdicts.add(-1)
    if b.id in a.antes:
        verdicts.add(1)
    if a.canal is not None and a.canal == b.canal and None not in (a.secuencia, b.secuencia):
        if a.secuencia == b.secuencia:
            raise OrdenError(f"{a.id} and {b.id} share a sequence number")
        verdicts.add(-1 if a.secuencia < b.secuencia else 1)  # type: ignore[operator]
    (a_lo, a_hi), (b_lo, b_hi) = (
        _minutes_of_widened(a.instante, delta),
        _minutes_of_widened(b.instante, delta),
    )
    if a_hi < b_lo:
        verdicts.add(-1)
    elif b_hi < a_lo:
        verdicts.add(1)
    if len(verdicts) > 1:
        raise OrdenError(f"the known orders of {a.id} and {b.id} contradict each other")
    return verdicts.pop() if verdicts else None


def cierre(sucesos: Sequence[Suceso], delta: timedelta) -> dict[str, set[str]]:
    """For each event, the events known to come after it (transitively)."""
    ids = [s.id for s in sucesos]
    if len(set(ids)) != len(ids):
        raise OrdenError("each event has its own id")
    after: dict[str, set[str]] = {i: set() for i in ids}
    for i, a in enumerate(sucesos):
        for b in sucesos[i + 1 :]:
            known = orden_directo(a, b, delta)
            if known == -1:
                after[a.id].add(b.id)
            elif known == 1:
                after[b.id].add(a.id)
    changed = True
    while changed:
        changed = False
        for i in ids:
            reach = set(after[i])
            for j in after[i]:
                reach |= after[j]
            if reach != after[i]:
                after[i] = reach
                changed = True
    for i in ids:
        if i in after[i]:
            raise OrdenError(f"the known orders put {i} before itself")
    return after


def componentes(
    sucesos: Sequence[Suceso],
    delta: timedelta,
    cambia: Callable[[Suceso, Suceso], bool] | None = None,
) -> list[list[Suceso]]:
    """The components of more than one event: the connected classes of the pairs that
    compete, in the order of the events given.

    A pair competes if its order stays unknown after the closure and ``cambia`` says that its
    order changes the result or the residual state; without ``cambia`` every such pair is
    taken to compete (more branches, never fewer)."""
    after = cierre(sucesos, delta)
    parent = {s.id: s.id for s in sucesos}

    def root(i: str) -> str:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(sucesos):
        for b in sucesos[i + 1 :]:
            unknown = b.id not in after[a.id] and a.id not in after[b.id]
            if unknown and (cambia is None or cambia(a, b)):
                parent[root(a.id)] = root(b.id)
    groups: dict[str, list[Suceso]] = {}
    for s in sucesos:
        groups.setdefault(root(s.id), []).append(s)
    return [g for g in groups.values() if len(g) > 1]


def _extensions(
    ids: Sequence[str],
    after: dict[str, set[str]],
    libres: Callable[[str, str], bool],
    word: tuple[str, ...] = (),
) -> Iterator[tuple[str, ...]]:
    """Every ordering of ``ids`` that respects the known orders, in the order of the ids given.
    Of those that only swap neighbours that are free (``libres``), the first: the one where no
    event could go before a later one of ``ids`` past free events only."""
    if len(word) == len(ids):
        yield word
        return
    for n, i in enumerate(ids):
        if i in word or any(i in after[j] for j in ids if j != i and j not in word):
            continue  # there already, or something still pending comes before it
        for j in reversed(word):
            if not libres(i, j):
                yield from _extensions(ids, after, libres, (*word, i))
                break
            if ids.index(j) > n:
                break
        else:
            yield from _extensions(ids, after, libres, (*word, i))


def ramas(
    componente: Sequence[Suceso],
    todos: Sequence[Suceso],
    delta: timedelta,
    limite: int,
    compiten: Callable[[str, str], bool] | None = None,
) -> list[tuple[str, ...]] | None:
    """The branches of a component: every ordering of its events that respects the known
    orders among all the events of the position, once for those that only swap neighbours that
    do not compete (``compiten``, by their ids; without it, any two do). None if there are more
    than ``limite``."""
    if limite < 1:
        raise OrdenError("B_ramas is at least 1")
    after = cierre(todos, delta)

    def libres(i: str, j: str) -> bool:
        known = i in after[j] or j in after[i]
        return compiten is not None and not known and not compiten(i, j)

    out: list[tuple[str, ...]] = []
    for branch in _extensions([s.id for s in componente], after, libres):
        out.append(branch)
        if len(out) > limite:
            return None
    return out


__all__ = [
    "OrdenError",
    "Suceso",
    "cierre",
    "componentes",
    "orden_directo",
    "ramas",
]
