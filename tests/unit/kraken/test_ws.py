"""Kraken's public connection against a local server that speaks its protocol (02 §7.10.8).

The server answers as the real one did on 27 December 2026: a ``status`` first, each
subscription confirmed by its ``req_id`` with its snapshot before the answer, a heartbeat, and
``pong`` to each ``ping``."""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from typing import Any
from unittest.mock import patch

import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response

from kbot.kraken import ws as modulo
from kbot.kraken.traductor import Contrato
from kbot.kraken.ws import (
    ENDPOINT,
    REPETIR_S,
    Conexion,
    Suscripcion,
    comprueba,
    suscripciones,
)
from kbot.kucoin.ws import ConnectionPacer, ForbiddenMessage

XBT, ETH = Contrato("PFXBTUSD", 0, 4, True), Contrato("PFETHUSD", 1, 3, False)
LIBRO = Suscripcion("book", "PF_XBTUSD", 100)


# --- what may go out (KR1) --------------------------------------------------------------------


def _pide(**changes: Any) -> dict[str, Any]:
    params = {"channel": "book", "asset_class": "derivatives", "symbol": ["PF_XBTUSD"]}
    return {"method": "subscribe", "req_id": 1, "params": params | {"depth": 100} | changes}


def test_what_the_recorder_asks_for_goes() -> None:
    for s in suscripciones([XBT, ETH]):
        for method in ("subscribe", "unsubscribe"):
            comprueba(s.mensaje(method, 7))
    comprueba({"method": "ping", "req_id": 1})


@pytest.mark.parametrize(
    "message",
    [
        {},
        {"method": "ping"},
        {"method": "ping", "req_id": True},
        {"method": "ping", "req_id": 0},
        {"method": "ping", "req_id": "1"},
        {"method": "ping", "req_id": 1, "token": "x"},
        {"method": "add_order", "req_id": 1, "params": {}},
        {"method": "subscribe", "req_id": 1},
        {"method": "subscribe", "req_id": 1, "params": None},
        _pide() | {"token": "x"},
        _pide(**{"token": "x"}),
        _pide(channel="executions"),
        *(  # with the fields of a channel that has no depth
            {
                "method": "subscribe",
                "req_id": 1,
                "params": {"channel": c, "asset_class": "derivatives", "symbol": ["PF_XBTUSD"]},
            }
            for c in ("executions", "balances", "level3", "instrument")
        ),
        _pide(channel="balances"),
        _pide(channel="level3"),
        _pide(channel="instrument"),
        _pide(channel=["book"]),
        _pide(asset_class="spot"),
        _pide(depth=1000),
        _pide(depth="100"),
        _pide(depth=True),
        _pide(channel="trade"),  # with a depth
        _pide(symbol="PF_XBTUSD"),
        _pide(symbol=[]),
        _pide(symbol=["PF_XBTUSD", "PF_ETHUSD"]),
        _pide(symbol=["*"]),
        _pide(symbol=["BTC/USD"]),
        _pide(symbol=[1]),
        _pide(snapshot=True),
    ],
)
def test_nothing_else_goes(message: dict[str, Any]) -> None:
    with pytest.raises(ForbiddenMessage):
        comprueba(message)


def test_the_first_ones_are_the_trades_and_each_contract_has_one_book() -> None:
    asked = suscripciones([XBT, ETH])
    assert [s.canal for s in asked] == ["trade"] * 2 + ["ticker"] * 2 + ["book"] * 2
    assert [s.profundidad for s in asked[4:]] == [100, 10]
    twice = [LIBRO, Suscripcion("book", "PF_XBTUSD", 10)]
    for wrong in ([], twice, [Suscripcion("trade", "BTC/USD")]):
        with pytest.raises((ValueError, ForbiddenMessage)):
            _conexion(wrong)


# --- the connection ---------------------------------------------------------------------------


