"""Kraken's messages in the form of the recorder's core (02 §7.10.4 and §7.10.5)."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zlib import crc32

import pytest

from kbot.kraken.libro import LibroError, LibroLocal, texto
from kbot.kraken.traductor import (
    Contrato,
    MensajeError,
    Salida,
    Tasa,
    Traductor,
    a_ns,
    lee,
    nombre,
    simbolo,
)
from kbot.market.last_candles import WsCandles
from tests.unit.kraken.kraken_falso import CANTIDAD, PRECIO, T0, Kraken, operacion

CAPTURA = Path(__file__).parents[2] / "fixtures" / "kraken" / "uws_2026-12-27.jsonl.gz"
MS = timedelta(milliseconds=1)
S = 10**9
MINUTO = 60 * S
BASE_NS = int((T0 - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()) * S


def _traductor(l50: bool = True) -> Traductor:
    return Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, l50)])


def _kraken(profundidad: int = 100, niveles: int = 12) -> Kraken:
    kraken = Kraken(profundidad)
    for i in range(niveles):
        kraken.libro.bids[10_000 - i] = 5 + i
        kraken.libro.asks[10_001 + i] = 7 + i
    return kraken


def _obus(salida: Salida, depth: int = 5) -> list[dict[str, Any]]:
    return [m for m in salida.mensajes if m["T"] == "obu.FUTURES" and m["dp"] == str(depth)]


# --- names, times and numbers -----------------------------------------------------------------


def test_the_symbols_go_and_come_back() -> None:
    for name in ("PF_XBTUSD", "PF_1INCHUSD", "PF_" + "A" * 18):
        ours = simbolo(name)
        assert ours is not None and "_" not in ours
        assert nombre(ours) == name


@pytest.mark.parametrize(
    "name", ["PF_币USD", "PF_", "PI_XBTUSD", "PF_xbtusd", "PF_" + "A" * 19, "PF_A_B"]
)
def test_a_name_that_cannot_be_kept_has_no_symbol(name: str) -> None:
    assert simbolo(name) is None


@pytest.mark.parametrize("symbol", ["XBTUSD", "PF", "PF_XBTUSD", "PFxbt", ""])
def test_what_is_not_our_symbol_has_no_name(symbol: str) -> None:
    with pytest.raises(ValueError, match="perpetual"):
        nombre(symbol)


def test_an_instant_is_exact_to_the_nanosecond() -> None:
    assert a_ns("1970-01-01T00:00:01Z") == S
    assert a_ns("1970-01-01T00:00:00.5Z") == S // 2
    assert a_ns("2026-12-27T01:57:00.001841183Z") == 1_798_336_620_001_841_183


@pytest.mark.parametrize(
    "value",
    [None, 5, "", "2026-12-27", "2026-12-27T01:57:00", "2026-13-27T01:57:00Z",
     "2026-12-27T01:57:00.0000000001Z", "1969-12-31T23:59:59Z", "٢026-12-27T01:57:00Z"],
)  # fmt: skip
def test_what_is_not_an_instant_is_refused(value: object) -> None:
    with pytest.raises(MensajeError):
        a_ns(value)


def test_a_number_is_never_a_float_nor_an_exponent() -> None:
    message = lee('{"price": 0.10000000000000000555, "qty": 1e-7, "n": 12345678901234567890}')
    assert message == {
        "price": "0.10000000000000000555",
        "qty": "1e-7",
        "n": "12345678901234567890",
    }
    assert texto(message["qty"]) == "0.0000001"
    for wrong in (0.1, 1, None):
        with pytest.raises(LibroError):
            texto(wrong)


# --- the book ---------------------------------------------------------------------------------


def test_a_snapshot_gives_the_book_of_each_depth() -> None:
    kraken, translator = _kraken(), _traductor()
    out = translator.mensaje(kraken.snapshot(0), T0)
    assert [m["dp"] for m in out.mensajes] == ["5", "50"]
    five, fifty = out.mensajes
    assert (five["d"]["b"], five["d"]["a"]) == kraken.libro.mejores(5)
    assert (fifty["d"]["b"], fifty["d"]["a"]) == kraken.libro.mejores(50)
    assert five["P"] == five["d"]["M"] == BASE_NS and five["d"]["s"] == "PFXBTUSD"
    assert fifty["d"]["C"] == five["d"]["C"] + 1  # C only grows


def test_only_the_depth_of_the_contract_is_given() -> None:
    out = _traductor(l50=False).mensaje(_kraken(10).snapshot(0), T0)
    assert [m["dp"] for m in out.mensajes] == ["5"]


def test_a_book_waits_for_its_turn_and_then_goes_with_the_last_change() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(0), T0)
    for i in range(1, 4):
        change = kraken.cambia(i * 10**7, True, 10_000, 50 + i)
        assert translator.mensaje(change, T0 + 10 * i * MS).mensajes == []
    assert translator.pendientes(T0 + 99 * MS).mensajes == []
    given = _obus(translator.pendientes(T0 + 100 * MS))
    assert [m["d"]["b"][0] for m in given] == [["100.00", "5.3"]]
    assert given[0]["P"] == BASE_NS + 3 * 10**7
    assert translator.pendientes(T0 + 300 * MS).mensajes == []  # nothing is left


def test_the_book_at_the_end_of_a_second_goes_before_the_next_one_starts() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(S - 3 * 10**7), T0)
    translator.mensaje(kraken.cambia(S - 1, True, 10_000, 77), T0 + 10 * MS)
    out = translator.mensaje(kraken.cambia(S, True, 10_000, 88), T0 + 20 * MS)
    given = _obus(out)
    assert [(m["P"] - BASE_NS, m["d"]["b"][0][1]) for m in given] == [(S - 1, "7.7")]
    late = _obus(translator.pendientes(T0 + 200 * MS))
    assert [(m["P"] - BASE_NS, m["d"]["b"][0][1]) for m in late] == [(S, "8.8")]


def test_the_change_of_second_is_the_only_exception_to_the_pace() -> None:
    """F5K1-02: A at :10.950, B at :10.990 and C at :11.010, each received 5 ms after."""
    kraken, translator = _kraken(), _traductor()

    def at(ms: int) -> datetime:
        return T0 + ms * MS

    a = translator.mensaje(kraken.snapshot(10_950 * 10**6), at(10_955))
    b = translator.mensaje(kraken.cambia(10_990 * 10**6, True, 10_000, 77), at(10_995))
    c = translator.mensaje(kraken.cambia(11_010 * 10**6, True, 10_000, 88), at(11_015))
    sizes = [[m["d"]["b"][0][1] for m in _obus(out)] for out in (a, b, c)]
    assert sizes == [["0.5"], [], ["7.7"]]  # B goes when C comes: until then nobody had it
    assert _obus(translator.pendientes(at(11_114))) == []
    last = _obus(translator.pendientes(at(11_115)))  # at 100 ms exactly
    assert [(m["P"] - BASE_NS, m["d"]["b"][0][1]) for m in last] == [(11_010 * 10**6, "8.8")]
    assert translator.pendientes(at(12_000)).mensajes == []


def test_a_change_with_the_time_of_the_last_one_is_of_its_second() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(S - 2), T0)
    for size in (77, 88):  # the same time twice, in the last instant of the second
        out = translator.mensaje(kraken.cambia(S - 1, True, 10_000, size), T0 + MS)
        assert out.mensajes == []
    out = translator.mensaje(kraken.cambia(S, True, 10_000, 99), T0 + 2 * MS)
    assert [m["d"]["b"][0][1] for m in _obus(out)] == ["8.8"]


def test_a_change_whose_time_goes_back_is_applied_and_counted() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(2 * S + 5), T0)
    out = translator.mensaje(kraken.cambia(S, True, 10_000, 77), T0 + 200 * MS)
    (book,) = _obus(out)
    assert (book["P"] - BASE_NS, book["d"]["b"][0][1]) == (2 * S + 5, "7.7")  # P does not go back
    assert out.retrocesos == 1 and out.anomalias == [] and out.repetir == []
    total = Salida()
    total.suma(out)
    assert total == out
    # and it does not open the second it is of again
    assert translator.mensaje(kraken.cambia(2 * S, True, 10_000, 88), T0 + 210 * MS).mensajes == []


def test_a_new_snapshot_does_not_drop_the_end_of_the_second() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(S - 2), T0)
    translator.mensaje(kraken.cambia(S - 1, True, 10_000, 77), T0 + MS)
    out = translator.mensaje(kraken.snapshot(S + 1), T0 + 2 * MS)
    assert [m["d"]["b"][0][1] for m in _obus(out)] == ["7.7"]


def test_a_change_lost_beyond_the_checksum_is_not_seen() -> None:
    """F5K1-01: what the checksum does not cover, SK1. Written so that nobody takes the book of
    50 levels for a checked one."""
    kraken, translator = _kraken(niveles=30), _traductor()
    translator.mensaje(kraken.snapshot(0), T0)
    kraken.cambia(1, True, 9_981, 999)  # level 20, lost
    out = translator.mensaje(kraken.cambia(2, True, 10_000, 77), T0 + 200 * MS)
    (book,) = _obus(out, 50)
    true = kraken.libro.mejores(50)[0]
    assert out.anomalias == [] and book["d"]["b"] is not None
    assert book["d"]["b"][:10] == true[:10] and book["d"]["b"][19] != true[19]
    translator.mensaje(kraken.cambia(3, True, 9_981, 24), T0 + 400 * MS)  # and it comes back
    assert translator.pendientes(T0 + S * MS).anomalias == []


def test_a_change_beyond_the_levels_given_gives_no_book() -> None:
    kraken, translator = _kraken(), _traductor(l50=False)
    translator.mensaje(kraken.snapshot(0), T0)
    out = translator.mensaje(kraken.cambia(1, True, 9_990, 99), T0 + 200 * MS)
    out.suma(translator.pendientes(T0 + 400 * MS))
    assert out.mensajes == []


def test_a_wrong_checksum_gives_an_invalid_book_and_asks_for_it_again() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(0), T0)
    kraken.cambia(1, True, 10_000, 1)  # it never arrives
    out = translator.mensaje(kraken.cambia(2, False, 10_001, 9), T0 + 200 * MS)
    assert [(m["dp"], m["d"]["b"], m["d"]["a"]) for m in out.mensajes] == [
        ("5", None, None),
        ("50", None, None),
    ]
    assert out.repetir == ["PF_XBTUSD"] and "checksum" in out.anomalias[0]
    # nothing is known until its new snapshot
    ignored = translator.mensaje(kraken.cambia(3, False, 10_001, 8), T0 + 400 * MS)
    assert ignored == Salida()
    again = translator.mensaje(kraken.snapshot(4), T0 + 600 * MS)
    assert _obus(again)[0]["d"]["b"] == kraken.libro.mejores(5)[0]


def test_the_checksum_is_checked_also_when_the_book_goes_by_its_turn() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(0), T0)
    kraken.cambia(1, True, 10_000, 1)
    assert translator.mensaje(kraken.cambia(2, False, 10_001, 9), T0 + MS) == Salida()
    out = translator.pendientes(T0 + 100 * MS)
    assert out.repetir == ["PF_XBTUSD"] and [m["d"]["b"] for m in out.mensajes] == [None, None]


@pytest.mark.parametrize(
    "spoil",
    [
        {"timestamp": None},
        {"checksum": "-1"},
        {"checksum": None},
        {"bids": None},
        {"bids": [["1", "2"]]},
        {"bids": [{"price": "x", "qty": "1"}]},
        {"bids": [{"price": "NaN", "qty": "1"}]},
        {"bids": [{"price": "0", "qty": "1"}]},
        {"bids": [{"price": "1", "qty": "-1"}]},
        {"asks": [{"price": "100.005", "qty": "1"}]},  # more decimals than the contract has
    ],
)
def test_a_change_that_cannot_be_applied_throws_the_book_away(spoil: dict[str, Any]) -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(0), T0)
    message = kraken.cambia(1, True, 10_000, 1)
    message["data"][0] |= spoil
    out = translator.mensaje(message, T0 + 200 * MS)
    assert out.repetir == ["PF_XBTUSD"] and len(out.anomalias) == 1
    assert [m["d"]["b"] for m in out.mensajes] == [None, None]


def test_a_level_that_fell_out_never_comes_back_stale() -> None:
    kraken, translator = _kraken(10, niveles=10), _traductor(l50=False)
    translator.mensaje(kraken.snapshot(0), T0)
    translator.mensaje(kraken.cambia(1, True, 10_000 + 0, 60), T0 + 200 * MS)
    kraken.libro.asks = {p + 5: q for p, q in kraken.libro.asks.items()}
    translator = _traductor(l50=False)
    translator.mensaje(kraken.snapshot(2), T0 + 400 * MS)
    translator.mensaje(kraken.cambia(3, True, 10_001, 9), T0 + 600 * MS)  # 9,991 falls out
    kraken.cambia(4, True, 9_991, 0)  # and goes: nobody is told
    out = translator.mensaje(kraken.cambia(5, True, 10_001, 0), T0 + 800 * MS)
    assert out.anomalias == []
    assert _obus(out)[0]["d"]["b"] == kraken.libro.mejores(5)[0]


def test_a_new_connection_starts_every_book_again() -> None:
    kraken, translator = _kraken(), _traductor()
    first = translator.mensaje(kraken.snapshot(5), T0)
    translator.conexion()
    assert translator.mensaje(kraken.cambia(6, True, 10_000, 1), T0 + 200 * MS) == Salida()
    second = translator.mensaje(kraken.snapshot(4), T0 + 400 * MS)  # an older time
    assert _obus(second)[0]["P"] == _obus(first)[0]["P"]  # P never goes back
    assert _obus(second)[0]["d"]["C"] > _obus(first, 50)[0]["d"]["C"]


@pytest.mark.parametrize(
    ("price", "size"), [("100.50", "2.0"), ("100.5", "2"), ("100.500", "2.00"), ("1.005e+2", "2")]
)
def test_the_checksum_is_of_the_number_and_not_of_how_it_is_written(price: str, size: str) -> None:
    book = LibroLocal(10, PRECIO, CANTIDAD)
    book.aplica([{"price": price, "qty": size}], [{"price": "100.51", "qty": "0.3"}])
    assert book.suma() == crc32(b"10051" + b"3" + b"10050" + b"20")


def test_a_book_needs_the_levels_of_its_checksum() -> None:
    with pytest.raises(ValueError, match="ten levels"):
        LibroLocal(9, 1, 1)


# --- the trades, and the candle of the minute ---------------------------------------------------


def _velas(out: Salida) -> list[dict[str, Any]]:
    return [m["d"] for m in out.mensajes if m["T"] == "kline.FUTURES"]


def test_a_trade_keeps_its_number_its_time_and_its_text() -> None:
    out = _traductor().mensaje(operacion(9, 5, 10_050, 12, "sell"), T0)
    assert out.mensajes == [
        {
            "T": "trade.FUTURES",
            "d": {
                "s": "PFXBTUSD",
                "M": BASE_NS + 5,
                "E": 9,
                "p": "100.50",
                "q": "1.2",
                "S": "sell",
            },
        }
    ]


def test_the_candle_opens_at_the_close_of_the_minute_before() -> None:
    translator = _traductor()
    assert _velas(translator.mensaje(operacion(1, 0, 10_000, 10), T0)) == []  # nothing before
    # two minutes without trades change nothing: the close is the last price
    translator.mensaje(operacion(2, 3 * MINUTO, 10_100, 10), T0)
    out = translator.mensaje(operacion(3, 3 * MINUTO + 1, 10_050, 20), T0)
    start = BASE_NS // S + 180
    assert _velas(out) == [
        {"s": "PFXBTUSD", "O": start, "C": start + 60, "o": "100.00", "h": "101.00",
         "l": "100.00", "c": "100.50", "v": "3.0", "a": "302.000"}
    ]  # fmt: skip


@pytest.mark.parametrize("later", [0, 1, 999, -5_000])
def test_the_candle_with_every_trade_is_the_one_that_is_kept(later: int) -> None:
    """Two trades of the same time, or closer than what the database keeps, or whose times go
    back: the core and the database keep the candle of the latest time."""
    translator, kept = _traductor(), WsCandles()
    at = MINUTO + 10 * S
    given = []
    for number, ns in enumerate((0, at, at + later, at + 2 * later), start=1):
        given += translator.mensaje(operacion(number, ns, 10_000 + number, 10), T0).mensajes
    candles = [m for m in given if m["T"] == "kline.FUTURES"]
    assert all(kept.add(m) for m in candles)
    times = [m["P"] // 1000 for m in candles]
    assert times == sorted(set(times)) and times[-1] <= (BASE_NS + at) // 1000 + 2
    minute = T0 + timedelta(minutes=1)
    last = kept.pop(minute)
    assert last is not None and (last.volume, last.close) == (3, Decimal("100.04"))


def test_a_lost_trade_is_seen_and_its_minute_has_no_candle() -> None:
    translator = _traductor()
    translator.mensaje(operacion(1, 0, 10_000, 10), T0)
    translator.mensaje(operacion(2, MINUTO, 10_000, 10), T0)
    out = translator.mensaje(operacion(5, 3 * MINUTO, 10_000, 10), T0)
    assert len(out.saltos) == 1
    (hole,) = out.saltos
    assert (hole.desde, hole.hasta) == (T0 + timedelta(minutes=1), T0 + timedelta(minutes=3))
    assert hole.perdidas == 2 and hole.symbol == "PFXBTUSD"
    assert _velas(out) == []
    assert _velas(translator.mensaje(operacion(6, 3 * MINUTO + 1, 10_000, 10), T0)) == []
    # the next minute is whole again
    assert len(_velas(translator.mensaje(operacion(7, 4 * MINUTO, 10_000, 10), T0))) == 1


def test_a_trade_sent_again_counts_once() -> None:
    translator = _traductor()
    translator.mensaje(operacion(1, 0, 10_000, 10), T0)
    assert translator.mensaje(operacion(1, 0, 10_000, 10), T0) == Salida()
    changed = translator.mensaje(operacion(1, 0, 10_000, 11), T0)
    assert changed.mensajes == [] and len(changed.anomalias) == 1
    older = translator.mensaje(operacion(0, 0, 10_000, 10), T0)
    assert older.mensajes == [] and len(older.anomalias) == 1


def test_a_malformed_trade_is_a_malformed_trade_for_the_core() -> None:
    message = operacion(1, 0, 10_000, 10)
    message["data"][0]["side"] = "hold"
    out = _traductor().mensaje(message, T0)
    assert out.mensajes == [{"T": "trade.FUTURES", "d": {"s": "PFXBTUSD"}}]
    assert len(out.anomalias) == 1


# --- the marks, and what is not followed --------------------------------------------------------


def test_the_mark_goes_with_its_time_and_without_an_index() -> None:
    row = {"symbol": "PF_XBTUSD", "timestamp": "2026-12-27T10:00:01.000062536Z", "mark": "9.10"}
    out = _traductor().mensaje({"channel": "ticker", "type": "update", "data": [row]}, T0)
    ns = BASE_NS + S + 62_536
    data = {"s": "PFXBTUSD", "ts": ns // 10**6, "ns": ns, "mp": "9.10"}
    assert out.mensajes == [{"T": "mark-price", "d": data}]


def _ticker(**fields: Any) -> dict[str, Any]:
    row = {"symbol": "PF_XBTUSD", "timestamp": "2026-12-27T10:00:00Z", "mark": "100.0"} | fields
    return {"channel": "ticker", "type": "update", "data": [row]}


def test_the_funding_goes_with_the_hour_in_which_it_rules() -> None:
    translator = _traductor()
    assert translator.tasas() == []
    rate = {
        "relative_funding_rate": "-3.718766666667e-06",
        "relative_funding_rate_prediction": "4.9e-06",
        "next_funding_rate_time": "2026-12-27T11:00:00.000000000Z",
    }
    assert translator.mensaje(_ticker(**rate), T0 + MS).anomalias == []
    first = Tasa("PFXBTUSD", T0, "-0.000003718766666667", "0.0000049", T0 + MS)
    assert translator.tasas() == [first]
    # a message without it, and another connection, leave it: it says its own hour
    translator.mensaje(_ticker(), T0 + 2 * MS)
    translator.conexion()
    assert translator.tasas() == [first]
    later = rate | {"next_funding_rate_time": "2026-12-27T12:00:00Z", "relative_funding_rate": "0"}
    later["relative_funding_rate_prediction"] = None
    translator.mensaje(_ticker(**later), T0 + 3 * MS)
    hour = T0 + timedelta(hours=1)
    assert translator.tasas() == [Tasa("PFXBTUSD", hour, "0", None, T0 + 3 * MS)]
    translator.contratos([])
    assert translator.tasas() == []


@pytest.mark.parametrize(
    "wrong",
    [
        {"next_funding_rate_time": "2026-12-27T11:30:00Z"},
        {"next_funding_rate_time": "soon"},
        {"relative_funding_rate": "NaN"},
        {"relative_funding_rate_prediction": "x"},
    ],
)
def test_a_funding_that_cannot_be_read_is_an_anomaly_and_not_a_rate(wrong: dict[str, str]) -> None:
    rate = {"relative_funding_rate": "0.1", "next_funding_rate_time": "2026-12-27T11:00:00Z"}
    translator = _traductor()
    out = translator.mensaje(_ticker(**(rate | wrong)), T0)
    assert len(out.anomalias) == 1 and translator.tasas() == []
    assert len(out.mensajes) == 1, "its mark goes all the same"


@pytest.mark.parametrize("value", ["NaN", "Infinity", "null", "true", '"abc"'])
def test_a_mark_that_is_no_number_is_an_anomaly(value: str) -> None:
    row = '{"symbol":"PF_XBTUSD","timestamp":"2026-12-27T10:00:01Z","mark":' + value + "}"
    out = _traductor().mensaje(lee('{"channel":"ticker","type":"update","data":[' + row + "]}"), T0)
    assert out.mensajes == [] and len(out.anomalias) == 1


def test_what_is_not_followed_is_counted_and_nothing_else() -> None:
    translator = _traductor()
    other = operacion(1, 0, 1, 1, nombre="PF_ETHUSD")
    for message in (other, {"channel": "level3", "data": []}, {"channel": "book"}, {}):
        out = translator.mensaje(message, T0)
        assert out.mensajes == [] and len(out.anomalias) == 1


def test_a_change_of_contracts_keeps_those_that_stay() -> None:
    kraken, translator = _kraken(), _traductor()
    translator.mensaje(kraken.snapshot(0), T0)
    translator.mensaje(operacion(1, 0, 10_000, 10), T0)
    same = Contrato("PFXBTUSD", PRECIO, CANTIDAD, True)
    translator.contratos([same, Contrato("PFETHUSD", 1, 1, False)])
    out = translator.mensaje(kraken.cambia(1, True, 10_000, 1), T0 + 200 * MS)
    assert _obus(out)[0]["d"]["b"][0] == ["100.00", "0.1"]
    # with another depth the book starts again, and the trades go on by their number
    translator.contratos([Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)])
    assert translator.mensaje(kraken.cambia(2, True, 10_000, 2), T0 + 400 * MS) == Salida()
    assert len(translator.mensaje(operacion(3, 1, 10_000, 10), T0).saltos) == 1
    # one that leaves is not followed any more
    translator.contratos([])
    assert translator.mensaje(operacion(4, 1, 10_000, 10), T0).mensajes == []


# --- what Kraken really sent --------------------------------------------------------------------


def test_the_real_capture_goes_through_whole() -> None:
    with gzip.open(CAPTURA, "rt", encoding="utf-8") as file:
        head, *lines = [json.loads(line) for line in file]
    translator = Traductor(Contrato(*fields) for fields in head["contratos"])
    given: dict[str, int] = {}
    holes: list[list[Any]] = []
    candles: dict[tuple[str, int], dict[str, Any]] = {}
    for at, raw in lines:
        now = datetime.fromtimestamp(at, UTC)
        out = translator.mensaje(lee(raw), now)
        out.suma(translator.pendientes(now))
        assert (out.anomalias, out.repetir) == ([], [])
        holes += [
            [h.symbol, h.desde.isoformat(), h.hasta.isoformat(), h.perdidas] for h in out.saltos
        ]
        for message in out.mensajes:
            topic = message["T"] + message.get("dp", "")
            given[topic] = given.get(topic, 0) + 1
            if topic.startswith("kline"):
                candles[message["d"]["s"], message["d"]["O"]] = message["d"]
    assert given == head["esperado"]
    assert holes == head["saltos"]  # one of each contract: it is two captures, ten minutes apart
    assert len(head["velas_rest"]) == head["velas_comparadas"] > 5
    for symbol, start, *rest in head["velas_rest"]:  # what Kraken's REST says of those minutes
        candle = candles[symbol, start]
        assert [Decimal(candle[key]) for key in ("o", "h", "l", "c", "v")] == [*map(Decimal, rest)]
