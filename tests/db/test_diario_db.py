"""The journal of the trades (02 §7.8.5, migration 0013): what each row says, in the PostgreSQL of
the CI. That it adds up to the ledger is checked at the end of each life of the broker (J1 and J2,
``tests.db.diario``); here, that each thing is in its place, also of what executed nothing."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest

from tests.db.diario import cuadra
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import SECOND, classified, future_symbol
from tests.db.test_broker_db import BANDS, MEAN, MINUTE, Mesa, Operativa, signalled
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_componentes_db import Due
from tests.db.test_resultados import call, check

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
SEEN = (
    "SELECT * FROM trading.trade_journal WHERE paper_account_id = %s ORDER BY asked_at, intent_id"
)
NOTHING = ("realized_pnl", "liquidation_loss", "fees", "funding", "total")
OF_A_LIFE = ("status", "entered_quantity", "exit_lots", "state", "target", "stop")


def journal(conn: psycopg.Connection, paper: int) -> dict[str, dict[str, Any]]:
    """The rows of an account, by their intent."""
    found = conn.execute(SEEN, (paper,))
    names = [column.name for column in found.description or ()]
    rows = [dict(zip(names, row, strict=True)) for row in found.fetchall()]
    return {row["intent_id"]: row for row in rows}


@pytest.fixture
def desk(admin: psycopg.Connection, connect: Connect) -> Iterator[Mesa]:
    with connect("kbot_broker") as broker:
        made = Mesa(admin, broker)
        yield made
        cuadra(admin, made.paper)


def test_what_was_asked_and_executed_nothing_is_in_the_journal(desk: Mesa) -> None:
    conn = desk.conn
    entries = [desk.entry(future_symbol()) for _ in range(4)]
    waiting, refused_, denied, allowed = entries
    desk.ready(denied, allowed)
    for entry in (waiting, refused_):
        desk.register(entry)
    desk.cover(refused_, kind="imposible")
    desk.refuse(refused_, "cobertura_imposible")
    desk.allowed(denied, result="rechazada")
    desk.allowed(allowed)
    rows = journal(conn, desk.paper)
    check("J1", len(rows) == 4, f"{sorted(rows)}")
    said = {name: rows[name]["decision"] for name in rows}
    names = [entry["intent_id"] for entry in entries]
    want = ("pendiente", "rechazada_capa", "rechazada", "aprobada")
    check("J1", said == dict(zip(names, want, strict=True)), f"{said}")
    for name, row in rows.items():
        check("J1", [row[k] for k in NOTHING] == [0] * 5, f"{name}, that booked nothing: {row}")
        empty = {k: row[k] for k in OF_A_LIFE if row[k] is not None}
        check("J1", not empty, f"{name}, that never lived: {empty}")
    last = rows[names[3]]
    check("J1", (last["reserved_quantity"], last["planned_risk"]) == (3, D("15.3")), f"{last}")
    placed = [rows[name]["position_id"] is not None for name in names]
    check("J1", placed == [False, False, False, True], f"which has a position: {placed}")
    reasons = [rows[name]["decision_reason"] for name in names]
    want = (None, "cobertura_imposible", "ocupado", "aprobada")
    check("J1", tuple(reasons) == want, f"why: {reasons}")
    whens = [rows[name]["decided_at"] is not None for name in names]
    check("J1", whens == [False, True, True, True], f"when: {whens}")


def test_a_row_says_the_whole_trade(desk: Mesa, connect: Connect) -> None:
    """Two lives of one account at once: each row has what is of its own."""
    lives = [Operativa(desk), Operativa(desk, direction=-1, stop="104.9")]
    for life in lives:
        life.enter()
    long, short = lives
    due = (desk.now() + 2 * SECOND).replace(microsecond=0)
    desk.announce(long.symbol, due, due - MINUTE)
    Due(desk, long.symbol, due)
    long.until("the funding", price="100", mark="100")
    long.until("the target", price="111", mark="110")
    by = {row["position_id"]: row for row in journal(desk.conn, desk.paper).values()}
    check("J1", set(by) == {long.position, short.position}, f"{sorted(by)}")
    row, other = by[long.position], by[short.position]
    check("J1", (row["direction"], other["direction"]) == (1, -1), "the directions")
    check("J1", (row["status"], other["status"]) == ("cerrada", "abierta"), "the states")
    check("J1", (row["market"], row["symbol"]) == ("FUTURES", long.symbol), f"{row}")
    entered = [(r["entered_quantity"], r["entered_price"]) for r in (row, other)]
    check("J1", entered == [(3, 100), (3, D("99.9"))], f"what went in: {entered}")
    check("J1", (row["stop"], row["target"]) == (D("95.1"), 110), f"its levels: {row}")
    check("J1", (other["stop"], other["target"]) == (D("104.9"), 90), f"its levels: {other}")
    check("J1", row["exit_causes"] == ["objetivo"], f"why it left: {row['exit_causes']}")
    (lot,) = row["exit_lots"]
    check("J1", (lot["class"], lot["quantity"]) == ("objetivo", 3), f"how it left: {lot}")
    utc = row["last_exit_at"].astimezone(UTC).replace(tzinfo=None)
    check("J1", lot["at"].rstrip("0") == utc.isoformat().rstrip("0"), f"when: {lot}, {utc}")
    check("J1", other["exit_lots"] is None and other["last_exit_at"] is None, f"{other}")
    booked = call(
        desk.conn,
        "SELECT amount FROM trading.funding_bookings WHERE position_id = %s",
        long.position,
    )
    check("J2", row["funding"] == -booked and row["funding_bookings"] == 1, f"{booked}: {row}")
    check("J2", other["funding_bookings"] == 0, f"it was paid by the other one: {other}")
    check("J2", row["realized_pnl"] == 30, f"what it won: {row['realized_pnl']}")
    fees = D("300") * D("0.0006") + D("330") * D("0.0006")
    check("J2", row["fees"] == -fees, f"its fees: {row['fees']}, and not {fees}")
    check("J2", row["total"] == 30 - fees - booked, f"its total: {row['total']}")
    check("J2", other["total"] == -D("299.7") * D("0.0006"), f"one still open: {other['total']}")


def test_what_its_strategy_asks_to_close_is_no_other_trade(desk: Mesa) -> None:
    """The target was already passed when it entered: the strategy asks to close, with an intent."""
    life = Operativa(desk, senal=signalled(desk, MEAN, BANDS | {"objetivo": 100.0}))
    life.enter()
    asked = "SELECT array_agg(kind ORDER BY kind) FROM trading.intents WHERE paper_account_id = %s"
    kinds = call(desk.conn, asked, desk.paper)
    check("J1", kinds == ["cierre", "entrada"], f"what was asked: {kinds}")
    rows = journal(desk.conn, desk.paper)
    positions = [row["position_id"] for row in rows.values()]
    check("J1", positions == [life.position], f"one trade, one row: {sorted(rows)}")


def test_the_stop_is_the_last_one(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    with desk.conn.transaction(force_rollback=True):  # as if the bridge had moved it
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        desk.conn.execute(
            "INSERT INTO trading.position_stops SELECT p.paper_account_id, p.position_id, 2, 97,"
            " '97', 'mover', p.in_force_at + interval '1 second' FROM trading.position_stops p"
            " WHERE p.position_id = %s",
            (life.position,),
        )
        (row,) = journal(desk.conn, desk.paper).values()
    said = [row[k] for k in ("first_stop", "stop", "stop_source")]
    check("J1", said == [D("95.1"), 97, "97"], f"its stops: {said}")


def test_a_classified_result_says_its_state(desk: Mesa) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.minutes()
    life.slots()
    life.feed("112", "110")
    life.step()
    (row,) = journal(desk.conn, desk.paper).values()
    kept = desk.conn.execute(
        "SELECT revision, state, branch_res, range_best, range_worst"
        " FROM trading.sim_classifications WHERE result_id = %s",
        (row["result_id"],),
    ).fetchall()
    said = [tuple(row[k] for k in ("revision", "state", "total", "range_best", "range_worst"))]
    check("J2", said == kept and row["state"] == "final_modelo", f"{said}, and it is {kept}")
    check("J2", row["objections"] is None and row["declared"] is None, f"{row}")


def test_a_corrected_result_says_its_last_state(desk: Mesa) -> None:
    """Two revisions, each with its classification: the row says the last one."""
    symbol = future_symbol()
    built, _, position = desk.entered(symbol)
    desk.settle(built)
    desk.settle(desk.exit(desk.closing(position, "3"), position, 3, symbol))
    classified(desk, position, "falla")
    e = desk.evidence(position)
    said = ("result_id", "revision", "evidence", "evidence_sha256", "available_until")
    asked = "SELECT trading.add_evidence(%s, %s, %s, %s, %s, %s)"
    call(desk.conn, asked, desk.paper, *(e[name] for name in said))
    classified(desk, position)
    kept = desk.conn.execute(
        "SELECT revision, state, range_best, range_worst"
        " FROM trading.sim_classifications WHERE result_id = %s ORDER BY seq",
        (desk.results[position],),
    ).fetchall()
    check("J2", len(kept) == 2 and kept[0] != kept[1], f"it was not corrected: {kept}")
    (row,) = journal(desk.conn, desk.paper).values()
    shown = tuple(row[k] for k in ("revision", "state", "range_best", "range_worst"))
    check("J2", shown == kept[1], f"{shown}, and the last one is {kept[1]}")
