"""The development candles of Kraken (02 §7.12.6), without a network: what is asked for, what is
kept of each answer, and that the engine's reader reads it as it reads KuCoin's."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from kbot.backtest.reader import read_minutes
from kbot.history.coverage import Presence, Window
from kbot.history.download import Instrument
from kbot.history.store import read_candles
from kbot.kraken import historia
from kbot.kraken import rest as modulo
from kbot.kraken.historia import VENTANA, Historia, baja
from kbot.kucoin.ratelimit import RestRateLimiter

DAY = datetime(2025, 3, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
NOW = datetime(2026, 12, 30, tzinfo=UTC)
SECOND = int(DAY.timestamp())


class Kraken:
    """Its charts: a candle for each minute since a contract opened."""

    def __init__(self, opened: datetime = DAY) -> None:
        self.opened = int(opened.timestamp())
        self.asked: list[tuple[str, int, int]] = []
        self.broken = 0  # answers that contradict themselves, before the good ones

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/instruments"):
            return httpx.Response(200, text='{"result": "success", "instruments": []}')
        if path.endswith("/tickers"):
            return httpx.Response(200, text='{"result": "success", "tickers": []}')
        serie, name = path.split("/")[4:6]
        first, last = (int(request.url.params[k]) for k in ("from", "to"))
        self.asked.append((f"{serie} {name}", first, last))
        close = "101.123456789" if serie == "mark" else "101.5"
        low = "100"
        if self.broken:
            self.broken, low = self.broken - 1, "103"
        rows = [
            f'{{"time": {s * 1000}, "open": "101", "high": "102", "low": "{low}",'
            f' "close": "{close}", "volume": {0 if serie == "mark" else 0.3}}}'
            for s in range(max(first, self.opened), last + 60, 60)
        ]
        return httpx.Response(200, text=f'{{"candles": [{", ".join(rows)}], "more_candles": true}}')


def played(kraken: Kraken, root: Path, *what: str, window: Window | None = None) -> int:
    budget = RestRateLimiter(pool_weight=10**6, window_seconds=1.0, share=1.0)
    with (
        patch.object(modulo, "_transporte", lambda: httpx.MockTransport(kraken)),
        patch.object(modulo, "limitador", lambda: budget),
        patch.object(historia, "RETRY_SECONDS", 0.0),
        patch.object(historia, "VENTANA", window or Window(DAY, DAY + timedelta(days=2))),
    ):
        return asyncio.run(baja(root, what, 20))


def test_each_day_is_asked_once_and_read_as_any_other(tmp_path: Path) -> None:
    kraken = Kraken(opened=DAY + timedelta(hours=7))
    assert played(kraken, tmp_path, "PFXBTUSD") == 0
    days = [(SECOND + d * 86_400, SECOND + d * 86_400 + 86_340) for d in (0, 1)]
    want = [(f"{serie} PF_XBTUSD", *day) for serie in ("trade", "mark") for day in days]
    assert kraken.asked == want
    for serie, close, volume in (("last", 101.5, 0.3), ("mark", 101.123456789, 0.0)):
        got = read_minutes(tmp_path / serie, "FUTURES", "PFXBTUSD", DAY, DAY + timedelta(days=2))
        assert len(got.minutes) == 2 * 1440 - 7 * 60
        assert got.states[DAY] is Presence.AUSENTE, "before it opened"
        candle = got.minutes[0].candle
        said = (candle.open_time, float(candle.close), float(candle.volume))
        assert said == (DAY + timedelta(hours=7), close, volume)
    assert played(kraken, tmp_path, "PFXBTUSD") == 0
    assert kraken.asked == want, "a closed day is not asked for again"


def test_an_answer_that_contradicts_itself_is_asked_for_again(tmp_path: Path) -> None:
    kraken = Kraken()
    kraken.broken = 2
    window = Window(DAY, DAY + timedelta(days=1))
    with patch.object(historia, "SERIES", {"last": "velas.trade"}):
        assert played(kraken, tmp_path, "PFXBTUSD", window=window) == 0
        assert len(kraken.asked) == 3
        kraken.broken = 3
        assert played(kraken, tmp_path, "PFETHUSD", window=window) == 1, "its day is still open"
    got = read_minutes(tmp_path / "last", "FUTURES", "PFETHUSD", window.start, window.end)
    assert not got.minutes and set(got.states.values()) == {Presence.NO_DESCARGADO}


def test_a_candle_that_was_not_asked_for_is_not_kept(tmp_path: Path) -> None:
    async def go() -> list[datetime]:
        budget = RestRateLimiter(pool_weight=10**6, window_seconds=1.0, share=1.0)
        with patch.object(modulo, "limitador", lambda: budget):
            async with modulo.Rest() as rest:
                history = Historia(rest, tmp_path, "last")
                got = await history._fetch(Instrument("FUTURES", "PFXBTUSD"), DAY, DAY + MINUTE)
                return [c.open_time for c in got or []]

    def more(_request: httpx.Request) -> httpx.Response:
        row = '{{"time": {}, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 2}}'
        rows = [row.format((SECOND + 60 * i) * 1000) for i in range(-1, 4)]
        return httpx.Response(200, text=f'{{"candles": [{", ".join(rows)}]}}')

    with patch.object(modulo, "_transporte", lambda: httpx.MockTransport(more)):
        assert asyncio.run(go()) == [DAY, DAY + MINUTE]


def test_the_window_is_the_development_and_what_chose_them_is_kept(tmp_path: Path) -> None:
    start, end = datetime(2024, 11, 19, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
    assert (VENTANA.start, VENTANA.end) == (start, end)
    assert played(Kraken(), tmp_path) == 0
    kept = sorted((tmp_path / "contratos").glob("*.json"))
    assert [p.name.split("_")[0] for p in kept] == ["instruments", "tickers"]
    for path in kept:
        assert json.loads(path.read_text())["result"] == "success"
        said = path.with_suffix(".sha256").read_text().strip()
        assert said == hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_turnover_is_only_an_approximation(tmp_path: Path) -> None:
    played(Kraken(), tmp_path, "PFXBTUSD", window=Window(DAY, DAY + timedelta(days=1)))
    (first, *_) = read_candles(tmp_path / "last", "FUTURES", "PFXBTUSD", DAY.date())
    assert (first.volume, first.turnover) == (D("0.3"), D("30.45"))


@pytest.mark.parametrize("name", ["XBTUSDTM", "PF_XBTUSD"])
def test_a_contract_that_is_not_of_kraken_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        played(Kraken(), tmp_path, name)
