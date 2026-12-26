"""``svc-watchdog`` (``02`` §7.7.6 to §7.7.8): a round every 15 s, and between two of them the cases
that are open and the alerts, each 2 s.

**A round** opens on the disk before it looks at the account, and closes when all that it saw is
written there. In between it looks at the other services and evaluates the account by itself. A
round that cannot be opened looks at nothing; one that cannot be closed is still the same one,
until the disk writes.

**A case** (``cuaderno``) is a breach, or something that may have been lost. It is written before
its action goes to the base, and its action does not wait for a disk that fails. A breach waits for
what ``svc-risk`` does, up to 30 s.

**It beats** at the end of a round that looked at the account, was closed, and left no case open.
Without its beat nobody approves an entry: this is what puts its actions before anything else when
the base comes back (PR5 and PR11).

**The loop goes on from one session to the next** with its cases: without the base, what was seen
is written and its round is closed. What only the base has begins again with each session."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

import structlog

from kbot.capa.actuaciones import Causa, Infraccion
from kbot.procesos.comun import VIVO, Averias, ConexionPerdida, Reloj
from kbot.watchdog.cuaderno import Caso, Cuaderno
from kbot.watchdog.registro import RegistroError

log = structlog.get_logger("kbot.procesos")

RONDA_S: Final = 15.0  # between the beginnings of two rounds
CASOS_S: Final = 2.0  # between two looks at the open cases, and at the alerts


class Tareas(Protocol):
    """What it does over the base, each thing in its own transaction (``tareas_watchdog``)."""

    def observar(self) -> Infraccion | None:
        """A look at the account. An error, if it could not be evaluated."""

    def desenlace(self, infraccion: Infraccion) -> Literal["atendida"] | Causa | None: ...

    def actuar(self, peticion: str, foto: str | None) -> str:
        """The state of the action."""

    def vigilar(self) -> None:
        """Tells the services that are stopped, and the data that does not come."""

    def alertas(self) -> Sequence[str]:
        """Takes some alerts of the queue: their keys. None: there are no more."""

    def latir(self) -> None: ...


@dataclass
class Bucle:
    """One for the whole process. ``servir`` is one session of it."""

    cuaderno: Cuaderno
    reloj: Reloj
    avisar: Callable[[str], None]
    abierta: bool = False  # its round, on the disk
    caida: bool = field(init=False)  # the base, as the register tells it

    def __post_init__(self) -> None:
        told = [x.clase for x in self.cuaderno.registro.lineas() if x.clase in ("caida", "vuelta")]
        self.caida = bool(told) and told[-1] == "caida"

    def servir(self, tareas: Tareas, averias: Averias) -> None:
        """Until it is told to stop, or the connection is lost."""
        self._base(False)
        turn = Turno(self, tareas, averias)
        try:
            while not self.reloj.parado():
                began = self.reloj.tic()
                turn.ronda()
                self.avisar(VIVO)
                while not self.reloj.parado() and (left := began + RONDA_S - self.reloj.tic()) > 0:
                    self.reloj.dormir(min(CASOS_S, left))
                    turn.casos()
                    turn.alertas()
                    self.avisar(VIVO)
        except ConexionPerdida:
            self.cerrar()  # what it saw does not depend on the base
            raise

    def perdida(self, error: Exception) -> None:
        """The base is not there: told once, until it comes back."""
        self._base(True, error=f"{type(error).__name__}: {error}"[:300])

    def _base(self, caida: bool, **said: Any) -> None:
        if caida != self.caida and self.anotar("caida" if caida else "vuelta", said):
            self.caida = caida

    def anotar(self, clase: str, said: dict[str, Any]) -> bool:
        """A line that nothing depends on. Whether it is written."""
        try:
            self.cuaderno.registro.anotar(clase, said)
        except RegistroError as error:
            log.error("registro", clase=clase, dicho=said, error=str(error))
            return False
        return True

    def cerrar(self) -> bool:
        """Whether there is no round open, and everything that was seen is on the disk."""
        try:
            self.cuaderno.anotar()
            if self.abierta:
                self.cuaderno.registro.cerrar_ronda()
                self.abierta = False
        except RegistroError as error:
            log.error("registro", error=str(error))
            return False
        return True


@dataclass
class Turno:
    """What a session does of the loop."""

    bucle: Bucle
    tareas: Tareas
    averias: Averias

    def ronda(self) -> None:
        self.casos()
        self.averias.intentar("servicios", 0.0, self.tareas.vigilar)
        looked = self.bucle.cerrar() and self._mirar()
        self.casos()
        if self.bucle.cerrar() and looked and not self.bucle.cuaderno.casos:
            self.averias.intentar("latido", 0.0, self.tareas.latir)

    def _mirar(self) -> bool:
        """Whether it looked at the account, in a round that was opened before."""
        if self.averias.intentar("registro", 0.0, self._abrir) is None:
            return False

        def look() -> bool:
            found = self.tareas.observar()
            if found is not None:
                self.bucle.cuaderno.vista(found)
            return True

        return self.averias.intentar("observar", 0.0, look) is not None

    def _abrir(self) -> bool:
        self.bucle.cuaderno.registro.abrir_ronda()
        self.bucle.abierta = True
        return True

    # -- the cases --------------------------------------------------------------------------------

    def casos(self) -> None:
        for case in list(self.bucle.cuaderno.casos):
            self.averias.intentar("caso", 0.0, lambda c=case: self._caso(c))
        self.averias.intentar("registro", 0.0, self.bucle.cuaderno.anotar)

    def _caso(self, case: Caso) -> None:
        if case.estado is not None:
            return  # only the disk is missing
        if case.causa is None and case.infraccion is not None:
            found = self.tareas.desenlace(case.infraccion)
            if found is None:
                return
            if found == "atendida":
                case.estado = found
                return
            case.causa = found
        # on the disk before it goes to the base; and if the disk fails, it goes all the same
        self.averias.intentar("registro", 0.0, self.bucle.cuaderno.anotar)
        photo = None if case.infraccion is None else case.infraccion.foto
        case.estado = self.tareas.actuar(case.peticion(self.bucle.cuaderno.cuenta), photo)
        log.warning("actuacion", causa=case.causa, estado=case.estado)

    # -- the alerts -------------------------------------------------------------------------------

    def alertas(self) -> None:
        for key in self.averias.intentar("alertas", 0.0, self.tareas.alertas) or ():
            self.bucle.anotar("alerta", {"clave": key})


__all__ = ["Bucle", "Tareas", "Turno"]
