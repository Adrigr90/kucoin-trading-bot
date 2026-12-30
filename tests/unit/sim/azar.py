"""Random worlds for the checkers of F5-E2c (02 §7.2.12): a position before its entry, its plan,
a market and its times, with most of what happens near the borders of a few minutes, where the
order of two events is not known."""

from __future__ import annotations

import os
import random
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D

from kbot.ledger.book import Book
from kbot.ledger.events import Apertura, Reserva
from kbot.sim.libros import Desconexion, LibroRecibido
from kbot.sim.lote import Comision, Futuros, Libro, Nivel, Spot
from kbot.sim.marca import CanalSucesos, Hueco
from kbot.sim.motor import Mercado, NivelStop, Plan, SalidaPlan, TasaFunding, ValorMark
from kbot.sim.ordenes import Operacion, VelaLast, disparo_stop
from kbot.sim.posicion import Posicion
from kbot.sim.tiempos import Tiempos
from kbot.sim.ventanas import Dimension, MinutoLast
from tests.unit.sim.test_motor import T0, book_

S = timedelta(seconds=1)
MIN = timedelta(minutes=1)
US = timedelta(microseconds=1)
Q = S / 10
FEE = Comision(D("0.0006"), "prueba")
BORDES = (60, 120, 180)
PROBABLE = MinutoLast(None, "sin_operaciones_probable")
TRABAJO = 3000  # events played for a result: what these worlds need, and never minutes of it
CRUZADA = MinutoLast("cerrada_cruzada", None)
Mundo = tuple[Posicion, Plan, Mercado, Tiempos]


