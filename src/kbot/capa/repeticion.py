"""What a life replays: the feed of its own coverage, as the engine reads it (``02`` §7.2.12,
point 13, and §7.5.18).

**The cut is a batch**, like that of the reference price (``kbot.capa.alimento``): everything is
read up to it, and nothing is known after its mark. So the number of the batch is all that a
replay needs, and a row received later by another path does not exist yet.

**The feed of a life is that of its interest.** It is read from the start of its coverage, which
is before its entry (§7.3.3), so the first look of its stop finds the last operation of before.
A gap that began before is read too, with its candles.

**The release of an observation** is worked out here, for all of them at once: the instant from
which every channel has reached it, and never before its reception. It gives the same as
``kbot.sim.marca.t_lib``, one by one.

Nothing is guessed: a price or a size that is not a positive number fails the reading, and the
life waits for its owner."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa.alimento import PRUEBAS, Corte, Lectura, huecos
from kbot.capa.captura import Par
from kbot.capa.mercado import EPOCA, _positivo
from kbot.market.last_candles import CandleState
from kbot.market.store import minute_statuses
from kbot.sim.libros import Desconexion, LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.marca import Canal, CanalPeriodico, CanalSucesos, Hueco, progreso
from kbot.sim.motor import Mercado, TasaFunding, ValorMark, Variante, contradichas
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.resultado import Series
from kbot.sim.ventanas import MinutoLast, MinutoMark

DISCREPANTE: Final = CandleState.DISCREPANTE.value
# The recorder tries the check of a minute for two days (``CHECK_HORIZON``, §7.3.13). One that has
# not come an hour later never will.
SIN_CONTRASTE: Final = timedelta(hours=49)

# From when the feed of an interest is there, and whether it has the book of 50 levels. It is the
# same choice as that of ``trading.book_in_force``.
COBERTURA: Final = """
SELECT min(c.desde), coalesce(bool_or(c.l50), false)
FROM market.feed_coverage c
WHERE c.market = %(market)s AND c.symbol = %(symbol)s AND c.kind = 'abierta'
  AND c.interest_id = %(interes)s AND c.batch_id <= %(lote)s
"""
# In the order of their reception, so that the first one of each stays.
OPERACIONES: Final = """
SELECT t.kucoin_time, t.price, t.sequence, t.recibido
FROM market.feed_trades t
WHERE t.market = %(market)s AND t.symbol = %(symbol)s AND t.batch_id <= %(lote)s
  AND t.recibido BETWEEN %(desde)s AND %(hasta)s
ORDER BY t.recibido, t.orden
"""
MARKS: Final = """
SELECT m.kucoin_time, m.value, m.recibido
FROM market.feed_marks m
WHERE m.symbol = %(symbol)s AND m.batch_id <= %(lote)s
  AND m.recibido BETWEEN %(desde)s AND %(hasta)s
ORDER BY m.recibido, m.orden
"""
LIBROS: Final = """
SELECT b.valid, b.recibido, b.sequence, b.bids, b.asks
FROM market.feed_books b
WHERE b.market = %(market)s AND b.symbol = %(symbol)s AND b.depth = %(nivel)s
  AND b.batch_id <= %(lote)s AND b.recibido BETWEEN %(desde)s AND %(hasta)s
ORDER BY b.segundo, b.recibido, b.orden
"""
# When the connection was cut: a disconnection, known at its reception, or what the recorder
# lost, known when it was back.
CORTES: Final = """
SELECT d.started_at, d.recibido
FROM market.feed_disconnections d
WHERE d.market = %(market)s AND d.batch_id <= %(lote)s AND d.started_at >= %(desde)s
UNION ALL
SELECT b.lost_from, b.lost_to
FROM market.feed_batches b
WHERE b.batch_id <= %(lote)s AND b.lost_from >= %(desde)s
ORDER BY 2, 1
"""
VELAS_HUECO: Final = """
SELECT c.open_time, c.high, c.low, c.recorded_at
FROM market.candles c
WHERE c.series = 'last' AND c.market = %(market)s AND c.symbol = %(symbol)s
  AND c.open_time = ANY(%(minutos)s) AND c.recorded_at <= %(hasta)s
ORDER BY c.open_time
"""
TASAS: Final = """
SELECT r.funding_time, r.rate, r.recorded_at
FROM market.funding_rates r
WHERE r.market = 'FUTURES' AND r.symbol = %(symbol)s AND r.kind = 'liquidado'
  AND r.funding_time BETWEEN %(desde)s AND %(hasta)s AND r.recorded_at <= %(hasta)s
