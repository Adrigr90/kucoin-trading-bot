"""The life of an intent in PostgreSQL (02 §7.5.6; F5-E5a, part 2), in the PostgreSQL of the
CI: its registration, its coverage, its decision, its reservation, its consumption and its end.

The decisions are written here as the F4 records them; the positions, which part 3 opens, are
inserted by the administrator with their events of the ledger. Each test works on a paper
account of its own.
"""

from __future__ import annotations

import dataclasses
import random
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Context, Decimal
from fractions import Fraction
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.ledger import accounts
from kbot.ledger.book import aplicar
from kbot.ledger.db import as_stored, payload
from kbot.ledger.events import CompraSpot, Event, Liberacion, Reserva
from kbot.ledger.reconcile import stored as as_library
from tests.db.test_alimento import (
    after,
    batch_after,
    in_thread,
    just_before,
    waits,
    write,
)
from tests.db.test_alimento import book as feed_book
from tests.db.test_alimento import (
    feed_partitions as feed_partitions,
)
from tests.db.test_ledger import book as new_book
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_resultados import request as result_request
from tests.db.test_riesgo_db import (
    LIFE_TABLES,
    OF_THE_EXCHANGE,
    Risk,
    broker,
    canonical,
    effect,
    locked,
    one,
    sha,
)
from tests.unit.ledger.escenarios import CAPITAL, Libro

pytestmark = pytest.mark.db

# The rules of these tests, as "Rn | what failed", are those of 02 §7.5.13:
#   R2 the idempotency; R3 the coverage and the decision; R4 one end, one consumption and one
#   release; R5 the exclusion; R7 the closes and their reservations; R8 the lock; R10 the
#   permissions.

Connect = Callable[..., psycopg.Connection]
D = Decimal
LONG = 600
LATENCY = 750_000  # the lambda, in microseconds
CEILING = Context(prec=80, rounding=ROUND_CEILING)
REGISTER = "SELECT trading.register_intent(%s, %s)"
AUTHORIZE = "SELECT trading.authorize(%s, %s)"
CONSUME = "SELECT trading.consume(%s, %s, %s)"
EXPIRE = "SELECT trading.expire_reservation(%s, %s)"
REFUSE = "SELECT trading.refuse_intent(%s, %s, %s)"
FIND = "SELECT trading.find_intent(%s, %s, %s, %s)"


def ttl_set(seconds: int) -> dict[str, Any]:
    body = canonical(
        {
            "conjunto": "v1",
            "reservation_ttl_seconds": seconds,
            "tau_exec_seconds": 12,
            "tau_fresh_seconds": 30,
        }
        | OF_THE_EXCHANGE
    )
    calibration, capture = canonical({"de": "v1"}), canonical({"comisiones": "v1"})
    return {
        "version": "v1",
        "body": body,
        "body_sha256": sha(body),
        "approved_commit": "a" * 40,
        "calibration": calibration,
        "calibration_sha256": sha(calibration),
        "captures": [{"name": "comisiones.json", "body": capture, "body_sha256": sha(capture)}],
    }


def consume(conn: psycopg.Connection, paper: int, intent_id: str, latency: int | None) -> Any:
    """As svc-broker, with its session."""
    broker(conn, paper)
    return call(conn, CONSUME, paper, intent_id, latency)


def spot_symbol() -> str:
    return f"T{uuid.uuid4().hex[:10].upper()}-USDT"


