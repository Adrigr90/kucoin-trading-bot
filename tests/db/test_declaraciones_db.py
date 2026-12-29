"""What the owner declares of a life when a datum never came (02 §7.6.6; F5-E5c, part 3): a minute
of a gap without trades, and the rate of a T_k. What the base accepts, what each cut reads, how it
is settled, and whole lives that end with it. The rule, as "R19 | what failed", is of 02 §7.6.7."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.acreditados import creditos
from kbot.capa.alimento import DESCONEXIONES, PERDIDOS, Lectura, huecos
from kbot.capa.broker import Hecho
from kbot.capa.repeticion import series
from kbot.sim.marca import Acreditado
from kbot.sim.ventanas import MinutoLast
from tests.db.conftest import create_partitions
from tests.db.objeciones import contradicha
from tests.db.test_acreditados_db import ConHueco, L, lectura
from tests.db.test_alimento import after, batch_after, just_before, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    Desk,
    Settled,
    changed,
    future_metadata,
    future_symbol,
    moment,
    spot_metadata,
    spot_symbol,
    untouched,
)
from tests.db.test_broker_db import MINUTE, MODELO, SECOND, Mesa
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_broker_db import desk as desk
from tests.db.test_index_5_db import FUNDING, SinMark, next_minute, quiet
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_riesgo_db import locked
from tests.db.test_silencios_db import MIN, SEC, Mundo, ns
from tests.db.test_silencios_db import mundo as mundo

pytestmark = pytest.mark.db

DECLARE = "SELECT trading.declare_input(%s, %s)"
DIA = timedelta(days=1)
MICRO = timedelta(microseconds=1)


def written(
    conn: psycopg.Connection, kind: str, at: datetime, value: str | None, **who: Any
) -> Any:
    """A declaration, without waiting 24 h for it: its audit_id, and when it was recorded."""
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        return conn.execute(
            "INSERT INTO trading.declared_inputs (audit_id, paper_account_id, position_id, kind,"
            " moment, value, reason, request_sha256, recorded_by, recorded_at) VALUES (%s, %s, %s,"
            " %s, %s, %s, 'no llegó', repeat('0', 64), 'kbot_owner', clock_timestamp())"
            " RETURNING audit_id, recorded_at",
            (str(uuid.uuid4()), who.get("paper", 1), who["position"], kind, at, value),
        ).fetchone()


# what the base accepts ---------------------------------------------------------------------


class Vieja:
    """A life consumed three days ago, and what its owner declares."""

    def __init__(self, conn: psycopg.Connection, spot: bool = False) -> None:
        self.desk = desk = Desk(conn)
        self.symbol = spot_symbol() if spot else future_symbol()
        if spot:
            spot_metadata(desk, self.symbol, "0.01", "0.01", "1")
        else:
            future_metadata(desk, self.symbol)
        self.position = desk.position(self.symbol, 1)
        self.market = "SPOT" if spot else "FUTURES"
        self.since = self.rewrite(
            "UPDATE trading.consumptions c SET consumed_at = c.consumed_at - interval '3 days'"
            " FROM trading.risk_reservations r WHERE r.intent_id = c.intent_id"
            " AND r.position_id = %s RETURNING c.consumed_at",
            self.position,
        )
        days = [(self.since - k * DIA).date() for k in (1, -3)]
        create_partitions(conn, *days)

    def rewrite(self, sql: str, *args: Any) -> Any:
        with self.desk.conn.transaction():
            self.desk.conn.execute("SET LOCAL session_replication_role = replica")
            found = self.desk.conn.execute(sql, args)
            return found.fetchone()[0] if found.description else None  # type: ignore[index]

    def request(self, at: datetime, value: str | None = None, **changes: Any) -> dict[str, Any]:
        kind = "minuto_vacio" if value is None else "tasa"
        given = {"position_id": self.position, "kind": kind, "moment": moment(at), "value": value}
        return {"audit_id": str(uuid.uuid4()), "reason": "no llegó"} | given | changes

    def declare(self, request: dict[str, Any], paper: int | None = None) -> dict[str, Any]:
        account = paper or self.desk.paper
        with locked(self.desk.conn, account, "propietario"):
            return dict(call(self.desk.conn, DECLARE, account, Jsonb(request)))

    def deny(self, what: str, why: str, at: datetime, *value: str, **changes: Any) -> None:
        data = self.request(at, *value, **changes)
        before = self.kept()
        untouched(self.desk, "R19", what, lambda: self.declare(data), why)
        check("R19", self.kept() == before, f"{what}: something was left")

    def kept(self) -> list[tuple[Any, ...]]:
        return self.desk.conn.execute(
            "SELECT kind, moment, value::text, reason, recorded_by, recorded_at"
            " FROM trading.declared_inputs WHERE position_id = %s ORDER BY recorded_at",
            (self.position,),
        ).fetchall()

    def candle(self, minute: datetime, recorded: datetime, volume: int = 0) -> None:
        self.desk.conn.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES (%s, %s, 'trade', %s, 'S2', 0, 0, 0, 0)",
            (self.market, self.symbol, minute),
        )
        self.desk.conn.execute(
            "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low, close,"
            " volume, turnover, ws_volume, ws_turnover, flow_channel, flow_state, state, evidence,"
            " samples, recorded_at) VALUES ('last', %s, %s, %s, 100, 100, 100, 100, %s, %s, NULL,"
            " NULL, 'trade', 'S2', 'cerrada_rest', 'vela_rest_suficiente', NULL, %s)",
            (self.market, self.symbol, minute, volume, 100 * volume, recorded),
        )

    def credit(self, minute: datetime, recorded: datetime) -> None:
        self.rewrite(
            "INSERT INTO market.quiet_minutes (market, symbol, minute, received_at,"
            " before_sequence, before_time, after_sequence, after_time, interpreter, batch_id,"
            " recorded_at) VALUES (%s, %s, %s, %s, '1', 0, '2', 70000000000, 'x',"
            " (SELECT max(batch_id) FROM market.feed_batches), %s)",
            *(self.market, self.symbol, minute, minute, recorded),
        )


@pytest.fixture
def vieja(admin: psycopg.Connection, feed_partitions: None) -> Vieja:
    life = Vieja(admin)
    life.desk.batch()
    return life


def whole(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def test_a_minute_that_never_came(vieja: Vieja) -> None:
    """24 h after its end, that instant out; whole; and from a day before the life."""
    desk, last = vieja.desk, whole(vieja.desk.now()) - DIA
    if desk.now().second >= 55:
        after(last + DIA + MIN)
        last += MIN
    vieja.deny("one of its last 24 h", "en_plazo", last)
    vieja.deny("one that is not whole", "dato_ajeno", last - MIN - SEC)
    first = whole(vieja.since - DIA) + MIN
    vieja.deny("one of long before the life", "dato_ajeno", first - MIN)
    vieja.deny("another thing", "dato_ajeno", first, kind="mark")
    vieja.deny("one with a value", "declared_inputs", first, "0", kind="minuto_vacio")
    vieja.deny("one without a reason", "declared_inputs", first, reason="")
    for minute in (last - MIN, first):
        before = desk.now()
        data = vieja.request(minute)
        said = accepted("R19", f"{minute}", lambda data=data: vieja.declare(data))
        row = vieja.kept()[-1]
        want = ("minuto_vacio", minute, None, "no llegó", "postgres")
        check("R19", row[:5] == want and before <= row[5] <= desk.now(), f"it is {row}")
        view = {k: data[k] for k in ("audit_id", "position_id", "kind", "value")}
        found = {k: said[k] for k in view}
        check("R19", found == view, f"its answer is {said}")
        when = datetime.fromisoformat(said["recorded_at"])
        check("R19", when == row[5], f"it says {when}, and it is {row[5]}")
        vieja.deny("the same one again", "ya_declarado", minute)


def test_a_minute_that_did_come(vieja: Vieja) -> None:
    """Its candle or its credit, in time; or a trade of it, whenever it was known. A flat candle
    or a list that came later resolve nothing."""
    start = whole(vieja.desk.now()) - 2 * DIA
    in_time, late, traded, listed, late_list = (start + k * MIN for k in range(5))
    end = MIN + DIA
    vieja.candle(in_time, in_time + end)
    vieja.candle(late, late + end + MICRO)
    vieja.candle(traded, traded + end + MICRO, volume=1)
    vieja.credit(listed, listed + end)
    vieja.credit(late_list, late_list + end + MICRO)
    for minute in (in_time, traded, listed):
        vieja.deny(f"minute {minute}", "dato_conocido", minute)
    for minute in (late, late_list):
        accepted("R19", f"{minute}", lambda minute=minute: vieja.declare(vieja.request(minute)))
    check("R19", [r[1] for r in vieja.kept()] == [late, late_list], f"{vieja.kept()}")


def test_a_rate_that_never_came(vieja: Vieja) -> None:
    """Of a T_k of its calendar, 24 h after it, with a value that a rate can have."""
    desk, hour = vieja.desk, vieja.since.replace(minute=0, second=0, microsecond=0)
    first = hour + timedelta(hours=8)
    vieja.deny("without a calendar", "calendario_desconocido", first, "0.0001")
    desk.announce(vieja.symbol, first, vieja.since - MIN)
    known, second_ = first + timedelta(hours=8), first + timedelta(hours=16)
    vieja.deny("one that is no T_k", "dato_ajeno", first + MIN, "0.0001")
    vieja.deny("one of before the life", "dato_ajeno", first - timedelta(hours=8), "0.0001")
    for value in ("1", "-1", "NaN", "Infinity"):
        vieja.deny(f"the rate {value}", "declared_inputs", first, value)
    vieja.deny("no rate", "declared_inputs", first, kind="tasa")
    Settled(desk, vieja.symbol, at=known, announced=False).write_rate()
    vieja.deny("one that came", "dato_conocido", known, "0.0001")
    # the consumption left another announcement, of ten minutes before it, that ends this one
    ended = desk.now() - 10 * MIN
    late = max(t for k in range(12) if (t := first + k * timedelta(hours=8)) <= ended)
    vieja.deny("one of its last 24 h", "en_plazo", late, "0.0001")
    for at, value, same in ((first, "-0.0003", "-0.00030"), (second_, "0", "0.0")):
        data = vieja.request(at, value)
        said = accepted("R19", value, lambda d=data: vieja.declare(d))
        again = data | {"value": same}  # the same number, and not the same petition
        refused("R19", f"again with {same}", lambda d=again: vieja.declare(d), True)
        check("R19", vieja.declare(data) == said, "the same petition has another answer")
        check("R19", said["value"] == value, f"its answer is {said}")
        check("R19", vieja.kept()[-1][:3] == ("tasa", at, value), f"{vieja.kept()}")
        vieja.deny("the same one, with another value", "ya_declarado", at, "0.0002")


def test_a_contract_has_rates_and_spot_does_not(admin: psycopg.Connection) -> None:
    life = Vieja(admin, spot=True)
    life.desk.batch()
    at = whole(life.since) + MIN
    life.deny("a rate in Spot", "dato_ajeno", at, "0.0001")
    accepted("R19", "a minute in Spot", lambda: life.declare(life.request(at)))


def test_it_is_declared_once(vieja: Vieja) -> None:
    """The same petition gives back what was done, and with another content it is a conflict."""
    at = whole(vieja.since) + MIN
    data = vieja.request(at)
    said = vieja.declare(data)
    check("R19", vieja.declare(data) == said, "the same petition has another answer")
    others = {
        "position_id": "otra", "kind": "tasa", "moment": moment(at + MIN), "value": "0.1",
        "reason": "otra cosa",
    }  # fmt: skip
    for field, value in others.items():
        again = changed(data, field, value)
        refused("R19", f"with another {field}", lambda again=again: vieja.declare(again), True)
    # nor with another document that says the same: it is compared whole
    same = {"moment": f"{data['moment'][:10]} {data['moment'][11:]}", "nota": "de más"}
    for field, value in same.items():
        again = data | {field: value}
        refused("R19", f"the same, with {field}", lambda again=again: vieja.declare(again), True)
    turned = dict(reversed(data.items()))
    check("R19", vieja.declare(turned) == said, "the order of its keys counts")
    other = Desk(vieja.desk.conn)
    refused("R19", "of another account", lambda: vieja.declare(data, other.paper), True)
    check("R19", len(vieja.kept()) == 1, f"{vieja.kept()}")


def test_what_was_declared_never_changes(vieja: Vieja) -> None:
    conn = vieja.desk.conn
    audit = vieja.declare(vieja.request(whole(vieja.since) + MIN))["audit_id"]
    for what, sql in (
        ("UPDATE", f"UPDATE trading.declared_inputs SET reason = 'x' WHERE audit_id = '{audit}'"),
        ("DELETE", f"DELETE FROM trading.declared_inputs WHERE audit_id = '{audit}'"),
        ("TRUNCATE", "TRUNCATE trading.declared_inputs CASCADE"),
    ):

        def run(sql: str = sql) -> None:
            with conn.transaction(force_rollback=True):
                conn.execute(sql)

        refused("R19", what, run, because="trading.declared_inputs: insert-only")


def test_only_of_a_life_that_goes_on(vieja: Vieja) -> None:
    at, conn = whole(vieja.since) + MIN, vieja.desk.conn
    vieja.deny("of a position that is not", "sin_vida", at, position_id="ninguna")
    other = Desk(conn)
    data = vieja.request(at)
    refused("R19", "of another account", lambda: vieja.declare(data, other.paper),
            because="sin_vida")  # fmt: skip
    for kind in ("broker", "riesgo"):
        with locked(conn, vieja.desk.paper, kind):
            run = lambda: call(conn, DECLARE, vieja.desk.paper, Jsonb(data))  # noqa: E731
            refused("R19", f"with the lock of {kind}", run, because="sin_bloqueo")
    vieja.rewrite(
        "INSERT INTO trading.life_releases (reservation_id, paper_account_id, position_id,"
        " interest_low, result_id, classification_seq, released_at) SELECT p.reservation_id,"
        " p.paper_account_id, p.position_id, p.interest_id, gen_random_uuid(), 1, now()"
        " FROM trading.paper_positions p WHERE p.position_id = %s",
        vieja.position,
    )
    vieja.deny("of one that was released", "sin_vida", at)


# what each cut reads -----------------------------------------------------------------------


def test_what_a_cut_reads_of_a_declared_minute(mundo: Mundo, connect: Connect) -> None:
    """Only the life of its position, and only in a gap: from its record, until a trade of the
    minute is known."""
    one, two, out = mundo.minute(4), mundo.minute(5), mundo.minute(8)
    a, r = one + 30 * SEC, two + 20 * SEC
    cuts = [mundo.batch()]
    said = {m: written(mundo.admin, "minuto_vacio", m, None, position=mundo.symbol)[1]
            for m in (one, two, out)}  # fmt: skip
    written(mundo.admin, "tasa", two, "0.0001", position=mundo.symbol)  # it is of no minute
    cuts.append(mundo.batch())
    mundo.sign("vela", two)
    cuts.append(mundo.batch())
    with connect("kbot_broker") as broker:

        def asked(k: int) -> ConHueco:
            return ConHueco(broker, cuts[k], mundo, a, a + 40 * SEC, r)

        def look(k: int, position: str | None = mundo.symbol) -> tuple[Any, Any]:
            (gap,) = huecos(asked(k), a - MICRO, L, position)
            return gap, series(asked(k), mundo.start, L, position).last

        gaps, minutes = zip(*(look(k) for k in range(3)), strict=True)
        check("R19", gaps[0].acreditados == () and one not in minutes[0], f"before: {gaps[0]}")
        want = tuple(Acreditado(m, said[m], declarado=True) for m in (one, two))
        check("R19", gaps[1].acreditados == want, f"what the gap has: {gaps[1]}")
        check("R19", gaps[1].resuelto(cuts[1].hasta, L), f"they do not resolve {gaps[1]}")
        found = {m: minutes[1].get(m) for m in (one, two)}
        states = {m: MinutoLast(None, None, declarado=said[m]) for m in (one, two)}
        check("R19", found == states, f"the state of the minutes: {found}")
        check("R19", out not in minutes[1], f"out of a gap: {minutes[1].get(out)}")
        came = dict(gaps[2].velas)[two]
        want = (want[0], Acreditado(two, said[two], came, declarado=True))
        check("R19", gaps[2].acreditados == want, f"with a trade: {gaps[2]}")
        check("R19", minutes[2][two].declarado is None, f"with a trade: {minutes[2][two]}")
        for who in ("otra", None):
            gap, last = look(1, who)
            check("R19", gap.acreditados == () and one not in last, f"for {who}: {gap}")
        given = creditos(lectura(broker, cuts[1], mundo), one, one, mundo.symbol)
        check("R19", given == (Acreditado(one, said[one], declarado=True),), f"of one: {given}")


# how it is settled -------------------------------------------------------------------------


class SinTasa:
    """A T_k of a position whose rate never came, with its mark."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.desk = desk = Desk(conn)
        self.symbol = future_symbol()
        future_metadata(desk, self.symbol)
        self.position = desk.position(self.symbol, 1)

    def comes(self) -> None:
        self.due = Settled(self.desk, self.symbol)
        self.mark_at = self.due.write_mark()

    def declare(
        self, value: str = "0.0002", position: str | None = None, at: datetime | None = None
    ) -> tuple[str, datetime]:
        at, who = at or self.due.at, position or self.position
        paper = self.desk.paper
        found: tuple[str, datetime] = written(
            self.desk.conn, "tasa", at, value, position=who, paper=paper
        )
        return found

    def request(self, batch: int, said: tuple[str, datetime], paid: str) -> dict[str, Any]:
        data = self.due.request(self.position, paid, said[1], self.mark_at)[0]
        data["rate"]["declared"] = said[0]
        data["evidence"] = self.desk.evidence(self.position, lote=batch)
        return data


