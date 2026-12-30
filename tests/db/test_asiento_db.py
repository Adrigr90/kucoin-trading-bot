"""The settlement in PostgreSQL (02 §7.5.7 and §7.5.8; F5-E5a, part 3), in the PostgreSQL of the
CI: the lots of each transition, the crossings, the funding, the release of a life, the record
of the bridge and the observations of the fees.

The lots are written here as the broker will send them, with the events of the library; the
books, the marks and the rates are rows of the feed. Each test works on a paper account and on
symbols of its own.
"""

from __future__ import annotations

import copy
import itertools
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.ledger import accounts
from kbot.ledger.accounts import MONEDA
from kbot.ledger.book import Book, aplicar
from kbot.ledger.db import payload
from kbot.ledger.events import (
    CierreFutures,
    CierrePolvo,
    CompraSpot,
    Event,
    Fee,
    Funding,
    Liberacion,
    Liquidacion,
    MargenFutures,
    VentaPolvo,
    VentaSpot,
)
from tests.db.test_alimento import after, batch_after, just_before, ns_of, proof, second, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_intenciones_db import (
    LONG,
    Connect,
    Layer,
    consume,
    moment,
    replace_id,
    seen,
    spot_metadata,
    spot_symbol,
)
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_resultados import request as result_request
from tests.db.test_riesgo_db import BOOKING_TABLES, canonical, locked, one, sha
from tests.db.test_signals import PLAIN_INSERT, signal

pytestmark = pytest.mark.db

# The rules of these tests, as "Rn | what failed", are those of 02 §7.5.13:
#   R2 the idempotency; R5 the ends; R7 the settlement; R8 the lock; R10 the permissions;
#   R11 the life and its release; R12 the bridge.

D = Decimal
SECOND = timedelta(seconds=1)
CONFIRMATION = 1_000  # the c, in microseconds
C = timedelta(microseconds=CONFIRMATION)
SILENCE = 20_000_000  # the V, in microseconds
DELTA = 10_000_000  # the δ, in microseconds: 20 s apart, two events compete in any minute
# the table of the tiers that a position of Futures keeps
TIER = {"level": 1, "min_risk_limit": "0", "max_risk_limit": "1000", "maintain_margin": "0.005"}
TABLE = {"table_id": "t-1", "tiers": [TIER]}
TIERS = canonical(TABLE)
SETTLE = "SELECT trading.settle_lot(%s, %s)"
STEP = "SELECT trading.record_step(%s, %s, %s, %s, %s, NULL, NULL)"
SUPERVISE = "SELECT trading.supervise(%s, %s, %s)"
BATCH = "SELECT batch_id, hasta FROM market.feed_batches ORDER BY batch_id DESC"
CROSSING = "SELECT trading.record_crossing(%s, %s)"
FUNDING = "SELECT trading.book_funding(%s, %s)"
COMPONENT = "SELECT trading.settle_component(%s, %s)"
INSTANTS = "SELECT trading.funding_instants(%s, %s, %s)"
RELEASE = "SELECT trading.release_life(%s, %s)"
BRIDGE = "SELECT trading.record_bridge(%s, %s)"
FEES = "SELECT trading.record_fees(%s)"
WRITTEN = (*BOOKING_TABLES, "trading.reservation_ends", "trading.position_states",
           "trading.position_stops", "trading.sim_orders", "ledger.events")  # fmt: skip
Events = Callable[[datetime, str], list[Event]]
# an event of a component: its name, its outcome and what gives its request, from when the
# last of them is released; or, without effect, its instant and its release
Step = tuple[str, str, Any]


OHLC = ("100", "111", "99", "100.5")


def future_symbol() -> str:
    return f"T{uuid.uuid4().hex[:10].upper()}USDTM"


def stamp(t: datetime) -> str:
    """An instant as the simulator names its events by it, to the microsecond."""
    return f"{t.astimezone(UTC):%Y%m%dT%H%M%S%fZ}"


