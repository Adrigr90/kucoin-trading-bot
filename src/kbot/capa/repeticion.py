"""What a life replays: the feed of its own coverage, as the engine reads it (``02`` §7.2.12,
point 13, and §7.5.18).

**The cut is a batch**, like that of the reference price (``kbot.capa.alimento``): everything is
read up to it, and nothing is known after its mark. So the number of the batch is all that a
replay needs, and a row received later by another path does not exist yet.

**The feed of a life is that of its interest.** It is read from the start of its coverage, which
is before its entry (§7.3.3), so the first look of its stop finds the last operation of before.
A gap that began before is read too, with its candles.

**A step does not read it whole** (§7.5.19): with ``pedido``, of the operations, the marks and the
books it brings what ``kbot.capa.reducida`` asks for, with which the engine says the same.

**The release of an observation** is worked out here, for all of them at once: the instant from
which every channel has reached it, and never before its reception. It gives the same as
``kbot.sim.marca.t_lib``, one by one.

Nothing is guessed: a price or a size that is not a positive number fails the reading, and the
life waits for its owner."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa.acreditados import acreditados, creditos
from kbot.capa.alimento import PRUEBAS, VENTANA, Corte, Lectura, huecos
from kbot.capa.captura import Par
from kbot.capa.mercado import EPOCA, _positivo
from kbot.capa.reducida import Cruces, Tramos, reducir
from kbot.market.last_candles import CandleState
from kbot.market.store import minute_statuses
from kbot.sim.libros import Desconexion, LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.marca import Canales, CanalPeriodico, CanalSucesos, Hueco, Liberador, admitida
from kbot.sim.motor import Mercado, SinMark, TasaFunding, ValorMark, Variante, contradichas
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.resultado import Series
from kbot.sim.ventanas import MinutoLast, MinutoMark, VelaIndex
from kbot.sim.vivo import Caso

MICRO: Final = timedelta(microseconds=1)
MINUTO: Final = timedelta(minutes=1)
DISCREPANTE: Final = CandleState.DISCREPANTE.value
PAGINA: Final = 20  # the books whose levels are read together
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
SELECT b.valid, b.recibido, b.sequence
FROM market.feed_books b
WHERE b.market = %(market)s AND b.symbol = %(symbol)s AND b.depth = %(nivel)s
  AND b.batch_id <= %(lote)s AND b.recibido BETWEEN %(desde)s AND %(hasta)s
ORDER BY b.segundo, b.recibido, b.orden
"""
# One sequence is one operation, as for the recorder (F5E3C2-15), and the engine names it by it: of
# its versions, with another time or another price, the first one received since the coverage began,
# before anything else is asked of it (F5E5B-08). The others count for the bound, also those that
# came much later (F5E5B-09). Those of a list are looked up all at once: asked one by one, as when
# the table has no statistics yet, each one reads the whole life.
VERSIONES: Final = """
SELECT a.sequence, a.recibido, a.orden, a.kucoin_time, a.price
FROM market.feed_trades a
WHERE a.market = %(market)s AND a.symbol = %(symbol)s AND a.batch_id <= %(lote)s
  AND a.recibido BETWEEN %(cobertura)s AND %(hasta)s AND a.sequence = ANY(%(secuencias)s)
ORDER BY a.recibido, a.orden
"""
UNICA: Final = """
  AND NOT EXISTS (
      SELECT 1 FROM market.feed_trades a
      WHERE a.market = t.market AND a.symbol = t.symbol AND a.sequence = t.sequence
        AND a.batch_id <= %(lote)s AND a.recibido >= %(cobertura)s
        AND (a.recibido, a.orden) < (t.recibido, t.orden)
  )
"""
# One that came with one version only: what it says is certain (F5E5B-10).
SOLA: Final = """
  AND NOT EXISTS (
      SELECT 1 FROM market.feed_trades a
      WHERE a.market = t.market AND a.symbol = t.symbol AND a.sequence = t.sequence
        AND a.batch_id <= %(lote)s AND a.recibido >= %(cobertura)s
        AND (a.kucoin_time, a.price) <> (t.kucoin_time, t.price)
  )
"""
# Of the operations, those that cross an order, those of some minutes or spans of time, and those
# said to happen more than five minutes after their reception, that no span of receptions would
# find. One that is not a positive number comes too, to fail the reading.
IMPORTAN: Final = """
SELECT t.kucoin_time, t.price, t.sequence, t.recibido, t.orden
FROM market.feed_trades t
WHERE t.market = %(market)s AND t.symbol = %(symbol)s AND t.batch_id <= %(lote)s
  AND t.recibido BETWEEN %(desde)s AND %(hasta)s
  AND (t.price::numeric >= %(arriba)s::numeric OR t.price::numeric <= %(abajo)s::numeric
       OR t.price::numeric <= 0 OR t.adelantada
       OR div(t.kucoin_time::numeric, 60000000000) = ANY(%(minutos)s::numeric[])
       OR t.kucoin_time::numeric <@ %(tramos)s::nummultirange)
ORDER BY t.recibido, t.orden
"""
TRAMO: Final = """
SELECT t.kucoin_time, t.price, t.sequence, t.recibido, t.orden
FROM market.feed_trades t
WHERE t.market = %(market)s AND t.symbol = %(symbol)s AND t.batch_id <= %(lote)s
  AND t.recibido BETWEEN %(desde)s AND %(fin)s AND t.kucoin_time::numeric >= %(suelo)s
ORDER BY t.recibido, t.orden
"""
PRIMERA: Final = f"""
SELECT t.kucoin_time, t.recibido
FROM market.feed_trades t
WHERE t.market = %(market)s AND t.symbol = %(symbol)s AND t.batch_id <= %(lote)s
  AND t.recibido BETWEEN %(desde)s AND %(hasta)s AND t.kucoin_time::numeric >= %(suelo)s
{SOLA}
ORDER BY t.recibido
LIMIT 1
"""  # noqa: S608 - only the constant above
ULTIMA: Final = f"""
SELECT t.kucoin_time
FROM market.feed_trades t
WHERE t.market = %(market)s AND t.symbol = %(symbol)s AND t.batch_id <= %(lote)s
  AND t.recibido BETWEEN %(desde)s AND %(fin)s AND t.kucoin_time::numeric <= %(techo)s
  AND div(t.kucoin_time::numeric, 60000000000) <> ALL(%(fuera)s::numeric[])
{UNICA}
ORDER BY t.recibido DESC
LIMIT 1
"""  # noqa: S608 - only the constant above
ULTIMO_LIBRO: Final = """
SELECT b.segundo, b.recibido
FROM market.feed_books b
WHERE b.market = %(market)s AND b.symbol = %(symbol)s AND b.depth = %(nivel)s
  AND b.batch_id <= %(lote)s AND b.recibido BETWEEN %(desde)s AND %(fin)s
  AND b.segundo <= %(fin)s
ORDER BY b.segundo DESC, b.recibido DESC
LIMIT 1
"""
LIBRO: Final = """
SELECT b.valid, b.recibido, b.sequence
FROM market.feed_books b
WHERE b.market = %(market)s AND b.symbol = %(symbol)s AND b.depth = %(nivel)s
  AND b.batch_id <= %(lote)s AND b.segundo = %(segundo)s AND b.recibido = %(recibido)s
ORDER BY b.orden
"""
# Of the books of what is booked (``reducida.apoyos``), when the first one came.
PRIMER_LIBRO: Final = """
SELECT min(b.recibido)
FROM market.feed_books b
WHERE b.market = %(market)s AND b.symbol = %(symbol)s AND b.depth = %(nivel)s
  AND b.batch_id <= %(lote)s AND b.recibido BETWEEN %(desde)s AND %(hasta)s
  AND b.valid AND b.sequence = ANY(%(secuencias)s)
"""
# The levels of the valid ones, one a second (the unique index of ``0008``).
NIVELES: Final = """
SELECT b.recibido, b.bids, b.asks
FROM market.feed_books b
WHERE b.market = %(market)s AND b.symbol = %(symbol)s AND b.depth = %(nivel)s
  AND b.batch_id <= %(lote)s AND b.segundo = ANY(%(segundos)s) AND b.valid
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
# With the open of a candle, only where it is the close of the one before (KS3, 02 §7.12.5).
VELAS_HUECO: Final = """
SELECT c.open_time, c.high, c.low, c.recorded_at,
       CASE WHEN (SELECT e.name = 'kraken' FROM market.exchange e) THEN c.open END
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
# Those that the owner declared for a position (§7.6.6), also of a T_k whose true one came later.
DECLARADAS: Final = """
SELECT d.moment, d.value, d.recorded_at, d.audit_id
FROM trading.declared_inputs d
WHERE d.position_id = %(posicion)s AND d.kind = 'tasa' AND d.recorded_at <= %(hasta)s
ORDER BY d.moment
"""
# The candles of the index of the two minutes that touch each T_k: what its mark is supposed from if
# it never came (§7.6.5).
VELAS_INDEX: Final = """
SELECT c.open_time, c.low, c.high, c.recorded_at
FROM market.candles c
WHERE c.series = 'index' AND c.market = 'FUTURES' AND c.symbol = %(symbol)s
  AND c.open_time = ANY(%(minutos)s) AND c.recorded_at <= %(hasta)s
"""
VENCIMIENTOS: Final = "SELECT trading.funding_instants(%(symbol)s, %(desde)s, %(hasta)s)"
# A closed candle of the last, and what the WebSocket said of its minute: the last of its candles by
# the time of its publication, late or not (§3.5). Here and in the others, a bound that the join
# already implies is said too: with it the plan only opens the partitions of those days.
ULTIMOS: Final = """
SELECT c.open_time, c.state, c.low, c.high, w.low, w.high
FROM market.candles c
LEFT JOIN LATERAL (
    SELECT v.low, v.high
    FROM (
        SELECT o.published_at, o.low, o.high FROM market.ws_candles o
        WHERE o.market = c.market AND o.symbol = c.symbol AND o.open_time = c.open_time
          AND o.open_time BETWEEN %(primero)s AND %(ultimo)s
          AND o.recorded_at <= %(hasta)s
        UNION ALL
        SELECT l.published_at, l.low, l.high FROM market.late_ws_candles l
        WHERE l.market = c.market AND l.symbol = c.symbol AND l.open_time = c.open_time
          AND l.open_time BETWEEN %(primero)s AND %(ultimo)s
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
# A minute of the mark: its own candle, and the state of its flow, which is written first. Without
# an S1 one, that of the index, which can still discard the liquidation (§7.6.5).
PROPIAS: Final = """
SELECT q.minute_start, c.open_time IS NOT NULL, coalesce(c.flow_state, q.flow_state),
       x.low, x.high, x.recorded_at
