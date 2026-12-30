"""How long a crossing took, as the base keeps it (02 §7.7.10; F5-E6b, part 3): the crossings with
their deadline, the hours of each step, its confirmation and what they prove. In the PostgreSQL of
the CI. The rule, as "PR12 | what failed", is that of 02 §7.7.11."""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa import broker as capa_broker
from kbot.capa.acreditados import ACREDITADOS, DECLARADOS
from kbot.capa.alimento import corte
from kbot.capa.cuenta import en_cuenta
from kbot.capa.repeticion import PROPIAS, ULTIMOS
from kbot.procesos import tareas_broker
from kbot.procesos.comun import abrir
from kbot.procesos.tareas_broker import TareasBroker
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import CROSSING, STEP, after
from tests.db.test_broker_db import Operativa
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_intenciones_db import Connect
from tests.db.test_procesos_db import Broker, begin, begin_after, undone
from tests.db.test_procesos_db import desk as desk
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_riesgo_db import broker, locked, one, opened
from tests.db.test_tareas_broker_db import Turno
from tests.db.test_tareas_broker_db import turno as turno
from tests.unit.test_medir_recorrido import casos, oraculo, t
from tools import medir_recorrido as medir

pytestmark = pytest.mark.db

TIMES = "SELECT trading.record_times(%s, %s, %s, %s)"
CONFIRM = "SELECT trading.confirm_step(%s, %s, %s, %s)"
SEC = timedelta(seconds=1)
SIEMPRE = (datetime.fromisoformat("2026-01-01T00:00Z"), datetime.fromisoformat("2100-01-01T00:00Z"))


def alerts(conn: psycopg.Connection, paper: int) -> list[tuple[str, dict[str, Any]]]:
    rows = conn.execute(
        "SELECT dedupe_key, payload FROM ops.events WHERE paper_account_id = %s"
        " AND dedupe_key LIKE 'recorrido:%%' ORDER BY seq",
        (paper,),
    ).fetchall()
    return [(key, json.loads(said)) for key, said in rows]


def confirmed(conn: psycopg.Connection, life: str, batch: int) -> tuple[Any, ...] | None:
    return conn.execute(
        "SELECT kind, run_id, confirmado_at FROM trading.step_confirmations"
        " WHERE reservation_id = %s AND batch_id = %s",
        (life, batch),
    ).fetchone()


# what a step asks for each second ----------------------------------------------------------


@pytest.mark.parametrize("query", [ACREDITADOS, DECLARADOS, ULTIMOS, PROPIAS])
def test_what_a_step_reads_of_a_day_opens_only_that_day(
    admin: psycopg.Connection, query: str
) -> None:
    """With the 45 days that the server keeps, a plan that opens them all takes longer than what a
    step has. Of the feed, whose days are few, some are looked at whole."""
    admin.execute("SELECT market.prepare_partitions()")
    first = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    given = {
        "lote": 1,
        "hasta": first,
        "market": "FUTURES",
        "symbol": "X",
        "posicion": "X",
    }
    given |= {"primero": first, "ultimo": first + 5 * timedelta(minutes=1)}
    plan = admin.execute(f"EXPLAIN {query}", given).fetchall()  # type: ignore[arg-type]
    opened = set(re.findall(r" on (\w+_p\d{8}) ", "\n".join(line for (line,) in plan)))
    dated = {name for name in opened if not name.startswith("feed_")}
    check("PR12", bool(dated), f"the plan names no day: {plan}")
    others = {name for name in dated if not name.endswith(f"_p{first:%Y%m%d}")}
    check("PR12", not others, f"it opens {len(others)} of other days: {sorted(others)[:3]}")


# what the hours prove ---------------------------------------------------------------------


