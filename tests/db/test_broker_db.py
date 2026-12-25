"""The step of the broker (02 §7.5.18), in the PostgreSQL of the CI: rule R16.

An entry is consumed, the recorder writes its feed in batches, and each step does all the rest: it
reads the life and the feed from the base, plays the engine and books what it says. Nothing is
kept between two steps: each one starts from the evidence of the last.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.arranque import arranque
from kbot.capa.broker import Hecho, Servicio, dar
from kbot.capa.caso import Modelo, Vida, vivas
from kbot.capa.cuenta import en_cuenta
from kbot.capa.libro import Seguidor
from kbot.market.depth import slot_start
from kbot.puente.senales import SenalLeida
from kbot.strategies.ficha import Ficha
from kbot.strategies.rules import Signal
from tests.db.conftest import create_partitions
from tests.db.test_alimento import after, batch_after, just_before, proof, second, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import SECOND, Desk, future_metadata, future_symbol
from tests.db.test_asiento_reglas_db import MINUTE
from tests.db.test_componentes_db import Due
from tests.db.test_puente_db import Puente
from tests.db.test_resultados import call, check
from tests.unit.puente.test_velas import BREAK, MEAN, TREND

pytestmark = pytest.mark.db

D = Decimal


class Mesa(Desk):
    """The desk of the others, that write as the administrator, and the broker with its role."""

    def __init__(self, conn: psycopg.Connection, broker: psycopg.Connection) -> None:
        super().__init__(conn)
        self.broker = broker


MODELO = Modelo(
    L=2 * SECOND,
    V=20 * SECOND,
    c=timedelta(milliseconds=1),
    delta=10 * SECOND,
    ejecucion=10 * SECOND,
    b_ramas=24,
)


@pytest.fixture
def desk(admin: psycopg.Connection, connect: Callable[..., psycopg.Connection]) -> Iterator[Mesa]:
    with connect("kbot_broker") as broker:
        yield Mesa(admin, broker)


class Operativa:
    """An entry of 3 contracts, consumed, and the broker that follows its life."""

    def __init__(
        self,
        desk: Mesa,
        direction: int = 1,
        stop: str = "95.1",
        senal: Callable[[str], tuple[Puente, SenalLeida]] | None = None,
    ) -> None:
        self.desk, self.direction, self.symbol = desk, direction, future_symbol()
        self.born = desk.now()
        past = self.born - 10 * MINUTE
        future_metadata(desk, self.symbol, past)
        desk.conn.execute(
            "INSERT INTO market.risk_tiers (market, symbol, level, observed_at, max_risk_limit,"
            " min_risk_limit, max_leverage, initial_margin, maintain_margin) VALUES ('FUTURES',"
            " %s, 1, %s, 1000000, 0, 100, 0.01, 0.005)",
            (self.symbol, past),
        )
        t = second(desk.now())
        desk.announce(self.symbol, t + timedelta(hours=7), past)
        start, said = self.start, {}
        if senal is not None:  # the start of the bridge, with the signal of the entry
            puente, leida = senal(self.symbol)
            start = arranque(puente.servicio)
            said = {
                "signal_id": leida.signal_id,
                "family": leida.version.family,
                "strategy_version": leida.version.riesgo,
            }
        entry = desk.entry(self.symbol, direction=direction, stop=stop, **said)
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
        self.service = Servicio(desk.paper, MODELO, start)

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

        return en_cuenta(self.desk.broker, self.desk.paper, "broker", work)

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

    def minutes(self, slots: str = "valida") -> None:
        """The recorder closes all the minutes of the life, and the 10 s intervals of its books."""
        now = self.desk.now()
        minute = self.born.replace(second=0, microsecond=0)
        while minute <= now:
            for channel in ("trade", "mark-price"):
                self.desk.conn.execute(
                    "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                    " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                    " VALUES ('FUTURES', %s, %s, %s, 'S1', 60, 0, 0, 0)",
                    (self.symbol, channel, minute),
                )
            self.desk.conn.execute(
                "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
                " close, volume, turnover, ws_volume, ws_turnover, state, evidence, flow_channel,"
                " flow_state) VALUES ('last', 'FUTURES', %s, %s, 100, 111, 99, 100, 4, 400, 4, 400,"
                " 'cerrada_cruzada', 'vela_cruzada_consistente', 'trade', 'S1')",
                (self.symbol, minute),
            )
            self.desk.conn.execute(
                "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
                " close, state, evidence, samples, flow_channel, flow_state) VALUES ('mark',"
                " 'FUTURES', %s, %s, 100, 111, 99, 100, 'cerrada_propia', 'construida_flujo', 60,"
                " 'mark-price', 'S1')",
                (self.symbol, minute),
            )
            minute += MINUTE
        start = slot_start(self.born)
        while start <= now:
            self.desk.conn.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES ('FUTURES', %s, 50, %s, %s, 7, 100)",
                (self.symbol, start, slots),
            )
            start += 10 * SECOND

    def judged(self) -> list[tuple[Any, ...]]:
        return self.desk.conn.execute(
            "SELECT c.revision, c.f1, c.f2v, c.f2m, c.f3, c.state FROM trading.sim_classifications"
            " c JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
            " ORDER BY c.seq",
            (self.position,),
        ).fetchall()

    def released(self) -> bool:
        return bool(
            call(
                self.desk.conn,
                "SELECT count(*) FROM trading.life_releases WHERE reservation_id = %s",
                self.reservation,
            )
        )

    def lots(self) -> list[tuple[str, str, int]]:
        return self.desk.conn.execute(
            "SELECT o.class, split_part(l.trigger, ':', 1), l.quantity::int FROM trading.lots l"
            " JOIN trading.sim_orders o USING (order_id) WHERE o.position_id = %s"
            " OR o.intent_id = (SELECT intent_id FROM trading.risk_reservations"
            " WHERE position_id = %s) ORDER BY l.known_at",
            (self.position, self.position),
        ).fetchall()


def test_a_life_until_its_target(desk: Mesa) -> None:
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


def test_a_life_until_its_stop(desk: Mesa) -> None:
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


def test_a_funding_between_the_entry_and_the_target(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    Due(desk, life.symbol, due)
    paid = life.until("the funding", price="100", mark="100")
    check("R16", paid.revision == 2, f"{paid}")
    life.until("the target", price="111", mark="110")


@pytest.mark.parametrize("slots", ["valida", "libro_inconsistente"])
def test_a_closed_life_is_classified_with_its_minutes_and_released(desk: Mesa, slots: str) -> None:
    today = desk.now().date()
    create_partitions(desk.conn, today - timedelta(days=1), today + timedelta(days=1))
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.feed("112", "110")
    waiting = life.step()
    check("R16", not waiting.liberada and not life.judged(), f"without its minutes: {waiting}")
    life.minutes(slots)
    life.feed("112", "110")
    end = life.step()
    told = life.judged()
    good = slots == "valida"
    want = ("cumple", "cumple", "no_aplica", "cumple" if good else "falla")
    check("R16", len(told) == 1 and told[0][1:5] == want, f"{told}")
    check("R16", told[0][5] == ("final_modelo" if good else "no_verificable"), f"{told}")
    check("R16", end.liberada and life.released(), f"{end}")
    check("R16", vivas(desk.conn, desk.paper) == (), "the life goes on after its release")


def signalled(
    desk: Mesa, card: Ficha, levels: Mapping[str, float]
) -> Callable[[str], tuple[Puente, SenalLeida]]:
    """The signal of a long entry, written as svc-strategy does, and the bridge of its card."""

    def write_it(symbol: str) -> tuple[Puente, SenalLeida]:
        puente = Puente(desk.conn, desk.conn, cards=(card,), cuenta=desk.paper)
        closed = second(desk.now()).replace(second=0, minute=0) - timedelta(hours=1)
        opened, frame = closed - timedelta(hours=1), card.params.signal
        regime = ((None, None), (None, None))
        given = tuple(sorted({"atr": 1.0, **levels}.items()))
        senal = Signal(card.family, "FUTURES", symbol, frame, opened, 1, closed, opened, given,
                       *regime, ((opened, closed),))  # fmt: skip
        return puente, puente.escribe(puente.leida(senal, card, desk.now()))

    return write_it


BANDS = {"inferior": 95.0, "superior": 110.0}


@pytest.mark.parametrize(
    ("card", "levels", "limit", "cause"),
    [
        (TREND, {}, None, None),
        # 100 + 2 (100 - 95.1), that its card gives as the float 109.80000000000001
        (BREAK, {"H": 99.0, "L": 90.0}, "109.9", None),
        (MEAN, BANDS | {"objetivo": 105.0312}, "105.1", None),  # away from the entry
        (MEAN, BANDS | {"objetivo": 100.0}, None, "objetivo_pasado"),
    ],
    ids=["none", "of its risk", "of its level", "passed"],
)
def test_the_start_of_a_life_is_the_one_of_its_card(
    desk: Mesa, card: Ficha, levels: dict[str, float], limit: str | None, cause: str | None
) -> None:
    life = Operativa(desk, senal=signalled(desk, card, levels))
    life.enter()
    targets = desk.conn.execute(
        "SELECT limit_price, acts_at - decided_at FROM trading.sim_orders"
        " WHERE position_id = %s AND class = 'objetivo'",
        (life.position,),
    ).fetchall()
    want = [] if limit is None else [(D(limit), timedelta(microseconds=desk.latency))]
    check("R16", targets == want, f"its target: {targets}")
    asked = desk.conn.execute(
        "SELECT i.intent_id, i.origin FROM trading.intents i WHERE i.position_id = %s"
        " AND i.kind = 'cierre'",
        (life.position,),
    ).fetchall()
    closes = [] if cause is None else [(f"cierre:{life.position}:{cause}", "estrategia")]
    check("R16", asked == closes, f"its close: {asked}")