PAID = "0.06024"  # 3 contracts, at 100.4 and with a rate of 0.0002


def test_a_declared_rate_is_settled_as_it_was_said(
    admin: psycopg.Connection, feed_partitions: None
) -> None:
    case = SinTasa(admin)
    case.comes()
    case.due.rate = "0.0002"
    desk, before = case.desk, case.desk.batch()[0]
    other = case.declare("0.0002", position="otra")
    said, later = case.declare(), case.declare(at=case.due.at + SECOND)
    cut = desk.batch()[0]

    def deny(data: dict[str, Any], what: str, why: str) -> None:
        untouched(desk, "R19", what, lambda: desk.send(FUNDING, data), why)

    good = case.request(cut, said, PAID)
    deny(case.request(before, said, PAID), "by a cut of before it", "is not declared so")
    deny(case.request(cut, other, PAID), "that of another position", "is not declared so")
    deny(case.request(cut, later, PAID), "that of another T_k", "is not declared so")
    deny(changed(good, "rate.declared", "nada"), "one that nobody declared", "is not declared so")
    deny(changed(good, "rate.value", "0.0003"), "with another value", "is not declared so")
    early = moment(said[1] - MICRO)
    deny(changed(good, "rate.available_at", early), "known before it", "is not declared so")
    deny(changed(good, "rate.declared", None), "as if it had come", "is not the recorded one")
    case.due.rate = "0.0009"
    case.due.write_rate()  # after the cut: the step does not know it
    case.due.rate = "0.0002"
    known = case.request(desk.batch()[0], said, PAID)
    deny(known, "with the true one known", "tasa_conocida")
    good = case.request(cut, said, PAID)
    accepted("R19", "the declared rate", lambda: desk.send(FUNDING, good))
    row = desk.conn.execute(
        "SELECT rate, declared, rate_available_at, supposed, amount FROM trading.funding_bookings"
        " WHERE position_id = %s",
        (case.position,),
    ).fetchall()
    check("R19", row == [(D("0.0002"), said[0], said[1], None, D(PAID))], f"{row}")


