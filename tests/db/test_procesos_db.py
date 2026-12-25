"""What the processes keep in PostgreSQL (02 §7.7; F5-E6a): their sessions, their beats and their
starts, whether the account is half settled, the step of each life, how far all of them are
supervised and the crossings that are found behind it. In the PostgreSQL of the CI.

The rules, as "PRn | what failed", are those of 02 §7.7.9: PR2 the entries of before a session,
PR3 the watermark, PR4 the half settled account, PR7 the halts, PR11 the beats and PR12 the
crossings found late.
"""

from __future__ import annotations

import itertools
import json
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.ledger.events import Event, Liberacion, Liquidacion
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    CROSSING,
    FUNDING,
    RELEASE,
    SETTLE,
    STEP,
    SUPERVISE,
    Desk,
    Settled,
    classified,
    future_metadata,
    future_symbol,
    stamp,
)
from tests.db.test_intenciones_db import CONSUME, LONG, Connect, ttl_set
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_riesgo_db import act, canonical, locked, one, opened, result, sha

pytestmark = pytest.mark.db

BEGIN = "SELECT ops.begin_session(%s, %s)"
BEAT = "SELECT ops.beat(%s, %s)"
STARTUP = "SELECT ops.record_startup(%s, %s, %s)"
ALERT = "SELECT ops.raise_alert(%s, %s, %s, %s, %s)"
HALF = "SELECT trading.is_half_settled(%s)"
LATE = "SELECT trading.late_crossing(%s, %s, %s, %s, %s)"
SEC = timedelta(seconds=1)
D = Decimal
SERVICES = {"kbot_risk": "svc-risk", "kbot_broker": "svc-broker", "kbot_watchdog": "svc-watchdog"}


def run_id(service: str) -> str:
    return f"{service}-{uuid.uuid4().hex}"


def begin(conn: psycopg.Connection, paper: int, service: str = "svc-broker") -> str:
    run = run_id(service)
    accepted("PR2", f"a session of {service}", lambda: call(conn, BEGIN, paper, run))
    return run


def begin_after(conn: psycopg.Connection, paper: int, service: str = "svc-broker") -> str:
    """A session, once the server knows that the connection of the one before has ended."""
    for wait in itertools.count():
        run = run_id(service)
        try:
            call(conn, BEGIN, paper, run)
        except psycopg.errors.RaiseException:
            check("PR2", wait < 100, "the copy outlives its connection")
            time.sleep(0.05)
        else:
            break
    return run


def name(conn: psycopg.Connection, service: str, run: str) -> None:
    """What any connection can write: the run that it says that it is."""
    conn.execute(f"SELECT set_config('kbot.session.{service[4:]}', %s, false)", (run,))


def reused(admin: psycopg.Connection, conn: psycopg.Connection, service: str, run: str) -> None:
    """F5E6A-01: ``conn`` says that it is the session ``run``, of a connection that ended, and has
    the number of process that that one had. PostgreSQL uses them again, but not when a test wants
    it: the row of that session is copied with the number of this process."""
    copy = run_id(service)
    done = admin.execute(
        "INSERT INTO ops.sessions SELECT %s, service, paper_account_id, connection, %s,"
        " after_evaluation, after_beat, started_at FROM ops.sessions WHERE run_id = %s",
        (copy, conn.info.backend_pid, run),
    )
    check("PR2", done.rowcount == 1, "there was no such session")
    name(conn, service, copy)


def half(desk: Desk) -> bool:
    return bool(call(desk.conn, HALF, desk.paper))


def rounds(conn: psycopg.Connection, paper: int) -> list[tuple[int, bool, str]]:
    return conn.execute(
        "SELECT seq::int, half_settled, cause FROM trading.account_rounds"
        " WHERE paper_account_id = %s ORDER BY seq",
        (paper,),
    ).fetchall()


class Broker(Desk):
    """A desk that gives the steps of its lives one at a time."""

    def send_step(self, life: str, batch: int, until: datetime | None, out: bool) -> Any:
        with locked(self.conn, self.paper, "broker"):
            return call(self.conn, STEP, self.paper, life, batch, until, out)

    def supervise(self, batch: int, until: datetime | None) -> bool:
        with locked(self.conn, self.paper, "broker"):
            return bool(call(self.conn, SUPERVISE, self.paper, batch, until))

    def life(self, position: str) -> str:
        """The reservation of a position."""
        return str(
            call(
                self.conn,
                "SELECT reservation_id FROM trading.risk_reservations"
                " WHERE paper_account_id = %s AND position_id = %s",
                self.paper,
                position,
            )
        )

    def opens(self) -> tuple[str, str]:
        """A position of a contract of its own, whole: the position and its reservation."""
        position = self.position()
        return position, self.life(position)

    def watermark(self) -> datetime | None:
        row = self.conn.execute(
            "SELECT processed_until FROM trading.stop_watermarks WHERE paper_account_id = %s"
            " ORDER BY seq DESC LIMIT 1",
            (self.paper,),
        ).fetchone()
        return None if row is None else row[0]

    def halted(self, kind: str = "cruce_tardio") -> bool:
        row = self.conn.execute(
            "SELECT raised FROM ops.halt_flags WHERE paper_account_id = %s AND kind = %s"
            " ORDER BY seq DESC LIMIT 1",
            (self.paper, kind),
        ).fetchone()
        return row is not None and row[0]

    def alert(self, position: str, name: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT payload FROM ops.events WHERE dedupe_key = %s",
            (f"cruce_tardio:{position}:{name}",),
        ).fetchone()
        return None if row is None else dict(json.loads(row[0]))


