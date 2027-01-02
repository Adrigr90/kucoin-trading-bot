"""What the reader of the sealed history tells whoever keeps the account (``02`` §12.9.3), and the
form in which it says it. **There is nothing else:** for each day, the weights of A; for each week,
the contracts of C and the two sizes. Who writes it cannot put anything more in it, and who reads
it refuses what it does not know.

A file for each run of the reader, kept as the captures are: compressed, under its fingerprint, and
with its line in the index of the day."""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from kbot.core.clock import to_rfc3339
from kbot.sombra.captura import PERPETUO
from kbot.sombra.toma import indice, numero

FUENTE: Final = "decide"
FORMATO: Final = 1


class NoSonDecisiones(Exception):
    """A file that is not what its line says, or that says something else."""


@dataclass(frozen=True)
class Semana:
    toma: str  # the fingerprint of the daily one with which it was decided
    compra: tuple[str, ...]
    vende: tuple[str, ...]
    ka: Decimal
    kc: Decimal


@dataclass(frozen=True)
class Decisiones:
    """The weights of A for each day, and with which toma; and what is of each week, by its
    Monday."""

    dias: Mapping[date, tuple[str, Mapping[str, Decimal]]] = field(default_factory=dict)
    semanas: Mapping[date, Semana] = field(default_factory=dict)


@dataclass(frozen=True)
class Lectura:
    """What is written of each reading of the history, also if nothing new comes out of it."""

    version: str
    cuando: datetime
    desde: date  # the first candle that was read and the last one
    hasta: date
    contratos: int
    huella: str


def escribe(lectura: Lectura, suyas: Decisiones) -> bytes:
    """The bytes of a run. A number goes with all the digits that it has."""
    lineas: list[Mapping[str, Any]] = [{
        "decide": FORMATO, "version": lectura.version, "cuando": to_rfc3339(lectura.cuando),
        "desde": lectura.desde.isoformat(), "hasta": lectura.hasta.isoformat(),
        "contratos": lectura.contratos, "huella": lectura.huella,
    }]  # fmt: skip
    for dia, (toma, pesos) in sorted(suyas.dias.items()):
        cifras = {s: str(w) for s, w in sorted(pesos.items())}
        lineas.append({"dia": dia.isoformat(), "toma": toma, "pesos": cifras})
    for lunes, x in sorted(suyas.semanas.items()):
        lineas.append({
            "lunes": lunes.isoformat(), "toma": x.toma, "compra": list(x.compra),
            "vende": list(x.vende), "kA": str(x.ka), "kC": str(x.kc),
        })  # fmt: skip
    lineas.append({"fin": "entera"})
    return b"".join((json.dumps(x, ensure_ascii=False) + "\n").encode() for x in lineas)


def _cifra(dicho: Any) -> Decimal:
    valor = numero(dicho) if isinstance(dicho, str) else None
    if valor is None or not 0 <= valor <= 1:
        raise NoSonDecisiones("una cifra que no está entre cero y uno")
    return valor


def _contratos(dicho: Any) -> tuple[str, ...]:
    """By their names and once each: in any other order, it would say something else of them."""
    if not isinstance(dicho, list) or not all(
        isinstance(x, str) and PERPETUO.fullmatch(x) for x in dicho
    ):
        raise NoSonDecisiones("un contrato que no es un perpetuo")
    if dicho != sorted(set(dicho)):
        raise NoSonDecisiones("los contratos no van por su nombre, o hay uno repetido")
    return tuple(dicho)


def _solo(linea: Mapping[str, Any], *campos: str) -> list[Any]:
    if linea.keys() != set(campos):
        raise NoSonDecisiones(f"campos de más o de menos: {sorted(linea)}")
    return [linea[x] for x in campos]


def de_los_bytes(cuerpo: bytes) -> tuple[str, Decisiones]:
    """The version that decided, and what it says."""
    try:
        cabeza, *medio, fin = (json.loads(x) for x in cuerpo.splitlines())
        campos = ("decide", "version", "cuando", "desde", "hasta", "contratos", "huella")
        formato, version, *_ = _solo(cabeza, *campos)
        if formato != FORMATO or not isinstance(version, str) or fin != {"fin": "entera"}:
            raise NoSonDecisiones("otro formato, o no está entera")
        dias, semanas = {}, {}
        for linea in medio:
            if "dia" in linea:
                dia, toma, pesos = _solo(linea, "dia", "toma", "pesos")
                _contratos(list(pesos))
                dias[date.fromisoformat(dia)] = (toma, {s: _cifra(w) for s, w in pesos.items()})
            else:
                lunes, toma, compra, vende, ka, kc = _solo(
                    linea, "lunes", "toma", "compra", "vende", "kA", "kC"
                )
                semanas[date.fromisoformat(lunes)] = Semana(
                    toma, _contratos(compra), _contratos(vende), _cifra(ka), _cifra(kc)
                )
    except (ValueError, TypeError, AttributeError) as error:
        raise NoSonDecisiones(type(error).__name__) from None
    return version, Decisiones(dias, semanas)


def lee(carpeta: Path, version: str) -> Decisiones:
    """All that a version has decided, day after day. What two runs say of the same one has to be
    the same; what another version said is not looked at."""
    dias: dict[date, tuple[str, Mapping[str, Decimal]]] = {}
    semanas: dict[date, Semana] = {}
    for linea in indice(carpeta):
        if linea["fuente"] != FUENTE:
            continue
        cuerpo = gzip.decompress(Path(linea["ruta"]).read_bytes())
        if hashlib.sha256(cuerpo).hexdigest() != linea["sha256"]:
            raise NoSonDecisiones(f"{linea['archivo']}: no es lo que dice su línea")
        suya, dice = de_los_bytes(cuerpo)
        if suya == version:
            _junta(dias, dice.dias)
            _junta(semanas, dice.semanas)
    return Decisiones(dict(sorted(dias.items())), dict(sorted(semanas.items())))


def _junta[T](todas: dict[date, T], unas: Mapping[date, T]) -> None:
    for dia, dice in unas.items():
        if todas.setdefault(dia, dice) != dice:
            raise NoSonDecisiones(f"{dia}: dos lecturas dicen cosas distintas")