# whole lives -------------------------------------------------------------------------------


class Declarada(SinMark):
    """A life with a T_k in its next minute, whose mark comes and whose rate does not."""

    def step(self, *args: Any, **more: Any) -> Hecho:
        try:
            return super().step(*args, **more)
        except AssertionError as error:
            raise AssertionError(f"R19 | a step: {error}") from error

    def until(self, *args: Any, **more: Any) -> Hecho:
        try:
            return super().until(*args, **more)
        except AssertionError as error:
            raise AssertionError(f"R19 | {error}") from error

    def declares(self, value: str) -> str:
        who = {"position": self.position, "paper": self.desk.paper}
        found: str = written(self.desk.conn, "tasa", self.due, value, **who)[0]
        return found

    def declares_once(self, value: str) -> None:
        """If its own test has not done it yet."""
        sql = "SELECT count(*) FROM trading.declared_inputs WHERE position_id = %s"
        if call(self.desk.conn, sql, self.position) == 0:
            self.declares(value)

    def funded(self) -> list[tuple[Any, ...]]:
        return self.desk.conn.execute(
            "SELECT declared, rate, amount FROM trading.funding_bookings WHERE position_id = %s",
            (self.position,),
        ).fetchall()

    def ends(self) -> tuple[list[tuple[Any, ...]], Any]:
        self.minutes()
        self.slots()
        self.feed("112", "110")
        self.step()
        return [row[1:] for row in self.judged()], self.evidence("{final,supuestos}")


