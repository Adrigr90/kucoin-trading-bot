"""The step of the broker (02 §7.5.18), in the PostgreSQL of the CI: rule R16.

An entry is consumed, the recorder writes its feed in batches, and each step does all the rest: it
reads the life and the feed from the base, plays the engine and books what it says. Nothing is
kept between two steps: each one starts from the evidence of the last.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa import broker
from kbot.capa.alimento import Corte, Lectura, corte
from kbot.capa.arranque import arranque
from kbot.capa.broker import Hecho, Servicio, dar, soltar
from kbot.capa.caso import CasoInvalido, Modelo, Vida, muertas, vivas
from kbot.capa.caso import leer as leer_vida
from kbot.capa.cuenta import en_cuenta
from kbot.capa.libro import Seguidor
from kbot.capa.repeticion import DatoInvalido, SinCobertura, series
from kbot.ingest import alimento_db
from kbot.market.depth import slot_start
from kbot.puente.senales import SenalLeida
from kbot.sim import vivo
from kbot.sim.resultado import Series
from kbot.sim.trabajo import SinTrabajo
from kbot.strategies.ficha import Ficha
from kbot.strategies.rules import Signal
from tests.db.conftest import create_partitions
from tests.db.diario import cuadra
from tests.db.test_alimento import after, batch_after, just_before, proof, second, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import SECOND, Desk, future_metadata, future_symbol
from tests.db.test_asiento_reglas_db import MINUTE
from tests.db.test_componentes_db import Due
from tests.db.test_intenciones_db import LONG, spot_metadata, spot_symbol
from tests.db.test_puente_db import Puente
from tests.db.test_resultados import call, check
from tests.unit.puente.test_velas import BREAK, MEAN, TREND
from tests.unit.sim.test_contexto import CALLERS, caller

pytestmark = pytest.mark.db

D = Decimal


class Mesa(Desk):
    """The desk of the others, that write as the administrator, and the broker with its role."""

    ring = MINUTE  # what the recorder held of an instrument: the minute of the entry is whole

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
    the minute in which the connection comes back, and waits for its candle. So there is a proof
    of life in the second after the last cut of each market, and these tests begin when that
    minute is over and what the recorder holds of an instrument (``Mesa.ring``) begins after it."""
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
        after(back[0].replace(second=0, microsecond=0) + MINUTE + Mesa.ring)


@pytest.fixture
def desk(admin: psycopg.Connection, connect: Callable[..., psycopg.Connection]) -> Iterator[Mesa]:
    with connect("kbot_broker") as broker:
        made = Mesa(admin, broker)
        yield made
        cuadra(admin, made.paper)  # whatever the test did, the journal says all of it


