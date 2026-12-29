"""What the owner decides of a result without a bound (02 §7.6.6), in the PostgreSQL of the CI:
rule R19.

The lives are those of the broker (``test_broker_db``), with their feed. What takes the bound away
is an operation that came with two prices: nothing says which one is true, and one of them crosses
the stop."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa import broker, caso
from kbot.capa.broker import Hecho
from kbot.capa.cierre import finales
from kbot.capa.cuenta import en_cuenta
from kbot.capa.foto import UNBOUNDED
from kbot.capa.libro import Seguidor
from kbot.capa.riesgo import canonico, huella
from kbot.sim import vivo
from kbot.sim.trabajo import SinTrabajo
from tests.db.test_alimento import accepted, after, refused
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import SECOND, locked
from tests.db.test_asiento_reglas_db import MINUTE
from tests.db.test_broker_db import MODELO, Mesa, Operativa, last_batch, said
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_index_5_db import SUPPOSED, SinMark, next_minute, quiet
from tests.db.test_resultados import call, check
from tests.db.test_tareas_broker_db import Turno
from tests.db.test_tareas_broker_db import turno as turno

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
ASK = "SELECT trading.ask_resolution(%s, %s)"
APPLY = "SELECT trading.apply_resolution(%s, %s, %s, %s)"
RELEASE = "SELECT trading.release_life(%s, %s)"
QUIET: dict[str, Any] = {"price": "111", "mark": "110", "book": ("109.9", "110")}


class Resuelta(Operativa):
    """A life that its owner may resolve."""

    def step(self, look: Any = None, lote: Any = None) -> Hecho:
        try:
            return super().step(look, lote)
        except AssertionError as error:
            if "resultado_pendiente" in str(error):
                raise AssertionError(f"R19 | it judges what has no bound: {error}") from error
            raise

    def closes(self) -> None:
        self.until("the target", price="111", mark="110")
        self.after_a_batch(**QUIET)

    @property
    def result(self) -> str:
        return str(
            call(
                self.desk.conn,
                "SELECT result_id FROM trading.sim_results WHERE position_id = %s",
                self.position,
            )
        )

    def ends(self) -> tuple[str | None, int | None]:
        """What the last step knows of its ends: what a tool shows."""
        row = self.desk.conn.execute(
            "SELECT worst_known::text, open_ends FROM trading.life_steps WHERE reservation_id = %s",
            (self.reservation,),
        ).fetchone()
        assert row is not None
        return row

    def petition(self, **changes: Any) -> dict[str, Any]:
        worst, open_ = self.ends()
        revision = said(self)[1][0]
        given = {"result_id": self.result, "revision": revision, "worst": worst, "open": open_}
        return {"audit_id": str(uuid.uuid4()), "reason": "lo acepto"} | given | changes

    def ask(self, request: dict[str, Any]) -> dict[str, Any]:
        with locked(self.desk.conn, self.desk.paper, "propietario"):
            return dict(call(self.desk.conn, ASK, self.desk.paper, Jsonb(request)))

    def asked(self, **changes: Any) -> str:
        view = accepted("R19", "a petition", lambda: self.ask(self.petition(**changes)))
        return str(view["audit_id"])

    def resolve(self, audit: str, conn: psycopg.Connection | None = None) -> str | None:
        """The step of the broker that a petition asks for."""

        def work(conn: psycopg.Connection, at: datetime) -> str | None:
            follower = Seguidor(self.desk.paper).al_dia(conn)
            return broker.resolver(conn, at, self.service, follower, audit)[2]

        try:
            return en_cuenta(conn or self.desk.broker, self.desk.paper, "broker", work)
        except psycopg.Error as error:
            raise AssertionError(f"R19 | the end of a petition is refused: {error}") from error

    def apply(self, audit: str, batch: int, state: str = "no_verificable") -> str | None:
        """What the base says to a broker that skips its own checks."""
        with locked(self.desk.broker, self.desk.paper, "broker"):
            given = (self.desk.paper, audit, batch, Jsonb({"state": state}))
            return call(self.desk.broker, APPLY, *given)

    def since(self) -> datetime | None:
        """Since when it may be released without a bound."""
        given = (self.desk.paper, self.reservation, MODELO)
        return caso.leer(self.desk.conn, *given).renunciada

    def blocked(self) -> bool:
        rows = self.desk.conn.execute(UNBOUNDED, {"cuenta": self.desk.paper}).fetchall()
        return (self.result,) in rows

    def ago(self, span: timedelta) -> None:
        """It closed that long before."""
        self.rewrite(
            "UPDATE trading.position_states SET recorded_at = recorded_at - %s"
            " WHERE position_id = %s AND status = 'cerrada'",
            *(span, self.position),
        )

    def rewrite(self, sql: str, *args: Any) -> None:
        with self.desk.conn.transaction():
            self.desk.conn.execute("SET LOCAL session_replication_role = replica")
            self.desk.conn.execute(sql, args)

    def written(self) -> tuple[Any, ...]:
        """All that a petition could move: the books, the evidence and how it is judged."""
        events = call(
            self.desk.conn,
            "SELECT count(*) FROM ledger.events WHERE paper_account_id = %s",
            self.desk.paper,
        )
        return events, said(self), self.judged(), self.released()


@pytest.fixture
def desk(admin: psycopg.Connection, connect: Connect) -> Iterator[Mesa]:
    with connect("kbot_broker") as conn:
        yield Mesa(admin, conn)


def unbounded(desk: Mesa, closed: bool = True) -> Resuelta:
    life = Resuelta(desk, early=True)
    life.enter()
    life.twice("94")
    life.step()
    if closed:
        life.closes()
    return life


def test_only_what_has_no_bound_can_be_given_up(desk: Mesa, connect: Connect) -> None:
    life = unbounded(desk, closed=False)
    check("R19", life.blocked(), "two prices of one operation, and there is a bound")

    def deny(what: str, why: str, **changes: Any) -> None:
        refused("R19", what, lambda: life.ask(life.petition(**changes)), because=why)

    deny("with the position open", "vida_abierta")
    life.closes()
    before = life.written()
    worst, open_ = life.ends()
    check("R19", (worst, open_) != (None, None), "its last step knows nothing of its ends")
    revision = before[1][1][0]
    deny("another revision", "otra_revision", revision=revision - 1)
    deny("one that is not yet", "otra_revision", revision=revision + 1)
    deny("another worst end", "otros_finales", worst="1000")
    deny("another number of ends", "otros_finales", open=(open_ or 0) + 1)
    deny("the result of nobody", "sin_vida", result_id=str(uuid.uuid4()))
    for name, change in UNFINISHED.items():
        with undone(desk.conn):
            desk.conn.execute(
                f"UPDATE trading.life_steps SET {change} WHERE reservation_id = %s",
                (life.reservation,),
            )
            deny(f"after a step {name}", "otros_finales")
    with undone(desk.conn):
        life.rewrite(
            "UPDATE trading.sim_evidence SET evidence = replace(evidence, %s, %s)"
            " WHERE result_id = %s",
            *('"sin_cota":true', '"sin_cota":false', life.result),
        )
        check("R19", said(life)[1][1]["sin_cota"] is False, "it still says that it has no bound")
        deny("one with a bound", "con_cota")
    deny("without a reason", "", reason="")
    other = Mesa(desk.conn, desk.broker)
    with locked(desk.conn, other.paper, "propietario"):
        refused(
            "R19",
            "the result of another account",
            lambda: call(desk.conn, ASK, other.paper, Jsonb(life.petition())),
            because="sin_vida",
        )
    for role in ("kbot_broker", "kbot_risk", "kbot_watchdog"):
        with connect(role) as service:
            refused(
                "R19",
                f"{role} asks",
                lambda conn=service: call(conn, ASK, desk.paper, Jsonb(life.petition())),
                because="permission denied",
            )

    request = life.petition()
    first = accepted("R19", "a petition", lambda: life.ask(request))
    check("R19", (first["worst"], first["open"]) == (worst, open_), f"what was shown: {first}")
    check("R19", first["outcome"] is None and life.blocked(), f"applied by asking: {first}")
    check("R19", accepted("R19", "again", lambda: life.ask(request)) == first, "another answer")
    others = {"reason": "otro", "revision": revision + 1, "open": 99}
    same = {"worst": f"{worst}0" if "." in worst else f"{worst}.0", "nota": "de más"}
    for field, value in (others | same).items():  # also one that says the same: compared whole
        refused(
            "R19",
            f"the same petition with another {field}",
            lambda f=field, v=value: life.ask(request | {f: v}),
            because="conflicto_idempotencia",
        )
    deny("while another one waits", "peticion_en_curso")
    with locked(desk.broker, other.paper, "broker"):
        given = (other.paper, request["audit_id"], last_batch(desk), Jsonb({}))
        refused(
            "R19",
            "the broker of another account",
            lambda: call(desk.broker, APPLY, *given),
            because="sin_peticion",
        )
    check("R19", life.written() == before, "a petition moved something")


def test_the_owner_gives_up_the_bound(desk: Mesa, connect: Connect) -> None:
    """From the block to the release: nothing is booked, and it is never more than
    ``no_verificable``."""
    life = unbounded(desk)
    life.minutes()
    life.slots()
    known = finales(life.after_a_batch(**QUIET).paso)
    check("R19", life.ends() == (str(known[0]), known[1]), f"{life.ends()}, and it is {known}")
    before = life.written()
    check("R19", not life.judged() and not life.released(), f"judged without a bound: {before}")
    refused(
        "R19",
        "its release by the broker alone",
        lambda: release(life),
        because="resultado_pendiente",
    )
    audit = life.asked()
    check("R19", life.resolve(audit) is None, "applied without a step of its own")
    life.feed(**QUIET)
    batch = last_batch(desk)
    with connect("kbot_broker") as again:  # as another process would, after a restart
        check("R19", life.resolve(audit, again) == "aplicada", "it is not applied")
        check("R19", life.resolve(audit, again) == "aplicada", "it has another end")
    events, evidence, judged, released = life.written()
    check("R19", (events, evidence) == before[:2], "giving up a bound booked something")
    want = [(evidence[1][0], "falla", "falla", "no_aplica", "falla", "no_verificable")]
    check("R19", judged == want, f"how it is judged: {judged}")
    kept = desk.conn.execute(
        "SELECT c.branch_res, c.retained_branch_res FROM trading.sim_classifications c"
        " WHERE c.result_id = %s",
        (life.result,),
    ).fetchall()
    res = Decimal(evidence[1][1]["retenido"])
    check("R19", kept == [(res, res)], f"what is kept is {kept}, and what is booked {res}")
    check("R19", not life.blocked() and not released, "the account is still blocked")
    view = life.ask(petition_of(life, audit))
    check("R19", (view["outcome"], view["batch"]) == ("aplicada", batch), f"its answer: {view}")
    stays(desk.conn, audit)
    refused("R19", "it twice", lambda: life.ask(life.petition()), because="ya_resuelta")
    once = accepted("R19", "it applied again", lambda: life.apply(audit, batch))
    check("R19", once == "aplicada", f"it has another end: {once}")

    following(life)
    check("R19", life.written()[1:] == (evidence, judged, False), "another step says more")
    life.ago(timedelta(hours=49) - MINUTE)
    check("R19", not following(life).liberada, "released before its 49 h")
    refused("R19", "before 49 h", lambda: release(life), because="resolucion_reciente")
    life.ago(MINUTE)
    with undone(desk.conn):
        life.rewrite("DELETE FROM trading.result_resolution_ends WHERE audit_id = %s", audit)
        refused("R19", "what nobody gave up", lambda: release(life), because="resultado_pendiente")
    check("R19", following(life).liberada and life.released(), "it is not released")
    check("R19", life.written()[:3] == (events, evidence, judged), "its release wrote more")
    refused("R19", "one released", lambda: life.ask(life.petition()), because="sin_vida")


class Supuesta(Resuelta, SinMark):
    """The same, with a T_k whose mark does not come in time."""


def test_the_worst_end_looks_at_the_money_of_each_line(desk: Mesa, connect: Connect) -> None:
    """F5E5C-02: the true mark of a funding that was supposed comes when the life has no bound. The
    two lines have the same events, and the one that is not booked ends worse."""
    life = Supuesta(desk, early=True)
    at = next_minute(desk, 2)
    desk.announce(life.symbol, at, at - MINUTE)
    quiet(at - 4 * SECOND, life)
    life.comes(at)
    life.settled.write_rate()
    life.candles()
    life.until("the funding", **life.quiet)
    life.twice("94")
    life.feed(mark="120", tau=life.due)
    life.closes()
    paso = life.after_a_batch(**QUIET).paso
    assert paso is not None
    worst = paso.retenido - Decimal("0.0003") * (Decimal("120") - Decimal("106.05"))
    check("R19", life.booked() == SUPPOSED and life.blocked(), f"what is booked: {life.booked()}")
    check("R19", finales(paso) == (worst, 0), f"{finales(paso)}, and not {worst}")
    check("R19", life.ends() == (str(worst), 0), f"what a tool shows: {life.ends()}")
    before = life.written()
    better = life.petition(worst=str(paso.retenido))
    refused("R19", "the one booked", lambda: life.ask(better), because="otros_finales")
    request = life.petition()
    view = accepted("R19", "a petition", lambda: life.ask(request))
    check("R19", Decimal(view["worst"]) == worst, f"what is kept of what was shown: {view}")
    life.feed(**QUIET)
    with connect("kbot_broker") as again:  # another process, that simulates it from the start
        done = life.resolve(request["audit_id"], again)
    check("R19", done == "aplicada", f"it is not applied: {done}")
    view = accepted("R19", "it again", lambda: life.ask(request))
    check("R19", Decimal(view["worst"]) == worst, f"its answer, applied: {view}")
    check("R19", life.written()[0] == before[0], "giving up a bound booked something")


def stays(conn: psycopg.Connection, audit: str) -> None:
    """What was asked, and its end, are never changed."""
    for table in ("trading.result_resolutions", "trading.result_resolution_ends"):
        for what, sql in (
            ("UPDATE", f"UPDATE {table} SET audit_id = '' WHERE audit_id = %s"),
            ("DELETE", f"DELETE FROM {table} WHERE audit_id = %s"),
            ("TRUNCATE", f"TRUNCATE {table} CASCADE"),
        ):

            def run(sql: str = sql) -> None:
                with undone(conn):
                    conn.execute(sql, (audit,) if "%s" in sql else None)

            refused("R19", f"{what} of {table}", run, because="insert-only")


def following(life: Resuelta) -> Hecho:
    """The step of another batch, in a life that was given up."""
    try:
        return life.after_a_batch(**QUIET)
    except AssertionError as error:
        raise AssertionError(f"R19 | another step: {error}") from error


def release(life: Resuelta) -> None:
    with locked(life.desk.conn, life.desk.paper, "broker"):
        call(life.desk.conn, RELEASE, life.desk.paper, life.reservation)


def petition_of(life: Resuelta, audit: str) -> dict[str, Any]:
    row = life.desk.conn.execute(
        "SELECT audit_id, result_id::text, revision, reason, worst_known::text, open_ends"
        " FROM trading.result_resolutions WHERE audit_id = %s",
        (audit,),
    ).fetchone()
    assert row is not None
    names = ("audit_id", "result_id", "revision", "reason", "worst", "open")
    return dict(zip(names, row, strict=True))


def test_it_is_worth_only_for_the_revision_that_was_shown(
    desk: Mesa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A life whose worlds do not fit: each attempt is another revision of its evidence. The one
    that comes before the petition is applied refuses it, and after it there are no more."""
    life = Resuelta(desk, early=True)
    life.enter()
    tried: list[datetime] = []

    def worlds(*args: Any) -> Any:
        tried.append(args[5])
        raise SinTrabajo("more than 5000 events played")

    monkeypatch.setattr(vivo, "mundos", worlds)
    life.closes()
    last = said(life)[1][1]["agotados"]
    audit = life.asked()
    after(datetime.fromisoformat(last["hasta"]) + 2 ** (last["veces"] - 1) * 10 * SECOND)
    life.feed(**QUIET)
    end = life.resolve(audit)
    check("R19", end == "rechazada", f"with another revision: {end}")
    check("R19", life.blocked() and not life.judged(), "what was rejected changed something")

    audit = life.asked()
    life.feed(**QUIET)
    check("R19", life.since() is None, "it may be released, and what was asked is rejected")
    check("R19", life.resolve(audit) == "aplicada", "the last revision is not resolved")
    check("R19", life.since() is not None, "it may never be released")
    when = said(life)[1][1]["agotados"]["hasta"]
    past = datetime.fromisoformat(when) - timedelta(hours=1)
    life.rewrite(  # its next attempt would be due
        "UPDATE trading.sim_evidence SET evidence = replace(evidence, %s, %s) WHERE result_id = %s",
        *(when, past.isoformat(), life.result),
    )
    known, count = said(life), len(tried)
    life.after_a_batch(**QUIET)
    check("R19", len(tried) == count and said(life) == known, "its worlds are tried again")
    check("R19", not life.blocked(), "it is blocked again by itself")

    # any other revision without a bound, and it blocks again
    text = said(life)[1][1]
    add(life, text | {"revision": text["revision"] + 1})
    check("R19", life.blocked(), "the resolution of another revision is still worth")
    check("R19", life.since() is None, "the resolution of another revision releases it")
    refused("R19", "its release", lambda: release(life), because="resultado_pendiente")
    following(life)
    check("R19", life.blocked(), "a step gives it up again by itself")
    life.asked()  # and the owner may give up this one too


