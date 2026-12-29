"""Kraken's REST client (02 §7.10.8; KR1 and KR12), without a network."""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from kbot.kraken import rest as modulo
from kbot.kraken.rest import (
    HOST,
    RUTAS,
    Guarda,
    KrakenError,
    Rest,
    comprueba_peticion,
)
from kbot.kucoin.ratelimit import RestBudgetInUse, RestRateLimiter
from kbot.kucoin.rest import ForbiddenRequest

BASE = f"https://{HOST}"
VELAS = f"{BASE}/api/charts/v1/trade/PF_XBTUSD/1m"
PRECIOS = f"{BASE}/api/history/v3/market/PF_XBTUSD/price"
AHORA = datetime(2026, 12, 27, 10, tzinfo=UTC)
Contesta = Callable[[httpx.Request], httpx.Response]


class Red(httpx.AsyncBaseTransport):
    """Stands in for the network: what got through, and what each one is answered."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        self.answers = list(answers)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answers.pop(0) if self.answers else httpx.Response(200, json={})


class Reloj:
    """A monotonic clock whose sleeps pass at once and are kept."""

    def __init__(self) -> None:
        self.now, self.sleeps = 0.0, list[float]()

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Pared:
    def now(self) -> datetime:
        return AHORA


def pide(red: Red, *calls: tuple[str, dict[str, Any]], reloj: Reloj | None = None) -> list[Any]:
    clock = reloj or Reloj()
    budget = RestRateLimiter(
        pool_weight=modulo.PETICIONES_POR_SEGUNDO,
        window_seconds=1.0,
        share=1.0,
        clock=clock,
        sleep=clock.sleep,
        rng=random.Random(3),
    )

    async def go() -> list[Any]:
        async with Rest(clock=Pared()) as client:
            return [await client.pide(route, **options) for route, options in calls]

    with (
        patch.object(modulo, "_transporte", lambda: red),
        patch.object(modulo, "limitador", lambda: budget),
    ):
        return asyncio.run(go())


# --- what may go out (KR1) --------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(RUTAS))
def test_every_route_goes_with_its_parameters(name: str) -> None:
    route = RUTAS[name]
    values = {"symbol": "PF_XBTUSD", "sort": "asc", "continuationToken": "MTc5+/_-ODM="}
    params = {p: values.get(p, "1798339140") for p in route.params}
    symbol = "PF_XBTUSD" if route.path_params else None
    red = Red()
    pide(red, (name, {"symbol": symbol, "params": params}))
    (request,) = red.requests
    assert request.url.host == HOST and dict(request.url.params) == params
    assert set(request.headers) <= modulo.CABECERAS
    assert comprueba_peticion(request) is route


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
def test_no_other_method_goes(method: str) -> None:
    with pytest.raises(ForbiddenRequest, match="method"):
        comprueba_peticion(httpx.Request(method, VELAS))


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/derivatives/api/v3/sendorder",
        f"{BASE}/derivatives/api/v3/accounts",
        f"{BASE}/derivatives/api/v3/orderbook?symbol=PF_XBTUSD",
        f"{BASE}/derivatives/api/v3/tickers/",
        f"{BASE}/derivatives/api/v3/tickers/PF_XBTUSD",
        f"{BASE}/api/history/v3/executions",
        f"{BASE}/api/history/v3/account-log",
        f"{BASE}/api/history/v3/market/PF_XBTUSD/orders",
        f"{BASE}/api/charts/v1/trade/PF_XBTUSD/1h",
        f"{BASE}/api/charts/v1/trade/PI_XBTUSD/1m",
        f"{BASE}/api/charts/v1/trade/pf_xbtusd/1m",
        f"{BASE}/api/charts/v1/trade/../1m",
        f"{BASE}/api/charts/v1/trade/PF_XBTUSD/PF_XBTUSD/1m",
        f"https://{HOST}.example.com/derivatives/api/v3/tickers",
        "https://api.kraken.com/derivatives/api/v3/tickers",
        f"http://{HOST}/derivatives/api/v3/tickers",
        f"https://{HOST}:8443/derivatives/api/v3/tickers",
        f"https://key:secret@{HOST}/derivatives/api/v3/tickers",
        f"{BASE}/derivatives/api/v3/tickers#x",
        f"{BASE}/derivatives/api/v3/tickers?symbol=PF_XBTUSD",
        f"{VELAS}?from=1&from=2",
        f"{VELAS}?from=-1",
        f"{VELAS}?from=1.5",
        f"{VELAS}?from=",
        f"{VELAS}?count=5",
        f"{PRECIOS}?sort=up",
        f"{PRECIOS}?continuationToken=a%26b",
        f"{BASE}/derivatives/api/v4/historicalfundingrates?symbol=PI_XBTUSD",
    ],
)
def test_no_other_address_goes(url: str) -> None:
    with pytest.raises(ForbiddenRequest):
        comprueba_peticion(httpx.Request("GET", url))


@pytest.mark.parametrize("name", ["APIKey", "Authent", "Nonce", "Authorization", "Cookie", "X-Y"])
def test_no_header_of_a_key_goes(name: str) -> None:
    request = httpx.Request("GET", VELAS, headers={name: "x"})
    with pytest.raises(ForbiddenRequest, match="header"):
        comprueba_peticion(request)


def _llega(request: httpx.Request) -> int:
    """How many times the network inside the guard sees it."""
    red = Red()

    async def go() -> None:
        with contextlib.suppress(ForbiddenRequest):
            await Guarda(red).handle_async_request(request)

    asyncio.run(go())
    return len(red.requests)


async def _trozos() -> AsyncIterator[bytes]:
    yield b"x"


@pytest.mark.parametrize(
    "body",
    [{"content": b"x"}, {"content": _trozos()}, {"stream": httpx.ByteStream(b"x")}, {"json": {}}],
    ids=["bytes", "streaming", "prepared", "json"],
)
def test_a_body_does_not_go(body: dict[str, Any]) -> None:
    """Of whatever kind, and whatever its headers say."""
    request = httpx.Request("GET", VELAS, **body)
    for name in ("Content-Length", "Content-Type", "Transfer-Encoding"):
        request.headers.pop(name, None)
    request.headers["Host"] = HOST
    with pytest.raises(ForbiddenRequest, match="body"):
        comprueba_peticion(request)
    assert _llega(request) == 0
    assert _llega(httpx.Request("GET", VELAS)) == 1


@pytest.mark.parametrize(
    "hosts",
    [
        ["unlisted.example.org"],
        [f"{HOST}:8443"],
        [f"{HOST}, unlisted.example.org"],
        [HOST, HOST],
        [HOST, "unlisted.example.org"],
        [],
    ],
)
def test_the_host_is_that_of_the_address_and_said_once(hosts: list[str]) -> None:
    request = httpx.Request("GET", VELAS)
    request.headers = httpx.Headers([("Host", value) for value in hosts])
    with pytest.raises(ForbiddenRequest, match="host"):
        comprueba_peticion(request)
    assert _llega(request) == 0


@pytest.mark.parametrize(
    "extra", [{"target": b"/derivatives/api/v3/accounts"}, {"sni_hostname": "x"}]
)
def test_nothing_changes_the_address_behind_the_guard(extra: dict[str, Any]) -> None:
    request = httpx.Request("GET", VELAS, extensions={"timeout": {}, **extra})
    with pytest.raises(ForbiddenRequest, match="extensions"):
        comprueba_peticion(request)
    assert _llega(request) == 0


def test_the_guard_is_under_every_client_and_a_refusal_never_goes_out() -> None:
    red = Red()

    async def go() -> None:
        with pytest.raises(ForbiddenRequest):
            await Guarda(red).handle_async_request(httpx.Request("GET", f"{BASE}/x"))
        client = Rest()
        try:
            with pytest.raises(ForbiddenRequest):
                await client._http.get(f"{BASE}/derivatives/api/v3/accounts")
        finally:
            await client.aclose()

    with (
        patch.object(modulo, "_transporte", lambda: red),
        patch.object(modulo, "limitador", RestRateLimiter),
    ):
        asyncio.run(go())
    assert red.requests == []


@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("orders", {}),
        ("velas.trade", {}),
        ("tickers", {"symbol": "PF_XBTUSD"}),
        ("velas.trade", {"symbol": "../x"}),
        ("velas.trade", {"symbol": "BTC-USDT"}),
        ("precios", {"symbol": "PF_XBTUSD", "params": {"token": "x"}}),
    ],
)
def test_a_wrong_question_does_not_go_out(name: str, options: dict[str, Any]) -> None:
    red = Red()
    with pytest.raises((ForbiddenRequest, ValueError)):
        pide(red, (name, options))
    assert red.requests == []


def test_no_cookie_comes_back() -> None:
    cookie = {"set-cookie": f"__cf_bm=x; Path=/; Domain={HOST}"}
    red = Red(httpx.Response(200, json={}, headers=cookie), httpx.Response(200, json={}))
    refused = None
    try:
        pide(red, ("tickers", {}), ("tickers", {}))
    except modulo.ForbiddenRequest as error:  # the guard would stop it, and there would be no data
        refused = error
    assert refused is None
    assert [r.headers.get("cookie") for r in red.requests] == [None, None]


# --- the answers ------------------------------------------------------------------------------


def test_the_numbers_are_the_text_that_kraken_sent() -> None:
    body = b'{"result":"success","rates":[{"relativeFundingRate":0.000004140241666667,"n":1e-07}]}'
    (answer,) = pide(
        Red(httpx.Response(200, content=body)), ("funding", {"params": {"symbol": "PF_XBTUSD"}})
    )
    rate = {"relativeFundingRate": "0.000004140241666667", "n": "1e-07"}
    assert answer.datos["rates"] == [rate]
    assert answer.recibida == AHORA and answer.texto == body.decode()
    assert answer.url.endswith("historicalfundingrates?symbol=PF_XBTUSD")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"result": "error", "errors": [{"code": 11}]}),
        httpx.Response(200, json={"result": "error", "error": "apiLimitExceeded"}),
        httpx.Response(200, content=b"<html>"),
        httpx.Response(200, content=b""),
        httpx.Response(200, json=[1]),
        httpx.Response(302, headers={"location": f"{BASE}/derivatives/api/v3/tickers"}),
        httpx.Response(404, json={}),
    ],
    ids=["400", "error", "html", "empty", "list", "redirect", "404"],
)
def test_what_is_not_the_data_is_an_error_and_is_not_asked_again(answer: httpx.Response) -> None:
    red = Red(answer)
    with pytest.raises(KrakenError):
        pide(red, ("tickers", {}))
    assert len(red.requests) == 1


# --- the budget -------------------------------------------------------------------------------


def test_five_a_second_and_the_sixth_waits() -> None:
    clock = Reloj()
    pide(Red(), *[("tickers", {})] * 11, reloj=clock)
    assert clock.sleeps == [1.0, 1.0]


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_a_refusal_stops_everyone_for_ever_longer(status: int) -> None:
    clock = Reloj()
    refused = [httpx.Response(status) for _ in range(3)]
    red = Red(*refused, httpx.Response(200, json={}), httpx.Response(status))
    failed = None
    try:
        pide(red, ("tickers", {}), ("tickers", {}), reloj=clock)
    except KrakenError as error:
        failed = error
    assert failed is None
    first, second, third, again = (s for s in clock.sleeps if s > 1)
    assert first == 5.0 and 5 <= second <= 10 and 10 <= third <= 20
    assert again == 5.0, "a good answer starts the wait again"


def test_it_does_not_ask_for_ever() -> None:
    red = Red(*[httpx.Response(429) for _ in range(9)])
    with pytest.raises(KrakenError, match="4 times"):
        pide(red, ("tickers", {}))
    assert len(red.requests) == 4
    with pytest.raises(KrakenError, match="1 times"):
        pide(red, ("tickers", {"intentos": 1}))
    assert len(red.requests) == 5


def test_a_failure_of_the_network_is_for_who_asks() -> None:
    class Caida(Red):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

    with pytest.raises(httpx.ConnectError):
        pide(Caida(), ("tickers", {}))


def test_one_budget_for_the_machine(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from kbot.kucoin.ratelimit import acquire_machine_lock, release_machine_lock

    lock = tmp_path / "kraken.lock"
    monkeypatch.setenv(modulo.BLOQUEO_ENV, str(lock))
    modulo.limitador.cache_clear()
    held = acquire_machine_lock(lock)
    try:
        with pytest.raises(RestBudgetInUse):
            modulo.limitador()
    finally:
        release_machine_lock(held)
    try:
        assert modulo.limitador() is modulo.limitador()
        assert modulo.limitador().capacity == 5
    finally:
        modulo.limitador.cache_clear()
        release_machine_lock(modulo._tomados.pop())


def test_a_client_needs_an_attempt() -> None:
    with pytest.raises(ValueError, match="at least one"):
        Rest(intentos=0)