@pytest.fixture
def brief(admin: psycopg.Connection, connect: Callable[..., psycopg.Connection]) -> Iterator[Mesa]:
    """With reservations of one second."""
    with connect("kbot_broker") as broker:
        made = Mesa(admin, broker, ttl=1)
        yield made
        cuadra(admin, made.paper)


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
        early: bool = False,
    ) -> None:
        self.desk, self.direction = desk, direction
        self.market = "SPOT" if spot else "FUTURES"
        self.symbol = spot_symbol() if spot else future_symbol()
        if early:
            self.at_a_new_minute()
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

    def at_a_new_minute(self) -> None:
        """What follows is in one minute, in which the connection says something every second, as
        it does: after a silence, one operation more could change what is released."""
        conn, minute = self.desk.conn, self.desk.now().replace(second=0, microsecond=0)
        silence = call(
            conn,
            "SELECT max(x.gap) FROM (SELECT segundo, segundo - lag(segundo) OVER (ORDER BY segundo)"
            " AS gap FROM market.feed_proofs WHERE market = %s AND segundo >= %s) x"
            " WHERE x.segundo >= %s",
            *(self.market, minute - MINUTE, minute),
        )
        if self.desk.now().second >= 20 or (silence is not None and silence > 10 * SECOND):
            after(minute + MINUTE)
        b = batch_after(conn, self.desk.now())
        last = call(conn, "SELECT max(segundo) FROM market.feed_proofs WHERE market = %s",
                    self.market)  # fmt: skip
        t = max(last or b.hasta, b.hasta - MINUTE) + SECOND * 1.5
        while t < b.hasta:
            b.proofs.append(proof(t, self.market))
            t += SECOND
        write(conn, b)
        after(b.hasta)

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
        size: str = "9",
        deep: Sequence[Sequence[str]] = (),
    ) -> datetime:
        """A batch with an operation, a mark (perhaps a late one, of ``tau``) and a book, of that
        size and with those ``deep`` bids under it, all received together."""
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
            sides = Jsonb([[book[0], size], *deep]), Jsonb([[book[1], size]])
            number = next(self.desk.sequence)
            b.books = [(second(t), t, self.market, self.symbol, 50, True, number, t, *sides, None)]
        b.proofs = [proof(t, self.market)]
        write(self.desk.conn, b)
        after(b.hasta)
        return t

    def twice(self, price: str) -> None:
        """An operation that comes again, a microsecond later and with that price."""
        conn, t = self.desk.conn, self.feed(**self.quiet)
        self.step()
        b = batch_after(conn, self.desk.now())
        same = call(
            conn,
            "SELECT sequence FROM market.feed_trades WHERE symbol = %s AND recibido = %s",
            *(self.symbol, t),
        )
        when = f"{int(t.timestamp() * 1000)}001000"
        b.trades = [(just_before(b), "FUTURES", self.symbol, when, same, price, "1", "buy")]
        b.proofs = [proof(just_before(b))]
        write(conn, b)
        after(b.hasta)

    def step(
        self,
        look: Callable[[psycopg.Connection, Hecho], None] | None = None,
        lote: Corte | None = None,
    ) -> Hecho:
        """A step, and with ``look``, that sees what it wrote before it is confirmed."""

        def work(conn: psycopg.Connection, at: datetime) -> Hecho:
            follower = Seguidor(self.desk.paper).al_dia(conn)
            check("R16", follower.resultado.consistente, f"{follower.resultado}")
            done = dar(conn, at, self.service, follower, self.reservation, lote)
            if look is not None:
                look(conn, done)
            return done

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

    def after_a_batch(self, **feed: Any) -> Hecho:
        self.feed(**(feed or self.quiet))
        return self.step()

    def enter(self) -> Hecho:
        self.feed(**self.quiet)
        return self.until("the entry", **self.quiet)

    def candle(self, minute: datetime, unseen: int = 0) -> tuple[Any, ...]:
        """What KuCoin says of a minute: the prices of its operations and their volume, that
        counts the two sides of each, with some that never arrived, of prices already seen. Of one
        with several versions, the first one received."""
        prices = [
            row[0]
            for row in self.desk.conn.execute(
                "SELECT price::numeric FROM (SELECT DISTINCT ON (sequence) *"
                " FROM market.feed_trades WHERE market = %s AND symbol = %s"
                " ORDER BY sequence, recibido, orden) t"
                " WHERE div(kucoin_time::numeric, 60000000000) = extract(epoch FROM %s) / 60"
                " ORDER BY kucoin_time::numeric, sequence::numeric",
                (self.market, self.symbol, minute),
            ).fetchall()
        ] or [D(100)]
        said = call(
            self.desk.conn,
            "SELECT count(DISTINCT sequence) FROM market.feed_trades WHERE market = %s"
            " AND symbol = %s AND div(kucoin_time::numeric, 60000000000)"
            " = extract(epoch FROM %s) / 60",
            *(self.market, self.symbol, minute),
        )
        volume = 2 * (int(str(said)) + unseen)
        return prices[0], max(prices), min(prices), prices[-1], volume

    def minutes(
        self,
        unseen: int = 0,
        checked: bool = True,
        silent: Collection[datetime] = (),
        unmarked: Collection[datetime] = (),
    ) -> datetime:
        """The recorder closes all the minutes of the life, and checks their operations. What
        follows is in the last of them: the window of a closing goes 10 s beyond it, and a cut in
        the next minute would need that one too. ``unseen`` is of the first. Those ``silent`` have
        no candle, and those ``unmarked`` none of the mark."""
        now = self.desk.now()
        if now.second >= 35:
            after(now.replace(second=0, microsecond=0) + MINUTE)
            now = self.desk.now()
        first = minute = self.born.replace(second=0, microsecond=0)
        create_partitions(self.desk.conn, minute.date(), now.date())
        while minute <= now:
            for channel in ("trade", "mark-price"):
                self.desk.conn.execute(
                    "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                    " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                    " VALUES ('FUTURES', %s, %s, %s, 'S1', %s, 0, 0, 0)",
                    (self.symbol, channel, minute, 0 if minute in silent else 60),
                )
            if minute not in silent:
                seen = self.candle(minute, unseen if minute == first else 0)
                self.desk.conn.execute(
                    "INSERT INTO market.candles (series, market, symbol, open_time, open, high,"
                    " low, close, volume, turnover, ws_volume, ws_turnover, state, evidence,"
                    " flow_channel, flow_state) VALUES ('last', 'FUTURES', %s, %s, %s, %s, %s, %s,"
                    " %s, 400, 4, 400, 'cerrada_cruzada', 'vela_cruzada_consistente', 'trade',"
                    " 'S1')",
                    (self.symbol, minute, *seen),
                )
            if minute not in unmarked:
                self.desk.conn.execute(
                    "INSERT INTO market.candles (series, market, symbol, open_time, open, high,"
                    " low, close, state, evidence, samples, flow_channel, flow_state) VALUES"
                    " ('mark', 'FUTURES', %s, %s, 100, 111, 99, 100, 'cerrada_propia',"
                    " 'construida_flujo', 60, 'mark-price', 'S1')",
                    (self.symbol, minute),
                )
            minute += MINUTE
        if checked:
            self.checks()
        return first

    def checks(self) -> list[tuple[str, tuple[str, ...]]]:
        """The recorder checks the operations of each minute with its candle, after its batch."""
        self.feed()
        found = []
        for vela in alimento_db.por_contrastar(self.desk.conn, self.born - MINUTE, frozenset(), 99):
            if vela.symbol == self.symbol:
                done = alimento_db.leer_comprobacion(self.desk.conn, vela)
                check("R16", done is not None and done.resultado is not None, f"no check: {done}")
                alimento_db.escribir_comprobacion(self.desk.conn, done)
                found.append((done.resultado.resultado, done.resultado.motivos))
        return found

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
    first = life.until("the entry", **low)
    mark = reached(life)
    check("R16", first.asentada is None and mark[1:] == (None, False, False), f"up to date: {mark}")
    crossed = desk.conn.execute(
        "SELECT stop_seq, observation FROM trading.stop_crossings WHERE position_id = %s",
        (life.position,),
    ).fetchall()
    check("R16", crossed == [(1, "entrada")], f"the crossing of the entry: {crossed}")
    life.feed(**low)
    end = life.until("the stop", **low)
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1] == ("stop", "libro", 3), f"{life.lots()}")
    check("R16", reached(life)[1:] == (end.asentada, False, True), f"{reached(life)}, {end}")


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


