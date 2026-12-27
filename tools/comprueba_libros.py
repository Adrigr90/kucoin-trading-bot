"""Measure SK1 (02 §7.10.5): are the levels of Kraken's book that its checksum does not cover the
same through two connections at once? Read only, public, and apart from the service.

    python -m tools.comprueba_libros --segundos 3600 PF_XBTUSD PF_ETHUSD ...

Several messages in a row may carry the same Kraken time, so what is compared is the book at the
end of each **group**, the messages of a contract with one time, once a later one closes it in
both connections (F5K1-07). What cannot be compared is counted apart, neither equal nor different.
A single difference refutes SK1; none proves nothing of the books already recorded.

It ends with 0 if every contract was measured and is equal, 1 with a difference and 2 if some
contract has no measure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.request
from collections import Counter
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from kbot.kraken.libro import LibroError, LibroLocal
from kbot.kraken.traductor import PROFUNDIDAD_L50, SEGUNDO_NS, a_ns
from kbot.kraken.ws import Conexion, Suscripcion
from kbot.kucoin.ws import ConnectionPacer

NIVELES = 50
LADOS = (0, 1)
# A time may go back some ms: a group is compared once both connections are this far past it.
MARGEN_NS = SEGUNDO_NS
INSTRUMENTOS = "https://futures.kraken.com/derivatives/api/v3/instruments"


@dataclass
class _Lado:
    """What one connection says of one contract."""

    hora: int | None = None  # the greatest one seen
    abierto: bool = False  # whether the group of that time may be compared
    cerrados: dict[int, Hashable] = field(default_factory=dict)  # by time, the book at its end


@dataclass
class Medida:
    iguales: int = 0
    distintos: list[int] = field(default_factory=list)  # their times
    aparte: Counter[str] = field(default_factory=Counter)  # what is not compared, by its cause

    @property
    def dice(self) -> str:
        if self.distintos:
            return "distinto"
        return "igual" if self.iguales else "sin medida"


class Comparador:
    """The books of two connections, group by group. Without I/O nor clock."""

    def __init__(self, contratos: Iterable[str]) -> None:
        self.medidas = {c: Medida() for c in contratos}
        self._lados = {(lado, c): _Lado() for lado in LADOS for c in self.medidas}
        self._fuera: dict[str, list[tuple[int, int]]] = {c: [] for c in self.medidas}

    def llega(self, lado: int, contrato: str, hora: int, libro: Callable[[], Hashable]) -> None:
        """A change of that time is about to be applied; ``libro`` gives the book before it."""
        state = self._lados[lado, contrato]
        if state.hora is None:
            raise ValueError(f"{contrato}: a change before its snapshot")
        if hora < state.hora:  # which changes each time has is not known from there on
            self._fuera[contrato].append((hora, state.hora))
            state.abierto = False
            return
        if hora == state.hora:
            return
        if state.abierto:
            state.cerrados[state.hora] = libro()
        state.hora, state.abierto = hora, True
        self._compara(contrato, state.hora - MARGEN_NS)

    def empieza(self, lado: int, contrato: str, hora: int) -> None:
        """A snapshot, the first one or after a hole. Its own group is not compared: nothing
        says that it has every change of its time."""
        state = self._lados[lado, contrato]
        self.pierde(lado, contrato)
        if state.hora is not None and hora < state.hora:
            self._fuera[contrato].append((hora, state.hora))
        state.hora = hora if state.hora is None else max(hora, state.hora)

    def pierde(self, lado: int, contrato: str) -> None:
        """The book of that connection is no longer known: its last group never closes."""
        state = self._lados[lado, contrato]
        if state.abierto:
            self.medidas[contrato].aparte["sin cerrar"] += 1
        state.abierto = False

    def termina(self) -> dict[str, Medida]:
        for contrato in self.medidas:
            for lado in LADOS:
                self.pierde(lado, contrato)
            self._compara(contrato, None)
        return self.medidas

    def _compara(self, contrato: str, hasta: int | None) -> None:
        """The groups closed in both up to ``hasta``, and out of memory with them."""
        one, other = (self._lados[lado, contrato] for lado in LADOS)
        if hasta is not None:
            if one.hora is None or other.hora is None:
                return
            hasta = min(hasta, one.hora - MARGEN_NS, other.hora - MARGEN_NS)
        medida, fuera = self.medidas[contrato], self._fuera[contrato]
        times = {h for s in (one, other) for h in s.cerrados if hasta is None or h <= hasta}
        for hora in sorted(times):
            mine, theirs = one.cerrados.pop(hora, None), other.cerrados.pop(hora, None)
            if any(a <= hora <= b for a, b in fuera):
                medida.aparte["la hora retrocede"] += 1
            elif mine is None or theirs is None:
                medida.aparte["en una sola conexión"] += 1
            elif mine == theirs:
                medida.iguales += 1
            else:
                medida.distintos.append(hora)


class Fuente:
    """One of the two connections: its books, checked with Kraken's checksum."""

    def __init__(
        self, lado: int, decimales: dict[str, tuple[int, int]], comparador: Comparador
    ) -> None:
        self.lado, self.decimales, self.comparador = lado, decimales, comparador
        self.libros: dict[str, LibroLocal] = {}
        self.sumas: dict[str, int] = {}
        self.estados: Counter[str] = Counter()
        self.conexion = Conexion(
            [Suscripcion("book", c, PROFUNDIDAD_L50) for c in decimales],
            on_message=self.mensaje,
            on_state=self.estado,
            pacer=ConnectionPacer(min_interval=0),
        )

    def estado(self, state: str, _at: datetime, _detail: str) -> None:
        self.estados[state] += 1
        if state == "disconnected":
            for contrato in list(self.libros):
                self._tira(contrato)

    def mensaje(self, message: dict[str, Any], _at: datetime) -> None:
        for row in message["data"]:
            contrato = row["symbol"]
            try:
                self._aplica(contrato, row, message["type"] == "snapshot")
            except LibroError:
                self.estados["libro repetido"] += 1
                self._tira(contrato)
                self.conexion.repite([contrato])

    def _aplica(self, contrato: str, row: dict[str, Any], snapshot: bool) -> None:
        hora = a_ns(row["timestamp"])
        if snapshot:
            self.libros[contrato] = LibroLocal(PROFUNDIDAD_L50, *self.decimales[contrato])
            self.comparador.empieza(self.lado, contrato, hora)
        elif contrato not in self.libros:
            return  # of a book thrown away
        else:
            self.comparador.llega(self.lado, contrato, hora, lambda: self._comprobado(contrato))
        self.libros[contrato].aplica(row["bids"], row["asks"])
        self.sumas[contrato] = int(row["checksum"])

    def _comprobado(self, contrato: str) -> Hashable:
        libro = self.libros[contrato]
        if libro.suma() != self.sumas[contrato]:
            raise LibroError("the checksum does not match")
        return hash(repr(libro.niveles(NIVELES)))

    def _tira(self, contrato: str) -> None:
        self.libros.pop(contrato, None)
        self.comparador.pierde(self.lado, contrato)


