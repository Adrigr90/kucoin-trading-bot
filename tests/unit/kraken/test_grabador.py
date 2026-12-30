"""The recorder of Kraken with its rules, through simulated time and without a database
(02 §7.10.6 to §7.10.8)."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from structlog.testing import capture_logs

from kbot.ingest.service import Recorder
from kbot.ingest.sinks import MemorySink
from kbot.kraken import grabador, rest
from kbot.kraken.almacen import HORA, Distinta, Tasas
from kbot.kraken.grabador import GrabadorKraken
from kbot.kraken.referencia import VelaRest
from kbot.kraken.rest import Respuesta
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.market.last_candles import CandleState
from kbot.market.mark_candles import Evidence, FlowState
from kbot.market.reference import FundingRow
from tests.unit.kraken.bucle import corre_sin_reloj
from tests.unit.kraken.grabacion import CorrienteMuda, Grabacion
from tests.unit.kraken.kraken_falso import T0
from tests.unit.kraken.plaza import MINUTO, Plaza

BTC, ETH = "PF_XBTUSD", "PF_ETHUSD"


class Memoria(MemorySink):
    """The rates as ``AlmacenDB`` keeps them, over the universe written to this sink."""

    def __init__(self) -> None:
        super().__init__()
        self.miradas: list[datetime] = []  # when it was asked which hours have no rate

    def horas_sin_tasa(self, antes: datetime) -> dict[str, list[datetime]]:
        self.miradas.append(antes)
        times = sorted({e.evaluated_at for e in self.universe})
        missing: dict[str, set[datetime]] = {}
        for start, end in zip(times, [*times[1:], antes], strict=True):
            for e in self.universe:
                hour = start.replace(minute=0, second=0, microsecond=0)
                while e.evaluated_at == start and e.in_universe and hour < min(end, antes):
                    if hour not in self.tasas_guardadas(e.symbol, hour, hour + HORA):
                        missing.setdefault(e.symbol, set()).add(hour)
                    hour += HORA
        return {symbol: sorted(hours) for symbol, hours in missing.items()}

    def tasas_guardadas(self, symbol: str, desde: datetime, hasta: datetime) -> Tasas:
        return {
            r.funding_time: r.rate
            for r in self.funding
            if r.kind == "liquidado" and r.symbol == symbol and desde <= r.funding_time < hasta
        }

    def escribe_tasas(self, rows: Iterable[FundingRow]) -> list[Distinta]:
        different = []
        for row in rows:
            there = self.tasas_guardadas(row.symbol, row.funding_time, row.funding_time + HORA)
            if not there:
                self.funding.append(row)
            elif there[row.funding_time] != row.rate:
                different.append(
                    Distinta(row.symbol, row.funding_time, there[row.funding_time], row.rate)
                )
        return different


def corre(coroutine: Coroutine[Any, Any, None]) -> None:
    asyncio.run(coroutine)


@pytest.fixture(autouse=True)
def _sin_red(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grabador, "Corriente", CorrienteMuda)


def _nueva(names: list[str] | None = None, **options: Any) -> tuple[Grabacion, Plaza, Memoria]:
    plaza, sink = Plaza(names or [BTC, ETH], **options), Memoria()
    return Grabacion(plaza, sink), plaza, sink


def test_only_what_asks_the_exchange_is_replaced() -> None:
    """02 §7.10.8: the step, the days, the feed and the stops are those of KuCoin's recorder."""
    replaced = {name for name in vars(GrabadorKraken) if name in dir(Recorder)}
    assert {n for n in replaced if not n.startswith("__")} == {
        "reglas",
        "index_minutes",
        "_open_rest",
        "_close_rest",
        "_listings",
        "_evaluate",
        "_reference",
        "_open_own_candles",
        "_decide_candles",
        "_rebuild_chunk",
        "_funding",
        "_subscriptions",
        "_connect",
        "_start_fees",
        "_start_quiet",
    }