# What a step knows of the closed minutes: all of it, and only from when it was known.


def said(life: Operativa, conn: psycopg.Connection | None = None) -> tuple[Any, ...]:
    """What the steps of a life left written: its corrections, its groups and its last evidence,
    with the mark of the batch it is of."""
    conn = conn or life.desk.conn
    events = conn.execute(
        "SELECT e.kind, s.revision, s.correction_sha256 FROM ledger.events e"
        " JOIN trading.sim_result_events s USING (event_id) WHERE e.position_id = %s"
        " ORDER BY s.revision, e.kind, e.dedupe_key",
        (life.position,),
    ).fetchall()
    evidence = conn.execute(
        "SELECT e.revision, e.evidence::jsonb, e.available_until FROM trading.sim_evidence e"
        " JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
        " ORDER BY e.revision DESC LIMIT 1",
        (life.position,),
    ).fetchone()
    return events, evidence


class Undone(Exception):
    """A step that is not confirmed."""


def rehearsed(life: Operativa) -> tuple[Any, ...]:
    """A step that is undone: what it did, and what it had written."""
    out: list[Any] = []

    def look(conn: psycopg.Connection, done: Hecho) -> None:
        out.extend((done.grupos, done.revision, done.cruce, done.liberada, said(life, conn)))
        raise Undone

    with pytest.raises(Undone):
        life.step(look)
    return tuple(out)


# How far a step got (§7.7.5): what the round of the broker declares from it.


def reached(life: Operativa) -> tuple[Any, ...]:
    """What the last step of a life says: its batch, up to where all is settled, whether it ran
    out of work, and whether nothing is booked after it."""
    row = life.desk.conn.execute(
        "SELECT batch_id, processed_until, exhausted, settled FROM trading.life_steps"
        " WHERE reservation_id = %s",
        (life.reservation,),
    ).fetchone()
    assert row is not None, "R16 | the step says nothing of how far it got"
    return row


def last_batch(desk: Mesa) -> int:
    return call(desk.conn, "SELECT max(batch_id) FROM market.feed_batches")


def work_of(written: tuple[Any, ...]) -> int:
    return written[1][1]["modelo"]["b_trabajo"]


def limited(life: Operativa, limit: int) -> None:
    life.service = replace(life.service, modelo=replace(MODELO, b_trabajo=limit))


def test_each_step_says_how_far_it_got(desk: Mesa) -> None:
    life = Operativa(desk)
    done = life.enter()
    mark = reached(life)
    want = (last_batch(desk), done.asentada, False, False)
    check("R16", mark == want, f"its entry, without what is born with it: {mark}, {done}")
    before = None
    for _ in range(4):
        done = life.after_a_batch()
        mark = reached(life)
        check("R16", mark == (last_batch(desk), done.asentada, False, True), f"{mark}, {done}")
        check("R16", done.asentada == done.paso.linea.procesado_hasta, f"another mark: {done}")
        check("R16", before is None or done.asentada > before, f"it does not advance: {done}")
        before = done.asentada
    mark, again = reached(life), life.step()
    check("R16", again.paso is None and reached(life) == mark, f"the same batch, twice: {again}")


