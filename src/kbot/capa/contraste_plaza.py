"""A life of the base, as ``kbot.kraken.cuentas`` measures it (02 §7.12.4 and §7.12.5; KS2
and KS8). It only reads, and it needs the feed of the life: it is asked within the days it lasts.

The life is replayed up to the batch of its last step, as the broker does, so that each of its ends
has its quantities and its instants. An end that cannot be followed leaves it without measuring. An
open life is looked at up to what the engine processed, and only its liquidation.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa import caso as casos
from kbot.capa.alimento import Corte, Lectura
from kbot.capa.caso import Modelo, Vida
from kbot.capa.cierre import Camino, caminos
from kbot.capa.desmentidos import por_index
from kbot.capa.reducida import dudosos
from kbot.capa.repeticion import CORTES, Pedido, leer, series
from kbot.kraken import cuentas
from kbot.kraken.cuentas import (
    Cambio,
    Cobro,
    Escalon,
    Estado,
    Financiacion,
    Juicio,
    Liquidaciones,
    MarkVisto,
    MinutoCiego,
    SinMedir,
    Tasa,
)
from kbot.ledger import accounts
from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import CierreFutures, MargenFutures
from kbot.sim.motor import Asentado, Parte
from kbot.sim.posicion import FundingTk, MarkLiquidacion, Posicion
from kbot.sim.trabajo import SinTrabajo
from kbot.sim.vivo import Paso, avanzar

EPOCA: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICRO: Final = timedelta(microseconds=1)
MINUTO: Final = timedelta(minutes=1)
UNO_POR_CIENTO: Final = Decimal("0.01")
ANTES: Final = timedelta(minutes=10)  # where the last mark before an entry is looked for

# The lives of Futures of an account, the oldest first: all that opened a position, and the entries
# that may open one yet. With whether each one is closed and released, and the batch after all that
# it had seen, which is that of its last step and that of its last evidence: the replay is one step
# more, and always the same one. Without that batch it is of the account all the same (F5K2-07).
VIDAS: Final = """
SELECT r.reservation_id::text, r.position_id, r.symbol, r.family, c.consumed_at,
       b.batch_id, b.hasta, p.status IS NOT DISTINCT FROM 'cerrada', p.recorded_at,
       EXISTS (SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id)
FROM trading.risk_reservations r
JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
LEFT JOIN trading.life_steps s ON s.reservation_id = r.reservation_id
LEFT JOIN LATERAL (
    SELECT q.status, q.recorded_at FROM trading.position_states q
    WHERE q.paper_account_id = r.paper_account_id AND q.position_id = r.position_id
    ORDER BY q.seq DESC LIMIT 1
) p ON true
LEFT JOIN LATERAL (
    SELECT n.batch_id, n.hasta FROM market.feed_batches n
    WHERE n.batch_id > s.batch_id AND n.hasta > (
        SELECT max(e.available_until) FROM trading.sim_evidence e
        JOIN trading.sim_results t USING (result_id)
        WHERE t.paper_account_id = r.paper_account_id AND t.position_id = r.position_id)
    ORDER BY n.batch_id LIMIT 1
) b ON true
WHERE r.paper_account_id = %s AND r.market = 'FUTURES' AND (p.status IS NOT NULL OR NOT EXISTS (
    SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id))
ORDER BY c.consumed_at, r.reservation_id
"""
ASENTADO: Final = """
SELECT f.funding_time, f.amount
FROM trading.funding_bookings f
WHERE f.paper_account_id = %s AND f.position_id = %s
"""
# The relative rates that the base has of the hours of a life.
RELATIVAS: Final = """
SELECT f.funding_time, f.rate FROM market.funding_rates f
WHERE f.market = 'FUTURES' AND f.symbol = %(symbol)s AND f.kind = 'liquidado'
  AND f.funding_time BETWEEN %(desde)s AND %(fin)s
"""
# The orders of a life that were executed against a book, by their instant, with its best prices:
# without them if the feed no longer has it. A target is a limit, and it is not one of them.
LIBROS: Final = """
SELECT l.economic_at, b.bids -> 0 ->> 0, b.asks -> 0 ->> 0
FROM trading.lots l
JOIN trading.sim_orders o USING (paper_account_id, order_id)
JOIN trading.risk_reservations r ON r.paper_account_id = l.paper_account_id
  AND (r.position_id = o.position_id OR r.intent_id = o.intent_id)
