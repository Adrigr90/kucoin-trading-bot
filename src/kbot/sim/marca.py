"""The progress of each channel, the ordering mark W and the release of an observation
(02 §7.2.3).

* An event channel (trades, books) advances by time: ``min(t, p + V) - L``, with ``p`` the
  ``disponible_en`` of its last proof of life at ``t``. It is ``t - L`` while that proof is at
  most V old, and freezes at ``p + V - L`` when the channel goes quiet, so it never goes back.
  Without any proof it has no progress.
* A periodic channel (the mark) advances with each value, to the greatest τ received by ``t``,
  and freezes when it goes quiet.
* ``W(t)`` is the least progress of the channels the live positions and orders need; one of
  them without progress leaves no mark, and nothing is released.
* An observation is released at the first instant ``t`` with ``W(t) >= τ`` and
  ``disponible_en <= t``: its ``t_lib``. W only changes at an arrival (a proof, a value) or
  when an event channel catches up with τ (``t = τ + L``), so ``t_lib`` is the first of those
  instants, from ``disponible_en`` on, that meets both conditions.
* **A gap of an event channel** (F5-E3, 02 §7.3.6): a disconnection whose last proof is ``a``,
  known at ``d`` and reconnected at ``r``. Its minutes are those touching ``(a - L, r]``. Before
  ``d`` nothing changes; from ``d`` the progress is ``max(P_d, f)``: ``P_d = min(d, a + V) - L``
  is what it had reached at ``d``, frozen, and ``f`` the end of the last gap minute resolved
  without a jump from the first. A minute is resolved when its terminal candle is released,
  at the candle's ``disponible_en`` and without waiting for W, and only within 24 h of the
  end of the minute (§7.2.8: after that only the owner resolves it). Once the minute of ``r``
  is resolved, the proofs rule again, never below the end of that minute.
* **A credited minute of a gap** (02 §7.6.4) is resolved too, without operations, from when its
  credit was recorded. If a trade of it is known later, it is unresolved again from then on, as if
  it had never been credited, until its candle comes. What the progress had reached stays: it never
  goes back, and what was released with it was booked. One that the owner declared empty (02 §7.6.6)
  is resolved like it, for one position, and it only can be once the 24 h of its candle are over.
"""

from __future__ import annotations

import itertools
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import Self

MINUTO = timedelta(minutes=1)
PLAZO_RELLENO = timedelta(hours=24)  # §7.2.8: the candles of a gap, within 24 h


class MarcaError(ValueError):
    """Channels the mark cannot be computed from."""


def _sorted(values: Sequence[datetime], what: str) -> None:
    if any(b < a for a, b in itertools.pairwise(values)):
        raise MarcaError(f"{what} in the order of their disponible_en")


