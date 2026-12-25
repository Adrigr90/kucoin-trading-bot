"""What the watchdog has open, over its local register (``02`` §7.7.7 and §7.7.8).

**A case** is a breach, or something that may have been lost, until it ends in the base. It knows
what has happened to it, and which of it is on the disk. The order of its lines is always the same:
the breach, its action, and the result; or that the F4 saw it too.

**The register is its memory:** a new process builds from it the cases that the one before left
open. While the disk does not write, they stay here, and ``anotar`` tries again: what goes to the
base does not wait for it, but the round is not closed (F5E6-05)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from kbot.capa.actuaciones import Infraccion, sin_evidencia
from kbot.watchdog.registro import Linea, Registro, RegistroError

SIN_EVIDENCIA = "sin_evidencia"


class OtraCuenta(Exception):
    """The register is of another account."""


@dataclass
class Caso:
    infraccion: Infraccion | None  # None: something that may have been lost, of ``origen``
    origen: str | None = None
    causa: str | None = None  # of its action; None while it is not one
    estado: str | None = None  # how it ended: ``atendida``, or the state of its action
    # what is on the disk
    linea: str | None = None  # the fingerprint of the line of the breach
    anotada: bool = False  # its action

    def peticion(self, cuenta: int) -> str:
        """The request of its action."""
        if self.infraccion is None:
            return sin_evidencia(cuenta, self.origen or "")
        if self.causa is None:
            raise ValueError("a breach that is not an action yet")
        return self.infraccion.peticion(self.causa)

    def actuacion(self, cuenta: int) -> str:
        """The identity of its action."""
        return hashlib.sha256(self.peticion(cuenta).encode()).hexdigest()

    @property
    def paradas(self) -> tuple[str, ...]:
        return () if self.infraccion is None else self.infraccion.paradas


class Cuaderno:
    def __init__(self, registro: Registro, cuenta: int) -> None:
        self.registro, self.cuenta = registro, cuenta
        self.casos: list[Caso] = []
        breaches = {x.huella: x for x in registro.lineas() if x.clase == "infraccion"}
        if any(x.datos["cuenta"] != cuenta for x in breaches.values()):
            raise OtraCuenta(f"the register is not of the account {cuenta}")
        self.casos += [self._abierta(x) for x in registro.infracciones()]
        for x in registro.pendientes():
            line = breaches.get(x.datos.get("infraccion", ""))
            if line is None:  # of something lost; or its breach is, and this is another one
                origen = x.datos.get("origen")
                self.casos.append(self._perdida(origen or x.huella, anotada=origen is not None))
            else:
                case = self._abierta(line)
                if case.infraccion is not None:  # its snapshot is there
                    case.causa, case.anotada = x.datos["causa"], True
                self.casos.append(case)
        self.casos += [self._perdida(origen) for origen in registro.sin_evidencia()]

    def _abierta(self, line: Linea) -> Caso:
        """The case of a breach that a line tells. Without its snapshot nobody can repeat it: it
        is something lost, of that line."""
        try:
            photo = self.registro.foto(line.datos["foto_sha256"]).decode()
        except RegistroError:
            return self._perdida(line.huella, linea=line.huella)
        return Caso(Infraccion(line.datos, photo), linea=line.huella)

    @staticmethod
    def _perdida(origen: str, linea: str | None = None, anotada: bool = False) -> Caso:
        return Caso(None, origen, SIN_EVIDENCIA, linea=linea, anotada=anotada)

    def vista(self, infraccion: Infraccion) -> None:
        """A breach that was just seen, but for the halts that another case already has."""
        found = infraccion.salvo({name for case in self.casos for name in case.paradas})
        if found is not None:
            self.casos.append(Caso(found))

    def anotar(self) -> None:
        """Everything that the cases know, on the disk; the ones that ended are over.
        ``RegistroError`` if something could not be written: then, from there, the next time."""
        for case in list(self.casos):
            self._anotar(case)
            if case.estado is not None:
                self.casos.remove(case)

    def _anotar(self, case: Caso) -> None:
        write = self.registro.anotar
        if case.linea is None and case.infraccion is not None:
            self.registro.guardar_foto(case.infraccion.foto.encode())
            case.linea = write("infraccion", case.infraccion.datos).huella
        if case.causa is not None and not case.anotada:
            said: Mapping[str, Any] = {
                "actuacion": case.actuacion(self.cuenta),
                "causa": case.causa,
                **({"infraccion": case.linea} if case.linea is not None else {}),
                **({"origen": case.origen} if case.origen is not None else {}),
            }
            write("actuacion", said)
            case.anotada = True
        if case.estado is None:
            return
        if case.causa is None:
            write("atendida", {"infraccion": case.linea})
        else:
            write("resultado", {"actuacion": case.actuacion(self.cuenta), "estado": case.estado})


__all__ = ["Caso", "Cuaderno", "OtraCuenta"]
