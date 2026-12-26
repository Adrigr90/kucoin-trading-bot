"""The local register of the watchdog (``02`` §7.7.8): what it did and saw, also without
PostgreSQL.

**A chain.** Each line is the canonical JSON (§5.7) of a fact, with its number, the fingerprint of
the line before it and its own. A line changed, taken away or moved breaks it. It says nothing
against who writes the whole file again.

**A fact is there or it is not.** ``anotar`` returns once the line is on the disk. A crash in the
middle leaves a last line without its end: nobody acted on it, so it is set aside. Any other
break is not repaired: the file stays as it is and a new one begins, which names it.

**A file that is there may not be on the disk yet** (F5E6B-03): whoever made it could fail, or die,
before the folder was assured, and a power cut would take the file away with all that was added to
it. So nothing is confirmed on a file until this process has assured its folder.

**The round.** Before it looks at the account, the watchdog opens its round on the disk, and closes
it when all that it saw is written. It is one block, made once and written again in its place, so
a full disk does not stop it. A process that finds the last one open knows that the one before it
may have seen something that is not here (F5E6-05). It also names the last line of the chain, so
that whole lines taken from its end are missed.

**Two processes write,** the watchdog and the alert of systemd, one at a time: each takes the
lock, reads what the other left and adds its line after it."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import time
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from kbot.core.clock import to_rfc3339
from kbot.core.jcs import canonicalize
from kbot.kucoin.ratelimit import RestBudgetInUse, acquire_machine_lock, release_machine_lock
from kbot.upload.durable import REAL, FileOps

NOMBRE: Final = re.compile(r"registro-([1-9][0-9]*)\.jsonl")
PRIMERA: Final = "0" * 64  # what the first line of the first file has before it
ESPERA: Final = 5.0  # seconds for the lock: the other process holds it for one line
BLOQUE: Final = 512  # bytes of the file of the round: one sector
CAMPOS: Final = frozenset({"anterior", "at", "clase", "datos", "huella", "numero"})


class RegistroError(Exception):
    """The line is not on the disk: nothing that needs it may happen."""


@dataclass(frozen=True, slots=True)
class Linea:
    numero: int
    clase: str
    datos: Mapping[str, Any]
    huella: str


@dataclass(frozen=True, slots=True)
class Rotura:
    """The first line of a file that does not follow the ones before it."""

    archivo: str
    linea: int
    motivo: str


@dataclass(frozen=True, slots=True)
class Ronda:
    """The last round, and the last line of the chain when it was written."""

    n: int
    abierta: bool
    archivo: str
    linea: int  # 0: no line in that file yet
    huella: str

    def bloque(self) -> bytes:
        body = {
            "n": self.n, "abierta": self.abierta, "archivo": self.archivo, "linea": self.linea,
            "huella": self.huella,
        }  # fmt: skip
        raw = canonicalize({**body, "propia": _sha(canonicalize(body))})
        return raw.ljust(BLOQUE - 1) + b"\n"

    @classmethod
    def de(cls, bloque: bytes) -> Ronda | None:
        """The round of a block; None if it was cut in the middle of a write."""
        try:
            said = json.loads(bloque)
            found = cls(said["n"], said["abierta"], said["archivo"], said["linea"], said["huella"])
            return found if found.bloque() == bloque else None
        except (ValueError, KeyError, TypeError):
            return None


@dataclass(slots=True)
class Cadena:
    """What a file says up to where it holds: ``hasta`` is the byte after its last good line."""

    archivo: Path
    anterior: str | None = None  # what its first line has before it: of the file before it
    lineas: list[Linea] = field(default_factory=list)
    hasta: int = 0
    rotura: Rotura | None = None

    @property
    def ultima(self) -> str | None:
        return self.lineas[-1].huella if self.lineas else self.anterior


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _linea(numero: int, at: str, clase: str, datos: Mapping[str, Any], anterior: str) -> bytes:
    body = {"numero": numero, "at": at, "clase": clase, "datos": datos, "anterior": anterior}
    return canonicalize({**body, "huella": _sha(canonicalize(body))})


def _sigue(cadena: Cadena, raw: bytes) -> str | None:
    """Take the line into the chain, if it is the one that follows; or say why it is not."""
    try:
        said = json.loads(raw)
        if not isinstance(said, dict) or said.keys() != CAMPOS:
            return "no tiene los campos de una línea"
        if canonicalize(said) != raw:
            return "no es JSON canónico"
    except (ValueError, RecursionError):  # JcsError is one
        return "no es JSON canónico"
    huella = said.pop("huella")
    if huella != _sha(canonicalize(said)):
        return "su huella no es la suya"
    if cadena.ultima is not None and said["anterior"] != cadena.ultima:
        return "no sigue a la anterior"
    if said["numero"] != len(cadena.lineas) + 1:
        return "no lleva el número siguiente"
    if not cadena.lineas:
        cadena.anterior = said["anterior"]
    cadena.lineas.append(Linea(said["numero"], said["clase"], said["datos"], huella))
    cadena.hasta += len(raw) + 1
    return None


def _leer(cadena: Cadena) -> bytes:
    """Take the lines after ``hasta`` into the chain; what is left is a line without its end."""
    with cadena.archivo.open("rb") as handle:
        handle.seek(cadena.hasta)
        data = handle.read()
    while (end := data.find(b"\n")) >= 0:
        if (motivo := _sigue(cadena, data[:end])) is not None:
            cadena.rotura = Rotura(cadena.archivo.name, len(cadena.lineas) + 1, motivo)
            break
        data = data[end + 1 :]
    return data


def archivos(carpeta: Path) -> list[Path]:
    """The files of the register, from the first one."""
    found = [(int(m[1]), p) for p in carpeta.iterdir() if (m := NOMBRE.fullmatch(p.name))]
    return [p for _, p in sorted(found)]


def leer(carpeta: Path) -> tuple[list[Cadena], list[Rotura]]:
    """Every chain, up to where it holds, and every break, without writing anything. A last line
    without its end is no break: it is what a crash leaves. A file that does not name the one
    before it is, and its own lines still count."""
    cadenas, roturas, anterior = [], [], PRIMERA
    for n, archivo in enumerate(archivos(carpeta), 1):
        cadena = Cadena(archivo)
        _leer(cadena)
        if archivo.name != f"registro-{n}.jsonl":
            roturas.append(Rotura(f"registro-{n}.jsonl", 0, "falta el archivo"))
        elif cadena.lineas and cadena.anterior != anterior:
            roturas.append(Rotura(archivo.name, 1, "no nombra al archivo anterior"))
        if cadena.rotura is not None:
            roturas.append(cadena.rotura)
        cadenas.append(cadena)
        anterior = _sha(archivo.read_bytes())
    return cadenas, roturas


def falta(ronda: Ronda, cadenas: Sequence[Cadena]) -> list[Rotura]:
    """A break, if the line that the round names is not in the chain."""
    lineas = next((c.lineas for c in cadenas if c.archivo.name == ronda.archivo), [])
    if ronda.linea == 0 or any(x.huella == ronda.huella for x in lineas):
        return []
    return [Rotura(ronda.archivo, ronda.linea, "falta la línea que nombra la última ronda")]


def _dicha(rotura: Rotura) -> dict[str, Any]:
    return {"archivo": rotura.archivo, "linea": rotura.linea, "motivo": rotura.motivo}


def foto(carpeta: Path, huella: str) -> bytes:
    """The photo with that fingerprint, checked."""
    try:
        data = gzip.decompress((carpeta / "fotos" / f"{huella}.json.gz").read_bytes())
    except (OSError, EOFError, zlib.error) as error:  # the last one, a stream that is damaged
        raise RegistroError(f"{huella}: {error}") from error
    if _sha(data) != huella:
        raise RegistroError(f"{huella}: the photo is not the one of its name")
    return data


class Registro:
    """The register of a folder. It is opened by reading it whole."""

    def __init__(self, carpeta: Path, reloj: Callable[[], datetime], ops: FileOps = REAL) -> None:
        self.carpeta, self.reloj, self.ops = carpeta, reloj, ops
        self.cadenas: list[Cadena] = []
        self.roturas: list[Rotura] = []  # those that no line told before it was opened
        self.ronda = Ronda(0, False, "registro-1.jsonl", 0, PRIMERA)
        self.interrumpida: str | None = None  # the round that the process before left open
        self.sin_asegurar = True  # a name of the folder may not be on the disk yet
        with self._tomado():
            try:
                self.cadenas, roturas = leer(carpeta)
                roturas += self._leer_ronda()
                dichas = self._roturas_dichas()
                self.roturas = [r for r in roturas if _dicha(r) not in dichas]
                cadena = self._al_dia()  # this writes that of the last file
                for rotura in self.roturas:
                    if _dicha(rotura) not in self._roturas_dichas():
                        self._escribir(cadena, "rotura", _dicha(rotura))
            except OSError as error:
                raise RegistroError(str(error)) from error

    def _roturas_dichas(self) -> list[Mapping[str, Any]]:
        return [x.datos for x in self.lineas() if x.clase == "rotura"]

    def _leer_ronda(self) -> list[Rotura]:
        """Take the last round; a break, if the line that it names is not in the chain."""
        path = self.carpeta / "ronda"
        if not path.exists():
            if self.cadenas:  # it was made with the register, before its first line
                self.interrumpida = self.cadenas[-1].ultima
            else:
                self._crear_ronda(self.ronda)
            return []
        bloque = path.read_bytes()
        ronda = Ronda.de(bloque)
        if ronda is None or ronda.abierta:
            self.interrumpida = _sha(bloque)
        if ronda is None:
            return []
        self.ronda = ronda
        return falta(ronda, self.cadenas)

    def _crear_ronda(self, ronda: Ronda) -> None:
        temporary = self.carpeta / ".ronda.tmp"
        self.ops.write(temporary, ronda.bloque())
        self.ops.fsync_file(temporary)
        self.sin_asegurar = True
        self.ops.rename(temporary, self.carpeta / "ronda")
        self._asegurar()

    def _asegurar(self) -> None:
        """The names of the folder, on the disk: also those that another left there."""
        if self.sin_asegurar:
            self.ops.fsync_directory(self.carpeta)
            self.sin_asegurar = False

    def _escribir_ronda(self, abierta: bool) -> None:
        with self._tomado():
            try:
                cadena = self._al_dia()
                ronda = Ronda(
                    self.ronda.n + abierta,
                    abierta,
                    cadena.archivo.name,
                    len(cadena.lineas),
                    cadena.ultima or PRIMERA,
                )
                path = self.carpeta / "ronda"
                if path.exists():
                    with path.open("r+b") as handle:  # in its place: it takes no new block
                        handle.write(ronda.bloque())
                    self.ops.fsync_file(path)
                    self._asegurar()
                else:
                    self._crear_ronda(ronda)
            except OSError as error:
                raise RegistroError(f"ronda: {error}") from error
        self.ronda = ronda

    def abrir_ronda(self) -> int:
        """Say on the disk that the watchdog is about to look. Until it does, it does not look;
        and while something may have been lost, it needs its action first."""
        if self.sin_evidencia():
            raise RegistroError("something was lost, and no action says so yet")
        self._escribir_ronda(True)
        return self.ronda.n

    def cerrar_ronda(self) -> None:
        """Say that all that the round saw is written."""
        self._escribir_ronda(False)

    def sin_evidencia(self) -> tuple[str, ...]:
        """What may have been lost and has no action yet: the breaks and the round that a dead
        process left open. An action answers for one with its ``origen``."""
        dichas = {x.datos.get("origen") for x in self.lineas() if x.clase == "actuacion"}
        found = [x.huella for x in self.lineas() if x.clase == "rotura"]
        if self.interrumpida is not None:
            found.append(self.interrumpida)
        return tuple(x for x in found if x not in dichas)

    def infracciones(self) -> tuple[Linea, ...]:
        """Those seen that did not end yet: in an action, or because the F4 saw it too. None is
        withdrawn for what a later snapshot shows (02 §7.7.7)."""
        finales = ("actuacion", "atendida")
        hechas = {x.datos.get("infraccion") for x in self.lineas() if x.clase in finales}
        return tuple(x for x in self.lineas() if x.clase == "infraccion" and x.huella not in hechas)

    @contextmanager
    def _tomado(self) -> Iterator[None]:
        limite = time.monotonic() + ESPERA
        while True:
            try:
                fd = acquire_machine_lock(self.carpeta / "registro.lock")
                break
            except (RestBudgetInUse, OSError) as error:
                if time.monotonic() >= limite:
                    raise RegistroError(f"the register is taken: {error}") from error
                time.sleep(0.02)
        try:
            yield
        finally:
            release_machine_lock(fd)

    def _escribir(self, cadena: Cadena, clase: str, datos: Mapping[str, Any]) -> Linea:
        """Add a line at the end of the chain. If a step fails it is taken back; if that fails
        too, the line may be there, and whoever reads it next counts on it."""
        anterior = cadena.ultima or PRIMERA
        at = to_rfc3339(self.reloj())
        raw = _linea(len(cadena.lineas) + 1, at, clase, datos, anterior)
        if not cadena.lineas:
            self.sin_asegurar = True
        try:
            with cadena.archivo.open("ab") as handle:
                handle.write(raw + b"\n")
            self.ops.fsync_file(cadena.archivo)
            self._asegurar()
        except OSError as error:
            if cadena.archivo.exists():
                os.truncate(cadena.archivo, cadena.hasta)
            raise RegistroError(f"{cadena.archivo.name}: {error}") from error
        if (motivo := _sigue(cadena, raw)) is not None:
            raise RegistroError(f"{cadena.archivo.name}: the line just written {motivo}")
        return cadena.lineas[-1]

    def _al_dia(self) -> Cadena:
        """The chain where the next line goes, with what the other process added."""
        for archivo in archivos(self.carpeta)[len(self.cadenas) :]:
            self.cadenas.append(Cadena(archivo))
        if not self.cadenas:
            self.cadenas.append(Cadena(self.carpeta / "registro-1.jsonl"))
        cadena = self.cadenas[-1]
        if not cadena.archivo.exists():
            return cadena
        if not cadena.lineas:  # the other process may have begun it, and not finished
            self.sin_asegurar = True
        if cadena.rotura is None and (resto := _leer(cadena)) and cadena.rotura is None:
            aparte = self.carpeta / f"{cadena.archivo.stem}.cortada-{cadena.hasta}"
            self.sin_asegurar = True
            self.ops.write(aparte, resto)
            self.ops.fsync_file(aparte)
            self._asegurar()
            os.truncate(cadena.archivo, cadena.hasta)
            self.ops.fsync_file(cadena.archivo)
            self._escribir(cadena, "corte", {"bytes": len(resto), "huella": _sha(resto)})
        if (rotura := cadena.rotura) is not None:
            siguiente = self.carpeta / f"registro-{len(self.cadenas) + 1}.jsonl"
            cadena = Cadena(siguiente, _sha(cadena.archivo.read_bytes()))
            self._escribir(cadena, "rotura", _dicha(rotura))
            self.cadenas.append(cadena)
        return cadena

    def anotar(self, clase: str, datos: Mapping[str, Any]) -> Linea:
        """Write a fact. When it returns, it is on the disk."""
        with self._tomado():
            try:
                return self._escribir(self._al_dia(), clase, datos)
            except OSError as error:
                raise RegistroError(str(error)) from error

    def lineas(self) -> Iterator[Linea]:
        """Every line that holds, in order."""
        for cadena in self.cadenas:
            yield from cadena.lineas

    def pendientes(self) -> tuple[Linea, ...]:
        """The actions without their result: they may have had their effect or not."""
        hechas = {x.datos["actuacion"] for x in self.lineas() if x.clase == "resultado"}
        found = {x.datos["actuacion"]: x for x in self.lineas() if x.clase == "actuacion"}
        return tuple(x for name, x in found.items() if name not in hechas)

    def guardar_foto(self, foto: bytes) -> str:
        """Keep the photo of an action, once, before its line. Its name is its fingerprint. One that
        is there already is not written again, but its folder is assured."""
        huella = _sha(foto)
        fotos = self.carpeta / "fotos"
        target = fotos / f"{huella}.json.gz"
        try:
            if not fotos.exists():
                self.sin_asegurar = True
                fotos.mkdir(mode=0o700)
            if not self._esta(huella):
                temporary = fotos / f".{huella}.tmp"
                self.ops.write(temporary, gzip.compress(foto, mtime=0))
                self.ops.fsync_file(temporary)
                self.ops.rename(temporary, target)
            self.ops.fsync_directory(fotos)
            self._asegurar()
        except OSError as error:
            raise RegistroError(f"{target.name}: {error}") from error
        return huella

    def _esta(self, huella: str) -> bool:
        try:
            self.foto(huella)
        except RegistroError:
            return False
        return True

    def foto(self, huella: str) -> bytes:
        return foto(self.carpeta, huella)


__all__ = [
    "Cadena",
    "Linea",
    "Registro",
    "RegistroError",
    "Ronda",
    "Rotura",
    "falta",
    "foto",
    "leer",
]