def test_ten_minutes_in_s1_are_those_of_kraken() -> None:
    async def scenario() -> None:
        run, plaza, sink = _nueva()
        await run.arranca()
        await run.avanza(T0 + 14 * MINUTO)
        await run.para()
        last = {(d.symbol, d.minute): d for d in sink.last_candles}
        own = {(c.series, c.symbol, c.open_time): c for c in sink.index_candles}
        for name, symbol in ((BTC, "PFXBTUSD"), (ETH, "PFETHUSD")):
            for k in range(1, 11):
                minute = T0 + k * MINUTO
                truth, decision = plaza.vela(name, minute), last[symbol, minute]
                assert decision.state is CandleState.CERRADA_CRUZADA, decision
                assert decision.flow_state is FlowState.S1
                assert decision.rest is not None
                assert (
                    decision.rest.open,
                    decision.rest.high,
                    decision.rest.low,
                    decision.rest.close,
                    decision.rest.volume,
                    decision.rest.turnover,
                ) == (
                    truth.open, truth.high, truth.low, truth.close, truth.volume, truth.turnover,
                )  # fmt: skip
                mark = own["mark", symbol, minute]
                values = [plaza.mark(name, k * 60 + s)[1] for s in range(60)]
                assert (mark.evidence, mark.samples) == (Evidence.SECONDS, 60)
                assert [mark.open * 100, mark.high * 100, mark.low * 100, mark.close * 100] == [
                    values[0], max(values), min(values), values[-1],
                ]  # fmt: skip
                index = own["index", symbol, minute]
                assert (index.evidence, index.samples) == (Evidence.CANDLE, None)
        assert run.corriente.anomalias == 0

    corre(scenario())


def _velas(sink: Memoria, symbol: str = "PFXBTUSD") -> dict[datetime, Any]:
    return {d.minute: d for d in sink.last_candles if d.symbol == symbol}


def _propias(sink: Memoria, serie: str, symbol: str = "PFXBTUSD") -> dict[datetime, Any]:
    return {c.open_time: c for c in sink.index_candles if (c.series, c.symbol) == (serie, symbol)}


def _liquidadas(sink: Memoria, symbol: str = "PFXBTUSD") -> dict[datetime, FundingRow]:
    rows = [r for r in sink.funding if r.kind == "liquidado" and r.symbol == symbol]
    assert len({r.funding_time for r in rows}) == len(rows)
    return {r.funding_time: r for r in rows}


# --- the last candle ------------------------------------------------------------------------


def test_a_lost_trade_seen_in_its_minute_takes_it_out_of_s1() -> None:
    """KR5. The minute 5 has three trades: without the second, the third says so."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        lost = plaza.operaciones(BTC, T0 + 5 * MINUTO)[1]
        run.perdidas.add(lost.trade_id)
        await run.arranca()
        await run.avanza(T0 + 8 * MINUTO)
        decision = _velas(sink)[T0 + 5 * MINUTO]
        assert decision.flow_state is not FlowState.S1
        assert decision.state is CandleState.CERRADA_REST
        truth = plaza.vela(BTC, T0 + 5 * MINUTO)
        assert (decision.rest.volume, decision.rest.turnover) == (truth.volume, truth.turnover)
        assert _velas(sink)[T0 + 4 * MINUTO].state is CandleState.CERRADA_CRUZADA

    corre(scenario())


def test_a_lost_trade_seen_too_late_leaves_its_minute_in_disagreement() -> None:
    """KR5 and KR6. The last trade of minute 5 is missed: the next one comes in minute 7, with
    the 5 already in S1. Its official candle has more volume, and its turnover is Kraken's."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        run.perdidas.add(plaza.operaciones(BTC, T0 + 5 * MINUTO)[-1].trade_id)
        await run.arranca()
        await run.avanza(T0 + 9 * MINUTO)
        decision = _velas(sink)[T0 + 5 * MINUTO]
        assert decision.flow_state is FlowState.S1
        assert decision.state is CandleState.DISCREPANTE
        assert "volume" in decision.differences
        assert decision.rest.turnover == plaza.vela(BTC, T0 + 5 * MINUTO).turnover

    corre(scenario())


