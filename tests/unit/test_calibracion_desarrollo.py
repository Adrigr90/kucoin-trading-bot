"""The development of F3 as a source of the calibration: every minute through the reader, and
the population with independent evidence (02 §6.11.2, §6.11.4, F4E4-04)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from kbot.backtest.reader import Read
from kbot.history.coverage import EligibilitySpan, Presence
from kbot.history.timeframes import historical_minute
from kbot.market.last_candles import Ohlcv
from tools.calibracion import desarrollo
from tools.calibracion.estadisticos import Minuto, coverage_of_minutes
from tools.calibracion.lector import VENTANAS, FueraDeVentana, Lector
from tools.calibracion.medidas import Silencio

START = VENTANAS["desarrollo"].inicio
END = VENTANAS["desarrollo"].fin
M = timedelta(minutes=1)


def _candle(at: datetime, volume: int = 1) -> Ohlcv:
    d = Decimal(100)
    return Ohlcv(at, d, d + 2, d, d + 1, Decimal(volume), Decimal(100 * volume))


def _reader(  # type: ignore[no-untyped-def]
    minutes: list[datetime], states: dict[datetime, Presence], still: Collection[datetime] = ()
):
    def read(root: Path, market: str, symbol: str, start: datetime, end: datetime) -> Read:
        assert (start, end) == (START, END)
        found = [
            historical_minute(market, symbol, _candle(m, int(m not in still))) for m in minutes
        ]
        return Read(found, (), states)

    return read


def _states(serie: desarrollo.Serie) -> list[Minuto]:
    return [
        Minuto.NO_ELEGIBLE if x else Minuto.MUESTRA if c is not None else Minuto.SIN_MUESTRA
        for c, x in zip(serie.candles, serie.excluded, strict=True)
    ]


def test_a_lost_prefix_stays_in_the_population(tmp_path: Path) -> None:
    kept = [END - M * (i + 1) for i in range(100)]
    lector = Lector()
    serie = desarrollo.series(
        tmp_path,
        "SPOT",
        "ETH-USDT",
        (),
        lector,
        _reader(kept, dict.fromkeys(kept, Presence.PRESENTE)),
    )
    coverage = coverage_of_minutes(_states(serie))
    assert coverage.samples == 100 and coverage.population == (END - START) // M
    assert serie.candles[-1] == desarrollo.Vela(Fraction(102), Fraction(100), Fraction(101))
    assert lector.registro()["desarrollo"]["ETH-USDT"]["minutos"] == 100


def test_the_state_and_the_trades_of_each_minute(tmp_path: Path) -> None:
    # the second candle is of volume 0: it is present, and nobody traded in it
    states = {
        START: Presence.PRESENTE,
        START + M: Presence.PRESENTE,
        START + 2 * M: Presence.AUSENTE,
        START + 3 * M: Presence.EN_CONFLICTO,
        START + 4 * M: Presence.NO_DESCARGADO,
    }
    read = _reader([START, START + M], states, still=[START + M])
    serie = desarrollo.series(tmp_path, "FUTURES", "SOLUSDTM", (), Lector(), read)
    # of the sixth minute nobody asked anything
    assert serie.states[:6] == [*states.values(), Presence.NO_DESCARGADO]
    assert serie.traded[:2] == [True, False] and not any(serie.traded[2:])
    candle = desarrollo.Vela(Fraction(102), Fraction(100), Fraction(101))
    assert serie.candles[:2] == [candle, candle] and not any(serie.candles[2:])
    silent = [i == 2 for i in range(len(serie.candles))]
    assert serie.con_silencios(silent)[:5] == [candle, candle, Silencio("B"), None, None]
    with pytest.raises(ValueError):
        serie.con_silencios(silent[:-1])  # of another window


def test_without_candles_or_evidence_the_coverage_is_zero(tmp_path: Path) -> None:
    serie = desarrollo.series(tmp_path, "FUTURES", "NEWUSDTM", (), Lector(), _reader([], {}))
    assert coverage_of_minutes(_states(serie)).ratio == 0


def test_only_an_accredited_opening_after_the_development_leaves_it_empty(tmp_path: Path) -> None:
    opened = END + timedelta(days=3)
    spans = (
        EligibilitySpan(datetime(2015, 1, 1, tzinfo=UTC), opened, False, "firstOpenDate"),
        EligibilitySpan(opened, datetime(2030, 1, 1, tzinfo=UTC), True, "firstOpenDate"),
    )
    serie = desarrollo.series(tmp_path, "FUTURES", "NEWUSDTM", spans, Lector(), _reader([], {}))
    assert coverage_of_minutes(_states(serie)).ratio is None  # not applicable
    midway = START + timedelta(days=10)
    spans_mid = (
        EligibilitySpan(datetime(2015, 1, 1, tzinfo=UTC), midway, False, "firstOpenDate"),
        EligibilitySpan(midway, datetime(2030, 1, 1, tzinfo=UTC), True, "firstOpenDate"),
    )
    early = START + timedelta(days=1)  # a candle before the opening: a contradiction
    serie = desarrollo.series(
        tmp_path,
        "FUTURES",
        "MIDUSDTM",
        spans_mid,
        Lector(),
        _reader([early], {early: Presence.PRESENTE}),
    )
    coverage = coverage_of_minutes(_states(serie))
    assert coverage.population == (END - midway) // M and coverage.samples == 0
    assert serie.contradictions == 1


def test_a_minute_outside_the_development_stops_the_tool(tmp_path: Path) -> None:
    with pytest.raises(FueraDeVentana):
        desarrollo.series(tmp_path, "SPOT", "ETH-USDT", (), Lector(), _reader([END], {}))


def test_t_max_reads_through_the_reader_and_keeps_the_futures_trades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    def fake_evaluate(fichas, commit, partition, root, instruments, fees, **kw):  # type: ignore[no-untyped-def]
        assert partition == "desarrollo"
        kw["reader"](root, "FUTURES", "XBTUSDTM", START, END)
        seen.append(kw["universe"])
        trade = SimpleNamespace(
            market="FUTURES",
            entry_minute=START,
            exit_minute=START + M,
            exit_reason=SimpleNamespace(value="stop"),
        )
        pieces = (
            SimpleNamespace(market="FUTURES", run=SimpleNamespace(trades=(trade,))),
            SimpleNamespace(market="SPOT", run=SimpleNamespace(trades=(trade,))),
            SimpleNamespace(market="FUTURES", run=None),
        )
        return [SimpleNamespace(family="tendencia", version="c+h", pieces=pieces)]

    monkeypatch.setattr(desarrollo, "evaluate", fake_evaluate)
    lector = Lector()
    found = desarrollo.futures_trades(
        [],
        "c",
        tmp_path,
        [],
        {},
        universe="u.json",
        evidence={},
        lector=lector,
        inner=_reader([START], {START: Presence.PRESENTE}),
    )
    assert seen == ["u.json"]
    assert [(t.market, t.exit_reason) for t in found[("tendencia", "c+h")]] == [("FUTURES", "stop")]
    assert lector.registro()["desarrollo"]["XBTUSDTM"]["minutos"] == 1
    monkeypatch.setattr(desarrollo, "evaluate", fake_evaluate)
    with pytest.raises(FueraDeVentana):
        desarrollo.futures_trades(
            [],
            "c",
            tmp_path,
            [],
            {},
            universe="u",
            evidence={},
            lector=Lector(),
            inner=_reader([END], {}),
        )
