"""The step of the broker (02 §7.5.18), in the PostgreSQL of the CI: rule R16.

An entry is consumed, the recorder writes its feed in batches, and each step does all the rest: it
reads the life and the feed from the base, plays the engine and books what it says. Nothing is
kept between two steps: each one starts from the evidence of the last.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.broker import Hecho, Servicio, dar
from kbot.capa.caso import Modelo, Vida, vivas
from kbot.capa.cuenta import en_cuenta
from kbot.capa.libro import Seguidor
from tests.db.test_alimento import after, batch_after, just_before, proof, second, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import SECOND, Desk, future_metadata, future_symbol
from tests.db.test_asiento_db import desk as desk
from tests.db.test_asiento_reglas_db import MINUTE
from tests.db.test_componentes_db import Due
from tests.db.test_resultados import call, check

pytestmark = pytest.mark.db

D = Decimal
MODELO = Modelo(
    L=2 * SECOND,
    V=20 * SECOND,
    c=timedelta(milliseconds=1),
    delta=10 * SECOND,
    ejecucion=10 * SECOND,
    b_ramas=24,
)


class Operativa:
    """An entry of 3 contracts, consumed, and the broker that follows its life."""

    def __init__(self, desk: Desk, direction: int = 1, stop: str = "95.1") -> None:
        self.desk, self.direction, self.symbol = desk, direction, future_symbol()
        past = desk.now() - 10 * MINUTE
        future_metadata(desk, self.symbol, past)
        desk.conn.execute(
            "INSERT INTO market.risk_tiers (market, symbol, level, observed_at, max_risk_limit,"
            " min_risk_limit, max_leverage, initial_margin, maintain_margin) VALUES ('FUTURES',"
            " %s, 1, %s, 1000000, 0, 100, 0.01, 0.005)",
            (self.symbol, past),
        )
        t = second(desk.now())
        desk.announce(self.symbol, t + timedelta(hours=7), past)
        entry = desk.entry(self.symbol, direction=direction, stop=stop)
        desk.ready(entry)
        desk.allowed(
            entry,
            record={
                "stop": stop,
                "stop_source_exact": stop,
                "sizing_b2": {
                    "exposure": "3",
                    "entry_price": "100",
                    "fee": "0.0006",
                    "entry_slippage": {"value": "0.0004"},
                    "r_plan": "15.3",
                    "liquidation": {"r_model": "0.0062"},
                    "risk_tiers_id": f"{self.symbol}@{past.astimezone(UTC).isoformat()}",
                },
            },
        )
        self.feed("100", "100", ("99.9", "100"))  # the entry takes the book in force when it acts
        desk.consume(entry)
        self.reservation, self.position = desk.reservation(entry)
        self.limit = "110" if direction == 1 else "90"
        self.service = Servicio(desk.paper, MODELO, self.start)

    def start(
        self, conn: psycopg.Connection, vida: Vida, mean: tuple[Decimal, Decimal], at: datetime
    ) -> dict[str, Any]:
        return self.desk.target(self.position, self.limit)

    # what the recorder writes

    def feed(
        self, price: str | None = None, mark: str | None = None, book: tuple[str, str] | None = None
    ) -> datetime:
        """A batch with an operation, a mark and a book, all received together."""
        b = batch_after(self.desk.conn, self.desk.now())
        t = just_before(b)
        after(t)
        ms = int(t.timestamp() * 1000)
        if price:
            number = str(next(self.desk.sequence))
            b.trades = [(t, "FUTURES", self.symbol, f"{ms}000000", number, price, "1", "buy")]
        if mark:
            b.marks = [(t, self.symbol, str(ms), mark)]
        if book:
            sides = Jsonb([[book[0], "9"]]), Jsonb([[book[1], "9"]])
            number = next(self.desk.sequence)
            b.books = [(second(t), t, "FUTURES", self.symbol, 50, True, number, t, *sides, None)]
        b.proofs = [proof(t)]
        write(self.desk.conn, b)
        after(b.hasta)
        return t

    def step(self) -> Hecho:
        def work(conn: psycopg.Connection, at: datetime) -> Hecho:
            follower = Seguidor(self.desk.paper).al_dia(conn)
            check("R16", follower.resultado.consistente, f"{follower.resultado}")
            return dar(conn, at, self.service, follower, self.reservation)

        return en_cuenta(self.desk.conn, self.desk.paper, "broker", work)

    def until(self, what: str, groups: int = 1, tries: int = 12, **feed: Any) -> Hecho:
        """Steps, each with a new batch, until one books something."""
        for _ in range(tries):
            self.feed(**feed)
            done = self.step()
            if done.grupos:
                check("R16", done.grupos == groups, f"{what}: {done.grupos} groups")
                return done
        raise AssertionError(f"R16 | {what}: nothing booked in {tries} steps")

    def enter(self) -> Hecho:
        self.feed("100", "100", ("99.9", "100"))
        return self.until("the entry", price="100", mark="100", book=("99.9", "100"))

    def lots(self) -> list[tuple[str, str, int]]:
        return self.desk.conn.execute(
            "SELECT o.class, split_part(l.trigger, ':', 1), l.quantity::int FROM trading.lots l"
            " JOIN trading.sim_orders o USING (order_id) WHERE o.position_id = %s"
            " OR o.intent_id = (SELECT intent_id FROM trading.risk_reservations"
            " WHERE position_id = %s) ORDER BY l.known_at",
            (self.position, self.position),
        ).fetchall()


def test_a_life_until_its_target(desk: Desk) -> None:
    life = Operativa(desk)
    check("R16", vivas(desk.conn, desk.paper) == (life.reservation,), "the life is not alive")
    life.enter()
    check("R16", life.lots() == [("entrada", "entrada", 3)], f"{life.lots()}")
    life.feed("111", "110")
    end = life.until("the target", price="111", mark="110")
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("objetivo", "op", 3), f"{life.lots()}")
    life.feed("112", "110")
    check("R16", life.step().grupos == 0, "something is booked again")


def test_a_life_until_its_stop(desk: Desk) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("94", "95", ("94", "94.1"))
    end = life.until("the stop", price="94", mark="95", book=("94", "94.1"))
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("stop", "libro", 3), f"{life.lots()}")
    order = call(
        desk.conn,
        "SELECT count(*) FROM trading.stop_crossings WHERE position_id = %s",
        life.position,
    )
    check("R16", order == 1, "its crossing")


def test_a_funding_between_the_entry_and_the_target(desk: Desk) -> None:
    life = Operativa(desk)
    life.enter()
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    Due(desk, life.symbol, due)
    paid = life.until("the funding", price="100", mark="100")
    check("R16", paid.revision == 2, f"{paid}")
    life.until("the target", price="111", mark="110")