def add(life: Resuelta, evidence: dict[str, Any]) -> None:
    text = canonico(evidence)
    given = (life.desk.paper, life.result, evidence["revision"], text, huella(text))
    with locked(life.desk.conn, life.desk.paper, "broker"):
        sql = "SELECT trading.add_evidence(%s, %s, %s, %s, %s, %s)"
        call(life.desk.conn, sql, *given, life.desk.now())


@contextmanager
def undone(conn: psycopg.Connection) -> Iterator[None]:
    with conn.transaction(force_rollback=True):
        yield


# What a last step may leave to do.
UNFINISHED = {
    "agotada": "exhausted = true",
    "asentado después": "settled = false",
    "sin simular": "open_ends = NULL",
}
CANDLE = (
    "open_time, recorded_at, series, open, high, low, close, state, evidence, samples,"
    " flow_channel, flow_state"
)
# What decides a life and is not in the batches: the columns of a row of its instrument and what
# they say, besides its minute and when it was recorded.
ROWS: dict[str, tuple[str, str]] = {
    "funding_rates": (
        "funding_time, recorded_at, kind, observed_at, rate",
        "'liquidado', date_trunc('minute', clock_timestamp(), 'UTC'), 0",
    ),
    "candles mark": (
        CANDLE,
        "'mark', 100, 100, 100, 100, 'cerrada_propia', 'construida_flujo', 60, 'mark-price', 'S1'",
    ),
    "candles index": (
        CANDLE,
        "'index', 100, 100, 100, 100, 'cerrada_propia', 'construida_flujo', 60, 'mark-price', 'S1'",
    ),
    "candles last": (
        f"{CANDLE}, volume, turnover",
        "'last', 100, 100, 100, 100, 'cerrada_rest', 'vela_rest_suficiente', NULL, 'trade', 'S2',"
        " 1, 100",
    ),
    "ws_candles": (
        "open_time, recorded_at, open, high, low, close, volume, turnover, published_at, traded,"
        " flow_channel",
        "100, 100, 100, 100, 1, 100, now(), true, 'trade'",
    ),
    "late_ws_candles": (
        "open_time, recorded_at, published_at, open, high, low, close, volume, turnover,"
        " received_at, latest, flow_channel, flow_state",
        "now(), 100, 100, 100, 100, 1, 100, now(), true, 'trade', 'S1'",
    ),
    "minute_status": (
        "minute_start, recorded_at, status, candle_state, flow_channel, flow_state, candle_series",
        "'datos', 'cerrada_cruzada', 'trade', 'S1', 'last'",
    ),
    "data_quality_minute": (
        "minute_start, recorded_at, channel, flow_state, messages, anomalies, sequence_breaks,"
        " reconnections",
        "'trade', 'S1', 1, 0, 0, 0",
    ),
    "trading_seen_late": (
        "minute_start, recorded_at, received_at, flow_channel, flow_state",
        "now(), 'trade', 'S1'",
    ),
    "feed_rest_checks": (
        "minute, conocido, candle_recorded_at, candle_open, candle_high, candle_low,"
        " candle_close, candle_volume, corte_vela, corte_cobertura, corte_sha256, trades,"
        " feed_volume, resultado, motivos",
        "now(), 1, 1, 1, 1, 0, 1, 1, repeat('0', 64), 0, 0, 'compatible', ''",
    ),
    "quiet_minutes": (
        "minute, recorded_at, received_at, before_sequence, before_time, after_sequence,"
        " after_time, interpreter, batch_id",
        "now(), '1', 0, '2', 60000000001, 'x', 1",
    ),
}