@dataclass
class Servidor:
    pongs: bool = True
    latidos: bool = True
    rechaza: str | None = None  # the channel whose subscriptions it refuses
    calla: str | None = None  # the channel whose subscriptions it does not answer
    niega: int = 0  # handshakes refused before the first one accepted
    desvia: tuple[int, str] | None = None  # the first handshake: a redirect, and where
    corta_en: int = 0  # it closes the first connection after so many messages
    extra: list[str] = field(default_factory=list)  # sent after the status
    saludos: int = 0
    rutas: list[str] = field(default_factory=list)  # of each handshake
    recibido: list[list[dict[str, Any]]] = field(default_factory=list)

    def acepta(self, connection: ServerConnection, request: Request) -> Response | None:
        self.saludos += 1
        self.rutas.append(request.path)
        if self.desvia is not None and self.saludos == 1:
            status, where = self.desvia
            answer = connection.respond(HTTPStatus(status), "elsewhere\n")
            answer.headers["Location"] = where
            return answer
        if self.saludos <= self.niega:
            return connection.respond(HTTPStatus.BAD_REQUEST, "refused\n")
        return None

    async def atiende(self, connection: ServerConnection) -> None:
        inbox: list[dict[str, Any]] = []
        self.recibido.append(inbox)
        await connection.send('{"channel":"status","type":"update","data":[]}')
        for raw in self.extra:
            await connection.send(raw)
        beats = asyncio.create_task(self._late(connection)) if self.latidos else None
        try:
            async for raw in connection:
                message = json.loads(raw)
                inbox.append(message)
                if self.corta_en and len(self.recibido) == 1 and len(inbox) >= self.corta_en:
                    await connection.close()
                    return
                await self._contesta(connection, message)
        finally:
            if beats is not None:
                beats.cancel()

    async def _contesta(self, connection: ServerConnection, message: dict[str, Any]) -> None:
        method, req_id = message["method"], message["req_id"]
        if method == "ping":
            if self.pongs:
                await connection.send(json.dumps({"method": "pong", "req_id": req_id}))
            return
        channel, (name,) = message["params"]["channel"], message["params"]["symbol"]
        if channel == self.calla:
            return
        answer = {"method": method, "req_id": req_id, "success": channel != self.rechaza}
        if method == "subscribe" and channel == "book" and answer["success"]:
            row = {"symbol": name, "bids": [{"price": 0.10, "qty": 1e-7}], "asks": []}
            data = {"channel": "book", "type": "snapshot", "data": [row]}
            await connection.send(json.dumps(data))
        await connection.send(json.dumps(answer))

    async def _late(self, connection: ServerConnection) -> None:
        while True:
            await asyncio.sleep(0.05)
            await connection.send('{"channel":"heartbeat"}')


@dataclass
class Visto:
    mensajes: list[dict[str, Any]] = field(default_factory=list)
    estados: list[tuple[str, datetime, str]] = field(default_factory=list)
    control: list[tuple[dict[str, Any], datetime]] = field(default_factory=list)
    destinos: list[str] = field(default_factory=list)

    @property
    def nombres(self) -> list[str]:
        return [state for state, _, _ in self.estados]


def _conexion(pedidas: Any, visto: Visto | None = None, **options: Any) -> Conexion:
    seen = visto or Visto()
    given: dict[str, Any] = {
        "on_message": lambda m, _at: seen.mensajes.append(m),
        "on_state": lambda *state: seen.estados.append(state),
        "on_control": lambda m, at: seen.control.append((m, at)),
        "pacer": ConnectionPacer(min_interval=0.0),
    }
    quick = {"respuesta": 0.6, "reconexion": 0.05, "max_reconexion": 0.1, "ping": 0.1}
    return Conexion(pedidas, **(given | quick | {"pong": 0.6, "silencio": 2.0} | options))


def corre(
    server: Servidor,
    until: Callable[[Visto], bool],
    act: Callable[[Conexion, Visto], None] = lambda _c, _v: None,
    pedidas: Any = None,
    **options: Any,
) -> Visto:
    """The connection against the server until ``until``; ``act`` is called once connected."""
    seen = Visto()
    abre = modulo._open_connection  # as it is, only to another address

    async def go() -> None:
        async with serve(
            server.atiende, "127.0.0.1", 0, process_request=server.acepta
        ) as ws_server:
            port = ws_server.sockets[0].getsockname()[1]

            def local(url: str, **kwargs: Any) -> Any:
                seen.destinos.append(url)
                return abre(f"ws://127.0.0.1:{port}/v2/public", **kwargs)

            with patch.object(modulo, "_open_connection", local):
                stop = asyncio.Event()
                asked = suscripciones([XBT, ETH]) if pedidas is None else pedidas
                stream = _conexion(asked, seen, **options)
                task = asyncio.create_task(stream.run(stop))
                acted = False
                async with asyncio.timeout(8):
                    while not until(seen) or not acted:
                        if task.done():
                            break
                        if not acted and ("connected" in seen.nombres or until(seen)):
                            act(stream, seen)
                            acted = True
                        await asyncio.sleep(0.01)
                stop.set()
                await asyncio.wait_for(task, 3)

    try:
        asyncio.run(go())
    except TimeoutError:
        raise AssertionError(f"it never came: {seen.estados}") from None
    return seen


def _enviados(server: Servidor, session: int = 0) -> list[tuple[str, str, str]]:
    return [
        (m["method"], m["params"]["channel"], m["params"]["symbol"][0])
        for m in (server.recibido[session] if len(server.recibido) > session else [])
        if m["method"] != "ping"
    ]


