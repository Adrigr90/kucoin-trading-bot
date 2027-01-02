"""The version that was approved, and nothing else, decides and counts (``02`` §12.9.1 and §12.9.3).

``config/sombra/congelado.json`` is written once, after the code is approved and tagged: the tag,
the day it starts, and the fingerprint of every file that has a part in the result. Who would read
the sealed history, decide with it or make the account looks here first: without that file, or if
one of the others is not the same, it does nothing."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

RAIZ: Final = Path(__file__).resolve().parents[3]
RUTA: Final = "config/sombra/congelado.json"
CARPETA: Final = "src/kbot/sombra"
NUMEROS: Final = "config/sombra/cartera66.json"
ESPECIFICACION: Final = "docs/especificacion/02_Especificacion_vigente.md"
SECCION: Final = f"{ESPECIFICACION}#12.9"
# What the modules of this folder load of the rest (a test looks at it with all of them loaded).
DE_FUERA: Final = (
    "src/kbot/__init__.py",
    "src/kbot/core/__init__.py",
    "src/kbot/core/clock.py",
    "src/kbot/core/disco.py",
    "src/kbot/titulares/__init__.py",
    "src/kbot/titulares/graba.py",
    "src/kbot/upload/__init__.py",
    "src/kbot/upload/durable.py",
)


class SinCongelar(Exception):
    """It is not the approved version, or there is none yet."""


@dataclass(frozen=True)
class Congelado:
    etiqueta: str
    arranque: date


def huella(contenido: bytes) -> str:
    """The same one with the line ends of Windows and with those of the server."""
    return hashlib.sha256(contenido.replace(b"\r\n", b"\n")).hexdigest()


def seccion(especificacion: bytes) -> bytes:
    """What §12.9 says, from its heading to the next one of its level or above."""
    texto = especificacion.replace(b"\r\n", b"\n")
    m = re.search(rb"^### 12\.9 .*?(?=^##? |^### |\Z)", texto, re.MULTILINE | re.DOTALL)
    if m is None:
        raise SinCongelar("la especificación no tiene §12.9")
    return m[0]


def huellas(raiz: Path) -> dict[str, str]:
    """Of everything that has a part in the result, as it is now."""
    suyos = sorted(f"{CARPETA}/{x.name}" for x in (raiz / CARPETA).glob("*.py"))
    salida = {x: huella((raiz / x).read_bytes()) for x in (*suyos, *DE_FUERA, NUMEROS)}
    return salida | {SECCION: huella(seccion((raiz / ESPECIFICACION).read_bytes()))}


def lee(raiz: Path = RAIZ) -> Congelado:
    """The frozen version, if it is this one."""
    try:
        dicho: Any = json.loads((raiz / RUTA).read_bytes())
        etiqueta, arranque, suyas = dicho["etiqueta"], dicho["arranque"], dicho["archivos"]
        congelado = Congelado(str(etiqueta), date.fromisoformat(arranque))
    except FileNotFoundError:
        raise SinCongelar(f"no hay {RUTA}: el protocolo no está congelado") from None
    except (ValueError, KeyError, TypeError) as error:
        raise SinCongelar(f"{RUTA}: {type(error).__name__}") from None
    if (cambian := distintos(suyas, huellas(raiz))) or not etiqueta:
        raise SinCongelar(f"no es la versión {etiqueta!r}: {', '.join(cambian)}")
    return congelado


def solo_lo_congelado(raiz: Path = RAIZ) -> None:
    """Everything of the bot that this program has loaded is of this tree, and is frozen."""
    suyos = {(raiz / x).resolve() for x in huellas(raiz)}
    for nombre, modulo in sorted(sys.modules.items()):
        ruta = getattr(modulo, "__file__", None)
        if nombre.partition(".")[0] == "kbot" and (
            ruta is None or Path(ruta).resolve() not in suyos
        ):
            raise SinCongelar(f"ha cargado {nombre}, que no está en la versión")


def distintos(unas: Mapping[str, str], otras: Mapping[str, str]) -> list[str]:
    return sorted(x for x in unas.keys() | otras.keys() if unas.get(x) != otras.get(x))
