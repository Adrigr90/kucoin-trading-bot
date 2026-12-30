"""What the snapshot says of the market (``02`` §7.5.9): the metadata, the fees, the book, the
quotes, the volatility, the hourly closes and the funding of each instrument, only from what was
recorded and known at ``at``.

**A datum that is missing is absent.** It is never filled in with an older one or with another
source, and the F4 decides. An instrument whose metadata are missing or do not have their form is
left out with its reason; if a life of the account needs it, the reading fails
(``SnapshotError``), because without it that life has no value.

**The book is chosen first and judged afterwards** (F5E5-15): the last one received of the depth
that its coverage promises, among the batches known at ``at``. If that one is invalid there is no
bid and no ask, and no older valid book is used.

**A quote carries the older of its two instants,** the one of KuCoin and the one of its
reception: a clock of KuCoin that runs ahead never makes a price younger than its reading.

**The fee is of the pair** (F5E5-11): only if its identity in the observation in force is, byte
for byte, the calibrated one."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import psycopg
from pydantic import ValidationError

from kbot.capa.captura import Par
from kbot.core.decimal import accounting
from kbot.history.timeframes import Quality
from kbot.indicators.price import ATR
from kbot.indicators.series import Point
from kbot.market.reference import contrato
from kbot.risk.quantize import exact
from kbot.risk.snapshot import (
    Atr,
    Book,
    BookLevel,
    CalendarPeriod,
    Funding,
    FundingCalendar,
    FuturesMetadata,
    HourlyClose,
    Instrument,
    NextRate,
    Quote,
    Quotes,
    RiskTier,
    RiskTierTable,
    Settlement,
    SnapshotError,
    SpotMetadata,
)

MINUTO: Final = timedelta(minutes=1)
SEGUNDO: Final = timedelta(seconds=1)
_TICK: Final = timedelta(microseconds=1)
RELEVO: Final = MINUTO  # what an announcement of the funding still holds after the next one
HORA: Final = timedelta(hours=1)
VENTANA_ATR: Final = timedelta(hours=24)
# the newest candle of the ATR opens at most this long before the minute of ``at``: one closed
# minute may still be missing
RETRASO_ATR: Final = timedelta(minutes=2)
PERIODO_ATR: Final = 14
VENTANA_CIERRES: Final = timedelta(days=30)
VIGENCIA_COMISION: Final = timedelta(hours=36)  # [R] (F5E5-11)
EPOCA: Final = datetime(1970, 1, 1, tzinfo=UTC)

# Kraken's contract has other names (§7.12.6): it says its largest position, not an order, and the
# cap of its funding, that in KuCoin comes with each rate
INSTRUMENT: Final = """
SELECT observed_at, base_currency, tick_size, quantity_step, multiplier, min_quantity, min_funds,
       coalesce(raw ->> 'maxBaseOrderSize', raw ->> 'maxPositionSize'),
       coalesce(raw ->> 'maxMarketOrderSize', raw ->> 'maxPositionSize'),
       raw ->> 'maxRelativeFundingRate'
FROM market.instruments
WHERE market = %(market)s AND symbol = %(symbol)s
  AND observed_at <= %(at)s AND recorded_at <= %(at)s
ORDER BY observed_at DESC
LIMIT 1
"""
# the last tier of Kraken has no ceiling: a million millions, where no position gets
TIERS: Final = """
SELECT observed_at, level, min_risk_limit, least(max_risk_limit, 1000000000000), maintain_margin
FROM market.risk_tiers
WHERE market = 'FUTURES' AND symbol = %(symbol)s AND recorded_at <= %(at)s
  AND observed_at = (
      SELECT max(t.observed_at) FROM market.risk_tiers t
      WHERE t.market = 'FUTURES' AND t.symbol = %(symbol)s
        AND t.observed_at <= %(at)s AND t.recorded_at <= %(at)s
  )
ORDER BY level
"""
FEE: Final = """
SELECT (
    SELECT p.identity FROM trading.fee_observation_pairs p
    WHERE p.market = %(market)s AND p.symbol = %(symbol)s
      AND p.source = o.source AND p.received_at = o.received_at
)
FROM trading.fee_observations o
WHERE o.received_at <= %(at)s AND o.recorded_at <= %(at)s
  AND o.received_at > %(desde)s