class Desk(Layer):
    """The broker of an account: it books what the simulator decided."""

    def __init__(self, conn: psycopg.Connection, ttl: int = LONG) -> None:
        super().__init__(conn, ttl)
        self.latency = 20_000
        self.sequence = itertools.count(100)
        self.results: dict[str | None, str] = {}

    # what it reads

    def order(self, origin: str, kind: str) -> tuple[str, datetime]:
        row = one(
            self.conn,
            "SELECT order_id::text, acts_at FROM trading.sim_orders"
            " WHERE paper_account_id = %s AND origin = %s AND class = %s",
            self.paper,
            origin,
            kind,
        )
        return row[0], row[1]

    def quote(
        self,
        symbol: str,
        bid: str = "100.4",
        valid: bool = True,
        depth: int = 50,
        size: str = "9",
    ) -> tuple[datetime, int]:
        """A book of this symbol, received and recorded: its reception and its sequence."""
        b = batch_after(self.conn, self.now())
        t, sequence = just_before(b), next(self.sequence)
        after(t)
        market = "SPOT" if "-" in symbol else "FUTURES"
        levels = (sequence, t, Jsonb([[bid, size]]), Jsonb([["100.6", "9"]]), None)
        bad = (None, None, None, None, "secuencia_retrocede")
        b.books = [(second(t), t, market, symbol, depth, valid, *(levels if valid else bad))]
        b.proofs = [proof(t, market)]
        write(self.conn, b)
        return t, sequence

    def observed(
        self,
        symbol: str,
        trades: Iterable[tuple[int, datetime]] = (),
        marks: Iterable[datetime] = (),
        value: str = "100.4",
        market: str | None = None,
        price: str = "110",
    ) -> datetime:
        """Trades, by their sequence, and marks of some instants, received together and recorded:
        their reception."""
        b = batch_after(self.conn, self.now())
        t = just_before(b)
        after(t)
        market = market or ("SPOT" if "-" in symbol else "FUTURES")
        b.trades = [(t, market, symbol, ns_of(at), str(n), price, "1", "buy") for n, at in trades]
        b.marks = [(t, symbol, ns_of(at)[:-6], value) for at in marks]  # in milliseconds
        write(self.conn, b)
        return t

    def candle(
        self, symbol: str, start: datetime, series: str = "last", ohlc: tuple[str, ...] = OHLC
    ) -> datetime:
        """The candle of a minute, with the state of its flow: when it was recorded."""
        market = "SPOT" if "-" in symbol else "FUTURES"
        channel = "trade" if series == "last" else "mark-price"
        flow = "4", "400", "4", "400", None, "cerrada_cruzada", "vela_cruzada_consistente"
        built = None, None, None, None, 60, "cerrada_propia", "construida_flujo"
        with self.conn.transaction():
            self.conn.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " VALUES (%s, %s, %s, %s, 'S1', 60, 0, 0, 0)",
                (market, symbol, channel, start),
            )
            at: datetime = call(
                self.conn,
                "INSERT INTO market.candles (series, market, symbol, open_time, flow_channel,"
                " volume, turnover, ws_volume, ws_turnover, samples, state, evidence, flow_state,"
                " open, high, low, close) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
                " 'S1', %s, %s, %s, %s) RETURNING recorded_at",
                series,
                market,
                symbol,
                start,
                channel,
                *(flow if series == "last" else built),
                *ohlc,
            )
        return at

    def announce(
        self,
        symbol: str,
        following: datetime,
        observed: datetime | None = None,
        step: timedelta = timedelta(hours=8),
        rate: str = "0.0001",
    ) -> None:
        """What KuCoin says of the next funding of a contract, and of the time between two."""
        self.conn.execute(
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate, granularity_ms) VALUES ('FUTURES', %s, 'previsto', %s, %s, %s, %s)",
            (symbol, following, observed or self.now(), rate, step // timedelta(milliseconds=1)),
        )

    # what it sends

    def components(self, position: str | None) -> list[str]:
        """The components booked of a position, as its evidence names them."""
        found = self.conn.execute(
            'SELECT name FROM trading.components WHERE position_id = %s ORDER BY name COLLATE "C"',
            (position,),
        )
        return [name for (name,) in found]

    def evidence(self, position: str | None, **said: Any) -> dict[str, Any]:
        """The next revision of the evidence, which says of which components the result is."""
        result = self.results[position]
        revision = 1 + call(
            self.conn, "SELECT count(*) FROM trading.sim_evidence WHERE result_id = %s", result
        )
        base = {"revision": revision, "sin_cota": False, "componentes": self.components(position)}
        text = canonical(base | said)
        return {
            "result_id": result,
            "revision": revision,
            "evidence": text,
            "evidence_sha256": sha(text),
            "available_until": moment(self.now()),
        }

    def booked(self, events: list[Event]) -> tuple[list[dict[str, Any]], Book]:
        book, records = self.libro.book, []
        for event in events:
            record, book = aplicar(book, replace_id(event, event.key))
            records.append(payload(record))
        return records, book

    def state(self, position: Any, book: Book | None = None) -> Any:
        """Of an intent, its state; of a position, the one a lot leaves in ``book``."""
        if book is None:
            return super().state(position)
        memory = book.futures.get(position)
        spot = [a for a in book.balances if a.position == position and "spot" in str(a.kind)]
        if spot or any(a.position == position and "spot" in str(a.kind) for a in book.closed):
            asset = (spot or [a for a in book.closed if a.position == position])[0].asset
            quantity = book.balance(accounts.spot_qty(str(asset), position))
            cost = book.balance(accounts.spot_cost(str(asset), position))
            return {"quantity": str(quantity), "cost": str(cost)}
        notional = str(memory.notional) if memory else "0"
        return {
            "contracts": memory.contracts if memory else 0,
            "margin": str(book.balance(accounts.margin(position))),
            "entry_notional": notional,
            "opening_value": notional,
        }

    def lot(
        self,
        order: str,
        trigger: str,
        kind: str,
        economic: datetime,
        events: Events,
        position: str | None,
        /,  # ``parts`` may bring the ``order`` that is born with the lot
        released: datetime | None = None,
        book: tuple[datetime, int] | None = None,
        latest: datetime | None = None,
        **parts: Any,
    ) -> tuple[dict[str, Any], Book]:
        """The request of a lot, and the book of the library after it. In a component, it is
        known when the last of its events is released."""
        released = released or economic
        known = max(economic, released, latest or released) + C
        records, left = self.booked(events(known, f"{order}:{trigger}"))
        text = canonical({"orden": order, "disparador": trigger})
        after(known)
        return {
            "order_id": order,
            "trigger": trigger,
            "lot": text,
            "lot_sha256": sha(text),
            "chronology": {
                "kind": kind,
                "economic_at": moment(economic),
                "released_at": moment(released),
                "known_at": moment(known),
                "confirmation_us": CONFIRMATION,
                "book_received_at": moment(book[0]) if book else None,
                "book_sequence": book[1] if book else None,
                "max_silence_us": SILENCE if book else None,
            },
            "events": records,
            "state": None if position is None else self.state(position, left),
            "risk_tiers": None,
            "evidence": self.evidence(position),
        } | parts, left

    def component(
        self, position: str, latest: datetime, *steps: Step, **parts: Any
    ) -> tuple[dict[str, Any], Book]:
        """The request of a component, with its events in the order of the branch, each on the
        book that the one before leaves; and the book after it."""
        whole, events = self.libro.book, []
        for name, outcome, what in steps:
            event = {"name": name, "outcome": outcome}
            if callable(what):
                data, self.libro.book = what(latest)
                event["request"] = {k: v for k, v in data.items() if k != "evidence"}
            else:
                event |= {"economic_at": moment(what[0]), "released_at": moment(what[1])}
            events.append(event)
        left, self.libro.book = self.libro.book, whole
        name = "+".join(sorted(name for name, _, _ in steps))
        names = sorted({*self.components(position), name})
        after(latest + C)
        return {
            "position_id": position,
            "delta_us": DELTA,
            "confirmation_us": CONFIRMATION,
            "events": events,
            "evidence": self.evidence(position, componentes=names),
        } | parts, left

    def send(
        self, sql: str, data: Any, conn: psycopg.Connection | None = None, kind: str = "broker"
    ) -> Any:
        conn = conn or self.conn
        with locked(conn, self.paper, kind):
            return call(conn, sql, self.paper, Jsonb(data) if isinstance(data, dict) else data)

    def settle(self, built: tuple[dict[str, Any], Book], rule: str = "R7") -> dict[str, Any]:
        view: dict[str, Any] = accepted(rule, "a lot", lambda: self.send(SETTLE, built[0]))
        self.libro.book = built[1]
        return view

    # the transitions

    def allowed(self, intent: dict[str, Any], rule: str = "R3", **changes: Any) -> dict[str, Any]:
        answer = super().allowed(intent, rule, **changes)
        opened = answer["request"]["decision"].get("result")
        if opened:
            self.results[opened["request"]["position"]] = opened["request"]["result_id"]
        return answer

    def consumed(self, symbol: str, direction: int = 1) -> tuple[dict[str, Any], str, str]:
        """An entry with its order: the intent, its reservation and its position. The funding of a
        contract is known since ten minutes before, and is hours away."""
        if "-" not in symbol:
            t = second(self.now())
            self.announce(symbol, t + timedelta(hours=7), t - timedelta(minutes=10))
        entry = self.entry(symbol, direction=direction, stop="95" if direction == 1 else "105")
        self.ready(entry)
        stop = "95.1" if direction == 1 else "104.9"
        self.allowed(entry, record={"stop": stop, "stop_source_exact": stop})
        self.consume(entry)
        return entry, *self.reservation(entry)

    def entered(
        self, symbol: str, direction: int = 1, price: str = "100", **parts: Any
    ) -> tuple[tuple[dict[str, Any], Book], str, str]:
        """The lot of an entry of 3, ready to be sent; its reservation and its position."""
        entry, reservation, position = self.consumed(symbol, direction)
        order, acts = self.order(entry["intent_id"], "entrada")
        spot, p, m = "-" in symbol, D(price), D(parts.pop("multiplier", 1))
        book = self.quote(symbol)

        def events(known: datetime, key: str) -> list[Event]:
            fee = Fee(D("0.18") * m, MONEDA, D("0.0006"), "prueba", known)
            bought: Event = (
                CompraSpot(known, f"{key}:1", reservation, position, symbol[:-5], D(3), p, fee,
                           False)
                if spot
                else MargenFutures(known, f"{key}:1", reservation, position, symbol, direction,
                                   m, 3, p, 3 * p * m, False, fee)
            )  # fmt: skip
            left = D("300.3") - 3 * p * m - fee.amount
            return [bought, Liberacion(known, f"{key}:2", reservation, position, left, True)]

        start = parts.pop("start", self.target(position, "110" if direction == 1 else "90"))
        built = self.lot(
            order, "entrada", "propia", max(acts, book[0]), events, position, book=book,
            start=start, **(({} if spot else {"risk_tiers": TIERS}) | parts),
        )  # fmt: skip
        return built, reservation, position

    def target(self, position: str, limit: str) -> dict[str, Any]:
        text = canonical({"efecto": "objetivo", "position_id": position, "limite": limit})
        return {
            "kind": "objetivo",
            "request": text,
            "request_sha256": sha(text),
            "limit_price": limit,
            "latency_us": self.latency,
        }

    def position(self, symbol: str | None = None, direction: int = 1) -> str:
        built, _, position = self.entered(symbol or future_symbol(), direction)
        self.settle(built)
        return position

    def batch(self) -> tuple[int, datetime]:
        """An empty batch, the last one of the recorder, and until when it is."""
        b = batch_after(self.conn, self.now())
        after(b.hasta)
        write(self.conn, b)
        found = one(self.conn, f"{BATCH} LIMIT 1")
        return found[0], found[1]

    def supervised(self, given: tuple[int, datetime] | None = None) -> bool:
        """A whole round of svc-broker (§7.7.5) in which nothing had to be booked: each life that
        is not released reaches the batch, and all of them are supervised until its end."""
        last = self.conn.execute(f"{BATCH} LIMIT 1").fetchone()
        batch, end = given or last or self.batch()
        after(end)
        with locked(self.conn, self.paper, "broker"):
            lives = self.conn.execute(
                "SELECT r.reservation_id::text FROM trading.risk_reservations r"
                " JOIN trading.consumptions c USING (intent_id)"
                " WHERE r.paper_account_id = %s AND c.outcome = 'consumida' AND NOT EXISTS ("
                "  SELECT 1 FROM trading.life_releases l"
                "  WHERE l.reservation_id = r.reservation_id)",
                (self.paper,),
            ).fetchall()
            for (life,) in lives:
                call(self.conn, STEP, self.paper, life, batch, end, False)
            whole = call(self.conn, SUPERVISE, self.paper, batch, end)
        return bool(whole)

    def back(self, position: str, by: timedelta = timedelta(minutes=5)) -> None:
        """Takes the entry of a position to some time before: what happens after it can be
        written without waiting for it."""
        shifts = (
            ("trading.paper_positions", "position_id = %(p)s", ("opened_at",)),
            ("trading.position_states", "position_id = %(p)s", ("funding_booked_through",)),
            ("trading.position_stops", "position_id = %(p)s", ("in_force_at",)),
            ("trading.lots", "order_id IN (SELECT order_id FROM trading.sim_orders"
             " WHERE position_id = %(p)s)",
             ("economic_at", "released_at", "known_at", "book_received_at")),
            ("trading.sim_orders", "position_id = %(p)s", ("decided_at", "acts_at")),
        )  # fmt: skip
        with self.conn.transaction():
            self.conn.execute("SET LOCAL session_replication_role = replica")
            for table, which, columns in shifts:
                moved = ", ".join(f"{c} = {c} - %(by)s" for c in columns)
                self.conn.execute(
                    f"UPDATE {table} SET {moved} WHERE {which}",
                    {"p": position, "by": by},
                )

    def closing(self, position: str, quantity: str, cause: str = "stop_temporal") -> str:
        """A close decided and consumed: its order."""
        intent = self.close(position, quantity, cause)
        self.register(intent)
        self.allowed(intent)
        self.consume(intent)
        return self.order(intent["intent_id"], "salida")[0]

    def sold(self, position: str, quantity: int, price: str = "101") -> Events:
        """The event that closes ``quantity`` of a position, of either market."""
        symbol = call(
            self.conn, "SELECT symbol FROM trading.paper_positions WHERE position_id = %s", position
        )

        def events(known: datetime, key: str) -> list[Event]:
            if "-" in symbol:
                return [
                    VentaSpot(known, f"{key}:1", position, symbol[:-5], D(quantity), D(price), None,
                              D("0.01"), D("100.4"))
                ]  # fmt: skip
            return [CierreFutures(known, f"{key}:1", position, quantity, D(price))]

        return events

    def exit(
        self, order: str, position: str, quantity: int, symbol: str, **parts: Any
    ) -> tuple[dict[str, Any], Book]:
        """The lot of an own execution that closes ``quantity``, with a book of its own."""
        book = parts.pop("book", None) or self.quote(symbol)
        acts = one(self.conn, "SELECT acts_at FROM trading.sim_orders WHERE order_id = %s", order)[
            0
        ]
        return self.lot(
            order, f"libro:{book[1]}", "propia", max(acts, book[0]),
            self.sold(position, quantity), position, book=book, **parts,
        )  # fmt: skip

    def hit(self, position: str, name: str = "op:5", **parts: Any) -> tuple[dict[str, Any], Book]:
        """The lot of the target, crossed by an operation after its activation."""
        order, acts = self.order(f"objetivo:{position}", "objetivo")
        economic = parts.pop("economic", acts)
        return self.lot(
            order, name, "limitada", economic, self.sold(position, 3, "110"), position,
            released=parts.pop("released", economic + 5 * C), **parts,
        )  # fmt: skip

    def crossing(self, position: str, stop: int = 1, **said: Any) -> dict[str, Any]:
        t = self.now()
        return {
            "position_id": position,
            "stop_seq": stop,
            "triggered_at": moment(t),
            "released_at": moment(t),
            "observation": "op:7",
            "latency_us": self.latency,
        } | said

    def cancelled(self, position: str, order: str) -> Step:
        """The cancellation of the target, by an order of exit, when this one acts."""
        target, _ = self.order(f"objetivo:{position}", "objetivo")
        acts = call(self.conn, "SELECT acts_at FROM trading.sim_orders WHERE order_id = %s", order)
        return f"cancelacion:{target}", "sin_efecto", (acts, acts)

    def ends(self, position: str) -> list[tuple[Any, ...]]:
        """The ends of the reservations of close of a position, in the order of their birth."""
        return self.conn.execute(
            "SELECT c.quantity::int, e.outcome, trading.pending_close(c.close_reservation_id)::int"
            " FROM trading.close_reservations c"
            " LEFT JOIN trading.reservation_ends e USING (close_reservation_id)"
            " WHERE c.position_id = %s ORDER BY c.seq",
            (position,),
        ).fetchall()

    def last(self, position: str) -> tuple[Any, ...]:
        return one(
            self.conn,
            "SELECT seq, status, contracts FROM trading.position_states WHERE position_id = %s"
            " ORDER BY seq DESC LIMIT 1",
            position,
        )


