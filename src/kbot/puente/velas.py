"""The candles of an instrument, kept from one evaluation of the bridge to the next
(02 §7.5.17).

* **Why.** A card looks at 30 days of minutes. Rebuilding its frames in every evaluation takes
  about 2 s per instrument, with the account locked, and an entry is admitted up to 5 s after
  its evaluation (§7.4.4). Here each minute is read once and each bar is made once.
* **A minute is final.** It is resolved when its terminal state is visible in the cut, with its
  row when its state has one, and it is available at the latest ``recorded_at`` of the two
  (§7.4.3). Both tables only insert and hold one row per minute, so what was read never
  changes. Any other minute is missing, and the next reading asks for it again
  (``faltantes``): nothing is assumed of a row confirmed late.
* **The frames of the card.** ``marcos`` gives those of ``Ficha.frames`` with the minutes of
  the window resolved in the cut: the same bars (``aggregate``), indicators and regimes. Each
  is made when it is first read, and again only if a minute of its timeframe changes it.
* **The multiplier** is the one of §12.6.4. An observation that changes it changes minutes
  already read, so the memory is emptied and everything is read again.
* **What a reading saw** (``Vistas``): its window, the minutes of it that were missing and the
  digest of the others. A minute names its row, so a replay takes exactly those (``segun``).

Pure: it reads no clock and no table."""

from __future__ import annotations

import hashlib
import struct
from array import array
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property

from kbot.history.timeframes import TIMEFRAMES, MinuteCandle, aggregate
from kbot.indicators.series import Indicator, Point, Value, compute, from_bar, from_minute
from kbot.market.timeutil import EPOCH, MINUTE, floor_to
from kbot.strategies.ficha import Ficha, Frames
from kbot.strategies.frames import ONE_MINUTE, Frame
from kbot.strategies.recorded import STATES, CandleRow, Observation, minutes_from_rows
from kbot.strategies.regime import Regime, RegimeParams, regimes
from kbot.strategies.rules import Signal

DIA = timedelta(days=1)
MINUTOS = 1440
MICRO = timedelta(microseconds=1)
# The history svc-strategy reads before the day of a signal (§12.6.4, its ``WARMUP``).
HISTORIA = timedelta(days=30)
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

Tramo = tuple[datetime, datetime]  # [from, to)


class VelasError(ValueError):
    """Candles the memory cannot take, or cannot give."""


@dataclass(frozen=True, slots=True)
class EstadoMinuto:
    """A visible row of ``market.minute_status`` of the instrument."""

    minute: datetime
    candle_state: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class Vistas:
    """What the frames of a reading were made of (02 §7.4.2): every minute of
    [``desde``, ``hasta``) but those of ``huecos``, which had no visible terminal state. A minute
    names its state and its row, one of each; ``sha256`` is the digest of their
    ``recorded_at``. ``multiplicadores`` are the observations that fix the multiplier."""

    desde: datetime
    hasta: datetime
    huecos: tuple[Tramo, ...]
    multiplicadores: tuple[Observation, ...]
    sha256: str


def ventana(senal: Signal) -> datetime:
    """From when the candles of a signal are read: 30 days before the day of its D_s, as
    ``svc-strategy`` did to make it. A position keeps the window of its signal."""
    return floor_to(senal.at, DIA) - HISTORIA