LEFT JOIN market.feed_books b ON b.market = r.market AND b.symbol = r.symbol AND b.valid
  AND b.recibido = l.book_received_at AND b.segundo = date_trunc('second', l.book_received_at)
WHERE r.paper_account_id = %s AND r.reservation_id = %s AND l.kind = 'propia'
"""
# The marks by the time that Kraken gives them, in ms as the model takes them (KR12).
MARKS: Final = """
SELECT m.kucoin_time, m.value
FROM market.feed_marks m
WHERE m.symbol = %(symbol)s AND m.batch_id <= %(lote)s
  AND m.recibido BETWEEN %(desde)s AND %(fin)s
ORDER BY m.kucoin_time::numeric, m.recibido, m.orden
"""
# Each minute with the state of the flow of its marks, and its candle. The base has none that is not
# whole: made of a flow without a gap, or of the sixty seconds of the exchange (KR8, §7.10.6).
MINUTOS: Final = """
SELECT g.minute, q.flow_state, c.low, c.high
FROM generate_series(%(primero)s::timestamptz, %(ultimo)s::timestamptz, '1 minute') AS g (minute)
LEFT JOIN market.data_quality_minute q ON q.market = 'FUTURES' AND q.symbol = %(symbol)s
  AND q.channel = 'mark-price' AND q.minute_start = g.minute
LEFT JOIN market.candles c ON c.series = 'mark' AND c.market = 'FUTURES'
  AND c.symbol = %(symbol)s AND c.open_time = g.minute
ORDER BY g.minute
"""
# The last minute whose flow of marks has been judged: nothing after it can be vouched for yet.
JUZGADO: Final = """
SELECT max(q.minute_start) FROM market.data_quality_minute q
WHERE q.market = 'FUTURES' AND q.symbol = %(symbol)s AND q.channel = 'mark-price'
"""
# The bracket of the position at its entry, and the largest maintenance of its table.
TRAMO: Final = """
SELECT t.min_risk_limit, least(t.max_risk_limit, 1000000000000), t.maintain_margin,
       (SELECT max(o.maintain_margin) FROM market.risk_tiers o WHERE o.market = t.market
          AND o.symbol = t.symbol AND o.observed_at = t.observed_at)
FROM market.risk_tiers t
WHERE t.market = 'FUTURES' AND t.symbol = %s AND t.observed_at = %s
  AND %s > t.min_risk_limit AND %s <= t.max_risk_limit
