"""The quality rules of Kraken where the recorder's core, its feed and its contrast apply them
(02 §7.10.8, F5K1-03), and those of KuCoin as they were (KR11)."""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from kbot.ingest.alimentador import Alimentador
from kbot.ingest.alimento import Alimento, AlimentoError, Alta, Lote, Mark, Operacion, _canonica
from kbot.ingest.contraste import Resultado, Vela, contraste
from kbot.ingest.core import InstrumentSpec, RecorderCore
from kbot.kraken.traductor import Contrato, Salida, Traductor
from kbot.market.last_candles import CandleState, FlowMinute, Ohlcv, decide
from kbot.market.mark_candles import FlowState, MarkChannel
from kbot.market.reglas import KRAKEN, KUCOIN, Reglas
from tests.unit.ingest.messages import book
from tests.unit.kraken.kraken_falso import CANTIDAD, PRECIO, T0, Kraken, operacion
from tests.unit.sim.reglas import rechaza

MINUTO, SEGUNDO = timedelta(minutes=1), timedelta(seconds=1)
S = 10**9
NS0 = int((T0 - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()) * S


# --- the own candle against that of REST (KR6) ------------------------------------------------


def _ohlcv(**changes: str) -> Ohlcv:
    values = {"open": "100", "high": "101", "low": "99", "close": "100", "volume": "3"} | changes
    return Ohlcv(T0, *(D(v) for v in values.values()), D(300))


def _flujo(state: FlowState, trades: int = 2) -> FlowMinute:
    return FlowMinute("FUTURES", "PFXBTUSD", "trade", T0, state, trades, 0, 0)


@pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume"])
def test_in_s1_a_tenth_of_a_tick_is_a_disagreement_only_with_the_rule_of_kraken(field: str) -> None:
    rest = _ohlcv()
    own = replace(rest, **{field: getattr(rest, field) + D("0.01")})
    for exact, state in ((True, CandleState.DISCREPANTE), (False, CandleState.CERRADA_CRUZADA)):
        decision = decide(
            "FUTURES", "PFXBTUSD", _flujo(FlowState.S1), rest, own, D("0.1"), exact=exact
        )
        assert decision.state is state
        assert decision.differences == ((field,) if exact else ())


def test_the_turnover_does_not_decide() -> None:
    """Kraken does not give it: it is the own one in S1."""
    rest = _ohlcv()
    own = replace(rest, turnover=D(1))
    decision = decide("FUTURES", "PFXBTUSD", _flujo(FlowState.S1), rest, own, D("0.1"), exact=True)
    assert decision.state is CandleState.CERRADA_CRUZADA


def test_a_minute_without_trades_is_a_flat_candle_that_agrees() -> None:
    flat = replace(_ohlcv(high="100", low="100", volume="0"), turnover=D(0))
    decision = decide(
        "FUTURES", "PFXBTUSD", _flujo(FlowState.S1, 0), flat, None, D("0.1"), exact=True
    )
    assert decision.state is CandleState.CERRADA_CRUZADA


# --- the contrast of the feed -----------------------------------------------------------------


def _vela(o: str, h: str, low: str, c: str, v: str, anterior: str | None = "120") -> Vela:
    before = None if anterior is None else D(anterior)
    return Vela(
        "FUTURES", "PFXBTUSD", T0, T0 + 75 * SEGUNDO, D(o), D(h), D(low), D(c), D(v), before
    )


def _op(second: int, price: str, size: str = "1", sequence: int | None = None) -> Operacion:
    at = T0 + second * SEGUNDO
    number = second if sequence is None else sequence
    return Operacion(
        "FUTURES", "PFXBTUSD", str(NS0 + second * S), str(number), price, size, "buy", at
    )


CIEN = [(1, _op(10, "100", "2")), (1, _op(20, "100"))]


def test_a_candle_of_kraken_opens_at_the_close_before_and_counts_each_trade_once() -> None:
    """The trace of F5K1-06: a close of 120 and trades only at 100."""
    result = contraste(_vela("120", "120", "100", "100", "3"), CIEN, 1, KRAKEN)
    assert result == Resultado(2, D(120), D(120), D(100), D(100), D(3), ())
    assert contraste(_vela("120", "120", "100", "100", "6"), CIEN, 1, KRAKEN).motivos == (
        "volumen",
    )
    assert contraste(_vela("100", "100", "100", "100", "3"), CIEN, 1, KRAKEN).motivos == (
        "apertura",
        "maximo",
    )


def test_a_quiet_candle_of_kraken_is_flat_at_the_close_before() -> None:
    assert contraste(_vela("120", "120", "120", "120", "0"), [], 1, KRAKEN).motivos == ()
    moved = contraste(_vela("121", "121", "121", "121", "0"), [], 1, KRAKEN)
    assert moved == Resultado(
        0, None, None, None, None, D(0), ("apertura", "maximo", "minimo", "cierre")
    )
    lost = contraste(_vela("120", "120", "118", "119", "1"), [], 1, KRAKEN)
    assert lost.motivos == ("rest_sin_feed", "minimo", "cierre")


def test_without_the_close_before_nothing_is_compared() -> None:
    with rechaza("F5K1-03", ValueError, "without the close of the minute before"):
        contraste(_vela("120", "120", "100", "100", "3", anterior=None), CIEN, 1, KRAKEN)


def test_a_candle_of_kucoin_is_as_it_was() -> None:
    """KR11: twice each trade, the prices of its trades, and the close before does not count."""
    candle = _vela("100", "100", "100", "100", "6", anterior=None)
    assert contraste(candle, CIEN, 1).motivos == ()
    assert contraste(replace(candle, anterior=D(120)), CIEN, 1).motivos == ()
    quiet = _vela("121", "121", "121", "121", "0", anterior=None)
    assert contraste(quiet, [], 1) == Resultado(0, None, None, None, None, D(0), ())


# --- the channel of the mark ------------------------------------------------------------------


def _mark(second: int, value: str = "100") -> dict[str, object]:
    at = (NS0 + second * S) // 1_000_000
    return {"d": {"s": "PFXBTUSD", "ts": at, "mp": value}}


def test_the_mark_channel_of_kraken_never_is_s1() -> None:
    """Even with a value in each second: they are not all that the exchange has."""
    channel = MarkChannel("PFXBTUSD", started_at=T0)
    channel.connection_up(T0)
    for second in range(60):
        channel.on_message(_mark(second))
    channel.on_message(_mark(61))
    channel.on_message({"d": {"s": "PFETHUSD", "ts": 5, "mp": "1"}})
    first, second_, third = channel.close_until(T0 + 3 * MINUTO, timedelta(0))
    assert (first.flow_state, first.mark, first.index) == (FlowState.S2, None, None)
    assert second_.flow_state is FlowState.S2
    assert third.flow_state is FlowState.S3


def test_a_mark_that_is_no_price_does_not_prove_its_minute() -> None:
    channel = MarkChannel("PFXBTUSD", started_at=T0)
    channel.connection_up(T0)
    channel.on_message(_mark(5, "-1"))
    channel.on_message({"d": {"s": "PFXBTUSD", "ts": "5", "mp": "100"}})
    (minute,) = channel.close_until(T0 + MINUTO, timedelta(0))
    assert minute.flow_state is FlowState.S3
    assert minute.anomalies == 2


# --- a jump of the trades (KR5) ---------------------------------------------------------------


def _nucleo() -> RecorderCore:
    spec = InstrumentSpec("FUTURES", "PFXBTUSD", D("0.01"), D(1), False, "PFXBTUSD")
    core = RecorderCore([spec], started_at=T0, reglas=KRAKEN)
    core.on_state("FUTURES", "connected", T0, "")
    return core


def _estados(core: RecorderCore, minutes: int) -> list[FlowState]:
    end = T0 + minutes * MINUTO + 5 * SEGUNDO
    core.on_alive("FUTURES", end)
    out = core.tick(end)
    return [f.flow_state for f in out.flows if f.channel == "trade"]


def test_only_the_open_minutes_that_a_jump_touches_leave_s1() -> None:
    core = _nucleo()
    assert _estados(core, 2) == [FlowState.S1, FlowState.S1]
    at = T0 + 4 * MINUTO + 10 * SEGUNDO
    core.on_jump("FUTURES", "PFXBTUSD", T0 + MINUTO, T0 + 4 * MINUTO, at)
    core.on_jump("FUTURES", "PFETHUSD", T0, T0 + 9 * MINUTO, at)  # not of this recorder
    states = _estados(core, 6)
    assert [s is FlowState.S1 for s in states] == [False, False, False, True]


# --- the times and the batches ----------------------------------------------------------------


def test_a_mark_has_one_time_in_two_units() -> None:
    whole = Mark("PFXBTUSD", "1798365600001", "100", T0, hora_ns="1798365600001999999")
    assert whole.hora_ns == "1798365600001999999"
    for bad in ("1798365600002000000", "1798365600000999999", "x"):
        with rechaza("KR12", AlimentoError):
            Mark("PFXBTUSD", "1798365600001", "100", T0, hora_ns=bad)


def test_the_batch_of_a_mark_of_kucoin_has_the_hash_it_had() -> None:
    """KR11: the time in ns is of Kraken's; where there is none, the hash does not see it."""
    kucoin = _canonica(Mark("XBTUSDTM", "1798365600001", "100", T0))
    assert set(kucoin) == {f.name for f in fields(Mark)} - {"hora_ns"}
    kraken = _canonica(Mark("PFXBTUSD", "1798365600001", "100", T0, hora_ns="1798365600001000001"))
    assert kraken["hora_ns"] == "1798365600001000001"


def test_the_feed_of_each_exchange_has_its_connections() -> None:
    for reglas in (KUCOIN, KRAKEN):
        feeder = Alimentador(Alimento(T0, markets=reglas.mercados), reglas)
        feeder.frontera(T0 + SEGUNDO)
        assert set(feeder._up) == set(reglas.mercados)
    with rechaza("F5K1-03", ValueError, "unknown market"):
        RecorderCore(
            [InstrumentSpec("SPOT", "PFXBTUSD", D(1), D(1), False, None)],
            started_at=T0,
            reglas=KRAKEN,
        )


# --- the book the simulator executes with (KS4, 02 §7.12.5) -------------------------------------


def _con_los_dos_libros(reglas: Reglas, market: str, messages: list[dict[str, object]]) -> Lote:
    """A second of a contract recorded with both depths, and an interest in it."""
    key = (market, "PFXBTUSD")
    feeder = Alimentador(Alimento(T0, markets=reglas.mercados), reglas)
    feeder.universo([key], l50=[key])
    for of in reglas.mercados:
        feeder.estado(of, "connected", T0, "", T0)
    for message in messages:
        feeder.mensaje(market, message, T0 + SEGUNDO / 2)
    feeder.frontera(T0 + SEGUNDO)
    feeder.feed.interes([Alta(1, *key, T0 + SEGUNDO / 4)], [])
    lote = feeder.feed.lote()
    assert lote is not None and feeder.anomalias == 0
    return lote


def test_the_simulated_has_only_the_levels_the_checksum_vouches_for() -> None:
    """KS4: the recorder keeps the 50 levels, and nothing is executed with those past 10."""
    kraken = Kraken(100)
    for i in range(30):
        kraken.libro.bids[10_000 - i] = 5 + i
        kraken.libro.asks[10_001 + i] = 7 + i
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, True)])
    messages = translator.mensaje(kraken.snapshot(0), T0).mensajes
    assert [m["dp"] for m in messages] == ["5", "50"]
    lote = _con_los_dos_libros(KRAKEN, "FUTURES", messages)
    depths = [(b.depth, len(b.bids or ()), len(b.asks or ())) for b in lote.libros]
    promised = [r.l50 for r in lote.cobertura]
    assert depths == [(5, 5, 5)], f"KS4 | {depths}"
    assert promised == [False], f"KS4 | {promised}"


