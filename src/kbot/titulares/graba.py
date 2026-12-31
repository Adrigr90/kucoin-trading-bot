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
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import shutil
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
TOPE: Final = 4 * 1024 * 1024  # bytes of an answer, once decompressed
PLAZO: Final = 20.0  # seconds for each step of a question, and for the whole answer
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
    if not salida or len({f.nombre for f in salida}) != len(salida):
        raise FuentesError("sin fuentes, o con un nombre repetido")
    return salida


def espera(fuente: Fuente, fallos: int, pedido: str | None, ahora: datetime) -> timedelta:
    """How long until the next question: longer after each failure in a row, and never less than
    the source asks for."""
    propia: timedelta = min(fuente.cada * 2 ** min(fallos, 10), max(MAXIMO, fuente.cada))
    if pedido is None:
        return propia
    try:
        suya = (
            timedelta(seconds=int(pedido))
            if pedido.isascii() and pedido.isdigit()
            else parsedate_to_datetime(pedido).astimezone(UTC) - ahora
        )
    except (ValueError, OverflowError):
        return propia
    return max(propia, min(suya, timedelta(days=1)))


@dataclass(frozen=True, slots=True)
class Respuesta:
    codigo: int
    cuerpo: bytes
    cabeceras: Mapping[str, str]


def pide(cliente: httpx.Client, fuente: Fuente, estado: Mapping[str, Any]) -> Respuesta:
    """One question. A redirection is not followed: the address is the approved one."""
    cabeceras = {
        nombre: estado[clave]
        for nombre, clave in (("If-None-Match", "etag"), ("If-Modified-Since", "modificado"))
        if estado.get(clave)
    }
    limite = datetime.now(UTC) + timedelta(seconds=PLAZO)
    with cliente.stream("GET", fuente.url, headers=cabeceras) as r:
        cuerpo = bytearray()
        for trozo in r.iter_bytes(65536):
            cuerpo += trozo
            if len(cuerpo) > TOPE:
                raise ValueError("respuesta demasiado grande")
            if datetime.now(UTC) > limite:
                raise ValueError("respuesta demasiado lenta")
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


def guarda(carpeta: Path, nombre: str, cuerpo: bytes, ops: FileOps) -> None:
    temporal, final = carpeta / f".{nombre}.tmp", carpeta / nombre
    ops.write(temporal, gzip.compress(cuerpo, mtime=0))
    ops.fsync_file(temporal)
    ops.rename(temporal, final)
    ops.fsync_directory(carpeta)


def _de(guardado: Any, fuente: Fuente) -> Mapping[str, Any]:
    """What is kept of a source. Nothing, if it is damaged or was learnt from another address."""
    try:
        if guardado["url"] == fuente.url and int(guardado["fallos"]) >= 0:
            datetime.fromisoformat(guardado["siguiente"]).astimezone(UTC)
            return dict(guardado)
    except (KeyError, TypeError, ValueError):
        pass
    return {}


def ronda(
    raiz: Path,
    lista: Sequence[Fuente],
    cliente: httpx.Client,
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
    pedidas = malas = 0
    for fuente in lista:
        antes = ahora()
        estado = _de(estados.get(fuente.nombre), fuente)
        if estado and antes + HOLGURA < datetime.fromisoformat(estado["siguiente"]) <= (
            antes + timedelta(days=1, minutes=1)  # further away, the clock went back
        ):
            continue
        pedidas += 1
        linea: dict[str, Any] = {"fuente": fuente.nombre, "pedida": to_rfc3339(antes)}
        nuevo: dict[str, Any] = {**estado, "url": fuente.url}
        pedido = None
        try:
            r = pide(cliente, fuente, estado)
            recibida = ahora()
            linea |= {"recibida": to_rfc3339(recibida), "codigo": r.codigo}
            pedido = r.cabeceras.get("retry-after")
            bien = r.codigo == 200 or (r.codigo == 304 and "sha256" in estado)
        except (httpx.HTTPError, ValueError) as error:
            recibida = ahora()
            linea |= {"recibida": to_rfc3339(recibida), "fallo": type(error).__name__}
            bien = False
        carpeta = raiz / f"{recibida:%Y-%m-%d}"
        if not carpeta.is_dir():
            carpeta.mkdir()
            ops.fsync_directory(raiz)
        if bien and r.codigo == 200:
            huella = hashlib.sha256(r.cuerpo).hexdigest()
            linea |= {"sha256": huella, "bytes": len(r.cuerpo)}
            if huella != estado.get("sha256"):
                nombre = f"{recibida:%H%M%S%f}_{fuente.nombre}.gz"
                guarda(carpeta, nombre, r.cuerpo, ops)
                linea["archivo"] = nombre
            nuevo |= {
                "sha256": huella,
                "etag": r.cabeceras.get("etag"),
                "modificado": r.cabeceras.get("last-modified"),
            }
        nuevo["fallos"] = 0 if bien else int(estado.get("fallos", 0)) + 1
        proxima = antes + espera(fuente, nuevo["fallos"], pedido, recibida)
        nuevo["siguiente"] = to_rfc3339(proxima)
        malas += not bien
        anota(carpeta, linea, ops)
        estados[fuente.nombre] = nuevo
        write_json(ruta, estados, ops)
    return pedidas, malas
