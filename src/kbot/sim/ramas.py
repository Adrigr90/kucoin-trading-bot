"""The branches of a component and what is booked (02 §7.2.6).

Each branch applies the economic events of the component in its order, each in its economic
hour, to the same starting position. A branch that lacks an input (``SinEntrada``) has no
result. If every branch has a result and the same residual state, the range is [best, worst]
of ``Res_p`` and the worst is booked (``acotada``). If not, the uncertainty is unbounded: the
branch with a result that leaves the least open exposure, and among them the least ``Res_p``,
is booked as a record of the model, without any value of prudence; with no branch with a
result, nothing of the component is booked. A component over ``B_ramas`` is not enumerated:
unbounded, and nothing is booked.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from kbot.core.decimal import RoundingEvent
from kbot.ledger.events import Event
from kbot.sim.orden import Suceso, ramas
from kbot.sim.posicion import Posicion, SinEntrada, SucesoEconomico, aplicar_suceso, estado_residual


class RamasError(ValueError):
    """A component whose events do not match their order data."""


@dataclass(frozen=True, slots=True)
class Rama:
    orden: tuple[str, ...]
    posicion: Posicion | None  # None: the branch has no result
    eventos: tuple[Event, ...]
    falta: str | None = None  # what it lacked, if it has no result
    redondeos: tuple[RoundingEvent, ...] = ()  # the simulator's own, in order


@dataclass(frozen=True, slots=True)
class Resolucion:
    """A component: its branches and what is booked. ``acotada``, ``mejor`` and ``peor`` are
    those of the component when it is resolved; the engine (``kbot.sim.motor``) updates them
    at its horizon, once every branch has gone on with its own orders (F5E2A-14).
    ``clave`` names the component by its events, ``eleccion`` is the branch the line follows,
    and ``peor_rama`` the worst at the horizon when it is bounded."""

    ramas: tuple[Rama, ...] | None  # None: more than B_ramas, not enumerated
    acotada: bool
    mejor: Decimal | None
    peor: Decimal | None
    asentada: Rama | None  # None: nothing of the component is booked (in suspense)
    eleccion: int | None = None
    peor_rama: int | None = None
    clave: str | None = None


def simular(posicion: Posicion, sucesos: Sequence[SucesoEconomico]) -> Rama:
    """One branch: the events in this order, each on what the previous ones left."""
    order = tuple(s.id for s in sucesos)
    events: list[Event] = []
    trace: list[RoundingEvent] = []
    for suceso in sucesos:
        try:
            applied = aplicar_suceso(posicion, suceso)
        except SinEntrada as missing:
            return Rama(order, None, tuple(events), str(missing), tuple(trace))
        posicion = applied.posicion
        events.extend(applied.eventos)
        trace.extend(applied.redondeos)
    return Rama(order, posicion, tuple(events), redondeos=tuple(trace))


def resolver(
    posicion: Posicion,
    componente: Sequence[SucesoEconomico],
    todos: Sequence[Suceso],
    delta: timedelta,
    limite: int,
    vigentes: frozenset[str],
) -> Resolucion:
    """Enumerate, simulate and resolve the branches of one component."""
    by_id = {s.id: s for s in componente}
    if len(by_id) != len(componente):
        raise RamasError("each event of a component has its own id")
    order_data = [s for s in todos if s.id in by_id]
    if {s.id for s in order_data} != set(by_id):
        raise RamasError("every event of the component needs its order data")
    orderings = ramas(order_data, todos, delta, limite)
    if orderings is None:
        return Resolucion(None, False, None, None, None)
    branches = tuple(simular(posicion, [by_id[i] for i in o]) for o in orderings)
    with_result = [b for b in branches if b.posicion is not None]
    states = {estado_residual(b.posicion, vigentes) for b in with_result if b.posicion}
    if len(with_result) == len(branches) and len(states) == 1:
        results = [b.posicion.res for b in with_result if b.posicion is not None]
        worst = min(results)
        booked = next(b for b in with_result if b.posicion and b.posicion.res == worst)
        return Resolucion(branches, True, max(results), worst, booked)
    if not with_result:
        return Resolucion(branches, False, None, None, None)
    booked = min(
        with_result,
        key=lambda b: (b.posicion.abierto, b.posicion.res) if b.posicion else (0, 0),
    )
    return Resolucion(branches, False, None, None, booked)


__all__ = ["Rama", "RamasError", "Resolucion", "resolver", "simular"]