def test_kucoin_goes_on_with_its_book_of_fifty() -> None:
    messages = [book("FUTURES", "PFXBTUSD", 7, T0, depth) for depth in ("5", "50")]
    lote = _con_los_dos_libros(KUCOIN, "FUTURES", messages)
    assert [b.depth for b in lote.libros] == [5, 50]
    assert [r.l50 for r in lote.cobertura] == [True]


# --- the candle of the first trade (02 §7.10.4) -----------------------------------------------


def _velas(out: Salida) -> list[dict[str, str]]:
    return [m["d"] for m in out.mensajes if m["T"] == "kline.FUTURES"]


def _primera(second: int = 70) -> tuple[Traductor, Salida]:
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)])
    at = T0 + second * SEGUNDO
    return translator, translator.mensaje(operacion(5, second * S, 10_000, 10), at)


def test_the_first_candle_of_all_waits_for_the_official_close_before_it() -> None:
    translator, out = _primera()
    assert not _velas(out)
    at = T0 + 75 * SEGUNDO
    assert not _velas(translator.mensaje(operacion(6, 72 * S, 10_050, 20), at))
    assert not _velas(translator.cierre("PFXBTUSD", T0 - MINUTO, D("90")))
    assert not _velas(translator.cierre("PFETHUSD", T0, D("90")))
    (candle,) = _velas(translator.cierre("PFXBTUSD", T0, D("101.00")))
    values = {k: D(candle[k]) for k in "ohlcva"}
    assert values == {
        "o": D(101), "h": D(101), "l": D(100), "c": D("100.5"), "v": D(3), "a": D(301),
    }  # fmt: skip
    assert not _velas(translator.cierre("PFXBTUSD", T0, D("50")))  # it was open already
    (after,) = _velas(translator.mensaje(operacion(7, 80 * S, 10_010, 10), at))
    assert (D(after["o"]), D(after["v"])) == (D(101), D(4))