NEVER = [("cumple", "falla", "no_aplica", "cumple", "no_verificable")]


@pytest.fixture(scope="module")
def lives(connect: Connect, conectados: None) -> Iterator[dict[str, Declarada]]:
    """Lives of an account each, that all have their T_k at once."""
    with connect("postgres") as admin, connect("kbot_broker") as broker:
        names = ("fin", "0.0001", "0.0009", "antes", "nadie")
        made = {name: Declarada(Mesa(admin, broker), early=name == "fin") for name in names}
        first = made["fin"]
        at = next_minute(first.desk, 2)
        for life in made.values():
            life.desk.announce(life.symbol, at, at - MINUTE)
        quiet(at - 4 * SECOND, first)
        for life in made.values():
            life.comes(at)
            life.feed(mark="100", tau=at)
        yield made


def test_a_life_is_settled_with_the_declared_rate(
    lives: dict[str, Declarada], connect: Connect
) -> None:
    """It waits for it, books it with its declaration, and ends as ``no_verificable``."""
    life = lives["fin"]
    for _ in range(2):
        life.feed(**life.quiet)
        check("R19", life.step().grupos == 0, "booked without any rate")
    audit = life.declares("0.0002")
    life.until("the funding", **life.quiet)
    check("R19", life.funded() == [(audit, D("0.0002"), D("0.06"))], f"{life.funded()}")
    name = f"funding:{life.due:%Y%m%dT%H%M%S}000000Z"
    said = life.evidence("{grupo,declaradas}")
    check("R19", said == [[name, "0.0002"]], f"what it says of the funding: {said}")
    quiet(life.due + MINUTE + MODELO.delta, life)
    life.until("the target", price="111", mark="110")
    judged, rests = life.ends()
    check("R19", judged == NEVER, f"how it is judged: {judged}")
    recorded = call(
        life.desk.conn,
        "SELECT recorded_at FROM trading.declared_inputs WHERE audit_id = %s",
        audit,
    )
    want = {"supuesto": "tasa", "minuto": life.due.isoformat(), "valor": "0.0002"}
    want["registrada"] = rests[0]["registrada"] if rests else ""
    check("R19", rests == [want], f"its evidence says {rests}")
    check("R19", datetime.fromisoformat(want["registrada"]) >= recorded, "known before its record")
    check("R19", life.released(), "it goes on after its end")
    life.settled.rate = "0.0003"
    what = ("tasa", life.due, "funding_rates")
    contradicha(connect, life.desk.conn, life.position, what, life.settled.write_rate)