ORDER BY o.received_at DESC, o.source
LIMIT 1
"""
# whether an open coverage promises depth 50; NULL without any open coverage
COVERAGE: Final = """
SELECT bool_or(a.l50)
FROM market.feed_coverage a
JOIN market.feed_batches b ON b.batch_id = a.batch_id
WHERE a.kind = 'abierta' AND a.market = %(market)s AND a.symbol = %(symbol)s
  AND b.recorded_at <= %(at)s
  AND NOT EXISTS (
      SELECT 1 FROM market.feed_coverage c
      JOIN market.feed_batches d ON d.batch_id = c.batch_id
      WHERE c.interest_id = a.interest_id AND c.kind = 'cerrada' AND d.recorded_at <= %(at)s
  )
"""
BOOK: Final = """
SELECT k.valid, k.recibido, k.published_at, k.bids, k.asks
FROM market.feed_books k
JOIN market.feed_batches b ON b.batch_id = k.batch_id
WHERE k.market = %(market)s AND k.symbol = %(symbol)s AND k.depth = %(depth)s
  AND k.segundo <= %(at)s AND k.recibido <= %(at)s AND b.recorded_at <= %(at)s
ORDER BY k.segundo DESC, k.recibido DESC, k.orden DESC
LIMIT 1
"""
TRADE: Final = """
SELECT t.price, t.kucoin_time, t.recibido
FROM market.feed_trades t
JOIN market.feed_batches b ON b.batch_id = t.batch_id
WHERE t.market = %(market)s AND t.symbol = %(symbol)s
  AND t.recibido <= %(at)s AND b.recorded_at <= %(at)s
ORDER BY t.recibido DESC, t.sequence::numeric DESC, t.orden DESC
LIMIT 1
"""
MARK: Final = """
SELECT m.value, m.kucoin_time, m.recibido
FROM market.feed_marks m
JOIN market.feed_batches b ON b.batch_id = m.batch_id
WHERE m.symbol = %(symbol)s AND m.recibido <= %(at)s AND b.recorded_at <= %(at)s
ORDER BY m.recibido DESC, m.kucoin_time::numeric DESC, m.orden DESC
LIMIT 1
"""
CANDLES: Final = """
SELECT open_time, open, high, low, close, volume, state
FROM market.candles
WHERE series = 'last' AND market = %(market)s AND symbol = %(symbol)s
  AND open_time >= %(desde)s AND open_time <= %(hasta)s AND recorded_at <= %(at)s
ORDER BY open_time
"""
CLOSES: Final = """
SELECT open_time, close
FROM market.candles
WHERE series = 'last' AND market = %(market)s AND symbol = %(symbol)s
  AND open_time = ANY(%(minutos)s) AND recorded_at <= %(at)s AND state <> 'discrepante'
ORDER BY open_time
"""
NEXT_RATE: Final = """
SELECT rate, funding_time, observed_at, rate_cap, rate_floor
FROM market.funding_rates
WHERE market = 'FUTURES' AND symbol = %(symbol)s AND kind = 'previsto'
  AND funding_time >= %(at)s - interval '2 days'
  AND observed_at <= %(at)s AND recorded_at <= %(at)s
ORDER BY observed_at DESC, funding_time DESC
LIMIT 1
"""
SETTLEMENTS: Final = """
SELECT funding_time, rate
FROM market.funding_rates
WHERE market = 'FUTURES' AND symbol = %(symbol)s AND kind = 'liquidado'
  AND funding_time >= %(desde)s AND funding_time <= %(at)s AND recorded_at <= %(at)s
ORDER BY funding_time
"""
# the first hour of the history that Kraken gives of a contract (§7.12.6): its rates begin before
# there is any announcement. KuCoin's have no ``origen``
HISTORIA: Final = """
SELECT min(funding_time)
FROM market.funding_rates
WHERE market = 'FUTURES' AND symbol = %(symbol)s AND kind = 'liquidado' AND origen = 'historia'
  AND funding_time > %(desde)s - interval '1 hour' AND funding_time <= %(at)s
  AND recorded_at <= %(at)s