def test_the_base_proves_only_what_its_bounds_say(admin: psycopg.Connection) -> None:
    """The rule of the alerts, against the oracle that goes over every instant."""
    cases = casos(3000, 2)
    rows = [
        (t(c), t(u), tau, *(t(h) for h in hours), None if end is None else t(end))
        for c, u, tau, hours, end in cases
    ]
    hour = "timestamptz"
    kinds = (hour, hour, "int", *(hour for _ in range(6)))
    given = ", ".join(f"%s::{kind}[]" for kind in kinds)
    found = admin.execute(
        "SELECT trading.path_result(c, u, tau, ARRAY[h1, h2, h3, h4, h5], fin)"
        f" FROM unnest({given}) WITH ORDINALITY AS x (c, u, tau, h1, h2, h3, h4, h5, fin, n)"
        " ORDER BY n",
        [list(column) for column in zip(*rows, strict=True)],
    ).fetchall()
    for caso, (got,) in zip(cases, found, strict=True):
        want = oraculo(*caso)
        check("PR12", got == want, f"{caso}: {got}, and it is {want}")


# a step by hand ---------------------------------------------------------------------------


class Mano(Broker):
    """The steps of one life, with the hours that a test wants."""

    def __init__(self, conn: psycopg.Connection) -> None:
        super().__init__(conn)
        self.position, self.reservation = self.opens()
        broker(conn, self.paper)
        self.asked = self.now()
        self.plazo = SEC * int(
            call(
                conn,
                "SELECT (body::jsonb ->> 'tau_exec_seconds')::int FROM trading.parameter_sets"
                " WHERE paper_account_id = %s ORDER BY seq DESC LIMIT 1",
                self.paper,
            )
        )

    def times(self, **changes: Any) -> dict[str, Any]:
        """In their order, unless a test says otherwise."""
        asked, now = self.asked.isoformat(), self.now().isoformat()
        said = {"no_visto": None, "visto": asked, "pide": asked, "calculado": now}
        return said | {"recibidos": "{}"} | changes

    @contextmanager
    def step(self, crossed: datetime | None, **said: Any) -> Iterator[int]:
        """A step up to a new batch, that writes the crossing of the stop, and what follows in
        its transaction."""
        batch, end = self.batch()
        if crossed is not None:
            said = self.crossing(self.position, triggered_at=crossed.isoformat(), **said)
        self.asked = self.now()
        with locked(self.conn, self.paper, "broker"):
            if crossed is not None:
                call(self.conn, CROSSING, self.paper, Jsonb(said))
            call(self.conn, STEP, self.paper, self.reservation, batch, end, False)
            yield batch

    def record(self, batch: int, life: str | None = None, **changes: Any) -> int:
        given = (self.paper, life or self.reservation, batch, Jsonb(self.times(**changes)))
        return int(call(self.conn, TIMES, *given))

    def refuses(self, what: str, work: Callable[[], object], why: str = "") -> None:
        """Also in the middle of a step, that goes on after it."""

        def inside() -> None:
            with self.conn.transaction():
                work()

        refused("PR12", what, inside, because=why)

    def confirm(self, batch: int, at: datetime | None) -> str:
        return str(call(self.conn, CONFIRM, self.paper, self.reservation, batch, at))


@pytest.fixture
def mano(admin: psycopg.Connection) -> Mano:
    return Mano(admin)


