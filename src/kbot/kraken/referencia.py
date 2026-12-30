"""What Kraken's REST answers say, in the recorder's own rows (02 §7.10.6 and §7.10.7), without
I/O: the universe, the contracts with their margins, the candles, the marks second by second, the
public trades and the funding rates.

The numbers come as text (``traductor.lee``). An answer that does not have the form that it had
on 27 December 2026 gives None, or ``DatoError``: nobody guesses what it wanted to say.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from kbot.core.decimal import accounting
from kbot.kraken.libro import LibroError, finito, positivo
from kbot.kraken.traductor import MARKET, simbolo
from kbot.market.last_candles import Ohlcv
from kbot.market.mark_candles import Evidence, OwnCandle
from kbot.market.reference import InstrumentRow, RiskTierRow
from kbot.market.timeutil import MINUTE, as_utc, floor_to, from_milliseconds, to_milliseconds
from kbot.market.universe import L50_SIZE, UNIVERSE_SIZE, UniverseEntry

PLATAFORMA = "europa"
CRITERIOS = "kraken-1"
# The categories that Kraken gave to its perpetuals. Only those of the first list are of a coin
# (KR10); one that is in neither is out, and is told.
DE_MONEDA = frozenset(
    {
        "AI",
        "Community",
        "DEX",
        "DePIN",
        "DeFi",
        "Gaming",
        "Infrastructure",
        "Layer 1",
        "Layer 2",
        "Meme",
        "Privacy",
        "Utility",
        "Web3",
    }
)
DE_OTRA_COSA = frozenset(
    {
        "Commodities",
        "Equities",
        "Forex",
        "Indices",
        "Pre-IPO",
        "Real-world assets",
        "Stablecoin",
        "xStocks",
    }
)
# Gold in a token, whose category is that of a coin.
FUERA = frozenset({"PAXG", "XAUT"})
HORA = timedelta(hours=1)
HORA_MS = 3_600_000
_HORA_DE_TASA = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00(?:\.0+)?Z")


class DatoError(ValueError):
    """An answer of Kraken that is not what its route gives."""


def lista(datos: Mapping[str, Any], nombre: str) -> list[Mapping[str, Any]]:
    rows = datos.get(nombre)
    if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
        raise DatoError(f"no list of {nombre}")
    return rows


def _positivo(value: object) -> Decimal:
    try:
        return Decimal(positivo(value))
    except LibroError as exc:
        raise DatoError(str(exc)) from None


def _finito(value: object) -> Decimal:
    try:
        return Decimal(finito(value))
    except LibroError as exc:
        raise DatoError(str(exc)) from None


def _entero(value: object) -> int:
    if not isinstance(value, str) or re.fullmatch(r"-?[0-9]{1,18}", value) is None:
        raise DatoError(f"not a whole number: {value!r}")
    return int(value)


# --- the universe and the contracts ---------------------------------------------------------


def perpetuos(instrumentos: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """The contracts whose name is one that we can keep, by our symbol."""
    found = {}
    for row in instrumentos:
        name = row.get("symbol")
        symbol = simbolo(name) if isinstance(name, str) else None
        if symbol is not None:
            found[symbol] = row
    return found


def negociable(row: Mapping[str, Any]) -> bool:
    return row.get("tradeable") is True and row.get("suspended") is False


def elegible(row: Mapping[str, Any]) -> bool:
    """KR10: a perpetual in dollars that trades now, allowed in Europe, and of a coin."""
    allowed = row.get("platformsPermitted")
    return (
        negociable(row)
        and row.get("type") == "flexible_futures"
        and row.get("quote") == "USD"
        and isinstance(allowed, list)
        and PLATAFORMA in allowed
        and row.get("category") in DE_MONEDA
        and row.get("base") not in FUERA
    )


def categorias_nuevas(contratos: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """The categories of neither list, with their contracts: somebody has to look at them."""
    new: dict[str, list[str]] = {}
    for symbol, row in sorted(contratos.items()):
        if row.get("category") not in DE_MONEDA | DE_OTRA_COSA:
            new.setdefault(str(row.get("category")), []).append(symbol)
    return new


def universo(
    contratos: Mapping[str, Mapping[str, Any]],
    tickers: Iterable[Mapping[str, Any]],
    *,
    evaluated_at: datetime,
) -> list[UniverseEntry]:
    """The contracts that can be in, by their volume of 24 h in dollars, and by name in a tie.
    One without a bid below its ask, or without volume, is out: nothing is known of its cost."""
    evaluated_at = as_utc(evaluated_at, "evaluated_at")
    ranked: list[tuple[Decimal, str, Decimal, Decimal]] = []
    for ticker in tickers:
        name = ticker.get("symbol")
        symbol = simbolo(name) if isinstance(name, str) else None
        row = contratos.get(symbol) if symbol is not None else None
        if symbol is None or row is None or not elegible(row) or ticker.get("suspended") is True:
            continue
        try:
            volume = _positivo(ticker.get("volumeQuote"))
            bid, ask = _positivo(ticker.get("bid")), _positivo(ticker.get("ask"))
        except DatoError:
            continue
        if bid < ask:
            ranked.append((volume, symbol, bid, ask))
    ranked.sort(key=lambda r: (-r[0], r[1]))
    return [
        UniverseEntry(
            evaluated_at=evaluated_at,
            market=MARKET,
            symbol=symbol,
            rank=place,
            in_universe=place <= UNIVERSE_SIZE,
            l50_candidate=place <= L50_SIZE,
            quote_volume_24h=volume,
            best_bid=bid,
            best_ask=ask,
            criteria_version=CRITERIOS,
        )
        for place, (volume, symbol, bid, ask) in enumerate(ranked, start=1)
    ]


def decimales(paso: Decimal) -> int:
    """How many decimals a price or a size has, by its step. Read from its digits, that no context
    rounds (F5K1-12)."""
    _, digits, exponent = paso.as_tuple()
    if not isinstance(exponent, int) or not paso:
        return 0
    zeros = len(digits) - len("".join(map(str, digits)).rstrip("0"))
    return max(0, -exponent - zeros)


def paso_de_cantidad(row: Mapping[str, Any]) -> Decimal:
    """10 to the power of minus the precision, which may be negative: 1,000 coins at a time."""
    precision = _entero(row.get("contractValueTradePrecision"))
    if not -9 <= precision <= 18:
        raise DatoError(f"a precision out of range: {precision}")
    return Decimal((0, (1,), -precision))


def instrumento(symbol: str, row: Mapping[str, Any]) -> InstrumentRow | None:
    """The contract, or None if it is not a perpetual whose size is of one coin."""
    try:
        if _positivo(row.get("contractSize")) != 1 or row.get("type") != "flexible_futures":
            return None
        base, quote = row.get("base"), row.get("quote")
        if not isinstance(base, str) or not base or not isinstance(quote, str) or not quote:
            return None
        return InstrumentRow(
            market=MARKET,
            symbol=symbol,
            base_currency=base,
            quote_currency=quote,
            settle_currency=quote,
            tick_size=_positivo(row.get("tickSize")),
            quantity_step=paso_de_cantidad(row),
            multiplier=Decimal(1),
            min_quantity=None,
            min_funds=None,
            trading_status=_estado(row),
            is_trading=negociable(row),
            raw=row,
        )
    except DatoError:
        return None


def _estado(row: Mapping[str, Any]) -> str:
    if row.get("suspended") is not False:
        return "suspended"
    if row.get("tradeable") is not True:
        return "not_tradeable"
    return "post_only" if row.get("postOnly") is True else "tradeable"


def apalancamiento(initial: Decimal) -> int:
    """The whole times that the margin fits in the position, with the exact ratio: 0.15 are 6."""
    over, under = initial.as_integer_ratio()
    return under // over


def tramos(symbol: str, row: Mapping[str, Any]) -> list[RiskTierRow] | None:
    """The margins of a retail client in Europe, or None if the contract has none. The last one
    has no ceiling, and says so with ``Infinity``."""
    schedules = row.get("marginSchedules")
    mine = schedules.get(PLATAFORMA) if isinstance(schedules, Mapping) else None
    levels = mine.get("retail") if isinstance(mine, Mapping) else None
    if not isinstance(levels, list) or not levels:
        return None
    try:
        read = [
            (
                _finito(level.get("numNonContractUnits")),
                _positivo(level.get("initialMargin")),
                _positivo(level.get("maintenanceMargin")),
            )
            for level in levels
        ]
    except (DatoError, AttributeError):
        return None
    floors = [floor for floor, _, _ in read]
    if floors[0] != 0 or any(a >= b for a, b in itertools.pairwise(floors)):
        return None
    if any(not maintain < initial <= 1 for _, initial, maintain in read):
        return None
    ceilings = [*floors[1:], Decimal("Infinity")]
    return [
        RiskTierRow(
            symbol=symbol,
            level=level,
            min_risk_limit=floor,
            max_risk_limit=ceiling,
            max_leverage=apalancamiento(initial),
            initial_margin=initial,
            maintain_margin=maintain,
        )
        for level, ((floor, initial, maintain), ceiling) in enumerate(
            zip(read, ceilings, strict=True), start=1
        )
    ]


# --- the candles ----------------------------------------------------------------------------


@dataclass(frozen=True)
class VelaRest:
    minuto: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def ohlcv(self, turnover: Decimal) -> Ohlcv:
        return Ohlcv(self.minuto, self.open, self.high, self.low, self.close, self.volume, turnover)


def velas(datos: Mapping[str, Any]) -> list[VelaRest]:
    """The candles of 1 m of an answer. One that cannot be makes the whole answer useless."""
    found = []
    for row in lista(datos, "candles"):
        minute = from_milliseconds(_entero(row.get("time")))
        if minute != floor_to(minute, MINUTE):
            raise DatoError(f"a candle that does not start on the minute: {minute}")
        o, h, low, c = (_positivo(row.get(k)) for k in ("open", "high", "low", "close"))
        volume = _finito(row.get("volume"))
        if not low <= min(o, c) <= max(o, c) <= h or volume < 0:
            raise DatoError(f"a candle that contradicts itself: {dict(row)}")
        found.append(VelaRest(minute, o, h, low, c, volume))
    return found


def vela_index(symbol: str, vela: VelaRest) -> OwnCandle:
    """The index as Kraken gives its candle: there are no values to build it again from."""
    return OwnCandle(
        series="index",
        symbol=symbol,
        open_time=vela.minuto,
        open=vela.open,
        high=vela.high,
        low=vela.low,
        close=vela.close,
        samples=None,
        evidence=Evidence.CANDLE,
    )


def _evento(row: Mapping[str, Any], nombre: str) -> tuple[int, Mapping[str, Any]]:
    event = row.get("event")
    data = event.get(nombre) if isinstance(event, Mapping) else None
    if not isinstance(data, Mapping):
        raise DatoError(f"an event that is no {nombre}")
    return _entero(row.get("timestamp")), data


def precios(datos: Mapping[str, Any]) -> list[tuple[int, Decimal]]:
    """The marks of a page of the history, with their time in ms."""
    found = []
    for row in lista(datos, "elements"):
        at, data = _evento(row, "MarkPriceChanged")
        found.append((at, _positivo(data.get("price"))))
    return found


def vela_mark(
    symbol: str, minuto: datetime, valores: Iterable[tuple[int, Decimal]]
) -> OwnCandle | None:
    """The mark of a minute, with a value in each of its 60 seconds and one alone (KR7): a
    second repeated with the same value is one; with another, there is no candle."""
    first = to_milliseconds(as_utc(minuto, "minuto")) // 1000
    seconds: dict[int, Decimal] = {}
    for at, value in valores:
        second = at // 1000 - first
        if 0 <= second < 60 and seconds.setdefault(second, value) != value:
            return None
    if len(seconds) != 60:
        return None
    ordered = [seconds[k] for k in range(60)]
    return OwnCandle(
        series="mark",
        symbol=symbol,
        open_time=minuto,
        open=ordered[0],
        high=max(ordered),
        low=min(ordered),
        close=ordered[-1],
        samples=60,
        evidence=Evidence.SECONDS,
    )


def ejecuciones(datos: Mapping[str, Any]) -> list[tuple[str, int, Decimal, Decimal]]:
    """The public trades of a page of the history: id, time in ms, price and size."""
    found = []
    for row in lista(datos, "elements"):
        _, data = _evento(row, "Execution")
        trade = data.get("execution")
        if not isinstance(trade, Mapping) or not isinstance(trade.get("uid"), str):
            raise DatoError("a trade without its data")
        found.append(
            (
                trade["uid"],
                _entero(trade.get("timestamp")),
                _positivo(trade.get("price")),
                _positivo(trade.get("quantity")),
            )
        )
    return found


def turnover(
    vela: VelaRest, operaciones: Iterable[tuple[str, int, Decimal, Decimal]]
) -> Decimal | None:
    """The turnover of a candle, which Kraken does not give: the sum of the trades of its minute,
    only if their volume is the candle's (02 §7.10.6). A trade that comes twice is one."""
    since = to_milliseconds(vela.minuto)
    inside = {uid: (p, q) for uid, at, p, q in operaciones if since <= at < since + 60_000}
    with accounting():
        volume = sum((q for _, q in inside.values()), Decimal(0))
        if volume != vela.volume:
            return None
        return sum((p * q for p, q in inside.values()), Decimal(0))


