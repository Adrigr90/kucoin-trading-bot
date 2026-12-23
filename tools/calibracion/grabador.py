"""The extraction of the recorder as a source of the calibration (``02`` §6.11.3, §6.11.4 and
§6.11.13).

Every row of a market minute passes ``Lector.leer("grabador", ...)``: a minute outside
[2026-11-19 22:10, C) stops the tool. A candle counts in the states ``cerrada_rest``,
``cerrada_cruzada`` and ``cerrada_propia``; a ``discrepante`` one, only with the ones of the
WebSocket (rule C); a minute without a candle, only if the recorder says that it had no trades
(rule A). The books are of one channel per instrument for the whole window, the 50-level one
if the instrument had it in 80 % of the 10-second slots of the window, else the 5-level one
(rule D); each book reads with the ``multiplier`` of its instant (F4E4-05) and gives its cost
at ``X_ref`` (§6.11.5).
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from kbot.history.coverage import Eligibility, EligibilitySpan, eligibility
from tools.calibracion.estadisticos import MINIMUM_COVERAGE, Sample, exact
from tools.calibracion.lector import VENTANAS, Lector
from tools.calibracion.medidas import (
    Dato,
    Discrepante,
    LazyLevels,
    Silencio,
    Vela,
    book_cost,
    multiplier_at,
)

SOURCE = "grabador"
WINDOW = VENTANAS[SOURCE]
MINUTE = timedelta(minutes=1)
MINUTES = (WINDOW.fin - WINDOW.inicio) // MINUTE
SLOTS = MINUTES * 6  # 10-second slots
CLOSED = frozenset({"cerrada_rest", "cerrada_cruzada", "cerrada_propia"})
SILENT = "sin_operaciones_probable"
UNKNOWN = frozenset({"hueco", "sin_explicar"})


def instant(text: str) -> datetime:
    """A ``timestamptz`` as PostgreSQL writes it in UTC (``+00``), or ISO."""
    if len(text) > 3 and text[-3] in "+-" and text[-2:].isdigit():
        text += ":00"
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"an instant without zone: {text!r}")
    return moment.astimezone(UTC)


def rows(path: Path) -> Iterator[dict[str, str]]:
    yield from csv.DictReader(io.StringIO(gzip.decompress(path.read_bytes()).decode("utf-8")))


def days(folder: Path, query: str) -> Iterator[dict[str, str]]:
    """The rows of a per-day query, day after day."""
    for path in sorted((folder / query).glob("*.csv.gz")):
        yield from rows(path)


def _index(minute: datetime) -> int:
    return (minute - WINDOW.inicio) // MINUTE


@dataclass
class Serie:
    """The recorder window of one instrument, minute by minute."""

    datos: list[Dato]
    excluded: list[bool]
    marks: list[Fraction | None]
    contradictions: int = 0


def empty(evidence: Sequence[EligibilitySpan]) -> Serie:
    excluded = [
        eligibility(WINDOW.inicio + MINUTE * i, evidence) is Eligibility.NO_ELEGIBLE
        for i in range(MINUTES)
    ]
    return Serie([None] * MINUTES, excluded, [None] * MINUTES)


def _vela(high: str, low: str, close: str) -> Vela:
    return Vela(exact(Decimal(high)), exact(Decimal(low)), exact(Decimal(close)))


def _dato(row: dict[str, str]) -> Dato:
    """What a row of ``velas_last`` says of its minute: a candle, or a status without one."""
    state = row["state"]
    if not row["high"]:
        if state != SILENT and state not in UNKNOWN:
            raise ValueError(f"a minute without a candle in the state {state!r}")
        return Silencio("A") if state == SILENT else None
    candle = _vela(row["high"], row["low"], row["close"])
    if state in CLOSED:
        return candle
    others = json.loads(row["otras"]) if state == "discrepante" and row["otras"] else []
    return Discrepante((candle, *(_vela(*other) for other in others))) if others else None


def load_candles(
    folder: Path,
    lector: Lector,
    evidence: dict[tuple[str, str], Sequence[EligibilitySpan]],
    instruments: set[tuple[str, str]],
) -> dict[tuple[str, str], Serie]:
    """What the recorder has of each minute of last, and the mark closes of Futures, of each
    instrument."""
    out = {key: empty(evidence.get(key, ())) for key in instruments}
    seen = {key: bytearray(MINUTES) for key in instruments}
    for row in days(folder, "velas_last"):
        key = (row["market"], row["symbol"])
        minute = lector.leer(SOURCE, row["symbol"], instant(row["open_time"]))
        serie = out.get(key)
        if serie is None:
            raise ValueError(f"a candle of an instrument outside the universe: {key}")
        i = _index(minute)
        if seen[key][i]:
            raise ValueError(f"{key}: the minute {minute.isoformat()} comes twice")
        seen[key][i] = 1
        dato = _dato(row)
        if not serie.excluded[i]:
            serie.datos[i] = dato
        elif row["high"]:
            serie.contradictions += 1
    for row in days(folder, "velas_mark"):
        key = (row["market"], row["symbol"])
        minute = lector.leer(SOURCE, row["symbol"], instant(row["open_time"]))
        serie = out.get(key)
        if serie is None:
            raise ValueError(f"a mark candle of an instrument outside the universe: {key}")
        i = _index(minute)
        if not serie.excluded[i] and row["state"] in CLOSED:
            serie.marks[i] = exact(Decimal(row["close"]))
    return out


@dataclass(frozen=True)
class Canal:
    """The book channel of an instrument, and its slots with a state each day of the window."""

    depth: int
    por_dia: dict[date, int]

    @property
    def intervalos(self) -> int:
        return sum(self.por_dia.values())

    @property
    def dias_bajos(self) -> list[date]:
        """The days of the window in which it does not reach the 80 %: information."""
        return [day for day, slots in SLOTS_OF.items() if self.por_dia.get(day, 0) < _enough(slots)]


def _slots_of() -> dict[date, int]:
    """The 10-second slots of the window in each of its UTC days."""
    out: dict[date, int] = {}
    moment = WINDOW.inicio
    while moment < WINDOW.fin:
        midnight = datetime.combine(moment.date() + timedelta(days=1), time(), UTC)
        end = min(midnight, WINDOW.fin)
        out[moment.date()] = (end - moment) // timedelta(seconds=10)
        moment = end
    return out


SLOTS_OF = _slots_of()


def _enough(slots: int) -> int:
    """The least number of slots that is the 80 % of ``slots``."""
    return math.ceil(MINIMUM_COVERAGE * slots)


def channels(folder: Path) -> dict[tuple[str, str], Canal]:
    """The book channel of each instrument: 50 if it had a state in 80 % of the slots of the
    window (rule D). It looks at no book."""
    counted: dict[tuple[str, str], dict[int, dict[date, int]]] = {}
    for path in sorted((folder / "canales").glob("*.csv.gz")):
        day = date.fromisoformat(path.name.removesuffix(".csv.gz"))
        if day not in SLOTS_OF:
            raise ValueError(f"canales: {day} is not of the window")
        for row in rows(path):
            depths = counted.setdefault((row["market"], row["symbol"]), {5: {}, 50: {}})
            slots = int(row["intervalos"])
            if day in depths[int(row["depth"])] or not 0 <= slots <= SLOTS_OF[day]:
                raise ValueError(f"canales: {row} of {day} comes twice or has too many slots")
            depths[int(row["depth"])][day] = slots
    chosen = {}
    for key, depths in counted.items():
        depth = 50 if sum(depths[50].values()) >= _enough(SLOTS) else 5
        chosen[key] = Canal(depth, depths[depth])
    return chosen


@dataclass(frozen=True)
class Coste:
    """The cost of the book of one minute, and its mid (for ``X_ref`` and ``k_ATR``)."""

    minute: int
    cost: Sample
    mid: Fraction


def book_costs(
    folder: Path,
    lector: Lector,
    chosen: dict[tuple[str, str], Canal],
    observations: dict[tuple[str, str], list[tuple[datetime, Fraction]]],
    capital: Fraction,
) -> dict[tuple[str, str], list[Coste]]:
    """The cost ``c_t`` of each book of effective validity of the chosen channel."""
    out: dict[tuple[str, str], list[Coste]] = {key: [] for key in chosen}
    for row in days(folder, "libros"):
        key = (row["market"], row["symbol"])
        # every row read passes the window first, of either channel and of any instrument
        # (F4E4-16): the choice of the channel is a statistical one, after the control
        minute = lector.leer(SOURCE, row["symbol"], instant(row["minute_start"]))
        if key not in chosen or chosen[key].depth != int(row["depth"]):
            continue
        multiplier = multiplier_at(instant(row["published_at"]), observations.get(key, []))
        if multiplier is None:
            continue  # its reading is not accredited: no sample (§6.11.3)
        bids = LazyLevels(json.loads(row["bids"]), multiplier)
        asks = LazyLevels(json.loads(row["asks"]), multiplier)
        cost = book_cost(bids, asks, capital)
        if cost is None:
            continue
        mid = (bids[0].price + asks[0].price) / 2
        out[key].append(Coste(_index(minute), cost, mid))
    return out


def wilder_atr(candles: Sequence[Vela | None], n: int = 14) -> list[float | None]:
    """ATR(n) of Wilder per minute, in floating point as the gate receives it (§6.9.2), with
    a gap restarting it as ``kbot.indicators`` does: true ranges from the second candle of a
    run, the mean of the first ``n``, then ``(n-1)/n·ATR + TR/n``."""
    out: list[float | None] = []
    previous: Vela | None = None
    ranges: list[float] = []
    atr: float | None = None
    for candle in candles:
        if candle is None:
            previous, ranges, atr = None, [], None
            out.append(None)
            continue
        value: float | None = None
        if previous is not None:
            high, low, close = float(candle.high), float(candle.low), float(previous.close)
            tr = max(high - low, abs(high - close), abs(low - close))
            if atr is None:
                ranges.append(tr)
                if len(ranges) == n:
                    atr = sum(ranges) / n
            else:
                beta = (n - 1) / n
                atr = beta * atr + (1.0 - beta) * tr
            value = atr
        previous = candle
        out.append(value)
    return out