def test_it_waits_for_all_that_is_known(desk: Mesa, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cut is the last batch, read with the account taken, and nothing else recorded after it
    is left out. What comes after that reading is of later."""
    life = unbounded(desk)
    audit = life.asked()
    life.feed(**QUIET)
    batch = last_batch(desk)
    current = "SELECT trading.is_up_to_date(%s, %s, clock_timestamp())"
    now = (desk.conn, current, life.reservation)
    check("R19", call(*now, batch) is False, "before its step")
    life.step()
    check("R19", call(*now, batch) is True, "after it")
    check("R19", call(*now, batch - 1) is False, "with a cut that is not the last one")
    for table, (columns, values) in ROWS.items():
        with undone(desk.conn):
            desk.conn.execute("SET LOCAL session_replication_role = replica")
            desk.conn.execute(
                f"INSERT INTO market.{table.split()[0]} (market, symbol, {columns}) VALUES"
                " ('FUTURES', %s,"
                f" date_trunc('minute', clock_timestamp(), 'UTC'), clock_timestamp(), {values})",
                (life.symbol,),
            )
            check("R19", call(*now, batch) is False, f"it leaves out what came to {table}")
        check("R19", call(*now, batch) is True, f"after {table}")
    for who, counts in ((life.position, True), ("otra", False)):
        with undone(desk.conn):  # and what its owner declared, that is of no instrument
            desk.conn.execute("SET LOCAL session_replication_role = replica")
            desk.conn.execute(
                "INSERT INTO trading.declared_inputs (audit_id, paper_account_id, position_id,"
                " kind, moment, reason, request_sha256, recorded_by, recorded_at) VALUES"
                " (gen_random_uuid()::text, %s, %s, 'minuto_vacio', now(), 'x', repeat('0', 64),"
                " 'x', clock_timestamp())",
                (desk.paper, who),
            )
            check("R19", call(*now, batch) is not counts, f"with what was declared of {who}")
    for name, change in UNFINISHED.items():
        with undone(desk.conn):
            desk.conn.execute(
                f"UPDATE trading.life_steps SET {change} WHERE reservation_id = %s",
                (life.reservation,),
            )
            check("R19", call(*now, batch) is False, f"a step {name}")
    for before, counts in ((timedelta(hours=23), True), (timedelta(hours=25), False)):
        with undone(desk.conn):  # its candles are looked for up to 24 h before its entry
            desk.conn.execute("SET LOCAL session_replication_role = replica")
            desk.conn.execute(
                "INSERT INTO market.funding_rates (market, symbol, funding_time, recorded_at, kind,"
                " observed_at, rate) VALUES ('FUTURES', %s, %s, clock_timestamp(), 'liquidado',"
                " %s, 0)",
                (life.symbol, *[life.born - before] * 2),
            )
            check("R19", call(*now, batch) is not counts, f"what is of {before} before its entry")

    read = broker.corte

    def and_then_another(conn: psycopg.Connection, at: datetime) -> Any:
        found = read(conn, at)
        life.feed(**QUIET)
        return found

    refused(
        "R19",
        "as if it had been proved",
        lambda: life.apply(audit, batch, "verificable"),
        because="renuncia",
    )
    life.feed(**QUIET)
    check("R19", call(*now, batch) is False, "with a batch after its last step")
    end = accepted("R19", "without its step", lambda: life.apply(audit, batch))
    check("R19", end is None, f"without its step: {end}")
    batch = last_batch(desk)
    monkeypatch.setattr(broker, "corte", and_then_another)
    check("R19", life.resolve(audit) == "aplicada", "a batch of after the reading stops it")
    check("R19", last_batch(desk) > batch, "no batch came after it")
    ended = call(
        desk.conn, "SELECT batch_id FROM trading.result_resolution_ends WHERE audit_id = %s", audit
    )
    check("R19", ended == batch, f"applied at {ended}, and the last one was {batch}")


def test_a_petition_expires(desk: Mesa) -> None:
    life = unbounded(desk)
    before = life.written()
    request = life.petition()
    life.ask(request)
    life.rewrite(
        "UPDATE trading.result_resolutions SET asked_at = asked_at - interval '1 hour',"
        " expires_at = expires_at - interval '1 hour' WHERE audit_id = %s",
        request["audit_id"],
    )
    view = life.ask(request)
    check("R19", view["outcome"] == "caducada", f"with svc-broker stopped: {view}")
    another = life.asked()
    life.feed(**QUIET)
    check("R19", life.resolve(request["audit_id"]) == "caducada", "it is applied out of time")
    check("R19", life.written() == before and life.blocked(), "it changed something")
    check("R19", life.since() is None, "it may be released, and what was asked expired")
    refused("R19", "a third one", lambda: life.ask(life.petition()), because="peticion_en_curso")
    check("R19", life.resolve(another) == "aplicada", "the next one does not go on")


def test_svc_broker_gives_it_in_its_next_round(turno: Turno) -> None:
    """Before the steps of the round, and with a closed life that would have to wait its turn."""
    life = unbounded(turno.desk)
    audit = life.asked()
    late = life.petition()
    turno.bucle.ronda()  # without a new batch there is no step to give
    check("R19", life.ask(petition_of(life, audit))["outcome"] is None, "without a new batch")
    life.feed(**QUIET)
    turno.bucle.ronda()
    view = life.ask(petition_of(life, audit))
    check("R19", view["outcome"] == "aplicada" and not life.blocked(), f"{view}")
    check("R19", not turno.averias.dichas, f"{turno.averias.dichas}")
    check("R19", turno.tareas.peticiones() == [], "it is asked again")
    refused("R19", "another one", lambda: life.ask(late), because="ya_resuelta")