"""
# the announcements that hold somewhere after ``desde``: from the last one read a minute before it.
# Of several equal in a row, the first and those read within the minute before a settlement of
# their own sequence, which is what ``calendario`` needs
ANNOUNCED: Final = """
WITH vistas AS (
    SELECT f.observed_at, f.funding_time, f.granularity_ms
    FROM market.funding_rates f
    WHERE f.market = 'FUTURES' AND f.symbol = %(symbol)s AND f.kind = 'previsto'
      AND f.funding_time >= %(desde)s - interval '2 days'
      AND f.observed_at <= %(at)s AND f.recorded_at <= %(at)s
), en_vigor AS (
    SELECT v.observed_at, v.funding_time, v.granularity_ms,
           (lag(v.funding_time) OVER w, lag(v.granularity_ms) OVER w)
               IS DISTINCT FROM (v.funding_time, v.granularity_ms) AS cambia
    FROM vistas v
    WHERE v.observed_at >= coalesce(
        (SELECT max(u.observed_at) FROM vistas u
         WHERE u.observed_at <= %(desde)s - interval '1 minute'),
        '-infinity'
    )
    WINDOW w AS (ORDER BY v.observed_at, v.funding_time)
)
SELECT observed_at, funding_time, granularity_ms
FROM en_vigor
WHERE cambia OR mod(
    (extract(epoch FROM funding_time - observed_at) * 1000000)::int8 - 1, granularity_ms * 1000
) BETWEEN 0 AND 59999999
ORDER BY observed_at, funding_time
"""


@dataclass(frozen=True)
class Mercado:
    """The instruments of a snapshot, and what the evaluation must say of them."""

    instrumentos: tuple[Instrument, ...]
    fuera: Mapping[Par, str]  # left out, with the reason
    sin_comision: Mapping[Par, str]  # without a fee, with the reason

    def multiplicadores(self) -> dict[str, Decimal]:
        return {
            i.symbol: i.metadata.multiplier
            for i in self.instrumentos
            if isinstance(i.metadata, FuturesMetadata)
        }


class _SinForma(Exception):
    """The metadata of an instrument are missing or do not have their form."""


def activo(base: str) -> str:
    """The base asset, the same in both markets: KuCoin Futures calls XBT what Spot calls BTC."""
    return "BTC" if base == "XBT" else base


def _positivo(text: object) -> Decimal | None:
    """The exact number of a text, or None if it is not a positive one."""
    try:
        value = Decimal(str(text))
    except InvalidOperation:
        return None
    return value if value.is_finite() and value > 0 else None


def _menor(kucoin: int, recibido: datetime) -> datetime:
    """The older of an instant of KuCoin, in whole microseconds, and its reception."""
    lectura = (recibido - EPOCA) // timedelta(microseconds=1)
    return recibido if kucoin >= lectura else EPOCA + timedelta(microseconds=kucoin)


def cotizacion(row: Sequence[Any] | None, *, nanosegundos: bool) -> Quote | None:
    """The quote of a trade, whose time is in nanoseconds, or of a mark, in milliseconds."""
    if row is None:
        return None
    price = _positivo(row[0])
    if price is None:
        return None
    micros = int(row[1]) // 1000 if nanosegundos else int(row[1]) * 1000
    return Quote(price=price, observed_at=_menor(micros, row[2]))


@exact
def libro(
    row: Sequence[Any] | None, multiplicador: Decimal
) -> tuple[Book, Quote | None, Quote | None]:
    """The book in base units with its bid and its ask, or the invalid book without them."""
    invalid = (Book(valid=False), None, None)
    if row is None:
        return invalid
    valid, recibido, publicado, bids, asks = row
    if not valid or not bids or not asks:
        return invalid
    sides: list[tuple[BookLevel, ...]] = []
    for side in (bids, asks):
        levels = []
        for level in side:
            price, size = _positivo(level[0]), _positivo(level[1])
            if price is None or size is None:
                return invalid
            levels.append(BookLevel(price=price, size=size * multiplicador))
        sides.append(tuple(levels))
    if sides[0][0].price >= sides[1][0].price:
        return invalid
    try:
        book = Book(valid=True, bids=sides[0], asks=sides[1])
    except ValidationError:
        return invalid
    instante = min(publicado, recibido)
    return (
        book,
        Quote(price=book.bids[0].price, observed_at=instante),
        Quote(price=book.asks[0].price, observed_at=instante),
    )


def atr(rows: Iterable[Sequence[Any]], at: datetime) -> Atr | None:
    """ATR(14) of the 1-minute candles, in order. A missing or a discrepant minute starts it
    again; without a recent candle there is none (the F4 does not judge its age)."""
    indicator = ATR(PERIODO_ATR)
    last: datetime | None = None
    value: float | None = None
    for open_time, open_, high, low, close, volume, state in rows:
        if state == "discrepante" or (last is not None and open_time != last + MINUTO):
            indicator.reset()
            value = None
        if state == "discrepante":
            last = None
            continue
        point = Point(
            open_time,
            float(open_),
            float(high),
            float(low),
            float(close),
            float(volume or 0),
            True,
            Quality.SOLO_REST,
            Quality.SOLO_REST,
            Quality.SOLO_REST,
            None,
            1,
            0,
            None,
        )
        given = indicator.update(point)
        value = given[0] if given is not None else None
        last = open_time
    if value is None or last is None or last < at.replace(second=0, microsecond=0) - RETRASO_ATR:
        return None
    return Atr(value=value, observed_at=last + MINUTO)


def _primera(following: datetime, step: timedelta, moment: datetime) -> datetime:
    """The first settlement of the sequence of ``following`` at or after ``moment``."""
    return following - (following - moment) // step * step


def calendario(
    rows: Iterable[tuple[datetime, datetime, int | None]], historia: datetime | None = None
) -> FundingCalendar | None:
    """The calendar of the announcements (observed, next settlement, granularity in ms), in the
    order in which they were read, or None if one of them does not say its granularity.

    The rule is that of ``trading.funding_instants`` in the base (§7.5.15). An announcement holds
    from its reading until a minute after the next one, and names the settlement it announces
    and the ones that follow it. In its first minute it also names the one before: read just
    before a settlement, KuCoin already announces the next. So one that another announcement
    takes back in time is not expected, and one that had already passed still is.

    The first settlement of the calendar, before its history, is only where it starts.

    ``historia`` is the first hour that Kraken's own history gives: up to the first announcement,
    its settlements are one each hour, and the history of the calendar starts there."""
    said: list[tuple[datetime, datetime, timedelta]] = []
    for observed, following, milliseconds in rows:
        if milliseconds is None or milliseconds < 60_000 or milliseconds % 1000:
            return None
        said.append((observed, following, timedelta(milliseconds=milliseconds)))
    if not said:
        return None
    named: set[datetime] = set()
    history = said[0][0]  # itself included, which the rest leave to the one before
    for index, (observed, following, step) in enumerate(said):
        since = observed if observed == history else observed + _TICK
        moment = _primera(following, step, since)
        until = said[index + 1][0] + RELEVO if index + 1 < len(said) else observed + RELEVO
        while moment <= until:
            if moment >= following or moment <= observed + RELEVO:
                named.add(moment)
            moment += step
    _, following, step = said[0]
    moments = [_primera(following, step, history) - step, *sorted(named)]
    if historia is not None and historia < history:
        hours = (min(moments[1:], default=history) - historia) // HORA
        before = [historia + k * HORA for k in range(hours + 1)]
        moments = [t for t in before if t < min(moments[1:], default=history)] + moments[1:]
        history = historia
    # and the last one holds from now on
    observed, following, step = said[-1]
    since = max(observed, moments[-1]) + _TICK
    moments.append(max(following, _primera(following, step, since)))
    periods: list[CalendarPeriod] = []
    for index, moment in enumerate(moments):
        gap = moments[index + 1] - moment if index + 1 < len(moments) else step
        seconds = -(-gap // SEGUNDO)  # it only has to reach the next one
        current = periods[-1] if periods else None
        if (
            current is None
            or current.granularity_seconds != seconds
            or (moment - current.first) % timedelta(seconds=seconds)
        ):
            periods.append(CalendarPeriod(first=moment, granularity_seconds=seconds))
    return FundingCalendar(history_from=history, periods=tuple(periods))


def comision(
    par: Par, calibrada: Mapping[Par, str] | None, observada: str | None, vigente: bool
) -> tuple[str | None, str | None]:
    """The identity of the fee of a pair if it is the calibrated one, or the reason of its
    absence (F5E5-11)."""
    if calibrada is None:
        return None, "sin identidad calibrada"
    if not vigente:
        return None, "sin observación vigente"
    if par not in calibrada:
        return None, "el par no está calibrado"
    if observada is None:
        return None, "el par no está en la observación vigente"
    if observada != calibrada[par]:
        return None, f"cambio de comisión: {calibrada[par]} calibrada, {observada} observada"
    return observada, None


class _Lectura:
    """The queries of one instrument, all with the same cut."""

    def __init__(self, conn: psycopg.Connection, par: Par, at: datetime) -> None:
        self.conn = conn
        self.given = {"market": par[0], "symbol": par[1], "at": at}

    def rows(self, sql: str, **more: Any) -> list[tuple[Any, ...]]:
        return self.conn.execute(sql, {**self.given, **more}).fetchall()

    def row(self, sql: str, **more: Any) -> tuple[Any, ...] | None:
        found = self.rows(sql, **more)
        return found[0] if found else None


def _tramos(rows: Sequence[tuple[Any, ...]], symbol: str) -> RiskTierTable | None:
    if not rows:
        return None
    return RiskTierTable(
        table_id=f"{symbol}@{rows[0][0].astimezone(UTC).isoformat()}",
        tiers=tuple(
            RiskTier(level=level, min_risk_limit=low, max_risk_limit=high, maintain_margin=margin)
            for _, level, low, high, margin in rows
        ),
    )


def _metadatos(
    par: Par, read: _Lectura, identidad: str | None, topes: tuple[Decimal | None, Decimal | None]
) -> tuple[str, SpotMetadata | FuturesMetadata, Decimal]:
    """The base asset, the metadata in force and the base units of what the books count."""
    row = read.row(INSTRUMENT)
    if row is None:
        raise _SinForma("sin metadatos")
    observed, base, tick, step, multiplier, min_quantity, min_funds, most, most_market, cap = row
    version = f"{par[1]}@{observed.astimezone(UTC).isoformat()}"
    sizes = [_positivo(most)] if par[0] == "SPOT" else [_positivo(most), _positivo(most_market)]
    if None in sizes:
        raise _SinForma("sin tamaño máximo de orden")
    largest = min(size for size in sizes if size is not None)
    try:
        if par[0] == "SPOT":
            category, coefficient = (None, None)
            if identidad is not None:
                category, text = identidad.split("|")[:2]
                coefficient = Decimal(text)
            return (
                activo(base),
                SpotMetadata(
                    market="SPOT",
                    version=version,
                    base_order_step=step,
                    min_base_order_size=min_quantity,
                    min_funds=min_funds,
                    max_base_order_size=largest,
                    tick_size=tick,
                    fee_category=category,
                    taker_fee_coefficient=coefficient,
                ),
                Decimal(1),
            )
        unit, coins = contrato(step, multiplier)
        with accounting():  # whatever the context of the caller (F5K2-06)
            lot, left = divmod(step, unit)
            orders, rest = divmod(largest, unit)
        # of what the exchange counts in coins, an order takes the whole contracts that fit
        if left != 0 or (unit == 1 and rest != 0):
            raise _SinForma("contratos que no son enteros")
        if (limit := _positivo(cap)) is not None:
            topes = limit, limit.copy_negate()
        return (
            activo(base),
            FuturesMetadata(
                market="FUTURES",
                version=version,
                lot_size=int(lot),
                multiplier=coins,
                max_order_qty=int(orders),
                tick_size=tick,
                risk_tiers=_tramos(read.rows(TIERS), par[1]),
                taker_fee_rate=None if identidad is None else Decimal(identidad),
                funding_rate_cap=topes[0],
                funding_rate_floor=topes[1],
            ),
            multiplier,
        )
    except ValidationError as error:
        raise _SinForma(f"metadatos sin su forma: {error.errors()[0]['msg']}") from error
    except ArithmeticError as error:
        raise _SinForma(f"metadatos sin una cuenta exacta: {error!r}") from error


def _cierres(read: _Lectura, at: datetime) -> tuple[HourlyClose, ...]:
    """The close of the last minute of each whole hour of the window."""
    end = at.replace(minute=0, second=0, microsecond=0)
    hours = VENTANA_CIERRES // HORA
    minutes = [end - n * HORA - MINUTO for n in range(hours)]
    return tuple(
        HourlyClose(hour=open_time + MINUTO - HORA, close=close)
        for open_time, close in read.rows(CLOSES, minutos=minutes)
    )


def _instrumento(
    par: Par, read: _Lectura, at: datetime, desde: datetime, identidad: str | None
) -> Instrument:
    futures = par[0] == "FUTURES"
    following = read.row(NEXT_RATE) if futures else None
    topes = (following[3], following[4]) if following is not None else (None, None)
    base, metadata, multiplier = _metadatos(par, read, identidad, topes)
    covered = read.row(COVERAGE)
    deep = covered[0] if covered is not None else None
    row = None if deep is None else read.row(BOOK, depth=50 if deep else 5)
    book, bid, ask = libro(row, multiplier)
    minute = at.replace(second=0, microsecond=0)
    candles = read.rows(CANDLES, desde=minute - VENTANA_ATR, hasta=minute - MINUTO)
    funding = None
    if futures:
        since = read.rows(HISTORIA, desde=desde)[0][0]
        calendar = calendario(read.rows(ANNOUNCED, desde=desde), since)  # type: ignore[arg-type]
        if calendar is not None:
            funding = Funding(
                next_rate=None
                if following is None
                else NextRate(
                    rate=following[0],
                    funding_time=following[1],
                    obtained_at=following[2],
                    accepted=True,  # its meaning is verified (D04)
                ),
                settlements=tuple(
                    Settlement(at=moment, rate=rate, accepted=True)
                    for moment, rate in read.rows(SETTLEMENTS, desde=desde)
                ),
                calendar=calendar,
            )
    return Instrument(
        market=par[0],
        symbol=par[1],
        base_asset=base,
        metadata=metadata,
        quotes=Quotes(
            bid=bid,
            ask=ask,
            last=cotizacion(read.row(TRADE), nanosegundos=True),
            mark=cotizacion(read.row(MARK), nanosegundos=False) if futures else None,
        ),
        book=book,
        atr_1m=atr(candles, at),
        hourly_closes=_cierres(read, at),
        funding=funding,
    )


def leer(
    conn: psycopg.Connection,
    at: datetime,
    pares: Iterable[Par],
    *,
    necesarios: Iterable[Par],
    calibrada: Mapping[Par, str] | None,
    ventana_funding: timedelta,
    asentado: Mapping[str, datetime],
) -> Mercado:
    """The instruments of ``pares`` and of ``necesarios``, those of a life of the account.

    ``asentado`` gives, for each contract with a position, the instant to which its funding is
    booked: the calendar and the settlements go back to it if it is before the window."""
    needed = set(necesarios)
    found: list[Instrument] = []
    out: dict[Par, str] = {}
    unpaid: dict[Par, str] = {}
    for par in sorted(needed | set(pares)):
        read = _Lectura(conn, par, at)
        observed = read.row(FEE, desde=at - VIGENCIA_COMISION)
        identity, reason = comision(
            par, calibrada, observed[0] if observed else None, observed is not None
        )
        since = min(at - ventana_funding, asentado.get(par[1], at))
        try:
            found.append(_instrumento(par, read, at, since, identity))
        except (_SinForma, ValidationError) as error:
            if par in needed:
                raise SnapshotError(f"{par[1]}, con una vida abierta: {error}") from error
            out[par] = str(error)
            continue
        if reason is not None:
            unpaid[par] = reason
    return Mercado(tuple(found), out, unpaid)