def _minuto(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class Acreditado:
    """A minute that the public list shows without trades (02 §7.6.4), or that the owner declared
    so (``declarado``, §7.6.6): from when it counts, and until when, if a trade of it was known
    later."""

    minuto: datetime
    desde: datetime
    hasta: datetime | None = None
    declarado: bool = False

    def vale(self, t: datetime) -> bool:
        return self.desde <= t and (self.hasta is None or t < self.hasta)

    @property
    def a_tiempo(self) -> bool:
        """A list, as a candle, only counts within 24 h. What the owner declares, after them."""
        return self.declarado or admitida(self.minuto, self.desde)

    @property
    def desmentido(self) -> datetime | None:
        """When it stopped counting, if it ever counted."""
        return self.hasta if self.hasta is not None and self.desde < self.hasta else None


@dataclass(frozen=True, slots=True)
class Hueco:
    """A disconnection of an event channel (02 §7.3.6): its last proof ``a``, when it was
    known ``d``, its reconnection ``r`` (None while it lasts), the terminal candles of its
    minutes as (minute, disponible_en), and its credited minutes."""

    a: datetime
    d: datetime
    r: datetime | None = None
    velas: tuple[tuple[datetime, datetime], ...] = ()
    acreditados: tuple[Acreditado, ...] = ()

    def __post_init__(self) -> None:
        if self.d < self.a or (self.r is not None and self.r < self.d):
            raise MarcaError("a gap is known after its last proof and reconnected after that")
        minutes = [m for m, _ in self.velas] + [x.minuto for x in self.acreditados]
        if any(m != _minuto(m) for m in minutes):
            raise MarcaError("a candle of a gap is a whole minute, and so is a credit")

    def minutos(self, L: timedelta) -> tuple[datetime, datetime | None]:
        """The first minute of the gap and the last (None while it lasts)."""
        return _minuto(self.a - L), None if self.r is None else _minuto(self.r)

    def _con_vela(self, t: datetime) -> set[datetime]:
        """The minutes whose candle counts at ``t``."""
        return {m for m, disponible in self.velas if disponible <= t and admitida(m, disponible)}

    def resuelto_hasta(self, t: datetime, L: timedelta) -> datetime | None:
        """The end of the last minute resolved at ``t`` without a jump from the first."""
        first, last = self.minutos(L)
        released = self._con_vela(t) | {
            x.minuto for x in self.acreditados if x.vale(t) and x.a_tiempo
        }
        minute, end = first, None
        while minute in released and (last is None or minute <= last):
            end = minute + MINUTO
            minute = end
        return end

    def resuelto(self, t: datetime, L: timedelta) -> bool:
        _, last = self.minutos(L)
        end = self.resuelto_hasta(t, L)
        return (
            last is not None
            and self.r is not None
            and self.r <= t
            and end is not None
            and (end > last)
        )

    def cierre(self, L: timedelta) -> tuple[datetime | None, datetime]:
        """When it is resolved for good, None if it is not, and the end of its last minute. A
        credit that a trade denied later does not count here."""
        first, last = self.minutos(L)
        if last is None or self.r is None:
            return None, datetime.max.replace(tzinfo=self.a.tzinfo)
        given = [v for v in self.velas if admitida(*v)]
        given += [(x.minuto, x.desde) for x in self.acreditados if x.hasta is None and x.a_tiempo]
        came = dict(sorted(given, reverse=True))  # the first one of each
        minutes = [first + k * MINUTO for k in range((last - first) // MINUTO + 1)]
        whole = all(m in came for m in minutes)
        return max(self.r, *(came[m] for m in minutes)) if whole else None, last + MINUTO

    def conocido(self, t: datetime) -> Hueco:
        """What was known of it at ``t``."""
        r = self.r if self.r is not None and self.r <= t else None
        credits = tuple(
            replace(x, hasta=x.hasta if x.hasta is not None and x.hasta <= t else None)
            for x in self.acreditados
            if x.desde <= t
        )
        return replace(
            self, r=r, velas=tuple(v for v in self.velas if v[1] <= t), acreditados=credits
        )

    def desmentidos(self, t: datetime) -> tuple[Acreditado, ...]:
        """Its credits undone by ``t`` of minutes without their candle."""
        come = self._con_vela(t)
        found = (x for x in self.acreditados if x.desmentido is not None and x.desmentido <= t)
        return tuple(x for x in found if x.minuto not in come)

    def sin(self, minuto: datetime) -> Hueco:
        """The same, had that minute not been credited."""
        return replace(self, acreditados=tuple(x for x in self.acreditados if x.minuto != minuto))


def admitida(minuto: datetime, disponible_en: datetime) -> bool:
    """A candle of a gap counts by itself, for the cursor and for the engine, only if it came
    within 24 h of the end of its minute, that instant included (§7.2.8, F5E3-06); later, it is
    evidence for the owner and nothing else (F5E3A-01)."""
    return disponible_en <= minuto + MINUTO + PLAZO_RELLENO


@dataclass(frozen=True, slots=True)
class CanalSucesos:
    """An event channel: the ``disponible_en`` of its proofs of life, in order, and its gaps
    (F5-E3), in the order of their last proof."""

    nombre: str
    pruebas: tuple[datetime, ...]
    huecos: tuple[Hueco, ...] = ()

    def __post_init__(self) -> None:
        _sorted(self.pruebas, "the proofs of a channel")
        if any(
            b.a < a.a or (a.r is not None and b.a < a.r) for a, b in itertools.pairwise(self.huecos)
        ):
            raise MarcaError("the gaps of a channel in order, one after the other")

    def llegadas(self) -> tuple[datetime, ...]:
        extra = [h.d for h in self.huecos] + [d for h in self.huecos for _, d in h.velas]
        extra += [x.desde for h in self.huecos for x in h.acreditados]
        return tuple(sorted({*self.pruebas, *extra, *self.desmentidos()}))

    def desmentidos(self) -> list[datetime]:
        """When a credit of its gaps stopped counting."""
        found = (x.desmentido for h in self.huecos for x in h.acreditados)
        return [at for at in found if at is not None]

    def conocido(self, t: datetime) -> CanalSucesos:
        """What was known of it at ``t``."""
        return replace(
            self,
            pruebas=tuple(p for p in self.pruebas if p <= t),
            huecos=tuple(h.conocido(t) for h in self.huecos if h.d <= t),
        )


@dataclass(frozen=True, slots=True)
class CanalPeriodico:
    """A periodic channel: each value as (τ, disponible_en), in the order of arrival."""

    nombre: str
    valores: tuple[tuple[datetime, datetime], ...]

    def __post_init__(self) -> None:
        _sorted([d for _, d in self.valores], "the values of a channel")

    def llegadas(self) -> tuple[datetime, ...]:
        return tuple(d for _, d in self.valores)

    def conocido(self, t: datetime) -> CanalPeriodico:
        """What was known of it at ``t``."""
        return replace(self, valores=tuple(v for v in self.valores if v[1] <= t))


Canal = CanalSucesos | CanalPeriodico


def progreso(canal: Canal, t: datetime, L: timedelta, V: timedelta) -> datetime | None:
    """The progress of ``canal`` at ``t``, or None if it has none yet. It never goes back: where a
    credit stops counting, what had been reached until then stays."""
    if isinstance(canal, CanalPeriodico):
        return _progreso(canal, t, L, V)
    before = [at - timedelta.resolution for at in canal.desmentidos() if at <= t]
    found = [_progreso(canal, at, L, V) for at in (*before, t)]
    return max((p for p in found if p is not None), default=None)


def sin_fuente(
    canal: CanalSucesos, t: datetime, L: timedelta, V: timedelta
) -> tuple[datetime, ...]:
    """The minutes of its gaps whose credit let the progress go on until a trade of them was known
    (02 §7.6.4), and that have no candle at ``t``. One that let nothing on is as if nobody had
    credited it: the gap was not known yet, or another minute held the progress. What it let on
    stays reached although another credit was denied before it (F5E2D-01)."""
    out = []
    for x in dict.fromkeys(x for hueco in canal.huecos for x in hueco.desmentidos(t)):
        never = replace(canal, huecos=tuple(h.sin(x.minuto) for h in canal.huecos))
        before = (x.desmentido or t) - timedelta.resolution
        if progreso(canal, before, L, V) != progreso(never, before, L, V):
            out.append(x.minuto)
    return tuple(out)


def _progreso(canal: Canal, t: datetime, L: timedelta, V: timedelta) -> datetime | None:
    """The progress of ``canal`` with what counts at ``t``."""
    if isinstance(canal, CanalSucesos):
        n = bisect_right(canal.pruebas, t)
        if n == 0:
            return None
        base = min(t, canal.pruebas[n - 1] + V) - L
        suelo = None  # what the gaps known leave as reached: it never goes back
        for hueco in canal.huecos:
            if hueco.d > t:
                break  # not known yet: nothing changes
            frozen = min(hueco.d, hueco.a + V) - L
            end = hueco.resuelto_hasta(t, L)
            reached = frozen if end is None else max(frozen, end)
            suelo = reached if suelo is None else max(suelo, reached)
            if not hueco.resuelto(t, L):
                return suelo
        # all resolved: the proofs rule again, never below the end of the minute of r
        return base if suelo is None else max(base, suelo)
    seen = [tau for tau, disponible in canal.valores if disponible <= t]
    return max(seen) if seen else None


def marca(canales: Sequence[Canal], t: datetime, L: timedelta, V: timedelta) -> datetime | None:
    """``W(t)``: the least progress of the channels needed; None if one has none."""
    if not canales:
        raise MarcaError("a mark needs the channels of the live positions and orders")
    values = [progreso(canal, t, L, V) for canal in canales]
    if any(v is None for v in values):
        return None
    return min(v for v in values if v is not None)


def t_lib(
    tau: datetime,
    disponible_en: datetime,
    canales: Sequence[Canal],
    L: timedelta,
    V: timedelta,
) -> datetime | None:
    """The release of an observation: the first instant from ``disponible_en`` with
    ``W >= τ``; None if the channels known so far never reach it."""
    candidates = {disponible_en, tau + L}
    for canal in canales:
        candidates.update(canal.llegadas())
    for t in sorted(c for c in candidates if c >= disponible_en):
        w = marca(canales, t, L, V)
        if w is not None and w >= tau:
            return t
    return None


class Liberador:
    """The release of the observations of a set of channels (``t_lib``), for many of them.

    The progress of a channel never goes back, so the first instant at which it has reached a
    time is looked up by bisection. An event channel reaches ``tau`` at ``tau + L``, or with the
    first proof of life of ``tau + L - V`` or later if it comes after that; a gap known by then
    changes nothing if all its minutes were resolved and end before ``tau``."""

    def __init__(self, canales: Sequence[Canal], L: timedelta, V: timedelta) -> None:
        self.L, self.V = L, V
        self.avances: list[Callable[[datetime], datetime | None]] = []
        self.alcances = [
            self._periodico(canal) if isinstance(canal, CanalPeriodico) else self._sucesos(canal)
            for canal in canales
        ]

    def progreso(self, at: datetime) -> datetime | None:
        """The time that every channel had reached at an instant (``marca``)."""
        found = [avance(at) for avance in self.avances]
        known = [t for t in found if t is not None]
        return min(known) if len(known) == len(found) else None

    def _periodico(self, canal: CanalPeriodico) -> Callable[[datetime], datetime | None]:
        taus: list[datetime] = []  # the greatest one received by each arrival
        when: list[datetime] = []
        for tau, disponible in canal.valores:
            if not taus or tau > taus[-1]:
                taus.append(tau)
                when.append(disponible)

        def avance(at: datetime) -> datetime | None:
            n = bisect_right(when, at)
            return taus[n - 1] if n else None

        def alcance(tau: datetime) -> datetime | None:
            n = bisect_left(taus, tau)
            return when[n] if n < len(when) else None

        self.avances.append(avance)
        return alcance

    def _sucesos(self, canal: CanalSucesos) -> Callable[[datetime], datetime | None]:
        L, V = self.L, self.V
        self.avances.append(lambda at: progreso(canal, at, L, V))
        arrivals, proofs = canal.llegadas(), canal.pruebas
        gaps = [(h.d, *h.cierre(L)) for h in canal.huecos]

        def alcance(tau: datetime) -> datetime | None:
            alone = tau + L
            n = bisect_left(proofs, alone - V)
            if n < len(proofs):
                first = max(alone, proofs[n])
                if all(
                    known > first or (closed is not None and closed <= first and end < tau)
                    for known, closed, end in gaps
                ):
                    return first

            def reached(t: datetime) -> bool:
                done = progreso(canal, t, L, V)
                return done is not None and done >= tau

            n = bisect_left(arrivals, True, key=reached)
            came = arrivals[n] if n < len(arrivals) else None
            return alone if (came is None or alone < came) and reached(alone) else came

        return alcance

    def __call__(self, tau: datetime, disponible_en: datetime) -> datetime | None:
        out = disponible_en
        for alcance in self.alcances:
            when = alcance(tau)
            if when is None:
                return None
            out = max(out, when)
        return out


class Canales(tuple[Canal, ...]):
    """The channels of a market. What is looked up many times in them is worked out once."""

    def __new__(cls, items: Iterable[Canal] = ()) -> Self:
        return items if type(items) is cls else super().__new__(cls, items)

    @cached_property
    def en_orden(self) -> tuple[tuple[tuple[datetime, ...], tuple[datetime, ...]], ...]:
        """Of each channel, its arrivals and the times of its values, both in order."""
        return tuple(
            (c.llegadas(), tuple(sorted(tau for tau, _ in c.valores)))
            if isinstance(c, CanalPeriodico)
            else (c.llegadas(), ())
            for c in self
        )

    @cached_property
    def _liberadores(self) -> dict[tuple[timedelta, timedelta], Liberador]:
        return {}

    def liberador(self, L: timedelta, V: timedelta) -> Liberador:
        if (L, V) not in self._liberadores:
            self._liberadores[L, V] = Liberador(self, L, V)
        return self._liberadores[L, V]


__all__ = [
    "Acreditado",
    "Canal",
    "CanalPeriodico",
    "CanalSucesos",
    "Canales",
    "Hueco",
    "Liberador",
    "MarcaError",
    "marca",
    "progreso",
    "t_lib",
]
