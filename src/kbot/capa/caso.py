"""A life as the base keeps it, and what the engine needs to go on with it (``02`` §7.2.12, point
9, and §7.5.18).

A life begins when its entry is consumed and ends when it is released. Nothing of it is kept
outside the base: ``leer`` gives its plan and what is booked, and ``Vida.vivo`` the state that the
last step left, which the engine works out again from the same feed.

**What is booked comes from two places.** The events, from the ledger; how the engine grouped and
named them, from the evidence that was written with them: an attempt that took nothing has a number
and leaves no lot, so the lots alone would not say which one each was. The engine then has to give
the same again, event by event, or the life stops (``MotorError``).

**The names are those of the base.** The engine calls each order by its ``order_id``, so the keys of
its events are already those of the ledger. Two have another one: the reservation, whose events name
it as their order and not that of the entry (``kbot.capa.broker`` translates them); and the stop,
which has no order until its crossing is written.

**``q`` is what the base says** (§7.5.18): the order of a stop is decided in the transaction that
writes its crossing, so the wait of its queue is known then and never changes. Until then there is
no crossing, and ``q`` decides nothing that can be booked.

**A life keeps the model it began with.** Its times are in its evidence; with others, what is
booked would not come back."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa.captura import Par
from kbot.capa.mercado import activo
from kbot.capa.reducida import apoyos
from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Apertura, Correccion, Event, Reserva, from_request
from kbot.market.reference import contrato
from kbot.sim.lote import Comision, Futuros, Spot
from kbot.sim.motor import CAUSAS_SALIDA, Asentado, Fijado, Mercado, NivelStop, Plan, SalidaPlan
from kbot.sim.posicion import Posicion
from kbot.sim.tiempos import Tiempos
from kbot.sim.trabajo import B_TRABAJO, Agotados
from kbot.sim.vivo import Caso, Vivo, retomar

MICRO: Final = timedelta(microseconds=1)
STOP: Final = "stop"  # the order of a stop before its crossing is written

# The lives that go on: an entry consumed, and not released yet.
VIVAS: Final = """
SELECT r.reservation_id::text
FROM trading.risk_reservations r
JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
WHERE r.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id
)
ORDER BY c.consumed_at, r.reservation_id
"""
# The reservations that ended before anything acted: they expired, or were consumed too late.
MUERTAS: Final = """
SELECT r.reservation_id::text, s.result_id::text, e.outcome
FROM trading.risk_reservations r
JOIN trading.reservation_ends e ON e.reservation_id = r.reservation_id
JOIN trading.sim_results s ON s.paper_account_id = r.paper_account_id
  AND s.position_id = r.position_id
WHERE r.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM trading.consumptions c
    WHERE c.intent_id = r.intent_id AND c.outcome = 'consumida'
) AND NOT EXISTS (
    SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id
)
ORDER BY e.ended_at, r.reservation_id
"""
VIDA: Final = """
SELECT r.position_id, r.market, r.symbol, r.direction, r.quantity, r.stop, r.cash_reserved,
       r.parameter_seq, d.record, i.interest_id, i.correlation_id, i.request, o.order_id::text,
       o.decided_at, o.latency_us, s.result_id::text, p.opened_at, l.released_at, k.body
FROM trading.risk_reservations r
JOIN trading.risk_decisions d ON d.intent_id = r.intent_id
JOIN trading.intents i ON i.intent_id = r.intent_id
JOIN trading.sim_orders o ON o.intent_id = r.intent_id AND o.class = 'entrada'
JOIN trading.sim_results s ON s.paper_account_id = r.paper_account_id
  AND s.position_id = r.position_id
JOIN trading.parameter_sets k ON k.paper_account_id = r.paper_account_id
  AND k.seq = r.parameter_seq
LEFT JOIN trading.paper_positions p ON p.paper_account_id = r.paper_account_id
  AND p.position_id = r.position_id
