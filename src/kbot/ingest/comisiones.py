"""The daily capture of the fees (02 §7.7.9 and §6.11.7).

The snapshot of the risk reads the fee of a pair from the last capture, for 36 h. The recorder
takes it, because it holds the only REST budget of the machine: every day at 04:20 UTC, or as soon
as it runs after that, and every 30 min until it succeeds.

It is a task apart from the step of the recorder, with a connection of its own, and nothing that
fails here stops the recording or takes from the candles their part of the budget: each request
waits until they have it free, and is sent once. svc-watchdog tells the owner if the captures stop.

Three answers of KuCoin have every pair: «Get All Tickers» of Spot, the instruments of Spot and
the active contracts. The VIP table is a web page, read by a plain HTTPS GET that only follows
redirects inside its own host."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol
from urllib.parse import urljoin, urlsplit

import httpx
import structlog
from psycopg.conninfo import make_conninfo

from kbot.capa.captura import (
    CONTRACTS,
    FEE_PAGE,
    INDEX,
    SPOT_PREFIX,
    TICKERS,
    VIP_TABLE,
    CapturaNoValida,
    identidades,
)
from kbot.core.clock import Clock
from kbot.core.instancia import INSTANCES, KUCOIN, Instance
from kbot.db import conexion
from kbot.kucoin.rest import ROUTES, KucoinRestClient, RestResponse
from kbot.market.timeutil import floor_to

log = structlog.get_logger("kbot.ingest")

DAY: Final = timedelta(days=1)
HORA: Final = timedelta(hours=4, minutes=20)  # of the day in UTC, far from every funding
REINTENTO: Final = timedelta(minutes=30)
MIRA: Final = timedelta(minutes=1)  # between two looks at the clock
LIMITE: Final = timedelta(minutes=10)  # of a whole attempt
HUECO: Final = 1.0  # seconds between two looks at the budget
PAGE_HOST: Final = urlsplit(FEE_PAGE).hostname
MAX_REDIRECTS: Final = 3
REDIRECTS: Final = (301, 302, 303, 307, 308)
# The answers of KuCoin: the file of the capture, the route and its parameters.
RESPUESTAS: Final = (
    (TICKERS, "spot.all_tickers", None),
    (CONTRACTS, "futures.contracts", None),
    (f"{SPOT_PREFIX}todos.json", "uta.v2.instrument", {"tradeType": "SPOT"}),
)


@dataclass(frozen=True)
class Recibida:
    archivo: str
    url: str
    at: datetime
    content: bytes


class Registro(Protocol):
    """Where the captures are kept."""

    def ultima(self) -> datetime | None: ...

    def guardar(self, observacion: str) -> bool: ...


class RegistroDB:
    """In PostgreSQL, with a connection for each call: the one of the recorder is of its step."""

    def __init__(self, dsn: str, instance: Instance = INSTANCES[KUCOIN]) -> None:
        self._dsn = dsn
        self._instance = instance

    def _call(self, query: str, *args: object) -> Any:
        dsn = make_conninfo(self._dsn, connect_timeout=10, options="-c statement_timeout=60s")
        with conexion.connect(dsn, autocommit=True, instance=self._instance) as conn:
            row = conn.execute(query, args).fetchone()
        return None if row is None else row[0]

    def ultima(self) -> datetime | None:
        found: datetime | None = self._call("SELECT market.last_fees()")
        return found

    def guardar(self, observacion: str) -> bool:
        return bool(self._call("SELECT market.record_fees(%s::jsonb)", observacion))


def toca(now: datetime, ultima: datetime | None) -> bool:
    """Whether the capture of the last 04:20 UTC that has passed is still to be taken."""
    return ultima is None or ultima < floor_to(now - HORA, DAY) + HORA


async def tabla_vip(client: httpx.AsyncClient) -> tuple[str, bytes]:
    """The page of the VIP table: its last address and its bytes."""
    url = FEE_PAGE
    for _ in range(MAX_REDIRECTS + 1):
        response = await client.get(url)
        if response.status_code in REDIRECTS:
            target = urljoin(url, response.headers["location"])
            parts = urlsplit(target)
            if parts.scheme != "https" or parts.hostname != PAGE_HOST:
                raise RuntimeError(f"the VIP page redirects out of {PAGE_HOST}: {target}")
            url = target
            continue
        response.raise_for_status()
        return url, response.content
    raise RuntimeError("too many redirects for the VIP page")


async def sin_prisa(
    rest: KucoinRestClient, reserva: float, route: str, params: Mapping[str, str] | None
) -> RestResponse:
    """The answer of a route, asked for once, when the budget has ``reserva`` free besides it."""
    needed = reserva + ROUTES[route].weight
    while rest.limiter.room() < needed:
        await asyncio.sleep(HUECO)
    return await rest.get(route, params=params, attempts=1)


def observacion(
    recibidas: Sequence[Recibida], mercados: Sequence[str] = ("SPOT", "FUTURES")
) -> str:
    """What ``market.record_fees`` takes: the answers as they came and the identity of each pair.

    Its time is that of the oldest answer: from it count the 36 h. A capture that does not give
    the pairs of every market of its exchange is none, and the one before goes on."""
    index = [
        {
            "archivo": r.archivo,
            "url": r.url,
            "recibido": r.at.astimezone(UTC).isoformat(),
            "sha256": hashlib.sha256(r.content).hexdigest(),
        }
        for r in recibidas
    ]
    files = {INDEX: json.dumps({"respuestas": index}, ensure_ascii=False).encode()}
    files |= {r.archivo: r.content for r in recibidas}
    pairs = identidades(files)
    if missing := set(mercados) - {market for market, _ in pairs}:
        raise CapturaNoValida(f"la captura no da ningún par de {', '.join(sorted(missing))}")
    body = json.dumps({name: text.decode() for name, text in files.items()}, ensure_ascii=False)
    return json.dumps(
        {
            "received_at": min(r.at for r in recibidas).astimezone(UTC).isoformat(),
            "body": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "pairs": [
                {"market": market, "symbol": symbol, "identity": identity}
                for (market, symbol), identity in sorted(pairs.items())
            ],
        }
    )


def _web() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=30.0, follow_redirects=False, trust_env=False, headers={"User-Agent": "kbot"}
    )


class Capturas:
    """The task of a recorder that takes the captures of its exchange: when, and what if one
    fails. Which answers they are, and of which ``mercados``, is of each exchange."""

    mercados: tuple[str, ...]

    def __init__(self, registro: Registro, clock: Clock) -> None:
        self._registro = registro
        self._clock = clock
        self._ultima: datetime | None = None

    async def recoger(self) -> list[Recibida]:
        raise NotImplementedError

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            wait = await self.vuelta()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait.total_seconds())

    async def vuelta(self) -> timedelta:
        """The capture, if it is due, and how long until the next look. Whatever fails is told
        and tried again later: it never goes out of here."""
        try:
            async with asyncio.timeout(LIMITE.total_seconds()):
                if not toca(self._clock.now(), self._ultima):
                    return MIRA
                # one of a run before is as good: a restart does not repeat it
                self._ultima = await asyncio.to_thread(self._registro.ultima)
                if toca(self._clock.now(), self._ultima):
                    await self._capturar()
        except Exception as exc:
            log.warning("fees_not_captured", error=f"{type(exc).__name__}: {exc}"[:300])
            return REINTENTO
        return MIRA

    async def _capturar(self) -> None:
        recibidas = await self.recoger()
        given = await asyncio.to_thread(observacion, recibidas, self.mercados)
        await asyncio.to_thread(self._registro.guardar, given)
        self._ultima = min(r.at for r in recibidas)
        log.info("fees_captured", at=self._ultima.isoformat(), size=len(given))


class Comisiones(Capturas):
    """KuCoin's. ``reserva`` is the weight that a request of its leaves free in the budget."""

    mercados = ("SPOT", "FUTURES")

    def __init__(
        self,
        rest: KucoinRestClient,
        registro: Registro,
        clock: Clock,
        reserva: float,
        web: Callable[[], httpx.AsyncClient] = _web,
    ) -> None:
        super().__init__(registro, clock)
        self._rest = rest
        self._reserva = reserva
        self._web = web

    async def recoger(self) -> list[Recibida]:
        recibidas = []
        for archivo, route, params in RESPUESTAS:
            answer = await self._pedir(route, params)
            content = answer.text.encode()
            recibidas.append(Recibida(archivo, answer.url, answer.received_at, content))
        async with self._web() as web:
            url, page = await tabla_vip(web)
        recibidas.append(Recibida(VIP_TABLE, url, self._clock.now(), page))
        return recibidas

    async def _pedir(self, route: str, params: Mapping[str, str] | None) -> RestResponse:
        return await sin_prisa(self._rest, self._reserva, route, params)


__all__ = [
    "HORA",
    "LIMITE",
    "MIRA",
    "REINTENTO",
    "Capturas",
    "Comisiones",
    "Recibida",
    "Registro",
    "RegistroDB",
    "observacion",
    "sin_prisa",
    "tabla_vip",
    "toca",
]