class _Dia:
    """A UTC day of the instrument: of each minute, the ``recorded_at`` of its terminal state
    and of its row (µs since 1970; 0 if there is none), and its candle while it is kept."""

    __slots__ = ("estados", "faltan", "filas", "huella", "minutos", "tramos")

    def __init__(self) -> None:
        self.estados = array("q", bytes(8 * MINUTOS))
        self.filas = array("q", bytes(8 * MINUTOS))
        self.minutos: dict[int, MinuteCandle] | None = {}
        self.faltan = MINUTOS
        self.huella: bytes | None = None
        self.tramos: tuple[tuple[int, int], ...] | None = None

    def poner(self, i: int, estado: int, fila: int) -> None:
        self.estados[i], self.filas[i] = estado, fila
        self.faltan -= 1
        self.huella = self.tramos = None

    def sha256(self) -> bytes:
        if self.huella is None:
            packed = struct.pack(f"<{2 * MINUTOS}q", *self.estados, *self.filas)
            self.huella = hashlib.sha256(packed).digest()
        return self.huella

    def huecos(self) -> tuple[tuple[int, int], ...]:
        """The runs of minutes without a terminal state, each [from, to)."""
        if self.tramos is None:
            runs: list[tuple[int, int]] = []
            start: int | None = None
            for i, known in enumerate(self.estados):
                if known and start is not None:
                    runs.append((start, i))
                    start = None
                elif not known and start is None:
                    start = i
            if start is not None:
                runs.append((start, MINUTOS))
            self.tramos = tuple(runs)
        return self.tramos


_VACIO = _Dia()  # a day nothing was read of; never written


class _Serie:
    """The bars of a timeframe, each made when it is first asked for. A minute that arrives
    later unmakes its bar. ``version`` changes when any bar that has ended may have changed."""

    def __init__(self, velas: Velas, timeframe: str) -> None:
        self.timeframe, self.paso = timeframe, timedelta(minutes=TIMEFRAMES[timeframe])
        self.version = 0
        self._velas = velas
        self._hechas: dict[datetime, Point | None] = {}

    def cambia(self, minutos: Iterable[datetime], antes: datetime | None, corte: datetime) -> None:
        """The minutes just read, between the cut ``antes`` and ``corte``."""
        for start in {floor_to(m, self.paso) for m in minutos}:
            self._hechas.pop(start, None)
            if antes is not None and start + self.paso <= antes:
                self.version += 1  # a late minute of a bar already ended
        if antes is None or floor_to(antes, self.paso) != floor_to(corte, self.paso):
            self.version += 1  # some bar ended between the two cuts

    def punto(self, start: datetime) -> Point | None:
        """The bar that opens at ``start``, if it ended by the cut and has any row."""
        if start not in self._hechas:
            if start + self.paso > self._velas.corte:
                return None  # it has not ended: nothing to keep yet
            members = self._velas.minutos(start, start + self.paso)
            bars = aggregate(members, self.timeframe, downloaded_until=self._velas.corte)
            self._hechas[start] = from_bar(bars[0], bars[0].multiplier) if bars else None
        return self._hechas[start]

    def olvidar(self, day: datetime) -> None:
        for start in [s for s in self._hechas if day <= s < day + DIA]:
            del self._hechas[start]


