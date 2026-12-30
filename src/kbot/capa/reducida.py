"""What a life has to read of the market to know the same as with all of it (``02`` §7.2.12,
point 13, and §7.5.19).

An operation that crosses nothing can be what the stop looks at when a level begins, or the
witness that something had happened before a decision; the rest changes nothing. The same goes for
the marks that cannot liquidate and for the books of before anything can go out. Here is decided
what is asked for; the base answers (``kbot.capa.repeticion``), and the tests, with a market in
memory, that gives the same questions the same answers.

**Reading more changes nothing**, so what is asked for goes by whole spans. **Nothing is chosen
with what is open today:** the free line replays from the entry, and its state is the one that
everything else comes from."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol

from kbot.sim.libros import LibroRecibido
from kbot.sim.motor import Fijado, Mercado, Plan, ValorMark, Variante, minutos_vela, simular
from kbot.sim.ordenes import (
    Operacion,
    VelaLast,
    disparo_stop,
    disparo_stop_velas,
    vela_atraviesa,
)
from kbot.sim.posicion import FundingTk, Posicion, alcance
from kbot.sim.resultado import Series
from kbot.sim.tiempos import Tiempos

MINUTO: Final = timedelta(minutes=1)
DE_UN_LIBRO: Final = re.compile(r"(?:^|:)libro:([^:]+)")  # as ``kbot.sim.lote`` names its fills
SIEMPRE: Final = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Cruces:
    """The prices that cross an order: from ``arriba`` up and from ``abajo`` down. At the price of
    the target itself nothing is crossed yet, and reading it too changes nothing."""

    arriba: Decimal | None
    abajo: Decimal | None


type Tramos = Sequence[tuple[datetime, datetime]]


class Fuente(Protocol):
    """The operations and the books of an instrument, released by the cut."""

    def importan(
        self, cruces: Cruces, minutos: Collection[datetime], tramos: Tramos
    ) -> Iterable[Operacion]:
        """Those that cross an order, all of those minutes, and all of those spans of time,
        whenever they came."""

    def variantes(self) -> Iterable[Variante]:
        """All the versions of those found until now that came with more than one."""

    def tramo(self, tau: datetime, recibida: datetime) -> Iterable[Operacion]:
        """Those of ``tau`` or later received by that instant, by any of their versions."""

    def primera(self, tau: datetime) -> datetime | None:
        """An instant by which one of ``tau`` or later that came with one version only was
        released, if any was; None if none came."""

    def ultima(self, at: datetime, fuera: Collection[datetime]) -> datetime | None:
        """The time of one released by ``at``, the later the better, and of none of the minutes
        ``fuera``; None if there is none."""

    def libro(self, at: datetime) -> LibroRecibido | None:
        """The last one received by then, valid or not."""

    def libros(self, entrada: datetime, desde: datetime) -> Iterable[LibroRecibido]:
        """The last one received by ``entrada``, the last one by ``desde`` and all the later ones,
        valid or not, each once and in the order of their reception. ``desde`` may be before
        ``entrada``."""


def dudosos(series: Series, hasta: datetime) -> tuple[datetime, ...]:
    """The minutes of the last that may give more than one world (``alternativas.mundos``)."""
    return tuple(
        sorted(
            minute
            for minute, said in series.last.items()
            if minute <= hasta
            and (said.estado == "discrepante" or said.terminal == "sin_operaciones_probable")
        )
    )


def apoyos(fijado: Iterable[Fijado], corregidos: Collection[str]) -> frozenset[str]:
    """The books that what is booked rests on, and those of the lines that its corrections moved
    to. The free line may not use them any more, and go out later: they are still answered for,
    each up to the next one (``cierre.ranuras``)."""
    names = [name for done in fijado for name, *_ in done.sucesos]
    return frozenset((*corregidos, *(x[1] for x in map(DE_UN_LIBRO.search, names) if x)))


def cruces(plan: Plan, direccion: int, hasta: datetime) -> Cruces:
    levels = [plan.stop, *(n.nivel for n in plan.stops if n.desde <= hasta)]
    if direccion == 1:
        return Cruces(plan.objetivo, max(levels))
    return Cruces(min(levels), plan.objetivo)


def _juntos(spans: Iterable[tuple[datetime, datetime]]) -> Tramos:
    """The spans that overlap, as one."""
    done: list[tuple[datetime, datetime]] = []
    for tau, until in sorted(spans):
        if done and tau <= done[-1][1]:
            done[-1] = (done[-1][0], max(done[-1][1], until))
        else:
            done.append((tau, until))
    return done


def _operaciones(
    fuente: Fuente,
    base: Mercado,
    plan: Plan,
    direccion: int,
    miradas: Sequence[datetime],
    tiempos: Tiempos,
    hasta: datetime,
    dudas: Sequence[datetime],
) -> tuple[Operacion, ...]:
    """Those that cross an order and those of each doubtful minute; the witness of each of them,
    of each doubtful minute and of each candle that crosses the target; and the last one released
    at each look of the stop. And whatever came later that says to be of between that last one and
    its look: it may be another version of one of before, and then the last one is in doubt
    (F5E5B-09). A witness with two versions may say two things (F5E5B-10): all of them are read up
    to one with a single version, that says the same whatever the others say."""
    # The stop does not look at one of a minute that a gap leaves to its candle, unless it was
    # released before the gap was known.
    de_vela = minutos_vela(base, hasta, tiempos.L) or {}
    looks = []
    for at in miradas:
        looks.append((fuente.ultima(at, ()) or SIEMPRE, at))
        if de_vela:
            looks.append((fuente.ultima(at, de_vela) or SIEMPRE, at))
    kept = list(fuente.importan(cruces(plan, direccion, hasta), dudas, _juntos(looks)))
    # One that waited for its channel is its own witness: no later one is released before it.
    # One that came late may have it in another, that came before it.
    spans = [(o.tau, o.disponible_en) for o in kept if o.t_lib == o.disponible_en]
    ends = [minute + MINUTO for minute in dudas]
    ends += [v.minuto + MINUTO for v in base.velas if _cruza(v, plan, direccion)]
    for end in ends:
        spans.append((end, fuente.primera(end) or hasta))
    found = {(o.tau, o.secuencia): o for o in kept}
    for tau, until in _juntos(spans):
        for o in fuente.tramo(tau, until):
            found.setdefault((o.tau, o.secuencia), o)
    return tuple(found[k] for k in sorted(found))


def _cruza(vela: VelaLast, plan: Plan, direccion: int) -> bool:
    return plan.objetivo is not None and vela_atraviesa(direccion, plan.objetivo, vela)


def _marks(
    marks: Sequence[ValorMark], base: Mercado, plan: Plan, entrada: Posicion, t_x: datetime,
    hasta: datetime,
) -> tuple[ValorMark, ...]:  # fmt: skip
    """Those that can liquidate with any of the fundings of the life, those of each T_k, and the
    witness of each of them: the first released of those not before it."""
    if entrada.spot or plan.r_mod is None:
        return ()
    taus = [m.tau for m in marks]
    start = bisect_left(taus, t_x)
    known = {*base.tks, *(f.t_k for f in base.funding)}
    tks = sorted(t for t in known if t_x < t <= hasta)
    rates = {f.t_k: f.tasa for f in base.funding}
    values = {m.tau: m.valor for m in marks[start:]}
    # Of a mark that did not come, or that came after its T_k was settled without it (02 §7.6.5),
    # the end that moves the margin the most, whether the position pays or is paid.
    for around in base.sin_mark:
        high = around.intervalo()[1]
        values[around.t_k] = max(high, values.get(around.t_k, high))
    # A T_k may be settled with the declared rate and with the true one (02 §7.6.6): with both at
    # once the margin moves no less than with any of them.
    due = [(t, rates.get(t)) for t in tks]
    due += [(f.t_k, f.tasa) for f in base.declaradas if f.t_k in tks]
    reach = alcance(entrada, plan.r_mod, [FundingTk("", t, r, values.get(t)) for t, r in due])
    if reach is None:
        return ()
    top, settled = reach.tope(), set(tks)
    long = entrada.direccion == 1
    kept: set[int] = set()
    asked = {bisect_left(taus, t, start) for t in tks}
    for i in range(start, len(marks)):
        value = marks[i].valor
        if taus[i] in settled or top is None or (value <= top if long else value >= top):
            kept.add(i)
    # From the last one to the first: the witness of all those not after it.
    first = None
    for i in range(len(marks) - 1, start - 1, -1):
        if first is None or (marks[i].t_lib, i) < (marks[first].t_lib, first):
            first = i
        if i in kept or i in asked:
            asked.discard(i)
            kept.add(first)
    return tuple(marks[i] for i in sorted(kept))


def reducir(
    fuente: Fuente,
    base: Mercado,
    marks: Sequence[ValorMark],
    posicion: Posicion,
    plan: Plan,
    tiempos: Tiempos,
    q: timedelta,
    b_ramas: int,
    hasta: datetime,
    dudas: Sequence[datetime] = (),
    apoyo: datetime | None = None,
) -> Mercado:
    """The market of a life at ``hasta``. ``base`` brings whole all that is not an operation, a
    mark or a book; ``marks``, the ones released, in their order; ``posicion`` is the one before
    its entry, and ``apoyo``, when the first book of those of ``apoyos`` was received."""
    t_x = plan.t_d + tiempos.lam
    t_con = t_x + tiempos.c
    niveles = tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)
    ops = _operaciones(
        *(fuente, base, plan, posicion.direccion, (t_con, *(at for at, _ in niveles))),
        *(tiempos, hasta, dudas),
    )
    # The entry as it was, with its book: what was open then gives the reach of the marks.
    book = fuente.libro(t_x)
    alone = replace(base, libros=() if book is None else (book,))
    entrada = simular(posicion, plan, alone, tiempos, q, t_con, b_ramas)
    supervised = t_con, posicion.direccion, plan.stop, niveles
    found = (
        disparo_stop(ops, *supervised, plan.frescura),
        disparo_stop_velas(base.velas, *supervised),
    )
    # The first instant at which the life can go out.
    out = [x.instante for x in found if x is not None]
    out += [s.t_d for s in plan.salidas] + list(dudas)
    out += [t_con] if entrada.disparo is not None else []
    out += [apoyo] if apoyo is not None else []
    return replace(
        base,
        operaciones=ops,
        marks=_marks(marks, base, plan, entrada.posicion, t_x, hasta),
        libros=tuple(fuente.libros(t_x, min([hasta, *out]))),
        variantes=tuple(fuente.variantes()),
    )


__all__ = ["Cruces", "Fuente", "apoyos", "cruces", "dudosos", "reducir"]