@pytest.mark.parametrize("late", [True, False])
def test_an_excess_is_told_with_its_own_step(mano: Mano, late: bool) -> None:
    """It is not lost with the process, nor told of a step that was not committed; and what comes
    later adds nothing to it."""
    seen: list[tuple[str, dict[str, Any]]] = []
    with pytest.raises(ZeroDivisionError), mano.step(mano.now() - mano.plazo - SEC) as batch:
        check("PR12", mano.record(batch) == 1, "the excess of a step is not told in it")
        seen = alerts(mano.conn, mano.paper)
        raise ZeroDivisionError
    check("PR12", len(seen) == 1, f"{seen}")
    check("PR12", not alerts(mano.conn, mano.paper), "that of a step that was undone")

    crossed = mano.now() - (mano.plazo + SEC if late else SEC)
    with mano.step(crossed) as batch:
        told = mano.record(batch)
    said = alerts(mano.conn, mano.paper)
    check("PR12", told == len(said) == int(late), f"{told}: {said}")
    if late:
        ((key, what),) = said
        check("PR12", key == f"recorrido:exceso:{mano.position}:stop:1", key)
        kept = {k: what[k] for k in ("motivo", "gravedad", "hito", "suceso", "confirmado")}
        want = {
            **{"motivo": "recorrido_exceso", "gravedad": "critica", "hito": "orden"},
            **{"suceso": "stop:1", "confirmado": None},
        }
        check("PR12", kept == want, f"{what}")
        check("PR12", datetime.fromisoformat(what["cruce"]) == crossed, f"{what}")
    kind = accepted("PR12", "its confirmation", lambda: mano.confirm(batch, None))
    check("PR12", kind == "acotada", "without the hour of its process")
    with mano.step(None) as batch:
        told = accepted("PR12", "a step that crosses nothing", lambda: mano.record(batch))
        check("PR12", told == 0, "it tells the crossing of another step")
    accepted("PR12", "its confirmation", lambda: mano.confirm(batch, None))
    check("PR12", alerts(mano.conn, mano.paper) == said, "what comes later tells something more")


def test_what_cannot_be_told_is_told_with_its_confirmation(mano: Mano) -> None:
    """Written in time, and the first thing known of its COMMIT is of after the deadline."""
    crossed = mano.now() - mano.plazo + 8 * SEC
    with mano.step(crossed) as batch:
        check("PR12", mano.record(batch) == 0, "it is in time, and it is told")
    check("PR12", not alerts(mano.conn, mano.paper), "something of a path without its end")
    end = crossed + mano.plazo + SEC / 1000
    check("PR12", mano.confirm(batch, end) == "medida", "with the hour of its process")
    ((key, what),) = alerts(mano.conn, mano.paper)
    check("PR12", key == f"recorrido:indeterminado:{mano.position}:stop:1", key)
    check("PR12", what["motivo"] == "recorrido_indeterminado", f"{what}")
    check("PR12", datetime.fromisoformat(what["confirmado"]) == end, f"{what}")


def test_with_a_clock_that_goes_back_nothing_is_proved(mano: Mano) -> None:
    """The step saw its batch five seconds after everything else: some of its hours are wrong, and
    nobody knows which."""
    with mano.step(mano.now() - mano.plazo - SEC) as batch:
        seen = mano.now() + 5 * SEC
        check("PR12", mano.record(batch, visto=seen.isoformat()) == 0, "an excess of those hours")
    mano.confirm(batch, mano.now())
    told = [what["motivo"] for _, what in alerts(mano.conn, mano.paper)]
    check("PR12", told == ["recorrido_indeterminado"], f"{told}")


def test_a_confirmation_is_written_once(mano: Mano) -> None:
    with mano.step(mano.now()) as batch:
        mano.record(batch)
        its = "one in the transaction of its step"
        mano.refuses(its, lambda: mano.confirm(batch, None), "sin_confirmar")
    end = mano.now()
    check("PR12", mano.confirm(batch, end) == "medida", "the first one")
    first = confirmed(mano.conn, mano.reservation, batch)
    check("PR12", first is not None and first[2] == end, f"{first}")
    for again in (None, end + SEC):
        kind = accepted("PR12", "one more", lambda x=again: mano.confirm(batch, x))
        check("PR12", kind == "medida", "what there is, is not given back")
    check("PR12", confirmed(mano.conn, mano.reservation, batch) == first, "it is rewritten")
    check("PR12", not alerts(mano.conn, mano.paper), "a path in its time is told")
    mano.refuses("of a step that is not", lambda: mano.confirm(batch + 1, None), "sin_paso")