def test_a_turnover_that_the_history_does_not_support_is_no_answer() -> None:
    """The history lacks a trade of the candle: the minute waits, and it is kept once it has it."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        lost = plaza.operaciones(BTC, T0 + 5 * MINUTO)[1]
        run.perdidas.add(lost.trade_id)
        plaza.sin_operacion.add(lost.trade_id)
        await run.arranca()
        with capture_logs() as logs:
            await run.avanza(T0 + 14 * MINUTO)  # more tries than an answer without the candle has
        assert T0 + 5 * MINUTO not in _velas(sink)
        assert [e for e in logs if e["event"] == "turnover_unknown"]
        assert T0 + 6 * MINUTO in _velas(sink)
        plaza.sin_operacion.clear()
        await run.avanza(T0 + 23 * MINUTO)
        kept = _velas(sink).get(T0 + 5 * MINUTO)
        assert kept is not None and kept.rest is not None
        assert kept.rest.turnover == plaza.vela(BTC, T0 + 5 * MINUTO).turnover

    corre(scenario())


def test_the_history_of_trades_is_read_page_by_page_and_only_its_whole_minutes_count() -> None:
    """An hour without a connection and without REST, with pages of ten trades and three pages in
    each question: the minutes come little by little, and each one with all of its trades."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        await run.arranca()
        await run.avanza(T0 + 3 * MINUTO)
        run.corta(plaza.ahora)
        plaza.falla = lambda _ruta, _symbol: True
        await run.avanza(T0 + HORA, paso=15)
        plaza.falla = lambda _ruta, _symbol: False
        plaza.pagina = 10
        run.conecta()
        await run.avanza(T0 + HORA + 16 * MINUTO, paso=15)
        some = [m for m in _velas(sink) if T0 + 3 * MINUTO <= m < T0 + HORA]
        assert 0 < len(some) < 57
        await run.avanza(T0 + 3 * HORA, paso=15)
        for k in range(1, 170):
            truth, kept = plaza.vela(BTC, T0 + k * MINUTO), _velas(sink)[T0 + k * MINUTO].rest
            assert (kept.volume, kept.turnover) == (truth.volume, truth.turnover), k

    corre(scenario())


def test_a_minute_cut_by_the_last_page_waits() -> None:
    """The third page ends between two trades of a minute whose first ones make, by chance, the
    volume of its candle: with what is known, that minute is not whole."""

    async def scenario() -> None:
        run, plaza, _ = _nueva([BTC], ahora=T0 + HORA)
        await run.arranca()
        plaza.pagina = 1
        minute = T0 + MINUTO
        first = plaza.operaciones(BTC, minute)[0]
        size = Decimal(first.pasos) / 10
        price = Decimal(1)
        candles = [
            VelaRest(m, price, price, price, price, volume)
            for m, volume in ((T0, plaza.vela(BTC, T0).volume), (minute, size))
        ]
        amounts: dict[datetime, Decimal] = {}
        await run.recorder._suma("PFXBTUSD", candles, amounts)
        assert amounts == {T0: plaza.vela(BTC, T0).turnover}

    corre(scenario())


def test_a_contract_without_trades_yet_opens_at_the_official_close() -> None:
    """The recorder begins in a minute without trades; the first one comes in the next, whose
    candle needs the close of before, and the official one gives it (02 §7.10.4)."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC], ahora=T0 + 2 * MINUTO + timedelta(seconds=1))
        await run.arranca()
        await run.avanza(T0 + 6 * MINUTO)
        decision = _velas(sink)[T0 + 3 * MINUTO]
        assert decision.flow_state is FlowState.S1
        assert decision.state is CandleState.CERRADA_CRUZADA, decision
        assert decision.ws.open == plaza.vela(BTC, T0 + 2 * MINUTO).close

    corre(scenario())


def test_after_a_restart_the_first_candle_of_a_contract_opens_at_the_official_close() -> None:
    """Nobody waits for the candle of the minute in which it started again, and the first trade
    comes in the next one: its open is asked for, once the candle before it is settled."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        await run.arranca()
        await run.avanza(T0 + 2 * MINUTO)
        await run.para()
        plaza.ahora = T0 + 2 * MINUTO + timedelta(seconds=50)
        again = Grabacion(plaza, sink)
        await again.arranca()
        asked = len(plaza.peticiones)
        await again.avanza(T0 + 3 * MINUTO + timedelta(seconds=10))
        assert "velas.trade" not in {ruta for ruta, _, _ in plaza.peticiones[asked:]}
        plaza.falla = lambda _ruta, _symbol: True
        await again.avanza(T0 + 3 * MINUTO + timedelta(seconds=30))
        plaza.falla = lambda _ruta, _symbol: False
        await again.avanza(T0 + 6 * MINUTO)
        decision = _velas(sink)[T0 + 3 * MINUTO]
        assert decision.state is CandleState.CERRADA_CRUZADA, decision
        assert decision.flow_state is FlowState.S1
        assert decision.ws.open == plaza.vela(BTC, T0 + 2 * MINUTO).close
        assert again.corriente.traductor.esperan() == []

    corre(scenario())


