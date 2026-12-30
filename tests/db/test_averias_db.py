"""The model of failures of the watchdog (02 §7.7.11; F5-A8 and F5-A9): random worlds over
PostgreSQL with the loop of ``svc-watchdog`` and its register, ``svc-risk`` and the entries of the
broker. The price of a life falls and comes back; in between anybody dies at any statement, loses
its connection or fails to write, and the base goes.

**The oracle does not ask the F4** whether there was a breach: a life that lost 40 % is one, in an
account with everything settled and supervised, and it knows at which looks of the watchdog the
price was down.

The rules, as "PRn | what failed", are those of 02 §7.7.11: PR5, PR6, PR7 and PR11."""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.capa import actuaciones
from kbot.capa.actuaciones import Infraccion, Vigia
from kbot.kucoin.ratelimit import RestBudgetInUse
from kbot.procesos.comun import Averias, ConexionPerdida, abrir
from kbot.procesos.tareas_riesgo import TareasRiesgo
from kbot.procesos.tareas_watchdog import TareasWatchdog
from kbot.procesos.watchdog import Bucle, Turno
from kbot.upload.durable import FileOps
from kbot.watchdog.__main__ import verificar
from kbot.watchdog.cuaderno import Cuaderno
from kbot.watchdog.registro import Registro, RegistroError
from tests.db.conftest import BASE
from tests.db.test_actuaciones_db import Guardia
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_intenciones_db import Connect
from tests.db.test_recuperacion_db import Dormido, Dos, Fragil
from tests.db.test_resultados import call, check
from tests.unit.risk.support import LIMITS

pytestmark = pytest.mark.db

SEC = timedelta(seconds=1)
PASOS = 30
# The limit stays in the state until the end of the day: no world is so long.
VISTA_POR_LA_F4 = """
SELECT EXISTS (
    SELECT 1 FROM trading.risk_states s
    WHERE s.paper_account_id = %s AND s.state::jsonb ->> 'daily_limit_until' IS NOT NULL
)
"""
# Of an action that the owner had already resolved then, nothing is left.
ACTUADA = """
SELECT EXISTS (
    SELECT 1 FROM ops.watchdog_actions a
    WHERE a.paper_account_id = %s
      AND (a.cause = 'sin_evidencia' OR a.request::jsonb -> 'paradas' ? 'limite_diario')
      AND NOT EXISTS (
          SELECT 1 FROM ops.watchdog_action_states s
          WHERE s.action_id = a.action_id AND s.state = 'resuelta' AND s.recorded_at < %s
      )
)
"""


class Doble(Guardia):
    """The life is of one contract, and the entries of the other."""

    MESA = Dos
    mesa: Dos


@dataclass
class Disco(FileOps):
    """The disk of the register: it fails when it is told to."""

    falla: Callable[[], bool]

    def fsync_file(self, path: Path) -> None:
        if self.falla():
            raise OSError("the disk does not write")


@dataclass
class Vigilante(TareasWatchdog):
    """What the watchdog does, and the oracle that looks at it."""

    mundo: Mundo | None = None

    def observar(self) -> Infraccion | None:
        w = self.mundo
        assert w is not None
        w.mirando = w.guardia.mesa.now() if w.bajo else None
        found = super().observar()
        w.vista()
        return found

    def latir(self) -> None:
        w = self.mundo
        assert w is not None
        w.a_salvo("PR11", "a beat")
        super().latir()
        w.latidos += 1