def test_the_true_rate_comes_after_the_declared_one(lives: dict[str, Declarada]) -> None:
    """What is booked stays, and only a worse result is corrected."""
    for value, corrected in (("0.0001", False), ("0.0009", True)):
        life = lives[value]
        audit = life.declares("0.0002")
        life.until("the funding", **life.quiet)
        life.settled.rate = value
        life.settled.write_rate()
        life.feed(**life.quiet)
        told = [(x.supuesto, x.valor) for x in life.step().desmentidos]
        check("R20", told == [("tasa", D(value))], f"with {value}, it is told {told}")
        booked = [(audit, D("0.0002"), D("0.06"))]
        check("R19", life.funded() == booked, f"with {value}: {life.funded()}")
        life.until("the target", price="111", mark="110")
        check("R19", life.evidence("{bloqueada}") is False, "blocked after its closing")
        fixes = call(
            life.desk.conn,
            "SELECT count(*) FROM ledger.events e JOIN trading.sim_result_events s USING"
            " (event_id) JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
            " AND e.kind = 'correccion'",
            life.position,
        )
        check("R19", fixes == corrected, f"with {value}: {fixes} corrections")


def test_what_was_declared_of_a_life_is_of_no_other(lives: dict[str, Declarada]) -> None:
    lives["fin"].declares_once("0.0002")
    life = lives["nadie"]
    for _ in range(2):
        life.feed(**life.quiet)
        check("R19", life.step().grupos == 0, "booked with the rate of another life")