LEFT JOIN trading.life_releases l ON l.reservation_id = r.reservation_id
WHERE r.paper_account_id = %s AND r.reservation_id = %s
"""
# The metadata in force when the entry acts: the engine has one instrument for the whole life.
METADATOS: Final = """
SELECT base_currency, quantity_step, min_quantity, min_funds, multiplier
FROM market.instruments
WHERE market = %s AND symbol = %s AND observed_at <= %s
ORDER BY observed_at DESC
LIMIT 1
"""
ORDENES: Final = """
SELECT order_id::text, class, origin, intent_id, quantity, limit_price, decided_at
FROM trading.sim_orders
WHERE paper_account_id = %s AND position_id = %s AND class <> 'entrada'
ORDER BY decided_at, order_id
"""
STOPS: Final = """
SELECT t.seq, t.stop, t.in_force_at, c.released_at
FROM trading.position_stops t
LEFT JOIN trading.stop_crossings c ON c.paper_account_id = t.paper_account_id
  AND c.position_id = t.position_id AND c.stop_seq = t.seq
WHERE t.paper_account_id = %s AND t.position_id = %s
ORDER BY t.seq
"""
EVENTOS: Final = """
SELECT e.dedupe_key, e.request
FROM trading.sim_result_events l
JOIN ledger.events e ON e.event_id = l.event_id
WHERE l.result_id = %s
"""
# Since when a life may be released because the owner gave up the bound of its result, in the last
# revision of its evidence: 49 h after its closing (§7.6.6), when no source that repeats can bring
# anything else.
RENUNCIA: Final = """
SELECT max(p.recorded_at) + interval '49 hours'
FROM trading.result_resolutions r
JOIN trading.result_resolution_ends e ON e.audit_id = r.audit_id AND e.outcome = 'aplicada'
JOIN trading.sim_results s ON s.result_id = r.result_id
JOIN trading.position_states p ON p.paper_account_id = s.paper_account_id
  AND p.position_id = s.position_id AND p.status = 'cerrada'