@dataclass
class Mundo:
    guardia: Doble
    connect: Connect
    stack: ExitStack[None]
    rng: random.Random
    host: str
    registro: Path
    bajo: bool = False
    # when it is not down: with the life at a loss there is no other entry, and at a gain there is a
    # new peak, so the state of the watchdog is no longer the last one
    alto: str = "103"
    miradas: list[datetime] = field(default_factory=list)  # those with the price down
    mirando: datetime | None = None  # one that did not come back
    bucle: Bucle | None = None
    vigia: Vigilante | None = None
    riesgo: TareasRiesgo | None = None
    calma: bool = False
    latidos: int = 0
    aprobadas: int = 0
    fallos: list[str] = field(default_factory=list)

    @property
    def paper(self) -> int:
        return self.guardia.paper

    # what the oracle says

    def a_salvo(self, rule: str, cuando: str) -> None:
        """Every look with the price down is in the state of the F4 or in an action."""
        conn = self.guardia.mesa.conn
        if self.en_el_estado():
            return
        for at in self.miradas:
            if not call(conn, ACTUADA, self.paper, at):
                # not an assertion: the loop would take it for a failure of the task
                self.fallos.append(f"{rule} | {cuando}, and what was seen at {at} is nowhere")

    def en_el_estado(self) -> bool:
        return bool(call(self.guardia.mesa.conn, VISTA_POR_LA_F4, self.paper))

    def mira(self) -> None:
        if self.fallos:
            raise AssertionError(self.fallos[0])

    def vista(self) -> None:
        """A look ended; or its process did, and nobody knows what it saw."""
        if self.mirando is not None:
            self.miradas.append(self.mirando)
        self.mirando = None

    # what goes on

    def suerte(self, p: float) -> bool:
        return not self.calma and self.rng.random() < p

    def sesion(self, role: str) -> Any:
        """Another session, once the one of before is over; it may die at any statement."""
        while True:
            conn = Fragil.connect(host=self.host, dbname=BASE, user=role)
            try:
                found = self.stack.enter_context(abrir(lambda c=conn: c, self.paper))
            except psycopg.errors.RaiseException:
                conn.close()
                continue
            if self.suerte(0.7):
                conn.vida, conn.tras = self.rng.randint(1, 150), self.rng.random() < 0.5
            return found

    def precio(self) -> None:
        self.bajo = not self.bajo and not self.calma
        self.alto = self.rng.choice(("98.5", "103"))
        self.guardia.precio("60" if self.bajo else self.alto)

    def vigila(self) -> None:
        """A round of the watchdog, or a look at its cases; perhaps, another process."""
        if self.bucle is None or self.suerte(0.1):
            self._muere()
            try:
                reg = Registro(self.registro, self.guardia.mesa.now,
                               Disco(lambda: self.suerte(0.02)))  # fmt: skip
                self.bucle = Bucle(Cuaderno(reg, self.paper), Dormido(), lambda _: None)
            except (RegistroError, RestBudgetInUse):
                return  # systemd starts it again
        if self.vigia is None:
            sesion = self.sesion("kbot_watchdog")
            service = Vigia(self.paper, sesion.run_id, LIMITS, self.guardia.mesa.approved)
            self.vigia = Vigilante(sesion, service, mundo=self)
        given = self.vigia
        averias = Averias(self.bucle.reloj, given.sesion.alertar, given.sesion.perdida)
        turn = Turno(self.bucle, given, averias)
        try:
            turn.ronda() if self.calma or self.rng.random() < 0.7 else turn.casos()
        except ConexionPerdida:
            self.vigia = None
            if self.suerte(0.4):
                self.bucle = None  # it was the process that died: its round stays as it is
                self.vista()
            else:
                self.bucle.cerrar()
                self.mirando = None  # it saw nothing, and it knows it

    def _muere(self) -> None:
        if self.vigia is not None:
            self.vigia.conn.close()
        self.bucle = self.vigia = None

    def evalua(self) -> None:
        try:
            tasks = self._riesgo()
            if not tasks.completo and tasks.watchdog():
                tasks.arrancar()
            tasks.evaluar()
        except psycopg.OperationalError:
            self.riesgo = None

    def _riesgo(self) -> TareasRiesgo:
        if self.riesgo is None:
            before, self.guardia.connect = self.guardia.connect, self._connect
            try:
                self.riesgo = self.guardia.nueva()
            finally:
                self.guardia.connect = before
        return self.riesgo

    def _connect(self, role: str) -> Any:
        conn = Fragil.connect(host=self.host, dbname=BASE, user=role)
        if self.suerte(0.5):
            conn.vida, conn.tras = self.rng.randint(5, 150), self.rng.random() < 0.5
        return conn

    def pide(self) -> None:
        """An entry: its decision, and its consumption if it is approved."""
        mesa = self.guardia.mesa
        mesa.precios("60" if self.bajo else self.alto, "100")
        mesa.supervised()
        entry = mesa.entrada(mesa.otro.symbol)
        mesa.cover(entry)
        halted = self.guardia.parada()
        try:
            tasks = self._riesgo()
            if not tasks.watchdog():
                return  # its loop does not decide before its first beat or 60 s
            for request in tasks.solicitudes():
                if request.intencion == entry["intent_id"]:
                    tasks.decidir(request)
        except psycopg.OperationalError:
            self.riesgo = None
        row = mesa.conn.execute(
            "SELECT record::jsonb ->> 'result' FROM trading.risk_decisions WHERE intent_id = %s",
            (entry["intent_id"],),
        ).fetchone()
        if row is None or row[0] != "aprobada":
            return
        self.aprobadas += 1
        check("PR5", not halted, "an entry is approved with the halt raised")
        self.a_salvo_o_espera()
        if self.suerte(0.5):
            self.vigila()  # and something may be found before it is consumed
        halted = self.guardia.parada()
        outcome = mesa.consume(entry)["consumption"]["outcome"]
        check("PR7", outcome == ("vencida" if halted else "consumida"), f"{halted}: {outcome}")

    def a_salvo_o_espera(self) -> None:
        """An entry approved: every breach of before the last beat has its action already."""
        sql = "SELECT beat_at FROM ops.heartbeats WHERE paper_account_id = %s AND service = %s"
        beat = call(self.guardia.mesa.conn, sql, self.paper, "svc-watchdog")
        found = [at for at in self.miradas if at < beat]
        self.miradas, kept = found, self.miradas
        self.a_salvo("PR5", "an entry approved")
        self.miradas = kept

    def resuelve(self) -> None:
        """The owner looks at every conflict."""
        rows = self.guardia.mesa.conn.execute(
            "SELECT a.action_id FROM ops.watchdog_actions a WHERE a.paper_account_id = %s AND"
            " (SELECT s.state FROM ops.watchdog_action_states s WHERE s.action_id = a.action_id"
            "  ORDER BY s.step DESC LIMIT 1) = 'en_conflicto'",
            (self.paper,),
        ).fetchall()
        for (action,) in rows:
            self.guardia.resuelve(action)

    def cae(self) -> None:
        """The base goes: nobody keeps its connection."""
        for service in (self.vigia, self.riesgo):
            if service is not None:
                service.conn.close()
        self.vigia = self.riesgo = None

    def paso(self) -> None:
        roll = self.rng.random()
        if roll < 0.2:
            self.precio()
        elif roll < 0.6:
            self.vigila()
        elif roll < 0.8:
            self.evalua()
        elif roll < 0.9:
            self.pide()
        elif roll < 0.95:
            self.resuelve()
        else:
            self.cae()
        self.guardia.mesa.supervised()
        self.mira()

    def fin(self) -> None:
        """Nothing fails any more: everything has its end."""
        self.calma = True
        for service in (self.vigia, self.riesgo):
            if service is not None:
                service.conn.vida = None
        if self.bajo:
            self.precio()
        beats = self.latidos
        for _ in range(4):
            self.guardia.mesa.supervised()
            self.vigila()
            self.evalua()
            self.mira()
        check("PR11", self.latidos > beats, "it does not beat again")


