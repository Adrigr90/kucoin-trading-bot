"""The development of F3 as a source of the calibration (``02`` §6.11.2, §6.11.4, §6.11.6 and
§6.11.13).

* **Every minute through the reader.** ``reader_through`` wraps the F3 reader so that every
  minute it returns, also inside the backtest engine of ``T_max``, passes ``Lector.leer``:
  a minute outside the development stops the tool.
* **Window, eligibility and presence apart** (F4E4-04): the window is the whole development
  for every instrument; a minute leaves the population only if it is ``no_elegible`` by
  evidence independent of the candles (the opening of a Futures contract); a minute never
  asked, absent, in conflict or not downloaded stays in it without a sample. A candle in a
  ``no_elegible`` minute is a contradiction: it is counted apart and is in neither.
* **What the tape is checked against** (§6.11.13): the state of each minute and the ones whose
  candle has volume.
* **T_max** runs the F3 engine itself (``explore.evaluate``) over the development spans, with
  the reader through the ``Lector``, and keeps the Futures trades of each family and version.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from kbot.backtest.explore import Reader, evaluate
from kbot.backtest.fees import Fee
from kbot.backtest.partitions import DEVELOPMENT
from kbot.backtest.reader import Read, read_minutes
from kbot.history.coverage import Eligibility, EligibilitySpan, Presence, eligibility
from kbot.strategies.ficha import Ficha
from tools.calibracion.estadisticos import exact
from tools.calibracion.horizonte import Operacion
from tools.calibracion.lector import VENTANAS, Lector
from tools.calibracion.medidas import Dato, Silencio, Vela

MINUTE = timedelta(minutes=1)
SOURCE = "desarrollo"


Request = tuple[str, str, datetime, datetime]


def recording(inner: Reader, requests: list[Request]) -> Reader:
    """``inner``, noting each span asked of it (market, symbol, start, end): the days the F3
    reader opens are those of these spans, and only their files enter the record (F4E4-15)."""

    def read(root: Path, market: str, symbol: str, start: datetime, end: datetime) -> Read:
        requests.append((market, symbol, start, end))
        return inner(root, market, symbol, start, end)

    return read


def reader_through(lector: Lector, inner: Reader = read_minutes, fuente: str = SOURCE) -> Reader:
    """``inner`` with every minute it returns checked and counted by ``lector``."""

    def read(root: Path, market: str, symbol: str, start: datetime, end: datetime) -> Read:
        got = inner(root, market, symbol, start, end)
        for minute in got.minutes:
            lector.leer(fuente, symbol, minute.candle.open_time)
        return got

    return read


@dataclass(frozen=True)
class Serie:
    """The development of one instrument, minute by minute over the whole window."""

    candles: list[Vela | None]
    excluded: list[bool]
    contradictions: int
    states: list[Presence]
    traded: list[bool]  # there is a candle, and its volume is not 0

    def con_silencios(self, silent: Sequence[bool]) -> list[Dato]:
        """The candles, and the minutes that the tape accredits as ones without trades."""
        return [
            Silencio("B") if quiet else candle
            for candle, quiet in zip(self.candles, silent, strict=True)
        ]


def series(
    root: Path,
    market: str,
    symbol: str,
    evidence: Sequence[EligibilitySpan],
    lector: Lector,
    inner: Reader = read_minutes,
    fuente: str = SOURCE,
) -> Serie:
    window = VENTANAS[SOURCE]
    got = reader_through(lector, inner, fuente)(root, market, symbol, window.inicio, window.fin)
    by_minute = {m.candle.open_time: m.candle for m in got.minutes}
    candles: list[Vela | None] = []
    excluded: list[bool] = []
    states: list[Presence] = []
    traded: list[bool] = []
    contradictions = 0
    minute = window.inicio
    while minute < window.fin:
        out = eligibility(minute, evidence) is Eligibility.NO_ELEGIBLE
        candle = by_minute.get(minute)
        state = got.states.get(minute, Presence.NO_DESCARGADO)  # never asked: unknown
        usable = candle is not None and state is Presence.PRESENTE
        states.append(state)
        traded.append(candle is not None and candle.volume > 0)
        if out and candle is not None:
            contradictions += 1
        excluded.append(out)
        candles.append(
            Vela(exact(candle.high), exact(candle.low), exact(candle.close))
            if usable and not out and candle is not None
            else None
        )
        minute += MINUTE
    return Serie(candles, excluded, contradictions, states, traded)


def futures_trades(
    fichas: Sequence[Ficha],
    commit: str,
    root: Path,
    instruments: Sequence[tuple[str, str]],
    fees: Mapping[tuple[str, str], Fee],
    *,
    universe: str,
    evidence: Mapping[tuple[str, str], Sequence[EligibilitySpan]],
    lector: Lector,
    inner: Reader = read_minutes,
    hereda_apertura: bool = False,
) -> dict[tuple[str, str], list[Operacion]]:
    """The Futures trades of each (family, version) over the development spans."""
    evaluations = evaluate(
        fichas,
        commit,
        DEVELOPMENT,
        root,
        instruments,
        fees,
        universe=universe,
        evidence=evidence,
        reader=reader_through(lector, inner),
        hereda_apertura=hereda_apertura,
    )
    out: dict[tuple[str, str], list[Operacion]] = {}
    for evaluation in evaluations:
        trades = out.setdefault((evaluation.family, evaluation.version), [])
        for piece in evaluation.pieces:
            if piece.market != "FUTURES" or piece.run is None:
                continue
            trades.extend(
                Operacion(t.market, t.entry_minute, t.exit_minute, t.exit_reason.value)
                for t in piece.run.trades
            )
    return out
