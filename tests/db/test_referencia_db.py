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
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg
import pytest

from kbot.capa.alimento import Corte, Lectura, corte, huecos, referencia, unidos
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
            t = hasta
            if parado:  # its connection is a new one, and falls only after it began
                t += _secs(rng, 0.1, 4)
                caidas.append((desde, hasta, t))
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
            if atasco and rng.random() < 0.01:
                llega += _secs(rng, 300, 900)  # nothing says how late a mark may come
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


def _leida[T](read: Callable[[], T]) -> T | str:
    """What the layer reads; what makes it fail is another answer, a wrong one."""
    try:
        return read()
    except Exception as error:
        return repr(error)


def _corte(m: Mundo, numero: int) -> Corte:
    return Corte(numero, next(hasta for n, hasta, _ in m.lotes if n == numero))


def _abiertas(m: Mundo, numero: int) -> list[datetime]:
    """The coverages open at the batch, from when each."""
    return sorted(
        desde
        for _, desde, abre, cierra in m.coberturas
        if abre <= numero and (cierra is None or cierra > numero)
    )


def _huecos(m: Mundo, numero: int) -> list[Hueco]:
    """The gaps of the connection known at the batch, with the candles known then."""
    h = _corte(m, numero).hasta
    pruebas = [t for t, n in m.pruebas if n <= numero]
    crudos = [
        (a, d, next((t for t in pruebas if t > d), None)) for a, d, n in m.caidas if n <= numero
    ]
    for n, _, lost in m.lotes:
        if lost is not None and n <= numero:
            antes = [t for t in pruebas if t <= lost[0]]
            despues = next((t for t in pruebas if t >= lost[1]), None)
            crudos.append((antes[-1] if antes else lost[0], lost[0], despues))
    found = []
    for a, d, r in _unidos(crudos):
        velas: tuple[tuple[datetime, datetime], ...] = ()
        if r is not None:
            dentro = Hueco(a, d, r).minutos(L)
            velas = tuple((o, v) for o, v in m.velas if dentro[0] <= o <= r and v <= h)
        found.append(Hueco(a, d, r, velas))
    return found


def esperado(m: Mundo, numero: int) -> tuple[Referencia | None, str | None]:
    """The reference with every row up to the batch, read whole."""
    h = _corte(m, numero).hasta
    if not (abiertas := _abiertas(m, numero)):
        return None, "sin_cobertura"
    pruebas = [t for t, n in m.pruebas if n <= numero]
    for desde in abiertas:
        mios = tuple(g for g in _huecos(m, numero) if g.r is None or g.r > desde)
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


def _comparado(base: psycopg.Connection, m: Mundo, numero: int, what: str) -> Any:
    """What the layer reads at a batch, equal to what every row says."""
    leido, buena = _corte(m, numero), esperado(m, numero)
    encontrada = _leida(lambda: referencia(base, leido, m.par, L, V))
    check("R12", encontrada == buena, f"{what}, {numero}: {encontrada}, not {buena}")
    if abiertas := _abiertas(m, numero):
        suyos = tuple(g for g in _huecos(m, numero) if g.r is None or g.r > abiertas[0])
        leidos = _leida(lambda: huecos(Lectura(base, leido, m.par), abiertas[0], L))
        check("R12", leidos == suyos, f"{what}, {numero}: the gaps {leidos}, not {suyos}")
    return buena


def test_the_reference_is_the_last_one_released(base: psycopg.Connection) -> None:
    """The layer reads a few rows and the oracle, all of them: the same price, the same instant,
    the same release, the same reason when there is none, and the same gaps."""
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
            buena = _comparado(base, m, numero, f"{SEED}-{case}")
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


PRIMERO: Final = 8  # the first batch of a fixed world: the one of before is not in it


def _t(seconds: float) -> timedelta:
    return timedelta(microseconds=round(seconds * 1_000_000))


