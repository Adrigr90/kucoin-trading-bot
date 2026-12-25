"""The step of the broker (02 §7.5.18), in the PostgreSQL of the CI: rule R16.

An entry is consumed, the recorder writes its feed in batches, and each step does all the rest: it
reads the life and the feed from the base, plays the engine and books what it says. Nothing is
kept between two steps: each one starts from the evidence of the last.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.arranque import arranque
from kbot.capa.broker import Hecho, Servicio, dar, soltar
from kbot.capa.caso import CasoInvalido, Modelo, Vida, muertas, vivas
from kbot.capa.cuenta import en_cuenta
from kbot.capa.libro import Seguidor
from kbot.capa.repeticion import DatoInvalido, SinCobertura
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
from tests.db.test_intenciones_db import LONG, spot_metadata, spot_symbol
from tests.db.test_puente_db import Puente
from tests.db.test_resultados import call, check
from tests.unit.puente.test_velas import BREAK, MEAN, TREND

pytestmark = pytest.mark.db

D = Decimal


class Mesa(Desk):
    """The desk of the others, that write as the administrator, and the broker with its role."""

    def __init__(
        self, conn: psycopg.Connection, broker: psycopg.Connection, ttl: int = LONG
    ) -> None:
        super().__init__(conn, ttl)
        self.broker = broker


# what a cycle without an operation is worth: no window to look at
NOTHING = ("cumple", "no_aplica", "no_aplica", "cumple", "final_modelo")
MODELO = Modelo(
    L=2 * SECOND,
    V=20 * SECOND,
    c=timedelta(milliseconds=1),
    delta=10 * SECOND,
    ejecucion=10 * SECOND,
    b_ramas=24,
)


@pytest.fixture(autouse=True, scope="module")
def conectados(connect: Callable[..., psycopg.Connection], feed_partitions: None) -> None:
    """Both markets were connected again in a minute before these tests. Another test may leave
    one cut, and then the first life would begin inside a gap: the engine uses no operation of
    the minute in which the connection comes back. So there is a proof of life in the second
    after the last cut of each market, and these tests begin when its minute is over."""
    with connect("postgres") as conn, conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        back = conn.execute(
            "WITH cuts AS (SELECT m, date_trunc('second', greatest("
            " (SELECT max(d.recibido) FROM market.feed_disconnections d"
            " WHERE d.market = m AND d.recibido <= now()), (SELECT max(b.lost_to)"
            " FROM market.feed_batches b WHERE b.lost_to <= now()))) + interval '1 second' AS t"
            " FROM unnest(ARRAY['FUTURES', 'SPOT']) m), given AS ("
            " INSERT INTO market.feed_proofs (segundo, recibido, batch_id, market)"
            " SELECT t, t, (SELECT max(batch_id) FROM market.feed_batches), m"
            " FROM cuts WHERE t IS NOT NULL ON CONFLICT DO NOTHING)"
            " SELECT max(t) FROM cuts"
        ).fetchone()
    if back is not None and back[0] is not None:
        after(back[0].replace(second=0, microsecond=0) + MINUTE)


@pytest.fixture
def desk(admin: psycopg.Connection, connect: Callable[..., psycopg.Connection]) -> Iterator[Mesa]:
    with connect("kbot_broker") as broker:
        yield Mesa(admin, broker)


@pytest.fixture
def brief(admin: psycopg.Connection, connect: Callable[..., psycopg.Connection]) -> Iterator[Mesa]:
    """With reservations of one second."""
    with connect("kbot_broker") as broker:
        yield Mesa(admin, broker, ttl=1)


class Operativa:
    """An entry of 3 contracts, consumed, and the broker that follows its life."""

    def __init__(
        self,
        desk: Mesa,
        direction: int = 1,
        stop: str = "95.1",
        senal: Callable[[str], tuple[Puente, SenalLeida]] | None = None,
        spot: bool = False,
        first: Mapping[str, Any] | None = None,
    ) -> None:
        self.desk, self.direction = desk, direction
        self.market = "SPOT" if spot else "FUTURES"
        self.symbol = spot_symbol() if spot else future_symbol()
        self.born = desk.now()
        past = self.born - 10 * MINUTE
        if spot:
            spot_metadata(desk, self.symbol, "0.01", "0.01", "1")
        else:
            self.contract(past)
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
                    "liquidation": {"r_model": None if spot else "0.0062"},
                    "risk_tiers_id": None
                    if spot
                    else f"{self.symbol}@{past.astimezone(UTC).isoformat()}",
                },
            },
        )
        # the entry takes the book in force when it acts
        self.feed(**(self.quiet if first is None else first))
        desk.consume(entry)
        self.reservation, self.position = desk.reservation(entry)
        self.limit = "110" if direction == 1 else "90"
        self.service = Servicio(desk.paper, MODELO, start)

    def contract(self, past: datetime) -> None:
        """A contract with its tiers and its next funding, hours away."""
        future_metadata(self.desk, self.symbol, past)
        self.desk.conn.execute(
            "INSERT INTO market.risk_tiers (market, symbol, level, observed_at, max_risk_limit,"
            " min_risk_limit, max_leverage, initial_margin, maintain_margin) VALUES ('FUTURES',"
            " %s, 1, %s, 1000000, 0, 100, 0.01, 0.005)",
            (self.symbol, past),
        )
        self.desk.announce(self.symbol, second(self.desk.now()) + timedelta(hours=7), past)

    def start(
        self, conn: psycopg.Connection, vida: Vida, mean: tuple[Decimal, Decimal], at: datetime
    ) -> dict[str, Any]:
        check("R16", mean is not None and mean[1] > 0, "the start of a position of nothing")
        return self.desk.target(self.position, self.limit)

    # what the recorder writes

    @property
    def quiet(self) -> dict[str, Any]:
        mark = None if self.market == "SPOT" else "100"
        return {"price": "100", "mark": mark, "book": ("99.9", "100")}

    def feed(
        self,
        price: str | None = None,
        mark: str | None = None,
        book: tuple[str, str] | None = None,
        tau: datetime | None = None,
    ) -> datetime:
        """A batch with an operation, a mark (perhaps a late one, of ``tau``) and a book, all
        received together."""
        b = batch_after(self.desk.conn, self.desk.now())
        t = just_before(b)
        after(t)
        ms = int(t.timestamp() * 1000)
        if price:
            number = str(next(self.desk.sequence))
            b.trades = [(t, self.market, self.symbol, f"{ms}000000", number, price, "1", "buy")]
        if mark:
            said = ms if tau is None else int(tau.timestamp() * 1000)
            b.marks = [(t, self.symbol, str(said), mark)]
        if book:
            sides = Jsonb([[book[0], "9"]]), Jsonb([[book[1], "9"]])
            number = next(self.desk.sequence)
            b.books = [(second(t), t, self.market, self.symbol, 50, True, number, t, *sides, None)]
        b.proofs = [proof(t, self.market)]
        write(self.desk.conn, b)
        after(b.hasta)
        return t

    def step(self) -> Hecho:
        def work(conn: psycopg.Connection, at: datetime) -> Hecho:
            follower = Seguidor(self.desk.paper).al_dia(conn)
            check("R16", follower.resultado.consistente, f"{follower.resultado}")
            return dar(conn, at, self.service, follower, self.reservation)

        try:
            return en_cuenta(self.desk.broker, self.desk.paper, "broker", work)
        except (psycopg.Error, ValueError, CasoInvalido, DatoInvalido, SinCobertura) as error:
            raise AssertionError(f"R16 | the step is refused: {error}") from error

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
        self.feed(**self.quiet)
        return self.until("the entry", **self.quiet)

    def minutes(self) -> None:
        """The recorder closes all the minutes of the life. What follows is in the last of them:
        the window of a closing goes 10 s beyond it, and a cut in the next minute would need
        that one too."""
        now = self.desk.now()
        if now.second >= 35:
            after(now.replace(second=0, microsecond=0) + MINUTE)
            now = self.desk.now()
        minute = self.born.replace(second=0, microsecond=0)
        create_partitions(self.desk.conn, minute.date(), now.date())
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

    def slots(self, state: str = "valida", good: Collection[datetime] = ()) -> None:
        """And the 10 s intervals of its books, all of them in that state but the good ones."""
        now, start = self.desk.now(), slot_start(self.born)
        while start <= now:
            self.desk.conn.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES ('FUTURES', %s, 50, %s, %s, 7, 100)",
                (self.symbol, start, "valida" if start in good else state),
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
    for _ in range(2):  # beyond its stop, when it was already closed; the second releases it
        life.feed("94", "95")
    later = life.step()
    check("R16", later.grupos == 0, "something is booked again")
    crossed = call(
        desk.conn,
        "SELECT count(*) FROM trading.stop_crossings WHERE position_id = %s",
        life.position,
    )
    check("R16", (crossed, later.cruce) == (0, False), "a stop that no longer was is crossed")


def test_a_life_until_its_stop(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("94", "95", ("94", "94.1"))
    end = life.until("the stop", price="94", mark="95", book=("94", "94.1"))
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("stop", "libro", 3), f"{life.lots()}")
    crossings = desk.conn.execute(
        "SELECT triggered_at, released_at FROM trading.stop_crossings WHERE position_id = %s",
        (life.position,),
    ).fetchall()
    seen = end.paso.linea.disparo if end.paso is not None else None
    check("R16", seen is not None and seen.cruce < seen.instante, f"known when it happened: {seen}")
    check("R16", crossings == [(seen.cruce, seen.instante)], f"its crossing: {crossings}, {seen}")


def test_a_funding_between_the_entry_and_the_target(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    Due(desk, life.symbol, due)
    paid = life.until("the funding", price="100", mark="100")
    check("R16", paid.revision == 2, f"{paid}")
    life.until("the target", price="111", mark="110")


def test_a_close_of_the_bridge_ends_the_life(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    order = desk.closing(life.position, "3")
    life.feed(**life.quiet)
    end = life.until("the close", **life.quiet)
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("salida", "libro", 3), f"{order}: {life.lots()}")


def test_a_stop_moved_nearer_is_the_one_crossed(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    nearer = desk.tighten(life.position, "98")
    desk.register(nearer)
    desk.allowed(nearer)
    desk.consume(nearer)
    life.feed("100", "100")
    check("R16", life.step().grupos == 0, "the new stop is not crossed yet")
    low = {"price": "97", "mark": "97", "book": ("97", "97.1")}
    life.feed(**low)
    end = life.until("the second stop", **low)
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    crossed = desk.conn.execute(
        "SELECT stop_seq FROM trading.stop_crossings WHERE position_id = %s", (life.position,)
    ).fetchall()
    check("R16", crossed == [(2,)], f"the stop crossed: {crossed}")


def test_a_funding_that_competes_with_the_target_is_one_component(desk: Mesa) -> None:
    """The operation of the target and the T_k are so near that their order is not known."""
    life = Operativa(desk)
    life.enter()
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    after(due)
    life.feed("111", "110")  # known before what the funding costs
    Due(desk, life.symbol, due)
    end = life.until("the component", price="111", mark="110")
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    names = desk.conn.execute(
        "SELECT name FROM trading.components WHERE position_id = %s", (life.position,)
    ).fetchall()
    check("R16", len(names) == 1 and names[0][0].count("+") == 1, f"its component: {names}")
    life.minutes()
    life.slots()
    life.feed("111", "110")
    done = life.step()
    check("R16", done.liberada, f"a result with its component is not released: {done}")


def test_a_funding_of_a_component_that_charges_nothing(desk: Mesa) -> None:
    """One that would pay the position: the worst is that its target went before."""
    life = Operativa(desk)
    life.enter()
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    after(due)
    life.feed("111", "110")
    Due(desk, life.symbol, due, rate="-0.0001")
    end = life.until("the component", price="111", mark="110")
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    said = desk.conn.execute(
        "SELECT e.outcome FROM trading.component_events e JOIN trading.components c"
        " USING (component_id) WHERE c.position_id = %s ORDER BY e.outcome",
        (life.position,),
    ).fetchall()
    check("R16", said == [("funding_sin_efecto",), ("lote",)], f"{said}")


def test_a_short_until_its_target(desk: Mesa) -> None:
    life = Operativa(desk, direction=-1, stop="104.9")
    life.enter()
    life.feed("89", "90")
    end = life.until("the target of a short", price="89", mark="90")
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("objetivo", "op", 3), f"{life.lots()}")


def test_a_liquidation_by_the_mark(desk: Mesa) -> None:
    life = Operativa(desk, direction=-1, stop="104.9")
    life.enter()
    life.feed(mark="200")
    end = life.until("the liquidation", mark="200")
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("liquidacion", "mark", 0), f"{life.lots()}")


def test_a_late_liquidation_corrects_what_the_stop_left(desk: Mesa) -> None:
    life = Operativa(desk, direction=-1, stop="104.9")
    life.enter()
    before = life.feed(price="100", book=("99.9", "100"))
    life.feed("106", "106", ("105.9", "106"))
    life.until("the stop of a short", price="106", mark="106", book=("105.9", "106"))
    check("R16", life.lots()[-1] == ("stop", "libro", 3), f"{life.lots()}")
    life.feed(mark="200", tau=before)
    late = life.step()
    check("R16", (late.grupos, late.revision) == (0, 3), f"the late mark: {late}")
    kinds = desk.conn.execute(
        "SELECT e.kind FROM ledger.events e JOIN trading.sim_result_events s USING (event_id)"
        " JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s",
        (life.position,),
    ).fetchall()
    check("R16", ("correccion",) in kinds, f"no correction in {kinds}")
    life.feed(**life.quiet)
    again = life.step()
    check("R16", again.revision == late.revision, f"corrected again: {again}")


def test_a_correction_in_the_step_that_books_the_stop(desk: Mesa) -> None:
    """A funding is booked; then a batch brings a mark of before it, that had liquidated, when
    the stop is due too: the step books the stop and corrects, each with its revision."""
    life = Operativa(desk, direction=-1, stop="104.9")
    life.enter()
    before = life.feed(price="100", book=("99.9", "100"))
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    Due(desk, life.symbol, due)
    life.until("the funding", price="100", mark="100")
    beyond: dict[str, Any] = {"price": "106", "mark": "106", "book": ("105.9", "106")}
    for _ in range(12):
        life.feed(**beyond)
        crossed = life.step()
        if crossed.cruce:
            break
    check("R16", crossed.cruce and crossed.grupos == 0, f"the crossing: {crossed}")
    after(desk.now() + 2 * SECOND)
    life.feed(**beyond)
    life.feed(mark="200", tau=before)
    both = life.step()
    check("R16", both.grupos == 1, f"the stop: {both}")
    fixes = desk.conn.execute(
        "SELECT count(*) FROM ledger.events e JOIN trading.sim_result_events s USING (event_id)"
        " JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
        " AND e.kind = 'correccion'",
        (life.position,),
    ).fetchone()
    check("R16", fixes == (1,), f"its correction: {fixes}, {both}")


def test_a_life_of_spot_until_its_target(desk: Mesa) -> None:
    life = Operativa(desk, spot=True)
    life.enter()
    life.feed("111")
    end = life.until("the target of Spot", price="111")
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("objetivo", "op", 3), f"{life.lots()}")


def test_a_life_of_spot_until_its_stop(desk: Mesa) -> None:
    life = Operativa(desk, spot=True)
    life.enter()
    life.feed("94", None, ("94", "94.1"))
    end = life.until("the stop of Spot", price="94", book=("94", "94.1"))
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("stop", "libro", 3), f"{life.lots()}")


def test_an_entry_beyond_its_stop_begins_with_its_crossing(desk: Mesa) -> None:
    low = {"price": "95", "mark": "95", "book": ("94.9", "95")}
    life = Operativa(desk, first=low)
    life.feed(**low)
    life.until("the entry", **low)
    crossed = desk.conn.execute(
        "SELECT stop_seq, observation FROM trading.stop_crossings WHERE position_id = %s",
        (life.position,),
    ).fetchall()
    check("R16", crossed == [(1, "entrada")], f"the crossing of the entry: {crossed}")
    life.feed(**low)
    end = life.until("the stop", **low)
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("stop", "libro", 3), f"{life.lots()}")


def test_an_entry_without_a_book_gives_its_cash_back(desk: Mesa) -> None:
    nothing = {"price": "100", "mark": "100"}
    life = Operativa(desk, first=nothing)
    life.feed(**nothing)
    end = life.until("the entry that takes nothing", **nothing)
    check("R16", end.paso is not None and end.paso.linea.entrada_media is None, f"{end}")
    held = call(
        desk.conn,
        "SELECT count(*) FROM trading.paper_positions WHERE position_id = %s",
        life.position,
    )
    check("R16", held == 0, "a position of nothing")
    check("R16", not muertas(desk.conn, desk.paper), "it acted: it is not one that expired")
    check("R16", vivas(desk.conn, desk.paper) == (life.reservation,), "released by itself")
    life.feed(**nothing)
    life.minutes()
    life.slots()
    end = life.step()
    check("R16", end.liberada and not vivas(desk.conn, desk.paper), f"it keeps its feed: {end}")
    check("R16", [j[1:] for j in life.judged()] == [NOTHING], f"{life.judged()}")
    life.feed(**nothing)
    again = life.step()
    check("R16", again.revision == end.revision, "something is written after its release")
    check("R16", again.paso is None, "a released life, whose feed is no longer kept, is replayed")


def test_a_reservation_that_expires_gives_its_feed_back(brief: Mesa) -> None:
    desk, symbol = brief, future_symbol()
    entry = desk.entry(symbol)
    desk.ready(entry)
    desk.allowed(entry)
    reservation, position = desk.reservation(entry)
    check("R16", not muertas(desk.conn, desk.paper), "it has not ended")
    after(desk.now() + 2 * SECOND)
    desk.send("SELECT trading.expire_reservation(%s, %s)", reservation, kind="barrido")
    check("R16", not vivas(desk.conn, desk.paper), "what never acted has no step")
    check("R16", [m[0] for m in muertas(desk.conn, desk.paper)] == [reservation], "not found")

    def release(conn: psycopg.Connection, at: datetime) -> bool:
        return soltar(conn, at, desk.paper, reservation)

    try:
        done = [en_cuenta(desk.broker, desk.paper, "broker", release) for _ in range(2)]
    except psycopg.Error as error:
        raise AssertionError(f"R16 | its release is refused: {error}") from error
    check("R16", done == [True, False], f"released once: {done}")
    check("R16", not muertas(desk.conn, desk.paper), f"{position} keeps its feed")


@pytest.mark.parametrize("slots", ["valida", "libro_inconsistente"])
def test_a_closed_life_is_classified_with_its_minutes_and_released(desk: Mesa, slots: str) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.feed("112", "110")
    waiting = life.step()
    check("R16", not waiting.liberada and not life.judged(), f"without its minutes: {waiting}")
    life.minutes()
    life.feed("112", "110")
    check("R16", not life.step().liberada and not life.judged(), "without its intervals")
    life.slots(slots)
    life.feed("112", "110")
    end = life.step()
    told = life.judged()
    good = slots == "valida"
    want = ("cumple", "cumple", "no_aplica", "cumple" if good else "falla")
    check("R16", len(told) == 1 and told[0][1:5] == want, f"{told}")
    check("R16", told[0][5] == ("final_modelo" if good else "no_verificable"), f"{told}")
    check("R16", end.liberada and life.released(), f"{end}")
    check("R16", vivas(desk.conn, desk.paper) == (), "the life goes on after its release")


def test_the_entry_answers_for_the_interval_when_it_took_its_book_and_no_other(desk: Mesa) -> None:
    """Its book is the only one of the life, and it goes on in force in the next interval, that is
    not valid: nothing was executed with it there."""
    life, bare = Operativa(desk), {"price": "100", "mark": "100"}
    life.feed(**bare)
    life.until("the entry", **bare)
    acted = call(
        desk.conn,
        "SELECT l.economic_at FROM trading.lots l JOIN trading.sim_orders o USING (order_id)"
        " JOIN trading.risk_reservations r USING (intent_id) WHERE r.position_id = %s",
        life.position,
    )
    taken = slot_start(acted)
    after(taken + 10 * SECOND)
    life.until("the target", price="111", mark="110")
    life.minutes()
    life.slots("libro_inconsistente", good={taken})
    life.feed("112", "110")
    end = life.step()
    check("R16", end.liberada, f"{end}")
    check("R16", [j[4] for j in life.judged()] == ["cumple"], f"{taken}: {life.judged()}")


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