class _Puntos(Mapping[datetime, Point]):
    """The bars of a series from ``desde`` on, as ``Frame.points``."""

    def __init__(self, serie: _Serie, velas: Velas, desde: datetime) -> None:
        self._serie, self._velas, self._desde = serie, velas, desde

    def __getitem__(self, start: datetime) -> Point:
        point = self._serie.punto(start) if start >= self._desde else None
        if point is None:
            raise KeyError(start)
        return point

    def __iter__(self) -> Iterator[datetime]:
        for day in self._velas.dias(self._desde):
            for i in range(DIA // self._serie.paso):
                start = day + i * self._serie.paso
                if self._serie.punto(start) is not None:
                    yield start

    def __len__(self) -> int:
        return sum(1 for _ in self)


class _Minutos(Mapping[datetime, Point]):
    """The points of the minutes from ``desde`` on, as the frame of 1 minute."""

    def __init__(self, velas: Velas, desde: datetime) -> None:
        self._velas, self._desde = velas, desde

    def __getitem__(self, minute: datetime) -> Point:
        found = self._velas.minutos(minute, minute + MINUTE) if minute >= self._desde else []
        if not found:
            raise KeyError(minute)
        return from_minute(found[0], found[0].multiplier)

    def __iter__(self) -> Iterator[datetime]:
        for day in self._velas.dias(self._desde):
            yield from (m.candle.open_time for m in self._velas.minutos(day, day + DIA))

    def __len__(self) -> int:
        return sum(1 for _ in self)


class _Valores(dict[str, dict[datetime, Value]]):
    """The values of the indicators of a frame, each computed when it is first read."""

    def __init__(self, marco: Frame, indicadores: Mapping[str, Indicator]) -> None:
        super().__init__()
        self._marco, self._indicadores = marco, indicadores

    def __missing__(self, name: str) -> dict[datetime, Value]:
        points = list(self._marco.points.values())
        values = compute(self._indicadores[name], points, self._marco.step)
        self[name] = {v.open_time: v for v in values}
        return self[name]


class _Marco(Frame):
    """A frame of the card whose bars, values and regimes are made when they are read."""

    def __init__(
        self,
        velas: Velas,
        timeframe: str,
        points: Mapping[datetime, Point],
        indicadores: Mapping[str, Indicator],
        regimen: RegimeParams | None,
        version: int,
    ) -> None:
        self.market, self.symbol, self.timeframe = velas.market, velas.symbol, timeframe
        self.points = points  # type: ignore[assignment]  # a mapping made as it is read
        self.values = _Valores(self, indicadores)
        self.version = version
        self._regimen = regimen

    @cached_property
    def regimes(self) -> dict[datetime, Regime]:  # type: ignore[override]
        if self._regimen is None:
            return {}
        return regimes(list(self.points.values()), self.step, self._regimen)


class Velas:
    """The memory of one instrument from ``desde``, a midnight UTC. ``temporalidades`` are the
    ones whose bars outlive their minutes (``soltar``); any other is made only of the days
    whose minutes are still held."""

    def __init__(
        self, market: str, symbol: str, desde: datetime, temporalidades: Iterable[str]
    ) -> None:
        self.market, self.symbol = market, symbol
        self.desde = _medianoche(desde)
        self.temporalidades = tuple(sorted(set(temporalidades)))
        self._corte: datetime | None = None
        self._dias: dict[datetime, _Dia] = {}
        self._series: dict[str, _Serie] = {t: _Serie(self, t) for t in self.temporalidades}
        self._observadas: dict[datetime, Observation] = {}
        self._multiplicadores: tuple[Observation, ...] = ()  # of them, those that fix it
        self._vistas: dict[datetime, Vistas] = {}
        # The frames given since the last reading, and those of the reading before it.
        self._dados: dict[tuple[Ficha, str, datetime], _Marco] = {}
        self._previos: dict[tuple[Ficha, str, datetime], _Marco] = {}

    # --- what it has ---------------------------------------------------------------------

    @property
    def leida(self) -> bool:
        """Whether anything was read since it was last empty."""
        return self._corte is not None

    @property
    def corte(self) -> datetime:
        if self._corte is None:
            raise VelasError(f"{self.market} {self.symbol}: nothing was read yet")
        return self._corte

    def conocido(self, minuto: datetime) -> datetime:
        """The ``recorded_at`` of the terminal state of a resolved minute."""
        day = floor_to(minuto, DIA)
        known = self._dias.get(day, _VACIO).estados[(minuto - day) // MINUTE]
        if not known:
            raise VelasError(f"{self.symbol} {minuto}: it has no terminal state yet")
        return EPOCH + known * MICRO

    def sin_estado(self, desde: datetime, hasta: datetime) -> tuple[datetime, ...]:
        """The minutes of [``desde``, ``hasta``), of one day, without a terminal state."""
        day = floor_to(desde, DIA)
        first, last = (desde - day) // MINUTE, (hasta - day) // MINUTE
        known = self._dias.get(day, _VACIO).estados[first:last]
        if 0 not in known:
            return ()
        return tuple(desde + i * MINUTE for i, k in enumerate(known) if not k)

    def con_minutos(self, desde: datetime) -> bool:
        """Whether the candles of the minutes of its day and the later ones are still held."""
        return all(self._dias[day].minutos is not None for day in self.dias(floor_to(desde, DIA)))

    def con_filas(self, desde: datetime) -> bool:
        """Whether any resolved minute from ``desde`` on has a row."""
        return any(any(self._dias[day].filas) for day in self.dias(desde))

    def faltantes(self, hasta: datetime) -> tuple[Tramo, ...]:
        """The minutes in [``self.desde``, ``hasta``) not resolved yet, in runs: what the next
        reading has to ask for."""
        return self._huecos(self.desde, hasta)

    def dias(self, desde: datetime) -> list[datetime]:
        """The days with something read, from ``desde`` on, in order."""
        return sorted(day for day in self._dias if day >= desde)

    def minutos(self, desde: datetime, hasta: datetime) -> list[MinuteCandle]:
        """The candles of [``desde``, ``hasta``), of one day, resolved in the cut."""
        day = floor_to(desde, DIA)
        if day not in self._dias:
            return []
        held = self._dias[day].minutos
        if held is None:
            raise VelasError(f"{self.market} {self.symbol} {day}: its minutes were let go")
        first, last = (desde - day) // MINUTE, (hasta - day) // MINUTE
        return [held[i] for i in range(first, last) if i in held]

    # --- what it takes -------------------------------------------------------------------

    def observar(self, observaciones: Iterable[Observation]) -> bool:
        """The observations of the instrument visible now, old or new. True if they change
        the multiplier of what was read: the memory is empty again, as before its first reading,
        and all of it must be read."""
        if self.market == "SPOT":
            return False  # always 1 (§3.8), whatever the observations
        for o in observaciones:
            if self._observadas.setdefault(o.observed_at, o) != o:
                raise VelasError(f"{self.symbol}: two observations at {o.observed_at}")
        fixed = _que_fijan([self._observadas[t] for t in sorted(self._observadas)])
        if fixed == self._multiplicadores:
            return False
        had = bool(self._dias)
        self._multiplicadores = fixed
        self._dias.clear()
        self._series = {t: _Serie(self, t) for t in self.temporalidades}
        self._vistas, self._dados, self._previos = {}, {}, {}
        if had:
            self._corte = None
        return had

    def leer(
        self, filas: Iterable[CandleRow], estados: Iterable[EstadoMinuto], corte: datetime
    ) -> None:
        """What a reading brought of the missing minutes: rows and states visible in ``corte``;
        anything later is refused, not ignored. A minute already held may come again, the
        same."""
        if self._corte is not None and corte < self._corte:
            raise VelasError(f"a reading never goes back: {corte} after {self._corte}")
        rows: dict[datetime, CandleRow] = {}
        for f in filas:
            if f.recorded_at > corte:
                raise VelasError(f"{f.open_time}: a row beyond the cut is not visible in it")
            if rows.setdefault(f.open_time, f) != f:
                raise VelasError(f"{self.symbol} {f.open_time}: two different rows")
        nuevos: dict[datetime, tuple[EstadoMinuto, CandleRow | None]] = {}
        for estado in estados:
            if estado.recorded_at > corte:
                raise VelasError(f"{estado.minute}: a state beyond the cut is not visible in it")
            row = rows.get(estado.minute)
            if estado.candle_state not in TERMINALES:
                continue
            if row is None and estado.candle_state in STATES:
                continue  # its row is not visible yet: still missing
            self._nuevo(nuevos, estado, row)
        self._tomar(nuevos)
        antes, self._corte = self._corte, corte
        for serie in self._series.values():
            serie.cambia(nuevos, antes, corte)
        if nuevos:
            self._vistas = {}
        self._previos, self._dados = self._dados, {}

    def _nuevo(
        self,
        nuevos: dict[datetime, tuple[EstadoMinuto, CandleRow | None]],
        estado: EstadoMinuto,
        row: CandleRow | None,
    ) -> None:
        minute = estado.minute
        if minute < self.desde or floor_to(minute, MINUTE) != minute:
            raise VelasError(f"{self.symbol} {minute}: not a minute of this memory")
        if minute in nuevos:
            if nuevos[minute] != (estado, row):
                raise VelasError(f"{self.symbol} {minute}: two different states or rows")
            return
        day = self._dias.get(floor_to(minute, DIA), _VACIO)
        i = (minute - floor_to(minute, DIA)) // MINUTE
        if day.estados[i]:
            if (day.estados[i], day.filas[i]) != (
                _micros(estado.recorded_at),
                _micros(row.recorded_at) if row else 0,
            ):
                raise VelasError(f"{self.symbol} {minute}: it was read otherwise before")
            return
        nuevos[minute] = (estado, row)

    def _tomar(self, nuevos: Mapping[datetime, tuple[EstadoMinuto, CandleRow | None]]) -> None:
        rows = [row for _, row in nuevos.values() if row is not None]
        candles = {
            m.candle.open_time: m
            for m in minutes_from_rows(self.market, self.symbol, rows, self._multiplicadores)
        }
        for minute, (estado, row) in nuevos.items():
            start = floor_to(minute, DIA)
            day = self._dias.get(start)
            if day is None:
                day = self._dias[start] = _Dia()
            i = (minute - start) // MINUTE
            day.poner(i, _micros(estado.recorded_at), _micros(row.recorded_at) if row else 0)
            if row is not None:
                if day.minutos is None:
                    raise VelasError(f"{self.symbol} {start}: a closed day has no missing minute")
                at = max(row.recorded_at, estado.recorded_at)
                day.minutos[i] = replace(candles[minute], available_at=at)

    def ampliar(self, desde: datetime) -> None:
        """From an earlier midnight on: its minutes are missing."""
        self.desde = min(self.desde, _medianoche(desde))

    def soltar(self, desde: datetime, minutos: datetime) -> None:
        """Forget the days before ``desde``, which no window needs, and the candles of the
        resolved days before ``minutos``, whose bars are made first and kept."""
        self.desde = max(self.desde, _medianoche(desde))
        for day in [d for d in self._dias if d < self.desde]:
            del self._dias[day]
            for serie in self._series.values():
                serie.olvidar(day)
            self._vistas = {}
        for day in self.dias(self.desde):
            held = self._dias[day]
            if held.minutos is None or held.faltan or day + DIA > minutos:
                continue
            for timeframe in self.temporalidades:
                serie = self._series[timeframe]
                for i in range(DIA // serie.paso):
                    serie.punto(day + i * serie.paso)
            held.minutos = None

    # --- what it gives -------------------------------------------------------------------

    def marcos(self, ficha: Ficha, desde: datetime) -> Frames:
        """The frames of ``ficha`` from ``desde``, a midnight, in the cut of the last reading:
        those of ``Ficha.frames`` with its resolved minutes. They hold until the next one."""
        self._en_ventana(desde)
        p, indicadores = ficha.params, ficha.indicators()
        regimen = {p.context: p.regime, p.signal: p.regime}
        frames: dict[str, Frame] = {}
        for timeframe in sorted({p.context, p.signal, p.execution, *indicadores} - {ONE_MINUTE}):
            serie = self._series.get(timeframe)
            if serie is None:
                serie = self._series[timeframe] = _Serie(self, timeframe)
            key = (ficha, timeframe, desde)
            held = self._dados.get(key) or self._previos.get(key)
            if held is None or held.version != serie.version:
                held = _Marco(
                    self,
                    timeframe,
                    _Puntos(serie, self, desde),
                    indicadores.get(timeframe, {}),
                    regimen.get(timeframe),
                    serie.version,
                )
            self._dados[key] = held
            frames[timeframe] = held
        minutes = _Minutos(self, desde)
        frames[ONE_MINUTE] = _Marco(
            self,
            ONE_MINUTE,
            minutes,
            indicadores.get(ONE_MINUTE, {}),
            regimen.get(ONE_MINUTE),
            0,
        )
        return frames

    def vistas(self, desde: datetime) -> Vistas:
        """What ``marcos`` from ``desde`` was made of."""
        self._en_ventana(desde)
        found = self._vistas.get(desde)
        if found is None:
            days = self.dias(desde)
            hasta, digest = desde, hashlib.sha256()
            if days:
                runs = self._dias[days[-1]].huecos()
                last = runs[-1][0] if runs and runs[-1][1] == MINUTOS else MINUTOS
                hasta = days[-1] + last * MINUTE
                day = desde
                while day < hasta:
                    digest.update(self._dias.get(day, _VACIO).sha256())
                    day += DIA
            found = self._vistas[desde] = Vistas(
                desde, hasta, self._huecos(desde, hasta), self._multiplicadores, digest.hexdigest()
            )
        return found

    def _en_ventana(self, desde: datetime) -> None:
        if _medianoche(desde) < self.desde:
            raise VelasError(f"{self.symbol}: nothing is held before {self.desde}")

    def _huecos(self, desde: datetime, hasta: datetime) -> tuple[Tramo, ...]:
        """The minutes in [``desde``, ``hasta``) without a terminal state, in runs."""
        runs: list[Tramo] = []
        day = floor_to(desde, DIA)
        while day < hasta:
            held = self._dias.get(day, _VACIO)
            for first, last in held.huecos() if held.faltan else ():
                start = max(day + first * MINUTE, desde)
                end = min(day + last * MINUTE, hasta)
                if start >= end:
                    continue
                if runs and runs[-1][1] == start:
                    start = runs.pop()[0]
                runs.append((start, end))
            day += DIA
        return tuple(runs)


def segun(
    velas: Velas,
    vistas: Sequence[Vistas],
    faltan: Iterable[datetime],
    filas: Iterable[CandleRow],
    estados: Iterable[EstadoMinuto],
    corte: datetime,
) -> Velas:
    """``velas``, empty, with what a reading saw: of the rows and states that there are now,
    those it had. They are the minutes of its windows but their gaps, and never one of
    ``faltan``, its negative resolutions. The digests must be the recorded ones."""
    gone = set(faltan)

    def had(minute: datetime, recorded_at: datetime) -> bool:
        if recorded_at > corte or minute in gone or minute < velas.desde:
            return False
        inside = [v for v in vistas if v.desde <= minute < v.hasta]
        if not inside:
            return not vistas  # without a window, only its negative resolutions count
        return not any(a <= minute < b for v in inside for a, b in v.huecos)

    for v in vistas:
        velas.observar(v.multiplicadores)
    velas.leer(
        [f for f in filas if had(f.open_time, f.recorded_at)],
        [e for e in estados if had(e.minute, e.recorded_at)],
        corte,
    )
    for v in vistas:
        if velas.vistas(v.desde) != v:
            raise VelasError(f"{velas.symbol}: the rows are not those of the reading of {corte}")
    return velas


def _que_fijan(observaciones: Sequence[Observation]) -> tuple[Observation, ...]:
    """Of the observations, in order, those that fix the multiplier of every minute: the
    first one, and the two sides of each change (``recorded.multiplier_at``)."""
    kept = [i == 0 for i in range(len(observaciones))]
    for i in range(1, len(observaciones)):
        if observaciones[i].multiplier != observaciones[i - 1].multiplier:
            kept[i - 1] = kept[i] = True
    return tuple(o for o, k in zip(observaciones, kept, strict=True) if k)


def _medianoche(t: datetime) -> datetime:
    if floor_to(t, DIA) != t:
        raise VelasError(f"{t}: a window starts at a midnight UTC")
    return t


def _micros(t: datetime) -> int:
    return (t - EPOCH) // MICRO


__all__ = [
    "HISTORIA",
    "TERMINALES",
    "EstadoMinuto",
    "Tramo",
    "Velas",
    "VelasError",
    "Vistas",
    "segun",
    "ventana",
]