FROM market.data_quality_minute q
LEFT JOIN market.candles c ON c.series = 'mark' AND c.market = q.market
  AND c.symbol = q.symbol AND c.open_time = q.minute_start
  AND c.open_time BETWEEN %(primero)s AND %(ultimo)s AND c.recorded_at <= %(hasta)s
LEFT JOIN market.candles x ON x.series = 'index' AND x.market = q.market
  AND x.symbol = q.symbol AND x.open_time = q.minute_start
  AND x.open_time BETWEEN %(primero)s AND %(ultimo)s AND x.recorded_at <= %(hasta)s
  AND c.flow_state IS DISTINCT FROM 'S1'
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


@dataclass(frozen=True)
class Alimento:
    """What the feed of a life says up to the mark of the cut."""

    corte: Corte
    mercado: Mercado
    # when each mark and each rate came: what the base asks for of what a funding used
    marks: dict[datetime, datetime]
    tasas: dict[datetime, datetime]
    # and the rates that the owner declared, each with the audit_id of its declaration (§7.6.6)
    declaradas: dict[datetime, tuple[str, datetime]]
    nivel: int  # the depth of its books: 50, or 5 without that channel
    # what came of the marks that the index supposes, each value as it was received (§7.6.6)
    vistos: tuple[tuple[datetime, Decimal], ...] = ()