WHERE r.result_id = %s AND r.revision = %s
"""
EVIDENCIAS: Final = """
SELECT revision, evidence, available_until
FROM trading.sim_evidence
WHERE result_id = %s
ORDER BY revision
"""


class CasoInvalido(Exception):
    """What the base keeps of a life is not what its functions write."""


@dataclass(frozen=True)
class Modelo:
    """The times and the limits of the simulator (§7.2.4): those a life begins with. Its latency is
    not here: each order has its own, given when it was decided."""

    L: timedelta
    V: timedelta
    c: timedelta
    delta: timedelta
    ejecucion: timedelta
    b_ramas: int
    b_trabajo: int = B_TRABAJO

    def registro(self) -> dict[str, int]:
        times = {"L": self.L, "V": self.V, "c": self.c, "delta": self.delta}
        times["ejecucion"] = self.ejecucion
        said = {f"{name}_us": value // MICRO for name, value in times.items()}
        return said | {"b_ramas": self.b_ramas, "b_trabajo": self.b_trabajo}

    @staticmethod
    def de(said: Mapping[str, int]) -> Modelo:
        names = ("L", "V", "c", "delta", "ejecucion")
        times = {name: said[f"{name}_us"] * MICRO for name in names}
        return Modelo(**times, b_ramas=said["b_ramas"], b_trabajo=said["b_trabajo"])

    def tiempos(self, lam: timedelta) -> Tiempos:
        return Tiempos(
            L=self.L, V=self.V, lam=lam, c=self.c, delta=self.delta, ejecucion=self.ejecucion
        )


@dataclass(frozen=True)
class Vida:
    """A life at an instant: its case, with what the bridge has consumed of it, and what is
    booked."""

    reserva: str
    par: Par
    interes: int
    correlacion: str
    solicitud: Mapping[str, Any]  # the canonical request of its entry
    modelo: Modelo
    caso: Caso
    tramos: str  # the table of tiers that sized it; none in Spot
    abierta: datetime | None  # when its entry was known, if it is booked with a position
    liberada: bool  # nothing of it is alive, and its feed was given back
    cruces: Mapping[int, str]  # the order of each stop already crossed, by its number
    fijado: tuple[Fijado, ...] = ()
    correcciones: tuple[Correccion, ...] = ()
    revision: int = 0  # the last one of its evidence; 0 without any
    evidencia: Mapping[str, Any] = field(default_factory=dict)
    hasta: datetime | None = None  # what its last evidence had seen
    # since when it may be released without a bound, if the owner gave it up in that revision
    renunciada: datetime | None = None

    @property
    def base(self) -> int:
        return self.correcciones[-1].revision if self.correcciones else 1

    @property
    def agotados(self) -> Agotados | None:
        """How many times in a row its worlds ran out of work, if the last time they did."""
        said = self.evidencia.get("agotados")
        if said is None:
            return None
        return Agotados(said["veces"], datetime.fromisoformat(said["hasta"]))

    @property
    def libros(self) -> frozenset[str]:
        """The books that a step has to read for what is booked already."""
        return apoyos(self.fijado, self.evidencia.get("corregidos", ()))

    def cruzada(self, seq: int, orden: str, q: timedelta) -> Vida:
        """The same life with the crossing of its stop, just written: the name of its order and
        the wait of its queue."""
        caso = replace(self.caso, plan=replace(self.caso.plan, stop_id=orden), q=q)
        return replace(self, caso=caso, cruces={**self.cruces, seq: orden})

    def vivo(self, mercado: Mercado) -> Vivo | None:
        """The state after the last step that booked something; None before the entry."""
        if self.hasta is None:
            return None
        said = self.evidencia
        return retomar(
            self.caso,
            mercado,
            self.hasta,
            True,
            self.fijado,
            self.correcciones,
            self.revision,
            self.base,
            frozenset(said["corregidos"]),
            distinta=said["distinta"],
            bloqueada=said["bloqueada"],
        )


def grupo(asentado: Asentado) -> dict[str, Any]:
    """How the engine names what it books, for its evidence (``_fijado`` reads it back)."""
    fijo = asentado.fijado()
    return {
        "t_con": fijo.t_con.isoformat(),
        "sucesos": [[name, at.isoformat(), effect] for name, at, effect in fijo.sucesos],
        "claves": [e.key for e in fijo.eventos],
        "supuestos": [[name, value] for name, value in fijo.supuestos],
        "declaradas": [[name, value] for name, value in fijo.declaradas],
    }


def _fijado(said: Mapping[str, Any], events: Mapping[str, Event]) -> Fijado:
    return Fijado(
        tuple((name, datetime.fromisoformat(at), effect) for name, at, effect in said["sucesos"]),
        datetime.fromisoformat(said["t_con"]),
        tuple(events[key] for key in said["claves"]),
        tuple((name, Decimal(value)) for name, value in said["supuestos"]),
        tuple((name, Decimal(value)) for name, value in said["declaradas"]),
    )


def vivas(conn: psycopg.Connection, cuenta: int) -> tuple[str, ...]:
    """The lives of the account that go on, by their reservation, the oldest first."""
    return tuple(r for (r,) in conn.execute(VIVAS, (cuenta,)).fetchall())


def muertas(conn: psycopg.Connection, cuenta: int) -> tuple[tuple[str, str, str], ...]:
    """The reservations of the account that ended before anything acted and still keep their
    feed: each with its result and how it ended."""
    return tuple(conn.execute(MUERTAS, (cuenta,)).fetchall())


def causa(intent_id: str) -> str:
    """The cause of a close, from its key (§7.4.7). The engine knows those of the bridge: a close
    of the owner acts like any other, and here it is one of time."""
    parts = intent_id.split(":")
    known = len(parts) > 2 and parts[0] == "cierre" and parts[2] in CAUSAS_SALIDA
    return parts[2] if known else "tiempo"


def _instrumento(conn: psycopg.Connection, par: Par, at: datetime) -> Spot | Futuros:
    row = conn.execute(METADATOS, (*par, at)).fetchone()
    if row is None:
        raise CasoInvalido(f"{par[1]}: no metadata at {at}")
    base, step, min_base, min_funds, multiplier = row
    if par[0] == "FUTURES":
        unit, coins = contrato(step, multiplier)
        return Futuros(par[1], coins, unit)
    if min_base is None or min_funds is None:
        raise CasoInvalido(f"{par[1]}: no minimum of an order")
    return Spot(activo(base), step, min_base, min_funds)


def _antes(vida: str, order: str, reserved: Decimal, at: datetime) -> Book:
    """The account as the engine sees it before the entry: only the cash of its reservation."""
    book = Book()
    first = Apertura(at, "apertura", reserved, event_id="apertura")
    for event in (first, Reserva(at, "reserva", order, vida, reserved, event_id="reserva")):
        book = aplicar(book, event)[1]
    return book


def leer(conn: psycopg.Connection, cuenta: int, reserva: str, modelo: Modelo) -> Vida:
    """A life, from the base. ``modelo`` is only for one that has nothing booked yet, but for its
    limit of work: a life uses the greater of the two, because a larger one, installed later, is
    the way out of one that cannot go on (§7.7.5)."""
    row = conn.execute(VIDA, (cuenta, reserva)).fetchone()
    if row is None:
        raise CasoInvalido(f"{reserva}: no life of the account {cuenta}")
    (vida, market, symbol, direction, quantity, stop, reserved, seq, record, interest) = row[:10]
    (correlation, request, entry, decided, latency, result, opened, released, body) = row[10:]
    said = [
        (revision, json.loads(text), until)
        for revision, text, until in conn.execute(EVIDENCIAS, (result,)).fetchall()
    ]
    if said:
        given = Modelo.de(said[-1][1]["modelo"])
        modelo = replace(given, b_trabajo=max(given.b_trabajo, modelo.b_trabajo))
    par: Par = (market, symbol)
    stops = conn.execute(STOPS, (cuenta, vida)).fetchall()
    orders = conn.execute(ORDENES, (cuenta, vida)).fetchall()
    target = next((o for o in orders if o[1] == "objetivo"), None)
    crossed = {int(o[2].rpartition(":")[2]): o for o in orders if o[1] == "stop"}
    if len(crossed) > 1:
        raise CasoInvalido(f"{vida}: more than one stop crossed")
    waits = [o[6] - at for n, _, _, at in stops if (o := crossed.get(n)) is not None]
    sized = json.loads(record)["sizing_b2"]
    checked = sized["liquidation"]
    plan = Plan(
        entrada=entry,
        stop_id=next((o[0] for o in crossed.values()), STOP),
        t_d=decided,
        aprobada=quantity,
        reservada=reserved,
        stop=stop,
        comision=Comision(Decimal(sized["fee"]), f"parametros:{seq}"),
        objetivo_id=target[0] if target else None,
        objetivo=target[5] if target else None,
        r_mod=Decimal(checked["r_model"]) if market == "FUTURES" else None,
        stops=tuple(NivelStop(since, level) for n, level, since, _ in stops if n > 1),
        salidas=tuple(
            SalidaPlan(o[0], o[6], causa(o[3]), o[4]) for o in orders if o[1] in ("salida", "polvo")
        ),
        frescura=timedelta(seconds=json.loads(body)["tau_fresh_seconds"]),
    )
    tool = _instrumento(conn, par, decided)
    held = Posicion(vida, tool, direction, _antes(vida, entry, reserved, decided))
    caso = Caso(
        held,
        plan,
        modelo.tiempos(latency * MICRO),
        waits[0] if waits else timedelta(0),
        modelo.b_ramas,
        result,
        modelo.b_trabajo,
    )
    found = Vida(
        reserva=reserva,
        par=par,
        interes=interest,
        correlacion=correlation,
        solicitud=json.loads(request),
        modelo=modelo,
        caso=caso,
        tramos=sized["risk_tiers_id"] or "",
        abierta=opened,
        liberada=released is not None,
        cruces={n: o[0] for n, o in crossed.items()},
    )
    life = _asentada(found, said, conn.execute(EVENTOS, (result,)).fetchall())
    given_up = conn.execute(RENUNCIA, (result, life.revision)).fetchone()
    return replace(life, renunciada=given_up and given_up[0])


def _asentada(
    vida: Vida, said: Sequence[tuple[int, Any, datetime]], rows: Sequence[tuple[str, Any]]
) -> Vida:
    if not said:
        return vida
    # without the ids of the ledger: the engine names what it books by its keys
    events = {
        key: from_request(key, "", json.loads(data) if isinstance(data, str) else data)
        for key, data in rows
    }
    try:
        groups = tuple(_fijado(e["grupo"], events) for _, e, _ in said if e["grupo"])
    except KeyError as e:
        raise CasoInvalido(f"{vida.reserva}: {e} is in its evidence and not booked") from e
    fixes = [e for e in events.values() if isinstance(e, Correccion)]
    revision, last, until = said[-1]
    return replace(
        vida,
        fijado=groups,
        correcciones=tuple(sorted(fixes, key=lambda c: c.revision)),
        revision=revision,
        evidencia=last,
        hasta=until,
    )


__all__ = ["STOP", "CasoInvalido", "Modelo", "Vida", "causa", "grupo", "leer", "muertas", "vivas"]