def moment(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


class Layer:
    """The services of an account: the risk that decides and the broker that consumes, with
    the ledger of the library beside the one of the database."""

    ring = timedelta(0)  # from how long before its answer the recorder covers an instrument

    def __init__(self, conn: psycopg.Connection, ttl: int = LONG) -> None:
        self.conn = conn
        self.libro = Libro(f"vida-{uuid.uuid4().hex}")
        self.paper = new_book(conn, self.libro, 1)
        self.risk = Risk(conn, self.paper)
        self.ttl = ttl
        self.latency = LATENCY
        self.requests: dict[str, dict[str, Any]] = {}
        accepted(
            "R1",
            "the first evaluation",
            lambda: self.risk.evaluate(
                origin="cuenta_nueva",
                text=canonical({"note": "", "unreliable": False, "version": 0}),
                parameter_set=ttl_set(ttl),
            ),
        )

    def now(self) -> datetime:
        given: datetime = call(self.conn, "SELECT clock_timestamp()")
        return given

    # what the bridge asks for

    def entry(self, symbol: str = "XBTUSDTM", **changes: Any) -> dict[str, Any]:
        return self._intent(
            f"entrada:{uuid.uuid4()}",
            {
                "kind": "entrada",
                "family": "F1",
                "strategy_version": "F1@1",
                "signal_id": f"s-{uuid.uuid4().hex}",
                "symbol": symbol,
                "direction": 1,
                "stop": "95",
            }
            | changes,
        )

    def close(self, position: str, quantity: str, cause: str = "stop_temporal") -> dict[str, Any]:
        return self._intent(
            f"cierre:{position}:{cause}",
            {
                "kind": "cierre",
                "signal_id": "s-1",
                "position_id": position,
                "quantity": quantity,
            },
        )

    def tighten(self, position: str, level: str, kind: str = "acercar_stop") -> dict[str, Any]:
        return self._intent(
            f"{kind}:{position}:{level}",
            {"kind": kind, "signal_id": "s-1", "position_id": position, "new_stop": level},
        )

    def _intent(self, intent_id: str, given: dict[str, Any]) -> dict[str, Any]:
        names = (
            "family strategy_version signal_id symbol direction stop position_id new_stop quantity"
        )
        return (
            {"intent_id": intent_id, "origin": "estrategia", "created_at": "2026-12-22T00:00:00Z"}
            | dict.fromkeys(names.split())
            | given
        )

    # the services

    def register(
        self,
        intent: dict[str, Any],
        window: float = LONG,
        kind: str = "riesgo",
        conn: psycopg.Connection | None = None,
        **changes: Any,
    ) -> dict[str, Any]:
        """``window``: the seconds until the deadline of an entry."""
        conn, key = conn or self.conn, intent["intent_id"]
        if key not in self.requests:
            text = canonical(intent)
            deadline = moment(self.now() + timedelta(seconds=window))
            self.requests[key] = {
                "request": text,
                "request_sha256": sha(text),
                "deadline": deadline if intent["kind"] == "entrada" else None,
            }
        with locked(conn, self.paper, kind):
            view: dict[str, Any] = call(
                conn, REGISTER, self.paper, Jsonb(self.requests[key] | changes)
            )
        return view

    def state(self, intent: dict[str, Any]) -> str:
        return str(call(self.conn, "SELECT trading.intent_state(%s)", intent["intent_id"]))

    def cover(self, *intents: dict[str, Any], kind: str = "abierta", l50: bool = True) -> None:
        """The recorder answers the altas of these entries, in one batch."""
        b = batch_after(self.conn, self.now())
        t = just_before(b)
        rows = self.conn.execute(
            "SELECT market, symbol, interest_id FROM trading.intents WHERE intent_id = ANY(%s)",
            ([i["intent_id"] for i in intents],),
        ).fetchall()
        for market, symbol, alta in rows:
            if kind == "abierta":
                b.coverage.append((market, symbol, kind, alta, t - self.ring, None, None, l50))
            else:
                b.coverage.append((market, symbol, kind, alta, None, None, "grabador_parado"))
        write(self.conn, b)

    def ready(self, *intents: dict[str, Any], window: float = LONG) -> None:
        for intent in intents:
            accepted("R3", "an entry", lambda i=intent: self.register(i, window))
        accepted("R3", "their coverage", lambda: self.cover(*intents))

    def decision(
        self, at: datetime, intent: dict[str, Any], result: str = "aprobada", **changes: Any
    ) -> dict[str, Any]:
        """The record of the decision of the F4, with what an authorization carries."""
        out: dict[str, Any] = {"result": result, "reason": result, "intent": intent}
        given: dict[str, Any] = {"intent_id": intent["intent_id"]}
        extra = changes.pop("record", {})
        if result != "rechazada" and intent["kind"] == "entrada":
            reservation = str(uuid.uuid4())
            position = f"pos-{uuid.uuid4().hex}"
            out |= {
                "quantity": "3",
                "stop": "95.1",
                "reservation_expires_at": moment(at + timedelta(seconds=self.ttl)),
                "sizing_b2": {
                    "exposure": "3",
                    "entry_price": "100",
                    "fee": "0.0006",
                    "entry_slippage": {"value": "0.0004"},
                    "r_plan": "15.3",
                },
            } | extra
            sizing = out["sizing_b2"]
            amount = changes.pop("amount", cash(sizing))
            spot = "-" in intent["symbol"]
            given |= {
                "reservation_id": reservation,
                "position_id": position,
                "event": payload(
                    self.applied(
                        Reserva(
                            at,
                            f"reserva:{reservation}",
                            changes.pop("order", reservation),
                            changes.pop("position", position),
                            amount,
                        ),
                        keep=False,
                    )
                ),
                "result": result_request(
                    uuid.uuid4(), position, market="spot" if spot else "futures"
                ),
            }
        elif result != "rechazada":
            given["reservation_id"] = str(uuid.uuid4())
            out |= {
                "quantity": intent["quantity"],
                "stop": intent["new_stop"],
                "stop_source_exact": intent["new_stop"],
            } | extra
        else:
            out |= {"reason": "ocupado"} | extra
        record = canonical(out)
        return given | {"record": record, "record_sha256": sha(record)} | changes

    def applied(self, event: Event, keep: bool = True) -> Any:
        """The event booked by the library; without ``keep``, its book does not move."""
        event = replace_id(event, event.key)
        record, after_it = aplicar(self.libro.book, event)
        if keep:
            self.libro.book = after_it
        return record

    def authorize(
        self, intent: dict[str, Any], result: str = "aprobada", **changes: Any
    ) -> dict[str, Any]:
        """One transaction that decides; gives its request and its answer."""
        snapshot = canonical(changes.pop("snapshot", {"instruments": []}))
        evaluation = changes.pop("evaluation", {})
        with locked(self.conn, self.paper) as at:
            data = self.risk.request(
                at, snapshot=snapshot, snapshot_sha256=sha(snapshot), **evaluation
            )
            data["decision"] = self.decision(at, intent, result, **changes)
            answer = call(self.conn, AUTHORIZE, self.paper, Jsonb(data))
        self.risk.seq = answer["state_seq"]
        self.risk.state = data["state"]["text"]
        if "event" in data["decision"]:
            given = data["decision"]["event"]["request"]
            self.applied(
                Reserva(
                    at,
                    data["decision"]["event"]["dedupe_key"],
                    given["order"],
                    given["position"],
                    D(given["amount"]),
                )
            )
        return {"request": data, **answer}

    def allowed(self, intent: dict[str, Any], rule: str = "R3", **changes: Any) -> dict[str, Any]:
        given: dict[str, Any] = accepted(
            rule, "an authorization", lambda: self.authorize(intent, **changes)
        )
        return given

    def consume(
        self, intent: dict[str, Any], conn: psycopg.Connection | None = None
    ) -> dict[str, Any]:
        conn = conn or self.conn

        def run() -> Any:
            with locked(conn, self.paper, "broker"):
                return consume(conn, self.paper, intent["intent_id"], self.latency)

        view: dict[str, Any] = accepted("R4", "a consumption", run)
        return view

    def expire(self, reservation: str, conn: psycopg.Connection | None = None) -> bool:
        conn = conn or self.conn

        def run() -> Any:
            with locked(conn, self.paper, "barrido"):
                return call(conn, EXPIRE, self.paper, reservation)

        return bool(accepted("R4", "an expiry", run))

    def refuse(self, intent: dict[str, Any], reason: str) -> Any:
        """The layer refuses the intent for a reason that has to be the right one."""

        def run() -> Any:
            with locked(self.conn, self.paper):
                return call(self.conn, REFUSE, self.paper, intent["intent_id"], reason)

        return accepted("R3", f"the refusal for {reason}", run)

    # what is written

    def reservation(self, intent: dict[str, Any]) -> tuple[str, str]:
        row = one(
            self.conn,
            "SELECT reservation_id::text, position_id FROM trading.risk_reservations"
            " WHERE intent_id = %s",
            intent["intent_id"],
        )
        return row[0], row[1]

    def balance(self, key: str) -> Decimal:
        return D(
            call(
                self.conn,
                "SELECT coalesce(sum(p.amount), 0) FROM ledger.accounts a"
                " JOIN ledger.postings p USING (ledger_account_id)"
                " WHERE a.paper_account_id = %s AND a.key = %s",
                self.paper,
                key,
            )
        )

    def releases(self, reservation: str) -> list[tuple[Any, ...]]:
        return self.conn.execute(
            "SELECT event_id, request FROM ledger.events WHERE paper_account_id = %s"
            " AND kind = 'liberacion' AND request ->> 'order' = %s",
            (self.paper, reservation),
        ).fetchall()

    def open(self, intent: dict[str, Any], quantity: str = "3") -> str:
        """The position of a consumed entry, as part 3 will leave it."""
        reservation, position = self.reservation(intent)
        spot = "-" in intent["symbol"]
        at = self.now()
        with self.conn.transaction():
            if spot:
                asset = intent["symbol"].removesuffix("-USDT")
                left = self.libro.book.balance(accounts.reserved(reservation)) - 100 * D(quantity)
                for event in (
                    CompraSpot(at, f"compra:{position}", reservation, position, asset, D(quantity),
                               D("100"), None, False),
                    Liberacion(at, f"resto:{position}", reservation, position, left, True),
                ):  # fmt: skip
                    call(self.conn, "SELECT ledger.post_event(%s, %s)", self.paper,
                         Jsonb(payload(self.applied(event))))  # fmt: skip
            self.conn.execute(
                "INSERT INTO trading.paper_positions (paper_account_id, position_id,"
                " reservation_id, market, symbol, family, strategy_version, parameter_seq,"
                " direction, opened_at, risk_tiers, correlation_id, interest_id)"
                " SELECT r.paper_account_id, r.position_id, r.reservation_id, r.market,"
                " r.symbol, r.family, r.strategy_version, r.parameter_seq, r.direction, %s,"
                " CASE WHEN r.market = 'FUTURES' THEN '[]' END, i.correlation_id, i.interest_id"
                " FROM trading.risk_reservations r JOIN trading.intents i USING (intent_id)"
                " WHERE r.intent_id = %s",
                (at, intent["intent_id"]),
            )
            self.become(position, "abierta", None if spot else int(quantity))
            self.conn.execute(
                "INSERT INTO trading.position_stops VALUES (%s, %s, 1, %s, %s, NULL, %s)",
                (self.paper, position, "95.1", "95.1", at),
            )
            self.conn.execute(
                "INSERT INTO trading.reservation_ends (paper_account_id, reservation_id, outcome,"
                " cause, ended_at) VALUES (%s, %s, 'ejecutada', 'lote', %s)",
                (self.paper, reservation, at),
            )
        return position

    def become(self, position: str, status: str, contracts: int | None) -> None:
        """Its next state; closed, its closes let go, as the lot that closes it does."""
        with self.conn.transaction():
            if status == "cerrada":
                self.conn.execute(
                    "INSERT INTO trading.reservation_ends (paper_account_id,"
                    " close_reservation_id, outcome, cause, ended_at)"
                    " SELECT c.paper_account_id, c.close_reservation_id, 'liberada', 'suelta',"
                    " clock_timestamp() FROM trading.close_reservations c"
                    " WHERE c.position_id = %s"
                    " AND trading.pending_close(c.close_reservation_id) > 0",
                    (position,),
                )
            self._state(position, status, contracts)

    def _state(self, position: str, status: str, contracts: int | None) -> None:
        self.conn.execute(
            "INSERT INTO trading.position_states (paper_account_id, position_id, seq, status,"
            " contracts) SELECT %s, %s, coalesce(max(seq), 0) + 1, %s, %s"
            " FROM trading.position_states WHERE paper_account_id = %s AND position_id = %s",
            (self.paper, position, status, contracts, self.paper, position),
        )

    def stop_sells(self, position: str, left: int, gone: dict[str, Any], quantity: str) -> None:
        """A lot of the stop that leaves ``left`` contracts and lets go ``quantity`` of the
        close ``gone``, written by hand."""
        conn, order = self.conn, uuid.uuid4()
        with conn.transaction():
            conn.execute(
                "INSERT INTO trading.sim_orders (order_id, paper_account_id, class, origin,"
                " position_id, decided_at, latency_us, acts_at)"
                " VALUES (%s, %s, 'stop', %s, %s, now(), 0, now())",
                (order, self.paper, f"stop:{order}", position),
            )
            conn.execute(
                "INSERT INTO trading.lots (order_id, trigger, paper_account_id, kind, economic_at,"
                " released_at, confirmation_us, known_at, quantity, lot, lot_sha256,"
                " request_sha256)"
                " VALUES (%s, 'intento', %s, 'propia', now(), now(), 0, now(), 1, '{}', %s, %s)",
                (order, self.paper, sha("{}"), sha("{}")),
            )
            self.become(position, "abierta", left)
            (close, reserved) = one(
                conn,
                "SELECT close_reservation_id, quantity FROM trading.close_reservations"
                " WHERE intent_id = %s",
                gone["intent_id"],
            )
            conn.execute(
                "INSERT INTO trading.close_reservation_moves"
                " VALUES (%s, %s, 'intento', 'suelta', %s, %s)",
                (close, order, self.paper, D(quantity)),
            )
            if reserved == D(quantity):
                conn.execute(
                    "INSERT INTO trading.reservation_ends (paper_account_id,"
                    " close_reservation_id, outcome, cause, ended_at)"
                    " VALUES (%s, %s, 'liberada', 'suelta', now())",
                    (self.paper, close),
                )

    def opened(self, symbol: str = "XBTUSDTM", direction: int = 1, quantity: str = "3") -> str:
        entry = self.entry(symbol, direction=direction)
        self.ready(entry)
        self.allowed(entry)
        self.consume(entry)
        return str(accepted("R4", "a position", lambda: self.open(entry, quantity)))


def replace_id(event: Event, event_id: str) -> Event:
    return dataclasses.replace(event, event_id=event_id)


def cash(sizing: dict[str, Any]) -> Decimal:
    """X · P_e · (1 + f_e + s_e), up to 18 decimals, computed apart from the function."""
    exact = (
        Fraction(sizing["exposure"])
        * Fraction(sizing["entry_price"])
        * (1 + Fraction(sizing["fee"]) + Fraction(sizing["entry_slippage"]["value"]))
    )
    scaled = -((-exact * 10**18).__floor__())
    return D(scaled).scaleb(-18, context=CEILING)


@pytest.fixture
def layer(admin: psycopg.Connection) -> Layer:
    return Layer(admin)


@pytest.fixture
def brief(admin: psycopg.Connection) -> Layer:
    """With reservations of one second."""
    return Layer(admin, ttl=1)


def rows_of_life(layer: Layer) -> list[int]:
    return [
        call(layer.conn, f"SELECT count(*) FROM {t} WHERE paper_account_id = %s", layer.paper)
        for t in (*LIFE_TABLES, "trading.risk_evaluations", "ledger.events", "trading.sim_results")
    ]


def nothing_changes(layer: Layer, rule: str, what: str, run: Callable[[], Any], why: str) -> None:
    before = rows_of_life(layer)
    refused(rule, what, run, because=why)
    check(rule, rows_of_life(layer) == before, f"{what}: something was left")


# R3: from the intent to the order ---------------------------------------------------------


@pytest.mark.parametrize("symbol", ["XBTUSDTM", "BTC-USDT"])
def test_an_entry_from_its_intent_to_its_order(layer: Layer, symbol: str) -> None:
    entry = layer.entry(symbol)
    view = accepted("R3", "an entry", lambda: layer.register(entry))
    check("R3", view["state"] == "registrada", f"its state: {view['state']}")
    check("R3", view["market"] == ("SPOT" if "-" in symbol else "FUTURES"), "its market")
    nothing_changes(
        layer, "R3", "a decision without coverage", lambda: layer.authorize(entry), "estado_de_la"
    )
    accepted("R3", "its coverage", lambda: layer.cover(entry))
    check("R3", layer.state(entry) == "cubierta", "it is not covered")

    answer = layer.allowed(entry)
    given = answer["request"]["decision"]
    view = answer["intent"]
    check("R3", view["state"] == "decidida" and view["decision"]["consumable"], f"{view}")
    row = one(
        layer.conn,
        "SELECT quantity, exposure, stop, planned_risk, cash_reserved, direction, family,"
        " strategy_version, market, symbol, position_id FROM trading.risk_reservations"
        " WHERE reservation_id = %s",
        given["reservation_id"],
    )
    check(
        "R3",
        row
        == (D(3), D(3), D("95.1"), D("15.3"), D("300.3"), 1, "F1", "F1@1", view["market"], symbol,
            given["position_id"]),
        f"the reservation: {row}",
    )  # fmt: skip
    key = f"cash_reserved:{given['reservation_id']}"
    check("R3", layer.balance(key) == D("300.3"), "the cash is not reserved")
    check("R3", layer.balance("cash_free") == CAPITAL - D("300.3"), "the cash is not taken")
    held = one(
        layer.conn,
        "SELECT count(*), min(interest_id) FROM market.feed_holds WHERE hold_id = %s",
        given["reservation_id"],
    )
    check("R3", held == (1, view["interest_id"]), f"the hold of the feed: {held}")
    result = one(
        layer.conn,
        "SELECT count(*) FROM trading.sim_results WHERE paper_account_id = %s AND position_id = %s",
        layer.paper,
        given["position_id"],
    )
    check("R3", result == (1,), "the position has no result")

    before = layer.now()
    view = layer.consume(entry)
    check("R4", view["consumption"]["outcome"] == "consumida", f"{view['consumption']}")
    order = one(
        layer.conn,
        "SELECT class, origin, position_id, quantity, decided_at, acts_at - decided_at"
        " FROM trading.sim_orders WHERE paper_account_id = %s",
        layer.paper,
    )
    check(
        "R4",
        order[:4] == ("entrada", entry["intent_id"], given["position_id"], D(3))
        and before < order[4] < layer.now()
        and order[5] == timedelta(microseconds=LATENCY),
        f"the order: {order}",
    )
    again = layer.consume(entry)
    check("R4", again == view, "a second consumption gives another one")
    check("R4", layer.releases(given["reservation_id"]) == [], "a consumed entry is released")


def test_the_cash_is_the_bound_rounded_up(layer: Layer) -> None:
    sizing = {
        "exposure": "0.123456789012345679",
        "entry_price": "61234.567891",
        "fee": "0.0006",
        "entry_slippage": {"value": "0.000123456789012347"},
        "r_plan": "1.5",
    }
    entry = layer.entry("BTC-USDT")
    layer.ready(entry)
    exact = cash(sizing)
    for amount in (exact - D("1E-18"), exact + D("1E-18")):
        nothing_changes(
            layer,
            "R3",
            f"a reservation of {amount}",
            lambda a=amount: layer.authorize(entry, amount=a, record={"sizing_b2": sizing}),
            "reserva: the event",
        )
    given = layer.allowed(entry, record={"sizing_b2": sizing})["request"]["decision"]
    check(
        "R3",
        layer.balance(f"cash_reserved:{given['reservation_id']}") == exact,
        f"the cash is not {exact}",
    )


def test_a_decision_that_is_not_the_one_of_its_intent(layer: Layer) -> None:
    entry, other = layer.entry("BTC-USDT"), layer.entry("ETH-USDT")
    layer.ready(entry, other)
    late = {"reservation_expires_at": moment(layer.now() + timedelta(seconds=LONG * 2))}
    record = canonical({"result": "aprobada"})
    for what, why, changes in (
        ("the record of another intent", "decision_ajena", {"record": {"intent": other}}),
        ("without its intent", "decision_ajena", {"record": {"intent": None}}),
        ("another expiry", "caducidad", {"record": late}),
        ("another order", "reserva: the event", {"order": str(uuid.uuid4())}),
        ("another position", "reserva: the event", {"position": "otra"}),
        ("the result of another position", "resultado",
         {"result": result_request(uuid.uuid4(), "otra")}),
        ("another hash", "huella: the decision", {"record_sha256": sha(record)}),
    ):  # fmt: skip
        if "result" in changes:
            wrong = changes["result"]

            def run(given: Any = wrong) -> Any:
                return decided_with(layer, entry, result=given)

        elif "record_sha256" in changes:

            def run(given: Any = changes["record_sha256"]) -> Any:
                return decided_with(layer, entry, record_sha256=given)

        else:

            def run(given: Any = changes) -> Any:
                return layer.authorize(entry, **given)

        nothing_changes(layer, "R3", what, run, why)
    market = result_request(uuid.uuid4(), "p", market="futures")
    nothing_changes(
        layer,
        "R3",
        "the result of another market",
        lambda: decided_with(layer, entry, market=market),
        "resultado",
    )
    layer.allowed(entry)


def decided_with(layer: Layer, intent: dict[str, Any], **parts: Any) -> Any:
    """An authorization with one part of its request changed after it was built."""
    with locked(layer.conn, layer.paper) as at:
        data = layer.risk.request(at)
        data["decision"] = layer.decision(at, intent)
        if "market" in parts:
            request = parts["market"]["request"] | {"position": data["decision"]["position_id"]}
            data["decision"]["result"] = {
                "request": request,
                "request_sha256": sha(canonical(request)),
            }
        else:
            data["decision"] |= parts
        return call(layer.conn, AUTHORIZE, layer.paper, Jsonb(data))


def test_a_rejected_entry_reserves_nothing(layer: Layer) -> None:
    entry = layer.entry()
    layer.ready(entry)
    view = layer.allowed(entry, result="rechazada")["intent"]
    check(
        "R3",
        view["decision"]["result"] == "rechazada" and not view["decision"]["consumable"],
        f"the decision: {view['decision']}",
    )
    check("R3", view["reservation"] is None, "a rejected entry has a reservation")
    check("R3", lowered(layer, entry), "the interest of a rejected entry goes on")

    def run() -> None:
        with locked(layer.conn, layer.paper, "broker"):
            consume(layer.conn, layer.paper, entry["intent_id"], LATENCY)

    nothing_changes(layer, "R4", "the consumption of a rejected one", run, "no_consumible")


def lowered(layer: Layer, intent: dict[str, Any]) -> bool:
    return bool(
        call(
            layer.conn,
            "SELECT EXISTS (SELECT 1 FROM market.feed_interest b JOIN trading.intents i"
            " ON b.alta = i.interest_id WHERE i.intent_id = %s)",
            intent["intent_id"],
        )
    )


def test_the_layer_refuses_only_for_its_reasons(layer: Layer) -> None:
    def refuse(intent: dict[str, Any], reason: str) -> Any:
        with locked(layer.conn, layer.paper):
            return call(layer.conn, REFUSE, layer.paper, intent["intent_id"], reason)

    covered, plain, impossible = (layer.entry(f"T{n}USDTM") for n in "ABC")
    late, late_covered = layer.entry("TDUSDTM"), layer.entry("TEUSDTM")
    layer.register(impossible)
    layer.cover(impossible, kind="imposible")
    layer.register(late_covered, window=3)
    layer.register(late, window=3)
    layer.ready(covered)
    layer.cover(late_covered)
    layer.register(plain)
    after(layer.now() + timedelta(seconds=3))
    reasons = ("cobertura_imposible", "sin_cobertura", "admision_vencida")
    for intent, right in (
        (covered, None),
        (plain, None),
        (impossible, "cobertura_imposible"),
        (late, "sin_cobertura"),
        (late_covered, "admision_vencida"),
    ):
        for reason in reasons:
            if reason != right:
                nothing_changes(
                    layer,
                    "R3",
                    f"{reason} instead of {right}",
                    lambda i=intent, r=reason: refuse(i, r),
                    "estado_de_la_intencion",
                )
        if right is not None:
            view = accepted("R3", right, lambda i=intent, r=right: refuse(i, r))
            check("R3", view["state"] == "rechazada_capa", f"{view['state']}")
            check("R3", view["refusal"]["reason"] == right, f"{view['refusal']}")
            check("R3", lowered(layer, intent), "the interest of a refused entry goes on")
            check("R2", refuse(intent, right) == view, "the same refusal gives another")
    nothing_changes(
        layer,
        "R3",
        "a decision after a refusal",
        lambda: layer.authorize(late_covered),
        "estado_de_la_intencion",
    )


def test_nothing_is_decided_after_its_deadline(layer: Layer) -> None:
    entry = layer.entry()
    layer.ready(entry, window=3)
    after(layer.now() + timedelta(seconds=3))
    nothing_changes(
        layer, "R3", "a late decision", lambda: layer.authorize(entry), "admision_vencida"
    )


def test_an_intent_has_one_answer(layer: Layer) -> None:
    entry = layer.entry()
    layer.ready(entry)
    layer.allowed(entry, result="rechazada")

    def run() -> None:
        with layer.conn.transaction():
            layer.conn.execute(
                "INSERT INTO trading.intent_refusals VALUES (%s, %s, 'sin_cobertura', now())",
                (entry["intent_id"], layer.paper),
            )

    refused("R3", "a refusal beside a decision", run, because="una_respuesta")
    other = layer.entry("ETHUSDTM")
    layer.register(other)
    layer.cover(other, kind="imposible")
    layer.refuse(other, "cobertura_imposible")
    evaluation = layer.risk.evaluate()["evaluation_id"]

    def decide() -> None:
        layer.conn.execute(
            "INSERT INTO trading.risk_decisions VALUES (%s, %s, %s, 'rechazada', 'x', '{}', %s,"
            " false, false)",
            (other["intent_id"], layer.paper, evaluation, sha("{}")),
        )

    refused("R3", "a decision beside a refusal", decide, because="una_respuesta")


# R2: the retries --------------------------------------------------------------------------


def test_an_intent_is_registered_once(layer: Layer) -> None:
    entry = layer.entry()
    first = accepted("R2", "an entry", lambda: layer.register(entry))
    check("R2", layer.register(entry) == first, "the retry gives another intent")
    other = canonical(entry | {"stop": "94"})
    for what, changes in (
        ("another request", {"request": other, "request_sha256": sha(other)}),
        ("another deadline", {"deadline": moment(layer.now())}),
    ):
        refused(
            "R2", what, lambda c=changes: layer.register(entry, **c), because="conflicto_idempot"
        )
    refused(
        "R2",
        "another hash",
        lambda: layer.register(entry, request_sha256=sha("x")),
        because="huella: the request",
    )
    beside = Layer(layer.conn)
    beside.requests = layer.requests
    refused(
        "R2", "its key in another account", lambda: beside.register(entry), because="conflicto_id"
    )

    def find(kind: str, sha256: str, conn: Layer = layer, key: str = entry["intent_id"]) -> Any:
        with locked(conn.conn, conn.paper):
            return call(conn.conn, FIND, conn.paper, kind, key, sha256)

    right = layer.requests[entry["intent_id"]]["request_sha256"]
    check("R2", find("entrada", right) == first, "it is not found as it was registered")
    check("R2", find("entrada", right, key="entrada:otra") is None, "one nobody registered")
    refused("R2", "found with another hash", lambda: find("entrada", sha("x")), because="conflicto")
    refused("R2", "found with another kind", lambda: find("cierre", right), because="conflicto")
    refused(
        "R2", "found in another account", lambda: find("entrada", right, beside), because="conflic"
    )


def test_a_repeated_authorization_reserves_once(layer: Layer) -> None:
    entry = layer.entry()
    layer.ready(entry)
    first = layer.allowed(entry)
    before = rows_of_life(layer)

    def again(data: dict[str, Any]) -> Any:
        with locked(layer.conn, layer.paper):
            return call(layer.conn, AUTHORIZE, layer.paper, Jsonb(data))

    second = accepted("R2", "the retry", lambda: again(first["request"]))
    check("R2", not second["recorded"], "the retry is recorded")
    check("R2", second["intent"] == first["intent"], "the retry gives another decision")
    check("R2", rows_of_life(layer) == before, "the retry writes something")
    changed = first["request"] | {
        "decision": first["request"]["decision"] | {"position_id": "otra"}
    }
    refused("R2", "another decision with its key", lambda: again(changed), conflict=True)
    refused(
        "R2",
        "another evaluation of a decided one",
        lambda: layer.authorize(entry),
        because="estado_de_la_intencion",
    )

    def plain() -> None:
        with locked(layer.conn, layer.paper) as at:
            layer.risk.send(layer.risk.request(at) | {"decision": {}})

    refused("R3", "a decision in record_evaluation", plain, because="goes through authorize")


# R4: the end of a reservation -------------------------------------------------------------


def released(layer: Layer, reservation: str, position: str, outcome: str, cause: str) -> None:
    """One end, one liberacion, equal to the one of the library, and the cash back."""
    end = one(
        layer.conn,
        "SELECT count(*), min(outcome), min(cause), min(event_id), min(ended_at)"
        " FROM trading.reservation_ends WHERE reservation_id = %s",
        reservation,
    )
    check("R4", end[:3] == (1, outcome, cause), f"its end: {end}")
    given = layer.releases(reservation)
    check("R4", len(given) == 1 and given[0][0] == end[3], f"its releases: {given}")
    record = layer.applied(
        Liberacion(
            end[4],
            f"liberacion:{reservation}",
            reservation,
            position,
            layer.libro.book.balance(accounts.reserved(reservation)),
            True,
        )
    )
    # the same event again: the ledger gives the stored one only if every byte is the same
    stored = accepted(
        "R4",
        "the liberacion of the library",
        lambda: call(
            layer.conn, "SELECT ledger.post_event(%s, %s)", layer.paper, Jsonb(payload(record))
        ),
    )
    check("R4", stored["event_id"] == end[3], "the library gives another liberacion")
    check(
        "R4",
        as_stored(stored) == as_library(record, record.request),
        "the liberacion of the database is not the one of the library",
    )
    check("R4", layer.balance(f"cash_reserved:{reservation}") == 0, "cash is still reserved")


def test_a_late_consumption_releases_the_reservation(admin: psycopg.Connection) -> None:
    for ttl, window, cause in ((1, LONG, "reserva_caducada"), (LONG, 5, "admision_vencida")):
        layer = Layer(admin, ttl=ttl)
        entry = layer.entry()
        layer.ready(entry, window=window)
        layer.allowed(entry)
        reservation, position = layer.reservation(entry)
        after(layer.now() + timedelta(seconds=min(ttl, window)))
        view = layer.consume(entry)
        check(
            "R4",
            (view["consumption"]["outcome"], view["consumption"]["cause"]) == ("vencida", cause),
            f"{view['consumption']}",
        )
        check("R4", view["order"] is None, "a late entry has an order")
        released(layer, reservation, position, "liberada", cause)
        check("R4", layer.balance("cash_free") == CAPITAL, "the cash is not all back")
        check("R4", layer.consume(entry) == view, "a second consumption gives another")
        check("R4", not layer.expire(reservation), "a released reservation expires")


def test_the_instant_of_a_consumption_is_after_its_decision(brief: Layer) -> None:
    """Not the one of the lock: a reservation that expires while its transaction waits."""
    entry = brief.entry()
    brief.ready(entry)
    brief.allowed(entry)
    with locked(brief.conn, brief.paper, "broker"):
        after(brief.now() + timedelta(seconds=1))
        view = consume(brief.conn, brief.paper, entry["intent_id"], LATENCY)
    check("R4", view["consumption"]["cause"] == "reserva_caducada", f"{view['consumption']}")


def test_a_consumption_is_repeated_only_with_its_latency(brief: Layer) -> None:
    """F5E5A-06: with another one it is another request, whatever the first one gave."""
    entry, late = brief.entry(), brief.entry("ETHUSDTM")
    brief.ready(entry, late)
    brief.allowed(late)
    position = brief.opened("SOLUSDTM")
    close = brief.close(position, "3")
    brief.register(close)
    brief.allowed(close)
    brief.become(position, "cerrada", 0)
    after(brief.now() + timedelta(seconds=1))
    brief.allowed(entry)
    for intent, outcome in ((entry, "consumida"), (late, "vencida"), (close, "sin_efecto")):
        first = brief.consume(intent)
        given = first["consumption"]
        check("R4", given["outcome"] == outcome, f"the first one: {given}")
        check("R4", given["latency_us"] == LATENCY, f"its latency: {given}")
        for latency, why in (
            (2 * LATENCY, "conflicto_idempotencia"),
            (0, "conflicto_idempotencia"),
            (None, "no latency"),
            (-1, "no latency"),
        ):

            def run(i: dict[str, Any] = intent, v: int | None = latency) -> Any:
                with locked(brief.conn, brief.paper, "broker"):
                    return consume(brief.conn, brief.paper, i["intent_id"], v)

            nothing_changes(brief, "R4", f"{outcome}, again with {latency}", run, why)
        check("R4", brief.consume(intent) == first, f"{outcome}: a retry gives another answer")


def test_the_sweep_and_the_consumption_meet(brief: Layer) -> None:
    entry, used = brief.entry("BTC-USDT"), brief.entry("ETH-USDT")
    brief.ready(entry, used)
    brief.allowed(entry)
    reservation, position = brief.reservation(entry)
    check("R4", not brief.expire(reservation), "a reservation expires before its time")
    after(brief.now() + timedelta(seconds=1))
    brief.allowed(used)
    brief.consume(used)
    check("R4", brief.expire(reservation), "the expired reservation goes on")
    check("R4", not brief.expire(reservation), "it expires twice")
    released(brief, reservation, position, "caducada", "reserva_caducada")
    view = brief.consume(entry)
    check(
        "R4",
        (view["consumption"]["outcome"], view["consumption"]["cause"])
        == ("vencida", "reserva_terminada"),
        f"{view['consumption']}",
    )
    check("R4", len(brief.releases(reservation)) == 1, "it is released twice")
    after(brief.now() + timedelta(seconds=1))
    check("R4", not brief.expire(brief.reservation(used)[0]), "a consumed reservation expires")
    refused(
        "R4",
        "the expiry of what is not a reservation",
        lambda: expire_unknown(brief),
        because="no reservation",
    )


def expire_unknown(layer: Layer) -> None:
    with locked(layer.conn, layer.paper, "barrido"):
        call(layer.conn, EXPIRE, layer.paper, uuid.uuid4())


def test_the_effects_end_the_reservations(admin: psycopg.Connection) -> None:
    layer = Layer(admin, ttl=2)
    entries = [layer.entry(f"T{n}USDTM") for n in "ABC"]
    layer.ready(*entries)
    prepared, consumed, last = entries
    layer.allowed(prepared)
    layer.allowed(consumed)
    layer.consume(consumed)
    first, position = layer.reservation(prepared)
    layer.risk.evaluate("R6", effects=[effect("caducar_reserva", f"caducar:{first}:pronto")])
    check("R4", layer.releases(first) == [], "the effect expires it before its time")
    after(layer.now() + timedelta(seconds=2))
    layer.risk.evaluate("R6", effects=[effect("caducar_reserva", f"caducar:{first}:luego")])
    released(layer, first, position, "caducada", "reserva_caducada")
    layer.allowed(last)
    second, other = layer.reservation(last)
    layer.risk.evaluate("R6", effects=[effect("cancelar_reservas", "kill:1")])
    released(layer, second, other, "cancelada", "cancelar_reservas")
    check(
        "R4",
        layer.releases(layer.reservation(consumed)[0]) == [],
        "the effect takes back an order already out",
    )
    view = layer.consume(last)
    check("R4", view["consumption"]["cause"] == "reserva_terminada", f"{view['consumption']}")


@pytest.mark.parametrize("first", ["consume", "expire", "cancel"])
def test_two_sessions_end_a_reservation_once(
    admin: psycopg.Connection, connect: Connect, first: str
) -> None:
    layer = Layer(admin, ttl=2)
    entry = layer.entry()
    layer.ready(entry)
    layer.allowed(entry)
    reservation, position = layer.reservation(entry)
    if first != "consume":
        after(layer.now() + timedelta(seconds=2))
    with connect("postgres") as other:
        classes = {"consume": "broker", "expire": "barrido", "cancel": "riesgo"}
        with locked(layer.conn, layer.paper, classes[first]) as at:
            if first == "consume":
                consume(layer.conn, layer.paper, entry["intent_id"], LATENCY)
                after(layer.now() + timedelta(seconds=2))
                thread, out = in_thread(lambda: layer.expire(reservation, other))
            else:
                if first == "expire":
                    call(layer.conn, EXPIRE, layer.paper, reservation)
                else:
                    layer.risk.send(
                        layer.risk.request(at, effects=[effect("cancelar_reservas", "k")])
                    )
                thread, out = in_thread(lambda: layer.consume(entry, other))
            check("R8", waits_from(connect, other, thread), "the second session does not wait")
        thread.join(15)
    check("R8", "error" not in out, f"the second session fails: {out}")
    if first == "consume":
        check("R4", out["value"] is False, "a consumed reservation expires")
        check("R4", layer.releases(reservation) == [], "a consumed reservation is released")
        return
    check("R4", out["value"]["consumption"]["cause"] == "reserva_terminada", f"{out['value']}")
    ended = {
        "expire": ("caducada", "reserva_caducada"),
        "cancel": ("cancelada", "cancelar_reservas"),
    }
    released(layer, reservation, position, *ended[first])


def waits_from(connect: Connect, conn: psycopg.Connection, thread: Any) -> bool:
    with connect("postgres") as observer:
        return waits(observer, conn, thread)


# R5: the exclusion ------------------------------------------------------------------------


def test_an_instrument_has_one_live_entry(admin: psycopg.Connection) -> None:
    layer = Layer(admin, ttl=2)
    one_, two, three, beside = (layer.entry() for _ in range(4))
    beside["symbol"] = "ETHUSDTM"
    layer.ready(one_, two, three, beside)
    layer.allowed(one_)
    nothing_changes(
        layer, "R5", "a second live entry", lambda: layer.authorize(two), "exclusion: 2 live"
    )
    layer.allowed(beside)
    after(layer.now() + timedelta(seconds=2))
    layer.allowed(two, "R5")  # the first one expired without its end
    nothing_changes(
        layer,
        "R5",
        "a position beside a live entry",
        lambda: layer.open(one_),
        "exclusion: 1 live entries and 1 open",
    )
    layer.consume(two)
    after(layer.now() + timedelta(seconds=2))
    nothing_changes(
        layer,
        "R5",
        "an entry beside an order in flight",
        lambda: layer.authorize(three),
        "exclusion: 2 live",
    )
    position = accepted("R5", "its position", lambda: layer.open(two))
    nothing_changes(
        layer,
        "R5",
        "an entry beside an open position",
        lambda: layer.authorize(three),
        "exclusion: 1 live entries and 1 open",
    )
    layer.become(position, "cerrada", 0)
    layer.allowed(three, "R5")


# R7: the closes, the stops and the dust ---------------------------------------------------


def test_the_closes_do_not_exceed_what_is_open(layer: Layer) -> None:
    position = layer.opened()
    first, second, third = (
        layer.close(position, q, cause) for q, cause in (("2", "a"), ("2", "b"), ("1", "c"))
    )
    for intent in (first, second, third):
        view = accepted("R7", "a close", lambda i=intent: layer.register(i))
        check("R7", view["state"] == "lista", f"its state: {view['state']}")
    view = layer.allowed(first)["intent"]
    check(
        "R7",
        view["close_reservation"]["quantity"] == "2"
        and view["close_reservation"]["pending"] == "2",
        f"its reservation: {view['close_reservation']}",
    )
    nothing_changes(
        layer, "R7", "more to close than open", lambda: layer.authorize(second), "pendiente: 4"
    )
    layer.allowed(third)
    view = layer.consume(first)
    order = one(
        layer.conn,
        "SELECT class, position_id, quantity FROM trading.sim_orders WHERE origin = %s",
        first["intent_id"],
    )
    check("R7", order == ("salida", position, D(2)), f"its order: {order}")
    layer.become(position, "cerrada", 0)
    view = layer.consume(third)
    check(
        "R7",
        (view["consumption"]["outcome"], view["consumption"]["cause"], view["order"])
        == ("sin_efecto", "posicion_cerrada", None),
        f"a close of a closed position: {view['consumption']}",
    )


def test_a_close_let_go_by_a_stop_does_not_sell(layer: Layer) -> None:
    """F5E5A-07: the position is still open, and the reservation of the close is not whole."""
    for quantities, left, order in (
        (("2", "1"), "0", None),  # the stop sells 1 and the second close has nothing left
        (("1", "2"), "1", ("salida", D(1))),  # and here it keeps 1 of its 2
    ):
        position = layer.opened(f"T{uuid.uuid4().hex[:8].upper()}USDTM")
        first, second = (layer.close(position, q, c) for q, c in zip(quantities, "ab", strict=True))
        for intent in (first, second):
            layer.register(intent)
            layer.allowed(intent)
        layer.stop_sells(position, 2, second, "1")
        ends = layer.conn.execute(
            "SELECT count(*) FROM trading.reservation_ends WHERE paper_account_id = %s",
            (layer.paper,),
        ).fetchone()
        view = layer.consume(second)
        check(
            "R7",
            view["close_reservation"]["pending"] == left,
            f"what is pending: {view['close_reservation']}",
        )
        check(
            "R7",
            (view["consumption"]["outcome"], view["consumption"]["cause"])
            == (("consumida", None) if order else ("sin_efecto", "reserva_terminada")),
            f"a close with {left} pending: {view['consumption']}",
        )
        for intent, expected in ((second, order), (first, ("salida", D(quantities[0])))):
            again = layer.consume(intent)
            row = layer.conn.execute(
                "SELECT class, quantity FROM trading.sim_orders WHERE intent_id = %s",
                (intent["intent_id"],),
            ).fetchall()
            check("R7", row == ([expected] if expected else []), f"its orders: {row}")
            check("R4", layer.consume(intent) == again, "a retry gives another answer")
        after_it = layer.conn.execute(
            "SELECT count(*) FROM trading.reservation_ends WHERE paper_account_id = %s",
            (layer.paper,),
        ).fetchone()
        check("R7", after_it == ends, f"the consumption ends a reservation: {after_it}")


def test_the_quantity_of_a_spot_position_is_its_balance(layer: Layer) -> None:
    position = layer.opened(spot_symbol())
    much, all_of_it = layer.close(position, "3.0001", "a"), layer.close(position, "3", "b")
    layer.register(much)
    layer.register(all_of_it)
    nothing_changes(
        layer, "R7", "more to close than open", lambda: layer.authorize(much), "pendiente: 3.0001"
    )
    layer.allowed(all_of_it)


def test_an_intent_of_another_position_is_refused(layer: Layer) -> None:
    position = layer.opened()
    wrong = layer.close(position, "1") | {"symbol": "ETHUSDTM"}
    refused("R7", "of another instrument", lambda: layer.register(wrong), because="posicion:")
    refused(
        "R7", "of no position", lambda: layer.register(layer.close("no-1", "1")), because="posicion"
    )
    right = layer.close(position, "1", "b") | {"symbol": "XBTUSDTM"}
    accepted("R7", "with its symbol", lambda: layer.register(right))
    apart = layer.tighten(position, "90", "alejar_stop")
    layer.register(apart)
    nothing_changes(
        layer, "R3", "a stop moved away", lambda: layer.authorize(apart), "is never authorized"
    )
    layer.allowed(apart, result="rechazada")


@pytest.mark.parametrize(
    ("direction", "levels"), [(1, ("97", "96", "97")), (-1, ("93", "94", "93"))]
)
def test_a_stop_only_comes_closer(
    layer: Layer, direction: int, levels: tuple[str, str, str]
) -> None:
    position = layer.opened(direction=direction)
    closer, less, same = levels
    intents = [layer.tighten(position, level) for level in (closer, less)]
    intents.append(layer.tighten(position, same) | {"intent_id": f"acercar_stop:{position}:otra"})
    for intent in intents:
        layer.register(intent)
        layer.allowed(intent)
    outcomes = [layer.consume(i)["consumption"] for i in intents]
    check(
        "R7",
        [(o["outcome"], o["cause"]) for o in outcomes]
        == [("consumida", None), *[("sin_efecto", "stop_mas_cercano")] * 2],
        f"the outcomes: {outcomes}",
    )
    stops = layer.conn.execute(
        "SELECT seq, stop, source, intent_id FROM trading.position_stops"
        " WHERE paper_account_id = %s AND position_id = %s ORDER BY seq",
        (layer.paper, position),
    ).fetchall()
    check(
        "R7",
        stops[1:] == [(2, D(closer), closer, intents[0]["intent_id"])],
        f"the stops: {stops}",
    )
    last = layer.tighten(position, "98" if direction == 1 else "92")
    layer.register(last)
    layer.allowed(last)
    layer.become(position, "cerrada", 0)
    check(
        "R7",
        layer.consume(last)["consumption"]["cause"] == "posicion_cerrada",
        "the stop of a closed position moves",
    )


def spot_metadata(layer: Layer, symbol: str, step: str, min_base: str, min_funds: str) -> None:
    layer.conn.execute(
        "INSERT INTO market.instruments (market, symbol, observed_at, base_currency,"
        " quote_currency, tick_size, quantity_step, multiplier, min_quantity, min_funds,"
        " trading_status, is_trading, raw) VALUES ('SPOT', %s, clock_timestamp(), 'BTC', 'USDT',"
        " 0.1, %s, 1, %s, %s, 'true', true, '{}')",
        (symbol, step, min_base, min_funds),
    )


def seen(
    symbol: str, min_funds: str, bid: str | None, step: str = "0.01", min_base: str = "0.01"
) -> dict[str, Any]:
    quotes = {"bid": None if bid is None else {"price": bid}}
    return {
        "instruments": [
            {"market": "FUTURES", "symbol": symbol, "metadata": {}, "quotes": {}},
            {
                "market": "SPOT",
                "symbol": symbol,
                "metadata": {
                    "base_order_step": step,
                    "min_base_order_size": min_base,
                    "min_funds": min_funds,
                },
                "quotes": quotes,
            },
        ]
    }


def test_a_close_of_dust_is_checked_again(layer: Layer) -> None:
    symbol = spot_symbol()
    position = layer.opened(symbol)  # 3 units: with the bid 100.4, 301.2 of funds
    none = {"reason": "nada_que_cerrar"}
    real, other, first, second, third = (layer.close(position, "3", c) for c in "abcde")
    for intent in (real, other, first, second, third):
        layer.register(intent)

    def dust(intent: dict[str, Any], min_funds: str, bid: str | None, record: Any = none) -> bool:
        view = layer.allowed(
            intent, result="rechazada", record=record, snapshot=seen(symbol, min_funds, bid)
        )["intent"]
        check(
            "R3",
            view["decision"]["consumable"] == view["decision"]["dust"],
            f"a rejected one that is consumable: {view['decision']}",
        )
        return bool(view["decision"]["dust"])

    check("R7", not dust(real, "300", "100.4"), "what can be sold is dust")
    check("R7", not dust(other, "400", "100.4", {}), "another rejection is dust")
    check("R7", dust(first, "400", "100.4"), "what cannot be sold is not dust")
    check("R7", dust(second, "400", "100.4"), "what cannot be sold is not dust")
    check("R7", not dust(third, "400", None), "it is dust without a bid")

    def run() -> Any:
        with locked(layer.conn, layer.paper, "broker"):
            return consume(layer.conn, layer.paper, first["intent_id"], LATENCY)

    spot_metadata(layer, symbol, "0.01", "0.01", "400")
    nothing_changes(layer, "R7", "dust without a book", run, "sin_libro")
    books(layer, (symbol, True, 50))
    books(layer, (symbol, False, 50))
    nothing_changes(layer, "R7", "dust with its last book not valid", run, "sin_libro")
    books(layer, (symbol, True, 5))
    nothing_changes(layer, "R7", "dust with a book of another depth", run, "sin_libro")
    books(layer, (symbol, True, 50))
    view = layer.consume(first)
    order = one(
        layer.conn,
        "SELECT class, position_id, quantity FROM trading.sim_orders WHERE origin = %s",
        first["intent_id"],
    )
    check("R7", order == ("polvo", position, D(0)), f"the order of the dust: {order}")
    check("R7", view["consumption"]["outcome"] == "consumida", f"{view['consumption']}")
    spot_metadata(layer, symbol, "0.01", "0.01", "300")
    view = layer.consume(second)
    check(
        "R7",
        (view["consumption"]["outcome"], view["consumption"]["cause"], view["order"])
        == ("sin_efecto", "negociable", None),
        f"what can be sold now: {view['consumption']}",
    )
    alert = one(
        layer.conn,
        "SELECT count(*), min(kind), min(market || ' ' || symbol) FROM ops.events"
        " WHERE dedupe_key = %s",
        f"negociable:{second['intent_id']}",
    )
    check("R7", alert == (1, "alerta", f"SPOT {symbol}"), f"its alert: {alert}")


@pytest.mark.parametrize(
    ("step", "min_base", "min_funds"),
    [("5", "0.01", "1"), ("0.01", "4", "1"), ("0.01", "0.01", "400")],
    ids=["below the step", "below the minimum", "below the funds"],
)
def test_nothing_is_dust_without_a_bid(
    layer: Layer, step: str, min_base: str, min_funds: str
) -> None:
    """F5E5A-05: whatever makes it dust, without a bid it is not known."""
    symbol = spot_symbol()
    position = layer.opened(symbol)  # 3 units
    blind, known = (layer.close(position, "3", c) for c in "ab")
    for intent, bid in ((blind, None), (known, "100.4")):
        layer.register(intent)
        view = layer.allowed(
            intent,
            result="rechazada",
            record={"reason": "nada_que_cerrar"},
            snapshot=seen(symbol, min_funds, bid, step, min_base),
        )["intent"]
        marked = (view["decision"]["dust"], view["decision"]["consumable"])
        check("R7", marked == (bid is not None,) * 2, f"with the bid {bid}: {marked}")

    def run(intent: dict[str, Any] = known) -> Any:
        with locked(layer.conn, layer.paper, "broker"):
            return consume(layer.conn, layer.paper, intent["intent_id"], LATENCY)

    nothing_changes(layer, "R7", "a decision without a bid", lambda: run(blind), "no_consumible")
    spot_metadata(layer, symbol, step, min_base, min_funds)
    nothing_changes(layer, "R7", "dust without a book", run, "sin_libro")
    books(layer, (symbol, True, 50))
    books(layer, (symbol, False, 50))
    nothing_changes(layer, "R7", "dust with its last book not valid", run, "sin_libro")
    alerts = call(
        layer.conn,
        "SELECT count(*) FROM ops.events WHERE dedupe_key = %s",
        f"negociable:{known['intent_id']}",
    )
    check("R7", alerts == 0, "an alert of what is not known")
    books(layer, (symbol, True, 50))
    view = layer.consume(known)
    check(
        "R7",
        (view["consumption"]["outcome"], view["order"]["class"]) == ("consumida", "polvo"),
        f"with its book: {view['consumption']}",
    )


def books(layer: Layer, *given: tuple[str, bool, int]) -> None:
    """A batch with these books of Spot, already received and recorded."""
    b = batch_after(layer.conn, layer.now())
    t = just_before(b)
    after(t)
    b.books = [feed_book(t, valid, symbol, depth, "SPOT") for symbol, valid, depth in given]
    write(layer.conn, b)


def test_the_dust_is_the_one_of_the_simulator(admin: psycopg.Connection) -> None:
    """Against the exact arithmetic of §7.2.5, at both sides of each limit."""
    rng = random.Random(7)
    cases: list[tuple[Any, ...]] = []
    for _ in range(300):
        step = D(rng.choice(["0.00001", "0.003", "1", "0.7"]))
        lots = rng.choice([0, 1, 2, rng.randrange(1, 10**6)])
        q = step * lots + step * D(rng.choice(["0", "0.5", "0.999"]))
        bid = D(rng.randrange(1, 10**7)).scaleb(-3)
        base = step * rng.choice([0, 1, lots, lots + 1])
        limit = step * lots * bid
        funds = rng.choice([D(0), limit, limit + D("1E-12"), D(5)])
        cases.append((q, step, base, funds, bid))
    for q, step, base, funds, bid in cases:
        rounded = (Fraction(q) // Fraction(step)) * Fraction(step)
        expected: bool | None = (
            rounded == 0 or rounded < Fraction(base) or rounded * Fraction(bid) < Fraction(funds)
        )
        if q == 0:
            expected = None
        for price, answer in ((bid, expected), (None, None), (D(0), None)):
            sql = "SELECT trading.is_dust(%s, %s, %s, %s, %s::numeric)"
            got = one(admin, sql, q, step, base, funds, price)[0]
            check("R7", got is answer, f"{q} by {step}, {base}, {funds} at {price}: {got}")


# R4: any order of the calls ---------------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
def test_any_sequence_keeps_the_money(admin: psycopg.Connection, seed: int) -> None:
    """A model beside the database: what each entry is, whatever the order of the calls."""
    rng = random.Random(seed)
    layer = Layer(admin, ttl=1 if seed % 2 else LONG)
    entries = [layer.entry(f"T{n}USDTM") for n in "ABCD"]
    layer.ready(*entries)
    model = dict.fromkeys(range(4), "cubierta")
    for step in range(14):
        k = rng.randrange(4)
        what = rng.choice(["authorize", "authorize", "consume", "expire", "cancel", "wait"])
        entry, state = entries[k], model[k]
        name = f"{seed}.{step} {what} of {state}"
        if what == "wait":
            if layer.ttl == 1:
                after(layer.now() + timedelta(seconds=1))
                model = {n: "pasada" if s == "preparada" else s for n, s in model.items()}
        elif what == "authorize":
            if state == "cubierta":
                layer.allowed(entry)
                model[k] = "preparada"
            else:
                refused("R4", name, lambda e=entry: layer.authorize(e), because="estado_de_la")
        elif state == "cubierta" and what != "cancel":
            continue
        elif what == "consume":
            outcome = layer.consume(entry)["consumption"]["outcome"]
            late = model[k] in ("pasada", "terminada", "vencida")
            unsure = layer.ttl == 1 and model[k] == "preparada"
            check(
                "R4",
                unsure or outcome == ("vencida" if late else "consumida"),
                f"{name}: {outcome}",
            )
            model[k] = outcome
        elif what == "expire":
            done = layer.expire(layer.reservation(entry)[0])
            unsure = layer.ttl == 1 and model[k] == "preparada"
            check("R4", unsure or done == (model[k] == "pasada"), f"{name}: {done}")
            if done:
                model[k] = "terminada"
        else:
            layer.risk.evaluate("R6", effects=[effect("cancelar_reservas", f"k{step}")])
            model = {
                n: "terminada" if s in ("preparada", "pasada") else s for n, s in model.items()
            }
        live = [n for n, s in model.items() if s in ("preparada", "pasada", "consumida")]
        for n in range(4):
            if model[n] == "cubierta":
                continue
            reservation, _ = layer.reservation(entries[n])
            held = D("300.3") if n in live else D(0)
            got = layer.balance(f"cash_reserved:{reservation}")
            check("R4", got == held, f"{name}: {got} reserved for {model[n]}")
            ends = call(
                layer.conn,
                "SELECT count(*) FROM trading.reservation_ends WHERE reservation_id = %s",
                reservation,
            )
            check("R4", ends == (n not in live), f"{name}: {ends} ends of {model[n]}")
            check("R4", len(layer.releases(reservation)) == ends, f"{name}: its releases")
        free = layer.balance("cash_free")
        check("R4", free == CAPITAL - len(live) * D("300.3"), f"{name}: {free} free")


# R8 and R10: the lock and the permissions -------------------------------------------------


def test_each_function_asks_for_its_class(layer: Layer) -> None:
    entry = layer.entry()
    layer.ready(entry)
    layer.allowed(entry)
    key, reservation = entry["intent_id"], layer.reservation(entry)[0]
    for sql, args, right in (
        (REGISTER, (Jsonb(layer.requests[key]),), ("riesgo", "broker")),
        (FIND, ("entrada", key, layer.requests[key]["request_sha256"]), ("riesgo",)),
        (REFUSE, (key, "sin_cobertura"), ("riesgo",)),
        (AUTHORIZE, (Jsonb({}),), ("riesgo",)),
        (CONSUME, (key, LATENCY), ("broker",)),
        (EXPIRE, (reservation,), ("barrido", "riesgo")),
    ):
        refused(
            "R8",
            f"{sql} without the lock",
            lambda s=sql, a=args: call(layer.conn, s, layer.paper, *a),
            because="sin_bloqueo",
        )
        for kind in ("riesgo", "broker", "barrido", "watchdog", "propietario"):
            if kind in right:
                continue

            def run(s: str = sql, a: Any = args, k: str = kind) -> None:
                with locked(layer.conn, layer.paper, k):
                    call(layer.conn, s, layer.paper, *a)

            refused("R8", f"{sql} of the class {kind}", run, because="sin_bloqueo")


def test_the_services_work_with_their_own_roles(
    admin: psycopg.Connection, connect: Connect
) -> None:
    layer = Layer(admin)
    position = layer.opened()
    entry = layer.entry("ETHUSDTM")
    with connect("kbot_risk") as conn:
        accepted("R10", "an entry of kbot_risk", lambda: layer.register(entry, conn=conn))
        layer.cover(entry)
        layer.conn, layer.risk.conn = conn, conn
        try:
            accepted("R10", "a decision of kbot_risk", lambda: layer.authorize(entry))
        finally:
            layer.conn, layer.risk.conn = admin, admin
    with connect("kbot_broker") as conn:
        broker(conn, layer.paper, admin)
        layer.consume(entry, conn)
        for cause in ("objetivo_pasado", "objetivo_no_representable"):
            intent = layer.close(position, "1", cause)
            accepted(
                "R10",
                f"the close for {cause}",
                lambda i=intent: layer.register(i, kind="broker", conn=conn),
            )
        for intent in (
            layer.close(position, "1", "stop_temporal"),
            layer.close("otra", "1", "x") | {"intent_id": "cierre:otra:objetivo_pasado:x"},
            layer.tighten(position, "97"),
            layer.entry("SOLUSDTM"),
        ):
            refused(
                "R10",
                f"{intent['intent_id']} of the broker",
                lambda i=intent: layer.register(i, kind="broker", conn=conn),
                because="causa_ajena",
            )


def test_every_table_of_the_lives_is_insert_only(layer: Layer) -> None:
    conn = layer.conn
    position = layer.opened()
    close = layer.close(position, "1")
    layer.register(close)
    layer.allowed(close)
    layer.consume(close)
    late = layer.entry("ETHUSDTM")
    layer.register(late)
    layer.cover(late, kind="imposible")
    layer.refuse(late, "cobertura_imposible")
    for table in LIFE_TABLES:
        present = call(
            conn, f"SELECT count(*) FROM {table} WHERE paper_account_id = %s", layer.paper
        )
        check("R10", present > 0, f"{table}: no row to try to change")
        where = "WHERE paper_account_id = %s"
        for what, sql, args in (
            ("UPDATE", f"UPDATE {table} SET paper_account_id = 0 {where}", (layer.paper,)),
            ("DELETE", f"DELETE FROM {table} {where}", (layer.paper,)),
            ("TRUNCATE", f"TRUNCATE {table} CASCADE", None),
        ):

            def run(statement: str = sql, given: Any = args) -> None:
                with conn.transaction(force_rollback=True):
                    conn.execute(statement, given)

            refused("R10", f"{what} of {table}", run, because=f"{table}: insert-only, {what}")
