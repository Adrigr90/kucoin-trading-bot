"""What a step asks the base for (02 §7.5.19) gives, to the byte, what the whole feed does: the
replay, the joint worlds and each live step (rule R17). The worlds are random and their rows are
those that the recorder would have written, with copies, late rows and times ahead of the clock;
over a market in memory, see ``tests/unit/capa/test_reducida.py``.

Each world is written and read in a transaction that never ends well, in a base without any other
batch: the proofs, the cuts and the batches are of the whole market, not of an instrument."""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.alimento import Corte
from kbot.capa.cierre import ranuras
from kbot.capa.mercado import EPOCA
from kbot.capa.reducida import apoyos
from kbot.capa.repeticion import Alimento, Pedido, leer
from kbot.sim import vivo as live
from kbot.sim.alternativas import mundos
from kbot.sim.libros import LibroRecibido, LibrosError
from kbot.sim.motor import Mercado, NivelStop, Plan, SalidaPlan, simular
from kbot.sim.posicion import Posicion
from kbot.sim.resultado import Series
from kbot.sim.tiempos import Tiempos
from tests.db.conftest import create_partitions
from tests.db.test_alimento import Batch, insert_rows, second
from tests.unit.capa.test_reducida import apretado, completa, con_testigos
from tests.unit.sim.azar import (
    MIN,
    PROBABLE,
    T0,
    TRABAJO,
    Q,
    S,
    casos,
    con_salida,
    con_todo,
    estados_de,
    libro,
)
from tests.unit.sim.test_index_5 import con_tardios

pytestmark = pytest.mark.db

D = Decimal
US = timedelta(microseconds=1)
SHARED = ("feed_proofs", "feed_disconnections", "feed_coverage", "feed_batches")
FEED = ("feed_trades", "feed_marks", "feed_books", "feed_proofs")


def nanos(moment: datetime) -> int:
    return (moment - EPOCA) // US * 1000


@contextmanager
def alone(conn: psycopg.Connection) -> Iterator[None]:
    """A transaction whose writes nobody sees, with the partitions of the day of the worlds and
    without the triggers nor the rows of the others."""
    with conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL session_replication_role = replica")
        create_partitions(conn, T0.date(), T0.date())
        conn.execute("SET ROLE kbot_owner")
        for table in FEED:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS market.{table}_p{T0:%Y%m%d} PARTITION OF"
                f" market.{table} FOR VALUES FROM ('{T0.date()} 00:00+00')"
                f" TO ('{T0.date() + timedelta(days=1)} 00:00+00')"
            )
        conn.execute("RESET ROLE")
        for table in SHARED:
            conn.execute(f"DELETE FROM market.{table}")
        yield


