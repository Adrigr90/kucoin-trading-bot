"""What the simulator books in live mode, settled by the functions of the base (02 §7.2.12, point
10, and §7.5.7; F5-E2c), in the PostgreSQL of the CI: rule S41.

The base has a position open, and what comes after it is recorded as the recorder does. The engine
reads the same instants and the same values, step by step, and each group that it books is sent as
the broker will do it: a lot, a funding or a component, with its events in the order of the branch
that the engine took. The base accepts them all, and both end with the same open quantity.
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Apertura, Event, Liquidacion, Reserva
from kbot.sim import vivo as live
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Comision, Futuros, Libro, Nivel
from kbot.sim.motor import Asentado, Mercado, Parte, Plan, SalidaPlan, TasaFunding, ValorMark
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Cancelacion, FundingTk, Limitada, MarkLiquidacion, Posicion
from kbot.sim.tiempos import Tiempos
from tests.db.test_alimento import after, second
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    CONFIRMATION,
    DELTA,
    FUNDING,
    SECOND,
    SILENCE,
    C,
    Desk,
    Step,
    future_metadata,
    future_symbol,
    stamp,
)
from tests.db.test_asiento_db import desk as desk
from tests.db.test_asiento_reglas_db import MINUTE
from tests.db.test_componentes_db import Due, booked
from tests.db.test_resultados import accepted, call, check

pytestmark = pytest.mark.db

D = Decimal
US = timedelta(microseconds=1)


class Motor:
    """A position of 3 contracts of the base, and the engine that follows it."""

    def __init__(self, desk: Desk, direction: int = 1) -> None:
        self.desk, self.direction = desk, direction
        self.symbol = future_symbol()
        future_metadata(desk, self.symbol, desk.now() - 10 * MINUTE)
        self.position = desk.position(self.symbol, direction)
        desk.back(self.position)
        self.opened: datetime = call(
            desk.conn,
            "SELECT opened_at FROM trading.paper_positions WHERE position_id = %s",
            self.position,
        )
        self.lam = desk.latency * US
        self.target, _ = desk.order(f"objetivo:{self.position}", "objetivo")
        self.trades: list[Operacion] = []
        self.marks: list[ValorMark] = []
        self.books = [self._book("0", "100", "100", 50, self.opened)]
        self.rates: list[TasaFunding] = []
        self.dues: dict[datetime, Due] = {}
        self.calendar: list[datetime] = []
        self.exits: list[SalidaPlan] = []
        self.state: live.Vivo | None = None
        self.sent: list[tuple[str, ...]] = []

    @staticmethod
    def _book(name: str, bid: str, ask: str, size: int, at: datetime) -> LibroRecibido:
        return LibroRecibido(
            Libro(name, (Nivel(D(bid), D(size)),), (Nivel(D(ask), D(size)),)), at, True
        )

    # what the recorder writes

    def announce(self, at: datetime) -> None:
        """A T_k of the calendar, announced a minute before."""
        self.desk.announce(self.symbol, at, at - MINUTE)
        self.calendar.append(at)

    def funding(self, at: datetime, rate: str = "0.0001") -> None:
        """The rate and the mark of a T_k."""
        due = Due(self.desk, self.symbol, at, rate=rate)
        self.dues[at] = due
        self.rates.append(TasaFunding(at, D(rate), max(at, due.inputs[0])))
        self.marks.append(ValorMark(at, D(due.mark), max(at, due.inputs[1])))

    def trade(self, at: datetime, price: str = "111") -> None:
        number = next(self.desk.sequence)
        came = self.desk.observed(self.symbol, [(number, at)], price=price)
        self.trades.append(Operacion(at, D(price), number, came, came))

    def mark(self, at: datetime, value: str) -> None:
        came = self.desk.observed(self.symbol, marks=[at], value=value)
        self.marks.append(ValorMark(at, D(value), came))

    def quote(self, size: int = 9) -> datetime:
        at, number = self.desk.quote(self.symbol, size=str(size))
        self.books.append(self._book(str(number), "100.4", "100.6", size, at))
        return at

    def exit(self) -> datetime:
        """A close of all, decided now: when it acts."""
        order = self.desk.closing(self.position, "3")
        decided, acts = self.desk.conn.execute(
            "SELECT decided_at, acts_at FROM trading.sim_orders WHERE order_id = %s", (order,)
        ).fetchone() or (None, None)
        check("S41", acts - decided == self.lam, f"the latency of the order: {acts - decided}")
        self.exits.append(SalidaPlan(order, decided, "tiempo", D(3)))
        after(acts)
        return acts

    # what the engine books of it

    def _caso(self) -> live.Caso:
        book = Book()
        first = self.opened - MINUTE
        for event in (
            Apertura(first, "apertura", D(10_000)),
            Reserva(first, "reserva", "entrada", self.position, D(300)),
        ):
            book = aplicar(book, dataclasses.replace(event, event_id=event.key))[1]
        plan = Plan(
            entrada="entrada",
            stop_id="stop",
            t_d=self.opened - self.lam,
            aprobada=D(3),
            reservada=D(300),
            stop=D(90 if self.direction == 1 else 110),
            comision=Comision(D(0), "prueba"),
            objetivo_id=self.target,
            objetivo=D(110 if self.direction == 1 else 90),
            r_mod=D("0.0062"),
            salidas=tuple(self.exits),
        )
        tiempos = Tiempos(
            L=2 * SECOND,
            V=SILENCE * US,
            lam=self.lam,
            c=CONFIRMATION * US,
            delta=DELTA * US,
            ejecucion=10 * SECOND,
        )
        held = Posicion(self.position, Futuros(self.symbol, D(1)), self.direction, book)
        return live.Caso(held, plan, tiempos, 5_000 * US, 24, "r")

    def _market(self) -> Mercado:
        return Mercado(
            operaciones=tuple(sorted(self.trades, key=lambda o: (o.tau, o.secuencia))),
            marks=tuple(sorted(self.marks, key=lambda m: m.tau)),
            libros=tuple(self.books),
            pruebas_libro=tuple(b.disponible_en for b in self.books),
            funding=tuple(self.rates),
            tks=tuple(self.calendar),
        )

    def step(self) -> live.Paso:
        """A step of the engine with all that is recorded, and what it books, settled."""
        now, m = self.desk.now(), self._market()
        caso = self._caso()
        paso = (
            live.iniciar(caso, m, now)
            if self.state is None
            else live.avanzar(self.state, caso, m, now)
        )
        self.state = paso.vivo
        for a in paso.asentados:
            if a.suceso != "entrada" and a.efecto:
                self._settle(a)
        left = paso.linea.posicion.abierto
        check("S41", self.desk.last(self.position)[2] == left, f"what is open: {left}, {self.sent}")
        return paso

    # how it is sent

    def _settle(self, a: Asentado) -> None:
        desk, names = self.desk, tuple(p.suceso.id for p in a.partes)
        self.sent.append(names)
        if len(a.partes) > 1:
            latest = max(p.t_lib for p in a.partes)
            check("S41", latest + C == a.t_con, f"{names}: known at {a.t_con}, not {latest + C}")
            built = desk.component(self.position, latest, *(self._step(p) for p in a.partes))
            view = booked(desk, built, f"what the engine books: {names}")
            check("S41", view is not None, f"{names}: {view}")
            return
        (part,) = a.partes
        data, left = self._step(part)[2](None)
        if isinstance(part.suceso, FundingTk):
            accepted("S41", f"{names}", lambda: desk.send(FUNDING, data))
            desk.libro.book = left
        else:
            desk.settle((data, left), "S41")

    def _step(self, p: Parte) -> Step:
        s = p.suceso
        if isinstance(s, Cancelacion):
            return f"cancelacion:{self.target}", "sin_efecto", (s.instante, p.t_lib)
        if isinstance(s, FundingTk):
            due = self.dues.get(s.instante)
            if not p.efecto:
                return f"funding:{stamp(s.instante)}", "funding_sin_efecto", (s.instante, p.t_lib)
            assert due is not None
            paid = str(p.eventos[0].paid) if p.eventos else None  # type: ignore[attr-defined]
            return (
                due.name,
                "funding",
                lambda latest: due.request(self.position, paid, *due.inputs, latest),
            )
        if isinstance(s, Limitada):
            name = f"objetivo:{s.disparador}"
            build = self._lot(p, self.target, s.disparador, "limitada")
        elif isinstance(s, MarkLiquidacion):
            name = f"mark:{stamp(s.instante)}"
            build = self._lot(p, f"{self.position}:l", name, "liquidacion")
        else:
            name = s.id
            build = None
            if p.efecto:
                assert s.libro is not None
                book = next(b for b in self.books if b.libro is s.libro)
                taken = book.disponible_en, int(book.libro.book_id)
                build = self._lot(p, s.orden, f"libro:{taken[1]}", "propia", taken)
        if not p.efecto:
            return name, "sin_efecto", (s.instante, p.t_lib)
        return name, "lote", build

    def _lot(
        self,
        p: Parte,
        order: str,
        trigger: str,
        kind: str,
        book: tuple[datetime, int] | None = None,
    ) -> Any:
        parts: dict[str, Any] = {}
        if kind == "liquidacion":
            order = str(uuid.uuid4())
            born = {"class": "liquidacion", "position_id": self.position, "asset": None}
            parts["order"] = born

        def events(known: datetime, key: str) -> list[Event]:
            if kind == "liquidacion":
                return [Liquidacion(known, f"{self.position}:liquidacion", self.position)]
            return [
                dataclasses.replace(e, at=known, key=f"{key}:{n}", event_id="")
                for n, e in enumerate(p.eventos, 1)
            ]

        def build(latest: datetime | None) -> tuple[dict[str, Any], Book]:
            return self.desk.lot(
                order, trigger, kind, p.suceso.instante, events, self.position,
                released=p.t_lib, book=book, latest=latest, **parts,
            )  # fmt: skip

        return build


def ends(motor: Motor, groups: int, *want: str) -> None:
    """How many groups the engine booked, and the events of its component, in its order."""
    names = {motor.target: "target", **{x.id: "exit" for x in motor.exits}}
    got = []
    for name, outcome in motor.desk.conn.execute(
        "SELECT name, outcome FROM trading.component_events WHERE paper_account_id = %s"
        " AND position_id = %s ORDER BY component_id, place",
        (motor.desk.paper, motor.position),
    ):
        kind, _, rest = name.partition(":")
        said = f"{names[kind]}:{rest}" if kind in names else kind
        got.append(f"{said} {outcome}")
    check("S41", len(motor.sent) == groups, f"groups: {motor.sent}, and not {groups}")
    check("S41", got == list(want), f"the component is {got}, and not {list(want)}")


def test_an_exit_in_the_minute_of_a_booked_funding(desk: Desk) -> None:
    # defect 1: T_k is booked alone, and an exit that competes with it comes later
    motor = Motor(desk)
    due = second(desk.now()) - SECOND
    motor.announce(due)
    motor.funding(due)
    motor.step()
    motor.quote()
    motor.exit()
    end = motor.step()
    check("S41", end.linea.posicion.cerrada and not end.vivo.bloqueada, f"it ends as {end.vivo}")
    ends(motor, 2)  # the funding by itself, and the lot by itself


@pytest.mark.parametrize(
    ("rate", "first"),
    [
        ("0.0001", ("funding funding", "exit:1 lote")),
        ("0", ("funding funding", "exit:1 lote")),
        # received by the long: the worst is to be out before it
        ("-0.0001", ("exit:1 lote", "funding funding_sin_efecto")),
    ],
)
def test_a_crossing_received_after_the_target_is_cancelled(
    desk: Desk, rate: str, first: tuple[str, str]
) -> None:
    # defects 2 and 4: the cancellation is in the component, and so is a T_k that changes nothing
    motor = Motor(desk)
    due = second(desk.now()) - 2 * SECOND
    motor.announce(due)
    motor.quote()
    motor.exit()
    motor.trade(due + SECOND)
    motor.funding(due, rate)
    end = motor.step()
    # one branch took three contracts of the last book, and another took none: until the next one
    check("S41", end.linea.posicion.cerrada and end.vivo.bloqueada, f"it ends as {end.vivo}")
    motor.quote()
    end = motor.step()
    check("S41", not end.vivo.bloqueada, f"with a book after them: {end.mundos.falta}")
    ends(motor, 1, *first, "objetivo sin_efecto", "cancelacion sin_efecto")


def test_an_attempt_that_opens_the_component_again(desk: Desk) -> None:
    # defect 3: the first book has one contract, and T_k comes before the second one
    motor = Motor(desk)
    motor.quote(1)
    motor.exit()
    due = second(desk.now()) + SECOND
    motor.announce(due)
    after(due)
    motor.quote()
    motor.funding(due)
    end = motor.step()
    check("S41", end.linea.posicion.cerrada and not end.vivo.bloqueada, f"it ends as {end.vivo}")
    ends(motor, 1, "funding funding", "exit:1 lote", "exit:2 lote")


@pytest.mark.parametrize(
    ("rate", "want"),
    [
        ("-0.0001", ("funding funding", "mark lote")),  # paid by the short
        ("0", ("funding funding", "mark lote")),
    ],
)
def test_a_liquidation_that_competes_with_a_funding(
    desk: Desk, rate: str, want: tuple[str, str]
) -> None:
    motor = Motor(desk, -1)
    due = second(desk.now()) - 2 * SECOND
    motor.announce(due)
    motor.mark(due + SECOND, "199.8")
    motor.funding(due, rate)
    end = motor.step()
    check("S41", end.linea.posicion.cerrada and not end.vivo.bloqueada, f"it ends as {end.vivo}")
    ends(motor, 1, *want)


def test_a_funding_that_lacks_its_inputs(desk: Desk) -> None:
    # what is booked is the only branch that does not need them, and the account waits
    motor = Motor(desk)
    due = second(desk.now()) - 2 * SECOND
    motor.announce(due)
    motor.trade(due + SECOND)
    end = motor.step()
    check("S41", end.linea.posicion.cerrada and end.vivo.bloqueada, f"it ends as {end.vivo}")
    ends(motor, 1, "objetivo lote", "funding funding_sin_efecto")