def _pings(server: Servidor) -> int:
    return sum(m["method"] == "ping" for inbox in server.recibido for m in inbox)


def test_it_asks_receives_and_keeps_alive() -> None:
    server = Servidor()
    seen = corre(server, lambda _v: _pings(server) >= 3)
    assert seen.destinos == [ENDPOINT] == ["wss://uws.kraken.com/v2/public"]
    assert seen.nombres == ["connected"], "one connection, said once"
    expected = [("subscribe", s.canal, s.nombre) for s in suscripciones([XBT, ETH])]
    assert _enviados(server) == expected
    ids = [m["req_id"] for m in server.recibido[0]]
    assert len(set(ids)) == len(ids)
    level = seen.mensajes[0]["data"][0]["bids"][0]
    assert level == {"price": "0.1", "qty": "1e-07"}, "the numbers stay as their text"


def test_it_is_connected_only_with_every_answer() -> None:
    server = Servidor(calla="book")
    seen = corre(server, lambda v: "disconnected" in v.nombres)
    assert "connected" not in seen.nombres
    assert "no answer to" in seen.estados[0][2]


@pytest.mark.parametrize(
    ("server", "options", "why"),
    [
        (Servidor(rechaza="ticker"), {}, "refused"),
        (Servidor(pongs=False), {}, "no pong"),
        (Servidor(latidos=False), {"silencio": 0.3, "ping": 9.0}, "nothing received"),
        (Servidor(extra=["{"]), {}, "invalid JSON"),
        (Servidor(extra=["[1]"]), {}, "JSON objects"),
        (
            Servidor(extra=['{"method":"subscribe","success":true,"req_id":99}']),
            {},
            "nothing asked",
        ),
        (Servidor(corta_en=2), {}, "ConnectionClosed"),
        (Servidor(niega=1), {}, "HTTP 400"),
    ],
    ids=["refused", "pong", "silence", "json", "list", "answer", "closed", "handshake"],
)
def test_every_failure_is_a_disconnection_and_it_tries_again(
    server: Servidor, options: dict[str, Any], why: str
) -> None:
    seen = corre(server, lambda v: "disconnected" in v.nombres and server.saludos >= 2, **options)
    detail = next(d for state, _, d in seen.estados if state == "disconnected")
    assert why in detail
    assert len(seen.destinos) >= 2


