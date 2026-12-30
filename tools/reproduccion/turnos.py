"""Several programs over one base with a simulated clock, one at a time (``02`` §7.8.6).

Each program is a thread with a clock of its own (``Programa``, a ``Reloj``), whose ``dormir`` gives
up the turn. ``Planificador`` gives it to the one that has to wake up first, and of several at the
same hour, to the first one said. **The clock moves only between two turns,** when nobody works,
but for a microsecond before each statement: two writes in a row do not have the same hour, as in
the server, and what comes out is the same in every run."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cache
from typing import Any, Final, NoReturn

import psycopg
from psycopg import sql

from tools.reproduccion.reloj import EPOCA, MICRO, RelojBase, horas_de_verdad

PARAMETROS: Final = re.compile(r"%(?:%|\(\w+\)[sbt]|[sbt])")  # those of psycopg
ATASCO_S: Final = 120.0  # of the machine: a turn does not wait for anybody


class Atascado(Exception):
    """A program does not give back its turn."""


class HoraDeVerdad(Exception):
    """A program sends a statement that reads the real clock, or that would find it."""


@cache
def _mira(query: str) -> None:
    if found := horas_de_verdad(PARAMETROS.sub(lambda m: "%" if m[0] == "%%" else "$1", query)):
        raise HoraDeVerdad(f"{'; '.join(found)}: {query[:200]}")


class _Fin(BaseException):
    """What takes a program out of its wait when it is over."""


@dataclass(eq=False)
class Programa:
    """A program, and its clock (``kbot.core.systemd.Reloj``)."""

    plan: Planificador
    nombre: str
    cuerpo: Callable[[Programa], None]
    despierta: datetime
    turno: threading.Event = field(default_factory=threading.Event)
    acabado: bool = False
    error: BaseException | None = None
    muere: bool = False
    # what looks at each statement that it is going to send: a test may stop it there
    ante: Callable[[str], None] | None = None
    hilo: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self.hilo = threading.Thread(target=self._corre, name=self.nombre, daemon=True)

    def ahora(self) -> datetime:
        return self.plan.reloj.ahora

    def tic(self) -> float:
        return (self.ahora() - EPOCA).total_seconds()

    def dormir(self, segundos: float) -> None:
        if segundos > 0:
            self.hasta(self.ahora() + max(timedelta(seconds=segundos), MICRO))

    def hasta(self, instante: datetime) -> None:
        if self.muere:
            raise _Fin  # from what it does on its way out
        self.despierta = instante
        self.turno.clear()
        self.plan.libre.set()
        self.turno.wait()
        if self.muere:
            raise _Fin

    def muere_ya(self) -> NoReturn:
        """In the middle of what it was doing, as whoever is killed."""
        self.muere = True
        raise _Fin

    def parado(self) -> bool:
        return self.plan.parando

    def _corre(self) -> None:
        self.turno.wait()
        try:
            if not self.muere:
                self.cuerpo(self)
        except _Fin:
            pass
        except BaseException as error:
            self.error = error
        self.acabado = True
        self.plan.libre.set()


@dataclass
class Planificador:
    reloj: RelojBase
    programas: list[Programa] = field(default_factory=list)
    libre: threading.Event = field(default_factory=threading.Event)
    parando: bool = False
    actual: Programa | None = None  # the one that has the turn

    def programa(self, nombre: str, cuerpo: Callable[[Programa], None]) -> Programa:
        made = Programa(self, nombre, cuerpo, self.reloj.ahora)
        self.programas.append(made)
        made.hilo.start()
        return made

    def corre(self, hasta: datetime) -> None:
        """Turns until that hour. A program that fails stops everything."""
        while alive := [p for p in self.programas if not p.acabado]:
            following = min(alive, key=lambda p: p.despierta)
            if following.despierta >= hasta:
                break
            if following.despierta > self.reloj.ahora:
                self.reloj.pon(following.despierta)
            self._da(following)
        if hasta > self.reloj.ahora:
            self.reloj.pon(hasta)

    def _da(self, programa: Programa) -> None:
        self.libre.clear()
        self.actual = programa
        programa.turno.set()
        if not self.libre.wait(ATASCO_S):
            raise Atascado(programa.nombre)
        if programa.error is not None:
            raise programa.error

    def mata(self, programa: Programa) -> None:
        """It does nothing else, wherever it was."""
        programa.muere = True
        programa.turno.set()
        programa.hilo.join(ATASCO_S)

    def acaba(self) -> None:
        for programa in self.programas:
            self.mata(programa)

    def cursor(self) -> type[psycopg.Cursor[Any]]:
        """For the connections of the programs: a microsecond before each statement, and none that
        reads the real clock."""
        reloj = self.reloj

        def antes(query: Any) -> None:
            text = query.as_string() if isinstance(query, sql.Composable) else query
            text = text.decode() if isinstance(text, bytes) else str(text)
            _mira(text)
            if self.actual is not None and self.actual.ante is not None:
                self.actual.ante(text)
            reloj.adelanta()

        class Cursor(psycopg.Cursor[Any]):
            def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
                antes(query)
                return super().execute(query, *args, **kwargs)

            def executemany(self, query: Any, *args: Any, **kwargs: Any) -> None:
                antes(query)
                super().executemany(query, *args, **kwargs)

            def copy(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
                antes(statement)
                return super().copy(statement, *args, **kwargs)

            def stream(self, query: Any, *args: Any, **kwargs: Any) -> Any:
                antes(query)
                return super().stream(query, *args, **kwargs)

        return Cursor


__all__ = ["Atascado", "HoraDeVerdad", "Planificador", "Programa"]