@pytest.fixture
def desk(admin: psycopg.Connection) -> Desk:
    # the candles are of these very minutes, and the base can have no other test's partitions
    admin.execute("SELECT market.prepare_partitions()")
    return Desk(admin)


def rows(desk: Desk) -> list[int]:
    """How much the account has in each table, and of evidence of its results."""
    evidence = call(
        desk.conn,
        "SELECT count(*) FROM trading.sim_evidence e JOIN trading.sim_results r USING (result_id)"
        " WHERE r.paper_account_id = %s",
        desk.paper,
    )
    return [
        call(desk.conn, f"SELECT count(*) FROM {t} WHERE paper_account_id = %s", desk.paper)
        for t in WRITTEN
    ] + [evidence]


def untouched(desk: Desk, rule: str, what: str, run: Callable[[], Any], why: str) -> None:
    before = rows(desk)
    refused(rule, what, run, because=why)
    check(rule, rows(desk) == before, f"{what}: something was left")


def changed(data: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """A copy of the request with the field of ``path`` replaced."""
    out = copy.deepcopy(data)
    *way, last = path.split(".")
    at: Any = out
    for name in way:
        at = at[int(name) if isinstance(at, list) else name]
    at[int(last) if isinstance(at, list) else last] = value
    return out


def deny(desk: Desk, data: dict[str, Any], what: str, why: str, rule: str = "R7") -> None:
    untouched(desk, rule, what, lambda: desk.send(SETTLE, data), why)


# R7: the entry ----------------------------------------------------------------------------


@pytest.mark.parametrize(("market", "direction"), [("FUTURES", 1), ("FUTURES", -1), ("SPOT", 1)])
def test_an_entry_leaves_its_position_whole(desk: Desk, market: str, direction: int) -> None:
    symbol = spot_symbol() if market == "SPOT" else future_symbol()
    built, reservation, position = desk.entered(symbol, direction)
    view = desk.settle(built)
    check("R7", view["open"] in ("3", "3.0"), f"what is open: {view['open']}")
    check("R7", len(view["events"]) == 2, f"its events: {view['events']}")
    stop = one(
        desk.conn,
        "SELECT seq, stop, source, in_force_at FROM trading.position_stops WHERE position_id = %s",
        position,
    )
    known = datetime.fromisoformat(built[0]["chronology"]["known_at"])
    level = "95.1" if direction == 1 else "104.9"
    check("R7", stop == (1, D(level), level, known), f"its stop: {stop}")
    got = one(
        desk.conn,
        "SELECT opened_at, direction, market FROM trading.paper_positions WHERE position_id = %s",
        position,
    )
    economic = datetime.fromisoformat(built[0]["chronology"]["economic_at"])
    check("R7", got == (economic, direction, market), f"its position: {got}")
    through = one(
        desk.conn,
        "SELECT status, funding_booked_through FROM trading.position_states WHERE position_id = %s",
        position,
    )
    since = economic if market == "FUTURES" else None
    check("R7", through == ("abierta", since), f"its state: {through}")
    check("R5", desk.balance(f"cash_reserved:{reservation}") == 0, "cash is left reserved")
    end = one(
        desk.conn,
        "SELECT outcome, cause FROM trading.reservation_ends WHERE reservation_id = %s",
        reservation,
    )
    check("R5", end == ("ejecutada", "lote"), f"the end of its reservation: {end}")
    # the start of its life: the target is placed from the lot, not from the transaction
    target = one(
        desk.conn,
        "SELECT decided_at, acts_at, limit_price FROM trading.sim_orders"
        " WHERE position_id = %s AND class = 'objetivo'",
        position,
    )
    limit = D("110" if direction == 1 else "90")
    acts = known + timedelta(microseconds=desk.latency)
    check("R12", target == (known, acts, limit), f"its target: {target}")
    effects = desk.conn.execute(
        "SELECT kind, key, evaluated_at FROM trading.bridge_effects WHERE position_id = %s",
        (position,),
    ).fetchall()
    check("R12", effects == [("objetivo", f"objetivo:{position}", None)], f"{effects}")
    linked = call(
        desk.conn,
        "SELECT count(*) FROM trading.sim_result_events WHERE result_id = %s",
        desk.results[position],
    )
    check("R7", linked == 2, f"{linked} events in its result")
    told = one(
        desk.conn,
        "SELECT count(*), min(kind), min(symbol) FROM ops.events WHERE dedupe_key = %s",
        f"lote:{built[0]['order_id']}:entrada",
    )
    check("R7", told == (1, "fill_recorded", symbol), f"what is told: {told}")


def test_an_entry_without_execution_gives_all_back(desk: Desk) -> None:
    entry, reservation, position = desk.consumed(future_symbol())
    order, acts = desk.order(entry["intent_id"], "entrada")

    def events(known: datetime, key: str) -> list[Event]:
        return [Liberacion(known, f"{key}:1", reservation, position, D("300.3"), True)]

    built = desk.lot(order, "entrada", "propia", acts, events, position)
    desk.settle(built, rule="R5")  # the lot is only the end of the reservation
    end = one(
        desk.conn,
        "SELECT outcome, cause, event_id FROM trading.reservation_ends WHERE reservation_id = %s",
        reservation,
    )
    check("R5", end == ("liberada", "sin_ejecucion", f"{order}:entrada:1"), f"its end: {end}")
    none = call(
        desk.conn,
        "SELECT count(*) FROM trading.paper_positions WHERE position_id = %s",
        position,
    )
    check("R7", none == 0, "a position without an execution")
    check("R5", desk.balance("cash_free") == D(10000), "the cash is not free")


def test_what_a_lot_of_an_entry_must_say(desk: Desk) -> None:
    other = desk.position()
    symbol = future_symbol()
    built, _, position = desk.entered(symbol)
    data = built[0]
    times = data["chronology"]
    late = moment(datetime.fromisoformat(times["known_at"]) + SECOND)
    early = moment(datetime.fromisoformat(times["economic_at"]) - 10 * SECOND)
    before = moment(datetime.fromisoformat(times["economic_at"]) - 10 * SECOND + C)
    far = moment(desk.now() + timedelta(hours=1))
    far_known = moment(datetime.fromisoformat(far) + C)
    for path, value, why in (
        ("lot", "{}", "huella: the lot"),
        ("chronology.known_at", late, "cronologia"),
        ("chronology.confirmation_us", -1, "cronologia"),
        ("chronology.kind", "limitada", "cronologia"),
        ("chronology.released_at", early, "own execution is released"),
        ("chronology.book_received_at", moment(desk.now()), "not the one in force"),
        ("chronology.book_sequence", 7, "not the one in force"),
        ("chronology.book_received_at", None, "libro: an own"),
        ("chronology.max_silence_us", None, "no proof of life"),
        ("trigger", "libro:7", "reserva_terminada"),
        ("events", [], "eventos: a lot without"),
        ("events", data["events"][:1], "reserva: the lot leaves"),
        ("events", data["events"][::-1], "eventos"),
        ("events.0.dedupe_key", "otra", "eventos: the event"),
        ("events.0.kind", "compra_spot", "eventos: a compra_spot"),
        ("events.0.context.position", "otra", "eventos: the event"),
        ("events.0.context.order", str(uuid.uuid4()), "eventos: the event"),
        ("events.0.request.at", late, "eventos: the event"),
        ("events.0.request.contracts", 4, "cantidad"),
        ("state.contracts", 2, "estado"),
        ("state.margin", "300.000001", "estado"),
        ("risk_tiers", None, "tramos"),
        ("risk_tiers", canonical(TABLE | {"tiers": []}), "tramos"),
        ("risk_tiers", canonical(TABLE | {"table_id": ""}), "tramos"),
        ("start", None, "inicializacion: the entry"),
        ("start.request", "{}", "huella: the request"),
        ("start.crossing", desk.crossing(position), "beyond its stop"),
        ("evidence.result_id", str(uuid.uuid4()), "resultado"),
        ("evidence", desk.evidence(other), "resultado"),
    ):
        deny(desk, changed(data, path, value), f"{path} changed", why)
    moved = changed(data, "chronology.economic_at", early)
    moved = changed(moved, "chronology.released_at", early)
    moved = changed(moved, "chronology.known_at", before)
    deny(desk, moved, "an execution before its order acts", "before the order acts")
    moved = changed(data, "chronology.economic_at", far)
    moved = changed(moved, "chronology.released_at", far)
    moved = changed(moved, "chronology.known_at", far_known)
    deny(desk, moved, "a lot known in the future", "after the transaction")
    desk.settle(built)


def test_the_state_of_spot_is_the_one_of_the_ledger(desk: Desk) -> None:
    built, _, _ = desk.entered(spot_symbol())
    for path, value in (("state.quantity", "2"), ("state.cost", "1")):
        deny(desk, changed(built[0], path, value), f"{path} changed", "estado")
    desk.settle(built)


def test_the_notional_of_a_state_is_the_one_of_its_events(desk: Desk) -> None:
    """It is no account of the ledger. An entry of two fills, a close of one contract, whose third
    of the notional is not exact, and the close of the rest."""
    symbol = future_symbol()
    entry, reservation, position = desk.consumed(symbol)
    order, acts = desk.order(entry["intent_id"], "entrada")
    book, half, fills = desk.quote(symbol), D("0.5"), ((2, D(100)), (1, D("100.1")))

    def events(known: datetime, key: str) -> list[Event]:
        bought: list[Event] = [
            MargenFutures(known, f"{key}:{n}", reservation, position, symbol, 1, half, size, price,
                          size * price * half, False)
            for n, (size, price) in enumerate(fills, 1)
        ]  # fmt: skip
        return [*bought, Liberacion(known, f"{key}:3", reservation, position, D("150.25"), True)]

    def refuses(built: tuple[dict[str, Any], Book], *others: str | None) -> None:
        state = built[0]["state"]
        wrong = [state | {"entry_notional": n, "opening_value": n} for n in others]
        for value in (*wrong, *(state | {"opening_value": other} for other in ("7", None))):
            deny(desk, changed(built[0], "state", value), f"a state {value}", "estado")

    built = desk.lot(
        order, "entrada", "propia", max(acts, book[0]), events, position, book=book,
        start=desk.target(position, "110"), risk_tiers=TIERS,
    )  # fmt: skip
    check("R7", D(built[0]["state"]["entry_notional"]) == D("150.05"), "that of the library")
    refuses(built, "150.05000000000000001", "300.1", "0", None)
    desk.settle(built)
    built = desk.exit(desk.closing(position, "1"), position, 1, symbol)
    left = built[0]["state"]["entry_notional"]
    check("R7", left == "100.033333333333333333", f"the notional of the library: {left}")
    refuses(built, "100.03333333333333332", "150.05", "0", None)
    desk.settle(built)
    built = desk.exit(desk.closing(position, "2", "invalidacion"), position, 2, symbol)
    refuses(built, "1", "-0.000000000000000001", None)
    desk.settle(built)
    kept = desk.conn.execute(
        "SELECT entry_notional, opening_value FROM trading.position_states"
        " WHERE position_id = %s ORDER BY seq",
        (position,),
    ).fetchall()
    check("R7", kept == [(n, n) for n in (D("150.05"), D(left), D(0))], f"the states: {kept}")


def test_a_lot_is_booked_once(desk: Desk) -> None:
    built, _, position = desk.entered(future_symbol())
    view = desk.settle(built)
    # what comes between two tries does not change it: another book, nor what grows, which is
    # not of its identity
    desk.quote(str(call(
        desk.conn, "SELECT symbol FROM trading.paper_positions WHERE position_id = %s", position
    )), "99")  # fmt: skip
    before = rows(desk)
    again = built[0] | {"evidence": desk.evidence(position)}
    got = accepted("R2", "the same lot", lambda: desk.send(SETTLE, again))
    check("R2", got == view, f"another answer: {got}")
    check("R2", rows(desk) == before, "a repeated lot writes")
    refused(
        "R2",
        "the same lot with another request",
        lambda: desk.send(SETTLE, changed(built[0], "state.margin", "1")),
        conflict=True,
    )


def test_an_entry_beyond_its_stop_starts_with_its_crossing(desk: Desk) -> None:
    built, _, position = desk.entered(future_symbol(), price="95")
    deny(desk, built[0], "an entry beyond its stop without its crossing", "beyond its stop")
    crossing = desk.crossing(
        position, triggered_at=built[0]["chronology"]["known_at"],
        released_at=built[0]["chronology"]["known_at"],
    )  # fmt: skip
    other = changed(built[0], "start.crossing", crossing | {"position_id": "otra"})
    deny(desk, other, "the crossing of another position", "the crossing is not of")
    for latency in (None, -1):
        other = changed(built[0], "start.crossing", crossing | {"latency_us": latency})
        deny(desk, other, f"a crossing with the latency {latency}", "with the latency")
    desk.settle((changed(built[0], "start.crossing", crossing), built[1]))
    order, _ = desk.order(f"{position}:1", "stop")
    check("R7", bool(order), "no order of the stop")


def test_a_life_may_start_with_its_close(desk: Desk) -> None:
    built, _, position = desk.entered(future_symbol())

    def start(intent: dict[str, Any]) -> dict[str, Any]:
        text = canonical(intent)
        return {"kind": "cierre", "request": text, "request_sha256": sha(text), "deadline": None}

    other = desk.close("otra", "3", "objetivo_pasado")
    data = changed(built[0], "start", start(other))
    deny(desk, data, "the close of another position", "the close is not of", "R12")
    intent = desk.close(position, "3", "objetivo_pasado")
    desk.settle((changed(built[0], "start", start(intent)), built[1]))
    check("R12", desk.state(intent) == "lista", f"its close: {desk.state(intent)}")
    effect = one(
        desk.conn,
        "SELECT kind, key FROM trading.bridge_effects WHERE position_id = %s",
        position,
    )
    check("R12", effect == ("cierre", intent["intent_id"]), f"its effect: {effect}")
    count = call(
        desk.conn,
        "SELECT count(*) FROM trading.sim_orders WHERE position_id = %s AND class = 'objetivo'",
        position,
    )
    check("R12", count == 0, "a target beside a close")


# R7: what closes it -----------------------------------------------------------------------


def test_a_close_in_two_books(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    order = desk.closing(position, "2")
    first = desk.exit(order, position, 1, symbol)
    data = first[0]
    deny(desk, changed(data, "trigger", "op:5"), "a trigger of a limit", "disparador")
    deny(desk, changed(data, "events.0.kind", "liquidacion"), "a liquidation", "eventos")
    desk.settle(first)
    check("R7", desk.ends(position) == [(2, None, 1)], f"its reservation: {desk.ends(position)}")
    desk.settle(desk.exit(order, position, 1, symbol))
    check("R7", desk.ends(position) == [(2, "ejecutada", 0)], f"its end: {desk.ends(position)}")
    check("R7", desk.last(position) == (3, "abierta", 1), f"its state: {desk.last(position)}")
    # nothing else of that reservation
    more = desk.exit(order, position, 1, symbol)
    deny(desk, more[0], "more than what was reserved", "pendiente: the lot closes")


def test_a_lot_goes_after_what_is_booked(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    order = desk.closing(position, "2")
    old = desk.exit(order, position, 1, symbol)
    time_of_old = datetime.fromisoformat(old[0]["chronology"]["economic_at"])
    desk.settle(desk.exit(order, position, 1, symbol))
    check("R7", desk.last(position)[2] == 2, "the first close")
    built = desk.lot(
        order, old[0]["trigger"], "propia", time_of_old, desk.sold(position, 1), position,
        book=(datetime.fromisoformat(old[0]["chronology"]["book_received_at"]),
              old[0]["chronology"]["book_sequence"]),
    )  # fmt: skip
    deny(desk, built[0], "a lot before the last one", "before what is booked")


def test_the_target_lets_go_the_closes(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    used = desk.closing(position, "2", "a")
    waiting = desk.closing(position, "1", "b")
    _, acts = desk.order(f"objetivo:{position}", "objetivo")
    early = desk.hit(position, economic=acts - 2 * C, released=acts + 10 * C)
    deny(desk, early[0], "a crossing before the activation, known after it", "before the order")
    for name in ("libro:5", "entrada", "op:a:b"):
        deny(desk, desk.hit(position, name)[0], f"a target by {name}", "disparador")
    view = desk.settle(desk.hit(position))
    check("R7", view["open"] == "0", f"what is open: {view['open']}")
    expected = [(2, "liberada", 0), (1, "liberada", 0)]
    check("R7", desk.ends(position) == expected, f"the closes: {desk.ends(position)}")
    moves = desk.conn.execute(
        "SELECT kind, quantity::int FROM trading.close_reservation_moves"
        " WHERE paper_account_id = %s ORDER BY quantity",
        (desk.paper,),
    ).fetchall()
    check("R7", moves == [("suelta", 1), ("suelta", 2)], f"what they let go: {moves}")
    for order in (used, waiting):
        closed = desk.sold(position, 1)
        book = desk.quote(symbol)
        data = {
            "order_id": order, "trigger": f"libro:{book[1]}", "lot": "{}", "lot_sha256": sha("{}"),
            "chronology": {
                "kind": "propia", "economic_at": moment(book[0]), "released_at": moment(book[0]),
                "known_at": moment(book[0] + C), "confirmation_us": CONFIRMATION,
                "book_received_at": moment(book[0]), "book_sequence": book[1],
            },
        }  # fmt: skip
        assert closed is not None
        deny(desk, data, "a lot of a closed position", "posicion_cerrada")
    told = call(
        desk.conn,
        "SELECT count(*) FROM ops.events WHERE dedupe_key = %s",
        f"posicion_cerrada:{position}",
    )
    check("R7", told == 1, f"{told} events of its close")


def test_a_partial_close_lets_go_the_last_reservations_first(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    desk.closing(position, "1", "a")
    desk.closing(position, "1", "b")
    desk.closing(position, "1", "c")
    crossing = desk.crossing(position)
    accepted("R7", "a crossing", lambda: desk.send(CROSSING, crossing))
    order, _ = desk.order(f"{position}:1", "stop")
    desk.settle(desk.exit(order, position, 2, symbol))
    expected = [(1, None, 1), (1, "liberada", 0), (1, "liberada", 0)]
    check("R7", desk.ends(position) == expected, f"the closes: {desk.ends(position)}")


def test_a_stop_is_crossed_once(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    crossing = desk.crossing(position)

    def cross(why: str, what: str, **said: Any) -> None:
        untouched(desk, "R7", what, lambda: desk.send(CROSSING, crossing | said), why)

    cross("stop_no_vigente", "a stop that is not in force", stop_seq=2)
    later = moment(desk.now() + timedelta(minutes=1))
    cross("cronologia", "a crossing released in the future", released_at=later)
    cross("with the latency", "a crossing without latency", latency_us=None)
    cross("with the latency", "a crossing with less than none", latency_us=-1)
    old = moment(desk.now() - timedelta(minutes=5))
    cross("stop_no_vigente", "a crossing before the stop", released_at=old, triggered_at=old)
    order = accepted("R7", "a crossing", lambda: desk.send(CROSSING, crossing))
    before = rows(desk)
    again = accepted("R2", "the same crossing", lambda: desk.send(CROSSING, crossing))
    check("R2", (again, rows(desk)) == (order, before), "a repeated crossing writes")

    def again_with(what: str, **said: Any) -> None:
        # F5E5A-10: the latency is of the request too, as it says when the order acts
        refused("R2", what, lambda: desk.send(CROSSING, crossing | said), conflict=True)
        check("R2", rows(desk) == before, f"{what}: something was left")

    def every_other() -> None:
        again_with("another observation of the same stop", observation="op:8")
        again_with("another instant", triggered_at=moment(desk.now() - timedelta(hours=1)))
        again_with("another release", released_at=moment(desk.now()))
        again_with("without its instant", triggered_at=None)
        again_with("another latency", latency_us=2 * desk.latency)
        again_with("a latency of 0", latency_us=0)
        cross("with the latency", "the same crossing without latency", latency_us=None)
        cross("with the latency", "the same crossing with less than none", latency_us=-1)

    every_other()
    desk.settle(desk.exit(str(order), position, 3, symbol))
    check("R7", desk.last(position)[1:] == ("cerrada", 0), f"{desk.last(position)}")
    before = rows(desk)
    again = accepted("R2", "the crossing of a lot", lambda: desk.send(CROSSING, crossing))
    check("R2", (again, rows(desk)) == (order, before), "a crossing with its lot writes")
    every_other()
    other = desk.crossing(position, 2)
    untouched(
        desk, "R7", "a crossing of a closed position", lambda: desk.send(CROSSING, other),
        "posicion_cerrada",
    )  # fmt: skip


def test_a_close_let_go_by_the_lot_of_a_stop_does_not_sell(desk: Desk) -> None:
    """F5E5A-07, with the lot of the stop: the closes are consumed after it."""
    for quantities, ends, answer in (
        (("2", "1"), [(2, None, 2), (1, "liberada", 0)], ("sin_efecto", "reserva_terminada")),
        (("1", "2"), [(1, None, 1), (2, None, 1)], ("consumida", None)),
    ):
        symbol = future_symbol()
        position = desk.position(symbol)
        closes = [desk.close(position, q, c) for q, c in zip(quantities, "ab", strict=True)]
        for intent in closes:
            desk.register(intent)
            desk.allowed(intent)
        order = accepted("R7", "a stop", lambda p=position: desk.send(CROSSING, desk.crossing(p)))
        desk.settle(desk.exit(str(order), position, 1, symbol))
        check("R7", desk.ends(position) == ends, f"what a stop lets go: {desk.ends(position)}")
        said = desk.consume(closes[1])["consumption"]
        check("R7", (said["outcome"], said["cause"]) == answer, f"the second close: {said}")
        desk.consume(closes[0])
        left = 2
        for intent, asked in zip(closes, quantities, strict=True):
            sold = desk.conn.execute(
                "SELECT order_id::text, quantity::int FROM trading.sim_orders WHERE intent_id = %s",
                (intent["intent_id"],),
            ).fetchall()
            for own, quantity in sold:
                check("R7", quantity <= min(left, int(asked)), f"sells {quantity} of {left}")
                desk.settle(desk.exit(own, position, quantity, symbol))
                left -= quantity
        check("R7", desk.last(position)[1:] == ("cerrada", 0), f"{desk.last(position)}")


def test_a_liquidation_is_born_with_its_lot(desk: Desk) -> None:
    position = desk.position()
    desk.closing(position, "3")
    order = str(uuid.uuid4())

    def events(known: datetime, key: str) -> list[Event]:
        return [Liquidacion(known, f"{position}:liquidacion", position)]

    t = desk.now()
    built = desk.lot(
        order, f"mark:{stamp(t)}", "liquidacion", t, events, position,
        order={"class": "liquidacion", "position_id": position, "asset": None},
    )  # fmt: skip
    deny(desk, changed(built[0], "order.class", "salida"), "an order nobody sent", "no order")
    # its trigger is the mark of its instant, and no other
    for trigger in ("mark:1", f"mark:{stamp(t + C)}", f"op:{stamp(t)}"):
        other = changed(built[0], "trigger", trigger)
        deny(desk, other, f"a liquidation by {trigger}", "disparador")
    desk.settle(built)
    check("R7", desk.last(position)[1:] == ("cerrada", 0), f"{desk.last(position)}")
    check("R7", desk.balance(f"futures_margin:{position}") == 0, "margin is left")
    check("R7", desk.ends(position) == [(3, "liberada", 0)], f"{desk.ends(position)}")


def dust_of(
    desk: Desk, symbol: str, funds: str = "400"
) -> tuple[str, Callable[[Events], tuple[dict[str, Any], Book]]]:
    """A Spot position that cannot be sold, with its order of dust: its lot, by its events."""
    spot_metadata(desk, symbol, "0.01", "0.01", funds)
    position = desk.position(symbol)
    intent = desk.close(position, "3", "polvo")
    desk.register(intent)
    desk.quote(symbol)
    desk.allowed(
        intent,
        result="rechazada",
        record={"reason": "nada_que_cerrar"},
        snapshot=seen(symbol, funds, "100.4"),
    )
    desk.consume(intent)
    order, acts = desk.order(intent["intent_id"], "polvo")

    def lot(events: Events) -> tuple[dict[str, Any], Book]:
        book = desk.quote(symbol)
        return desk.lot(
            order, f"libro:{book[1]}", "propia", max(acts, book[0]), events, position, book=book
        )

    return position, lot


def as_dust(position: str, symbol: str) -> Events:
    def events(known: datetime, key: str) -> list[Event]:
        return [CierrePolvo(known, f"{key}:1", position, symbol[:-5], D("100.4"))]

    return events


def test_the_dust_of_spot(desk: Desk) -> None:
    symbol = spot_symbol()
    position, lot = dust_of(desk, symbol)
    dust = as_dust(position, symbol)
    deny(desk, lot(desk.sold(position, 3))[0], "a sale of the dust", "only books its")
    # what can be sold at its instant is not dust
    spot_metadata(desk, symbol, "0.01", "0.01", "300")
    deny(desk, lot(dust)[0], "a dust that can be sold", "negociable")
    spot_metadata(desk, symbol, "0.01", "0.01", "400")
    desk.settle(lot(dust))
    check("R7", desk.last(position)[1] == "cerrada", f"{desk.last(position)}")
    asset = symbol[:-5]
    check("R7", desk.balance(f"dust:{asset}") == 3, "the dust is not in the residual one")
    # its later sale, with the residual result of the asset
    result = uuid.uuid4()
    desk.results[None] = str(result)
    book = desk.quote(symbol)

    def sale(known: datetime, key: str) -> list[Event]:
        return [VentaPolvo(known, f"{key}:1", asset, D(3), D("100.4"), None)]

    built = desk.lot(
        str(uuid.uuid4()), f"libro:{book[1]}", "propia", book[0], sale, None, book=book,
        order={"class": "venta_polvo", "position_id": None, "asset": asset},
        result=result_request(result, None, asset),
    )  # fmt: skip
    deny(desk, changed(built[0], "order.asset", "OTRO"), "the dust of another asset", "libro")
    desk.settle(built)
    check("R7", desk.balance(f"dust:{asset}") == 0, "dust is left")


# R7: the funding --------------------------------------------------------------------------


class Settled:
    """A funding instant of a symbol, announced or not, with its rate and its mark as recorded."""

    def __init__(
        self,
        desk: Desk,
        symbol: str,
        rate: str = "0.0001",
        mark: str = "100.4",
        at: datetime | None = None,
        announced: bool = True,
    ) -> None:
        self.desk, self.symbol, self.rate, self.mark = desk, symbol, rate, mark
        self.at = at or second(desk.now()) + SECOND
        if announced:
            desk.announce(symbol, self.at, min(desk.now(), self.at - timedelta(minutes=1)))
        after(self.at)

    def write_rate(self) -> datetime:
        at: datetime = call(
            self.desk.conn,
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate) VALUES ('FUTURES', %s, 'liquidado', %s, %s, %s) RETURNING recorded_at",
            self.symbol,
            self.at,
            self.at,
            self.rate,
        )
        return at

    def write_mark(self, *others: datetime) -> datetime:
        """Its mark, and in the same batch those of other instants."""
        return self.desk.observed(self.symbol, marks=(self.at, *others), value=self.mark)

    def request(
        self,
        position: str,
        paid: str | None,
        rate_at: datetime,
        mark_at: datetime,
        latest: datetime | None = None,
    ) -> tuple[dict[str, Any], Book]:
        known = max(self.at, rate_at, mark_at, latest or mark_at) + C
        key = f"{position}:funding:{self.at:%Y%m%dT%H%M%SZ}"
        events: list[Event] = [] if paid is None else [Funding(known, key, position, D(paid))]
        records, book = self.desk.booked(events)
        after(known)
        return {
            "position_id": position,
            "funding_time": moment(self.at),
            "rate": {
                "value": self.rate,
                "available_at": moment(rate_at),
                "released_at": moment(rate_at),
            },
            "mark": {
                "value": self.mark,
                "available_at": moment(mark_at),
                "released_at": moment(mark_at),
            },
            "known_at": moment(known),
            "confirmation_us": CONFIRMATION,
            "event": records[0] if records else None,
            "evidence": self.desk.evidence(position),
        }, book


def future_metadata(desk: Desk, symbol: str, at: datetime | None = None) -> None:
    desk.conn.execute(
        "INSERT INTO market.instruments (market, symbol, observed_at, base_currency,"
        " quote_currency, settle_currency, tick_size, quantity_step, multiplier, trading_status,"
        " is_trading, raw) VALUES ('FUTURES', %s, %s, 'XBT', 'USDT', 'USDT', 0.1, 1, 1, 'Open',"
        " true, '{}')",
        (symbol, at or desk.now()),
    )


@pytest.mark.parametrize(
    ("direction", "rate", "paid"),
    [
        (1, "0.0001", "0.03012"),
        (-1, "0.0001", "-0.03012"),
        (1, "0", None),
        # to 18 decimals, always against the account
        (1, "0.000033333333333333333", "0.01004"),
        (-1, "0.000033333333333333333", "-0.010039999999999999"),
    ],
)
def test_the_funding_waits_for_its_two_inputs(
    desk: Desk, direction: int, rate: str, paid: str | None
) -> None:
    symbol = future_symbol()
    future_metadata(desk, symbol)
    position = desk.position(symbol, direction)
    due = Settled(desk, symbol, rate)
    now = desk.now()

    def deny_it(data: dict[str, Any], what: str, why: str) -> None:
        untouched(desk, "R7", what, lambda: desk.send(FUNDING, data), why)

    deny_it(due.request(position, paid, now, now)[0], "without its inputs", "the rate")
    rate_at = due.write_rate()
    deny_it(due.request(position, paid, rate_at, rate_at)[0], "without its mark", "the mark")
    mark_at = due.write_mark()
    built = due.request(position, paid, rate_at, mark_at)
    data = built[0]
    soon = moment(rate_at + C)
    deny_it(changed(data, "known_at", soon), "known with only its rate", "cronologia")
    deny_it(changed(data, "rate.value", "0.0002"), "another rate", "the rate")
    deny_it(changed(data, "mark.value", "100.5"), "another mark", "the mark")
    if paid is None:
        extra = due.request(position, "0.01", rate_at, mark_at)[0]
        deny_it(extra, "an event of a funding of 0", "importe")
    else:
        deny_it(changed(data, "event", None), "a funding without its event", "importe")
        deny_it(changed(data, "event.request.paid", "0.03"), "another amount", "importe")
        deny_it(changed(data, "event.dedupe_key", "otra"), "another key", "importe")
    view = accepted("R7", "a funding", lambda: desk.send(FUNDING, data))
    desk.libro.book = built[1]
    check("R7", D(view["amount"]) == D(paid or 0), f"its amount: {view}")
    got = one(
        desk.conn,
        "SELECT seq, funding_booked_through, contracts FROM trading.position_states"
        " WHERE position_id = %s ORDER BY seq DESC LIMIT 1",
        position,
    )
    check("R7", got == (2, due.at, 3), f"the state after it: {got}")
    before = rows(desk)
    same = data | {"evidence": desk.evidence(position)}
    again = accepted("R2", "the same funding", lambda: desk.send(FUNDING, same))
    check("R2", (again, rows(desk)) == (view, before), "a repeated funding writes")
    refused(
        "R2",
        "the same funding with another request",
        lambda: desk.send(FUNDING, changed(data, "confirmation_us", 2)),
        conflict=True,
    )


def test_the_funding_goes_in_order(desk: Desk) -> None:
    symbol = future_symbol()
    future_metadata(desk, symbol)
    early = Settled(desk, symbol)
    early_rate, early_mark = early.write_rate(), early.write_mark()
    position = desk.position(symbol)
    first = Settled(desk, symbol)
    first_rate, first_mark = first.write_rate(), first.write_mark()
    then = Settled(desk, symbol)
    then_rate, then_mark = then.write_rate(), then.write_mark()

    def deny_it(due: Settled, rate_at: datetime, mark_at: datetime, what: str) -> None:
        data = due.request(position, "0.03012", rate_at, mark_at)[0]
        untouched(desk, "R7", what, lambda: desk.send(FUNDING, data), "orden_del_funding")

    deny_it(early, early_rate, early_mark, "a funding before the position")
    deny_it(then, then_rate, then_mark, "a funding that skips another")
    for due, rate_at, mark_at in (
        (first, first_rate, first_mark),
        (then, then_rate, then_mark),
    ):
        data, book = due.request(position, "0.03012", rate_at, mark_at)
        accepted("R7", "a funding in its order", lambda d=data: desk.send(FUNDING, d))
        desk.libro.book = book
    still_open = desk.libro.book
    desk.settle(desk.exit(desk.closing(position, "3"), position, 3, symbol))
    late = Settled(desk, symbol)
    late_rate, late_mark = late.write_rate(), late.write_mark()
    desk.libro.book = still_open  # what the event needs: the base says it is closed
    data = late.request(position, "0.03012", late_rate, late_mark)[0]
    untouched(
        desk, "R7", "the funding of a closed position", lambda: desk.send(FUNDING, data),
        "posicion_cerrada",
    )  # fmt: skip


# R11: the release of a life ---------------------------------------------------------------


def classified(desk: Desk, position: str, f1: str = "cumple") -> None:
    """The last revision of its result, classified as final, with what the ledger of the results
    retains of the ones before it."""
    row = one(
        desk.conn,
        "SELECT revision, evidence_sha256 FROM trading.sim_evidence WHERE result_id = %s"
        " ORDER BY revision DESC LIMIT 1",
        desk.results[position],
    )
    before = desk.conn.execute(
        "SELECT retained_state, retained_worst FROM trading.sim_classifications"
        " WHERE result_id = %s ORDER BY seq DESC LIMIT 1",
        (desk.results[position],),
    ).fetchone()
    ok = f1 == "cumple"
    good = ok and (before is None or before[0] == "final_modelo")
    worst = ok or (before is not None and before[1] is not None)
    res = {"id": "e", "res": "1"}
    c = {
        "evidence_sha256": row[1],
        "f1": f1,
        "f2v": "cumple",
        "f2m": "cumple",
        "f3": "cumple",
        "state": "final_modelo" if ok else "no_verificable",
        "range": ["1", "1"] if ok else None,
        "branch": res,
        "retained_state": "final_modelo" if good else "no_verificable",
        "retained_worst": "1" if worst else None,
        "retained_branch": res,
        "classifier_version": "f5e2a",
    }
    accepted(
        "R11",
        "a classification",
        lambda: call(
            desk.conn,
            "SELECT trading.classify_result(%s, %s, %s, %s)",
            desk.paper,
            desk.results[position],
            row[0],
            Jsonb(c),
        ),
    )


def test_a_life_is_released_with_its_result(desk: Desk) -> None:
    symbol = future_symbol()
    built, reservation, position = desk.entered(symbol)

    def deny_it(what: str, why: str) -> None:
        untouched(desk, "R11", what, lambda: desk.send(RELEASE, reservation), why)

    deny_it("a life whose entry is in flight", "vida_abierta")
    desk.settle(built)
    deny_it("a life with its position open", "vida_abierta")
    order = desk.closing(position, "3")
    lot = desk.exit(order, position, 3, symbol)
    unbounded = lot[0] | {"evidence": desk.evidence(position, sin_cota=True)}
    desk.settle((unbounded, lot[1]))
    deny_it("a life without its classification", "resultado_pendiente")
    classified(desk, position)
    deny_it("a life with something without a bound", "resultado_pendiente")

    def evidence(**said: Any) -> None:
        e = desk.evidence(position, **said)
        call(
            desk.conn,
            "SELECT trading.add_evidence(%s, %s, %s, %s, %s, %s)",
            desk.paper, e["result_id"], e["revision"], e["evidence"], e["evidence_sha256"],
            e["available_until"],
        )  # fmt: skip

    evidence(sin_cota=None)
    classified(desk, position)
    deny_it("a life whose evidence does not say its bound", "resultado_pendiente")
    evidence(componentes=["op:1+op:2"])
    classified(desk, position)
    deny_it("a life whose evidence names what is not booked", "resultado_pendiente")
    evidence()
    deny_it("a life with a revision without classification", "resultado_pendiente")
    classified(desk, position, "falla")
    deny_it("a life whose result fails", "resultado_pendiente")
    evidence()
    classified(desk, position)
    held = "SELECT count(*) FROM market.feed_holds WHERE hold_id = %s AND kind = 'cerrada'"
    check("R11", call(desk.conn, held, reservation) == 0, "its hold is closed before")
    done = accepted("R11", "a release", lambda: desk.send(RELEASE, reservation))
    check("R11", done is True, "it is not released")
    check("R11", call(desk.conn, held, reservation) == 1, "its hold is open")
    low = one(
        desk.conn,
        "SELECT i.symbol, i.kind FROM trading.life_releases l"
        " JOIN market.feed_interest i ON i.interest_id = l.interest_low"
        " WHERE l.reservation_id = %s",
        reservation,
    )
    check("R11", low == (symbol, "baja"), f"its interest: {low}")
    before = rows(desk)
    again = accepted("R11", "a second release", lambda: desk.send(RELEASE, reservation))
    check("R11", again is False and rows(desk) == before, "it is released twice")


# R12: the bridge --------------------------------------------------------------------------


def evaluation(desk: Desk, *intents: dict[str, Any], **parts: Any) -> dict[str, Any]:
    """The request of an evaluation of the bridge, with these effects in this order."""
    at = moment(desk.now())
    body = canonical({"evaluada": at})
    effects = []
    for intent in intents:
        text = canonical(intent)
        deadline = moment(desk.now() + timedelta(minutes=10))
        effects.append(
            {
                "kind": intent["kind"],
                "key": intent["intent_id"],
                "request": text,
                "request_sha256": sha(text),
                "deadline": deadline if intent["kind"] == "entrada" else None,
            }
        )
    return {
        "evaluated_at": at,
        "body": body,
        "body_sha256": sha(body),
        "signals": [],
        "cursors": [],
        "readings": [],
        "effects": effects,
    } | parts


def signal_of(desk: Desk, symbol: str, **changes: Any) -> str:
    """A signal of svc-strategy in this instrument, of an approved version of these tests."""
    version = "7c" * 32
    desk.conn.execute(
        "INSERT INTO config.strategy_versions (family, params_hash, params, ficha, approved_on,"
        " approval) VALUES ('tendencia', %s, '{}', '§12.3.4', '2026-12-23', 'prueba')"
        " ON CONFLICT DO NOTHING",
        (version,),
    )
    row = signal(params_hash=version, symbol=symbol, **changes)
    desk.conn.execute(PLAIN_INSERT, row)
    return str(row["signal_id"])


def fed(desk: Desk, signal_id: str) -> list[tuple[str, str, str, bool]]:
    """The interests that a signal raised, each with whether it is still raised."""
    return desk.conn.execute(
        "SELECT a.market, a.symbol, a.reason,"
        " NOT EXISTS (SELECT 1 FROM market.feed_interest b WHERE b.alta = a.interest_id)"
        " FROM market.feed_interest a WHERE a.kind = 'alta' AND a.owner = %s"
        " ORDER BY a.interest_id",
        (f"senal:{desk.paper}:{signal_id}",),
    ).fetchall()


def test_an_evaluation_of_the_bridge_is_whole(desk: Desk) -> None:
    position, symbol = desk.position(), future_symbol()
    seen = signal_of(desk, symbol)
    manifest = canonical({"velas": []})
    entry = desk.entry(symbol)
    first, then = desk.tighten(position, "96"), desk.tighten(position, "97")
    data = evaluation(
        desk, entry, first, then,
        signals=[{"signal_id": seen, "state": "pendiente"}],
        cursors=[{"position_id": position, "kind": "arrastre",
                  "open_time": "2026-12-22T00:00:00Z"}],
        readings=[{"position_id": position, "manifest": manifest,
                   "manifest_sha256": sha(manifest)}],
    )  # fmt: skip

    def send(given: dict[str, Any]) -> Any:
        return desk.send(BRIDGE, given, kind="riesgo")

    for path, value, why in (
        ("body", "{}", "huella: the evaluation"),
        ("readings.0.manifest", "{}", "huella: a manifest"),
        ("effects.1.key", "otra", "is not the intent"),
        ("effects.1.kind", "cierre", "is not the intent"),
        ("effects.1.kind", "objetivo", "is not of an evaluation"),
        ("effects.2.request", "{}", "huella"),
        ("evaluated_at", moment(desk.now() + timedelta(hours=1)), "orden_del_puente"),
    ):
        given = changed(data, path, value)
        untouched(desk, "R12", path, lambda d=given: send(d), why)
    check("R12", accepted("R12", "it", lambda: send(data))["recorded"] is True, "not recorded")
    states = [desk.state(i) for i in (entry, first, then)]
    check("R12", states == ["registrada", "lista", "lista"], f"its intents: {states}")
    effects = desk.conn.execute(
        "SELECT key FROM trading.bridge_effects WHERE paper_account_id = %s ORDER BY seq",
        (desk.paper,),
    ).fetchall()
    keys = [f"objetivo:{position}", *(i["intent_id"] for i in (entry, first, then))]
    check("R12", [k for (k,) in effects] == keys, f"the order of the effects: {effects}")
    before = rows(desk)
    check("R12", send(data)["recorded"] is False, "the same evaluation is recorded twice")
    check("R12", rows(desk) == before, "a repeated evaluation writes")
    refused(
        "R12",
        "the same evaluation with another request",
        lambda: send(changed(data, "signals", [])),
        conflict=True,
    )
    old = changed(data, "evaluated_at", moment(desk.now() - timedelta(minutes=5)))
    untouched(desk, "R12", "an older evaluation", lambda: send(old), "orden_del_puente")

    # the next one: a signal has one end; what is recorded is not registered again
    text = desk.target(position, "110")
    known = {"kind": "objetivo", "key": f"objetivo:{position}", "deadline": None} | {
        k: text[k] for k in ("request", "request_sha256")
    }
    after_it = evaluation(desk, signals=[{"signal_id": seen, "state": "caducada"}])
    after_it["effects"] = [known, data["effects"][1]]
    other = changed(after_it, "effects.1.request_sha256", sha("otra"))
    refused("R12", "an effect with another request", lambda: send(other), conflict=True)
    accepted("R12", "effects already recorded", lambda: send(after_it))
    second_end = evaluation(desk, signals=[{"signal_id": seen, "state": "sin_entrada"}])
    untouched(desk, "R12", "a second end of a signal", lambda: send(second_end), "bridge_signal")


def test_a_pending_signal_is_fed(desk: Desk) -> None:
    """§7.3.3: the instrument of a signal is recorded from its pendiente to its end."""
    symbol = future_symbol()
    waits, ends = signal_of(desk, symbol), signal_of(desk, symbol, direction=-1)

    def steps(*signals: tuple[str, str]) -> dict[str, Any]:
        return evaluation(desk, signals=[{"signal_id": s, "state": e} for s, e in signals])

    def send(given: dict[str, Any]) -> Any:
        return desk.send(BRIDGE, given, kind="riesgo")

    first = steps((waits, "pendiente"), (ends, "caducada"))
    accepted("R11", "a signal that waits and one that ends as it is read", lambda: send(first))
    check("R11", fed(desk, waits) == [("FUTURES", symbol, "senal", True)], "not fed while it waits")
    check("R11", fed(desk, ends) == [], "a signal that never waited is fed")
    send(first)
    accepted("R11", "it goes on waiting", lambda: send(steps()))
    check("R11", len(fed(desk, waits)) == 1, "the interest is raised again")
    unknown = steps((str(uuid.uuid4()), "pendiente"))
    untouched(desk, "R12", "a signal that does not exist", lambda: send(unknown), "bridge_signal")
    accepted("R11", "its end", lambda: send(steps((waits, "tarde"))))
    check("R11", fed(desk, waits) == [("FUTURES", symbol, "senal", False)], "fed after its end")
    for name, signal_id in (("a signal that waited", waits), ("one that did not", ends)):
        again = steps((signal_id, "pendiente"))
        untouched(desk, "R12", f"{name}, after its end", lambda d=again: send(d), "already ended")


def test_the_effects_of_a_life_are_applied_in_order(desk: Desk) -> None:
    position = desk.position()
    first, then, last = (desk.tighten(position, level) for level in ("96", "97", "98"))
    data = evaluation(desk, first, then, last)
    accepted("R12", "an evaluation", lambda: desk.send(BRIDGE, data, kind="riesgo"))
    desk.allowed(then)
    desk.allowed(first)

    def early() -> None:
        with locked(desk.conn, desk.paper, "broker"):
            consume(desk.conn, desk.paper, then["intent_id"], 0)

    untouched(desk, "R12", "an effect before the previous one", early, "orden_de_la_vida")
    desk.consume(first)
    desk.consume(then)
    stops = desk.conn.execute(
        "SELECT stop FROM trading.position_stops WHERE position_id = %s ORDER BY seq", (position,)
    ).fetchall()
    check("R12", [s for (s,) in stops] == [D("95.1"), D(96), D(97)], f"the stops: {stops}")
    # a rejection is an end too
    desk.allowed(last, result="rechazada")
    closing = desk.close(position, "3")
    again = evaluation(desk, closing)
    accepted("R12", "an evaluation", lambda: desk.send(BRIDGE, again, kind="riesgo"))
    desk.allowed(closing)
    desk.consume(closing)


# The fees ---------------------------------------------------------------------------------


def test_an_answer_about_the_fees_is_kept_once(admin: psycopg.Connection) -> None:
    body = canonical({"data": uuid.uuid4().hex})
    data = {
        "source": "trade_fees",
        "received_at": moment(datetime.now(UTC) - SECOND),
        "body": body,
        "body_sha256": sha(body),
        "pairs": [
            {"market": "SPOT", "symbol": "BTC-USDT", "identity": "0.001|1"},
            {"market": "FUTURES", "symbol": "XBTUSDTM", "identity": "0.0006|1"},
        ],
    }

    def send(given: dict[str, Any]) -> Any:
        return call(admin, FEES, Jsonb(given))

    refused("R7", "without pairs", lambda: send(data | {"pairs": []}), because="without pairs")
    later = moment(datetime.now(UTC) + timedelta(hours=1))
    refused("R7", "from the future", lambda: send(data | {"received_at": later}), because="at")
    wrong = data | {"body_sha256": sha("otra")}
    refused("R7", "with another hash", lambda: send(wrong), because="huella")
    check("R2", accepted("R2", "an answer", lambda: send(data)) is True, "it is not kept")
    check("R2", accepted("R2", "the same", lambda: send(data)) is False, "it is kept twice")
    turned = data | {"pairs": data["pairs"][::-1]}
    check("R2", accepted("R2", "in another order", lambda: send(turned)) is False, "kept twice")
    # F5E5A-11: the identities of the pairs are what the snapshot reads; the bytes do not say them
    first, second_one = data["pairs"]
    more = {"market": "SPOT", "symbol": "ETH-USDT", "identity": "0.001|1"}
    for what, pairs in (
        ("another market", [first | {"market": "FUTURES"}, second_one]),
        ("another symbol", [first | {"symbol": "ETH-USDT"}, second_one]),
        ("another identity", [first | {"identity": "0.002|1"}, second_one]),
        ("one more", [first, second_one, more]),
        ("one less", [first]),
        ("one of them twice", [first, first]),
        ("both and one twice", [first, second_one, first]),
    ):
        refused("R2", what, lambda given=pairs: send(data | {"pairs": given}), conflict=True)
    refused("R7", "then without pairs", lambda: send(data | {"pairs": []}), because="without pairs")
    refused("R7", "without them", lambda: send(data | {"pairs": None}), because="without pairs")
    other = {"body": "{}", "body_sha256": sha("{}")}
    refused("R2", "other bytes", lambda: send(data | other), conflict=True)
    kept = admin.execute(
        "SELECT market, symbol, identity FROM trading.fee_observation_pairs"
        " WHERE received_at = %s ORDER BY market",
        (data["received_at"],),
    ).fetchall()
    check("R2", kept == [tuple(p.values()) for p in (second_one, first)], f"what is kept: {kept}")


# At the commit ----------------------------------------------------------------------------


def test_what_a_commit_never_leaves(desk: Desk) -> None:
    """The deferred triggers, with rows of the administrator beside the functions."""
    symbol = future_symbol()
    entry, reservation, position = desk.consumed(symbol)
    copied = (
        "INSERT INTO trading.paper_positions (paper_account_id, position_id, reservation_id,"
        " market, symbol, family, strategy_version, parameter_seq, direction, opened_at,"
        " risk_tiers, correlation_id, interest_id) SELECT r.paper_account_id, r.position_id,"
        " r.reservation_id, r.market, r.symbol, r.family, r.strategy_version, r.parameter_seq,"
        " r.direction, clock_timestamp(), '[]', i.correlation_id, i.interest_id"
        " FROM trading.risk_reservations r JOIN trading.intents i USING (intent_id)"
        " WHERE r.reservation_id = %s"
    )
    ended = (
        "INSERT INTO trading.reservation_ends (paper_account_id, reservation_id, outcome, cause,"
        " ended_at) SELECT paper_account_id, reservation_id, 'ejecutada', 'lote',"
        " clock_timestamp() FROM trading.risk_reservations WHERE reservation_id = %s"
    )

    def bare() -> None:
        with desk.conn.transaction():
            desk.conn.execute(ended, (reservation,))
            desk.conn.execute(copied, (reservation,))

    untouched(desk, "R7", "a position without its stop", bare, "sin_stop")
    assert entry and position

    late = desk.entry(future_symbol())
    desk.ready(late)
    desk.allowed(late)
    late_reservation, _ = desk.reservation(late)

    def after_its_end() -> None:
        with desk.conn.transaction():
            desk.conn.execute(ended, (late_reservation,))
            desk.conn.execute(
                "INSERT INTO trading.consumptions (intent_id, paper_account_id, consumable,"
                " outcome, consumed_at, latency_us)"
                " VALUES (%s, %s, true, 'consumida', clock_timestamp(), 0)",
                (late["intent_id"], desk.paper),
            )

    untouched(desk, "R5", "a consumption after the end", after_its_end, "reserva_terminada")

    opened = desk.position()
    order = desk.closing(opened, "2")
    assert order

    def shut() -> None:
        desk.conn.execute(
            "INSERT INTO trading.position_states (paper_account_id, position_id, seq, status,"
            " contracts) VALUES (%s, %s, 2, 'cerrada', 0)",
            (desk.paper, opened),
        )

    untouched(desk, "R7", "a closed position with a close alive", shut, "pendiente")

    def let_go() -> None:
        desk.conn.execute(
            "INSERT INTO trading.life_releases (reservation_id, paper_account_id, position_id,"
            " interest_low, result_id, classification_seq, released_at)"
            " SELECT r.reservation_id, r.paper_account_id, r.position_id, i.interest_id, %s, 1,"
            " clock_timestamp() FROM trading.risk_reservations r"
            " JOIN trading.intents i USING (intent_id) WHERE r.position_id = %s",
            (desk.results[opened], opened),
        )

    e = desk.evidence(opened)
    call(
        desk.conn,
        "SELECT trading.add_evidence(%s, %s, %s, %s, %s, %s)",
        desk.paper, e["result_id"], e["revision"], e["evidence"], e["evidence_sha256"],
        e["available_until"],
    )  # fmt: skip
    classified(desk, opened)
    untouched(desk, "R11", "a life released with its position open", let_go, "vida_abierta")


# R8 and R10: the lock and the permissions -------------------------------------------------


def test_each_function_asks_for_the_lock(desk: Desk) -> None:
    given = Jsonb({})
    for sql, argument, right in (
        (SETTLE, given, "broker"),
        (CROSSING, given, "broker"),
        (FUNDING, given, "broker"),
        (COMPONENT, given, "broker"),
        (RELEASE, str(uuid.uuid4()), "broker"),
        (BRIDGE, given, "riesgo"),
    ):
        refused(
            "R8",
            f"{sql} without the lock",
            lambda s=sql, a=argument: call(desk.conn, s, desk.paper, a),
            because="sin_bloqueo",
        )
        for kind in ("riesgo", "broker", "barrido", "watchdog", "propietario"):
            if kind == right:
                continue

            def run(s: str = sql, a: Any = argument, k: str = kind) -> None:
                with locked(desk.conn, desk.paper, k):
                    call(desk.conn, s, desk.paper, a)

            refused("R8", f"{sql} of the class {kind}", run, because="sin_bloqueo")


def test_the_services_settle_with_their_own_roles(
    admin: psycopg.Connection, connect: Connect
) -> None:
    desk = Desk(admin)
    symbol = future_symbol()
    future_metadata(desk, symbol)
    built, reservation, position = desk.entered(symbol)
    due = None
    with connect("kbot_broker") as conn:
        accepted("R10", "a lot of kbot_broker", lambda: desk.send(SETTLE, built[0], conn))
        desk.libro.book = built[1]
        due = Settled(desk, symbol)
        data, book = due.request(position, "0.03012", due.write_rate(), due.write_mark())
        accepted("R10", "a funding of kbot_broker", lambda: desk.send(FUNDING, data, conn))
        desk.libro.book = book
        since = due.at - SECOND
        said = accepted("R10", "its instants", lambda: call(conn, INSTANTS, symbol, since, due.at))
        check("R10", said == [due.at], f"the instants that kbot_broker reads: {said}")
        crossing = desk.crossing(position)
        order = accepted("R10", "a crossing", lambda: desk.send(CROSSING, crossing, conn))
        lot, book = desk.exit(str(order), position, 3, symbol)
        accepted("R10", "the lot of a stop", lambda: desk.send(SETTLE, lot, conn))
        desk.libro.book = book
        classified(desk, position)
        accepted("R10", "a release", lambda: desk.send(RELEASE, reservation, conn))
        read = call(conn, "SELECT count(*) FROM trading.lots WHERE paper_account_id = %s",
                    desk.paper)  # fmt: skip
        check("R10", read == 2, f"the lots it reads: {read}")
    with connect("kbot_risk") as conn:
        accepted(
            "R10",
            "an evaluation of kbot_risk",
            lambda: desk.send(BRIDGE, evaluation(desk), conn, "riesgo"),
        )


def settled_life(desk: Desk) -> None:
    """A life from its entry to its release, that leaves a row in every table."""
    conn, symbol = desk.conn, future_symbol()
    future_metadata(desk, symbol)
    built, reservation, position = desk.entered(symbol)
    desk.settle(built)
    due = Settled(desk, symbol)
    data, book = due.request(position, "0.03012", due.write_rate(), due.write_mark())
    desk.send(FUNDING, data)
    desk.libro.book = book
    text = canonical({"velas": []})
    bridge = evaluation(
        desk,
        signals=[{"signal_id": signal_of(desk, symbol), "state": "pendiente"}],
        cursors=[{"position_id": position, "kind": "arrastre",
                  "open_time": "2026-12-22T00:00:00Z"}],
        readings=[{"position_id": position, "manifest": text, "manifest_sha256": sha(text)}],
    )  # fmt: skip
    desk.send(BRIDGE, bridge, kind="riesgo")
    order, book = desk.closing(position, "1"), desk.quote(symbol)
    component, desk.libro.book = desk.component(
        position,
        book[0],
        desk.cancelled(position, order),
        (f"{order}:1", "lote", lambda known: desk.exit(
            order, position, 1, symbol, book=book, latest=known)),
    )  # fmt: skip
    desk.send(COMPONENT, component)
    stop = desk.send(CROSSING, desk.crossing(position))
    desk.settle(desk.exit(str(stop), position, 2, symbol))
    classified(desk, position)
    desk.send(RELEASE, reservation)
    desk.supervised()
    body = canonical({"data": uuid.uuid4().hex})
    fees = {
        "source": "trade_fees",
        "received_at": moment(datetime.now(UTC) - SECOND),
        "body": body,
        "body_sha256": sha(body),
        "pairs": [{"market": "SPOT", "symbol": "BTC-USDT", "identity": "0.001|1"}],
    }
    call(conn, FEES, Jsonb(fees))


def test_every_table_of_the_settlement_is_insert_only(desk: Desk) -> None:
    conn = desk.conn
    accepted("R7", "a whole life", lambda: settled_life(desk))
    for table in (*BOOKING_TABLES, "trading.fee_observations", "trading.fee_observation_pairs"):
        column = "source" if "fee_" in table else "paper_account_id"
        value: Any = "trade_fees" if "fee_" in table else desk.paper
        present = call(conn, f"SELECT count(*) FROM {table} WHERE {column} = %s", value)
        check("R10", present > 0, f"{table}: no row to try to change")
        for what, sql, args in (
            ("UPDATE", f"UPDATE {table} SET {column} = NULL WHERE {column} = %s", (value,)),
            ("DELETE", f"DELETE FROM {table} WHERE {column} = %s", (value,)),
            ("TRUNCATE", f"TRUNCATE {table} CASCADE", None),
        ):

            def run(statement: str = sql, given: Any = args) -> None:
                with conn.transaction(force_rollback=True):
                    conn.execute(statement, given)

            refused("R10", f"{what} of {table}", run, because=f"{table}: insert-only, {what}")
