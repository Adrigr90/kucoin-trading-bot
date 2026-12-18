"""The live walk of a signal's trigger: pending or terminal (02 §7.4.3, F5E4-01).

* **A minute is available** at the ``recorded_at`` of its terminal ``minute_status`` (the
  last step of its closing, §3), not at its end plus the margin of the history. An absent or
  invalid minute too: the walk never takes it from ``known_unusable``.
* **An execution candle is resolved** in a cut when every one of its minutes has a visible
  terminal state; if any lacks it, the candle is pending. The future not yet received is
  never an expiry.
* **The adapter calls ``Ficha.decide`` unchanged** with the minutes resolved in the cut. If
  the card decides, or expires by a resolved candle (unusable, or the context no longer
  holding), or all its candles are resolved and none fires, the result is terminal. If it
  stops at a candle still pending, the signal stays pending.
* **The signal is not remade:** it keeps its ``D_s`` and its levels, as ``svc-strategy``
  wrote them (§12.6). Only its trigger is walked."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from kbot.history.timeframes import MinuteCandle
from kbot.indicators.series import PRICE, from_minute
from kbot.strategies.ficha import Ficha
from kbot.strategies.frames import step_of
from kbot.strategies.recorded import CandleRow, Observation, minutes_from_rows
from kbot.strategies.rules import Decision, Outcome, Signal

MINUTE = timedelta(minutes=1)
# The candle states of a closed minute (§3, «Orden de cierre»); the others are not terminal.
TERMINALES = frozenset(
    {
        "cerrada_rest",
        "cerrada_cruzada",
        "discrepante",
        "ausencia_sin_trades_probable",
        "ausencia_no_verificable",
    }
)


class RecorridoError(ValueError):
    """Inputs the walk cannot use."""


@dataclass(frozen=True, slots=True)
class EstadoMinuto:
    """A visible row of ``market.minute_status`` of the instrument."""

    minute: datetime
    candle_state: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class Recorrido:
    """What the walk gave in a cut: a terminal decision or expiry, or pending.

    ``usadas`` are the rows and terminal states it used, each ``(minute, recorded_at)``;
    ``faltan`` the minutes of its execution candles without a visible terminal state, up to
    the first pending candle: its negative resolutions (§7.4.2)."""

    decision: Decision | None  # None: pending
    usadas: tuple[tuple[datetime, datetime], ...]
    estados: tuple[tuple[datetime, datetime], ...]
    faltan: tuple[datetime, ...]

    @property
    def terminal(self) -> bool:
        return self.decision is not None


@dataclass(frozen=True, slots=True)
class Manifiesto:
    """What a reading used (02 §7.4.2, F5E4B-04): the rows and the terminal states, each as
    (minute, recorded_at), the minutes without a visible terminal state, and, for a position,
    the candles looked at (with or without an effect) and those resolved without any row to
    build the frames from. A replay takes exactly these rows and states, never all that now
    meets the cut."""

    usadas: tuple[tuple[datetime, datetime], ...] = ()
    estados: tuple[tuple[datetime, datetime], ...] = ()
    faltan: tuple[datetime, ...] = ()
    comprobadas: tuple[tuple[str, datetime], ...] = ()
    sin_precio: tuple[tuple[str, datetime], ...] = ()


def segun(
    manifiesto: Manifiesto, filas: Sequence[CandleRow], estados: Sequence[EstadoMinuto]
) -> tuple[list[CandleRow], list[EstadoMinuto]]:
    """The rows and states of a replay: those the manifest names, by minute and recorded_at."""
    rows, states = set(manifiesto.usadas), set(manifiesto.estados)
    return (
        [f for f in filas if (f.open_time, f.recorded_at) in rows],
        [e for e in estados if (e.minute, e.recorded_at) in states],
    )


def terminales(estados: Sequence[EstadoMinuto]) -> dict[datetime, datetime]:
    """Each minute with a visible terminal state, at its first terminal ``recorded_at``."""
    found: dict[datetime, datetime] = {}
    for estado in estados:
        if estado.candle_state in TERMINALES:
            known = found.get(estado.minute)
            if known is None or estado.recorded_at < known:
                found[estado.minute] = estado.recorded_at
    return found


def minutos_resueltos(
    market: str,
    symbol: str,
    filas: Sequence[CandleRow],
    estados: Sequence[EstadoMinuto],
    observaciones: Sequence[Observation],
) -> tuple[list[MinuteCandle], dict[datetime, datetime], list[CandleRow]]:
    """The minutes with a visible terminal state, each available at it (02 §7.4.3), the
    terminal instants and the rows used."""
    terminal_at = terminales(estados)
    rows = [f for f in filas if f.open_time in terminal_at]
    minutes = [
        _available(m, max(row.recorded_at, terminal_at[m.candle.open_time]))
        for m, row in zip(minutes_from_rows(market, symbol, rows, observaciones), rows, strict=True)
    ]
    return minutes, terminal_at, rows


def recorrer(
    ficha: Ficha,
    senal: Signal,
    filas: Sequence[CandleRow],
    estados: Sequence[EstadoMinuto],
    observaciones: Sequence[Observation],
    corte: datetime,
) -> Recorrido:
    """The walk of ``senal`` with what is visible at ``corte`` (rows and states with
    ``recorded_at`` at or before it; anything later is refused, not ignored)."""
    if any(f.recorded_at > corte for f in filas) or any(e.recorded_at > corte for e in estados):
        raise RecorridoError("a row or a state beyond the cut is not visible in it")
    minutes, terminal_at, rows = minutos_resueltos(
        senal.market, senal.symbol, filas, estados, observaciones
    )
    p = ficha.params
    opens = _execution_opens(senal, p.signal, p.execution, p.trigger_candles)
    step = step_of(p.execution)
    used = tuple(sorted((r.open_time, r.recorded_at) for r in rows))
    states = tuple(sorted(terminal_at.items()))

    def resolved(open_time: datetime) -> bool:
        return all(m in terminal_at for m in _minutes(open_time, step))

    pending = next((o for o in opens if not resolved(o)), None)
    faltan = tuple(m for o in opens for m in _minutes(o, step) if m not in terminal_at)
    if pending is not None:
        faltan = tuple(m for m in faltan if m < pending + step)
    if not minutes:
        # No row with a visible terminal state (F5E4B-03): the frames need one, so the walk is
        # resolved here, as the card would. While its first execution candle lacks a terminal
        # state it is pending; once resolved, every minute of it is absent: the candle is
        # unusable and the signal expires when its first minute was known.
        first = opens[0]
        if not resolved(first):
            return Recorrido(None, used, states, faltan)
        known = min(terminal_at[m] for m in _minutes(first, step))
        expiry = Decision(
            senal, Outcome.UNUSABLE, max(senal.at, known), None, None, None, senal.provenance
        )
        return Recorrido(expiry, used, states, faltan)
    frames = ficha.frames(minutes, downloaded_until=corte)
    decision = ficha.decide(frames, senal)
    if decision.outcome is not Outcome.UNUSABLE:
        return Recorrido(decision, used, states, faltan)
    execution = frames[p.execution]
    stopped = next(o for o in opens if execution.usable(o) is None)
    if not resolved(stopped):
        return Recorrido(None, used, states, faltan)  # it lacks a candle still pending
    # Expired by a resolved candle: known when its first unusable minute was, never at its
    # end plus the margin (02 §7.4.3).
    before = [senal.at] + [
        point.available_at
        for o in opens[: opens.index(stopped)]
        if (point := execution.usable(o)) is not None and point.available_at is not None
    ]
    present = {m.candle.open_time: m for m in minutes}
    bad = [
        terminal_at[m]
        for m in _minutes(stopped, step)
        if m not in present or not _valid_price(present[m])
    ]
    known = min(bad) if bad else max(terminal_at[m] for m in _minutes(stopped, step))
    return Recorrido(replace(decision, at=max(*before, known)), used, states, faltan)


def _available(minute: MinuteCandle, at: datetime) -> MinuteCandle:
    return replace(minute, available_at=at)


def _valid_price(minute: MinuteCandle) -> bool:
    return from_minute(minute, minute.multiplier).valid(PRICE)


def _execution_opens(senal: Signal, signal_tf: str, execution_tf: str, k: int) -> list[datetime]:
    start = senal.open_time + step_of(signal_tf)
    step = step_of(execution_tf)
    return [start + i * step for i in range(k)]


def _minutes(open_time: datetime, step: timedelta) -> list[datetime]:
    return [open_time + i * MINUTE for i in range(step // MINUTE)]


__all__ = [
    "TERMINALES",
    "EstadoMinuto",
    "Manifiesto",
    "Recorrido",
    "RecorridoError",
    "minutos_resueltos",
    "recorrer",
    "segun",
    "terminales",
]
