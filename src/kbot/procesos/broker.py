"""``svc-broker`` (``02`` §7.7.5): one round after another over the lives of the account.

**A round** gives a step of the closed lives that are not released yet (of all of them if the
account is half settled; if not, of one, by turns) and of each open one, all up to the batch that
was the last when it began; then it declares how far the stops are supervised, and beats. The first
round of a session is its recovery: it is like any other.

**What can be consumed does not wait for the round:** it is looked at before each step, and every
250 ms in the pause.

**What the owner asks about a result** (§7.6.6) goes first in each round, in a step of its own:
it expires in a few minutes, and a closed life may wait longer for its turn.

**A life that fails** leaves nothing written, is told once and is tried again each minute. The
others go on, but the account stays half settled and its mark stays where it was: without
entries, until somebody looks at it. The same if it runs out of work in what is settled."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final, Protocol

from kbot.capa.alimento import Corte
from kbot.procesos.comun import VIVO, Averias, Reloj

MIRADA_S: Final = 0.25  # between two looks at what can be consumed
RONDA_S: Final = 1.0  # between the beginnings of two rounds, at least
PAUSA_TOPE_S: Final = 3.0  # [R] the pause is as long as the round, and never more
BARRIDO_S: Final = 60.0
REINTENTO_VIDA_S: Final = 60.0
REINTENTO_S: Final = 1.0


class Agotada(Exception):
    """A life whose settled line does not fit in its limit of work."""


@dataclass(frozen=True)
class Plan:
    """What a round finds when it begins."""

    lote: Corte
    medias: bool  # whether the account is half settled
    cerradas: tuple[str, ...]  # the ones that are not released, the longest without a step first
    abiertas: tuple[str, ...]  # and these, in the same order


class Tareas(Protocol):
    """What a round does, each thing in its own transaction (``tareas_broker``)."""

    def plan(self) -> Plan | None:
        """None: there is no batch yet."""

    def pendientes(self) -> Sequence[str]:
        """The intents that can be consumed, in their order."""

    def consumir(self, intencion: str) -> None: ...

    def paso(self, vida: str, lote: Corte) -> None:
        """``Agotada`` if what is settled does not fit; any other error, nothing is written."""

    def peticiones(self) -> Sequence[str]:
        """What the owner asked about a result and has no end yet, in its order."""

    def resolver(self, peticion: str) -> None:
        """The step of its life, and its end (§7.6.6). It fails like any other step."""

    def confirmar(self) -> None:
        """That the steps so far are committed, for the measure of how long they took."""

    def supervisar(self, lote: Corte) -> bool:
        """Whether the round is whole."""

    def sin_asentar(self) -> None:
        """Tells the orders that should have been settled already."""

    def barrer(self) -> None:
        """The reservations that expired, and those that ended before anything acted."""

    def latir(self, estado: str) -> None: ...


@dataclass
class Bucle:
    tareas: Tareas
    reloj: Reloj
    averias: Averias
    avisar: Callable[[str], None]
    barrido: float = field(default=float("-inf"))  # the last one

    def servir(self) -> None:
        while not self.reloj.parado():
            began = self.reloj.tic()
            self.ronda()
            self.pausa(began)

    def ronda(self) -> None:
        self.confirmar()  # before anything else, those that another session left
        self.resolver()  # what expires in a few minutes does not wait for its turn
        plan = self.averias.intentar("ronda", REINTENTO_S, self.tareas.plan)
        whole = None
        if plan is not None:
            for vida in self._turno(plan):
                if self.reloj.parado():
                    return
                self.consumir()
                self._paso(vida, plan.lote)
                self.avisar(VIVO)
            lote = plan.lote
            whole = self.averias.intentar(
                "marca", REINTENTO_S, lambda: self.tareas.supervisar(lote)
            )
            self.averias.intentar("sin_asentar", REINTENTO_S, self.tareas.sin_asentar)
        if self.reloj.tic() - self.barrido >= BARRIDO_S:
            self.averias.intentar("barrido", REINTENTO_S, self.tareas.barrer)
            self.barrido = self.reloj.tic()
        state = "sin_lote" if plan is None else "completa" if whole else "a_medias"
        self.averias.intentar("latido", REINTENTO_S, lambda: self.tareas.latir(state))
        self.avisar(VIVO)

    def resolver(self) -> None:
        asked = self.averias.intentar("peticiones", REINTENTO_S, self.tareas.peticiones)
        for peticion in asked or ():
            que = f"peticion:{peticion}"
            if self.reloj.parado():
                return
            if not self.averias.espera(que):
                self.consumir()
                self.averias.intentar(que, REINTENTO_S, lambda p=peticion: self.tareas.resolver(p))
                self.confirmar()
                self.avisar(VIVO)

    def _turno(self, plan: Plan) -> tuple[str, ...]:
        """The lives of the round, in its order. One that failed waits for its time."""
        closed = [v for v in plan.cerradas if not self.averias.espera(_vida(v))]
        opened = [v for v in plan.abiertas if not self.averias.espera(_vida(v))]
        return (*(closed if plan.medias else closed[:1]), *opened)

    def _paso(self, vida: str, lote: Corte) -> None:
        self.averias.intentar(_vida(vida), REINTENTO_VIDA_S, lambda: self.tareas.paso(vida, lote))
        self.confirmar()

    def confirmar(self) -> None:
        if not self.averias.espera("confirmar"):
            self.averias.intentar("confirmar", REINTENTO_S, self.tareas.confirmar)

    def consumir(self) -> None:
        for intent in self.averias.intentar("consumo", REINTENTO_S, self.tareas.pendientes) or ():
            que = f"consumo:{intent}"
            if not self.averias.espera(que):
                self.averias.intentar(que, REINTENTO_S, lambda i=intent: self.tareas.consumir(i))

    def pausa(self, began: float) -> None:
        """Until the next round, without leaving what can be consumed alone."""
        lasted = self.reloj.tic() - began
        until = max(began + RONDA_S, began + lasted + min(lasted, PAUSA_TOPE_S))
        while not self.reloj.parado():
            self.consumir()
            left = until - self.reloj.tic()
            if left <= 0:
                return
            self.reloj.dormir(min(MIRADA_S, left))


def _vida(reserva: str) -> str:
    return f"vida:{reserva}"


__all__ = ["Agotada", "Bucle", "Plan", "Tareas"]