def test_the_true_rate_is_used_if_the_cut_has_it(lives: dict[str, Declarada]) -> None:
    life = lives["antes"]
    life.declares("0.0002")
    life.settled.rate = "0.0003"
    life.settled.write_rate()
    life.until("the funding", **life.quiet)
    check("R19", life.funded() == [(None, D("0.0003"), D("0.09"))], f"{life.funded()}")


def test_a_life_goes_on_after_a_minute_that_never_came(
    desk: Mesa, monkeypatch: pytest.MonkeyPatch, connect: Connect
) -> None:
    """With a gap that waits for a minute, nothing of after it is processed until it is declared
    without trades; and its end is ``no_verificable``."""
    life = SinMark(desk, early=True)
    empty = whole(life.born) + MINUTE
    a, d = empty + 5 * SECOND, empty + 20 * SECOND
    real = Lectura.rows

    def rows(self: Lectura, sql: str, **more: Any) -> list[tuple[Any, ...]]:
        if self.par[1] == life.symbol and sql in (DESCONEXIONES, PERDIDOS):
            known = [(a, d, d + 10 * SECOND)] if self.given["hasta"] > d + 10 * SECOND else []
            return known if sql == DESCONEXIONES else []  # type: ignore[return-value]
        return real(self, sql, **more)

    monkeypatch.setattr(Lectura, "rows", rows)
    while desk.now() < empty + MINUTE - SECOND:
        life.feed(mark="100", book=("99.9", "100"))
        after(desk.now() + 3 * SECOND)
    after(empty + MINUTE + SECOND)
    for _ in range(2):
        life.feed("111", "110")
        check("R19", life.step().grupos == 0, "it went on without the minute")
    who = {"position": life.position, "paper": desk.paper}
    at = written(desk.conn, "minuto_vacio", empty, None, **who)[1]
    life.until("the target", price="111", mark="110")
    life.minutes(silent={empty})
    life.slots()
    life.feed("112", "110")
    life.step()
    judged = [row[1:] for row in life.judged()]
    check("R19", judged == NEVER, f"how it is judged: {judged}")
    rests = life.evidence("{final,supuestos}")
    want = {"supuesto": "minuto_vacio", "minuto": empty.isoformat(), "registrada": at.isoformat()}
    check("R19", rests == [want], f"its evidence says {rests}")
    check("R19", life.released(), "it goes on after its end")

    def comes() -> None:
        b = batch_after(desk.conn, desk.now())
        said = str(ns(empty + 30 * SECOND)), "1", "105", "1", "buy"
        b.trades = [(just_before(b), "FUTURES", life.symbol, *said)]
        write(desk.conn, b)

    what = ("minuto_vacio", empty, "feed_trades")
    contradicha(connect, desk.conn, life.position, what, comes)