@pytest.fixture
def desk(admin: psycopg.Connection) -> Broker:
    return Broker(admin)


# the sessions and the beats ---------------------------------------------------------------


def test_a_session_is_of_a_service_an_account_and_a_connection(
    desk: Broker, connect: Connect
) -> None:
    """§7.7.2: one copy of each service for each account, and nobody speaks for another."""
    paper, admin = desk.paper, desk.conn
    desk.opens()
    several = "SELECT count(*) > 1 FROM trading.risk_evaluations WHERE paper_account_id = %s"
    check("PR2", call(admin, several, paper), "an account with more than one evaluation")
    other = opened(admin)
    for role, service in SERVICES.items():
        with connect(role) as ended:
            gone = begin(ended, paper, service)
        with connect(role) as first, connect(role) as second:
            reused(admin, first, service, gone)
            refused(
                "PR2",
                "the session of an ended connection, with its number of process",
                lambda c=first: call(c, BEAT, paper, "sana"),
                because="sin_sesion",
            )
            run = begin_after(first, paper, service)
            row = one(
                admin,
                "SELECT service, paper_account_id, backend_pid, after_evaluation"
                " FROM ops.sessions WHERE run_id = %s",
                run,
            )
            last = call(
                admin,
                "SELECT max(seq) FROM trading.risk_evaluations WHERE paper_account_id = %s",
                paper,
            )
            check("PR2", row == (service, paper, first.info.backend_pid, last), f"{row}")
            refused("PR2", "a second copy", lambda c=second: call(c, BEGIN, paper, run_id("x")),
                    because="otra_copia")  # fmt: skip
            refused("PR2", "the same run again", lambda c=first, r=run: call(c, BEGIN, paper, r))
            accepted("PR2", "its beat", lambda c=first: call(c, BEAT, paper, "sana"))
            name(second, service, run)
            refused(
                "PR2",
                "the session of another connection",
                lambda c=second: call(c, BEAT, paper, "sana"),
                because="sin_sesion",
            )
            refused("PR2", "its session for another account",
                    lambda c=first: call(c, BEAT, other, "sana"), because="sin_sesion")  # fmt: skip
            its = begin(second, other, service)  # another account has its own copy
            numbers = "SELECT count(DISTINCT connection) FROM ops.sessions WHERE run_id = ANY(%s)"
            check("PR2", call(admin, numbers, [gone, run, its]) == 3, "a number of two connections")
            accepted("PR2", "its beat again", lambda c=first: call(c, BEAT, paper, "sana"))
        with connect(role) as after_it:
            begin_after(after_it, paper, service)
    refused("PR2", "a session of no service", lambda: call(admin, BEGIN, paper, run_id("x")),
            because="servicio_ajeno")  # fmt: skip


