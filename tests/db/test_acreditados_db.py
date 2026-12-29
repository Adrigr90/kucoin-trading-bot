"""What a life reads of the minutes without trades and without a mark, in PostgreSQL (02 §7.6.4 and
§7.6.5; F5-E2d): the credit and the candle of the index, each from when it was recorded, in the gaps
of the channel, in the state of the minutes and in the evidence of its end. The rule, as "S48 | what
failed", is of 02 §7.6.7."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest

from kbot.capa.acreditados import acreditados
from kbot.capa.alimento import DESCONEXIONES, PERDIDOS, Corte, Lectura, huecos
from kbot.capa.recuento import estadisticas
from kbot.capa.repeticion import _velas, series
from kbot.sim.clasificador import Estado
from kbot.sim.marca import Acreditado, Hueco
from kbot.sim.resultado import Series
from kbot.sim.ventanas import MinutoLast, MinutoMark, VelaIndex
from tests.db.objeciones import contradicha, mira, objeciones
from tests.db.test_alimento import after
from tests.db.test_broker_db import MINUTE, SECOND, Mesa, Operativa
from tests.db.test_broker_db import desk as desk
from tests.db.test_resultados import call, check
from tests.db.test_silencios_db import MIN, SEC, Connect, Mundo
from tests.db.test_silencios_db import mundo as mundo

pytestmark = pytest.mark.db

L = 2 * SEC
DIA = timedelta(days=1)
MICRO = timedelta(microseconds=1)


def lectura(conn: psycopg.Connection, cut: Corte, mundo: Mundo) -> Lectura:
    return Lectura(conn, cut, ("FUTURES", mundo.symbol))


# the state of the minutes ------------------------------------------------------------------


def test_the_state_of_a_credited_minute(mundo: Mundo, connect: Connect) -> None:
    """None before its credit; the credit alone from it, also with a flat candle that comes later;
    and with a trade, what it would be without it. Each cut says always the same."""
    traded, flat = mundo.minute(4), mundo.minute(5)
    cuts = [mundo.batch()]
    mundo.record(mundo.proof(mundo.trades(30, 600), 4, 5))
    cuts.append(mundo.batch())
    mundo.sign("vela", traded)
    mundo.sign("vela", flat, real=False)
    cuts.append(mundo.batch())
    with connect("kbot_broker") as broker:

        def look(cut: Corte) -> Series:
            return series(lectura(broker, cut, mundo), mundo.start, L)

        given = acreditados(lectura(broker, cuts[1], mundo), traded, flat)
        check("S48", set(given) == {traded, flat}, f"credited: {given}")
        one, other = (MinutoLast(None, None, acreditado=given[m]) for m in (traded, flat))
        first, then, last = (look(cut).last for cut in cuts)
        check("S48", traded not in first and flat not in first, f"before the credit: {first}")
        found = then.get(traded), then.get(flat)
        check("S48", found == (one, other), f"from the credit: {found}")
        candle, still = last[traded], last[flat]
        check("S48", still == other, f"with a flat candle: {still}")
        found = candle.estado, candle.acreditado
        check("S48", found == ("cerrada_rest", None), f"with a trade: {candle}")
        again = [look(cut).last for cut in cuts]
        check("S48", again == [first, then, last], f"later it says another thing: {again}")


def quality(mundo: Mundo, minute: datetime, state: str) -> None:
    mundo.admin.execute(
        "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
        " flow_state, messages, anomalies, sequence_breaks, reconnections)"
        " VALUES ('FUTURES', %s, 'mark-price', %s, %s, 60, 0, 0, 0)",
        (mundo.symbol, minute, state),
    )


def own(conn: psycopg.Connection, symbol: str, serie: str, minute: datetime, **more: Any) -> None:
    """A candle of the mark or of the index, from 99 to 101, built from its flow or recovered."""
    flow = more.get("flow", True)
    conn.execute(
        "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low, close,"
        " state, evidence, samples, flow_channel, flow_state, recorded_at) VALUES (%s, 'FUTURES',"
        " %s, %s, 100, 101, 99, 100, 'cerrada_propia', %s, 60, %s, %s,"
        " coalesce(%s, clock_timestamp()))",
        (serie, symbol, minute, "construida_flujo" if flow else "reconstruida_classic",
         "mark-price" if flow else None, "S1" if flow else None, more.get("at")),
    )  # fmt: skip


def test_the_index_of_a_minute_without_its_mark(mundo: Mundo, connect: Connect) -> None:
    """With an S1 candle of the mark nothing else is looked at. Without it, the index from when it
    was recorded, whatever its flow; until then it waits."""
    sound, cut_off, unsampled, never = (mundo.minute(k) for k in range(4))
    for minute in (sound, unsampled):
        quality(mundo, minute, "S1")
    for minute in (cut_off, never):
        quality(mundo, minute, "S2")
    own(mundo.admin, mundo.symbol, "mark", sound)
    own(mundo.admin, mundo.symbol, "index", sound)
    before = mundo.batch()
    own(mundo.admin, mundo.symbol, "index", cut_off, flow=False)
    own(mundo.admin, mundo.symbol, "index", unsampled)
    later = mundo.batch()
    came = dict(
        mundo.admin.execute(
            "SELECT open_time, recorded_at FROM market.candles WHERE series = 'index'"
            " AND symbol = %s",
            (mundo.symbol,),
        ).fetchall()
    )
    waits = MinutoMark(False, None, True, None, True)
    good = MinutoMark(True, "S1", True, None, True)
    with connect("kbot_broker") as broker:
        for name in ("then", "again"):
            found = series(lectura(broker, before, mundo), mundo.start, L).mark
            want = {sound: good, cut_off: waits, unsampled: waits, never: waits}
            check("S49", found == want, f"{name}, without the index: {found}")
            found = series(lectura(broker, later, mundo), mundo.start, L).mark
            with_it = {
                m: MinutoMark(False, None, True, VelaIndex(D(99), D(101), came[m]))
                for m in (cut_off, unsampled)
            }
            check("S49", found == want | with_it, f"{name}, with it: {found}")


def test_the_index_is_waited_for_a_day(mundo: Mundo) -> None:
    """The same as the candle of a gap: to its last instant, and one that comes later is not
    used."""
    now = call(mundo.admin, "SELECT clock_timestamp()")
    first = now.replace(second=0, microsecond=0) + MIN - DIA - 2 * MIN
    minutes = [first + k * MIN for k in range(3)]
    end = first + MIN + DIA  # of the wait of the first one: it has already passed
    for minute in minutes:
        quality(mundo, minute, "S2")
    own(mundo.admin, mundo.symbol, "index", minutes[0], flow=False, at=end)
    own(mundo.admin, mundo.symbol, "index", minutes[1], flow=False, at=end + MIN + MICRO)
    lote = mundo.batch().lote
    limit = minutes[2] + MIN + DIA

    def at(hasta: datetime) -> list[MinutoMark]:
        found = series(lectura(mundo.admin, Corte(lote, hasta), mundo), first, L).mark
        return [found[m] for m in minutes]

    seen, late, open_ = at(limit)
    index = VelaIndex(D(99), D(101), end)
    check("S49", seen == MinutoMark(False, None, True, index), f"in its last instant: {seen}")
    check("S49", late == MinutoMark(False, None, True), f"a microsecond later: {late}")
    check("S49", open_ == MinutoMark(False, None, True, None, True), f"still in time: {open_}")
    over = at(limit + MICRO)[2]
    check("S49", over == MinutoMark(False, None, True), f"when its time is over: {over}")


# the gaps ----------------------------------------------------------------------------------


class ConHueco(Lectura):
    """What the base says of an instrument, with one gap in its channel. It is not written: the
    channel is of the whole market, and the other tests of the base would live with it."""

    def __init__(
        self, conn: psycopg.Connection, cut: Corte, mundo: Mundo, *gap: datetime | None
    ) -> None:
        super().__init__(conn, cut, ("FUTURES", mundo.symbol))
        self.gap = gap

    def rows(self, sql: str, **more: Any) -> list[tuple[Any, ...]]:
        if sql in (DESCONEXIONES, PERDIDOS):
            return [self.gap] if sql == DESCONEXIONES else []
        return super().rows(sql, **more)


def test_a_gap_with_the_credits_of_its_minutes(mundo: Mundo, connect: Connect) -> None:
    """Of its minutes and no other, each with the first trade known; and what was known of it at an
    earlier cut is what that cut says."""
    a, r = mundo.minute(4) + 30 * SEC, mundo.minute(6) + 20 * SEC
    cuts = [mundo.batch()]
    mundo.record(mundo.proof(mundo.trades(30, 600), 3, 4, 5, 6, 7))
    cuts.append(mundo.batch())
    mundo.sign("vela", mundo.minute(5))
    denied = mundo.batch()
    with connect("kbot_broker") as broker:

        def gap(cut: Corte) -> Hueco:
            asked = ConHueco(broker, cut, mundo, a, a + 40 * SEC, r)
            (found,) = huecos(asked, a - MICRO, L)
            return found

        empty, whole = (gap(cut) for cut in cuts)
        check("S48", empty.acreditados == (), f"before its credits: {empty}")
        given = acreditados(lectura(broker, cuts[1], mundo), mundo.minute(4), mundo.minute(6))
        want = tuple(Acreditado(m, at) for m, at in given.items())
        check("S48", len(want) == 3 and whole.acreditados == want, f"{whole}")
        check("S48", whole.resuelto(cuts[1].hasta, L), f"its three minutes do not resolve {whole}")
        last = gap(denied)
        came = dict(last.velas)[mundo.minute(5)]
        want = (want[0], Acreditado(want[1].minuto, want[1].desde, came), want[2])
        check("S48", last.acreditados == want, f"with a trade: {last}")
        for cut, then in zip(cuts, (empty, whole), strict=True):
            now = last.conocido(cut.hasta)
            check("S48", now == then, f"at {cut}, it was {then}, and later it says {now}")


def test_the_candles_of_a_gap(mundo: Mundo) -> None:
    """Not before the gap was known, though it was written before (§7.3.6). And one that comes to a
    minute that was credited is a flat one: it says nothing that its credit had not said."""
    early, flat, before = (mundo.minute(k) for k in (4, 5, 6))
    mundo.sign("vela", early)
    mundo.record(mundo.proof(mundo.trades(30, 600), 5))
    d = call(mundo.admin, "SELECT clock_timestamp()")
    mundo.sign("vela", flat, real=False)
    mundo.sign("vela", before, real=False)  # before the credit of its minute
    mundo.record(mundo.proof(mundo.trades(30, 600), 6))
    r = call(mundo.admin, "SELECT clock_timestamp()")
    asked = ConHueco(mundo.admin, mundo.batch(), mundo, early + 30 * SEC, d, r)
    (gap,) = huecos(asked, early, L)
    came = dict(gap.velas)
    check("S48", set(came) == {early, flat, before}, f"the candles of the gap: {came}")
    check("S48", came[early] < d < came[before], f"the gap was known at {d}: {came}")
    found = {v.minuto: (v.disponible_en, v.t_lib) for v in _velas(asked, (gap,))}
    want = {early: (came[early], d), before: (came[before], came[before])}
    check("S48", found == want, f"what the engine sees: {found}, and it is {want}")
    again = {v.minuto: v.t_lib for v in _velas(asked, (gap, replace(gap, d=r)))}
    check("S48", again == {m: at for m, (_, at) in want.items()}, f"of two gaps: {again}")


# a whole life ------------------------------------------------------------------------------


def ends(life: Operativa) -> tuple[list[tuple[Any, ...]], Any]:
    """A step with a new batch: how its result was judged, and what it rests on."""
    life.feed("112", "110")
    life.step()
    evidence = life.desk.conn.execute(
        "SELECT e.evidence::jsonb -> 'final' -> 'supuestos' FROM trading.sim_evidence e"
        " JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
        " ORDER BY e.revision DESC LIMIT 1",
        (life.position,),
    ).fetchone()
    return [row[1:] for row in life.judged()], evidence and evidence[0]


def test_a_life_ends_with_what_it_rests_on(desk: Mesa, connect: Connect) -> None:
    """A minute without trades and another one without its mark, both in its windows: it waits for
    the credit and for the index, it fulfils with them, and its evidence names the two."""
    life = Operativa(desk, early=True)
    life.enter()
    quiet = life.born.replace(second=0, microsecond=0) + MINUTE
    while desk.now() < quiet + MINUTE - SECOND:  # nothing is traded in it, and the rest goes on
        life.feed(mark="100", book=("99.9", "100"))
        after(desk.now() + 3 * SECOND)
    after(quiet + MINUTE + SECOND)
    life.until("the target", price="111", mark="110")
    life.minutes(silent={quiet}, unmarked={quiet + MINUTE})
    life.slots()
    check("S48", ends(life) == ([], None), "it ends without knowing what was traded")

    with connect("kbot_ingest") as ingest:
        world = Mundo(desk.conn, ingest, life.symbol, quiet - MINUTE, 0)
        world.record(world.proof(world.trades(30, 121), 1))
    check("S48", ends(life) == ([], None), "it ends without the index of its minute")
    credit, index = quiet, quiet + MINUTE
    own(desk.conn, life.symbol, "index", index, flow=False)
    judged, rests = ends(life)
    want = [("cumple", "cumple", "no_aplica", "cumple", "final_modelo")]
    check("S48", judged == want, f"with the two: {judged}")
    when = [
        call(desk.conn, f"SELECT recorded_at FROM market.{table} = %s AND symbol = %s", m,
             life.symbol).isoformat()
        for table, m in (("quiet_minutes WHERE minute", credit),
                         ("candles WHERE series = 'index' AND open_time", index))
    ]  # fmt: skip
    said = [
        {"supuesto": "lista_sin_saltos", "minuto": credit.isoformat(), "registrada": when[0]},
        {
            **{"supuesto": "index_25", "minuto": index.isoformat(), "registrada": when[1]},
            **{"vela": ["99", "101"], "intervalo": ["74.25", "126.25"]},
        },
    ]
    check("S49", rests == said, f"its evidence says {rests}, and it is {said}")
    check("S48", life.released(), "it goes on after its end")
    counted = list(estadisticas(desk.conn, desk.paper).values())
    check("R20", counted == [Estado.FINAL_MODELO], f"it counts as {counted}")

    def comes() -> None:
        desk.conn.execute(
            "INSERT INTO market.trading_seen_late (market, symbol, minute_start, received_at)"
            " VALUES ('FUTURES', %s, %s, now())",
            (life.symbol, credit),
        )

    what = ("lista_sin_saltos", credit, "trading_seen_late")
    contradicha(connect, desk.conn, life.position, what, comes)
    counted = list(estadisticas(desk.conn, desk.paper).values())
    check("R20", counted == [Estado.NO_VERIFICABLE], f"with its objection, it counts as {counted}")
    life.feed(mark="1000", tau=index)  # and the mark of the other one, out of its interval
    mira(connect)
    found = [row[0] for row in objeciones(desk.conn, life.position)]
    check("R20", found == ["index_25", "lista_sin_saltos"], f"there is {found}")
