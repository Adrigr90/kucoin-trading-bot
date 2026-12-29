"""Read-only REST client for Kraken's public data of futures (02 §7.10.8).

Under httpx sits ``Guarda``, so every request passes it whatever code builds it: anything that is
not a body-less HTTPS GET of a listed route, with listed parameters and none but the plain
headers, fails before reaching the network (KR1). One budget for the whole machine, taken with a
lock: 5 requests a second, and after a 429 or a 5xx nothing goes out for 5 s to 5 min.

The answers are read with their numbers as text (KR12).
"""

from __future__ import annotations

import functools
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from typing import Any

import httpx

from kbot.core.clock import Clock, SystemClock
from kbot.kraken.traductor import lee
from kbot.kucoin.ratelimit import RestRateLimiter, acquire_machine_lock
from kbot.kucoin.rest import ForbiddenRequest
from kbot.kucoin.routes import Route

HOST = "futures.kraken.com"
AGENTE = "kbot (read-only public market data)"
CABECERAS = frozenset({"host", "accept", "accept-encoding", "connection", "user-agent"})
SIMBOLO = re.compile(r"PF_[A-Z0-9]{1,18}")
PETICIONES_POR_SEGUNDO = 5

_VENTANA = ("from", "to")
_HISTORIA = ("count", "sort", "since", "before", "continuationToken")
_ENTERO = re.compile(r"[0-9]{1,16}")
_VALORES: Mapping[str, re.Pattern[str]] = {
    "symbol": SIMBOLO,
    "from": _ENTERO,
    "to": _ENTERO,
    "count": _ENTERO,
    "since": _ENTERO,
    "before": _ENTERO,
    "sort": re.compile(r"asc|desc"),
    "continuationToken": re.compile(r"[A-Za-z0-9+/=_\-]{1,200}"),
}


def _ruta(name: str, path: str, *params: str) -> Route:
    return Route(name, HOST, path, 1, frozenset(params))


RUTAS: Mapping[str, Route] = {
    route.name: route
    for route in (
        _ruta("instruments", "/derivatives/api/v3/instruments"),
        _ruta("tickers", "/derivatives/api/v3/tickers"),
        _ruta("feeschedules", "/derivatives/api/v3/feeschedules"),
        _ruta("funding", "/derivatives/api/v4/historicalfundingrates", "symbol"),
        _ruta("velas.trade", "/api/charts/v1/trade/{symbol}/1m", *_VENTANA),
        _ruta("velas.mark", "/api/charts/v1/mark/{symbol}/1m", *_VENTANA),
        _ruta("velas.spot", "/api/charts/v1/spot/{symbol}/1m", *_VENTANA),
        _ruta("ejecuciones", "/api/history/v3/market/{symbol}/executions", *_HISTORIA),
        _ruta("precios", "/api/history/v3/market/{symbol}/price", *_HISTORIA),
    )
}


class KrakenError(RuntimeError):
    """An answer that is not the data asked for."""

    def __init__(self, ruta: str, status: int, detail: str) -> None:
        super().__init__(f"{ruta}: HTTP {status}: {detail[:300]}")
        self.ruta = ruta
        self.status = status


@dataclass(frozen=True)
class Respuesta:
    ruta: str
    url: str
    datos: dict[str, Any]  # the whole answer, its numbers as text
    recibida: datetime
    texto: str