# --- the mark and the index -----------------------------------------------------------------


def test_a_minute_without_a_second_of_its_mark_has_no_mark_and_keeps_its_index() -> None:
    """KR7: nothing is invented. After three answers it is told, and nobody asks again."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        minute = T0 + 3 * MINUTO
        plaza.sin_mark.add((BTC, minute))
        await run.arranca()
        with capture_logs() as logs:
            await run.avanza(T0 + 8 * MINUTO)
            assert minute not in _propias(sink, "index")
            await run.avanza(T0 + 13 * MINUTO)
        assert minute not in _propias(sink, "mark")
        assert minute in _propias(sink, "index")
        assert [(e["mark"], e["index"]) for e in logs if e["event"] == "minute_without_candle"] == [
            (False, True)
        ]
        assert not sink.exhausted_index
        asked = len(plaza.peticiones)
        assert {T0 + k * MINUTO for k in (2, 4, 5)} <= set(_propias(sink, "mark"))
        await run.recorder._rebuild_index(plaza.ahora)
        assert len(plaza.peticiones) == asked or minute not in {
            t.rebuild.minute for t in run.recorder._index.values()
        }

    corre(scenario())


def test_a_minute_without_its_index_keeps_its_mark_and_says_so() -> None:
    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        minute = T0 + 3 * MINUTO
        plaza.sin_index.add((BTC, minute))
        await run.arranca()
        await run.avanza(T0 + 6 * MINUTO)
        assert minute in _propias(sink, "mark")
        assert minute not in _propias(sink, "index")
        await run.avanza(T0 + 13 * MINUTO)
        assert [(m.minute, tries) for m, tries in sink.exhausted_index] == [(minute, 3)]

    corre(scenario())


def test_kraken_without_rest_for_an_hour_loses_nothing() -> None:
    """What was not answered waits: it is not an attempt (02 §7.10.6)."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        await run.arranca()
        await run.avanza(T0 + 2 * MINUTO)
        plaza.falla = lambda _ruta, _symbol: True
        await run.avanza(T0 + HORA, paso=15)
        assert T0 + 30 * MINUTO not in _propias(sink, "mark")
        plaza.falla = lambda _ruta, _symbol: False
        await run.avanza(T0 + HORA + 30 * MINUTO, paso=15)
        wanted = {T0 + k * MINUTO for k in range(1, 80)}
        assert wanted <= set(_propias(sink, "mark"))
        assert wanted <= set(_propias(sink, "index"))
        assert wanted <= set(_velas(sink))
        assert not sink.exhausted_index

    corre(scenario())


# --- how long a step waits ------------------------------------------------------------------


def test_a_slow_kraken_never_holds_a_step_for_long() -> None:
    """9 s in each answer: a step waits 40 s at most, and what was left is asked later."""

    async def scenario() -> None:
        names = [BTC, ETH, *(f"PF_C{k}USD" for k in range(8))]
        run, plaza, sink = _nueva(names)
        await run.arranca()
        plaza.tarda = 9.0
        with capture_logs() as logs:
            for _ in range(24):
                before = plaza.gastado
                await run.avanza(plaza.ahora + timedelta(seconds=5))
                assert plaza.gastado - before <= 40
        told = [e for e in logs if e["event"] == "rest_left_for_later"]
        assert told and len(told) <= 24
        plaza.tarda = 0.0
        await run.avanza(T0 + 20 * MINUTO)
        for name in names:
            assert T0 + 2 * MINUTO in _velas(sink, name.replace("_", ""))

    corre_sin_reloj(scenario())