def casos(n: int) -> int:
    """How many random worlds: ``n``, or as many times more as ``KBOT_SIM_EXAMPLES`` says."""
    return max(1, n * int(os.environ.get("KBOT_SIM_EXAMPLES", "300")) // 300)


def floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def libro(name: str, bid: D, size: D, at: float, bueno: bool = True) -> LibroRecibido:
    lados = ((Nivel(bid, size),), (Nivel(bid + 1, size),)) if bueno else ((), ())
    return LibroRecibido(Libro(name, *lados), T0 + round(at, 6) * S, bueno)


def _cuando(rng: random.Random) -> float:
    """An instant near the border of a minute, from the third second on."""
    near = rng.choice((0.0, rng.uniform(-3, 3), rng.uniform(-35, 35), rng.uniform(-60, 60)))
    return max(3.0, round(rng.choice(BORDES) + near, 6))


def mundo(rng: random.Random, spot: bool) -> Mundo:
    """Operations that cross the stop or the target, late or not; books with little in them;
    fundings and marks near the price that liquidates; and sometimes a consumed exit."""
    d = 1 if spot else rng.choice((1, -1))
    n = D(rng.choice((1, 2, 3, 3)))
    tiempos = Tiempos(
        L=2 * S,
        V=rng.choice((5, 30, 300)) * S,
        lam=S / 5,
        c=S / 2,
        delta=rng.choice((0, 1, 2, 10, 20, 29)) * S,
        ejecucion=10 * S,
    )
    stop, target = (D(95), D(110)) if d == 1 else (D(105), D(90))
    ops = []
    for seq, t in enumerate(sorted(_cuando(rng) for _ in range(rng.randrange(1, 6))), 1):
        price = rng.choice((stop - d, stop - d, target + d, target + d, D(100)))
        came = T0 + (t + rng.choice((2, 2, 5, 40, 90))) * S
        ops.append(Operacion(T0 + t * S, price, seq, came, came))
    books = [LibroRecibido(_grande("C0"), T0, True)]
    for k in range(rng.randrange(1, 8)):
        size = D(rng.choice((1, 1, 2, 50)))
        books.append(libro(f"C{k + 1}", D(rng.choice((94, 96, 99))), size, _cuando(rng)))
    funding, tks, marks = ([], [], []) if spot else _futuros(rng, d)
    reserva = D(1000)
    book = book_(Book(), Apertura(T0, "apertura", D(10000)))
    book = book_(book, Reserva(T0, "reserva", "o1", "p", reserva))
    instrumento: Spot | Futuros = Futuros("TESTUSDTM", D(1))
    if spot:
        step, least = D(rng.choice(("1", "0.1", "0.5"))), D(rng.choice(("0.1", "1", "2")))
        instrumento = Spot("BTC", step, least, D(rng.choice(("0.1", "95", "150"))))
    salidas = ()
    if rng.random() < 0.4:
        salidas = (SalidaPlan("cierre", T0 + _cuando(rng) * S, "tiempo", D(1000)),)
    plan = Plan(
        entrada="o1",
        stop_id="s1",
        t_d=T0 + S,
        aprobada=n,
        reservada=reserva,
        stop=stop,
        comision=FEE,
        objetivo_id="t1",
        objetivo=target,
        r_mod=None if spot else D("0.0012"),
        salidas=salidas,
    )
    market = Mercado(
        operaciones=tuple(ops),
        marks=tuple(sorted(marks, key=lambda m: m.tau)),
        libros=tuple(sorted(books, key=lambda b: b.disponible_en)),
        pruebas_libro=tuple(T0 + k * S for k in range(330)),
        funding=tuple(funding),
        tks=tuple(sorted({*tks, *(f.t_k for f in funding)})),
    )
    return Posicion("p", instrumento, d, book), plan, market, tiempos


def _grande(name: str) -> Libro:
    return Libro(name, (Nivel(D(99), D(50)),), (Nivel(D(100), D(50)),))


def _futuros(
    rng: random.Random, d: int
) -> tuple[list[TasaFunding], list[datetime], list[ValorMark]]:
    funding, tks, marks = [], [], []
    for t in rng.sample(BORDES, k=rng.choice((1, 2, 3))):
        t_k = T0 + t * S
        if rng.random() < 0.9:
            tasa = D(rng.choice((0, 1, 3, -3, 30))) / 10000
            funding.append(TasaFunding(t_k, tasa, t_k + rng.choice((2, 5, 70)) * S))
        else:
            tks.append(t_k)  # its rate never comes
        if rng.random() < 0.95:
            marks.append(ValorMark(t_k, D(100), t_k + rng.choice((1, 3, 60)) * S))
    used = {m.tau for m in marks}
    for _ in range(rng.randrange(0, 5)):
        tau = T0 + _cuando(rng) * S
        if tau in used:
            continue
        used.add(tau)
        # Near the price that liquidates a contract with its margin of 100.
        edge = D("199.76") if d == -1 else D("0.05")
        value = edge - d * D(rng.choice((-3, -2, -1, 0, 1, 2, 3, 500))) / 100
        lag = rng.choice((1, 3, 50))
        marks.append(ValorMark(tau, max(D("0.01"), value), tau + lag * S))
    return funding, tks, marks


def con_cierres(rng: random.Random, world: Mundo) -> Mundo:
    """A Futures world with up to seven contracts of any size, books that close a part of them
    and marks at prices that the funding rounds."""
    p, plan, m, tiempos = world
    n = rng.randrange(1, 8)
    size = D(rng.choice(("1", "0.0013", "0.07", "3.3", "0.001")))
    book = book_(Book(), Apertura(T0, "apertura", D(100000)))
    book = book_(book, Reserva(T0, "reserva", "o1", "p", D(5000)))
    parts = [
        libro(
            f"P{k}",
            D(rng.choice((94, 96, 99))),
            D(rng.choice((1, 2, 3))),
            rng.choice(BORDES) + rng.uniform(-30, 30),
        )
        for k in range(rng.randrange(0, 5))
    ]
    fine = ("100", "100.0000137", "99.99999")
    return (
        Posicion("p", Futuros("TESTUSDTM", size), p.direccion, book),
        replace(plan, aprobada=D(n), reservada=D(5000)),
        replace(
            m,
            libros=tuple(sorted((*m.libros, *parts), key=lambda b: b.disponible_en)),
            marks=tuple(
                x if x.valor != 100 else replace(x, valor=D(rng.choice(fine))) for x in m.marks
            ),
        ),
        tiempos,
    )


def hueco(rng: random.Random, plan: Plan, m: Mercado, d: int) -> Mercado:
    """The minute of the entry in a gap: its operations are lost and its candle, that may cross the
    stop, comes later; and sometimes another crossing of the stop after it."""
    a = round(rng.uniform(2.5, 20), 1)
    known, back = a + rng.uniform(1, 10), rng.uniform(32, 59)
    came = max(back, 60) + rng.choice((1, 2, 5, 40, 65, 130))
    extreme = plan.stop - d if rng.random() < 0.8 else D(100)
    vela = VelaLast(T0, max(extreme, D(100)), min(extreme, D(100)), T0 + came * S, T0 + came * S)
    proofs = tuple(T0 + s * S for s in range(420) if s <= a or s >= back)
    gap = Hueco(T0 + a * S, T0 + known * S, T0 + back * S, ((T0, vela.disponible_en),))
    ops = [o for o in m.operaciones if o.tau >= T0 + MIN]
    if rng.random() < 0.5:
        t = rng.choice((90, 120, 125, 180, 200)) + rng.uniform(-2, 2)
        came = T0 + (t + rng.choice((2, 3, 10))) * S
        ops.append(Operacion(T0 + t * S, plan.stop - d, 0, came, came))
    ops.sort(key=lambda o: o.tau)
    return replace(
        m,
        operaciones=tuple(replace(o, secuencia=k) for k, o in enumerate(ops, 1)),
        velas=(vela,),
        canales=(CanalSucesos("last", proofs, (gap,)),),
    )


def con_todo(rng: random.Random, spot: bool) -> Mundo:
    """A world with everything that the reading of the market has to keep: many operations that
    cross nothing, books that are not valid, disconnections, silences of the books, levels of the
    stop and, sometimes, a gap of the last with its candles."""
    p, plan, m, tiempos = mundo(rng, spot)
    d = p.direccion
    times = {(o.tau - T0) / S for o in m.operaciones}
    for _ in range(rng.randrange(4, 40)):
        times.add(round(rng.uniform(-4.0, rng.choice((9, 330, 330))), 3))
    ops = []
    for seq, t in enumerate(sorted(times), 1):
        price = rng.choice([D(100)] * 6 + [plan.stop - d, plan.objetivo + d, D(99), D(101)])
        came = T0 + (t + rng.choice((2, 2, 2, 2, 5, 40, 90))) * S
        ops.append(Operacion(T0 + t * S, price, seq, came, came))
    books = [replace(b, comprobado=k == 0 or rng.random() > 0.25) for k, b in enumerate(m.libros)]
    close = [t for t in times if t < 20] + sorted(times)
    for k in range(rng.randrange(0, 9)):
        after = max(3.0, rng.choice(close) + rng.choice((2, 2.5, 3, 4, 5)))
        t = rng.uniform(3, 320) if rng.random() < 0.4 else after
        books.append(libro(f"E{k}", D(98), D(rng.choice((1, 2, 50))), t, rng.random() > 0.4))
    found = disparo_stop(ops, plan.t_d + tiempos.lam + tiempos.c, d, plan.stop, ())
    if found is not None and rng.random() < 0.4:  # between a decision and what it does
        t = found.instante + rng.uniform(0, 1) * (Q + tiempos.lam)
        books.append(LibroRecibido(Libro("INV", (), ()), t, False))
    books.append(LibroRecibido(_grande("CF"), T0 + 330 * S, True))
    cuts = []
    for _ in range(rng.choice((0, 0, 1, 2))):
        t = round(rng.uniform(2, 300), 2)
        cuts.append(Desconexion(T0 + t * S, T0 + (t + rng.choice((0, 1, 7))) * S))
    hole = sorted(rng.uniform(0, 330) for _ in range(2)) if rng.random() < 0.4 else (0, 0)
    proofs = {T0 + k * S for k in range(0, 340, rng.choice((1, 1, 4, 11)))}
    proofs = {T0, *(t for t in proofs if not hole[0] < (t - T0) / S < hole[1])}
    if rng.random() < 0.4:
        at = sorted({round(rng.uniform(5, 300), 2) for _ in range(rng.choice((1, 2)))})
        levels = tuple(NivelStop(T0 + t * S, plan.stop + d * k) for k, t in enumerate(at, 1))
        plan = replace(plan, stops=levels, frescura=rng.choice((3, 30)) * S)
    m = replace(
        m,
        operaciones=tuple(ops),
        libros=tuple(sorted(books, key=lambda b: b.disponible_en)),
        desconexiones=tuple(cuts),
        pruebas_libro=tuple(sorted(proofs)),
    )
    return p, plan, con_hueco(rng, plan, m, d) if rng.random() < 0.35 else m, tiempos


def con_hueco(rng: random.Random, plan: Plan, m: Mercado, d: int) -> Mercado:
    """A gap of the last at any instant, with the candles of its minutes."""
    a = round(rng.uniform(10, 200), 1)
    known = a + rng.choice((5, 20))
    back = known + rng.uniform(1, 80)
    velas, cells = [], []
    for k in range(int((a - 2) // 60), int(back // 60) + 1):
        came = T0 + max(60.0 * (k + 1) + rng.choice((3, 30, 90)), known) * S
        low, high = sorted((plan.stop - d, plan.objetivo + d))
        alto, bajo = rng.choice((D(100), D(100), high)), rng.choice((D(100), D(100), low))
        velas.append(VelaLast(T0 + k * MIN, alto, bajo, came, came))
        cells.append((T0 + k * MIN, came))
    proofs = tuple(T0 + k * S for k in range(345) if not a < k < back)
    cells.sort(key=lambda x: x[1])
    gap = Hueco(T0 + a * S, T0 + known * S, T0 + back * S, tuple(cells))
    return replace(m, canales=(CanalSucesos("last", proofs, (gap,)),), velas=tuple(velas))


def heredan(rng: random.Random, m: Mercado) -> Mercado:
    """The same market in an exchange whose candles open at the close of the one before: some of
    their extremes are that price, and prove no trade (KS3, 02 §7.12.5)."""
    return replace(
        m,
        velas=tuple(
            replace(v, apertura=rng.choice((v.alto, v.bajo, (v.alto + v.bajo) / 2)))
            for v in m.velas
        ),
    )


def estados_de(
    rng: random.Random, plan: Plan, m: Mercado, d: int
) -> tuple[dict[datetime, MinutoLast], dict[tuple[datetime, Dimension], D]]:
    """One to three doubtful minutes, and the own extremes of the discrepant ones: those of what
    was received. The other version goes further or not so far, near the levels of the orders."""
    out: dict[datetime, MinutoLast] = {}
    propios: dict[tuple[datetime, Dimension], D] = {}
    stops = [plan.stop, *(n.nivel for n in plan.stops)]
    abajo, arriba = (stops, [plan.objetivo]) if d == 1 else ([plan.objetivo], stops)

    def otro(own: D, levels: list[D], got: list[D]) -> D:
        near = [n + D(x) for n in levels for x in ("-1.5", "-0.5", "0", "0.5", "1.5")]
        return rng.choice([v for v in (*near, *near, D(100), *got) if v != own])

    def par(own: D, other: D) -> tuple[str, str]:
        a, b = (own, other) if rng.random() < 0.5 else (other, own)
        return str(a), str(b)

    for k in rng.sample(range(5), k=rng.choice((1, 2, 2, 3))):
        minute = T0 + k * MIN
        got = sorted({o.precio for o in m.operaciones if floor(o.tau) == minute})
        if not got or rng.random() < 0.3:
            out[minute] = PROBABLE
            continue
        low = otro(got[0], abajo, got) if rng.random() < 0.7 else got[0]
        high = otro(got[-1], arriba, got) if rng.random() < 0.7 else got[-1]
        if low > high:
            low, high = got[0], got[-1]
        propios[minute, Dimension.MINIMO], propios[minute, Dimension.MAXIMO] = got[0], got[-1]
        out[minute] = MinutoLast("discrepante", None, par(got[0], low), par(got[-1], high))
    return out, propios


def con_salida(plan: Plan, at: datetime) -> Plan:
    """The plan with a last way out at ``at``, if it has none by then: it closes every world."""
    if any(s.t_d <= at for s in plan.salidas):
        return plan
    return replace(plan, salidas=(SalidaPlan("fin", at, "tiempo", D(1000)),))


def sin_los_vacios(m: Mercado, estados: dict[datetime, MinutoLast]) -> Mercado:
    """The market without the operations of the minutes that are said to have none."""
    empty = {t for t, e in estados.items() if e is PROBABLE}
    return replace(m, operaciones=tuple(o for o in m.operaciones if floor(o.tau) not in empty))
