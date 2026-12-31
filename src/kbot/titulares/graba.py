"""One round of the recorder of headlines (``02`` §11.1).

**It keeps the bytes, and reads nothing in them.** Each source is a public list of headlines.
When its answer changes, the whole answer is stored, compressed, with the instant it finished
arriving. Which headlines it has, and when each one was first seen, is worked out afterwards from
those files, on another machine: a hostile document meets no parser here.

**Every question leaves a line,** also when nothing changed or it failed. A headline was not there
at the last good answer without it and was there at the first one with it: without those lines, a
source that was down would look like one that had nothing to say.

**The order:** the answer on the disk, then its line, then the state. A crash in between leaves an
answer without a line, which nobody reads, or a question asked again. Never a line without its
answer.

**Nothing kept is written over.** The name of an answer is its source and its whole fingerprint,
so a clock that goes back cannot give an old name to other bytes (F6T-01).

**A slow source costs its own time only.** Several are asked at once, each with a deadline for the
whole question (F6T-02), and the list is short enough to end before the next round.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import shutil
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from kbot.core.clock import to_rfc3339
from kbot.upload.durable import REAL, FileOps, read_json, write_json

AGENTE: Final = "kbot-titulares/1"
TOPE: Final = 4 * 1024 * 1024  # bytes of an answer
PLAZO: Final = 20.0  # seconds for a whole question: name, connection, headers and body
A_LA_VEZ: Final = 5  # questions at once
MAS_FUENTES: Final = 40  # at 5 at once and 20 s, 160 s: less than the 4 min of the unit
DIA: Final = timedelta(days=1)  # the longest wait a source may ask for
LIBRE: Final = 5 * 1024**3  # bytes the disk keeps free: below, nothing is stored
HOLGURA: Final = timedelta(seconds=30)  # the timer is not exact: due a little before is due
MAXIMO: Final = timedelta(hours=6)  # the longest wait after failures in a row
NOMBRE: Final = re.compile(r"[a-z][a-z0-9_]{0,30}")
CLASES: Final = frozenset({"oficial", "plataforma", "prensa"})


class FuentesError(ValueError):
    """The list of sources is not one the recorder accepts."""


@dataclass(frozen=True, slots=True)
class Fuente:
    nombre: str
    clase: str
    cada: timedelta
    url: str


def fuentes(datos: Any) -> tuple[Fuente, ...]:
    """The sources of the configuration, or FuentesError."""
    try:
        salida = tuple(
            Fuente(x["nombre"], x["clase"], timedelta(minutes=x["cada_min"]), x["url"])
            for x in datos["fuentes"]
        )
        for fuente in salida:
            partes = urlsplit(fuente.url)
            if not NOMBRE.fullmatch(fuente.nombre) or fuente.clase not in CLASES:
                raise FuentesError(f"nombre o clase: {fuente.nombre!r}")
            if partes.scheme != "https" or not partes.hostname or partes.username is not None:
                raise FuentesError(f"dirección: {fuente.nombre}")
            if not timedelta(minutes=5) <= fuente.cada <= timedelta(days=1):
                raise FuentesError(f"cada cuánto: {fuente.nombre}")
    except (KeyError, TypeError) as error:
        raise FuentesError(f"lista de fuentes: {error!r}") from error
    if len(salida) > MAS_FUENTES:
        raise FuentesError(f"más de {MAS_FUENTES} fuentes no caben en una ronda")
    if not salida or len({f.nombre for f in salida}) != len(salida):
        raise FuentesError("sin fuentes, o con un nombre repetido")
    return salida


def espera(fuente: Fuente, fallos: int) -> timedelta:
    """Our own pace: longer after each failure in a row."""
    propia: timedelta = min(fuente.cada * 2 ** min(fallos, 10), max(MAXIMO, fuente.cada))
    return propia


def no_antes(pedido: str | None, recibida: datetime) -> datetime | None:
    """The instant before which the source asked not to be asked, at most a day away. Its seconds
    count from the moment they were read (F6T-03)."""
    if pedido is None:
        return None
    try:
        if pedido.isascii() and pedido.isdigit():
            hasta = recibida + min(timedelta(seconds=int(pedido)), DIA)
        else:
            hasta = parsedate_to_datetime(pedido).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return min(hasta, recibida + DIA)


def toca(estado: Mapping[str, Any], ahora: datetime) -> bool:
    """Whether a source is due. The slack of the timer is for our own pace, never for what the
    source asked. An instant more than a day away means that the clock went back."""
    if not estado:
        return True
    siguiente = datetime.fromisoformat(estado["siguiente"])
    minimo = estado.get("no_antes")
    if ahora + HOLGURA < siguiente <= ahora + DIA + HOLGURA:
        return False
    return minimo is None or not ahora < datetime.fromisoformat(minimo) <= ahora + DIA


@dataclass(frozen=True, slots=True)
class Respuesta:
    codigo: int
    cuerpo: bytes
    cabeceras: Mapping[str, str]


async def pide(cliente: httpx.AsyncClient, fuente: Fuente, estado: Mapping[str, Any]) -> Respuesta:
    """One question, whole within its deadline, which the event loop measures with a monotonic
    clock. A redirection is not followed: the address is the approved one. The body is asked for
    as it is and refused if it comes compressed, so its size is known while it arrives."""
    cabeceras = {"Accept-Encoding": "identity"} | {
        nombre: estado[clave]
        for nombre, clave in (("If-None-Match", "etag"), ("If-Modified-Since", "modificado"))
        if estado.get(clave)
    }
    async with (
        asyncio.timeout(PLAZO),
        cliente.stream("GET", fuente.url, headers=cabeceras, follow_redirects=False) as r,
    ):
        if r.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("respuesta comprimida")
        cuerpo = bytearray()
        async for trozo in r.aiter_raw():
            cuerpo += trozo
            if len(cuerpo) > TOPE:
                raise ValueError("respuesta demasiado grande")
        return Respuesta(r.status_code, bytes(cuerpo), r.headers)


def anota(carpeta: Path, linea: Mapping[str, Any], ops: FileOps) -> None:
    """Adds a line to the index of its day, on the disk when it returns."""
    indice = carpeta / "indice.jsonl"
    datos = (json.dumps(linea, ensure_ascii=False, sort_keys=True) + "\n").encode()
    with indice.open("ab") as f:
        if f.tell() and not _acaba_bien(indice):
            f.write(b"\n")  # a crash cut the last line: it stays apart, unreadable
        f.write(datos)
    ops.fsync_file(indice)
    ops.fsync_directory(carpeta)


def _acaba_bien(ruta: Path) -> bool:
    with ruta.open("rb") as f:
        f.seek(-1, 2)
        return f.read(1) == b"\n"


def guarda(carpeta: Path, fuente: str, cuerpo: bytes, ops: FileOps) -> str:
    """Keeps an answer and returns its name. What is already there is never replaced: the same
    bytes are the same file, and a damaged one stays, with another beside it."""
    base = f"{fuente}_{hashlib.sha256(cuerpo).hexdigest()}"
    nombre, copia = f"{base}.gz", 1
    while (carpeta / nombre).exists():
        if _contiene(carpeta / nombre, cuerpo):
            # Whoever wrote it may have died before assuring it.
            ops.fsync_file(carpeta / nombre)
            ops.fsync_directory(carpeta)
            return nombre
        copia += 1
        nombre = f"{base}-{copia}.gz"
    temporal = carpeta / f".{nombre}.tmp"
    ops.write(temporal, gzip.compress(cuerpo, mtime=0))
    ops.fsync_file(temporal)
    ops.rename(temporal, carpeta / nombre)
    ops.fsync_directory(carpeta)
    return nombre


def _contiene(ruta: Path, cuerpo: bytes) -> bool:
    try:
        with gzip.open(ruta) as f:
            return f.read(len(cuerpo) + 1) == cuerpo
    except (OSError, EOFError, zlib.error):
        return False


def _de(guardado: Any, fuente: Fuente) -> Mapping[str, Any]:
    """What is kept of a source. Nothing, if it is damaged or was learnt from another address."""
    try:
        if guardado["url"] == fuente.url and int(guardado["fallos"]) >= 0:
            instantes = [guardado["siguiente"]]
            if guardado.get("no_antes") is not None:
                instantes.append(guardado["no_antes"])
            if any(datetime.fromisoformat(x).tzinfo is None for x in instantes):
                return {}
            return dict(guardado)
    except (KeyError, TypeError, ValueError):
        pass
    return {}


async def ronda(
    raiz: Path,
    lista: Sequence[Fuente],
    cliente: httpx.AsyncClient,
    *,
    ahora: Callable[[], datetime] = lambda: datetime.now(UTC),
    libre: Callable[[Path], int] = lambda ruta: shutil.disk_usage(ruta).free,
    ops: FileOps = REAL,
) -> tuple[int, int]:
    """Asks the sources that are due. Returns how many it asked and how many failed."""
    if libre(raiz) < LIBRE:
        raise OSError(f"menos de {LIBRE} bytes libres: no se guarda nada")
    ruta = raiz / "estado.json"
    try:
        estados = read_json(ruta)
    except (FileNotFoundError, ValueError):
        estados = {}  # everything is asked again; a repeated answer does no harm
    if not isinstance(estados, dict):
        estados = {}
    turno = asyncio.Semaphore(A_LA_VEZ)

    async def una(fuente: Fuente) -> bool | None:
        """Whether its answer was good, or None if it was not due."""
        async with turno:
            antes = ahora()
            estado = _de(estados.get(fuente.nombre), fuente)
            if not toca(estado, antes):
                return None
            r: Respuesta | None = None
            fallo = ""
            try:
                r = await pide(cliente, fuente, estado)
            except (httpx.HTTPError, TimeoutError, ValueError) as error:
                fallo = type(error).__name__
            recibida = ahora()
        # From here on nothing waits: what follows is whole before another answer is looked at.
        linea: dict[str, Any] = {
            "fuente": fuente.nombre,
            "pedida": to_rfc3339(antes),
            "recibida": to_rfc3339(recibida),
        }
        nuevo: dict[str, Any] = {**estado, "url": fuente.url, "no_antes": None}
        bien = False
        carpeta = raiz / f"{recibida:%Y-%m-%d}"
        if not carpeta.is_dir():
            carpeta.mkdir()
            ops.fsync_directory(raiz)
        if r is None:
            linea["fallo"] = fallo
        else:
            linea["codigo"] = r.codigo
            hasta = no_antes(r.cabeceras.get("retry-after"), recibida)
            nuevo["no_antes"] = None if hasta is None else to_rfc3339(hasta)
            if r.codigo == 304 and "sha256" in estado:
                bien = True
                linea["sha256"] = estado["sha256"]  # what it says has not changed
            elif r.codigo == 200:
                bien = True
                huella = hashlib.sha256(r.cuerpo).hexdigest()
                linea |= {"sha256": huella, "bytes": len(r.cuerpo)}
                if huella != estado.get("sha256"):
                    linea["archivo"] = guarda(carpeta, fuente.nombre, r.cuerpo, ops)
                nuevo |= {
                    "sha256": huella,
                    "etag": r.cabeceras.get("etag"),
                    "modificado": r.cabeceras.get("last-modified"),
                }
        nuevo["fallos"] = 0 if bien else int(estado.get("fallos", 0)) + 1
        nuevo["siguiente"] = to_rfc3339(antes + espera(fuente, nuevo["fallos"]))
        anota(carpeta, linea, ops)
        estados[fuente.nombre] = nuevo
        write_json(ruta, estados, ops)
        return bien

    hechas = await asyncio.gather(*(una(fuente) for fuente in lista))
    return sum(x is not None for x in hechas), sum(x is False for x in hechas)