@pytest.fixture
def mundo(
    admin: psycopg.Connection,
    connect: Connect,
    tmp_path: Path,
    pghost: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[int], Mundo]]:
    monkeypatch.setattr(actuaciones, "ESPERA", SEC / 2)
    with ExitStack() as stack:

        def new(seed: int) -> Mundo:
            guard = Doble(admin, connect, tmp_path)
            stack.enter_context(guard.stack)
            guard.vigia.conn.close()
            folder = tmp_path / "registro"
            folder.mkdir()
            return Mundo(guard, connect, stack, random.Random(seed), pghost, folder,
                         riesgo=guard.tareas)  # fmt: skip

        yield new


@pytest.mark.parametrize("seed", range(12))
def test_no_breach_is_lost_whatever_fails(mundo: Callable[[int], Mundo], seed: int) -> None:
    w = mundo(seed)
    w.guardia.precio(w.alto)
    for _ in range(PASOS):
        w.paso()
        if w.en_el_estado() and w.suerte(0.2):
            break  # there is little left to see
    w.fin()
    states = w.guardia.estados()
    check("PR6", all(s[-1] != "aplicada" for s in states), f"still to be taken in: {states}")
    waiting = any(s[-1] == "en_conflicto" for s in states)
    check("PR5", w.guardia.parada() == waiting, f"the halt, with {states}")
    w.a_salvo("PR6", "the end")
    w.mira()
    if not w.miradas:
        causes = w.guardia.mesa.conn.execute(
            "SELECT DISTINCT cause FROM ops.watchdog_actions WHERE paper_account_id = %s",
            (w.paper,),
        ).fetchall()
        check("PR6", causes in ([], [("sin_evidencia",)]), f"without a breach: {causes}")
    found = verificar(w.registro, (w.guardia.mesa.conn, w.paper))
    check("PR8", found == [], f"the register: {found}")
    print(json.dumps({"miradas": len(w.miradas), "acciones": states, "latidos": w.latidos,
                      "aprobadas": w.aprobadas}))  # fmt: skip