# --- the funding ----------------------------------------------------------------------------


def tasas(datos: Mapping[str, Any]) -> dict[datetime, Decimal]:
    """The relative rate of each hour, by the hour from which it is in force (F5K1-05)."""
    return {hour: relative for hour, (relative,) in _tasas(datos, "relativeFundingRate").items()}


def tasas_absolutas(datos: Mapping[str, Any]) -> dict[datetime, tuple[Decimal, Decimal]]:
    """The relative rate of each hour and the absolute one, in USD per coin and hour, which is what
    Kraken charges (§7.12.4)."""
    found = _tasas(datos, "relativeFundingRate", "fundingRate")
    return {hour: (relative, absolute) for hour, (relative, absolute) in found.items()}


def _tasas(datos: Mapping[str, Any], *fields: str) -> dict[datetime, tuple[Decimal, ...]]:
    found: dict[datetime, tuple[Decimal, ...]] = {}
    for row in lista(datos, "rates"):
        at = row.get("timestamp")
        if not isinstance(at, str) or _HORA_DE_TASA.fullmatch(at) is None:
            raise DatoError(f"a rate that does not start on the hour: {at!r}")
        hour = datetime.fromisoformat(at[:19]).replace(tzinfo=UTC)
        rate = tuple(_finito(row.get(field)) for field in fields)
        if found.setdefault(hour, rate) != rate:
            raise DatoError(f"two rates for {at}")
    return found
