"""The snapshot of the account against a prepared base (02 §7.5.9, F5-E5b): every field against
its source. The rule of these tests is R13 of §7.5.13."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal as D
from decimal import DecimalException
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError

from kbot.capa import foto
from kbot.capa.foto import Foto, Proceso
from kbot.capa.libro import Seguidor
from kbot.capa.parametros import Conjunto
from kbot.capa.riesgo import canonico
from kbot.capa.vidas import Vidas, leer
from kbot.risk.quantize import Trace
from kbot.risk.snapshot import RiskTier, RiskTierTable, SnapshotError
from tests.db.test_alimento import after
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    CROSSING,
    Connect,
    Desk,
    as_dust,
    dust_of,
    future_symbol,
    moment,
    spot_symbol,
)
from tests.db.test_ledger import book as new_book
from tests.db.test_mercado_db import Plaza
from tests.db.test_resultados import accepted, call, check
from tests.db.test_riesgo_db import canonical, claim, consumer, ended, halt, locked, one
from tests.unit.capa.contextos import CONTEXTOS, contexto
from tests.unit.ledger.escenarios import Libro
from tests.unit.risk.support import params

pytestmark = pytest.mark.db

TTL = timedelta(seconds=60)
TIERS = RiskTierTable(
    table_id="t-1",
    tiers=(
        RiskTier(level=1, min_risk_limit=D(0), max_risk_limit=D(1000), maintain_margin=D("0.005")),
    ),
)


@pytest.fixture
def desk(admin: psycopg.Connection) -> Desk:
    return Desk(admin)


def formed[T](run: Callable[[], T]) -> T:
    """What is read has its form here: without it the rule fails, and not the test."""
    try:
        return run()
    except (SnapshotError, ValidationError) as error:
        raise AssertionError(f"R13 | without its form: {error}") from error


def read(desk: Desk) -> tuple[Any, Vidas]:
    with locked(desk.conn, desk.paper) as at:
        return at, formed(lambda: leer(desk.conn, desk.paper, at, TTL))


def same(what: str, found: Any, expected: Any) -> None:
    check("R13", found == expected, f"{what}: {found!r}, and not {expected!r}")


def by_other_means(desk: Desk, *sql: tuple[str, tuple[Any, ...]]) -> Any:
    """The lives after a writing that no function does, which is then undone."""
    with locked(desk.conn, desk.paper) as at:
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        for text, args in sql:
            desk.conn.execute(text, args)
        found = formed(lambda: leer(desk.conn, desk.paper, at, TTL))
        raise psycopg.Rollback
    return found


def test_a_new_account_has_only_its_cash(desk: Desk) -> None:
    _, found = read(desk)
    same("the lives", (found.spot, found.futures, found.dust, found.entradas), ((), (), (), ()))
    same(
        "the cash", (found.account.cash_free, found.account.deficit), (desk.balance("cash_free"), 0)
    )


def test_a_new_account_is_one_never_evaluated(desk: Desk) -> None:
    same("one with an evaluation", whole(desk).snapshot.health.account_new, False)
    desk.paper = new_book(desk.conn, Libro(f"nueva-{uuid.uuid4().hex}"), 1)
    same("one with only its apertura", whole(desk).snapshot.health.account_new, True)


def test_every_field_of_the_lives_comes_from_its_source(desk: Desk) -> None:
    future, spot = future_symbol(), spot_symbol()
    built, _, short = desk.entered(future, -1, risk_tiers=canonical(TIERS.model_dump(mode="json")))
    desk.settle(built)
    order = desk.closing(short, "2")
    desk.settle(desk.exit(order, short, 1, future))  # one executed, one pending
    held = desk.position(spot)
    crossing = desk.crossing(held)
    desk.send(CROSSING, crossing)
    consumed, consumed_reservation, _ = desk.consumed(future_symbol())
    prepared = desk.entry(future_symbol())
    desk.ready(prepared)
    desk.allowed(prepared)
    prepared_reservation, _ = desk.reservation(prepared)

    at, found = read(desk)
    same("the cash", found.account.cash_free, desk.balance("cash_free"))
    (position,) = found.futures
    same(
        "the short",
        (position.position_id, position.symbol, position.direction, position.family),
        (short, future, -1, "F1"),
    )
    same("its version", position.strategy_version, "F1@1")
    same("its contracts", (position.contracts, position.close_reserved), (2, 1))
    same("its notionals", (position.entry_notional, position.opening_value > 0), (D(200), True))
    same("its margin", position.margin, desk.balance(f"futures_margin:{short}"))
    same("its stop", (position.stop, position.stop_triggered_at), (D("104.9"), None))
    same("its tiers", position.risk_tiers, TIERS)
    (bought,) = found.spot
    same("the spot", (bought.position_id, bought.q, bought.close_reserved), (held, D(3), D(0)))
    cost = desk.balance(f"spot_cost:{spot[:-5]}:{held}")
    same("its cost", (bought.spot_cost, bought.stop), (cost, D("95.1")))
    seen = call(
        desk.conn,
        "SELECT triggered_at FROM trading.stop_crossings WHERE position_id = %s",
        held,
    )
    same("its crossing", bought.stop_triggered_at, seen)

    whole = found.reservas(at, TTL, {future: D("0.001")}, Trace())
    kinds = {r.reservation_id: r for r in whole}
    same("the reservations", len(whole), 3)
    expiry = call(
        desk.conn,
        "SELECT expires_at FROM trading.risk_reservations WHERE reservation_id = %s",
        prepared_reservation,
    )
    same("a prepared one", kinds[prepared_reservation].expires_at, expiry)
    waiting = kinds[consumed_reservation]
    same("a consumed one", (waiting.expires_at, waiting.symbol), (at + TTL, consumed["symbol"]))
    same(
        "its amounts", waiting.cash_reserved, desk.balance(f"cash_reserved:{consumed_reservation}")
    )
    (close,) = [r for r in whole if r.kind == "cierre"]
    same("the close", (close.symbol, close.direction, close.expires_at), (future, -1, at + TTL))
    same("its exposure", close.exposure, D("0.1049"))
    same(
        "the symbols",
        found.simbolos(),
        {
            ("FUTURES", future),
            ("SPOT", spot),
            ("FUTURES", consumed["symbol"]),
            ("FUTURES", prepared["symbol"]),
        },
    )


def test_what_a_life_keeps_of_its_moves(desk: Desk) -> None:
    """The stop in force is the last one, its crossing the first, and every close counts."""
    position = desk.position(future_symbol())
    closer = desk.tighten(position, "97")
    desk.register(closer)
    desk.allowed(closer)
    desk.consume(closer)
    for quantity, cause in (("1", "stop_temporal"), ("2", "invalidacion")):
        desk.closing(position, quantity, cause)
    held = desk.position(spot_symbol())
    desk.closing(held, "1.5")
    first = desk.now()
    crossed = (
        "INSERT INTO trading.stop_crossings (paper_account_id, position_id, stop_seq,"
        " triggered_at, released_at, observation) VALUES (%s, %s, %s, %s, %s, 'x')"
    )
    found = by_other_means(
        desk,
        (crossed, (desk.paper, position, 1, first, first)),
        (crossed, (desk.paper, position, 2, first + TTL, first + TTL)),
    )
    (future,) = found.futures
    same("its stop", future.stop, D(97))
    same("its crossing", future.stop_triggered_at, first)
    same("its closes", (future.close_reserved, len(found.cierres)), (3, 3))
    (bought,) = found.spot
    same("the close of a Spot one", bought.close_reserved, D("1.5"))


def test_what_is_owed(desk: Desk) -> None:
    """The ledger books a deficit as a balance below 0; the snapshot, as what is owed."""
    kind = "deficit_simulado"
    owed = (
        "INSERT INTO ledger.accounts (paper_account_id, kind, unit, key)"
        " VALUES (%s, %s, 'USDT', %s)"
    )
    booked = (
        "INSERT INTO ledger.postings (event_id, ordinal, line, ledger_account_id,"
        " paper_account_id, unit, amount, label) SELECT 'x', 0, 0, a.ledger_account_id,"
        " a.paper_account_id, a.unit, -7, 'cuenta' FROM ledger.accounts a"
        " WHERE a.paper_account_id = %s AND a.kind = %s"
    )
    found = by_other_means(desk, (owed, (desk.paper, kind, kind)), (booked, (desk.paper, kind)))
    same("the deficit", found.account.deficit, D(7))


def test_the_snapshot_does_not_depend_on_the_context_of_the_caller(desk: Desk) -> None:
    """Amounts of 18 decimals of every source, in every context: the same bytes and roundings."""
    future, spot = future_symbol(), spot_symbol()
    held = desk.position(spot)
    desk.position(future, -1)
    desk.closing(held, "0.123456789012345678")
    desk.closing(held, "0.000000000000000001", "invalidacion")
    known(desk, future, spot)
    kind, given = "deficit_simulado", in_force()
    written = (
        ("INSERT INTO ledger.accounts (paper_account_id, kind, unit, key) VALUES (%s, %s, 'USDT',"
         " %s)", (desk.paper, kind, kind)),
        ("INSERT INTO ledger.postings (event_id, ordinal, line, ledger_account_id,"
         " paper_account_id, unit, amount, label) SELECT 'x', 0, 0, a.ledger_account_id,"
         " a.paper_account_id, a.unit, -12.34567890123456789, 'cuenta' FROM ledger.accounts a"
         " WHERE a.paper_account_id = %s AND a.kind = %s", (desk.paper, kind)),
        ("UPDATE trading.position_stops SET stop = 95.123456789012345678 WHERE position_id = %s",
         (held,)),
    )  # fmt: skip
    seen: dict[Any, Any] = {}
    with locked(desk.conn, desk.paper) as at:
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        for text, args in written:
            desk.conn.execute(text, args)
        for context in (None, *CONTEXTOS):
            trace = Trace()
            with contexto(*context) if context is not None else nullcontext():
                try:
                    found = foto.leer(desk.conn, desk.paper, at, given, RUN, (), trace).snapshot
                except (DecimalException, SnapshotError) as error:
                    raise AssertionError(f"R13 | in {context}: {error!r}") from error
            seen[context] = canonico(found), trace.to_json()
        raise psycopg.Rollback
    for context, whole_one in seen.items():
        same(f"the snapshot in {context}", whole_one, seen[None])
    (bought,), (closed, _) = found.spot_positions, found.reservations
    same("what is owed", found.account.deficit, D("12.34567890123456789"))
    same("what is pending", bought.close_reserved, D("0.123456789012345679"))
    same("its exposure", closed.exposure, D("11.743636534926078247"))


def test_what_ended_is_not_in_the_snapshot(desk: Desk) -> None:
    symbol = spot_symbol()
    position, lot = dust_of(desk, symbol)
    desk.settle(lot(as_dust(position, symbol)))
    _, found = read(desk)
    same("the closed ones", (found.spot, found.entradas, found.cierres), ((), (), ()))
    (dust,) = found.dust
    asset = symbol[:-5]
    same("the dust", (dust.asset, dust.symbol, dust.q_dust), (asset, symbol, D(3)))
    same("its cost", dust.dust_cost, desk.balance(f"dust_cost:{asset}"))
    same("its instrument", found.simbolos(), {("SPOT", symbol)})
    sold = (
        "DELETE FROM ledger.postings p USING ledger.accounts a"
        " WHERE a.kind IN ('dust', 'dust_cost') AND a.ledger_account_id = p.ledger_account_id"
        " AND a.paper_account_id = %s"
    )
    same("a dust of 0", by_other_means(desk, (sold, (desk.paper,))).dust, ())
    # a close that ended with something pending does not count any more
    other = desk.position(future_symbol())
    desk.closing(other, "2")
    ended_close = (
        "INSERT INTO trading.reservation_ends (paper_account_id, close_reservation_id, outcome,"
        " cause, ended_at) SELECT paper_account_id, close_reservation_id, 'liberada', 'x', now()"
        " FROM trading.close_reservations WHERE paper_account_id = %s AND position_id = %s"
    )
    found = by_other_means(desk, (ended_close, (desk.paper, other)))
    same("an ended close", (found.cierres, found.futures[0].close_reserved), ((), 0))


# the whole snapshot, and its health

RUN = Proceso("run-1", "evaluation-1", True, True, True, None)


def in_force(plazo: int = 3600) -> Conjunto:
    """A set of the F4 whose execution deadline is ``plazo`` seconds."""
    given = params(tau_exec_seconds=plazo, reservation_ttl_seconds=60)
    return Conjunto(given, b"{}", "a" * 40, b"{}", {}, None)


def known(desk: Desk, *symbols: str) -> None:
    now = desk.now()
    for symbol in symbols:
        plaza = Plaza(desk.conn, "SPOT" if "-" in symbol else "FUTURES")
        plaza.symbol, plaza.par = symbol, (plaza.par[0], symbol)
        plaza.metadata(now, now)


def whole(desk: Desk, plazo: int = 3600, run: Proceso = RUN, at: Any = None) -> Foto:
    if at is not None:  # with the account already taken
        given = in_force(plazo)
        return formed(lambda: foto.leer(desk.conn, desk.paper, at, given, run, (), Trace()))
    with locked(desk.conn, desk.paper) as taken:
        return whole(desk, plazo, run, taken)


def test_the_whole_snapshot(desk: Desk, connect: Connect) -> None:
    future, spot, asked = future_symbol(), spot_symbol(), future_symbol()
    short, held = desk.position(future, -1), desk.position(spot)
    consumed, reservation, _ = desk.consumed(future_symbol())
    known(desk, future, spot, consumed["symbol"], asked)
    with locked(desk.conn, desk.paper) as at:
        lives = leer(desk.conn, desk.paper, at, TTL)
        asks = [("FUTURES", asked)]
        got = formed(lambda: foto.leer(desk.conn, desk.paper, at, in_force(), RUN, asks, Trace()))
    snapshot, health = got.snapshot, got.snapshot.health
    same("its instant", snapshot.at, at)
    same("the account", snapshot.account, lives.account)
    same("the positions", (snapshot.spot_positions, snapshot.futures_positions),
         (lives.spot, lives.futures))  # fmt: skip
    same("whose they are", (snapshot.futures_positions[0].position_id,
                            snapshot.spot_positions[0].position_id), (short, held))  # fmt: skip
    same("the reservations", [r.reservation_id for r in snapshot.reservations], [reservation])
    symbols = {future, spot, consumed["symbol"], asked}
    same("the instruments", {i.symbol for i in snapshot.instruments}, symbols)
    same("what is left out", dict(got.fuera), {})
    check("R13", set(got.sin_comision) == {(i.market, i.symbol) for i in snapshot.instruments},
          f"without calibrated fees: {got.sin_comision}")  # fmt: skip
    same("what is broken", (got.sin_reconciliar, got.rotos), ((), ()))
    same(
        "what is proved",
        (health.ledger_consistent, health.invariants_ok, health.reconciled, health.account_new),
        (True, True, True, False),
    )
    same("the run", (health.run_id, health.evaluation_id), ("run-1", "evaluation-1"))
    same("no heartbeat yet", health.watchdog_heartbeat_at, None)
    limits = call(
        desk.conn, "SELECT limits_hash FROM config.risk_limits ORDER BY version DESC LIMIT 1"
    )
    same("the limits", health.limits_fingerprint, limits)
    # the same with the role of svc-risk and only its permissions (§7.5.11)
    with connect("kbot_risk") as conn, locked(conn, desk.paper) as later:
        own = accepted(
            "R13",
            "the snapshot of kbot_risk",
            lambda: foto.leer(conn, desk.paper, later, in_force(), RUN, asks, Trace()),
        )
    for what in ("account", "spot_positions", "futures_positions"):
        same(f"{what} of kbot_risk", getattr(own.snapshot, what), getattr(snapshot, what))
    # a consumed entry stays alive in each snapshot
    left = [[(r.reservation_id, r.expires_at - s.at) for r in s.reservations]
            for s in (own.snapshot, snapshot)]  # fmt: skip
    same("the reservations of kbot_risk", left[0], left[1])
    same("the instruments of kbot_risk", {i.symbol for i in own.snapshot.instruments}, symbols)


def test_what_the_process_has_not_proved(desk: Desk) -> None:
    beat = desk.now()
    got = whole(desk, run=Proceso("run-2", "evaluation-2", False, False, False, beat))
    health = got.snapshot.health
    same("the ledger", health.ledger_consistent, False)
    same("the audit", (health.invariants_ok, got.rotos), (False, ("auditoria",)))
    same("the start", (health.reconciled, got.sin_reconciliar), (False, ("arranque",)))
    same("the heartbeat", health.watchdog_heartbeat_at, beat)


def test_a_halt_leaves_the_account_without_reconciling(desk: Desk) -> None:
    halt(desk.conn, desk.paper, "watchdog", "watchdog", True)
    halt(desk.conn, desk.paper, "propietario", "pausa_propietario", True)
    both = ("parada:pausa_propietario", "parada:watchdog")
    got = whole(desk)
    same("two halts", (got.sin_reconciliar, got.snapshot.health.reconciled), (both, False))
    halt(desk.conn, desk.paper, "riesgo", "watchdog", False)
    same("one is cleared", whole(desk).sin_reconciliar, both[:1])
    halt(desk.conn, desk.paper, "propietario", "pausa_propietario", False)
    same("none", whole(desk).sin_reconciliar, ())


def test_an_order_not_settled_in_time(desk: Desk) -> None:
    symbol = future_symbol()
    built, _, position = desk.entered(symbol)
    known(desk, symbol)

    def late(what: str, order: str) -> None:
        """The order waits, without any margin, once its instant has gone by."""
        after(call(desk.conn, "SELECT acts_at FROM trading.sim_orders WHERE order_id = %s", order))
        same(what, whole(desk, 0).sin_reconciliar, (f"orden_sin_asentar:{order}",))

    entry = built[0]["order_id"]
    same("an entry in time", whole(desk).sin_reconciliar, ())
    late("an entry after its deadline", entry)
    desk.settle(built)  # and its target, which waits for its price
    same("a settled entry", whole(desk, 0).sin_reconciliar, ())
    close = desk.closing(position, "2")
    same("a close in time", whole(desk).sin_reconciliar, ())
    late("a close after its deadline", close)
    desk.settle(desk.exit(close, position, 1, symbol))
    late("a close half settled", close)
    desk.settle(desk.exit(close, position, 1, symbol))
    same("a settled close", whole(desk, 0).sin_reconciliar, ())
    desk.send(CROSSING, desk.crossing(position))
    (stop,) = one(
        desk.conn,
        "SELECT order_id::text FROM trading.sim_orders WHERE position_id = %s AND class = 'stop'",
        position,
    )
    same("a stop in time", whole(desk).sin_reconciliar, ())
    late("a stop after its deadline", stop)
    desk.settle(desk.exit(stop, position, 1, symbol))
    same("a closed position", whole(desk, 0).sin_reconciliar, ())


def test_an_uncertainty_without_a_bound(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    known(desk, symbol)
    same("a bounded one", whole(desk).sin_reconciliar, ())
    why = (f"sin_cota:{desk.results[position]}",)

    def evidence(**said: Any) -> tuple[str, ...]:
        e = desk.evidence(position, **said)
        call(
            desk.conn,
            "SELECT trading.add_evidence(%s, %s, %s, %s, %s, %s)",
            desk.paper, e["result_id"], e["revision"], e["evidence"], e["evidence_sha256"],
            e["available_until"],
        )  # fmt: skip
        return whole(desk).sin_reconciliar

    same("one without a bound", evidence(sin_cota=True), why)
    same("the last evidence decides", evidence(), ())
    same("one that does not say it", evidence(sin_cota=None), why)
    same("bounded again", evidence(), ())


def test_the_watermark_is_the_last_one(desk: Desk) -> None:
    symbol = future_symbol()
    same("none yet", whole(desk).snapshot.health.stops_watermark_at, None)
    built, _, position = desk.entered(symbol)
    known(desk, symbol)
    first = desk.now()
    desk.settle((built[0] | {"watermark": moment(first)}, built[1]))
    same("the first", whole(desk).snapshot.health.stops_watermark_at, first)
    lot = desk.exit(desk.closing(position, "1"), position, 1, symbol)
    last = desk.now()
    desk.settle((lot[0] | {"watermark": moment(last)}, lot[1]))
    same("the last", whole(desk).snapshot.health.stops_watermark_at, last)


def test_a_failed_event_of_risk_blocks_its_instrument(desk: Desk) -> None:
    """With an instrument of its own: a failed event of no account is of every one."""
    symbol = future_symbol()

    def failed() -> bool:
        return symbol in whole(desk).snapshot.health.failed_risk_events

    def fail(paper: int | None, risk: bool = True, end: str = "fallido") -> Any:
        to = consumer()
        event = call(
            desk.conn,
            "SELECT ops.emit_event(%s, 'FUTURES', %s, 'prueba', %s, %s, 'c', NULL, '{}', %s)",
            paper, symbol, to, f"prueba:{to}", risk,
        )  # fmt: skip
        ((_, attempt),) = claim(desk.conn, to)
        same("one in flight", failed(), False)
        ended(desk.conn, event, attempt, end, "no puede" if end == "fallido" else None)
        return event

    fail(desk.paper, risk=False)
    same("one that is not of risk", failed(), False)
    fail(Desk(desk.conn).paper)
    same("one of another account", failed(), False)
    fail(desk.paper, end="completado")
    same("one that ended well", failed(), False)
    for paper in (desk.paper, None):
        event = fail(paper)
        same("a failed one", failed(), True)
        call(desk.conn, "SELECT ops.resolve_event(%s, 'prueba')", event)
        same("a resolved one", failed(), False)


def test_an_invariant_that_is_broken_is_seen_when_reading(desk: Desk) -> None:
    """The checks at the commit are off, as if the base had been written by other means."""
    symbol = future_symbol()
    built, reservation, position = desk.entered(symbol)
    desk.settle(built)
    known(desk, symbol)
    order = desk.closing(position, "2")
    (close, intent) = one(
        desk.conn,
        "SELECT c.close_reservation_id::text, r.intent_id FROM trading.close_reservations c"
        " JOIN trading.risk_reservations r USING (paper_account_id, position_id)"
        " WHERE c.position_id = %s",
        position,
    )
    released = (
        "INSERT INTO trading.life_releases (reservation_id, paper_account_id, position_id,"
        " interest_low, result_id, classification_seq, released_at)"
        " VALUES (%s, %s, %s, -1, %s, 1, now())"
    )
    used = (
        "INSERT INTO trading.close_reservation_moves (close_reservation_id, order_id, trigger,"
        " kind, paper_account_id, quantity) VALUES (%s, %s, 'x', 'uso', %s, %s)"
    )
    early = (
        "UPDATE trading.reservation_ends e SET ended_at = c.consumed_at - %s"
        " FROM trading.risk_reservations r JOIN trading.consumptions c USING (intent_id)"
        " WHERE r.reservation_id = e.reservation_id AND e.reservation_id = %s"
    )
    twice, alive, nowhere = desk.consumed(future_symbol())
    other, _, _ = desk.consumed(future_symbol())
    known(desk, twice["symbol"], other["symbol"])
    same_symbol = "UPDATE trading.risk_reservations SET symbol = %s WHERE intent_id = %s"
    for what, sql, args, broken in (
        ("two live entries in an instrument", same_symbol, (twice["symbol"], other["intent_id"]),
         f"exclusion:{twice['symbol']}"),
        ("a released life with its position open", released,
         (reservation, desk.paper, position, desk.results[position]),
         f"vida_liberada:{reservation}"),
        ("a released life with its reservation alive", released,
         (alive, desk.paper, nowhere, desk.results[position]), f"vida_liberada:{alive}"),
        ("a close with nothing pending", used, (close, order, desk.paper, 2),
         f"cierre_sin_pendiente:{close}"),
        ("an entry consumed after its end", early, (timedelta(days=1), reservation),
         f"consumo_tras_el_fin:{intent}"),
        ("an entry consumed when it ends", early, (timedelta(0), reservation),
         f"consumo_tras_el_fin:{intent}"),
    ):  # fmt: skip
        with locked(desk.conn, desk.paper) as at:
            desk.conn.execute("SET LOCAL session_replication_role = replica")
            desk.conn.execute(sql, args)
            got = whole(desk, at=at)
            same(what, (got.rotos, got.snapshot.health.invariants_ok), ((broken,), False))
            raise psycopg.Rollback
    closed = "UPDATE trading.position_states SET status = 'cerrada' WHERE position_id = %s"
    for what, sql, args, why in (
        ("a close that used more than it had", used, (close, order, desk.paper, 3),
         "used more than reserved"),
        ("half a contract", used, (close, order, desk.paper, D("0.5")), "contracts"),
        ("a close of a closed position", closed, (position,), "without an open position"),
    ):  # fmt: skip
        with locked(desk.conn, desk.paper) as at:
            desk.conn.execute("SET LOCAL session_replication_role = replica")
            desk.conn.execute(sql, args)
            said = "it has its form"
            try:
                foto.leer(desk.conn, desk.paper, at, in_force(), RUN, (), Trace())
            except (SnapshotError, KeyError) as error:
                said = f"{type(error).__name__}: {error}"
            check("R13", why in said, f"{what}: {said}")
            raise psycopg.Rollback
    same("nothing is left of it", whole(desk).rotos, ())


# The ledger, as it grows ------------------------------------------------------------------


def followed(desk: Desk, follower: Seguidor) -> Seguidor:
    with locked(desk.conn, desk.paper):
        return follower.al_dia(desk.conn)


def test_the_ledger_is_replayed_as_it_grows(desk: Desk) -> None:
    follower = followed(desk, Seguidor(desk.paper))
    same("the apertura", (follower.libro, follower.resultado.consistente), (desk.libro.book, True))
    for symbol in (future_symbol(), spot_symbol()):
        before = follower.hasta
        desk.position(symbol)
        follower = followed(desk, follower)
        check("R13", follower.hasta > before, f"{symbol}: nothing new was read")
        same(f"the book with {symbol}", follower.libro, desk.libro.book)
        same(f"the whole replay with {symbol}", followed(desk, Seguidor(desk.paper)), follower)
    same("with nothing new", followed(desk, follower), follower)


def test_a_ledger_that_does_not_replay(desk: Desk) -> None:
    """Of what is new, the first event that does not agree stops the replay, and only another
    process, with its whole replay, trusts the ledger again."""
    good = followed(desk, Seguidor(desk.paper))
    desk.position(future_symbol())
    with desk.conn.transaction(force_rollback=True):
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        (last,) = one(
            desk.conn,
            "UPDATE ledger.postings p SET amount = p.amount + 1 WHERE p.line = 0"
            " AND (p.event_id, p.ordinal) = (SELECT j.event_id, j.ordinal FROM ledger.journal j"
            " JOIN ledger.events e USING (event_id) WHERE e.paper_account_id = %s"
            " ORDER BY j.entry_seq DESC LIMIT 1) RETURNING p.event_id",
            desk.paper,
        )
        bad = good.al_dia(desk.conn)
        whole = Seguidor(desk.paper).al_dia(desk.conn)
    for what, found in (("by parts", bad), ("whole", whole)):
        same(f"the event, {what}", (found.resultado.consistente, found.resultado.event_id),
             (False, last))  # fmt: skip
    check("R13", good.hasta < bad.hasta, "the good events before it are not read")
    same("it stays", followed(desk, bad), bad)
    check("R13", followed(desk, good).resultado.consistente, "the ledger does not reconcile")


def test_the_capital_is_the_one_of_the_apertura(desk: Desk) -> None:
    with desk.conn.transaction(force_rollback=True):
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        desk.conn.execute(
            "UPDATE trading.paper_accounts SET capital = capital + 1 WHERE paper_account_id = %s",
            (desk.paper,),
        )
        found = Seguidor(desk.paper).al_dia(desk.conn)
    check("R13", not found.resultado.consistente, "another capital reconciles")