def _instante(kucoin: str, nanosegundos: bool) -> datetime:
    micros = int(kucoin) // 1000 if nanosegundos else int(kucoin) * 1000
    return EPOCA + timedelta(microseconds=micros)


def _nivel(level: Sequence[object], what: str) -> Nivel:
    return Nivel(_numero(level[0], what), _numero(level[1], what))


Lados = tuple[tuple[Nivel, ...], tuple[Nivel, ...]]


class Pagina:
    """The levels of some books in a row, read from the base all together, the first time that
    one of them is looked at."""

    def __init__(self, lectura: Lectura, nivel: int, recibidos: Sequence[datetime]) -> None:
        self.lectura, self.nivel, self.recibidos = lectura, nivel, recibidos
        self.leidos: dict[datetime, Lados] | None = None

    def __getitem__(self, recibido: datetime) -> Lados:
        if self.leidos is None:
            found = {}
            asked = [at.replace(microsecond=0) for at in self.recibidos]
            for at, *sides in self.lectura.rows(NIVELES, nivel=self.nivel, segundos=asked):
                what = f"a book of {self.lectura.par[1]} received at {at}"
                bids, asks = (tuple(_nivel(level, what) for level in side) for side in sides)
                found[at] = bids, asks
            self.leidos = found
        if recibido not in self.leidos:
            raise DatoInvalido(f"the book received at {recibido} is not there any more")
        return self.leidos[recibido]