def _decimales(value: Any) -> int:
    exponent = Decimal(str(value)).normalize().as_tuple().exponent
    return max(0, -int(exponent))


def _contratos(nombres: list[str]) -> dict[str, tuple[int, int]]:
    with urllib.request.urlopen(INSTRUMENTOS, timeout=20) as answer:
        listed = {i["symbol"]: i for i in json.load(answer)["instruments"]}
    return {
        n: (
            _decimales(listed[n]["tickSize"]),
            max(0, int(listed[n]["contractValueTradePrecision"])),
        )
        for n in nombres
    }


async def mide(nombres: list[str], segundos: float) -> tuple[dict[str, Medida], list[Fuente]]:
    decimales = _contratos(nombres)
    comparador = Comparador(decimales)
    fuentes = [Fuente(lado, decimales, comparador) for lado in LADOS]
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        for fuente in fuentes:
            tasks.create_task(fuente.conexion.run(stop))
        await asyncio.sleep(segundos)
        stop.set()
    return comparador.termina(), fuentes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--segundos", type=float, default=60.0)
    parser.add_argument("contratos", nargs="+")
    given = parser.parse_args(argv)
    medidas, fuentes = asyncio.run(mide(given.contratos, given.segundos))
    for contrato, m in medidas.items():
        apart = ", ".join(f"{cause}: {n}" for cause, n in sorted(m.aparte.items()))
        print(f"{contrato}: {m.dice}; iguales {m.iguales}, distintos {len(m.distintos)}; {apart}")
        for hora in m.distintos[:5]:
            print(f"  distinto en {hora} ns")
    for fuente in fuentes:
        print(f"conexión {fuente.lado}: {dict(fuente.estados)}")
    said = {m.dice for m in medidas.values()}
    return 1 if "distinto" in said else 2 if "sin medida" in said else 0


if __name__ == "__main__":
    sys.exit(main())
