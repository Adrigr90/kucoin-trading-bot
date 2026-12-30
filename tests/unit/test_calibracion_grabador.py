"""The extraction of the recorder as a source of the calibration (02 §6.11.3, §6.11.4)."""

from __future__ import annotations

import gzip
import json
import random
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from kbot.history.coverage import EligibilitySpan
from kbot.indicators.price import ATR
from tools.calibracion import grabador
from tools.calibracion.estadisticos import CENSURADA
from tools.calibracion.grabador import SLOTS_OF, Canal
from tools.calibracion.lector import CORTE, FueraDeVentana, Lector
from tools.calibracion.medidas import Dato, Discrepante, Silencio, Vela

W0 = grabador.WINDOW.inicio
M = timedelta(minutes=1)
XBT = ("FUTURES", "XBTUSDTM")
LAST = "market,symbol,open_time,open,high,low,close,state,otras"
MARK = "market,symbol,open_time,close,state"
FIRST = "2026-11-19"


def _write(folder: Path, query: str, day: str, header: str, lines: list[str]) -> None:
    (folder / query).mkdir(parents=True, exist_ok=True)
    text = "\n".join([header, *lines]) + "\n"
    (folder / query / f"{day}.csv.gz").write_bytes(gzip.compress(text.encode()))


def _pg(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S+00")


def test_instants_as_postgresql_writes_them() -> None:
    assert grabador.instant("2026-12-05 10:00:00+00") == datetime(2026, 12, 5, 10, tzinfo=UTC)
    assert grabador.instant("2026-12-05 10:00:00.25+00") == datetime(
        2026, 12, 5, 10, 0, 0, 250000, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        grabador.instant("2026-12-05 10:00:00")


def _last(i: int, state: str, prices: str = "1,3,1,2", others: Sequence[Sequence[str]] = ()) -> str:
    """The row of a minute as the server writes it: the candles of the WebSocket, as JSON."""
    seen = '"' + json.dumps(others).replace('"', '""') + '"' if others else ""
    return f"FUTURES,XBTUSDTM,{_pg(W0 + M * i)},{prices},{state},{seen}"


CANDLE = Vela(Fraction(3), Fraction(1), Fraction(2))
OTHER, SAME = Vela(Fraction(4), Fraction(1), Fraction(5, 2)), ("3", "1", "2")
NONE = ",,,"
#: The state of a row, its prices, the candles of the WebSocket, and what the minute is.
STATES: list[tuple[str, str, Sequence[Sequence[str]], Dato]] = [
    ("cerrada_rest", "1,3,1,2", (), CANDLE),
    ("cerrada_cruzada", "1,3,1,2", (), CANDLE),
    ("cerrada_propia", "1,3,1,2", (), CANDLE),
    ("discrepante", "1,3,1,2", [("4", "1", "2.5")], Discrepante((CANDLE, OTHER))),
    ("discrepante", "1,3,1,2", [SAME, ("4", "1", "2.5")], Discrepante((CANDLE, CANDLE, OTHER))),
    ("discrepante", "1,3,1,2", (), None),  # nobody says with what it does not agree
    ("sin_operaciones_probable", NONE, (), Silencio("A")),
    ("hueco", NONE, (), None),
    ("sin_explicar", NONE, (), None),
    # a candle in a state that does not take it as good
    ("sin_operaciones_probable", "1,3,1,2", (), None),
    ("hueco", "1,3,1,2", (), None),
    ("otro", "1,3,1,2", (), None),
    ("otro", "1,3,1,2", [SAME], None),  # nor with the ones of the WebSocket
]


def test_what_each_minute_of_the_recorder_is(tmp_path: Path) -> None:
    lines = [_last(i, *case[:3]) for i, case in enumerate(STATES)]
    _write(tmp_path, "velas_last", FIRST, LAST, lines)
    marks = [f"FUTURES,XBTUSDTM,{_pg(W0 + M * i)},2.5,{case[0]}" for i, case in enumerate(STATES)]
    _write(tmp_path, "velas_mark", FIRST, MARK, marks)
    lector = Lector()
    serie = grabador.load_candles(tmp_path, lector, {}, {XBT})[XBT]
    assert len(serie.datos) == grabador.MINUTES == 43310
    assert serie.datos[: len(STATES)] == [case[3] for case in STATES]
    assert not any(serie.datos[len(STATES) :])  # of a minute without a row, nothing is known
    closed = [case[0].startswith("cerrada_") for case in STATES]
    assert serie.marks[: len(STATES)] == [Fraction(5, 2) if good else None for good in closed]
    assert serie.contradictions == 0
    assert lector.registro()["grabador"]["XBTUSDTM"]["minutos"] == 2 * len(STATES)


@pytest.mark.parametrize("state", ["cerrada_rest", "discrepante", "otro", ""])
def test_a_minute_without_a_candle_says_why(tmp_path: Path, state: str) -> None:
    _write(tmp_path, "velas_last", FIRST, LAST, [_last(0, state, NONE)])
    with pytest.raises(ValueError, match="without a candle"):
        grabador.load_candles(tmp_path, Lector(), {}, {XBT})


def test_a_minute_comes_once(tmp_path: Path) -> None:
    # a candle, and the status that says that there is none: the extraction gives one of the two
    lines = [_last(3, "cerrada_rest"), _last(3, "sin_operaciones_probable", NONE)]
    for n, day in enumerate((FIRST, "2026-11-20")):  # in the same file, or in two
        folder = tmp_path / str(n)
        _write(folder, "velas_last", FIRST, LAST, lines if day == FIRST else lines[:1])
        if day != FIRST:
            _write(folder, "velas_last", day, LAST, lines[1:])
        with pytest.raises(ValueError, match="twice"):
            grabador.load_candles(folder, Lector(), {}, {XBT})


def test_only_the_universe_is_read(tmp_path: Path) -> None:
    _write(tmp_path / "last", "velas_last", FIRST, LAST, [_last(0, "cerrada_rest")])
    mark = f"FUTURES,XBTUSDTM,{_pg(W0)},2.5,cerrada_rest"
    _write(tmp_path / "mark", "velas_mark", FIRST, MARK, [mark])
    for query in ("last", "mark"):
        with pytest.raises(ValueError, match="outside the universe"):
            grabador.load_candles(tmp_path / query, Lector(), {}, {("SPOT", "ETH-USDT")})


def test_before_an_opening_there_is_nothing(tmp_path: Path) -> None:
    opened = W0 + 3 * M
    spans = (EligibilitySpan(datetime(2015, 1, 1, tzinfo=UTC), opened, False, "firstOpenDate"),)
    lines = [
        _last(0, "sin_operaciones_probable", NONE),  # that nobody traded contradicts nothing
        _last(1, "cerrada_rest"),
        _last(2, "discrepante", others=[SAME]),
        _last(3, "cerrada_rest"),
    ]
    _write(tmp_path, "velas_last", FIRST, LAST, lines)
    marks = [f"FUTURES,XBTUSDTM,{_pg(W0 + M * i)},2.5,cerrada_rest" for i in range(4)]
    _write(tmp_path, "velas_mark", FIRST, MARK, marks)
    serie = grabador.load_candles(tmp_path, Lector(), {XBT: spans}, {XBT})[XBT]
    assert serie.excluded[:4] == [True, True, True, False]
    assert serie.datos[:4] == [None, None, None, CANDLE] and serie.contradictions == 2
    assert serie.marks[:4] == [None, None, None, Fraction(5, 2)]


def test_a_minute_from_c_stops_the_tool(tmp_path: Path) -> None:
    last = f"SPOT,ETH-USDT,{_pg(CORTE)},1,1,1,1,cerrada_rest,"
    _write(tmp_path, "velas_last", "2026-12-20", LAST, [last])
    with pytest.raises(FueraDeVentana):
        grabador.load_candles(tmp_path, Lector(), {}, {("SPOT", "ETH-USDT")})


# rule D: the channel of the books ---------------------------------------------------------------


def _channels(folder: Path, slots: dict[tuple[str, int], dict[date, int]]) -> Path:
    """The files of the query, one per day, with the slots of each instrument and depth."""
    for day in sorted({day for by_day in slots.values() for day in by_day}):
        lines = [
            f"SPOT,{symbol},{depth},{by_day[day]}"
            for (symbol, depth), by_day in slots.items()
            if day in by_day
        ]
        _write(folder, "canales", day.isoformat(), "market,symbol,depth,intervalos", lines)
    return folder


def test_the_slots_of_each_day_of_the_window() -> None:
    days = list(SLOTS_OF)
    assert (days[0], days[-1], len(days)) == (date(2026, 11, 19), date(2026, 12, 19), 31)
    assert [SLOTS_OF[day] for day in days] == [660, *[8640] * 30]
    assert sum(SLOTS_OF.values()) == grabador.SLOTS == 259_860


def test_the_channel_of_an_instrument_is_that_of_the_whole_window(tmp_path: Path) -> None:
    enough = {day: slots * 4 // 5 for day, slots in SLOTS_OF.items()}  # exactly the 80 %
    assert sum(enough.values()) == 207_888
    some = date(2026, 12, 3)
    one_less = enough | {some: enough[some] - 1}
    # 25 days with all its slots and six with none: it is in the window where it counts
    in_part = {day: slots for n, (day, slots) in enumerate(SLOTS_OF.items()) if n < 25}
    assert sum(in_part.values()) == 208_020
    found = grabador.channels(
        _channels(
            tmp_path,
            {
                ("ETH-USDT", 5): dict(SLOTS_OF),
                ("ETH-USDT", 50): enough,
                ("SOL-USDT", 5): one_less,
                ("SOL-USDT", 50): one_less,
                ("ADA-USDT", 50): in_part,
                ("LTC-USDT", 5): {some: 1},
                ("XRP-USDT", 50): {some: 8640},  # it had no other
            },
        )
    )
    assert {symbol: (c.depth, c.intervalos) for (_, symbol), c in found.items()} == {
        "ETH-USDT": (50, 207_888),
        "SOL-USDT": (5, 207_887),
        "ADA-USDT": (50, 208_020),
        "LTC-USDT": (5, 1),
        "XRP-USDT": (5, 0),
    }
    days = list(SLOTS_OF)
    low = {symbol: c.dias_bajos for (_, symbol), c in found.items()}
    assert low == {
        "ETH-USDT": [],
        "SOL-USDT": [some],
        "ADA-USDT": days[25:],
        "LTC-USDT": days,
        "XRP-USDT": days,
    }


@pytest.mark.parametrize(
    ("day", "lines", "why"),
    [
        ("2026-11-18", ["SPOT,ETH-USDT,50,1"], "not of the window"),
        ("2026-12-20", ["SPOT,ETH-USDT,50,1"], "not of the window"),
        ("2026-11-19", ["SPOT,ETH-USDT,50,661"], "too many"),
        ("2026-11-20", ["SPOT,ETH-USDT,50,8641"], "too many"),
        ("2026-11-20", ["SPOT,ETH-USDT,50,-1"], "too many"),
        ("2026-11-20", ["SPOT,ETH-USDT,50,7", "SPOT,ETH-USDT,50,8"], "twice"),
    ],
)
def test_a_channel_with_what_cannot_be(
    tmp_path: Path, day: str, lines: list[str], why: str
) -> None:
    _write(tmp_path, "canales", day, "market,symbol,depth,intervalos", lines)
    with pytest.raises(ValueError, match=why):
        grabador.channels(tmp_path)


def test_books_read_with_the_multiplier_of_their_instant(tmp_path: Path) -> None:
    head = "market,symbol,depth,minute_start,slot_start,sequence,published_at,bids,asks"
    t = W0 + timedelta(days=5)
    later = t + M + timedelta(seconds=50)
    book = '"[[""99"", ""100000""]]","[[""101"", ""100000""]]"'
    _write(
        tmp_path,
        "libros",
        "2026-11-24",
        head,
        [
            f"FUTURES,XBTUSDTM,5,{_pg(t)},{_pg(t)},1,{_pg(t + timedelta(seconds=10))},{book}",
            f"FUTURES,XBTUSDTM,5,{_pg(t + M)},{_pg(t + M)},2,{_pg(later)},{book}",
            f"FUTURES,XBTUSDTM,50,{_pg(t)},{_pg(t)},3,{_pg(t)},{book}",  # the other channel
        ],
    )
    observations = {
        ("FUTURES", "XBTUSDTM"): [
            (W0 - timedelta(days=30), Fraction(1, 1000)),
            (t + M + timedelta(seconds=30), Fraction(1, 10)),
        ]
    }
    five = {XBT: Canal(5, {})}
    costs = grabador.book_costs(tmp_path, Lector(), five, observations, Fraction(1000))
    got = costs[("FUTURES", "XBTUSDTM")]
    # the first book is between the two observations of different multiplier: no sample;
    # the second is after the second observation: it reads with 0.1
    assert [(c.minute, c.mid) for c in got] == [(grabador.REJILLA.indice(t + M), Fraction(100))]
    assert got[0].cost == Fraction(1, 100)
    thin = {("FUTURES", "XBTUSDTM"): [(W0 - timedelta(days=30), Fraction(1, 10**9))]}
    costs = grabador.book_costs(tmp_path, Lector(), five, thin, Fraction(1000))
    assert {c.cost for c in costs[("FUTURES", "XBTUSDTM")]} == {CENSURADA}
    steady = {XBT: [(W0 - timedelta(days=30), Fraction(1, 10))]}
    for depth, minutes in ((5, [t, t + M]), (50, [t])):
        costs = grabador.book_costs(
            tmp_path, Lector(), {XBT: Canal(depth, {})}, steady, Fraction(1000)
        )
        assert [c.minute for c in costs[XBT]] == [grabador.REJILLA.indice(m) for m in minutes]


@pytest.mark.parametrize("seed", range(10))
def test_the_atr_is_that_of_the_indicators(seed: int) -> None:
    from kbot.history.timeframes import Quality
    from kbot.indicators.series import Point

    rng = random.Random(seed)
    candles: list[Vela | None] = []
    for _ in range(300):
        if rng.random() < 0.03:
            candles.append(None)
            continue
        low = Fraction(rng.randrange(1000, 1100), 10)
        high = low + Fraction(rng.randrange(0, 50), 10)
        candles.append(Vela(high, low, low + (high - low) / 2))
    ours = grabador.wilder_atr(candles)
    indicator = ATR(14)
    expected: list[float | None] = []
    for i, c in enumerate(candles):
        if c is None:
            indicator.reset()
            expected.append(None)
            continue
        at = W0 + M * i
        point = Point(
            at,
            float(c.low),
            float(c.high),
            float(c.low),
            float(c.close),
            1.0,
            True,
            Quality.CONTRASTADA,
            Quality.CONTRASTADA,
            Quality.CONTRASTADA,
            at + M,
            1,
            0,
        )
        out = indicator.update(point)
        expected.append(None if out is None else out[0])
    assert ours == expected


def test_evidence_excludes_the_minutes_before_an_opening(tmp_path: Path) -> None:
    opened = W0 + timedelta(days=2)
    spans = (EligibilitySpan(datetime(2015, 1, 1, tzinfo=UTC), opened, False, "firstOpenDate"),)
    serie = grabador.empty(spans)
    assert serie.excluded[0] and not serie.excluded[grabador.REJILLA.indice(opened)]
    _ = json, Decimal