class LibroDiferido(Libro):
    """A book as any other, whose levels are read when they are looked at (§7.5.19): of the books
    that a life has to know, the engine buys and sells with very few. To be used in the
    transaction that read it."""

    __slots__ = ("_pagina", "_recibido")
    _pagina: Pagina
    _recibido: datetime

    def __init__(self, book_id: str, pagina: Pagina, recibido: datetime) -> None:
        for name, value in (("book_id", book_id), ("_pagina", pagina), ("_recibido", recibido)):
            object.__setattr__(self, name, value)

    @property
    def bids(self) -> tuple[Nivel, ...]:  # type: ignore[override]
        return self._pagina[self._recibido][0]

    @property
    def asks(self) -> tuple[Nivel, ...]:  # type: ignore[override]
        return self._pagina[self._recibido][1]

    def __repr__(self) -> str:
        return repr(Libro(self.book_id, self.bids, self.asks))


def _libros(
    lectura: Lectura, nivel: int, rows: Sequence[tuple[Any, ...]]
) -> tuple[LibroRecibido, ...]:
    """The books in the order of their reception. An invalid one has no levels, and it still
    decides: the one before it is not in force any more (F5E3-01)."""
    valid = [recibido for good, recibido, _ in rows if good]
    pages = {
        recibido: page
        for k in range(0, len(valid), PAGINA)
        for page in [Pagina(lectura, nivel, valid[k : k + PAGINA])]
        for recibido in page.recibidos
    }
    return tuple(
        LibroRecibido(LibroDiferido(str(sequence), pages[recibido], recibido), recibido, True)
        if good
        else LibroRecibido(Libro(f"invalido:{recibido.isoformat()}", (), ()), recibido, False)
        for good, recibido, sequence in rows
    )


def _nanosegundos(moment: datetime) -> int:
    return (moment - EPOCA) // timedelta(microseconds=1) * 1000