ORDER BY r.funding_time
"""
VENCIMIENTOS: Final = "SELECT trading.funding_instants(%(symbol)s, %(desde)s, %(hasta)s)"
# A closed candle of the last, and what the WebSocket said of its minute: the last of its candles by
# the time of its publication, late or not (§3.5).
ULTIMOS: Final = """
SELECT c.open_time, c.state, c.low, c.high, w.low, w.high
FROM market.candles c
LEFT JOIN LATERAL (
    SELECT v.low, v.high
    FROM (
        SELECT o.published_at, o.low, o.high FROM market.ws_candles o
        WHERE o.market = c.market AND o.symbol = c.symbol AND o.open_time = c.open_time
          AND o.recorded_at <= %(hasta)s
        UNION ALL
        SELECT l.published_at, l.low, l.high FROM market.late_ws_candles l
        WHERE l.market = c.market AND l.symbol = c.symbol AND l.open_time = c.open_time
          AND l.latest AND l.recorded_at <= %(hasta)s
    ) v
    ORDER BY v.published_at DESC
    LIMIT 1
) w ON true
WHERE c.series = 'last' AND c.market = %(market)s AND c.symbol = %(symbol)s
  AND c.open_time BETWEEN %(primero)s AND %(ultimo)s AND c.recorded_at <= %(hasta)s
"""
# The check of the operations of a minute against its REST candle (§7.3.13), a late observation: it
# counts from when it was known.
CONTRASTES: Final = """
SELECT k.minute, k.resultado, k.motivos, k.feed_low, k.feed_high
FROM market.feed_rest_checks k
WHERE k.market = %(market)s AND k.symbol = %(symbol)s
  AND k.minute BETWEEN %(primero)s AND %(ultimo)s AND k.conocido <= %(hasta)s
"""
# A minute of the mark: its own candle, and the state of its flow, which is written first.
PROPIAS: Final = """
SELECT q.minute_start, c.open_time IS NOT NULL, coalesce(c.flow_state, q.flow_state)
FROM market.data_quality_minute q
LEFT JOIN market.candles c ON c.series = 'mark' AND c.market = q.market
  AND c.symbol = q.symbol AND c.open_time = q.minute_start AND c.recorded_at <= %(hasta)s
WHERE q.market = 'FUTURES' AND q.symbol = %(symbol)s AND q.channel = 'mark-price'
  AND q.minute_start BETWEEN %(primero)s AND %(ultimo)s AND q.recorded_at <= %(hasta)s
