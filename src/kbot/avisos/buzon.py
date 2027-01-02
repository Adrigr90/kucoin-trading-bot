"""The mailbox between who looks and who sends (``02`` §13.3.2).

A notice is a file, already in words. Its name comes from what it tells, so looking twice at the
same thing gives the same name, and it is written once. It waits in ``pendientes`` until Telegram
takes it; then it is moved to ``enviados``, which also says, for 30 days, what was already told.

The one that looks is the owner of the folders, and the one that sends, of their group. What the
first has not finished writing is in a folder of its own (``aparte``), where the other could not
put a link in its way; and of what the other may write, it only looks at the names."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, get_args

from kbot.core.clock import from_rfc3339, to_rfc3339
from kbot.upload.durable import REAL, FileOps

Nivel = Literal["critica", "aviso", "informativa"]
NIVELES: Final[tuple[str, ...]] = get_args(Nivel)
PENDIENTES: Final = "pendientes"
ENVIADOS: Final = "enviados"
RECHAZADOS: Final = "rechazados"
CARPETAS: Final = (PENDIENTES, ENVIADOS, RECHAZADOS)
LATIDO: Final = "latido.json"  # that the one that looks ended well, and when
LLENO: Final = 1000  # notices that wait: from there on, none is written
GUARDADOS: Final = timedelta(days=30)
TOPE: Final = 64 * 1024  # bytes of a notice
NOMBRE: Final = re.compile(r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}\.json")
CAMPOS: Final = frozenset({"version", "clave", "nivel", "at", "texto"})


class AvisoIlegible(ValueError):
    """The file is not a notice."""


class MalConfigurado(ValueError):
    """What one of the two programs was given is not valid. It does not say what it was given."""


@dataclass(frozen=True, slots=True)
class Aviso:
    clave: str
    nivel: Nivel
    at: datetime  # of what it tells, not of when it was written
    texto: str

    @property
    def nombre(self) -> str:
        huella = hashlib.sha256(self.clave.encode()).hexdigest()[:32]
        return f"{self.at.astimezone(UTC):%Y%m%dT%H%M%S%f}Z-{huella}.json"

    def datos(self) -> bytes:
        said = {
            "version": 1, "clave": self.clave, "nivel": self.nivel, "at": to_rfc3339(self.at),
            "texto": self.texto,
        }  # fmt: skip
        return (json.dumps(said, ensure_ascii=False, sort_keys=True) + "\n").encode()

    @classmethod
    def de(cls, datos: bytes) -> Aviso:
        try:
            said = json.loads(datos)
            if said.keys() != CAMPOS or said["version"] != 1 or said["nivel"] not in NIVELES:
                raise AvisoIlegible("no tiene los campos de un aviso")
            clave, texto = said["clave"], said["texto"]
            if not isinstance(clave, str) or not isinstance(texto, str) or not texto.strip():
                raise AvisoIlegible("no dice nada")
            return cls(clave, said["nivel"], from_rfc3339(said["at"]), texto)
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
            raise AvisoIlegible(type(error).__name__) from error


@dataclass(frozen=True, slots=True)
class Buzon:
    raiz: Path
    aparte: Path | None = None  # of the one that writes, in the same file system
    ops: FileOps = REAL

    def nombres(self, carpeta: str) -> list[str]:
        """The notices of a folder, from the oldest one. What a cut left half written is none."""
        found = (path.name for path in (self.raiz / carpeta).iterdir())
        return sorted(name for name in found if NOMBRE.fullmatch(name))

    def lleno(self) -> bool:
        return len(self.nombres(PENDIENTES)) >= LLENO

    def tiene(self, nombre: str) -> bool:
        return any((self.raiz / carpeta / nombre).exists() for carpeta in CARPETAS)

    def deja(self, avisos: Iterable[Aviso]) -> int:
        """Writes those that are in no folder yet; they are on the disk when it returns. The
        folder is assured also if they were there: whoever wrote them may have died before."""
        avisos = list(avisos)
        if not avisos:
            return 0
        if self.aparte is None:
            raise ValueError("el buzón se ha abierto solo para enviar")
        carpeta, nuevos = self.raiz / PENDIENTES, 0
        for aviso in avisos:
            if self.tiene(aviso.nombre):
                continue
            aparte = self.aparte / "aviso.tmp"
            self.ops.write(aparte, aviso.datos())
            self.ops.fsync_file(aparte)
            self.ops.rename(aparte, carpeta / aviso.nombre)
            nuevos += 1
        self.ops.fsync_directory(carpeta)
        return nuevos

    def lee(self, nombre: str, carpeta: str = PENDIENTES) -> Aviso:
        path = self.raiz / carpeta / nombre
        with path.open("rb") as file:
            datos = file.read(TOPE + 1)
        if len(datos) > TOPE:
            raise AvisoIlegible("demasiado grande")
        return Aviso.de(datos)

    def pasa(self, nombres: Iterable[str], carpeta: str) -> None:
        """Out of those that wait. Each folder is assured once they have all been moved."""
        for nombre in nombres:
            self.ops.rename(self.raiz / PENDIENTES / nombre, self.raiz / carpeta / nombre)
        self.ops.fsync_directory(self.raiz / carpeta)
        self.ops.fsync_directory(self.raiz / PENDIENTES)

    def limpia(self, ahora: datetime) -> int:
        """Forgets what was sent, or refused, and was left here more than 30 days ago. Not by its
        name: what happened long before it could be told has just been told."""
        limite, olvidados = (ahora - GUARDADOS).timestamp(), 0
        for carpeta in (ENVIADOS, RECHAZADOS):
            for nombre in self.nombres(carpeta):
                path = self.raiz / carpeta / nombre
                if path.stat().st_mtime < limite:
                    path.unlink()
                    olvidados += 1
        return olvidados


__all__ = ["ENVIADOS", "LATIDO", "LLENO", "PENDIENTES", "RECHAZADOS", "Aviso", "AvisoIlegible",
           "Buzon", "MalConfigurado", "Nivel"]  # fmt: skip