def test_only_its_session_knows_when_a_step_ended(mano: Mano, connect: Connect) -> None:
    """Another one bounds it, with its own hour."""
    with mano.step(mano.now()) as batch:
        mano.record(batch)
    given = (mano.paper, mano.reservation, batch)
    with connect("kbot_broker") as conn:
        refused("PR12", "without a session", lambda: call(conn, CONFIRM, *given, None),
                because="sin_sesion")  # fmt: skip
        with connect("kbot_broker") as another:
            other = opened(mano.conn)
            begin(another, other)
            refused(
                "PR12",
                "the step of another account",
                lambda: call(another, CONFIRM, other, *given[1:], None),
                because="sin_paso",
            )
        run = begin_after(conn, mano.paper)
        refused(
            "PR12",
            "the hour of another session",
            lambda: call(conn, CONFIRM, *given, mano.now()),
            because="sesion_ajena",
        )
        was = mano.now()
        check("PR12", call(conn, CONFIRM, *given, None) == "acotada", "of another session")
        found = confirmed(mano.conn, mano.reservation, batch)
        assert found is not None
        check("PR12", found[:2] == ("acotada", run), f"{found}")
        check("PR12", was <= found[2] <= mano.now(), "it is not the hour of whoever found it")


def test_the_times_are_of_a_step_and_of_its_transaction(mano: Mano) -> None:
    """If there is a step there are its times, and no times without a step."""
    with mano.step(mano.now()) as batch:
        for what, life, number in (
            ("of another batch", mano.reservation, batch - 1),
            ("of no life", str(uuid.uuid4()), batch),
        ):
            mano.refuses(what, lambda x=life, n=number: mano.record(n, x), "sin_paso")
        for hour in ("visto", "pide", "calculado"):
            mano.refuses(f"without {hour}", lambda h=hour: mano.record(batch, **{h: None}))
    with locked(mano.conn, mano.paper, "broker"):
        mano.refuses("of a step that is over", lambda: mano.record(batch), "sin_paso")
    mano.refuses("without the account", lambda: mano.record(batch))
    with mano.step(None) as batch:
        was = mano.now()
        seen = was - SEC
        mano.record(batch, no_visto=seen.isoformat(), recibidos='{"a":1}')
        row = one(
            mano.conn,
            "SELECT t.paper_account_id, t.position_id, t.no_visto_at, t.recibidos,"
            " t.toma_at = s.recorded_at, t.escrito_at FROM trading.step_times t"
            " JOIN trading.life_steps s USING (reservation_id, batch_id)"
            " WHERE t.reservation_id = %s AND t.batch_id = %s",
            *(mano.reservation, batch),
        )
        check("PR12", row[:5] == (mano.paper, mano.position, seen, '{"a":1}', True), f"{row}")
        check("PR12", was <= row[5] <= mano.now(), "it is written with an hour of its own")


@pytest.mark.parametrize("how", ["stop", "target"])
def test_a_candle_is_a_minute(mano: Mano, how: str) -> None:
    """What it says is that it was crossed in its minute. The supervision of the stop began at its
    second 5; the lot of the target has the middle of it as its economic instant (§7.2.5)."""
    mano.back(mano.position)
    end = mano.now().replace(second=0, microsecond=0) - timedelta(minutes=1)
    minute = end - timedelta(minutes=1)
    seen = f"vela:{minute:%Y%m%dT%H%M%S%fZ}"
    if how == "stop":
        since, milestone = minute + 5 * SEC, "orden"
        with mano.step(since, observation=seen) as batch:
            told = mano.record(batch)
        check("PR12", told == 1, "more than a deadline after its minute, and it is not told")
    else:
        since, milestone = minute, "asiento"
        middle = minute + timedelta(seconds=30)
        symbol = one(
            mano.conn,
            "SELECT symbol FROM trading.paper_positions WHERE position_id = %s",
            mano.position,
        )[0]
        came = mano.candle(symbol, minute)  # in Kraken's base it is asked for (KS3)
        mano.settle(mano.hit(mano.position, seen, economic=middle, released=came))
    row = one(
        mano.conn,
        "SELECT crossed_at, crossed_until, milestone FROM trading.crossings WHERE position_id = %s",
        mano.position,
    )
    check("PR12", row == (since, end, milestone), f"{row}, and its minute ends in {end}")