def comprueba_peticion(request: httpx.Request) -> Route:
    """Raise ForbiddenRequest unless the request is a listed public GET (KR1)."""
    url = request.url
    if request.method != "GET":
        raise ForbiddenRequest(f"method not allowed: {request.method}")
    if url.scheme != "https" or url.port not in (None, 443):
        raise ForbiddenRequest(f"only https at its own port: {url.scheme}, {url.port}")
    if url.userinfo or url.fragment:
        raise ForbiddenRequest("credentials and fragments are not allowed in the URL")
    others = {name.lower() for name in request.headers} - CABECERAS
    if others:  # no list of Kraken's headers for keys to keep up to date
        raise ForbiddenRequest(f"headers not allowed: {sorted(others)}")
    hosts = [value for name, value in request.headers.multi_items() if name == "host"]
    if hosts != [url.host]:  # whom the request says it is for, once and as its address
        raise ForbiddenRequest(f"host not allowed: {hosts}, to {url.host}")
    if not isinstance(request.stream, httpx.ByteStream) or b"".join(request.stream):
        raise ForbiddenRequest("a request has no body")
    if set(request.extensions) - {"timeout"}:  # one of them changes the path that is sent
        raise ForbiddenRequest(f"extensions not allowed: {sorted(request.extensions)}")
    route = next((r for r in RUTAS.values() if r.matches(url.host, url.path)), None)
    if route is None:
        raise ForbiddenRequest(f"route not in the whitelist: {url.host}{url.path}")
    if "{symbol}" in route.path and not SIMBOLO.fullmatch(_simbolo(route, url.path)):
        raise ForbiddenRequest(f"{route.name}: not a perpetual: {url.path}")
    seen: set[str] = set()
    for name, value in url.params.multi_items():
        if name not in route.params or name in seen:
            raise ForbiddenRequest(f"{route.name}: query parameter not allowed: {name}")
        if not _VALORES[name].fullmatch(value):
            raise ForbiddenRequest(f"{route.name}: unsafe value for {name}")
        seen.add(name)
    return route


def _simbolo(route: Route, path: str) -> str:
    before, after = route.path.split("{symbol}")
    return path[len(before) : len(path) - len(after)]


class Guarda(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        comprueba_peticion(request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _transporte() -> httpx.AsyncBaseTransport:
    """The only way out to the network: not a parameter. The tests replace it with a patch."""
    return httpx.AsyncHTTPTransport(retries=0)


BLOQUEO_ENV = "KBOT_KRAKEN_REST_LOCK"
BLOQUEO = "kbot-kraken-rest.lock"
_tomados: list[int] = []


@functools.cache
def limitador() -> RestRateLimiter:
    """The one budget of this machine, held with an OS lock until the process ends."""
    path = Path(os.environ.get(BLOQUEO_ENV) or Path(tempfile.gettempdir()) / BLOQUEO)
    _tomados.append(acquire_machine_lock(path))
    return RestRateLimiter(pool_weight=PETICIONES_POR_SEGUNDO, window_seconds=1.0, share=1.0)


class Rest:
    def __init__(
        self, *, clock: Clock | None = None, timeout: float = 10.0, intentos: int = 4
    ) -> None:
        if intentos < 1:
            raise ValueError("at least one attempt")
        self.limitador = limitador()
        self._clock = clock or SystemClock()
        self._intentos = intentos
        self._http = httpx.AsyncClient(
            transport=Guarda(_transporte()),
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": AGENTE},
            # Its cookies are never kept nor sent back: a bare jar with a policy that takes none.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )

    async def __aenter__(self) -> Rest:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def pide(
        self,
        ruta: str,
        *,
        symbol: str | None = None,
        params: Mapping[str, str | int] | None = None,
        intentos: int | None = None,
    ) -> Respuesta:
        """The answer of a route once there is budget for it. ``symbol`` is Kraken's, for the
        routes that carry it in their path. After a 429 or a 5xx it is asked again, up to
        ``intentos`` times, each one after the wait of everyone."""
        route = RUTAS.get(ruta)
        if route is None:
            raise ForbiddenRequest(f"unknown route: {ruta}")
        url = f"https://{HOST}{route.build_path({} if symbol is None else {'symbol': symbol})}"
        query = {name: str(value) for name, value in (params or {}).items()}
        most = self._intentos if intentos is None else intentos
        status = 0
        for _ in range(most):
            await self.limitador.acquire(route.weight)
            response = await self._http.get(url, params=query)
            received, status = self._clock.now(), response.status_code
            if status == 429 or status >= 500:
                self.limitador.overload()
                continue
            data = _objeto(response)
            if status != 200 or data is None or data.get("result", "success") != "success":
                raise KrakenError(ruta, status, response.text)
            self.limitador.success()
            return Respuesta(ruta, str(response.url), data, received, response.text)
        raise KrakenError(ruta, status, f"refused {most} times in a row")


def _objeto(response: httpx.Response) -> dict[str, Any] | None:
    try:
        data = lee(response.text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