"""


@dataclass(frozen=True)
class Situacion:
    """A life of the account, and the batch until which it is replayed, if there is one yet."""

    reserva: str
    vida: str
    simbolo: str
    familia: str
    consumida: datetime  # its entry, which is never after its position
    corte: Corte | None
    cerrada: datetime | None  # when its close was recorded
    soltada: bool  # nothing changes it any more


@dataclass(frozen=True)
class Ejecucion:
    """An order executed against a book, with the best prices of it if the feed still has it."""

    instante: datetime
    compra: bool
    bid: Decimal | None
    ask: Decimal | None
    niveles: tuple[tuple[Decimal, int], ...]  # each price, and the contracts taken at it

    @property
    def lejos(self) -> bool | None:
        """Whether a level is at more than 1 % of the best price: Kraken would have stopped there.
        None without its book."""
        best = self.ask if self.compra else self.bid
        if best is None:
            return None
        side = 1 if self.compra else -1
        return any(side * (price - best) > best * UNO_POR_CIENTO for price, _ in self.niveles)


@dataclass(frozen=True)
class Medida:
    """What came out of a life. Without ``financiacion``, its funding could not be measured: that
    of an open one never is. ``cerrada`` is None if it is open, and then its ends are those of
    what was seen up to ``visto``."""

    vida: str
    simbolo: str
    familia: str
    abierta: datetime
    cerrada: datetime | None
    visto: datetime
    res: Decimal | None
    comisiones: Decimal
    financiacion: Financiacion | None
    falta: str  # why there is no funding
    finales: tuple[Liquidaciones, ...] = field(default=())
    ejecuciones: tuple[Ejecucion, ...] = field(default=())

    @property
    def juicio(self) -> Juicio:
        """That of the worst of its ends: all of them are what its result may be."""
        found = {f.juicio for f in self.finales}
        for judged in (Juicio.DISCUTIBLE, Juicio.SIN_MEDIR):
            if judged in found:
                return judged
        return Juicio.ACREDITADA if found else Juicio.SIN_MEDIR


def ns(moment: datetime) -> int:
    return (moment - EPOCA) // MICRO * 1000


def _instante(nanos: int) -> datetime:
    return EPOCA + timedelta(microseconds=nanos // 1000)


def rehacer(conn: psycopg.Connection, vida: Vida, until: Corte) -> Paso:
    """The last step of a life again, with what it read, and nothing written."""
    times = vida.caso.tiempos
    lectura = Lectura(conn, until, vida.par)
    held = vida.caso.posicion.id
    states = series(lectura, vida.caso.plan.t_d, times.L, held)
    supposed = frozenset(por_index(states))
    asked = Pedido(vida.caso, dudosos(states, until.hasta), supposed, vida.libros)
    feed = leer(conn, until, vida.par, vida.interes, times.L, times.V, asked)
    before = vida.vivo(feed.mercado)
    if before is None:
        raise SinMedir("la vida no tiene su evidencia")
    try:
        return avanzar(before, vida.caso, feed.mercado, until.hasta, states)
    except SinTrabajo:
        raise SinMedir("no se puede rehacer: agota su trabajo") from None


# --- the path of an end -----------------------------------------------------------------------


@dataclass(frozen=True)
class Recorrido:
    """An end as the accounts take it."""

    estados: tuple[Estado, ...]
    cobros: tuple[Cobro, ...]
    liquidada: int | None

    @property
    def cambios(self) -> tuple[Cambio, ...]:
        """The states without those that only move money."""
        found: list[Cambio] = []
        for s in self.estados:
            if not found or found[-1].contratos != s.contratos:
                found.append(Cambio(s.instante, s.contratos))
        return tuple(found)


def _estado(book: Book, name: str, at: int) -> Estado:
    memory = book.futures.get(name)
    if memory is None or memory.contracts == 0:
        return Estado(at, 0, Decimal(0), Decimal(0))
    return Estado(at, memory.contracts, memory.notional, book.balance(accounts.margin(name)))


def _partes(asentados: Iterable[Asentado]) -> Iterator[Parte]:
    for asentado in asentados:
        yield from (p for p in asentado.partes if p.efecto)


def recorrido(entrada: Asentado, camino: Camino, visto: int | None = None) -> Recorrido:
    """The states of an end, one for each thing it did. Within a branch their order is the one that
    it supposes: an instant that would go before the previous one takes that of it. With ``visto``
    the life is open, and it is looked at up to that instant as if it had closed there."""
    held: Posicion | None = entrada.posicion
    if held is None or camino.posicion is None or not (camino.posicion.cerrada or visto):
        raise SinMedir("uno de sus finales no se puede rehacer")
    at, book = ns(entrada.t_eco), held.book
    states, paid = [_estado(book, held.id, at)], []
    liquidated: int | None = None
    for part in _partes(camino.asentados):
        event = part.suceso
        at = max(at, ns(event.instante))
        before = states[-1].contratos
        for moved in part.eventos:
            book = aplicar(book, replace(moved, event_id=f"sim:{moved.key}"))[1]
        if isinstance(event, FundingTk):
            if event.tasa is None or event.mark is None:
                raise SinMedir("un cobro sin su tasa o sin su mark")
            amount = sum((e.paid for e in part.eventos if hasattr(e, "paid")), Decimal(0))
            hour = ns(event.instante)
            paid.append(Cobro(hour, before, event.tasa, event.mark, amount))
        elif isinstance(event, MarkLiquidacion):
            liquidated = at
        states.append(_estado(book, held.id, at))
    if visto is not None and (states[-1].contratos or states[-1].instante > visto):
        states = [s for s in states if s.instante <= visto]
        if not states:
            raise SinMedir("aún no hay con qué mirarla")
        states.append(Estado(visto, 0, Decimal(0), Decimal(0)))
        paid = [c for c in paid if c.hora <= visto]
        liquidated = liquidated if liquidated is not None and liquidated <= visto else None
    if states[-1].contratos:
        raise SinMedir("uno de sus finales no se puede rehacer")
    return Recorrido(tuple(states), tuple(paid), liquidated)


# --- what the market said of it ---------------------------------------------------------------


@dataclass(frozen=True)
class Marks:
    marks: tuple[MarkVisto, ...]
    ciegos: tuple[MinutoCiego, ...]


def _suelo(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def _marks(lectura: Lectura, first: datetime, last: datetime) -> Marks:
    """The marks from the last one before the entry, and the minutes that nobody vouches for: those
    without a flow without gaps, and those that a cut of the feed touches."""
    rows = lectura.rows(MARKS, desde=first - ANTES, fin=last + ANTES)
    seen = [MarkVisto(int(at) * 1_000_000, Decimal(value)) for at, value in rows]
    start, end = ns(first), ns(last)
    before = [i for i, m in enumerate(seen) if m.instante <= start]
    since = seen[before[-1]].instante if before else start
    marks = [m for m in seen if since <= m.instante <= end]
    opens = _suelo(_instante(since))
    cuts = [
        (_suelo(a), max(a, b)) for a, b in lectura.rows(CORTES, desde=opens - ANTES) if a <= last
    ]
    rows = lectura.rows(MINUTOS, primero=opens, ultimo=_suelo(last))
    blind = [
        MinutoCiego(ns(minute), None if low is None else (low, high))
        for minute, flow, low, high in rows
        if flow != "S1" or any(a <= minute <= b for a, b in cuts)
    ]
    return Marks(tuple(marks), tuple(blind))


def _escalon(conn: psycopg.Connection, vida: Vida, notional: Decimal) -> Escalon:
    symbol, _, at = vida.tramos.rpartition("@")
    given = (symbol, datetime.fromisoformat(at), notional, notional)
    row = conn.execute(TRAMO, given).fetchone()
    if row is None:
        raise SinMedir("falta el tramo de mantenimiento de su entrada")
    return Escalon(*row)


# --- a life -----------------------------------------------------------------------------------


def _financiacion(
    conn: psycopg.Connection, cuenta: int, vida: Vida, paso: Paso, booked: Recorrido,
    tasas: Mapping[int, Tasa],
) -> Financiacion:  # fmt: skip
    """KS2: only what is booked, which has to be what the replay says."""
    if paso.vivo.correcciones:
        raise SinMedir("su resultado está corregido")
    name = vida.caso.posicion.id
    rows = conn.execute(ASENTADO, (cuenta, name)).fetchall()
    if {ns(at): amount for at, amount in rows} != {c.hora: c.pagado for c in booked.cobros}:
        raise SinMedir("lo asentado no es lo que se rehace")
    tool = vida.caso.posicion.instrumento
    direction = vida.caso.posicion.direccion
    return cuentas.financiacion(direction, tool.multiplier, booked.cambios, booked.cobros, tasas)


def _comprueba(
    lectura: Lectura, first: datetime, last: datetime, tasas: Mapping[int, Tasa]
) -> None:
    """The absolute rates are of the same hours as those of the base only if the relative ones that
    came with them are the same."""
    floor = _instante(cuentas.suelo_hora(ns(first)))
    for at, rate in lectura.rows(RELATIVAS, desde=floor, fin=last):
        given = tasas.get(ns(at))
        if given is not None and given.relativa != rate:
            raise SinMedir("la tasa relativa de una hora no es la de la base")


def _ejecuciones(
    conn: psycopg.Connection, cuenta: int, vida: Vida, asentados: Iterable[Asentado]
) -> tuple[Ejecucion, ...]:
    books = {at: (bid, ask) for at, bid, ask in conn.execute(LIBROS, (cuenta, vida.reserva))}
    direction = vida.caso.posicion.direccion
    found = []
    for asentado in asentados:
        for side, kind in ((direction, MargenFutures), (-direction, CierreFutures)):
            levels = tuple((e.price, e.contracts) for e in asentado.eventos if type(e) is kind)
            if levels and asentado.t_eco in books:
                bid, ask = (v and Decimal(v) for v in books[asentado.t_eco])
                found.append(Ejecucion(asentado.t_eco, side > 0, bid, ask, levels))
    return tuple(found)


def _visto(
    processed: datetime | None, judged: datetime | None, first: datetime, tasas: Mapping[int, Tasa]
) -> int:
    """Up to when an open life is looked at: what the engine processed, no hour without its rate,
    and no minute that has not been judged yet."""
    end = cuentas.suelo_hora(ns(first))
    while end in tasas:
        end += cuentas.HORA
    judged = first if judged is None else judged + MINUTO
    seen = min(end, ns(processed or first), ns(judged))
    if seen <= ns(first):
        raise SinMedir("aún no hay con qué mirarla")
    return seen


def medir(
    conn: psycopg.Connection,
    cuenta: int,
    situacion: Situacion,
    modelo: Modelo,
    tasas: Mapping[int, Tasa],
) -> Medida:
    """A life with a position. ``tasas``: those of its contract, that Kraken's public history
    gives."""
    if situacion.corte is None:
        raise SinMedir("todavía no tiene un lote hasta el que rehacerla")
    vida = casos.leer(conn, cuenta, situacion.reserva, modelo)
    paso = rehacer(conn, vida, situacion.corte)
    line, held = paso.linea, paso.linea.posicion
    entry = line.asentados[0]
    last = next((a.t_eco for a in reversed(line.asentados) if a.efecto), entry.t_eco)
    closed = situacion.cerrada is not None
    lectura = Lectura(conn, situacion.corte, vida.par)
    funding: Financiacion | None = None
    missing, ends = "", []
    seen = last
    try:
        if not closed:
            raise SinMedir("sigue abierta")
        _comprueba(lectura, entry.t_eco, last, tasas)
        booked = recorrido(entry, Camino(None, line.asentados[1:], held, None))
        funding = _financiacion(conn, cuenta, vida, paso, booked, tasas)
    except SinMedir as why:
        missing = str(why)
    try:
        until = None
        if not closed:
            judged = lectura.rows(JUZGADO)[0][0]
            until = _visto(line.procesado_hasta, judged, entry.t_eco, tasas)
        paths = [recorrido(entry, c, until) for c in caminos(paso)]
        seen = _instante(max(p.estados[-1].instante for p in paths))
        _comprueba(lectura, entry.t_eco, seen, tasas)
        market = _marks(lectura, entry.t_eco, seen)
        tier = _escalon(conn, vida, paths[0].estados[0].nocional)
        ends = [_liquidaciones(vida, path, market, tier, tasas) for path in paths]
    except SinMedir as why:
        nobody = dict.fromkeys(cuentas.Lectura)
        ends = [Liquidaciones(Juicio.SIN_MEDIR, nobody, str(why))]
    return Medida(
        vida=held.id,
        simbolo=vida.par[1],
        familia=str(vida.solicitud.get("family", "")),
        abierta=entry.t_eco,
        cerrada=last if closed else None,
        visto=seen,
        res=paso.retenido if closed else None,
        comisiones=held.book.balance(accounts.FEES),
        financiacion=funding,
        falta=missing,
        finales=tuple(ends),
        ejecuciones=_ejecuciones(conn, cuenta, vida, line.asentados),
    )


def _liquidaciones(
    vida: Vida, path: Recorrido, market: Marks, tier: Escalon, tasas: Mapping[int, Tasa]
) -> Liquidaciones:
    held = vida.caso.posicion
    last = path.estados[-1].instante
    r_mod = vida.caso.plan.r_mod
    if r_mod is None:
        raise SinMedir("la vida no tiene su umbral de liquidación")
    return cuentas.liquidaciones(
        cuentas.Vida(
            direccion=held.direccion,
            multiplicador=held.instrumento.multiplier,
            estados=path.estados,
            marks=tuple(m for m in market.marks if m.instante <= last),
            ciegos=tuple(m for m in market.ciegos if m.minuto <= last),
            tasas=tasas,
            escalon=tier,
            r_mod=r_mod,
            liquidada=path.liquidada,
        )
    )


def vidas(conn: psycopg.Connection, cuenta: int) -> list[Situacion]:
    """All the lives of Futures of the account, the oldest first."""
    rows: list[tuple[Any, ...]] = conn.execute(VIDAS, (cuenta,)).fetchall()
    return [
        Situacion(
            *(name, vida, symbol, family, consumed),
            corte=None if batch is None else Corte(batch, until),
            cerrada=at if closed else None,
            soltada=released,
        )
        for name, vida, symbol, family, consumed, batch, until, closed, at, released in rows
    ]


__all__ = [
    "Ejecucion",
    "Medida",
    "Recorrido",
    "Situacion",
    "medir",
    "recorrido",
    "rehacer",
    "vidas",
]