def _minutos(minutes: Collection[datetime]) -> list[int]:
    return [(m - EPOCA) // timedelta(minutes=1) for m in minutes]


class Base:
    """The operations and the books of an instrument, as ``reducida.Fuente`` asks for them, and
    never what was received after the cut."""

    def __init__(self, lectura: Lectura, desde: datetime, nivel: int, liberar: Liberador) -> None:
        self.lectura, self.liberar = lectura, liberar
        self.symbol, self.hasta = lectura.par[1], lectura.given["hasta"]
        self.desde, self.nivel = desde, nivel
        self._variantes: dict[Variante, None] = {}  # of the operations with more than one version

    def _otra(self, number: int, *versions: tuple[Any, ...]) -> None:
        """Two versions (time, price, reception) of an operation that are not the same."""
        for time, price, recibido in versions:
            tau = _instante(time, True)
            amount = _numero(price, f"an operation of {self.symbol} at {tau}")
            self._variantes[Variante(tau, amount, number, recibido)] = None

    def variantes(self) -> tuple[Variante, ...]:
        return contradichas(self._variantes)

    def _suelo(self, tau: datetime) -> dict[str, Any]:
        """From when one of ``tau`` or later was received, but for those ``adelantadas``."""
        near = tau <= self.desde + VENTANA
        since = self.desde if near else tau - VENTANA
        return {"cobertura": self.desde, "desde": since, "suelo": _nanosegundos(tau)}

    def operaciones(self, rows: Iterable[tuple[Any, ...]]) -> list[Operacion]:
        """The released ones, each as it came first: until that version is released there is
        none, though a later one might be. The others go apart."""
        out: list[Operacion] = []
        seen: dict[int, tuple[Any, ...]] = {}
        for time, price, sequence, recibido in rows:
            number, row = int(sequence), (time, price, recibido)
            if number in seen:
                if seen[number][:2] != row[:2]:
                    self._otra(number, seen[number], row)
                continue
            seen[number] = row
            tau = _instante(time, True)
            when = self.liberar(tau, recibido)
            if when is not None and when <= self.hasta:
                amount = _numero(price, f"an operation of {self.symbol} at {tau}")
                out.append(Operacion(tau, amount, number, recibido, when))
        return sorted(out, key=lambda o: (o.tau, o.secuencia))

    def primeras(self, rows: Sequence[tuple[Any, ...]]) -> list[Operacion]:
        """Of those found, with their place, the ones that are the first version of theirs."""
        if not rows:
            return []
        asked = {"cobertura": self.desde, "secuencias": sorted({row[2] for row in rows})}
        first: dict[str, tuple[Any, ...]] = {}
        for sequence, recibido, orden, *said in self.lectura.rows(VERSIONES, **asked):
            kept = first.setdefault(sequence, (recibido, orden, *said))
            if kept[2:] != tuple(said):
                self._otra(int(sequence), (*kept[2:], kept[0]), (*said, recibido))
        return self.operaciones(row[:4] for row in rows if row[3:] == first[row[2]][:2])

    def importan(
        self, cruces: Cruces, minutos: Collection[datetime], tramos: Tramos
    ) -> list[Operacion]:
        spans = ",".join(f"[{_nanosegundos(a)},{_nanosegundos(b) + 999}]" for a, b in tramos)
        given = {
            "arriba": cruces.arriba,
            "abajo": cruces.abajo,
            "minutos": _minutos(minutos),
            "tramos": f"{{{spans}}}",
        }
        return self.primeras(self.lectura.rows(IMPORTAN, desde=self.desde, **given))

    def tramo(self, tau: datetime, recibida: datetime) -> list[Operacion]:
        fin = min(recibida, self.hasta)
        return self.primeras(self.lectura.rows(TRAMO, fin=fin, **self._suelo(tau)))

    def primera(self, tau: datetime) -> datetime | None:
        found = self.lectura.row(PRIMERA, **self._suelo(tau))
        if found is None:
            return None
        when = self.liberar(_instante(found[0], True), found[1])
        return self.hasta if when is None else min(when, self.hasta)

    def ultima(self, at: datetime, fuera: Collection[datetime]) -> datetime | None:
        reached = self.liberar.progreso(at)
        if reached is None:
            return None
        given = {
            "fin": min(at, self.hasta),
            "techo": _nanosegundos(reached) + 999,
            "fuera": _minutos(fuera),
            "cobertura": self.desde,
        }
        found = self.lectura.row(ULTIMA, desde=self.desde, **given)
        return None if found is None else _instante(found[0], True)

    def _ultimo(self, at: datetime) -> list[tuple[Any, ...]]:
        given = {"desde": self.desde, "nivel": self.nivel}
        found = self.lectura.row(ULTIMO_LIBRO, fin=min(at, self.hasta), **given)
        if found is None:
            return []
        return self.lectura.rows(LIBRO, segundo=found[0], recibido=found[1], nivel=self.nivel)

    def libro(self, at: datetime) -> LibroRecibido | None:
        found = _libros(self.lectura, self.nivel, self._ultimo(at))
        return found[-1] if found else None

    def libros(self, entrada: datetime, desde: datetime) -> tuple[LibroRecibido, ...]:
        # ``desde`` may be before the entry (a doubtful minute that had begun): then the one of
        # the entry is among the later ones, or it is that of ``desde`` (F5E5B-07)
        first, last = self._ultimo(min(entrada, desde)), self._ultimo(desde)
        rows = last if first and last and first[0][1] == last[0][1] else first + last
        after = max(desde, self.desde - MICRO) + MICRO
        rows += self.lectura.rows(LIBROS, desde=after, nivel=self.nivel)
        return _libros(self.lectura, self.nivel, rows)


@dataclass(frozen=True)
class Pedido:
    """What the reading of a life depends on."""

    caso: Caso
    dudas: tuple[datetime, ...] = ()  # the minutes that may give more than one world
    sin_vela: frozenset[datetime] = frozenset()  # those whose marks the index supposes
    libros: frozenset[str] = frozenset()  # those of what is booked (``reducida.apoyos``)


def leer(
    conn: psycopg.Connection,
    corte: Corte,
    par: Par,
    interes: int,
    L: timedelta,
    V: timedelta,
    pedido: Pedido | None = None,
    posicion: str | None = None,
) -> Alimento:
    """The feed of the life of ``interes`` up to the cut: all of it or, with ``pedido``, what is
    enough to know the same. With what the owner declared of ``posicion``, the one of the life."""
    lectura, hasta = Lectura(conn, corte, par), corte.hasta
    found = lectura.row(COBERTURA, interes=interes)
    if found is None or found[0] is None:
        raise SinCobertura(f"{par[1]}: the interest {interes} is not covered at {hasta}")
    desde, l50 = found
    futuros, nivel = par[0] == "FUTURES", 50 if l50 else 5
    pruebas = tuple(p for (p,) in lectura.rows(PRUEBAS, antes=desde, fin=hasta))
    posicion = pedido.caso.posicion.id if pedido is not None else posicion
    gaps = huecos(lectura, desde, L, posicion)
    last, mark = CanalSucesos("last", pruebas, gaps), []

    values: dict[tuple[datetime, Decimal], datetime] = {}
    if futuros:
        arrived = []
        for time, value, recibido in lectura.rows(MARKS, desde=desde):
            tau = _instante(time, False)
            arrived.append((tau, recibido))
            values.setdefault((tau, _numero(value, f"a mark of {par[1]} at {tau}")), recibido)
        mark.append(CanalPeriodico("mark", tuple(arrived)))
    canales = Canales((last, *mark))
    liberar = canales.liberador(L, V)

    def liberada(tau: datetime, disponible: datetime) -> datetime | None:
        when = liberar(tau, disponible)
        return when if when is not None and when <= hasta else None

    marks = []
    received: dict[datetime, datetime] = {}
    for (tau, value), recibido in values.items():
        when = liberada(tau, recibido)
        if when is not None and tau not in received:
            marks.append(ValorMark(tau, value, when))
            received[tau] = recibido

    tasas, declared, tks = {}, {}, ()
    funding, said = [], []
    if futuros:
        for t_k, rate, recorded in lectura.rows(TASAS, desde=desde):
            when = liberada(t_k, recorded)
            if when is not None:
                funding.append(TasaFunding(t_k, rate, when))
                tasas[t_k] = recorded
        for t_k, rate, recorded, audit in lectura.rows(DECLARADAS, posicion=posicion):
            when = liberada(t_k, recorded)
            if when is not None:
                said.append(TasaFunding(t_k, rate, when))
                declared[t_k] = (audit, recorded)
        due = lectura.row(VENCIMIENTOS, desde=desde)
        tks = tuple(due[0]) if due is not None else ()
    mercado = Mercado(
        pruebas_libro=pruebas,
        desconexiones=tuple(Desconexion(*row) for row in lectura.rows(CORTES, desde=desde)),
        funding=tuple(funding),
        tks=tks,
        canales=canales,
        sin_mark=_sin_mark(lectura, {*tks, *(f.t_k for f in funding)}),
        velas=_velas(lectura, gaps),
        declaradas=tuple(said),
    )
    supposed = {s.t_k for s in mercado.sin_mark}
    looked: frozenset[datetime] = pedido.sin_vela if pedido is not None else frozenset()
    seen = tuple(
        (tau, value)
        for tau, value in values
        if tau in supposed or (looked and tau.replace(second=0, microsecond=0) in looked)
    )
    marks.sort(key=lambda m: m.tau)
    base = Base(lectura, desde, nivel, liberar)
    if pedido is not None:
        caso, apoyo = pedido.caso, None
        if pedido.libros:
            asked = {"nivel": nivel, "secuencias": sorted(map(int, pedido.libros))}
            first = lectura.row(PRIMER_LIBRO, desde=desde, **asked)
            apoyo = first[0] if first is not None else None
        mercado = reducir(
            *(base, mercado, marks, caso.posicion, caso.plan, caso.tiempos, caso.q),
            *(caso.b_ramas, hasta, pedido.dudas, apoyo),
        )
    else:
        mercado = replace(
            mercado,
            operaciones=tuple(base.operaciones(lectura.rows(OPERACIONES, desde=desde))),
            marks=tuple(marks),
            libros=_libros(lectura, nivel, lectura.rows(LIBROS, desde=desde, nivel=nivel)),
            variantes=base.variantes(),
        )
    return Alimento(corte, mercado, received, tasas, declared, nivel, seen)


def _sin_mark(lectura: Lectura, tks: Collection[datetime]) -> tuple[SinMark, ...]:
    """What the index says around each T_k, once both candles are recorded. Also around one whose
    mark came: it may have been settled without it."""
    minutes = sorted({m for t_k in tks for m in (t_k - MINUTO, t_k)})
    if not minutes:
        return ()
    found = {
        minute: VelaIndex(low, high, recorded)
        for minute, low, high, recorded in lectura.rows(VELAS_INDEX, minutos=minutes)
    }
    return tuple(
        SinMark(t_k, (found[t_k - MINUTO], found[t_k]))
        for t_k in sorted(tks)
        if t_k - MINUTO in found and t_k in found
    )


def _velas(lectura: Lectura, gaps: Sequence[Hueco]) -> tuple[VelaLast, ...]:
    """The candles of the minutes of the gaps, each released when it was available, and not before
    its first gap was known (§7.3.6): that of a minute can be written while the connection is
    already dead and nobody knows it. One of a minute that was credited before it came has no
    volume, and says nothing that its credit had not said."""
    known: dict[datetime, datetime] = {}
    for gap in gaps:
        for minute, _ in gap.velas:
            known[minute] = min(known.get(minute, gap.d), gap.d)
    if not known:
        return ()
    hasta = lectura.given["hasta"]
    credited = {x.minuto: x.desde for gap in gaps for x in gap.acreditados if x.vale(hasta)}
    return tuple(
        VelaLast(m, high, low, recorded, max(recorded, known[m]), inherited)
        for m, high, low, recorded, inherited in lectura.rows(VELAS_HUECO, minutos=sorted(known))
        if m not in credited or recorded < credited[m]
    )


def _de_hueco(gaps: Sequence[Hueco], L: timedelta) -> Callable[[datetime], bool]:
    """Whether a minute is of a gap: its source is its candle, and nothing is checked against it."""
    spans = [gap.minutos(L) for gap in gaps]
    return lambda minute: any(a <= minute and (b is None or minute <= b) for a, b in spans)


def _discrepancia(extremos: Sequence[tuple[Any, Any]]) -> tuple[tuple[Any, Any], tuple[Any, Any]]:
    """The nearest and the farthest of each extreme, among those of its versions (low, high)."""
    bajos, altos = zip(*extremos, strict=True)
    return (min(bajos), max(bajos)), (min(altos), max(altos))


def series(lectura: Lectura, desde: datetime, L: timedelta, posicion: str | None = None) -> Series:
    """The state of each minute, of the last and of the mark, from that of ``desde``, as it was
    known at the mark of the cut: they give worlds and corrections, so a later row does not exist
    yet, whatever it is (F5E5B-06).

    Those of the last follow the rules of its reader (``minute_statuses``): a candle that came
    late can make a closed minute ``discrepante``. So does the check of its operations against its
    candle (F5E5B-05): one that ``discrepa`` has not all of them, even with the same extremes. And
    until the check comes, nothing says that they are all there.

    One credited as without trades (§7.6.4) needs nothing else while no trade of it is known; nor
    one of a gap that the owner declared so for ``posicion`` (§7.6.6), that counts apart. And
    one of the mark without its S1 candle waits for that of the index as long as a gap waits for its
    own (§7.2.8): later, it counts no more than that one would."""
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
    for minute, recorded in acreditados(lectura, primero, hasta).items():
        last[minute] = MinutoLast(None, None, acreditado=recorded)
    if posicion is not None:
        for x in creditos(lectura, primero, hasta, posicion):
            if x.declarado and x.vale(hasta) and de_hueco(x.minuto):
                last[x.minuto] = MinutoLast(None, None, declarado=x.desde)
    mark = {}
    if lectura.par[0] == "FUTURES":
        for minute, own, flow, low, high, recorded in lectura.rows(PROPIAS, **span):
            in_time = recorded is not None and admitida(minute, recorded)
            index = VelaIndex(low, high, recorded) if in_time else None
            waits = index is None and admitida(minute, hasta)
            mark[minute] = MinutoMark(own, flow if own else None, True, index, waits)
    return Series(last, mark)


__all__ = [
    "Alimento",
    "Base",
    "DatoInvalido",
    "LibroDiferido",
    "Pedido",
    "SinCobertura",
    "leer",
    "series",
]
