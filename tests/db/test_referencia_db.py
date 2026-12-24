"""The reference price of the bridge (02 §7.4.4 and §7.5.17), in the PostgreSQL of the CI. The rule
of these tests is R12 of §7.5.13.

``kbot.capa.alimento`` reads a few rows of the feed. Here a recorder made up at random (its
batches, its stops, a connection that falls, trades and marks late, repeated or far ahead of
their time) writes a few minutes, and the oracle applies the approved ``kbot.sim.marca`` to
every row of them. The rows are of one transaction, with the triggers off, and never commit."""

from __future__ import annotations

import os
import random
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg
import pytest

from kbot.capa.alimento import Corte, corte, referencia
from kbot.capa.captura import Par
from kbot.capa.mercado import EPOCA
from kbot.puente.senales import Referencia
from kbot.sim.marca import Canal, CanalPeriodico, CanalSucesos, Hueco, marca, t_lib
from tests.db.conftest import Partitions
from tests.db.test_alimento import Connect
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_resultados import check

pytestmark = pytest.mark.db

S: Final = timedelta(seconds=1)
MIN: Final = timedelta(minutes=1)
L, V = 2 * S, 20 * S
WORLDS = int(os.environ.get("KBOT_REFERENCIA_CASES", "150"))
SEED = int(os.environ.get("KBOT_REFERENCIA_SEED", "1"))


def _floor(t: datetime, step: timedelta = S) -> datetime:
    return EPOCA + (t - EPOCA) // step * step


@dataclass(slots=True)
class Mundo:
    """What one recorder wrote: each row with the number of its batch at the end."""

    par: Par
    trades: list[tuple[datetime, int, int, str, int, int]] = field(default_factory=list)
    marks: list[tuple[datetime, int, int]] = field(default_factory=list)
    pruebas: list[tuple[datetime, int]] = field(default_factory=list)
    caidas: list[tuple[datetime, datetime, int]] = field(default_factory=list)
    lotes: list[tuple[int, datetime, tuple[datetime, datetime] | None]] = field(
        default_factory=list
    )
    # interest, desde, the batch that opens it and the one that closes it
    coberturas: list[tuple[int, datetime, int, int | None]] = field(default_factory=list)
    velas: list[tuple[datetime, datetime]] = field(default_factory=list)


