"""The live walk of a signal's trigger: pending or terminal (02 §7.4.3, F5E4-01).

* **A minute is available** at the ``recorded_at`` of its terminal ``minute_status`` (the
  last step of its closing, §3), not at its end plus the margin of the history. An absent or
  invalid minute too: the walk never takes it from ``known_unusable``.
* **An execution candle is resolved** in a cut when every one of its minutes has a visible
  terminal state; if any lacks it, the candle is pending. The future not yet received is
  never an expiry.
* **The adapter calls ``Ficha.decide`` unchanged** with the frames of the minutes resolved in
  the cut (``velas.Velas``), once its first execution candle is. If the card decides, or
  expires by a resolved candle (unusable, or the context no longer holding), or all its
  candles are resolved and none fires, the result is terminal. If it stops at a candle still
  pending, the signal stays pending.
* **The signal is not remade:** it keeps its ``D_s`` and its levels, as ``svc-strategy``
  wrote them (§12.6). Only its trigger is walked."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from kbot.indicators.series import PRICE
from kbot.market.timeutil import MINUTE
from kbot.puente.velas import Velas, Vistas, ventana
from kbot.strategies.ficha import Ficha
from kbot.strategies.frames import ONE_MINUTE, step_of
from kbot.strategies.rules import Decision, Outcome, Signal


@dataclass(frozen=True, slots=True)
class Recorrido:
    """What the walk gave in a cut: a terminal decision or expiry, or pending.

    ``faltan`` are the minutes without a visible terminal state of its first pending
    execution candle: its negative resolutions (§7.4.2). ``vistas`` is what its frames were
    made of; None if it needed none, because its first candle is still pending."""

    decision: Decision | None  # None: pending
    vistas: Vistas | None
    faltan: tuple[datetime, ...]

    @property
    def terminal(self) -> bool:
        return self.decision is not None


@dataclass(frozen=True, slots=True)
class Manifiesto:
    """What the management of a position read (02 §7.4.2, F5E4B-04): the minutes without a
    visible terminal state of the candles that wait, the candles looked at (with or without an
    effect), those resolved without any row to build the frames from, and what the frames were
    made of, None if no candle asked for them. A replay takes exactly that
    (``velas.segun``), never all that now meets the cut."""

    faltan: tuple[datetime, ...] = ()
    comprobadas: tuple[tuple[str, datetime], ...] = ()
    sin_precio: tuple[tuple[str, datetime], ...] = ()
    vistas: Vistas | None = None


def recorrer(ficha: Ficha, senal: Signal, velas: Velas) -> Recorrido:
    """The walk of ``senal`` with what ``velas`` read up to its cut."""
    p = ficha.params
    step = step_of(p.execution)
    start = senal.open_time + step_of(p.signal)
    opens = [start + i * step for i in range(p.trigger_candles)]
    pending = next((o for o in opens if velas.sin_estado(o, o + step)), None)
    faltan = () if pending is None else velas.sin_estado(pending, pending + step)
    if pending == opens[0]:
        return Recorrido(None, None, faltan)  # nothing to look at yet
    desde = ventana(senal)
    frames, vistas = velas.marcos(ficha, desde), velas.vistas(desde)
    decision = ficha.decide(frames, senal)
    if decision.outcome is not Outcome.UNUSABLE:
        return Recorrido(decision, vistas, faltan)
    execution = frames[p.execution]
    stopped = next(o for o in opens if execution.usable(o) is None)
    if stopped == pending:
        return Recorrido(None, vistas, faltan)  # it lacks a candle still pending
    # Expired by a resolved candle: known when its first unusable minute was, never at its
    # end plus the margin (02 §7.4.3).
    before = [senal.at] + [
        point.available_at
        for o in opens[: opens.index(stopped)]
        if (point := execution.usable(o)) is not None and point.available_at is not None
    ]
    points = frames[ONE_MINUTE].points
    minutes = [stopped + i * MINUTE for i in range(step // MINUTE)]
    bad = [m for m in minutes if (q := points.get(m)) is None or not q.valid(PRICE)]
    known = [velas.conocido(m) for m in bad or minutes]
    expiry = min(known) if bad else max(known)
    return Recorrido(replace(decision, at=max(*before, expiry)), vistas, faltan)


__all__ = ["Manifiesto", "Recorrido", "recorrer"]