def test_an_official_close_known_before_the_first_trade_opens_its_candle() -> None:
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)])
    translator.cierre("PFXBTUSD", T0, D("101"))
    translator.cierre("PFXBTUSD", T0 - MINUTO, D("90"))  # an older one says nothing
    candles = _velas(translator.mensaje(operacion(5, 70 * S, 10_000, 10), T0 + 70 * SEGUNDO))
    assert [(D(c["o"]), D(c["h"])) for c in candles] == [(D(101), D(101))]


def test_an_official_close_opens_only_the_minute_after_its_own() -> None:
    """After a restart the close of a minute settled late may be older than trades that nobody
    received: the first candle waits for that of the minute just before it."""
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)])
    translator.cierre("PFXBTUSD", T0 - MINUTO, D("90"))
    out = translator.mensaje(operacion(5, 70 * S, 10_000, 10), T0 + 70 * SEGUNDO)
    assert not _velas(out)
    assert translator.esperan() == [("PFXBTUSD", T0)]
    (candle,) = _velas(translator.cierre("PFXBTUSD", T0, D("101")))
    assert D(candle["o"]) == D(101)
    assert translator.esperan() == []


def test_a_trade_received_says_the_close_and_not_the_official_candle() -> None:
    translator, _ = _primera()
    translator.cierre("PFXBTUSD", T0 + MINUTO, D("90"))
    (candle,) = _velas(translator.mensaje(operacion(6, 130 * S, 10_020, 10), T0 + 130 * SEGUNDO))
    assert D(candle["o"]) == D(100)


def test_the_first_trade_in_the_minute_of_the_official_close_gives_no_candle() -> None:
    """The official candle of its own minute came first: what it opened at is not known."""
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)])
    translator.cierre("PFXBTUSD", T0 + MINUTO, D("101"))
    out = translator.mensaje(operacion(5, 70 * S, 10_000, 10), T0 + 135 * SEGUNDO)
    assert not _velas(out)