class Escrito:
    """A random world, as the rows of an instrument and of its interest."""

    repetidas = 0.15  # of its operations, those said again
    adelantadas = 0.05
    ajenas = 60  # as many more, that cross nothing

    def __init__(self, conn: psycopg.Connection, rng: random.Random, m: Mercado, spot: bool):
        self.conn, self.rng = conn, rng
        self.market = "SPOT" if spot else "FUTURES"
        self.symbol = "TEST-USDT" if spot else "TESTUSDTM"
        self.desde = T0 - rng.choice((0, 3, 10, 420)) * S
        row = conn.execute(
            "INSERT INTO market.feed_interest (market, symbol, reason, owner, kind)"
            " VALUES (%s, %s, 'reserva', 'r', 'alta') RETURNING interest_id",
            (self.market, self.symbol),
        ).fetchone()
        assert row is not None
        self.interes = int(row[0])
        b = Batch(T0 + timedelta(hours=1))
        b.marks = [] if spot else self.marks(m)
        b.books = self.books(m.libros)
        proofs = self.proofs(m)
        b.proofs = [(second(t), t, self.market) for t in proofs]
        cuts = {c.instante: c.disponible_en for c in m.desconexiones}
        cuts |= {h.a: h.d for c in m.canales for h in getattr(c, "huecos", ())}
        b.disconnections = [
            (self.market, start, known, "sin_pong") for start, known in cuts.items()
        ]
        b.coverage = [
            (self.market, self.symbol, "abierta", self.interes, self.desde, None, None, True)
        ]
        insert_rows(conn, 1, b)
        self.trades(m)
        self.candles(m)
        if not spot:
            self.funding(m)

    def trades(self, m: Mercado) -> None:
        rng = self.rng
        found = [(o.tau, o.precio, o.disponible_en) for o in m.operaciones]
        for _ in range(rng.randrange(0, self.ajenas)):
            tau = T0 + round(rng.uniform(-12, 330), 6) * S
            found.append((tau, D(rng.choice((99, 100, 101))), tau + rng.choice((0.1, 0.2, 3)) * S))
        rows: list[tuple[Any, ...]] = []
        known = {o.secuencia: o for o in m.operaciones}
        numbers = {tau: number for number, (tau, *_) in enumerate(sorted(found), 1)}
        for number, (tau, price, came) in enumerate(sorted(found), 1):
            if rng.random() < self.adelantadas:  # a clock that runs far ahead: ``adelantada``
                came = tau - rng.choice((299, 300, 301, 400)) * S
            time = nanos(tau) + rng.choice((0, 0, 1, 999))
            rows.append((came, time, number, price, 0))
            if (
                rng.random() < self.repetidas
            ):  # said again, perhaps with another price or nanosecond
                again = came + rng.choice((0, 1, 40)) * S
                other = price if rng.random() < 0.5 else price + rng.choice((-12, 12))
                later = rng.choice((0, 0, 0, 0, 1, 40, -40)) * S
                time = nanos(tau + later) + rng.choice((time - nanos(tau), 0, 1, 999, 1000))
                rows.append((again, time, number, other, int(again == came)))
        for v in m.variantes:  # the other versions of those of the world, as they came
            first = known[v.secuencia]
            if (v.tau, v.precio) != (first.tau, first.precio):
                rows.append((v.disponible_en, nanos(v.tau), numbers[first.tau], v.precio, 1))
        for came, time, number, price, place in rows:
            batch = 2 if rng.random() < 0.04 else 1  # a later one does not exist at the cut
            self.conn.execute(
                "INSERT INTO market.feed_trades (recibido, batch_id, market, symbol, kucoin_time,"
                " sequence, price, size, side, orden)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, '1', 'buy', %s)",
                (came, batch, self.market, self.symbol, str(time), str(number), str(price), place),
            )

    def marks(self, m: Mercado) -> list[tuple[Any, ...]]:
        """Those of the world, and those of a channel that says one each few seconds."""
        rng, rows = self.rng, {}
        for x in m.marks:
            rows[x.tau, x.t_lib] = x.valor
        every, hole = rng.choice((1, 1, 2, 5)), rng.uniform(20, 400)
        t = -13.0
        while t < 345:
            t += every
            if not hole < t < hole + 25:
                tau = T0 + t * S
                rows.setdefault((tau, tau + rng.choice((0.1, 0.1, 0.3, 4)) * S), D(100))
        return [
            (came, self.symbol, str(nanos(tau) // 1_000_000), str(value))
            for (tau, came), value in rows.items()
        ]

    def books(self, books: tuple[LibroRecibido, ...]) -> list[tuple[Any, ...]]:
        """As the recorder writes them: the last valid one of each second and all the others."""
        rows: dict[Any, tuple[Any, ...]] = {}
        self.niveles = {str(n): (b.libro.bids, b.libro.asks) for n, b in enumerate(books, 1)}
        for n, b in enumerate(books, 1):
            t = b.disponible_en
            head = (second(t), t, self.market, self.symbol, 50)
            if b.comprobado:
                sides = [
                    Jsonb([[str(x.price), str(x.qty)] for x in side])
                    for side in (b.libro.bids, b.libro.asks)
                ]
                rows[second(t)] = (*head, True, n, t, *sides, None)
            else:
                rows[t] = (*head, False, None, None, None, None, "secuencia_retrocede")
        return list({r[1]: r for r in rows.values()}.values())

    def proofs(self, m: Mercado) -> list[datetime]:
        cuts = [(c.instante, c.disponible_en) for c in m.desconexiones]
        cuts += [(h.a, h.r) for c in m.canales for h in getattr(c, "huecos", ())]
        out = {}
        for k in range(-15, 345):
            t = T0 + (k + self.rng.choice((0, 0.3, 0.9))) * S
            if not any(start < t < end for start, end in cuts):
                out[second(t)] = t
        out |= {second(end): end + US for _, end in cuts}  # known, and then connected
        return list(out.values())

    def candles(self, m: Mercado) -> None:
        for v in m.velas:
            self.conn.execute(
                "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
                " close, volume, turnover, state, evidence, flow_channel, flow_state, recorded_at)"
                " VALUES ('last', %s, %s, %s, 100, %s, %s, 100, 1, 100, 'cerrada_rest',"
                " 'vela_rest_suficiente', 'trade', 'S3', %s)",
                (self.market, self.symbol, v.minuto, v.alto, v.bajo, v.disponible_en),
            )

    def funding(self, m: Mercado) -> None:
        rates = {f.t_k: (f.tasa, f.t_lib) for f in m.funding}
        sql = (
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate, granularity_ms, recorded_at) VALUES ('FUTURES', %s, %s, %s, %s, %s, %s, %s)"
        )
        early = T0 - timedelta(hours=1)
        for t_k in m.tks or (T0 + timedelta(hours=7),):
            self.conn.execute(sql, (self.symbol, "previsto", t_k, early, 0, 28_800_000, early))
        for t_k, (rate, came) in rates.items():
            self.conn.execute(sql, (self.symbol, "liquidado", t_k, t_k, rate, None, came))

    def leer(
        self,
        caso: live.Caso,
        hasta: datetime,
        dudas: Any = None,
        libros: frozenset[str] = frozenset(),
    ) -> Alimento:
        """With ``dudas``, what a step asks for; without them, all of it."""
        asked = None if dudas is None else Pedido(caso, tuple(sorted(dudas)), libros=libros)
        par, t = (self.market, self.symbol), caso.tiempos
        return leer(self.conn, Corte(1, hasta), par, self.interes, t.L, t.V, asked)


World = tuple[Posicion, Plan, Mercado, Tiempos, bool, dict[datetime, Any]]


def world(rng: random.Random, dudas: float) -> World:
    spot = rng.random() < 0.2
    p, plan, m, tiempos = apretado(rng, con_todo(rng, spot))
    if rng.random() < 0.5:  # around the entry, that is after the beginning of its minute
        more = [
            libro(
                f"A{k}",
                D(rng.choice((98, 99))),
                D(50),
                rng.choice((-3, 0.6)) + rng.uniform(-0.6, 0.6),
                rng.random() < 0.7,
            )
            for k in range(rng.choice((1, 2)))
        ]
        m = replace(m, libros=tuple(sorted((*m.libros, *more), key=lambda b: b.disponible_en)))
    doubts = estados_de(rng, plan, m, p.direccion)[0] if rng.random() < dudas else {}
    return p, plan, m, tiempos, spot, doubts


def same(a: Any, b: Any, what: str) -> None:
    if repr(a) != repr(b):
        raise AssertionError(f"R17 | {what}: the reduced reading gives something else")


def test_a_look_near_a_gap_brings_all_that_the_table_asks(
    connect: Callable[..., psycopg.Connection],
) -> None:
    """The stop looks at the last operation of the minutes that a gap does not leave to their
    candle: without the engine, over the worlds that have a look there."""
    left, seed = casos(40), 500_000
    with connect("postgres") as conn, alone(conn):
        while left:
            seed += 1
            rng = random.Random(seed)
            p, plan, m, tiempos, spot, _ = world(rng, 0)
            gaps = [h for c in m.canales for h in getattr(c, "huecos", ())]
            if not any(h.a < n.desde < h.r + MIN for h in gaps for n in plan.stops):
                continue
            left -= 1
            hasta = T0 + round(rng.uniform(150, 345), 2) * S
            caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
            with conn.transaction(force_rollback=True):
                escrito = Escrito(conn, rng, m, spot)
                whole = escrito.leer(caso, hasta)
                try:
                    less = escrito.leer(caso, hasta, {})
                    completa(whole.mercado, less.mercado, p, plan, tiempos, hasta)
                except (AssertionError, psycopg.DataError) as error:
                    raise AssertionError(f"R17 | {seed}: {error}") from error


@pytest.mark.parametrize("parte", range(4))
def test_a_step_reads_what_gives_the_same(
    connect: Callable[..., psycopg.Connection], parte: int
) -> None:
    seen: Counter[str] = Counter()
    worlds = casos(10)
    with connect("postgres") as conn, alone(conn):
        for n in range(worlds):
            seed = 113_000 + 1000 * parte + n
            with conn.transaction(force_rollback=True):
                one(conn, random.Random(seed), seed, parte % 2, seen)
    enough = (
        seen["fuera"] > 10 * worlds
        and seen["salidas"] >= worlds
        and seen["libros"] > 0 < seen["corregidos"]
    )
    assert enough and (seen["mundos"] or not parte % 2), f"the worlds say little: {seen}"
    print(f"{seen}")


@pytest.mark.parametrize("parte", range(2))
def test_a_step_reads_all_that_says_that_the_target_was_crossed(
    connect: Callable[..., psycopg.Connection], parte: int
) -> None:
    """F5E5B-10: an exit is decided near the crossing of the target, that comes late or is of the
    candle of a gap; and what says that it happened came with two versions."""
    seen: Counter[str] = Counter()
    with connect("postgres") as conn, alone(conn):
        left, seed = casos(18), 118_000 + 10_000 * parte
        while left:
            seed += 1
            rng = random.Random(seed)
            p, plan, m, tiempos, spot, _ = world(rng, 0)
            plan, m = con_testigos(rng, plan, m, p.direccion)
            out = plan.salidas[0].t_d
            ats = [at for at in (out + 1 * S, out + 70 * S) if at < T0 + 345 * S]
            memory = mundos(p, plan, m, tiempos, Q, ats[-1], 24, b_trabajo=TRABAJO)
            if left % 3 and "what a decision knew" not in (memory.falta or ""):
                continue  # they are few: most of those that are compared have one in memory
            left -= 1
            caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
            with conn.transaction(force_rollback=True):
                compared(ConTestigos(conn, rng, m, spot), caso, ats, {}, str(seed), seen)
    assert seen["testigos"] > 1 and seen["fuera"] > 100, f"the worlds say little: {seen}"
    print(f"{seen}")


class ConTestigos(Escrito):
    """Only the world has operations with two versions, and few others say what they do."""

    repetidas, adelantadas, ajenas = 0.0, 0.0, 10


def one(
    conn: psycopg.Connection, rng: random.Random, seed: int, dudas: int, seen: Counter[str]
) -> None:
    p, plan, m, tiempos, spot, doubts = world(rng, dudas)
    end = T0 + round(rng.uniform(150, 345), 2) * S
    if doubts:
        plan = con_salida(plan, end - 30 * S)
    caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
    escrito = Escrito(conn, rng, m, spot)
    ats, at = [], plan.t_d + 1 * S
    while at < end:
        at = min(at + round(rng.uniform(15, 120), 3) * S, end)
        ats.append(at)
    compared(escrito, caso, ats, doubts, str(seed), seen)


class SinMarks(Escrito):
    """With T_k without their mark (02 §7.6.5): the channel says nothing of them, but perhaps
    later, and the index has the candles of the two minutes that touch each one."""

    def marks(self, m: Mercado) -> list[tuple[Any, ...]]:
        said = {(x.tau, x.t_lib) for x in m.marks}
        lost = {str(nanos(s.t_k) // 1_000_000): s.t_k for s in m.sin_mark}
        return [r for r in super().marks(m) if r[2] not in lost or (lost[r[2]], r[0]) in said]

    def candles(self, m: Mercado) -> None:
        super().candles(m)
        rows = {
            t: v for s in m.sin_mark for t, v in zip((s.t_k - MIN, s.t_k), s.velas, strict=True)
        }
        for minute, v in rows.items():
            self.conn.execute(
                "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
                " close, state, evidence, samples, recorded_at) VALUES ('index', %s, %s, %s, %s,"
                " %s, %s, %s, 'cerrada_propia', 'reconstruida_classic', 60, %s)",
                (self.market, self.symbol, minute, v.bajo, v.alto, v.bajo, v.alto, v.registrada),
            )


@pytest.mark.parametrize("parte", range(2))
def test_a_step_reads_what_the_index_says_around_a_funding(
    connect: Callable[..., psycopg.Connection], parte: int
) -> None:
    seen: Counter[str] = Counter()
    with connect("postgres") as conn, alone(conn):
        for n in range(casos(10)):
            rng = random.Random(f"{parte}-{n}")
            p, plan, m, tiempos = con_tardios(rng)
            caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
            ats = [T0 + round(t + rng.uniform(0, 40), 2) * S for t in (70, 130, 190, 250, 300)]
            with conn.transaction(force_rollback=True):
                last = compared(SinMarks(conn, rng, m, False), caso, ats, {}, f"{parte}-{n}", seen)
            seen["supuestos"] += any(a.supuestos for a in last.linea.asentados)
    assert seen["supuestos"] > 2 and seen["fuera"] > 100, f"the worlds say little: {seen}"
    print(f"{seen}")


def compared(
    escrito: Escrito,
    caso: live.Caso,
    ats: list[datetime],
    doubts: dict[datetime, Any],
    seed: str,
    seen: Counter[str],
) -> live.Paso:
    """The steps at those instants with each of the two readings, and the last of them."""
    p, plan, tiempos = caso.posicion, caso.plan, caso.tiempos
    escrito.conn.execute("SET LOCAL ROLE kbot_broker")
    states: tuple[Any, ...] = (None, None)
    for at in ats:
        known = {t: s for t, s in doubts.items() if t + 2 * MIN <= at}
        series = Series(known, {}) if known else None
        whole = escrito.leer(caso, at)
        try:
            state = states[1]
            named = apoyos(state.fijado, state.corregidos) if state is not None else frozenset()
            less = escrito.leer(caso, at, known, named)
        except (LibrosError, psycopg.DataError) as error:
            raise AssertionError(f"R17 | {seed} at {at}: {error}") from error
        feeds = whole, less
        seen["fuera"] += len(whole.mercado.operaciones) - len(less.mercado.operaciones)
        same(whole.marks, less.marks, f"{seed} at {at}, when its marks came")
        try:
            completa(whole.mercado, less.mercado, p, plan, tiempos, at, known)
        except AssertionError as error:
            raise AssertionError(f"R17 | {seed} at {at}: {error}") from error
        read = {b.libro.book_id: b.libro for b in less.mercado.libros if b.comprobado}
        same(
            {n: (b.bids, b.asks) for n, b in read.items()},
            {n: escrito.niveles[n] for n in read},
            f"{seed} at {at}, the levels of its books",
        )
        args = tiempos, Q, at, 24
        lines = [simular(p, plan, x.mercado, *args) for x in feeds]
        same(*lines, f"{seed} at {at}, the replay")
        steps = [
            live.iniciar(caso, x.mercado, at, series)
            if state is None
            else live.avanzar(state, caso, x.mercado, at, series)
            for x, state in zip(feeds, states, strict=True)
        ]
        same(*steps, f"{seed} at {at}, the step")
        try:
            slots = [ranuras(caso, x, paso) for x, paso in zip(feeds, steps, strict=True)]
        except StopIteration:
            lost = steps[0].libros - {b.libro.book_id for b in less.mercado.libros}
            raise AssertionError(f"R17 | {seed} at {at}: the books {lost} were not read") from None
        same(*(sorted((k, sorted(v)) for k, v in x.items()) for x in slots), f"{seed}, its books")
        states = steps[0].vivo, steps[1].vivo
        valid = [b.libro.book_id for b in whole.mercado.libros if b.comprobado]
        chosen = random.Random(f"{seed} {at}")  # apart, so that the worlds are the same
        if valid and chosen.random() < 0.6:
            # A correction moved it to a line that went out by that book, and that nobody says now
            moved = states[0].corregidos | {chosen.choice(valid)}
            states = tuple(replace(x, corregidos=moved) for x in states)
            seen["corregidos"] += 1
        seen["salidas"] += steps[0].linea.posicion.cerrada
        seen["versiones"] += "two versions" in (steps[0].mundos.falta or "")
        seen["testigos"] += "what a decision knew" in (steps[0].mundos.falta or "")
        seen["libros"] += len(slots[0]) > 1
        if known:
            worlds = [mundos(p, plan, x.mercado, *args, series, b_trabajo=TRABAJO) for x in feeds]
            same(*worlds, f"{seed} at {at}, the worlds")
            seen["mundos"] += len(worlds[0].mundos) > 1
    return steps[1]


# Fixed worlds: the rows, one by one ----------------------------------------------------------


class Fijo(Escrito):
    """The rows of an instrument, as they are given: of its operations, the second of their time
    and its nanoseconds of more, their sequence, their price, and the second of their reception
    with its place and, if it is not the first one, its batch; and of its books, the second of
    their reception, whether they are valid and their place. The entry acts at 1.2 s."""

    def __init__(
        self,
        conn: psycopg.Connection,
        operaciones: list[tuple[Any, ...]],
        libros: list[tuple[float, bool, int]],
    ) -> None:
        self.operaciones, self.recibidos = operaciones, libros
        super().__init__(conn, random.Random(0), Mercado(), False)

    def trades(self, m: Mercado) -> None:
        for t, ns, number, price, came, place, *batch in self.operaciones:
            time = str(nanos(T0 + t * S) + ns)
            self.conn.execute(
                "INSERT INTO market.feed_trades (recibido, batch_id, market, symbol, kucoin_time,"
                " sequence, price, size, side, orden)"
                " VALUES (%s, %s, 'FUTURES', %s, %s, %s, %s, '1', 'buy', %s)",
                (
                    T0 + came * S,
                    *(batch or [1]),
                    self.symbol,
                    time,
                    str(number),
                    price,
                    place,
                ),
            )

    def books(self, books: tuple[LibroRecibido, ...]) -> list[tuple[Any, ...]]:
        self.niveles = {}
        for number, (came, good, place) in enumerate(self.recibidos, 10):
            made = libro(str(number), D(99), D(50), came).libro
            self.niveles[str(number)] = made.bids, made.asks
            sides = [Jsonb([[str(x.price), str(x.qty)] for x in s]) for s in (made.bids, made.asks)]
            t = T0 + came * S
            said = (number, t, *sides, None) if good else (*[None] * 4, "secuencia_retrocede")
            self.conn.execute(
                "INSERT INTO market.feed_books (segundo, recibido, batch_id, market, symbol, depth,"
                " valid, sequence, published_at, bids, asks, reason, orden)"
                " VALUES (%s, %s, 1, 'FUTURES', %s, 50, %s, %s, %s, %s, %s, %s, %s)",
                (second(t), t, self.symbol, good, *said, place),
            )
        return []


def largo() -> live.Caso:
    """A long at 100, with its stop at 95 and its target at 110."""
    seed = 0
    while True:
        p, plan, _, tiempos = con_todo(random.Random(seed), False)
        if p.direccion == 1 and not plan.stops and not plan.salidas:
            tiempos = replace(tiempos, V=300 * S)
            return live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
        seed += 1


CALM = [(0.5, 0, 1, "100", 2.5, 0), (30.0, 0, 2, "100", 32.0, 0), (155.0, 0, 3, "100", 157.0, 0)]


@pytest.mark.parametrize(
    "libros",
    [
        [(-1, True, 0), (1, True, 0), (150, True, 0)],  # the reviewer's of F5E5B-07
        [(1, True, 0), (150, True, 0)],  # none before the minute
        [(-1, True, 0), (150, True, 0)],  # the same one for the minute and for the entry
        [(-1, True, 0), (0, True, 0), (1, True, 0), (1.2, False, 0), (150, True, 0)],
        # two rows of the same reading, in their order
        [(-1, False, 0), (-1, True, 1), (1, True, 0), (1, False, 1), (150, True, 0)],
        [(-1, True, 0), (-1, False, 1), (1, False, 0), (1, True, 1), (150, True, 0)],
    ],
)
def test_the_books_of_a_doubtful_minute_that_began_before_the_entry(
    connect: Callable[..., psycopg.Connection], libros: list[tuple[float, bool, int]]
) -> None:
    """F5E5B-07: they come once and in the order of their reception."""
    with connect("postgres") as conn, alone(conn):
        escrito = Fijo(conn, CALM, libros)
        seen: Counter[str] = Counter()
        compared(escrito, largo(), [T0 + 130 * S, T0 + 160 * S], {T0: PROBABLE}, "libros", seen)


@pytest.mark.parametrize(
    ("versiones", "cierra"),
    [
        # the reviewer's of F5E5B-08: the first version does not cross the stop, the later one does
        ([(20, 1, 7, "100", 22, 0), (20, 999, 7, "94", 23, 0)], False),
        ([(20, 999, 7, "94", 22, 0), (20, 1, 7, "100", 23, 0)], True),
        ([(20, 999, 7, "100", 22, 0), (20, 1000, 7, "94", 23, 0)], False),  # another microsecond
        ([(80, 0, 7, "100", 82, 0), (20, 0, 7, "94", 83, 0)], False),  # another minute
        ([(20, 0, 7, "94", 22, 0), (80, 0, 7, "100", 83, 0)], True),
        # the first one says to be ahead: until it is released there is none
        ([(140, 0, 7, "100", 22, 0), (20, 0, 7, "94", 23, 0)], False),
        ([(20, 1, 7, "100", 22, 0), (20, 999, 7, "94", 22, 1)], False),  # in the same reading
        ([(20, 1, 7, "94", 22, 0), (20, 999, 7, "100", 22, 1)], True),
        ([(20, 1, 7, "100", 22, 0), (20, 999, 8, "94", 23, 0)], True),  # another operation
        ([(20, 1, 7, "100", 22, 0), (20, 1, 7, "94", 23, 0)], False),  # the same nanosecond
    ],
)
def test_the_first_version_of_an_operation_is_the_one_that_counts(
    connect: Callable[..., psycopg.Connection],
    versiones: list[tuple[float, int, int, str, float, int]],
    cierra: bool,
) -> None:
    """F5E5B-08: also if a span of the feed brings the others afterwards."""
    with connect("postgres") as conn, alone(conn):
        escrito = Fijo(conn, CALM + versiones, [(-1, True, 0), (1, True, 0), (24, True, 0)])
        seen: Counter[str] = Counter()
        last = compared(escrito, largo(), [T0 + 60 * S, T0 + 160 * S], {}, "versiones", seen)
        if last.linea.posicion.cerrada != cierra:
            raise AssertionError(f"R17 | {versiones}: closed is not {cierra}")


UNO = [(-5.0, 0, 7, "100", -3.0, 0), (30.0, 0, 2, "100", 32.0, 0)]


@pytest.mark.parametrize(
    ("operaciones", "mira", "duda"),
    [
        # the later version, of a span that begins when the first one was already received
        ([*UNO, (335, 0, 8, "100", 337, 0), (336, 0, 7, "94", 338, 0)], 340, None),
        # it is not the witness of a doubtful minute: the one that comes after it is
        ([*UNO, (61, 0, 7, "100", 63, 0), (62, 0, 9, "100", 64, 0)], None, 0),
        # nor if the first one came more than five minutes before
        ([*UNO, (301, 0, 7, "100", 303, 0), (302, 0, 9, "100", 304, 0)], None, 4),
        # one that was received more than five minutes before its time is it too, alone or not
        ([*UNO, (302, 0, 8, "100", -1, 0)], None, 4),
        ([*UNO, (302, 0, 8, "100", -1, 0), (303, 0, 9, "100", 306, 0)], None, 4),
        # with two versions it may not be one, so the next one is read too (F5E5B-10)
        (
            [
                *UNO,
                (61, 0, 8, "100", 63, 0),
                (50, 0, 8, "100", 64, 0),
                (62, 0, 9, "100", 65, 0),
            ],
            None,
            0,
        ),
        # nor the last operation that the stop looks at: the one before it is
        ([*UNO, (70, 0, 9, "100", 72, 0), (75, 0, 7, "94", 76, 0)], 80, None),
        # one that was received more than five minutes before its time is the last one too
        ([*UNO, (335, 0, 8, "100", 32, 0)], 340, None),
        # and one of a later batch does not exist: the other is the first, and the last
        ([(70, 0, 9, "94", 71, 0, 2), (70, 0, 9, "100", 72, 0)], 80, None),
    ],
)
def test_a_later_version_is_not_a_witness_nor_the_last_one(
    connect: Callable[..., psycopg.Connection],
    operaciones: list[tuple[Any, ...]],
    mira: float | None,
    duda: int | None,
) -> None:
    """F5E5B-08, in the other questions of a step."""
    caso = largo()
    if mira is not None:
        stops = (NivelStop(T0 + mira * S, D(96)),)
        caso = replace(caso, plan=replace(caso.plan, stops=stops, frescura=30 * S))
    with connect("postgres") as conn, alone(conn):
        escrito = Fijo(conn, operaciones, [(-1, True, 0), (1, True, 0), (24, True, 0)])
        assert escrito.desde <= T0 - 3 * S
        seen: Counter[str] = Counter()
        doubts = {} if duda is None else {T0 + duda * MIN: PROBABLE}
        last = compared(escrito, caso, [T0 + 130 * S, T0 + 365 * S], doubts, "testigos", seen)
        if last.linea.posicion.cerrada:
            raise AssertionError("R17 | a version that does not count closed the life")


@pytest.mark.parametrize(
    ("versiones", "mira", "falta"),
    [
        # one that crosses the stop, received when its minute was closed and checked
        ([(20, 0, 7, "100", 22, 0), (20, 1000, 7, "94", 135, 0)], None, "stop, 12:00: two"),
        ([(20, 0, 7, "94", 22, 0), (20, 1000, 7, "100", 135, 0)], None, "stop, 12:00: two"),
        # the last one of the look at 80 s is the one of 70 s; another one, of long before, came
        # again after the look, and says to be of between them
        ([(20, 0, 7, "100", 22, 0), (75, 0, 7, "100", 135, 0)], 80, "the last one at a look"),
        ([(20, 0, 7, "100", 22, 0), (70, 0, 7, "100", 135, 0)], 80, "the last one at a look"),
        ([(20, 0, 7, "100", 22, 0), (80, 0, 7, "100", 135, 0)], 80, "the last one at a look"),
        # beyond the span of the look, or of a batch that is not there yet, it says nothing
        ([(20, 0, 7, "100", 22, 0), (69, 999000, 7, "100", 135, 0)], 80, None),
        ([(20, 0, 7, "100", 22, 0), (81, 0, 7, "100", 135, 0)], 80, None),
        ([(20, 0, 7, "100", 22, 0), (75, 0, 7, "100", 135, 0, 2)], 80, None),
        # the last one itself, received again with another price
        ([(75, 0, 7, "100", 77, 0), (75, 0, 7, "99", 135, 0)], 80, "the last one at a look"),
    ],
)
def test_the_other_versions_of_an_operation_come_whenever_they_were_received(
    connect: Callable[..., psycopg.Connection],
    versiones: list[tuple[Any, ...]],
    mira: float | None,
    falta: str | None,
) -> None:
    """F5E5B-09: they are not operations, and they take the bound away."""
    caso = largo()
    if mira is not None:
        stops = (NivelStop(T0 + mira * S, D(96)),)
        caso = replace(caso, plan=replace(caso.plan, stops=stops, frescura=30 * S))
    calm = [
        (0.5, 0, 1, "100", 2.5, 0),
        (70.0, 0, 2, "100", 72.0, 0),
        (155.0, 0, 3, "100", 157.0, 0),
    ]
    with connect("postgres") as conn, alone(conn):
        escrito = Fijo(conn, calm + versiones, [(-1, True, 0), (1, True, 0), (24, True, 0)])
        seen: Counter[str] = Counter()
        before = compared(escrito, caso, [T0 + 130 * S], {}, "antes", seen)
        if before.mundos.falta is not None and "two versions" in before.mundos.falta:
            raise AssertionError(f"R17 | {versiones}, before it came: {before.mundos.falta}")
        conn.execute("RESET ROLE")
        found = compared(escrito, caso, [T0 + 130 * S, T0 + 160 * S], {}, "después", seen).mundos
        if (falta is None) != (found.falta is None) or (falta or "") not in (found.falta or ""):
            raise AssertionError(f"R17 | {versiones}: {found.falta}, not {falta}")


# The target is crossed at 10 s and it is known at 30; the exit is decided at 20.
LATE = [(0.5, 0, 1, "100", 2.5, 0), (10, 0, 5, "111", 30, 0), (155, 0, 9, "100", 157, 0)]


@pytest.mark.parametrize(
    ("testigos", "antes", "despues"),
    [
        # the reviewer's of F5E5B-10: from before the crossing, when its minute was checked
        ([(15, 0, 6, "100", 17, 0), (5, 0, 6, "100", 135, 0)], True, False),
        # received again after the decision, though it is of after the crossing
        ([(15, 0, 6, "100", 17, 0), (16, 0, 6, "100", 135, 0)], True, False),
        # only the second one says it; or none does
        ([(5, 0, 6, "100", 7, 0), (15, 0, 6, "100", 17, 0)], False, False),
        ([(5, 0, 6, "100", 7, 0), (6, 0, 6, "100", 17, 0)], True, True),
        # another one that says it, received by the decision, or after it
        (
            [(15, 0, 6, "100", 17, 0), (5, 0, 6, "100", 135, 0), (12, 0, 7, "100", 18, 0)],
            *[True] * 2,
        ),
        (
            [(15, 0, 6, "100", 17, 0), (5, 0, 6, "100", 135, 0), (12, 0, 7, "100", 21, 0)],
            True,
            False,
        ),
        # a copy of the second version, that also says it: it was known since the first time
        (
            [(15, 0, 6, "100", 17, 0), (12, 0, 6, "100", 18, 0), (12, 0, 6, "100", 135, 0)],
            *[True] * 2,
        ),
        # with another price that crosses nothing, and of a batch that is not there yet
        ([(15, 0, 6, "100", 17, 0), (15, 0, 6, "101", 135, 0)], True, False),
        ([(15, 0, 6, "100", 17, 0), (5, 0, 6, "100", 135, 0, 2)], True, True),
    ],
)
def test_what_says_that_the_target_was_crossed_comes_with_its_versions(
    connect: Callable[..., psycopg.Connection],
    testigos: list[tuple[Any, ...]],
    antes: bool,
    despues: bool,
) -> None:
    """F5E5B-10: a witness crosses nothing, and it is of no look and of no doubtful minute."""
    caso = largo()
    exit_ = SalidaPlan("x", T0 + 20 * S, "tiempo", D(1000))
    caso = replace(caso, plan=replace(caso.plan, salidas=(exit_,)))
    books = [(-1, True, 0), (1, True, 0), (24, True, 0)]
    with connect("postgres") as conn, alone(conn):
        escrito = Fijo(conn, LATE + testigos, books)
        seen: Counter[str] = Counter()
        found = compared(escrito, caso, [T0 + 130 * S], {}, "antes", seen).mundos
        conn.execute("RESET ROLE")
        then = compared(escrito, caso, [T0 + 130 * S, T0 + 160 * S], {}, "después", seen).mundos
        for said, bound in ((found, antes), (then, despues)):
            known = "what a decision knew" in (said.falta or "")
            if said.acotados != bound or known == bound:
                raise AssertionError(f"R17 | {testigos}: {said.falta}, {said.rango}")
