"""The alternatives of the minutes of the windows (02 §7.2.6, §7.2.7; F5E2A-17).

A minute of a window of the last can leave what the order did open: a ``discrepante`` minute
whose two versions differ in the extreme the window uses, or a ``sin_operaciones_probable``
one, where the order could have acted with an operation that was never received. Each is
simulated, not assumed:

* **a version that crosses the level of the order** in a discard window: an operation at that
  extreme (at the level itself, for a minute without operations), released when it happens.
  For the stop, at each instant of the minute that changes the book of its first attempt; the
  order with the rest of the minute is enumerated by the components, because every event of
  the minute competes with it. For the target, one instant stands for the minute;
* **a version that does not cross it** in a crossing window: the operations of that minute
  that cross it are not confirmed, and the replay goes without them;
* **with candles,** the candle of the minute with the extreme of the other version (a candle
  at the level, for a minute without operations).

An alternative whose versions change nothing is bounded with a degenerate range. Otherwise it
is bounded if the line and every version have a result and the same complete residual state
(§7.2.6): its best and its worst are those of its versions, and the range of the result takes
the best of the line and of each alternative (``kbot.sim.resultado.rango``). Without a bound:
``falla`` and the account blocked (``kbot.sim.vivo``). If a version is worse than the line,
it is the one booked: the live mode moves the line to it with one correction.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from kbot.sim.lote import Futuros
from kbot.sim.motor import Mercado, Plan, Simulacion, simular
from kbot.sim.ordenes import (
    Operacion,
    VelaLast,
    objetivo_atravesado,
    primer_intento,
    stop_atravesado,
)
from kbot.sim.posicion import Posicion, estado_residual
from kbot.sim.resultado import Series, rango, ventanas
from kbot.sim.tiempos import Tiempos
from kbot.sim.ventanas import Dimension, Minuto, MinutoLast, Serie, Uso, Ventana, minuto_last

MINUTE = timedelta(minutes=1)
_MEDIO_MINUTO = timedelta(seconds=30)
_US = timedelta(microseconds=1)
# A price that crosses the target strictly, for a minute without operations: the fill of a
# target is at its own price, so any crossing price gives the same execution.
_PASO = Decimal("1E-18")
_SECUENCIA = -1  # an operation that was not received has no sequence of the channel

Supuesto = Operacion | VelaLast


@dataclass(frozen=True, slots=True)
class Alternativa:
    """The alternative of one minute of a window, judged against the line."""

    minuto: datetime
    motivo: str  # the order of the window: stop or objetivo
    acotada: bool
    mejor: Decimal | None = None  # with a bound: the best and the worst of its versions
    peor: Decimal | None = None
    # The worst version, if it is worse than the line: what the live mode books instead,
    # with what it adds to the market and what it takes away.
    linea: Simulacion | None = None
    supuestos: frozenset[Supuesto] = frozenset()
    descartados: frozenset[Supuesto] = frozenset()


def _floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _precio(value: str | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(value)


def con_supuestos(
    mercado: Mercado, supuestos: frozenset[Supuesto], descartados: frozenset[Supuesto]
) -> Mercado:
    """The market of a version: without what it does not confirm, with what it supposes."""
    if not supuestos and not descartados:
        return mercado
    ops = [o for o in mercado.operaciones if o not in descartados]
    ops += [s for s in supuestos if isinstance(s, Operacion)]
    velas = [v for v in mercado.velas if v not in descartados]
    velas += [s for s in supuestos if isinstance(s, VelaLast)]
    return replace(
        mercado,
        operaciones=tuple(sorted(ops, key=lambda o: (o.tau, o.secuencia))),
        velas=tuple(sorted(velas, key=lambda v: v.minuto)),
    )


def _instantes(minute: datetime, mercado: Mercado, tiempos: Tiempos, q: timedelta) -> list:
    """One instant of the minute for each first admissible book the stop's attempt would find
    (its ``t_x`` is the release plus ``q + lambda``): the admissible book changes only when a
    book arrives, a proof of life comes or expires, or the channel disconnects."""
    shift = q + tiempos.lam
    V = tiempos.V
    changes = [
        *(r.disponible_en for r in mercado.libros),
        *mercado.pruebas_libro,
        *(p + V for p in mercado.pruebas_libro),
        *(d.instante for d in mercado.desconexiones),
        *(d.disponible_en for d in mercado.desconexiones),
    ]
    points = {minute}
    for x in changes:
        for t in (x - shift, x - shift + _US):
            if minute <= t < minute + MINUTE:
                points.add(t)
    first: dict[str | None, datetime] = {}
    for t in sorted(points):
        attempt = primer_intento(
            mercado.libros, mercado.desconexiones, mercado.pruebas_libro, t + shift, V
        )
        first.setdefault(attempt.libro.book_id if attempt is not None else None, t)
    return sorted(first.values())


def _versiones(
    ventana: Ventana,
    minute: datetime,
    estado: MinutoLast,
    nivel: Decimal,
    direccion: int,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
) -> list[tuple[frozenset[Supuesto], frozenset[Supuesto]]]:
    """What each version of the minute adds to the market and takes away."""
    cruza: Callable[[int, Decimal, Decimal], bool] = (
        stop_atravesado if ventana.motivo == "stop" else objetivo_atravesado
    )
    maximo = ventana.dimension is Dimension.MAXIMO
    pair = estado.maximos if maximo else estado.minimos
    if estado.estado == "discrepante" and pair is not None:
        values = [_precio(v) for v in pair]
    elif ventana.motivo == "stop":
        values = [nivel]  # it acted at its level, with an operation not received
    else:
        values = [nivel + _PASO if direccion == 1 else nivel - _PASO]
    end = minute + MINUTE
    if mercado.velas:
        vela = next((v for v in mercado.velas if v.minuto == minute), None)
        out = []
        for value in values:
            alto = vela.alto if vela is not None else value
            bajo = vela.bajo if vela is not None else value
            alto, bajo = (value, bajo) if maximo else (alto, value)
            released = (vela.disponible_en, vela.t_lib) if vela is not None else (end, end)
            nueva = VelaLast(minute, alto, bajo, *released)
            if nueva != vela:
                out.append((frozenset({nueva}), frozenset({vela}) if vela else frozenset()))
        return out
    if ventana.uso is Uso.CRUCE:
        if all(cruza(direccion, nivel, v) for v in values):
            return []  # every version crosses it: nothing changes
        quitar = frozenset(
            o
            for o in mercado.operaciones
            if _floor(o.tau) == minute and cruza(direccion, nivel, o.precio)
        )
        return [(frozenset(), quitar)] if quitar else []
    crossing = [v for v in values if cruza(direccion, nivel, v)]
    if not crossing:
        return []  # no version crosses it: nothing changes
    price = crossing[0]
    if ventana.motivo == "stop":
        taus = _instantes(minute, mercado, tiempos, q)
    else:
        taus = [minute + _MEDIO_MINUTO]
    return [(frozenset({Operacion(t, price, _SECUENCIA, t, t)}), frozenset()) for t in taus]


def _vigentes(mercado: Mercado, at: datetime) -> frozenset[str]:
    known = [r for r in mercado.libros if r.disponible_en <= at]
    return frozenset({known[-1].libro.book_id}) if known else frozenset()


def alternativas(
    linea: Simulacion,
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
    series: Series,
    eleccion: tuple[tuple[str, int], ...] = (),
) -> tuple[Alternativa, ...]:
    """The alternative of each minute of the windows of the line that has one (a minute
    still without its state has none yet). ``posicion`` is the position before its entry,
    and ``mercado`` the one of the line."""
    if linea.entrada is None or linea.entrada.cancelled:
        return ()
    futuros = isinstance(posicion.instrumento, Futuros)
    tabla = ventanas(linea, plan, tiempos.lam, futuros, hasta, mercado)
    vigentes = _vigentes(mercado, hasta)
    out: list[Alternativa] = []
    seen: set[tuple[datetime, str, Uso]] = set()
    for ventana in tabla:
        nivel = plan.stop if ventana.motivo == "stop" else plan.objetivo
        if ventana.serie is not Serie.LAST or ventana.dimension is None or nivel is None:
            continue
        for minute in ventana.minutos():
            estado = series.last.get(minute)
            if estado is None or minuto_last(estado, ventana.dimension) is not Minuto.ALTERNATIVA:
                continue
            if (minute, ventana.motivo, ventana.uso) in seen:
                continue
            seen.add((minute, ventana.motivo, ventana.uso))
            versiones = _versiones(
                ventana, minute, estado, nivel, linea.posicion.direccion, mercado, tiempos, q
            )
            out.append(
                _juzgar(
                    minute,
                    ventana.motivo,
                    linea,
                    versiones,
                    vigentes,
                    lambda m: simular(posicion, plan, m, tiempos, q, hasta, b_ramas, eleccion),
                    mercado,
                )
            )
    return tuple(out)


def _juzgar(
    minute: datetime,
    motivo: str,
    linea: Simulacion,
    versiones: Sequence[tuple[frozenset[Supuesto], frozenset[Supuesto]]],
    vigentes: frozenset[str],
    replay: Callable[[Mercado], Simulacion],
    mercado: Mercado,
) -> Alternativa:
    if not versiones:
        return Alternativa(minute, motivo, True)  # a degenerate range: nothing changes
    if linea.suspenso is not None or linea.sin_cota:
        return Alternativa(minute, motivo, False)
    base = estado_residual(linea.posicion, vigentes)
    lines = []
    for supuestos, descartados in versiones:
        alt = replay(con_supuestos(mercado, supuestos, descartados))
        if alt.suspenso is not None or alt.sin_cota:
            return Alternativa(minute, motivo, False)  # a version without a result
        if estado_residual(alt.posicion, vigentes) != base:
            return Alternativa(minute, motivo, False)
        lines.append((alt, supuestos, descartados))
    # Its best counts the components and the precautionary exit of each version (``rango``);
    # its worst, the result booked by each.
    mejor = max(rango(alt)[0] for alt, _, _ in lines)
    peor = min(alt.posicion.res for alt, _, _ in lines)
    worst, supuestos, descartados = min(lines, key=lambda x: x[0].posicion.res)
    if worst.posicion.res < linea.posicion.res:
        return Alternativa(minute, motivo, True, mejor, peor, worst, supuestos, descartados)
    return Alternativa(minute, motivo, True, mejor, peor)


__all__ = ["Alternativa", "Supuesto", "alternativas", "con_supuestos"]
