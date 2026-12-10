"""The extraction of the recorder as a source of the calibration (02 §6.11.3, §6.11.4)."""

from __future__ import annotations

import gzip
import json
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from kbot.history.coverage import EligibilitySpan
from kbot.indicators.price import ATR
from tools.calibracion import grabador
from tools.calibracion.estadisticos import CENSURADA
from tools.calibracion.lector import CORTE, FueraDeVentana, Lector
from tools.calibracion.medidas import Vela

W0 = grabador.WINDOW.inicio
M = timedelta(minutes=1)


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


def test_candles_marks_and_their_states(tmp_path: Path) -> None:
    head = "market,symbol,open_time,open,high,low,close,state"
    _write(
        tmp_path,
        "velas_last",
        "2026-11-19",
        head,
        [
            f"FUTURES,XBTUSDTM,{_pg(W0)},1,3,1,2,cerrada_rest",
            f"FUTURES,XBTUSDTM,{_pg(W0 + M)},1,3,1,2,discrepante",
        ],
    )
    _write(
        tmp_path,
        "velas_mark",
        "2026-11-19",
        "market,symbol,open_time,close,state",
        [
            f"FUTURES,XBTUSDTM,{_pg(W0)},2.5,cerrada_cruzada",
        ],
    )
    lector = Lector()
    series = grabador.load_candles(tmp_path, lector, {}, {("FUTURES", "XBTUSDTM")})
    serie = series[("FUTURES", "XBTUSDTM")]
    assert serie.candles[0] == Vela(Fraction(3), Fraction(1), Fraction(2))
    assert serie.candles[1] is None  # discrepante: no sample
    assert serie.marks[0] == Fraction(5, 2)
    assert len(serie.candles) == grabador.MINUTES == 43310
    assert lector.registro()["grabador"]["XBTUSDTM"]["minutos"] == 3


def test_a_minute_from_c_stops_the_tool(tmp_path: Path) -> None:
    head = "market,symbol,open_time,open,high,low,close,state"
    _write(
        tmp_path,
        "velas_last",
        "2026-12-20",
        head,
        [f"SPOT,ETH-USDT,{_pg(CORTE)},1,1,1,1,cerrada_rest"],
    )
    with pytest.raises(FueraDeVentana):
        grabador.load_candles(tmp_path, Lector(), {}, {("SPOT", "ETH-USDT")})


def test_one_channel_per_instrument(tmp_path: Path) -> None:
    head = "market,symbol,depth,intervalos"
    full = grabador.SLOTS
    _write(
        tmp_path,
        "canales",
        "2026-11-19",
        head,
        [
            f"SPOT,ETH-USDT,5,{full // 2}",
            f"SPOT,ETH-USDT,50,{full // 2}",
            f"SPOT,SOL-USDT,5,{full // 2}",
            f"SPOT,SOL-USDT,50,{full // 2 - 1}",
        ],
    )
    _write(
        tmp_path,
        "canales",
        "2026-11-20",
        head,
        [
            f"SPOT,ETH-USDT,5,{full // 2}",
            f"SPOT,ETH-USDT,50,{full // 2}",
            f"SPOT,SOL-USDT,5,{full // 2}",
            f"SPOT,SOL-USDT,50,{full // 2}",
        ],
    )
    assert grabador.channels(tmp_path) == {("SPOT", "ETH-USDT"): 50, ("SPOT", "SOL-USDT"): 5}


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
    costs = grabador.book_costs(
        tmp_path, Lector(), {("FUTURES", "XBTUSDTM"): 5}, observations, Fraction(1000)
    )
    got = costs[("FUTURES", "XBTUSDTM")]
    # the first book is between the two observations of different multiplier: no sample;
    # the second is after the second observation: it reads with 0.1
    assert [(c.minute, c.mid) for c in got] == [(grabador._index(t + M), Fraction(100))]
    assert got[0].cost == Fraction(1, 100)
    thin = {("FUTURES", "XBTUSDTM"): [(W0 - timedelta(days=30), Fraction(1, 10**9))]}
    costs = grabador.book_costs(
        tmp_path, Lector(), {("FUTURES", "XBTUSDTM"): 5}, thin, Fraction(1000)
    )
    assert {c.cost for c in costs[("FUTURES", "XBTUSDTM")]} == {CENSURADA}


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
    assert serie.excluded[0] and not serie.excluded[grabador._index(opened)]
    _ = json, Decimal
