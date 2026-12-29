"""The connection of Kraken with its translator, as the recorder uses it (02 §7.10.5, point 5)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from kbot.kraken.grabador import Corriente
from kbot.kraken.referencia import VelaRest
from kbot.kraken.traductor import Contrato, Salto
from kbot.kucoin.ws import ConnectionPacer
from tests.unit.kraken.kraken_falso import CANTIDAD, PRECIO, T0, Kraken, operacion
from tests.unit.kraken.plaza import S, libro

MS = timedelta(milliseconds=1)
BTC = Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)


class Prueba:
    """A stream with a clock of the test, and what it gives."""

    def __init__(self) -> None:
        self.at = T0
        self.mensajes: list[tuple[dict[str, Any], datetime]] = []
        self.estados: list[str] = []
        self.saltos: list[Salto] = []
        self.antes_del_salto: list[int] = []  # how many messages had been given at each jump
        self.pedidas: list[Any] = []
        self.repetidos: list[str] = []
        self.corriente = Corriente(
            [BTC],
            on_message=lambda message, at: self.mensajes.append((message, at)),
            on_state=lambda state, _at, _detail: self.estados.append(state),
            on_control=lambda _message, _at: None,
            on_jump=lambda salto, _at: self.salta(salto),
            pacer=ConnectionPacer(),
            clock=SimpleNamespace(now=lambda: self.at),
        )
        self.corre: Any = asyncio.Event.wait
        self.corriente._conexion = SimpleNamespace(  # type: ignore[assignment]
            run=lambda stop: self.corre(stop),
            cambia=self.pedidas.append,
            repite=self.repetidos.extend,
        )

    def salta(self, salto: Salto) -> None:
        self.saltos.append(salto)
        self.antes_del_salto.append(len(self.mensajes))

    def libros(self) -> list[tuple[str, datetime]]:
        return [(m["d"]["C"], at) for m, at in self.mensajes if m["T"] == "obu.FUTURES"]


def _con_libro() -> tuple[Prueba, Kraken]:
    p, book = Prueba(), libro("PF_XBTUSD", 10)
    p.corriente.recibe(book.snapshot(0), T0)
    p.at = T0 + 20 * MS
    p.corriente.recibe(book.cambia(20_000_000, True, 9_999, 77), p.at)
    return p, book


def test_a_book_held_back_goes_out_by_time_without_another_message() -> None:
    p, _ = _con_libro()
    assert len(p.libros()) == 1

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(p.corriente.run(stop))
        await asyncio.sleep(0.12)
        assert len(p.libros()) == 1  # its 100 ms, by its clock, have not ended
        p.at = T0 + 100 * MS
        await asyncio.sleep(0.12)
        assert [at for _, at in p.libros()] == [T0, T0 + 100 * MS]
        stop.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("fails", [True, False])
def test_half_a_stream_that_ends_by_itself_ends_it_all(fails: bool) -> None:
    async def scenario() -> None:
        p = Prueba()

        async def ends(_stop: asyncio.Event) -> None:
            if fails:
                raise OSError("of the test")

        p.corre = ends
        with pytest.raises(OSError if fails else RuntimeError):
            await asyncio.wait_for(p.corriente.run(asyncio.Event()), 1)
        assert len(asyncio.all_tasks()) == 1  # nothing goes on by itself

    asyncio.run(scenario())


def test_a_pulse_that_fails_ends_the_connection_too() -> None:
    async def scenario() -> None:
        p = Prueba()

        def broken(_now: datetime) -> None:
            raise ArithmeticError("of the test")

        p.corriente.pulso = broken  # type: ignore[method-assign]
        with pytest.raises(ArithmeticError):
            await asyncio.wait_for(p.corriente.run(asyncio.Event()), 1)
        assert len(asyncio.all_tasks()) == 1

    asyncio.run(scenario())


def test_after_a_disconnection_no_book_is_known() -> None:
    p, book = _con_libro()
    p.corriente.estado("disconnected", p.at, "ConnectionClosed")
    p.corriente.pulso(T0 + 500 * MS)
    assert len(p.libros()) == 1 and p.estados == ["disconnected"]
    p.corriente.recibe(book.snapshot(2 * S), T0 + 2_000 * MS)
    assert len(p.libros()) == 2


def test_a_broken_book_is_asked_for_again_and_told_as_invalid() -> None:
    p, book = _con_libro()
    p.corriente.pulso(T0 + 200 * MS)
    message = book.cambia(3 * S, True, 9_994, 5)
    message["data"][0]["checksum"] = "1"
    p.corriente.recibe(message, T0 + 3_000 * MS)
    assert p.repetidos == ["PF_XBTUSD"]
    assert p.corriente.anomalias == 1


def test_a_jump_is_told_before_the_trade_that_shows_it() -> None:
    p = Prueba()
    p.corriente.recibe(operacion(5, S, 10_000, 1), T0 + 1_040 * MS)
    known = len(p.mensajes)
    p.corriente.recibe(operacion(9, 70 * S, 10_000, 1), T0 + 70_040 * MS)
    told = [(s.symbol, s.perdidas, s.desde, s.hasta) for s in p.saltos]
    assert told == [("PFXBTUSD", 3, T0, T0 + timedelta(minutes=1))]
    assert p.antes_del_salto == [known] and len(p.mensajes) > known


def test_the_official_close_opens_the_candle_that_waits_for_it() -> None:
    p = Prueba()
    p.at = T0 + timedelta(seconds=75)
    p.corriente.recibe(operacion(5, 70 * S, 10_000, 1), p.at)
    price = Decimal(101)
    p.corriente.cierre(VelaRest(T0, price, price, price, price, Decimal(0)), "PFXBTUSD")
    candle, at = p.mensajes[-1]
    assert (candle["T"], Decimal(candle["d"]["o"]), at) == ("kline.FUTURES", price, p.at)


def test_a_change_of_contracts_reaches_the_translator_and_the_connection() -> None:
    p, _ = _con_libro()
    p.corriente.change([Contrato("PFETHUSD", 2, 1, True)])
    assert {(s.canal, s.nombre) for s in p.pedidas[0]} == {
        (canal, "PF_ETHUSD") for canal in ("trade", "ticker", "book")
    }
    p.corriente.recibe(operacion(5, S, 10_000, 1), T0 + 1_040 * MS)
    assert p.corriente.anomalias == 1  # of a contract that is not followed any more