def test_within_the_minute_of_its_candle_an_excess_is_not_proved(mano: Mano) -> None:
    """Its deadline is over since the beginning of the minute, and not since its end."""
    now = mano.now()
    minute = now.replace(second=0, microsecond=0)
    if now - minute < mano.plazo - 7 * SEC:
        minute -= timedelta(minutes=1)  # it ended less than a deadline ago
    else:  # the one that goes on
        after(minute + mano.plazo + SEC)
    seen = f"vela:{minute:%Y%m%dT%H%M%S%fZ}"
    with mano.step(minute, observation=seen) as batch:
        check("PR12", mano.record(batch) == 0, "it may have been at the end of its minute")
    mano.confirm(batch, mano.now())
    told = [what["motivo"] for _, what in alerts(mano.conn, mano.paper)]
    check("PR12", told == ["recorrido_indeterminado"], f"{told}")


def test_what_is_measured_is_not_rewritten(mano: Mano, connect: Connect) -> None:
    with mano.step(mano.now()) as batch:
        mano.record(batch)
    mano.confirm(batch, None)
    for table in ("crossings", "step_times", "step_confirmations"):
        for sql in (f"UPDATE trading.{table} SET run_id = run_id", f"DELETE FROM trading.{table}",
                    f"TRUNCATE trading.{table} CASCADE"):  # fmt: skip
            sql = (
                sql.replace("SET run_id = run_id", "SET name = name")
                if table == "crossings"
                else sql
            )
            refused("PR12", sql, lambda s=sql: undone(mano.conn, s))
    given = (mano.paper, mano.reservation, batch)
    for role in ("kbot_risk", "kbot_watchdog"):
        with connect(role) as conn:
            refused("PR12", f"{role} confirms", lambda c=conn: call(c, CONFIRM, *given, None))


# the process ------------------------------------------------------------------------------


def lives(turno: Turno, life: Operativa) -> list[tuple[Any, ...]]:
    """The steps of a life with its hours, and their confirmations."""
    return turno.desk.conn.execute(
        "SELECT t.batch_id, b.recorded_at, t.no_visto_at, t.visto_at, t.pide_at, t.toma_at,"
        " t.calculado_at, t.escrito_at, c.confirmado_at, c.kind, t.recibidos"
        " FROM trading.step_times t JOIN market.feed_batches b USING (batch_id)"
        " LEFT JOIN trading.step_confirmations c USING (reservation_id, batch_id)"
        " WHERE t.reservation_id = %s ORDER BY t.batch_id",
        (life.reservation,),
    ).fetchall()


def until(turno: Turno, life: Operativa, lots: int, **feed: Any) -> None:
    for _ in range(20):
        life.feed(**(feed or life.quiet))
        turno.bucle.ronda()
        if len(life.lots()) >= lots:
            return
    check("PR12", False, f"the life never has {lots} lots")


