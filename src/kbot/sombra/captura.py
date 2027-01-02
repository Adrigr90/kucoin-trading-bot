"""The capture (``02`` §12.9.4): the public answers of Kraken, whole and as they came.

    python -m kbot.sombra.captura horaria --dir DIR
    python -m kbot.sombra.captura diaria --dir DIR

**It decides nothing.** Of what the answers say it only reads the names of the contracts, to know
what to ask next, and whether they are a refusal.

**One file for each toma,** with every answer, also the bad ones: what was asked, when, when it had
arrived whole, and its bytes. It is written at the end, and its line in the index of the day after
it: either it is whole, or it is not there. A process that is killed leaves nothing.

**The recorder of prices lives behind the same address** and stops all its questions after a 429
(§7.10.8). So here there are 3 a second at most, and a refusal ends the toma: one is lost before
the recorder is disturbed."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

import httpx
import structlog

from kbot.core.clock import to_rfc3339
from kbot.titulares.graba import anota, guarda
from kbot.upload.durable import REAL, FileOps

log = structlog.get_logger("kbot.sombra.captura")

FUTUROS: Final = "https://futures.kraken.com"
CONTADO: Final = "https://api.kraken.com"
AGENTE: Final = "kbot-sombra/1"
VERSION: Final = 1  # of the format of the toma

TOPE: Final = 8 * 1024 * 1024  # bytes of an answer: the biggest is under 1 MB today
# Seconds between two questions. There are 3 a second at most where they arrive, and the first one
# arrives later than it is asked, because its connection is made then.
SEPARACION: Final = 0.4
UNA: Final = 10.0  # seconds for a whole question
OTRA_VEZ: Final = 5.0  # seconds before asking again what failed
PLAZO: Final[Mapping[str, float]] = {"horaria": 60.0, "diaria": 480.0}  # of a whole toma
ESPERA: Final = 60.0  # seconds from the last candle to the first book, in the daily one
LIBRE: Final = 5 * 1024**3  # bytes the disk keeps free: below, nothing is stored
DIAS: Final = 30  # daily candles of each contract, besides the one that is being made

# What the study left out. A class that is new comes in here: who decides leaves it out.
FUERA: Final = frozenset(
    {"Stablecoin", "Forex", "Commodities", "Equities", "xStocks", "Pre-IPO", "Indices"}
)
PERPETUO: Final = re.compile(r"PF_[A-Z0-9]{1,20}USD")
CON_FECHA: Final = re.compile(r"FF_(XBT|ETH)USD_(\d{2})(\d{2})(\d{2})")
MONEDAS: Final = ("XBT", "ETH")
LARGOS: Final = frozenset({"quarter", "semiannual", "annual"})
# A refusal may come with a 200: «EAPI:Rate limit exceeded», «apiLimitExceeded», «Throttled»…
NEGATIVA: Final = re.compile(r"limit|throttl|too many", re.IGNORECASE)

Clase = Literal["horaria", "diaria"]


class Basta(Exception):
    """Not an error: nothing else is asked in this toma, and what there is, is kept."""


def es_trimestral(simbolo: str) -> date | None:
    """The day it expires, if it is the last Friday of a quarter. Kraken changes the tag of a
    contract as its day comes near, and so the tag does not say it."""
    m = CON_FECHA.fullmatch(simbolo)
    if m is None:
        return None
    try:
        dia = date(2000 + int(m[2]), int(m[3]), int(m[4]))
    except ValueError:
        return None
    ultimo = (
        dia.month % 3 == 0 and dia.weekday() == 4 and (dia + timedelta(days=7)).month != (dia.month)
    )
    return dia if ultimo else None


def con_fecha(tickers: Any, moneda: str) -> list[str]:
    """The contracts of a coin that expire with a quarter, the nearest first. Those that Kraken
    calls so come too, in case that it moves a date."""
    nombres = {
        str(x["symbol"])
        for x in _lista(tickers, "tickers")
        if (m := CON_FECHA.fullmatch(str(x.get("symbol")))) and m[1] == moneda
        and (es_trimestral(m[0]) or x.get("tag") in LARGOS)
    }  # fmt: skip
    return sorted(nombres)


def perpetuos(instruments: Any) -> list[str]:
    """Those of the classes that the study looks at, by name, whatever state they are in: one that
    somebody holds may have stopped being for Europe."""
    return sorted({
        str(x["symbol"])
        for x in _lista(instruments, "instruments")
        if PERPETUO.fullmatch(str(x.get("symbol"))) and x.get("category") not in FUERA
    })  # fmt: skip


def _lista(dicho: Any, campo: str) -> Iterable[Mapping[str, Any]]:
    lista = dicho.get(campo) if isinstance(dicho, dict) else None
    return [x for x in lista if isinstance(x, dict)] if isinstance(lista, list) else []


def se_niega(codigo: int, dicho: Any) -> bool:
    if codigo == 429:
        return True
    error = dicho.get("error") if isinstance(dicho, dict) else None
    return bool(error) and NEGATIVA.search(json.dumps(error)) is not None


@dataclass
class Toma:
    """The questions of one toma, one after the other, and what came of each."""

    cliente: httpx.AsyncClient
    plazo: float
    ahora: Callable[[], datetime] = lambda: datetime.now(UTC)
    mono: Callable[[], float] = time.monotonic
    duerme: Callable[[float], Awaitable[None]] = asyncio.sleep
    lineas: list[bytes] = field(default_factory=list)
    hechas: int = 0
    buenas: int = 0
    _hasta: float = field(init=False)
    _siguiente: float = field(init=False)

    def __post_init__(self) -> None:
        self._siguiente = self.mono()
        self._hasta = self._siguiente + self.plazo

    def apunta(self, linea: Mapping[str, Any]) -> None:
        self.lineas.append((json.dumps(linea, ensure_ascii=False) + "\n").encode())

    async def espera(self, segundos: float) -> None:
        """``Basta`` if the time of the toma ends first."""
        if self.mono() + segundos >= self._hasta:
            raise Basta("plazo")
        if segundos > 0:
            await self.duerme(segundos)

    async def pide(self, url: str) -> Any:
        """What an answer says, or None if it is not good. What fails on the way, or because of
        them, is asked once more; a refusal ends the toma, and so does a second 5xx."""
        codigo, dicho = await self._una(url)
        if codigo is None or codigo >= 500:
            await self.espera(OTRA_VEZ)
            codigo, dicho = await self._una(url)
            if codigo is not None and codigo >= 500:
                raise Basta("5xx")
        if codigo != 200 or dicho is None:
            return None
        self.buenas += 1
        return dicho

    async def _una(self, url: str) -> tuple[int | None, Any]:
        await self.espera(max(0.0, self._siguiente - self.mono()))
        self._siguiente = self.mono() + SEPARACION
        self.hechas += 1
        linea: dict[str, Any] = {"url": url, "pedida": to_rfc3339(self.ahora())}
        codigo, dicho = None, None
        try:
            async with (
                asyncio.timeout(min(UNA, self._hasta - self.mono())),
                self.cliente.stream("GET", url, follow_redirects=False) as r,
            ):
                cuerpo = await _entero(r)
            linea["recibida"] = to_rfc3339(self.ahora())
            codigo = r.status_code
            linea |= {"codigo": codigo, "fecha": r.headers.get("date")}
            linea["cuerpo"] = cuerpo.decode()
        except (httpx.HTTPError, TimeoutError, ValueError) as error:
            linea.setdefault("recibida", to_rfc3339(self.ahora()))
            linea["fallo"] = type(error).__name__
        self.apunta(linea)
        if "cuerpo" in linea:
            dicho = _json(linea["cuerpo"])
        if codigo is not None and se_niega(codigo, dicho):
            raise Basta("se_niega")
        return codigo, dicho


async def _entero(r: httpx.Response) -> bytes:
    """Its bytes, asked for as they are, so that their number is known while they come."""
    if r.headers.get("content-encoding", "identity") != "identity":
        raise ValueError("respuesta comprimida")
    cuerpo = bytearray()
    async for trozo in r.aiter_raw():
        cuerpo += trozo
        if len(cuerpo) > TOPE:
            raise ValueError("respuesta demasiado grande")
    return bytes(cuerpo)


def _json(texto: str) -> Any:
    try:
        return json.loads(texto)
    except (ValueError, RecursionError):
        return None


def libro(simbolo: str) -> str:
    return f"{FUTUROS}/derivatives/api/v3/orderbook?symbol={simbolo}"


def _velas(serie: str, simbolo: str, paso: str, desde: datetime, hasta: datetime | None) -> str:
    fin = "" if hasta is None else f"&to={int(hasta.timestamp())}"
    return f"{FUTUROS}/api/charts/v1/{serie}/{simbolo}/{paso}?from={int(desde.timestamp())}{fin}"


def minutos_de_entrega(ahora: datetime) -> tuple[datetime, datetime]:
    """From the first minute to the last one of the latest 07:25-08:05 that is over."""
    fin = ahora.replace(hour=8, minute=5, second=0, microsecond=0)
    if ahora < fin + timedelta(seconds=30):
        fin -= timedelta(days=1)
    return fin - timedelta(minutes=40), fin - timedelta(minutes=1)


async def horaria(toma: Toma) -> None:
    """The marks and the rates; then of each coin, together, the books of spot and of what expires;
    and the minutes of the index that the last delivery came from."""
    tickers = await toma.pide(f"{FUTUROS}/derivatives/api/v3/tickers")
    contratos = {moneda: con_fecha(tickers, moneda) for moneda in MONEDAS}
    for moneda in MONEDAS:
        await toma.pide(f"{CONTADO}/0/public/Depth?pair={moneda}USD&count=500")
        for simbolo in contratos[moneda]:
            await toma.pide(libro(simbolo))
    desde, hasta = minutos_de_entrega(toma.ahora())
    for simbolo in (s for moneda in MONEDAS for s in contratos[moneda]):
        await toma.pide(_velas("spot", simbolo, "1m", desde, hasta))


async def diaria(toma: Toma) -> None:
    """First all that decides, and a minute later at least, all that is paid: nothing is decided
    with a book already seen."""
    instruments = await toma.pide(f"{FUTUROS}/derivatives/api/v3/instruments")
    await toma.pide(f"{FUTUROS}/derivatives/api/v3/feeschedules")
    simbolos = perpetuos(instruments)
    hoy = toma.ahora().replace(hour=0, minute=0, second=0, microsecond=0)
    for simbolo in simbolos:
        await toma.pide(_velas("trade", simbolo, "1d", hoy - timedelta(days=DIAS), None))
    if simbolos:
        await toma.espera(ESPERA)
    await toma.pide(f"{FUTUROS}/derivatives/api/v3/tickers")
    for simbolo in simbolos:
        await toma.pide(libro(simbolo))


HACE: Final[Mapping[str, Callable[[Toma], Awaitable[None]]]] = {
    "horaria": horaria,
    "diaria": diaria,
}


async def captura(
    raiz: Path,
    clase: Clase,
    cliente: httpx.AsyncClient,
    *,
    ahora: Callable[[], datetime] = lambda: datetime.now(UTC),
    mono: Callable[[], float] = time.monotonic,
    duerme: Callable[[float], Awaitable[None]] = asyncio.sleep,
    libre: Callable[[Path], int] = lambda ruta: shutil.disk_usage(ruta).free,
    ops: FileOps = REAL,
) -> dict[str, Any]:
    """One toma, kept. Returns its line of the index."""
    if libre(raiz) < LIBRE:
        raise OSError(f"menos de {LIBRE} bytes libres: no se guarda nada")
    empezada = ahora()
    toma = Toma(cliente, PLAZO[clase], ahora, mono, duerme)
    toma.apunta({"toma": clase, "version": VERSION, "empezada": to_rfc3339(empezada)})
    fin = "entera"
    try:
        await HACE[clase](toma)
    except Basta as porque:
        fin = str(porque)
    acabada = to_rfc3339(ahora())
    toma.apunta({"acabada": acabada, "fin": fin})
    carpeta = raiz / f"{empezada:%Y-%m-%d}"
    if not carpeta.is_dir():
        carpeta.mkdir()
        ops.fsync_directory(raiz)
    cuerpo = b"".join(toma.lineas)
    archivo = guarda(carpeta, clase, cuerpo, ops)
    linea = {
        "fuente": clase, "empezada": to_rfc3339(empezada), "acabada": acabada, "fin": fin,
        "peticiones": toma.hechas, "buenas": toma.buenas, "bytes": len(cuerpo),
        "sha256": hashlib.sha256(cuerpo).hexdigest(), "archivo": archivo,
    }  # fmt: skip
    anota(carpeta, linea, ops)
    return linea


async def _captura(raiz: Path, clase: Clase) -> dict[str, Any]:
    async with httpx.AsyncClient(
        headers={"User-Agent": AGENTE, "Accept-Encoding": "identity"}, timeout=UNA, trust_env=False
    ) as cliente:
        return await captura(raiz, clase, cliente)


def main() -> int:
    opciones = argparse.ArgumentParser(prog="kbot.sombra.captura")
    opciones.add_argument("clase", choices=sorted(HACE))
    opciones.add_argument("--dir", type=Path, required=True)
    a = opciones.parse_args()
    linea = asyncio.run(_captura(a.dir, a.clase))
    log.info("sombra.captura", **{k: linea[k] for k in ("fuente", "fin", "peticiones", "buenas")})
    # Some answer missing is normal, and it is written. None of them good is ours.
    return 0 if linea["buenas"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