def _at(rng: random.Random, a: datetime, b: datetime) -> datetime:
    return a + rng.randrange(0, max(1, (b - a) // timedelta(microseconds=1))) * timedelta(
        microseconds=1
    )


def _secs(rng: random.Random, a: float, b: float) -> timedelta:
    return timedelta(microseconds=round(rng.uniform(a, b) * 1_000_000))


def _incidentes(
    rng: random.Random, inicio: datetime, fin: datetime
) -> tuple[list[tuple[datetime, datetime, datetime]], list[tuple[datetime, datetime, bool]]]:
    """The falls of the connection (the last instant alive, the detection, the reconnection), and
    what the recorder did not write (from a mark, to its return, and whether it had stopped)."""
    caidas, perdidas = [], []
    t = inicio + _secs(rng, 5, 60)
    for _ in range(rng.choices((0, 1, 2, 3), (4, 5, 3, 1))[0]):
        if t >= fin:
            break
        if rng.random() < 0.55:
            detectada = t + _secs(rng, 0, 25)
            vuelta = detectada + _secs(rng, 0.2, rng.choice((2, 30, 150)))
            caidas.append((t, detectada, vuelta))
            t = vuelta
        else:
            desde, parado = _floor(t), rng.random() < 0.5
            hasta = desde + _secs(rng, 0.5, rng.choice((3, 40, 200)))
            perdidas.append((desde, hasta, parado))
            if parado:  # its connection is a new one
                caidas.append((desde, hasta, hasta + _secs(rng, 0.1, 4)))
            t = hasta
        t += _secs(rng, 0, rng.choice((2, 60, 400)))
    return caidas, perdidas


def mundo(rng: random.Random, inicio: datetime, primero: int) -> Mundo:
    """A recorder from ``inicio``, with the batches from ``primero``."""
    spot = rng.random() < 0.3
    m = Mundo(("SPOT", "REF-USDT") if spot else ("FUTURES", "REFUSDTM"))
    fin = inicio + _secs(rng, 60, rng.choice((120, 600, 1200)))
    caidas, perdidas = _incidentes(rng, inicio, fin)

    def viva(t: datetime) -> bool:
        return not any(a < t < r for a, _, r in caidas)

    def escrita(t: datetime) -> bool:
        return not any(a <= t < b for a, b, _ in perdidas)

    # the batches: a mark now and then, none inside what was lost
    t, numero, pendientes = _floor(inicio), primero, sorted(perdidas)
    while t < fin:
        t += rng.choice((1, 1, 1, 2, 5, 12)) * S
        lost = None
        while pendientes and pendientes[0][0] < t:
            a, b, _ = pendientes.pop(0)
            if m.lotes and m.lotes[-1][1] < a:
                m.lotes.append((numero, a, None))
                numero += 1
            lost = (a if lost is None else lost[0], b)
            t = max(t, _floor(b) + S)
        m.lotes.append((numero, t, lost))
        numero += 1

    def lote(t: datetime, minimo: int = 0) -> int:
        return max(minimo, next(n for n, hasta, _ in m.lotes if hasta > t))

    fin = m.lotes[-1][1]
    # the coverages: each opens with something received
    silencio = rng.choice((0.3, 0.3, 3, 15))
    vivas = [r for _, _, r in caidas if r < fin]  # a reconnection is a reception
    t = inicio
    while t < fin:
        t += _secs(rng, 0.05, 2 * silencio)
        if t < fin and viva(t):
            vivas.append(t)
    otros = sorted(t for t in vivas if escrita(t))
    for n in range(rng.choices((0, 1, 2, 3), (1, 10, 4, 2))[0] if otros else 0):
        desde = rng.choice(otros[: max(1, len(otros) * 2 // 3)])
        abierta = min(lote(desde) + rng.choice((0, 0, 1)), m.lotes[-1][0])
        cierra = rng.randrange(abierta + 1, abierta + 200) if rng.random() < 0.3 else None
        if cierra is not None and cierra > m.lotes[-1][0]:
            cierra = None
        m.coberturas.append((n + 1, desde, abierta, cierra))
    marcas = {n: hasta for n, hasta, _ in m.lotes}

    def cubierta(t: datetime) -> int | None:
        """The batch that opened the first of the coverages that hold ``t``."""
        return min(
            (
                abre
                for _, desde, abre, cierra in m.coberturas
                if desde <= t and (cierra is None or t < marcas[cierra])
            ),
            default=None,
        )

    recibidos = list(otros)

    def recibe(t: datetime) -> int | None:
        """The batch of a row of the instrument received at ``t``; None if it is not written."""
        if t >= fin or t < inicio or not viva(t):
            return None
        vivas.append(t)
        if not escrita(t):
            return None
        recibidos.append(t)
        abre = cubierta(t)
        return None if abre is None else lote(t, abre)

    # the trades, in the order of their time; the sequence goes through a power of ten
    ritmo = rng.choice((0.01, 0.1, 1))
    tau, sequence, precio = inicio, rng.choice((3, 95, 991)), 100
    while tau < fin:
        tau += _secs(rng, 0, 2 / ritmo) if rng.random() < 0.9 else timedelta(0)
        sequence += rng.choice((1, 1, 1, 7))
        precio = max(3, precio + rng.randint(-3, 3)) if rng.random() > 0.02 else 0
        ns = (tau - EPOCA) // timedelta(microseconds=1) * 1000 + rng.randrange(1000)
        if rng.random() < 0.02:  # a time far ahead of its reception
            ns += rng.randrange(300, 700) * 1_000_000_000
        tarde = rng.choices((0.3, 3, 40), (20, 3, 1))[0]
        llega = tau + _secs(rng, -0.8, tarde)
        for repetida in range(1 + (rng.random() < 0.05)):
            llega += _secs(rng, 0, 30) if repetida else timedelta(0)
            if (n := recibe(llega)) is not None:
                # a repeated one says another price: only the first received counts
                m.trades.append((llega, ns, sequence, str(precio + 1000 * repetida), 0, n))
    if not spot:
        tau, atasco = inicio, rng.random() < 0.3
        while tau < fin:
            tau += S if rng.random() < 0.97 else _secs(rng, 1, 90)
            llega = tau + _secs(rng, 0.05, rng.choice((0.3, 0.3, 5, 100)) if atasco else 0.4)
            if (n := recibe(llega)) is not None:
                m.marks.append((llega, (tau - EPOCA) // timedelta(milliseconds=1), n))
    # the proofs of life: the last reception of each second
    ultima: dict[datetime, datetime] = {}
    for t in recibidos:
        ultima[_floor(t)] = max(t, ultima.get(_floor(t), t))
    m.pruebas = [(t, lote(t)) for t in sorted(ultima.values())]
    for a, d, _ in caidas:
        antes = max((t for t in vivas if t <= a), default=None)
        parada = any(d == b for _, b, _ in perdidas)
        if antes is not None and escrita(d) and d < fin and not parada:
            m.caidas.append((antes, d, lote(d)))
    # the candles of every minute, some late and some never
    falta = rng.choice((0, 0.02, 0.2))
    minuto = _floor(inicio, MIN) - 5 * MIN
    while minuto < fin:
        if rng.random() >= falta:
            tarde = rng.choices((_secs(rng, 1, 5), _secs(rng, 5, 400)), (3, 1))[0]
            m.velas.append((minuto, minuto + MIN + tarde))
        minuto += MIN
    return m


TABLAS = ("trades", "marks", "proofs", "disconnections", "coverage")


def vaciar(conn: psycopg.Connection) -> None:
    """Only the rows of the world are left, until the rollback."""
    conn.execute("SET LOCAL session_replication_role = replica")
    for tabla in (*TABLAS, "batches"):
        conn.execute(f"DELETE FROM market.feed_{tabla}")


def escribir(conn: psycopg.Connection, m: Mundo) -> None:
    market, symbol = m.par

    def copy(tabla: str, columnas: str, filas: Sequence[tuple[Any, ...]]) -> None:
        with (
            conn.cursor() as cur,
            cur.copy(f"COPY market.{tabla} ({columnas}) FROM STDIN") as out,
        ):
            for fila in filas:
                out.write_row(fila)

    copy(
        "feed_batches",
        "batch_id, previous, hasta, lost_from, lost_to, trades, marks, books, proofs,"
        " disconnections, coverage, sha256, recorded_at",
        [
            (n, n - 1, hasta, *(lost or (None, None)), 0, 0, 0, 0, 0, 0, "0" * 64, hasta + S / 4)
            for n, hasta, lost in m.lotes
        ],
    )
    copy(
        "feed_trades",
        "recibido, kucoin_time, sequence, price, orden, batch_id, market, symbol, size, side",
        [(*fila, market, symbol, "1", "buy") for fila in m.trades],
    )
    copy(
        "feed_marks",
        "recibido, kucoin_time, batch_id, symbol, value",
        [(*fila, symbol, "100") for fila in m.marks],
    )
    copy(
        "feed_proofs",
        "segundo, recibido, batch_id, market",
        [(_floor(t), t, n, market) for t, n in m.pruebas],
    )
    copy(
        "feed_disconnections",
        "started_at, recibido, batch_id, market, cause",
        [(*fila, market, "sin_pong") for fila in m.caidas],
    )
    copy(
        "feed_coverage",
        "batch_id, market, symbol, kind, interest_id, desde, hasta, l50",
        [
            (abre, market, symbol, "abierta", i, desde, None, False)
            for i, desde, abre, _ in m.coberturas
        ]
        + [
            (cierra, market, symbol, "cerrada", i, None, m.lotes[cierra - m.lotes[0][0]][1], None)
            for i, _, _, cierra in m.coberturas
            if cierra is not None
        ],
    )
    copy(
        "candles",
        "market, symbol, open_time, recorded_at, series, open, high, low, close, volume, turnover,"
        " state, evidence, flow_channel, flow_state",
        [
            (
                market,
                symbol,
                *vela,
                "last",
                9,
                9,
                9,
                9,
                1,
                9,
                "cerrada_rest",
                "vela_rest_suficiente",
                "trade",
                "S2",
            )
            for vela in m.velas
        ],
    )


def _unidos(
    huecos: list[tuple[datetime, datetime, datetime | None]],
) -> list[tuple[datetime, datetime, datetime | None]]:
    """The gaps that touch each other are one, whatever the order they are taken in."""
    while True:
        for k, (a, d, r) in enumerate(huecos):
            for j, (b, e, s) in enumerate(huecos):
                if j != k and a <= b and (r is None or b < r):
                    rest = [h for n, h in enumerate(huecos) if n not in (j, k)]
                    end = None if r is None or s is None else max(r, s)
                    huecos = [*rest, (a, min(d, e), end)]
                    break
            else:
                continue
            break
        else:
            return sorted(huecos, key=lambda h: h[0])


def _leida(base: psycopg.Connection, leido: Corte, par: Par) -> object:
    """The reference that the layer reads; what makes it fail is another answer, a wrong one."""
    try:
        return referencia(base, leido, par, L, V)
    except Exception as error:
        return repr(error)


def esperado(m: Mundo, numero: int) -> tuple[Referencia | None, str | None]:
    """The reference with every row up to the batch, read whole."""
    h = next(hasta for n, hasta, _ in m.lotes if n == numero)
    abiertas = sorted(
        desde
        for _, desde, abre, cierra in m.coberturas
        if abre <= numero and (cierra is None or cierra > numero)
    )
    if not abiertas:
        return None, "sin_cobertura"
    pruebas = [t for t, n in m.pruebas if n <= numero]
    crudos = [
        (a, d, next((t for t in pruebas if t > d), None)) for a, d, n in m.caidas if n <= numero
    ]
    for n, _, lost in m.lotes:
        if lost is not None and n <= numero:
            antes = [t for t in pruebas if t <= lost[0]]
            despues = next((t for t in pruebas if t >= lost[1]), None)
            crudos.append((antes[-1] if antes else lost[0], lost[0], despues))
    huecos = []
    for a, d, r in _unidos(crudos):
        velas: tuple[tuple[datetime, datetime], ...] = ()
        if r is not None:
            dentro = Hueco(a, d, r).minutos(L)
            velas = tuple((o, v) for o, v in m.velas if dentro[0] <= o <= r and v <= h)
        huecos.append(Hueco(a, d, r, velas))
    for desde in abiertas:
        mios = tuple(g for g in huecos if g.r is None or g.r > desde)
        if all(g.resuelto(h, L) for g in mios):
            break
    else:
        return None, "hueco"
    canales: list[Canal] = [CanalSucesos("last", tuple(pruebas), mios)]
    if m.par[0] == "FUTURES":
        valores = sorted((t, ms) for t, ms, n in m.marks if n <= numero and t >= desde)
        canales.append(
            CanalPeriodico(
                "mark", tuple((EPOCA + timedelta(milliseconds=x), t) for t, x in valores)
            )
        )
    W = marca(canales, h, L, V)
    if W is None:
        return None, "sin_progreso"
    suelo = max((_floor(g.r, MIN) + MIN for g in mios if g.r is not None), default=EPOCA)
    liberadas = sorted(
        (tau, sequence, -(t - EPOCA), price)
        for t, ns, sequence, price, _, n in m.trades
        if n <= numero
        and t >= desde
        and suelo <= (tau := EPOCA + timedelta(microseconds=ns // 1000)) <= W
    )
    if not liberadas:
        return None, "sin_operaciones"
    tau, _, menos, price = liberadas[-1]
    if Decimal(price) <= 0:
        return None, "precio_invalido"
    cuando = t_lib(tau, EPOCA - menos, canales, L, V)
    assert cuando is not None and cuando <= h, "R12 | the oracle: what W reached is released"
    return Referencia(Decimal(price), tau, cuando), None


@pytest.fixture
def base(connect: Connect, partitions: Partitions) -> Iterator[psycopg.Connection]:
    hoy = datetime.now(UTC).date()
    partitions(hoy, hoy)
    with connect("postgres", autocommit=False) as conn:
        yield conn
        conn.rollback()


def test_the_reference_is_the_last_one_released(base: psycopg.Connection) -> None:
    """The layer reads a few rows and the oracle, all of them: the same price, the same instant,
    the same release, and the same reason when there is none."""
    vaciar(base)
    vistos: Counter[str] = Counter()
    hoy = datetime.now(UTC).replace(hour=6, minute=0, second=0, microsecond=0)
    for case in range(WORLDS):
        rng = random.Random(f"{SEED}-{case}")
        m = mundo(rng, hoy + _secs(rng, 0, 7200), 10 ** rng.randint(1, 6))
        base.execute("SAVEPOINT mundo")
        escribir(base, m)
        base.execute("SET LOCAL ROLE kbot_risk")
        numeros = [n for n, _, _ in m.lotes]
        for numero in {rng.choice(numeros), rng.choice(numeros[len(numeros) // 2 :]), numeros[-1]}:
            leido = Corte(numero, next(hasta for n, hasta, _ in m.lotes if n == numero))
            encontrada = _leida(base, leido, m.par)
            buena = esperado(m, numero)
            check("R12", encontrada == buena, f"{SEED}-{case}, {numero}: {encontrada}, not {buena}")
            vistos[buena[1] or "referencia"] += 1
            if buena[0] is not None:
                vistos["liberada tarde"] += buena[0].t_lib > buena[0].tau + V
        base.execute("RESET ROLE")
        base.execute("ROLLBACK TO SAVEPOINT mundo")
    print(dict(vistos))
    for final in (
        "referencia", "liberada tarde", "sin_cobertura", "hueco", "sin_progreso",
        "sin_operaciones", "precio_invalido",
    ):  # fmt: skip
        check("R12", WORLDS < 100 or vistos[final] > 0, f"no world ends in {final}")


def test_the_cut_is_the_last_batch_known(base: psycopg.Connection) -> None:
    vaciar(base)
    t = datetime.now(UTC).replace(microsecond=0)
    check("R12", corte(base, t) is None, "without batches there is no cut")
    escribir(base, Mundo(("SPOT", "REF-USDT"), lotes=[(7, t, None), (8, t + S, None)]))
    for at, buena in (
        (t + S / 4 - S / 1000, None),
        (t + S / 4, Corte(7, t)),
        (t + S, Corte(7, t)),
        (t + 2 * S, Corte(8, t + S)),
    ):
        encontrado = corte(base, at)
        check("R12", encontrado == buena, f"the cut of {at}: {encontrado}, not {buena}")