class Lenta:
    """A Kraken that takes the seconds it is told in each answer."""

    def __init__(self, *tarda: float) -> None:
        self.tarda = list(tarda)
        self.limitador = SimpleNamespace(blocked_until=float("-inf"))

    async def pide(self, ruta: str, **_: Any) -> Respuesta:
        await asyncio.sleep(self.tarda.pop(0))
        return Respuesta(ruta, "", {}, T0, "")


def _que_pide(rest: Any) -> GrabadorKraken:
    return GrabadorKraken(Memoria(), rest=rest, reloj=asyncio.get_running_loop().time)


def _esperado(recorder: GrabadorKraken) -> float:
    return sum(waited for _, waited in recorder._esperas)


@pytest.mark.parametrize("tope", [40.0, 20.0])
@pytest.mark.parametrize(
    ("falta", "tarda", "asked", "answered"),
    [
        (1.0, 9.0, True, False),  # the two of the review: 39 of 40 and 19 of 20
        (1.0, 1.25, True, False),
        (1.0, 0.75, True, True),
        (9.0, 9.25, True, False),
        (0.25, 9.0, True, False),
        (0.0, 0.25, False, False),  # nothing is left
        (-1.0, 0.25, False, False),
    ],
)
def test_what_is_left_of_the_minute_is_the_deadline_of_a_request(
    tope: float, falta: float, tarda: float, asked: bool, answered: bool
) -> None:
    """F5K1-11: it was looked at before asking, and the answer could take what it wanted."""

    async def scenario() -> None:
        kraken = Lenta(tarda, 0.5)
        recorder = _que_pide(kraken)
        recorder._esperas.append((0.0, tope - falta))
        try:
            answer = await recorder._pide("instruments", tope=tope)
        except TimeoutError as exc:
            raise AssertionError("a request that was cut stops the service") from exc
        assert (len(kraken.tarda) == 1, answer is not None) == (asked, answered)
        waited = min(tarda, falta) if asked else 0.0
        assert asyncio.get_running_loop().time() == waited
        assert _esperado(recorder) == tope - falta + waited
        await asyncio.sleep(60)  # and a minute later it is asked again, with its answer
        assert await recorder._pide("instruments", tope=tope) is not None

    corre_sin_reloj(scenario())