"""


class DatoInvalido(Exception):
    """A row of the feed that is not what its channel promises."""


class SinCobertura(Exception):
    """The interest of the life has no coverage at the cut."""


def _numero(text: object, what: str) -> Decimal:
    value = _positivo(text)
    if value is None:
        raise DatoInvalido(f"{what}: {text!r}")
    return value


class Liberador:
    """The release of the observations of a set of channels (``marca.t_lib``).

    The progress of a channel never goes back, so the first instant at which it has reached a
    time is looked up by bisection in its arrivals; between two of them, an event channel gets
    there at ``tau + L``."""

    def __init__(self, canales: Sequence[Canal], L: timedelta, V: timedelta) -> None:
        self.L, self.V = L, V
        self.alcances = [self._alcance(canal) for canal in canales]

    def _alcance(self, canal: Canal) -> Callable[[datetime], datetime | None]:
        if isinstance(canal, CanalPeriodico):
            taus: list[datetime] = []  # the greatest one received by each arrival
            when: list[datetime] = []
            for tau, disponible in canal.valores:
                if not taus or tau > taus[-1]:
                    taus.append(tau)
                    when.append(disponible)

            def periodico(tau: datetime) -> datetime | None:
                n = bisect_left(taus, tau)
                return when[n] if n < len(when) else None

            return periodico

        arrivals = canal.llegadas()

        def sucesos(tau: datetime) -> datetime | None:
            def reached(t: datetime) -> bool:
                done = progreso(canal, t, self.L, self.V)
                return done is not None and done >= tau

            n = bisect_left(arrivals, True, key=reached)
            first = arrivals[n] if n < len(arrivals) else None
            alone = tau + self.L
            if (first is None or alone < first) and reached(alone):
                return alone
            return first

        return sucesos

    def __call__(self, tau: datetime, disponible_en: datetime) -> datetime | None:
        out = disponible_en
        for alcance in self.alcances:
            when = alcance(tau)
            if when is None:
                return None
            out = max(out, when)
        return out


@dataclass(frozen=True)
class Alimento:
    """What the feed of a life says up to the mark of the cut."""

    corte: Corte
    mercado: Mercado
    # when each mark and each rate came: what the base asks for of what a funding used
    marks: dict[datetime, datetime]
    tasas: dict[datetime, datetime]
    nivel: int  # the depth of its books: 50, or 5 without that channel


def _instante(kucoin: str, nanosegundos: bool) -> datetime:
    micros = int(kucoin) // 1000 if nanosegundos else int(kucoin) * 1000
    return EPOCA + timedelta(microseconds=micros)


def _nivel(level: Sequence[object], what: str) -> Nivel:
    return Nivel(_numero(level[0], what), _numero(level[1], what))


def _libros(rows: Sequence[tuple[Any, ...]], symbol: str) -> tuple[LibroRecibido, ...]:
    """The books in the order of their reception. An invalid one has no levels, and it still
    decides: the one before it is not in force any more (F5E3-01)."""
    out = []
    for valid, recibido, sequence, bids, asks in rows:
        what = f"a book of {symbol} received at {recibido}"
        if not valid:
            empty = Libro(f"invalido:{recibido.isoformat()}", (), ())
            out.append(LibroRecibido(empty, recibido, False))
            continue
        sides = [tuple(_nivel(level, what) for level in side) for side in (bids, asks)]
        out.append(LibroRecibido(Libro(str(sequence), *sides), recibido, True))
    return tuple(out)


def leer(
    conn: psycopg.Connection,
    corte: Corte,
    par: Par,
    interes: int,
    L: timedelta,
    V: timedelta,
) -> Alimento:
    """All the feed of the life of ``interes``, up to the cut."""
    lectura, hasta = Lectura(conn, corte, par), corte.hasta
    found = lectura.row(COBERTURA, interes=interes)
    if found is None or found[0] is None:
        raise SinCobertura(f"{par[1]}: the interest {interes} is not covered at {hasta}")
    desde, l50 = found
    futuros, nivel = par[0] == "FUTURES", 50 if l50 else 5
    pruebas = tuple(p for (p,) in lectura.rows(PRUEBAS, antes=desde, fin=hasta))
    gaps = huecos(lectura, desde, L)
    canales: list[Canal] = [CanalSucesos("last", pruebas, gaps)]

    values: dict[tuple[datetime, Decimal], datetime] = {}
    if futuros:
        arrived = []
        for time, value, recibido in lectura.rows(MARKS, desde=desde):
            tau = _instante(time, False)
            arrived.append((tau, recibido))
            values.setdefault((tau, _numero(value, f"a mark of {par[1]} at {tau}")), recibido)
        canales.append(CanalPeriodico("mark", tuple(arrived)))
    liberar = Liberador(canales, L, V)

    def liberada(tau: datetime, disponible: datetime) -> datetime | None:
        when = liberar(tau, disponible)
        return when if when is not None and when <= hasta else None

    # One sequence is one operation, as for the recorder (F5E3C2-15), and the engine names it by
    # it: of its versions, with another time or another price, the first one received; and until
    # that one is released there is none. All of them go apart, for the bound (F5E5B-09).
    operaciones: list[Operacion] = []
    first: dict[int, tuple[Any, ...]] = {}
    variantes: dict[int, list[Variante]] = {}

    def variante(number: int, row: tuple[Any, ...]) -> Variante:
        tau = _instante(row[0], True)
        return Variante(tau, _numero(row[1], f"an operation of {par[1]} at {tau}"), number, row[2])

    for time, price, sequence, recibido in lectura.rows(OPERACIONES, desde=desde):
        number, row = int(sequence), (time, price, recibido)
        if number in first:
            if first[number][:2] != row[:2]:
                kept = variantes.setdefault(number, [variante(number, first[number])])
                kept.append(variante(number, row))
            continue
        first[number] = row
        tau = _instante(time, True)
        when = liberada(tau, recibido)
        if when is not None:
            amount = _numero(price, f"an operation of {par[1]} at {tau}")
            operaciones.append(Operacion(tau, amount, number, recibido, when))
    marks = []
    received: dict[datetime, datetime] = {}
    for (tau, value), recibido in values.items():
        when = liberada(tau, recibido)
        if when is not None and tau not in received:
            marks.append(ValorMark(tau, value, when))
            received[tau] = recibido

    books = _libros(lectura.rows(LIBROS, desde=desde, nivel=nivel), par[1])
    tasas, tks = {}, ()
    funding = []
    if futuros:
        for t_k, rate, recorded in lectura.rows(TASAS, desde=desde):
            when = liberada(t_k, recorded)
            if when is not None:
                funding.append(TasaFunding(t_k, rate, when))
                tasas[t_k] = recorded
        due = lectura.row(VENCIMIENTOS, desde=desde)
        tks = tuple(due[0]) if due is not None else ()
    mercado = Mercado(
        operaciones=tuple(sorted(operaciones, key=lambda o: (o.tau, o.secuencia))),
        marks=tuple(sorted(marks, key=lambda m: m.tau)),
        libros=books,
        pruebas_libro=pruebas,
        desconexiones=tuple(Desconexion(*row) for row in lectura.rows(CORTES, desde=desde)),
        funding=tuple(funding),
        tks=tks,
        canales=tuple(canales),
        velas=_velas(lectura, gaps, L),
        variantes=contradichas(v for group in variantes.values() for v in group),
    )
    return Alimento(corte, mercado, received, tasas, nivel)


def _velas(lectura: Lectura, gaps: Sequence[Hueco], L: timedelta) -> tuple[VelaLast, ...]:
    """The candles of the minutes of the gaps, each released when it was available."""
    minutes: set[datetime] = set()
    for gap in gaps:
        minutes.update(m for m, _ in gap.velas)
    if not minutes:
        return ()
    rows = lectura.rows(VELAS_HUECO, minutos=sorted(minutes))
    return tuple(VelaLast(m, high, low, recorded, recorded) for m, high, low, recorded in rows)


def _de_hueco(gaps: Sequence[Hueco], L: timedelta) -> Callable[[datetime], bool]:
    """Whether a minute is of a gap: its source is its candle, and nothing is checked against it."""
    spans = [gap.minutos(L) for gap in gaps]
    return lambda minute: any(a <= minute and (b is None or minute <= b) for a, b in spans)


def _discrepancia(extremos: Sequence[tuple[Any, Any]]) -> tuple[tuple[Any, Any], tuple[Any, Any]]:
    """The nearest and the farthest of each extreme, among those of its versions (low, high)."""
    bajos, altos = zip(*extremos, strict=True)
    return (min(bajos), max(bajos)), (min(altos), max(altos))


def series(lectura: Lectura, desde: datetime, L: timedelta) -> Series:
    """The state of each minute, of the last and of the mark, from that of ``desde``, as it was
    known at the mark of the cut: they give worlds and corrections, so a later row does not exist
    yet, whatever it is (F5E5B-06).

    Those of the last follow the rules of its reader (``minute_statuses``): a candle that came
    late can make a closed minute ``discrepante``. So does the check of its operations against its
    candle (F5E5B-05): one that ``discrepa`` has not all of them, even with the same extremes. And
    until the check comes, nothing says that they are all there."""
    given = lectura.given
    primero, hasta = desde.replace(second=0, microsecond=0), given["hasta"]
    span = {"primero": primero, "ultimo": hasta}
    counts: dict[datetime, tuple[str, str]] = {}
    day = primero.replace(hour=0, minute=0)
    while day <= hasta:
        counts |= minute_statuses(lectura.conn, given["market"], given["symbol"], day, hasta)
        day += timedelta(days=1)
    checks = {minute: said for minute, *said in lectura.rows(CONTRASTES, **span)}
    # also the gap that ends when the first minute begins, that is of the gap too
    de_hueco = _de_hueco(huecos(lectura, primero - timedelta.resolution, L), L)
    last = {}
    for minute, state, low, high, other_low, other_high in lectura.rows(ULTIMOS, **span):
        terminal, counted = counts.pop(minute, (None, state))
        counted = DISCREPANTE if DISCREPANTE in (state, counted) else state
        versions = [(low, high)]
        if other_low is not None:
            versions.append((other_low, other_high))
        left = None  # what the check leaves open
        if minute in checks:
            result, reasons, feed_low, feed_high = checks[minute]
            if result == "discrepa":
                counted = DISCREPANTE
                if feed_low is not None:
                    versions.append((feed_low, feed_high))
                left = "contradictoria" if reasons.startswith("contradictoria") else None
        elif not de_hueco(minute):
            left = "ausente" if hasta >= minute + SIN_CONTRASTE else "pendiente"
        # one without the other version still has its extremes: what is missing is up to them
        lows, highs = _discrepancia(versions) if counted == DISCREPANTE else (None, None)
        last[minute] = MinutoLast(counted, terminal, lows, highs, left)
    for minute, (terminal, _) in counts.items():
        if primero <= minute <= hasta:
            last[minute] = MinutoLast(None, terminal)
    mark = {}
    if lectura.par[0] == "FUTURES":
        for minute, own, flow in lectura.rows(PROPIAS, **span):
            mark[minute] = MinutoMark(own, flow if own else None, True)
    return Series(last, mark)


__all__ = [
    "Alimento",
    "DatoInvalido",
    "Liberador",
    "SinCobertura",
    "leer",
    "series",
]