def test_a_step_goes_up_to_the_batch_of_its_round_and_no_further(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed(**life.quiet)
    round_ = corte(desk.conn, desk.now())
    for _ in range(4):
        life.feed("94", "95", ("94", "94.1"))
    done = life.step(lote=round_)
    check("R16", (done.hasta, done.cruce) == (round_.hasta, False), f"beyond its round: {done}")
    check("R16", reached(life)[0] == round_.lote, f"{reached(life)}, {round_}")
    known = said(life)
    now = life.step()
    check("R16", now.cruce and now.hasta > round_.hasta, f"the crossing: {now}")
    mark = reached(life)
    late = life.step(lote=round_)
    check("R16", late.paso is None and reached(life) == mark, f"it goes back: {late}")
    check("R16", said(life) != known or now.grupos == 0, "nothing was written")


def test_what_comes_late_does_not_take_the_mark_back(
    desk: Mesa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the line now waits at an instant before what was settled, by something that arrives
    late, what was said stands: it is of what had arrived."""
    life = Operativa(desk)
    life.enter()
    quiet = life.after_a_batch()
    whole = broker.avanzar

    def behind(*args: Any, **options: Any) -> Any:
        paso = whole(*args, **options)
        earlier = quiet.asentada - SECOND
        return replace(paso, linea=replace(paso.linea, procesado_hasta=earlier))

    monkeypatch.setattr(broker, "avanzar", behind)
    for _ in range(2):
        waits = life.after_a_batch()
        check("R16", waits.asentada == quiet.asentada, f"the mark goes back: {waits.asentada}")
        mark = (last_batch(desk), quiet.asentada, False, True)
        check("R16", reached(life) == mark, f"{reached(life)}, and not {mark}")
    monkeypatch.setattr(broker, "avanzar", whole)
    then = life.after_a_batch()
    check("R16", then.asentada > quiet.asentada, f"and it does not go on: {then.asentada}")


def test_what_is_settled_without_enough_work_leaves_nothing(
    desk: Mesa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop is crossed, and booking it takes more than the limit: the step writes only that it
    ran out, also when it does after writing the crossing. A service with a larger one goes on,
    and the life keeps it."""
    beyond: dict[str, Any] = {"price": "94", "mark": "95", "book": ("94", "94.1")}
    life = Operativa(desk)
    limited(life, 1)
    life.enter()
    quiet = life.after_a_batch()
    known = said(life)
    check("R16", work_of(known) == 1, f"the limit of the evidence: {known[1][1]}")
    whole, plays = broker.avanzar, []

    def second(*args: Any, **options: Any) -> Any:
        plays.append(1)
        if len(plays) == 2:
            raise SinTrabajo("more than 1 events played")
        return whole(*args, **options)

    for given in (whole, second):
        monkeypatch.setattr(broker, "avanzar", given)
        limited(life, 1 if given is whole else 5_000)
        for _ in range(3):
            life.feed(**beyond)
        done = life.step()
        check("R16", done.agotada == "more than 1 events played", f"it did it: {done}")
        check("R16", (done.grupos, done.cruce, done.paso) == (0, False, None), f"{done}")
        check("R16", done.asentada == quiet.asentada, f"how far it got: {done}")
        mark = (last_batch(desk), quiet.asentada, True, True)
        check("R16", reached(life) == mark, f"{reached(life)}")
        check("R16", said(life) == known, f"it left something: {said(life)}")
        crossed = call(
            desk.conn,
            "SELECT count(*) FROM trading.stop_crossings WHERE position_id = %s",
            life.position,
        )
        check("R16", crossed == 0, "the crossing of a step that wrote nothing")
    check("R16", len(plays) == 2, "the crossing was not found the first time")
    end = life.step()  # the same batch: with more work, it is another attempt
    what = (end.agotada, end.cruce, end.grupos)
    check("R16", what == (None, True, 0), f"it does not go on: {what}")
    check("R16", reached(life) == (last_batch(desk), end.asentada, False, True), f"{reached(life)}")
    life.until("the stop", **beyond)
    limited(life, 1)
    end = life.after_a_batch(**beyond)
    check("R16", end.agotada is None, f"the limit of the life is not kept: {end.agotada}")
    check("R16", work_of(said(life)) == 5_000, f"{said(life)[1][1]}")


def test_the_worlds_that_do_not_fit_wait(desk: Mesa, monkeypatch: pytest.MonkeyPatch) -> None:
    """PR9: they are tried again 10 s after they ran out, and then after 20 s more, by what the
    evidence says and nothing else: each step starts from it. The stop does not wait for them, and
    with enough work the third time, the account is free again."""
    life = Operativa(desk)
    life.enter()
    whole, tried = vivo.mundos, []
    at: list[datetime] = []  # of the attempts

    def worlds(*args: Any) -> Any:
        tried.append(args[5])
        if len(at) < 2:
            raise SinTrabajo("more than 5000 events played")
        return whole(*args)

    monkeypatch.setattr(vivo, "mundos", worlds)
    beyond: dict[str, Any] = {"price": "94", "mark": "95", "book": ("94", "94.1")}
    waits = [timedelta(0), 10 * SECOND, 20 * SECOND]
    booked = 0
    while len(at) < 3:
        n = len(at)
        done = life.after_a_batch(**(beyond if n == 2 else life.quiet))
        booked += done.grupos
        evidence = said(life)[1][1]
        attempt = len(tried) > n
        check("R16", attempt == (not at or done.hasta >= at[-1] + waits[n]), f"{done.hasta}: {at}")
        want = "aplazados" if not attempt else "agotados" if n < 2 else "completos"
        check("R16", done.paso.alcance == want, f"{done.paso.alcance}, and not {want}")
        if attempt:
            at.append(done.hasta)
            kept = evidence["agotados"] and (
                evidence["agotados"]["veces"],
                datetime.fromisoformat(evidence["agotados"]["hasta"]),
            )
            check("R16", kept == ((n + 1, at[-1]) if n < 2 else None), f"for the next: {kept}")
            check("R16", evidence["mundos"] == want, f"the evidence says {evidence['mundos']}")
        check("R16", evidence["bloqueada"] is (len(at) < 3), f"blocked, {want}: {evidence}")
        check("R16", reached(life)[1:] == (done.asentada, False, True), f"{reached(life)}")
        if n == 2 and not attempt:
            check("R16", not done.liberada and not life.judged(), "classified without its worlds")
    check("R16", booked == 1 and done.paso.linea.posicion.cerrada, f"the stop waited: {booked}")


def test_a_life_is_not_released_while_its_worlds_wait(
    desk: Mesa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed life with all its minutes: when its worlds run out it has no bound, and it is not
    judged until they are tried another time: what is retained would never improve."""
    life = Operativa(desk)
    life.enter()
    beyond: dict[str, Any] = {"price": "94", "mark": "95", "book": ("94", "94.1")}
    life.until("the stop", **beyond)
    life.minutes()
    life.slots()
    whole, short = vivo.mundos, []

    def worlds(*args: Any) -> Any:
        if not short:
            short.append(args[5])
            raise SinTrabajo("more than 5000 events played")
        return whole(*args)

    monkeypatch.setattr(vivo, "mundos", worlds)
    out = life.after_a_batch(**beyond)
    told, known = life.judged(), said(life)
    check("R16", not told and not out.liberada, f"{told}, {out.liberada}")
    until = out.hasta + 10 * SECOND
    while True:
        done = life.after_a_batch(**beyond)
        if done.hasta >= until:
            break
        check("R16", done.paso.alcance == "aplazados" and not done.liberada, f"{done.paso.alcance}")
        check("R16", (life.judged(), said(life)) == (told, known), f"{life.judged()}, {told}")
    check("R16", done.liberada and life.judged()[-1][-1] == "final_modelo", f"{life.judged()}")


def test_an_operation_that_did_not_arrive_may_have_crossed_the_stop_first(
    desk: Mesa, connect: Callable[..., psycopg.Connection]
) -> None:
    """F5E5B-05: the operations received cross the target and then the stop, and their book sells
    at 90. The candle has one more, and the same prices: it may have crossed the stop before."""
    beyond: dict[str, Any] = {"mark": "95", "book": ("90", "90.1")}
    life = Operativa(desk, early=True)
    life.enter()
    life.feed("111", "110", ("90", "90.1"))
    life.until("the target", price="111", mark="110", book=("90", "90.1"))
    life.feed("94", **beyond)
    life.step()
    known = said(life)
    life.minutes(unseen=1, checked=False)
    life.slots()
    life.feed(**beyond)
    waits = life.step()
    check("R16", not waits.liberada and not life.judged(), f"without its check: {waits}")
    check("R16", said(life) == known, f"corrected before its check: {said(life)}")
    found = life.checks()
    check("R16", found == [("discrepa", ("volumen",))], f"the same prices, and more: {found}")
    before = rehearsed(life)
    check("R16", before[-1] == known, f"known before it was: {before}")
    life.feed(**beyond)
    end = life.step()
    told, (events, evidence) = life.judged(), said(life)
    want = ("parcial", "parcial", "no_aplica", "cumple", "acotada")
    check("R16", [j[1:] for j in told] == [want], f"it is not complete: {told}")
    check("R16", evidence[1]["final"]["rango"] == ["29.622", "-30.342"], f"{evidence}")
    check("R16", [e[0] for e in events].count("correccion") == 1, f"what is kept: {events}")
    check("R16", end.liberada and evidence[1]["retenido"] == "-30.342", f"{end}, {evidence}")
    with connect("kbot_broker") as desk.broker:
        life.feed(**beyond)
        life.step()
    check("R16", (life.judged(), said(life)) == (told, (events, evidence)), "corrected again")


def test_two_versions_of_an_operation_leave_no_bound(desk: Mesa) -> None:
    """F5E5B-05: nothing says which of the two is true, and one of them crosses the stop. Until
    that is known the first one received counts, and the other, a microsecond later, is not
    another operation."""
    life = Operativa(desk, early=True)
    life.enter()
    life.twice("94")
    quiet = life.step()
    life.feed(**life.quiet)
    later = life.step()
    check("R16", not quiet.cruce and not later.cruce, f"it crosses the stop: {quiet}, {later}")
    life.until("the target", price="111", mark="110")
    life.minutes(checked=False)
    life.slots()
    found = life.checks()
    check("R16", found[0][0] == "discrepa" and found[0][1][0] == "contradictoria", f"{found}")
    life.feed(mark="110")
    end = life.step()
    evidence = said(life)[1]
    check("R16", not life.judged(), f"without a bound: {life.judged()}")
    check("R16", not end.liberada and evidence[1]["bloqueada"], f"a bound: {evidence}")


@pytest.mark.parametrize(
    ("direction", "after_check"), [(1, False), (-1, True)], ids=["long", "short-after-its-check"]
)
def test_another_version_of_an_operation_is_in_no_extreme(
    desk: Mesa, connect: Callable[..., psycopg.Connection], direction: int, after_check: bool
) -> None:
    """F5E5B-09: its first version, the candle and the aggregates of the recorder say that the
    minute reached no level; the other version crosses the stop. The target is of another minute.
    The recorder may have checked the minute before the other one came: it says that it is right."""
    stop, first, other, target, books = (
        ("95.1", "101", "94", "111", ("90", "90.1"))
        if direction == 1
        else ("104.9", "99", "106", "89", ("109.9", "110"))
    )
    life = Operativa(desk, direction, stop, early=True)
    life.enter()
    t = life.feed(first, "100", books)
    life.step()
    same = call(
        desk.conn,
        "SELECT sequence FROM market.feed_trades WHERE symbol = %s AND recibido = %s",
        *(life.symbol, t),
    )

    def again() -> None:
        b = batch_after(desk.conn, desk.now())
        nanos = f"{int(t.timestamp() * 1000)}001000"
        b.trades = [(just_before(b), "FUTURES", life.symbol, nanos, same, other, "1", "buy")]
        b.proofs = [proof(just_before(b))]
        write(desk.conn, b)
        after(b.hasta)

    after(t.replace(second=0, microsecond=0) + MINUTE)
    if not after_check:
        again()
    end = life.until("the target", price=target, mark="100", book=books)
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    life.minutes(checked=False)
    life.slots()
    found = life.checks()
    want = ("compatible", ()) if after_check else ("discrepa", ("contradictoria",))
    check("R16", found[0] == want, f"the check of its minute: {found}")
    if after_check:
        again()
    life.feed(mark="100", book=books)
    done = life.step()
    told, known = life.judged(), said(life)
    check("R16", not told, f"judged without a bound: {told}")
    check("R16", known[1][1]["bloqueada"] and not done.liberada, f"a bound: {known[1]}")
    with connect("kbot_broker") as desk.broker:
        life.feed(mark="100", book=books)
        life.step()
    check("R16", (life.judged(), said(life)[0]) == (told, known[0]), "written again")


@pytest.mark.parametrize(
    ("direction", "other"),
    [(1, None), (-1, None), (1, "another"), (1, "copy")],
    ids=["long", "short", "two-say-it", "a-copy"],
)
def test_a_witness_of_the_target_with_two_versions(
    desk: Mesa, connect: Callable[..., psycopg.Connection], direction: int, other: str | None
) -> None:
    """F5E5B-10: the crossing of the target comes late, after a close is decided, and an operation
    received before says that it had been crossed by then. That one comes again when its minute
    has been checked, from before the crossing: the close may have sold first. Unless there is
    another one that says it, or that what comes again is a copy of a version that came before the
    close and says it too (F5E5B-11)."""
    stop, target, books = (
        ("95.1", "111", ("90", "90.1")) if direction == 1 else ("104.9", "89", ("109.9", "110"))
    )
    life = Operativa(desk, direction, stop, early=True)
    life.enter()
    crossing = next(desk.sequence)
    t = life.feed("100", "100", books)
    witness = call(
        desk.conn,
        "SELECT sequence FROM market.feed_trades WHERE symbol = %s AND recibido = %s",
        *(life.symbol, t),
    )
    life.feed("100" if other == "another" else None, "100", books)

    def said_late(before: int, sequence: object, price: str) -> None:
        b = batch_after(desk.conn, desk.now())
        nanos, at = f"{int(t.timestamp() * 1000) - before}000000", just_before(b)
        b.trades = [(at, "FUTURES", life.symbol, nanos, str(sequence), price, "1", "buy")]
        b.marks = [(at, life.symbol, str(int(at.timestamp() * 1000)), "100")]
        b.proofs = [proof(at)]
        write(desk.conn, b)
        after(b.hasta)

    def checked() -> None:
        life.minutes(checked=False)
        found = life.checks()
        check("R16", found[0] == ("compatible", ()), f"the check of its minute: {found}")

    if other == "copy":  # both versions before the close, and the second one after the check
        checked()
        said_late(50, witness, "100")
    for _ in range(3):  # until it is released
        life.feed(mark="100", book=books)
    check("R16", life.step().grupos == 0, "nothing has happened yet")
    desk.closing(life.position, "3")
    said_late(100, crossing, target)
    end = life.step()
    if not end.grupos:
        end = life.until("the target", mark="100", book=books)
    check("R16", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R16", life.lots()[-1][:2] == ("objetivo", "op"), f"the target came first: {life.lots()}")
    if other != "copy":
        checked()
    life.slots()
    booked = said(life)[0]
    said_late(50 if other == "copy" else 200, witness, "100")
    done = life.step()
    told, known = life.judged(), said(life)
    check("R16", known[0] == booked, f"what is booked does not change: {known[0]}, {booked}")
    if other:
        check("R16", [j[2] for j in told] == ["cumple"] and done.liberada, f"{told}, {done}")
        kept = known[1][1]["retenido"], known[1][1]["final"]["rango"]
        check("R16", kept == ("29.622", None), f"the target, without a range: {known[1]}")
        with connect("kbot_broker") as desk.broker:
            life.feed(mark="100", book=books)
            life.step()
        check("R16", (life.judged(), said(life)) == (told, known), "written again")
        return
    check("R16", not told, f"judged without a bound: {told}")
    check("R16", known[1][1]["bloqueada"] and not done.liberada, f"a bound: {known[1]}")
    with connect("kbot_broker") as desk.broker:
        life.feed(mark="100", book=books)
        life.step()
    check("R16", (life.judged(), said(life)[0]) == (told, known[0]), "written again")


@pytest.mark.parametrize("late", ["terminal", "candle"])
def test_what_is_known_later_does_not_exist_yet(
    desk: Mesa, connect: Callable[..., psycopg.Connection], late: str
) -> None:
    """F5E5B-06: the state of a minute gives worlds, and worlds give corrections. So a step reads
    it as it was at the mark of its batch, however late it is attended; and a later one, once."""
    life = Operativa(desk, early=True)
    life.enter()
    minute = life.born.replace(second=0, microsecond=0)
    row = (life.symbol, minute)
    if late == "candle":
        life.minutes()
        desk.conn.execute(
            "INSERT INTO market.minute_status (market, symbol, minute_start, status, candle_state,"
            " flow_channel, flow_state, candle_series) VALUES ('FUTURES', %s, %s, 'datos',"
            " 'cerrada_cruzada', 'trade', 'S1', 'last')",
            row,
        )
    else:
        create_partitions(desk.conn, minute.date(), minute.date())
        desk.conn.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('FUTURES', %s, 'trade', %s, 'S1', 60, 0, 0, 0)",
            row,
        )
    life.feed(**life.quiet)
    before = rehearsed(life)
    if late == "candle":  # KuCoin sent it before the REST one; it crosses the stop
        desk.conn.execute(
            "INSERT INTO market.late_ws_candles (market, symbol, open_time, published_at, open,"
            " high, low, close, volume, turnover, received_at, latest) VALUES ('FUTURES', %s, %s,"
            " %s, 100, 100, 94, 100, 9, 900, %s, true)",
            (*row, minute + MINUTE, desk.now()),
        )
    else:
        desk.conn.execute(
            "INSERT INTO market.minute_status (market, symbol, minute_start, status, candle_state,"
            " flow_channel, flow_state) VALUES ('FUTURES', %s, %s, 'sin_operaciones_probable',"
            " 'ausencia_sin_trades_probable', 'trade', 'S1')",
            row,
        )
    check("R16", rehearsed(life) == before, "the same batch says another thing")
    life.step()
    check("R16", said(life) == before[-1], f"what is written: {said(life)}")
    with connect("kbot_broker") as desk.broker:
        life.step()
        check("R16", said(life) == before[-1], "the same batch, after a restart")
        life.feed(**life.quiet)
        life.step()
        known = said(life)
        blocked = (before[-1][1][1]["bloqueada"], known[1][1]["bloqueada"])
        check("R16", blocked == (False, True), f"a later batch knows it: {known}")
        life.feed(**life.quiet)
        life.step()
        check("R16", said(life) == known, f"known twice: {said(life)}")


def test_the_states_of_the_minutes_stay_as_they_were(desk: Mesa) -> None:
    """F5E5B-06: what was read of the minutes at an instant is read again of that instant, after
    all that came later: terminal states, trades and candles of the WebSocket, that decide their
    state again, and extremes that go farther."""
    conn, symbol = desk.conn, future_symbol()
    future_metadata(desk, symbol, desk.now() - timedelta(hours=1))
    start = desk.now().replace(second=0, microsecond=0) - 10 * MINUTE
    create_partitions(conn, start.date(), desk.now().date())
    whole, probable, silent, *flats = (start + n * MINUTE for n in range(5))
    for minute in (whole, probable, silent, *flats):
        conn.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('FUTURES', %s, 'trade', %s, 'S1', %s, 0, 0, 0)",
            (symbol, minute, 60 if minute == whole else 0),
        )
    status = (
        "INSERT INTO market.minute_status (market, symbol, minute_start, status, candle_state,"
        " flow_channel, flow_state, candle_series) VALUES ('FUTURES', %s, %s, %s, %s, 'trade',"
        " 'S1', %s)"
    )
    candle = (
        "INSERT INTO market.late_ws_candles (market, symbol, open_time, published_at, open, high,"
        " low, close, volume, turnover, received_at, latest) VALUES ('FUTURES', %s, %s, %s, 100,"
        " 101, %s, 100, 8, 800, now(), %s)"
    )
    rest = (
        "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
        " close, volume, turnover, ws_volume, ws_turnover, state, evidence, flow_channel,"
        " flow_state) VALUES ('last', 'FUTURES', %s, %s, 100, %s, %s, 100, %s, %s, %s, %s,"
        " 'cerrada_cruzada', 'vela_cruzada_consistente', 'trade', 'S1')"
    )
    flat = (  # a late one that says no trade, as that of REST: the minute is decided again
        "INSERT INTO market.late_ws_candles (market, symbol, open_time, published_at, open, high,"
        " low, close, volume, turnover, received_at, latest) VALUES ('FUTURES', %s, %s, %s, 100,"
        " 100, 100, 100, 0, 0, now(), true)"
    )
    trade = (
        "INSERT INTO market.trading_seen_late (market, symbol, minute_start, received_at)"
        " VALUES ('FUTURES', %s, %s, now())"
    )
    none = ("sin_operaciones_probable", "ausencia_sin_trades_probable", None)
    writes: list[tuple[str, tuple[Any, ...], bool]] = [  # and whether they change something
        (rest, (symbol, whole, 101, 99, 8, 800, 8, 800), True),
        (status, (symbol, whole, "datos", "cerrada_cruzada", "last"), True),
        (candle, (symbol, whole, whole + 61 * SECOND, 99, True), False),
        (candle, (symbol, whole, whole + 62 * SECOND, 94, True), True),
        (candle, (symbol, whole, whole + 63 * SECOND, 90, True), True),
        (status, (symbol, probable, *none), True),
        (trade, (symbol, probable), True),
        (status, (symbol, silent, *none), True),
        (candle, (symbol, silent, silent + 50 * SECOND, 99, False), True),
    ]
    for minute in flats:
        writes += [
            (rest, (symbol, minute, 100, 100, 0, 0, 0, 0), True),
            (status, (symbol, minute, "datos", "cerrada_cruzada", "last"), True),
            (flat, (symbol, minute, minute + 61 * SECOND), False),
        ]
    writes += [  # and what shows, later, that there were some
        (trade, (symbol, flats[0]), True),
        (candle, (symbol, flats[1], flats[1] + 50 * SECOND, 99, False), True),
    ]
    lote = int(str(call(conn, "SELECT max(batch_id) FROM market.feed_batches")))

    def look(at: datetime) -> Series:
        return series(Lectura(conn, Corte(lote, at), ("FUTURES", symbol)), start, 2 * SECOND)

    seen = [(desk.now(), look(desk.now()))]
    for sql, params, changes in writes:
        conn.execute(sql, params)
        at = desk.now()
        found = look(at)
        check("R16", (found != seen[-1][1]) == changes, f"{params}: {found}")
        seen.append((at, found))
    for at, found in seen:
        again = look(at)
        check("R16", again == found, f"at {at} it said {found}, and now it says {again}")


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


# Contracts of a fraction of a coin (KS1, §7.12.4): who reads the life does not change it (F5K2-06).


class Centesimas(Operativa):
    """Its contracts are of 0.01 coins, which is the step of its exchange."""

    def contract(self, past: datetime) -> None:
        super().contract(past)
        self.desk.conn.execute(
            "INSERT INTO market.instruments (market, symbol, observed_at, base_currency,"
            " quote_currency, settle_currency, tick_size, quantity_step, multiplier,"
            " trading_status, is_trading, raw) SELECT market, symbol, observed_at + interval"
            " '1 minute', base_currency, quote_currency, settle_currency, tick_size, 0.01, 1,"
            " trading_status, is_trading, raw FROM market.instruments WHERE symbol = %s",
            (self.symbol,),
        )


def test_a_life_of_fractions_of_a_coin_is_the_same_for_every_caller(desk: Mesa) -> None:
    """It is read, and its target is booked, as with the usual context: with one digit, a contract
    could be of nothing."""
    life = Centesimas(desk)
    life.enter()
    check("KS1", life.lots() == [("entrada", "entrada", 3)], f"{life.lots()}")

    def read() -> str:
        return repr(leer_vida(desk.conn, desk.paper, life.reservation, MODELO))

    whole = read()
    check("KS1", "multiplier=Decimal('0.01')" in whole, f"another contract: {whole}")
    for prec, who in itertools.product((1, 3, 28, 80), CALLERS):
        with caller(prec, *who):
            found = read()
        check("KS1", found == whole, f"{prec}, {who}: another life is read: {found}")
    for _ in range(12):  # the target settles some batches after its crossing
        life.feed("111", "110")
        booked = rehearsed(life)
        if booked[0]:
            break
        life.step()
    else:
        raise AssertionError(f"KS1 | nothing is booked: {booked}")
    for prec, who in ((1, CALLERS[0]), (3, CALLERS[-1]), (1, CALLERS[-1])):
        with caller(prec, *who):
            found = rehearsed(life)
        check("KS1", found == booked, f"{prec}, {who}: another step: {found}, and not {booked}")
    end = life.step()
    check("KS1", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
