"""The candles kept between readings (02 §7.5.17). Rule P9: they give the frames of the card
with the minutes resolved in the cut, whatever the order in which they came, and the walk and
the management are the approved ones (``aprobada``), which rebuilt everything each time. P8:
the record of a reading is enough to make it again."""

from __future__ import annotations

import os
import random
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from kbot.puente.gestion import Vida, gestionar
from kbot.puente.recorrido import recorrer
from kbot.puente.senales import SenalLeida, Version
from kbot.puente.velas import DIA, HISTORIA, EstadoMinuto, Velas, VelasError, segun, ventana
from kbot.strategies.breakout import Breakout, BreakoutParams
from kbot.strategies.ficha import Ficha
from kbot.strategies.frames import ONE_MINUTE
from kbot.strategies.mean_reversion import MeanReversion, MeanReversionParams
from kbot.strategies.recorded import CandleRow, Observation
from kbot.strategies.regime import RegimeParams
from kbot.strategies.rules import Signal
from kbot.strategies.service import WARMUP
from kbot.strategies.trend import Trend, TrendParams
from tests.unit.puente.aprobada import gestion as antes_gestion
from tests.unit.puente.aprobada import recorrido as antes
from tests.unit.puente.datos import MARKET, MIN, OBS, SEC, SYMBOL, T0, at, estado, fila, senal

# The three cards with periods a night of minutes can fill.
REGIME = RegimeParams(adx=2, atr=2, bollinger=2, window=2)
SMALL = {"regime": REGIME, "context": "1h", "signal": "15m", "execution": "5m", "atr": 2}
TREND = Trend(
    TrendParams(
        **SMALL,
        context_fast=2,
        context_slow=3,
        fast=2,
        slow=3,
        pullback=2,
        macd=(2, 3, 2),
        trigger_candles=3,
    )
)
BREAK = Breakout(
    BreakoutParams(
        **SMALL,
        context_slow=2,
        pivot_k=1,
        pivot_m=6,
        compression_candles=2,
        relative_volume=2,
        trigger_candles=3,
    )
)
MEAN = MeanReversion(
    MeanReversionParams(regime=REGIME, atr=2, context_bollinger=2, bollinger=2, rsi=2)
)
CARDS: tuple[Ficha, ...] = (TREND, BREAK, MEAN)
FRAMES = ("1h", "15m")

START = T0 - timedelta(hours=16)  # 20:00 UTC: the minutes cross a midnight
FIRST, LAST = 480, 760  # the first reading and the last one, in minutes from START


@contextmanager
def rule(name: str) -> Iterator[None]:
    """What the bridge refuses here is a failure of the rule."""
    try:
        yield
    except (VelasError, LookupError) as e:
        raise AssertionError(f"{name} | {type(e).__name__}: {e}") from e


class Aprobada:
    """A card for the approved bridge, which makes its frames in the walk, in the management
    and here: once for each set of minutes, whose rows do not change in an example."""

    def __init__(self, card: Ficha) -> None:
        self._card, self._made = card, {}

    def __getattr__(self, name: str) -> object:
        return getattr(self._card, name)

    def frames(self, minutes: Mapping, *, downloaded_until: datetime) -> Mapping:
        key = (downloaded_until, frozenset(minutes))
        if key not in self._made:
            self._made[key] = self._card.frames(minutes, downloaded_until=downloaded_until)
        return self._made[key]


def same_frames(velas: Velas, card, desde: datetime, rows, states, corte) -> None:
    """The frames of the memory are those of the card with the resolved minutes."""
    minutes, _, _ = antes.minutos_resueltos(MARKET, velas.symbol, rows, states, OBS)
    expected = card.frames(minutes, downloaded_until=corte)
    given_ = velas.marcos(card, desde)
    assert set(given_) == set(expected), "P9 | the timeframes of the card"
    for timeframe, frame in expected.items():
        found = given_[timeframe]
        assert dict(found.points) == frame.points, f"P9 | the bars of {timeframe}"
        for name, values in frame.values.items():
            assert found.values[name] == values, f"P9 | {name} of {timeframe}"
        assert found.regimes == frame.regimes, f"P9 | the regimes of {timeframe}"
        assert found.span(desde, corte) == frame.span(desde, corte), "P9 | the openings"