@pytest.mark.parametrize("status", [300, 301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "where",
    [
        "ws://127.0.0.1:{puerto}/v2/public",
        "ws://localhost:{puerto}/otra",
        "/privada",
        "//localhost",
    ],
    ids=["port", "host", "path", "scheme-less"],
)
def test_a_redirect_is_not_followed(status: int, where: str) -> None:
    """Nothing is opened where it says: it is one more failure, and the address is the same."""
    intentos = 0

    def cuenta(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal intentos
        intentos += 1
        writer.close()

    async def go() -> tuple[Servidor, list[str]]:
        async with await asyncio.start_server(cuenta, "127.0.0.1", 0) as otra:
            puerto = otra.sockets[0].getsockname()[1]
            server = Servidor(desvia=(status, where.format(puerto=puerto)))
            seen = await asyncio.to_thread(corre, server, lambda v: "connected" in v.nombres)
            return server, [d for state, _, d in seen.estados if state == "disconnected"]

    server, details = asyncio.run(go())
    assert intentos == 0
    assert server.rutas == ["/v2/public"] * 2  # refused, and its normal start
    assert [f"HTTP {status}" in d for d in details] == [True]


def test_no_proxy_of_the_environment_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "WSS_PROXY", "WS_PROXY", "SOCKS_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    server = Servidor()
    seen = corre(server, lambda v: "connected" in v.nombres)
    assert "disconnected" not in seen.nombres and server.saludos == 1


def test_it_is_down_since_its_last_proof_of_life() -> None:
    server = Servidor(latidos=False)
    seen = corre(server, lambda v: "disconnected" in v.nombres, silencio=0.5, ping=9.0)
    down = next(at for state, at, _ in seen.estados if state == "disconnected")
    assert down == max(at for _, at in seen.control if at <= down)


def test_an_error_of_a_handler_ends_the_stream() -> None:
    class Rota(Exception):
        pass

    def handler(_m: Any, _at: Any) -> None:
        raise Rota

    server = Servidor()
    with pytest.raises(Rota):
        corre(server, lambda _v: False, on_message=handler)


def test_a_channel_not_asked_for_is_said_and_goes_nowhere() -> None:
    server = Servidor(extra=['{"channel":"ohlc","data":[]}', '{"x":1}'])
    seen = corre(server, lambda v: v.nombres.count("unexpected_message") == 2)
    assert all(m["channel"] == "book" for m in seen.mensajes)
    assert "disconnected" not in seen.nombres


def test_a_change_takes_away_first_and_is_said_once() -> None:
    server = Servidor()
    sol = Contrato("PFSOLUSD", 2, 2, False)
    seen = corre(
        server,
        lambda v: "subscribed" in v.nombres,
        lambda c, _v: c.cambia(suscripciones([XBT, sol])),
    )
    changed = _enviados(server)[6:]
    gone = [("unsubscribe", channel, "PF_ETHUSD") for channel in ("trade", "ticker", "book")]
    new = [("subscribe", channel, "PF_SOLUSD") for channel in ("trade", "ticker", "book")]
    assert changed == gone + new
    assert seen.nombres == ["connected", "subscribed"]
    assert len(server.recibido) == 1, "the connection stays"


def test_the_same_subscriptions_are_said_too() -> None:
    server = Servidor()
    seen = corre(
        server,
        lambda v: "subscribed" in v.nombres,
        lambda c, _v: c.cambia(suscripciones([XBT, ETH])),
    )
    assert len(_enviados(server)) == 6 and seen.nombres == ["connected", "subscribed"]


def test_a_broken_book_is_asked_for_again_and_nothing_else_notices() -> None:
    server = Servidor()
    seen = corre(
        server,
        lambda _v: len(_enviados(server)) == 8 and _pings(server) >= 6,
        lambda c, _v: c.repite(["PF_XBTUSD", "PF_XBTUSD"]),
    )
    again = [("unsubscribe", "book", "PF_XBTUSD"), ("subscribe", "book", "PF_XBTUSD")]
    assert _enviados(server)[6:] == again
    assert seen.nombres == ["connected"]
    assert sum(m["data"][0]["symbol"] == "PF_XBTUSD" for m in seen.mensajes) == 2


def test_a_contract_that_leaves_is_not_repeated() -> None:
    server = Servidor()

    def leaves(stream: Conexion, _v: Visto) -> None:
        stream.repite(["PF_ETHUSD"])
        stream.cambia(suscripciones([XBT]))

    corre(server, lambda v: "subscribed" in v.nombres and _pings(server) >= 4, leaves)
    assert _enviados(server)[6:].count(("unsubscribe", "book", "PF_ETHUSD")) == 1
    assert ("subscribe", "book", "PF_ETHUSD") not in _enviados(server)[6:]


def test_a_book_that_keeps_breaking_waits_ever_longer() -> None:
    now = [0.0]
    stream = _conexion([LIBRO], clock=lambda: now[0], rng=random.Random(1))
    waits = []
    for _ in range(12):
        stream.repite(["PF_XBTUSD"])
        state = stream._repetir["PF_XBTUSD"]
        waits.append(state.desde - now[0])
        stream.repite(["PF_XBTUSD"])  # already waiting: it counts once
        now[0] = state.desde
        stream._rotos.clear()
    assert waits[0] == 0.0 and waits[1] == REPETIR_S
    assert all(REPETIR_S <= w <= 300 for w in waits[1:]) and max(waits) >= 150
    now[0] += 601
    stream.repite(["PF_XBTUSD"])
    assert stream._repetir["PF_XBTUSD"].desde == now[0], "forgotten after ten minutes"


def test_a_repetition_waits_for_its_time() -> None:
    server = Servidor()

    def twice(stream: Conexion, _v: Visto) -> None:
        stream._repetir["PF_XBTUSD"] = modulo._Repeticion(1, stream._clock())
        stream.repite(["PF_XBTUSD"])  # the second in a row: 5 s from now

    corre(server, lambda _v: _pings(server) >= 10, twice)
    assert len(_enviados(server)) == 6


def test_a_new_connection_asks_for_everything_again() -> None:
    server = Servidor(corta_en=7)  # the first ping ends the first one
    seen = corre(server, lambda v: v.nombres.count("connected") == 2)
    assert _enviados(server, 0) == _enviados(server, 1)
    assert seen.nombres == ["connected", "disconnected", "connected"]


def test_no_more_messages_a_second_than_allowed() -> None:
    server = Servidor()
    many = [Contrato(f"PF{i}USD", 1, 1, False) for i in range(10)]  # 30 subscriptions
    start: list[int] = []

    def seen_first(_v: Visto) -> bool:
        if not start and server.recibido and len(server.recibido[0]) >= 25:
            start.append(len(server.recibido[0]))
        return "connected" in _v.nombres

    corre(server, seen_first, pedidas=suscripciones(many), ping=9.0)
    assert start == [25] and len(_enviados(server)) == 30