@pytest.mark.parametrize(("llena", "tarda"), [(True, 0.0), (False, 30.0)])
def test_the_deadline_has_the_wait_for_the_budget_and_for_the_answer(
    llena: bool, tarda: float
) -> None:
    """With the real client: the seconds of the limiter are waited too, and it is not sent."""
    sent: list[str] = []

    async def kraken(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        await asyncio.sleep(tarda)
        return httpx.Response(200, json={"result": "success"})

    async def scenario() -> None:
        clock = asyncio.get_running_loop().time
        budget = RestRateLimiter(pool_weight=1, window_seconds=30.0, share=1.0, clock=clock)
        with (
            patch.object(rest, "_transporte", lambda: httpx.MockTransport(kraken)),
            patch.object(rest, "limitador", lambda: budget),
        ):
            client = rest.Rest()
        if llena:
            await budget.acquire(1)
        recorder = _que_pide(client)
        recorder._esperas.append((0.0, 30.0))
        assert await recorder._pide("instruments") is None
        assert (clock(), _esperado(recorder), len(sent)) == (10.0, 40.0, 0 if llena else 1)
        await asyncio.sleep(60)
        assert budget.room() == 1.0  # what was cut does not keep the budget
        await client.aclose()

    corre_sin_reloj(scenario())


def test_the_start_waits_for_what_it_needs() -> None:
    """Nothing is recorded yet: what it asks has no deadline, and does not count afterwards."""

    async def scenario() -> None:
        recorder = _que_pide(Lenta(100.0, 39.0))
        assert await recorder._pide("instruments", intentos=4) is not None
        assert _esperado(recorder) == 0
        assert await recorder._pide("instruments") is not None
        assert _esperado(recorder) == 39

    corre_sin_reloj(scenario())


@settings(max_examples=150, deadline=None)
@given(
    st.lists(
        st.tuples(st.integers(0, 30), st.sampled_from([40.0, 20.0]), st.integers(0, 60)),
        min_size=1,
        max_size=25,
    )
)
def test_no_minute_waits_more_than_its_limit(asked: list[tuple[int, float, int]]) -> None:
    """Whatever is asked and whenever: the waits of any 60 s, added one by one, and those of the
    60 s that end with a request of the history."""

    async def scenario() -> None:
        clock = asyncio.get_running_loop().time
        recorder = _que_pide(Lenta(*(float(takes) for _, _, takes in asked)))
        waits: list[tuple[float, float]] = []

        def waited(since: float) -> float:
            return sum(max(0.0, min(b, since + 60) - max(a, since)) for a, b in waits)

        for pause, tope, _ in asked:
            await asyncio.sleep(pause)
            began = clock()
            await recorder._pide("instruments", tope=tope)
            if clock() > began:
                waits.append((began, clock()))
                assert waited(clock() - 60) <= tope
        assert all(waited(edge) <= 40 for a, b in waits for edge in (a, b, a - 60, b - 60))

    corre_sin_reloj(scenario())


def test_nothing_is_asked_while_kraken_is_left_alone() -> None:
    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        await run.arranca()
        await run.avanza(T0 + 2 * MINUTO)
        plaza.limitador.blocked_until = 300.0
        asked = len(plaza.peticiones)
        await run.avanza(T0 + 5 * MINUTO - timedelta(seconds=5))
        assert len(plaza.peticiones) == asked
        await run.avanza(T0 + 12 * MINUTO)
        assert {T0 + k * MINUTO for k in range(1, 8)} <= set(_velas(sink))

    corre(scenario())


# --- the funding ----------------------------------------------------------------------------


def test_the_rate_of_an_hour_is_written_30_seconds_after_it_begins() -> None:
    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC], ahora=T0 + 55 * MINUTO)
        await run.arranca()
        await run.avanza(T0 + 57 * MINUTO)
        assert set(_liquidadas(sink)) == {T0}
        hour = T0 + HORA
        await run.avanza(hour + timedelta(seconds=25))
        assert set(_liquidadas(sink)) == {T0}
        await run.avanza(hour + timedelta(seconds=30))
        row = _liquidadas(sink)[hour]
        assert (row.rate, row.origen, row.granularity_ms) == (
            plaza.tasa(BTC, hour),
            "vigente",
            3_600_000,
        )
        await run.avanza(hour + 6 * MINUTO)
        predicted = [r for r in sink.funding if r.kind == "previsto"]
        assert [r.funding_time for r in predicted] == [hour, hour + HORA]
        assert [r.rate for r in predicted] == [
            plaza.tasa(BTC, hour), plaza.tasa(BTC, hour + HORA),
        ]  # fmt: skip
        assert all(r.observed_at < r.funding_time and r.origen is None for r in predicted)
        await run.avanza(hour + 31 * MINUTO, paso=15)
        assert len([r for r in sink.funding if r.kind == "previsto"]) == 4

    corre(scenario())


def test_the_prediction_of_a_contract_does_not_wait_for_that_of_the_others() -> None:
    """At the start some tickers come some seconds after the first ones (seen live)."""

    async def scenario() -> None:
        run, _, sink = _nueva([BTC, ETH])
        await run.arranca()
        translator = run.corriente.traductor
        rates = translator.tasas
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(translator, "tasas", lambda: [t for t in rates() if "XBT" in t.symbol])
            await run.avanza(T0 + MINUTO)
        predicted = [r.symbol for r in sink.funding if r.kind == "previsto"]
        assert predicted == ["PFXBTUSD"]
        await run.avanza(T0 + 2 * MINUTO)
        predicted = [r.symbol for r in sink.funding if r.kind == "previsto"]
        assert predicted == ["PFXBTUSD", "PFETHUSD"]

    corre(scenario())