def test_the_beats_never_start_again(desk: Broker, connect: Connect) -> None:
    """§7.7.3: their number tells what came before a session, and a restart does not reset it."""
    paper = desk.paper
    beats = "SELECT number::int, run_id, state, beat_at FROM ops.heartbeats WHERE service = %s"
    beats += " AND paper_account_id = %s"
    for turn in (0, 2):
        with connect("kbot_watchdog") as dog:
            run = begin(dog, paper, "svc-watchdog")
            for k in (1, 2):
                was = desk.now()
                number = accepted("PR11", "a beat", lambda c=dog: call(c, BEAT, paper, "sana"))
                row = one(desk.conn, beats, "svc-watchdog", paper)
                check("PR11", number == turn + k, f"the beat {number}, not {turn + k}")
                check("PR11", row[:3] == (turn + k, run, "sana"), f"{row}")
                check("PR11", was <= row[3] <= desk.now(), "the beat is not of its instant")
            with connect("kbot_risk") as risk:
                mine = begin(risk, paper, "svc-risk")
                seen = call(desk.conn, "SELECT after_beat FROM ops.sessions WHERE run_id = %s",
                            mine)  # fmt: skip
                check("PR11", seen == turn + 2, f"the session began after the beat {seen}")
                check("PR11", call(risk, BEAT, paper, "sana") == turn // 2 + 1, "of its own")
            refused("PR11", "a beat that says nothing", lambda c=dog: call(c, BEAT, paper, ""))
        time.sleep(0.2)  # the server ends the connection, and with it its copy


def test_a_start_is_written_when_it_changes(desk: Broker, connect: Connect) -> None:
    """§7.7.4: what is missing, each time that it changes, and nothing after it is complete."""
    paper, rows = desk.paper, "SELECT seq, ready, checks FROM ops.startups WHERE run_id = %s"
    with connect("kbot_risk") as risk:
        refused("PR2", "a start without a session", lambda: call(risk, STARTUP, paper, True, "{}"),
                because="sin_sesion")  # fmt: skip
        run = begin(risk, paper, "svc-risk")
        said = [(False, "a"), (False, "a"), (False, "b"), (False, "a"), (True, "c"), (True, "c")]
        done = [
            accepted(
                "PR2", f"a start: {what}", lambda r=ready, w=what: call(risk, STARTUP, paper, r, w)
            )
            for ready, what in said
        ]
        check("PR2", done == [True, False, True, True, True, False], f"{done}")
        for ready, what in ((False, "c"), (True, "d")):
            refused("PR2", "a start after the complete one",
                    lambda r=ready, w=what: call(risk, STARTUP, paper, r, w),
                    because="arranque_completo")  # fmt: skip
        found = desk.conn.execute(rows + " ORDER BY seq", (run,)).fetchall()
        kept = [(1, False, "a"), (2, False, "b"), (3, False, "a"), (4, True, "c")]
        check("PR2", found == kept, f"{found}")


def test_what_a_service_tells_is_told_once(desk: Broker, connect: Connect) -> None:
    """§7.7.4 and §7.7.5: an alert for each key, of its service and its account, whatever it says
    later and also after another start."""
    paper, other = desk.paper, opened(desk.conn)
    told = "SELECT kind, consumer, dedupe_key, correlation_id, market, symbol, payload, is_risk"
    told += " FROM ops.events WHERE dedupe_key LIKE 'proceso:%%' AND paper_account_id = %s"
    pair = ("FUTURES", "XBTUSDTM")
    with connect("kbot_risk") as risk:
        refused(
            "PR10",
            "an alert without a session",
            lambda: call(risk, ALERT, paper, None, None, "x", "{}"),
            because="sin_sesion",
        )
    runs = {}
    for turn in (1, 2):
        for role, service in SERVICES.items():
            with connect(role) as conn:
                run = begin(conn, paper, service)
                for body in (f'{{"n":{turn}}}', '{"n":3}'):
                    new = accepted(
                        "PR10",
                        f"an alert of {service}",
                        lambda c=conn, b=body: call(c, ALERT, paper, *pair, "vida:7", b),
                    )
                    check("PR10", new is (service not in runs), f"{service}, {turn}: new {new}")
                    runs.setdefault(service, run)
                for bad in (("", "{}"), (None, "{}"), ("y", "[]"), ("y", "nothing")):
                    refused(
                        "PR10",
                        f"an alert of {bad}",
                        lambda c=conn, b=bad: call(c, ALERT, paper, None, None, *b),
                    )
            time.sleep(0.2)
    rows = desk.conn.execute(told + " ORDER BY seq", (paper,)).fetchall()
    want = [
        ("alerta", "alertas", f"proceso:{s}:{paper}:vida:7", runs[s], *pair, '{"n":1}', False)
        for s in SERVICES.values()
    ]
    check("PR10", rows == want, f"{rows}")
    with connect("kbot_risk") as risk:
        begin(risk, other, "svc-risk")
        new = accepted(
            "PR10",
            "the alert of another account",
            lambda: call(risk, ALERT, other, None, None, "vida:7", "{}"),
        )
        check("PR10", new is True, "one account hides the alert of another")


# the half settled account -----------------------------------------------------------------


def test_a_session_of_the_broker_leaves_the_account_half_settled(
    desk: Broker, connect: Connect
) -> None:
    """§7.7.1: nobody knows what the one before left undone. The other services do not."""
    paper = desk.paper
    check("PR4", half(desk), "an account that no round completed")
    check("PR4", call(desk.conn, HALF, -1) is True, "one of which nothing is written")
    check("PR4", desk.supervised() and not half(desk), "a round without lives is whole")
    for role in ("kbot_risk", "kbot_watchdog"):
        with connect(role) as conn:
            begin(conn, paper, SERVICES[role])
            check("PR4", not half(desk), f"a session of {role} books nothing")
    with connect("kbot_broker") as conn:
        begin(conn, paper)
        check("PR4", half(desk), "a session of the broker, before its first step")
        check("PR4", rounds(desk.conn, paper)[-1][1:] == (True, "sesion"), "why")
    check("PR4", desk.supervised() and not half(desk), "the round after it")
    with desk.conn.transaction(force_rollback=True):
        call(desk.conn, "SELECT trading.lock_account(%s, 'broker')", paper)
        call(desk.conn, "SELECT trading.open_round(%s, 'sesion')", paper)
        check("PR4", half(desk), "within its transaction")
    check("PR4", not half(desk), "a session that was not confirmed")


def test_whatever_is_booked_leaves_it_half_settled(desk: Broker) -> None:
    """An entry, a funding, a crossing, a lot of an exit: each one until its next whole round."""
    symbol = future_symbol()
    future_metadata(desk, symbol)

    def whole(what: str) -> None:
        check("PR4", desk.supervised() and not half(desk), f"the round after {what}")

    whole("nothing")
    built, _, position = desk.entered(symbol)
    check("PR4", not half(desk), "the cash of an entry is of no life yet")
    whole("a consumption")
    desk.settle(built)
    check("PR4", half(desk), "the lot of an entry")
    due = Settled(desk, symbol)
    data, book = due.request(position, "0.03012", due.write_rate(), due.write_mark())
    steps = "SELECT settled FROM trading.life_steps WHERE position_id = %s"
    whole("the entry")
    check("PR4", call(desk.conn, steps, position) is True, "its step is up to date")
    accepted("PR4", "a funding", lambda: desk.send(FUNDING, data))
    desk.libro.book = book
    check("PR4", half(desk), "a funding")
    check("PR4", rounds(desk.conn, desk.paper)[-1][2] == "evento", "why, after a funding")
    check("PR4", call(desk.conn, steps, position) is False, "its step is not up to date any more")
    whole("the funding")
    crossing = desk.crossing(position)
    stop = accepted("PR4", "a crossing", lambda: desk.send(CROSSING, crossing))
    built = desk.exit(str(stop), position, 3, symbol)
    whole("the crossing")
    with desk.conn.transaction(force_rollback=True):
        call(desk.conn, "SELECT trading.lock_account(%s, 'broker')", desk.paper)
        desk.conn.execute(SETTLE, (desk.paper, Jsonb(built[0])))
        check("PR4", half(desk), "within the transaction of the lot")
    check("PR4", not half(desk), "a lot that was not confirmed")
    desk.settle(built)
    check("PR4", half(desk), "the lot of an exit")
    whole("the exit")
    # an entry without execution books only the cash that it gives back: its lot counts
    entry, life, position = desk.consumed(future_symbol())
    whole("another consumption")
    order, acts = desk.order(entry["intent_id"], "entrada")

    def events(known: datetime, key: str) -> list[Event]:
        return [Liberacion(known, f"{key}:1", life, position, D("300.3"), True)]

    desk.settle(desk.lot(order, "entrada", "propia", acts, events, position))
    check("PR4", half(desk), "the lot of an entry without execution")
    whole("the entry without execution")
    whole("nothing else")
    found = [row[1] for row in rounds(desk.conn, desk.paper)]
    turns = [k % 2 == 0 for k in range(len(found))]
    check("PR4", found == turns, f"a row that changes nothing: {found}")


@pytest.mark.parametrize("first", [0, 1])
def test_between_two_lives_the_valuation_moves_nothing(desk: Broker, first: int) -> None:
    """§7.7.1, a loss of one life and a gain of another in any order: from the first thing booked
    until both are at the same batch the account is half settled, and an action of the owner that
    uses the valuation has no result; after it, it has one."""
    lives = [desk.opens() for _ in range(2)]
    check("PR4", desk.supervised(), "the round of the two entries")
    batch, end = desk.batch()
    audit = f"a-{uuid.uuid4().hex}"
    act(desk.conn, desk.paper, audit_id=audit, kind="reiniciar_pico")
    done = [result(audit, "reiniciar_pico")]
    symbols = dict(desk.conn.execute(
        "SELECT position_id, symbol FROM trading.paper_positions WHERE paper_account_id = %s",
        (desk.paper,),
    ).fetchall())  # fmt: skip
    for turn, k in enumerate((first, 1 - first)):
        position, life = lives[k]
        order = str(desk.send(CROSSING, desk.crossing(position)))
        book = desk.quote(symbols[position])
        desk.settle(desk.exit(order, position, 3, symbols[position], book=book))
        desk.send_step(life, batch, end, False)
        check("PR4", half(desk), f"after the life {turn + 1} of 2")
        desk.risk.refused(
            "PR4", "its result with the account half settled", "acciones", actions=done
        )
        desk.risk.evaluate("PR4")
    check("PR4", desk.supervise(batch, end) and not half(desk), "the whole round")
    desk.risk.refused("PR4", "without its result after the round", "acciones")
    desk.risk.evaluate("PR4", actions=done)


def test_a_round_is_whole_when_every_life_is_at_its_batch(desk: Broker) -> None:
    """§7.7.5: at that very batch, without running out of the limit and with nothing booked after.
    The rest of the times the watermark moves, and the account goes on half settled."""
    (_, one_life), (position, other) = desk.opens(), desk.opens()
    first, then = desk.batch(), desk.batch()

    def given(what: str, whole: bool, a: tuple[Any, ...], b: tuple[Any, ...]) -> None:
        call(desk.conn, "SELECT trading.open_round(%s, 'evento')", desk.paper)
        for life, (batch, until, out) in ((one_life, a), (other, b)):
            desk.send_step(life, batch, until, out)
        done = desk.supervise(a[0], min(a[1], b[1]))
        check("PR4", done is whole, f"{what}: the round is {'not ' * whole}whole")
        check("PR4", half(desk) is not whole, f"{what}: the account")

    given("a life in the batch before", False, (*then, False), (*first, False))
    given("both at the same one", True, (*then, False), (*then, False))
    last = desk.batch()
    given("one that ran out of its limit", False, (*last, False), (last[0], then[1], True))
    given("and that has gone on", True, (*last, False), (*last, False))
    # what is booked after its step
    symbol = call(desk.conn, "SELECT symbol FROM trading.paper_positions WHERE position_id = %s",
                  position)  # fmt: skip
    built = desk.exit(desk.closing(position, "1"), position, 1, symbol)
    again = desk.batch()
    for life in (one_life, other):
        desk.send_step(life, *again, False)
    desk.settle(built)
    check("PR4", not desk.supervise(*again) and half(desk), "something booked after its step")
    desk.send_step(other, *again, False)
    check("PR4", desk.supervise(*again) and not half(desk), "its step, after what it booked")
    # an entry consumed after the batch is of the next round, and one before it is not
    built, _, _ = desk.entered(future_symbol())
    consumed = call(
        desk.conn,
        "SELECT max(consumed_at) FROM trading.consumptions WHERE paper_account_id = %s",
        desk.paper,
    )

    def opened_again() -> None:
        with locked(desk.conn, desk.paper, "broker"):
            call(desk.conn, "SELECT trading.open_round(%s, 'evento')", desk.paper)

    opened_again()
    check("PR4", desk.supervise(*again) and not half(desk), "a life born after the batch")
    later = desk.batch()
    for life in (one_life, other):
        desk.send_step(life, *later, False)
    refused(
        "PR3",
        "a watermark beyond an entry without its step",
        lambda: desk.supervise(*later),
        because="marca",
    )
    opened_again()
    check("PR4", not desk.supervise(later[0], consumed) and half(desk), "a life without its step")
    desk.settle(built)
    for life in (one_life, other):
        desk.send_step(life, *later, False)
    refused(
        "PR3",
        "a watermark beyond a position without its step",
        lambda: desk.supervise(*later),
        because="marca",
    )
    check("PR4", not desk.supervise(later[0], consumed) and half(desk), "and with its lot")


def test_a_life_born_after_the_batch_and_already_booked_is_not_whole(desk: Broker) -> None:
    """Its entry was settled after the batch of the round: it is ahead of the others."""
    _, life = desk.opens()
    batch, end = desk.batch()
    desk.send_step(life, batch, end, False)
    built, _, _ = desk.entered(future_symbol())
    check("PR4", desk.supervise(batch, end) and not half(desk), "born after it")
    desk.settle(built)
    check("PR4", not desk.supervise(batch, end) and half(desk), "and booked")


def test_a_released_life_counts_in_no_round(desk: Broker) -> None:
    symbol = future_symbol()
    built, life, position = desk.entered(symbol)
    desk.settle(built)
    stop = desk.send(CROSSING, desk.crossing(position))
    desk.settle(desk.exit(str(stop), position, 3, symbol))
    batch, end = desk.batch()
    # closed: it no longer holds the watermark, and it still counts for the round
    whole = accepted("PR4", "a round with a closed one", lambda: desk.supervise(batch, end))
    check("PR4", not whole and half(desk), "a closed life without its step")
    check("PR3", desk.watermark() == end, "a closed life holds the watermark")
    classified(desk, position)
    desk.send(RELEASE, life)
    whole = accepted("PR4", "a round with a released one", lambda: desk.supervise(batch, end))
    check("PR4", whole and not half(desk), "a released one")
    refused("PR4", "a step of a released life", lambda: desk.send_step(life, batch, end, False),
            because="sin_vida")  # fmt: skip


# the step of a life and the watermark -----------------------------------------------------


def test_the_step_of_a_life_never_goes_back(desk: Broker, connect: Connect) -> None:
    _, life = desk.opens()
    (b1, e1), (b2, e2) = desk.batch(), desk.batch()
    row = "SELECT batch_id, processed_until, exhausted, settled FROM trading.life_steps"
    row += " WHERE reservation_id = %s"

    def is_now(what: str, *expected: Any) -> None:
        check("PR3", one(desk.conn, row, life) == expected, f"{what}: {one(desk.conn, row, life)}")

    def deny(what: str, why: str, *given: Any) -> None:
        refused("PR3", what, lambda: desk.send_step(life, *given), because=why)

    desk.send_step(life, b1, None, False)
    is_now("a step that settled nothing yet", b1, None, False, True)
    deny("beyond its batch", "marca", b1, e1 + SEC, False)
    deny("a batch that is not there", "lote", b2 + 1_000, e1, False)
    desk.send_step(life, b2, e1, False)
    is_now("a step", b2, e1, False, True)
    deny("a batch before the last one", "lote", b1, e1, False)
    deny("an instant before the last one", "marca", b2, e1 - SEC, False)
    deny("without an instant after having one", "marca", b2, None, False)
    is_now("what was refused", b2, e1, False, True)
    desk.send_step(life, b2, e2, True)
    is_now("one that ran out of its limit keeps its instant", b2, e1, True, True)
    desk.send_step(life, b2, e2, False)
    is_now("and then goes on", b2, e2, False, True)
    for what, reservation in (("another account", Broker(desk.conn).opens()[1]),
                              ("nobody", str(uuid.uuid4()))):  # fmt: skip
        refused(
            "PR3",
            f"a life of {what}",
            lambda r=reservation: desk.send_step(r, b2, e2, False),
            because="sin_vida",
        )
    entry = desk.entry(future_symbol())
    desk.ready(entry)
    desk.allowed(entry)
    refused("PR3", "an entry that is not consumed",
            lambda: desk.send_step(desk.reservation(entry)[0], b2, e2, False),
            because="sin_vida")  # fmt: skip
    for sql, args in ((STEP, (desk.paper, life, b2, e2, False)), (SUPERVISE, (desk.paper, b2, e2))):
        refused("PR3", "without the account", lambda s=sql, a=args: call(desk.conn, s, *a))
        with connect("kbot_risk") as risk:
            refused("PR3", "from svc-risk", lambda s=sql, a=args, c=risk: call(c, s, *a),
                    because="permission denied")  # fmt: skip


def test_the_watermark_is_never_beyond_a_life(desk: Broker) -> None:
    """PR3, with two lives: the one that is behind holds it. Quiet, it goes on with the batches."""
    check("PR3", desk.watermark() is None, "an account that nobody supervised")
    batch, end = desk.batch()
    refused("PR3", "beyond the batch", lambda: desk.supervise(batch, end + SEC), because="marca")
    refused("PR3", "until no instant", lambda: desk.supervise(batch, None), because="marca")
    refused("PR3", "a batch that is not there", lambda: desk.supervise(batch + 1_000, end),
            because="marca")  # fmt: skip
    for _ in range(2):
        batch, end = desk.batch()
        check("PR3", desk.supervise(batch, end), "a quiet account")
        check("PR3", desk.watermark() == end, "it does not go on with the batches")
    (_, ahead), (position, behind) = desk.opens(), desk.opens()
    batch, end = desk.batch()
    desk.send_step(ahead, batch, end, False)
    desk.send_step(behind, batch, end - SEC / 2, False)
    refused("PR3", "beyond the life that is behind", lambda: desk.supervise(batch, end),
            because=position)  # fmt: skip
    check("PR3", desk.supervise(batch, end - SEC / 2), "until the one that is behind")
    check("PR3", desk.watermark() == end - SEC / 2, "the least of the two")
    desk.send_step(behind, batch, end, False)
    check("PR3", desk.supervise(batch, end) and desk.watermark() == end, "with both there")
    marks = "SELECT count(*) FROM trading.stop_watermarks WHERE paper_account_id = %s"
    before = one(desk.conn, marks, desk.paper)
    check("PR3", desk.supervise(batch, end), "until where it already was")
    check("PR3", one(desk.conn, marks, desk.paper) == before, "the same mark, written again")
    refused("PR3", "back", lambda: desk.supervise(batch, end - SEC), because="marca")


# what is consumed -------------------------------------------------------------------------


def authorized(desk: Desk, symbol: str | None = None) -> dict[str, Any]:
    entry = desk.entry(symbol or future_symbol())
    desk.ready(entry)
    desk.allowed(entry)
    return entry


def take(desk: Desk, conn: psycopg.Connection, intent: dict[str, Any]) -> tuple[str, Any]:
    """The first consumption of an intent, or the one that it had: its outcome and its cause."""

    def run() -> Any:
        with locked(conn, desk.paper, "broker"):
            return call(conn, CONSUME, desk.paper, intent["intent_id"], desk.latency)

    done = accepted("PR2", "a consumption", run)["consumption"]
    return done["outcome"], done["cause"]


def test_no_entry_of_before_the_session_is_consumed(desk: Broker, connect: Connect) -> None:
    """F5E6-02: by the order of the evaluations. The exits do not pass by it, and a consumption
    that was confirmed is answered as it was."""
    position = desk.position()
    before = authorized(desk)
    close = desk.close(position, "1")
    desk.register(close)
    desk.allowed(close)
    kept = authorized(desk)  # the last evaluation before the session
    with connect("kbot_broker") as conn:
        refused("PR2", "an entry without a session", lambda: take_raw(desk, conn, kept),
                because="sin_sesion")  # fmt: skip
        first = begin(conn, desk.paper)
        check("PR2", take(desk, conn, kept) == ("vencida", "sesion_anterior"), "before it")
        after_it = authorized(desk)
        check("PR2", take(desk, conn, after_it) == ("consumida", None), "after it")
    ended = "SELECT outcome FROM trading.reservation_ends WHERE reservation_id = %s"
    held = desk.reservation(kept)[0]
    check("PR2", call(desk.conn, ended, held) == "liberada", "the cash of an entry that is late")
    late = authorized(desk)  # after the first session and before the next one
    with connect("kbot_broker") as conn:
        # with the first one, that this entry came after, it would be bought (F5E6A-01)
        reused(desk.conn, conn, "svc-broker", first)
        refused("PR2", "an entry with the session of an ended connection",
                lambda: take_raw(desk, conn, late), because="sin_sesion")  # fmt: skip
        begin_after(conn, desk.paper)
        check("PR2", take(desk, conn, late) == ("vencida", "sesion_anterior"), "between the two")
        check("PR2", take(desk, conn, after_it) == ("consumida", None), "what was confirmed")
        check("PR2", take(desk, conn, close) == ("consumida", None), "an exit of before it")
        check("PR2", take(desk, conn, before) == ("vencida", "sesion_anterior"), "another one")


def take_raw(desk: Desk, conn: psycopg.Connection, intent: dict[str, Any]) -> Any:
    with locked(conn, desk.paper, "broker"):
        return call(conn, CONSUME, desk.paper, intent["intent_id"], desk.latency)


@pytest.mark.parametrize(
    ("kind", "who", "back"),
    [
        ("watchdog", "watchdog", "riesgo"),
        ("pausa_propietario", "propietario", "propietario"),
        ("cruce_tardio", "broker", "broker"),
        ("parametros", "riesgo", "riesgo"),
    ],
)
def test_a_halt_stops_what_was_already_authorized(
    desk: Broker, connect: Connect, kind: str, who: str, back: str
) -> None:
    """PR7: the entries, and only them. The one of the parameters does not: what was authorized
    had them."""

    def halt(raised: bool, by: str) -> None:
        with locked(desk.conn, desk.paper, by):
            call(desk.conn, "SELECT ops.write_halt(%s, %s, %s, 'x')", desk.paper, kind, raised)

    position = desk.position()
    with connect("kbot_broker") as conn:
        begin(conn, desk.paper)
        entries = [authorized(desk) for _ in range(2)]
        close = desk.close(position, "1")
        desk.register(close)
        desk.allowed(close)
        halt(True, who)
        stopped = ("consumida", None) if kind == "parametros" else ("vencida", "parada")
        check("PR7", take(desk, conn, entries[0]) == stopped, f"with {kind}")
        check("PR7", take(desk, conn, close) == ("consumida", None), f"an exit with {kind}")
        halt(False, back)
        check("PR7", take(desk, conn, entries[1]) == ("consumida", None), f"without {kind}")


# the crossings that are found late --------------------------------------------------------


def test_a_crossing_behind_the_watermark_stops_the_entries(desk: Broker) -> None:
    """F5E6-06 and F5E6-11, with the case of the design: τ of 5, 9 and 17, the watermark in 18,
    discovered in 21, with 12 s of deadline; and another one in 25. The watermark of 36 does not
    lift the halt and the one of 37 does. Here each unit is a quarter of a second."""
    unit = SEC / 4
    shorter = json.loads(ttl_set(LONG)["body"]) | {"conjunto": "v2", "tau_exec_seconds": 3}
    body = canonical(shorter)
    desk.risk.evaluate(
        "PR12",
        parameter_set=ttl_set(LONG) | {"version": "v2", "body": body, "body_sha256": sha(body)},
    )
    position, life = desk.opens()
    taken = authorized(desk)
    time.sleep(1)  # the entry of the life, and this one, were authorized before the interval
    during = authorized(desk)
    evaluated = call(
        desk.conn,
        "SELECT evaluated_at FROM trading.risk_evaluations WHERE paper_account_id = %s"
        " ORDER BY seq DESC LIMIT 1",
        desk.paper,
    )

    def t(seconds: float) -> datetime:
        return evaluated + (seconds - 19) * unit  # that entry was authorized in 19

    def late(name: str, crossed: float, found: float) -> bool:
        with locked(desk.conn, desk.paper, "broker"):
            return bool(call(desk.conn, LATE, desk.paper, t(found), position, name, t(crossed)))

    desk.consume(taken)
    while desk.batch()[1] < t(40):
        time.sleep(0.2)
    batch, _ = desk.batch()

    def until(seconds: float) -> None:
        for each in (life, desk.reservation(taken)[0]):
            desk.send_step(each, batch, t(seconds), False)
        desk.supervise(batch, t(seconds))
        check("PR3", desk.watermark() == t(seconds), f"the watermark of {seconds}")

    check("PR12", not late("without", 5, 21), "there was no watermark to be behind")
    until(18)
    check("PR12", not late("ahead", 18.5, 21) and not desk.halted(), "one ahead of the watermark")
    check("PR12", late("exact", 18, 19) and desk.halted(), "one of the very instant of it")
    for crossed in (5, 9, 17):
        name = f"tau-{crossed}"
        check("PR12", late(name, crossed, 21) and desk.halted(), f"a crossing of {crossed}")
        said = desk.alert(position, name)
        check("PR12", said is not None and said["gravedad"] == "critica", f"its alert: {said}")
        assert said is not None
        kept = [datetime.fromisoformat(said[k]) for k in ("cruce", "marca", "descubierto", "hasta")]
        check("PR12", kept == [t(crossed), t(18), t(21), t(33)], f"what it says of {crossed}")
        # only the one of 5 had its deadline, 17, gone by when it was found
        without = said["sin_proteccion"]
        if crossed != 5:
            check("PR12", without is None, f"{crossed}: it was found in time, and says {without}")
            continue
        check("PR12", datetime.fromisoformat(without["desde"]) == t(17), f"since when: {without}")
        # one was authorized in it, and the other, authorized before, was consumed in it
        entries = sorted((during["intent_id"], taken["intent_id"]))
        check("PR12", without["entradas"] == entries, f"the entries: {without}")
    check("PR12", late("second", 17.5, 25), "another one, before the watermark moves")
    row = one(
        desk.conn,
        "SELECT watermark, written_at, tau_exec_seconds, target_at FROM trading.late_crossings"
        " WHERE position_id = %s AND name = 'second'",
        position,
    )
    check("PR12", row == (t(18), t(25), 3, t(37)), f"what is kept: {row}")
    for seconds, halted in ((33, True), (36, True), (37, False)):
        until(seconds)
        check("PR12", desk.halted() is halted, f"with the watermark in {seconds}")
    check("PR12", late("third", 30, 38) and desk.halted(), "one after the halt was lifted")


@pytest.mark.parametrize("how", ["stop", "target", "liquidation", "exit"])
@pytest.mark.parametrize("behind", [False, True])
def test_every_crossing_is_compared_with_the_watermark(
    desk: Broker, how: str, behind: bool
) -> None:
    """The crossing of a stop is written before its lot; that of a target and that of a
    liquidation are their lots. An exit of the strategy crosses nothing."""
    symbol = future_symbol()
    position = desk.position(symbol)
    life = desk.life(position)

    def crossed(at: datetime) -> str:
        """It is written with its instant: the name that it has."""
        if how == "stop":
            desk.send(CROSSING, desk.crossing(position, triggered_at=at.isoformat()))
            return "stop:1"
        if how == "target":
            order, _ = desk.order(f"objetivo:{position}", "objetivo")
            desk.settle(desk.hit(position, economic=at))
            return f"{order}:op:5"
        order, trigger = str(uuid.uuid4()), f"mark:{stamp(at)}"

        def events(known: datetime, _: str) -> list[Event]:
            return [Liquidacion(known, f"{position}:liquidacion", position)]

        new = {"class": "liquidacion", "position_id": position, "asset": None}
        desk.settle(desk.lot(order, trigger, "liquidacion", at, events, position, order=new))
        return f"{order}:{trigger}"

    exit = desk.exit(desk.closing(position, "3"), position, 3, symbol) if how == "exit" else None
    batch, end = desk.batch()
    desk.send_step(life, batch, end, False)
    desk.supervise(batch, end)
    if exit is not None:
        desk.settle(exit)
        check("PR12", not desk.halted(), "an exit is a crossing")
        count = "SELECT count(*) FROM trading.crossings WHERE position_id = %s"
        check("PR12", call(desk.conn, count, position) == 0, "the path of an exit is measured")
        return
    at = end if behind else end + timedelta(microseconds=1)
    name = crossed(at)
    kept = desk.conn.execute(
        "SELECT name, milestone, crossed_at, crossed_until FROM trading.crossings"
        " WHERE position_id = %s",
        (position,),
    ).fetchall()
    want = [(name, "orden" if how == "stop" else "asiento", at, at)]
    check("PR12", kept == want, f"what is kept to measure the path of {how}: {kept}")
    check("PR12", desk.halted() is behind, f"a crossing of {how}")
    said = desk.alert(position, name)
    check("PR12", (said is not None) is behind, f"the alert of {how}: {said}")
    if how == "stop" and behind:  # the same crossing again writes nothing
        count = "SELECT count(*) FROM ops.halt_flags WHERE paper_account_id = %s"
        before = call(desk.conn, count, desk.paper)
        data = desk.crossing(position, triggered_at=end.isoformat())
        row = one(
            desk.conn,
            "SELECT triggered_at, released_at FROM trading.stop_crossings WHERE position_id = %s",
            position,
        )
        same = data | {"triggered_at": row[0].isoformat(), "released_at": row[1].isoformat()}
        accepted("PR12", "the same crossing", lambda: desk.send(CROSSING, same))
        check("PR12", call(desk.conn, count, desk.paper) == before, "it is written twice")


def test_what_the_processes_keep_is_not_rewritten(desk: Broker, connect: Connect) -> None:
    """Only the last beat and the last step are updated, and only by their functions."""
    with connect("kbot_risk") as conn:
        begin(conn, desk.paper, "svc-risk")
        call(conn, STARTUP, desk.paper, False, "{}")
    position, _ = desk.opens()
    desk.supervised()
    with locked(desk.conn, desk.paper, "broker"):
        mark = desk.watermark()
        call(desk.conn, LATE, desk.paper, desk.now(), position, "x", mark)
    for table in ("ops.sessions", "ops.startups", "trading.account_rounds",
                  "trading.late_crossings"):  # fmt: skip
        column = call(
            desk.conn,
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum = 1",
            table,
        )
        for sql in (f"UPDATE {table} SET {column} = {column}", f"DELETE FROM {table}",
                    f"TRUNCATE {table} CASCADE"):  # fmt: skip
            refused("PR2", sql, lambda s=sql: undone(desk.conn, s))


def undone(conn: psycopg.Connection, sql: str) -> None:
    with conn.transaction(force_rollback=True):
        conn.execute(sql)