@dataclass(frozen=True)
class Mundo:
    rows: tuple[tuple[CandleRow, datetime], ...]  # each with the instant it is confirmed
    states: tuple[tuple[EstadoMinuto, datetime], ...]
    cuts: tuple[datetime, ...]
    card: Ficha
    leida: SenalLeida
    entry: datetime
    lets_go: int  # the reading after which the minutes of the resolved days go

    def __repr__(self) -> str:  # its rows are thousands: Hypothesis warns of them, as an error
        return f"Mundo({len(self.rows)} rows, {self.cuts}, {self.entry}, {self.lets_go})"


@st.composite
def mundos(draw) -> Mundo:
    walk = random.Random(draw(st.integers(0, 2**32)))
    exceptions = draw(
        st.dictionaries(
            st.integers(0, LAST - 1),
            st.tuples(
                st.sampled_from(["fila", "ausente", "discrepante"]),
                st.sampled_from([0, 1, 7, 61, 300]),  # minutes it is late
                st.booleans(),  # recorded late, or recorded in time and confirmed late
            ),
            max_size=14,
        )
    )
    card = draw(st.sampled_from(CARDS))
    # A trend for the cards that follow one: their context holds more often.
    drift = 0.0 if card is MEAN else draw(st.sampled_from([-0.003, 0.0, 0.003]))
    price, rows, states = 100.0, [], []
    for m in range(LAST):
        opened = START + m * MIN
        kind, late, recorded = exceptions.get(m, ("fila", 0, True))
        known = opened + MIN + late * MIN
        row_at, state_at = (known if recorded else opened + MIN) + 2 * SEC, 3 * SEC
        state_at += known if recorded else opened + MIN
        seen = known + 3 * SEC
        if kind != "ausente":
            close = round(price * (1 + drift + walk.uniform(-0.004, 0.004)), 2)
            high, low = max(price, close) + walk.random(), min(price, close) - walk.random()
            name = "discrepante" if kind == "discrepante" else "cerrada_rest"
            numbers = (D(str(round(x, 2))) for x in (price, high, low, close))
            volume = D(walk.randint(1, 50))
            rows.append((CandleRow(opened, *numbers, volume, volume * 100, name, row_at), seen))
            price = close
        name = {"ausente": "ausencia_no_verificable", "fila": "cerrada_rest"}.get(kind, kind)
        states.append((EstadoMinuto(opened, name, state_at), seen))
    p = card.params
    step = timedelta(minutes=15)
    # A signal whose context holds when it is made, if there is any.
    minutes, _, _ = antes.minutos_resueltos(
        MARKET, SYMBOL, [r for r, _ in rows], [s for s, _ in states], OBS
    )
    frames = card.frames(minutes, downloaded_until=START + (LAST + 400) * MIN)
    opens = [START + (FIRST // 15 + k) * step for k in range(-6, 7)]
    every = [(o, d) for o in opens for d in (1, -1)]
    holding = [x for x in every if card.context(frames, x[1], x[0] + step + 20 * SEC) is not None]
    opened, d = draw(st.sampled_from(holding or every))
    near = [float(r.close) for r, _ in rows if r.open_time < opened][-1]
    level = near + draw(st.sampled_from([-2.0, -0.5, 0.0, 0.5, 2.0]))
    names = ("H", "L", "nivel", "inferior", "superior", "objetivo")
    signal = Signal(
        card.family,
        MARKET,
        SYMBOL,
        p.signal,
        opened,
        d,
        opened + step + 20 * SEC,
        opened,
        (("atr", 1.0), *((n, level) for n in names)),
        (None, None),
        (None, None),
        ((opened, opened + step),),
    )
    leida = SenalLeida("s1", signal, Version(card.family, "h", "c", "v"), signal.at)
    cuts, minute = [], FIRST
    for gap in draw(st.lists(st.integers(1, 90), min_size=2, max_size=6)):
        cuts.append(minute)
        minute = min(minute + gap, LAST)
    return Mundo(
        tuple(rows),
        tuple(states),
        tuple(START + c * MIN + 15 * SEC for c in cuts),
        card,
        leida,
        opened + step + draw(st.integers(0, 20)) * MIN,
        draw(st.integers(0, 6)),
    )


@settings(max_examples=int(os.environ.get("KBOT_VELAS_CASES", "30")), deadline=None)
# Of a failing world, Hypothesis writes every draw, and warns of the long ones, as an error.
@pytest.mark.filterwarnings("ignore:Generating overly large repr")
@given(mundos())
@rule("P9")
def test_whatever_the_order_the_bridge_is_the_approved_one(w: Mundo) -> None:
    """Each reading brings only what the memory asks for; the walk of the signal, the
    management of its position and the frames are those of the approved bridge, which reads
    everything again. And each reading can be made again from its record."""
    signal, card, approved = w.leida.senal, w.card, Aprobada(w.card)
    velas = Velas(MARKET, SYMBOL, ventana(signal), FRAMES)
    velas.observar(OBS)
    vida, before = Vida("p1", w.leida, w.entry), antes_gestion.Vida("p1", w.leida, w.entry)
    levels = (D("1"), D("1") if signal.direction == 1 else D("1000"))
    every = [x for x, _ in w.rows], [x for x, _ in w.states]
    for n, corte in enumerate(w.cuts):
        e, rho = corte + 15 * SEC, corte + 16 * SEC
        rows = [x for x, t in w.rows if t <= rho and x.recorded_at <= corte]
        states = [x for x, t in w.states if t <= rho and x.recorded_at <= corte]
        asked = {
            minute
            for a, b in velas.faltantes(corte)
            for minute in (a + k * MIN for k in range((b - a) // MIN))
        }
        velas.leer(
            [r for r in rows if r.open_time in asked],
            [s for s in states if s.minute in asked],
            corte,
        )
        old = antes.recorrer(approved, signal, rows, states, OBS, corte)
        new = recorrer(card, signal, velas)
        assert (new.decision, new.faltan) == (old.decision, old.faltan), "P9 | the walk"
        did = antes_gestion.gestionar(before, approved, *levels, rows, states, OBS, e, rho, corte)
        does = gestionar(vida, card, *levels, velas, e, rho, corte)
        assert [(x.clave, x.canonica) for x in does.efectos] == [
            (x.clave, x.canonica) for x in did.efectos
        ], "P9 | the effects of the management"
        assert [(c.tipo, c.vela, c.nivel, c.procedencia) for c in does.causas] == [
            (c.tipo, c.vela, c.nivel, c.procedencia) for c in did.causas
        ], "P9 | its causes"
        assert (does.lectura.faltan, does.lectura.comprobadas, does.lectura.sin_precio) == (
            did.lectura.faltan,
            did.lectura.comprobadas,
            did.lectura.sin_precio,
        ), "P9 | what it looked at"
        seen = does.lectura
        with rule("P8"):
            empty = Velas(MARKET, SYMBOL, velas.desde, ())
            kept = [new.vistas] if new.vistas else []
            again = recorrer(card, signal, segun(empty, kept, new.faltan, *every, corte))
            assert again == new, "P8 | the record of the walk is enough"
            empty = Velas(MARKET, SYMBOL, velas.desde, ())
            kept = [seen.vistas] if seen.vistas else []
            read = segun(empty, kept, seen.faltan, *every, corte)
            assert gestionar(vida, card, *levels, read, e, rho, corte) == does, (
                "P8 | the record of the management is enough"
            )
        same_frames(velas, approved, ventana(signal), rows, states, corte)
        event(f"walk: {new.decision.outcome.value if new.decision else 'pending'}")
        event(f"management: {sorted({c.tipo for c in does.causas})}")
        event(f"missing: walk {bool(new.faltan)}, management {bool(seen.faltan)}")
        vida, before = does.vida, did.vida
        if n == w.lets_go:
            velas.soltar(ventana(signal), START + LAST * MIN)


def _read(minutes, cut, desde=None, frames=()) -> Velas:
    held = Velas(MARKET, SYMBOL, desde or ventana(senal()), frames)
    held.observar(OBS)
    held.leer([fila(m, "100") for m in minutes], [estado(m) for m in minutes], cut)
    return held


@rule("P9")
def test_a_reading_asks_only_for_what_is_missing() -> None:
    velas = _read([0, 1, 3], at(5))
    assert velas.faltantes(at(5)) == ((ventana(senal()), at(0)), (at(2), at(3)), (at(4), at(5))), (
        "P9 | the runs without a terminal state"
    )
    velas.leer([fila(2, "100")], [estado(2)], at(5, 15))
    assert velas.faltantes(at(5)) == ((ventana(senal()), at(0)), (at(4), at(5))), (
        "P9 | the late one is not asked for again"
    )
    velas.ampliar(ventana(senal()) - DIA)
    assert velas.faltantes(at(5))[0] == (ventana(senal()) - DIA, at(0)), "P9 | and a day before"


@rule("P9")
def test_a_state_whose_row_is_not_visible_yet_is_still_missing() -> None:
    velas = Velas(MARKET, SYMBOL, ventana(senal()), ())
    velas.leer([], [estado(0)], at(2))
    assert velas.sin_estado(at(0), at(1)) == (at(0),), "P9 | never taken for an absence"
    velas.leer([fila(0, "100")], [estado(0)], at(2, 15))
    assert velas.sin_estado(at(0), at(1)) == (), "P9 | resolved with its row"
    assert velas.conocido(at(0)) == at(1, 3), "P9 | at the recorded_at of its state"
    absent = Velas(MARKET, SYMBOL, ventana(senal()), ())
    absent.leer([], [estado(0, "ausencia_no_verificable")], at(2))
    assert absent.sin_estado(at(0), at(1)) == (), "P9 | an absence has no row"


@rule("P9")
def test_a_minute_read_is_final() -> None:
    velas = _read([0, 1], at(3))
    velas.leer([fila(1, "100")], [estado(1)], at(3))  # the same again changes nothing
    refused = {
        "another state of a minute already read": ([fila(1, "100")], [estado(1, recorded=4)]),
        "another row of a minute already read": ([fila(1, "100", 3)], [estado(1)]),
        "a minute read without its row": ([], [estado(1, "ausencia_no_verificable")]),
        "two rows of a minute": ([fila(2, "100"), fila(2, "101")], [estado(2)]),
        "two states of a minute": ([fila(2, "100")], [estado(2), estado(2, recorded=4)]),
        "a row beyond the cut": ([fila(2, "100", 61)], []),
        "a state beyond the cut": ([], [estado(2, "ausencia_no_verificable", 61)]),
        "a minute before the memory": (
            [],
            [EstadoMinuto(ventana(senal()) - MIN, "ausencia_no_verificable", at(1))],
        ),
        "an instant that is not a minute": (
            [],
            [EstadoMinuto(at(2, 1), "ausencia_no_verificable", at(3))],
        ),
    }
    for what, (rows, states) in refused.items():
        with pytest.raises(VelasError):
            velas.leer(rows, states, at(4))
            raise AssertionError(f"P9 | {what}: refused")
    with pytest.raises(VelasError):
        velas.leer([], [], at(2, 59))
        raise AssertionError("P9 | a cut before the last one: refused")
    with pytest.raises(VelasError):
        velas.conocido(at(2))
        raise AssertionError("P9 | a minute without a state has no instant")


@rule("P9")
def test_a_change_of_multiplier_empties_the_memory() -> None:
    """CD-12: from the last observation of the old multiplier to the first of the new one it
    is unknown, minutes already read included."""
    velas = _read(range(10), at(11))
    same = Observation(at(2, 30), D("0.001"))
    assert not velas.observar([same]), "P9 | the same multiplier changes nothing"
    assert velas.sin_estado(at(0), at(10)) == (), "P9 | and nothing is read again"
    assert velas.observar([Observation(at(8), D("0.01"))]), "P9 | another one empties it"
    assert not velas.leida, "P9 | nothing can be taken from it until it is read"
    assert velas.faltantes(at(10)) == ((ventana(senal()), at(10)),), "P9 | all is asked for"
    velas.leer([fila(m, "100") for m in range(10)], [estado(m) for m in range(10)], at(11, 15))
    points = velas.marcos(TREND, ventana(senal()))[ONE_MINUTE].points
    assert [points[at(m)].multiplier for m in range(10)] == [
        *(0.001,) * 2,
        *(None,) * 6,
        *(0.01,) * 2,
    ], "P9 | unknown from the last one of the old, at 12:02:30, to the new one"
    (one, two, three) = velas.vistas(ventana(senal())).multiplicadores
    assert (one, two, three) == (OBS[0], same, Observation(at(8), D("0.01"))), (
        "P8 | the observations that fix it"
    )
    with pytest.raises(VelasError):
        velas.observar([Observation(at(8), D("0.02"))])
        raise AssertionError("P9 | two observations of an instant: refused")
    spot = Velas("SPOT", "ETH-USDT", ventana(senal()), ())
    assert not spot.observar(OBS), "P9 | in Spot it is always 1"
    spot.leer([fila(0, "100")], [estado(0)], at(2))
    assert spot.vistas(ventana(senal())).multiplicadores == (), "P8 | nothing to record"


def _days(n: int, card: Ficha = TREND) -> tuple[Velas, list[CandleRow], list[EstadoMinuto]]:
    """``n`` whole days before the one of T0, and its minutes up to 02:00."""
    today = T0.replace(hour=0)
    minutes = range(-n * 1440 - 720, -600)
    rows = [fila(m, str(100 + (m // 60) % 7)) for m in minutes]
    states = [estado(m) for m in minutes]
    velas = Velas(MARKET, SYMBOL, today - n * DIA, card.indicators())
    velas.observar(OBS)
    velas.leer(rows, states, today + timedelta(hours=2, seconds=15))
    return velas, rows, states


@rule("P9")
def test_the_bars_outlive_their_minutes() -> None:
    velas, rows, states = _days(3)
    today, start, corte = T0.replace(hour=0), velas.desde, velas.corte
    velas.soltar(start, today - DIA + timedelta(hours=5))
    frames = velas.marcos(TREND, start)
    minutes, _, _ = antes.minutos_resueltos(MARKET, SYMBOL, rows, states, OBS)
    expected = TREND.frames(minutes, downloaded_until=corte)
    for timeframe in FRAMES:
        assert dict(frames[timeframe].points) == expected[timeframe].points, (
            "P9 | the same bars without the minutes they were made of"
        )
    recent = today - DIA
    assert frames["5m"].points[recent] == expected["5m"].points[recent], (
        "P9 | the day of the instant asked for keeps its minutes"
    )
    for read in (
        lambda: frames["5m"].points[start],
        lambda: frames[ONE_MINUTE].points[start],
        lambda: list(frames[ONE_MINUTE].points),
    ):
        with pytest.raises(VelasError):
            read()
            raise AssertionError("P9 | what is no longer held is an error, not an absence")
    velas.soltar(start + DIA, today)
    assert velas.dias(start) == [start + DIA, start + 2 * DIA, today], "P9 | a day forgotten"
    with pytest.raises(VelasError):
        velas.marcos(TREND, start)
        raise AssertionError("P9 | a window that starts before what is held: refused")


@rule("P9")
def test_an_unfinished_day_keeps_its_minutes() -> None:
    velas = Velas(MARKET, SYMBOL, T0.replace(hour=0) - DIA, ("1h",))
    velas.observar(OBS)
    whole = range(-720 - 1440, -720)
    late = -720 - 1440 + 30
    velas.leer(
        [fila(m, "100") for m in whole if m != late],
        [estado(m) for m in whole if m != late],
        T0,
    )
    hour = T0.replace(hour=0) - DIA
    velas.soltar(velas.desde, T0)
    assert not velas.marcos(TREND, velas.desde)["1h"].points[hour].complete, "P9 | 59 of 60"
    velas.leer([fila(late, "100")], [estado(late)], T0 + MIN)
    assert velas.marcos(TREND, velas.desde)["1h"].points[hour].complete, (
        "P9 | its bar is made again with the late minute"
    )


@rule("P9")
def test_a_bar_asked_for_before_its_end_is_made_when_it_ends() -> None:
    velas = _read(range(14), at(14, 5))
    points = velas.marcos(TREND, ventana(senal()))["15m"].points
    assert at(0) not in points, "P9 | a bar in progress is not a bar"
    velas.leer([], [], at(15, 5))  # its last minute has no state yet
    points = velas.marcos(TREND, ventana(senal()))["15m"].points
    assert not points[at(0)].complete, "P9 | it ended, with a minute missing"


@rule("P9")
def test_a_window_does_not_see_the_days_before_it() -> None:
    velas, rows, states = _days(3)
    for desde in (velas.desde, velas.desde + DIA):
        kept = [r for r in rows if r.open_time >= desde]
        seen = [s for s in states if s.minute >= desde]
        same_frames(velas, TREND, desde, kept, seen, velas.corte)
    later = velas.marcos(TREND, velas.desde + DIA)
    for timeframe in ("1h", ONE_MINUTE):
        assert velas.desde not in later[timeframe].points, "P9 | nor when it is asked for"
    first, second = velas.vistas(velas.desde), velas.vistas(velas.desde + DIA)
    assert first.sha256 != second.sha256 and first.hasta == second.hasta, "P8 | each its own"
    with pytest.raises(VelasError):
        velas.marcos(TREND, velas.desde + MIN)
        raise AssertionError("P9 | a window starts at a midnight")


@rule("P9")
def test_a_frame_is_made_again_only_if_one_of_its_bars_changed() -> None:
    velas = _read([m for m in range(75) if m != 50], at(76), frames=FRAMES)
    desde = ventana(senal())
    first = velas.marcos(TREND, desde)
    velas.leer([fila(75, "100")], [estado(75)], at(77))
    second = velas.marcos(TREND, desde)
    assert second["1h"] is first["1h"] and second["15m"] is first["15m"], (
        "P9 | a minute of a bar in progress changes no frame"
    )
    velas.leer([fila(50, "100")], [estado(50)], at(78))
    third = velas.marcos(TREND, desde)
    assert third["1h"] is not first["1h"], "P9 | a late minute makes its frame again"
    assert third["1h"].points[at(0)].complete, "P9 | and completes its bar"
    assert max(third["15m"].values["ema_rapida"]) == at(60), "P9 | the last bar that ended"
    rest = range(76, 120)
    velas.leer([fila(m, "100") for m in rest], [estado(m) for m in rest], at(121))
    last = velas.marcos(TREND, desde)["15m"].values["ema_rapida"]
    assert max(last) == at(105), "P9 | the indicators have the bars that ended since"


@rule("P8")
def test_the_record_does_not_take_other_rows() -> None:
    rows, states = [fila(m, "100") for m in range(8)], [estado(m) for m in range(8)]
    velas = _read([m for m in range(8) if m != 4], at(9))
    seen = velas.vistas(ventana(senal()))
    velas.leer([], [], at(9, 15))
    assert velas.vistas(seen.desde) == seen, "P8 | a reading without news saw the same"
    velas.leer([rows[4]], [states[4]], at(9, 30))
    before = ((seen.desde, at(0)),)
    assert seen.huecos == (*before, (at(4), at(5))), "P8 | what it did not see"
    assert velas.vistas(seen.desde).huecos == before, "P8 | the next one saw the late minute"
    empty = Velas(MARKET, SYMBOL, ventana(senal()), ())
    again = segun(empty, [seen], (), rows, states, at(9))
    assert again.vistas(seen.desde) == seen and again.sin_estado(at(4), at(5)) == (at(4),), (
        "P8 | the minute that came later is not taken"
    )
    changed = [*rows[:3], fila(3, "100", 2.5), *rows[4:]]
    for what, others in (("another row", changed), ("one row less", rows[1:])):
        with pytest.raises(VelasError):
            segun(Velas(MARKET, SYMBOL, seen.desde, ()), [seen], (), others, states, at(9))
            raise AssertionError(f"P8 | {what}: it is not that reading")
    other = replace(seen, multiplicadores=(Observation(at(0), D("0.01")),))
    with pytest.raises(VelasError):
        segun(_read([0], at(2)), [other], (), rows, states, at(9))
        raise AssertionError("P8 | it starts empty")


@rule("P9")
def test_the_window_is_the_history_of_svc_strategy() -> None:
    assert WARMUP == HISTORIA, "P9 | the 30 days that svc-strategy reads before the day of D_s"
    assert ventana(senal(written=at(12 * 60 - 1, 59))) == T0.replace(hour=0) - HISTORIA, (
        "P9 | up to the last second of the day"
    )
    assert ventana(senal(written=at(12 * 60))) == T0.replace(hour=0) + DIA - HISTORIA, (
        "P9 | the day of D_s, not that of its candle"
    )