@pytest.mark.parametrize("how", ["stop", "target"])
def test_a_life_leaves_its_two_paths(turno: Turno, how: str) -> None:
    """Of its entry to its exit, with the loop: each step that books something with its hours in
    their order and measured, each crossing in its place, and what the tool says of them."""
    life, conn, paper = turno.nace(), turno.desk.conn, turno.desk.paper
    until(turno, life, 1)
    turno.ronda()
    price, book = ("94", ("94", "94.1")) if how == "stop" else ("111", ("110.9", "111"))
    until(turno, life, 2, price=price, mark="100", book=book)
    turno.ronda()
    check("PR12", not turno.averias.dichas, f"{turno.averias.dichas}")

    steps = lives(turno, life)
    check("PR12", len(steps) == (3 if how == "stop" else 2), f"the steps that count: {steps}")
    for batch, written, unseen, *hours, kind, _ in steps:
        rising = all(a < b for a, b in itertools.pairwise([written, *hours]))
        check("PR12", rising, f"{batch}, written in {written}: {hours}")
        if batch != steps[0][0]:  # that one may be of the first look of all
            check("PR12", unseen is not None and unseen <= hours[0], f"{batch}, unseen: {unseen}")
        check("PR12", kind == "medida", f"{batch}: {kind}")
        check("PR12", hours[-1] - hours[-2] < SEC, f"{batch}: confirmed late, {hours}")
    rows = conn.execute(
        "SELECT x.name, x.milestone, x.crossed_at, x.crossed_until, x.tau_exec_seconds,"
        " x.written_at FROM trading.crossings x WHERE x.position_id = %s ORDER BY x.written_at",
        (life.position,),
    ).fetchall()
    check("PR12", len(rows) == (2 if how == "stop" else 1), f"{rows}")
    check("PR12", [r[1] for r in rows] == ["orden", "asiento"][-len(rows) :], f"{rows}")
    check("PR12", len({r[2:5] for r in rows}) == 1, f"one crossing, and one instant: {rows}")
    check("PR12", [r[5] for r in rows] == [s[5] for s in steps[1:]], f"{rows}, {steps}")
    received = json.loads(steps[1][10])
    first = "SELECT min(recibido) FROM market.feed_trades WHERE symbol = %s AND price = %s"
    came = call(conn, first, life.symbol, price)
    want = {rows[0][0]: came.isoformat()}
    check("PR12", received == want, f"what was received: {received}, and not {want}")

    said = medir.medir(conn, paper, *SIEMPRE)
    real, model = said["operacion"], said["modelo"]
    for hito in ("orden", "asiento"):
        want = {"cumplimiento": sum(r[1] == hito for r in rows), "exceso": 0, "indeterminado": 0}
        check("PR12", real["resultados"][hito] == want, f"{hito}: {real['resultados']}")
    check("PR12", real["sin_tiempos"] == 0 and real["pasos"] == len(steps), f"{real}")
    took = real["tramos_s"]["recepcion"]
    lasted = (came - rows[0][2]).total_seconds()
    check("PR12", (took["n"], took["max"]) == (1, lasted), f"{took}, and it was {lasted}")
    check("PR12", real["cotas_s"]["publicacion"]["desde"]["n"] == len(rows), f"{real['cotas_s']}")
    check("PR12", model["salidas"] == model["conformes"] == len(rows) - 1, f"{model}")
    check("PR12", not alerts(conn, paper), f"{alerts(conn, paper)}")
    if how == "stop":
        for name in ("!", "~"):  # read before the first one, and after it
            last_attempt(conn, paper, life.position, name)


def last_attempt(conn: psycopg.Connection, paper: int, position: str, name: str) -> None:
    """F5E6B-06: its stop sells the rest in another attempt, 2 s later, of the same component: the
    two are known at once, and it acted in the last one, whichever is read first."""
    with conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL session_replication_role = replica")
        first, known = one(
            conn,
            "UPDATE trading.lots l SET known_at = known_at + interval '2 s' FROM trading.sim_orders"
            " o WHERE o.order_id = l.order_id AND o.class = 'stop' AND o.position_id = %s"
            " RETURNING l.economic_at, l.known_at",
            position,
        )
        conn.execute(
            "INSERT INTO trading.lots (order_id, trigger, paper_account_id, kind, economic_at,"
            " released_at, confirmation_us, known_at, quantity, lot, lot_sha256, request_sha256)"
            " SELECT l.order_id, %s || l.trigger, l.paper_account_id, l.kind, l.economic_at"
            " + interval '2 s', l.released_at + interval '2 s', l.confirmation_us, l.known_at,"
            " l.quantity, l.lot, l.lot_sha256, l.request_sha256 FROM trading.lots l"
            " JOIN trading.sim_orders o USING (order_id) WHERE o.class = 'stop'"
            " AND o.position_id = %s",
            (name, position),
        )
        (done,) = medir.leer(conn, paper, *SIEMPRE)[2]
        path = done.recorrido
        got = None if path is None else (path.t_x, path.t_con)
        check("PR12", got == (first + 2 * SEC, known), f"{name}: it acted in {got}, not {first}")


