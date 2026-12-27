"""The translator against every combination of faults: messages lost, repeated and out of order,
and connections cut at any point (02 §7.10.10: KR2 to KR5 and KR12)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.kraken.traductor import Contrato, Salida, Traductor
from kbot.market.timeutil import MINUTE
from tests.unit.kraken.kraken_falso import CANTIDAD, PRECIO, T0, Kraken, Libro, operacion

MS = timedelta(milliseconds=1)
S = 10**9
BASE_NS = int((T0 - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()) * S

FALTAS = st.sampled_from(["llega"] * 6 + ["se pierde", "se repite", "se cruza", "corte"])
CAMBIOS = st.lists(
    st.tuples(
        st.sampled_from([0, 1, 30_000_000, 400_000_000, S]),  # ns since the message before
        st.booleans(),
        st.integers(0, 14),  # how far from the best price
        st.integers(0, 3),  # its size; 0, the level goes
        FALTAS,
        st.sampled_from([1, 40, 120]),  # ms until it is read
    ),
    min_size=1,
    max_size=60,
)


def _obus(out: Salida) -> list[dict[str, Any]]:
    return [m for m in out.mensajes if m["T"] == "obu.FUTURES"]


@dataclass
class Corrida:
    """Kraken's side, and what the translator gave in each call with its instant. ``posibles``
    says, of the same call, which books it may give, each with its ``P``: that of the last message
    applied before it and that of the message it took (KR2, 02 §7.10.5, point 7)."""

    kraken: Kraken
    salidas: list[tuple[datetime, Salida]] = field(default_factory=list)
    posibles: list[list[tuple[Libro, int]]] = field(default_factory=list)
    _ultimo: tuple[Libro, int] | None = None

    def anota(self, at: datetime, out: Salida, dado: tuple[int, Libro] | None = None) -> Salida:
        """``dado``: Kraken's time and book of the message given, or None if it was only time."""
        before = self._ultimo
        if dado is not None:
            ns, libro = dado
            greatest = BASE_NS + ns if before is None else max(before[1], BASE_NS + ns)
            self._ultimo = (libro, greatest)
        self.salidas.append((at, out))
        self.posibles.append([x for x in (before, self._ultimo) if x is not None])
        return out


def _corre(profundidad: int, cambios: list[Any], con_faltas: bool) -> Corrida:
    kraken = Kraken(profundidad)
    for i in range(profundidad + 3 if profundidad == 10 else 15):
        kraken.libro.bids[1_000 - i] = 5 + i
        kraken.libro.asks[1_001 + i] = 7 + i
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, profundidad == 100)])
    run = Corrida(kraken)
    ns, at = 0, T0

    def da(message: dict[str, Any], dado: tuple[int, Libro]) -> Salida:
        return run.anota(at, translator.mensaje(message, at), dado)

    def snapshot() -> None:
        message = kraken.snapshot(ns)
        da(message, kraken.estados[-1])

    snapshot()
    crossed: tuple[dict[str, Any], tuple[int, Libro]] | None = None
    for step, buy, distance, size, fault, wait in cambios:
        ns, at = ns + step, at + wait * MS
        if not con_faltas:
            fault = "llega"
        ticks = 1_000 - distance if buy else 1_001 + distance
        message = (kraken.cambia(ns, buy, ticks, size), kraken.estados[-1])
        if fault == "corte":
            translator.conexion()
            crossed = None
            snapshot()
            continue
        arriving = [message]
        if fault == "se pierde":
            arriving = []
        elif fault == "se repite":
            arriving = [message, message]
        elif fault == "se cruza" and crossed is None:
            crossed, arriving = message, []
        elif crossed is not None:
            arriving, crossed = [message, crossed], None
        for one in arriving:
            if da(*one).repetir:
                snapshot()
                crossed = None
        run.anota(at, translator.pendientes(at))
    run.anota(at + 200 * MS, translator.pendientes(at + 200 * MS))
    return run


@settings(max_examples=250, deadline=None)
@given(st.sampled_from([10, 100]), CAMBIOS)
def test_with_faults_every_valid_book_is_one_that_kraken_had(
    profundidad: int, cambios: Any
) -> None:
    run = _corre(profundidad, cambios, True)
    _todos_de_kraken(run)


def _todos_de_kraken(run: Corrida) -> list[dict[str, Any]]:
    """Every valid book is that of the last message applied, with the greatest time applied: they
    are of the same instant but after a time that goes back, whose message rules."""
    sequence, published, valid = 0, 0, []
    for (_, out), possible in zip(run.salidas, run.posibles, strict=True):
        for message in _obus(out):
            assert message["d"]["C"] > sequence and message["P"] >= published  # KR4
            sequence, published = message["d"]["C"], message["P"]
            if message["d"]["b"] is None:
                continue
            seen = min(int(message["dp"]), 10)  # what the checksum covers
            book = (message["d"]["b"][:seen], message["d"]["a"][:seen])
            assert (book, message["P"]) in [(b.mejores(seen), p) for b, p in possible]
            valid.append(message)
    return valid