def test_the_rate_of_an_hour_waits_for_the_ticker_that_says_it() -> None:
    """Without a ticker of the new hour nothing is written: the old one is of another hour."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC], ahora=T0 + 55 * MINUTO)
        await run.arranca()
        await run.avanza(T0 + 58 * MINUTO)
        run.corta(plaza.ahora)
        await run.avanza(T0 + HORA + 10 * MINUTO, paso=15)
        assert set(_liquidadas(sink)) == {T0}
        run.conecta()
        await run.avanza(T0 + HORA + 11 * MINUTO)
        assert _liquidadas(sink)[T0 + HORA].origen == "vigente"

    corre(scenario())


def test_the_hours_without_a_rate_are_looked_for_after_each_reconnection() -> None:
    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC], ahora=T0 + 10 * MINUTO)
        await run.arranca()
        await run.avanza(T0 + 12 * MINUTO)
        sink.miradas.clear()
        await run.avanza(T0 + 14 * MINUTO)
        assert sink.miradas == []
        run.corta(plaza.ahora)
        run.conecta()
        await run.avanza(T0 + 16 * MINUTO)
        assert sink.miradas == [T0]

    corre(scenario())


def test_the_hours_of_a_stop_come_from_the_history() -> None:
    """F5K1-05: five hours stopped. The current one is of the ticker; the others, of the history,
    except one that it did not give yet, which is asked for again every ten minutes."""

    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC, ETH])
        await run.arranca()
        await run.avanza(T0 + 2 * MINUTO)
        await run.para()
        plaza.ahora = T0 + 5 * HORA + 10 * MINUTO
        plaza.sin_tasa.add((BTC, T0 + 3 * HORA))
        plaza.peticiones.clear()
        again = Grabacion(plaza, sink)
        await again.arranca()
        await again.avanza(plaza.ahora + 2 * MINUTO)
        kept = _liquidadas(sink)
        assert {h: r.origen for h, r in kept.items()} == {
            T0: "vigente",
            T0 + HORA: "historia",
            T0 + 2 * HORA: "historia",
            T0 + 4 * HORA: "historia",
            T0 + 5 * HORA: "vigente",
        }
        assert len(_liquidadas(sink, "PFETHUSD")) == 6
        assert all(r.rate == plaza.tasa(BTC, h) for h, r in kept.items())
        asked = [p["symbol"] for ruta, _, p in plaza.peticiones if ruta == "funding"]
        assert sorted(asked) == [ETH, BTC]
        plaza.sin_tasa.clear()
        await again.avanza(plaza.ahora + 9 * MINUTO)
        late = _liquidadas(sink).get(T0 + 3 * HORA)
        assert late is not None and late.origen == "historia"
        assert not again.recorder._historia

    corre(scenario())


def test_a_contract_comes_in_with_the_rates_of_the_days_before() -> None:
    """02 §7.12.6: each hour of the two days before, once, known when it was written. The ones that
    the history lacks are not asked for again, and neither is a contract that was already in."""

    async def scenario() -> None:
        _, plaza, sink = _nueva([BTC, ETH])
        plaza.volumen = {BTC: 100, ETH: 0}
        days = [T0 + HORA * k for k in range(-48, 0)]
        plaza.sin_tasa |= {(BTC, days[0]), (BTC, days[1])}  # it did not exist yet
        run = Grabacion(plaza, sink, previos=2)
        await run.arranca()
        await run.avanza(T0 + 3 * MINUTO)
        kept = _liquidadas(sink)
        assert {h: r.origen for h, r in kept.items()} == {
            T0: "vigente",
            **dict.fromkeys(days[2:], "historia"),
        }
        assert all(r.rate == plaza.tasa(BTC, h) for h, r in kept.items())
        assert not _liquidadas(sink, "PFETHUSD"), "it is not in the universe"
        plaza.peticiones.clear()
        await run.avanza(T0 + HORA + 3 * MINUTO)
        assert "funding" not in {ruta for ruta, _, _ in plaza.peticiones}
        assert not run.recorder._historia

    corre(scenario())


def test_the_history_waits_for_the_requests_of_the_minute() -> None:
    async def scenario() -> None:
        run, plaza, sink = _nueva([BTC])
        await run.arranca()
        await run.para()
        plaza.ahora = T0 + 3 * HORA + MINUTO
        again = Grabacion(plaza, sink)
        plaza.peticiones.clear()
        plaza.limitador.room = lambda: 2.0
        await again.arranca()
        await again.avanza(plaza.ahora + 3 * MINUTO)
        assert "funding" not in {ruta for ruta, _, _ in plaza.peticiones}
        plaza.limitador.room = lambda: 3.0
        await again.avanza(plaza.ahora + MINUTO)
        assert len(_liquidadas(sink)) == 4

    corre(scenario())


def test_a_rate_kept_with_another_value_is_told_and_never_changed() -> None:
    """The hours of yesterday are compared with the history once a day."""

    async def scenario() -> None:
        start = T0.replace(hour=22)
        run, plaza, sink = _nueva([BTC], ahora=start)
        await run.arranca()
        await run.avanza(start + MINUTO)
        await run.para()
        wrong = _liquidadas(sink)[start]
        sink.funding[sink.funding.index(wrong)] = replace(wrong, rate=Decimal(7))
        plaza.ahora = start + 3 * HORA
        plaza.sin_tasa.add((BTC, start))
        again = Grabacion(plaza, sink)
        await again.arranca()
        with capture_logs() as logs:
            await again.avanza(plaza.ahora + MINUTO)
        assert [e["hour"] for e in logs if e["event"] == "funding_not_in_history"] == [
            start.isoformat()
        ]
        plaza.sin_tasa.clear()
        third = Grabacion(plaza, sink)
        await third.arranca()
        with capture_logs() as logs:
            await third.avanza(plaza.ahora + MINUTO)
        assert [(e["stored"], e["given"]) for e in logs if e["event"] == "funding_differs"] == [
            ("7", str(plaza.tasa(BTC, start)))
        ]
        assert _liquidadas(sink)[start].rate == 7
        plaza.peticiones.clear()
        await third.avanza(plaza.ahora + 20 * MINUTO)
        assert "funding" not in {ruta for ruta, _, _ in plaza.peticiones}

    corre(scenario())


# --- the universe ---------------------------------------------------------------------------


def test_the_contracts_that_cannot_be_in_are_out_and_an_unknown_category_is_told() -> None:
    """KR10."""

    async def scenario() -> None:
        names = [BTC, "PF_GOLDUSD", "PF_NEWUSD", "PF_GBUSD", ETH]
        run, plaza, sink = _nueva(names)
        plaza.filas = {
            "PF_GOLDUSD": {"category": "Commodities"},
            "PF_NEWUSD": {"category": "Quantum"},
            "PF_GBUSD": {"platformsPermitted": ["gb"]},
            ETH: {"marginSchedules": {}},
        }
        with capture_logs() as logs:
            await run.arranca()
        assert run.simbolos == ["PFXBTUSD", "PFETHUSD"]
        told = {e["event"]: e for e in logs}
        assert told["category_unknown"]["contracts"] == ["PFNEWUSD"]
        assert told["without_margin_tiers"]["symbol"] == "PFETHUSD"
        assert set(sink.risk_tiers) == {"PFXBTUSD"}
        assert [t.max_risk_limit for t in sink.risk_tiers["PFXBTUSD"]] == [
            Decimal(500_000),
            Decimal("Infinity"),
        ]

    corre(scenario())


def test_a_contract_that_enters_at_midnight_is_recorded_from_then_on() -> None:
    async def scenario() -> None:
        midnight = T0.replace(hour=0) + timedelta(days=1)
        names = [BTC, *(f"PF_C{k}USD" for k in range(19)), ETH]
        run, plaza, sink = _nueva(names, ahora=midnight - 3 * MINUTO)
        plaza.volumen = {ETH: 1}
        await run.arranca()
        assert "PFETHUSD" not in run.simbolos and len(run.simbolos) == 20
        plaza.volumen = {ETH: 10**9, "PF_C18USD": 1}
        await run.avanza(midnight + 6 * MINUTO)
        assert "PFETHUSD" in run.simbolos and "PFC18USD" not in run.simbolos
        assert _velas(sink, "PFETHUSD")[midnight + 2 * MINUTO].state is CandleState.CERRADA_CRUZADA
        assert midnight + 2 * MINUTO in _propias(sink, "mark", "PFETHUSD")
        assert set(_liquidadas(sink, "PFETHUSD")) == {midnight}
        assert midnight not in _liquidadas(sink, "PFC18USD")
        assert run.corriente.anomalias == 0

    corre(scenario())


def test_without_the_listings_it_does_not_start() -> None:
    async def scenario() -> None:
        run, plaza, _ = _nueva([BTC])
        plaza.falla = lambda ruta, _symbol: ruta == "tickers"
        with pytest.raises(RuntimeError, match="kraken listings"):
            await run.arranca()

    corre(scenario())