@pytest.mark.parametrize("where", ["entre_pasos", "cuenta", "calculo", "confirmacion"])
def test_a_delay_is_in_its_segment(
    turno: Turno, connect: Connect, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Before the step, waiting for the account, with it taken and in the COMMIT: the measure says
    which, and the path of the model is the same."""
    life, tareas = turno.nace(), turno.tareas
    until(turno, life, 1)
    turno.ronda()
    look, give, last = tareas.pendientes, capa_broker.dar, tareas._tiempos
    held: list[threading.Thread] = []

    def hold(taken: threading.Event) -> None:
        with connect("kbot_broker") as conn, locked(conn, turno.desk.paper, "broker"):
            taken.set()
            time.sleep(1.2)

    def before() -> Any:
        if where == "entre_pasos":
            time.sleep(1.1)
        elif where == "cuenta":
            for thread in held:
                thread.join()
            taken = threading.Event()
            held.append(threading.Thread(target=hold, args=(taken,)))
            held[-1].start()
            taken.wait(5)
        return look()

    def slow(*args: Any) -> Any:
        time.sleep(1.1)
        return give(*args)

    def ends(*args: Any) -> None:
        last(*args)
        time.sleep(1.1)

    monkeypatch.setattr(tareas, "pendientes", before)
    if where == "calculo":
        monkeypatch.setattr(capa_broker, "dar", slow)
    if where == "confirmacion":
        monkeypatch.setattr(tareas, "_tiempos", ends)
    until(turno, life, 2, price="94", mark="100", book=("94", "94.1"))
    for thread in held:
        thread.join()

    paths, _, exits = medir.leer(turno.desk.conn, turno.desk.paper, *SIEMPRE)
    check("PR12", [p.hito for p in paths] == ["orden", "asiento"], f"{paths}")
    for path in paths:
        step = path.paso
        assert step is not None and step.confirmado is not None
        spent = medir.tramos_del_paso(step) | {"confirmacion": step.confirmado - step.escrito}
        slowest = [name for name, value in spent.items() if value >= SEC]
        check("PR12", slowest == [where], f"the delay is in {slowest}: {spent}")
    model = medir.modelo(exits)
    check("PR12", model["conformes"] == model["salidas"] == 1, f"{model}")


def test_a_step_that_nobody_confirmed_is_bounded_by_the_next_session(
    turno: Turno, connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is committed, and its process dies without knowing it: the answer never comes."""

    def cut(*args: Any, **more: Any) -> Any:
        en_cuenta(*args, **more)
        raise psycopg.OperationalError("the answer of the COMMIT does not come")

    life = turno.nace()
    with monkeypatch.context() as broken:
        broken.setattr(tareas_broker, "en_cuenta", cut)
        for _ in range(20):
            life.feed(**life.quiet)
            lote = corte(turno.desk.conn, turno.desk.now())
            assert lote is not None
            with pytest.raises(psycopg.OperationalError):
                turno.tareas.paso(life.reservation, lote)
            if life.lots():
                break
    accepted("PR12", "its own look", turno.tareas.confirmar)
    ((batch, *_, kind, _),) = lives(turno, life)
    check("PR12", kind is None, f"it says that it is committed, and never knew it: {kind}")
    turno.sesion.conn.close()
    time.sleep(0.5)
    with abrir(lambda: connect("kbot_broker"), turno.desk.paper) as sesion:
        other = TareasBroker(sesion, turno.tareas.servicio, turno.tareas.latencia)
        was = turno.desk.now()
        accepted("PR12", "the look of the next one", other.confirmar)
        found = confirmed(turno.desk.conn, life.reservation, batch) or (None, None, was)
        check("PR12", found[:2] == ("acotada", sesion.run_id), f"{found}")
        check("PR12", was <= found[2], "with an hour that it did not read")
        accepted("PR12", "another look", other.confirmar)
        check("PR12", confirmed(turno.desk.conn, life.reservation, batch) == found, "twice")


def test_a_confirmation_that_fails_keeps_its_hour(
    turno: Turno, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step goes on, and the measure is of when it ended and not of when it could be kept."""
    life, real = turno.nace(), tareas_broker.CONFIRMAR
    monkeypatch.setattr(tareas_broker, "CONFIRMAR", "SELECT 1 / 0 WHERE %s <> %s OR %s OR %s")
    until(turno, life, 1)
    check("PR12", lives(turno, life)[0][9] is None, "it was kept")
    told = turno.averias.dichas
    check("PR12", len(told) == 1 and min(told).startswith("confirmar:"), f"{told}")
    monkeypatch.setattr(tareas_broker, "CONFIRMAR", real)
    time.sleep(1.1)
    turno.ronda()
    (row,) = lives(turno, life)
    check("PR12", row[9] == "medida" and row[8] - row[7] < SEC, f"{row}")


def test_a_step_whose_end_nobody_could_read_goes_on(
    turno: Turno, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hour of after its COMMIT fails: it is done all the same, and only bounded."""

    def blind(*args: Any, **more: Any) -> Any:
        done = en_cuenta(*args, **more)
        monkeypatch.setattr(tareas_broker, "AHORA", "SELECT 1 / 0")
        return done

    life, hour = turno.nace(), tareas_broker.AHORA
    monkeypatch.setattr(tareas_broker, "en_cuenta", blind)
    for _ in range(20):
        life.feed(**life.quiet)
        plan = turno.tareas.plan()
        assert plan is not None
        accepted("PR12", "its step", lambda x=plan: turno.tareas.paso(life.reservation, x.lote))
        monkeypatch.setattr(tareas_broker, "AHORA", hour)
        if life.lots():
            break
    accepted("PR12", "its confirmation", turno.tareas.confirmar)
    (row,) = lives(turno, life)
    check("PR12", row[9] == "acotada", f"{row}")


def test_since_when_a_batch_is_seen(turno: Turno) -> None:
    """Between the look that did not see it and the first one that does, whatever hour the batch
    says that it was written."""
    look, now = turno.tareas._mira, turno.desk.now
    turno.nace().feed()
    first = look()
    seen = turno.tareas.visto
    assert first is not None and seen is not None
    check("PR12", seen.lote == first.lote and seen.no_visto is None, f"the first look: {seen}")
    a = now()
    look()
    b = now()
    check("PR12", turno.tareas.visto is seen, "the same batch is seen for the first time twice")
    turno.alimenta()
    c = now()
    then = look()
    after = turno.tareas.visto
    assert then is not None and after is not None and after.no_visto is not None
    check("PR12", after.lote == then.lote > first.lote, f"{after}")
    check("PR12", a <= after.no_visto <= b and c <= after.visto <= now(), f"{after}, {a}, {b}, {c}")
    # one that was there already, but not yet for the clock, that had been set back
    turno.tareas.mirada = (after.lote + 1000, now())
    turno.alimenta()
    look()
    again = turno.tareas.visto
    assert again is not None
    check("PR12", again.lote > after.lote and again.no_visto is None, f"{again}")