def fijo(
    t0: datetime,
    marcas: Sequence[int],
    *,
    coberturas: Sequence[tuple[float, float | None]] = ((1, None),),
    pruebas: Sequence[float] = (),
    trades: Sequence[tuple[float, float, int]] = (),
    marks: Sequence[tuple[float, float]] | None = None,
    caidas: Sequence[tuple[float, float]] = (),
    perdidas: Mapping[int, tuple[float, float]] | None = None,
    velas: Sequence[tuple[int, float]] = (),
) -> Mundo:
    """A world given row by row, in seconds from ``t0``: the batches end at ``marcas``; a
    coverage goes from one instant to another; a trade has its reception, its time and its price,
    and a mark its reception and its time (without marks it is of Spot); a fall, its last
    reception and its detection; ``perdidas`` by the mark of the first batch after them; and a
    candle, its minute and when it was known."""

    def lote(s: float) -> int:
        return next(n for n, marca in enumerate(marcas, PRIMERO) if marca > s)

    return Mundo(
        ("SPOT", "REF-USDT") if marks is None else ("FUTURES", "REFUSDTM"),
        trades=[
            # at the end of its microsecond: that of W has all of its nanoseconds
            (t0 + _t(s), (t0 + _t(tau) - EPOCA) // _t(1e-6) * 1000 + 999, k, str(price), 0, lote(s))
            for k, (s, tau, price) in enumerate(trades, 5)
        ],
        marks=[
            (t0 + _t(s), (t0 + _t(tau) - EPOCA) // timedelta(milliseconds=1), lote(s))
            for s, tau in marks or ()
        ],
        pruebas=[(t0 + _t(s), lote(s)) for s in pruebas],
        caidas=[(t0 + _t(a), t0 + _t(d), lote(d)) for a, d in caidas],
        lotes=[
            (n, t0 + _t(marca), (t0 + _t(lost[0]), t0 + _t(lost[1])) if lost else None)
            for n, marca in enumerate(marcas, PRIMERO)
            for lost in [(perdidas or {}).get(marca)]
        ],
        coberturas=[
            (k, t0 + _t(desde), lote(desde), None if hasta is None else lote(hasta))
            for k, (desde, hasta) in enumerate(coberturas, 1)
        ],
        velas=[(t0 + minuto * MIN, t0 + _t(sabida)) for minuto, sabida in velas],
    )


# Each one with what its marks give: the price, its instant and its release, or why there is none.
FIJOS: Final[dict[str, tuple[dict[str, Any], dict[int, tuple[int, float, float] | str]]]] = {
    "a proof at the very mark belongs to the next batch": (
        {"marcas": (10, 40, 45), "pruebas": (5, 40), "trades": [(5, 30, 9)]},
        {40: "sin_operaciones", 45: (9, 30, 40)},
    ),
    "a mark at the very mark belongs to the next batch": (
        {
            "marcas": (10, 40, 45), "pruebas": (5, 20.1, 39.5, 40.5), "trades": [(20.1, 20, 9)],
            "marks": [(10.1, 10), (40, 39.9)],
        },
        {40: "sin_operaciones", 45: (9, 20, 40)},
    ),
    "an operation at the very mark belongs to the next batch": (
        {
            "marcas": (20, 400, 405), "pruebas": (10.1, 399.5, 404),
            "trades": [(10.1, 10, 9), (400, 397, 11)],
        },
        {400: (9, 10, 12), 405: (11, 397, 400)},
    ),
    "the marks of a coverage that closed are not of the next one": (
        {
            "marcas": (10, 32, 42, 45), "coberturas": ((1, 30), (40.1, None)),
            "pruebas": (5, 29, 40.2, 44), "trades": [(40.1, 28, 9)],
            "marks": [(5.1, 5), (29.1, 29), (43.1, 43)],
        },
        {42: "sin_progreso", 45: (9, 28, 43.1)},
    ),
    "the microsecond of the progress is whole": (
        {"marcas": (20, 40), "pruebas": (10.1, 39), "trades": [(10.1, 10, 9), (38.2, 38, 11)]},
        {40: (11, 38, 40)},
    ),
    "an operation received before its own time, after the return": (
        {
            "marcas": (10, 22, 35, 70), "caidas": [(19.5, 21)],
            "pruebas": (9, 19.5, 30.5, 45, 59.9, 69), "trades": [(9, 8.9, 9), (59.9, 60.1, 11)],
            "velas": [(0, 62)],
        },
        {22: "hueco", 35: "hueco", 70: (11, 60.1, 62.1)},
    ),
    "an operation far ahead of its reception is the last when its time comes": (
        {
            "marcas": (20, 340, 420), "pruebas": (10.1, 330.1, 419),
            "trades": [(10.1, 410, 9), (330.1, 330, 11)],
        },
        {340: (11, 330, 332), 420: (9, 410, 419)},
    ),
    "an operation far ahead of its reception is the only one after a gap": (
        {
            "marcas": (20, 402, 410, 520), "caidas": [(399.5, 401)],
            "pruebas": (10.1, 399.5, 405.5, 519), "trades": [(10.1, 510, 9)], "velas": [(6, 423)],
        },
        {402: "hueco", 520: (9, 510, 519)},
    ),
    "the recorder stops less than a second": (
        {
            "marcas": (10, 20, 22, 25, 70), "perdidas": {22: (20, 20.5)},
            "pruebas": (5, 19.5, 20.7, 24.4, 40.1, 55, 69.9),
            "trades": [(8, 7.9, 9), (65, 64.9, 11)], "velas": [(0, 62)],
        },
        {20: (9, 7.9, 9.9), 25: "hueco", 70: (11, 64.9, 66.9)},
    ),
    "a coverage opens with the first reception after a stop": (
        {
            "marcas": (10, 20, 32, 35, 70), "perdidas": {32: (20, 30.2)},
            "coberturas": ((30.4, None),), "pruebas": (5, 19.5, 30.9, 34, 50, 65, 69.5),
            "trades": [(31, 30.95, 9), (66, 65.9, 11)], "velas": [(0, 62.5)],
        },
        {20: "sin_cobertura", 35: "hueco", 70: (11, 65.9, 67.9)},
    ),
    "an old mark that comes very late does not take the progress back (F5E5B-03)": (
        {
            "marcas": (10, 130, 502), "pruebas": (1, 111, 121, 500, 501.5),
            "trades": [(1, 0, 100), (111, 110, 110)], "marks": [(121, 120), (500, 0)],
        },
        {130: (110, 110, 121), 502: (110, 110, 121)},
    ),
    "nor does it move a release, with a mark near the cut (F5E5B-03)": (
        {
            "marcas": (10, 130, 502, 602), "pruebas": (1, 111, 121, 500.5, 601.5),
            "trades": [(1, 0, 100), (501, 110, 110)],
            "marks": [(121, 120), (500, 0), (601, 600)],
        },
        {130: (100, 0, 121), 502: (110, 110, 501), 602: (110, 110, 501)},
    ),
    "the greatest mark comes with the operation, and many old ones after it": (
        {
            "marcas": (10, 130, 902), "pruebas": (1, 111, 500, 890, 901),
            "trades": [(1, 0, 100), (111, 104, 110)],
            "marks": [(111, 105), *((112 + 60 * k, k) for k in range(13))],
        },
        {130: (110, 104, 111), 902: (110, 104, 111)},
    ),
    "the greatest mark is the first reception of its coverage": (
        {
            "marcas": (10, 40, 700), "coberturas": ((1, 20), (30, None)),
            "pruebas": (5, 30, 39, 690), "trades": [(31, 25, 9)],
            "marks": [(6, 800), (30, 26), (650, 3)],
        },
        {40: (9, 25, 31), 700: (9, 25, 31)},
    ),
}  # fmt: skip


@pytest.mark.parametrize("caso", FIJOS)
def test_a_fixed_world(base: psycopg.Connection, caso: str) -> None:
    """The edges that the worlds at random hardly ever touch, with what each mark gives."""
    vaciar(base)
    t0 = datetime.now(UTC).replace(hour=6, minute=0, second=0, microsecond=0)
    filas, buenas = FIJOS[caso]
    m = fijo(t0, **filas)
    escribir(base, m)
    base.execute("SET LOCAL ROLE kbot_risk")
    for marca_, buena in buenas.items():
        precio, motivo = _comparado(base, m, filas["marcas"].index(marca_) + PRIMERO, caso)
        dicho = (
            motivo
            if precio is None
            else (int(precio.precio), *((x - t0) / S for x in (precio.tau, precio.t_lib)))
        )
        check("R12", dicho == buena, f"{caso}, at {marca_}: {dicho}, not {buena}")


def test_the_greatest_mark_is_of_its_number_and_not_of_its_text(base: psycopg.Connection) -> None:
    """The time of KuCoin is a text: one of a single digit is not later than one of thirteen."""
    vaciar(base)
    t0 = datetime.now(UTC).replace(hour=6, minute=0, second=0, microsecond=0)
    m = fijo(
        t0, (10, 130, 502), pruebas=(1, 111, 121, 501), trades=[(111, 110, 9)], marks=[(121, 120)]
    )
    m.marks.append((t0 + _t(400), 9, PRIMERO + 2))
    escribir(base, m)
    base.execute("SET LOCAL ROLE kbot_risk")
    precio, motivo = _comparado(base, m, PRIMERO + 2, "a time of a digit")
    check("R12", precio is not None, f"a time of a digit: {motivo}")


def test_the_gaps_are_those_known_at_the_cut(base: psycopg.Connection) -> None:
    """A fall of the connection and a stop of the recorder before its return are one gap, known
    with the first; its return and its candles, when they are written."""
    vaciar(base)
    t0 = datetime.now(UTC).replace(hour=6, minute=0, second=0, microsecond=0)
    m = fijo(
        t0,
        (10, 16, 20, 31, 35, 70),
        caidas=[(12.5, 15)],
        perdidas={31: (20, 30.2)},
        pruebas=(5, 12.5, 31.5, 40),
        velas=[(0, 62)],
    )
    escribir(base, m)
    a, d, r, vela = t0 + 12.5 * S, t0 + 15 * S, t0 + 31.5 * S, t0 + 62 * S
    for numero, suyos in (
        (8, ()),
        (9, (Hueco(a, d),)),
        (11, (Hueco(a, d),)),
        (12, (Hueco(a, d, r),)),
        (13, (Hueco(a, d, r, ((t0, vela),)),)),
    ):
        lectura = Lectura(base, _corte(m, numero), m.par)
        leidos = _leida(lambda lectura=lectura: huecos(lectura, t0 + S, L))  # type: ignore[misc]
        check("R12", leidos == suyos, f"the gaps at {numero}: {leidos}, not {suyos}")


def test_the_gaps_of_a_stop_are_known_from_its_last_mark(
    base: psycopg.Connection,
) -> None:
    """What was read before it was all released by then: its gap is known from what was written
    last, not from the return."""
    vaciar(base)
    t0 = datetime.now(UTC).replace(hour=6, minute=0, second=0, microsecond=0)
    m = fijo(t0, (10, 20, 31, 35), perdidas={31: (20, 30.2)}, pruebas=(5, 19.5, 31.5))
    escribir(base, m)
    a, d, r = t0 + 19.5 * S, t0 + 20 * S, t0 + 31.5 * S
    for numero, suyos in ((9, ()), (10, (Hueco(a, d),)), (11, (Hueco(a, d, r),))):
        lectura = Lectura(base, _corte(m, numero), m.par)
        leidos = _leida(lambda lectura=lectura: huecos(lectura, t0 + S, L))  # type: ignore[misc]
        check("R12", leidos == suyos, f"the gaps at {numero}: {leidos}, not {suyos}")


def test_the_gaps_that_overlap_are_one() -> None:
    """Known with the first of them and over with the last, whatever their order."""
    t = datetime(2026, 12, 24, 6, tzinfo=UTC)

    def h(a: int, d: int, r: int | None) -> tuple[datetime, datetime, datetime | None]:
        return t + a * S, t + d * S, None if r is None else t + r * S

    for partes, enteros in (
        ([h(0, 5, 9), h(3, 4, 7)], [h(0, 4, 9)]),
        ([h(0, 2, 6), h(5, 7, 9)], [h(0, 2, 9)]),
        ([h(0, 2, 5), h(5, 7, 9)], [h(0, 2, 5), h(5, 7, 9)]),
        ([h(0, 2, None), h(5, 7, 9)], [h(0, 2, None)]),
        ([h(0, 2, 6), h(5, 7, None), h(20, 21, 22)], [h(0, 2, None)]),
    ):
        for orden in (partes, partes[::-1]):
            check("R12", unidos(orden) == enteros, f"{orden}: {unidos(orden)}, not {enteros}")