def test_after_a_time_that_goes_back_the_book_is_that_of_the_message_with_the_greater_time() -> (
    None
):
    """The trace that Hypothesis found (27 Dec 2026). The size of a level goes to 0 and, 1 ns
    later, to 0.1, and the two messages come the other way round. The last one applied rules, as
    its checksum says, and the book has not the level; its ``P`` is the greater of both."""
    before = [(0, False, 0, 0, "llega", 40)] * 4
    run = _corre(
        100, [*before, (0, True, 8, 0, "se cruza", 1), (1, True, 8, 1, "llega", 120)], True
    )
    last = [m for m in _todos_de_kraken(run) if m["dp"] == "50"][-1]
    assert last["P"] == BASE_NS + 1 == BASE_NS + run.kraken.estados[-1][0]
    without = run.kraken.estados[-2][1].mejores(50)
    assert (last["d"]["b"], last["d"]["a"]) == without != run.kraken.estados[-1][1].mejores(50)
    assert sum(out.retrocesos for _, out in run.salidas) == 1


@settings(max_examples=250, deadline=None)
@given(st.sampled_from([10, 100]), CAMBIOS)
def test_without_faults_the_book_at_the_end_of_each_second_is_exact(
    profundidad: int, cambios: Any
) -> None:
    run = _corre(profundidad, cambios, False)
    kraken, outputs = run.kraken, run.salidas
    assert all(out.anomalias == [] and out.repetir == [] for _, out in outputs)
    for depth in (5, 50) if profundidad == 100 else (5,):
        given_books = [m for _, o in outputs for m in _obus(o) if m["dp"] == str(depth)]
        for second in {at // S for at, _ in kraken.estados}:
            true = [book for at, book in kraken.estados if at // S <= second][-1]
            last = [m for m in given_books if (m["P"] - BASE_NS) // S <= second][-1]
            assert (last["d"]["b"], last["d"]["a"]) == true.mejores(depth)  # KR3, KR12


@settings(max_examples=250, deadline=None)
@given(st.sampled_from([10, 100]), CAMBIOS)
def test_a_depth_is_given_once_every_100_ms_at_most_but_for_the_end_of_a_second(
    profundidad: int, cambios: Any
) -> None:
    outputs = _corre(profundidad, cambios, False).salidas
    given_at = [(at, m) for at, out in outputs for m in _obus(out) if m["dp"] == "5"]
    for (before, _), (after, message), (_, following) in zip(
        given_at, given_at[1:], [*given_at[2:], (T0, None)], strict=False
    ):
        closes_its_second = following is None or following["P"] // S > message["P"] // S
        assert after - before >= 100 * MS or closes_its_second


OPERACIONES = st.lists(
    st.tuples(
        st.sampled_from([0, 1, 5 * S, 40 * S, 60 * S, 150 * S]),
        st.integers(-3, 3),
        st.integers(1, 9),
        st.sampled_from(["llega"] * 5 + ["se pierde", "se repite"]),
    ),
    min_size=1,
    max_size=40,
)


@settings(max_examples=400, deadline=None)
@given(OPERACIONES)
def test_a_lost_trade_never_leaves_a_candle_that_passes_for_whole(operaciones: Any) -> None:
    translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, False)])
    ns, ticks, holes, candles, published = 0, 1_000, [], {}, 0
    trades: list[tuple[datetime, Decimal, Decimal]] = []  # all those that Kraken had
    lost: list[datetime] = []
    numbers = 0
    for number, (step, move, size, fault) in enumerate(operaciones, start=1):
        ns, ticks = ns + step, ticks + move
        minute = T0 + (ns // (60 * S)) * MINUTE
        trades.append((minute, Decimal(ticks) / 100, Decimal(size) / 10))
        if fault == "se pierde":
            lost.append(minute)
            continue
        numbers = number
        message = operacion(number, ns, ticks, size)
        for one in [message, message] if fault == "se repite" else [message]:
            out = translator.mensaje(one, T0)
            assert out.anomalias == []
            holes += out.saltos
            for item in out.mensajes:
                if item["T"] == "kline.FUTURES":
                    assert item["P"] // 1000 > published  # the last one given has every trade
                    published = item["P"] // 1000
                    candles[item["d"]["O"]] = item["d"]
    first = next((i for i, o in enumerate(operaciones) if o[3] != "se pierde"), None)
    if first is None:
        return
    seen_until = trades[numbers - 1][0]
    for minute in lost[first:]:
        if minute < seen_until:  # one that nothing followed cannot be seen yet
            assert any(h.desde <= minute <= h.hasta for h in holes)  # KR5
    for start, candle in candles.items():
        minute = datetime.fromtimestamp(start, UTC)
        real = [(p, q) for m, p, q in trades if m == minute]
        before = [p for m, p, _ in trades if m < minute]
        volume = sum((q for _, q in real), Decimal(0))
        if Decimal(candle["v"]) != volume:
            assert minute in lost  # its volume says it: KR6
            continue
        prices = [before[-1], *(p for p, _ in real)]
        values = [Decimal(candle[key]) for key in ("o", "h", "l", "c", "a")]
        assert values == [
            prices[0], max(prices), min(prices), prices[-1], sum(p * q for p, q in real)
        ]  # fmt: skip
