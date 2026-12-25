"""A test card and recorded rows for the bridge (02 §7.4).

The card ``Prueba`` keeps the F3 walk unchanged (``Ficha.decide``) and declares the least:
its context always holds (or never), and it fires when the close passes the signal's level
``disparo``. Timeframes: context 15m, signal 5m, execution 1m with K = 5.

The signal is the 5m candle of 12:00 UTC, written at 12:05:20 (D_s); its execution candles
are the minutes 12:05 to 12:09. A minute ``m`` is recorded at ``m + 1 min + 2 s`` and its
terminal state at ``m + 1 min + 3 s``, unless a test says otherwise."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from kbot.puente.velas import EstadoMinuto, Velas, ventana
from kbot.strategies.ficha import Ficha
from kbot.strategies.recorded import CandleRow, Observation
from kbot.strategies.regime import RegimeParams
from kbot.strategies.rules import Signal

T0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
SEC = timedelta(seconds=1)
MARKET, SYMBOL = "FUTURES", "XBTUSDTM"
OBS = (Observation(T0 - timedelta(hours=1), D("0.001")),)


def at(minutes: float = 0, seconds: float = 0) -> datetime:
    return T0 + timedelta(minutes=minutes, seconds=seconds)


@dataclass(frozen=True)
class Params:
    regime: RegimeParams = field(default_factory=RegimeParams)
    context: str = "15m"
    signal: str = "5m"
    execution: str = "1m"
    trigger_candles: int = 5
    stop_atr: D = D("1")

    def as_json(self) -> dict[str, object]:
        return {"prueba": 1}


class Prueba(Ficha):
    family = "tendencia"

    def __init__(self, target: float | None = None, holds: bool = True, **params) -> None:
        super().__init__(Params(**params))
        self._target, self._holds = target, holds

    def indicators(self):
        return {}

    def signal(self, frames, t, d):
        return None

    def context(self, frames, d, at):
        return () if self._holds else None

    def fires(self, signal: Signal, close: float) -> bool:
        return signal.direction * (close - signal.level("disparo")) > 0

    @property
    def invalidation_timeframe(self) -> str:
        return "5m"

    def invalidation(self, frames, signal, open_time):
        return None

    def entry_target(self, signal: Signal, entry: float, stop: float) -> float | None:
        return None if self._target is None else entry + signal.direction * self._target


def senal(
    d: int = 1,
    family: str = "tendencia",
    written: datetime | None = None,
    level: float = 100.0,
    timeframe: str = "5m",
) -> Signal:
    return Signal(
        family,
        MARKET,
        SYMBOL,
        timeframe,
        T0,
        d,
        written or at(5, 20),
        T0,
        (("atr", 1.0), ("disparo", level)),
        (None, None),
        (None, None),
        (),
    )


def fila(minute: int, close: str, recorded: float = 2) -> CandleRow:
    start = T0 + minute * MIN
    c = D(close)
    return CandleRow(
        start, c, c + 1, c - 1, c, D("1"), D("100"), "cerrada_rest", start + MIN + recorded * SEC
    )


def estado(minute: int, state: str = "cerrada_rest", recorded: float = 3) -> EstadoMinuto:
    start = T0 + minute * MIN
    return EstadoMinuto(start, state, start + MIN + recorded * SEC)


def velas(filas: Iterable[CandleRow], estados: Iterable[EstadoMinuto], corte: datetime) -> Velas:
    """The candles of the instrument with one reading, of everything, up to ``corte``."""
    held = Velas(MARKET, SYMBOL, ventana(senal()), ())
    held.observar(OBS)
    held.leer(filas, estados, corte)
    return held


def closes(*values: str) -> list[CandleRow]:
    """The minutes 12:00 to 12:04 at 99, and from 12:05 on, ``values``."""
    return [fila(m, "99") for m in range(5)] + [fila(5 + i, v) for i, v in enumerate(values)]


def estados(n: int, **special: str) -> list[EstadoMinuto]:
    """Terminal states of the minutes 0 to n - 1."""
    return [estado(m, special.get(f"m{m}", "cerrada_rest")) for m in range(n)]
